"""The sync layer on top of SQLite: change log, triggers and the merge rule.

How it fits together:
- The app writes to its own tables (here: notes) inside `with db.write() as conn:`.
- Triggers copy every inserted or changed column into meshlite_log, stamped with a
  hybrid logical clock (HLC) timestamp.
- Devices swap log entries. merge() adds the ones it hasn't seen and, for each cell
  (table, row, column), shows the value with the largest timestamp.

Why it converges: a device's log is a set of entries, and merging is set union, so the order
and repetition of merges don't matter. The table shows, for each cell, the entry with the
largest timestamp in that set. Two devices with the same set show the same table.
"""

import hashlib
import json
import math
import re
import secrets
import sqlite3
from contextlib import contextmanager
from typing import Any, NamedTuple

from .hlc import HLCError, next_hlc, parse_hlc, wall_clock_ms

# A received timestamp further ahead of our wall clock than this is refused: a device with a
# wrong clock would otherwise win every conflict until real time catches up with it.
MAX_DRIFT_MS = 60_000

# Plain identifiers only: they are written into trigger SQL, so nothing that needs quoting.
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

INTERNAL_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS meshlite_meta(
           key TEXT PRIMARY KEY,
           value TEXT NOT NULL)""",
    # pk and val have no declared type, so SQLite stores them exactly as given.
    """CREATE TABLE IF NOT EXISTS meshlite_log(
           seq INTEGER PRIMARY KEY AUTOINCREMENT,
           tbl TEXT NOT NULL,
           pk NOT NULL,
           col TEXT NOT NULL,
           val,
           hlc TEXT NOT NULL,
           UNIQUE(tbl, pk, col, hlc))""",
    "CREATE INDEX IF NOT EXISTS meshlite_log_by_hlc ON meshlite_log(hlc)",
    """CREATE TABLE IF NOT EXISTS meshlite_tracked(
           tbl TEXT PRIMARY KEY,
           pk TEXT NOT NULL,
           columns TEXT NOT NULL)""",
]

NOTES_SCHEMA = "CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY, title TEXT, body TEXT)"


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
    col: str
    val: Any
    hlc: str


class TrackedTable(NamedTuple):
    pk: str
    pk_affinity: str  # "TEXT" or "INTEGER"
    columns: tuple  # every synced column except the primary key


def quote(identifier):
    # Identifiers are already checked against IDENTIFIER_PATTERN; quoting also guards keywords.
    return f'"{identifier}"'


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
        self._last_hlc = None
        self._tick_error = None
        self.conn.create_function("meshlite_tick", 0, self._tick)
        self.conn.create_function("meshlite_applying", 0, self._applying_flag)

        # Plain transaction: write() reads meshlite_log, which may not exist yet.
        with self._transaction() as conn:
            for statement in INTERNAL_SCHEMA:
                conn.execute(statement)
            row = conn.execute("SELECT value FROM meshlite_meta WHERE key = 'site_id'").fetchone()
            if row is None:
                site_id = secrets.token_hex(8)  # 16 lowercase hex characters
                conn.execute(
                    "INSERT INTO meshlite_meta(key, value) VALUES ('site_id', ?)", (site_id,)
                )
            else:
                site_id = row[0]
        self.site_id = site_id
        self._tracked = self._load_tracked()

    def close(self):
        self.conn.close()

    # --------------------------------------------------------------------------------
    # Writing
    # --------------------------------------------------------------------------------

    @contextmanager
    def write(self):
        """Every change goes through here: it holds SQLite's write lock for the whole block.

        The clock is reloaded from the log after taking the lock. Another process (or another
        MeshDB on the same file) may have written since we last looked, and our new timestamps
        must sort after its entries.
        """
        if self._in_write:
            raise MeshliteError("db.write() blocks can't be nested")
        self._tick_error = None
        try:
            with self._transaction() as conn:
                self._in_write = True
                self._last_hlc = conn.execute("SELECT max(hlc) FROM meshlite_log").fetchone()[0]
                yield conn
        except sqlite3.OperationalError as error:
            # SQLite hides exceptions raised inside our trigger functions behind a generic
            # "user-defined function raised exception". Show the real reason instead.
            if self._tick_error is not None:
                raise self._tick_error from error
            raise
        finally:
            self._in_write = False
            self._last_hlc = None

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
        return self._last_hlc

    def _applying_flag(self):
        # 1 while merge() writes received values, so the triggers don't log them a second time.
        return 1 if self._applying else 0

    # --------------------------------------------------------------------------------
    # Choosing which tables sync
    # --------------------------------------------------------------------------------

    def track(self, table):
        """Install the triggers that log changes to `table`. Safe to call again."""
        definition = self._read_definition(table)
        with self.write() as conn:
            row = conn.execute(
                "SELECT pk, columns FROM meshlite_tracked WHERE tbl = ?", (table,)
            ).fetchone()
            if row is not None:
                return  # already tracked; _read_definition checked the columns still match
            for statement in trigger_sql(table, definition.pk, definition.columns):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO meshlite_tracked(tbl, pk, columns) VALUES (?, ?, ?)",
                (table, definition.pk, json.dumps(list(definition.columns))),
            )
        self._tracked[table] = definition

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
        pk_affinity = column_affinity(pk_type)
        if pk_affinity not in ("TEXT", "INTEGER"):
            raise SchemaError(f"{table}.{pk}: the primary key must be TEXT or INTEGER")
        if not columns:
            raise SchemaError(f"{table} has no columns to sync besides its key")

        row = self.conn.execute(
            "SELECT pk, columns FROM meshlite_tracked WHERE tbl = ?", (table,)
        ).fetchone()
        if row is not None and (row[0] != pk or json.loads(row[1]) != columns):
            raise SchemaError(f"{table} changed since it was tracked (schema changes are step 5)")
        return TrackedTable(pk, pk_affinity, tuple(columns))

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
            "SELECT tbl, pk, col, val, hlc FROM meshlite_log ORDER BY seq"
        ).fetchall()
        return [Change(*row) for row in rows]

    def rows(self, table):
        definition = self._tracked_table(table)
        names = ", ".join(quote(name) for name in (definition.pk, *definition.columns))
        sql = f"SELECT {names} FROM {quote(table)} ORDER BY {quote(definition.pk)}"
        return self.conn.execute(sql).fetchall()

    def digest(self, table):
        """SHA-256 of the table's rows in key order. Equal digests = identical tables.

        repr() of None, int, float, str and bytes is the same on every machine running Python 3.
        """
        return hashlib.sha256(repr(self.rows(table)).encode("utf-8")).hexdigest()

    def _tracked_table(self, table):
        if table not in self._tracked:
            raise SchemaError(f"{table!r} is not a synced table")
        return self._tracked[table]

    # --------------------------------------------------------------------------------
    # Merging
    # --------------------------------------------------------------------------------

    def merge(self, changes):
        """Add received changes. Returns how many were new.

        All or nothing: if any change is refused, the whole batch is rolled back.
        """
        new_count = 0
        with self.write() as conn:
            self._applying = True
            try:
                now_ms = self.now_ms()
                for change in changes:
                    change = self._check_change(change, now_ms)
                    if self._merge_one(conn, change):
                        new_count += 1
            finally:
                self._applying = False
        return new_count

    def _check_change(self, change, now_ms):
        if not isinstance(change, tuple) or len(change) != 5:
            raise MergeError(f"a change must have 5 fields: {change!r}")
        change = Change(*change)

        if change.tbl not in self._tracked:
            raise MergeError(f"unknown table {change.tbl!r}")
        definition = self._tracked[change.tbl]
        if change.col not in definition.columns:
            raise MergeError(f"unknown column {change.tbl}.{change.col!s:.40}")

        # The key must have the type this table stores, or the same row would show up as two
        # different cells in the log (5 and '5'), and devices could pick different winners.
        if definition.pk_affinity == "TEXT":
            key_ok = isinstance(change.pk, str)
        else:
            key_ok = isinstance(change.pk, int) and is_sqlite_value(change.pk)
        if not key_ok:
            raise MergeError(f"{change.tbl}: key {change.pk!r} must be {definition.pk_affinity}")
        if not is_sqlite_value(change.val):
            raise MergeError(f"not a value SQLite can store: {change.val!r:.40}")

        try:
            physical_ms, _, site_id = parse_hlc(change.hlc)
        except HLCError as error:
            raise MergeError(str(error)) from error
        ahead_ms = physical_ms - now_ms
        if ahead_ms > self.max_drift_ms:
            raise ClockDriftError(
                f"a change from device {site_id} is {ahead_ms / 1000:.0f} s ahead of this "
                f"device's clock (limit {self.max_drift_ms / 1000:.0f} s). "
                "Check the date and time settings on both devices."
            )
        return change

    def _merge_one(self, conn, change):
        """Add one checked change to the log; show it if it's the newest for its cell."""
        cell = (change.tbl, change.pk, change.col)
        newest_before = conn.execute(
            "SELECT max(hlc) FROM meshlite_log WHERE tbl = ? AND pk = ? AND col = ?", cell
        ).fetchone()[0]

        inserted = conn.execute(
            "INSERT OR IGNORE INTO meshlite_log(tbl, pk, col, val, hlc) VALUES (?, ?, ?, ?, ?)",
            (*cell, change.val, change.hlc),
        ).rowcount
        if inserted == 0:
            # Seen before. Same cell and timestamp must mean the same value: only one device
            # makes a given timestamp, once.
            existing = conn.execute(
                "SELECT val FROM meshlite_log WHERE tbl = ? AND pk = ? AND col = ? AND hlc = ?",
                (*cell, change.hlc),
            ).fetchone()[0]
            if not same_value(existing, change.val):
                raise MergeError(
                    f"two different values with the same timestamp for {change.tbl}.{change.col} "
                    f"of row {change.pk!r}: a copied database file or a bug"
                )
            return False

        if newest_before is None or change.hlc > newest_before:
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
        return True


