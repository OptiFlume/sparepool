"""Copies of shipped projects on this Mac.

A job may come with a pack of its project's files (see ship.py). Each Mac
that runs its pieces fetches the pack once, unpacks it into its own folder,
runs the job's setup command there once, and then runs pieces in it. The
owner's own checkout is never touched, on this Mac or any other.
"""
import os
import re
import shutil
import tarfile
import tempfile
import threading

from . import ship

READY = ".sparepool-ready"
PACK = "pack.tar.gz"


def is_sha(name):
    """A project pack's name: its sha256, 64 lowercase hex digits."""
    return isinstance(name, str) and re.fullmatch(r"[0-9a-f]{64}", name) is not None


class Workspaces:
    """`unpack=False` keeps each project as the pack itself, for a Windows PC's sandbox to unpack (qemu.py): a file
    its sender named is then never made on the PC."""

    def __init__(self, home, client, keep=5, unpack=True):
        self.home, self.unpack = home, unpack
        self.root = os.path.join(home, "work" if unpack else "packs")
        self.cache = os.path.join(home, "cache")      # survives from pack to pack: setups keep heavy things here
        self.client, self.keep = client, keep
        self._busy = {}                               # sha -> "fetching" or ("broken", why)
        self._lock = threading.Lock()

    def path(self, sha):
        if not is_sha(sha):                           # a name from the scheduler must never lead out of root
            raise ValueError("a project pack is named by its sha256, not %r" % (sha,))
        return os.path.join(self.root, sha[:16])

    def env(self):
        """Extra environment for setups and pieces that run in a workspace."""
        return {"SPAREPOOL_CACHE": self.cache}

    def packed(self):
        """Another place for the same scheduler's projects, which keeps them packed."""
        return Workspaces(self.home, self.client, self.keep, unpack=False)

    def state(self, sha):
        """"missing", "fetching", "fetched" (unpacked, setup not done), "ready", or ("broken", why)."""
        with self._lock:
            if sha in self._busy:
                return self._busy[sha]
        if os.path.exists(os.path.join(self.path(sha), READY)):
            return "ready"
        return "fetched" if os.path.isdir(self.path(sha)) else "missing"

    def fetch(self, sha):
        """Start fetching a pack in the background, so the agent keeps watching the Mac meanwhile."""
        with self._lock:
            if sha in self._busy or os.path.isdir(self.path(sha)):
                return
            self._busy[sha] = "fetching"
        threading.Thread(target=self._fetch, args=(sha,), daemon=True).start()

    def _fetch(self, sha):
        tar_path = folder = None
        try:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            os.makedirs(self.cache, mode=0o700, exist_ok=True)
            handle, tar_path = tempfile.mkstemp(dir=self.root, suffix=".tar.gz")
            os.close(handle)
            self.client.get_bundle(sha, tar_path)
            if ship.sha256_of(tar_path) != sha:
                raise ValueError("the pack that arrived is not the one that was sent")
            folder = tempfile.mkdtemp(dir=self.root)
            if self.unpack:
                with tarfile.open(tar_path) as tar:
                    ship.safe_extract(tar, folder)
            else:
                os.replace(tar_path, os.path.join(folder, PACK))
            os.rename(folder, self.path(sha))
            self._prune(keep=sha)
            with self._lock:
                del self._busy[sha]
        except Exception as e:
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
            self.mark_broken(sha, "could not fetch the project: %r" % (e,))
        finally:
            if tar_path and os.path.exists(tar_path):
                os.unlink(tar_path)

    def mark_ready(self, sha):
        with open(os.path.join(self.path(sha), READY), "w") as f:
            f.write("setup done\n")

    def mark_broken(self, sha, why):
        with self._lock:
            self._busy[sha] = ("broken", why)

    def _prune(self, keep):
        """Keep the newest few workspaces; a pack is fetched again if it is ever needed."""
        folders = [os.path.join(self.root, n) for n in os.listdir(self.root)]
        folders = sorted((f for f in folders if os.path.isdir(f)), key=os.path.getmtime, reverse=True)
        for old in folders[self.keep:]:
            if old != self.path(keep):
                shutil.rmtree(old, ignore_errors=True)
