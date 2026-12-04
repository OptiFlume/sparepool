"""Windows: counters any user can read (no administrator rights), and a Job
Object per piece, so one call reaches every process a piece started.

Written against the documented Win32 calls through ctypes, with no extra
libraries. The arithmetic is plain functions tested on any system; the calls
into Windows are proven on a Windows machine with `sparepool selftest`.
"""
import os
import subprocess
import sys
import time

NAME = "windows"

# Windows gives no memory-pressure verdict like macOS's. Its "memory load" is
# the share of physical memory in use, not counting what the system can take
# back at once (standby cache), so it rises only when memory is really short.
WARN_LOAD = 90           # percent in use: like macOS's "warning"
CRITICAL_LOAD = 96       # percent in use: like macOS's "critical"

# Job Object limits and priority classes (winnt.h, winbase.h).
_LIMIT_PRIORITY_CLASS = 0x20
_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
IDLE_PRIORITY = 0x40     # runs only when nothing else wants the processor
NORMAL_PRIORITY = 0x20
_CREATE_NEW_PROCESS_GROUP = 0x200
_CREATE_NO_WINDOW = 0x08000000           # no console window pops up on the owner's screen
_QUERY_LIMITED, _VM_READ, _SUSPEND_RESUME = 0x1000, 0x0010, 0x0800


# --- arithmetic (tested on every system) -----------------------------------

def pressure_from_load(load_percent):
    """Windows's memory load as macOS's verdict: 1 normal, 2 warning, 4 critical."""
    if load_percent >= CRITICAL_LOAD:
        return 4
    if load_percent >= WARN_LOAD:
        return 2
    return 1


def busy_share(before, after):
    """Share of the interval the processor was busy, 0 to 1, from two (idle, kernel, user) readings.

    Windows counts idle time inside kernel time, so busy = (kernel + user - idle) / (kernel + user).
    """
    idle, kernel, user = (a - b for a, b in zip(after, before))
    total = kernel + user
    return round(min(1.0, max(0.0, 1 - idle / total)), 3) if total > 0 else 0.0


def memory_kinds(total_bytes, available_bytes):
    """Windows's two numbers in the shape policy.py reads (the kinds macOS reports).

    "Available" already counts the cache Windows can hand back at once, so it
    is all reported as free and no cache is counted on top.
    """
    gb = 2 ** 30
    free = available_bytes / gb
    return {"free": round(free, 2), "speculative": 0.0, "inactive": 0.0,
            "active": round(total_bytes / gb - free, 2), "wired": 0.0, "purgeable": 0.0,
            "file_backed": 0.0, "compressor": 0.0}


def power_from_status(ac_line, battery_flag):
    """(has a battery, running on battery) from GetSystemPowerStatus's two bytes."""
    has_battery = battery_flag not in (128, 255)          # 128: no system battery; 255: unknown
    return has_battery, has_battery and ac_line == 0       # ACLineStatus 0: offline (on battery)


# --- calls into Windows -----------------------------------------------------

_k32 = None


