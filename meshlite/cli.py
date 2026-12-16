"""Glue: a small command line for the step 1 two-laptop test.

    meshlite init                      create notes.db with a new site id
    meshlite add "Title" "Body"        add a note (prints its id)
    meshlite edit ID --title T --body B
    meshlite list
    meshlite serve [--port 8470]       let peers sync with this laptop
    meshlite sync 192.168.1.5[:8470]   swap changes with a peer that is serving
    meshlite digest                    fingerprint of the notes table; equal = identical

Every command takes --db PATH (default: notes.db in the current folder).
"""

import argparse
import os
import sys
import uuid

from .db import MeshDB, MeshliteError, init_notes
from .net import DEFAULT_PORT, SyncError, make_server, sync_with_peer


def open_db(path, must_exist=True):
    if must_exist and not os.path.exists(path):
        sys.exit(f"{path} doesn't exist yet: run `meshlite init` first")
    return MeshDB(path)


def short(text, width=40):
    text = "" if text is None else str(text).replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def command_init(args):
    if os.path.exists(args.db):
        db = open_db(args.db)
        print(f"{args.db} already exists (site {db.site_id})")
        return
    db = open_db(args.db, must_exist=False)
    init_notes(db)
    print(f"created {args.db}, site {db.site_id}")


def command_add(args):
    db = open_db(args.db)
    # Random ids so two laptops adding notes offline don't pick the same one.
    # (Ids that provably can't collide are step 2.)
    note_id = uuid.uuid4().hex[:12]
    with db.write() as conn:
        conn.execute(
            "INSERT INTO notes(id, title, body) VALUES (?, ?, ?)", (note_id, args.title, args.body)
        )
    print(note_id)


def command_edit(args):
    if args.title is None and args.body is None:
        sys.exit("nothing to change: give --title and/or --body")
    db = open_db(args.db)
    with db.write() as conn:
        found = conn.execute("SELECT 1 FROM notes WHERE id = ?", (args.id,)).fetchone()
        if found is None:
            sys.exit(f"no note with id {args.id}")
        if args.title is not None:
            conn.execute("UPDATE notes SET title = ? WHERE id = ?", (args.title, args.id))
        if args.body is not None:
            conn.execute("UPDATE notes SET body = ? WHERE id = ?", (args.body, args.id))
    print(f"updated {args.id}")


def command_list(args):
    db = open_db(args.db)
    rows = db.rows("notes")
    if not rows:
        print("(no notes)")
    for note_id, title, body in rows:
        print(f"{note_id}  {short(title, 24):<24}  {short(body)}")


def command_serve(args):
    db = open_db(args.db)
    # flush=True: show each merge at once, also when the output goes to a file.
    try:
        server = make_server(args.db, host=args.host, port=args.port,
                             log=lambda message: print(message, flush=True))
    except OSError as error:
        sys.exit(f"can't listen on {args.host}:{args.port}: {error.strerror} "
                 "(another `meshlite serve` running? try --port)")
    print(f"serving {args.db} (site {db.site_id}) on {args.host}:{args.port}; Ctrl+C to stop")
    print("no encryption or authentication yet: use a network you trust", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopped")


def command_sync(args):
    db = open_db(args.db)
    try:
        result = sync_with_peer(db, args.peer)
    except SyncError as error:
        sys.exit(f"sync failed: {error}")
    print(
        f"synced with {result.peer_site}: got {result.pulled_new} new, "
        f"sent {result.pushed_new} new, {result.bytes_sent} B out, "
        f"{result.bytes_received} B in, {result.elapsed_ms:.0f} ms"
    )
    print(f"digest {db.digest('notes')}")


def command_digest(args):
    db = open_db(args.db)
    print(f"{db.digest('notes')}  ({len(db.rows('notes'))} notes, "
          f"{len(db.changes())} log entries, site {db.site_id})")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="meshlite", description=__doc__.split("\n")[0])
    parser.add_argument("--db", default="notes.db", help="database file (default: notes.db)")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("init", help="create the database").set_defaults(run=command_init)

    add = commands.add_parser("add", help="add a note")
    add.add_argument("title")
    add.add_argument("body", nargs="?", default="")
    add.set_defaults(run=command_add)

    edit = commands.add_parser("edit", help="change a note")
    edit.add_argument("id")
    edit.add_argument("--title")
    edit.add_argument("--body")
    edit.set_defaults(run=command_edit)

    commands.add_parser("list", help="show notes").set_defaults(run=command_list)

    serve = commands.add_parser("serve", help="accept syncs from peers")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.set_defaults(run=command_serve)

    sync = commands.add_parser("sync", help="swap changes with a serving peer")
    sync.add_argument("peer", help="address like 192.168.1.5 or 192.168.1.5:8470")
    sync.set_defaults(run=command_sync)

    commands.add_parser("digest", help="fingerprint of the notes table").set_defaults(
        run=command_digest
    )

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except MeshliteError as error:
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
