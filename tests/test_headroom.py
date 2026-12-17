import math
import os
import struct
import tempfile
import time
import unittest
import zlib
from types import SimpleNamespace
from unittest import mock

from headroom import crashlog, fleet, history, pixels, sampler, store, themes, tui
from headroom.util import process_name, unit_id, unit_label
from fakesys import Clock, FakeBox


class Naming(unittest.TestCase):
    def test_process_names(self):
        cases = [
            (("git", "/usr/lib/git-core/git\0pack-objects\0--stdout\0", False), "git pack-objects"),
            (("python3", "python3\0-u\0/opt/app/worker.py\0", False), "python3 worker.py"),
            (("bash", "bash\0-c\0make -j8\0", False), "bash -c"),
            (("postgres", "postgres: 16/main: checkpointer\0", False), "postgres: N/main"),
            (("3", "/proc/self/fd/3\0supervise\0--x\0", False), "supervise"),
            (("sleep", "sleep\x0010\0", False), "sleep"),
            (("kworker/12:1H-kblockd", "", True), "[kworker]"),
        ]
        for args, want in cases:
            self.assertEqual(process_name(*args), want, args)

    def test_units(self):
        rel = ("user.slice/user-0.slice/user@0.service/user.slice/"
               "libpod-0123456789abcdef0123456789abcdef0123456789abcdef0123456789ab.scope/container")
        self.assertEqual(unit_id(rel), "user@0/user.slice/libpod-0123456789ab")
        self.assertEqual(unit_label(unit_id(rel), "worker"), "root: ctr 01234567 worker")
        self.assertEqual(unit_id("system.slice/ssh.service"), "ssh.service")
        self.assertEqual(unit_id("system.slice/systemd\\x2dudevd.service/udev"), "systemd-udevd.service/udev")
        self.assertEqual(unit_label("user-0/session-7.scope"), "root: ssh session-7")
        self.assertEqual(unit_id(""), "(kernel)")
        self.assertEqual(unit_label(unit_id("user.slice/user-0.slice") + "/(ended)"), "root: user slice (ended)")
        self.assertEqual(unit_label("user@0/init.scope"), "root: user manager")


