"""The demo notes app: a small web app on top of the library, served by `meshlite serve`.

It uses only what any app developer would: db.write(), db.new_id(), db.rows() and
db.row_versions(). The node (node.py) does the syncing.

    GET    /                  the notes app
    GET    /studio            meshlite Studio: data, sync, change log (studio.py has its API)
    GET    /api/notes         every note, with which device changed it last
    POST   /api/notes         {title, body} -> {id}
    POST   /api/notes/ID      {title?, body?}
    DELETE /api/notes/ID
"""

from pathlib import Path

from .db import MeshDB, init_notes
from .hlc import parse_hlc
from . import studio
from .node import Handler, Node

WEB_DIR = Path(__file__).parent / "web"
PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/studio": ("studio.html", "text/html; charset=utf-8"),
    "/studio.css": ("studio.css", "text/css; charset=utf-8"),
    "/studio.js": ("studio.js", "text/javascript; charset=utf-8"),
}
MAX_TEXT = 200_000  # characters per title or body


class AppHandler(Handler):
    def handle_app(self, method):
        path = self.path.split("?", 1)[0]
        if method == "GET" and path in PAGES:
            name, content_type = PAGES[path]
            self.send_body(200, (WEB_DIR / name).read_bytes(), content_type)
            return True
        if method == "GET" and path == "/dashboard":
            # The dashboard became Studio's Sync view.
            self.send_response(302)
            self.send_header("Location", "/studio#sync")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if studio.handle(self, method):
            return True
        if path == "/api/notes":
            if method == "GET":
                self.list_notes()
                return True
            if method == "POST":
                self.create_note()
                return True
        if path.startswith("/api/notes/"):
            note_id = path[len("/api/notes/"):]
            if method == "POST":
                self.update_note(note_id)
                return True
            if method == "DELETE":
                self.delete_note(note_id)
                return True
        return False

    def list_notes(self):
        db = self.node.open_db()
        try:
            versions = db.row_versions("notes")
            names = self.node.device_names()
            notes = []
            for note_id, title, body in db.rows("notes"):
                hlc = versions.get(note_id)
                changed_at = None
                changed_by = None
                if hlc is not None:
                    changed_at, _, changed_by = parse_hlc(hlc)
                notes.append({
                    "id": note_id,
                    "title": title or "",
                    "body": body or "",
                    "changed_at": changed_at,  # ms since 1970, by the changing device's clock
                    "changed_by": changed_by,
                    "changed_by_name": names.get(changed_by, (changed_by or "")[:6]),
                    "changed_here": changed_by == db.site_id,
                })
            notes.sort(key=lambda note: note["changed_at"] or 0, reverse=True)
            deleted = {}
            # Deleted through this app: remembered here, since the delete's marker in the log
            # can be cleaned up within moments once every device has it.
            for note_id in self.node.deleted_here:
                deleted[note_id] = {"by": db.site_id, "at": None, "by_name": names[db.site_id],
                                    "here": True}
            for note_id, hlc in db.deleted_rows("notes").items():
                deleted_at, _, deleted_by = parse_hlc(hlc)
                deleted[note_id] = {"by": deleted_by, "at": deleted_at,
                                    "by_name": names.get(deleted_by, deleted_by[:6]),
                                    "here": deleted_by == db.site_id}
            self.send_json(200, {"site": db.site_id, "digest": db.digest(), "notes": notes,
                                 "deleted": deleted})
        finally:
            db.close()

    def read_fields(self):
        """The title/body fields of the request, checked. None if the request was answered."""
        body = self.read_json()
        if body is None:
            return None
        fields = {}
        for name in ("title", "body"):
            if name in body:
                value = body[name]
                if not isinstance(value, str) or len(value) > MAX_TEXT:
                    self.send_json(400, {"error": f"{name} must be text, at most {MAX_TEXT} characters"})
                    return None
                fields[name] = value
        return fields

    def create_note(self):
        fields = self.read_fields()
        if fields is None:
            return
        db = self.node.open_db()
        try:
            with db.write() as conn:
                note_id = db.new_id()
                conn.execute("INSERT INTO notes(id, title, body) VALUES (?, ?, ?)",
                             (note_id, fields.get("title", ""), fields.get("body", "")))
        finally:
            db.close()
        self.changed("added a note")
        self.send_json(200, {"id": note_id})

    def update_note(self, note_id):
        fields = self.read_fields()
        if fields is None:
            return
        db = self.node.open_db()
        try:
            with db.write() as conn:
                exists = conn.execute("SELECT 1 FROM notes WHERE id = ?", (note_id,)).fetchone()
                if exists is not None:
                    for name, value in fields.items():
                        # Column names come from the fixed list in read_fields, not the request.
                        conn.execute(f"UPDATE notes SET {name} = ? WHERE id = ?", (value, note_id))
        finally:
            db.close()
        if exists is None:
            self.send_json(404, {"error": "This note was deleted on another device."})
            return
        self.changed("edited a note")
        self.send_json(200, {"ok": True})

    def delete_note(self, note_id):
        db = self.node.open_db()
        try:
            with db.write() as conn:
                conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
        finally:
            db.close()
        self.node.deleted_here.append(note_id)
        del self.node.deleted_here[:-100]  # only the recent ones matter to an open page
        self.changed("deleted a note")
        self.send_json(200, {"ok": True})

    def changed(self, text):
        self.node.events.add("local", text=text)
        self.node.poke()  # sync with peers now rather than at the next interval


def make_app(db_path, **node_options):
    """A Node serving the notes app. The database gets the notes table if it lacks one."""
    db = MeshDB(db_path)
    if "notes" not in db.tables:
        init_notes(db)
    db.close()
    return Node(db_path, handler=AppHandler, **node_options)
