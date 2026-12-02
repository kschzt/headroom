#!/usr/bin/env python3
"""Generate a week of realistic, entirely made-up headroom data.

    python3 tools/demo.py /tmp/headroom-demo
    headroom --dir /tmp/headroom-demo            (works on macOS too: viewing only)

The fake box "web-01" (32 cores, 128 GB) runs nginx, an API, Postgres, a report
service that leaks memory into its limit and gets OOM-killed, a nightly backup
that saturates the disk, and a fleet of batch-job containers that now and then
push the CPU into the red.
"""

import json
import math
import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from headroom.store import RAW_FIELDS, Store, select_rows  # noqa: E402

NCPU, MEM = 32, 128 * 2**30
STEP = 5.0
GiB = 2**30


def traffic(t):
    """0..1 request load: business-hours hump, quieter weekends, a little noise."""
    lt = time.localtime(t)
    h = lt.tm_hour + lt.tm_min / 60.0
    day = max(0.0, math.sin((h - 6) / 18 * math.pi)) if 6 <= h <= 24 else 0.0
    weekend = 0.55 if lt.tm_wday >= 5 else 1.0
    return min(1.0, 0.12 + 0.8 * day * weekend + random.gauss(0, 0.03))


class Box:
    def __init__(self, start, end):
        self.start, self.end = start, end
        self.l1 = self.l5 = self.l15 = 4.0
        self.reports_mem = 2.0 * GiB
        self.jobs = []                     # (start, end, cores, container id)
        self.incidents = [(end - 27 * 3600, 25 * 60), (end - 4.1 * 86400, 40 * 60), (end - 35 * 60, 9 * 60)]
        t = start
        while t < end:                     # batch jobs every ~25 min, 3-9 min long
            t += random.uniform(45, 110) * 60
            self.jobs.append((t, t + random.uniform(3, 9) * 60, random.uniform(3, 9), "%012x" % random.getrandbits(48)))
        self.oom_at = end - 2.6 * 86400 + 3600 * 1.7

    def sample(self, t):
        tr = traffic(t)
        lt = time.localtime(t)
        backup = lt.tm_hour == 2 and lt.tm_min < 40
        units = {
            "nginx.service": 1.6 * tr + 0.05,
            "api.service": 7.5 * tr + 0.3,
            "postgresql@16-main.service": 3.2 * tr + 0.2,
            "reports.service": 0.6 + 0.4 * tr,
            "(kernel)": 0.25 + 0.4 * tr,
        }
        if backup:
            units["backup.service"] = 1.8
        incident = next((s for s, d in self.incidents if s <= t < s + d), None)
        if incident is not None:           # a fleet of jobs + traffic storm saturates the box
            units["api.service"] += 9
            units["postgresql@16-main.service"] += 5
            units["user@1001/user.slice/libpod-%012x" % (int(incident) & 0xffffffffffff)] = 16
        for s, e, cores, cid in self.jobs:
            if s <= t < e:
                units["user@1001/user.slice/libpod-" + cid] = cores * (3.0 if incident is not None else 1.0)
        demand = sum(units.values())
        scale = min(1.0, NCPU / demand)
        units = {u: c * scale for u, c in units.items()}
        used = sum(units.values())
        runq = max(0.0, demand - NCPU) + random.uniform(0.2, 1.2) * tr

        # report service leaks ~1 GB/h until its 8 GB limit, then gets OOM-killed
        self.reports_mem = min(8 * GiB, self.reports_mem + 0.045 * GiB * STEP / 3600 * (1 + tr))
        oom = 0
        if self.reports_mem >= 7.98 * GiB or abs(t - self.oom_at) < STEP / 2:
            oom, self.reports_mem = 1, 1.5 * GiB

        a = 1 - math.exp(-STEP / 60)
        self.l1 += (used + runq + (2 if backup else 0) - self.l1) * a
        self.l5 += (self.l1 - self.l5) * (1 - math.exp(-STEP / 300))
        self.l15 += (self.l1 - self.l15) * (1 - math.exp(-STEP / 900))
        mem_used = 22 * GiB + self.reports_mem + 9 * GiB * tr
        disk = min(100.0, (93 + random.uniform(-4, 6)) if backup else 4 + 12 * tr + random.uniform(0, 3))
        rx, tx = 45e6 * tr + 2e5, 30e6 * tr + 1e5
        cpu = 100.0 * used / NCPU
        row = dict(ts=round(t, 1), dt=STEP, cpu=round(cpu, 1), usr=round(cpu * .74, 1), sys=round(cpu * .23, 1),
                   iow=1.8 if backup else 0.1, stl=0.0, l1=round(self.l1, 2), l5=round(self.l5, 2),
                   l15=round(self.l15, 2), run=int(used + runq), blk=2 if backup else 0,
                   mem=round(100.0 * mem_used / MEM, 1), swap=0.4, swpio=0, disk=round(disk, 1),
                   drd=round(140e6 if backup else 3e6 * tr), dwr=round(25e6 if backup else 9e6 * tr),
                   nrx=round(rx), ntx=round(tx), pcpu=round(min(100, 100 * runq / NCPU * 1.5), 2),
                   pmem=round(8.0 if self.reports_mem > 7.5 * GiB else 0.0, 2), pmemf=0.0,
                   pio=round(35.0 if backup else 0.3, 2), piof=round(20.0 if backup else 0.0, 2),
                   runq=round(runq, 2), hot=1 if incident is not None and incident == self.incidents[2][0] else 0,
                   dlat=round(24 + random.uniform(-6, 8) if backup else 0.4 + random.uniform(0, .3), 2),
                   diops=round(3800 if backup else 300 * tr), netpct=round(100 * max(rx, tx) / 125e6, 1),
                   ndrop=0.0, retx=round(2 + 40 * tr * (3 if incident is not None else 1)), oom=oom, majf=0.0)
        return [row[f] for f in RAW_FIELDS], units, backup, incident is not None, oom


