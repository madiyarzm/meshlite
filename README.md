# meshlite

Peer-to-peer sync for SQLite, the database layer of MeshSync. Every device keeps a full copy of
the database. Devices on the same Wi-Fi find each other and swap only the changes the other is
missing. Changes merge column by column (the newer edit wins; a delete wins over an edit). No
account, no server.

Comes with a small notes app and a dashboard, to try it on two laptops.

**Status:** build plan steps 1–4. There is **no encryption or authentication yet** (step 7):
anyone on the same network can read and change the notes. Use a network you trust.

## Quickstart: two laptops, about 10 minutes

You need two computers on the same Wi-Fi, each with Python 3.12+ and
[uv](https://docs.astral.sh/uv/getting-started/installation/)
(`curl -LsSf https://astral.sh/uv/install.sh | sh` on macOS or Linux).

On **each** laptop:

```
git clone https://github.com/madiyarzm/meshlite
cd meshlite
uv sync
uv run meshlite init --name "Laptop A"     # "Laptop B" on the other one
uv run meshlite serve
```

Then open **http://localhost:8470** on each. Within a few seconds the bar at the top shows the
other laptop with a green dot and "same notes". Write a note on one; it appears on the other.

macOS asks two questions the first time. Allow both:
- "…would like to find devices on your local network": discovery needs it.
- "Do you want the application "python" to accept incoming network connections?": the other
  laptop connects to this port.

### Try editing offline

1. Press **Go offline** on one laptop (or turn its Wi-Fi off).
2. On both laptops, edit the same note: change the title on one and the text on the other.
3. Press **Go online**. A few seconds later both laptops show both changes.

If both change the same field, the later change wins on both. If one laptop deletes a note that
the other changed, the note stays deleted and the page says so.

The dashboard (**http://localhost:8470/dashboard**) shows each device, whether it has the same
data, and every sync as it happens.

### If the laptops don't find each other

- Both must run `uv run meshlite serve` on the same Wi-Fi.
- Some networks (often campus or café Wi-Fi) block discovery. Give one laptop the other's
  address. `serve` prints it ("other devices reach this one at …"):

  ```
  uv run meshlite serve --peer 192.168.1.23:8470
  ```

  The other laptop learns the way back on its own.
- Some networks block laptops from reaching each other at all. A phone hotspot works.
- `uv run meshlite peers` lists the devices this one can see.

Each laptop needs its **own** `notes.db` from `meshlite init`. A copied `notes.db` is refused
when it syncs, because the two copies would have the same device id.

## Command line

```
uv run meshlite init [--name NAME]     create notes.db for this device
uv run meshlite serve                  notes app, dashboard and syncing (Ctrl+C stops)
uv run meshlite peers                  devices on this network
uv run meshlite status                 what this device has, and from whom
uv run meshlite sync [HOST]            sync once, with HOST or every device found
uv run meshlite add "Title" "Text"     add a note; also edit, delete, list
uv run meshlite forget SITE            remove a device that will never come back
uv run meshlite digest                 fingerprint: equal on two devices = identical data
```

Every command takes `--db PATH` (default `notes.db`). For two devices on one computer, use two
files and two ports: `--db b.db serve --port 8471`.

## Using it in your own app

```python
from meshlite.db import MeshDB

db = MeshDB("app.db")
with db.write() as conn:
    conn.execute("CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, title TEXT, done INTEGER)")
db.track("tasks")                     # from now on, changes to tasks are logged and synced

with db.write() as conn:              # every write goes inside db.write()
    conn.execute("INSERT INTO tasks(id, title, done) VALUES (?, ?, 0)",
                 (db.new_id(), "buy milk"))   # new_id(): ids that never collide across devices

print(db.rows("tasks"))
```

Run `meshlite serve --db app.db` next to your app to sync in the background (or use
`meshlite.node.Node`). Rules for synced tables: a single TEXT primary key, and every other
column nullable or with a default (a row can arrive one column at a time). Writes outside
`db.write()` are refused, so no change can skip the log.

## Tests and measurements

```
uv run pytest                                  # 64 tests: clock, merge, sync protocol, network, app
uv run python -m meshlite.sim --runs 500       # randomized runs: loss, partitions, reboots, late messages
uv run python -m meshlite.cluster --devices 4  # 4 real processes, mDNS, random disconnects
```

| What | Result (one Mac) |
|---|---|
| Simulator, 500 runs, 4 devices, 20% message loss, partitions, reboots | 500/500 converged; no deleted row came back |
| 4 processes, mDNS, 10 rounds of random disconnects | 10/10 converged; median 51 ms after reconnect |
| Bytes sent per change (simulator, including summaries) | 812 |

Not measured yet: two real laptops over Wi-Fi, cold-start time for a new developer.

## Layout

```
meshlite/hlc.py      hybrid logical clock
meshlite/db.py       change log, triggers, merge rule, sync protocol, tombstone cleanup (core)
meshlite/net.py      the protocol over HTTP + JSON
meshlite/node.py     a running device: server, mDNS discovery, sync loop, events
meshlite/app.py      the demo notes app; web/ has its page and the dashboard
meshlite/cli.py      command line
meshlite/sim.py      randomized simulator; cluster.py: real processes
tests/
```

Reuses ideas and code from [meshsync](https://github.com/madiyarzm/meshsync) (the ESP32 mesh,
Sprints 1 and 2): the CRDT merge rules, anti-entropy, the partition simulator and the dashboard.

## License

MIT
