"""Read how busy this Mac is right now.

Uses only counters macOS gives any user: no admin rights, and nothing about
what is typed or which apps and files are open. What the numbers *mean* (how
much is spare, when to give it back) is decided in policy.py, not here.
"""
import ctypes
import ctypes.util
import re
import subprocess
import time

_libc = ctypes.CDLL(ctypes.util.find_library("c"))
_libc.mach_host_self.restype = ctypes.c_uint


def _run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return ""


def _sysctl(key, default=0):
    try:
        return int(_run(["sysctl", "-n", key]).strip())
    except ValueError:
        return default


def machine():
    """Facts about this Mac that do not change while it runs."""
    return {
        "model": _run(["sysctl", "-n", "hw.model"]).strip(),
        "memory_gb": round(_sysctl("hw.memsize") / 2**30),
        "cores": _sysctl("hw.ncpu"),
        # Work run at background priority is kept on these cores by macOS.
        # Intel Macs have none; policy.py falls back to a small fixed number.
        "efficiency_cores": _sysctl("hw.perflevel1.logicalcpu"),
    }


def core_ticks():
    """Per core: [user, system, idle, nice] ticks since boot."""
    n, info, size = ctypes.c_uint(), ctypes.POINTER(ctypes.c_uint)(), ctypes.c_uint()
    if _libc.host_processor_info(_libc.mach_host_self(), 2, ctypes.byref(n), ctypes.byref(info), ctypes.byref(size)):
        return []
    ticks = [[info[i * 4 + j] for j in range(4)] for i in range(n.value)]
    task = ctypes.c_uint.in_dll(_libc, "mach_task_self_")
    _libc.vm_deallocate(task, ctypes.cast(info, ctypes.c_void_p), ctypes.c_ulong(size.value * 4))
    return ticks


def busy(before, after):
    """Share of the interval each core was not idle, 0 to 1."""
    out = []
    for b, a in zip(before, after):
        d = [(y - x) & 0xFFFFFFFF for x, y in zip(b, a)]
        total = sum(d)
        out.append(round(1 - d[2] / total, 3) if total else 0.0)
    return out


def memory():
    """Memory by kind, in GB, as vm_stat reports it."""
    text = _run(["vm_stat"])
    page = int((re.search(r"page size of (\d+)", text) or [0, 16384])[1])

    def gb(name):
        found = re.search(re.escape(name) + r":\s+(\d+)", text)
        return round(int(found[1]) * page / 2**30, 2) if found else 0.0

    return {
        "free": gb("Pages free"), "speculative": gb("Pages speculative"), "inactive": gb("Pages inactive"),
        "active": gb("Pages active"), "wired": gb("Pages wired down"), "purgeable": gb("Pages purgeable"),
        "file_backed": gb("File-backed pages"), "compressor": gb("Pages occupied by compressor"),
    }


class Meter:
    """Takes readings. Each one covers the time since the reading before it."""

    def __init__(self):
        self._ticks = core_ticks()

    def read(self):
        now = core_ticks()
        cores = busy(self._ticks, now)
        self._ticks = now
        idle = re.search(r'"HIDIdleTime" = (\d+)', _run(["ioreg", "-c", "IOHIDSystem", "-d", "4"]))
        return {
            "t": time.time(),
            # Seconds since the last key press or mouse move; None if macOS would not say.
            "idle_s": round(int(idle[1]) / 1e9) if idle else None,
            "mem_gb": memory(),
            # macOS's own verdict on memory: 1 normal, 2 warning, 4 critical.
            "pressure": _sysctl("kern.memorystatus_vm_pressure_level", 1),
            "busy": cores,
        }
