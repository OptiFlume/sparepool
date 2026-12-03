"""Hold one piece of work on this Mac: start it, watch it, slow it, freeze it, end it.

This first box is a plain process group. It keeps a piece from getting in the
owner's way; it does not keep a piece from reading the owner's files. That is
fine for work you wrote, on Macs you own, and for nothing else. A stronger box
(a virtual machine) would replace this file and nothing around it: the agent
only uses the methods of Piece.
"""
import os
import signal
import subprocess
import tempfile
import time

TASKPOLICY = "/usr/sbin/taskpolicy"


def group_usage():
    """Every process group on this Mac: {group id: (process ids, memory in GB)}.

    One `ps` call serves all the pieces an agent is running.
    """
    groups = {}
    out = subprocess.run(["ps", "-axo", "pid=,pgid=,rss="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        pid, pgid, rss_kb = (int(x) for x in parts)
        pids, gb = groups.get(pgid, ([], 0.0))
        groups[pgid] = (pids + [pid], gb + rss_kb / 2**20)
    return groups


class Piece:
    """One piece of work, running as its own process group."""

    def __init__(self, info, background=True):
        self.info = info                      # what the scheduler sent: id, cmd, need_gb, need_cores, ...
        self.background = background
        self.paused = False
        self.paused_s = 0.0
        self.peak_gb = 0.0                    # the most memory it was seen holding
        self._paused_at = None
        self._out = tempfile.NamedTemporaryFile(prefix="sparepool-", suffix=".out", delete=False)
        cmd = ["/bin/sh", "-c", info["cmd"]]
        if background:
            # Background priority: macOS keeps the work on the efficiency
            # cores and behind everything the owner is doing.
            cmd = [TASKPOLICY, "-b"] + cmd
        self.proc = subprocess.Popen(
            cmd, cwd=info.get("cwd") or None, stdin=subprocess.DEVNULL,
            stdout=self._out, stderr=subprocess.STDOUT,
            start_new_session=True,           # its own group, so one signal reaches all of it
        )
        self.pgid = self.proc.pid
        self.started = time.time()

    # --- watching -----------------------------------------------------

    def poll(self):
        """Exit code if it has finished, else None."""
        return self.proc.poll()

    def ran_s(self):
        """Seconds it has actually been running: time frozen does not count."""
        frozen = self.paused_s + (time.time() - self._paused_at if self._paused_at else 0.0)
        return time.time() - self.started - frozen

    def used_gb(self, usage):
        return usage.get(self.pgid, ([], 0.0))[1]

    def view(self, usage):
        """What the rules in policy.py are shown about this piece."""
        self.peak_gb = max(self.peak_gb, self.used_gb(usage))
        paused_now_s = time.time() - self._paused_at if self._paused_at else 0.0
        paused_s = self.paused_s + paused_now_s
        return {
            "id": self.info["id"], "need_gb": self.info["need_gb"], "need_cores": self.info["need_cores"],
            "used_gb": round(self.used_gb(usage), 3), "running_s": round(time.time() - self.started, 1),
            "paused": self.paused, "paused_now_s": round(paused_now_s, 1), "paused_s": round(paused_s, 1),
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

    def _signal(self, sig):
        try:
            os.killpg(self.pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def pause(self):
        """Freeze it: the processor comes back at once, the memory stays held."""
        if not self.paused:
            self._signal(signal.SIGSTOP)
            self.paused, self._paused_at = True, time.time()

    def resume(self):
        if self.paused:
            self._signal(signal.SIGCONT)
            self.paused_s += time.time() - self._paused_at
            self.paused, self._paused_at = False, None

    def set_background(self, background, usage):
        """Move a running piece behind the owner's work, or back out when they leave."""
        if background == self.background:
            return
        for pid in usage.get(self.pgid, ([], 0.0))[0]:
            subprocess.run([TASKPOLICY, "-b" if background else "-B", "-p", str(pid)],
                           capture_output=True)
        self.background = background

    def stop(self, grace_s=2.0):
        """End it and everything it started. Its memory comes back; its work is lost."""
        self._signal(signal.SIGCONT)          # a frozen process cannot hear a polite request
        self._signal(signal.SIGTERM)
        deadline = time.time() + grace_s
        while time.time() < deadline and self.proc.poll() is None:
            time.sleep(0.05)
        self._signal(signal.SIGKILL)
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def cleanup(self):
        """After it has finished or been stopped: no stragglers, no temp file."""
        self._signal(signal.SIGKILL)
        try:
            self._out.close()
            os.unlink(self._out.name)
        except OSError:
            pass
