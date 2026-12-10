"""Install sparepool for this user, or update it: one command, no administrator, nothing but Python.

On a Mac (Python 3.9 or later, which macOS has):

    curl -fsSL https://raw.githubusercontent.com/OptiFlume/sparepool/main/install.py | python3 -

On Windows, in PowerShell (Python 3.9 or later from python.org):

    irm https://raw.githubusercontent.com/OptiFlume/sparepool/main/install.py | py -

It puts the code in a folder of this user's (~/.local/share/sparepool on a Mac,
%LOCALAPPDATA%\\sparepool on Windows), a `sparepool` command beside it, and that
command's folder on this user's PATH. On a machine in no pool yet, run in a terminal, it then signs you
in (`sparepool login`). Run it again to update; a machine that already starts sparepool at login is moved
onto the new code and restarted.

SPAREPOOL_REF=v0.2.0 picks a release or branch (default: the latest release).

Anything after `python3 -` is a sparepool command run once it is installed, so
one line brings a Mac into a pool and lends it:

    curl -fsSL .../install.py | python3 - join CODE --lend
"""
import json
import os
import shlex
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

REPO = "OptiFlume/sparepool"
MARK = "# added by sparepool's installer"
MAC_CERTS = "/etc/ssl/cert.pem"
LAUNCHER = "run_sparepool.py"


def web_context():
    """Python's own store of certificate authorities, or the Mac's when Python came with none
    (Python from python.org, until its "Install Certificates" step is run)."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if sys.platform == "darwin" and not ctx.cert_store_stats()["x509_ca"] and os.path.exists(MAC_CERTS):
        ctx.load_verify_locations(MAC_CERTS)
    return ctx


def places():
    """(folder for the code, folder for the command)."""
    if sys.platform == "win32":
        base = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"), "sparepool")
        return os.path.join(base, "code"), os.path.join(base, "bin")
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(data, "sparepool", "code"), os.path.expanduser("~/.local/bin")


def latest_release(open_url=urllib.request.urlopen):
    """The latest release's tag. Never a branch: unreleased code is installed only when asked for by name.

    GitHub's API first; it allows 60 unauthenticated requests an hour from one address, so when it
    refuses, the release page's redirect (github.com/.../releases/latest -> .../releases/tag/vX.Y.Z).
    """
    why = None
    try:
        with open_url("https://api.github.com/repos/%s/releases/latest" % REPO, timeout=30) as r:
            tag = json.load(r)["tag_name"]
        if is_tag(tag):
            return tag
    except (OSError, ValueError, KeyError, TypeError) as e:
        why = e
    try:
        with open_url("https://github.com/%s/releases/latest" % REPO, timeout=30) as r:
            tag = r.geturl().rstrip("/").rsplit("/releases/tag/", 1)[-1]
        if is_tag(tag):
            return tag
    except (OSError, ValueError) as e:
        why = e
    if "CERTIFICATE_VERIFY_FAILED" in str(why):
        raise SystemExit(certificate_advice(why))
    raise SystemExit("Could not find sparepool's latest release on GitHub (%s). Try again later, or name one: "
                     "SPAREPOOL_REF=v0.3.0 (see https://github.com/%s/releases)."
                     % (why or "it named no release", REPO))


def certificate_advice(why):
    if sys.platform == "darwin" and not ssl.create_default_context().cert_store_stats()["x509_ca"] \
            and not os.path.exists(MAC_CERTS):
        return ("This Python (%s) cannot check GitHub's certificate: it has no certificate authorities. "
                "Run its \"Install Certificates\" step, or use /usr/bin/python3. (%s)" % (sys.executable, why))
    return ("This Python (%s) could not check GitHub's certificate. A network that inspects encrypted traffic, "
            "or a clock that is far off, does this. (%s)" % (sys.executable, why))


def is_tag(name):
    """A release tag such as v0.2.0: never a branch name, a path or a URL."""
    return isinstance(name, str) and len(name) < 40 and name.startswith("v") and \
        name[1:2].isdigit() and all(c.isalnum() or c in ".-" for c in name)


def fetch(ref, into):
    """Download one release or branch and unpack its `sparepool` package into `into`."""
    url = "https://github.com/%s/archive/%s.tar.gz" % (REPO, ref)
    pack = os.path.join(into, "pack.tar.gz")
    try:
        with urllib.request.urlopen(url, timeout=120) as r, open(pack, "wb") as f:
            shutil.copyfileobj(r, f)
    except OSError as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            raise SystemExit(certificate_advice(e))
        raise SystemExit("Could not download sparepool %s from GitHub (%s). Try again later." % (ref, e))
    return unpack(pack, into)


def unpack(pack, into):
    """Only plain files and folders under TOP/sparepool/, and nothing that climbs out. Returns the package's folder."""
    out = os.path.join(into, "unpacked")
    with tarfile.open(pack) as tar:
        for m in tar.getmembers():
            parts = m.name.split("/")
            if len(parts) < 3 or parts[1] != "sparepool" or ".." in parts or m.name.startswith("/"):
                continue
            if not (m.isfile() or m.isdir()):
                continue
            target = os.path.join(out, *parts[1:])
            if m.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with tar.extractfile(m) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    package = os.path.join(out, "sparepool")
    if not os.path.exists(os.path.join(package, "__main__.py")):
        raise SystemExit("The download held no sparepool package; try again, or name SPAREPOOL_REF.")
    return package


