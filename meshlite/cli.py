"""Glue: the meshlite command line.

    meshlite init [--name NAME]     create notes.db for this device
    meshlite serve                  run the notes app, the dashboard and syncing (Ctrl+C stops)
    meshlite peers                  devices on this network
    meshlite status                 what this device has, and how far it has seen each device
    meshlite sync [HOST[:PORT]]     sync once: with HOST, or with every device found on the network
    meshlite add "Title" "Body"     add a note (prints its id)
    meshlite edit ID --title T --body B   (ID: the full id or any unique part of it)
    meshlite delete ID
    meshlite list
    meshlite forget SITE            remove a device that will never come back
    meshlite digest                 fingerprint of the data; equal on two devices = identical
    meshlite demo [--headless]      the scripted three-device demo (its own devices; no --db)

Every command takes --db PATH (default: notes.db in the current folder).
"""

import argparse
import json
import os
import signal
import sys
import time
import urllib.request

from .app import make_app
from .db import MeshDB, MeshliteError, init_notes
from .hlc import parse_hlc
from .net import DEFAULT_PORT, SyncError, hello, sync_with_peer
from .node import browse, default_device_name, local_addresses


def open_db(path, must_exist=True):
    if must_exist and not os.path.exists(path):
        sys.exit(f"{path} doesn't exist yet: run `meshlite init` first")
    return MeshDB(path)


def short(text, width=40):
    text = "" if text is None else str(text).replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def ago(hlc):
    seconds = max(0, time.time() - parse_hlc(hlc)[0] / 1000)
    if seconds < 60:
        return f"{seconds:.0f} s ago"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min ago"
    return f"{seconds / 3600:.1f} h ago"


def local_server(db):
    """The running `meshlite serve` for this database, as (port, /api/node answer), or None."""
    port = db.setting("port")
    if port is None:
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/node", timeout=0.5) as response:
            status = json.loads(response.read())
    except (OSError, ValueError):
        return None
    if status.get("site") != db.site_id:
        return None  # something else is on that port now
    return int(port), status


def tell_server(db):
    """If this device is serving, ask it to sync the change we just made right away."""
    server = local_server(db)
    if server is None:
        return
    request = urllib.request.Request(f"http://127.0.0.1:{server[0]}/api/sync-now", data=b"{}",
                                     method="POST")
    try:
        urllib.request.urlopen(request, timeout=0.5).close()
    except OSError:
        pass  # it will sync at its next interval anyway


# ------------------------------------------------------------------------------------
# Commands
# ------------------------------------------------------------------------------------


def command_init(args):
    if os.path.exists(args.db):
        db = open_db(args.db)
        print(f"{args.db} already exists: {db.setting('name', default_device_name())} "
              f"(site {db.site_id})")
        return
    db = open_db(args.db, must_exist=False)
    init_notes(db)
    db.set_setting("name", args.name or default_device_name())
    print(f"created {args.db} for {db.setting('name')} (site {db.site_id})")
    print("next: `meshlite serve`, then open http://localhost:8470")


def stop_on_sigterm(signal_number, frame):
    raise KeyboardInterrupt


def command_serve(args):
    db = open_db(args.db)
    try:
        node = make_app(args.db, host=args.host, port=args.port, peers=args.peer,
                        discover=not args.no_mdns)
    except OSError as error:
        sys.exit(f"can't listen on {args.host}:{args.port}: {error.strerror} "
                 "(another `meshlite serve` running? try --port)")
    db.set_setting("port", node.port)
    print(f"{node.name} (site {db.site_id})")
    print(f"  notes:      http://localhost:{node.port}")
    print(f"  dashboard:  http://localhost:{node.port}/dashboard")
    if args.host in ("0.0.0.0", ""):
        addresses = [ip for ip in local_addresses() if ip != "127.0.0.1"]
        if addresses:
            print(f"  other devices reach this one at {addresses[0]}:{node.port}")
    print("no encryption or authentication yet: use a network you trust. Ctrl+C stops.",
          flush=True)
    # A plain `kill` (SIGTERM) stops cleanly too, so the mDNS advertisement is withdrawn.
    signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        last_seen = 0
        node.start()
        while True:
            time.sleep(0.5)
            for event in node.events.after(last_seen):
                last_seen = event["n"]
                details = []
                for key, value in event.items():
                    if key not in ("n", "time", "kind"):
                        details.append(f"{key} {value}")
                print(f"{event['kind']}: {', '.join(details)}", flush=True)
    except KeyboardInterrupt:
        print("stopped")
    finally:
        node.stop()


