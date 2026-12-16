"""The sync layer on top of SQLite: change log, triggers, merge rule and sync protocol.

How it fits together:
- The app writes to its own tables inside `with db.write() as conn:`.
- Triggers record every inserted or changed column in meshlite_log, stamped with a hybrid
  logical clock (HLC) timestamp. The log keeps one entry per cell (table, row key, column):
  the newest one.
- A delete leaves a tombstone: a log entry with the column name "#deleted". A row with a
  tombstone is gone for good: later column changes for it are dropped.
- Devices swap log entries. For each cell the newest timestamp wins; a tombstone beats every
  column change of its row.

Why it converges: think of each device's state as the set of every entry it has ever received.
The table is a function of that set only (newest entry per cell, rows with a tombstone removed),
and merging is set union, which doesn't care about order or repeats. The log is that function's
compact form: dropping an entry that can never win again doesn't change the result.

Sync protocol (summary -> batch -> receive), used both by the simulator and over HTTP:
- meshlite_seen[D] = the largest timestamp from device D such that we hold every change D made
  up to it, or a newer change that replaced it, or a tombstone that removed it.
- A peer sends us only entries newer than our seen[D] for the entry's device D.
- After a complete batch we can raise our seen table to the sender's.
- meshlite_known holds what we've heard each other device has seen. A tombstone is removed
  once every device we know of has seen it.
"""

import hashlib
import json
import math
import re
import secrets
import sqlite3
from contextlib import contextmanager
from typing import Any, NamedTuple

from .hlc import HLCError, SITE_ID_PATTERN, next_hlc, parse_hlc, wall_clock_ms

# A received timestamp further ahead of our wall clock than this is refused: a device with a
# wrong clock would otherwise win every conflict until real time catches up with it.
MAX_DRIFT_MS = 60_000

# Changes when the internal tables change shape. A database made by another format is refused
# with a clear message instead of being misread.
FORMAT_VERSION = "2"

# Column name used for tombstones. Not a valid identifier, so no real column can have it.
DELETED = "#deleted"

# Plain identifiers only: they are written into trigger SQL, so nothing that needs quoting.
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

INTERNAL_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS meshlite_meta(
           key TEXT PRIMARY KEY,
           value TEXT NOT NULL)""",
    # One entry per cell. pk and val have no declared type, so SQLite stores them as given.
    """CREATE TABLE IF NOT EXISTS meshlite_log(
           tbl TEXT NOT NULL,
           pk NOT NULL,
           col TEXT NOT NULL,
           val,
           hlc TEXT NOT NULL,
           PRIMARY KEY (tbl, pk, col))""",
    "CREATE INDEX IF NOT EXISTS meshlite_log_by_hlc ON meshlite_log(hlc)",
    # Our version vector: per device, how far we have all of its changes.
    """CREATE TABLE IF NOT EXISTS meshlite_seen(
           site TEXT PRIMARY KEY,
           hlc TEXT NOT NULL)""",
    # Every other device we've heard of, and what we've heard it has seen.
    "CREATE TABLE IF NOT EXISTS meshlite_devices(site TEXT PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS meshlite_known(
           device TEXT NOT NULL,
           origin TEXT NOT NULL,
           hlc TEXT NOT NULL,
           PRIMARY KEY (device, origin))""",
    # Devices removed with forget(): they no longer hold back tombstone cleanup.
    "CREATE TABLE IF NOT EXISTS meshlite_forgotten(site TEXT PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS meshlite_tracked(
           tbl TEXT PRIMARY KEY,
           pk TEXT NOT NULL,
           columns TEXT NOT NULL)""",
]

NOTES_SCHEMA = "CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY, title TEXT, body TEXT)"

# Outcomes of merging one change.
NEW = "new"  # changed our state
OLD = "old"  # we already have something newer for that cell
DUPLICATE = "duplicate"  # we already have exactly this change
DROPPED = "dropped"  # a column change for a row that is deleted here


class MeshliteError(Exception):
    pass


class SchemaError(MeshliteError):
    """A table that can't be synced, or a tracked table whose columns changed."""


class MergeError(MeshliteError):
    """A received batch was refused. Nothing from it was kept."""


class ClockDriftError(MergeError):
    """A received timestamp is too far ahead of this device's clock."""


class Change(NamedTuple):
    tbl: str
    pk: Any
    col: str  # a column name, or DELETED for a tombstone
    val: Any
    hlc: str


class Message(NamedTuple):
    """What devices send each other. A summary has no changes and no for_site."""

    site: str  # the sender
    seen: dict  # the sender's seen table: device -> timestamp
    known: dict  # device -> what the sender heard that device has seen (may be {})
    changes: tuple = ()
    for_site: Any = None  # a batch: the device it was built for
    based_on: Any = None  # a batch: the seen table it was built against


