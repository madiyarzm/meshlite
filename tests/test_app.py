"""Step 4: the notes app's HTTP API and pages, and two app servers syncing."""

import json
import time
import urllib.error
import urllib.request

from meshlite.app import make_app


def start_app(tmp_path, name, peers=()):
    node = make_app(str(tmp_path / f"{name}.db"), host="127.0.0.1", port=0, peers=peers,
                    interval=0.2)
    node.start()
    return node


def call(node, method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{node.port}{path}", data=data,
                                     method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def call_json(node, method, path, body=None):
    status, raw = call(node, method, path, body)
    return status, json.loads(raw)


def wait_until(condition, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def test_create_edit_delete_through_the_api(tmp_path):
    node = start_app(tmp_path, "a")
    try:
        status, created = call_json(node, "POST", "/api/notes", {"title": "Groceries", "body": "milk"})
        assert status == 200
        note_id = created["id"]
        assert note_id.startswith(node.site_id)

        status, _ = call_json(node, "POST", f"/api/notes/{note_id}", {"body": "milk, eggs"})
        assert status == 200
        _, listing = call_json(node, "GET", "/api/notes")
        [note] = listing["notes"]
        assert note["title"] == "Groceries" and note["body"] == "milk, eggs"
        assert note["changed_here"] and note["changed_by"] == node.site_id

        status, _ = call_json(node, "DELETE", f"/api/notes/{note_id}")
        assert status == 200
        assert call_json(node, "GET", "/api/notes")[1]["notes"] == []
        # Editing a note that is gone says so.
        status, answer = call_json(node, "POST", f"/api/notes/{note_id}", {"body": "late"})
        assert status == 404 and "deleted" in answer["error"]
    finally:
        node.stop()


def test_bad_requests_are_refused(tmp_path):
    node = start_app(tmp_path, "a")
    try:
        assert call(node, "POST", "/api/notes", {"title": 5})[0] == 400
        assert call(node, "POST", "/api/notes", ["not", "an", "object"])[0] == 400
        assert call(node, "GET", "/no/such/page")[0] == 404
    finally:
        node.stop()


def test_pages_are_served(tmp_path):
    node = start_app(tmp_path, "a")
    try:
        for path, text in [("/", b"meshlite notes"), ("/studio", b"meshlite Studio"),
                           ("/studio.css", b"--accent"), ("/studio.js", b"SimulatorView")]:
            status, body = call(node, "GET", path)
            assert status == 200 and text in body
        assert call(node, "GET", "/dashboard")[0] in (200, 302)  # old link: now Studio
        status, info = call_json(node, "GET", "/api/node")
        assert info["site"] == node.site_id and info["tables"] == {"notes": 0}
    finally:
        node.stop()


def test_a_note_made_in_one_app_shows_up_in_the_other(tmp_path):
    node_b = start_app(tmp_path, "b")
    node_a = start_app(tmp_path, "a", peers=[f"127.0.0.1:{node_b.port}"])
    try:
        _, created = call_json(node_a, "POST", "/api/notes", {"title": "From A", "body": ""})

        def b_has_it():
            notes = call_json(node_b, "GET", "/api/notes")[1]["notes"]
            return [note["id"] for note in notes] == [created["id"]]

        assert wait_until(b_has_it, 10)
        [note] = call_json(node_b, "GET", "/api/notes")[1]["notes"]
        assert not note["changed_here"] and note["changed_by"] == node_a.site_id

        # The offline switch stops it.
        call_json(node_b, "POST", "/api/offline", {"offline": True})
        call_json(node_a, "POST", "/api/notes", {"title": "While B is offline", "body": ""})
        time.sleep(0.8)
        assert len(call_json(node_b, "GET", "/api/notes")[1]["notes"]) == 1
        call_json(node_b, "POST", "/api/offline", {"offline": False})
        assert wait_until(lambda: len(call_json(node_b, "GET", "/api/notes")[1]["notes"]) == 2, 10)

        # A's Studio data says B has the same data.
        def same():
            peers = call_json(node_a, "GET", "/api/node")[1]["peers"]
            return peers and peers[0]["same_data"]

        assert wait_until(same, 10)
    finally:
        node_a.stop()
        node_b.stop()


def test_studio_api_browses_and_edits_any_table(tmp_path):
    node = start_app(tmp_path, "a")
    try:
        _, tables = call_json(node, "GET", "/api/tables")
        assert tables["tables"] == [{"name": "notes", "pk": "id", "columns": ["title", "body"], "rows": 0}]

        status, created = call_json(node, "POST", "/api/tables/notes/rows", {"values": {"title": "From Studio"}})
        assert status == 200
        row_id = created["id"]
        status, _ = call_json(node, "POST", f"/api/tables/notes/rows/{row_id}", {"values": {"body": "edited"}})
        assert status == 200
        _, rows = call_json(node, "GET", "/api/tables/notes/rows")
        [row] = rows["rows"]
        assert row["values"] == {"title": "From Studio", "body": "edited"}
        assert row["changed"]["body"]["here"] and row["changed"]["body"]["by"] == node.site_id

        # Unknown columns and tables are refused; values must be plain.
        assert call(node, "POST", f"/api/tables/notes/rows/{row_id}", {"values": {"nope": 1}})[0] == 400
        assert call(node, "POST", f"/api/tables/notes/rows/{row_id}", {"values": {"body": [1]}})[0] == 400
        assert call(node, "GET", "/api/tables/secrets/rows")[0] == 404

        _, log = call_json(node, "GET", "/api/changes")
        assert {entry["column"] for entry in log["changes"]} == {"title", "body"}

        assert call(node, "DELETE", f"/api/tables/notes/rows/{row_id}")[0] == 200
        _, rows = call_json(node, "GET", "/api/tables/notes/rows")
        assert rows["rows"] == [] and rows["deleted"][row_id]["here"]
        _, log = call_json(node, "GET", "/api/changes")
        assert log["changes"][0]["deleted"]
    finally:
        node.stop()
