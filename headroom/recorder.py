"""The recorder: sample, write, roll up. Runs as a service or inside the TUI."""

import json
import math
import os
import signal
import socket
import sys
import time

from . import __version__
from .sampler import Sampler
from .store import Store
from .util import NCPU, P, atomic_write, meminfo, read


class Recorder:
    def __init__(self, directory, keep_days=8, keep_1m_days=35, keep_1h_days=400):
        self.dir = directory
        self.store = Store(directory, keep_days, keep_1m_days, keep_1h_days)
        self.sampler = Sampler()
        self.maintained = 0.0
        self.started = False

    def step(self):
        if not self.started:
            self.started = True
            self.note_start()
        row, minute, events = self.sampler.step()
        if row:
            self.store.write_sys(row)
        if minute:
            self.store.write_json("proc", minute)
        for event in events:
            self.store.write_json("events", event)
        if time.time() - self.maintained > 3600:
            self.maintained = time.time()
            try:
                self.store.maintain()
            except (OSError, ValueError) as e:       # housekeeping must never stop recording
                sys.stderr.write("headroom: maintenance failed: %s\n" % e)

    def note_start(self):
        """Note who this box is (for viewers of this data), that we started, and any reboot."""
        state_path = os.path.join(self.dir, "state.json")
        try:
            state = json.loads(read(state_path))
        except (OSError, ValueError):
            state = {}
        btime = next((int(l.split()[1]) for l in read(P.proc + "/stat").splitlines() if l.startswith("btime")), None)
        if btime and state.get("btime") and abs(btime - state["btime"]) > 5:
            self.store.write_json("events", {"t": float(btime), "k": "boot", "m": "reboot"})
        self.store.write_json("events", {"t": round(time.time(), 1), "k": "rec", "m": "recorder started (%s)" % __version__})
        try:
            box = {"host": socket.gethostname().split(".")[0], "ncpu": NCPU,
                   "mem": meminfo().get("MemTotal", 0) * 1024, "btime": btime}
            atomic_write(state_path, json.dumps(dict(state, **box)))
        except OSError:
            pass

    def close(self):
        minute = self.sampler.flush()
        if minute:
            self.store.write_json("proc", minute)
        self.store.write_json("events", {"t": round(time.time(), 1), "k": "rec", "m": "recorder stopped"})


def run_forever(recorder, interval):
    """Sample on wall-clock multiples of `interval` until SIGTERM/SIGHUP/^C."""
    def stop(signum, _frame):
        sys.stderr.write("headroom: %s, exiting\n" % signal.Signals(signum).name)
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    try:
        while True:
            recorder.step()
            now = time.time()
            time.sleep(max(0.0, (math.floor(now / interval) + 1) * interval - now))
    except KeyboardInterrupt:
        pass
    finally:
        recorder.close()
