"""Pieces that run inside a throwaway virtual machine: a Tart image, on a Mac.

A VM piece names an image. The Mac that takes it:

1. clones the image (an APFS copy: seconds, and nearly no disk; a remote image
   is pulled once and kept by Tart),
2. boots the clone with no window, sharing two folders with it: the job's
   project, read-only, and an empty results folder,
3. copies the project into the VM, runs the piece's command there through
   Tart's guest agent, and
4. stops and deletes the clone, whatever happened.

Nothing the command does inside reaches the Mac's own files, except what it
writes to $SPAREPOOL_OUT, which comes back to whoever sent the job.

The VM does not run in the piece's process group. Apple runs each VM in its
own com.apple.Virtualization.VirtualMachine process, started by launchd. The
box finds that process (it is the one holding the clone's disk open) and
freezes, slows and ends it along with the piece.

Apple's licence lets a Mac run at most two macOS VMs at once, for software
development and testing, on a Mac its owner owns or controls. A Mac offers a
VM only if its owner turned VMs on (`sparepool config vm_slots=1`), and never
past two running macOS VMs, counting the ones other tools started.
"""
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time

MACOS_LIMIT = 2                  # macOS VMs a Mac may run at once (Apple's licence, and Virtualization.framework)
BOOT_S = 300                     # how long a clone may take to answer through its guest agent
FIND_S = 60                      # how long to look for the VM's own process after `tart run`
PREFIX = "sparepool-"
SHARED_MAC = "/Volumes/My Shared Files"   # where a macOS guest finds the folders Tart shares
SHARED_LINUX = "/mnt/sparepool"


def tart():
    """Tart's path, or None when this Mac has none."""
    found = shutil.which("tart")
    if found:
        return found
    for path in ("/opt/homebrew/bin/tart", "/usr/local/bin/tart"):
        if os.access(path, os.X_OK):
            return path
    return None


def tart_home():
    return os.path.expanduser(os.environ.get("TART_HOME", "~/.tart"))


def _run(args, timeout=60):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def spec_of(piece):
    """The VM a piece asks for, as a dict, or None. The scheduler keeps it as JSON text."""
    vm = piece.get("vm")
    if not vm:
        return None
    return json.loads(vm) if isinstance(vm, str) else vm


def is_remote(image):
    """An image in a registry (ghcr.io/org/name:tag), which any Mac with Tart can pull."""
    return "/" in image


LINUX_WORDS = ("ubuntu", "debian", "fedora", "linux", "alpine", "arch", "rocky", "alma")


def guess_guest(image):
    """darwin or linux: what a registry image runs, from its name. Apple's two-VM limit counts only macOS."""
    name = image.lower().rsplit("/", 1)[-1]
    return "linux" if any(w in name for w in LINUX_WORDS) else "darwin"


def guest_of(piece, inventory=None):
    """The system a VM piece's guest runs: what Tart says of a local image, else what the job said."""
    spec = spec_of(piece) or {}
    image = spec.get("image", "")
    if inventory is not None and not is_remote(image) and image in inventory.images():
        return inventory.images()[image]
    return spec.get("guest") or ("darwin" if not is_remote(image) else guess_guest(image))


def clone_name(agent, piece_id):
    """The throwaway clone's name: this agent's, so it only ever sweeps its own."""
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in "%s-%s" % (agent, piece_id))
    return PREFIX + safe[:80]


# --- what this Mac has ------------------------------------------------------

class Inventory:
    """What Tart has on this Mac: images, and how many VMs run. Looked at once every few seconds."""

    def __init__(self, every_s=10.0):
        self.every_s, self._at, self._list = every_s, 0.0, []
        self._os = {}                              # VM name: "darwin" or "linux"; it never changes

    def listing(self):
        path = tart()
        if not path:
            return []
        if time.time() - self._at >= self.every_s:
            out = _run([path, "list", "--format", "json"], timeout=30)
            try:
                self._list = json.loads(out.stdout) if out.returncode == 0 else []
            except ValueError:
                self._list = []
            self._at = time.time()
        return self._list

    def os_of(self, name):
        if name not in self._os:
            out = _run([tart(), "get", name, "--format", "json"], timeout=30)
            try:
                self._os[name] = json.loads(out.stdout).get("OS", "darwin")
            except ValueError:
                return "darwin"                    # unknown: count it, the safe side of Apple's limit
        return self._os[name]

    def images(self):
        """{name: "darwin" or "linux"} for the VMs on this Mac a piece may clone."""
        return {vm["Name"]: self.os_of(vm["Name"]) for vm in self.listing()
                if vm.get("Source") == "local" and not vm["Name"].startswith(PREFIX)}

    def running(self):
        return [vm["Name"] for vm in self.listing() if vm.get("Running") and vm.get("Source") == "local"]

    def running_macos(self):
        return sum(1 for name in self.running() if self.os_of(name) == "darwin")

    def offer(self, slots, mine, mine_macos=0):
        """What to add to this Mac's offer. {} when it lends no VMs.

        `slots` is the owner's vm_slots setting; `mine` is how many VM pieces this agent holds now (running or
        waiting for their project), `mine_macos` how many of those are macOS VMs not yet booted.
        vm_slots: VM pieces it may take; macos_free: macOS VMs it may still start (Apple's limit, counting
        every macOS VM on this Mac, whoever started it); vm_images: {name: guest system} of its local VMs.
        """
        if not slots or not tart():
            return {}
        self._at = 0.0                             # always fresh: a slot is a promise
        return {"vm_slots": max(0, int(slots) - mine),
                "macos_free": max(0, MACOS_LIMIT - self.running_macos() - mine_macos),
                "vm_images": self.images()}


