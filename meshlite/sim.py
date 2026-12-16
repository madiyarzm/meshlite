"""Randomized partition simulator: many devices in one process, a faulty network.

Ported from meshsync's sim/sim.cpp (scenario 1: partitions + deletions), with database rows
instead of calibration slots. All randomness comes from one seed, so any run, and any failure,
can be replayed.

    python -m meshlite.sim                  one verbose run (seed 1, 4 devices)
    python -m meshlite.sim --seed 42 -v     replay one seed, verbose
    python -m meshlite.sim --runs 500       the step 2 check; exit code 1 if any run fails

Faults: each message of a sync is lost with probability --loss; some messages are delayed and
delivered late, some twice; the devices split into two groups for a stretch; one device is
offline for a long stretch; devices reboot (the database file is closed and reopened).

Checks per run, after healing the network and syncing until quiet:
- every device ends with identical tables;
- they equal a "witness" copy that received every change with no loss (nothing was lost);
- no row reappeared on a device after that device had seen it deleted;
- every tombstone was cleaned up;
- verify() finds no problem on any device (table and log agree, nothing left over).
"""

import argparse
import os
import random
import sys
import tempfile
import time
from typing import NamedTuple

from .db import DELETED, MeshDB, MeshliteError, init_notes
from .net import encode_message

START_MS = 1_765_800_000_000
FOLDERS_SCHEMA = "CREATE TABLE IF NOT EXISTS folders(id TEXT PRIMARY KEY, name TEXT, color TEXT)"
COLUMNS = {"notes": ["title", "body"], "folders": ["name", "color"]}
MAX_HEAL_ROUNDS = 8


class RunResult(NamedTuple):
    seed: int
    converged: bool
    matches_witness: bool
    resurrected: int  # rows that came back on a device that had seen them deleted
    tombstones_left: int
    problems: list  # from verify(), and any unexpected error
    heal_rounds: int
    syncs: int
    messages_lost: int
    messages_late: int
    stale_ignored: int
    edits_lost_to_deletes: int
    changes_sent: int
    bytes_sent: int
    deletes: int

    @property
    def ok(self):
        return (self.converged and self.matches_witness and self.resurrected == 0
                and self.tombstones_left == 0 and not self.problems)


class Device:
    def __init__(self, name, path, world, skew_ms):
        self.name = name
        self.path = path
        self.world = world
        self.skew_ms = skew_ms
        self.seen_deleted = set()  # (table, key) this device has seen deleted
        self.db = None
        self.open()

    def clock(self):
        return self.world.time_ms + self.skew_ms

    def open(self):
        self.db = MeshDB(self.path, now_ms=self.clock)
        # Simulation only: skip waiting for the disk. A reboot here closes the file cleanly,
        # so nothing committed is lost.
        self.db.conn.execute("PRAGMA synchronous=OFF")
        init_notes(self.db)
        with self.db.write() as conn:
            conn.execute(FOLDERS_SCHEMA)
        self.db.track("folders")

    def reboot(self):
        self.db.close()
        self.open()


