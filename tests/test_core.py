"""Tests for the core: the hybrid logical clock, the triggers and the merge rule.

The properties the design depends on are checked with hypothesis (random inputs):
merging twice changes nothing, merge order doesn't matter, random edits and syncs converge.
"""

import random
import sqlite3

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from meshlite.db import (DELETED, Change, ClockDriftError, MergeError, MeshDB, SchemaError,
                         init_notes)
from meshlite.hlc import HLCError, MAX_COUNTER, format_hlc, next_hlc, parse_hlc

SITE_A = "a" * 16
SITE_B = "b" * 16


class FakeClock:
    """A wall clock the test controls, in milliseconds."""

    def __init__(self, start_ms):
        self.time_ms = start_ms

    def __call__(self):
        return self.time_ms

    def advance(self, ms):
        self.time_ms += ms


def make_replica(start_ms=1_700_000_000_000, path=":memory:"):
    clock = FakeClock(start_ms)
    db = MeshDB(path, now_ms=clock)
    init_notes(db)
    return db, clock


def set_column(db, note_id, column, value):
    """Create the note if needed, then set one column (the way an app would edit)."""
    with db.write() as conn:
        conn.execute(
            f"INSERT INTO notes(id, {column}) VALUES (?, ?) "
            f"ON CONFLICT(id) DO UPDATE SET {column} = excluded.{column}",
            (note_id, value),
        )


def sync_pair(first, second):
    first.merge(second.changes())
    second.merge(first.changes())


def winners_from_log(db):
    """What the notes table must hold, computed from the log alone: for every cell of a row
    without a tombstone, the newest value. (Independent of db.py's own bookkeeping.)"""
    deleted = set()
    best = {}
    for change in db.changes():
        if change.tbl != "notes":
            continue
        if change.col == DELETED:
            deleted.add(change.pk)
            continue
        cell = (change.pk, change.col)
        if cell not in best or change.hlc > best[cell].hlc:
            best[cell] = change
    expected = {}
    for (note_id, column), change in best.items():
        if note_id in deleted:
            continue
        expected.setdefault(note_id, {"title": None, "body": None})[column] = change.val
    rows = []
    for note_id in sorted(expected):
        rows.append((note_id, expected[note_id]["title"], expected[note_id]["body"]))
    return rows


def delete_note(db, note_id):
    with db.write() as conn:
        conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))


def try_edit(db, note_id, column, value):
    """An edit that is refused when the note was deleted on this device."""
    try:
        set_column(db, note_id, column, value)
    except sqlite3.IntegrityError as error:
        assert "deleted" in str(error)


# ------------------------------------------------------------------------------------
# Hybrid logical clock
# ------------------------------------------------------------------------------------

timestamps = st.tuples(
    st.integers(min_value=0, max_value=10**15 - 1),
    st.integers(min_value=0, max_value=MAX_COUNTER),
    st.sampled_from([SITE_A, SITE_B, "0123456789abcdef"]),
)


@given(timestamps, timestamps)
def test_hlc_text_order_matches_timestamp_order(first, second):
    first_text = format_hlc(*first)
    second_text = format_hlc(*second)
    assert (first_text < second_text) == (first < second)
    assert parse_hlc(first_text) == first


def test_hlc_keeps_increasing_when_wall_clock_goes_back():
    times = [5000, 5000, 4000, 6000, 6000, 1000]
    last = None
    for now_ms in times:
        current = next_hlc(last, now_ms, SITE_A)
        if last is not None:
            assert current > last
        last = current
    # After the wall clock jumped back to 1000 the physical part stays at 6000.
    assert parse_hlc(last)[0] == 6000


def test_hlc_counter_overflow_is_an_error():
    last = format_hlc(5000, MAX_COUNTER, SITE_A)
    with pytest.raises(HLCError):
        next_hlc(last, 5000, SITE_A)


@pytest.mark.parametrize(
    "text",
    ["", "garbage", "000000000005000.000000." + "A" * 16, "5000.0." + SITE_A,
     "000000000005000.000000." + SITE_A + "x", None, 42],
)
def test_malformed_hlc_is_refused(text):
    with pytest.raises(HLCError):
        parse_hlc(text)


