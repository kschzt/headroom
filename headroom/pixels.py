"""Charts as real images, for terminals that can show them (iTerm2); everywhere else tui.py draws blocks.

Plain Python is slow per pixel, so a chart is built a column at a time from ready-made strips
of one-byte palette indices, then turned on its side with slicing to get the PNG's rows.
"""

import base64
import math
import os
import re
import select
import struct
import sys
import time
import zlib

GREY = (150, 160, 170)
MAX_WIDTH = 2400               # pixels; wider terminals get a slightly softer image
SHADES = 8                     # antialiasing steps


# ------------------------------------------------------------- terminal

def _ask(fd, query, done, timeout):
    """Send a query and read the reply until `done` matches (the terminal must be in raw mode)."""
    os.write(fd, query)
    reply, end = b"", time.time() + timeout
    while not done.search(reply):
        left = end - time.time()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            break
        got = os.read(fd, 1024)
        if not got:
            break
        reply += got
    return reply


def detect(timeout=1.5):
    """(width, height) of a character cell in pixels if the terminal shows inline images, else None.

    Asks the terminal its name, then for its device attributes, which practically every terminal
    answers: when that reply arrives there's nothing more to wait for. tmux answers for itself.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or os.environ.get("TERM", "dumb") in ("dumb", "linux"):
        return None
    import termios
    import tty
    fd = sys.stdin.fileno()
    attributes = re.compile(rb"\x1b\[\?[\d;]*c")
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        if b">|iTerm2" not in _ask(fd, b"\x1b[>q\x1b[c", attributes, timeout):
            return None
        reply = _ask(fd, b"\x1b]1337;ReportCellSize\x07\x1b[c", attributes, timeout)
    except OSError:
        return None
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old)
    m = re.search(rb"ReportCellSize=([\d.]+);([\d.]+)(?:;([\d.]+))?", reply)
    if not m:
        return 16, 36
    scale = float(m.group(3) or 1)
    return max(4, round(float(m.group(2)) * scale)), max(8, round(float(m.group(1)) * scale))


class Screen:
    """Puts images over cells that curses believes are blank, resending only what changed.

    The terminal keeps an image as one piece per cell, so moving the cursor only takes
    two new pieces per chart, each a single cell wide: where it was and where it is.
    """

    def __init__(self, cell):
        self.cell, self.layout, self.sent = cell, None, {}

    def show(self, scr, charts, hidden=False):
        """charts: [(y, x, cols, rows, key, render, cursor column or None)]. Refreshes curses too."""
        layout = (scr.getmaxyx(), None if hidden else tuple(c[:4] for c in charts))
        if layout != self.layout:
            scr.clearok(True)                   # old images would show through cells curses thinks are blank
            self.layout, self.sent = layout, {}
        images = []
        for y, x, cols, rows, key, render, cursor in () if hidden else charts:
            old_key, drawn, old_cursor = self.sent.get((y, x), (None, None, None))
            if key != old_key:
                drawn = render()
                images.append((y, x, cols, rows, drawn.png(0, cols, cols, cursor)))
            elif cursor != old_cursor:
                images += [(y, x + i, 1, rows, drawn.png(i, i + 1, cols, cursor))
                           for i in (old_cursor, cursor) if i is not None]
            self.sent[y, x] = key, drawn, cursor
        out = sys.stdout.buffer
        out.write(b"\x1b[?2026h")               # synchronized update: the terminal shows it all at once
        out.flush()
        scr.refresh()
        for y, x, cols, rows, png in images:
            out.write(b"\x1b7\x1b[%d;%dH\x1b]1337;File=inline=1;size=%d;width=%d;height=%d;preserveAspectRatio=0:%s\x07\x1b8"
                      % (y + 1, x + 1, len(png), cols, rows, base64.b64encode(png)))
        out.write(b"\x1b[?2026l")
        out.flush()

    def size(self, cols, rows):
        w, h = self.cell
        return cols * max(2, min(w, MAX_WIDTH // cols)), rows * h


# -------------------------------------------------------------- drawing

class Palette:
    """Up to 256 (r, g, b, a) colors; index 0 is transparent. The solid ones are kept exact."""

    def __init__(self, solid=()):
        self.colors, self.index, self.mixed = [(0, 0, 0, 0)], {(0, 0, 0, 0): 0}, {}
        for rgb in solid:
            self.add(rgb + (255,), 1)

    def add(self, rgba, step=4):
        key = tuple(min(255, int(v / step + .5) * step) for v in rgba)
        i = self.index.get(key)
        if i is None:
            if len(self.colors) < 256:
                i = len(self.colors)
                self.colors.append(key)
            else:
                i = min(range(256), key=lambda n: sum((p - q) ** 2 for p, q in zip(self.colors[n], key)))
            self.index[key] = i
        return i

    def over(self, under, rgb, alpha, step=4):
        """Index of `rgb` at `alpha` (0-1) painted over the color with index `under`."""
        if alpha >= 1:
            return self.add(rgb + (255,), 1)
        key = (under, rgb, alpha)
        i = self.mixed.get(key)
        if i is None:
            r, g, b, a = self.colors[under]
            a /= 255.0
            out = alpha + a * (1 - alpha)
            i = self.mixed[key] = self.add([(c * alpha + u * a * (1 - alpha)) / out for c, u in zip(rgb, (r, g, b))]
                                           + [255 * out], step) if out else 0
        return i


class Chart:
    def __init__(self, pal, columns, h, mark):
        self.pal, self.columns, self.h, self.mark = pal, columns, h, mark

    def png(self, first, last, cells, cursor=None):
        """PNG of cells first..last (of `cells` across), with the cursor line if it's in there."""
        per = len(self.columns) // cells
        columns = self.columns[first * per:last * per]
        if cursor is not None and first <= cursor < last:
            for x in range(2):
                x += (cursor - first) * per + per // 2 - 1
                columns[x] = bytes([self.pal.over(0, self.mark, 1)]) * self.h
        w, h = len(columns), self.h
        tall = b"".join(columns)
        raw = b"".join([b"\0" + tall[y::h] for y in range(h)])

        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 3, 0, 0, 0)) +
                chunk(b"PLTE", b"".join(bytes(c[:3]) for c in self.pal.colors)) +
                chunk(b"tRNS", bytes(c[3] for c in self.pal.colors)) +
                chunk(b"IDAT", zlib.compress(raw, 4)) + chunk(b"IEND", b""))


