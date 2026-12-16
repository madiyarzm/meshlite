"""Step 2: deletes, ids, several tables, the summary-based sync protocol, tombstone cleanup."""

import sqlite3

import pytest

from meshlite.db import DELETED, MergeError, MeshDB, init_notes
from meshlite.hlc import parse_hlc

START_MS = 1_700_000_000_000


class FakeClock:
    def __init__(self, start_ms=START_MS):
        self.time_ms = start_ms

    def __call__(self):
        return self.time_ms

    def advance(self, ms):
        self.time_ms += ms


def make_device(path=":memory:", start_ms=START_MS):
    clock = FakeClock(start_ms)
    db = MeshDB(path, now_ms=clock)
    init_notes(db)
    return db, clock


def add_note(db, title, body=""):
    with db.write() as conn:
        note_id = db.new_id()
        conn.execute("INSERT INTO notes(id, title, body) VALUES (?, ?, ?)", (note_id, title, body))
    return note_id


def edit(db, note_id, column, value):
    with db.write() as conn:
        conn.execute(f"UPDATE notes SET {column} = ? WHERE id = ?", (value, note_id))


def delete(db, note_id):
    with db.write() as conn:
        conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))


def sync(first, second):
    """One full exchange, the way the network code does it. Returns the two batches."""
    pulled = second.batch_for(first.summary())
    first.receive(pulled)
    pushed = first.batch_for(pulled)
    second.receive(pushed)
    return pulled, pushed


def tombstone_count(db):
    count = 0
    for change in db.changes():
        if change.col == DELETED:
            count += 1
    return count


# ------------------------------------------------------------------------------------
# Deletes
# ------------------------------------------------------------------------------------


def test_delete_reaches_every_device_and_never_comes_back():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    note_id = add_note(laptop_a, "Groceries", "milk")
    sync(laptop_a, laptop_b)

    # Offline: B edits the note, A deletes it.
    edit(laptop_b, note_id, "body", "milk, eggs")
    delete(laptop_a, note_id)
    sync(laptop_a, laptop_b)
    assert laptop_a.rows("notes") == []
    assert laptop_b.rows("notes") == []

    # B's older edit, sent again by any route, doesn't bring the row back.
    sync(laptop_b, laptop_a)
    assert laptop_a.rows("notes") == [] and laptop_b.rows("notes") == []
    for db in (laptop_a, laptop_b):
        assert db.verify() == []


@pytest.mark.parametrize("delete_first", [True, False])
def test_delete_wins_over_a_concurrent_edit_in_either_order(delete_first):
    origin, _ = make_device()
    note_id = add_note(origin, "Note", "text")
    editor, editor_clock = make_device()
    deleter, _ = make_device()
    editor.merge(origin.changes())
    deleter.merge(origin.changes())

    delete(deleter, note_id)
    editor_clock.advance(10_000)  # the edit is later in time, and still loses
    edit(editor, note_id, "title", "edited after the delete")

    reader, _ = make_device()
    batches = [deleter.changes(), editor.changes()]
    if not delete_first:
        batches.reverse()
    for batch in batches:
        reader.merge(batch)
    assert reader.rows("notes") == []
    assert reader.verify() == []


def test_reusing_a_deleted_id_is_refused():
    db, _ = make_device()
    note_id = add_note(db, "Note")
    delete(db, note_id)
    with pytest.raises(sqlite3.IntegrityError, match="deleted"):
        with db.write() as conn:
            conn.execute("INSERT INTO notes(id, title) VALUES (?, 'back again')", (note_id,))
    assert db.rows("notes") == []


def test_delete_removes_the_rows_column_entries_from_the_log():
    db, _ = make_device()
    note_id = add_note(db, "Note", "text")
    delete(db, note_id)
    entries = [(change.pk, change.col) for change in db.changes()]
    assert entries == [(note_id, DELETED)]


# ------------------------------------------------------------------------------------
# Ids, several tables, the clock
# ------------------------------------------------------------------------------------


def test_new_ids_are_unique_across_devices_and_reopening(tmp_path):
    path = str(tmp_path / "a.db")
    laptop_a, _ = make_device(path)
    laptop_b, _ = make_device()
    ids = set()
    for _ in range(50):
        ids.add(add_note(laptop_a, "a"))
        ids.add(add_note(laptop_b, "b"))
    laptop_a.close()
    reopened = MeshDB(path)
    for _ in range(50):
        ids.add(add_note(reopened, "a again"))
    assert len(ids) == 150


