"""On-disk format: what gets written, how it's rolled up, and housekeeping.

Data directory layout (one file per UTC day, append-only while current):

  sys-YYYYMMDD.tsv      one row per sample (5 s)          kept --keep-days (8)
  sys1m-YYYYMMDD.tsv    1-minute rollup of the above       kept 35 days
  sys1h-YYYYMMDD.tsv    1-hour rollup                      kept 400 days
  proc-YYYYMMDD.jsonl   per minute: top units + processes  kept --keep-days (8)
  proc1h-YYYYMMDD.jsonl hourly rollup of the above         kept 400 days
  events-YYYYMMDD.jsonl unit start/stop, OOM kills, boots  kept 400 days

TSV files start with a "#field<TAB>field..." header, so readers cope with
files written by older or newer versions (unknown columns become NaN).
"""

import fcntl
import json
import operator
import os
import re
import time
from array import array

from .util import NAN, atomic_write, read, unit_label, utcday

# name -> how to roll it up: "mean" (dur-weighted), "max" (mean + keep the max), "sum"
SYS_SCHEMA = [
    ("cpu", "max"), ("usr", "mean"), ("sys", "mean"), ("iow", "mean"), ("stl", "mean"),
    ("l1", "max"), ("l5", "mean"), ("l15", "mean"), ("run", "mean"), ("blk", "max"),
    ("mem", "max"), ("swap", "mean"), ("swpio", "max"), ("disk", "max"), ("drd", "mean"),
    ("dwr", "mean"), ("nrx", "mean"), ("ntx", "mean"),
    ("pcpu", "max"), ("pmem", "max"), ("pmemf", "mean"), ("pio", "max"), ("piof", "mean"),
    ("runq", "max"), ("hot", "max"), ("dlat", "max"), ("diops", "mean"), ("netpct", "max"),
    ("ndrop", "max"), ("retx", "max"), ("oom", "sum"), ("majf", "max"),
]
RAW_FIELDS = ("ts", "dt") + tuple(name for name, _ in SYS_SCHEMA)
VALUE_FIELDS = tuple(name for name, _ in SYS_SCHEMA) + ("net",)        # net = max(rx, tx)
MAX_FIELDS = tuple(name for name, how in SYS_SCHEMA if how == "max") + ("net",)
SUM_FIELDS = frozenset(name for name, how in SYS_SCHEMA if how == "sum")
HIST_FIELDS = ("ts", "dur") + VALUE_FIELDS + tuple(f + "_max" for f in MAX_FIELDS)

FILE_RE = re.compile(r"^(sys|sys1m|sys1h|proc|proc1h|events)-(\d{8})\.(tsv|jsonl)$")
SYS_KINDS = {"sys": 0, "sys1m": 1, "sys1h": 2}       # lower = finer = preferred
PROC_KINDS = {"proc": 0, "proc1h": 2}

# Indices into the per-bucket vectors (kept short on disk).
# process group: cpu_s, peak%, rss_kb, read_b, write_b, nprocs, pinned_s
# unit:          cpu_s, peak%, mem_b, limit_b, read_b, write_b, cpu_wait_s, mem_stall_s,
#                io_stall_s, throttled_s, oom_kills


# ------------------------------------------------------------- selection

def _top(items, key, n, floor=0.0):
    return [k for k, v in sorted(items, key=lambda kv: key(kv[1]), reverse=True)[:n] if key(v) > floor]


