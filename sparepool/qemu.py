"""Pieces that run inside a throwaway Linux virtual machine on a Windows PC, through QEMU.

What vm.py is for a Mac and Tart, this is for a PC. It offers one sandbox, the usual Linux one, made by
`sparepool sandbox`: Ubuntu's own cloud image, with pytest put in it and a small service that runs a piece.

A PC that takes a VM piece:

1. makes a disk for it whose unchanged parts are read from the ready-made one (at once, and nearly no space),
2. boots it with no window, on Windows's own hypervisor, with two more disks: one, read-only, holds the piece's
   command and its project; the other, empty, is where its results go,
3. passes on what the piece prints, and its exit code, through two one-way ports, and
4. ends the VM and deletes its disks, whatever happened.

Nothing on the PC is shared with the VM: no folder, no key, no way in. It can use the PC's network, though, and
so reach a program listening on the PC itself. So a PC runs no strangers' work (`--strangers`).

QEMU runs as one of the piece's own processes, inside its Job Object (hosts/windows.py), so freezing, slowing,
measuring and ending the piece reach the VM with no more said.
"""
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

from . import policy, sandbox, ship, vm
from .workspace import PACK

IMAGE_FROM = "https://cloud-images.ubuntu.com/releases/noble/release/"
IMAGE = "ubuntu-24.04-server-cloudimg-amd64.img"
DISK = "20G"                     # the most a VM's disk may grow to
BOOT_S = 300                     # how long a VM may take to start the piece
MAKE_S = 1800                    # and how long making the ready-made one may take
OFF_S = 30                       # how long a VM may take to switch itself off once its piece has ended
CPUS = ("host", "max", "Nehalem")   # the processor the VM sees: the first of these that boots here is kept
TICK_S = 0.2
ROOM_GB = 10                     # the free disk space without which this PC offers no VMs


# --- what this PC has --------------------------------------------------------

def _tool(name):
    found = shutil.which(name)
    if found:
        return found
    path = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "qemu", name + ".exe")
    return path if os.path.exists(path) else None


def qemu():
    """QEMU's path, or None when this PC has none."""
    return _tool("qemu-system-x86_64")


def hypervisor():
    """Is the Windows Hypervisor Platform switched on? Without it a VM is far too slow to be of use."""
    try:
        import ctypes
        present, size = ctypes.c_uint32(0), ctypes.c_uint32(0)
        ask = ctypes.WinDLL("WinHvPlatform.dll").WHvGetCapability
        return ask(0, ctypes.byref(present), 4, ctypes.byref(size)) == 0 and present.value != 0   # 0: is it present?
    except (ImportError, AttributeError, OSError):
        return False


def home():
    """Where this PC keeps the ready-made VM, and the disks of those that run."""
    return os.environ.get("SPAREPOOL_VM_HOME") or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "sparepool", "vm")


def ready_name():
    """The ready-made VM's name. It changes with the image or the recipe, so an old one is never taken for new."""
    recipe = IMAGE_FROM + IMAGE + first_boot()
    return "sparepool-ready-" + hashlib.sha256(recipe.encode()).hexdigest()[:12]


def ready():
    """The ready-made VM's disk, or None when this PC has none (yet)."""
    path = os.path.join(home(), ready_name() + ".qcow2")
    return path if os.path.exists(path) else None


def _has_room():
    return shutil.disk_usage(home()).free >= ROOM_GB * 2**30


class Inventory:
    """What vm.Inventory is for a Mac: what this PC offers."""

    def images(self):
        return {}

    def offer(self, slots, mine, mine_macos=0, isolate=False, macos=True):
        """What to add to this PC's offer. {} when it lends no VMs. `vm_only`: the only images it can run."""
        if not slots or isolate or not (qemu() and ready() and hypervisor() and _has_room()):
            return {}
        return {"vm_slots": max(0, int(slots) - mine), "macos_free": 0, "vm_only": [sandbox.IMAGES["linux"]]}


