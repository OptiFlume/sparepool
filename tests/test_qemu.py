"""A Windows PC's sandbox. QEMU is faked here, by a script that does what a VM would; the real one runs on
Windows itself (tests/windows_sandbox.py)."""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

from sparepool import cli, policy, qemu, runner, sandbox, ship, vm
from sparepool.agent import Agent
from sparepool.workspace import PACK

from .helpers import MACHINE, ScriptedMeter, simple_rule

LINUX = sandbox.vm_for(None)
PC = {"os": "win32", "memory_gb": 32, "cores": 8}
OFFER = {"gb": 8, "cores": 4, "away": True, "vm_slots": 2, "macos_free": 0, "vm_only": [LINUX["image"]]}

# The fake: finds the ports and disks in its arguments, as the guest would find them by name, and acts out GUEST.
FAKE = r'''#!%s
import io, os, re, sys, tarfile, time
args = " ".join(sys.argv[1:])
port = {n: p for n, p in re.findall(r"file,id=(out|code),path=(\S+)", args)}
disk = {n: f for f, n in re.findall(r"readonly=\w+,file=(\S+) -device virtio-blk-pci,drive=\w+,serial=sparepool-(\w+)", args)}
def say(text):
    with open(port["code"], "ab") as f: f.write(text.encode() + b"\n")
def show(text):
    with open(port["out"], "ab") as f: f.write(text.encode())
def send(*names):
    with tarfile.open(disk["out"], "w") as tar:
        for n in names:
            e = tarfile.TarInfo(n); e.size = 4
            tar.addfile(e, io.BytesIO(b"data"))
cpu = re.search(r"-cpu (\S+)", args).group(1)
with open(%r, "a") as f: f.write(cpu + "\n")
'''