class SamplerAccounting(unittest.TestCase):
    def setUp(self):
        self.box = FakeBox(ncpu=4)
        self.box.install()
        self.clock = Clock()
        patcher = mock.patch.object(sampler, "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.box.cleanup)

    def step(self, s, secs=5.0):
        self.clock.tick(secs)
        self.box.write()
        return s.step()

    def test_cpu_is_exact_and_units_add_up(self):
        b = self.box
        b.spawn(100, "/usr/bin/app serve", cgroup="system.slice/app.service")
        b.cgroups.update({"system.slice": 0, "system.slice/app.service": 0, "system.slice/db.service": 0})
        s = sampler.Sampler()
        self.step(s)
        # 5 s at 2 busy cores; app.service 6 s, db.service 3 s, plus a cgroup that
        # came and went (1 s, visible only through its parent), kernel the rest
        b.advance(5, busy_cores=2)
        b.charge("system.slice/app.service", 6_000_000)
        b.charge("system.slice/db.service", 3_000_000)
        b.charge("system.slice", 1_000_000)
        b.run(100, 600)
        row, _, _ = self.step(s)
        fields = dict(zip(store.RAW_FIELDS, row))
        self.assertAlmostEqual(fields["cpu"], 50.0, places=1)          # 2 of 4 cores, from schedstat
        self.assertAlmostEqual(fields["runq"], 0.5, places=2)
        minute = s.minute
        units = {u: v[0] for u, v in minute.units.items()}
        self.assertAlmostEqual(units["app.service"], 6.0)
        self.assertAlmostEqual(units["db.service"], 3.0)
        self.assertAlmostEqual(units["system.slice/(ended)"], 1.0)
        self.assertAlmostEqual(sum(units.values()), 10.0, places=3)    # == 2 cores x 5 s
        record = s.record(s.minute.take())                             # what gets stored still adds up
        self.assertAlmostEqual(sum(r[2] for r in record["u"]), 10.0, places=1)

    def test_short_lived_children_are_not_lost_or_double_counted(self):
        b = self.box
        b.spawn(10, "/usr/bin/agent run")
        b.spawn(11, "/usr/bin/reaper -- job", ppid=10)
        b.spawn(12, "/usr/bin/job --run", ppid=11)
        s = sampler.Sampler()
        self.step(s)
        b.run(12, 300)
        b.advance(5, 1)
        self.step(s)                                   # 3 s seen directly on the job
        b.run(12, 100)                                 # 1 s more, then the job and the reaper both exit
        b.reap(12)
        b.reap(11)
        b.spawn(13, "/usr/bin/cc", ppid=10, start=int(b.uptime * 100))
        b.run(13, 50)
        b.reap(13)                                     # 0.5 s by a process never sampled
        b.advance(5, 1)
        self.step(s)
        total = sum(v[0] for v in s.minute.procs.values())
        self.assertAlmostEqual(total, 4.5, places=2)   # 3 + 1 + 0.5, nothing counted twice

    def test_events_for_units_coming_and_going(self):
        b = self.box
        b.cgroups.update({"system.slice": 0, "system.slice/app.service": 0})
        s = sampler.Sampler()
        self.step(s)
        b.cgroups["system.slice/web.service"] = 0
        del b.cgroups["system.slice/app.service"]
        _, _, events = self.step(s)
        self.assertEqual(sorted((e["k"], e["u"]) for e in events),
                         [("start", "web.service"), ("stop", "app.service")])


class StorageAndHistory(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="headroom-data-")

    def write_day(self, start, n=720, step=5.0):
        st = store.Store(self.dir)
        for i in range(n):
            t = start + i * step
            row = [t, step] + [float(i % 100)] * (len(store.RAW_FIELDS) - 2)
            st.write_sys(row)
        st.write_json("proc", {"t": start, "s": 60, "u": [["app.service", "app", 30, 90, 1e9, 2e9, 0, 0, 1, 0, 0, 0, 0]],
                               "p": [["root", "app", "app.service", 30, 90, 4000, 0, 0, 2, 5]]})
        st.write_json("events", {"t": start + 10, "k": "oom", "m": "OOM kill x1"})
        for fh in st.open_files.values():
            fh[1].close()
        return st

    def test_round_trip_and_rollups(self):
        day0 = time.time() - 3 * 86400
        day0 -= day0 % 86400
        st = self.write_day(day0)
        st.maintain(now=day0 + 2 * 86400)
        names = sorted(os.listdir(self.dir))
        self.assertTrue(any(n.startswith("sys1m-") for n in names))
        self.assertTrue(any(n.startswith("proc1h-") for n in names))
        h = history.History(self.dir)
        h.load_all()
        self.assertEqual(len(h.cols["ts"]), 60)                        # a finished day: rollups by default
        self.assertTrue(h.want_detail((day0, day0 + 3600)))
        h.load_all()
        self.assertEqual(len(h.cols["ts"]), 720)                       # zoomed in: full resolution
        st_ = h.stats("cpu", day0, day0 + 3600, threshold=90)
        self.assertEqual(st_["peak"], 99.0)
        self.assertAlmostEqual(st_["over"], 10 * 7 * 5.0)              # 90..99 seen 7x, 5 s each
        cells = h.series("cpu", day0, day0 + 3600, 60)
        self.assertEqual(max(c[1] for c in cells if c), 99.0)
        acc, covered = h.top_units(day0, day0 + 3600)
        self.assertEqual(covered, 60)
        self.assertEqual(h.events_between(day0, day0 + 60)[0][1], "oom")

        os.remove(os.path.join(self.dir, "sys-%s.tsv" % time.strftime("%Y%m%d", time.gmtime(day0))))
        h2 = history.History(self.dir)
        h2.want_detail((day0, day0 + 3600))
        h2.load_all()
        self.assertEqual(len(h2.cols["ts"]), 60)                       # raw gone: 1-minute rollup it is
        self.assertEqual(h2.stats("cpu", day0, day0 + 3600)["peak"], 99.0)   # peaks survive rollups

    def test_split_minute_from_a_restart_is_merged(self):
        st = store.Store(self.dir)
        t = 1_800_000_000 - 1_800_000_000 % 60
        for secs, cpu in ((20, 10), (40, 30)):
            st.write_json("proc", {"t": t, "s": secs, "u": [["a.service", "a", cpu, 50, 0, 0, 0, 0, 0, 0, 0, 0, 0]],
                                   "p": [["root", "a", "a.service", cpu, 50, 1, 0, 0, 1, 0]]})
        st.open_files["proc"][1].close()
        h = history.History(self.dir)
        h.load_all()
        acc, covered = h.top_units(t, t + 60)
        self.assertEqual(covered, 60)
        self.assertEqual(list(acc.values())[0][0], 40)

    def test_rollup_keeps_max_and_weights_means(self):
        cols = store.complete_cols({"ts": store.array("d", [0, 30, 60]), "cpu": store.array("d", [10, 30, 50]),
                                    "dt": store.array("d", [5, 5, 5])}, 3)
        out = store.rollup_cols(cols, 60)
        self.assertEqual(list(out["cpu"]), [20.0, 50.0])
        self.assertEqual(list(out["cpu_max"]), [30.0, 50.0])


class FakeScreen:
    def __init__(self, h=40, w=140):
        self.h, self.w = h, w
        self.erase()

    def clearok(self, flag):
        pass

    def getmaxyx(self):
        return self.h, self.w

    def erase(self):
        self.grid = [[" "] * self.w for _ in range(self.h)]

    def addstr(self, y, x, s, attr=0):
        for i, ch in enumerate(s):
            if x + i < self.w:
                self.grid[y][x + i] = ch

    def refresh(self):
        pass

    def text(self):
        return "\n".join("".join(r) for r in self.grid)


class Rendering(unittest.TestCase):
    def test_draws_every_window_and_view(self):
        box = FakeBox()
        box.install()
        self.addCleanup(box.cleanup)
        d = tempfile.mkdtemp(prefix="headroom-ui-")
        now = time.time()
        st = store.Store(d)
        for i in range(400):
            t = now - 7200 + i * 18
            st.write_sys([t, 18.0] + [float((i * 7) % 100)] * (len(store.RAW_FIELDS) - 2))
            if i % 4 == 0:
                st.write_json("proc", {"t": t - t % 60, "s": 60,
                                       "u": [["app.service", "app", 30, 90, 1e9, 2e9, 0, 0, 1, 0, 0, 0, 1],
                                             ["user@1/user.slice/libpod-%012x" % (i % 3), "bob: ctr %08x job" % (i % 3),
                                              5, 20, 0, 0, 0, 0, 0, 0, 0, 0, 0]],
                                       "p": [["root", "app", "app.service", 30, 90, 4000, 0, 0, 2, 5]]})
        st.write_json("events", {"t": now - 600, "k": "oom", "m": "OOM kill x1 in app"})
        for fh in st.open_files.values():
            fh[1].close()
        h = history.History(d)
        h.load_all()
        scr = FakeScreen()
        ui = tui.BoxUI(scr, h, None, SimpleNamespace(ascii=False, window="3h", color=False))
        ui.draw()
        self.assertIn("CPU", scr.text())
        for width in (100, 108, 110, 120):                             # nothing cut off at the right edge
            narrow = FakeScreen(40, width)
            tui.BoxUI(narrow, h, None, SimpleNamespace(ascii=False, window="3h", color=False)).draw()
            lines = narrow.text().split("\n")
            self.assertRegex(lines[0].rstrip(), r"( \d\d:\d\d(:\d\d)?| 1y)$")
            axis = [line for line in lines if "╵" in line][0]
            self.assertRegex(axis.rstrip(), r"(╵|\d\d:\d\d|[A-Za-z]{3})$")
        self.assertIn("app", scr.text())
        self.assertIn("bob: ctr x3 job", scr.text())                   # 3 containers, one row
        for key in "123456789gtnepTT" + "+-":
            ui.key(ord(key))
            ui.draw()
        ui.key(ord("t"))
        ui.key(ord("2"))
        ui.draw()
        ui.move_selection(1)
        ui.draw()
        self.assertIn("ROW", scr.text())
        ui.move_cursor(-30, time.time())
        ui.draw()
        self.assertIn("AT CURSOR", scr.text())

    def test_load_averages_overlay(self):
        cells = {}
        c = tui.Canvas(SimpleNamespace(), False, color=False)
        c.a.a.update({k: k for k in ("l1", "l5", "l15")})
        c.a.a.update({"%s_on_%s" % (f, b): (f, b) for f in ("l1", "l5", "l15") for b in ("l1", "l5", "l15", "over")})
        c.a.a["over"] = "over"
        c.put = lambda y, x, text, attr=0: cells.__setitem__(y, (text, attr))

        def draw(l1, l5, l15, limit=None):                                         # 4 rows; 1.0 = one eighth of a cell
            cells.clear()
            c.layers(0, 0, 4, {"l1": l1, "l5": l5, "l15": l15}, 32.0, limit)
            return [cells.get(y) for y in (3, 2, 1, 0)]                # bottom row first

        self.assertEqual(draw(20, 12, 4), [("▄", ("l15", "l5")), ("▄", ("l5", "l1")), ("▄", "l1"), None])
        self.assertEqual(draw(4, 12, 20), [("▄", ("l1", "l5")), ("▄", ("l5", "l15")), ("▄", "l15"), None])
        self.assertEqual(draw(1, 2, 3), [("▃", "l15"), None, None, None])          # tallest wins a shared cell
        self.assertEqual(draw(8, 3, 2)[0], ("▂", ("l15", "l1")))                   # the thinnest is left out
        self.assertEqual(draw(0, 0, 0)[1:], [None, None, None])
        self.assertEqual(draw(99, 99, 99)[3][0], "█")                              # clipped to the panel
        # red above the limit, the load colors below it
        self.assertEqual(draw(30, 12, 4, 20), [("▄", ("l15", "l5")), ("▄", ("l5", "l1")), ("▄", ("l1", "over")), ("▆", "over")])
        self.assertEqual(draw(30, 23, 22, 23)[2], ("▇", ("l15", "over")))          # the red is never left out
        self.assertEqual(draw(20, 12, 4, 20)[2], ("▅", "over"))                    # exactly at the limit counts
        self.assertEqual(draw(19, 12, 4, 20)[2], ("▃", "l1"))


GREEN, RED = (95, 175, 95), (215, 95, 95)


class Pixels(unittest.TestCase):
    def rows(self, png):
        """Decode one of our own PNGs to rows of RGBA."""
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        chunks, i = {}, 8
        while i < len(png):
            n, kind = struct.unpack(">I4s", png[i:i + 8])
            chunks[kind] = png[i + 8:i + 8 + n]
            self.assertEqual(struct.unpack(">I", png[i + 8 + n:i + 12 + n])[0], zlib.crc32(kind + chunks[kind]))
            i += 12 + n
        w, h = struct.unpack(">II", chunks[b"IHDR"][:8])
        raw, pal, alpha = zlib.decompress(chunks[b"IDAT"]), chunks[b"PLTE"], chunks[b"tRNS"]
        self.assertEqual(len(raw), h * (w + 1))
        return [[tuple(pal[3 * c:3 * c + 3]) + (alpha[c],) for c in raw[y * (w + 1) + 1:(y + 1) * (w + 1)]] for y in range(h)]

    def test_curve_stays_within_its_points_and_keeps_gaps(self):
        ys = pixels.curve([0.0, 0.0, 1.0, 0.0, None, None, 0.5], 70)
        self.assertEqual((min(ys[:40]), ys[40:60], ys[65]), (0.0, [None] * 20, 0.5))
        self.assertLessEqual(max(ys[:40]), 1.0)
        self.assertGreater(max(ys[:40]), 0.95)

    def test_chart_and_cursor_slices(self):
        chart = pixels.chart(80, 40, [([0.5] * 20, [0.9] * 20)], lambda i, f: RED if f >= .85 else GREEN)
        full = self.rows(chart.png(0, 10, 10))
        self.assertEqual((len(full), len(full[0])), (40, 80))
        self.assertEqual(full[0][40][3], 0)                            # empty is transparent
        self.assertGreater(full[20][40][1], full[20][40][0])           # the line is green
        self.assertEqual([row[24:32] for row in full], self.rows(chart.png(3, 4, 10)))     # a slice fits the whole
        marked = self.rows(chart.png(0, 10, 10, cursor=3))
        self.assertGreater(marked[0][27][3], 200)
        self.assertEqual([row[24:32] for row in marked], self.rows(chart.png(3, 4, 10, cursor=3)))
        self.assertEqual([row[:24] for row in marked], [row[:24] for row in full])

    def test_every_line_keeps_its_own_color(self):
        busy = [0.5 + 0.45 * math.sin(i * 1.7) for i in range(200)]
        series = [(busy, [min(1.0, v + .1) for v in busy]), ([v * .8 for v in busy], None), ([v * .6 for v in busy], None)]
        for name, t in themes.THEMES.items():
            with self.subTest(name):
                self.check_colors(series, [themes.rgb(i) for i in t["load"]], themes.rgb(t["over"]), themes.rgb(t["cursor"]), t["glow"])

    def test_fill_is_tinted_only_under_columns_over_the_warning_level(self):
        chart = pixels.chart(200, 100, [([0.5] * 10 + [0.8] * 10, None)], lambda i, f: RED if f > .6 else GREEN, glow=True)
        rows = self.rows(chart.png(0, 20, 20))
        calm, hot = rows[60][20], rows[60][180]                        # the same height, below the level
        self.assertGreater(calm[1], calm[0])
        self.assertGreater(hot[0] - hot[1], calm[0] - calm[1] + 20)

    def check_colors(self, series, LOADS, OVER, MARK, glow):
        chart = pixels.chart(1600, 200, series, lambda i, f: OVER if f > .9 else LOADS[i], [100, 900], .9,
                             mark=MARK, danger=(OVER,), glow=glow)
        self.assertLessEqual(len(chart.pal.colors), 256)
        seen = {c[:3] for row in self.rows(chart.png(0, 100, 100, cursor=50)) for c in row if c[3] == 255}
        for rgb in LOADS + [OVER, MARK]:
            self.assertIn(rgb, seen)


class CrashLog(unittest.TestCase):
    def test_notes_crashes_but_not_a_normal_quit(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "log")
            with crashlog.recording(path) as log:
                log.saw("q")
            self.assertEqual(os.path.getsize(path), 0)
            with self.assertRaises(ZeroDivisionError):
                with crashlog.recording(path) as log:
                    log.saw("KEY_MOUSE(60, 12)")
                    1 / 0
            with open(path) as f:
                text = f.read()
        self.assertIn("ZeroDivisionError", text)
        self.assertIn("KEY_MOUSE(60, 12)", text)


class Fleet(unittest.TestCase):
    def test_layout_uses_the_height_and_scrolls(self):
        series = [[20.0 + i % 50, 40.0 + i % 60] for i in range(100)]
        digest = {"host": "box", "ncpu": 8, "mem": 2**34, "uptime": 3600, "units": [["app.service", 50.0]],
                  "stats": {f: {"peak": 95.0} for f in ("cpu", "l1", "mem", "disk")},
                  "series": {f: series for f in ("cpu", "l1", "mem", "disk")}}
        for height, hosts, want_strip in ((60, 3, 4), (24, 6, 1)):
            scr = FakeScreen(height, 150)
            ui = fleet.FleetUI(scr, [("h%d" % i, "h%d" % i) for i in range(hosts)],
                               SimpleNamespace(ascii=False, window="1d", color=False))
            for h in ui.hosts:
                h.data = digest
            ui.sel = hosts - 1                                         # last host must be on screen
            ui.draw()
            strip, _, first, shown = ui.layout(height)
            self.assertEqual(strip, want_strip)
            self.assertIn(" h%d " % (hosts - 1), scr.text())
            self.assertIn("busiest: app.service 50%", scr.text())


if __name__ == "__main__":
    unittest.main()
