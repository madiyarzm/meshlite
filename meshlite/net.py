"""Glue: the sync protocol over HTTP + JSON.

POST /sync/pull   <- our summary        -> the changes we're missing (a batch)
POST /sync/push   <- a batch for them   -> {"site": ..., "new": n, ...}
GET  /sync/hello  -> {"site": ..., "digest": ...}

A sync with a peer is one pull and one push. Each side sends only what the other hasn't seen
(see the seen tables in db.py). No authentication or encryption yet (step 7): anyone on the
network can read and write.
"""

import base64
import json
import time
import urllib.error
import urllib.request
from typing import NamedTuple

from .db import Change, MergeError, Message

DEFAULT_PORT = 8470
PORT_HEADER = "X-Meshlite-Port"
MAX_BODY_BYTES = 64 * 1024 * 1024


class SyncError(Exception):
    pass


class SyncResult(NamedTuple):
    peer_site: str
    pulled_new: int  # changes we didn't have
    pushed_new: int  # changes the peer didn't have
    dropped_for_deleted: int  # edits lost to "delete wins", on either side
    peer_digest: str  # the peer's digest right after the sync
    removed_own: int  # rows we had changed that the peer's tombstones removed here
    changes_sent: int
    changes_received: int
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


def encode_message(message):
    rows = []
    for change in message.changes:
        rows.append([change.tbl, encode_value(change.pk), change.col,
                     encode_value(change.val), change.hlc])
    body = {
        "site": message.site,
        "seen": message.seen,
        "known": message.known,
        "changes": rows,
        "for": message.for_site,
        "based_on": message.based_on,
    }
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def decode_message(body):
    """Bytes -> Message. Only the shape is checked here; the db checks the contents."""
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError) as error:
        raise MergeError(f"not JSON: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("changes", []), list):
        raise MergeError("expected a sync message object")
    changes = []
    for row in data.get("changes", []):
        if not isinstance(row, list) or len(row) != 5:
            raise MergeError(f"a change must be a list of 5 fields: {row!r:.60}")
        tbl, pk, col, val, hlc = row
        changes.append(Change(tbl, decode_value(pk), col, decode_value(val), hlc))
    return Message(
        site=data.get("site"),
        seen=data.get("seen"),
        known=data.get("known"),
        changes=tuple(changes),
        for_site=data.get("for"),
        based_on=data.get("based_on"),
    )


# ------------------------------------------------------------------------------------
# Server side: called by the HTTP handler in app.py with a fresh MeshDB per request
# ------------------------------------------------------------------------------------


def handle_sync(db, path, body):
    """Answer one sync request. Returns (status, JSON-able dict or bytes, event or None)."""
    try:
        message = decode_message(body)
        if path == "/sync/pull":
            batch = db.batch_for(message)
            event = {"kind": "pull", "peer": message.site, "sent": len(batch.changes)}
            return 200, encode_message(batch), event
        if path == "/sync/push":
            result = db.receive(message)
            event = {"kind": "push", "peer": message.site, "new": result.new,
                     "received": len(message.changes), "stale": result.stale,
                     "dropped": result.dropped_for_deleted, "cleaned": result.cleaned,
                     "removed_own": result.removed_own}
            # Our digest after merging: equal to the sender's = the same data.
            return 200, {"site": db.site_id, "new": result.new,
                         "dropped": result.dropped_for_deleted, "digest": db.digest()}, event
        return 404, {"error": f"no such path {path}"}, None
    except MergeError as error:
        return 400, {"error": str(error)}, {"kind": "refused", "error": str(error)}


# ------------------------------------------------------------------------------------
# Client side
# ------------------------------------------------------------------------------------


def peer_url(peer):
    """'192.168.1.5', '192.168.1.5:8470' or 'http://192.168.1.5:8470' -> base URL."""
    if not peer.startswith(("http://", "https://")):
        peer = "http://" + peer
    after_scheme = peer.split("://", 1)[1]
    if ":" not in after_scheme.split("/", 1)[0]:
        peer = f"{peer}:{DEFAULT_PORT}"
    return peer.rstrip("/")


def request(url, body=None, timeout=10, headers=None):
    """Returns (status, raw bytes received)."""
    req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, OSError) as error:
        raise SyncError(f"could not reach {url}: {getattr(error, 'reason', error)}") from error


def error_text(raw):
    try:
        return json.loads(raw).get("error", raw[:200])
    except (ValueError, AttributeError):
        return raw[:200]


def hello(peer, timeout=3):
    """The peer's site id and digest, or SyncError."""
    status, raw = request(f"{peer_url(peer)}/sync/hello", timeout=timeout)
    if status != 200:
        raise SyncError(f"{peer} answered {status}")
    try:
        return json.loads(raw)
    except ValueError as error:
        raise SyncError(f"{peer} did not answer with JSON") from error


def sync_with_peer(db, peer, timeout=10, my_port=None):
    """Pull what we're missing from the peer, then push what it's missing.

    my_port: the port our own server listens on. Sent along so the peer can sync back with us
    even if it can't discover us (no mDNS on the network).
    """
    base = peer_url(peer)
    started = time.perf_counter()
    headers = {PORT_HEADER: str(my_port)} if my_port else None

    summary_body = encode_message(db.summary())
    status, received = request(f"{base}/sync/pull", body=summary_body, timeout=timeout,
                               headers=headers)
    if status == 503:
        raise SyncError(f"{base} is offline (its offline switch is on)")
    if status != 200:
        raise SyncError(f"{base} refused to send changes: {error_text(received)}")
    try:
        batch = decode_message(received)
        pulled = db.receive(batch)
    except MergeError as error:
        raise SyncError(f"refused changes from {base}: {error}") from error

    push = db.batch_for(batch)
    push_body = encode_message(push)
    status, raw = request(f"{base}/sync/push", body=push_body, timeout=timeout, headers=headers)
    if status != 200:
        raise SyncError(f"{base} refused our changes: {error_text(raw)}")
    answer = json.loads(raw)

    elapsed_ms = (time.perf_counter() - started) * 1000
    return SyncResult(
        peer_site=batch.site,
        pulled_new=pulled.new,
        pushed_new=answer.get("new", 0),
        dropped_for_deleted=pulled.dropped_for_deleted + answer.get("dropped", 0),
        peer_digest=answer.get("digest", ""),
        removed_own=pulled.removed_own,
        changes_sent=len(push.changes),
        changes_received=len(batch.changes),
        bytes_sent=len(summary_body) + len(push_body),
        bytes_received=len(received) + len(raw),
        elapsed_ms=elapsed_ms,
    )
