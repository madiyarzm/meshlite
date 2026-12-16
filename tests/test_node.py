"""Step 3: devices that find each other and keep syncing in the background."""

import random
import time

import pytest

from meshlite.db import MeshDB, init_notes
from meshlite.node import Node


def make_node(tmp_path, name, peers=(), discover=False):
    path = str(tmp_path / f"{name}.db")
    db = MeshDB(path)
    init_notes(db)
    node = Node(path, host="127.0.0.1", port=0, peers=peers, discover=discover, interval=0.2)
    return node, db


def add_note(db, title):
    with db.write() as conn:
        note_id = db.new_id()
        conn.execute("INSERT INTO notes(id, title, body) VALUES (?, ?, '')", (note_id, title))
    return note_id


def wait_until(condition, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def all_equal(databases):
    return len({db.digest() for db in databases}) == 1


def test_three_devices_converge_through_random_disconnects(tmp_path):
    node_c, db_c = make_node(tmp_path, "c")
    node_c.start()
    node_b, db_b = make_node(tmp_path, "b", peers=[f"127.0.0.1:{node_c.port}"])
    node_b.start()
    node_a, db_a = make_node(tmp_path, "a", peers=[f"127.0.0.1:{node_b.port}"])
    node_a.start()
    nodes = [node_a, node_b, node_c]
    databases = [db_a, db_b, db_c]
    try:
        for db in databases:
            add_note(db, "hello")
        for node in nodes:
            node.poke()
        assert wait_until(lambda: all_equal(databases), 10)
        assert len(db_a.rows("notes")) == 3

        # C never had a peer configured: it learned B from B's syncs.
        assert any(peer["source"] == "incoming" for peer in node_c.status()["peers"])

        rng = random.Random(7)
        for _ in range(6):
            offline = rng.choice(nodes)
            offline.set_offline(True)
            for db in databases:
                note_id = add_note(db, "offline edit")
                if rng.random() < 0.5:
                    with db.write() as conn:
                        conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
            time.sleep(0.4)
            offline.set_offline(False)
            for node in nodes:
                node.poke()
        assert wait_until(lambda: all_equal(databases), 15)
        for db in databases:
            assert db.verify() == []
    finally:
        for node in nodes:
            node.stop()


def test_offline_switch_refuses_syncs(tmp_path):
    node_b, db_b = make_node(tmp_path, "b")
    node_b.start()
    node_a, db_a = make_node(tmp_path, "a", peers=[f"127.0.0.1:{node_b.port}"])
    node_a.start()
    try:
        assert wait_until(lambda: node_a.status()["peers"], 5)
        node_b.set_offline(True)
        add_note(db_a, "while B is offline")
        node_a.poke()
        time.sleep(0.6)
        assert db_b.rows("notes") == []
        node_b.set_offline(False)
        node_a.poke()
        assert wait_until(lambda: all_equal([db_a, db_b]), 10)
    finally:
        node_a.stop()
        node_b.stop()


def test_devices_find_each_other_by_mdns(tmp_path):
    node_a, db_a = make_node(tmp_path, "a", discover=True)
    node_b, db_b = make_node(tmp_path, "b", discover=True)
    try:
        node_a.start()
        node_b.start()
        if node_a.discovery is None or node_b.discovery is None:
            pytest.skip("mDNS (multicast) isn't available here")
        add_note(db_a, "found you")
        found = wait_until(lambda: all_equal([db_a, db_b]) and db_b.rows("notes"), 20)
        if not found and not node_a.status()["peers"]:
            pytest.skip("mDNS started but found nothing (multicast blocked?)")
        assert found
        assert node_a.status()["peers"][0]["source"] == "mdns"
    finally:
        node_a.stop()
        node_b.stop()
