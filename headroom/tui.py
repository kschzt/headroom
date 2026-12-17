"""The terminal UI for one box: charts over time, events, and who-did-it tables."""

import curses
import math
import time

from . import __version__, crashlog, pixels
from .store import recorder_status
from .themes import DEFAULT, THEMES, rgb
from .util import fbytes, fcputime, fdur

WINDOWS = [("1h", 3600), ("3h", 3 * 3600), ("6h", 6 * 3600), ("12h", 12 * 3600), ("1d", 86400),
           ("2d", 2 * 86400), ("3d", 3 * 86400), ("7d", 7 * 86400), ("30d", 30 * 86400),
           ("90d", 90 * 86400), ("1y", 365 * 86400)]
LEFT = 7                       # width of the y-axis labels
SPIKE = 0.85                   # "near the limit"
LOADS = (("l1", "1m"), ("l5", "5m"), ("l15", "15m"))       # drawn over each other in the LOAD panel

GLYPHS = {
    "utf": {"bar": " ▁▂▃▄▅▆▇█", "gap": "·", "limit": "╌", "grid": "┊", "axis": "│", "tick": "╵",
            "key": "━━", "cursor": "▲", "dot": "●", "sep": " · ",
            "events": {"oom": "✖", "boot": "⏻", "rec": "◆", "start": "▴", "stop": "▾"}},
    "ascii": {"bar": " __.--==#", "gap": ".", "limit": "-", "grid": ":", "axis": "|", "tick": "'",
              "cursor": "^", "dot": "*", "sep": " | ",
              "events": {"oom": "X", "boot": "B", "rec": "R", "start": "+", "stop": "-"}},
}
EVENT_RANK = {"oom": 4, "boot": 3, "rec": 2, "start": 1, "stop": 1}
SORTS = {"c": "cpu", "p": "peak", "m": "mem", "i": "io", "w": "wait"}
HELP = """headroom {v}

  1-9, wheel, + -      window 1h .. 1y (the wheel zooms around the mouse)
  click, <- ->         cursor on a moment; the table shows what ran then
  double-click, z      zoom into the cursor          [ ] pgup pgdn   pan
  n N                  next / previous spike (>= 85% of a limit)     0  live
  e E                  next / previous event (OOM kill, reboot, service)
  up down, click row   select a row: its own history appears as ROW
  enter                drill into the selected unit's processes   bksp  back
  g                    services & containers  <->  processes
  c p m i w            sort by cpu, peak, memory, io, waiting
  t                    hide the table      T  colors      esc  clear      q  quit

Charts show the average, with the peak in grey behind; red at the top means it hit the limit.
LOAD overlays the 1, 5 and 15 minute averages, all from zero: 1m on top = rising.
Above the core count it turns red; a red mark on that line is a shorter spike.
CPU% is exact scheduler time (/proc/schedstat), not tick samples.
WAIT / MSTALL / IOSTALL: share of time the unit had tasks stalled (PSI).
PINNED: time one thread sat at >= 90% of a core (single-thread bound)."""


class Theme:
    NAMES = ("g", "y", "r", "c", "m", "grey", "dim")
    LAYERS = tuple(f for f, _ in LOADS)

    def __init__(self, color=True, name="classic"):
        self.color, self.quiet, self.charts = False, False, ()
        self.a = {k: 0 for k in self.NAMES + ("bold", "header", "tab", "selected")}
        self.a.update(bold=curses.A_BOLD, header=curses.A_REVERSE, tab=curses.A_REVERSE | curses.A_BOLD,
                      selected=curses.A_REVERSE, dim=curses.A_DIM)
        if not color or not curses.has_colors():
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        rich = curses.COLORS >= 256
        t = THEMES[name if rich else "classic"]
        self.quiet, self.charts = t["quiet"], t["charts"]
        fg = dict(zip(self.NAMES, [t[k] for k in self.NAMES] if rich else
                      (curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_CYAN,
                       curses.COLOR_MAGENTA, 8 if curses.COLORS >= 16 else curses.COLOR_BLUE,
                       8 if curses.COLORS >= 16 else curses.COLOR_WHITE)))
        pairs = [(k, fg[k], bg) for k in self.NAMES]
        fg.update(self.charts, cursor=t["cursor"] if rich else fg["y"])
        pairs += [(k, fg[k], bg) for k in list(self.charts) + ["cursor"]]
        pairs += [("on_" + k, fg[k], fg["grey"]) for k in ["g", "y", "r", "c", "m"] + list(self.charts)]   # bar top with whisker
        layers = self.LAYERS + ("over",)
        fg.update(zip(layers, t["load"] + (t["over"],) if rich else
                      (curses.COLOR_BLUE, curses.COLOR_YELLOW, curses.COLOR_CYAN, curses.COLOR_RED)))
        pairs += [(k, fg[k], bg) for k in layers]
        pairs += [(k + "_on_" + b, fg[k], fg[b]) for k in self.LAYERS for b in layers if b != k]
        pairs += [("header", curses.COLOR_WHITE, t["header"] if rich else curses.COLOR_BLUE),
                  ("selected", curses.COLOR_WHITE, t["selected"] if rich else curses.COLOR_BLUE)]
        for n, (k, f, b) in enumerate(pairs, 1):
            try:
                curses.init_pair(n, f, b)
                self.a[k] = curses.color_pair(n) | (curses.A_BOLD if k == "header" else 0)
            except curses.error:
                pass
        self.color = True
        if not rich:
            self.a["dim"] |= curses.A_DIM

    def __getitem__(self, k):
        return self.a.get(k, 0)


