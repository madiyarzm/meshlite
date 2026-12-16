"""Glue: swap change logs between two devices over HTTP + JSON.

GET  /changes   -> {"site": ..., "changes": [[tbl, pk, col, val, hlc], ...]}  (our whole log)
POST /changes   <- the same shape; merges it and answers {"site": ..., "new": n}
GET  /digest    -> {"site": ..., "digest": ...} for the notes table

Step 1 sends the whole log every time. Sending only what the peer is missing is step 3.
No authentication or encryption yet (step 7): anyone on the network can read and write.
"""

import base64
import json
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple

from .db import Change, MergeError, MeshDB
from .hlc import SITE_ID_PATTERN

DEFAULT_PORT = 8470
MAX_BODY_BYTES = 64 * 1024 * 1024


class SyncError(Exception):
    pass


class SyncResult(NamedTuple):
    peer_site: str
    pulled_new: int  # changes we didn't have
    pushed_new: int  # changes the peer didn't have
    bytes_sent: int
    bytes_received: int
    elapsed_ms: float


# ------------------------------------------------------------------------------------
# Wire format
# ------------------------------------------------------------------------------------


def encode_value(value):
    # JSON has no bytes; SQLite values are never JSON objects, so an object can mean bytes.
    if isinstance(value, bytes):
        return {"$b64": base64.b64encode(value).decode("ascii")}
    return value


def decode_value(value):
    if isinstance(value, dict):
        if set(value) != {"$b64"} or not isinstance(value["$b64"], str):
            raise MergeError(f"bad encoded value: {value!r:.60}")
        try:
            return base64.b64decode(value["$b64"], validate=True)
        except ValueError as error:
            raise MergeError("bad base64 in a value") from error
    return value


def encode_changes(site_id, changes):
    rows = []
    for change in changes:
        rows.append([change.tbl, encode_value(change.pk), change.col,
                     encode_value(change.val), change.hlc])
    return json.dumps({"site": site_id, "changes": rows}, separators=(",", ":")).encode("utf-8")


def decode_changes(body):
    """Bytes -> (site_id, [Change]). The db checks each change's contents during merge."""
    try:
        message = json.loads(body)
    except (ValueError, UnicodeDecodeError) as error:
        raise MergeError(f"not JSON: {error}") from error
    if not isinstance(message, dict) or not isinstance(message.get("changes"), list):
        raise MergeError("expected {\"site\": ..., \"changes\": [...]}")
    site_id = check_site(message.get("site"))
    changes = []
    for row in message["changes"]:
        if not isinstance(row, list) or len(row) != 5:
            raise MergeError(f"a change must be a list of 5 fields: {row!r:.60}")
        tbl, pk, col, val, hlc = row
        changes.append(Change(tbl, decode_value(pk), col, decode_value(val), hlc))
    return site_id, changes


def check_site(site_id):
    if not isinstance(site_id, str) or SITE_ID_PATTERN.match(site_id) is None:
        raise MergeError(f"bad site id: {site_id!r:.40}")
    return site_id


# ------------------------------------------------------------------------------------
# Server
# ------------------------------------------------------------------------------------


def make_server(db_path, host="0.0.0.0", port=DEFAULT_PORT, log=None):
    """An HTTP server for one database file. Call serve_forever() on the result.

    Each request opens its own MeshDB: SQLite connections can't be shared across threads,
    and the file's write lock keeps concurrent requests (and the CLI) in order.
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            db = MeshDB(db_path)
            try:
                if self.path == "/changes":
                    self.send_body(200, encode_changes(db.site_id, db.changes()))
                elif self.path == "/digest":
                    self.send_json(200, {"site": db.site_id, "digest": db.digest("notes")})
                else:
                    self.send_json(404, {"error": f"no such path {self.path}"})
            finally:
                db.close()

        def do_POST(self):
            if self.path != "/changes":
                self.send_json(404, {"error": f"no such path {self.path}"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY_BYTES:
                self.send_json(413, {"error": f"body must be 1 to {MAX_BODY_BYTES} bytes"})
                return
            body = self.rfile.read(length)
            db = MeshDB(db_path)
            try:
                peer_site, changes = decode_changes(body)
                if peer_site == db.site_id:
                    raise MergeError(copied_file_message())
                new_count = db.merge(changes)
                if log is not None:
                    log(f"merged {new_count} new of {len(changes)} from {peer_site}")
                self.send_json(200, {"site": db.site_id, "new": new_count})
            except MergeError as error:
                self.send_json(400, {"error": str(error)})
            finally:
                db.close()

        def send_json(self, status, message):
            self.send_body(status, json.dumps(message).encode("utf-8"))

        def send_body(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass  # keep the terminal quiet; merges are reported through `log`

    return ThreadingHTTPServer((host, port), Handler)


def copied_file_message():
    return ("both databases have the same site id: one file was copied from the other. "
            "Run `meshlite init` on each device instead of copying the file.")


# ------------------------------------------------------------------------------------
# Client
# ------------------------------------------------------------------------------------


def peer_url(peer):
    """'192.168.1.5', '192.168.1.5:8470' or 'http://192.168.1.5:8470' -> base URL."""
    if not peer.startswith(("http://", "https://")):
        peer = "http://" + peer
    after_scheme = peer.split("://", 1)[1]
    if ":" not in after_scheme.split("/", 1)[0]:
        peer = f"{peer}:{DEFAULT_PORT}"
    return peer.rstrip("/")


def request(url, body=None, timeout=10):
    """Returns (status, parsed JSON, raw bytes received)."""
    req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        raw = error.read()
        status = error.code
    except (urllib.error.URLError, OSError) as error:
        raise SyncError(f"could not reach {url}: {getattr(error, 'reason', error)}") from error
    try:
        return status, json.loads(raw), raw
    except ValueError as error:
        raise SyncError(f"{url} did not answer with JSON") from error


def sync_with_peer(db, peer, timeout=10):
    """Pull the peer's log and merge it, then push ours. Both sides end with the union."""
    base = peer_url(peer)
    started = time.perf_counter()

    status, message, received = request(f"{base}/changes", timeout=timeout)
    if status != 200:
        raise SyncError(f"{base} refused to send changes: {message.get('error', status)}")
    try:
        peer_site, their_changes = decode_changes(received)
    except MergeError as error:
        raise SyncError(f"{base} sent a bad batch: {error}") from error
    if peer_site == db.site_id:
        raise SyncError(copied_file_message())
    try:
        pulled_new = db.merge(their_changes)
    except MergeError as error:
        raise SyncError(f"refused changes from {base}: {error}") from error

    # Push everything we have, including what we just pulled: harmless, since merging is
    # idempotent, and it keeps this step simple.
    body = encode_changes(db.site_id, db.changes())
    status, message, _ = request(f"{base}/changes", body=body, timeout=timeout)
    if status != 200:
        raise SyncError(f"{base} refused our changes: {message.get('error', status)}")

    elapsed_ms = (time.perf_counter() - started) * 1000
    return SyncResult(peer_site, pulled_new, message["new"], len(body), len(received), elapsed_ms)
