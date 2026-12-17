# headroom

**How close has this box been to its limits, and who did it?**

`htop` shows you this second. `headroom` records a Linux box continuously and
lets you scroll back through the last hour, day, week or year in the
terminal. Click a spike and it tells you which service, container and
process was responsible.

![A week on a 32-core web server](docs/overview.png)

- **History at any zoom.** Switch between 1h, 3h, 6h, 12h, 1d, 2d, 3d, 7d,
  30d, 90d and 1y, or zoom with the mouse wheel. Charts show the average,
  with the peak in grey behind it, so short spikes don't get averaged away.
  Load shows the 1, 5 and 15 minute averages overlaid.
- **Smooth charts in iTerm2**, drawn as images, over ssh too. Any other
  terminal, and tmux, gets the same charts in block characters (`--blocks`
  forces those).
- **Who did it.** Click any moment to see the top services, containers and
  processes at that time. Select a row to chart its own history.
- **Saturation, not just usage.** Tasks waiting for a CPU, threads pinned
  at 100% of one core, memory against cgroup limits, OOM kills, pressure
  stall time (PSI), disk latency, and network as a share of link speed.
- **Events** on the timeline: OOM kills, reboots, and services and
  containers starting and stopping. Keys jump to the next spike or event.
- **Fleet view.** `headroom host1 host2 ...` shows every box at once over
  ssh; Enter opens the full view on one.
- **Light and safe.** One file and only the Python standard library. The
  recorder runs as an unprivileged user with no capabilities and uses
  about 1% of one core.

## Install

On each Linux box (Python 3.8+; CI tests 3.10 to 3.13; systemd):

```sh
curl -LO https://github.com/kschzt/headroom/releases/latest/download/headroom   # or: make
sudo python3 headroom --install
```

`--install` copies the file to `/usr/local/bin/headroom`, creates a
`headroom` system user, and starts a hardened `headroom.service` that
records into `/var/lib/headroom`. Then, as root or any member of the
`adm` group:

```sh
headroom
```

With Ansible, run `make` and then
`ansible-playbook -i inventory ansible/headroom.yml`, which does the same
thing declaratively.

## Using it

![Jumping to the worst spike of the week](docs/spike.png)

| Key | Action |
|---|---|
| `1`–`9`, wheel, `+` `-` | window, from 1h to 1y (the wheel zooms around the mouse) |
| click, `←` `→` | put the cursor on a moment; the table shows what ran then |
| double-click, `z` | zoom into the cursor |
| `n` / `N` | next / previous spike (≥ 85% of a limit); the first press finds the worst |
| `e` / `E` | next / previous event (OOM kill, reboot, service start/stop) |
| `↑` `↓`, click a row | select a row: its own history appears as **ROW** |
| `Enter` | drill into a unit's processes (`Backspace` goes back) |
| `g` | services and containers ↔ processes |
| `c` `p` `m` `i` `w` | sort by cpu, peak, memory, io, waiting |
| `[` `]` PgUp PgDn, `0` | pan; back to live |
| `t`, `?`, `q` | hide the table, help, quit |
| `T` | switch colors (or start with `--theme classic`) |

![Zoomed in on an incident, with one process's history](docs/row.png)

To see the whole fleet from your laptop (each host needs headroom
installed and a login that can read `/var/lib/headroom`):

```sh
headroom web-01 web-02 db-01          # any ssh targets or ssh config aliases
```

Or list them once in `~/.config/headroom/fleet`, one `name  ssh-target`
per line. Then plain `headroom` on your laptop (or `headroom --fleet`
anywhere) opens the whole fleet:

```
web-01   deploy@web-01.example.com
db-01    deploy@10.0.0.7
```

To try it without a server, generate a week of made-up data and view it.
This works on macOS too:

```sh
python3 tools/demo.py /tmp/headroom-demo
python3 -m headroom --dir /tmp/headroom-demo
```

## How it counts

Getting attribution right is the whole point, so here is where the numbers
come from:

- **CPU%** comes from `/proc/schedstat`, the scheduler's exact runtime.
  `/proc/stat`, which most tools use, samples on timer ticks and can
  under-report bursty load by a third on `NO_HZ_FULL` kernels.
- **Services and containers** are cgroup v2 leaves. Their CPU, memory, IO
  and pressure come from the kernel's own counters, so even processes that
  live for a few milliseconds are counted. CPU from cgroups that ended
  between samples is recovered from their parent, and whatever no cgroup
  explains shows up as `(kernel)`. The rows add up to the machine.
- **Processes** are sampled every 5 s. Children that are born and reaped
  between samples are recovered from their parent's `cutime`/`cstime`
  (shown as `name [children]`). The estimate is capped by the scheduler's
  total, so processes never add up to more than the machine did.
- **Containers that run the same thing**, such as one container per job,
  are grouped into one row: `ctr x142 python3 batch.py`.

## Data

| Detail | Kept | Size |
|---|---|---|
| 5 s samples, per-minute top units and processes | 8 days | ~4 MB/day |
| 1-minute rollups | 35 days | ~0.4 MB/day |
| hourly rollups and events | 400 days | small |

Everything is plain TSV or JSON lines in `/var/lib/headroom`, one file per
day, with self-describing headers. Rollups keep the peaks, so a 30-second
spike still shows up on the 90-day view. Wide windows read the rollups, and
zooming in loads full detail for just the days on screen.

## Security

The recorder needs no root. Everything it reads (`/proc/<pid>/stat` and
`cmdline`, cgroup files, PSI, `schedstat`) is world-readable. The unit runs
as the `headroom` user with an empty capability set, a read-only
filesystem apart from its data directory, no IP sockets, and a syscall
filter. `systemd-analyze security headroom` rates it 1.0.

One trade-off: per-process disk IO (`/proc/<pid>/io`) is readable only by
the process owner, so without root it shows only for the recorder's own
processes. Disk IO per service and container is complete, from cgroups.

Two other things to know:
- **`hidepid`:** if `/proc` is mounted with `hidepid=2`, an unprivileged
  recorder sees only its own processes.
- **Who can read the data:** it holds command names and users, much like
  `ps` output. It is readable by root and the `adm` group.

## Development

```sh
make test      # unit tests: a fake /proc and cgroup tree, so they run anywhere
make           # dist/headroom: the package as one executable file (a zipapp)
```

The code is in `headroom/`. Each module has one job:

| Module | Job |
|---|---|
| `sampler.py` | read the kernel |
| `recorder.py` | the sampling loop |
| `store.py` | file format and rollups |
| `history.py` | loading and queries |
| `tui.py`, `fleet.py` | the interfaces |
| `pixels.py`, `themes.py` | charts as images, colors |
| `crashlog.py` | a note in `~/.headroom-crash.log` if it crashes |
| `cli.py` | flags and `--install` |
| `util.py` | small shared helpers |

## License

MIT