@unittest.skipIf(os.name == "nt", "the fake QEMU is a script only a Mac or Linux runs; the real one is tried on Windows")
class TheDriver(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)
        self.home = tempfile.mkdtemp()
        self.cpus = os.path.join(self.home, "cpus")
        for patch in (mock.patch.dict(os.environ, SPAREPOOL_VM_HOME=self.home), mock.patch.object(qemu, "TICK_S", 0.02),
                      mock.patch.object(qemu, "BOOT_S", 5), mock.patch.object(qemu, "OFF_S", 0.5),
                      mock.patch.object(qemu, "hypervisor", lambda: True)):
            patch.start()
            self.addCleanup(patch.stop)

    def fake(self, guest, ready=True):
        img = os.path.join(self.home, "qemu-img")
        with open(img, "w") as f:
            f.write('#!/bin/sh\nfor last; do :; done\n[ "$1" = create ] && last=$(echo "$@" | sed "s/ 20G$//; s/.* //")\necho disk > "$last"\n')
        exe = os.path.join(self.home, "qemu")
        with open(exe, "w") as f:
            f.write(FAKE % (sys.executable, self.cpus) + guest)
        os.chmod(img, 0o755)
        os.chmod(exe, 0o755)
        patch = mock.patch.object(qemu, "_tool", lambda n: img if n == "qemu-img" else exe)
        patch.start()
        self.addCleanup(patch.stop)
        if ready:
            for end, text in ((".qcow2", "disk"), (".cpu", "max")):
                with open(os.path.join(self.home, qemu.ready_name() + end), "w") as f:
                    f.write(text)

    def drive(self, guest, **spec):
        self.fake(guest)
        folder, out = tempfile.mkdtemp(), tempfile.mkdtemp()
        path = os.path.join(folder, "spec.json")
        with open(path, "w") as f:
            json.dump(dict(dict(cmd="true", work=None, out=out, cwd="", results_mb=1), **spec), f)
        said = io.TextIOWrapper(io.BytesIO())
        with contextlib.redirect_stdout(said):
            code = qemu.drive(path)
        said.flush()
        failed = os.path.join(folder, "failed")
        return code, said.buffer.getvalue().decode(), out, open(failed).read() if os.path.exists(failed) else ""

    def test_what_it_prints_and_its_exit_code_come_back(self):
        code, said, _, failed = self.drive("say('started'); show('hello\\n'); time.sleep(.2); show('bye\\n'); say('exit 7')")
        self.assertEqual((code, failed), (7, ""))
        self.assertIn("hello\nbye\n", said)
        self.assertEqual(open(self.cpus).read(), "max\n")                  # the processor the ready-made one booted with

    def test_a_vm_that_does_not_start_goes_to_another_machine(self):
        code, _, _, failed = self.drive("sys.exit('no accelerator')")
        self.assertEqual(code, vm.SETUP_FAILED)
        self.assertIn("no accelerator", failed)

    def test_one_that_hangs_as_it_boots_is_given_up_on(self):
        with mock.patch.object(qemu, "BOOT_S", 0.3):
            began = time.time()
            code, _, _, failed = self.drive("time.sleep(60)")
        self.assertEqual(code, vm.SETUP_FAILED)
        self.assertIn("did not start", failed)
        self.assertLess(time.time() - began, 20)

    def test_a_vm_that_stops_midway_is_the_works_own_failure(self):
        code, said, _, failed = self.drive("say('started'); show('half')")
        self.assertEqual((code, failed), (1, ""))
        self.assertIn("half", said)
        self.assertIn("stopped before the work in it ended", said)

    def test_the_work_cannot_pass_itself_off_as_a_vm_that_failed(self):
        """Its exit code 97 is its own: only the mark sends a piece elsewhere."""
        code, _, _, failed = self.drive("say('started'); say('exit 97')")
        self.assertEqual((code, failed), (97, ""))

    def test_a_vm_that_will_not_switch_off_is_ended(self):
        began = time.time()
        code, _, _, _ = self.drive("say('started'); say('exit 0'); time.sleep(60)")
        self.assertEqual(code, 0)
        self.assertLess(time.time() - began, 20)

    def test_results_come_back_and_stay_in_their_folder(self):
        code, said, out, _ = self.drive("say('started'); send('report.txt', '../escape'); say('results'); say('exit 0')")
        self.assertEqual((code, os.listdir(out)), (0, ["report.txt"]))
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(out), "escape")))
        self.assertIn("left out 1", said)

    def test_results_that_do_not_fit_fail_the_run(self):
        code, said, _, _ = self.drive("say('started'); say('results lost'); say('exit 0')")
        self.assertEqual(code, 1)
        self.assertIn("did not fit", said)

    def test_the_guest_gets_the_command_and_the_pack_its_sender_made(self):
        work = tempfile.mkdtemp()
        with open(os.path.join(work, PACK), "wb") as f:
            f.write(b"the pack")
        _, said, _, _ = self.drive(
            "t = tarfile.open(disk['in']); say('started'); show(t.extractfile('run.sh').read().decode());"
            "show(t.extractfile('pack.tar.gz').read().decode()); say('exit 0')", cmd="make it", work=work, cwd="sub dir")
        self.assertIn("sparepool-work\"/'sub dir' || exit 97\nmake it\nthe pack", said)

    def test_a_pack_that_is_gone_is_this_machines_failure(self):
        code, _, _, failed = self.drive("say('started'); say('exit 0')", work=tempfile.mkdtemp())
        self.assertEqual(code, vm.SETUP_FAILED)
        self.assertTrue(failed)

    def test_a_whole_piece_leaves_nothing_behind(self):
        self.fake("say('started'); show('from the VM\\n'); send('a.txt'); say('results'); say('exit 3')")
        info = {"id": "1a2b3c4d-0", "cmd": "true", "need_gb": 1, "need_cores": 1, "vm": json.dumps(LINUX)}
        with mock.patch.object(vm, "here", lambda: qemu):
            p = runner.Piece(info, agent="pc")
        self.addCleanup(p.cleanup)
        self.assertTrue(os.path.isdir(p.box.folder))
        with open(os.path.join(p.box.folder, "spec.json")) as f:
            spec = json.load(f)
        self.assertEqual((spec["memory_gb"], spec["cpu"], spec["out"]), (1, 1, p.results))
        p.stop()
        p.cleanup()
        self.assertFalse(os.path.exists(p.box.folder))

    # --- making the ready-made VM

    def make(self, guest):
        self.fake(guest, ready=False)
        with open(os.path.join(self.home, "sparepool-ready-0123456789ab.qcow2"), "w") as f:
            f.write("an older one")
        with mock.patch.object(qemu, "fetch_image", lambda to, say: open(to, "w").close()):
            return qemu.make_ready(say=lambda *a, **k: None)

    def test_the_first_processor_that_boots_is_kept(self):
        self.assertEqual(self.make("if cpu == 'host': sys.exit('no such processor')\nsay('started'); say('exit 0')"), "")
        self.assertEqual(open(self.cpus).read().split(), ["host", "max"])
        self.assertEqual(sorted(n for n in os.listdir(self.home) if n.startswith("sparepool-")),
                         [qemu.ready_name() + ".cpu", qemu.ready_name() + ".qcow2"])       # and the older one is gone
        self.assertEqual(open(os.path.join(self.home, qemu.ready_name() + ".cpu")).read(), "max")

    def test_one_that_boots_and_fails_is_not_tried_again_and_the_older_one_stays(self):
        self.assertIn("its setup failed", self.make("say('started'); say('exit 100')"))
        self.assertEqual(open(self.cpus).read().split(), ["host"])
        self.assertIsNone(qemu.ready())
        self.assertIn("sparepool-ready-0123456789ab.qcow2", os.listdir(self.home))

    def test_a_pc_where_none_boots_says_why(self):
        self.assertIn("no accelerator", self.make("sys.exit('no accelerator')"))

    # --- what it offers

    def test_it_offers_a_sandbox_only_when_all_of_it_is_there(self):
        self.fake("")
        self.assertEqual(qemu.Inventory().offer(2, 1), {"vm_slots": 1, "macos_free": 0, "vm_only": [LINUX["image"]]})
        self.assertEqual(qemu.Inventory().offer(0, 0), {})
        self.assertEqual(qemu.Inventory().offer(2, 0, isolate=True), {})    # it cannot cut a VM off from the network
        with mock.patch.object(qemu, "hypervisor", lambda: False):
            self.assertEqual(qemu.Inventory().offer(2, 0), {})
        os.unlink(qemu.ready())
        self.assertEqual(qemu.Inventory().offer(2, 0), {})

    def test_only_its_own_left_over_disks_are_swept(self):
        for name in ("sparepool-pc-1a2b3c4d-0", "sparepool-pc-2-1a2b3c4d-0"):
            os.makedirs(os.path.join(self.home, "run", name))
        qemu.sweep("pc", log=lambda *a: None)
        self.assertEqual(os.listdir(os.path.join(self.home, "run")), ["sparepool-pc-2-1a2b3c4d-0"])


