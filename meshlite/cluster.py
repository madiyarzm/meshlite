"""Several real `meshlite serve` processes on this machine, with random disconnects.

    python -m meshlite.cluster                     4 devices, mDNS, 6 disconnect rounds
    python -m meshlite.cluster --devices 3 --rounds 10 --no-mdns

Unlike the simulator, these are separate processes talking real HTTP, finding each other with
real mDNS (or, with --no-mdns, each given the previous device's address). Each round:
1. random devices go offline (the offline switch), one of them for several rounds in a row;
2. random edits, inserts and deletes land on random devices, online or not;
3. everyone comes back online, and the time until all devices report the same digest is
   measured.
At the end it waits for tombstone cleanup and checks every database with verify().
Exit code 1 if anything fails.
"""

import argparse
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

from .db import MeshDB, init_notes

CONVERGE_TIMEOUT_S = 60


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def call(port, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                     method="GET" if body is None else "POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def digests(ports):
    found = set()
    for port in ports:
        found.add(call(port, "/sync/hello")["digest"])
    return found


def random_change(rng, path):
    """Edit, add or delete a note directly in a device's database file. Another process (the
    device's server) has the file open too; the write lock keeps them in order."""
    db = MeshDB(path)
    try:
        rows = db.rows("notes")
        roll = rng.random()
        with db.write() as conn:
            if rows and roll < 0.2:
                conn.execute("DELETE FROM notes WHERE id = ?", (rng.choice(rows)[0],))
            elif rows and roll < 0.7:
                column = rng.choice(["title", "body"])
                conn.execute(f"UPDATE notes SET {column} = ? WHERE id = ?",
                             (f"edit {rng.randint(0, 9999)}", rng.choice(rows)[0]))
            else:
                conn.execute("INSERT INTO notes(id, title, body) VALUES (?, ?, ?)",
                             (db.new_id(), f"note {rng.randint(0, 9999)}", ""))
    finally:
        db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m meshlite.cluster",
                                     description=__doc__.split("\n")[0])
    parser.add_argument("--devices", type=int, default=4)
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--changes", type=int, default=12, help="changes per round")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--no-mdns", action="store_true")
    args = parser.parse_args(argv)
    rng = random.Random(args.seed)

    workdir = tempfile.mkdtemp(prefix="meshlite-cluster-")
    names = "ABCDEFGHIJ"[: args.devices]
    paths = []
    ports = []
    processes = []
    failed = False
    try:
        for index, name in enumerate(names):
            path = os.path.join(workdir, f"{name}.db")
            db = MeshDB(path)
            init_notes(db)
            db.close()
            port = free_port()
            command = [sys.executable, "-m", "meshlite", "--db", path, "serve",
                       "--host", "127.0.0.1", "--port", str(port)]
            if args.no_mdns:
                # Every earlier device by hand; the earlier ones learn this one from its syncs.
                command.append("--no-mdns")
                for earlier_port in ports:
                    command += ["--peer", f"127.0.0.1:{earlier_port}"]
            log = open(os.path.join(workdir, f"{name}.log"), "w")
            processes.append(subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT))
            paths.append(path)
            ports.append(port)

        # Wait for every server to answer.
        deadline = time.monotonic() + 15
        for port in ports:
            while True:
                try:
                    call(port, "/sync/hello")
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise SystemExit(f"a device didn't start; logs in {workdir}")
                    time.sleep(0.1)
        how = "peers given by hand" if args.no_mdns else "mDNS discovery"
        print(f"{args.devices} devices started ({how})")

        long_offline = rng.randrange(args.devices)
        long_rounds = set(range(1, min(args.rounds, 4)))  # offline for rounds 1..3
        times_ms = []
        for round_number in range(args.rounds):
            offline = set()
            for index in range(args.devices):
                if rng.random() < 0.4:
                    offline.add(index)
            if round_number in long_rounds:
                offline.add(long_offline)
            for index in offline:
                call(ports[index], "/api/offline", {"offline": True})
            for _ in range(args.changes):
                index = rng.randrange(args.devices)
                random_change(rng, paths[index])
                if index not in offline:
                    call(ports[index], "/api/sync-now", {})
            time.sleep(rng.uniform(0.5, 2.0))

            # The devices that stay offline in the next round stay offline now as well, so
            # this round's measurement only counts devices that are back.
            back = set(offline)
            if round_number + 1 in long_rounds:
                back.discard(long_offline)
            started = time.perf_counter()
            for index in back:
                call(ports[index], "/api/offline", {"offline": False})
            online_ports = [ports[i] for i in range(args.devices)
                            if i in back or i not in offline]
            converged = False
            while time.perf_counter() - started < CONVERGE_TIMEOUT_S:
                if len(digests(online_ports)) == 1:
                    converged = True
                    break
                time.sleep(0.02)
            elapsed_ms = (time.perf_counter() - started) * 1000
            label = ", ".join(names[i] for i in sorted(offline)) or "nobody"
            still = f" ({names[long_offline]} still offline)" if len(online_ports) < len(ports) else ""
            status = f"converged in {elapsed_ms:.0f} ms" if converged else "DID NOT CONVERGE"
            print(f"round {round_number + 1}: offline {label}; {status}{still}")
            if converged:
                times_ms.append(elapsed_ms)
            else:
                failed = True

        # Tombstone cleanup needs a few more syncs for the news "everyone has it" to travel.
        deadline = time.monotonic() + 30
        cleanup_started = time.perf_counter()
        while time.monotonic() < deadline:
            left = 0
            for path in paths:
                db = MeshDB(path)
                left += db.tombstone_count()
                db.close()
            if left == 0:
                break
            time.sleep(0.2)
        print(f"tombstone cleanup finished {time.perf_counter() - cleanup_started:.1f} s "
              f"after the last round" if left == 0 else f"{left} tombstones still left after 30 s")

        problems = []
        if left:
            problems.append(f"{left} tombstones not cleaned up")
        for name, path in zip(names, paths):
            db = MeshDB(path)
            for problem in db.verify():
                problems.append(f"{name}: {problem}")
            notes = len(db.rows("notes"))
            tombstones = db.tombstone_count()
            db.close()
            print(f"device {name}: {notes} notes, {tombstones} tombstones left")
        all_same = len(digests(ports)) == 1
        print(f"all {args.devices} devices identical: {all_same}; verify problems: {len(problems)}")
        for problem in problems[:10]:
            print(f"  {problem}")
        if times_ms:
            times_ms.sort()
            print(f"time to converge after reconnect: median {times_ms[len(times_ms) // 2]:.0f} ms, "
                  f"max {times_ms[-1]:.0f} ms over {len(times_ms)} rounds")
        failed = failed or problems or not all_same
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
    if failed:
        print(f"FAILED; databases and logs kept in {workdir}")
        return 1
    shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