def test_new_id_needs_the_write_lock():
    db, _ = make_device()
    with pytest.raises(Exception, match="write"):
        db.new_id()


def test_two_tables_in_one_database_sync_independently():
    devices = []
    for _ in range(2):
        db, _ = make_device()
        with db.write() as conn:
            conn.execute("CREATE TABLE folders(id TEXT PRIMARY KEY, name TEXT, color TEXT)")
        db.track("folders")
        devices.append(db)
    laptop_a, laptop_b = devices
    with laptop_a.write() as conn:
        conn.execute("INSERT INTO folders(id, name) VALUES (?, 'Work')", (laptop_a.new_id(),))
    note_id = add_note(laptop_b, "Note")
    sync(laptop_a, laptop_b)
    assert laptop_a.rows("folders") == laptop_b.rows("folders")
    assert laptop_a.rows("notes") == laptop_b.rows("notes") == [(note_id, "Note", "")]
    assert laptop_a.digest() == laptop_b.digest()


def test_clock_never_goes_back_after_a_tombstone_removes_the_newest_entry():
    db, clock = make_device()
    note_id = add_note(db, "Note")
    clock.advance(-1_000_000)  # wall clock set far back
    delete(db, note_id)  # removes the note's entries, which held the newest timestamps
    newest_before = max(change.hlc for change in db.changes())
    add_note(db, "Next")
    for change in db.changes():
        if change.col != DELETED:
            assert change.hlc > newest_before


# ------------------------------------------------------------------------------------
# Sync protocol: summaries, missing changes only
# ------------------------------------------------------------------------------------


def test_only_missing_changes_are_sent():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    add_note(laptop_a, "one", "1")
    add_note(laptop_b, "two", "2")
    pulled, pushed = sync(laptop_a, laptop_b)
    assert len(pulled.changes) == 2  # B's note: title and body
    assert len(pushed.changes) == 2  # A's note
    pulled, pushed = sync(laptop_a, laptop_b)
    assert len(pulled.changes) == 0 and len(pushed.changes) == 0
    note_id = add_note(laptop_a, "three")
    edit(laptop_a, note_id, "body", "3")
    pulled, pushed = sync(laptop_b, laptop_a)
    assert len(pulled.changes) == 2 and len(pushed.changes) == 0


def test_changes_pass_through_a_middle_device():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    laptop_c, _ = make_device()
    add_note(laptop_a, "from A")
    sync(laptop_a, laptop_b)
    sync(laptop_b, laptop_c)  # C never talks to A
    assert laptop_c.rows("notes") == laptop_a.rows("notes")
    # C has now seen A's changes, so a later A <-> C sync sends nothing for them.
    pulled, pushed = sync(laptop_c, laptop_a)
    assert len(pulled.changes) == 0 and len(pushed.changes) == 0


def test_a_lost_reply_is_repaired_by_the_next_sync():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    add_note(laptop_b, "note")
    laptop_b.batch_for(laptop_a.summary())  # the reply never arrives
    assert laptop_a.rows("notes") == []
    sync(laptop_a, laptop_b)
    assert laptop_a.rows("notes") == laptop_b.rows("notes")


def test_a_batch_built_for_another_device_does_not_raise_what_we_have_seen():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    laptop_c, _ = make_device()
    add_note(laptop_a, "first")
    add_note(laptop_a, "second")
    sync(laptop_a, laptop_b)
    # A batch from A for B carries nothing (B has everything), but A's seen table is high.
    for_b = laptop_a.batch_for(laptop_b.summary())
    laptop_c.receive(for_b)
    # C must still ask for, and get, A's notes.
    sync(laptop_c, laptop_a)
    assert laptop_c.rows("notes") == laptop_a.rows("notes")


def test_copied_database_and_forgotten_device_are_refused(tmp_path):
    path = str(tmp_path / "a.db")
    laptop_a, _ = make_device(path)
    laptop_a.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    copy_path = str(tmp_path / "copy.db")
    with open(path, "rb") as source, open(copy_path, "wb") as target:
        target.write(source.read())
    copy = MeshDB(copy_path)
    with pytest.raises(MergeError, match="same site id"):
        copy.receive(laptop_a.batch_for(copy.summary()))

    laptop_b, _ = make_device()
    sync(laptop_a, laptop_b)
    laptop_a.forget(laptop_b.site_id)
    with pytest.raises(MergeError, match="removed"):
        laptop_a.receive(laptop_b.batch_for(laptop_a.summary()))