class Canvas:
    """Clipped drawing on a curses window."""

    def __init__(self, scr, ascii_only, color=True, theme="classic"):
        self.scr = scr
        self.g = GLYPHS["ascii" if ascii_only else "utf"]
        self.a = Theme(color, theme)
        self.note, self.note_until = "", 0.0

    def size(self):
        return self.scr.getmaxyx()

    def put(self, y, x, text, attr=0):
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and 0 <= x < w:
            text = text[:w - x - (1 if y == h - 1 else 0)]
            try:
                self.scr.addstr(y, x, text, attr)
            except curses.error:
                pass
            return x + len(text)
        return x

    def fill(self, y, attr):
        self.put(y, 0, " " * self.size()[1], attr)

    def flash(self, text, secs=4.0):
        self.note, self.note_until = text, time.time() + secs

    def bar(self, y, x, rows, mean, peak, scale, color, cap_hot=False, cursor=False):
        """One chart column: a bar to `mean` with a grey whisker to `peak`, in eighth-cells."""
        g, a = self.g, self.a
        total = rows * 8
        em = int(round(min(max(mean, 0), scale) / scale * total))
        ep = max(em, int(round(min(max(peak, 0), scale) / scale * total)))
        for r in range(rows):
            lo, yy = r * 8, y + rows - 1 - r
            if em >= lo + 8:
                self.put(yy, x, g["bar"][8], a[color])
            elif em > lo:
                self.put(yy, x, g["bar"][em - lo], a["on_" + color] if ep - em >= 2 else a[color])
            elif ep > lo:
                self.put(yy, x, g["bar"][min(8, ep - lo)], a["r"] if cap_hot and ep <= lo + 8 else a["grey"])
            elif cursor:
                self.put(yy, x, g["axis"], a["cursor"] | a["bold"])

    def layers(self, y, x, rows, values, scale, limit=None, cursor=False):
        """One chart column of overlaid bars, all from zero, the shortest in front. values: {color: value}.
        Whatever rises above the limit is red.

        A cell holds two colors. Where a bar ends in a cell, that's the tallest bar and the
        background; inside the bars it's two of them, leaving out the thinnest if more meet (never the red).
        """
        g, a = self.g, self.a
        total = rows * 8
        bars = sorted(((max(1, int(round(min(max(v, 0), scale) / scale * total))), k) for k, v in values.items()),
                      key=lambda b: b[0])
        if limit and max(values.values()) >= limit:
            cut = int(limit / scale * total)
            bars = [(min(height, cut), k) for height, k in bars] + [(max(bars[-1][0], cut + 1), "over")]
        for r in range(rows):
            lo, yy = r * 8, y + rows - 1 - r
            top, color = bars[-1]
            if top <= lo:
                if cursor:
                    self.put(yy, x, g["axis"], a["cursor"] | a["bold"])
                continue
            if top < lo + 8:
                self.put(yy, x, g["bar"][top - lo], a[color])
                continue
            segs, at = [], lo                               # [eighths, color] from the bottom of the cell up
            for height, k in bars:
                end = min(height, lo + 8)
                if end > at:
                    segs.append([end - at, k])
                    at = end
            while len(segs) > 2:
                i = min((i for i in range(len(segs)) if segs[i][1] != "over"), key=lambda i: segs[i][0])
                heir = i + 1 if i + 1 < len(segs) and segs[i + 1][1] != "over" else i - 1
                segs[heir][0] += segs[i][0]
                del segs[i]
            if len(segs) == 2:
                self.put(yy, x, g["bar"][segs[0][0]], a[segs[0][1] + "_on_" + segs[1][1]])
            else:
                self.put(yy, x, g["bar"][8], a[segs[0][1]])


# ------------------------------------------------------------------ panels

def level(value, warn, crit):
    return "r" if value >= crit else "y" if value >= warn else "g"


class Panel:
    """One chart strip. kind: "pct" (0-100), "load" (vs cores), "rate" (bytes/s), "row" (selected row)."""

    def __init__(self, name, field, kind, ncpu, warn=60, crit=85):
        self.name, self.field, self.kind, self.ncpu, self.warn, self.crit = name, field, kind, ncpu, warn, crit

    def limit(self):
        return {"pct": 100.0, "load": float(self.ncpu)}.get(self.kind)

    def color(self, v):
        if self.kind == "load":
            return level(v / self.ncpu, 0.7, 1.0)
        return {"rate": "c", "row": "m"}.get(self.kind) or level(v, self.warn, self.crit)

    def fmt(self, v):
        if v is None or v != v:
            return "-"
        if self.kind in ("pct", "row"):
            return "%.0f%%" % v
        if self.kind == "load":
            return "%.2f" % v if v < 100 else "%.0f" % v
        return fbytes(v) + "/s"

    def threshold(self):
        return {"pct": self.crit, "load": self.ncpu}.get(self.kind)

    def scale(self, peak):
        return {"pct": 100.0, "load": max(self.ncpu, peak) * 1.08, "row": max(100.0, peak * 1.1)}.get(
            self.kind, max(peak * 1.1, 1024.0))


def default_panels(ncpu):
    return [Panel("CPU", "cpu", "pct", ncpu), Panel("LOAD", "l1", "load", ncpu), Panel("MEM", "mem", "pct", ncpu, 75, 90),
            Panel("DISK", "disk", "pct", ncpu), Panel("NET", "netpct", "pct", ncpu)]


def panel_details(field, s, events):
    """Extra facts for a panel title. s(field) -> stats dict or None."""
    out = []

    def add(fmt, f, key="avg", floor=None):
        st = s(f)
        if st and (floor is None or st[key] >= floor):
            out.append(fmt % st[key])

    if field == "cpu":
        u, k = s("usr"), s("sys")
        if u and k:
            out.append("usr %.0f%% sys %.0f%%" % (u["avg"], k["avg"]))
        add("iowait %.1f%%", "iow", floor=0.1)
        add("steal %.1f%%", "stl", floor=0.1)
        q = s("runq")
        if q:
            out.append("waiting for a cpu avg %.1f peak %.0f tasks" % (q["avg"], q["peak"]))
        add("threads pinned at 100%% of a core: peak %d", "hot", "peak", 1)
    elif field == "l1":
        b = s("blk")
        if b:
            out.append("blocked (D) avg %.1f peak %.0f" % (b["avg"], b["peak"]))
        add("cpu pressure avg %.1f%%", "pcpu")
    elif field == "mem":
        add("swap used %.0f%%", "swap")
        st = s("swpio")
        if st and st["peak"]:
            out.append("swap io peak %s/s" % fbytes(st["peak"]))
        add("major faults peak %.0f/s", "majf", "peak", 1)
        add("pressure avg %.1f%%", "pmem")
        ooms = sum(1 for e in events if e[1] == "oom")
        if ooms:
            out.append("OOM kills %d" % ooms)
    elif field == "disk":
        lat = s("dlat")
        if lat:
            out.append("latency avg %.1fms peak %.0fms" % (lat["avg"], lat["peak"]))
        r, w = s("drd"), s("dwr")
        if r and w:
            out.append("read %s/s write %s/s" % (fbytes(r["avg"]), fbytes(w["avg"])))
        add("io pressure avg %.1f%%", "pio")
    elif field in ("net", "netpct"):
        r, w = s("nrx"), s("ntx")
        if r and w:
            out.append("rx %s/s tx %s/s" % (fbytes(r["avg"]), fbytes(w["avg"])))
        add("tcp retransmits peak %.0f/s", "retx", "peak", 1)
        add("drops peak %.0f/s", "ndrop", "peak", 1)
    return out


