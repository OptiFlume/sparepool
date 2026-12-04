"""Start the agent when the owner logs in, and stop it for good when they leave the pool.

macOS: a LaunchAgent in the owner's own Library (no administrator rights).
Windows: a small file in the owner's Startup folder (no administrator rights).
Either way it runs as the owner, and `sparepool leave` takes it away again.
"""
import os
import plistlib
import signal
import subprocess
import sys

LABEL = "com.sparepool.agent"


def code_dir():
    """The folder that holds the sparepool package, so `-m sparepool` finds it from anywhere."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _windowless(python):
    """pythonw.exe beside python.exe: Windows opens no console window for it."""
    folder, name = os.path.split(python)
    quiet = os.path.join(folder, name.lower().replace("python.exe", "pythonw.exe"))
    return quiet if os.path.exists(quiet) else python


def plan(home, system=None, python=None, user_home=None):
    """(path, contents) of the login item for this system. Writes nothing."""
    system = system or sys.platform
    python = python or sys.executable
    user_home = user_home or os.path.expanduser("~")
    log = os.path.join(home, "agent.log")
    if system == "darwin":
        path = os.path.join(user_home, "Library", "LaunchAgents", LABEL + ".plist")
        body = plistlib.dumps({
            "Label": LABEL,
            "ProgramArguments": [python, "-m", "sparepool", "agent", "--log", log],
            "EnvironmentVariables": {"PYTHONPATH": code_dir(), "SPAREPOOL_HOME": home},
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},       # started again if it crashes, not if it was stopped
            "ThrottleInterval": 30,
            "StandardErrorPath": log,
        }).decode()
        return path, body
    if system == "win32":
        appdata = os.environ.get("APPDATA") or os.path.join(user_home, "AppData", "Roaming")
        path = os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "sparepool-agent.cmd")
        body = "\r\n".join([
            "@echo off",
            'set "PYTHONPATH=%s"' % code_dir(),
            'set "SPAREPOOL_HOME=%s"' % home,
            'start "" "%s" -m sparepool agent --log "%s"' % (_windowless(python), log),
            ""])
        return path, body
    raise SystemExit("Starting at login is set up for macOS and Windows only.")


def install(home):
    """Write the login item and start the agent now. Returns the login item's path."""
    path, body = plan(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        f.write(body)
    if sys.platform == "darwin":
        domain = "gui/%d" % os.getuid()
        subprocess.run(["launchctl", "bootout", domain, path], capture_output=True)    # an older copy, if any
        done = subprocess.run(["launchctl", "bootstrap", domain, path], capture_output=True, text=True)
        if done.returncode != 0:
            raise SystemExit("macOS would not start the agent: %s" % done.stderr.strip())
    else:
        env = dict(os.environ, PYTHONPATH=code_dir(), SPAREPOOL_HOME=home)
        subprocess.Popen([_windowless(sys.executable), "-m", "sparepool", "agent", "--log",
                          os.path.join(home, "agent.log")], env=env, creationflags=0x00000008)  # DETACHED_PROCESS
    return path


def remove(home):
    """Take the login item away and stop the running agent. Returns what was removed, or None."""
    path, _ = plan(home)
    if sys.platform == "darwin" and os.path.exists(path):
        subprocess.run(["launchctl", "bootout", "gui/%d" % os.getuid(), path], capture_output=True)
    stop_running(home)
    if os.path.exists(path):
        os.unlink(path)
        return path
    return None


def stop_running(home):
    """Stop an agent started by hand or at login, from the process id it wrote down."""
    pid_file = os.path.join(home, "agent.pid")
    try:
        pid = int(open(pid_file).read().strip())
        os.kill(pid, signal.SIGTERM)          # on Windows this ends it; its pieces end with their Job Objects
    except (OSError, ValueError):
        pass
