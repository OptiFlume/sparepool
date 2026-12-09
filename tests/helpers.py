"""Stand-ins the tests share: a Mac whose readings are scripted, and a simple give-back rule."""
import sys
import tempfile
import threading

from sparepool.client import Client
from sparepool.scheduler import Store, make_server

MACHINE = {"model": "TestMac", "memory_gb": 16, "cores": 8, "efficiency_cores": 4}


def py(code):
    """A piece's command running Python code, the same in sh on a Mac and in cmd.exe on Windows.

    Write the code with single quotes, and without $ or %: each shell would read those as its own.
    """
    assert not set(code) & set('"$%'), code
    return '"%s" -c "%s"' % (sys.executable, code)


def text(output):
    """What a piece printed, with Windows line ends made plain."""
    return (output or "").replace("\r\n", "\n")


SLEEP_30 = py("import time; time.sleep(30)")
TRUE = py("pass")


def reading(pressure=1, idle_s=1000, free=10.0):
    """A quiet 16 GB Mac whose owner is away, unless told otherwise.

    The kinds of memory add up to 16 GB whatever `free` is, so the owner's
    reserve is 1.6 GB and headroom is `free` minus 0.55.
    """
    return {"t": 0, "idle_s": idle_s, "pressure": pressure, "busy": [0.0] * 8,
            "mem_gb": {"free": free, "speculative": 0.2, "inactive": 2.0, "active": 12.0 - free, "wired": 1.5,
                       "purgeable": 0.1, "file_backed": 2.0, "compressor": 0.3}}


class ScriptedMeter:
    """Plays back the readings it is given, then stays quiet."""

    def __init__(self, *readings):
        self.readings = list(readings)

    def read(self):
        return self.readings.pop(0) if self.readings else reading()


def simple_rule(r, running):
    """Stop on critical pressure, freeze on a warning, else carry on."""
    return "stop" if r["pressure"] >= 4 else "pause" if r["pressure"] == 2 else "keep"


class Pool:
    """A real scheduler on a free local port, for the length of one test."""

    def __init__(self, hosted=None, **store_args):
        store_args.setdefault("bundles", tempfile.mkdtemp())
        store_args.setdefault("results", tempfile.mkdtemp())
        self.store = Store(**store_args)
        self.server = make_server(self.store, "127.0.0.1", 0, "test-token", hosted=hosted)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = Client("http://127.0.0.1:%d" % self.server.server_address[1], "test-token")

    def close(self):
        self.server.shutdown()
        self.server.server_close()
