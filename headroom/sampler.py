"""Sampling: read /proc and the cgroup tree every few seconds.

Sampler.step() returns the system row for this sample, a finished per-minute
record when a minute boundary passes, and any events (unit start/stop, OOM).

Accuracy notes, because "who used the CPU" is the whole point:
- System CPU% comes from /proc/schedstat (exact scheduler runtime). /proc/stat
  is tick-sampled and undercounts bursty load badly on NO_HZ_FULL kernels.
- Per-unit CPU comes from cgroup cpu.stat, which is exact and includes
  processes too short-lived to ever be sampled. CPU of cgroups that ended
  between samples is recovered from their parent; whatever no cgroup explains
  (kernel threads, interrupts) is "(kernel)". The units add up to the total.
- Per-process CPU is sampled; processes born and reaped between samples are
  recovered from their parent's cutime (see ProcessTable.unseen_children).
"""

import os
import time

from .store import select_rows
from .util import (CLK, CONTAINER, NAN, PAGE, P, meminfo, process_name, read, read_bytes,
                   try_read, unit_id, unit_label, username)

PF_KTHREAD = 0x00200000


class Devices:
    """Physical disks and NICs, re-discovered every minute."""

    def __init__(self):
        self.disks, self.nics, self.netcap, self.at = [], set(), 0.0, -1e9

    def refresh(self):
        if time.monotonic() - self.at < 60:
            return
        self.at = time.monotonic()
        has_device = lambda kind, n: os.path.exists("%s/%s/%s/device" % (P.sys, kind, n))
        try:
            self.disks = [d for d in os.listdir(P.sys + "/block") if has_device("block", d)]
        except OSError:
            self.disks = []
        try:
            nics = os.listdir(P.sys + "/class/net")
        except OSError:
            nics = []
        self.nics = set([n for n in nics if has_device("class/net", n)] or [n for n in nics if n != "lo"])
        self.netcap = 0.0
        for n in self.nics:
            attr = lambda a: (try_read("%s/class/net/%s/%s" % (P.sys, n, a)) or "").strip()
            if attr("operstate") == "up" and attr("speed").isdigit():
                self.netcap += int(attr("speed")) * 125000.0           # Mbit/s -> bytes/s


