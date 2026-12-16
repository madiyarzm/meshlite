# meshlite

Peer-to-peer sync for SQLite, the database layer of MeshSync. Every device keeps a full copy;
changes are logged by triggers, swapped directly between devices, and merged column by column
(newest hybrid-logical-clock timestamp wins). No server.

Status: **step 1 of the build plan** (two laptops, one notes table). Deletes, mDNS discovery,
encryption and constraint rules come in later steps. There is **no authentication or encryption
yet**: only run `serve` on a network you trust.

Reuses ideas and code from [meshsync](https://github.com/madiyarzm/meshsync) (the ESP32 mesh,
Sprints 1 and 2), which stays unchanged.

## Two-laptop test

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). On **each** laptop:

```
git clone https://github.com/madiyarzm/meshlite && cd meshlite
uv sync
uv run meshlite init                  # creates notes.db with its own site id (don't copy it)
```

Laptop A: `uv run meshlite serve` (port 8470; allow incoming connections if macOS asks).
Find its address with `ipconfig getifaddr en0`.

Laptop B:

```
uv run meshlite sync 192.168.1.23     # A's address
uv run meshlite add "Groceries" "milk"
uv run meshlite list
uv run meshlite edit <id> --title "Groceries (Sat)"
```

Edit on both while disconnected (A can keep `serve` running), then run `sync` from B again.
`uv run meshlite digest` prints the same fingerprint on both laptops when the tables are identical.

## Tests

```
uv run pytest        # clock, triggers, merge properties (hypothesis), two servers on localhost
```

## Layout

```
meshlite/hlc.py   hybrid logical clock
meshlite/db.py    change log, triggers, merge rule (MeshDB)
meshlite/net.py   HTTP + JSON log swap
meshlite/cli.py   command line
tests/
```

## License

MIT
