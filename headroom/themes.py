"""Color schemes, as xterm-256 indices so blocks and images come out the same. `T` switches while running.

g y r: fine, getting close, at the limit     c m: rates, the selected row     load: 1, 5, 15 minutes
over: load above the core count              charts: a color per chart that's used while all is fine
quiet: healthy numbers and limits aren't colored     glow: fills fade out below the line
"""

THEMES = {
    "calm": dict(g=72, y=214, r=203, c=116, m=183, grey=239, dim=245, load=(33, 153, 103), over=203, cursor=255,
                 header=236, selected=238, quiet=True, glow=True,
                 charts={"cpu": 72, "mem": 140, "disk": 218, "netpct": 116, "net": 116}),
    "classic": dict(g=71, y=178, r=167, c=74, m=140, grey=239, dim=245, load=(32, 166, 36), over=161, cursor=178,
                    header=24, selected=237, quiet=False, glow=False, charts={}),
}
DEFAULT = "calm"


def rgb(i):
    """The color xterm-256 index i (16 and up) stands for."""
    if i >= 232:
        return (8 + 10 * (i - 232),) * 3
    i -= 16
    return tuple(55 + 40 * v if v else 0 for v in (i // 36, i // 6 % 6, i % 6))