def sweep(agent, log=print):
    """Delete the disks an earlier run of this agent left behind. (Its VMs ended with it: see hosts/windows.py.)"""
    running, gone = os.path.join(home(), "run"), []
    for name in os.listdir(running) if os.path.isdir(running) else ():
        if vm.is_my_clone(name, agent):
            shutil.rmtree(os.path.join(running, name), ignore_errors=True)
            gone.append(name)
            log("removed a VM left from an earlier run:", name)
    return gone


# --- starting a VM -----------------------------------------------------------

def _file(path):
    """A path as QEMU's options take it: a comma in it is written twice."""
    return path.replace(",", ",,")


def run_args(exe, folder, disk, gb, cores, cpu, drives):
    """QEMU's command line. `drives`: (path, read-only, the name the guest finds it by). The guest's two ports
    write `out` (what the piece prints) and `code` (how it stands); `console` is what it says as it boots."""
    args = [exe, "-nodefaults", "-no-user-config", "-display", "none", "-no-reboot",
            "-machine", "q35", "-accel", "whpx", "-cpu", cpu, "-smp", str(int(cores)), "-m", str(int(gb * 1024)),
            "-drive", "if=none,id=root,format=qcow2,cache=unsafe,file=" + _file(disk),
            "-device", "virtio-blk-pci,drive=root,bootindex=0"]
    for i, (path, fixed, name) in enumerate(drives):
        args += ["-drive", "if=none,id=d%d,format=raw,readonly=%s,file=%s" % (i, "on" if fixed else "off", _file(path)),
                 "-device", "virtio-blk-pci,drive=d%d,serial=%s" % (i, name)]
    args += ["-netdev", "user,id=net", "-device", "virtio-net-pci,netdev=net", "-device", "virtio-rng-pci",
             "-device", "virtio-serial-pci"]
    for port in ("out", "code"):
        args += ["-chardev", "file,id=%s,path=%s" % (port, _file(os.path.join(folder, port))),
                 "-device", "virtserialport,chardev=%s,name=sparepool.%s" % (port, port)]
    return args + ["-serial", "file:" + _file(os.path.join(folder, "console"))]


def _read(path, start=0):
    try:
        with open(path, "rb") as f:
            f.seek(start)
            return f.read()
    except OSError:
        return b""