def sweep(agent, log=print):
    """Stop and delete clones an earlier run of this agent left behind (a crash, a power cut)."""
    path = tart()
    if not path:
        return []
    out = _run([path, "list", "--format", "json"], timeout=30)
    try:
        vms = json.loads(out.stdout) if out.returncode == 0 else []
    except ValueError:
        return []
    mine = clone_name(agent, "")
    gone = []
    for vm in vms:
        if vm["Name"].startswith(mine):
            _run([path, "stop", "--timeout", "0", vm["Name"]], timeout=60)
            _run([path, "delete", vm["Name"]], timeout=120)
            gone.append(vm["Name"])
            log("removed a VM left from an earlier run:", vm["Name"])
    return gone


# --- the VM's own process -------------------------------------------------

def vm_process(name):
    """The id of the process running this clone (it holds the clone's disk open), or None."""
    disk = os.path.join(tart_home(), "vms", name, "disk.img")
    out = _run(["lsof", "-t", disk], timeout=15)
    pids = [int(p) for p in out.stdout.split() if p.isdigit() and int(p) != os.getpid()]
    return pids[0] if pids else None


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def signal_vm(pid, sig):
    if pid:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


# --- the box: what runner.Piece holds -------------------------------------

def make_box(base_box):
    """A Box class for VM pieces, built on this system's own Box (hosts/), so freezing and priority
    reach the driver and the VM alike."""

    class Box(base_box):
        def __init__(self, info, work, out, agent, background=True, log_to=None, python=None):
            self.name = clone_name(agent, info["id"])
            spec = dict(spec_of(info), name=self.name, cmd=info["cmd"], work=work, out=out,
                        cwd=info.get("vm_cwd") or "", background=background)
            self.spec_path = os.path.join(out + ".vm.json")
            with open(self.spec_path, "w") as f:
                json.dump(spec, f)
            self.pid_path = out + ".vm.pid"
            cmd = "%s -m sparepool.vm drive %s" % (shlex.quote(python or sys.executable), shlex.quote(self.spec_path))
            env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            super().__init__(cmd, cwd=None, env=env, background=background, out=log_to)

        def vm_pid(self):
            """The VM's process, as the driver wrote it down; None once the driver has ended (the VM with it)."""
            if self.poll() is not None:
                return None
            try:
                with open(self.pid_path) as f:
                    return int(f.read().strip() or 0) or None
            except (OSError, ValueError):
                return None

        def pause(self):
            signal_vm(self.vm_pid(), signal.SIGSTOP)
            super().pause()

        def resume(self):
            signal_vm(self.vm_pid(), signal.SIGCONT)
            super().resume()

        def set_background(self, background, pids):
            pid = self.vm_pid()
            super().set_background(background, list(pids) + ([pid] if pid else []))

        def terminate(self):
            signal_vm(self.vm_pid(), signal.SIGCONT)      # a frozen VM cannot be shut down
            super().terminate()

        def kill(self):
            super().kill()
            pid = vm_process(self.name)                   # asked afresh: a written-down id may be reused by now
            if pid:                                       # the driver died before it could clean up
                signal_vm(pid, signal.SIGCONT)
                path = tart()
                if path:
                    _run([path, "stop", "--timeout", "0", self.name], timeout=60)
                if alive(pid):
                    signal_vm(pid, signal.SIGKILL)
            path = tart()
            if path:
                _run([path, "delete", self.name], timeout=120)

        def close(self):
            self.kill()
            for p in (self.spec_path, self.pid_path):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    return Box


