"""A scripted demo you can watch, present or film, and that checks itself as it goes.

    uv run meshlite demo              open the demo page: three devices side by side
    uv run meshlite demo --headless   run the same scenario in the terminal (exit 1 on a failed check)

Three real devices ("Laptop A", "B", "C") run on this computer as separate `meshlite serve`
processes, each with its own database file, talking real HTTP. The demo page shows their notes
apps side by side, with a network diagram above. Each step of the scenario does what a person
would do (edit, go offline, delete) through the devices' own HTTP APIs, then checks the result
and shows each check as passed or failed.
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple

from .db import MeshDB, init_notes

WEB_DIR = Path(__file__).parent / "web"
# The simulator is a section of Studio: the demo server serves Studio itself.
STUDIO_FILES = {
    "/": ("studio.html", "text/html; charset=utf-8"),
    "/studio": ("studio.html", "text/html; charset=utf-8"),
    "/studio.css": ("studio.css", "text/css; charset=utf-8"),
    "/studio.js": ("studio.js", "text/javascript; charset=utf-8"),
}
LETTERS = ["A", "B", "C"]
CONVERGE_TIMEOUT_S = 20


class Device(NamedTuple):
    letter: str
    name: str
    port: int
    db_path: str

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


class Check(NamedTuple):
    text: str
    ok: bool
    detail: str = ""


def call(device, method, path, body=None, timeout=5):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(device.url + path, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        return json.loads(error.read() or b"{}")


def free_port(preferred):
    for port in [preferred, 0]:
        with socket.socket() as sock:
            # Like the HTTP server itself: a port a previous run just closed is fine to reuse.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return sock.getsockname()[1]
    raise OSError("no free port")


# ------------------------------------------------------------------------------------
# Starting the three devices
# ------------------------------------------------------------------------------------


class Devices:
    """Three `meshlite serve` processes in a fresh folder. Each is given the others' addresses
    (no mDNS), so the demo works on any network, including none."""

    def __init__(self, first_port=8481):
        self.workdir = tempfile.mkdtemp(prefix="meshlite-demo-")
        self.devices = []
        self.processes = []
        ports = []
        for index in range(len(LETTERS)):
            ports.append(free_port(first_port + index))
        for letter, port in zip(LETTERS, ports):
            path = os.path.join(self.workdir, f"{letter}.db")
            db = MeshDB(path)
            init_notes(db)
            db.set_setting("name", f"Laptop {letter}")
            db.close()
            self.devices.append(Device(letter, f"Laptop {letter}", port, path))
        for device in self.devices:
            command = [sys.executable, "-m", "meshlite", "--db", device.db_path, "serve",
                       "--host", "127.0.0.1", "--port", str(device.port), "--no-mdns"]
            for other in self.devices:
                if other is not device:
                    command += ["--peer", f"127.0.0.1:{other.port}"]
            log = open(os.path.join(self.workdir, f"{device.letter}.log"), "w")
            self.processes.append(subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT))
        deadline = time.monotonic() + 15
        for device in self.devices:
            while True:
                try:
                    call(device, "GET", "/sync/hello", timeout=1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        self.stop()
                        raise SystemExit(f"a device didn't start; logs in {self.workdir}")
                    time.sleep(0.1)

    def stop(self):
        for process in self.processes:
            process.terminate()
        for process in self.processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(self.workdir, ignore_errors=True)


# ------------------------------------------------------------------------------------
# The scenario
# ------------------------------------------------------------------------------------


class Scenario:
    """The steps, and the helpers they use. Each step returns (checks, notes to open)."""

    def __init__(self, devices):
        self.devices = {device.letter: device for device in devices}
        self.ids = {}
        self.next_step = 0  # so a reloaded page continues where the devices are
        self.results = []
        self.event_marks = {}
        self.sites = {}
        for device in devices:
            self.sites[call(device, "GET", "/sync/hello")["site"]] = device.letter
        self.steps = [
            ("Three devices, one notebook",
             "Three laptops each keep a full copy of the notes in SQLite. There is no server: "
             "they find each other on the network and sync directly.",
             self.step_start),
            ("An edit reaches every device",
             "Laptop B adds bread to the shopping list. The change goes straight to A and C.",
             self.step_edit),
            ("Laptop C goes offline",
             "C loses the network, as if its Wi-Fi were off. It keeps working: its notes are "
             "still there, and it can still edit them.",
             self.step_offline),
            ("Both sides edit the same note",
             "While apart, A renames the trip and C adds a line to it. Their copies now differ: "
             "C's color in the diagram changes.",
             self.step_diverge),
            ("C reconnects: both edits survive",
             "Every field of a note merges on its own. The new title came from A and the new "
             "line from C, so the merged note has both, on every device.",
             self.step_reconnect),
            ("Same field, two edits: the later one wins",
             "A and B both rename the shopping list while apart. Every device picks the same "
             "winner, the later edit, using a clock that never runs backwards.",
             self.step_same_field),
            ("A delete beats an edit made without knowing about it",
             "C goes offline and edits the shopping list while A deletes it. When C returns, "
             "the note stays deleted everywhere, and C says that its edit was lost.",
             self.step_delete),
            ("A device away for a long time catches up",
             "B is away while A and C write five new notes. When B returns it gets exactly the "
             "changes it is missing, and nothing it already had.",
             self.step_catch_up),
            ("Final checks",
             "Every device's database file is checked: same data, table and change log agree, "
             "and the deleted note's marker was cleaned up once every device had it.",
             self.step_final),
        ]

    # --- helpers: what a person would do, through each device's API ---------------------

    def create(self, letter, key, title, body):
        answer = call(self.devices[letter], "POST", "/api/notes", {"title": title, "body": body})
        self.ids[key] = answer["id"]
        return answer["id"]

    def edit(self, letter, key, **fields):
        call(self.devices[letter], "POST", f"/api/notes/{self.ids[key]}", fields)

    def delete(self, letter, key):
        call(self.devices[letter], "DELETE", f"/api/notes/{self.ids[key]}")

    def set_offline(self, letter, offline):
        call(self.devices[letter], "POST", "/api/offline", {"offline": offline})

    def note(self, letter, key):
        """The note as that device shows it, or None if it doesn't have it."""
        for note in call(self.devices[letter], "GET", "/api/notes")["notes"]:
            if note["id"] == self.ids[key]:
                return note
        return None

    def digests(self, letters=LETTERS):
        found = {}
        for letter in letters:
            found[letter] = call(self.devices[letter], "GET", "/sync/hello")["digest"]
        return found

    def wait_converged(self, letters=LETTERS):
        """Milliseconds until the devices report the same digest, or None."""
        started = time.perf_counter()
        while time.perf_counter() - started < CONVERGE_TIMEOUT_S:
            if len(set(self.digests(letters).values())) == 1:
                return (time.perf_counter() - started) * 1000
            time.sleep(0.02)
        return None

    def mark_events(self, letter):
        events = call(self.devices[letter], "GET", "/api/events?after=0")["events"]
        self.event_marks[letter] = max([event["n"] for event in events], default=0)

    def events_since_mark(self, letter):
        after = self.event_marks.get(letter, 0)
        return call(self.devices[letter], "GET", f"/api/events?after={after}")["events"]

    def converged_check(self, milliseconds, what="All three devices have identical data"):
        if milliseconds is None:
            return Check(what, False, f"not within {CONVERGE_TIMEOUT_S} s")
        return Check(what, True, f"{milliseconds:.0f} ms")

    def everyone_has(self, key, field, value, letters=LETTERS):
        wrong = []
        for letter in letters:
            note = self.note(letter, key)
            if note is None or note[field] != value:
                wrong.append(letter)
        return wrong

    # --- the steps ----------------------------------------------------------------------

    def step_start(self):
        self.create("A", "groceries", "Groceries", "Milk\nEggs")
        self.create("A", "trip", "Weekend trip", "Train on Friday\nPack a warm jacket")
        milliseconds = self.wait_converged()
        missing = []
        for letter in ["B", "C"]:
            if self.note(letter, "groceries") is None or self.note(letter, "trip") is None:
                missing.append(letter)
        checks = [
            Check("B and C have both notes written on A", not missing,
                  f"missing on {', '.join(missing)}" if missing else ""),
            self.converged_check(milliseconds),
        ]
        return checks, {"A": "groceries", "B": "groceries", "C": "groceries"}

    def step_edit(self):
        self.edit("B", "groceries", body="Milk\nEggs\nBread")
        milliseconds = self.wait_converged()
        wrong = self.everyone_has("groceries", "body", "Milk\nEggs\nBread")
        checks = [
            Check("A and C show the new line", not wrong,
                  f"not on {', '.join(wrong)}" if wrong else ""),
            self.converged_check(milliseconds, "It reached every device"),
        ]
        return checks, {}

    def step_offline(self):
        self.set_offline("C", True)
        # A and B notice when they next try to sync with C.
        deadline = time.monotonic() + 8
        noticed = False
        while time.monotonic() < deadline and not noticed:
            noticed = True
            for letter in ["A", "B"]:
                for peer in call(self.devices[letter], "GET", "/api/node")["peers"]:
                    if self.sites.get(peer["site"]) == "C" and peer["state"] == "ok":
                        noticed = False
            if not noticed:
                call(self.devices["A"], "POST", "/api/sync-now", {})
                call(self.devices["B"], "POST", "/api/sync-now", {})
                time.sleep(0.2)
        offline = call(self.devices["C"], "GET", "/api/node")["offline"]
        checks = [
            Check("C is offline", offline),
            Check("A and B see that they can't reach C", noticed),
            Check("C still has all its notes", self.note("C", "trip") is not None),
        ]
        return checks, {"A": "trip", "B": "trip", "C": "trip"}

    def step_diverge(self):
        self.edit("A", "trip", title="Weekend trip to the mountains")
        self.edit("C", "trip", body="Train on Friday\nPack a warm jacket\nBook the cabin")
        time.sleep(1.0)
        digests = self.digests()
        a_note = self.note("A", "trip")
        c_note = self.note("C", "trip")
        checks = [
            Check("A has the new title", a_note["title"] == "Weekend trip to the mountains"),
            Check("C has the new line", c_note["body"].endswith("Book the cabin")),
            Check("C's data now differs from A's and B's", digests["C"] != digests["A"],
                  "different fingerprint"),
            Check("A and B still agree", digests["A"] == digests["B"]),
        ]
        return checks, {}

    def step_reconnect(self):
        self.set_offline("C", False)
        milliseconds = self.wait_converged()
        wrong_title = self.everyone_has("trip", "title", "Weekend trip to the mountains")
        wrong_body = self.everyone_has("trip", "body",
                                       "Train on Friday\nPack a warm jacket\nBook the cabin")
        checks = [
            Check("Every device has A's title", not wrong_title,
                  f"not on {', '.join(wrong_title)}" if wrong_title else ""),
            Check("Every device has C's new line", not wrong_body,
                  f"not on {', '.join(wrong_body)}" if wrong_body else ""),
            self.converged_check(milliseconds, "Identical again after reconnecting"),
        ]
        return checks, {"A": "trip", "B": "trip", "C": "trip"}

    def step_same_field(self):
        self.set_offline("B", True)
        self.edit("A", "groceries", title="Groceries for Saturday")
        time.sleep(0.6)  # B's edit is clearly the later one
        self.edit("B", "groceries", title="Groceries for the party")
        time.sleep(0.8)
        self.set_offline("B", False)
        milliseconds = self.wait_converged()
        wrong = self.everyone_has("groceries", "title", "Groceries for the party")
        checks = [
            Check("Every device shows B's later title", not wrong,
                  f"not on {', '.join(wrong)}" if wrong else ""),
            self.converged_check(milliseconds, "All three agree on the same winner"),
        ]
        return checks, {"A": "groceries", "B": "groceries", "C": "groceries"}

    def step_delete(self):
        self.set_offline("C", True)
        self.mark_events("C")
        self.delete("A", "groceries")
        self.edit("C", "groceries", body="Milk\nEggs\nBread\nCandles")
        time.sleep(0.8)
        self.set_offline("C", False)
        milliseconds = self.wait_converged()
        still_there = []
        for letter in LETTERS:
            if self.note(letter, "groceries") is not None:
                still_there.append(letter)
        told = 0
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and told == 0:
            for event in self.events_since_mark("C"):
                told += event.get("removed_own", 0)
            time.sleep(0.1)
        checks = [
            Check("The note is deleted on every device", not still_there,
                  f"still on {', '.join(still_there)}" if still_there else ""),
            Check("C reports that a note it changed was deleted", told >= 1),
            self.converged_check(milliseconds),
        ]
        return checks, {}

    def step_catch_up(self):
        self.set_offline("B", True)
        self.mark_events("B")
        for number in range(1, 4):
            self.create("A", f"a{number}", f"Idea {number} from A", "Written while B was away")
        for number in range(1, 3):
            self.create("C", f"c{number}", f"Idea {number} from C", "Written while B was away")
        time.sleep(0.8)
        self.set_offline("B", False)
        milliseconds = self.wait_converged()
        received = 0
        for event in self.events_since_mark("B"):
            if event["kind"] == "sync":
                received += event.get("got", 0)
            elif event["kind"] == "push":
                received += event.get("new", 0)
        missing = []
        for key in ["a1", "a2", "a3", "c1", "c2"]:
            if self.note("B", key) is None:
                missing.append(key)
        checks = [
            Check("B has all five new notes", not missing,
                  f"missing {', '.join(missing)}" if missing else ""),
            Check("B received exactly what it was missing", received == 10,
                  f"{received} changes: 5 notes with 2 fields each"),
            self.converged_check(milliseconds, "Identical after catching up"),
        ]
        return checks, {"B": "a1"}

    def step_final(self):
        milliseconds = self.wait_converged()
        # Cleanup of the deleted note's marker needs the news "everyone has it" to travel.
        deadline = time.monotonic() + 20
        markers = None
        while time.monotonic() < deadline:
            markers = 0
            for letter in LETTERS:
                markers += call(self.devices[letter], "GET", "/api/node")["tombstones"]
            if markers == 0:
                break
            for letter in LETTERS:
                call(self.devices[letter], "POST", "/api/sync-now", {})
            time.sleep(0.3)
        problems = []
        came_back = []
        for letter, device in self.devices.items():
            db = MeshDB(device.db_path)
            for problem in db.verify():
                problems.append(f"{letter}: {problem}")
            for row in db.rows("notes"):
                if row[0] == self.ids["groceries"]:
                    came_back.append(letter)
            db.close()
        checks = [
            self.converged_check(milliseconds),
            Check("Each database's table matches its change log", not problems,
                  "; ".join(problems[:3])),
            Check("The deleted note never came back", not came_back,
                  f"on {', '.join(came_back)}" if came_back else ""),
            Check("Its delete marker was cleaned up on every device", markers == 0,
                  f"{markers} left" if markers else ""),
        ]
        return checks, {}

    def run(self, index):
        _, _, step = self.steps[index]
        started = time.perf_counter()
        try:
            checks, to_open = step()
        except Exception as error:  # show it on the page instead of a stuck demo
            checks, to_open = [Check("The step ran", False, f"{type(error).__name__}: {error}")], {}
        self.next_step = max(self.next_step, index + 1)
        opened = {}
        for letter, key in to_open.items():
            if key in self.ids:
                opened[letter] = self.ids[key]
        result = {
            "checks": [check._asdict() for check in checks],
            "open": opened,
            "ms": round((time.perf_counter() - started) * 1000),
        }
        while len(self.results) <= index:
            self.results.append(None)
        self.results[index] = result
        return result


