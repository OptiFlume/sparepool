"""A Windows PC's sandbox, for real: run this on Windows, after `sparepool sandbox`. It is not one of the unit
tests: it needs Windows's hypervisor, QEMU and the Linux image (.github/workflows/windows-sandbox.yml)."""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from sparepool import policy, qemu, runner, sandbox        # noqa: E402

PORT = 8917
URL = "http://127.0.0.1:%d" % PORT
failed = []


def check(name, ok, detail=""):
    print("%s  %s%s" % ("PASS" if ok else "FAIL", name, "  (%s)" % detail if detail else ""), flush=True)
    if not ok:
        failed.append(name)


def sparepool(home, *args, **more):
    env = dict(os.environ, SPAREPOOL_HOME=home, PYTHONPATH=ROOT, PYTHONUNBUFFERED="1")
    return subprocess.run([sys.executable, "-m", "sparepool"] + list(args), env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=900, encoding="utf-8", errors="replace", **more)


def background(home, log, *args):
    env = dict(os.environ, SPAREPOOL_HOME=home, PYTHONPATH=ROOT, PYTHONUNBUFFERED="1")
    python = sys.executable
    if args[0] == "agent":                                       # as it runs after signing in: with no console
        python = os.path.join(os.path.dirname(python), "pythonw.exe")
    return subprocess.Popen([python, "-m", "sparepool"] + list(args), env=env, stdout=log, stderr=log,
                            stdin=subprocess.DEVNULL)


