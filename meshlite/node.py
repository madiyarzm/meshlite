"""Glue: one running device.

- An HTTP server for the sync protocol (and, through app.py, the web app and dashboard).
- Discovery of other devices on the local network by mDNS, plus peers given by hand.
- A background loop that syncs with every peer every few seconds, and right away after a change.
- An "offline" switch that stops all syncing, for testing on one network.
- A list of recent events for the dashboard.
"""

import ipaddress
import json
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .db import MeshDB
from .net import (DEFAULT_PORT, MAX_BODY_BYTES, PORT_HEADER, SyncError, handle_sync, hello,
                  sync_with_peer)

MAX_EVENTS = 500
SYNC_INTERVAL_S = 2.0
MAX_BACKOFF_S = 30.0
SERVICE_TYPE = "_meshlite._tcp.local."


class Events:
    """Recent events (syncs, merges, errors), numbered so a page can ask for what's new."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = deque(maxlen=MAX_EVENTS)
        self.next_number = 1

    def add(self, kind, **fields):
        with self.lock:
            event = {"n": self.next_number, "time": time.time(), "kind": kind, **fields}
            self.next_number += 1
            self.items.append(event)
        return event

    def after(self, number):
        with self.lock:
            return [event for event in self.items if event["n"] > number]


class Peer:
    """Another device and how to reach it."""

    def __init__(self, site, addresses, source, name=""):
        self.site = site
        self.name = name  # its display name, once it tells us
        self.last_digest = ""  # its digest right after our last sync with it
        self.addresses = list(addresses)  # "ip:port", in the order to try them
        self.source = source  # "mdns", "manual" or "incoming"
        self.working_address = None  # the address that answered with the right site id
        self.state = "new"  # new, ok, offline, unreachable, refused
        self.last_error = ""
        self.last_sync = None  # time.time() of the last successful sync
        self.last_result = None
        self.failures = 0
        self.next_try = 0.0  # time.monotonic()

    def add_addresses(self, addresses):
        for address in addresses:
            if address not in self.addresses:
                self.addresses.append(address)

    def as_dict(self):
        return {
            "site": self.site,
            "name": self.name or self.site[:6],
            "address": self.working_address or (self.addresses[0] if self.addresses else ""),
            "source": self.source,
            "state": self.state,
            "last_error": self.last_error,
            "last_sync": self.last_sync,
            "last_result": self.last_result,
        }


class Discovery:
    """Advertise this device with mDNS and report the others it finds."""

    def __init__(self, site, port, on_found, on_lost, name="", advertise=True):
        self.site = site
        self.port = port
        self.name = name
        self.advertise = advertise  # False: only look for others (the CLI's `peers`)
        self.on_found = on_found
        self.on_lost = on_lost
        self.zeroconf = None
        self.info = None
        self.browser = None
        self.names = {}  # mDNS service name -> site

    def start(self):
        # Imported here so the rest of meshlite works without the package (tests, simulator).
        from zeroconf import IPVersion, ServiceBrowser, ServiceInfo, ServiceStateChange, Zeroconf

        self.IPVersion = IPVersion
        self.ServiceStateChange = ServiceStateChange
        self.zeroconf = Zeroconf(ip_version=IPVersion.V4Only)
        if self.advertise:
            self.info = ServiceInfo(
                SERVICE_TYPE,
                f"meshlite-{self.site}.{SERVICE_TYPE}",
                addresses=[socket.inet_aton(ip) for ip in local_addresses()],
                port=self.port,
                properties={"site": self.site, "name": self.name[:60]},
                server=f"meshlite-{self.site}.local.",
            )
            self.zeroconf.register_service(self.info)
        self.browser = ServiceBrowser(self.zeroconf, SERVICE_TYPE, handlers=[self._changed])

    def _changed(self, zeroconf, service_type, name, state_change):
        if state_change is self.ServiceStateChange.Removed:
            site = self.names.pop(name, None)
            if site is not None:
                self.on_lost(site)
            return
        info = zeroconf.get_service_info(service_type, name, timeout=3000)
        if info is None or info.properties is None:
            return
        site_bytes = info.properties.get(b"site")
        if not site_bytes:
            return
        site = site_bytes.decode("ascii", "replace")
        if site == self.site:
            return  # our own advertisement
        addresses = []
        for ip in info.parsed_addresses(self.IPVersion.V4Only):
            addresses.append(f"{ip}:{info.port}")
        display_name = (info.properties.get(b"name") or b"").decode("utf-8", "replace")
        self.names[name] = site
        self.on_found(site, addresses, display_name)

    def stop(self):
        if self.zeroconf is not None:
            try:
                if self.info is not None:
                    self.zeroconf.unregister_service(self.info)
            finally:
                self.zeroconf.close()


def default_device_name():
    name = socket.gethostname()
    if name.endswith(".local"):
        name = name[: -len(".local")]
    return name or "this device"


def browse(seconds=3.0):
    """Look for devices on the local network for a few seconds: [(site, name, addresses)]."""
    found = {}

    def on_found(site, addresses, name=""):
        found[site] = (site, name, addresses)

    discovery = Discovery("0" * 16, 0, on_found, lambda site: None, advertise=False)
    discovery.start()
    try:
        time.sleep(seconds)
    finally:
        discovery.stop()
    return list(found.values())


def local_addresses():
    """This machine's IPv4 addresses: network interfaces first, loopback last."""
    import ifaddr  # installed with zeroconf

    found = []
    for adapter in ifaddr.get_adapters():
        for item in adapter.ips:
            if not isinstance(item.ip, str):
                continue  # IPv6
            address = ipaddress.ip_address(item.ip)
            if address.is_loopback or address.is_link_local:
                continue
            found.append(item.ip)
    found.append("127.0.0.1")  # other processes on the same machine
    return found