def read_counters(dev):
    """Cumulative system counters; rates come from differencing two of these."""
    c = {"psi": {}, "vm": {}}
    for line in read(P.proc + "/stat").splitlines():
        key, _, rest = line.partition(" ")
        if key == "cpu":
            v = [int(x) for x in rest.split()[:8]]
            c["cpu"] = v + [0] * (8 - len(v))
        elif key in ("procs_running", "procs_blocked", "btime"):
            c[key] = int(rest)
    cpus = [l.split() for l in (try_read(P.proc + "/schedstat") or "").splitlines() if l.startswith("cpu")]
    if cpus and all(len(p) >= 9 for p in cpus):
        c["sched"] = (sum(int(p[7]) for p in cpus), sum(int(p[8]) for p in cpus), len(cpus))
    c["load"] = [float(x) for x in read(P.proc + "/loadavg").split()[:3]]
    c["mem"] = meminfo()
    for line in read(P.proc + "/vmstat").splitlines():
        k, _, v = line.partition(" ")
        if k in ("pswpin", "pswpout", "oom_kill", "pgmajfault"):
            c["vm"][k] = int(v)
    disks = set(dev.disks)
    c["disk"] = {}
    for line in read(P.proc + "/diskstats").splitlines():
        p = line.split()
        if len(p) >= 14 and p[2] in disks:
            # reads, sectors read, ms reading, writes, sectors written, ms writing, ms busy
            c["disk"][p[2]] = [int(p[i]) for i in (3, 5, 6, 7, 9, 10, 12)]
    c["net"] = {}
    for line in read(P.proc + "/net/dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        p = rest.split()
        if name.strip() in dev.nics:
            c["net"][name.strip()] = (int(p[0]), int(p[8]), int(p[3]) + int(p[11]))   # rx, tx, drops
    tcp = [l.split() for l in (try_read(P.proc + "/net/snmp") or "").splitlines() if l.startswith("Tcp:")]
    if len(tcp) == 2 and "RetransSegs" in tcp[0]:
        c["retx"] = int(tcp[1][tcp[0].index("RetransSegs")])
    for res in ("cpu", "memory", "io"):
        for line in (try_read(P.proc + "/pressure/" + res) or "").splitlines():
            kind, _, rest = line.partition(" ")
            total = [kv[6:] for kv in rest.split() if kv.startswith("total=")]
            if total:
                c["psi"][res + "." + kind] = int(total[0])
    return c


def system_row(now, dt, c, p, netcap, hot):
    """One sample (a list in store.RAW_FIELDS order) from two counter snapshots."""
    d = [a - b for a, b in zip(c["cpu"], p["cpu"])]
    ticks = float(sum(d)) or 1.0
    busy = ticks - d[3] - d[4]
    cpu, runq = 100.0 * busy / ticks, NAN
    if "sched" in c and "sched" in p:
        cpu = min(100.0, (c["sched"][0] - p["sched"][0]) / (dt * 1e9 * c["sched"][2]) * 100)
        runq = (c["sched"][1] - p["sched"][1]) / (dt * 1e9)          # average tasks waiting for a CPU
    share = lambda *idx: cpu * sum(d[i] for i in idx) / (busy or 1)  # split exact CPU like /proc/stat does

    m = c["mem"]
    mem = 100.0 * (1 - m.get("MemAvailable", m.get("MemFree", 0)) / float(m.get("MemTotal", 1) or 1))
    swap = 100.0 * (m.get("SwapTotal", 0) - m.get("SwapFree", 0)) / m["SwapTotal"] if m.get("SwapTotal") else 0.0

    util = rd = wr = lat = 0.0
    ios = 0
    for name, v in c["disk"].items():
        pv = p["disk"].get(name)
        if pv:
            dv = [a - b for a, b in zip(v, pv)]
            util = max(util, min(100.0, dv[6] / (dt * 10.0)))
            rd, wr = rd + dv[1] * 512.0 / dt, wr + dv[4] * 512.0 / dt
            ios += dv[0] + dv[3]
            if dv[0] + dv[3] > 0:
                lat = max(lat, (dv[2] + dv[5]) / float(dv[0] + dv[3]))
    rx = tx = drops = 0.0
    for name, v in c["net"].items():
        pv = p["net"].get(name)
        if pv:
            rx += max(0, v[0] - pv[0]) / dt
            tx += max(0, v[1] - pv[1]) / dt
            drops += max(0, v[2] - pv[2]) / dt
    vm, pvm = c["vm"], p["vm"]
    dvm = lambda *keys: sum(vm.get(k, 0) - pvm.get(k, 0) for k in keys)
    retx = (c["retx"] - p["retx"]) / dt if "retx" in c and "retx" in p else NAN

    def psi(key):
        if key in c["psi"] and key in p["psi"]:
            return min(100.0, (c["psi"][key] - p["psi"][key]) / (dt * 1e4))
        return NAN

    r = lambda x, n=1: round(x, n) if x == x else NAN
    return [round(now, 1), round(dt, 2), r(cpu), r(share(0, 1)), r(share(2, 5, 6)),
            r(100 * d[4] / ticks), r(100 * d[7] / ticks),
            *c["load"], c.get("procs_running", 0), c.get("procs_blocked", 0),
            r(mem), r(swap), round(dvm("pswpin", "pswpout") * PAGE / dt), r(util), round(rd), round(wr),
            round(rx), round(tx),
            r(psi("cpu.some"), 2), r(psi("memory.some"), 2), r(psi("memory.full"), 2),
            r(psi("io.some"), 2), r(psi("io.full"), 2),
            r(runq, 2), hot, r(lat, 2), round(ios / dt), r(100 * max(rx, tx) / netcap if netcap else NAN),
            round(drops, 1), r(retx), dvm("oom_kill"), r(dvm("pgmajfault") / dt)]


# ------------------------------------------------------------------ cgroups

class Cgroups:
    """Exact per-unit usage from the cgroup v2 tree.

    A unit is a leaf cgroup (a service, a container, a session...). Per sample
    it yields {unit: [cpu_us, mem, limit, rd, wr, cpu_wait_us, mem_stall_us,
    io_stall_us, throttled_us, oom_kills]} and which units started/stopped.
    """

    def __init__(self):
        self.nodes, self.leaves = None, {}
        self.limits, self.limits_at = {}, -1e9

    @staticmethod
    def walk():
        """{path: (usage_usec, children)} for every cgroup, plus leaf counters."""
        if not os.path.exists(P.cgroup + "/cgroup.controllers"):
            return None, {}
        nodes, leaves, stack = {}, {}, [""]
        while stack:
            rel = stack.pop()
            path = P.cgroup + ("/" + rel if rel else "")
            try:
                with os.scandir(path) as it:
                    kids = [(rel + "/" if rel else "") + e.name for e in it if e.is_dir(follow_symlinks=False)]
            except OSError:
                continue
            stat = dict(l.split(" ", 1) for l in (try_read(path + "/cpu.stat") or "").splitlines() if " " in l)
            usage = int(stat.get("usage_usec", 0))
            nodes[rel] = (usage, kids)
            if rel and not kids:
                leaves[rel] = Cgroups.leaf(path, usage, int(stat.get("throttled_usec", 0)))
            stack.extend(kids)
        return nodes, leaves

    @staticmethod
    def leaf(path, usage, throttled):
        def stall(name):            # PSI "some" total: time >= 1 task was stalled, in us
            first = (try_read("%s/%s.pressure" % (path, name)) or "").split("\n", 1)[0]
            return next((int(kv[6:]) for kv in first.split() if kv.startswith("total=")), 0)
        rd = wr = 0
        for line in (try_read(path + "/io.stat") or "").splitlines():
            for kv in line.split()[1:]:
                k, _, v = kv.partition("=")
                rd += int(v) if k == "rbytes" else 0
                wr += int(v) if k == "wbytes" else 0
        events = dict(l.split(" ", 1) for l in (try_read(path + "/memory.events") or "").splitlines() if " " in l)
        mem = (try_read(path + "/memory.current") or "0").strip()
        return (usage, int(mem) if mem.isdigit() else 0, rd, wr, stall("cpu"), stall("memory"), stall("io"),
                throttled, int(events.get("oom_kill", 0)))

    def limit(self, rel):
        """Tightest memory.max between this leaf and the root (0 = unlimited)."""
        if rel not in self.limits:
            parts, lims = rel.split("/"), []
            for i in range(len(parts), 0, -1):
                v = (try_read("%s/%s/memory.max" % (P.cgroup, "/".join(parts[:i]))) or "").strip()
                if v.isdigit():
                    lims.append(int(v))
            self.limits[rel] = min(lims) if lims else 0
        return self.limits[rel]

    def step(self, sched_us):
        """Advance one sample. sched_us: exact system CPU time in this interval (us)."""
        nodes, leaves = self.walk()
        prev_nodes, prev_leaves = self.nodes, self.leaves
        self.nodes, self.leaves = nodes, leaves
        if time.monotonic() - self.limits_at > 60:
            self.limits, self.limits_at = {}, time.monotonic()
        if nodes is None or prev_nodes is None:
            return {}, set(), set()
        usage = {}

        def add(unit, vec):
            acc = usage.setdefault(unit, [0] * 10)
            for i, x in enumerate(vec):
                acc[i] = max(acc[i], x) if i == 2 else acc[i] + x

        for rel, v in leaves.items():
            pv = prev_leaves.get(rel)
            if pv is None:
                # brand new: everything it has happened in this interval; a former inner
                # node (its children all ended) only has a baseline for CPU
                pv = (prev_nodes[rel][0],) + v[1:] if rel in prev_nodes else (0,) * 9
            dv = [max(0, a - b) for a, b in zip(v, pv)]
            add(unit_id(rel), [dv[0], v[1], self.limit(rel)] + dv[2:])

        def grown(rel):             # usage growth of a node, counting new nodes from zero
            pv = prev_nodes.get(rel)
            return nodes[rel][0] - (pv[0] if pv else 0) if rel in nodes else 0

        # CPU of child cgroups that ended since the last sample stays in the
        # parent's usage: what the parent grew minus what its current children explain.
        for rel, (_, kids) in nodes.items():
            if rel and kids and rel in prev_nodes:
                ended = grown(rel) - sum(grown(k) for k in kids)
                if ended > 1000:
                    add(unit_id(rel) + "/(ended)", [ended] + [0] * 9)
        if sched_us is not None:     # the root has no exact usage of its own: use the scheduler's
            rest = sched_us - sum(grown(k) for k in nodes[""][1])
            if rest > 0:
                add("(kernel)", [rest] + [0] * 9)

        is_unit = lambda rel: rel.endswith(".service") or CONTAINER.search(rel) is not None
        started = {unit_id(r) for r in leaves if r not in prev_leaves and is_unit(r)}
        stopped = {unit_id(r) for r in prev_leaves if r not in leaves and is_unit(r)}
        return usage, started, stopped


# ---------------------------------------------------------------- processes

class ProcessTable:
    """Per-process CPU/RSS/IO, grouped by (user, process name, unit)."""

    def __init__(self):
        self.me = os.geteuid()
        self.procs = {}         # pid -> (start, ppid, self_ticks, child_ticks, group)
        self.io = {}            # pid -> (start, read_bytes, write_bytes)
        self.ident = {}         # (pid, start, comm) -> (user, name, uid, cgroup)
        self.threads = {}       # (pid, tid) -> ticks, for processes near 100%
        self.watch = set()      # pids whose threads we track
        self.uptime = None
        self.cg_refreshed = 0.0
        self.main = {}          # unit -> (start, name) of its oldest process

    def identify(self, pid, comm, kthread):
        try:
            uid = os.stat("%s/%s" % (P.proc, pid)).st_uid
        except OSError:
            return None
        cmd = "" if kthread else (try_read("%s/%s/cmdline" % (P.proc, pid)) or "")[:4096]
        return username(uid), process_name(comm, cmd, kthread), uid, self.cgroup(pid, kthread)

    @staticmethod
    def cgroup(pid, kthread):
        for line in ("" if kthread else try_read("%s/%s/cgroup" % (P.proc, pid)) or "").splitlines():
            if line.startswith("0::/"):
                return line[4:].strip()
        return ""

    def scan(self, dt, cpu_ticks=None):
        """Returns ({(user, name, unit): [ticks, rss_kb, rd, wr, n, pinned_s]}, pinned_threads).

        cpu_ticks: exact CPU the whole machine used since the last scan, if known.
        """
        first = dt is None
        try:
            uptime = float(read(P.proc + "/uptime").split()[0]) * CLK
        except (OSError, ValueError, IndexError):
            uptime = None
        # a pid with no baseline only counts its whole lifetime if it really started
        # after the previous scan (and wasn't just missed by it)
        born_after = None if first or self.uptime is None else self.uptime - CLK
        recheck = time.monotonic() - self.cg_refreshed > 60       # processes can move cgroups
        if recheck:
            self.cg_refreshed = time.monotonic()
        cur, io, groups, newborn, watch, threads, main = {}, {}, {}, set(), set(), {}, {}
        pinned_threads = 0
        for name in os.listdir(P.proc):
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                raw = read_bytes("%s/%s/stat" % (P.proc, name))
                lp, rp = raw.index(b"("), raw.rindex(b")")
                comm = raw[lp + 1:rp].decode("utf-8", "replace")
                f = raw[rp + 2:].split()
                ppid, flags, nthreads, start = int(f[1]), int(f[6]), int(f[17]), int(f[19])
                selft, childt, rss = int(f[11]) + int(f[12]), int(f[13]) + int(f[14]), int(f[21]) * PAGE // 1024
            except (OSError, ValueError, IndexError):
                continue
            kthread = bool(flags & PF_KTHREAD)
            key = (pid, start, comm)
            ident = self.ident.get(key)
            if ident is None:
                ident = self.ident[key] = self.identify(pid, comm, kthread)
                if ident is None:
                    continue
            elif recheck and not kthread:
                ident = self.ident[key] = ident[:3] + (self.cgroup(pid, kthread),)
            user, pname, uid, cg = ident
            unit = unit_id(cg)
            group = (user, pname, unit)
            cur[pid] = (start, ppid, selft, childt, group)
            if unit not in main or start < main[unit][0]:
                main[unit] = (start, pname)

            prev = self.procs.get(pid)
            if prev is not None and prev[0] == start:
                dself = max(0, selft - prev[2])
            elif born_after is not None and start >= born_after:
                dself = selft
                newborn.add(pid)
            else:
                dself = 0
            rd = wr = 0
            if not kthread and (self.me == 0 or uid == self.me):      # /proc/<pid>/io needs ptrace rights
                counters = dict(l.split(": ") for l in (try_read("%s/%s/io" % (P.proc, name)) or "").splitlines()
                                if ": " in l)
                if "read_bytes" in counters:
                    rb, wb = int(counters["read_bytes"]), int(counters["write_bytes"])
                    io[pid] = (start, rb, wb)
                    pio = self.io.get(pid)
                    if pio and pio[0] == start:
                        rd, wr = max(0, rb - pio[1]), max(0, wb - pio[2])
                    elif pid in newborn:
                        rd, wr = rb, wb
            pinned = 0
            if not first:
                pct = 100.0 * dself / CLK / dt
                if pct >= 80 or pid in self.watch:
                    if pct >= 80:
                        watch.add(pid)
                    pinned = (pct >= 90) if nthreads == 1 else self.hot_threads(pid, dt, threads)
            pinned_threads += pinned
            g = groups.setdefault(group, [0, 0, 0, 0, 0, 0.0])
            g[0] += dself
            g[1] += rss
            g[2] += rd
            g[3] += wr
            g[4] += 1
            g[5] = dt if pinned else g[5]

        if not first:
            seen = sum(g[0] for g in groups.values())
            budget = cpu_ticks - seen if cpu_ticks is not None else None
            self.unseen_children(cur, groups, newborn, budget)
        self.procs, self.io, self.uptime = cur, io, uptime
        self.watch, self.threads, self.main = watch, threads, main
        if len(self.ident) > 2 * len(cur) + 100:
            self.ident = {k: v for k, v in self.ident.items() if k[0] in cur}
        return groups, pinned_threads

    def hot_threads(self, pid, dt, threads):
        """Threads of `pid` that used >= 90% of a core since the last sample."""
        hot = 0
        try:
            tids = os.listdir("%s/%d/task" % (P.proc, pid))
        except OSError:
            return 0
        for tid in tids:
            try:
                raw = read_bytes("%s/%d/task/%s/stat" % (P.proc, pid, tid))
                f = raw[raw.rindex(b")") + 2:].split()
                ticks = int(f[11]) + int(f[12])
            except (OSError, ValueError, IndexError):
                continue
            threads[(pid, tid)] = ticks
            before = self.threads.get((pid, tid))
            if before is not None and (ticks - before) / float(CLK) / dt >= 0.9:
                hot += 1
        return hot

    def unseen_children(self, cur, groups, newborn, budget=None):
        """CPU of processes that lived and died between two samples.

        When a process is reaped its total CPU (its own plus its reaped
        children's) is added to the reaper's cutime/cstime. So over one interval
            sum(cutime growth of live processes) = sum(final CPU of everything reaped)
        We already counted what we saw of the processes that disappeared (their
        last self+child ticks); the difference is CPU we never sampled. The total
        is exact whatever got reparented where; attributing it to a parent is best
        effort (nearest live ancestor), scaled so the shares add up to the total.

        `budget` (machine CPU not explained by sampled processes, from the
        scheduler) caps the estimate: conservation beats any bookkeeping surprise.
        """
        prev = self.procs
        alive = lambda pid: pid in cur and prev.get(pid, (None,))[0] == cur[pid][0]
        known_total, known_by = 0, {}
        for pid, p in prev.items():
            if alive(pid):
                continue
            known_total += p[2] + p[3]
            anc = p[1]
            for _ in range(64):                    # walk up through other vanished processes
                if alive(anc) or anc not in prev:
                    break
                anc = prev[anc][1]
            if alive(anc):
                known_by[anc] = known_by.get(anc, 0) + p[2] + p[3]
        grown, raw = 0, {}
        for pid, c in cur.items():
            if alive(pid):
                d = c[3] - prev[pid][3]
            elif pid in newborn:
                d = c[3]
            else:
                continue
            if d > 0:
                grown += d
                if d > known_by.get(pid, 0):
                    raw[pid] = d - known_by.get(pid, 0)
        unseen = grown - known_total
        if budget is not None:
            unseen = min(unseen, budget)
        if unseen <= 0 or not raw:
            return
        scale = min(1.0, unseen / float(sum(raw.values())))
        for pid, ticks in raw.items():
            user, pname, unit = cur[pid][4]
            groups.setdefault((user, (pname + " [children]")[:60], unit), [0, 0, 0, 0, 0, 0.0])[0] += ticks * scale


# ------------------------------------------------------------------ sampler

class Minute:
    """Accumulates samples into one-minute records."""

    def __init__(self):
        self.t, self.secs, self.procs, self.units = None, 0.0, {}, {}

    def add(self, now, dt, groups, usage):
        """Returns the finished previous minute's vectors when a new minute starts."""
        done = None
        t = int((now - 0.001) // 60) * 60
        if self.t is not None and t != self.t:
            done = self.take()
        self.t = t
        self.secs += dt
        for k, g in groups.items():
            a = self.procs.setdefault(k, [0.0, 0.0, 0, 0, 0, 0, 0.0])
            cpu = g[0] / float(CLK)
            a[0] += cpu
            a[1] = max(a[1], 100.0 * cpu / dt)
            a[2] = max(a[2], g[1])
            a[3] += g[2]
            a[4] += g[3]
            a[5] = max(a[5], g[4])
            a[6] += g[5]
        for u, v in usage.items():
            a = self.units.setdefault(u, [0.0] * 11)
            cpu = v[0] / 1e6
            a[0] += cpu
            a[1] = max(a[1], 100.0 * cpu / dt)
            a[2] = max(a[2], v[1])
            a[3] = v[2] or a[3]
            a[4] += v[3]
            a[5] += v[4]
            for i in range(5, 9):
                a[i + 1] += v[i] / 1e6
            a[10] += v[9]
        return done

    def take(self):
        out = (self.t, self.secs, self.procs, self.units)
        self.t, self.secs, self.procs, self.units = None, 0.0, {}, {}
        return out if out[0] is not None and (out[2] or out[3]) else None


class Sampler:
    def __init__(self):
        self.devices = Devices()
        self.cgroups = Cgroups()
        self.processes = ProcessTable()
        self.minute = Minute()
        self.counters, self.t = None, None
        self.labels = {}

    def step(self):
        """Take one sample: (row or None, minute record or None, [events])."""
        now, mono = time.time(), time.monotonic()
        dt = None if self.t is None else mono - self.t
        self.devices.refresh()
        counters = read_counters(self.devices)
        prev, self.counters, self.t = self.counters, counters, mono
        sched_us = None
        if prev and "sched" in counters and "sched" in prev:
            sched_us = (counters["sched"][0] - prev["sched"][0]) / 1000.0
        usage, started, stopped = self.cgroups.step(sched_us)
        groups, pinned = self.processes.scan(dt, sched_us * CLK / 1e6 if sched_us is not None else None)
        for u, (_, main) in self.processes.main.items():
            self.labels[u] = unit_label(u, main)
        if dt is None or dt <= 0:
            return None, None, []

        events = [self.event(now, kind, u) for kind, units in (("start", started), ("stop", stopped))
                  for u in sorted(units)]
        row = system_row(now, dt, counters, prev, self.devices.netcap, pinned)
        ooms = row[-2]
        if ooms > 0:
            who = [self.labels.get(u, u) for u, v in usage.items() if v[9] > 0]
            events.append({"t": round(now, 1), "k": "oom",
                           "m": "OOM kill x%d%s" % (ooms, " in " + ", ".join(who[:3]) if who else "")})
        return row, self.record(self.minute.add(now, dt, groups, usage)), events

    def event(self, now, kind, unit):
        return {"t": round(now, 1), "k": kind, "u": unit, "m": "%s %s" % (kind, self.labels.get(unit, unit_label(unit)))}

    def record(self, minute):
        if minute is None:
            return None
        t, secs, procs, units = minute
        urow, prow = select_rows(procs, units, self.labels)
        return {"t": t, "s": round(secs, 1), "u": urow, "p": prow}

    def flush(self):
        return self.record(self.minute.take())