def curve(points, w):
    """Smooth line through evenly spaced points, one value per pixel; None where there's no data.

    Monotone cubic: it never goes above or below the points it joins, so it can't invent a peak.
    """
    n, out = len(points), [None] * w
    step = w / float(n)
    i = 0
    while i < n:
        if points[i] is None:
            i += 1
            continue
        j = i
        while j < n and points[j] is not None:
            j += 1
        v = points[i:j]
        d = [b - a for a, b in zip(v, v[1:])]
        t = [0.0] + [0.0 if a * b <= 0 else 2 * a * b / (a + b) for a, b in zip(d, d[1:])] + [0.0]
        last = len(v) - 1
        for x in range(int(i * step), min(w, int(math.ceil(j * step)))):
            f = (x + 0.5) / step - 0.5 - i
            k = int(f)
            if f <= 0 or last == 0:
                out[x] = v[0]
            elif k >= last:
                out[x] = v[last]
            else:
                f -= k
                g = 1 - f
                out[x] = (v[k] * (1 + 2 * f) * g * g + t[k] * f * g * g +
                          v[k + 1] * (3 - 2 * f) * f * f - t[k + 1] * f * f * g)
        i = j
    return out


def _stroke(pal, columns, ys, width, colors, alpha=1.0):
    """Antialiased line; ys: y per column or None; colors: rgb per row."""
    h, n, half, reach = len(colors), len(ys), width / 2.0, int(math.ceil(width / 2.0))
    over = pal.over
    shade = [alpha * i / SHADES for i in range(SHADES + 1)]
    for x, y in enumerate(ys):
        if y is None:
            continue
        near = [v for v in ys[max(0, x - reach):x + reach + 1] if v is not None]
        left, right = ys[x - 1] if x else None, ys[x + 1] if x + 1 < n else None
        left, right = y if left is None else left, y if right is None else right
        slope = abs(right - left) / 2.0
        thick, soft = half * math.sqrt(1 + slope * slope), max(1.0, slope)
        top, bottom = max(y - thick, min(near) - half), min(y + thick, max(near) + half)
        col = columns[x]
        for r in range(max(0, int(top - soft / 2)), min(h, int(bottom + soft / 2) + 1)):
            a, b = (r + .5 - top) / soft + .5, (bottom - r - .5) / soft + .5
            a = int((1.0 if a > 1 else a) * (1.0 if b > 1 else b) * SHADES + .5) if a > 0 and b > 0 else 0
            if a:
                col[r] = over(col[r], colors[r], shade[a], 20)      # coarse: it's one edge pixel