class Handler(BaseHTTPRequestHandler):
    """Routes /sync/* and /api/node. Subclasses (app.py) add more routes."""

    node = None  # set by Node

    def do_GET(self):
        if self.path == "/sync/hello":
            db = self.node.open_db()
            try:
                self.send_json(200, {"site": db.site_id, "digest": db.digest(),
                                     "name": self.node.name})
            finally:
                db.close()
        elif self.path == "/api/node":
            self.send_json(200, self.node.status())
        elif self.path.startswith("/api/events"):
            after = 0
            if "?after=" in self.path:
                try:
                    after = int(self.path.split("?after=", 1)[1])
                except ValueError:
                    after = 0
            self.send_json(200, {"events": self.node.events.after(after)})
        elif not self.handle_app("GET"):
            self.send_json(404, {"error": f"no such path {self.path}"})

    def do_POST(self):
        if self.path.startswith("/sync/"):
            self.handle_sync_request()
        elif self.path == "/api/offline":
            body = self.read_json()
            if body is not None:
                self.node.set_offline(bool(body.get("offline")))
                self.send_json(200, {"offline": self.node.offline})
        elif self.path == "/api/sync-now":
            self.node.poke()
            self.send_json(200, {"ok": True})
        elif not self.handle_app("POST"):
            self.send_json(404, {"error": f"no such path {self.path}"})

    def do_DELETE(self):
        if not self.handle_app("DELETE"):
            self.send_json(404, {"error": f"no such path {self.path}"})

    def handle_sync_request(self):
        if self.node.offline:
            # Behave like a device with Wi-Fi off.
            self.send_json(503, {"error": "this device is offline (offline switch)"})
            return
        body = self.read_body()
        if body is None:
            return
        db = self.node.open_db()
        try:
            status, answer, event = handle_sync(db, self.path, body)
        finally:
            db.close()
        if event is not None:
            kind = event.pop("kind")
            # Syncs with nothing new happen every few seconds: only log the ones that did something.
            interesting = (kind == "refused"
                           or (kind == "pull" and event.get("sent"))
                           or (kind == "push" and (event.get("received") or event.get("stale")
                                                   or event.get("cleaned"))))
            if interesting:
                self.node.events.add(kind, **event)
            peer_site = event.get("peer")
            reply_port = self.headers.get(PORT_HEADER)
            if peer_site and reply_port and reply_port.isdigit():
                self.node.note_incoming(peer_site, f"{self.client_address[0]}:{reply_port}")
            if kind == "push" and event.get("new"):
                self.node.poke()  # pass the news on to the other peers right away
        if isinstance(answer, bytes):
            self.send_body(status, answer)
        else:
            self.send_json(status, answer)

    def handle_app(self, method):
        return False  # app.py overrides this

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > MAX_BODY_BYTES:
            self.send_json(413, {"error": f"body must be at most {MAX_BODY_BYTES} bytes"})
            return None
        return self.rfile.read(length)

    def read_json(self):
        body = self.read_body()
        if body is None:
            return None
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            self.send_json(400, {"error": "expected JSON"})
            return None
        if not isinstance(data, dict):
            self.send_json(400, {"error": "expected a JSON object"})
            return None
        return data

    def send_json(self, status, message):
        self.send_body(status, json.dumps(message).encode("utf-8"))

    def send_body(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # quiet terminal; events go to node.events


class Node:
    """One device: its database file, server, peers, sync loop and events."""

    def __init__(self, db_path, host="0.0.0.0", port=DEFAULT_PORT, handler=Handler,
                 peers=(), discover=False, interval=SYNC_INTERVAL_S):
        self.db_path = db_path
        self.events = Events()
        self.interval = interval
        self.offline = False
        self.peers = {}  # site -> Peer
        self.manual = list(peers)  # addresses given by hand, until we know their site
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.discover = discover
        self.discovery = None
        self.deleted_here = []  # note ids deleted through this device's app (app.py)
        db = MeshDB(db_path)
        self.site_id = db.site_id
        self.name = db.setting("name", default_device_name())
        db.close()
        # Each request gets its own MeshDB: SQLite connections can't be shared across
        # threads, and the file's write lock keeps concurrent requests in order.
        handler_class = type("BoundHandler", (handler,), {"node": self})
        self.server = ThreadingHTTPServer((host, port), handler_class)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]

    def open_db(self):
        return MeshDB(self.db_path)

    # --- running ----------------------------------------------------------------------

    def start(self, sync_loop=True):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        if self.discover:
            self.discovery = Discovery(self.site_id, self.port, self.note_discovered, self.note_lost,
                                       name=self.name)
            try:
                self.discovery.start()
                self.events.add("discovery", text="looking for devices on the local network (mDNS)")
            except OSError as error:
                self.discovery = None
                self.events.add("error", text=f"mDNS unavailable ({error}); use --peer HOST:PORT")
        if sync_loop:
            threading.Thread(target=self.loop, daemon=True).start()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        if self.discovery is not None:
            self.discovery.stop()
        self.server.shutdown()
        self.server.server_close()

    def poke(self):
        """Sync with every peer now instead of at the next interval."""
        with self.lock:
            for peer in self.peers.values():
                if peer.state != "unreachable":
                    peer.next_try = 0.0
        self.wake.set()

    def set_offline(self, offline):
        self.offline = offline
        self.events.add("offline" if offline else "online",
                        text="offline switch on: not syncing" if offline else "back online")
        if not offline:
            with self.lock:
                for peer in self.peers.values():
                    peer.next_try = 0.0
                    peer.failures = 0
            self.wake.set()

    # --- peers ------------------------------------------------------------------------

    def note_discovered(self, site, addresses, name=""):
        with self.lock:
            peer = self.peers.get(site)
            if peer is None:
                self.peers[site] = Peer(site, addresses, "mdns", name)
                is_new = True
            else:
                peer.add_addresses(addresses)
                peer.name = name or peer.name
                is_new = False
        if is_new:
            self.events.add("peer", peer=site, text=f"found by mDNS at {', '.join(addresses)}")
            self.wake.set()

    def note_lost(self, site):
        self.events.add("peer", peer=site, text="stopped advertising (left the network)")

    def note_incoming(self, site, address):
        if site == self.site_id:
            return
        with self.lock:
            peer = self.peers.get(site)
            if peer is None:
                self.peers[site] = Peer(site, [address], "incoming")
                is_new = True
            else:
                peer.add_addresses([address])
                is_new = False
                if peer.state in ("offline", "unreachable"):
                    # It just reached us, so it's back: try it now instead of after the backoff.
                    peer.state = "ok"
                    peer.failures = 0
                    peer.next_try = 0.0
                    self.wake.set()
        if is_new:
            self.events.add("peer", peer=site, text=f"synced with us from {address}")

    def resolve_manual_peers(self):
        """Ask each hand-given address for its site id."""
        still_unknown = []
        for address in self.manual:
            try:
                answer = hello(address, timeout=2)
            except SyncError:
                still_unknown.append(address)
                continue
            site = answer.get("site")
            if site == self.site_id or not isinstance(site, str):
                continue  # that's us
            with self.lock:
                peer = self.peers.get(site)
                if peer is None:
                    peer = Peer(site, [address], "manual", str(answer.get("name", "")))
                    self.peers[site] = peer
                else:
                    peer.addresses.insert(0, address)
                    peer.name = peer.name or str(answer.get("name", ""))
                peer.working_address = address
            self.events.add("peer", peer=site, text=f"given by hand at {address}")
        self.manual = still_unknown

    # --- the sync loop ----------------------------------------------------------------

    def loop(self):
        db = MeshDB(self.db_path)  # this thread's own connection
        try:
            while not self.stopping.is_set():
                if not self.offline:
                    if self.manual:
                        self.resolve_manual_peers()
                    now = time.monotonic()
                    with self.lock:
                        due = [peer for peer in self.peers.values() if peer.next_try <= now]
                    for peer in due:
                        if self.offline or self.stopping.is_set():
                            break
                        self.sync_peer(db, peer)
                self.wake.wait(timeout=self.interval / 4)
                self.wake.clear()
        finally:
            db.close()

    def sync_peer(self, db, peer):
        addresses = list(peer.addresses)
        if peer.working_address in addresses:
            addresses.remove(peer.working_address)
            addresses.insert(0, peer.working_address)
        last_error = "no address"
        for address in addresses:
            if address != peer.working_address:
                # Check that this address is really that device (127.0.0.1 might be us).
                try:
                    answer = hello(address, timeout=2)
                    if answer.get("site") != peer.site:
                        continue
                    peer.name = str(answer.get("name") or peer.name)
                except SyncError as error:
                    last_error = str(error)
                    continue
            try:
                result = sync_with_peer(db, address, timeout=5, my_port=self.port)
            except SyncError as error:
                last_error = str(error)
                if "could not reach" in last_error:
                    continue  # try the next address
                if "is offline" in last_error:
                    self.sync_failed(peer, "offline", "offline switch on")
                    return
                self.sync_failed(peer, "refused", last_error)
                return
            peer.working_address = address
            peer.state = "ok"
            peer.failures = 0
            peer.last_error = ""
            peer.last_sync = time.time()
            peer.next_try = time.monotonic() + self.interval
            peer.last_result = result._asdict()
            peer.last_digest = result.peer_digest
            if result.changes_sent or result.changes_received or result.dropped_for_deleted:
                self.events.add(
                    "sync", peer=peer.site, got=result.pulled_new, sent=result.pushed_new,
                    dropped=result.dropped_for_deleted, removed_own=result.removed_own,
                    ms=round(result.elapsed_ms, 1),
                    bytes=result.bytes_sent + result.bytes_received,
                )
            return
        self.sync_failed(peer, "unreachable", last_error)

    def sync_failed(self, peer, state, error):
        was = peer.state
        peer.state = state
        peer.last_error = error
        peer.failures += 1
        peer.next_try = time.monotonic() + min(MAX_BACKOFF_S, 2 ** peer.failures)
        if was != state:
            kind = "offline" if state == "offline" else "error"
            self.events.add(kind, peer=peer.site, text=error)

    # --- status for the dashboard and CLI ---------------------------------------------

    def status(self):
        db = self.open_db()
        try:
            tables = {}
            for table in db.tables:
                tables[table] = len(db.rows(table))
            digest = db.digest()
            info = {
                "site": db.site_id,
                "name": self.name,
                "port": self.port,
                "offline": self.offline,
                "discovery": self.discovery is not None,
                "digest": digest,
                "tables": tables,
                "log_entries": len(db.changes()),
                "tombstones": db.tombstone_count(),
                "seen": db.seen(),
                "known_devices": sorted(db.known()),
            }
        finally:
            db.close()
        with self.lock:
            peers = []
            for peer in self.peers.values():
                entry = peer.as_dict()
                entry["same_data"] = bool(peer.last_digest) and peer.last_digest == digest
                peers.append(entry)
        info["peers"] = sorted(peers, key=lambda entry: entry["name"].lower())
        return info

    def device_names(self):
        """site -> display name, for every device we have a name for."""
        names = {self.site_id: self.name}
        with self.lock:
            for peer in self.peers.values():
                if peer.name:
                    names[peer.site] = peer.name
        return names