# ------------------------------------------------------------------ tables

def table_columns(ui, kind):
    """(title, width, sort key, priority, cell(row_vector, covered_s) -> (text, attr))."""
    a = ui.c.a
    pct = lambda v: "%.1f" % v if v < 1000 else "%.0f" % v
    peak = lambda x, cov: ("%.0f" % x[1], a["r"] if x[1] >= ui.ncpu * 50 else a["y"] if x[1] >= 95 else 0)
    when = lambda x, cov: (ui.tfmt(x[2], 2 * 86400) if x[1] > 0 else "-", a["dim"])
    avg = lambda x, cov: (pct(100 * x[0] / cov), a["bold"] if x[0] / cov >= 0.95 else 0)
    size = lambda i: lambda x, cov: (fbytes(x[i]) if x[i] else "-", 0)

    def stall(i):
        def cell(x, cov):
            p = 100.0 * x[i] / cov
            return ("-", 0) if p < 0.05 else ("%.1f%%" % p, a["r"] if p >= 25 else a["y"] if p >= 5 else 0)
        return cell

    def of_limit(x, cov):
        if not x[3] or not x[4]:
            return "-", 0
        p = 100.0 * x[3] / x[4]
        return "%.0f%%" % p, a["r"] | a["bold"] if p >= 90 else a["y"] if p >= 75 else 0

    if kind == "units":
        return [("AVG%", 6, "cpu", 10, avg), ("PEAK%", 6, "peak", 9, peak), ("PEAK AT", 11, "peak", 3, when),
                ("WAIT", 6, "wait", 8, stall(7)), ("MSTALL", 6, "wait", 6, stall(8)),
                ("IOSTALL", 7, "wait", 6, stall(9)), ("MEM PK", 6, "mem", 8, size(3)),
                ("OF LIM", 6, "mem", 7, of_limit),
                ("THROTL", 6, "wait", 4, lambda x, c: (fdur(x[10]) if x[10] >= .5 else "-", a["y"] if x[10] >= .5 else 0)),
                ("OOM", 3, "mem", 7, lambda x, c: (str(int(x[11])) if x[11] else "-", a["r"] | a["bold"] if x[11] else 0)),
                ("READ", 6, "io", 5, size(5)), ("WRITE", 6, "io", 5, size(6))]
    mem_pct = lambda x, c: ("%.1f" % (100.0 * x[3] * 1024 / ui.memtotal) if x[3] else "-",
                            a["r"] if x[3] * 1024 >= ui.memtotal / 2 else 0)
    return [("AVG%", 6, "cpu", 10, avg), ("PEAK%", 6, "peak", 9, peak), ("PEAK AT", 11, "peak", 3, when),
            ("CPU TIME", 9, "cpu", 4, lambda x, c: (fcputime(x[0]), 0)),
            ("PINNED", 6, "peak", 8, lambda x, c: (fdur(x[7]) if x[7] >= 1 else "-",
                                                   a["r"] if x[7] >= 60 else a["y"] if x[7] >= 1 else 0)),
            ("RSS PK", 6, "mem", 7, lambda x, c: (fbytes(x[3] * 1024) if x[3] else "-", 0)),
            ("MEM%", 5, "mem", 6, mem_pct), ("READ", 6, "io", 2, size(4)), ("WRITE", 6, "io", 2, size(5)),
            ("N", 3, None, 1, lambda x, c: (str(int(x[6])) if x[6] else "-", a["dim"])),
            ("USER", -9, None, 5, lambda x, c: (x[-1][:9], a["dim"]))]


SORT_VALUE = {
    "units": {"cpu": lambda x: x[0], "peak": lambda x: x[1], "mem": lambda x: x[3], "io": lambda x: x[5] + x[6],
              "wait": lambda x: x[7] + x[8] + x[9]},
    "procs": {"cpu": lambda x: x[0], "peak": lambda x: x[1], "mem": lambda x: x[3], "io": lambda x: x[4] + x[5],
              "wait": lambda x: x[7]},
}


# ------------------------------------------------------------------ the UI

