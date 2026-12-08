"""Hold one piece of work on this machine: start it, watch it, slow it, freeze it, end it.

The box (hosts/) is a group of processes. It keeps a piece from getting in the
owner's way; it does not keep a piece from reading the owner's files. That is
fine for work you wrote, on machines you own, and for nothing else. A stronger
box (a separate user, a virtual machine) would replace the box and nothing
around it: the agent only uses the methods of Piece.
"""
import os
import sys
import tempfile
import time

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
    """{piece's box: (process ids, memory in GB)}. One look serves all the pieces an agent runs."""
    return need().usage([p.box for p in pieces])


class Piece:
    """One piece of work, running as its own group of processes."""

    def __init__(self, info, background=True, env=None):
        self.info = info                      # what the scheduler sent: id, cmd, need_gb, need_cores, ...
        self.background = background
        self.paused = False
        self.paused_s = 0.0
        self.peak_gb = 0.0                    # the most memory it was seen holding
        self._paused_at = None
        self._out = tempfile.NamedTemporaryFile(prefix="sparepool-", suffix=".out", delete=False)
        self.box = need().Box(info["cmd"], cwd=info.get("cwd"), env=piece_env(env),
                              background=background, out=self._out)
        self.started = time.time()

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
