"""Glue: meshlite Studio's API. A data browser and sync inspector for any synced table,
served by `meshlite serve` at /studio (like Prisma Studio next to an app).

    GET    /api/tables                     synced tables with their columns and row counts
    GET    /api/tables/T/rows              rows, with who changed each cell last and when
    POST   /api/tables/T/rows              {values} -> {id}   (id from db.new_id())
    POST   /api/tables/T/rows/ID           {values}           change some cells
    DELETE /api/tables/T/rows/ID
    GET    /api/changes?limit=N            the change log, newest first

Values are sent as JSON: text, numbers or null. Blobs are shown as {"$blob": size}.
"""

import sqlite3
from urllib.parse import parse_qs, urlparse

from .db import DELETED, MeshliteError, SchemaError
from .hlc import parse_hlc

MAX_VALUE_CHARS = 200_000
MAX_CHANGES = 2000


def json_value(value):
    if isinstance(value, bytes):
        return {"$blob": len(value)}
    return value


def stamp(hlc, names, own_site):
    """A timestamp as the page shows it: when, and which device."""
    at, _, site = parse_hlc(hlc)
    return {"at": at, "by": site, "by_name": names.get(site, site[:6]), "here": site == own_site}


def handle(handler, method):
    """Answer a Studio API request. Returns False if the path isn't one of ours."""
    parsed = urlparse(handler.path)
    parts = [part for part in parsed.path.split("/") if part]
    if parts[:2] == ["api", "tables"]:
        try:
            return tables_request(handler, method, parts[2:])
        except SchemaError as error:
            handler.send_json(404, {"error": str(error)})
            return True
    if parts == ["api", "changes"] and method == "GET":
        query = parse_qs(parsed.query)
        try:
            limit = min(MAX_CHANGES, max(1, int(query.get("limit", ["300"])[0])))
        except ValueError:
            limit = 300
        list_changes(handler, limit)
        return True
    return False


def tables_request(handler, method, rest):
    node = handler.node
    if not rest and method == "GET":
        db = node.open_db()
        try:
            tables = []
            for table in db.tables:
                info = db.table_info(table)
                tables.append({"name": table, "pk": info["pk"], "columns": info["columns"],
                               "rows": len(db.rows(table))})
        finally:
            db.close()
        handler.send_json(200, {"tables": tables})
        return True

    table = rest[0]
    if rest[1:] == ["rows"]:
        if method == "GET":
            list_rows(handler, table)
            return True
        if method == "POST":
            values = read_values(handler)
            if values is not None:
                write_row(handler, table, None, values)
            return True
    if len(rest) == 3 and rest[1] == "rows":
        row_id = rest[2]
        if method == "POST":
            values = read_values(handler)
            if values is not None:
                write_row(handler, table, row_id, values)
            return True
        if method == "DELETE":
            delete_row(handler, table, row_id)
            return True
    return False


def list_rows(handler, table):
    node = handler.node
    names = node.device_names()
    db = node.open_db()
    try:
        info = db.table_info(table)
        versions = db.cell_versions(table)
        rows = []
        for row in db.rows(table):
            row_id = row[0]
            values = {}
            changed = {}
            for column, value in zip(info["columns"], row[1:]):
                values[column] = json_value(value)
                hlc = versions.get(row_id, {}).get(column)
                if hlc is not None:
                    changed[column] = stamp(hlc, names, db.site_id)
            rows.append({"id": row_id, "values": values, "changed": changed})
        deleted = {}
        for row_id, hlc in db.deleted_rows(table).items():
            deleted[row_id] = stamp(hlc, names, db.site_id)
        for row_id in node.deleted_here:
            deleted.setdefault(row_id, {"at": None, "by": db.site_id, "by_name": node.name,
                                        "here": True})
        handler.send_json(200, {"table": table, "pk": info["pk"], "columns": info["columns"],
                                "rows": rows, "deleted": deleted, "digest": db.digest(),
                                "site": db.site_id})
    finally:
        db.close()


def read_values(handler):
    body = handler.read_json()
    if body is None:
        return None
    values = body.get("values")
    if not isinstance(values, dict):
        handler.send_json(400, {"error": "expected {\"values\": {column: value}}"})
        return None
    for column, value in values.items():
        ok = value is None or isinstance(value, (int, float, str)) and not isinstance(value, bool)
        if not ok or (isinstance(value, str) and len(value) > MAX_VALUE_CHARS):
            handler.send_json(400, {"error": f"{column}: values must be text, a number or null"})
            return None
    return values


def write_row(handler, table, row_id, values):
    """Insert a row (row_id None: a new id from db.new_id()) or change some of its cells."""
    node = handler.node
    db = node.open_db()
    is_new = row_id is None
    try:
        info = db.table_info(table)
        for column in values:
            if column not in info["columns"]:
                handler.send_json(400, {"error": f"{table} has no column {column!r}"})
                return
        # Table and column names come from the table's definition (checked above), never
        # from the request as-is, so they are safe to put in the SQL.
        pk = info["pk"]
        try:
            with db.write() as conn:
                if is_new:
                    row_id = db.new_id()
                    columns = [pk, *values]
                    names = ", ".join(f'"{column}"' for column in columns)
                    holes = ", ".join("?" for _ in columns)
                    conn.execute(f'INSERT INTO "{table}"({names}) VALUES ({holes})',
                                 (row_id, *values.values()))
                else:
                    exists = conn.execute(f'SELECT 1 FROM "{table}" WHERE "{pk}" = ?',
                                          (row_id,)).fetchone()
                    if exists is None:
                        handler.send_json(404, {"error": "This row was deleted on another device."})
                        return
                    for column, value in values.items():
                        conn.execute(f'UPDATE "{table}" SET "{column}" = ? WHERE "{pk}" = ?',
                                     (value, row_id))
        except (MeshliteError, sqlite3.DatabaseError) as error:  # a constraint, a reused id
            handler.send_json(400, {"error": str(error)})
            return
    finally:
        db.close()
    node.events.add("local", text=f"{'added a row to' if is_new else 'changed a row in'} {table}")
    node.poke()
    handler.send_json(200, {"id": row_id})


def delete_row(handler, table, row_id):
    node = handler.node
    db = node.open_db()
    try:
        pk = db.table_info(table)["pk"]
        with db.write() as conn:
            conn.execute(f'DELETE FROM "{table}" WHERE "{pk}" = ?', (row_id,))
    finally:
        db.close()
    node.deleted_here.append(row_id)
    del node.deleted_here[:-100]
    node.events.add("local", text=f"deleted a row in {table}")
    node.poke()
    handler.send_json(200, {"ok": True})


def list_changes(handler, limit):
    node = handler.node
    names = node.device_names()
    db = node.open_db()
    try:
        entries = []
        changes = db.changes()
        for change in reversed(changes[-limit:]):
            entry = stamp(change.hlc, names, db.site_id)
            entry.update({
                "table": change.tbl,
                "row": change.pk,
                "column": None if change.col == DELETED else change.col,
                "deleted": change.col == DELETED,
                "value": json_value(change.val),
                "hlc": change.hlc,
            })
            entries.append(entry)
        handler.send_json(200, {"changes": entries, "total": len(changes),
                                "seen": db.seen(), "site": db.site_id})
    finally:
        db.close()