class TheImage(unittest.TestCase):
    def fetch(self, body, sums):
        def opened(url, timeout):
            answer = io.BytesIO(sums.encode() if url.endswith("SHA256SUMS") else body)
            answer.headers = {"Content-Length": str(len(body))}
            return answer
        to = os.path.join(tempfile.mkdtemp(), "image")
        with mock.patch("urllib.request.urlopen", opened):
            qemu.fetch_image(to, say=lambda *a, **k: None)

    def test_it_must_be_the_one_ubuntu_publishes(self):
        line = "%s *%s\n" % (hashlib.sha256(b"linux").hexdigest(), qemu.IMAGE)
        self.fetch(b"linux", line)
        with self.assertRaisesRegex(OSError, "not the one"):
            self.fetch(b"something else", line)
        with self.assertRaisesRegex(OSError, "does not list"):
            self.fetch(b"linux", line.replace("amd64", "arm64"))

    def test_the_boot_disk_holds_its_files_where_linux_looks(self):
        files = {"user-data": b"u" * 5000, "meta-data": b"m"}
        iso = qemu.seed_iso(files)
        about = iso[16 * 2048:17 * 2048]
        self.assertEqual((about[:7], about[40:72].rstrip()), (b"\1CD001\1", b"CIDATA"))
        at = int.from_bytes(about[156 + 2:156 + 6], "little") * 2048
        found = {}
        while iso[at]:
            entry = iso[at:at + iso[at]]
            start, size = (int.from_bytes(entry[i:i + 4], "little") for i in (2, 10))
            found[entry[33:33 + entry[32]].decode()] = iso[start * 2048:start * 2048 + size]
            at += iso[at]
        self.assertEqual({n: found[n] for n in files}, files)

    @unittest.skipIf(os.name == "nt", "bash")
    def test_what_the_guest_runs_is_bash_it_can_read(self):
        for script in (qemu.first_boot(), qemu.PIECE):
            subprocess.run(["bash", "-n"], input=script.encode(), check=True)

    @unittest.skipIf(os.name == "nt", "bash")
    def test_the_command_runs_in_its_own_folder_of_the_project(self):
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, "sparepool-work", "it's", "deep"))
        for cwd in ("it's/deep", "it's\\deep"):                           # a PC writes it the other way
            done = subprocess.run(["bash"], input=qemu.piece_script("pwd; exit 5", cwd, True).encode(),
                                  env={"HOME": home, "PATH": os.environ["PATH"]}, capture_output=True)
            self.assertEqual(done.returncode, 5)
            self.assertTrue(done.stdout.decode().strip().endswith("sparepool-work/it's/deep"))


