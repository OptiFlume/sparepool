"""Pack a project so another Mac can run its pieces.

The pack is the project's git-tracked files as they are right now: changes
you have not committed are included, files git does not track are not. The
repository is only read, never written: no stash, no index refresh, no lock.
"""
import gzip
import hashlib
import os
import subprocess
import tarfile
import tempfile


def _git(cwd, *args):
    done = subprocess.run(["git", "-C", cwd] + list(args), capture_output=True)
    if done.returncode:
        raise ValueError("git %s failed in %s: %s" % (args[0], cwd, done.stderr.decode("utf-8", "replace").strip()))
    return done.stdout.decode("utf-8", "surrogateescape")


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def pack(cwd):
    """Returns (sha256, path of the pack, where `cwd` sits inside it).

    The same files give the same pack, byte for byte, so a pack the scheduler
    already holds is not sent again. The caller deletes the file when done.
    """
    top = _git(cwd, "rev-parse", "--show-toplevel").strip()
    inside = os.path.relpath(os.path.realpath(cwd), os.path.realpath(top))
    names = sorted(n for n in _git(top, "ls-files", "-z").split("\0") if n)
    try:
        stamp = int(_git(top, "log", "-1", "--format=%ct").strip())     # every file dated as the last commit
    except ValueError:
        stamp = 946684800                                               # no commit yet: 1 Jan 2000
    handle, path = tempfile.mkstemp(prefix="sparepool-", suffix=".tar.gz")
    with os.fdopen(handle, "wb") as raw, \
            gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as squeezed, \
            tarfile.open(fileobj=squeezed, mode="w") as tar:
        for name in names:
            full = os.path.join(top, name)
            if not os.path.lexists(full) or (os.path.isdir(full) and not os.path.islink(full)):
                continue                                                # deleted but not committed, or a submodule
            entry = tar.gettarinfo(full, arcname=name)
            entry.mtime, entry.uid, entry.gid, entry.uname, entry.gname = stamp, 0, 0, "", ""
            if entry.isreg():
                with open(full, "rb") as f:
                    tar.addfile(entry, f)
            else:
                tar.addfile(entry)                                      # a symlink
    return sha256_of(path), path, "" if inside == "." else inside
