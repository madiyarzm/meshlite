"""Glue: one running device. An HTTP server for the sync protocol (and, from app.py, the web
app), plus an event list the dashboard reads."""

import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .db import MeshDB
from .net import DEFAULT_PORT, MAX_BODY_BYTES, handle_sync

MAX_EVENTS = 500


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


class Handler(BaseHTTPRequestHandler):
    """Routes /sync/* to the protocol. Subclasses (app.py) add more routes."""

    node = None  # set by make_server

    def do_GET(self):
        if self.path == "/sync/hello":
            db = self.node.open_db()
            try:
                self.send_json(200, {"site": db.site_id, "digest": db.digest()})
            finally:
                db.close()
            return
        if not self.handle_app("GET"):
            self.send_json(404, {"error": f"no such path {self.path}"})

    def do_POST(self):
        if self.path.startswith("/sync/"):
            body = self.read_body()
            if body is None:
                return
            db = self.node.open_db()
            try:
                status, answer, event = handle_sync(db, self.path, body)
            finally:
                db.close()
            if event is not None:
                self.node.events.add(event.pop("kind"), **event)
            if isinstance(answer, bytes):
                self.send_body(status, answer)
            else:
                self.send_json(status, answer)
            return
        if not self.handle_app("POST"):
            self.send_json(404, {"error": f"no such path {self.path}"})

    def do_DELETE(self):
        if not self.handle_app("DELETE"):
            self.send_json(404, {"error": f"no such path {self.path}"})

    def handle_app(self, method):
        return False  # app.py overrides this

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > MAX_BODY_BYTES:
            self.send_json(413, {"error": f"body must be at most {MAX_BODY_BYTES} bytes"})
            return None
        return self.rfile.read(length)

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
    """One device: its database file, its server and its events."""

    def __init__(self, db_path, host="0.0.0.0", port=DEFAULT_PORT, handler=Handler):
        self.db_path = db_path
        self.events = Events()
        # Each request gets its own MeshDB: SQLite connections can't be shared across
        # threads, and the file's write lock keeps concurrent requests in order.
        handler_class = type("BoundHandler", (handler,), {"node": self})
        self.server = ThreadingHTTPServer((host, port), handler_class)
        self.port = self.server.server_address[1]

    def open_db(self):
        return MeshDB(self.db_path)

    def start(self):
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        return thread

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
