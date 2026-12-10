"""Hold one piece of work on this machine: start it, watch it, slow it, freeze it, end it.

The box (hosts/) is a group of processes. It keeps a piece from getting in the
owner's way; it does not keep a piece from reading the owner's files. That is
fine for work you wrote, on machines you own, and for nothing else. A piece
that names a VM image runs in a throwaway virtual machine instead (vm.py):
its box replaces this one and nothing around it changes.
"""
import gzip
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

from . import vm
from .hosts import need


def piece_env(env=None, system=None, folder=None):
    """The environment a piece runs in: this process's, plus `env`.

    On Windows, `python3` in a piece runs the agent's own Python, as it does
    on a Mac, so one command works on both. (Windows has no python3 of its
    own; the name opens the Microsoft Store.)
    """
    system = system or sys.platform
    if system != "win32":
        return dict(os.environ, **env) if env else None
    folder = folder or os.path.join(tempfile.gettempdir(), "sparepool-python")
    shim = os.path.join(folder, "python3.cmd")
    body = '@"%s" %%*\r\n' % sys.executable
    try:
        if not os.path.exists(shim) or open(shim).read() != body:
            os.makedirs(folder, exist_ok=True)
            with open(shim, "w", newline="") as f:
                f.write(body)
    except OSError:
        return dict(os.environ, **env) if env else None    # without the shortcut, python3 is the user's own
    out = dict(os.environ, **(env or {}))
    out["PATH"] = folder + os.pathsep + out.get("PATH", "")
    return out


def usage(pieces):
    """{piece's box: (process ids, memory in GB)}. One look serves all the pieces an agent runs.

    A VM piece's memory is mostly its VM's, which runs in a process of its own (see vm.py): it is added in.
    """
    out = need().usage([p.box for p in pieces])
    vms = {p.box: p.box.vm_pid() for p in pieces if p.is_vm()}
    vms = {box: pid for box, pid in vms.items() if pid}
    if vms:
        listing = subprocess.run(["ps", "-o", "pid=,rss=", "-p", ",".join(str(pid) for pid in vms.values())],
                                 capture_output=True, text=True).stdout
        rss = {int(a): int(b) / 2**20 for a, b in (line.split() for line in listing.splitlines() if line.strip())}
        for box, pid in vms.items():
            pids, gb = out.get(box, ([], 0.0))
            out[box] = (pids, gb + rss.get(pid, 0.0))
    return out


