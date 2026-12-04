"""macOS: counters any user can read (no admin rights, nothing about what is
typed or which apps and files are open), and a process group per piece."""
import ctypes
import ctypes.util
import os
import re
import signal
import subprocess
import sys
import time

NAME = "macos"
TASKPOLICY = "/usr/sbin/taskpolicy"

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


# --- facts and readings ---------------------------------------------------

def machine():
    """Facts about this Mac that do not change while it runs."""
    return {
        "os": sys.platform,
        "model": _run(["sysctl", "-n", "hw.model"]).strip(),
        "memory_gb": round(_sysctl("hw.memsize") / 2**30),
        "cores": _sysctl("hw.ncpu"),
        # Work run at background priority is kept on these cores by macOS.
        # Intel Macs have none; policy.py falls back to a small fixed number.
        "efficiency_cores": _sysctl("hw.perflevel1.logicalcpu"),
        "battery": "InternalBattery" in _run(["pmset", "-g", "batt"]),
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


def on_battery(text=None):
    """True when running on battery; False on mains power or with no battery."""
    text = _run(["pmset", "-g", "batt"]) if text is None else text
    return "'Battery Power'" in text


_objc = None


def heat():
    """macOS's own verdict on heat: 0 nominal, 1 fair, 2 serious, 3 critical; None if it would not say.

    The same verdict apps get from NSProcessInfo.thermalState. A fanless
    MacBook Air reaches "serious" under long full load and slows itself down.
    """
    global _objc
    try:
        if _objc is None:
            ctypes.CDLL(ctypes.util.find_library("Foundation"))
            _objc = ctypes.CDLL(ctypes.util.find_library("objc"))
            _objc.objc_getClass.restype = ctypes.c_void_p
            _objc.sel_registerName.restype = ctypes.c_void_p
        send = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", _objc))
        info = send(_objc.objc_getClass(b"NSProcessInfo"), _objc.sel_registerName(b"processInfo"))
        state = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", _objc))
        return int(state(info, _objc.sel_registerName(b"thermalState")))
    except Exception:
        return None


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
            "on_battery": on_battery(),
            "heat": heat(),
        }


# --- holding a piece ------------------------------------------------------

def usage(boxes):
    """{box: (process ids, memory in GB)}. One `ps` call serves every box."""
    groups = {}
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,rss="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        pid, pgid, rss_kb = (int(x) for x in parts)
        pids, gb = groups.get(pgid, ([], 0.0))
        groups[pgid] = (pids + [pid], gb + rss_kb / 2**20)
    return {b: groups[b.pid] for b in boxes if b.pid in groups}


class Box:
    """A piece as its own process group: one signal reaches all of it."""

    def __init__(self, cmd, cwd=None, env=None, background=True, out=None):
        args = ["/bin/sh", "-c", cmd]
        if background:
            # Background priority: macOS keeps the work on the efficiency
            # cores and behind everything the owner is doing.
            args = [TASKPOLICY, "-b"] + args
        self.proc = subprocess.Popen(args, cwd=cwd or None, env=env, stdin=subprocess.DEVNULL,
                                     stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        self.pid = self.proc.pid                     # also the group's id

    def _signal(self, sig):
        try:
            os.killpg(self.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def poll(self):
        return self.proc.poll()

    def wait(self, timeout):
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def pause(self):
        self._signal(signal.SIGSTOP)

    def resume(self):
        self._signal(signal.SIGCONT)

    def set_background(self, background, pids):
        for pid in pids:
            subprocess.run([TASKPOLICY, "-b" if background else "-B", "-p", str(pid)], capture_output=True)

    def terminate(self):
        self._signal(signal.SIGCONT)                 # a frozen process cannot hear a polite request
        self._signal(signal.SIGTERM)

    def kill(self):
        self._signal(signal.SIGKILL)

    def close(self):
        self.kill()