# ------------------------------------------------------------------------------------
# The demo page
# ------------------------------------------------------------------------------------


class DemoServer:
    def __init__(self, port):
        self.lock = threading.Lock()
        self.devices = Devices()
        self.scenario = Scenario(self.devices.devices)
        demo = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]  # pages ignore query strings
                if path.startswith("/device/"):
                    self.proxy("GET")  # keeps the query: the device needs it
                elif path in STUDIO_FILES:
                    name, content_type = STUDIO_FILES[path]
                    self.send(200, (WEB_DIR / name).read_bytes(), content_type)
                elif path == "/demo/info":
                    self.send_json(demo.info())
                elif path == "/demo/status":
                    self.send_json(demo.status())
                else:
                    self.send_json({"error": "no such path"}, 404)

            def do_DELETE(self):
                if self.path.startswith("/device/"):
                    self.proxy("DELETE")
                else:
                    self.send_json({"error": "no such path"}, 404)

            def proxy(self, method):
                """/device/<letter>/<path> -> that device's own server, so Studio can inspect
                any of the three from this one page."""
                parts = self.path.split("/", 3)
                device = None
                for candidate in demo.devices.devices:
                    if len(parts) > 2 and candidate.letter == parts[2]:
                        device = candidate
                if device is None:
                    self.send_json({"error": "no such device"}, 404)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                if method == "POST" and body is None:
                    body = b""
                target = "/" + (parts[3] if len(parts) > 3 else "")
                request = urllib.request.Request(device.url + target, data=body, method=method)
                request.add_header("Content-Type", "application/json")
                try:
                    with urllib.request.urlopen(request, timeout=10) as response:
                        self.send(response.status, response.read(), "application/json")
                except urllib.error.HTTPError as error:
                    self.send(error.code, error.read(), "application/json")
                except OSError as error:
                    self.send_json({"error": f"{device.name} isn't answering: {error}"}, 502)

            def do_POST(self):
                if self.path.startswith("/device/"):
                    self.proxy("POST")
                    return
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if self.path.startswith("/demo/step/"):
                    try:
                        index = int(self.path.rsplit("/", 1)[1])
                    except ValueError:
                        index = -1
                    if not 0 <= index < len(demo.scenario.steps):
                        self.send_json({"error": "no such step"}, 404)
                        return
                    with demo.lock:
                        self.send_json(demo.scenario.run(index))
                elif self.path == "/demo/reset":
                    with demo.lock:
                        demo.reset()
                    self.send_json(demo.info())
                else:
                    self.send_json({"error": "no such path"}, 404)

            def send_json(self, data, status=200):
                self.send(status, json.dumps(data).encode(), "application/json")

            def send(self, status, body, content_type):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]

    def reset(self):
        self.devices.stop()
        self.devices = Devices()
        self.scenario = Scenario(self.devices.devices)

    def info(self):
        devices = []
        for device in self.devices.devices:
            devices.append({"letter": device.letter, "name": device.name,
                            "url": f"http://127.0.0.1:{device.port}/", "port": device.port})
        steps = []
        for title, text, _ in self.scenario.steps:
            steps.append({"title": title, "text": text})
        return {"devices": devices, "steps": steps, "next_step": self.scenario.next_step,
                "results": self.scenario.results, "sites": self.scenario.sites}

    def status(self):
        result = []
        for device in self.devices.devices:
            try:
                node = call(device, "GET", "/api/node", timeout=1)
            except OSError:
                result.append({"letter": device.letter, "up": False})
                continue
            links = {}
            for peer in node["peers"]:
                letter = self.scenario.sites.get(peer["site"])
                if letter:
                    links[letter] = peer["state"]
            result.append({
                "letter": device.letter,
                "up": True,
                "offline": node["offline"],
                "digest": node["digest"],
                "notes": node["tables"].get("notes", 0),
                "log_entries": node["log_entries"],
                "links": links,
            })
        return {"devices": result}

    def serve(self):
        self.server.serve_forever()

    def stop(self):
        self.server.shutdown()
        self.devices.stop()