class ReceiveResult(NamedTuple):
    new: int  # changes that changed our state
    dropped_for_deleted: int  # edits to rows that are deleted here (lost to "delete wins")
    stale: bool  # the whole batch was ignored: it is older than news we already have
    cleaned: int  # tombstones removed after this batch
    removed_own: int = 0  # rows this device had changed that a received tombstone removed


class TrackedTable(NamedTuple):
    pk: str
    columns: tuple  # every synced column except the primary key


def quote(identifier):
    # Identifiers are already checked against IDENTIFIER_PATTERN; quoting also guards keywords.
    return f'"{identifier}"'


def site_of(hlc):
    return hlc.rsplit(".", 1)[1]


def column_affinity(declared_type):
    """SQLite's rules for the affinity of a declared column type (sqlite.org/datatype3.html)."""
    upper = (declared_type or "").upper()
    if "INT" in upper:
        return "INTEGER"
    if "CHAR" in upper or "CLOB" in upper or "TEXT" in upper:
        return "TEXT"
    if upper == "" or "BLOB" in upper:
        return "BLOB"
    if "REAL" in upper or "FLOA" in upper or "DOUB" in upper:
        return "REAL"
    return "NUMERIC"


def is_sqlite_value(value):
    """The values SQLite stores: NULL, 64-bit integer, float, text, blob."""
    if value is None or isinstance(value, (str, bytes)):
        return True
    if isinstance(value, bool):  # bool is an int subclass in Python; never sent by us
        return False
    if isinstance(value, int):
        return -(2**63) <= value < 2**63
    if isinstance(value, float):
        return not math.isnan(value)  # SQLite turns NaN into NULL, which would break dedup
    return False


def same_value(first, second):
    return type(first) is type(second) and first == second


def covers(bigger, smaller):
    """True if seen table `bigger` is at least `smaller` for every device."""
    for site, hlc in smaller.items():
        if bigger.get(site, "") < hlc:
            return False
    return True