# ------------------------------------------------------------------------------------
# Triggers and guards
# ------------------------------------------------------------------------------------


def test_insert_and_update_are_logged_per_column():
    db, clock = make_replica()
    set_column(db, "n1", "title", "hello")
    clock.advance(10)
    set_column(db, "n1", "title", "hello again")
    clock.advance(10)
    set_column(db, "n1", "title", "hello again")  # same value: nothing to log
    # One entry per cell: the newest. The older title was replaced, not kept.
    logged = [(change.col, change.val) for change in db.changes()]
    assert logged == [("body", None), ("title", "hello again")]
    assert db.verify() == []


def test_key_changes_are_refused():
    db, _ = make_replica()
    set_column(db, "n1", "title", "x")
    with pytest.raises(sqlite3.DatabaseError, match="primary key"):
        with db.write() as conn:
            conn.execute("UPDATE notes SET id = 'n2' WHERE id = 'n1'")
    assert db.rows("notes") == [("n1", "x", None)]


def test_writes_outside_the_library_fail(tmp_path):
    path = str(tmp_path / "notes.db")
    db, _ = make_replica(path=path)
    # Without write(), the clock isn't loaded under the write lock: refuse.
    with pytest.raises(sqlite3.DatabaseError):
        db.conn.execute("INSERT INTO notes(id, title) VALUES ('n1', 'x')")
    # A plain sqlite3 connection doesn't have the trigger functions: refuse.
    plain = sqlite3.connect(path)
    with pytest.raises(sqlite3.OperationalError, match="meshlite_"):
        plain.execute("INSERT INTO notes(id, title) VALUES ('n2', 'y')")
    plain.close()
    assert db.rows("notes") == []
    assert db.changes() == []


def test_two_connections_on_one_file_give_increasing_times(tmp_path):
    path = str(tmp_path / "notes.db")
    first, first_clock = make_replica(start_ms=9_000_000, path=path)
    second = MeshDB(path, now_ms=FakeClock(1_000_000))  # same file, clock far behind
    set_column(first, "n1", "title", "first")
    set_column(second, "n1", "title", "second")
    hlcs = [change.hlc for change in second.changes()]
    assert hlcs == sorted(hlcs)
    assert first.rows("notes") == [("n1", "second", None)]


def test_track_refuses_tables_it_cannot_sync():
    db = MeshDB(":memory:")
    with db.write() as conn:
        conn.execute("CREATE TABLE no_key(title TEXT)")
        conn.execute("CREATE TABLE two_keys(a TEXT, b TEXT, title TEXT, PRIMARY KEY (a, b))")
        conn.execute("CREATE TABLE strict_column(id TEXT PRIMARY KEY, title TEXT NOT NULL)")
        conn.execute("CREATE TABLE ok_column(id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '')")
        # Auto-numbered keys collide across devices: refused.
        conn.execute("CREATE TABLE number_key(id INTEGER PRIMARY KEY, title TEXT)")
    for table in ["no_key", "two_keys", "strict_column", "missing_table", "number_key"]:
        with pytest.raises(SchemaError):
            db.track(table)
    db.track("ok_column")
    db.track("ok_column")  # a second call is harmless


# ------------------------------------------------------------------------------------
# Merge rule
# ------------------------------------------------------------------------------------


def test_offline_edits_on_both_sides_converge():
    laptop_a, clock_a = make_replica()
    laptop_b, clock_b = make_replica()
    set_column(laptop_a, "shared", "title", "from A")
    set_column(laptop_a, "only_a", "body", "a body")
    clock_b.advance(5)
    set_column(laptop_b, "shared", "title", "from B (later)")
    set_column(laptop_b, "shared", "body", "b body")
    sync_pair(laptop_a, laptop_b)
    assert laptop_a.rows("notes") == laptop_b.rows("notes")
    assert laptop_a.rows("notes") == [
        ("only_a", None, "a body"),
        ("shared", "from B (later)", "b body"),
    ]
    assert laptop_a.digest("notes") == laptop_b.digest("notes")