def run_headless():
    devices = Devices()
    failed = 0
    try:
        scenario = Scenario(devices.devices)
        for index, (title, text, _) in enumerate(scenario.steps):
            print(f"\nStep {index + 1}. {title}")
            print(f"   {text}")
            result = scenario.run(index)
            for check in result["checks"]:
                mark = "ok  " if check["ok"] else "FAIL"
                detail = f" ({check['detail']})" if check["detail"] else ""
                print(f"   [{mark}] {check['text']}{detail}")
                if not check["ok"]:
                    failed += 1
    finally:
        devices.stop()
    print(f"\n{'all checks passed' if not failed else f'{failed} checks FAILED'}")
    return 1 if failed else 0


def stop_on_sigterm(signal_number, frame):
    raise KeyboardInterrupt


def main(headless=False, port=8480, open_browser=True):
    # A plain `kill` must also stop the three device processes, not leave them running.
    signal.signal(signal.SIGTERM, stop_on_sigterm)
    if headless:
        return run_headless()
    print("starting three devices (Laptop A, B and C)…", flush=True)
    demo = DemoServer(free_port(port))
    url = f"http://127.0.0.1:{demo.port}/#simulator"
    print(f"Studio with the simulator: {url}")
    print("Space or Next step runs the next step; Play runs them all. Ctrl+C stops.", flush=True)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        demo.serve()
    except KeyboardInterrupt:
        print("stopped")
    finally:
        demo.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main(headless="--headless" in sys.argv))