def command_peers(args):
    db = open_db(args.db)
    server = local_server(db)
    if server is not None:
        _, status = server
        if not status["peers"]:
            print("this device is serving but hasn't found other devices yet")
        for peer in status["peers"]:
            same = "same data" if peer["same_data"] else "different data"
            print(f"{peer['name']:<22} {peer['address']:<22} {peer['state']:<12} "
                  f"found by {peer['source']:<9} {same}")
        return
    print("looking for devices on this network for 3 s (mDNS)…")
    found = browse(3.0)
    found = [entry for entry in found if entry[0] != db.site_id]
    if not found:
        print("none found. Is `meshlite serve` running on them, on the same Wi-Fi? "
              "If the network blocks discovery, use `meshlite sync HOST`.")
    for site, name, addresses in found:
        print(f"{name or site[:6]:<22} {', '.join(addresses)}  (site {site})")


def command_status(args):
    db = open_db(args.db)
    print(f"{db.setting('name', default_device_name())}, site {db.site_id}, file {args.db}")
    for table in db.tables:
        print(f"  {table}: {len(db.rows(table))} rows")
    print(f"  log entries: {len(db.changes())}, deleted-row markers: {db.tombstone_count()}")
    print(f"  digest: {db.digest()}")
    seen = db.seen()
    if seen:
        print("  has every change up to:")
        for site, hlc in sorted(seen.items(), key=lambda item: item[1], reverse=True):
            label = "this device" if site == db.site_id else site
            print(f"    {label:<18} {ago(hlc)}")
    known = db.known()
    if known:
        print(f"  devices known: {len(known)} ({', '.join(site[:6] for site in sorted(known))})")
    server = local_server(db)
    if server is None:
        print("  not serving (run `meshlite serve` to sync in the background)")
    else:
        port, status = server
        state = "OFFLINE (switch on)" if status["offline"] else "online"
        print(f"  serving on port {port}, {state}, {len(status['peers'])} peers")


def command_sync(args):
    db = open_db(args.db)
    targets = []
    if args.peer:
        targets.append((args.peer, args.peer))
    else:
        print("looking for devices on this network for 3 s (mDNS)…")
        for site, name, addresses in browse(3.0):
            if site == db.site_id:
                continue
            # The first address that is really that device (not, say, our own 127.0.0.1).
            for address in addresses:
                try:
                    if hello(address, timeout=2).get("site") == site:
                        targets.append((name or site[:6], address))
                        break
                except SyncError:
                    continue
        if not targets:
            sys.exit("no devices found. Give an address: `meshlite sync 192.168.1.23`")
    failed = False
    for label, address in targets:
        try:
            result = sync_with_peer(db, address)
        except SyncError as error:
            print(f"{label}: sync failed: {error}")
            failed = True
            continue
        print(f"{label}: got {result.pulled_new} new, sent {result.pushed_new} new, "
              f"{result.bytes_sent} B out, {result.bytes_received} B in, "
              f"{result.elapsed_ms:.0f} ms")
        if result.dropped_for_deleted:
            print(f"  {result.dropped_for_deleted} edits were to notes deleted on the other "
                  "side, so they were dropped (a delete wins over an edit)")
    print(f"digest {db.digest()}")
    if failed:
        sys.exit(1)


def command_add(args):
    db = open_db(args.db)
    with db.write() as conn:
        note_id = db.new_id()  # '<site id>-<n>': no other device makes the same id
        conn.execute(
            "INSERT INTO notes(id, title, body) VALUES (?, ?, ?)", (note_id, args.title, args.body)
        )
    tell_server(db)
    print(note_id)