def select_rows(procs, units, labels, wide=False):
    """Choose what to store for one bucket so the file stays small.

    procs: {(user, name, unit): process vector}; units: {unit: unit vector}.
    Process groups are picked by their totals across all units (so 18 copies of
    one agent in 18 containers still rank), then stored per unit for drill-down.
    """
    m = 2 if wide else 1
    totals = {}
    for (user, name, unit), v in procs.items():
        t = totals.setdefault((user, name), [0.0, 0, 0, 0.0])
        t[0] += v[0]
        t[1] += v[2]
        t[2] += v[3] + v[4]
        t[3] += v[6]
    items = list(totals.items())
    keep = set(_top(items, lambda t: t[0], 15 * m, 0.005) + _top(items, lambda t: t[1], 8 * m) +
               _top(items, lambda t: t[2], 8 * m) + _top(items, lambda t: t[3], 5, 0.005))

    uitems = list(units.items())
    ukeep = set(_top(uitems, lambda v: v[0], 10 * m, 0.005) + _top(uitems, lambda v: v[2], 6 * m) +
                _top(uitems, lambda v: v[4] + v[5], 6 * m) + _top(uitems, lambda v: v[6] + v[7] + v[8], 6 * m, 0.005) +
                [u for u, v in uitems if v[10] > 0 or v[9] > 0.5])

    # the busiest processes inside the busiest units, for drill-down
    busiest = set(_top(uitems, lambda v: v[0], 8))
    per_unit = {}
    for k, v in procs.items():
        if k[2] in busiest:
            per_unit.setdefault(k[2], []).append((k, v))
    extra = set()
    for rows in per_unit.values():
        extra.update(_top(rows, lambda v: v[0], 5, 0.005))

    by_name = {}
    for k, v in procs.items():
        if k[:2] in keep or k in extra:
            by_name.setdefault(k[:2], []).append((k, v))
    prow = []
    for (user, name), rows in by_name.items():
        rows.sort(key=lambda kv: kv[1][0], reverse=True)
        for (_, _, unit), v in rows[:8]:
            prow.append([user, name, unit] + _round(v, PROC_DIGITS))
        if rows[8:]:                                 # same name in many more units: lump them
            prow.append([user, name, "(other)"] + _round(lump([v for _, v in rows[8:]], peaks=(1, 5)), PROC_DIGITS))
    urow = [[u, labels.get(u) or unit_label(u)] + _round(units[u], UNIT_DIGITS) for u in ukeep]

    # everything not stored, lumped, so tables still add up to the whole machine
    stored = {(r[0], r[1], r[2]) for r in prow}
    rest = [v for k, v in procs.items() if k not in stored and k[:2] not in keep]
    if rest:
        prow.append(["", "(everything else)", "(other)"] + _round(lump(rest, peaks=(1, 2, 5)), PROC_DIGITS))
    rest = [v for u, v in uitems if u not in ukeep]
    if rest:
        urow.append(["(other)", "(%d smaller units)" % len(rest)] + _round(lump(rest, peaks=(1, 3)), UNIT_DIGITS))
    return urow, prow


PROC_DIGITS = (2, 1, 0, 0, 0, 0, 1)
UNIT_DIGITS = (2, 1, 0, 0, 0, 0, 2, 2, 2, 2, 0)


def lump(vectors, peaks):
    acc = [0.0] * len(vectors[0])
    for v in vectors:
        merge(acc, v, peaks)
    return acc


def _round(v, digits):
    return [round(x, d) if d else int(x) for x, d in zip(v, digits)]


# ------------------------------------------------------------- sys files

def parse_sys_lines(lines, header, last_ts):
    """Parse TSV rows (column-oriented) newer than last_ts. Returns (cols, last_ts)."""
    body = [line for line in lines if line and line[0] != "#"]
    n = len(header)
    try:                       # fast path: every row well-formed and in order -> one float() pass
        flat = array("d", map(float, "\t".join(body).split("\t"))) if body else array("d")
        ts = flat[0::n]
        if len(flat) == n * len(body) and (not body or ts[0] > last_ts) and all(map(operator.lt, ts, ts[1:])):
            cols = {name: flat[i::n] for i, name in enumerate(header)}
            return complete_cols(cols, len(body)), (ts[-1] if body else last_ts)
    except ValueError:
        pass
    rows = []
    for line in lines:
        if not line or line[0] == "#":
            continue
        parts = line.split("\t")
        if len(parts) != len(header):
            continue
        try:
            vals = [float(x) for x in parts]
        except ValueError:
            continue
        if vals[0] > last_ts:
            last_ts = vals[0]
            rows.append(vals)
    cols = {name: array("d", col) for name, col in zip(header, zip(*rows))} if rows else {}
    return complete_cols(cols, len(rows)), last_ts


