"""Devices on localhost: each has its own database file and server."""

import shutil

import pytest

from meshlite.db import Change, Message, MeshDB, init_notes
from meshlite.net import SyncError, decode_message, encode_message, sync_with_peer
from meshlite.node import Node

SITE = "a" * 16


def start_laptop(tmp_path, name):
    path = str(tmp_path / f"{name}.db")
    db = MeshDB(path)
    init_notes(db)
    node = Node(path, host="127.0.0.1", port=0)  # port 0: any free port
    node.start()
    return db, node, f"127.0.0.1:{node.port}"


def add_note(db, title, body):
    with db.write() as conn:
        note_id = db.new_id()
        conn.execute("INSERT INTO notes(id, title, body) VALUES (?, ?, ?)", (note_id, title, body))
    return note_id


def edit_note(db, note_id, column, value):
    with db.write() as conn:
        conn.execute(f"UPDATE notes SET {column} = ? WHERE id = ?", (value, note_id))


def test_wire_format_round_trip():
    hlc = "001700000000000.000000." + SITE
    message = Message(
        site=SITE,
        seen={SITE: hlc},
        known={"b" * 16: {SITE: hlc}, "c" * 16: {}},
        changes=(
            Change("notes", "n1", "title", "text", hlc),
            Change("notes", "n1", "body", b"\x00\x01", hlc),
            Change("notes", "n2", "body", None, hlc),
            Change("notes", "n3", "body", 2.5, hlc),
            Change("notes", "n4", "#deleted", None, hlc),
        ),
        for_site="b" * 16,
        based_on={},
    )
    assert decode_message(encode_message(message)) == message


def test_two_laptops_edit_offline_then_sync(tmp_path):
    laptop_a, node_a, address_a = start_laptop(tmp_path, "a")
    laptop_b, node_b, address_b = start_laptop(tmp_path, "b")
    try:
        groceries = add_note(laptop_a, "Groceries", "milk")
        sync_with_peer(laptop_a, address_b)
        assert laptop_b.rows("notes") == laptop_a.rows("notes")

        # Offline: both edit, one of them the same note.
        edit_note(laptop_a, groceries, "body", "milk, eggs")
        todo = add_note(laptop_a, "To do", "call home")
        edit_note(laptop_b, groceries, "title", "Groceries (Sat)")
        ideas = add_note(laptop_b, "Ideas", "sync over Wi-Fi")

        result = sync_with_peer(laptop_b, address_a)
        assert result.pulled_new == 3 and result.pushed_new == 3
        assert laptop_a.digest() == laptop_b.digest()
        assert sorted(laptop_a.rows("notes")) == sorted([
            (groceries, "Groceries (Sat)", "milk, eggs"),
            (ideas, "Ideas", "sync over Wi-Fi"),
            (todo, "To do", "call home"),
        ])

        # Nothing new: no changes travel, only the two summaries.
        again = sync_with_peer(laptop_a, address_b)
        assert again.changes_sent == 0 and again.changes_received == 0

        # A delete reaches the other laptop.
        with laptop_a.write() as conn:
            conn.execute("DELETE FROM notes WHERE id = ?", (todo,))
        sync_with_peer(laptop_a, address_b)
        assert todo not in [row[0] for row in laptop_b.rows("notes")]
        events = [event["kind"] for event in node_b.events.after(0)]
        assert "push" in events  # pulls that sent nothing aren't logged
    finally:
        node_a.stop()
        node_b.stop()


def test_a_copied_database_file_is_refused(tmp_path):
    laptop_a, node_a, address_a = start_laptop(tmp_path, "a")
    try:
        laptop_a.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # put everything in a.db
        shutil.copy(tmp_path / "a.db", tmp_path / "copy.db")
        copy = MeshDB(str(tmp_path / "copy.db"))
        with pytest.raises(SyncError, match="same site id"):
            sync_with_peer(copy, address_a)
    finally:
        node_a.stop()


def test_unreachable_peer_gives_a_clear_error(tmp_path):
    laptop_a, node_a, address_a = start_laptop(tmp_path, "a")
    node_a.stop()
    with pytest.raises(SyncError, match="could not reach"):
        sync_with_peer(laptop_a, address_a, timeout=2)
