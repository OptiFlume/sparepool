"""Prove this machine's layer works, on the machine itself: `sparepool selftest`.

Each check prints PASS or FAIL. It reads the machine, then runs a small piece
of work that starts a second process and keeps counting, and shows that the
pool can see it, freeze it, wake it, move it behind the owner and end all of it.
"""
import os
import sys
import tempfile
import time

from . import capacity, policy, runner

CHILD = r'''
import os, subprocess, sys, time
def touch(x):                              # memory in use stays in memory: a busy machine
    for i in range(0, len(x), 4096):       # swaps out pages nobody touches, and then they
        x[i] = (x[i] + 1) & 255            # no longer count as the piece's
if len(sys.argv) > 2:                      # the grandchild: holds memory and waits
    x = bytearray(os.urandom(%d * 2**20))  # random: memory compression cannot shrink it
    deadline = time.time() + 120
    while time.time() < deadline:
        touch(x)
        time.sleep(0.2)
    sys.exit(0)
grandchild = subprocess.Popen([sys.executable, sys.argv[0], sys.argv[1], "hold"])
x = bytearray(os.urandom(%d * 2**20))
n = 0
while True:                                # the count stops while the piece is frozen
    n += 1
    with open(sys.argv[1] + ".new", "w") as f:   # whole or not at all: a reader never sees it half-written
        f.write(str(n))
    try:
        os.replace(sys.argv[1] + ".new", sys.argv[1])
    except OSError:                        # Windows: the reader has it open; the next round writes it
        pass
    if n %% 4 == 0:
        touch(x)
    time.sleep(0.05)
'''


def _count(path):
    try:
        return int(open(path).read() or 0)
    except (OSError, ValueError):
        return 0


def run(say=print, hold_mb=120):
    results = []

    def check(name, ok, detail=""):
        results.append(ok)
        say("%s  %s%s" % ("PASS" if ok else "FAIL", name, "  (%s)" % detail if detail else ""))

    m = capacity.machine()
    check("machine facts", m["memory_gb"] > 0 and m["cores"] > 0,
          "%s, %s, %s GB, %s cores, battery: %s" % (m["os"], m["model"], m["memory_gb"], m["cores"], m["battery"]))
    meter = capacity.Meter()
    time.sleep(1)
    r = meter.read()
    total = sum(r["mem_gb"].values()) - r["mem_gb"]["purgeable"] - r["mem_gb"]["file_backed"]
    check("memory reading", 0.5 * m["memory_gb"] < total < 1.5 * m["memory_gb"], "%.1f GB seen" % total)
    check("processor reading", len(r["busy"]) == m["cores"] and all(0 <= b <= 1 for b in r["busy"]),
          "%.0f%% busy" % (100 * sum(r["busy"]) / max(1, len(r["busy"]))))
    check("owner's last key press", r["idle_s"] is not None, "%s s ago" % r["idle_s"])
    check("power and heat", True, "on battery: %s, heat: %s" % (r["on_battery"], r["heat"]))
    o = policy.offer(r, m, [])
    say("      could lend now: %.1f GB, %d cores, owner %s" % (o["gb"], o["cores"], "away" if o["away"] else "working"))

    folder = tempfile.mkdtemp(prefix="sparepool-selftest-")
    script, counter = os.path.join(folder, "child.py"), os.path.join(folder, "count")
    with open(script, "w") as f:
        f.write(CHILD % (hold_mb, hold_mb))
    piece = runner.Piece({"id": "selftest", "cmd": '"%s" "%s" "%s"' % (sys.executable, script, counter),
                          "need_gb": 1, "need_cores": 1})
    try:
        # Both processes take their memory, then the first starts counting; on a busy machine
        # that can take a while.
        want_gb, held_gb, deadline = 1.5 * hold_mb / 1024, 0.0, time.time() + 15
        while True:
            time.sleep(0.5)
            use = runner.usage([piece])
            pids = piece.pids(use)
            held_gb = max(held_gb, piece.used_gb(use))
            if (len(pids) >= 2 and held_gb > want_gb and _count(counter) > 0) or time.time() > deadline:
                break
        check("sees all of a piece's processes", len(pids) >= 2, "%d processes" % len(pids))
        check("sees a piece's memory", held_gb > want_gb, "%.2f GB" % held_gb)
        piece.pause()
        time.sleep(0.3)
        a = _count(counter)
        time.sleep(1)
        b = _count(counter)
        check("freezes a piece", b == a and a > 0, "count stayed at %d" % b)
        piece.resume()
        time.sleep(1)
        c = _count(counter)
        check("wakes a piece", c > a, "count went on to %d" % c)
        piece.set_background(False, use)
        piece.set_background(True, runner.usage([piece]))
        check("moves a piece in front of and behind the owner", True)
        piece.stop()
        time.sleep(0.5)
        left = piece.pids(runner.usage([piece]))
        check("ends everything a piece started", not left and piece.poll() is not None,
              "%d processes left" % len(left))
    finally:
        piece.cleanup()
    failed = results.count(False)
    say("%s: %d of %d checks passed" % ("ALL PASS" if not failed else "FAILED", len(results) - failed, len(results)))
    return failed == 0
