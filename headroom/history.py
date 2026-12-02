"""Reading recorded data back: level-of-detail loading and the queries the UI needs.

Each finished UTC day is normally served from its rollups (1-minute samples,
hourly process records): a week is ~10k rows, a year ~9k more. Only today, and
days the UI is zoomed into closely enough to need it (want_detail), load the
5-second samples and per-minute process records.
"""

import bisect
import json
import operator
import os
import re
import socket
import time
from array import array

from . import __version__
from .store import FILE_RE, HIST_FIELDS, RAW_FIELDS, empty_cols, parse_proc, parse_sys_lines
from .util import NCPU, meminfo, read, unit_label, utcday

CONTAINER_LABEL = re.compile(r"^(.*?)ctr [0-9a-f]{8}(.*)$")

PROC_COLS = ("pg", "pu", "pcpu", "ppeak", "prss", "prd", "pwr", "pn", "ppin")
UNIT_COLS = ("uu", "ucpu", "upeak", "umem", "ulim", "urd", "uwr", "ucw", "ums", "uis", "uthr", "uoom")


class Buckets:
    """Per-minute (or per-hour) process and unit records as flat columns."""

    def __init__(self):
        self.t, self.secs, self.pstart, self.ustart = array("d"), array("d"), array("l"), array("l")
        for c in PROC_COLS + UNIT_COLS:
            setattr(self, c, array("i" if c in ("pg", "pu", "uu") else "d"))

    def extend(self, other, k):
        """Append `other` from its k-th bucket on, re-basing the row offsets."""
        if k >= len(other.t):
            return
        p0, u0 = other.pstart[k], other.ustart[k]
        po, uo = len(self.pg), len(self.uu)
        self.t.extend(other.t[k:])
        self.secs.extend(other.secs[k:])
        self.pstart.extend(x - p0 + po for x in other.pstart[k:])
        self.ustart.extend(x - u0 + uo for x in other.ustart[k:])
        for c in PROC_COLS:
            getattr(self, c).extend(getattr(other, c)[p0:])
        for c in UNIT_COLS:
            getattr(self, c).extend(getattr(other, c)[u0:])

    def rows(self, i, kind):
        """Index range of bucket i's process ("p") or unit ("u") rows."""
        start = self.pstart if kind == "p" else self.ustart
        end = start[i + 1] if i + 1 < len(self.t) else len(self.pg if kind == "p" else self.uu)
        return range(start[i], end)


