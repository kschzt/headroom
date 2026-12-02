"""Fleet view: every box at a glance, over ssh. Enter opens the full view on one.

Each host runs `headroom --summary` (a small JSON digest), so all this needs
locally is ssh and Python; it works from a laptop.

Hosts are ssh targets, or names from a fleet file
(~/.config/headroom/fleet), one "name  ssh-target" per line:

    web-01   deploy@web-01.example.com
    db-01    db-01                      # an ssh config alias works too
"""

import curses
import json
import os
import subprocess
import threading
import time

from .tui import LEFT, WINDOWS, Canvas, level
from .util import fbytes, fdur

CHARTS = (("cpu", "CPU"), ("l1", "LOAD"), ("mem", "MEM"), ("disk", "DISK"))


def fleet_file():
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "headroom", "fleet")


def resolve(names):
    """[(name, ssh target)] for the given names, or for the whole fleet file if none."""
    known = []
    try:
        with open(fleet_file()) as f:
            for line in f:
                words = line.split("#", 1)[0].split()
                if words:
                    known.append((words[0], words[-1]))
    except OSError:
        pass
    if not names:
        return known
    return [(n, dict(known).get(n, n)) for n in names]


class Host:
    def __init__(self, name, target):
        self.name, self.target = name, target
        self.data, self.error, self.busy, self.at = None, None, False, 0.0