# ------------------------------------------------------------------------------------
# Tombstone cleanup
# ------------------------------------------------------------------------------------


def test_tombstone_is_cleaned_up_only_after_every_device_has_it():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    laptop_c, _ = make_device()
    note_id = add_note(laptop_a, "note")
    for _ in range(2):
        sync(laptop_a, laptop_b)
        sync(laptop_b, laptop_c)
    delete(laptop_a, note_id)

    # C is offline. A and B sync as often as they like: the tombstone stays, because
    # C may still hold the note and would send it back.
    for _ in range(3):
        sync(laptop_a, laptop_b)
    assert tombstone_count(laptop_a) == 1 and tombstone_count(laptop_b) == 1

    # C comes back. After the news that everyone has it travels around, it is removed.
    for _ in range(3):
        sync(laptop_b, laptop_c)
        sync(laptop_a, laptop_b)
        sync(laptop_a, laptop_c)
    for db in (laptop_a, laptop_b, laptop_c):
        assert tombstone_count(db) == 0
        assert db.rows("notes") == []
        assert db.verify() == []


def test_a_device_heard_of_only_through_another_blocks_cleanup():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    newcomer, _ = make_device()
    note_id = add_note(laptop_a, "note")
    sync(laptop_a, laptop_b)
    sync(newcomer, laptop_b)  # the newcomer gets the note from B; A has never met it
    delete(laptop_a, note_id)
    for _ in range(3):
        sync(laptop_a, laptop_b)
    # A heard of the newcomer from B, and the newcomer hasn't seen the delete yet.
    assert tombstone_count(laptop_a) == 1
    sync(newcomer, laptop_b)
    for _ in range(3):
        sync(laptop_a, laptop_b)
        sync(newcomer, laptop_b)
    assert tombstone_count(laptop_a) == 0
    assert newcomer.rows("notes") == []


def test_a_late_old_batch_does_not_bring_a_cleaned_up_row_back():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    note_id = add_note(laptop_a, "note")
    sync(laptop_a, laptop_b)
    edit(laptop_b, note_id, "body", "edited")
    old_batch_from_b = laptop_b.batch_for(laptop_a.summary())  # delayed in the network

    delete(laptop_a, note_id)
    for _ in range(3):
        sync(laptop_a, laptop_b)
    assert tombstone_count(laptop_a) == 0  # cleaned up

    result = laptop_a.receive(old_batch_from_b)  # finally arrives
    assert result.stale
    assert laptop_a.rows("notes") == []


def test_receive_reports_edits_dropped_because_the_row_was_deleted():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    note_id = add_note(laptop_a, "note")
    sync(laptop_a, laptop_b)
    edit(laptop_b, note_id, "title", "B's edit")
    delete(laptop_a, note_id)
    result = laptop_a.receive(laptop_b.batch_for(laptop_a.summary()))
    assert result.dropped_for_deleted == 1


def test_timestamps_from_one_device_only_increase():
    db, clock = make_device()
    stamps = []
    for step in range(20):
        clock.advance(-50 if step % 3 else 7)
        note_id = add_note(db, f"n{step}")
        stamps.append(parse_hlc(db.changes()[-1].hlc))
        if step % 4 == 0:
            delete(db, note_id)
    assert stamps == sorted(stamps)


def test_receive_reports_own_changed_rows_removed_by_a_delete():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    note_id = add_note(laptop_a, "note")
    sync(laptop_a, laptop_b)
    edit(laptop_b, note_id, "title", "B's edit")
    delete(laptop_a, note_id)
    # B hears about the delete: the note it changed is gone.
    result = laptop_b.receive(laptop_a.batch_for(laptop_b.summary()))
    assert result.removed_own == 1
    assert laptop_b.rows("notes") == []


def test_an_edit_the_deleter_had_seen_is_not_reported_as_lost():
    laptop_a, _ = make_device()
    laptop_b, _ = make_device()
    note_id = add_note(laptop_a, "note")
    sync(laptop_a, laptop_b)
    edit(laptop_b, note_id, "title", "B renamed it")
    for _ in range(2):
        sync(laptop_a, laptop_b)  # A sees the rename, and B hears that A has it
    delete(laptop_a, note_id)  # A deletes knowing about B's rename
    result = laptop_b.receive(laptop_a.batch_for(laptop_b.summary()))
    assert result.removed_own == 0
    assert laptop_b.rows("notes") == []
    # (With only two devices, B cleans the marker up at once: A already has it.)