def _api():
    """kernel32 with the types every call here needs; loaded on first use, so this file imports anywhere."""
    global _k32
    if _k32 is None:
        import ctypes
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        H = ctypes.c_void_p
        k.CreateJobObjectW.restype, k.CreateJobObjectW.argtypes = H, [ctypes.c_void_p, w.LPCWSTR]
        k.SetInformationJobObject.argtypes = [H, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        k.QueryInformationJobObject.argtypes = [H, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
        k.AssignProcessToJobObject.argtypes = [H, H]
        k.TerminateJobObject.argtypes = [H, ctypes.c_uint]
        k.OpenProcess.restype, k.OpenProcess.argtypes = H, [w.DWORD, w.BOOL, w.DWORD]
        k.CloseHandle.argtypes = [H]
        k.K32GetProcessMemoryInfo.argtypes = [H, ctypes.c_void_p, w.DWORD]
        k.GetSystemTimes.argtypes = [ctypes.c_void_p] * 3
        nt = ctypes.WinDLL("ntdll")
        nt.NtSuspendProcess.argtypes = nt.NtResumeProcess.argtypes = [H]
        k.ntdll, k.ctypes, k.w = nt, ctypes, w
        _k32 = k
    return _k32


def _memory_status():
    k = _api()
    c, w = k.ctypes, k.w

    class MEMORYSTATUSEX(c.Structure):
        _fields_ = [("dwLength", w.DWORD), ("dwMemoryLoad", w.DWORD)] + [
            (n, c.c_ulonglong) for n in ("total", "avail", "pagefile", "availPagefile",
                                         "virtual", "availVirtual", "availExtended")]
    m = MEMORYSTATUSEX()
    m.dwLength = c.sizeof(m)
    k.GlobalMemoryStatusEx(c.byref(m))
    return m


def _system_times():
    k = _api()
    idle, kernel, user = (k.ctypes.c_ulonglong() for _ in range(3))
    k.GetSystemTimes(k.ctypes.byref(idle), k.ctypes.byref(kernel), k.ctypes.byref(user))
    return idle.value, kernel.value, user.value


def _idle_s():
    k = _api()
    c, w = k.ctypes, k.w

    class LASTINPUTINFO(c.Structure):
        _fields_ = [("cbSize", w.UINT), ("dwTime", w.DWORD)]
    info = LASTINPUTINFO()
    info.cbSize = c.sizeof(info)
    if not c.windll.user32.GetLastInputInfo(c.byref(info)):
        return None
    return round(((k.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000)


def _power():
    k = _api()
    c, w = k.ctypes, k.w

    class SYSTEM_POWER_STATUS(c.Structure):
        _fields_ = [("ACLineStatus", w.BYTE), ("BatteryFlag", w.BYTE), ("BatteryLifePercent", w.BYTE),
                    ("SystemStatusFlag", w.BYTE), ("BatteryLifeTime", w.DWORD), ("BatteryFullLifeTime", w.DWORD)]
    s = SYSTEM_POWER_STATUS()
    if not k.GetSystemPowerStatus(c.byref(s)):
        return False, False
    return power_from_status(s.ACLineStatus, s.BatteryFlag)


def _model():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\BIOS") as key:
            return "%s %s" % (winreg.QueryValueEx(key, "SystemManufacturer")[0],
                              winreg.QueryValueEx(key, "SystemProductName")[0])
    except OSError:
        return "Windows PC"


def machine():
    return {"os": sys.platform, "model": _model(), "memory_gb": round(_memory_status().total / 2**30),
            "cores": os.cpu_count() or 1,
            "efficiency_cores": 0,               # Windows gives no portable count; policy.py falls back
            "battery": _power()[0]}


class Meter:
    """Takes readings. Each one covers the time since the reading before it."""

    def __init__(self):
        self._times = _system_times()
        self._cores = os.cpu_count() or 1

    def read(self):
        now = _system_times()
        share = busy_share(self._times, now)
        self._times = now
        m = _memory_status()
        return {
            "t": time.time(),
            "idle_s": _idle_s(),
            "mem_gb": memory_kinds(m.total, m.avail),
            "pressure": pressure_from_load(m.dwMemoryLoad),
            # Windows gives one figure for all cores without extra rights: spread it evenly.
            "busy": [share] * self._cores,
            "on_battery": _power()[1],
            "heat": None,                        # no heat verdict without administrator rights
        }


# --- holding a piece ---------------------------------------------------------

def _limits(priority):
    """A JOBOBJECT_EXTENDED_LIMIT_INFORMATION: this priority for every process, and all of them end with the job."""
    k = _api()
    c, w = k.ctypes, k.w

    class BASIC(c.Structure):
        _fields_ = [("PerProcessUserTimeLimit", c.c_longlong), ("PerJobUserTimeLimit", c.c_longlong),
                    ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", c.c_size_t),
                    ("MaximumWorkingSetSize", c.c_size_t), ("ActiveProcessLimit", w.DWORD),
                    ("Affinity", c.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

    class EXTENDED(c.Structure):
        _fields_ = [("Basic", BASIC), ("IoInfo", c.c_ulonglong * 6), ("ProcessMemoryLimit", c.c_size_t),
                    ("JobMemoryLimit", c.c_size_t), ("PeakProcessMemoryUsed", c.c_size_t),
                    ("PeakJobMemoryUsed", c.c_size_t)]
    info = EXTENDED()
    info.Basic.LimitFlags = _LIMIT_PRIORITY_CLASS | _LIMIT_KILL_ON_JOB_CLOSE
    info.Basic.PriorityClass = priority
    return info


def _job_pids(job):
    k = _api()
    c, w = k.ctypes, k.w

    class IDS(c.Structure):
        _fields_ = [("Assigned", w.DWORD), ("InList", w.DWORD), ("Ids", c.c_size_t * 1024)]
    ids = IDS()
    if not k.QueryInformationJobObject(job, 3, c.byref(ids), c.sizeof(ids), None):    # JobObjectBasicProcessIdList
        return []
    return [int(ids.Ids[i]) for i in range(ids.InList)]


def _working_set_gb(pid):
    k = _api()
    c, w = k.ctypes, k.w

    class COUNTERS(c.Structure):
        _fields_ = [("cb", w.DWORD), ("PageFaultCount", w.DWORD)] + [
            (n, c.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                      "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                                      "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
    h = k.OpenProcess(_QUERY_LIMITED | _VM_READ, False, pid)
    if not h:
        return 0.0
    try:
        counters = COUNTERS()
        counters.cb = c.sizeof(counters)
        return counters.WorkingSetSize / 2**30 if k.K32GetProcessMemoryInfo(h, c.byref(counters), counters.cb) else 0.0
    finally:
        k.CloseHandle(h)


def usage(boxes):
    """{box: (process ids, memory in GB)}: each box's job says which processes are its own."""
    out = {}
    for b in boxes:
        pids = _job_pids(b.job)
        if pids:
            out[b] = (pids, sum(_working_set_gb(pid) for pid in pids))
    return out


class Box:
    """A piece in its own Job Object: its priority, freezing and ending reach every process it starts."""

    def __init__(self, cmd, cwd=None, env=None, background=True, out=None):
        k = _api()
        self.job = k.CreateJobObjectW(None, None)
        if not self.job:
            raise OSError("could not create a Job Object (error %d)" % k.ctypes.get_last_error())
        self._set_priority(IDLE_PRIORITY if background else NORMAL_PRIORITY)
        self.proc = subprocess.Popen(cmd, shell=True, cwd=cwd or None, env=env, stdin=subprocess.DEVNULL,
                                     stdout=out, stderr=subprocess.STDOUT,
                                     creationflags=_CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW)
        self.pid = self.proc.pid
        # A process started by one already in the job joins the job by itself. The
        # moment between starting and joining is short: cmd.exe has not read its line yet.
        if not k.AssignProcessToJobObject(self.job, int(self.proc._handle)):
            self.proc.kill()
            raise OSError("could not hold the piece in its Job Object (error %d)" % k.ctypes.get_last_error())

    def _set_priority(self, priority):
        k = _api()
        info = _limits(priority)
        k.SetInformationJobObject(self.job, 9, k.ctypes.byref(info), k.ctypes.sizeof(info))  # extended limits

    def _each(self, call):
        k = _api()
        for pid in _job_pids(self.job):
            h = k.OpenProcess(_SUSPEND_RESUME, False, pid)
            if h:
                try:
                    call(h)
                finally:
                    k.CloseHandle(h)

    def poll(self):
        return self.proc.poll()

    def wait(self, timeout):
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def pause(self):
        self._each(_api().ntdll.NtSuspendProcess)

    def resume(self):
        self._each(_api().ntdll.NtResumeProcess)

    def set_background(self, background, pids):
        self._set_priority(IDLE_PRIORITY if background else NORMAL_PRIORITY)   # applies to every process in the job

    def terminate(self):
        _api().TerminateJobObject(self.job, 1)       # Windows has no polite request a windowless process hears

    def kill(self):
        _api().TerminateJobObject(self.job, 1)

    def close(self):
        if self.job:
            k = _api()
            k.TerminateJobObject(self.job, 1)
            k.CloseHandle(self.job)
            self.job = None