def test_edit_after_seeing_another_edit_wins_even_with_a_slow_clock():
    laptop_a, _ = make_replica(start_ms=1_700_000_050_000)
    laptop_b, _ = make_replica(start_ms=1_700_000_000_000)  # 50 s behind A
    set_column(laptop_a, "n1", "title", "A wrote this")
    laptop_b.merge(laptop_a.changes())
    set_column(laptop_b, "n1", "title", "B read A, then wrote this")
    sync_pair(laptop_a, laptop_b)
    assert laptop_a.rows("notes") == [("n1", "B read A, then wrote this", None)]
    assert laptop_b.rows("notes") == laptop_a.rows("notes")


def test_merging_twice_changes_nothing():
    laptop_a, _ = make_replica()
    laptop_b, _ = make_replica()
    set_column(laptop_a, "n1", "title", "x")
    set_column(laptop_a, "n2", "body", "y")
    batch = laptop_a.changes()
    assert laptop_b.merge(batch) == len(batch)
    rows_after_first = laptop_b.rows("notes")
    log_after_first = laptop_b.changes()
    assert laptop_b.merge(batch) == 0
    assert laptop_b.rows("notes") == rows_after_first
    assert laptop_b.changes() == log_after_first


def test_clock_drift_refuses_the_whole_batch():
    laptop_a, _ = make_replica(start_ms=1_700_000_000_000)
    laptop_b, _ = make_replica(start_ms=1_700_000_000_000)
    set_column(laptop_a, "n1", "title", "fine")
    far_future = format_hlc(1_700_000_000_000 + 120_000, 0, SITE_A)
    bad_batch = laptop_a.changes() + [Change("notes", "n2", "title", "too early", far_future)]
    with pytest.raises(ClockDriftError):
        laptop_b.merge(bad_batch)
    assert laptop_b.rows("notes") == []
    assert laptop_b.changes() == []


@pytest.mark.parametrize(
    "change",
    [
        Change("secrets", "n1", "title", "x", format_hlc(1, 0, SITE_A)),
        Change("notes", "n1", 'title"; DROP TABLE notes; --', "x", format_hlc(1, 0, SITE_A)),
        Change("notes", "n1", "id", "x", format_hlc(1, 0, SITE_A)),
        Change("notes", "n1", "title", "x", "not an hlc"),
        Change("notes", "n1", "title", ["not", "a", "value"], format_hlc(1, 0, SITE_A)),
        Change("notes", None, "title", "x", format_hlc(1, 0, SITE_A)),
        Change("notes", 5, "title", "x", format_hlc(1, 0, SITE_A)),  # key must be text
        Change("notes", "n1", DELETED, "a tombstone has no value", format_hlc(1, 0, SITE_A)),
    ],
)
def test_bad_changes_are_refused(change):
    db, _ = make_replica()
    with pytest.raises(MergeError):
        db.merge([change])
    assert db.changes() == []


def test_same_timestamp_with_a_different_value_is_refused():
    db, _ = make_replica()
    hlc = format_hlc(1_700_000_000_000, 0, SITE_A)
    db.merge([Change("notes", "n1", "title", "one", hlc)])
    with pytest.raises(MergeError):
        db.merge([Change("notes", "n1", "title", "two", hlc)])
    assert db.rows("notes") == [("n1", "one", None)]


def test_every_sqlite_value_type_survives_a_merge():
    laptop_a, _ = make_replica()
    laptop_b, _ = make_replica()
    for index, value in enumerate([None, 7, -2**63, 2.5, "text", "", b"\x00\xffbytes"]):
        set_column(laptop_a, f"n{index}", "body", value)
    laptop_b.merge(laptop_a.changes())
    assert laptop_b.rows("notes") == laptop_a.rows("notes")


# ------------------------------------------------------------------------------------
# Randomized properties
# ------------------------------------------------------------------------------------

note_ids = st.sampled_from(["n1", "n2", "n3"])
columns = st.sampled_from(["title", "body"])
values = st.one_of(st.none(), st.text(max_size=5), st.integers(-3, 3))
edit_steps = st.tuples(st.just("edit"), st.integers(0, 2), note_ids, columns, values)
delete_steps = st.tuples(st.just("delete"), st.integers(0, 2), note_ids)