def until(what, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if what():
            return True
        time.sleep(0.5)
    return False


def windows_seen():
    """The titles of the windows on this PC's screen."""
    import ctypes
    from ctypes import wintypes
    user32, titles = ctypes.WinDLL("user32"), []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def look(window, _):
        if user32.IsWindowVisible(window):
            title = ctypes.create_unicode_buffer(300)
            user32.GetWindowTextW(window, title, 300)
            titles.append(title.value)
        return True
    user32.EnumWindows(look, 0)
    return titles


def a_piece():
    """One piece on its own: freezing it, waking it, ending it."""
    policy.reset()
    info = {"id": "1a2b3c4d-0", "cmd": "for i in $(seq 1000); do echo tick; sleep 0.2; done", "need_gb": 2,
            "need_cores": 2, "vm": sandbox.vm_for(None)}
    began = time.time()
    p = runner.Piece(info, agent="alone")
    try:
        check("a piece starts in its VM", until(lambda: "tick" in p.tail(), 300), "%.0f s" % (time.time() - began))
        held = p.used_gb(runner.usage([p]))
        check("its memory is seen", 0.1 < held < 2.6, "%.2f GB" % held)
        p.pause()
        time.sleep(1)
        before = p.tail(10**6).count("tick")
        time.sleep(3)
        check("freezing it freezes the VM", p.tail(10**6).count("tick") == before, "%d ticks" % before)
        p.resume()
        check("waking it wakes the VM", until(lambda: p.tail(10**6).count("tick") > before, 60))
        new = p.tail(10**6).count("tick") - before
        check("and nothing ran in it meanwhile", new < 8, "%d ticks at once" % new)    # 4 s of them would be 20
        folder = p.box.folder
        p.stop()
        check("ending it ends the VM", not p.pids(runner.usage([p])))
    finally:
        print(p.tail(1500))
        p.cleanup()
    check("nothing of it is left", not os.path.exists(folder))


def a_pool():
    """A pool of one PC, as its owner would use it."""
    top = tempfile.mkdtemp()
    coord, me, project = (os.path.join(top, n) for n in ("coord", "me", "project"))
    for folder in (coord, me, os.path.join(project, "tests")):
        os.makedirs(folder)
    for name, text in (("run.sh", "#!/bin/sh\necho \"on $(uname -s) as $(id -un)\"\n"),
                       ("tests/test_one.py", "def test_one():\n    assert 1 + 1 == 2\n")):
        with open(os.path.join(project, name), "w", newline="\r\n") as f:
            f.write(text)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com"] + list(args), cwd=project, check=True,
                       capture_output=True)
    git("init", "-q")
    git("config", "core.autocrlf", "true")
    git("add", "-A")
    git("update-index", "--chmod=+x", "run.sh")
    git("commit", "-qm", "x")
    log = open(os.path.join(top, "log"), "w+")
    running = [background(coord, log, "serve", "--hosted", "--plain", "--port", str(PORT))]
    try:
        def up():
            try:
                return urllib.request.urlopen(URL, timeout=3).status == 200
            except OSError:
                return False
        until(up, 60)
        print(sparepool(me, "create", "trial", "--at", URL, "--name-here", "this-pc", "--no-login").returncode)
        print(sparepool(me, "lend").stdout)
        running.append(background(me, log, "agent"))
        before, seen = set(windows_seen()), []
        control = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
                                   creationflags=subprocess.CREATE_NEW_CONSOLE)       # one that is meant to be seen
        visible = until(lambda: set(windows_seen()) - before, 15)
        control.kill()
        control.wait()
        until(lambda: not set(windows_seen()) - before, 15)
        watching = threading.Thread(target=lambda: until(lambda: seen.extend(windows_seen()) or over.is_set(), 600))
        over = threading.Event()
        watching.start()
        done = sparepool(me, "run", "./run.sh; nproc; free -m | head -2; ls /mnt", cwd=project)
        over.set()
        watching.join()
        print(done.stdout)
        opened = sorted(set(seen) - before)
        if visible:
            check("no window opens on the owner's screen", not opened, str(opened))
        else:
            print("SKIP  no window opens on the owner's screen  (this machine shows none at all)")
        check("a run goes in a Linux VM on this PC", done.returncode == 0 and "on Linux as ubuntu" in done.stdout)
        done = sparepool(me, "run", "curl -sI https://example.com | head -1; sudo -n true && echo may; exit 9", cwd=project)
        print(done.stdout)
        check("its exit code comes back", done.returncode == 9, str(done.returncode))
        check("it reaches the internet, and may install things", "200" in done.stdout and "may" in done.stdout)
        out = os.path.join(top, "out")
        done = sparepool(me, "submit", "--wait", "--results", out, "--cmd",
                         "echo fine > $SPAREPOOL_OUT/report.txt; touch $SPAREPOOL_OUT/a:b", cwd=project)
        got = [os.path.join(d, f) for d, _, fs in os.walk(out) for f in fs]
        check("results come back, whatever they are called", done.returncode == 0 and "left out 1" in done.stdout
              and [os.path.basename(f) for f in got] == ["report.txt"], done.stdout.strip()[-300:])
        done = sparepool(me, "test", cwd=project)
        print(done.stdout)
        check("a test suite passes", done.returncode == 0)
        with open(os.path.join(project, "tests", "test_bad.py"), "w") as f:
            f.write("def test_bad():\n    assert 1 == 2\n")
        git("add", "-A")
        done = sparepool(me, "test", cwd=project)
        check("and a failing one fails", done.returncode == 1 and "test_bad" in done.stdout, done.stdout.strip()[-300:])
        left = os.path.join(qemu.home(), "run")
        check("no VM is left", until(lambda: not os.listdir(left), 30), str(os.listdir(left)))
        sparepool(me, "config", "act_as_mac=1")
        done = sparepool(me, "submit", "--cmd", "true", cwd=project)
        check("a PC that acts as a Mac waits for one", "no Mac is lending" in done.stdout, done.stdout.strip()[-200:])
    finally:
        for p in running[::-1]:
            p.kill()
            p.wait()
        log.seek(0)
        print("--- log\n" + log.read()[-4000:])
        log.close()
        shutil.rmtree(top, ignore_errors=True)


if __name__ == "__main__":
    check("the sandbox is ready", bool(qemu.ready()), "%s, processor %s" % (
        qemu.ready(), qemu._read((qemu.ready() or "")[:-6] + ".cpu").decode()))
    if not failed:
        a_piece()
        a_pool()
    print("FAILED: " + ", ".join(failed) if failed else "ALL PASS")
    sys.exit(1 if failed else 0)