class MeshDB:
    """One device's copy of the database. Not thread-safe: one MeshDB per thread."""

    def __init__(self, path, now_ms=wall_clock_ms, max_drift_ms=MAX_DRIFT_MS):
        self.path = path
        self.now_ms = now_ms
        self.max_drift_ms = max_drift_ms
        # isolation_level=None: we issue BEGIN/COMMIT ourselves. timeout: wait for another
        # process holding the write lock instead of failing at once.
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
        if path != ":memory:":
            # WAL lets a reader (e.g. the sync server) run while another process writes.
            self.conn.execute("PRAGMA journal_mode=WAL")

        self._in_write = False
        self._applying = False
        self._last_hlc = None  # the clock while a write block runs
        self._own_hlc = None  # our newest tick in the current write block
        self._tick_error = None
        self._removed_own = 0
        self.conn.create_function("meshlite_tick", 0, self._tick)
        self.conn.create_function("meshlite_applying", 0, self._applying_flag)

        # Plain transaction: write() reads tables that may not exist yet.
        with self._transaction() as conn:
            for statement in INTERNAL_SCHEMA:
                conn.execute(statement)
            existing_format = self._read_meta("format")
            if existing_format is None and self._read_meta("site_id") is not None:
                existing_format = "1"
            if existing_format is None:
                self._write_meta("format", FORMAT_VERSION)
                self._write_meta("site_id", secrets.token_hex(8))  # 16 lowercase hex characters
            elif existing_format != FORMAT_VERSION:
                raise SchemaError(
                    f"{path} was made by an older meshlite (format {existing_format}, need "
                    f"{FORMAT_VERSION}). Delete it and run `meshlite init` again."
                )
            self.site_id = self._read_meta("site_id")
        self._tracked = self._load_tracked()

    def close(self):
        self.conn.close()

    def _read_meta(self, key):
        row = self.conn.execute("SELECT value FROM meshlite_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def _write_meta(self, key, value):
        self.conn.execute(
            "INSERT INTO meshlite_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # --------------------------------------------------------------------------------
    # Writing
    # --------------------------------------------------------------------------------

    @contextmanager
    def write(self):
        """Every change goes through here: it holds SQLite's write lock for the whole block.

        The clock is reloaded after taking the lock. Another process (or another MeshDB on the
        same file) may have written since we last looked, and our new timestamps must sort
        after its entries.
        """
        if self._in_write:
            raise MeshliteError("db.write() blocks can't be nested")
        self._tick_error = None
        try:
            with self._transaction() as conn:
                self._in_write = True
                clock_at_start = self._read_meta("clock")
                self._last_hlc = clock_at_start
                self._own_hlc = None
                yield conn
                self._save_clock(clock_at_start)
        except sqlite3.OperationalError as error:
            # SQLite hides exceptions raised inside our trigger functions behind a generic
            # "user-defined function raised exception". Show the real reason instead.
            if self._tick_error is not None:
                raise self._tick_error from error
            raise
        finally:
            self._in_write = False
            self._last_hlc = None
            self._own_hlc = None

    @contextmanager
    def _transaction(self):
        """BEGIN IMMEDIATE takes the write lock now, not at the first write, so what we read
        at the start (the clock, the current values) can't change before we commit."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def _save_clock(self, clock_at_start):
        # The clock is stored, not recomputed from the log: tombstones and cleanup remove
        # entries, and the clock must never go back.
        if self._last_hlc is not None and self._last_hlc != clock_at_start:
            self._write_meta("clock", self._last_hlc)
        if self._own_hlc is not None:
            # We have every change we made ourselves, up to the newest one.
            self._raise_seen({self.site_id: self._own_hlc})

    def _bump_clock(self, hlc):
        if self._last_hlc is None or hlc > self._last_hlc:
            self._last_hlc = hlc

    def _tick(self):
        """Called by the triggers once per logged column: the next HLC timestamp."""
        if not self._in_write:
            self._tick_error = MeshliteError("write to a synced table outside db.write()")
            raise self._tick_error
        try:
            self._last_hlc = next_hlc(self._last_hlc, self.now_ms(), self.site_id)
        except HLCError as error:
            self._tick_error = error
            raise
        self._own_hlc = self._last_hlc
        return self._last_hlc

    def _applying_flag(self):
        # 1 while merge() writes received values, so the triggers don't log them a second time.
        return 1 if self._applying else 0

    def new_id(self):
        """A row id no other device will make: '<site id>-<n>', n counting up on this device.

        Call inside db.write(), so the counter is saved in the same transaction as the row.
        """
        if not self._in_write:
            raise MeshliteError("call new_id() inside db.write()")
        number = int(self._read_meta("next_id") or 0)
        self._write_meta("next_id", str(number + 1))
        return f"{self.site_id}-{number}"

    # --------------------------------------------------------------------------------
    # Choosing which tables sync
    # --------------------------------------------------------------------------------

    def track(self, table):
        """Install the triggers that log changes to `table`. Safe to call again."""
        definition = self._read_definition(table)
        with self.write() as conn:
            row = conn.execute("SELECT 1 FROM meshlite_tracked WHERE tbl = ?", (table,)).fetchone()
            if row is not None:
                return  # already tracked; _read_definition checked the columns still match
            for statement in trigger_sql(table, definition.pk, definition.columns):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO meshlite_tracked(tbl, pk, columns) VALUES (?, ?, ?)",
                (table, definition.pk, json.dumps(list(definition.columns))),
            )
        self._tracked[table] = definition

    @property
    def tables(self):
        return sorted(self._tracked)

    def _read_definition(self, table):
        if not IDENTIFIER_PATTERN.match(table) or table.lower().startswith(("meshlite_", "sqlite_")):
            raise SchemaError(f"can't sync a table named {table!r}")
        info = self.conn.execute(f"PRAGMA table_info({quote(table)})").fetchall()
        if not info:
            raise SchemaError(f"no table named {table!r}")

        key_columns = []
        columns = []
        for _, name, declared_type, not_null, default, key_position in info:
            if not IDENTIFIER_PATTERN.match(name):
                raise SchemaError(f"{table}: column name {name!r} must be a plain identifier")
            if key_position > 0:
                key_columns.append((name, declared_type))
                continue
            if not_null and default is None:
                # A row can arrive one column at a time, so every other column must be able
                # to start out empty.
                raise SchemaError(f"{table}.{name} is NOT NULL without a DEFAULT")
            columns.append(name)

        if len(key_columns) != 1:
            # Without a primary key SQLite uses rowids, which collide across devices.
            raise SchemaError(f"{table} needs exactly one PRIMARY KEY column")
        pk, pk_type = key_columns[0]
        if column_affinity(pk_type) != "TEXT":
            # Auto-numbered keys (1, 2, 3...) collide across devices. Use db.new_id().
            raise SchemaError(f"{table}.{pk}: the primary key must be TEXT (use db.new_id())")
        if not columns:
            raise SchemaError(f"{table} has no columns to sync besides its key")

        row = self.conn.execute(
            "SELECT pk, columns FROM meshlite_tracked WHERE tbl = ?", (table,)
        ).fetchone()
        if row is not None and (row[0] != pk or json.loads(row[1]) != columns):
            raise SchemaError(f"{table} changed since it was tracked (schema changes are step 5)")
        return TrackedTable(pk, tuple(columns))

    def _load_tracked(self):
        tracked = {}
        for (table,) in self.conn.execute("SELECT tbl FROM meshlite_tracked").fetchall():
            tracked[table] = self._read_definition(table)
        return tracked

    # --------------------------------------------------------------------------------
    # Reading
    # --------------------------------------------------------------------------------

    def changes(self):
        """Every log entry, oldest first."""
        rows = self.conn.execute(
            "SELECT tbl, pk, col, val, hlc FROM meshlite_log ORDER BY hlc, tbl, pk, col"
        ).fetchall()
        return [Change(*row) for row in rows]

    def rows(self, table):
        definition = self._tracked_table(table)
        names = ", ".join(quote(name) for name in (definition.pk, *definition.columns))
        sql = f"SELECT {names} FROM {quote(table)} ORDER BY {quote(definition.pk)}"
        return self.conn.execute(sql).fetchall()

    def digest(self, table=None):
        """SHA-256 of a table's rows in key order (all synced tables if none is given).
        Equal digests = identical tables.

        repr() of None, int, float, str and bytes is the same on every machine running Python 3.
        """
        tables = self.tables if table is None else [table]
        content = []
        for name in tables:
            content.append((name, self.rows(name)))
        return hashlib.sha256(repr(content).encode("utf-8")).hexdigest()

    def row_versions(self, table):
        """Row key -> the newest timestamp among its cells (who changed it last, and when)."""
        self._tracked_table(table)
        rows = self.conn.execute(
            "SELECT pk, max(hlc) FROM meshlite_log WHERE tbl = ? AND col != ? GROUP BY pk",
            (table, DELETED),
        ).fetchall()
        return dict(rows)

    def table_info(self, table):
        """The synced table's key column and other columns."""
        definition = self._tracked_table(table)
        return {"pk": definition.pk, "columns": list(definition.columns)}

    def cell_versions(self, table):
        """Row key -> {column -> timestamp of its newest change}. The timestamp's site id says
        which device made that change."""
        self._tracked_table(table)
        versions = {}
        for pk, column, hlc in self.conn.execute(
            "SELECT pk, col, hlc FROM meshlite_log WHERE tbl = ? AND col != ?", (table, DELETED)
        ).fetchall():
            versions.setdefault(pk, {})[column] = hlc
        return versions

    def deleted_rows(self, table):
        """Row key -> timestamp of its delete, for deleted rows whose marker is still kept.
        The timestamp's site id says which device deleted it."""
        self._tracked_table(table)
        rows = self.conn.execute(
            "SELECT pk, hlc FROM meshlite_log WHERE tbl = ? AND col = ?", (table, DELETED)
        ).fetchall()
        return dict(rows)

    def setting(self, key, default=None):
        """A value kept on this device only (never synced), e.g. its display name."""
        value = self._read_meta(f"setting:{key}")
        return default if value is None else value

    def set_setting(self, key, value):
        with self.write():
            self._write_meta(f"setting:{key}", str(value))

    def tombstone_count(self):
        return self.conn.execute(
            "SELECT count(*) FROM meshlite_log WHERE col = ?", (DELETED,)
        ).fetchone()[0]

    def seen(self):
        return dict(self.conn.execute("SELECT site, hlc FROM meshlite_seen").fetchall())

    def known(self):
        """device -> what we've heard it has seen. Devices we've only heard of map to {}."""
        known = {}
        forgotten = self._forgotten()
        for (site,) in self.conn.execute("SELECT site FROM meshlite_devices").fetchall():
            if site not in forgotten:
                known[site] = {}
        for device, origin, hlc in self.conn.execute(
            "SELECT device, origin, hlc FROM meshlite_known"
        ).fetchall():
            if device in known:
                known[device][origin] = hlc
        return known

    def _forgotten(self):
        return {row[0] for row in self.conn.execute("SELECT site FROM meshlite_forgotten")}

    def _tracked_table(self, table):
        if table not in self._tracked:
            raise SchemaError(f"{table!r} is not a synced table")
        return self._tracked[table]

    def verify(self):
        """Self-check used by tests and the simulator. Returns a list of problems (empty = ok).

        Every row in a synced table must match the log, the log must hold nothing for deleted
        rows, and the clock and our seen value must not be behind our own entries.
        """
        problems = []
        deleted = set()
        values = {}
        for change in self.changes():
            if change.col == DELETED:
                deleted.add((change.tbl, change.pk))
            else:
                values.setdefault((change.tbl, change.pk), {})[change.col] = change.val
        for table, pk in deleted:
            if (table, pk) in values:
                problems.append(f"{table} {pk!r}: column entries next to a tombstone")

        for table in self.tables:
            definition = self._tracked[table]
            for row in self.rows(table):
                pk = row[0]
                if (table, pk) in deleted:
                    problems.append(f"{table} {pk!r}: deleted row is still in the table")
                logged = values.get((table, pk))
                if logged is None:
                    problems.append(f"{table} {pk!r}: row with no log entries")
                    continue
                for column, value in zip(definition.columns, row[1:]):
                    if column in logged and not same_value(logged[column], value):
                        problems.append(f"{table} {pk!r}.{column}: table and log differ")
            present = {row[0] for row in self.rows(table)}
            for logged_table, pk in values:
                if logged_table == table and pk not in present:
                    problems.append(f"{table} {pk!r}: in the log but not in the table")

        clock = self._read_meta("clock")
        own_seen = self.seen().get(self.site_id)
        for change in self.changes():
            if clock is None or change.hlc > clock:
                problems.append(f"clock {clock} is behind an entry {change.hlc}")
                break
            if site_of(change.hlc) == self.site_id and (own_seen is None or change.hlc > own_seen):
                problems.append(f"our seen value {own_seen} is behind our entry {change.hlc}")
                break
        return problems

    # --------------------------------------------------------------------------------
    # Sync protocol
    # --------------------------------------------------------------------------------

    def summary(self):
        """What we send to start a sync: what we've seen, and what we know about others."""
        with self.write():
            return Message(self.site_id, self.seen(), self.known())

    def batch_for(self, summary):
        """The changes a peer is missing, given its summary (or a batch it sent us)."""
        summary = self._check_message(summary)
        with self.write() as conn:
            self._refuse_sender(summary.site)
            # Learn about the peer before building the batch. Any device the peer has told us
            # about is then part of what we report from now on, which tombstone cleanup relies on.
            if not self._is_stale(summary):
                self._learn(summary)
                self._collect_garbage()
            their_seen = summary.seen
            changes = []
            for change in self.changes():
                if change.hlc > their_seen.get(site_of(change.hlc), ""):
                    changes.append(change)
            # Read in the same transaction as the changes, so the two match exactly.
            return Message(
                site=self.site_id,
                seen=self.seen(),
                known=self.known(),
                changes=tuple(changes),
                for_site=summary.site,
                based_on=dict(their_seen),
            )

    def receive(self, message):
        """Merge a batch from a peer. All or nothing: a refused batch changes nothing."""
        message = self._check_message(message)
        new_count = 0
        dropped_count = 0
        with self.write() as conn:
            self._refuse_sender(message.site)
            if self._is_stale(message):
                # Built before a state of the sender we have already heard about (a delayed
                # or repeated delivery). Its entries may be for rows whose tombstone has been
                # cleaned up, so merging it could bring them back.
                return ReceiveResult(0, 0, True, 0)
            our_seen = self.seen()
            self._removed_own = 0
            self._applying = True
            try:
                for change in message.changes:
                    # We hold this entry, or something newer replaced it: skip. This also stops
                    # old entries of cleaned-up rows from coming back.
                    if change.hlc <= our_seen.get(site_of(change.hlc), ""):
                        continue
                    outcome = self._merge_one(conn, change)
                    if outcome == NEW:
                        new_count += 1
                    elif outcome == DROPPED:
                        dropped_count += 1
            finally:
                self._applying = False

            # A complete batch built for us, against a seen table we still have (not one we
            # lost by restoring an old copy of the file): we now have everything the sender had.
            if (message.for_site == self.site_id and message.based_on is not None
                    and covers(our_seen, message.based_on)):
                self._raise_seen(message.seen)
            self._learn(message)
            cleaned = self._collect_garbage()
        return ReceiveResult(new_count, dropped_count, False, cleaned, self._removed_own)

    def forget(self, site):
        """Remove a device that will never come back, so it stops holding back tombstone
        cleanup. Its later batches are refused (run `init` on it to rejoin as a new device)."""
        if site == self.site_id:
            raise MeshliteError("can't forget this device itself")
        with self.write() as conn:
            conn.execute("INSERT OR IGNORE INTO meshlite_forgotten(site) VALUES (?)", (site,))
            conn.execute("DELETE FROM meshlite_devices WHERE site = ?", (site,))
            conn.execute("DELETE FROM meshlite_known WHERE device = ?", (site,))
            self._collect_garbage()

    def _refuse_sender(self, site):
        if site == self.site_id:
            raise MergeError(COPIED_FILE_MESSAGE)
        if site in self._forgotten():
            raise MergeError(f"device {site} was removed from this database (forget)")

    def _is_stale(self, message):
        """True if the message is older than news we already have about its sender.

        A device's seen table only grows, so a fresh message's table covers everything we've
        heard the sender had seen. One that doesn't was built earlier and arrived late.
        """
        heard = self.known().get(message.site, {})
        return not covers(message.seen, heard)

    def _raise_seen(self, seen):
        for site, hlc in seen.items():
            self.conn.execute(
                "INSERT INTO meshlite_seen(site, hlc) VALUES (?, ?) "
                "ON CONFLICT(site) DO UPDATE SET hlc = max(hlc, excluded.hlc)",
                (site, hlc),
            )
            self._bump_clock(hlc)

    def _learn(self, message):
        """Record what the sender has seen, and what it has heard about others."""
        reports = {message.site: message.seen}
        for device, seen in message.known.items():
            if device != self.site_id:
                reports.setdefault(device, {})
                for origin, hlc in seen.items():
                    if hlc > reports[device].get(origin, ""):
                        reports[device][origin] = hlc
        forgotten = self._forgotten()
        for device, seen in reports.items():
            if device in forgotten:
                continue
            self.conn.execute("INSERT OR IGNORE INTO meshlite_devices(site) VALUES (?)", (device,))
            for origin, hlc in seen.items():
                self.conn.execute(
                    "INSERT INTO meshlite_known(device, origin, hlc) VALUES (?, ?, ?) "
                    "ON CONFLICT(device, origin) DO UPDATE SET hlc = max(hlc, excluded.hlc)",
                    (device, origin, hlc),
                )
                self._bump_clock(hlc)

    def _collect_garbage(self):
        """Remove tombstones that every device we know of has seen. Returns how many.

        Known devices: everyone we have heard of (directly or passed along), plus every device
        whose changes we have. A known device whose seen table we never got counts as having
        seen nothing. Forgotten devices don't count.
        """
        forgotten = self._forgotten()
        known = self.known()
        members = set(known)
        for site in self.seen():
            members.add(site)
        for seen in known.values():
            members.update(seen)
        # Devices whose changes we hold, even if they reached us second-hand.
        for (origin,) in self.conn.execute(
            "SELECT DISTINCT substr(hlc, -16) FROM meshlite_log"
        ).fetchall():
            members.add(origin)
        members.discard(self.site_id)
        members -= forgotten

        tombstones = self.conn.execute(
            "SELECT tbl, pk, hlc FROM meshlite_log WHERE col = ?", (DELETED,)
        ).fetchall()
        cleaned = 0
        for table, pk, hlc in tombstones:
            origin = site_of(hlc)
            everyone_has_it = True
            for member in members:
                if known.get(member, {}).get(origin, "") < hlc:
                    everyone_has_it = False
                    break
            if everyone_has_it:
                self.conn.execute(
                    "DELETE FROM meshlite_log WHERE tbl = ? AND pk = ? AND col = ?",
                    (table, pk, DELETED),
                )
                cleaned += 1
        return cleaned

    def _check_message(self, message):
        """Check the shape and timestamps of a summary or batch before using any of it."""
        if not isinstance(message, Message):
            raise MergeError("expected a Message")
        check_site(message.site)
        now_ms = self.now_ms()
        tables = [message.seen]
        if not isinstance(message.known, dict):
            raise MergeError("known must be a table of devices")
        for device, seen in message.known.items():
            check_site(device)
            tables.append(seen)
        if message.based_on is not None:
            tables.append(message.based_on)
        for table in tables:
            if not isinstance(table, dict):
                raise MergeError("a seen table must map device -> timestamp")
            for site, hlc in table.items():
                check_site(site)
                self._check_hlc(hlc, now_ms)
        if message.for_site is not None:
            check_site(message.for_site)
        checked = []
        for change in message.changes:
            checked.append(self._check_change(change, now_ms))
        return message._replace(changes=tuple(checked))

    # --------------------------------------------------------------------------------
    # Merging
    # --------------------------------------------------------------------------------

    def merge(self, changes):
        """Add received changes directly, without the sync protocol. Returns how many changed
        our state. All or nothing. Used by tests; devices sync with receive()."""
        new_count = 0
        with self.write() as conn:
            self._applying = True
            try:
                now_ms = self.now_ms()
                for change in changes:
                    change = self._check_change(change, now_ms)
                    if self._merge_one(conn, change) == NEW:
                        new_count += 1
            finally:
                self._applying = False
        return new_count

    def _check_change(self, change, now_ms):
        if not isinstance(change, tuple) or len(change) != 5:
            raise MergeError(f"a change must have 5 fields: {change!r:.60}")
        change = Change(*change)

        if change.tbl not in self._tracked:
            raise MergeError(f"unknown table {change.tbl!r:.40}")
        definition = self._tracked[change.tbl]
        if change.col == DELETED:
            if change.val is not None:
                raise MergeError("a tombstone carries no value")
        elif change.col not in definition.columns:
            raise MergeError(f"unknown column {change.tbl}.{change.col!s:.40}")

        # Keys are text (track() requires it). A key of another type would be a different cell
        # in the log but the same row in the table, and devices could pick different winners.
        if not isinstance(change.pk, str):
            raise MergeError(f"{change.tbl}: key {change.pk!r:.40} must be text")
        if not is_sqlite_value(change.val):
            raise MergeError(f"not a value SQLite can store: {change.val!r:.40}")
        self._check_hlc(change.hlc, now_ms)
        return change

    def _check_hlc(self, hlc, now_ms):
        try:
            physical_ms, _, site_id = parse_hlc(hlc)
        except HLCError as error:
            raise MergeError(str(error)) from error
        ahead_ms = physical_ms - now_ms
        if ahead_ms > self.max_drift_ms:
            raise ClockDriftError(
                f"a timestamp from device {site_id} is {ahead_ms / 1000:.0f} s ahead of this "
                f"device's clock (limit {self.max_drift_ms / 1000:.0f} s). "
                "Check the date and time settings on both devices."
            )

    def _merge_one(self, conn, change):
        """Merge one checked change. Returns NEW, OLD, DUPLICATE or DROPPED."""
        # Our next timestamp must sort after every change we have seen ("edit after reading
        # wins"), so the clock moves up to it even if the change itself loses.
        self._bump_clock(change.hlc)
        if change.col == DELETED:
            return self._merge_tombstone(conn, change)

        tombstone = conn.execute(
            "SELECT 1 FROM meshlite_log WHERE tbl = ? AND pk = ? AND col = ?",
            (change.tbl, change.pk, DELETED),
        ).fetchone()
        if tombstone is not None:
            return DROPPED  # delete wins over every column change of the row

        cell = (change.tbl, change.pk, change.col)
        current = conn.execute(
            "SELECT val, hlc FROM meshlite_log WHERE tbl = ? AND pk = ? AND col = ?", cell
        ).fetchone()
        if current is not None:
            current_value, current_hlc = current
            if change.hlc < current_hlc:
                return OLD
            if change.hlc == current_hlc:
                # Only one device makes a given timestamp, once: same cell and timestamp must
                # mean the same value.
                if not same_value(current_value, change.val):
                    raise MergeError(
                        f"two different values with the same timestamp for "
                        f"{change.tbl}.{change.col} of row {change.pk!r}: a copied database "
                        "file or a bug"
                    )
                return DUPLICATE

        conn.execute(
            "INSERT INTO meshlite_log(tbl, pk, col, val, hlc) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tbl, pk, col) DO UPDATE SET val = excluded.val, hlc = excluded.hlc",
            (*cell, change.val, change.hlc),
        )
        self._apply_value(conn, change)
        return NEW

    def _merge_tombstone(self, conn, change):
        current = conn.execute(
            "SELECT hlc FROM meshlite_log WHERE tbl = ? AND pk = ? AND col = ?",
            (change.tbl, change.pk, DELETED),
        ).fetchone()
        if current is not None:
            # Two devices deleted the same row: keep the newer tombstone, like any other cell.
            if change.hlc < current[0]:
                return OLD
            if change.hlc == current[0]:
                return DUPLICATE
            conn.execute(
                "UPDATE meshlite_log SET hlc = ? WHERE tbl = ? AND pk = ? AND col = ?",
                (change.hlc, change.tbl, change.pk, DELETED),
            )
            return NEW

        # For the app: is an edit made here lost to this delete? Only if the deleting device
        # can't have seen it: the edit is newer than the delete (a device that saw it would
        # have stamped its delete later), or that device hasn't reported having it.
        newest_own = conn.execute(
            "SELECT max(hlc) FROM meshlite_log WHERE tbl = ? AND pk = ? AND col != ? "
            "AND substr(hlc, -16) = ?",
            (change.tbl, change.pk, DELETED, self.site_id),
        ).fetchone()[0]
        if newest_own is not None:
            deleter_has_seen = self.known().get(site_of(change.hlc), {}).get(self.site_id, "")
            if newest_own > change.hlc or deleter_has_seen < newest_own:
                self._removed_own += 1
        conn.execute(
            "INSERT INTO meshlite_log(tbl, pk, col, val, hlc) VALUES (?, ?, ?, NULL, ?)",
            (change.tbl, change.pk, DELETED, change.hlc),
        )
        # The row's column entries can never win again: remove them, and the row.
        conn.execute(
            "DELETE FROM meshlite_log WHERE tbl = ? AND pk = ? AND col != ?",
            (change.tbl, change.pk, DELETED),
        )
        definition = self._tracked[change.tbl]
        conn.execute(
            f"DELETE FROM {quote(change.tbl)} WHERE {quote(definition.pk)} = ?", (change.pk,)
        )
        return NEW

    def _apply_value(self, conn, change):
        definition = self._tracked[change.tbl]
        table = quote(change.tbl)
        key = quote(definition.pk)
        column = quote(change.col)
        try:
            conn.execute(
                f"INSERT INTO {table}({key}, {column}) VALUES (?, ?) "
                f"ON CONFLICT({key}) DO UPDATE SET {column} = excluded.{column}",
                (change.pk, change.val),
            )
        except sqlite3.IntegrityError as error:
            # E.g. a CHECK or UNIQUE constraint. Rules that need agreement are step 6.
            raise MergeError(f"{change.tbl} refused a received value: {error}") from error
        # The column's type may convert the value (a number into text, say). The sender logged
        # the value after its own conversion, so a difference means the two devices don't
        # define this column the same way.
        stored = conn.execute(
            f"SELECT {column} FROM {table} WHERE {key} = ?", (change.pk,)
        ).fetchone()[0]
        if not same_value(stored, change.val):
            raise MergeError(
                f"{change.tbl}.{change.col} stored {stored!r:.30} for {change.val!r:.30}: "
                "the sender's table is defined differently"
            )


COPIED_FILE_MESSAGE = (
    "both databases have the same site id: one file was copied from the other. "
    "Run `meshlite init` on each device instead of copying the file."
)


def check_site(site_id):
    if not isinstance(site_id, str) or SITE_ID_PATTERN.match(site_id) is None:
        raise MergeError(f"bad site id: {site_id!r:.40}")
    return site_id


def trigger_sql(table, pk, columns):
    """The triggers that log local writes to `table`. Names are checked identifiers."""
    statements = []
    skip_while_merging = "meshlite_applying() = 0"
    upsert = "ON CONFLICT(tbl, pk, col) DO UPDATE SET val = excluded.val, hlc = excluded.hlc;"

    statements.append(
        f"CREATE TRIGGER IF NOT EXISTS meshlite_{table}_no_reuse BEFORE INSERT ON {quote(table)} "
        f"WHEN {skip_while_merging} AND EXISTS (SELECT 1 FROM meshlite_log "
        f"WHERE tbl = '{table}' AND pk = NEW.{quote(pk)} AND col = '{DELETED}') "
        f"BEGIN SELECT RAISE(ABORT, 'meshlite: this id was deleted and can''t be used again; "
        f"use db.new_id()'); END"
    )

    insert_lines = []
    for column in columns:
        insert_lines.append(
            f"INSERT INTO meshlite_log(tbl, pk, col, val, hlc) VALUES ('{table}', "
            f"NEW.{quote(pk)}, '{column}', NEW.{quote(column)}, meshlite_tick()) {upsert}"
        )
    statements.append(
        f"CREATE TRIGGER IF NOT EXISTS meshlite_{table}_insert AFTER INSERT ON {quote(table)} "
        f"WHEN {skip_while_merging} BEGIN {' '.join(insert_lines)} END"
    )

    for column in columns:
        # Only log a column whose value really changed (IS NOT also handles NULL).
        statements.append(
            f"CREATE TRIGGER IF NOT EXISTS meshlite_{table}_update_{column} "
            f"AFTER UPDATE OF {quote(column)} ON {quote(table)} "
            f"WHEN {skip_while_merging} AND OLD.{quote(column)} IS NOT NEW.{quote(column)} "
            f"BEGIN INSERT INTO meshlite_log(tbl, pk, col, val, hlc) VALUES ('{table}', "
            f"NEW.{quote(pk)}, '{column}', NEW.{quote(column)}, meshlite_tick()) {upsert} END"
        )

    # A delete leaves a tombstone and removes the row's column entries.
    statements.append(
        f"CREATE TRIGGER IF NOT EXISTS meshlite_{table}_delete AFTER DELETE ON {quote(table)} "
        f"WHEN {skip_while_merging} BEGIN "
        f"INSERT INTO meshlite_log(tbl, pk, col, val, hlc) VALUES ('{table}', "
        f"OLD.{quote(pk)}, '{DELETED}', NULL, meshlite_tick()) {upsert} "
        f"DELETE FROM meshlite_log WHERE tbl = '{table}' AND pk = OLD.{quote(pk)} "
        f"AND col != '{DELETED}'; END"
    )
    statements.append(
        f"CREATE TRIGGER IF NOT EXISTS meshlite_{table}_no_key_change "
        f"BEFORE UPDATE OF {quote(pk)} ON {quote(table)} "
        f"WHEN OLD.{quote(pk)} IS NOT NEW.{quote(pk)} BEGIN SELECT RAISE(ABORT, "
        f"'meshlite: changing a primary key is not supported'); END"
    )
    return statements


def init_notes(db):
    """The demo notes table."""
    with db.write() as conn:
        conn.execute(NOTES_SCHEMA)
    db.track("notes")