def chart(w, h, series, color, ticks=(), limit=None, mid=False, line=3.0,
          danger=(), mark=(255, 255, 255), limit_color=GREY, glow=False):
    """Draw one chart, w x h pixels.

    series: [(means, peaks or None)], each a list of fractions of the chart's height, or None;
        the first gets a fill and a grey peak shape, the rest are lines only.
    color(i, fraction): rgb of series i at that height.
    ticks: x positions in pixels. limit: fraction to draw the dashed limit line at.
    danger: the colors that mean trouble; a peak up there is filled with it. mark: cursor color.
    glow: the fill is strongest at the chart's highest line and fades to nothing at the bottom.
    """
    fracs = [(h - 1 - r) / float(h - 2) for r in range(h)]
    pal = Palette([mark] + sorted({color(i, f) for i in range(len(series)) for f in fracs}))
    # the fill fades from one severity color to the next, but the load limit is a sharp edge
    blur = (0,) if limit is not None else (-.045, -.03, -.015, 0, .015, .03, .045)
    fill = [tuple(sum(c) // len(blur) for c in zip(*(color(0, f + d) for d in blur))) for f in fracs]

    def y_of(points):
        return [None if v is None else h - 1 - min(1.0, max(0.0, v)) * (h - 2) for v in curve(points, w)]

    ys = [(y_of(m), y_of(p) if p else None) for m, p in series]
    main, peaks = ys[0]
    tallest = max(1.0, h - min([y for y in main if y is not None] or [0]))
    # strips: empty, under the peak, under the mean; on and off a gridline
    strips = {}
    for grid in (False, True):
        empty = [pal.add(GREY + (44,)) if grid or r == h - 1 or (mid and r == h // 2) else 0 for r in range(h)]
        hot = [color(0, f) if color(0, f) in danger else None for f in fracs]
        peak = [pal.over(i, k or GREY, 0.55 if k else 0.22) for i, k in zip(empty, hot)]
        steps = [round(min(1.0, max(0.0, f)) * 24) / 24 for f in fracs]
        if glow:
            shade = [0.04 + 0.42 * round(min(1.0, (h - r) / tallest) ** 1.3 * 32) / 32 for r in range(h)]
        else:
            shade = [0.16 + 0.5 * s for s in steps]
        mean = [pal.over(i, rgb, s) for i, rgb, s in zip(empty, fill, shade)]
        strips[grid] = bytes(empty), bytes(peak), bytes(mean)
    grids = {x + d for x in ticks for d in (0, 1)}
    dash = int(round(h - 1 - limit * (h - 2))) if limit is not None else None
    # in a glowing chart, a column that's clearly over the warning level is tinted some way down too
    over_warn = [r for r in range(h) if color(0, fracs[r]) != color(0, 0.0)] if glow and limit is None else []
    tint_at = max(over_warn) - h * 0.05 if over_warn else -1
    tints = {}

    def tinted(m, grid):
        if (m, grid) not in tints:
            strength = 0.6 * min(4, 1 + int((tint_at - m) / (h * 0.0125))) / 4
            fade = [strength * round(max(0.0, 1 - d / (h * 0.5)) * 12) / 12 for d in range(h - m)]
            tints[m, grid] = bytes(pal.over(i, color(0, fracs[m]), f, 12) if f else i
                                   for i, f in zip(strips[grid][2][m:], fade))
        return tints[m, grid]

    columns = []
    for x in range(w):
        empty, peak, mean = strips[x in grids]
        m = main[x]
        p = peaks[x] if peaks else None
        m = h if m is None else int(m)
        p = m if p is None else min(m, int(p))
        col = bytearray(empty[:p] + peak[p:m] + (tinted(m, x in grids) if m <= tint_at else mean[m:]))
        if dash is not None and x % 14 < 9:
            for r in (dash, dash + 1):
                if 0 <= r < h:
                    col[r] = pal.over(col[r], limit_color, 0.75)
        columns.append(col)
    if peaks:
        _stroke(pal, columns, peaks, 1.5, [k or GREY for k in hot], 0.5)
    for i in [0] + list(range(len(series) - 1, 0, -1)):
        _stroke(pal, columns, ys[i][0], line, [color(i, f) for f in fracs])
    return Chart(pal, columns, h, mark)
