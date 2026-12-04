"""What each operating system offers the pool, behind one shape.

Every module here gives the same few things:

    NAME            "macos", "windows"
    machine()       facts that do not change while it runs: os, model, memory_gb,
                    cores, efficiency_cores, battery (True for a laptop)
    Meter().read()  how busy it is now: t, idle_s, mem_gb, pressure, busy,
                    on_battery, heat
    Box(...)        one piece of work held as a group of processes: poll, wait,
                    pause, resume, set_background, terminate, kill, close
    usage(boxes)    {box: (process ids, memory in GB)} for the boxes given

Only the numbers come from here. What they mean (how much is spare, when to
give it back) is decided in policy.py, the same way on every system.

`here` is the module for the system this runs on, or None where the pool
cannot lend yet (it can still send work and run a scheduler).
"""
import sys

if sys.platform == "darwin":
    from . import mac as here
elif sys.platform == "win32":
    from . import windows as here
else:
    here = None


def need():
    """The module for this system, or a plain error saying this system cannot lend yet."""
    if here is None:
        raise SystemExit("This system (%s) cannot lend to the pool yet: macOS and Windows can." % sys.platform)
    return here