@settings(max_examples=200, deadline=None)
@given(
    steps=st.lists(
        st.one_of(edit_steps, delete_steps,
                  st.tuples(st.just("sync"), st.integers(0, 2), st.integers(0, 2)),
                  st.tuples(st.just("wait"), st.integers(0, 2), st.integers(0, 5))),
        max_size=30,
    ),
    seed=st.integers(0, 10**6),
)
def test_merge_order_does_not_matter(steps, seed):
    writers = []
    for skew_ms in [0, 3, -2]:  # small clock differences between devices
        writers.append(make_replica(start_ms=1_700_000_000_000 + skew_ms))

    # Every entry any device ever held, including ones replaced later.
    every_entry = set()
    for step in steps:
        if step[0] == "edit":
            _, index, note_id, column, value = step
            try_edit(writers[index][0], note_id, column, value)
        elif step[0] == "delete":
            _, index, note_id = step
            delete_note(writers[index][0], note_id)
        elif step[0] == "sync":
            sync_pair(writers[step[1]][0], writers[step[2]][0])
        else:
            writers[step[1]][1].advance(step[2])
        for db, _ in writers:
            every_entry.update(db.changes())

    rng = random.Random(seed)
    digests = set()
    for _ in range(3):
        reader, _ = make_replica()
        shuffled = sorted(every_entry, key=lambda change: (change.hlc, change.tbl, change.pk, change.col))
        rng.shuffle(shuffled)
        # Merge in random-sized pieces, some of them twice.
        position = 0
        while position < len(shuffled):
            size = rng.randint(1, 5)
            piece = shuffled[position:position + size]
            reader.merge(piece)
            if rng.random() < 0.3:
                reader.merge(piece)
            position += size
        assert reader.rows("notes") == winners_from_log(reader)
        assert reader.verify() == []
        digests.add(reader.digest("notes"))
    assert len(digests) == 1


@settings(max_examples=200, deadline=None)
@given(
    steps=st.lists(
        st.one_of(edit_steps, delete_steps,
                  st.tuples(st.just("sync"), st.integers(0, 2), st.integers(0, 2)),
                  st.tuples(st.just("wait"), st.integers(0, 2), st.integers(0, 2000))),
        max_size=40,
    )
)
def test_random_edits_deletes_and_syncs_converge(steps):
    replicas = []
    for skew_ms in [0, 40_000, -40_000]:  # clocks 80 s apart, and waits add more
        replicas.append(make_replica(start_ms=1_700_000_000_000 + skew_ms))
    # This test is about convergence under skewed clocks, not the drift guard
    # (tested above), so turn the guard off.
    for db, _ in replicas:
        db.max_drift_ms = 10**12

    deleted_here = [set(), set(), set()]  # notes each device has seen deleted
    for step in steps:
        if step[0] == "edit":
            _, index, note_id, column, value = step
            try_edit(replicas[index][0], note_id, column, value)
        elif step[0] == "delete":
            _, index, note_id = step
            delete_note(replicas[index][0], note_id)
        elif step[0] == "sync":
            sync_pair(replicas[step[1]][0], replicas[step[2]][0])
        else:
            replicas[step[1]][1].advance(step[2])
        for index, (db, _) in enumerate(replicas):
            assert db.rows("notes") == winners_from_log(db)
            for change in db.changes():
                if change.col == DELETED:
                    deleted_here[index].add(change.pk)
            # Deleted rows never come back.
            for note_id, _, _ in db.rows("notes"):
                assert note_id not in deleted_here[index]

    # Reconnect everyone: A<->B, B<->C, then A<->B again carries C's changes to A.
    sync_pair(replicas[0][0], replicas[1][0])
    sync_pair(replicas[1][0], replicas[2][0])
    sync_pair(replicas[0][0], replicas[1][0])
    final_digests = set()
    for db, _ in replicas:
        assert db.verify() == []
        final_digests.add(db.digest("notes"))
    assert len(final_digests) == 1