class FleetUI:
    def __init__(self, scr, targets, args):
        self.c = Canvas(scr, args.ascii, color=getattr(args, "color", True))
        self.hosts = [Host(name, target) for name, target in targets]
        self.win = next((i for i, w in enumerate(WINDOWS) if w[0] == args.window), 4)
        self.sel, self.lock, self.tabs, self.row_at = 0, threading.Lock(), [], {}

    # ------------------------------------------------------------ fetching
    def fetch(self, host, force=False):
        with self.lock:
            if host.busy or (not force and time.time() - host.at < 30):
                return
            host.busy = True
        name, span = WINDOWS[self.win]
        cols = max(20, self.c.size()[1] - LEFT - 1)
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host.target,
               "headroom --summary --window %s --cols %d" % (name, cols)]

        def work():
            data, error = None, None
            try:
                p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
                if p.returncode:
                    lines = p.stderr.decode("utf-8", "replace").strip().splitlines()
                    error = lines[-1] if lines else "ssh exited %d" % p.returncode
                else:
                    data = json.loads(p.stdout.decode("utf-8", "replace"))
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                error = str(e)
            with self.lock:
                if data is None or data.get("span") == WINDOWS[self.win][1]:   # ignore stale windows
                    host.data, host.error = data or host.data, error
                host.busy, host.at = False, time.time()

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ drawing
    def layout(self, H):
        """(rows per chart strip, rows per host, first host shown, hosts shown) for this height."""
        avail, n = H - 2, max(1, len(self.hosts))
        strip = max(1, min(6, (avail // n - 3) // len(CHARTS)))    # header + busiest + spacer
        block = 3 + strip * len(CHARTS)
        shown = max(1, avail // block)
        first = min(max(0, self.sel - shown + 1), max(0, n - shown))
        return strip, block, first, shown

    def draw(self):
        c, a = self.c, self.c.a
        c.scr.erase()
        H, W = c.size()
        c.fill(0, a["header"])
        x = c.put(0, 0, " headroom fleet  %d hosts  " % len(self.hosts), a["header"])
        self.tabs = []
        for i, (name, _) in enumerate(WINDOWS):
            x0 = x
            x = c.put(0, x, " %s " % name, a["tab"] if i == self.win else a["header"])
            self.tabs.append((x0, x, i))
        c.put(0, W - 10, time.strftime("%H:%M:%S "), a["header"])
        strip, block, first, shown = self.layout(H)
        self.row_at = {}
        with self.lock:
            hosts = [(h.name, h.data, h.error, h.busy) for h in self.hosts]
        for slot, i in enumerate(range(first, min(len(hosts), first + shown))):
            y = 1 + slot * block
            for r in range(block):
                self.row_at[y + r] = i
            self.host_block(y, W, strip, *hosts[i], selected=(i == self.sel))
        more = "   (%d-%d of %d)" % (first + 1, first + shown, len(hosts)) if shown < len(hosts) else ""
        c.put(H - 1, 0, " up/down select   enter open   1-9 wheel window   r refresh   q quit" + more, a["dim"])
        c.scr.refresh()

    def host_block(self, y, W, strip, name, d, error, busy, selected):
        c, a = self.c, self.c.a
        x = c.put(y, 0, (" " + c.g["cursor"] + " " if selected else "   "))
        x = c.put(y, x, " %s " % name, a["tab"] if selected else a["bold"])
        if d:
            real = " (%s)" % d["host"] if d["host"] != name else ""
            x = c.put(y, x, "%s  %d cpu  %s  up %s" % (real, d["ncpu"], fbytes(d["mem"]), fdur(d.get("uptime", 0))),
                      a["dim"])
            for f, label in CHARTS:
                st = d["stats"].get(f)
                if st:
                    x = c.put(y, x, "   %s peak " % label.lower(), a["dim"])
                    x = c.put(y, x, "%.1f" % st["peak"] if f == "l1" else "%.0f%%" % st["peak"],
                              a[self.color(f, st["peak"], d["ncpu"])] | a["bold"])
            if d.get("ooms"):
                x = c.put(y, x, "   OOM kills %d" % d["ooms"], a["r"] | a["bold"])
        if busy:
            c.put(y, W - 12, " fetching..", a["dim"])
        if error:
            c.put(y + (0 if d else 1), x + 3 if d else 4, "error: " + error, a["r"])
        if not d:
            return
        for k, (f, label) in enumerate(CHARTS):
            self.strip(y + 1 + k * strip, strip, label, d["series"].get(f) or [], f, d["ncpu"], W - LEFT - 1)
        top = ", ".join("%s %.0f%%" % (u[0], u[1]) for u in d.get("units") or [])
        c.put(y + 1 + len(CHARTS) * strip, 4, ("busiest: " + top)[:W - 6], a["dim"])

    @staticmethod
    def color(field, v, ncpu):
        if field == "l1":
            return level(v / ncpu, 0.7, 1.0)
        return level(v, 75, 90) if field == "mem" else level(v, 60, 85)

    def strip(self, y, rows, label, cells, field, ncpu, width):
        """A small chart: average bars with peak whiskers, like the box view's panels."""
        c, a, g = self.c, self.c.a, self.c.g
        peak = max([p[1] for p in cells if p] or [0])
        scale = max(ncpu, peak) * 1.08 if field == "l1" else 100.0
        limit = ncpu if field == "l1" else {"mem": 90}.get(field, 85)
        c.put(y, 0, "%6s" % label, a["dim"])
        for r in range(rows):
            c.put(y + r, LEFT - 1, g["axis"], a["grey"])
        if field == "l1" and rows > 1:
            line = min(rows - 1, int(ncpu / scale * rows * 8) // 8)
            c.put(y + rows - 1 - line, LEFT, g["limit"] * width, a["r"] | a["dim"])
        for i in range(width):
            cell = cells[i * len(cells) // width] if cells else None
            if cell is None:
                c.put(y + rows - 1, LEFT + i, g["gap"], a["grey"])
            else:
                c.bar(y, LEFT + i, rows, cell[0], cell[1], scale, self.color(field, cell[0], ncpu), cell[1] >= limit)

    # ------------------------------------------------------------ input
    def key(self, k):
        ch = chr(k) if 0 < k < 256 else "\0"
        if ch in "qQ":
            return False
        if k == curses.KEY_UP or ch == "k":
            self.sel = max(0, self.sel - 1)
        elif k == curses.KEY_DOWN or ch == "j":
            self.sel = min(len(self.hosts) - 1, self.sel + 1)
        elif "1" <= ch <= "9":
            self.set_window(int(ch) - 1)
        elif ch in "+=-_":
            self.set_window(self.win + (-1 if ch in "+=" else 1))
        elif ch == "r":
            for h in self.hosts:
                self.fetch(h, force=True)
        elif k in (10, 13, curses.KEY_ENTER):
            self.open(self.hosts[self.sel].target)
        elif k == curses.KEY_MOUSE:
            self.mouse()
        return True

    def mouse(self):
        try:
            _, mx, my, _, bs = curses.getmouse()
        except curses.error:
            return
        if bs & getattr(curses, "BUTTON4_PRESSED", 0x80000):
            self.set_window(self.win - 1)
        elif bs & getattr(curses, "BUTTON5_PRESSED", 0x200000):
            self.set_window(self.win + 1)
        elif my == 0:
            for x0, x1, i in self.tabs:
                if x0 <= mx < x1:
                    self.set_window(i)
        elif my in self.row_at:
            i = self.row_at[my]
            if i == self.sel and bs & curses.BUTTON1_DOUBLE_CLICKED:
                self.open(self.hosts[i].target)
            self.sel = i

    def set_window(self, i):
        i = max(0, min(len(WINDOWS) - 1, i))
        if i != self.win:
            self.win = i
            with self.lock:
                for h in self.hosts:
                    h.data = None
            for h in self.hosts:
                self.fetch(h, force=True)

    def open(self, target):
        curses.def_prog_mode()
        curses.endwin()
        subprocess.call(["ssh", "-t", target, "headroom --window %s" % WINDOWS[self.win][0]])
        curses.reset_prog_mode()
        self.c.scr.refresh()


def run(scr, args):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    scr.keypad(True)
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    ui = FleetUI(scr, args.hosts, args)
    while True:
        for h in ui.hosts:
            ui.fetch(h)
        ui.draw()
        scr.timeout(500)
        k = scr.getch()
        if k not in (-1, curses.KEY_RESIZE) and ui.key(k) is False:
            return
