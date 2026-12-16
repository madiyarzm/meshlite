"""Two "laptops" on localhost: each has its own database file and server."""

import shutil
import threading

import pytest

from meshlite.db import Change, MeshDB, init_notes
from meshlite.net import SyncError, decode_changes, encode_changes, make_server, sync_with_peer


def start_laptop(tmp_path, name):
    path = str(tmp_path / f"{name}.db")
    db = MeshDB(path)
    init_notes(db)
    server = make_server(path, host="127.0.0.1", port=0)  # port 0: any free port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = f"127.0.0.1:{server.server_address[1]}"
    return db, server, address


def add_note(db, note_id, title, body):
    with db.write() as conn:
        conn.execute("INSERT INTO notes(id, title, body) VALUES (?, ?, ?)", (note_id, title, body))


def edit_note(db, note_id, column, value):
    with db.write() as conn:
        conn.execute(f"UPDATE notes SET {column} = ? WHERE id = ?", (value, note_id))


def test_wire_format_round_trip():
    changes = [
        Change("notes", "n1", "title", "text", "000001700000000.000000." + "a" * 16),
        Change("notes", "n1", "body", b"\x00\x01", "000001700000000.000001." + "a" * 16),
        Change("notes", "n2", "body", None, "000001700000000.000002." + "a" * 16),
        Change("notes", "n3", "body", 2.5, "000001700000000.000003." + "a" * 16),
    ]
    site, decoded = decode_changes(encode_changes("a" * 16, changes))
    assert site == "a" * 16
    assert decoded == changes


def test_two_laptops_edit_offline_then_sync(tmp_path):
    laptop_a, server_a, address_a = start_laptop(tmp_path, "a")
    laptop_b, server_b, address_b = start_laptop(tmp_path, "b")
    try:
        # Both start from the same note.
        add_note(laptop_a, "groceries", "Groceries", "milk")
        sync_with_peer(laptop_a, address_b)
        assert laptop_b.rows("notes") == laptop_a.rows("notes")

        # Offline: both edit, one of them the same column.
        edit_note(laptop_a, "groceries", "body", "milk, eggs")
        add_note(laptop_a, "todo", "To do", "call home")
        edit_note(laptop_b, "groceries", "title", "Groceries (Sat)")
        add_note(laptop_b, "ideas", "Ideas", "sync over Wi-Fi")

        # Reconnect: one sync from B does both directions.
        result = sync_with_peer(laptop_b, address_a)
        assert result.pulled_new > 0 and result.pushed_new > 0
        assert result.bytes_sent > 0 and result.bytes_received > 0
        assert laptop_a.digest("notes") == laptop_b.digest("notes")
        assert laptop_a.rows("notes") == [
            ("groceries", "Groceries (Sat)", "milk, eggs"),
            ("ideas", "Ideas", "sync over Wi-Fi"),
            ("todo", "To do", "call home"),
        ]

        # A second sync has nothing new.
        again = sync_with_peer(laptop_a, address_b)
        assert again.pulled_new == 0 and again.pushed_new == 0
    finally:
        server_a.shutdown()
        server_b.shutdown()


def test_a_copied_database_file_is_refused(tmp_path):
    laptop_a, server_a, address_a = start_laptop(tmp_path, "a")
    try:
        laptop_a.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # put everything in a.db
        shutil.copy(tmp_path / "a.db", tmp_path / "copy.db")
        copy = MeshDB(str(tmp_path / "copy.db"))
        with pytest.raises(SyncError, match="same site id"):
            sync_with_peer(copy, address_a)
    finally:
        server_a.shutdown()


def test_unreachable_peer_gives_a_clear_error(tmp_path):
    laptop_a, server_a, address_a = start_laptop(tmp_path, "a")
    server_a.shutdown()
    server_a.server_close()
    with pytest.raises(SyncError, match="could not reach"):
        sync_with_peer(laptop_a, address_a, timeout=2)