def put_in_place(package, code):
    """The new code replaces the old in one step: a running agent never sees half of each."""
    staged = code + ".new"
    shutil.rmtree(staged, ignore_errors=True)
    shutil.copytree(package, os.path.join(staged, "sparepool"),
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if os.path.exists(code):
        os.replace(code, code + ".old")
    os.replace(staged, code)
    shutil.rmtree(code + ".old", ignore_errors=True)


def write_command(code, bin_dir):
    """The `sparepool` command. It runs a small file inside the code folder, not `python -m sparepool`:
    `-m` looks in the folder it is started from first, so in a copy of sparepool's source it would run that."""
    with open(os.path.join(code, LAUNCHER), "w") as f:
        f.write("import sys\n\nfrom sparepool.cli import main\n\nsys.exit(main())\n")
    launcher = os.path.join(code, LAUNCHER)
    os.makedirs(bin_dir, exist_ok=True)
    if sys.platform == "win32":
        path = os.path.join(bin_dir, "sparepool.cmd")
        body = '@echo off\r\n"%s" "%s" %%*\r\n' % (sys.executable, launcher)
    else:
        path = os.path.join(bin_dir, "sparepool")
        body = '#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, launcher)
    with open(path, "w", newline="") as f:
        f.write(body)
    os.chmod(path, 0o755)
    return path


def in_this_window(bin_dir):
    """Whether the window the installer runs in already finds commands in this folder."""
    here = [os.path.normcase(os.path.normpath(p)) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    return os.path.normcase(os.path.normpath(bin_dir)) in here


def how_to_type(command, bin_dir):
    """What to type for `sparepool` in this window: a changed PATH reaches only new windows."""
    if in_this_window(bin_dir):
        return "sparepool"
    if sys.platform == "win32":
        return '& "%s"' % command
    home = os.path.expanduser("~")
    if command.startswith(home + os.sep) and shlex.quote(command) == command:
        return "~" + command[len(home):]
    return shlex.quote(command)


def saved_pool():
    """The pool this machine already has written down, or None."""
    home = os.path.expanduser(os.environ.get("SPAREPOOL_HOME", "~/.sparepool"))
    try:
        with open(os.path.join(home, "join.json")) as f:
            return json.load(f).get("scheduler")
    except (OSError, ValueError, AttributeError):
        return None


def then_run(asked, pool, in_a_terminal):
    """The sparepool command to run once installed: the one asked for; otherwise, on a machine in no pool
    with a person watching, sign in."""
    if asked:
        return asked
    if pool is None and in_a_terminal:
        return ["login"]
    return None


def keyboard():
    """`curl ... | python3 -` takes up the standard input; a command that asks something reads the terminal."""
    if sys.platform == "win32" or sys.stdin is None or sys.stdin.isatty() or not sys.stdout.isatty():
        return None
    try:
        return open("/dev/tty")
    except OSError:
        return None


def on_path(bin_dir):
    """Put the command's folder on this user's PATH for new terminals. Returns what was changed, or None."""
    if in_this_window(bin_dir) or os.environ.get("SPAREPOOL_NO_PATH"):
        return None
    if sys.platform == "win32":
        return _windows_path(bin_dir)
    shell = os.path.basename(os.environ.get("SHELL", ""))
    profile = {"zsh": "~/.zprofile", "bash": "~/.bash_profile" if sys.platform == "darwin" else "~/.bashrc"}.get(shell)
    if not profile:
        return None
    profile = os.path.expanduser(profile)
    if os.path.exists(profile) and MARK in open(profile).read():
        return None
    with open(profile, "a") as f:
        f.write('\nexport PATH="%s:$PATH"  %s\n' % (bin_dir, MARK))
    return profile


def _windows_path(bin_dir):
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        if bin_dir.lower() in [p.lower() for p in value.split(";")]:
            return None
        winreg.SetValueEx(key, "Path", 0, kind, (value.rstrip(";") + ";" if value else "") + bin_dir)
    result = ctypes.c_ulong()                 # tell Explorer, so new terminals see it without signing out
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(result))
    return "this user's PATH"


def move_login_item(code):
    """A machine that starts sparepool at login: point it at the new code and start it again."""
    home = os.path.expanduser(os.environ.get("SPAREPOOL_HOME", "~/.sparepool"))
    if not os.path.exists(os.path.join(home, "join.json")) or os.environ.get("SPAREPOOL_NO_LOGIN"):
        return None
    script = ("import sys; from sparepool import login; path, _ = login.plan(sys.argv[1]); import os\n"
              "if os.path.exists(path): login.remove(sys.argv[1]); print(login.install(sys.argv[1]))")
    done = subprocess.run([sys.executable, "-c", script, home], env=dict(os.environ, PYTHONPATH=code),
                          capture_output=True, text=True, cwd=code)
    return done.stdout.strip() or None


def move_scheduler(code):
    """A Mac that runs the scheduler at login: start it again on the new code, with the same arguments."""
    home = os.path.expanduser(os.environ.get("SPAREPOOL_HOME", "~/.sparepool"))
    script = ("import plistlib, sys, os; from sparepool import login\n"
              "path, _ = login.scheduler_plan(sys.argv[1], [])\n"
              "if os.path.exists(path):\n"
              "    args = plistlib.load(open(path, 'rb'))['ProgramArguments']\n"
              "    print(login.install_scheduler(sys.argv[1], args[args.index('serve') + 1:]))")
    if sys.platform != "darwin" or os.environ.get("SPAREPOOL_NO_LOGIN"):
        return None
    done = subprocess.run([sys.executable, "-c", script, home], env=dict(os.environ, PYTHONPATH=code),
                          capture_output=True, text=True, cwd=code)
    return done.stdout.strip() or None


def main():
    if sys.version_info < (3, 9):
        raise SystemExit("sparepool needs Python 3.9 or later; this is %s." % sys.version.split()[0])
    code, bin_dir = places()
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=web_context())))
    with tempfile.TemporaryDirectory() as tmp:
        source = os.environ.get("SPAREPOOL_FROM")            # a checkout or a pack on disk, for tests
        if source and os.path.isdir(source):
            package = os.path.join(source, "sparepool")
        elif source:
            package = unpack(source, tmp)
        else:
            ref = os.environ.get("SPAREPOOL_REF") or latest_release()
            print("Downloading sparepool %s ..." % ref, flush=True)
            package = fetch(ref, tmp)
        put_in_place(package, code)
    command = write_command(code, bin_dir)
    version = subprocess.run([command, "--version"], capture_output=True, text=True).stdout.strip()
    print("Installed %s: %s" % (version or "sparepool", command))
    changed = on_path(bin_dir)
    if changed:
        print("Added %s to PATH in %s: new windows know `sparepool`." % (bin_dir, changed))
    typed = how_to_type(command, bin_dir)
    if typed != "sparepool":
        print("In this window, type %s for `sparepool`." % typed)
    moved = move_login_item(code)
    if moved:
        print("The agent that starts at login now runs this copy, and was restarted (%s)." % moved)
    if move_scheduler(code):
        print("The scheduler that starts at login now runs this copy, and was restarted.")
    pool = saved_pool()
    run = then_run(sys.argv[1:], pool, sys.stdout.isatty())  # `python3 - join CODE --lend`: do it now
    if run:
        print("$ sparepool " + " ".join(run), flush=True)
        try:
            return subprocess.call([command] + run, stdin=keyboard())
        except KeyboardInterrupt:
            return 1                                          # the command has said what it did
    if pool:
        print("This machine already has a pool saved (%s), so installing does not sign you in.\n"
              "To connect it to your account instead: %s login --replace" % (pool, typed))
    else:
        print("Next: %s login (sign in on sparepool.dev), or %s join CODE with a code you were given."
              % (typed, typed))


if __name__ == "__main__":
    sys.exit(main())