def trigger_sql(table, pk, columns):
    """The triggers that log local writes to `table`. Names are checked identifiers."""
    statements = []
    skip_while_merging = "meshlite_applying() = 0"

    insert_lines = []
    for column in columns:
        insert_lines.append(
            f"INSERT INTO meshlite_log(tbl, pk, col, val, hlc) "
            f"VALUES ('{table}', NEW.{quote(pk)}, '{column}', NEW.{quote(column)}, meshlite_tick());"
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
            f"BEGIN INSERT INTO meshlite_log(tbl, pk, col, val, hlc) "
            f"VALUES ('{table}', NEW.{quote(pk)}, '{column}', NEW.{quote(column)}, meshlite_tick()); END"
        )

    statements.append(
        f"CREATE TRIGGER IF NOT EXISTS meshlite_{table}_no_delete BEFORE DELETE ON {quote(table)} "
        f"WHEN {skip_while_merging} BEGIN SELECT RAISE(ABORT, "
        f"'meshlite: deletes are not synced yet (tombstones come in step 2), delete refused'); END"
    )
    statements.append(
        f"CREATE TRIGGER IF NOT EXISTS meshlite_{table}_no_key_change "
        f"BEFORE UPDATE OF {quote(pk)} ON {quote(table)} "
        f"WHEN OLD.{quote(pk)} IS NOT NEW.{quote(pk)} BEGIN SELECT RAISE(ABORT, "
        f"'meshlite: changing a primary key is not supported'); END"
    )
    return statements


def init_notes(db):
    """The demo table for step 1."""
    with db.write() as conn:
        conn.execute(NOTES_SCHEMA)
    db.track("notes")