# --- the driver: runs as the piece, on the lending Mac --------------------

def guest_script(os_name, has_work, cwd, cmd):
    """The shell script run inside the guest: find the shared folders, copy the project, run the command."""
    shared = SHARED_LINUX if os_name == "linux" else SHARED_MAC
    lines = []
    if os_name == "linux":
        lines.append("sudo mkdir -p {s} && (mountpoint -q {s} || sudo mount -t virtiofs "
                     "com.apple.virtio-fs.automount {s}) || exit 97".format(s=shared))
    lines.append('i=0; while [ ! -d "%s/out" ] && [ $i -lt 120 ]; do sleep 1; i=$((i+1)); done' % shared)
    lines.append('[ -d "%s/out" ] || { echo "sparepool: the results folder never appeared in the VM"; exit 97; }'
                 % shared)
    lines.append('export SPAREPOOL_OUT="%s/out"' % shared)
    if has_work:
        lines.append('rm -rf "$HOME/sparepool-work" && cp -R "%s/work" "$HOME/sparepool-work" || exit 97' % shared)
        lines.append('cd "$HOME/sparepool-work/%s" || exit 97' % cwd.strip("/"))
    else:
        lines.append('cd "$HOME"')
    lines.append(cmd)
    return "\n".join(lines)


def _say(*words):
    print("[sparepool vm]", *words, flush=True)


def drive(spec_path):
    """Run one VM piece from start to end. Returns the command's exit code (97: the VM itself failed)."""
    spec = json.load(open(spec_path))
    path, name = tart(), spec["name"]
    if not path:
        _say("this Mac has no Tart; install it with `brew install cirruslabs/cli/tart`")
        return 97
    running = {"proc": None}

    def stop_everything(*_):
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, stop_everything)
    try:
        args = [path, "clone", spec["image"], name] + (["--insecure"] if spec.get("insecure") else [])
        _say("cloning %s" % spec["image"])
        done = _run(args, timeout=6 * 3600)                # a remote image may need pulling first
        if done.returncode != 0:
            _say("could not clone %s: %s" % (spec["image"], (done.stderr or done.stdout).strip()[-500:]))
            return 97
        change = []
        if spec.get("cpu"):
            change += ["--cpu", str(int(spec["cpu"]))]
        if spec.get("memory_gb"):
            change += ["--memory", str(int(float(spec["memory_gb"]) * 1024))]
        if change:
            _run([path, "set", name] + change, timeout=60)
        run = [path, "run", "--no-graphics", "--no-audio", "--no-clipboard"]
        if spec.get("work"):
            run.append("--dir=work:%s:ro" % spec["work"])
        run.append("--dir=out:%s" % spec["out"])
        running["proc"] = subprocess.Popen(run + [name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           stdin=subprocess.DEVNULL)
        pid, deadline = None, time.time() + FIND_S
        while not pid and time.time() < deadline and running["proc"].poll() is None:
            time.sleep(1)
            pid = vm_process(name)
        if not pid:
            _say("the VM did not start")
            return 97
        with open(spec_path[:-len(".vm.json")] + ".vm.pid", "w") as f:
            f.write(str(pid))
        if spec.get("background"):
            subprocess.run(["/usr/sbin/taskpolicy", "-b", "-p", str(pid)], capture_output=True)
        _say("booting %s" % name)
        deadline = time.time() + BOOT_S
        while True:
            if running["proc"].poll() is not None:
                _say("the VM stopped while booting")
                return 97
            if _run([path, "exec", name, "true"], timeout=20).returncode == 0:
                break
            if time.time() > deadline:
                _say("the VM's guest agent did not answer in %d s (does the image have the Tart Guest Agent?)"
                     % BOOT_S)
                return 97
            time.sleep(3)
        os_name = Inventory().os_of(name)
        shell = "/bin/bash" if os_name == "linux" else "/bin/zsh"
        script = guest_script(os_name, bool(spec.get("work")), spec.get("cwd") or "", spec["cmd"])
        _say("running")
        return subprocess.call([path, "exec", name, shell, "-lc", script], stdin=subprocess.DEVNULL)
    finally:
        proc = running["proc"]
        _run([path, "stop", "--timeout", "10", name], timeout=60)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        _run([path, "delete", name], timeout=120)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "drive":
        try:
            sys.exit(drive(argv[1]))
        except SystemExit:
            raise
    sys.exit("usage: python -m sparepool.vm drive SPEC.json")


if __name__ == "__main__":
    main()