class WhoTakesWhat(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)

    def piece(self, spec=LINUX, **more):
        return dict({"need_gb": 2, "need_cores": 2, "os": sandbox.host_of(spec), "vm": json.dumps(spec)}, **more)

    def test_a_pc_takes_the_usual_sandbox_and_no_other(self):
        self.assertTrue(policy.suits(self.piece(), OFFER, PC))
        self.assertFalse(policy.suits(self.piece(sandbox.vm_for("darwin")), OFFER, PC))
        other = {"image": "ghcr.io/cirruslabs/debian:latest", "guest": "linux"}
        self.assertFalse(policy.suits(self.piece(other), OFFER, PC))
        self.assertFalse(policy.suits(self.piece(other, os=None), OFFER, PC))

    def test_macos_is_kept_to_macs_whatever_the_pc_says_it_can_run(self):
        mac_os = sandbox.vm_for("darwin")
        self.assertEqual(sandbox.host_of(mac_os), "darwin")
        self.assertFalse(policy.suits(self.piece(mac_os), dict(OFFER, macos_free=2, vm_only=[mac_os["image"]]), PC))

    def test_the_pc_itself_refuses_another_image(self):
        agent = Agent(None, name="pc", meter=ScriptedMeter(), machine=dict(MACHINE, os="win32"), log=lambda *a: None,
                      yield_rule=simple_rule)
        self.addCleanup(agent.shutdown)
        other = self.piece({"image": "ghcr.io/cirruslabs/debian:latest"})
        self.assertIn("cannot run that image", agent._not_allowed(other, OFFER))
        self.assertEqual(agent._not_allowed(self.piece(), OFFER), "")

    def test_a_pc_that_acts_as_a_mac_sends_its_work_to_macos(self):
        args = ["submit", "--cmd", "true"]
        self.assertEqual(cli._vm_need(cli.parser().parse_args(args)), LINUX)
        policy.configure(act_as_mac=1)
        self.assertEqual(cli._vm_need(cli.parser().parse_args(args)), sandbox.vm_for("darwin"))
        self.assertEqual(cli._vm_need(cli.parser().parse_args(["run", "true"])), sandbox.vm_for("darwin"))
        self.assertEqual(cli._vm_need(cli.parser().parse_args(args + ["--os", "any"])), LINUX)
        for said in (None, "here"):
            self.assertEqual(cli._os_need(said), "darwin")                  # --direct: on a Mac itself
        filed = {"cmd": "true", "direct": True}
        cli._sandbox_piece(filed)
        self.assertEqual(filed["os"], "darwin")


class FromAWindowsCheckout(unittest.TestCase):
    def test_files_travel_as_git_keeps_them(self):
        repo = tempfile.mkdtemp()

        def git(*args):
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com"] + list(args),
                           check=True, capture_output=True)

        def put(name, data):
            with open(os.path.join(repo, name), "wb") as f:
                f.write(data)
        git("init", "-q")
        git("config", "core.autocrlf", "true")
        put("run.sh", b"#!/bin/sh\r\necho hi\r\n")
        put("pic.png", b"\x89PNG\r\n\x1a\n\0\0")
        put("to", b"run.sh")
        git("add", "-A")
        git("update-index", "--chmod=+x", "run.sh")
        blob = subprocess.run(["git", "-C", repo, "hash-object", "to"], capture_output=True, text=True).stdout.strip()
        git("update-index", "--cacheinfo", "120000,%s,to" % blob)
        git("commit", "-qm", "x")
        put("run.sh", b"#!/bin/sh\r\necho changed\r\n")                     # not committed: sent as it is now
        with mock.patch.object(ship, "WINDOWS", True):
            _, path, _ = ship.pack(repo)
        with tarfile.open(path) as tar:
            run, link = tar.getmember("run.sh"), tar.getmember("to")
            self.assertEqual((run.mode, tar.extractfile(run).read()), (0o755, b"#!/bin/sh\necho changed\n"))
            self.assertEqual((link.issym(), link.linkname), (True, "run.sh"))
            self.assertEqual(tar.extractfile("pic.png").read(), b"\x89PNG\r\n\x1a\n\0\0")
        os.unlink(path)


if __name__ == "__main__":
    unittest.main()