def find_note(db, fragment):
    """The one note whose id contains `fragment`; exits with a message otherwise."""
    matches = []
    for row in db.rows("notes"):
        if fragment in row[0]:
            matches.append(row[0])
    if fragment in matches:
        return fragment
    if not matches:
        sys.exit(f"no note with an id containing {fragment!r}")
    if len(matches) > 1:
        sys.exit(f"{fragment!r} matches {len(matches)} notes: give more of the id")
    return matches[0]


def command_edit(args):
    if args.title is None and args.body is None:
        sys.exit("nothing to change: give --title and/or --body")
    db = open_db(args.db)
    note_id = find_note(db, args.id)
    with db.write() as conn:
        if args.title is not None:
            conn.execute("UPDATE notes SET title = ? WHERE id = ?", (args.title, note_id))
        if args.body is not None:
            conn.execute("UPDATE notes SET body = ? WHERE id = ?", (args.body, note_id))
    tell_server(db)
    print(f"updated {note_id}")


def command_delete(args):
    db = open_db(args.db)
    note_id = find_note(db, args.id)
    with db.write() as conn:
        conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
    tell_server(db)
    print(f"deleted {note_id}")


def command_list(args):
    db = open_db(args.db)
    rows = db.rows("notes")
    if not rows:
        print("(no notes)")
    for note_id, title, body in rows:
        print(f"{note_id}  {short(title, 24):<24}  {short(body)}")


def command_forget(args):
    db = open_db(args.db)
    db.forget(args.site)
    print(f"forgot {args.site}: it no longer holds back cleanup, and its syncs are refused")


def command_demo(args):
    from . import demo

    sys.exit(demo.main(headless=args.headless, port=args.port, open_browser=not args.no_browser))


def command_digest(args):
    db = open_db(args.db)
    print(f"{db.digest()}  ({len(db.rows('notes'))} notes, {len(db.changes())} log entries, "
          f"{db.tombstone_count()} tombstones, site {db.site_id})")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="meshlite", description=__doc__.split("\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=__doc__.split("\n", 2)[2])
    parser.add_argument("--db", default="notes.db", help="database file (default: notes.db)")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create the database for this device")
    init.add_argument("--name", help="this device's name (default: the computer's name)")
    init.set_defaults(run=command_init)

    serve = commands.add_parser("serve", help="run the notes app, dashboard and syncing")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument("--peer", action="append", default=[],
                       help="a peer's address (HOST:PORT); repeat for more. Needed only where "
                            "the network blocks discovery")
    serve.add_argument("--no-mdns", action="store_true", help="don't advertise or look by mDNS")
    serve.set_defaults(run=command_serve)

    commands.add_parser("peers", help="devices on this network").set_defaults(run=command_peers)
    commands.add_parser("status", help="what this device has").set_defaults(run=command_status)

    sync = commands.add_parser("sync", help="sync once")
    sync.add_argument("peer", nargs="?", help="address like 192.168.1.5 or 192.168.1.5:8470")
    sync.set_defaults(run=command_sync)

    add = commands.add_parser("add", help="add a note")
    add.add_argument("title")
    add.add_argument("body", nargs="?", default="")
    add.set_defaults(run=command_add)

    edit = commands.add_parser("edit", help="change a note")
    edit.add_argument("id")
    edit.add_argument("--title")
    edit.add_argument("--body")
    edit.set_defaults(run=command_edit)

    remove = commands.add_parser("delete", help="delete a note on every device")
    remove.add_argument("id")
    remove.set_defaults(run=command_delete)

    commands.add_parser("list", help="show notes").set_defaults(run=command_list)

    forget = commands.add_parser("forget", help="remove a device that will never come back")
    forget.add_argument("site")
    forget.set_defaults(run=command_forget)

    commands.add_parser("digest", help="fingerprint of the data").set_defaults(run=command_digest)

    demo = commands.add_parser("demo", help="the scripted three-device demo")
    demo.add_argument("--headless", action="store_true",
                      help="run the scenario in the terminal and report the checks")
    demo.add_argument("--port", type=int, default=8480, help="the demo page's port")
    demo.add_argument("--no-browser", action="store_true", help="don't open the browser")
    demo.set_defaults(run=command_demo)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except MeshliteError as error:
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