def complete_cols(cols, n):
    """Fill in derived and missing columns so every block has HIST_FIELDS."""
    out = {f: cols[f] for f in HIST_FIELDS if f in cols}
    out.setdefault("ts", array("d"))
    if "net" not in out:
        rx, tx = cols.get("nrx"), cols.get("ntx")
        out["net"] = array("d", map(max, rx, tx)) if rx is not None and tx is not None else array("d", [NAN]) * n
    if "dur" not in out:
        dt = cols.get("dt")
        out["dur"] = (array("d", (x if 0 < x < 600 else 5.0 for x in dt)) if dt is not None
                      else array("d", [5.0]) * n)
    for f in VALUE_FIELDS:
        out.setdefault(f, array("d", [NAN]) * n)
    for f in MAX_FIELDS:
        if f + "_max" not in out:
            out[f + "_max"] = array("d", out[f])
    return out


def empty_cols():
    return {f: array("d") for f in HIST_FIELDS}


def read_sys_file(path):
    lines = read(path).splitlines()
    header = lines[0][1:].split("\t") if lines and lines[0].startswith("#") else list(RAW_FIELDS)
    return parse_sys_lines(lines, header, -1.0)[0]


def rollup_cols(cols, bucket):
    """Aggregate into `bucket`-second rows: duration-weighted means, maxima kept, sums summed."""
    ts, dur = cols["ts"], cols["dur"]
    out = {f: [] for f in HIST_FIELDS}
    i, n = 0, len(ts)
    while i < n:
        start = int(ts[i] // bucket) * bucket
        j = i
        while j < n and ts[j] < start + bucket:
            j += 1
        out["ts"].append(float(start))
        out["dur"].append(sum(dur[i:j]))
        for f in VALUE_FIELDS:
            pairs = [(x, d) for x, d in zip(cols[f][i:j], dur[i:j]) if x == x]
            if f in SUM_FIELDS:
                out[f].append(sum(x for x, _ in pairs))
            else:
                w = sum(d for _, d in pairs)
                out[f].append(sum(x * d for x, d in pairs) / w if w else NAN)
        for f in MAX_FIELDS:
            vals = [x for x in cols[f + "_max"][i:j] if x == x]
            out[f + "_max"].append(max(vals) if vals else NAN)
        i = j
    return {f: array("d", v) for f, v in out.items()}


def cols_to_tsv(cols):
    fmt = lambda f, x: "nan" if x != x else ("%.1f" % x if f == "ts" else "%.6g" % x)
    lines = ["#" + "\t".join(HIST_FIELDS)]
    for i in range(len(cols["ts"])):
        lines.append("\t".join(fmt(f, cols[f][i]) for f in HIST_FIELDS))
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------- proc files

def parse_proc(obj):
    """One bucket record -> (t, secs, units, procs). Reads v1 ("g") records too."""
    t, secs = float(obj["t"]), float(obj.get("s", 60))
    if "p" in obj:
        procs = [(str(r[0]), str(r[1]), str(r[2])) + tuple(float(x) for x in r[3:10]) for r in obj["p"]]
    else:
        procs = [(str(r[0]), str(r[1]), "") + tuple(float(x) for x in r[2:8]) + (0.0,) for r in obj.get("g", [])]
    units = [(str(r[0]), str(r[1])) + tuple(float(x) for x in r[2:13]) for r in obj.get("u", [])]
    return t, secs, units, procs


def rollup_proc(lines, bucket=3600):
    """Aggregate minute records into `bucket`-second records (same schema)."""
    out, cur = [], None
    for line in lines:
        try:
            t, secs, units, procs = parse_proc(json.loads(line))
        except (ValueError, KeyError, TypeError, IndexError):
            continue
        start = int(t // bucket) * bucket
        if cur is None or cur["t"] != start:
            cur = {"t": start, "s": 0.0, "p": {}, "u": {}, "labels": {}}
            out.append(cur)
        cur["s"] += secs
        for r in procs:
            merge(cur["p"].setdefault(r[:3], [0.0] * 7), r[3:], peaks=(1, 2, 5))
        for r in units:
            merge(cur["u"].setdefault(r[0], [0.0] * 11), r[2:], peaks=(1, 2, 3))
            cur["labels"][r[0]] = r[1]
    text = []
    for b in out:
        urow, prow = select_rows(b["p"], b["u"], b["labels"], wide=True)
        text.append(json.dumps({"t": b["t"], "s": round(b["s"], 1), "u": urow, "p": prow}, separators=(",", ":")))
    return "".join(line + "\n" for line in text)


def merge(acc, vec, peaks):
    """acc += vec, except indices in `peaks`, which take the max."""
    for i, x in enumerate(vec):
        acc[i] = max(acc[i], x) if i in peaks else acc[i] + x


# ------------------------------------------------------------- writer

class Store:
    def __init__(self, directory, keep_days=8, keep_1m_days=35, keep_1h_days=400):
        self.dir = directory
        self.keep = {"sys": keep_days, "proc": keep_days, "sys1m": keep_1m_days,
                     "sys1h": keep_1h_days, "proc1h": keep_1h_days, "events": keep_1h_days}
        self.open_files = {}

    def _append(self, kind, ts, text):
        day = utcday(ts)
        cur = self.open_files.get(kind)
        if not cur or cur[0] != day:
            if cur:
                cur[1].close()
            cur = self.open_files[kind] = (day, self._open(kind, day))
        cur[1].write(text)
        cur[1].flush()

    def _open(self, kind, day):
        path = os.path.join(self.dir, "%s-%s.%s" % (kind, day, "tsv" if kind == "sys" else "jsonl"))
        header = "#" + "\t".join(RAW_FIELDS) + "\n"
        existing = os.path.getsize(path) if os.path.exists(path) else 0
        fh = open(path, "a", encoding="utf-8")
        if existing:
            with open(path, "rb") as r:
                first = r.readline().decode("utf-8", "replace")
                r.seek(-1, 2)
                if r.read(1) != b"\n":
                    fh.write("\n")                         # a crash left half a line
            if kind == "sys" and first != header:
                fh.write(header)                           # written by another version
        elif kind == "sys":
            fh.write(header)
        return fh

    def write_sys(self, row):
        self._append("sys", row[0], "\t".join("nan" if v != v else str(v) for v in row) + "\n")

    def write_json(self, kind, obj):
        self._append(kind, obj["t"], json.dumps(obj, separators=(",", ":")) + "\n")

    def files(self):
        out = {}
        for name in os.listdir(self.dir):
            m = FILE_RE.match(name)
            if m:
                out.setdefault(m.group(1), {})[m.group(2)] = os.path.join(self.dir, name)
        return out

    def maintain(self, now=None):
        """Roll up finished days, then drop files past their retention."""
        now = now or time.time()
        today = utcday(now)
        fs = self.files()
        have = lambda kind, day: day in fs.get(kind, {})
        for day, path in sorted(fs.get("sys", {}).items()):
            if day < today and not (have("sys1m", day) and have("sys1h", day)):
                cols = read_sys_file(path)
                for kind, bucket in (("sys1m", 60), ("sys1h", 3600)):
                    if not have(kind, day):
                        atomic_write(os.path.join(self.dir, "%s-%s.tsv" % (kind, day)), cols_to_tsv(rollup_cols(cols, bucket)))
        for day, path in sorted(fs.get("sys1m", {}).items()):
            if day < today and not have("sys1h", day):
                atomic_write(os.path.join(self.dir, "sys1h-%s.tsv" % day), cols_to_tsv(rollup_cols(read_sys_file(path), 3600)))
        for day, path in sorted(fs.get("proc", {}).items()):
            if day < today and not have("proc1h", day):
                atomic_write(os.path.join(self.dir, "proc1h-%s.jsonl" % day), rollup_proc(read(path).splitlines()))
        for kind, days in self.files().items():
            cutoff = utcday(now - self.keep[kind] * 86400)
            for day, path in days.items():
                if day < cutoff:
                    os.remove(path)


# ------------------------------------------------------------- locking

def acquire_lock(directory):
    """Become the recorder for `directory`; None if someone else is (or no access)."""
    try:
        os.makedirs(directory, exist_ok=True)
        fd = os.open(os.path.join(directory, "lock"), os.O_RDWR | os.O_CREAT, 0o640)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def recorder_status(directory):
    """(running, pid) of the process holding the lock."""
    try:
        fd = os.open(os.path.join(directory, "lock"), os.O_RDONLY)
    except OSError:
        return False, None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False, None
    except OSError:
        pid = os.read(fd, 32).decode(errors="replace").strip()
        return True, int(pid) if pid.isdigit() else None
    finally:
        os.close(fd)
