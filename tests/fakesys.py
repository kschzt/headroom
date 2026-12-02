"""A tiny fake /proc, /sys and cgroup tree for tests (runs anywhere, no root needed)."""

import os
import shutil
import tempfile

from headroom import util


class FakeBox:
    """Build a kernel-interface tree, then mutate it between sampler steps."""

    def __init__(self, ncpu=4):
        self.root = tempfile.mkdtemp(prefix="headroom-test-")
        self.proc, self.sys, self.cg = (os.path.join(self.root, d) for d in ("proc", "sys", "cgroup"))
        self.ncpu = ncpu
        self.cpu = [0] * 8            # /proc/stat cpu line (ticks)
        self.sched_run = self.sched_wait = 0
        self.uptime = 1000.0
        self.procs = {}
        self.cgroups = {"": 0}        # rel path -> usage_usec
        self.limits = {}
        self.write()

    def install(self):
        self.saved = (util.P.proc, util.P.sys, util.P.cgroup)
        util.P.proc, util.P.sys, util.P.cgroup = self.proc, self.sys, self.cg

    def cleanup(self):
        util.P.proc, util.P.sys, util.P.cgroup = self.saved
        shutil.rmtree(self.root, ignore_errors=True)

    def _w(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    # ------------------------------------------------------------- mutation
    def spawn(self, pid, cmd, ppid=1, start=None, cgroup="system.slice/app.service", threads=1):
        self.procs[pid] = {"cmd": cmd, "ppid": ppid, "start": start if start is not None else int(self.uptime * 100),
                           "self": 0, "child": 0, "rss": 1000, "cg": cgroup, "threads": threads}

    def run(self, pid, ticks):
        self.procs[pid]["self"] += ticks

    def reap(self, pid):
        """pid exits; its parent's cutime grows by its total."""
        p = self.procs.pop(pid)
        parent = self.procs.get(p["ppid"])
        if parent:
            parent["child"] += p["self"] + p["child"]

    def advance(self, secs, busy_cores):
        self.uptime += secs
        ticks = int(secs * 100)
        self.cpu[0] += int(ticks * busy_cores)
        self.cpu[3] += int(ticks * (self.ncpu - busy_cores))
        self.sched_run += int(secs * busy_cores * 1e9)
        self.sched_wait += int(secs * 0.5 * 1e9)

    def charge(self, rel, usec):
        """Add CPU to a cgroup and every ancestor (cgroup usage is hierarchical)."""
        parts = rel.split("/")
        for i in range(len(parts) + 1):
            k = "/".join(parts[:i])
            self.cgroups[k] = self.cgroups.get(k, 0) + usec

    # ------------------------------------------------------------- render
    def write(self):
        shutil.rmtree(self.proc, ignore_errors=True)
        shutil.rmtree(self.cg, ignore_errors=True)
        cpus = "".join("cpu%d 0 0 0 0 0 0 %d %d 10\n" % (i, self.sched_run // self.ncpu, self.sched_wait // self.ncpu)
                       for i in range(self.ncpu))
        self._w("proc/stat", "cpu  %s\nbtime 1700000000\nprocs_running 3\nprocs_blocked 0\n" % " ".join(map(str, self.cpu)))
        self._w("proc/schedstat", "version 15\ntimestamp 1\n" + cpus)
        self._w("proc/loadavg", "1.50 1.20 1.00 3/200 999\n")
        self._w("proc/uptime", "%.2f 0\n" % self.uptime)
        self._w("proc/meminfo", "MemTotal: 8000000 kB\nMemFree: 2000000 kB\nMemAvailable: 6000000 kB\n"
                                "SwapTotal: 0 kB\nSwapFree: 0 kB\n")
        self._w("proc/vmstat", "pswpin 0\npswpout 0\npgmajfault 10\noom_kill 0\n")
        self._w("proc/diskstats", "   8 0 sda 100 0 800 50 200 0 1600 100 0 %d 150\n" % int(self.uptime * 100))
        self._w("proc/net/dev", "h1\nh2\n  eth0: 1000 10 0 0 0 0 0 0 2000 20 0 0 0 0 0 0\n")
        self._w("proc/net/snmp", "Tcp: RtoAlgorithm RetransSegs\nTcp: 1 5\n")
        for res in ("cpu", "memory", "io"):
            self._w("proc/pressure/" + res, "some avg10=0.00 avg60=0.00 avg300=0.00 total=%d\n" % int(self.uptime * 1000))
        self._w("sys/block/sda/device/x", "")
        self._w("sys/class/net/eth0/device/x", "")
        self._w("sys/class/net/eth0/operstate", "up\n")
        self._w("sys/class/net/eth0/speed", "1000\n")
        for pid, p in self.procs.items():
            comm = os.path.basename(p["cmd"].split()[0])
            stat = "%d (%s) S %d 1 1 0 -1 0 0 0 0 0 %d 0 %d 0 20 0 %d 0 %d 1000 %d" % (
                pid, comm, p["ppid"], p["self"], p["child"], p["threads"], p["start"], p["rss"] // 4)
            self._w("proc/%d/stat" % pid, stat + " 0" * 30 + "\n")
            self._w("proc/%d/cmdline" % pid, p["cmd"].replace(" ", "\0") + "\0")
            self._w("proc/%d/cgroup" % pid, "0::/%s\n" % p["cg"])
        self._w("cgroup/cgroup.controllers", "cpu memory io\n")
        leaves = {k for k in self.cgroups if k and not any(o.startswith(k + "/") for o in self.cgroups)}
        for rel, usage in self.cgroups.items():
            base = "cgroup/" + rel + ("/" if rel else "")
            self._w(base + "cpu.stat", "usage_usec %d\nuser_usec 0\nsystem_usec 0\nthrottled_usec 0\n" % usage)
            if rel in leaves:
                self._w(base + "memory.current", "1048576\n")
                self._w(base + "io.stat", "8:0 rbytes=0 wbytes=0 rios=0 wios=0\n")
                self._w(base + "memory.events", "oom_kill 0\n")
                if rel in self.limits:
                    self._w(base + "memory.max", "%d\n" % self.limits[rel])


class Clock:
    """Stands in for the time module inside headroom.sampler."""

    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def time(self):
        return self.t

    def monotonic(self):
        return self.t

    def tick(self, secs):
        self.t += secs
