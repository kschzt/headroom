"""When a session ends unexpectedly, a note of why and what was pressed just before, in ~/.headroom-crash.log."""

import collections
import contextlib
import faulthandler
import os
import signal
import time
import traceback

from . import __version__

PATH = os.path.expanduser("~/.headroom-crash.log")


class Session:
    def __init__(self, path=PATH):
        self.inputs, self.about = collections.deque(maxlen=40), ""
        try:
            self.f = open(path, "a" if not os.path.exists(path) or os.path.getsize(path) < 200000 else "w")
        except OSError:
            self.f = None

    def saw(self, what):
        self.inputs.append("%s %s" % (time.strftime("%H:%M:%S"), what))

    def end(self, how):
        if self.f:
            self.f.write("\n== %s  headroom %s pid %d  %s\n%s\nlast inputs: %s\n" % (
                time.strftime("%F %T"), __version__, os.getpid(), self.about, how, " | ".join(self.inputs)))
            self.f.flush()


@contextlib.contextmanager
def recording(path=PATH):
    """Log it if the block ends by an exception, a signal, or a crash inside Python itself; not a normal quit."""
    s = Session(path)
    old = {}

    def killed(number, _):
        s.end("killed by " + signal.Signals(number).name)
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)
    if s.f:
        faulthandler.enable(s.f)
        old = {n: signal.signal(n, killed) for n in (signal.SIGHUP, signal.SIGTERM)}
    try:
        yield s
    except KeyboardInterrupt:
        raise
    except BaseException:
        s.end(traceback.format_exc())
        raise
    finally:
        for n, handler in old.items():
            signal.signal(n, handler)
        if s.f:
            faulthandler.disable()
            s.f.close()