class Guest:
    """A running VM, as the files its ports write tell it."""

    def __init__(self, folder, disk, gb, cores, cpu, drives):
        self.folder, self._heard = folder, 0
        for name in ("out", "code", "console", "errors"):
            open(os.path.join(folder, name), "wb").close()
        self._errors = open(os.path.join(folder, "errors"), "wb")
        self.proc = subprocess.Popen(run_args(qemu(), folder, disk, gb, cores, cpu, drives), stdin=subprocess.DEVNULL,
                                     stdout=self._errors, stderr=self._errors, creationflags=vm.NO_WINDOW)

    def said(self):
        """Whole lines the guest has written about how it stands: "started", "results", "exit N"."""
        return _read(os.path.join(self.folder, "code")).decode("utf-8", "replace").split("\n")[:-1]

    def exit_code(self):
        for line in self.said():
            if re.fullmatch(r"exit [0-9]{1,3}", line):
                return int(line[5:])
        return None

    def printed(self):
        """What the piece has printed since last asked."""
        new = _read(os.path.join(self.folder, "out"), self._heard)
        self._heard += len(new)
        return new

    def trouble(self):
        """The last of what QEMU, or else the guest as it booted, had to say."""
        for name in ("errors", "console"):
            text = _read(os.path.join(self.folder, name)).decode("utf-8", "replace").strip()
            if text:
                return text[-500:]
        return ""

    def wait(self, start_s, total_s=None, tell=lambda new: None):
        """Until the piece has ended and the VM is off. Returns "" or why it did not come to that. A frozen VM
        freezes this too, so the limits count rounds, not the clock."""
        rounds, off = 0, 0
        while self.proc.poll() is None:
            time.sleep(TICK_S)
            rounds += 1
            tell(self.printed())
            if self.exit_code() is not None:
                off += 1
                if off * TICK_S > OFF_S:
                    break
            elif rounds * TICK_S > start_s and "started" not in self.said():
                return "the VM did not start in %d s" % start_s
            elif total_s and rounds * TICK_S > total_s:
                return "the VM was not done in %d s" % total_s
        tell(self.printed())
        if "started" not in self.said():
            return "the VM did not start"
        return "" if self.exit_code() is not None else "the VM stopped before the work in it ended"

    def end(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self._errors.close()


# --- inside the guest ----------------------------------------------------------

# Runs as root when a VM with a piece in it boots. A port can be opened once, so it is opened here and handed on.
PIECE = r"""#!/bin/bash
job=/dev/disk/by-id/virtio-sparepool-in results=/dev/disk/by-id/virtio-sparepool-out home=/home/ubuntu
exec 4>/dev/virtio-ports/sparepool.code 5>/dev/virtio-ports/sparepool.out
as() { setsid -w runuser -u ubuntu -- env -i HOME=$home USER=ubuntu LOGNAME=ubuntu SHELL=/bin/bash LANG=C.UTF-8 \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin "$@" 4>&-; }
echo started >&4
cd $home
as mkdir -p $home/.sparepool-job $home/sparepool-out
tar -xOf $job run.sh | as tee $home/.sparepool-job/run.sh >/dev/null
if tar -tf $job | grep -qx pack.tar.gz; then
  as mkdir -p $home/sparepool-work
  tar -xOf $job pack.tar.gz | as tar -xzf - -C $home/sparepool-work
fi
as bash -c 'exec 6> >(exec cat >&5); reader=$!
  bash -l ~/.sparepool-job/run.sh </dev/null >&6 2>&6 5>&- 6>&-
  code=$?
  exec 6>&-
  timeout 5 tail --pid=$reader -f /dev/null
  exit $code' >/dev/null 2>&1
code=$?
if [ -n "$(ls -A $home/sparepool-out 2>/dev/null)" ]; then
  tar -C $home/sparepool-out -cf - . | dd of=$results bs=64K iflag=fullblock conv=notrunc,fsync status=none
  ended=("${PIPESTATUS[@]}")    # tar says 1 when a file changed as it was read: something still writes to it
  if [ ${ended[0]} -le 1 ] && [ ${ended[1]} = 0 ]; then echo results >&4; else echo "results lost" >&4; fi
fi
echo "exit $code" >&4
poweroff -f
"""

SERVICE = """[Unit]
ConditionPathExists=/dev/disk/by-id/virtio-sparepool-in
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/sparepool-piece
[Install]
WantedBy=multi-user.target
"""

NETWORK = """network:
  version: 2
  ethernets:
    any:
      match: {name: "en*"}
      dhcp4: true
"""


def first_boot():
    """What Ubuntu's image runs the one time it boots to become the ready-made VM (cloud-init runs it as root)."""
    def write(path, text, mode):
        return "cat > %s <<'SPAREPOOL'\n%sSPAREPOOL\nchmod %s %s\n" % (path, text, mode, path)
    return ("#!/bin/bash\n"
            "exec >/dev/ttyS0 2>&1 4>/dev/virtio-ports/sparepool.code\n"
            "echo started >&4\n"
            "make() {\n" + sandbox.MAKE_READY + "\n}\n"
            "export -f make\n"
            "runuser -u ubuntu -- env HOME=/home/ubuntu bash -c 'cd; make'\n"
            "code=$?\n"
            "rm -f /etc/netplan/*.yaml\n"
            + write("/etc/netplan/01-sparepool.yaml", NETWORK, "600")
            + write("/usr/local/sbin/sparepool-piece", PIECE, "755")
            + write("/etc/systemd/system/sparepool-piece.service", SERVICE, "644")
            + "systemctl enable sparepool-piece.service || code=1\n"
            "touch /etc/cloud/cloud-init.disabled\n"
            "sync\n"
            "echo \"exit $code\" >&4\n"
            "poweroff -f\n")


def piece_script(cmd, cwd, has_work):
    """run.sh: what the piece runs in the guest, as its ordinary user."""
    lines = ['export SPAREPOOL_OUT="$HOME/sparepool-out"']
    if has_work:
        lines.append('cd "$HOME/sparepool-work"/%s || exit 97' % shlex.quote((cwd or "").replace("\\", "/").strip("/")))
    else:
        lines.append('cd "$HOME"')
    return "\n".join(lines + [cmd]) + "\n"


def seed_iso(files):
    """A CD image holding these files ({name: bytes}) in its one folder, called CIDATA: where Ubuntu's image looks
    for what to do on its first boot. ISO 9660, the least of it that Linux reads."""
    block = 2048

    def both(n, size):                                   # ISO 9660 writes its numbers in both byte orders
        return struct.pack("<I", n) + struct.pack(">I", n) if size == 4 else struct.pack("<H", n) + struct.pack(">H", n)

    def entry(name, at, length, folder=False):
        body = (b"\0" + both(at, 4) + both(length, 4) + bytes([100, 1, 1, 0, 0, 0, 0, 2 if folder else 0, 0, 0])
                + both(1, 2) + bytes([len(name)]) + name)
        body += b"\0" * ((len(body) + 1) % 2)            # an entry's length is even
        return bytes([len(body) + 1]) + body

    at, listed, held = 21, b"", b""
    for name, data in sorted(files.items()):
        listed += entry(name.encode(), at, len(data))
        padded = data + b"\0" * (-len(data) % block)
        held, at = held + padded, at + len(padded) // block
    root = entry(b"\0", 20, block, folder=True)
    folder = (root + entry(b"\1", 20, block, folder=True) + listed).ljust(block, b"\0")
    paths = [(b"\1\0" + struct.pack(e + "I", 20) + struct.pack(e + "H", 1) + b"\0\0") for e in "<>"]
    when = b"2000010100000000\0"
    about = (b"\1CD001\1\0" + b" " * 32 + b"CIDATA".ljust(32) + b"\0" * 8 + both(at, 4) + b"\0" * 32 + both(1, 2)
             + both(1, 2) + both(block, 2) + both(len(paths[0]), 4) + struct.pack("<II", 18, 0)
             + struct.pack(">II", 19, 0) + root + b" " * (128 * 4 + 37 * 3) + when + b"0" * 16 + b"\0"
             + b"0" * 16 + b"\0" + when + b"\1\0").ljust(block, b"\0")
    last = b"\xffCD001\1".ljust(block, b"\0")
    return (b"\0" * (16 * block) + about + last + paths[0].ljust(block, b"\0") + paths[1].ljust(block, b"\0")
            + folder + held)


# --- making the ready-made VM ------------------------------------------------

def _run(args, timeout=600):
    return vm._run(args, timeout)


def _why(done):
    return (done.stderr or done.stdout).strip()[-500:]


def fetch_image(to, say=print):
    """Download Ubuntu's image, and refuse one that is not what Ubuntu says it is."""
    with urllib.request.urlopen(IMAGE_FROM + "SHA256SUMS", timeout=60) as r:
        sums = re.findall(r"^([0-9a-f]{64}) [ *]%s$" % re.escape(IMAGE), r.read().decode(), re.M)
    if len(sums) != 1:
        raise OSError("%s does not list %s" % (IMAGE_FROM, IMAGE))
    with urllib.request.urlopen(IMAGE_FROM + IMAGE, timeout=60) as r, open(to, "wb") as f:
        size, got, told = int(r.headers.get("Content-Length") or 0), 0, 0
        for block in iter(lambda: r.read(1 << 20), b""):
            f.write(block)
            got += len(block)
            if size and got * 4 // size > told:
                told = got * 4 // size
                say("  %d%%" % (25 * told), flush=True)
    if ship.sha256_of(to) != sums[0]:
        raise OSError("the Linux image that arrived is not the one Ubuntu publishes")


def make_ready(say=print):
    """Make the ready-made VM, replacing any earlier one. Returns why it could not, or ""."""
    os.makedirs(home(), exist_ok=True)
    for name in os.listdir(home()):                       # one that was stopped halfway
        if name.startswith("sparepool-making-"):
            shutil.rmtree(os.path.join(home(), name), ignore_errors=True)
    name = ready_name()
    folder = tempfile.mkdtemp(prefix="sparepool-making-", dir=home())
    try:
        image, seed = os.path.join(folder, "image"), os.path.join(folder, "seed")
        fetch_image(image, say)
        with open(seed, "wb") as f:
            f.write(seed_iso({"user-data": first_boot().encode(), "meta-data": b"instance-id: sparepool\n"}))
        say("Putting pytest in it, so runs start sooner (a few minutes)...", flush=True)
        problem = ""
        for cpu in CPUS:
            disk = os.path.join(folder, "disk")
            done = _run([_tool("qemu-img"), "create", "-q", "-f", "qcow2", "-b", image, "-F", "qcow2", disk, DISK])
            if done.returncode != 0:
                return _why(done)
            guest = Guest(folder, disk, 2, 2, cpu, [(seed, True, "sparepool-seed")])
            try:
                problem = guest.wait(BOOT_S, MAKE_S)
                code, began = guest.exit_code(), "started" in guest.said()
                problem = problem and "%s\n%s" % (problem, guest.trouble())
                if not problem and code != 0:
                    problem = "its setup failed\n" + guest.trouble()
            finally:
                guest.end()
            if began:
                break                                    # it boots with this one: another would not help
        if problem:
            return problem.strip()
        whole = os.path.join(folder, "whole")
        done = _run([_tool("qemu-img"), "convert", "-O", "qcow2", disk, whole], timeout=1800)
        if done.returncode != 0:
            return _why(done)
        os.replace(whole, os.path.join(home(), name + ".qcow2"))     # its name only once it is finished
        with open(os.path.join(home(), name + ".cpu"), "w") as f:
            f.write(cpu)
        for old in os.listdir(home()):
            if re.fullmatch(r"sparepool-ready-[0-9a-f]{12}\.(qcow2|cpu)", old) and not old.startswith(name):
                try:
                    os.unlink(os.path.join(home(), old))
                except OSError:
                    pass                                  # a VM is using it: the next time, then
        return ""
    except OSError as e:
        return str(e)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# --- the box: what runner.Piece holds ----------------------------------------

RESULTS = "results.tar"


def _with_console(python):
    """python.exe, for an agent that runs as pythonw.exe: with no console of its own (hosts/windows.py gives it one
    that does not show), each program it starts would open a window."""
    folder, name = os.path.split(python)
    plain = os.path.join(folder, re.sub(r"(?i)^pythonw\.exe$", "python.exe", name))
    return plain if os.path.exists(plain) else python


def make_box(base_box):
    """A Box class for VM pieces, built on this system's own Box (hosts/): the driver and QEMU run inside it."""

    class Box(base_box):
        def __init__(self, info, spec, work, out, agent, background=True, log_to=None, python=None):
            self.out = out
            self.folder = os.path.join(home(), "run", vm.clone_name(agent, info["id"]))
            shutil.rmtree(self.folder, ignore_errors=True)
            os.makedirs(self.folder)
            path = os.path.join(self.folder, "spec.json")
            with open(path, "w") as f:
                json.dump(dict(spec, cmd=info["cmd"], work=work, out=out, cwd=info.get("vm_cwd") or "",
                               results_mb=policy.settings["results_mb"]), f)
            args = [python or _with_console(sys.executable), "-m", "sparepool.qemu", "drive", path]
            env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            super().__init__(" ".join('"%s"' % a for a in args), cwd=None, env=env, background=background, out=log_to)

        def results_tar(self):
            """What the piece wrote to its results folder, as the VM packed it. It is sent back as it is: unpacking
            it here would make files with names the work chose, on the owner's PC."""
            return os.path.join(self.out, RESULTS)

        def vm_pid(self):
            """None: the VM is one of this box's own processes, so nothing else has to reach it."""
            return None

        def setup_failed(self):
            """Why the VM itself could not be made ready (another machine may manage), or ""."""
            return _read(os.path.join(self.folder, "failed")).decode("utf-8", "replace").strip()

        def close(self):
            super().close()
            for _ in range(50):                           # Windows lets a file go a moment after its process ends
                shutil.rmtree(self.folder, ignore_errors=True)
                if not os.path.exists(self.folder):
                    break
                time.sleep(0.1)

    return Box


# --- the driver: runs as the piece, on the lending PC --------------------------

def job_disk(path, spec):
    """What the piece's VM is given: a tar file, as a disk. Its project goes in as the pack its sender made, because
    Windows would lose which files may be run."""
    with tarfile.open(path, "w") as tar:
        script = piece_script(spec["cmd"], spec.get("cwd"), bool(spec.get("work"))).encode()
        entry = tarfile.TarInfo("run.sh")
        entry.size = len(script)
        tar.addfile(entry, io.BytesIO(script))
        if spec.get("work"):
            tar.add(os.path.join(spec["work"], PACK), arcname="pack.tar.gz")


def _failed(folder, why):
    """The VM itself could not be made ready: say so, and leave a mark so the agent hands the piece back."""
    with open(os.path.join(folder, "failed"), "w", encoding="utf-8") as f:
        f.write(why)
    vm._say(why)
    return vm.SETUP_FAILED


def drive(spec_path):
    """Run one VM piece from start to end. Returns the command's exit code, or vm.SETUP_FAILED with a mark left
    beside the spec when the VM itself could not be made ready."""
    with open(spec_path) as f:
        spec = json.load(f)
    folder, whole = os.path.dirname(spec_path), ready()
    if not (qemu() and _tool("qemu-img") and whole):
        return _failed(folder, "this PC has no sandbox ready; run `sparepool sandbox` on it")
    disk, job, results = (os.path.join(folder, n) for n in ("disk", "job", "results"))
    cpu = _read(whole[:-len(".qcow2")] + ".cpu").decode().strip() or CPUS[0]
    try:
        job_disk(job, spec)
        with open(results, "wb") as f:                    # a little over the limit, so going over it is seen as that
            f.truncate((int(spec["results_mb"]) + 16) * 2**20)
        done = _run([_tool("qemu-img"), "create", "-q", "-f", "qcow2", "-b", whole, "-F", "qcow2", disk])
        if done.returncode != 0:
            return _failed(folder, "could not copy the ready-made VM: " + _why(done))
        vm._say("booting a Linux VM")
        guest = Guest(folder, disk, float(spec.get("memory_gb") or 2), int(spec.get("cpu") or 2), cpu,
                      [(job, True, "sparepool-in"), (results, False, "sparepool-out")])
    except Exception as e:                                # whatever it is, it is this PC's trouble, not the work's
        return _failed(folder, "could not start the VM: %r" % (e,))

    def tell(new):
        if new:
            sys.stdout.buffer.write(new)
            sys.stdout.buffer.flush()

    try:
        problem = guest.wait(BOOT_S, tell=tell)
        said, code, why = guest.said(), guest.exit_code(), guest.trouble()
    finally:
        guest.end()
    if "started" not in said:
        return _failed(folder, "%s: %s" % (problem, why))
    if problem:
        vm._say(problem)
        return 1
    too_big = "its results did not fit in %d MB (results_mb)" % spec["results_mb"]
    if "results lost" in said:
        vm._say(too_big)
        return code or 1
    if "results" in said:
        try:
            with tarfile.open(results, "r:") as tar:
                size = sum(m.size for m in tar)           # unpacked: an archive can say little and hold much
                end = tar.offset
            if size > spec["results_mb"] * 2**20:
                vm._say(too_big)
                return code or 1
            os.truncate(results, end)                     # the rest of the disk is empty
            shutil.move(results, os.path.join(spec["out"], RESULTS))
        except (tarfile.TarError, OSError, ValueError) as e:
            vm._say("its results could not be read: %s" % e)
            return code or 1
    return code


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "drive":
        sys.stdout.reconfigure(errors="replace")          # a word Windows cannot print must not end the driver
        sys.exit(drive(argv[1]))
    sys.exit("usage: python -m sparepool.qemu drive SPEC.json")


if __name__ == "__main__":
    main()