class BoxUI:
    def __init__(self, scr, history, recorder, args):
        self.theme = getattr(args, "theme", DEFAULT)
        self.c = Canvas(scr, args.ascii, color=getattr(args, "color", True), theme=self.theme)
        self.h, self.rec = history, recorder
        self.win = next((i for i, w in enumerate(WINDOWS) if w[0] == args.window), 0)
        self.end = self.cursor = None              # end None = live
        self.view, self.sort, self.drill = "units", "cpu", None
        self.selected, self.table_keys, self.row_at = None, [], {}
        self.show_table, self.show_help, self.loading = True, False, 0
        box = history.box
        self.host, self.ncpu, self.memtotal, self.btime = box["host"], box["ncpu"], box["mem"] or 1, box.get("btime")
        self.status, self.status_at = (False, None), 0.0
        self.geo, self.tabs, self.severity = None, [], []
        cell = getattr(args, "cell", None)         # set if the terminal can show images
        self.px = pixels.Screen(cell) if cell and self.c.a.color and not args.ascii else None
        self.charts = []

    # ------------------------------------------------------------ geometry
    def span(self):
        return WINDOWS[self.win][1]

    def bounds(self, now):
        t1 = math.ceil(now / 5.0) * 5.0 if self.end is None else self.end   # quantised: redraws hit caches
        return t1 - self.span(), t1

    def tfmt(self, t, span):
        fmt = ("%H:%M" if span <= 86400 else "%a %H:%M" if span <= 3 * 86400 else
               "%b %d %H:%M" if span <= 31 * 86400 else "%Y-%m-%d")
        return time.strftime(fmt, time.localtime(t))

    def label(self, sel):
        kind, ident, unit = sel
        if kind == "u":
            return self.h.label(ident)
        user, name = self.h.groups[ident]
        return "%s (%s)%s" % (name, user, " in " + self.h.label(unit) if unit is not None else "")

    # ------------------------------------------------------------ drawing
    def draw(self):
        c = self.c
        c.scr.erase()
        H, W = c.size()
        if H < 14 or W < 70:
            c.put(0, 0, "headroom: terminal too small (%dx%d, need 70x14)" % (W, H))
            c.scr.refresh()
            return
        now = time.time()
        t0, t1 = self.bounds(now)
        cw = W - LEFT - 1
        step = (t1 - t0) / cw
        col = int((self.cursor - t0) / step) if self.cursor is not None else None
        if col is not None and not 0 <= col < cw:
            self.cursor = col = None
        # full-resolution data only where the zoom needs it: charts finer than a minute,
        # tables finer than an hour, or wherever the cursor is
        at = (t0 + col * step - 60, t0 + (col + 1) * step + 60) if col is not None else None
        if self.h.want_detail((t0, t1) if step < 60 else None, (t0, t1) if step < 3600 else at):
            self.h.poll()

        panels = ([Panel("ROW", None, "row", self.ncpu)] if self.selected else []) + [
            p if p.field != "netpct" or self.h.stats("netpct", t0, t1) else Panel("NET", "net", "rate", self.ncpu)
            for p in default_panels(self.ncpu)]
        avail = H - 4                                     # header, event lane, axis, footer
        table = max(8, int(avail * 0.42)) if self.show_table else 0
        while len(panels) > 1 and (avail - table) // len(panels) < 3:
            panels.pop()
        height = max(2, (avail - table) // len(panels))
        table = avail - height * len(panels)
        self.geo = {"t0": t0, "step": step, "cw": cw, "y0": 1, "y1": 1 + height * len(panels)}

        ticks = self.ticks(t0, t1, cw)
        self.header(now, t0, t1, W)
        self.severity, self.charts = [0.0] * cw, []
        for i, p in enumerate(panels):
            self.panel(p, 1 + i * height, height, t0, t1, cw, ticks, col)
        y = self.geo["y1"]
        self.event_lane(y, t0, step, cw, col)
        self.axis(y + 1, ticks, cw, col, t0, step)
        if table > 0:
            if col is None:
                self.table(y + 2, table, t0, t1, W, at_cursor=False)
            else:
                a = t0 + col * step
                mid, half = a + step / 2, max(step, 120) / 2       # process data is per minute
                self.table(y + 2, table, mid - half, mid + half, W, at_cursor=True)
        self.footer(H - 1, W)
        if self.show_help:
            self.help(H, W)
        if self.px:
            self.px.show(c.scr, self.charts, hidden=self.show_help)
        else:
            c.scr.refresh()

    def header(self, now, t0, t1, W):
        c, a = self.c, self.c.a
        c.fill(0, a["header"])
        up = "  up %s" % fdur(now - self.btime) if self.btime else ""
        x = c.put(0, 0, " headroom  %s  %d cpu  %s%s  " % (self.host, self.ncpu, fbytes(self.memtotal), up), a["header"])
        self.tabs = []
        for i, (name, _) in enumerate(WINDOWS):
            x0 = x
            x = c.put(0, x, " %s " % name, a["tab"] if i == self.win else a["header"])
            self.tabs.append((x0, x, i))
        if self.end is None:
            rights = ["LIVE  " + time.strftime(fmt) for fmt in ("%a %H:%M:%S ", "%a %H:%M ", "%H:%M ")]
            rights.append(time.strftime("%H:%M "))
        else:
            span = max(t1 - t0, 2 * 86400)
            dates = "%s - %s " % (self.tfmt(t0, span), self.tfmt(t1, span))
            rights = ["%s (%s ago) " % (dates, fdur(now - t1)), dates,
                      "%s - %s " % (self.tfmt(t0, t1 - t0), self.tfmt(t1, t1 - t0)), "to %s " % self.tfmt(t1, t1 - t0)]
        if self.loading:
            rights.insert(0, "loading history: %d days to go  " % self.loading + rights[0])
        right = next((r for r in rights if x + len(r) <= W), "")       # the longest that fits
        c.put(0, max(x, W - len(right)), right, a["header"])

    def ticks(self, t0, t1, cw):
        """[(column, label, strong)] at round local times."""
        per_col, span = (t1 - t0) / cw, t1 - t0
        steps = [300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800, 1209600]
        step = next((s for s in steps if s / per_col >= 13), None)
        out = []
        if step is None:                                   # months
            lt = time.localtime(t0)
            y, m = lt.tm_year, lt.tm_mon
            while True:
                y, m = (y + 1, 1) if m == 12 else (y, m + 1)
                t = time.mktime((y, m, 1, 0, 0, 0, 0, 0, -1))
                if t >= t1:
                    return out
                out.append((int((t - t0) / per_col), time.strftime("%b", time.localtime(t)), True))
        offset = time.localtime(t0).tm_gmtoff
        base = (4 * 86400 - offset) if step >= 604800 else -offset    # weeks start on Monday
        t = base + math.ceil((t0 - base) / step) * step
        while t < t1:
            lt = time.localtime(t)
            midnight = (lt.tm_hour, lt.tm_min) == (0, 0)
            text = time.strftime("%b %d" if step >= 86400 and span > 7 * 86400 else
                                 "%a %d" if step >= 86400 else "%a" if midnight else "%H:%M", lt)
            out.append((int((t - t0) / per_col), text, midnight))
            t += step
        return out

    def panel(self, p, y, height, t0, t1, cw, ticks, col):
        c, a, g, h = self.c, self.c.a, self.c.g, self.h
        rows = height - 1
        if p.kind == "row":
            data = h.row_series(self.selected, t0, t1, cw)
            cells = [(d[0], d[1]) if d else None for d in data]
            known = [d for d in data if d]
            st = None
            if known:
                worst = max(range(cw), key=lambda i: data[i][1] if data[i] else -1)
                st = {"avg": sum(d[0] for d in known) / len(known), "peak": data[worst][1],
                      "peak_t": t0 + (worst + .5) * (t1 - t0) / cw, "over": None, "last": known[-1][0],
                      "mem": max(d[2] for d in known)}
        else:
            st = h.stats(p.field, t0, t1, p.threshold())
            cells = h.series(p.field, t0, t1, cw)
        loads = None                   # telling three graphs apart takes color and block characters
        if p.kind == "load" and a.color and "key" in g:
            loads = [(f, name, h.series(f, t0, t1, cw)) for f, name in LOADS]

        # title
        x = c.put(y, 0, " %-5s" % p.name, a["m"] | a["bold"] if p.kind == "row" else a["bold"])
        if p.kind == "row":
            x = c.put(y, x, self.label(self.selected)[:60] + "  ", a["m"] | a["bold"])
        if not st:
            c.put(y, x, " no data here" if p.kind != "row" else " not among the stored top rows here", a["dim"])
        elif loads:
            if col is not None:
                x = c.put(y, x, " at cursor", a["cursor"] | a["bold"])
            elif self.end is not None:
                x = c.put(y, x, " avg", a["dim"])
            x += 1
            for f, name, series in loads:
                fst = h.stats(f, t0, t1)
                v = (series[col][0] if series[col] else None) if col is not None else \
                    fst and fst["last" if self.end is None else "avg"]
                x = c.put(y, x, g["key"], a[f])
                x = c.put(y, x, name + " ", a["dim"])
                x = c.put(y, x, p.fmt(v), a["bold"]) + 2
            x = self.peak_title(p, y, x, st, t1 - t0)
        elif col is not None:
            x = c.put(y, x, " at cursor ", a["cursor"] | a["bold"])
            if cells[col]:
                for word, v in (("avg ", cells[col][0]), ("  max ", cells[col][1])):
                    x = c.put(y, x, word, a["dim"])
                    x = c.put(y, x, p.fmt(v), self.ink(p, v) | a["bold"])
            x = c.put(y, x, "   window avg %s peak %s" % (p.fmt(st["avg"]), p.fmt(st["peak"])), a["dim"])
        else:
            if self.end is None and p.kind != "row":
                x = c.put(y, x, " now ", a["dim"])
                x = c.put(y, x, p.fmt(st["last"]), self.ink(p, st["last"]) | a["bold"])
            x = c.put(y, x, "  avg ", a["dim"])
            x = c.put(y, x, p.fmt(st["avg"]), self.ink(p, st["avg"]))
            x = self.peak_title(p, y, x + 2, st, t1 - t0)
        if st:
            lo, hi = (t0 + col * (t1 - t0) / cw, t0 + (col + 1) * (t1 - t0) / cw) if col is not None else (t0, t1)
            facts = self.row_details(lo, hi, st) if p.kind == "row" else \
                panel_details(p.field, lambda f: h.stats(f, lo, hi), h.events_between(lo, hi))
            line = ""
            for fact in facts:                              # whole facts only: skip what doesn't fit
                longer = line + (g["sep"] if line else "") + fact
                if x + 3 + len(longer) <= c.size()[1]:
                    line = longer
            c.put(y, x + 3, line, a["dim"])

        # axis, gridlines, limit line
        tallest = [cl[1] for cl in cells if cl]
        for _, _, series in loads or ():                    # after a storm, 15m can outlast the 1m peak
            tallest += [cl[0] for cl in series if cl and cl[0] == cl[0]]
        scale = p.scale(max(tallest or [0]))
        top = y + 1
        limit_row = None
        if p.kind == "load" or (p.kind == "row" and scale > 100):
            limit_row = min(rows - 1, int((self.ncpu if p.kind == "load" else 100) / scale * rows * 8) // 8)
        labels = {0: ("100%" if p.kind == "pct" else "%.0f%%" % scale if p.kind == "row" else
                      "%.0f" % scale if p.kind == "load" else fbytes(scale))[:6], rows - 1: "0"}
        if limit_row is not None:
            labels[rows - 1 - limit_row] = "%dc" % self.ncpu if p.kind == "load" else "1core"
        elif p.kind == "pct" and rows >= 4:
            labels[(rows - 1) // 2] = "50%"
        alarm = not a.quiet or p.threshold() is not None and max(tallest or [0]) >= p.threshold()
        for r in range(rows):
            c.put(top + r, LEFT - 1, g["axis"], a["grey"])
            if r in labels:
                c.put(top + r, 0, "%6s" % labels[r], a["r"] if labels[r].endswith("c") and alarm else a["dim"])
            if self.px:
                continue                                    # the image covers the rest of these cells
            if rows - 1 - r == limit_row:
                c.put(top + r, LEFT, g["limit"] * cw, (a["r"] if p.kind == "load" and alarm else a["grey"]) | a["dim"])
            else:
                for tc, _, _ in ticks:
                    if 0 <= tc < cw:
                        c.put(top + r, LEFT + tc, g["grid"], a["grey"])

        if self.px:
            self.pixel_chart(p, top, rows, t0, t1, cw, ticks, col, scale, loads, alarm)

        # bars
        limit = p.limit()
        for i, cell in enumerate(cells):
            if cell is None and self.px:
                continue
            if cell is None:
                c.put(top + rows - 1, LEFT + i, g["gap"], a["grey"])
                continue
            if limit:
                self.severity[i] = max(self.severity[i], cell[1] / limit)
            if self.px:
                continue
            if loads:
                values = {f: series[i][0] for f, _, series in loads if series[i] and series[i][0] == series[i][0]}
                if values:
                    c.layers(top, LEFT + i, rows, values, scale, self.ncpu, cursor=(i == col))
                    if cell[1] >= self.ncpu > max(values.values()):        # a spike the average hides
                        c.put(top + rows - 1 - limit_row, LEFT + i, g["key"][0], a["over"])
                continue
            hot = p.threshold() is not None and cell[1] >= p.threshold()
            c.bar(top, LEFT + i, rows, cell[0], cell[1], scale, self.hue(p, cell[0]), hot, cursor=(i == col))

    def ink(self, p, v):
        """How to print a value: in a quiet theme only trouble gets a color."""
        k = p.color(v)
        return 0 if self.c.a.quiet and k not in "yr" else self.c.a[k]

    def hue(self, p, v):
        """Color name for p's chart at value v: the chart's own while all is fine."""
        k = p.color(v)
        return p.field if k in "gc" and p.field in self.c.a.charts else k

    def switch_theme(self):
        names = list(THEMES)
        self.theme = names[(names.index(self.theme) + 1) % len(names)]
        self.c.a = Theme(self.c.a.color, self.theme)
        self.c.scr.clearok(True)
        self.c.flash("theme: " + self.theme)

    def pixel_chart(self, p, y, rows, t0, t1, cw, ticks, col, scale, loads, alarm):
        """Queue this panel's chart as an image; same geometry as the blocks, so the mouse just works."""
        n = cw * 2                                          # points: finer than blocks, still smooth
        fit = lambda v: v / scale if v == v else None
        if p.kind == "row":
            data = [self.h.row_series(self.selected, t0, t1, n)]
        else:
            data = [self.h.series(f, t0, t1, n) for f in ([f for f, _, _ in loads] if loads else [p.field])]
        series = [([fit(d[0]) if d else None for d in s], None if i else [fit(d[1]) if d else None for d in s])
                  for i, s in enumerate(data)]
        limit = self.ncpu / scale if p.kind == "load" else 100 / scale if p.kind == "row" and scale > 100 else None
        t = THEMES[self.theme]
        levels = {k: rgb(v) for k, v in list(t["charts"].items()) + [(k, t[k]) for k in "gyrcm"]}
        load, over, red = [rgb(i) for i in t["load"]], rgb(t["over"]), rgb(t["r"])

        def color(i, frac):
            if loads:
                return over if frac > limit else load[i]
            return levels[self.hue(p, frac * scale)]
        w, h = self.px.size(cw, rows)
        per = w // cw
        at = [i * per + per // 2 - 1 for i, _, _ in ticks if 0 <= i < cw]
        key = (self.theme, p.name, alarm, w, h, scale, tuple(at), repr(series))
        self.charts.append((y, LEFT, cw, rows, key, lambda: pixels.chart(
            w, h, series, color, at, limit, mid=p.kind == "pct", line=max(1.5, per / 5.5),
            danger=(red, over), mark=rgb(t["cursor"]), limit_color=red if alarm else pixels.GREY, glow=t["glow"]), col))

    def peak_title(self, p, y, x, st, span):
        c, a = self.c, self.c.a
        x = c.put(y, x, "peak ", a["dim"])
        x = c.put(y, x, p.fmt(st["peak"]), self.ink(p, st["peak"]) | a["bold"])
        x = c.put(y, x, " at " + self.tfmt(st["peak_t"], span), a["dim"])
        if st["over"] is not None:
            x = c.put(y, x, "  >=%s for " % (p.fmt(p.threshold()) if p.kind == "pct" else "%d cores" % self.ncpu), a["dim"])
            x = c.put(y, x, fdur(st["over"]), a["r"] | a["bold"] if st["over"] else a["dim"])
        return x

    def row_details(self, t0, t1, st):
        out = ["memory peak %s" % fbytes(st["mem"])] if st.get("mem") else []
        kind, ident, _ = self.selected
        if kind == "u":
            acc, cov = self.h.top_units(t0, t1, only=ident)
            x = next(iter(acc.values()), None)
            if x and cov:
                if x[4]:
                    out.append("limit %s (peak %.0f%%)" % (fbytes(x[4]), 100.0 * x[3] / x[4]))
                for i, what in ((7, "waiting for cpu"), (8, "memory stall"), (9, "io stall")):
                    if x[i] / cov >= 0.001:
                        out.append("%s %.1f%%" % (what, 100 * x[i] / cov))
                if x[10] >= 0.5:
                    out.append("throttled %s" % fdur(x[10]))
                if x[11]:
                    out.append("OOM kills %d" % x[11])
        return out

    def event_lane(self, y, t0, step, cw, col):
        c, a = self.c, self.c.a
        c.put(y, 0, "%6s" % "events", a["dim"])
        best = {}
        for t, kind, _, _ in self.h.events_between(t0, t0 + cw * step):
            i = int((t - t0) / step)
            if EVENT_RANK.get(kind, 0) > EVENT_RANK.get(best.get(i), -1):
                best[i] = kind
        color = {"oom": a["r"] | a["bold"], "boot": a["y"] | a["bold"], "rec": a["c"], "start": a["g"], "stop": a["grey"]}
        for i, kind in best.items():
            c.put(y, LEFT + i, c.g["events"].get(kind, "?"), color.get(kind, 0))
        if col is not None and col not in best:
            c.put(y, LEFT + col, c.g["axis"], a["cursor"] | a["bold"])

    def axis(self, y, ticks, cw, col, t0, step):
        c, a = self.c, self.c.a
        mark = None
        if col is not None:
            text = c.g["cursor"] + " " + time.strftime("%a %H:%M:%S" if step < 60 else "%a %b %d %H:%M",
                                                       time.localtime(t0 + (col + .5) * step))
            start = max(0, min(col, cw - len(text)))
            mark = (start, start + len(text), text)
        last = -1
        for i, text, strong in ticks:
            if i <= last or i >= cw or (mark and i + len(text) + 1 >= mark[0] and i <= mark[1]):
                continue
            if i + 1 + len(text) > cw + 1:                  # no room: just the mark
                text = ""
            last = c.put(y, LEFT + i, c.g["tick"] + text, a["bold"] if strong else a["dim"])
        if mark:
            c.put(y, LEFT + mark[0], mark[2], a["cursor"] | a["bold"])

    def table(self, y, height, t0, t1, W, at_cursor):
        c, a, h = self.c, self.c.a, self.h
        bottom = y + height
        # title line
        x = c.put(y, 0, " AT CURSOR " if at_cursor else " WINDOW ", (a["cursor"] if at_cursor else 0) | a["bold"])
        fmt_span = t1 - t0 if at_cursor else self.span()
        x = c.put(y, x, "%s - %s " % (self.tfmt(t0, max(fmt_span, 2 * 86400)), self.tfmt(t1, max(fmt_span, 2 * 86400))),
                  a["cursor"] if at_cursor else a["dim"])
        for v, name in (("units", "services & containers"), ("procs", "processes")):
            x = c.put(y, x + 1, " %s " % name, a["tab"] if self.view == v else a["dim"])
        if self.drill is not None and self.view == "procs":
            x = c.put(y, x + 1, " in %s " % h.label(self.drill), a["m"] | a["bold"])
            x = c.put(y, x, "(bksp: all)", a["dim"])
        c.put(y, x + 2, "sort: " + self.sort, a["dim"])
        y += 1
        if at_cursor:
            evs = sorted(h.events_between(t0, t1), key=lambda e: -EVENT_RANK.get(e[1], 0))
            if evs:
                more = " (+%d more)" % (len(evs) - 4) if len(evs) > 4 else ""
                c.put(y, 1, ("events: " + "; ".join(e[2] for e in evs[:4]) + more)[:W - 2],
                      a["r"] if evs[0][1] == "oom" else a["c"])
                y += 1

        rows, covered = self.rows(t0, t1)
        cols = table_columns(self, self.view)
        while sum(abs(w) + 1 for _, w, _, _, _ in cols) > W - 24 and len(cols) > 3:
            cols.remove(min(cols, key=lambda col: col[3]))
        c.fill(y, a["header"])
        x = 0
        for title, w, key, _, _ in cols:
            c.put(y, x, title.ljust(-w) if w < 0 else title.rjust(w), a["tab"] if key == self.sort else a["header"])
            x += abs(w) + 1
        name_x = x
        c.put(y, x, "UNIT" if self.view == "units" else "COMMAND", a["header"])
        y += 1
        self.table_keys, self.row_at = [r[0] for r in rows], {}
        if not rows:
            c.put(y, 2, "collecting: process and unit data lands once a minute" if self.end is None and not covered
                  else "nothing recorded here", a["dim"])
            return
        shown = max(0, bottom - y)
        first = 0
        if self.selected in self.table_keys:
            first = max(0, self.table_keys.index(self.selected) - shown + 1)
        cov = covered or 1.0
        for key, vec, name, note in rows[first:first + shown]:
            sel = a["selected"] if key == self.selected else 0      # colour pairs don't mix: the
                                                                     # selected row uses only its own
            if sel:
                c.fill(y, sel)
            x = 0
            for _, w, _, _, cell in cols:
                text, attr = cell(vec, cov)
                c.put(y, x, text.ljust(-w) if w < 0 else text.rjust(w), (sel | attr & curses.A_BOLD) if sel else attr)
                x += abs(w) + 1
            x = c.put(y, name_x, name, sel | (a["bold"] if self.view == "units" else 0))
            if note:
                c.put(y, x + 2, note, sel or a["dim"])
            self.row_at[y] = key
            y += 1

    def rows(self, t0, t1):
        """[(selection key, vector, name, note)] sorted, and seconds of data covered."""
        h = self.h
        if self.view == "units":
            acc, covered = h.top_units(t0, t1)
            rows = [(("u", units, None), x, h.label(units), "") for units, x in acc.items()]
        else:
            acc, covered = h.top_processes(t0, t1, self.drill)
            rows = []
            for g, x in acc.items():
                user, name = h.groups[g]
                note = ""
                where = frozenset(u for u in x[8] if h.units[u])
                if self.drill is None and where:
                    note = "in " + h.label(where)
                rows.append((("p", g, self.drill), x + [user], name, note))
        value = SORT_VALUE[self.view][self.sort]
        rows.sort(key=lambda r: value(r[1]), reverse=True)
        return rows, covered

    def footer(self, y, W):
        c, a = self.c, self.c.a
        now = time.time()
        if now - self.status_at > 10:
            self.status, self.status_at = recorder_status(self.h.dir), now
        if c.note and now < c.note_until:
            c.put(y, 0, " " + c.note, a["y"] | a["bold"])
            return
        x = 0
        for key, what in (("?", "help"), ("click", "cursor"), ("wheel", "zoom"), ("n", "spike"), ("e", "event"),
                          ("up/dn", "select"), ("g", "units/procs"), ("q", "quit")):
            x = c.put(y, c.put(y, x, " " + key, a["bold"]), " " + what + " ")
        if self.rec:
            text, attr = c.g["dot"] + " recording " + self.h.dir, a["g"]
        elif self.status[0]:
            text, attr = "recorder pid %s" % (self.status[1] or "?"), a["dim"]
        else:
            ts = self.h.cols["ts"]
            last = ts[-1] if len(ts) else 0
            if now - last < 120:
                text, attr = "data: %s" % self.h.dir, a["dim"]
            else:
                text, attr = "NO RECORDER: data ends %s" % (time.strftime("%a %H:%M", time.localtime(last)) if last else "-"), a["r"] | a["bold"]
        if W - len(text) > x + 3:
            c.put(y, W - len(text) - 2, text, attr)

    def help(self, H, W):
        lines = HELP.format(v=__version__).splitlines()
        w, h = min(W - 4, max(map(len, lines)) + 4), min(H - 2, len(lines) + 2)
        y0, x0 = max(1, (H - h) // 2), max(1, (W - w) // 2)
        for i in range(h):
            self.c.put(y0 + i, x0, " " * w, self.c.a["selected"])
        for i, line in enumerate(lines[:h - 2]):
            self.c.put(y0 + 1 + i, x0 + 2, line[:w - 4], self.c.a["selected"] | (self.c.a["bold"] if i == 0 else 0))

    # ------------------------------------------------------------ input
    def key(self, k):
        """Handle one key; False to quit."""
        now, span = time.time(), self.span()
        if self.show_help and k != curses.KEY_MOUSE:
            self.show_help = False
            return True
        ch = chr(k) if 0 < k < 256 else "\0"          # "\0" matches none of the key strings
        if ch in "qQ":
            return False
        if "1" <= ch <= "9":
            self.zoom(int(ch) - 1, now)
        elif ch in "+=":
            self.zoom(self.win - 1, now)
        elif ch in "-_":
            self.zoom(self.win + 1, now)
        elif k == curses.KEY_MOUSE:
            self.mouse(now)
        elif k in (curses.KEY_LEFT, curses.KEY_RIGHT) or ch in "hl":
            self.move_cursor(-1 if k == curses.KEY_LEFT or ch == "h" else 1, now)
        elif k in (curses.KEY_SLEFT, curses.KEY_SRIGHT) or ch in "HL":
            self.move_cursor(-10 if k == curses.KEY_SLEFT or ch == "H" else 10, now)
        elif k in (curses.KEY_PPAGE, curses.KEY_NPAGE) or ch in "[]":
            self.pan((-1 if k == curses.KEY_PPAGE or ch == "[" else 1) * span / (4.0 if ch in "[]" else 1.0), now)
        elif ch == "z" and self.cursor is not None:
            self.zoom(self.win - 1, now, anchor=self.cursor, frac=0.5)
        elif k in (10, 13, curses.KEY_ENTER):
            if self.selected and self.selected[0] == "u":
                self.drill, self.view, self.selected = self.selected[1], "procs", None
            elif self.cursor is not None:
                self.zoom(self.win - 1, now, anchor=self.cursor, frac=0.5)
        elif k in (curses.KEY_BACKSPACE, 127, 8):
            self.drill, self.selected = None, None
        elif k == 27:
            if self.cursor is not None:
                self.cursor = None
            elif self.selected is not None:
                self.selected = None
            else:
                self.drill = None
        elif k in (curses.KEY_UP, curses.KEY_DOWN) or ch in "kj":
            self.move_selection(-1 if k == curses.KEY_UP or ch == "k" else 1)
        elif k == curses.KEY_END or ch == "0":
            self.end = self.cursor = None
        elif ch in "nN":
            self.jump_spike(1 if ch == "n" else -1)
        elif ch in "eE":
            self.jump_event(1 if ch == "e" else -1, now)
        elif ch == "g":
            self.view, self.selected = ("procs" if self.view == "units" else "units"), None
        elif ch in SORTS:
            self.sort = SORTS[ch]
        elif ch == "t":
            self.show_table = not self.show_table
        elif ch == "T":
            self.switch_theme()
        elif ch == "?":
            self.show_help = True
        return True

    def move_selection(self, d):
        keys = self.table_keys
        if keys:
            i = keys.index(self.selected) + d if self.selected in keys else (0 if d > 0 else len(keys) - 1)
            self.selected = keys[max(0, min(len(keys) - 1, i))]

    def zoom(self, i, now, anchor=None, frac=None):
        """Switch to window i, keeping `anchor` (default: cursor, else centre) where it is on screen."""
        i = max(0, min(len(WINDOWS) - 1, i))
        old, end = self.span(), self.end if self.end is not None else now
        anchor = anchor if anchor is not None else self.cursor
        if anchor is None and self.end is None:
            self.win = i
            return
        if anchor is None:
            anchor = end - old / 2.0
        if frac is None:
            frac = (anchor - (end - old)) / old
        self.win = i
        self.end = anchor + (1 - frac) * self.span()
        if self.end >= now:
            self.end = None

    def pan(self, d, now):
        end = (self.end or now) + d
        oldest = self.h.oldest()
        if oldest is not None:
            end = max(end, oldest + self.span() * 0.25)
        self.end = None if end >= now else end

    def move_cursor(self, ncols, now):
        g = self.geo
        if not g:
            return
        if self.cursor is None:
            self.cursor = g["t0"] + (g["cw"] - 0.5) * g["step"]
            return
        self.cursor = min(now - g["step"] / 2, self.cursor + ncols * g["step"])
        end = self.end if self.end is not None else now
        if self.cursor < end - self.span():
            self.pan(-self.span() / 4.0, now)
        elif self.cursor >= end:
            self.pan(self.span() / 4.0, now)

    def jump_spike(self, direction):
        """Cursor to the next/previous column whose peak is >= 85% of a limit (worst first)."""
        g, sev = self.geo, self.severity
        if not g or not sev:
            return
        peaks, i = [], 0
        while i < len(sev):
            if sev[i] >= SPIKE:
                j = i
                while j < len(sev) and sev[j] >= SPIKE:
                    j += 1
                peaks.append(max(range(i, j), key=sev.__getitem__))
                i = j
            i += 1
        if not peaks:
            self.c.flash("no spikes >= 85% of a limit in this window (widen it with -)")
            return
        if self.cursor is None:
            target = max(peaks, key=sev.__getitem__)
        else:
            here = int((self.cursor - g["t0"]) / g["step"])
            ahead = [p for p in peaks if (p > here if direction > 0 else p < here)]
            if not ahead:
                self.c.flash("no more spikes that way")
                return
            target = ahead[0] if direction > 0 else ahead[-1]
        self.cursor = g["t0"] + (target + 0.5) * g["step"]
        self.c.flash("spike: %.0f%% of a limit at %s" % (100 * sev[target], time.strftime("%a %H:%M", time.localtime(self.cursor))))

    def jump_event(self, direction, now):
        notable = [e for e in self.h.events if EVENT_RANK.get(e[1], 0) >= 2 or (e[3] or "").endswith(".service")]
        ref = self.cursor if self.cursor is not None else (self.end or now)
        cands = [e for e in notable if (e[0] > ref + 1 if direction > 0 else e[0] < ref - 1)]
        if not cands:
            self.c.flash("no more events that way")
            return
        e = cands[0] if direction > 0 else cands[-1]
        end = self.end if self.end is not None else now
        if not end - self.span() <= e[0] < end:
            self.end = None if e[0] + self.span() / 2 >= now else e[0] + self.span() / 2
        self.cursor = e[0]
        self.c.flash("%s  %s" % (time.strftime("%a %b %d %H:%M:%S", time.localtime(e[0])), e[2]), 6)

    def mouse(self, now):
        try:
            _, mx, my, _, bs = curses.getmouse()
        except curses.error:
            return
        self.last_mouse = (mx, my, hex(bs))
        g = self.geo
        wheel_up, wheel_down = getattr(curses, "BUTTON4_PRESSED", 0x80000), getattr(curses, "BUTTON5_PRESSED", 0x200000)
        click = curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED | curses.BUTTON1_RELEASED
        double = curses.BUTTON1_DOUBLE_CLICKED
        if my == 0:
            for x0, x1, i in self.tabs:
                if x0 <= mx < x1 and bs & click:
                    self.zoom(i, now)
            return
        in_chart = bool(g) and g["y0"] <= my <= g["y1"] + 1 and LEFT <= mx < LEFT + g["cw"]
        t = g["t0"] + (mx - LEFT + 0.5) * g["step"] if in_chart else None
        if bs & wheel_up:
            self.zoom(self.win - 1, now, anchor=t)
        elif bs & wheel_down:
            self.zoom(self.win + 1, now, anchor=t)
        elif in_chart and bs & double:
            self.cursor = t
            self.zoom(self.win - 1, now, anchor=t)
        elif in_chart and bs & click:
            self.cursor = t
        elif my in self.row_at and bs & (click | double):
            key = self.row_at[my]
            if bs & double and key[0] == "u":
                self.drill, self.view, self.selected = key[1], "procs", None
            else:
                self.selected = key


def run(scr, args, history, recorder):
    with crashlog.recording() as log:
        loop(scr, args, history, recorder, log)


def loop(scr, args, history, recorder, log):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    scr.keypad(True)
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    curses.mouseinterval(200)
    ui = BoxUI(scr, history, recorder, args)
    interval, next_sample, next_draw = args.interval, time.time(), 0.0
    while True:
        now = time.time()
        if recorder and now >= next_sample:
            recorder.step()
            next_sample, next_draw = (math.floor(now / interval) + 1) * interval, 0.0
        if now >= next_draw or ui.loading:
            ui.loading = history.poll(budget=0.25)
            ui.draw()
            next_draw = now + (max(1.0, next_sample - now + 0.05) if recorder else interval)
        wake = min(next_draw, next_sample) if recorder else next_draw
        scr.timeout(30 if ui.loading else max(20, int((wake - time.time()) * 1000)))
        k = scr.getch()
        if k == -1:
            continue
        for _ in range(50):                            # a held key or the wheel: catch up, then draw once
            ui.last_mouse = None
            stay = k == curses.KEY_RESIZE or ui.key(k)
            log.saw("%s%s" % (curses.keyname(k).decode("ascii", "replace"), ui.last_mouse or ""))
            log.about = "%s window %s images %s screen %s" % (
                args.theme, WINDOWS[ui.win][0], bool(ui.px), scr.getmaxyx())
            if stay is False:
                return
            scr.timeout(0)
            k = scr.getch()
            if k == -1:
                break
        ui.draw()