class World:
    def __init__(self, seed, device_count, workdir, loss, late, steps, verbose):
        self.seed = seed
        self.rng = random.Random(seed)
        self.time_ms = START_MS
        self.loss = loss
        self.late = late
        self.steps = steps
        self.verbose = verbose
        self.devices = []
        for index in range(device_count):
            name = "ABCDEFGHIJ"[index]
            skew_ms = self.rng.randint(-20_000, 20_000)  # clocks up to 40 s apart
            path = os.path.join(workdir, f"{name}.db")
            self.devices.append(Device(name, path, self, skew_ms))
        self.witness = MeshDB(":memory:", now_ms=lambda: self.time_ms)
        self.witness.max_drift_ms = 10**12
        init_notes(self.witness)
        with self.witness.write() as conn:
            conn.execute(FOLDERS_SCHEMA)
        self.witness.track("folders")

        self.group = [0] * device_count  # devices hear only their own group
        self.offline = set()
        self.in_flight = []  # (deliver at step, device, message)
        self.counts = {"syncs": 0, "lost": 0, "late": 0, "stale": 0, "dropped": 0,
                       "changes": 0, "bytes": 0, "deletes": 0}
        self.resurrected = 0
        self.problems = []

    def log(self, text):
        if self.verbose:
            print(f"t={(self.time_ms - START_MS) / 1000:7.1f}s  {text}")

    # --- network ----------------------------------------------------------------------

    def connected(self, first, second):
        if first in self.offline or second in self.offline:
            return False
        return self.group[first] == self.group[second]

    def send(self, message):
        """Count the message; returns False if the network loses it."""
        self.counts["changes"] += len(message.changes)
        self.counts["bytes"] += len(encode_message(message))
        if self.rng.random() < self.loss:
            self.counts["lost"] += 1
            return False
        return True

    def deliver(self, device_index, message, step):
        """Deliver now, or hold it and deliver it later (sometimes both: a duplicate)."""
        if self.rng.random() < self.late:
            self.counts["late"] += 1
            self.in_flight.append((step + self.rng.randint(5, 60), device_index, message))
            if self.rng.random() < 0.5:
                return False  # only the late copy will arrive
        self.receive(device_index, message)
        return True

    def receive(self, device_index, message):
        result = self.devices[device_index].db.receive(message)
        if result.stale:
            self.counts["stale"] += 1
        self.counts["dropped"] += result.dropped_for_deleted
        self.after_change(device_index)

    def sync(self, first, second, step, faults=True):
        self.counts["syncs"] += 1
        a = self.devices[first].db
        b = self.devices[second].db
        summary = a.summary()
        if faults and not self.send(summary):
            return
        batch = b.batch_for(summary)
        if faults:
            if not self.send(batch) or not self.deliver(first, batch, step):
                return
        else:
            self.send(batch)
            self.receive(first, batch)
        push = a.batch_for(batch)
        if faults:
            if self.send(push):
                self.deliver(second, push, step)
        else:
            self.send(push)
            self.receive(second, push)

    # --- local changes ----------------------------------------------------------------

    def random_value(self):
        return f"v{self.rng.randint(0, 999)}"

    def edit(self, device_index):
        db = self.devices[device_index].db
        table = self.rng.choice(["notes", "notes", "folders"])
        columns = COLUMNS[table]
        rows = db.rows(table)
        with db.write() as conn:
            if rows and self.rng.random() < 0.7:
                key = self.rng.choice(rows)[0]
                column = self.rng.choice(columns)
                conn.execute(f"UPDATE {table} SET {column} = ? WHERE id = ?",
                             (self.random_value(), key))
            else:
                conn.execute(
                    f"INSERT INTO {table}(id, {columns[0]}, {columns[1]}) VALUES (?, ?, ?)",
                    (db.new_id(), self.random_value(), self.random_value()),
                )
        self.after_change(device_index)

    def delete(self, device_index):
        db = self.devices[device_index].db
        table = self.rng.choice(["notes", "notes", "folders"])
        rows = db.rows(table)
        if not rows:
            return
        key = self.rng.choice(rows)[0]
        with db.write() as conn:
            conn.execute(f"DELETE FROM {table} WHERE id = ?", (key,))
        self.counts["deletes"] += 1
        self.after_change(device_index)

    def after_change(self, device_index):
        device = self.devices[device_index]
        # The witness gets every change made anywhere, with no loss.
        self.witness.merge(device.db.changes())
        # Deleted rows never come back on a device that has seen the delete.
        for change in device.db.changes():
            if change.col == DELETED:
                device.seen_deleted.add((change.tbl, change.pk))
        for table in COLUMNS:
            for row in device.db.rows(table):
                if (table, row[0]) in device.seen_deleted:
                    self.resurrected += 1
                    self.problems.append(f"{device.name}: {table} {row[0]} came back")

    # --- the scenario -----------------------------------------------------------------

    def run(self):
        device_count = len(self.devices)
        long_offline = self.rng.randrange(device_count)
        offline_from = self.rng.randint(self.steps // 10, self.steps // 3)
        offline_until = offline_from + self.steps // 2
        split_from = self.rng.randint(self.steps // 5, self.steps // 2)
        split_until = split_from + self.steps // 4

        for step in range(self.steps):
            self.time_ms += self.rng.randint(0, 400)

            if step == offline_from:
                self.offline.add(long_offline)
                self.log(f"{self.devices[long_offline].name} goes offline for a long time")
            if step == offline_until:
                self.offline.discard(long_offline)
                self.log(f"{self.devices[long_offline].name} comes back")
            if step == split_from:
                for index in range(device_count):
                    self.group[index] = self.rng.randrange(2)
                self.log("network split: " + " | ".join(self.group_names()))
            if step == split_until:
                self.group = [0] * device_count
                self.log("split healed")

            # Late messages whose time has come (they may be stale by now).
            still_flying = []
            for deliver_at, device_index, message in self.in_flight:
                if deliver_at <= step:
                    self.receive(device_index, message)
                else:
                    still_flying.append((deliver_at, device_index, message))
            self.in_flight = still_flying

            roll = self.rng.random()
            device_index = self.rng.randrange(device_count)
            if roll < 0.35:
                self.edit(device_index)  # works offline too
            elif roll < 0.45:
                self.delete(device_index)
            elif roll < 0.97:
                other = self.rng.randrange(device_count - 1)
                if other >= device_index:
                    other += 1
                if self.connected(device_index, other):
                    self.sync(device_index, other, step)
            else:
                self.devices[device_index].reboot()
                self.log(f"{self.devices[device_index].name} reboots")

        # Heal: everyone online, no loss, sync every pair until nothing changes.
        self.offline.clear()
        self.group = [0] * device_count
        for _, device_index, message in self.in_flight:
            self.receive(device_index, message)
        self.in_flight = []
        heal_rounds = 0
        for heal_rounds in range(1, MAX_HEAL_ROUNDS + 1):
            for first in range(device_count):
                for second in range(device_count):
                    if first != second:
                        self.sync(first, second, self.steps, faults=False)
            if self.quiet():
                break
        return heal_rounds

    def group_names(self):
        names = []
        for group in (0, 1):
            members = [d.name for i, d in enumerate(self.devices) if self.group[i] == group]
            names.append("".join(members) or "-")
        return names

    def quiet(self):
        digests = {device.db.digest() for device in self.devices}
        tombstones = sum(device.db.tombstone_count() for device in self.devices)
        return len(digests) == 1 and tombstones == 0


def run_one(seed, device_count=4, loss=0.2, late=0.05, steps=400, verbose=False):
    with tempfile.TemporaryDirectory(prefix="meshlite-sim-") as workdir:
        world = World(seed, device_count, workdir, loss, late, steps, verbose)
        try:
            heal_rounds = world.run()
        except MeshliteError as error:
            world.problems.append(f"unexpected error: {error}")
            heal_rounds = MAX_HEAL_ROUNDS
        digests = {device.db.digest() for device in world.devices}
        problems = list(world.problems)
        for device in world.devices:
            for problem in device.db.verify():
                problems.append(f"{device.name}: {problem}")
        result = RunResult(
            seed=seed,
            converged=len(digests) == 1,
            matches_witness=digests == {world.witness.digest()},
            resurrected=world.resurrected,
            tombstones_left=sum(device.db.tombstone_count() for device in world.devices),
            problems=problems,
            heal_rounds=heal_rounds,
            syncs=world.counts["syncs"],
            messages_lost=world.counts["lost"],
            messages_late=world.counts["late"],
            stale_ignored=world.counts["stale"],
            edits_lost_to_deletes=world.counts["dropped"],
            changes_sent=world.counts["changes"],
            bytes_sent=world.counts["bytes"],
            deletes=world.counts["deletes"],
        )
        for device in world.devices:
            device.db.close()
        world.witness.close()
        return result


def print_result(result):
    status = "ok" if result.ok else "FAILED"
    print(f"seed {result.seed}: {status}; converged {result.converged}, "
          f"matches witness {result.matches_witness}, resurrected {result.resurrected}, "
          f"tombstones left {result.tombstones_left}, heal rounds {result.heal_rounds}")
    print(f"  {result.syncs} syncs, {result.messages_lost} messages lost, "
          f"{result.messages_late} late, {result.stale_ignored} stale ignored, "
          f"{result.deletes} deletes, {result.edits_lost_to_deletes} edits lost to deletes")
    for problem in result.problems[:10]:
        print(f"  problem: {problem}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m meshlite.sim", description=__doc__.split("\n")[0])
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--seed", type=int, default=1, help="first seed")
    parser.add_argument("--devices", type=int, default=4)
    parser.add_argument("--steps", type=int, default=400)
    parser.add_argument("--loss", type=float, default=0.2)
    parser.add_argument("--late", type=float, default=0.05, help="share of messages delivered late")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    started = time.perf_counter()
    failures = []
    totals = {"rounds": 0, "changes": 0, "bytes": 0, "lost": 0, "stale": 0, "deletes": 0, "dropped": 0}
    for seed in range(args.seed, args.seed + args.runs):
        verbose = args.verbose or args.runs == 1
        result = run_one(seed, args.devices, args.loss, args.late, args.steps, verbose)
        if verbose or not result.ok:
            print_result(result)
        if not result.ok:
            failures.append(seed)
        totals["rounds"] += result.heal_rounds
        totals["changes"] += result.changes_sent
        totals["bytes"] += result.bytes_sent
        totals["lost"] += result.messages_lost
        totals["stale"] += result.stale_ignored
        totals["deletes"] += result.deletes
        totals["dropped"] += result.edits_lost_to_deletes

    elapsed = time.perf_counter() - started
    passed = args.runs - len(failures)
    print(f"\n{passed}/{args.runs} runs passed ({args.devices} devices, {args.steps} steps, "
          f"loss {args.loss:.0%}, late {args.late:.0%}) in {elapsed:.0f} s")
    if not failures:
        print("  every run: converged, matched the witness, nothing resurrected, tombstones cleaned up")
    print(f"  average heal rounds {totals['rounds'] / args.runs:.2f}; "
          f"{totals['deletes']} deletes, {totals['dropped']} edits lost to deletes, "
          f"{totals['stale']} stale batches ignored, {totals['lost']} messages lost")
    if totals["changes"]:
        print(f"  {totals['bytes'] / totals['changes']:.0f} bytes sent per change sent "
              f"(includes summaries)")
    if failures:
        print(f"FAILED seeds: {failures[:20]}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