class History:
    def __init__(self, directory):
        self.dir = directory
        self.sys_days, self.proc_days = {}, {}      # day -> {"path", "off", ...}
        self.event_offsets, self.events = {}, []      # events: sorted (t, kind, msg, unit)
        self.cols, self.buckets = empty_cols(), Buckets()
        self.groups, self.group_ix = [], {}           # (user, name)
        self.units, self.unit_ix = [], {}             # unit id
        self.labels = {}
        self.queue, self.version, self.cache, self.groups_of = [], 0, {}, {}
        self.detail = {"sys": set(), "proc": set()}  # days to serve at full resolution
        self.box = self.read_box()

    def read_box(self):
        """Identity of the box the data is from (written by its recorder), else this one."""
        try:
            box = json.loads(read(os.path.join(self.dir, "state.json")))
        except (OSError, ValueError):
            box = {}
        if "host" not in box:
            box["host"] = socket.gethostname().split(".")[0]
            box["ncpu"] = NCPU
            try:
                box["mem"] = meminfo().get("MemTotal", 0) * 1024
            except OSError:
                box["mem"] = 0
        return box

    def intern(self, names, index, key):
        if key not in index:
            index[key] = len(names)
            names.append(key)
        return index[key]

    # ----------------------------------------------------------- loading
    PREFER = {("sys", True): ("sys", "sys1m", "sys1h"), ("sys", False): ("sys1m", "sys1h", "sys"),
              ("proc", True): ("proc", "proc1h"), ("proc", False): ("proc1h", "proc")}

    def want_detail(self, sys_span=None, proc_span=None):
        """Ask for full resolution over these (t0, t1) spans. True if that changes what to load."""
        def days(span):
            if span is None:
                return set()
            return {utcday(t) for t in range(int(span[0]) // 86400 * 86400, int(span[1]) + 1, 86400)}
        new = {"sys": days(sys_span), "proc": days(proc_span)}
        changed = new != self.detail
        self.detail = new
        return changed

    def plan(self):
        """Pick the file to serve each day from and queue loads: tails first, then days newest-first."""
        found, best, today = {}, {}, utcday(time.time())
        try:
            names = os.listdir(self.dir)
        except OSError:
            return
        events = []
        for name in names:
            m = FILE_RE.match(name)
            if not m:
                continue
            kind, day, path = m.group(1), m.group(2), os.path.join(self.dir, name)
            if kind == "events":
                events.append(path)
                continue
            found.setdefault((kind.rstrip("1mh"), day), {})[kind] = path
        for (what, day), kinds in found.items():
            fine = day >= today or day in self.detail[what]
            kind = next(k for k in self.PREFER[(what, fine)] if k in kinds)
            best[(what, day)] = (kind, kinds[kind])
        tails, loads = [("events", p) for p in sorted(events)], []
        for (what, day), (kind, path) in best.items():
            loaded = (self.sys_days if what == "sys" else self.proc_days).get(day)
            if loaded is None or loaded["path"] != path:
                loads.append((what, day, path))
            elif kind in ("sys", "proc"):                    # still being written
                tails.append((what + "-tail", day, path))
        for days, what in ((self.sys_days, "sys"), (self.proc_days, "proc")):
            for day in [d for d in days if (what, d) not in best]:
                del days[day]
                self.version += 1
        self.queue = tails + sorted(loads, key=lambda x: x[1], reverse=True)

    def poll(self, budget=None):
        """Load new data, spending at most ~budget seconds on whole days. Returns days left to load."""
        t0 = time.monotonic()
        self.plan()
        changed = False
        while self.queue:
            job = self.queue.pop(0)
            if job[0] == "events":
                changed |= self.load_events(job[1])
            elif job[0].startswith("sys"):
                changed |= self.load_sys(job[1], job[2], tail=job[0].endswith("tail"))
            else:
                changed |= self.load_proc(job[1], job[2], tail=job[0].endswith("tail"))
            if budget is not None and not job[0].endswith("tail") and time.monotonic() - t0 > budget:
                break
        if changed:
            self.rebuild()
        return sum(1 for j in self.queue if j[0] in ("sys", "proc"))

    def load_all(self):
        while self.poll():
            pass

    def read_new(self, path, offset):
        """Complete lines appended to `path` since `offset`: (text, new_offset)."""
        try:
            size = os.path.getsize(path)
        except OSError:
            return "", offset
        if size < offset:
            offset = 0
        if size == offset:
            return "", offset
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read(size - offset)
        end = data.rfind(b"\n") + 1
        return data[:end].decode("utf-8", "replace"), offset + end

    def load_sys(self, day, path, tail):
        d = self.sys_days.get(day) if tail else None
        if d is None:
            d = self.sys_days[day] = {"path": path, "off": 0, "header": list(RAW_FIELDS), "last": -1.0,
                                      "cols": empty_cols()}
        text, d["off"] = self.read_new(path, d["off"])
        chunk, changed = [], not tail
        for line in text.splitlines() + ["#"]:              # a header (or the end) flushes a chunk
            if not line.startswith("#"):
                chunk.append(line)
                continue
            if chunk:
                cols, d["last"] = parse_sys_lines(chunk, d["header"], d["last"])
                for f in HIST_FIELDS:
                    d["cols"][f].extend(cols[f])
                changed |= bool(len(cols["ts"]))
                chunk = []
            if len(line) > 1:
                d["header"] = line[1:].split("\t")
        return changed

    def load_proc(self, day, path, tail):
        d = self.proc_days.get(day) if tail else None
        if d is None:
            d = self.proc_days[day] = {"path": path, "off": 0, "b": Buckets()}
        text, d["off"] = self.read_new(path, d["off"])
        b = d["b"]
        lines = text.splitlines()
        try:
            objs = json.loads("[" + ",".join(lines) + "]")     # one parse for the whole chunk
        except ValueError:
            objs = []
            for line in lines:                                  # a damaged line: go one by one
                try:
                    objs.append(json.loads(line))
                except ValueError:
                    pass
        pcols = {c: [] for c in PROC_COLS}
        ucols = {c: [] for c in UNIT_COLS}
        for obj in objs:
            try:
                t, secs, units, procs = parse_proc(obj)
            except (KeyError, TypeError, IndexError, ValueError):
                continue
            if b.t and t < b.t[-1]:
                continue
            if b.t and t == b.t[-1]:          # same minute from two recorder runs (a restart): merge
                b.secs[-1] += secs
            else:
                b.t.append(t)
                b.secs.append(secs)
                b.pstart.append(len(b.pg) + len(pcols["pg"]))
                b.ustart.append(len(b.uu) + len(ucols["uu"]))
            for r in procs:
                pcols["pg"].append(self.intern(self.groups, self.group_ix, r[:2]))
                pcols["pu"].append(self.intern(self.units, self.unit_ix, r[2]))
                for c, x in zip(PROC_COLS[2:], r[3:]):
                    pcols[c].append(x)
            for r in units:
                ucols["uu"].append(self.intern(self.units, self.unit_ix, r[0]))
                self.labels[r[0]] = r[1]
                for c, x in zip(UNIT_COLS[1:], r[2:]):
                    ucols[c].append(x)
        for c, vals in list(pcols.items()) + list(ucols.items()):
            getattr(b, c).extend(vals)
        return bool(text) or not tail

    def load_events(self, path):
        text, self.event_offsets[path] = self.read_new(path, self.event_offsets.get(path, 0))
        for line in text.splitlines():
            try:
                o = json.loads(line)
                self.events.append((float(o["t"]), str(o["k"]), str(o.get("m", "")), o.get("u")))
            except (ValueError, KeyError, TypeError):
                pass
        self.events.sort(key=lambda e: e[0])
        return bool(text)

    def rebuild(self):
        """Concatenate the day blocks (keeping time strictly increasing)."""
        cols, last = empty_cols(), -1.0
        for day in sorted(self.sys_days):
            c = self.sys_days[day]["cols"]
            k = bisect.bisect_right(c["ts"], last)
            if k < len(c["ts"]):
                for f in HIST_FIELDS:
                    cols[f].extend(c[f][k:])
                last = cols["ts"][-1]
        buckets, last = Buckets(), -1.0
        for day in sorted(self.proc_days):
            b = self.proc_days[day]["b"]
            k = bisect.bisect_right(b.t, last)
            buckets.extend(b, k)
            if len(buckets.t):
                last = buckets.t[-1]
        self.cols, self.buckets = cols, buckets
        self.version += 1
        self.cache, self.groups_of = {}, {}

    # ----------------------------------------------------------- queries
    def cached(self, key, compute):
        key = key + (self.version,)
        if key not in self.cache:
            self.cache[key] = compute()
        return self.cache[key]

    def oldest(self):
        return self.cols["ts"][0] if len(self.cols["ts"]) else None

    def series(self, field, t0, t1, ncols):
        """Per chart column: (mean, max) or None where there's no data."""
        return self.cached(("series", field, t0, t1, ncols), lambda: self._series(field, t0, t1, ncols))

    def _series(self, field, t0, t1, ncols):
        ts, v, dur = self.cols["ts"], self.cols[field], self.cols["dur"]
        vmax = self.cols.get(field + "_max", v)
        step = (t1 - t0) / ncols
        out, i = [None] * ncols, bisect.bisect_left(ts, t0)
        for c in range(ncols):
            j = bisect.bisect_left(ts, t0 + (c + 1) * step, i)
            if j > i:
                seg, segm = v[i:j], vmax[i:j]
                total, peak = sum(seg), max(segm)
                if total != total or peak != peak:           # some samples lack this field
                    seg, segm = [x for x in seg if x == x], [x for x in segm if x == x]
                    total, peak = sum(seg), max(segm or seg or [0])
                if len(seg):
                    out[c] = (total / len(seg), peak)
            elif i and t0 + c * step - ts[i - 1] <= max(2.5 * dur[i - 1], 15):
                out[c] = (v[i - 1], vmax[i - 1])              # column narrower than a sample
            i = j
        return out

    def stats(self, field, t0, t1, threshold=None):
        """avg / peak / peak time / time spent >= threshold / last value over [t0, t1)."""
        return self.cached(("stats", field, t0, t1, threshold), lambda: self._stats(field, t0, t1, threshold))

    def _stats(self, field, t0, t1, threshold):
        ts, v, dur = self.cols["ts"], self.cols[field], self.cols["dur"]
        vmax = self.cols.get(field + "_max", v)
        i, j = bisect.bisect_left(ts, t0), bisect.bisect_left(ts, t1)
        if j <= i:
            return None
        seg, segm, d = v[i:j], vmax[i:j], dur[i:j]
        avg = sum(map(operator.mul, seg, d)) / (sum(d) or 1.0)         # C-speed path
        peak = max(segm)
        if avg != avg or peak != peak:
            keep = [k for k in range(len(seg)) if seg[k] == seg[k]]
            if not keep:
                return None
            seg, segm, d, offs = ([seg[k] for k in keep], [segm[k] for k in keep], [d[k] for k in keep], keep)
            avg = sum(map(operator.mul, seg, d)) / (sum(d) or 1.0)
            peak = max(x for x in segm if x == x)
            peak_i = offs[segm.index(peak)]
        else:
            peak_i = segm.index(peak)
        over = sum(dd for x, dd in zip(seg, d) if x >= threshold) if threshold is not None else None
        return {"avg": avg, "peak": peak, "peak_t": ts[i + peak_i], "over": over, "last": seg[-1]}

    def bucket_range(self, t0, t1):
        t = self.buckets.t
        return range(bisect.bisect_left(t, t0), bisect.bisect_left(t, t1))

    def top_processes(self, t0, t1, units=None):
        """{group: [cpu_s, peak%, peak_t, rss_kb, rd, wr, n, pinned_s, {unit: cpu_s}]}, covered seconds.

        units: only processes in these units (a frozenset of unit indices).
        """
        return self.cached(("procs", t0 // 30, t1 // 30, units), lambda: self._top_processes(t0, t1, units))

    def _top_processes(self, t0, t1, units):
        b, acc, covered = self.buckets, {}, 0.0
        for i in self.bucket_range(t0, t1):
            covered += b.secs[i]
            peaks = {}
            for j in b.rows(i, "p"):
                if units is not None and b.pu[j] not in units:
                    continue
                x = acc.setdefault(b.pg[j], [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0.0, {}])
                x[0] += b.pcpu[j]
                peaks[b.pg[j]] = peaks.get(b.pg[j], 0.0) + b.ppeak[j]   # same name in several units
                x[3] = max(x[3], b.prss[j])
                x[4] += b.prd[j]
                x[5] += b.pwr[j]
                x[6] = max(x[6], b.pn[j])
                x[7] += b.ppin[j]
                x[8][b.pu[j]] = x[8].get(b.pu[j], 0.0) + b.pcpu[j]
            for g, pk in peaks.items():
                if pk > acc[g][1]:
                    acc[g][1], acc[g][2] = pk, b.t[i]
        return acc, covered

    def top_units(self, t0, t1, only=None):
        """{frozenset of unit indices: [cpu_s, peak%, peak_t, mem, limit, rd, wr, cpu_wait, mem_stall,
        io_stall, throttled, ooms]}, covered seconds.

        Short-lived containers running the same thing (one per job, say) are
        grouped into one row; their peak is the per-minute sum across members.
        only: aggregate just these units into a single row.
        """
        return self.cached(("units", t0 // 30, t1 // 30, only), lambda: self._top_units(t0, t1, only))

    def _top_units(self, t0, t1, only):
        b, acc, members, covered = self.buckets, {}, {}, 0.0
        group = (lambda u: "only") if only is not None else self.unit_group
        for i in self.bucket_range(t0, t1):
            covered += b.secs[i]
            peaks = {}
            for j in b.rows(i, "u"):
                if only is not None and b.uu[j] not in only:
                    continue
                key = group(b.uu[j])
                members.setdefault(key, set()).add(b.uu[j])
                x = acc.setdefault(key, [0.0] * 12)
                x[0] += b.ucpu[j]
                peaks[key] = peaks.get(key, 0.0) + b.upeak[j]
                x[3] = max(x[3], b.umem[j])
                x[4] = max(x[4], b.ulim[j])
                for k, c in enumerate(("urd", "uwr", "ucw", "ums", "uis", "uthr", "uoom"), 5):
                    x[k] += getattr(b, c)[j]
            for key, pk in peaks.items():
                if pk > acc[key][1]:
                    acc[key][1], acc[key][2] = pk, b.t[i]
        return {frozenset(members[k]): x for k, x in acc.items()}, covered

    def unit_group(self, u):
        """Group key: containers with the same owner and main process share one."""
        if u not in self.groups_of:
            m = CONTAINER_LABEL.match(self.label(u))
            self.groups_of[u] = (m.group(1), m.group(2)) if m else u
        return self.groups_of[u]

    def row_series(self, sel, t0, t1, ncols):
        """History of one table row: per column (avg cpu%, peak cpu%, peak memory) or None."""
        return self.cached(("row", sel, t0, t1, ncols), lambda: self._row_series(sel, t0, t1, ncols))

    def _row_series(self, sel, t0, t1, ncols):
        kind, ident, unit = sel
        b, step = self.buckets, (t1 - t0) / ncols
        cpu, secs, peak, mem = ([0.0] * ncols for _ in range(4))
        for i in self.bucket_range(t0, t1):
            used = pk = m = 0.0
            if kind == "u":
                for j in b.rows(i, "u"):
                    if b.uu[j] in ident:
                        used, pk, m = used + b.ucpu[j], pk + b.upeak[j], max(m, b.umem[j])
            else:
                for j in b.rows(i, "p"):
                    if b.pg[j] == ident and (unit is None or b.pu[j] in unit):
                        used, pk, m = used + b.pcpu[j], pk + b.ppeak[j], max(m, b.prss[j] * 1024)
            # a bucket (a minute or an hour) spans every column it overlaps
            first = int((b.t[i] - t0) / step)
            cols = [c for c in range(first, max(first + 1, int((b.t[i] + b.secs[i] - t0) / step))) if 0 <= c < ncols]
            for c in cols:
                cpu[c] += used / len(cols)
                secs[c] += b.secs[i] / len(cols)
                peak[c], mem[c] = max(peak[c], pk), max(mem[c], m)
        return [(100.0 * cpu[c] / secs[c], peak[c], mem[c]) if secs[c] else None for c in range(ncols)]

    def events_between(self, t0, t1):
        i = bisect.bisect_left(self.events, (t0,))
        j = bisect.bisect_left(self.events, (t1,))
        return self.events[i:j]

    def label(self, units):
        """Label for a unit index or a frozenset of them (a group)."""
        if not isinstance(units, frozenset):
            units = frozenset([units])
        names = sorted(self.labels.get(self.units[u]) or unit_label(self.units[u]) for u in units)
        if len(names) == 1:
            return names[0]
        m = CONTAINER_LABEL.match(names[0])
        return "%sctr x%d%s" % (m.group(1), len(names), m.group(2)) if m else "%s +%d" % (names[0], len(names) - 1)


def summary(hist, span, ncols):
    """Compact digest of this box for the fleet view (`headroom --summary`)."""
    now = time.time()
    t0 = now - span
    box = hist.box
    out = {"v": __version__, "host": box["host"], "ncpu": box["ncpu"], "mem": box["mem"], "span": span,
           "series": {}, "stats": {}}
    if box.get("btime"):
        out["uptime"] = now - box["btime"]
    for f in ("cpu", "l1", "mem", "disk", "netpct"):
        out["series"][f] = [[round(a, 1), round(b, 1)] if (a, b) != (None, None) else None
                            for a, b in ((c or (None, None)) for c in hist.series(f, t0, now, ncols))]
        out["stats"][f] = hist.stats(f, t0, now)
    acc, covered = hist.top_units(t0, now)
    top = sorted(acc.items(), key=lambda kv: kv[1][0], reverse=True)[:3]
    out["units"] = [[hist.label(u), round(100 * x[0] / (covered or 1), 1)] for u, x in top]
    out["ooms"] = sum(1 for e in hist.events_between(t0, now) if e[1] == "oom")
    return out
