# meshlite

Peer-to-peer sync for SQLite, the database layer of MeshSync. Every device keeps a full copy of
the database. Devices on the same Wi-Fi find each other and swap only the changes the other is
missing. Changes merge column by column (the newer edit wins; a delete wins over an edit). No
account, no server.

Comes with **meshlite Studio** (a data browser and sync inspector, like Prisma Studio next to
your app), a small notes app, and a simulator for demos.

**Status:** build plan steps 1–4. There is **no encryption or authentication yet** (step 7):
anyone on the same network can read and change the notes. Use a network you trust.

## Studio

Every `meshlite serve` also serves **Studio** at http://localhost:8470/studio:

- **Data**: browse and edit any synced table. Each cell shows which device changed it last
  (hover for when). Cells that just arrived from another device flash green.
- **Sync**: this device, the devices it knows and how it reaches them, whether each has the same
  data, how far it has every device's changes, and a live activity feed. Go offline from here.
- **Change log**: the log itself, one entry per cell, filterable by device.
- **Simulator**: below.

## The simulator: three devices on one screen

```
uv run meshlite demo
```

This starts three devices (Laptop A, B and C) on this computer and opens Studio with the
simulator. Each device is a separate `meshlite serve` process with its own SQLite file, syncing
over HTTP. The network diagram shows connections, which devices have the same data, and changes
travelling between devices as they sync. Each device's notes show, per field, which device wrote
it. With the device switcher at the top, the Data, Sync and Change log views inspect any of the
three.

Press **Start**, then **Space** (or **Next step**) to go through the scenario one step at a time
while you explain it, or **Play** to run all nine steps with a pause after each, about 80 s in
total, for filming. **Start over** gives three fresh, empty devices.

| Step | What happens | What it checks |
|---|---|---|
| 1 | A writes two notes | B and C get them; all identical |
| 2 | B adds a line | it reaches A and C, in milliseconds |
| 3 | C goes offline | A and B notice; C keeps its notes |
| 4 | A renames a note, C adds a line to it, while apart | their data differs (C turns amber) |
| 5 | C reconnects | the note has A's title and C's line, everywhere |
| 6 | A and B rename the same note while apart | every device keeps B's later title |
| 7 | A deletes a note that offline C edits | it stays deleted; C says its edit was lost |
| 8 | B is away while A and C add 5 notes | B receives exactly the 10 missing changes |
| 9 | Final checks on every database file | identical, table matches log, delete marker cleaned up |

Each step acts through the devices' own APIs and shows its checks as ✓ or ✗ as it runs. The same
scenario runs without a browser, as a test: `uv run meshlite demo --headless`.

Filming tips: a full-screen browser window at 1440 px or wider. You can switch to Data during the
demo and edit a cell on any device: it is the real database.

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

Studio (**http://localhost:8470/studio**) shows each device, whether it has the same data,
the data itself, and every sync as it happens.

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
uv run meshlite demo [--headless]      the scripted three-device demo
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
uv run pytest                                  # 67 tests, including the demo scenario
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
meshlite/app.py      the demo notes app (web/index.html)
meshlite/studio.py   Studio's API; web/studio.* is Studio itself, with the simulator
meshlite/demo.py     the scripted three-device demo
meshlite/cli.py      command line
meshlite/sim.py      randomized simulator; cluster.py: real processes
tests/
```

Reuses ideas and code from [meshsync](https://github.com/madiyarzm/meshsync) (the ESP32 mesh,
Sprints 1 and 2): the CRDT merge rules, anti-entropy, the partition simulator and the dashboard.

## License

MIT