class Piece:
    """One piece of work, running as its own group of processes."""

    def __init__(self, info, background=True, env=None, agent="agent"):
        self.info = info                      # what the scheduler sent: id, cmd, need_gb, need_cores, ...
        self.background = background
        self.paused = False
        self.paused_s = 0.0
        self.peak_gb = 0.0                    # the most memory it was seen holding
        self._paused_at = None
        self._out = tempfile.NamedTemporaryFile(prefix="sparepool-", suffix=".out", delete=False)
        # What the piece writes here goes back to whoever sent the job (`sparepool results JOB`).
        self.results = tempfile.mkdtemp(prefix="sparepool-results-")
        if self.is_vm():
            spec = dict(vm.spec_of(info))
            # The VM is exactly as big as what this Mac agreed to: the piece's need, never more.
            if info.get("need_gb"):
                spec["memory_gb"] = info["need_gb"]
            if info.get("need_cores"):
                spec["cpu"] = info["need_cores"]
            if info.get("isolate"):               # others' work: off this home's network, Linux only if so set
                spec["isolate"] = True
                spec.pop("insecure", None)
                spec["linux_only"] = bool(info.get("linux_only"))
            self.box = vm.here().make_box(need().Box)(info, spec, work=info.get("work"), out=self.results,
                                               agent=agent, background=background, log_to=self._out)
        else:
            self.box = need().Box(info["cmd"], cwd=info.get("cwd"),
                                  env=piece_env(dict(env or {}, SPAREPOOL_OUT=self.results)),
                                  background=background, out=self._out)
        self.started = time.time()

    def is_vm(self):
        return bool(self.info.get("vm"))

    def guest(self):
        return vm.guest_of(self.info) if self.is_vm() else None

    def results_bytes(self):
        """What the piece has written to its results folder so far."""
        total = 0
        for here, _, files in os.walk(self.results):
            for name in files:
                try:
                    total += os.lstat(os.path.join(here, name)).st_size
                except OSError:
                    pass
        return total

    def has_results(self):
        try:
            return bool(os.listdir(self.results))
        except OSError:
            return False

    def pack_results(self, limit_bytes):
        """The results folder as a tar.gz: (path, bytes), (None, 0) when it is empty, or (None, why) when too big.
        The size is counted before anything is packed: a piece that wrote gigabytes costs no packing."""
        if not self.has_results():
            return None, 0
        size = 0
        for folder, _, files in os.walk(self.results):
            for name in files:
                try:
                    size += os.lstat(os.path.join(folder, name)).st_size
                except OSError:
                    pass
        if size > limit_bytes:
            return None, "it wrote %.0f MB of results, over this Mac's limit of %.0f MB (results_mb)" % (
                size / 2**20, limit_bytes / 2**20)
        fd, path = tempfile.mkstemp(prefix="sparepool-results-", suffix=".tar.gz")
        os.close(fd)
        ready_made = self.box.results_tar() if hasattr(self.box, "results_tar") else ""
        try:
            if os.path.exists(ready_made):
                with open(ready_made, "rb") as f, gzip.open(path, "wb") as squeezed:
                    shutil.copyfileobj(f, squeezed)
                return path, os.path.getsize(path)
            with tarfile.open(path, "w:gz") as tar:
                for name in sorted(os.listdir(self.results)):
                    tar.add(os.path.join(self.results, name), arcname=name)
        except BaseException:
            os.unlink(path)
            raise
        return path, os.path.getsize(path)

    # --- watching -----------------------------------------------------

    def poll(self):
        """Exit code if it has finished, else None."""
        return self.box.poll()

    def ran_s(self):
        """Seconds it has actually been running: time frozen does not count."""
        frozen = self.paused_s + (time.time() - self._paused_at if self._paused_at else 0.0)
        return time.time() - self.started - frozen

    def pids(self, usage):
        return usage.get(self.box, ([], 0.0))[0]

    def used_gb(self, usage):
        return usage.get(self.box, ([], 0.0))[1]

    def view(self, usage):
        """What the rules in policy.py are shown about this piece."""
        self.peak_gb = max(self.peak_gb, self.used_gb(usage))
        paused_now_s = time.time() - self._paused_at if self._paused_at else 0.0
        paused_s = self.paused_s + paused_now_s
        return {
            "id": self.info["id"], "need_gb": self.info["need_gb"], "need_cores": self.info["need_cores"],
            "used_gb": round(self.used_gb(usage), 3), "running_s": round(time.time() - self.started, 1),
            "paused": self.paused, "paused_now_s": round(paused_now_s, 1), "paused_s": round(paused_s, 1),
            "full_speed": bool(self.info.get("full_speed")),
        }

    def tail(self, limit=4000):
        """The end of what the piece printed."""
        try:
            with open(self._out.name, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - limit))
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""

    # --- giving room back ---------------------------------------------

    def pause(self):
        """Freeze it: the processor comes back at once, the memory stays held."""
        if not self.paused:
            self.box.pause()
            self.paused, self._paused_at = True, time.time()

    def resume(self):
        if self.paused:
            self.box.resume()
            self.paused_s += time.time() - self._paused_at
            self.paused, self._paused_at = False, None

    def set_background(self, background, usage):
        """Move a running piece behind the owner's work, or back out when they leave."""
        if background == self.background:
            return
        self.box.set_background(background, self.pids(usage))
        self.background = background

    def stop(self, grace_s=2.0):
        """End it and everything it started. Its memory comes back; its work is lost."""
        self.box.terminate()
        deadline = time.time() + grace_s
        while time.time() < deadline and self.box.poll() is None:
            time.sleep(0.05)
        self.box.kill()
        self.box.wait(5)

    def cleanup(self):
        """After it has finished or been stopped: no stragglers, no temp file."""
        self.box.close()
        try:
            self._out.close()
            os.unlink(self._out.name)
        except OSError:
            pass
        shutil.rmtree(self.results, ignore_errors=True)