PROCS = {
    "nginx.service": [("www-data", "nginx: worker process", 0.92, 64), ("root", "nginx: master process", 0.08, 1)],
    "api.service": [("app", "gunicorn api:app", 0.85, 17), ("app", "python3 [children]", 0.15, 0)],
    "postgresql@16-main.service": [("postgres", "postgres: N/main", 0.97, 40),
                                   ("postgres", "postgres: walwriter", 0.03, 1)],
    "reports.service": [("reports", "java reports.jar", 1.0, 1)],
    "backup.service": [("root", "restic backup", 0.9, 1), ("root", "restic [children]", 0.1, 0)],
    "(kernel)": [("root", "[kworker]", 0.6, 180), ("root", "[ksoftirqd]", 0.4, 32)],
}
LABELS = {"postgresql@16-main.service": "postgresql@16-main.service"}


def main(directory, days=7):
    random.seed(7)
    os.makedirs(directory, exist_ok=True)
    end = time.time()
    end -= end % STEP
    start = end - days * 86400
    box, store = Box(start, end), Store(directory)
    with open(os.path.join(directory, "state.json"), "w") as f:
        json.dump({"host": "web-01", "ncpu": NCPU, "mem": MEM, "btime": start - 3 * 86400}, f)
    store.write_json("events", {"t": start, "k": "rec", "m": "recorder started"})
    live = set()
    minute, acc_u, acc_p, secs = None, {}, {}, 0.0
    t = start
    while t <= end:
        row, units, backup, incident, oom = box.sample(t)
        store.write_sys(row)
        for u in set(units) - live:
            if "libpod" in u or u == "backup.service":
                store.write_json("events", {"t": t, "k": "start", "u": u, "m": "start " + label(u)})
        for u in live - set(units):
            if "libpod" in u or u == "backup.service":
                store.write_json("events", {"t": t, "k": "stop", "u": u, "m": "stop " + label(u)})
        live = set(units)
        if oom:
            store.write_json("events", {"t": t, "k": "oom", "u": "reports.service",
                                        "m": "OOM kill x1 in reports.service"})
            for k, kind in ((t + 1, "stop"), (t + 3, "start")):
                store.write_json("events", {"t": k, "k": kind, "u": "reports.service", "m": kind + " reports.service"})

        m = int(t // 60) * 60
        if minute is not None and m != minute:
            urow, prow = select_rows(acc_p, acc_u, {u: label(u) for u in acc_u})
            store.write_json("proc", {"t": minute, "s": secs, "u": urow, "p": prow})
            acc_u, acc_p, secs = {}, {}, 0.0
        minute, secs = m, secs + STEP
        for u, cores in units.items():
            cpu = cores * STEP
            mem = {"reports.service": box.reports_mem, "postgresql@16-main.service": 18 * GiB,
                   "api.service": 6 * GiB, "nginx.service": 0.4 * GiB}.get(u, 1.4 * GiB if "libpod" in u else 0)
            lim = {"reports.service": 8 * GiB}.get(u, 4 * GiB if "libpod" in u else 0)
            v = acc_u.setdefault(u, [0.0] * 11)
            v[0] += cpu
            v[1] = max(v[1], 100 * cores * random.uniform(1.0, 1.25))
            v[2], v[3] = max(v[2], mem), lim
            if u == "backup.service":
                v[4] += 140e6 * STEP
                v[5] += 25e6 * STEP
                v[8] += 0.6 * STEP
            if u == "postgresql@16-main.service":
                v[4] += 0.4e6 * STEP
                v[5] += 1.5e6 * STEP
                v[8] += (0.25 if backup else 0.01) * STEP
            if incident and u != "(kernel)":
                v[6] += 0.45 * STEP                       # tasks waiting for a CPU
            if u == "reports.service" and box.reports_mem > 7.5 * GiB:
                v[7] += 0.3 * STEP
            v[10] += oom if u == "reports.service" else 0
            for user, name, share, n in PROCS.get(u) or [("deploy", "python3 batch.py", 0.9, 6),
                                                         ("deploy", "catatonit", 0.0, 1)]:
                p = acc_p.setdefault((user, name, u), [0.0] * 7)
                p[0] += cpu * share
                p[1] = max(p[1], 100 * cores * share * random.uniform(1.0, 1.3))
                p[2] = max(p[2], mem / 1024 * share)
                p[5] = max(p[5], n)
                if name == "gunicorn api:app" and incident and box.incidents[2][0] <= t:
                    p[6] += STEP                            # one worker pinned at 100% of a core
        t += STEP
    for fh in store.open_files.values():
        fh[1].close()
    store.maintain()                     # rollups for finished days, as the recorder makes them
    print("wrote a week of demo data to %s" % directory)


def label(u):
    if "libpod-" in u:
        return "deploy: ctr %s python3 batch.py" % u.rsplit("-", 1)[1][:8]
    return LABELS.get(u, u)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
