"""Small shared helpers: reading kernel files, naming things, formatting."""

import functools
import os
import pwd
import re
import time


class Paths:
    """Where the kernel interfaces live. Tests point these at fixture trees."""
    proc = "/proc"
    sys = "/sys"
    cgroup = "/sys/fs/cgroup"


P = Paths()
NCPU = os.cpu_count() or 1
CLK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
NAN = float("nan")


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def read(path):
    return read_bytes(path).decode("utf-8", "replace")


def try_read(path):
    try:
        return read(path)
    except OSError:
        return None


def meminfo():
    out = {}
    for line in read(P.proc + "/meminfo").splitlines():
        key, _, rest = line.partition(":")
        if rest.split():
            out[key] = int(rest.split()[0])
    return out


@functools.lru_cache(maxsize=None)
def username(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return str(uid)


# ------------------------------------------------------------------- naming

INTERPRETERS = {"python", "node", "nodejs", "ruby", "perl", "php", "bash", "sh", "dash",
                "zsh", "java", "deno", "bun", "lua", "Rscript", "pypy"}
SUBCOMMAND = re.compile(r"^[A-Za-z][\w.:@+-]{0,23}$")


def process_name(comm, cmdline, kthread):
    """A stable, readable name to group processes under.

    "/usr/lib/git-core/git pack-objects --stdout" -> "git pack-objects"
    "python3 -u /opt/app/worker.py"               -> "python3 worker.py"
    "postgres: 16/main: checkpointer"             -> "postgres: N/main"
    kernel thread "kworker/12:1H-kblockd"         -> "[kworker]"
    """
    if kthread:
        return "[%s]" % (re.split(r"[/:]", comm, maxsplit=1)[0] or comm)
    argv = [a for a in cmdline.split("\0") if a]
    if not argv:
        return comm
    if argv[0].startswith("/proc/") and len(argv) > 1:     # re-exec via /proc/self/exe, fd/3
        argv = argv[1:]
    if len(argv) == 1 and " " in argv[0]:                  # rewrote its title
        return re.sub(r"\d+", "N", ": ".join(argv[0].split(": ")[:2]))[:48]
    base = os.path.basename(argv[0]).lstrip("-") or comm
    rest = argv[1:]
    if re.sub(r"[\d.]+$", "", base) in INTERPRETERS:
        for prev, arg in zip([""] + rest, rest):
            if prev == "-c":
                return base + " -c"
            if not arg.startswith("-"):
                return ("%s %s" % (base, os.path.basename(arg.split()[0] if arg.split() else arg)))[:48]
        return base[:48]
    if rest and SUBCOMMAND.match(rest[0]):
        return ("%s %s" % (base, rest[0]))[:48]
    return base[:48]


CONTAINER = re.compile(r"(libpod|docker|crio|cri-containerd)-(conmon-)?([0-9a-f]{12})[0-9a-f]*\.scope")


def unit_id(rel):
    """Compact, stable id for a cgroup path relative to the cgroup root.

    "system.slice/ssh.service"                                     -> "ssh.service"
    "user.slice/user-1000.slice/user@1000.service/user.slice/
     libpod-0123456789abcdef....scope/container"                   -> "user@1000/user.slice/libpod-0123456789ab"
    """
    if not rel:
        return "(kernel)"
    s = rel.replace("\\x2d", "-")
    s = re.sub(r"^user\.slice/user-(\d+)\.slice/user@\1\.service/", r"user@\1/", s)
    s = re.sub(r"^user\.slice/user-(\d+)\.slice(/|$)", r"user-\1\2", s)
    s = CONTAINER.sub(lambda m: "%s-%s" % ("conmon" if m.group(2) else m.group(1), m.group(3)), s)
    s = re.sub(r"^system\.slice/", "", s)
    return s[:-len("/container")] if s.endswith("/container") else s


def unit_label(uid, main_process=None):
    """Human label for a unit id, e.g. "alice: ctr 01234567 python3 worker.py"."""
    if uid in ("(kernel)", "(other)"):
        return uid
    ended = uid.endswith("/(ended)")
    base = uid[:-len("/(ended)")] if ended else uid
    owner = ""
    m = re.match(r"^user[@-](\d+)(?:/|$)(.*)$", base)
    if m:
        owner = username(int(m.group(1)))
        base = re.sub(r"^(user|app|session)\.slice/", "", m.group(2))
        if base in ("", "init.scope"):
            base = "user manager" if uid.startswith("user@") else "user slice"
    m = re.search(r"(libpod|docker|crio|cri-containerd|conmon)-([0-9a-f]{12})$", base)
    if m:
        base = ("conmon " if m.group(1) == "conmon" else "ctr ") + m.group(2)[:8]
        if main_process:
            base += " " + main_process
    elif base.startswith("session-") and base.endswith(".scope"):
        base = "ssh " + base[:-len(".scope")]
    return (owner + ": " if owner else "") + base + (" (ended)" if ended else "")


# --------------------------------------------------------------- formatting

def fbytes(n):
    if n != n:
        return "-"
    n = float(n)
    for unit in "BKMGTP":
        if abs(n) < 1000 or unit == "P":
            return ("%.1f%s" if abs(n) < 10 and unit != "B" else "%.0f%s") % (n, unit)
        n /= 1024.0


def fdur(s):
    s = int(round(s))
    if s < 60:
        return "%ds" % s
    if s < 3600:
        return "%dm" % (s // 60)
    if s < 86400:
        return "%dh%02dm" % (s // 3600, s % 3600 // 60)
    return "%dd%02dh" % (s // 86400, s % 86400 // 3600)


def fcputime(s):
    s = int(s)
    if s < 3600:
        return "%d:%02d" % (s // 60, s % 60)
    if s < 100 * 3600:
        return "%dh%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60)
    return "%dh" % (s // 3600)


def utcday(ts):
    return time.strftime("%Y%m%d", time.gmtime(ts))


def atomic_write(path, text):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
