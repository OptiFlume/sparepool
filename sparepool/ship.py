"""Pack a project so another Mac can run its pieces.

The pack is the project's git-tracked files as they are right now: changes
you have not committed are included, files git does not track are not. The
repository is only read, never written: no stash, no index refresh, no lock.
"""
import gzip
import hashlib
import io
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile


WINDOWS = os.name == "nt"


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
    kept = _as_git_keeps_them(top) if WINDOWS else {}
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
            if WINDOWS and entry.issym():
                entry.linkname = entry.linkname.replace("\\", "/")
            if entry.isreg() and name in kept:
                _add_as_kept(tar, entry, full, *kept[name])
            elif entry.isreg():
                with open(full, "rb") as f:
                    tar.addfile(entry, f)
            else:
                tar.addfile(entry)                                      # a symlink
    return sha256_of(path), path, "" if inside == "." else inside.replace(os.sep, "/")


def _as_git_keeps_them(top):
    """{name: (mode, whether git gives it Windows's line endings here)}. A checkout on Windows has no run bits, its
    links may be plain files, and its text may end lines in a way no Mac or Linux shell reads: git knows how they
    were. Line endings are left alone where git would leave them: a file marked -text or eol=crlf, for one."""
    always = _git(top, "config", "--default", "", "--get", "core.autocrlf").strip().lower() in (
        "true", "yes", "on", "1", "input")
    out = {}
    for line in _git(top, "ls-files", "-s", "--eol", "-z").split("\0"):
        about, _, name = line.rpartition("\t")                          # MODE SHA STAGE i/lf w/crlf attr/text=auto
        if name:
            words = about.split()
            marks = [w[5:] if w.startswith("attr/") else w for w in words[5:]]
            text = "-text" not in marks and "eol=crlf" not in marks and (always or any(marks))
            out[name] = (words[0], text and ("i/lf" in words or "i/none" in words) and ("w/crlf" in words or "w/mixed" in words))
    return out


def _add_as_kept(tar, entry, full, mode, crlf):
    with open(full, "rb") as f:
        data = f.read()
    if mode == "120000":                                                # a link, here a file that says where to
        entry.type, entry.linkname, entry.size = tarfile.SYMTYPE, data.decode("utf-8", "surrogateescape"), 0
        return tar.addfile(entry)
    data = data.replace(b"\r\n", b"\n") if crlf else data
    entry.mode, entry.size = 0o755 if mode == "100755" else 0o644, len(data)
    tar.addfile(entry, io.BytesIO(data))


def _windows_cannot_hold(name):
    """Is this no plain path on Windows? There a backslash leads to another folder, a colon to another drive or into
    a hidden part of a file, and some names are the machine's own ports. Windows must not even be asked about one:
    looking at //host/x signs the owner in to that host."""
    return any(re.search(r'[\x00-\x1f<>:"|?*\\]|^(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9\u00b9\u00b2\u00b3]) *(\.|$)',
                         part, re.I) or (part not in ("", ".", "..") and part[-1] in ". ") for part in name.split("/"))


def safe_extract(tar, folder):
    """Unpack a project pack into `folder` so that nothing lands, or points, outside it.

    Every path is resolved on disk as it is written (os.path.realpath follows the links already made,
    whatever their case or chain), so a link can only lead somewhere inside the folder, and nothing is
    ever written through a link. Files, folders and links that stay inside are kept, with their run bit;
    anything else (an absolute path, a .., a link out, a hard link, a device) refuses the whole pack.
    Raises ValueError naming the entry.
    """
    root = os.path.realpath(folder)

    def inside(path):
        return path == root or path.startswith(root + os.sep)

    def parent_of(name):
        """The real folder an entry goes in, made if missing; ValueError if it leads out."""
        cur = root
        for part in name.split("/")[:-1]:
            if part in ("", "."):
                continue
            nxt = os.path.join(cur, part)
            if not os.path.lexists(nxt):
                os.mkdir(nxt, 0o755)
            cur = os.path.realpath(nxt)
            if not inside(cur) or not os.path.isdir(cur):
                raise ValueError("the pack holds a path that leads outside its folder: %s" % name)
        return cur

    for m in tar.getmembers():
        name = m.name
        if name.startswith("/") or ".." in name.split("/"):
            raise ValueError("the pack holds a path outside its folder: %s" % name)
        if WINDOWS and (_windows_cannot_hold(name) or (m.issym() and _windows_cannot_hold(m.linkname))):
            raise ValueError("the pack holds a name that Windows cannot: %s" % name)
        if not (m.isfile() or m.isdir() or m.issym()):
            raise ValueError("the pack holds something that is not a file, a folder or a link: %s" % name)
        base = [p for p in name.split("/") if p not in ("", ".")]
        if not base:
            continue
        where = os.path.join(parent_of(name.rstrip("/")), base[-1])
        if os.path.islink(where):
            raise ValueError("the pack writes through one of its own links: %s" % name)
        if m.isdir():
            if not os.path.isdir(where):
                os.mkdir(where, 0o755)
        elif m.issym():
            if m.linkname.startswith("/") or not inside(os.path.realpath(
                    os.path.join(os.path.dirname(where), m.linkname))):
                raise ValueError("the pack holds a link that points outside its folder: %s" % name)
            if os.path.lexists(where):
                raise ValueError("the pack holds a name twice: %s" % name)
            try:
                os.symlink(m.linkname, where)
            except OSError:
                if os.name != "nt":
                    raise
                with open(where, "w", encoding="utf-8") as f:          # Windows may not let us: do as git does there
                    f.write(m.linkname)
        else:
            source = tar.extractfile(m)
            fd = os.open(where, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                         0o755 if m.mode & 0o111 else 0o644)
            with source, os.fdopen(fd, "wb") as f:
                shutil.copyfileobj(source, f)
    # A later link can change where an earlier one leads (a -> b/.., then b -> .): look at them all again.
    for here, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(here, name)
            if os.path.islink(path) and not inside(os.path.realpath(path)):
                raise ValueError("the pack holds a link that points outside its folder: %s" % path[len(root) + 1:])


RESULTS_UNPACK_MAX = 4 * 2**30        # results unpack to at most this: no gzip bombs


def extract_results(tar, folder, limit=None):
    """Unpack results, writing only plain files and folders inside `folder`: nothing absolute, no .., no links,
    no devices, no permissions from the archive. The same on every Python. Returns how many entries were left out."""
    root, skipped = os.path.realpath(folder), 0
    limit = RESULTS_UNPACK_MAX if limit is None else limit
    left = limit
    for m in tar.getmembers():
        if m.name.startswith("/") or ".." in m.name.split("/") or (WINDOWS and _windows_cannot_hold(m.name)):
            skipped += 1
            continue
        target = os.path.realpath(os.path.join(root, m.name))
        if not (m.isfile() or m.isdir()) or not target.startswith(root + os.sep):
            skipped += 1 if target != root else 0
            continue
        try:
            os.makedirs(target if m.isdir() else os.path.dirname(target), exist_ok=True)
            if m.isdir():
                continue
            if os.path.islink(target):
                os.unlink(target)
            f = open(target, "wb")
        except OSError:                    # too long a name for this machine, or one that differs only by its case
            skipped += 1
            continue
        source = tar.extractfile(m)
        with source, f:
            while True:
                chunk = source.read(1 << 20)
                if not chunk:
                    break
                left -= len(chunk)
                if left < 0:
                    raise OSError("the results unpack to more than %d MB" % (limit // 2**20))
                f.write(chunk)
    return skipped
