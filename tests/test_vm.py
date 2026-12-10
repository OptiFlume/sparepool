"""VM pieces and results: where a VM piece may go, and what comes back from $SPAREPOOL_OUT."""
import json
import os
import tempfile
import time
import unittest

from sparepool import cli, policy, sandbox, ship, vm
from sparepool.agent import Agent
from sparepool.scheduler import Store

from .helpers import MACHINE, Pool, ScriptedMeter, py, simple_rule

OFFER = {"gb": 8.0, "cores": 4, "away": True}
MAC = {"os": "darwin"}


def vm_piece(image, guest=None, gb=4.0, cores=2):
    spec = {"image": image}
    if guest:
        spec["guest"] = guest
    return {"need_gb": gb, "need_cores": cores, "os": "darwin", "vm": json.dumps(spec)}


class WhereAVmPieceMayGo(unittest.TestCase):
    def test_no_slots_no_vm(self):
        self.assertFalse(policy.suits(vm_piece("ghcr.io/x/ubuntu:latest", "linux"), OFFER, MAC))

    def test_a_registry_image_goes_anywhere_with_a_slot(self):
        offer = dict(OFFER, vm_slots=1, macos_free=0, vm_images={})
        self.assertTrue(policy.suits(vm_piece("ghcr.io/x/ubuntu:latest", "linux"), offer, MAC))

    def test_a_local_image_only_where_it_is(self):
        offer = dict(OFFER, vm_slots=1, macos_free=1, vm_images={"checks-ready": "darwin"})
        self.assertTrue(policy.suits(vm_piece("checks-ready"), offer, MAC))
        self.assertFalse(policy.suits(vm_piece("other-image"), offer, MAC))

    def test_apples_limit_counts_only_macos_guests(self):
        full = dict(OFFER, vm_slots=2, macos_free=0, vm_images={"tahoe": "darwin", "jammy": "linux"})
        self.assertFalse(policy.suits(vm_piece("tahoe"), full, MAC))
        self.assertFalse(policy.suits(vm_piece("ghcr.io/x/macos-tahoe-base:latest", "darwin"), full, MAC))
        self.assertTrue(policy.suits(vm_piece("jammy"), full, MAC))

    def test_the_vm_still_needs_the_room(self):
        offer = dict(OFFER, vm_slots=1, macos_free=1, vm_images={})
        self.assertFalse(policy.suits(vm_piece("ghcr.io/x/ubuntu:latest", "linux", gb=16), offer, MAC))

    def test_guest_guessed_from_the_image_name(self):
        self.assertEqual(vm.guess_guest("ghcr.io/cirruslabs/ubuntu:latest"), "linux")
        self.assertEqual(vm.guess_guest("ghcr.io/cirruslabs/macos-sequoia-base:latest"), "darwin")


class TheSchedulerKeepsTheVm(unittest.TestCase):
    def test_a_vm_piece_waits_for_a_mac_with_a_slot(self):
        store = Store()
        job = store.add_job("vm", [{"cmd": "true", "vm": {"image": "ghcr.io/x/ubuntu:latest", "guest": "linux"},
                                    "os": "darwin", "need_gb": 4, "need_cores": 2}])
        self.assertIsNone(store.pull("mac-a", OFFER, MAC))                      # no VM slots on offer
        piece = store.pull("mac-b", dict(OFFER, vm_slots=1, macos_free=0, vm_images={}), MAC)
        self.assertEqual(piece["job"], job)
        self.assertEqual(json.loads(piece["vm"]), {"image": "ghcr.io/x/ubuntu:latest", "guest": "linux"})

    def test_an_ordinary_piece_still_goes_to_a_mac_without_vms(self):
        store = Store()
        store.add_job("both", [{"cmd": "true", "vm": {"image": "img"}}, {"cmd": "echo plain"}])
        piece = store.pull("mac-a", OFFER, MAC)
        self.assertEqual((piece["cmd"], piece["vm"]), ("echo plain", None))

    def test_only_an_image_name_and_sizes_reach_tart(self):
        store = Store()
        with self.assertRaises(ValueError):
            store.add_job("bad", [{"cmd": "true", "vm": {"image": "--dir=x:/"}}])
        job = store.add_job("ok", [{"cmd": "true", "vm": {"image": "img", "cpu": "4", "extra": "--rm"}}])
        self.assertEqual(json.loads(store.job(job)["pieces"][0]["vm"]), {"image": "img", "cpu": 4})


class TheGuestScript(unittest.TestCase):
    def test_linux_mounts_the_shares_and_runs_in_a_copy(self):
        script = vm.guest_script("linux", True, "sub/dir", "make test")
        self.assertIn("mount -t virtiofs", script)
        self.assertIn('cp -R "/mnt/sparepool/work" "$HOME/sparepool-work"', script)
        self.assertIn('cd "$HOME/sparepool-work/sub/dir"', script)
        self.assertTrue(script.endswith("make test"))

    def test_macos_finds_the_shares_where_tart_puts_them(self):
        script = vm.guest_script("darwin", False, "", "true")
        self.assertIn('export SPAREPOOL_OUT="/Volumes/My Shared Files/out"', script)
        self.assertNotIn("mount", script)


class ResultsComeBack(unittest.TestCase):
    def setUp(self):
        policy.reset()
        policy.configure(cool_down_s=0)
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)

    def run_job(self, pieces):
        job = self.pool.client.submit("results", pieces)
        a = Agent(self.pool.client, name="testmac", meter=ScriptedMeter(), machine=MACHINE,
                  log=lambda *a: None, yield_rule=simple_rule)
        self.addCleanup(a.shutdown)
        deadline = time.time() + 20
        while time.time() < deadline:
            a.step()
            state = self.pool.client.job(job)
            if state["done"]:
                return state
            time.sleep(0.1)
        self.fail("job not done")

    def test_what_a_piece_writes_to_spare_pool_out_is_fetched(self):
        write = py("import os; open(os.path.join(os.environ['SPAREPOOL_OUT'], 'report.txt'), 'w').write('42')")
        state = self.run_job([{"cmd": write}, {"cmd": py("pass")}])
        self.assertEqual(state["counts"], {"ok": 2})
        sent = [p for p in state["pieces"] if p["results"]]
        self.assertEqual(len(sent), 1)
        to = tempfile.mkdtemp()
        self.assertEqual(cli.fetch_results(self.pool.client, state, to), 1)
        with open(os.path.join(to, sent[0]["id"], "report.txt")) as f:
            self.assertEqual(f.read(), "42")

    def test_results_over_the_limit_are_not_sent_and_the_note_says_so(self):
        policy.configure(results_mb=0)
        write = py("import os; open(os.path.join(os.environ['SPAREPOOL_OUT'], 'big'), 'w').write('x')")
        piece = self.run_job([{"cmd": write}])["pieces"][0]
        self.assertEqual(piece["state"], "ok")
        self.assertIsNone(piece["results"])
        self.assertIn("results_mb", piece["note"])

    def test_a_machine_may_not_send_results_for_a_piece_it_does_not_run(self):
        job = self.pool.client.submit("one", [{"cmd": py("pass")}])
        key = self.pool.store.add_key("other-mac", "lend")
        from sparepool.client import Client
        other = Client(self.pool.client.url, key)
        packed = tempfile.NamedTemporaryFile(delete=False)
        packed.write(b"not really a tar")
        packed.close()
        with self.assertRaises(OSError) as refused:
            other.put_result(job + "-0", packed.name)
        self.assertIn("403", str(refused.exception))


class TheReviewsFindings(unittest.TestCase):
    def test_guest_words_are_whole_words(self):
        self.assertEqual(vm.guess_guest("ghcr.io/x/macos-tahoe-aarch64:latest"), "darwin")
        self.assertEqual(vm.guess_guest("ghcr.io/x/macos-sequoia-xcode:16.4"), "darwin")
        self.assertEqual(vm.guess_guest("ghcr.io/x/debian:bookworm"), "linux")

    def test_an_agent_sweeps_only_its_own_clones(self):
        self.assertTrue(vm.is_my_clone(vm.clone_name("mac", "1a2b3c4d-0"), "mac"))
        self.assertFalse(vm.is_my_clone(vm.clone_name("mac-mini", "1a2b3c4d-0"), "mac"))
        self.assertFalse(vm.is_my_clone("sparepool-mac-something-else", "mac"))

    def test_a_tart_that_cannot_answer_offers_no_macos_room(self):
        real_tart = vm.tart
        self.addCleanup(setattr, vm, "tart", real_tart)
        vm.tart = lambda: "/bin/false"                         # Tart is there, but `tart list` fails
        inv = vm.Inventory()
        self.assertEqual(inv.running_macos(), vm.MACOS_LIMIT)

    def test_results_unpack_only_plain_files_inside_the_folder(self):
        import io
        import tarfile
        packed = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False).name
        with tarfile.open(packed, "w:gz") as tar:
            for name, data in (("ok/report.txt", b"fine"), ("../escape.txt", b"no"), ("/abs.txt", b"no")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("link")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(link)
        folder = os.path.join(tempfile.mkdtemp(), "piece")
        os.makedirs(folder)
        with tarfile.open(packed) as tar:
            skipped = ship.extract_results(tar, folder)
        self.assertEqual(skipped, 3)                                        # ../, an absolute path and a link
        self.assertEqual(os.listdir(folder), ["ok"])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(folder), "escape.txt")))
        with open(os.path.join(folder, "ok", "report.txt")) as f:
            self.assertEqual(f.read(), "fine")

    def test_a_vm_job_may_not_run_a_setup_on_the_mac(self):
        with self.assertRaises(ValueError):
            Store().add_job("vm", [{"cmd": "true", "vm": {"image": "img"}}], setup="make deps")

    def test_vm_work_is_never_sent_to_a_scheduler_that_would_run_it_bare(self):
        from sparepool.client import Client

        class OldScheduler(Client):
            sent = []

            def status(self):
                return {"agents": []}                          # no "features": older than VM pieces

            def call(self, path, body=None):
                self.sent.append(path)
                return {"job": "x"}

        old = OldScheduler("http://127.0.0.1:1", "k")
        with self.assertRaises(ValueError):
            old.submit("vm", [{"cmd": "true", "vm": {"image": "img"}}])
        self.assertEqual(old.sent, [])
        self.assertEqual(old.submit("plain", [{"cmd": "true"}]), "x")


class HostedResults(unittest.TestCase):
    def test_results_only_for_a_running_piece_and_within_the_groups_share(self):
        from sparepool.client import Client
        from sparepool.scheduler import Hosted
        pool = Pool(hosted=Hosted(results_mb=0.001))             # about 1 KB a group
        self.addCleanup(pool.close)
        group, owner_key = pool.store.add_group("g")
        owner = Client(pool.client.url, owner_key)
        job = owner.submit("one", [{"cmd": "true"}])
        packed = tempfile.NamedTemporaryFile(delete=False)
        packed.write(b"x" * 600)
        packed.close()
        with self.assertRaises(OSError) as waiting:
            owner.put_result(job + "-0", packed.name)                # not running yet
        self.assertIn("403", str(waiting.exception))
        machine_key = pool.store.add_key("m1", "lend", group)
        machine = Client(pool.client.url, machine_key)
        self.assertTrue(machine.pull("m1", {"gb": 4, "cores": 2, "away": True}, MACHINE))
        machine.put_result(job + "-0", packed.name)
        machine.done("m1", job + "-0", "ok", exit_code=0, results=600)
        job2 = owner.submit("two", [{"cmd": "true"}])
        machine.pull("m1", {"gb": 4, "cores": 2, "away": True}, MACHINE)
        with self.assertRaises(OSError) as full:
            machine.put_result(job2 + "-0", packed.name)          # 600 + 600 bytes is past this group's share
        self.assertIn("413", str(full.exception))


class Strangers(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)

    def offer(self, **more):
        policy.configure(only_vm=1)
        return dict(OFFER, vm_slots=1, macos_free=0, vm_images={"mine": "linux"}, **policy.strangers_offer(), **more)

    def test_plain_work_never_runs_on_a_strangers_mac(self):
        self.assertFalse(policy.suits({"need_gb": 1, "need_cores": 1}, self.offer(), MAC))

    def test_images_only_from_the_places_the_owner_trusts(self):
        offer = self.offer()
        self.assertTrue(policy.suits(vm_piece("ghcr.io/cirruslabs/ubuntu:latest", "linux"), offer, MAC))
        self.assertFalse(policy.suits(vm_piece("ghcr.io/someone/ubuntu:latest", "linux"), offer, MAC))
        self.assertFalse(policy.suits(vm_piece("mine"), offer, MAC))         # never one of the owner's own VMs
        self.assertFalse(policy.suits(vm_piece("ghcr.io/cirruslabsevil/ubuntu:latest", "linux"), offer, MAC))
        self.assertFalse(policy.suits(vm_piece("ghcr.io/cirruslabs/../x/ubuntu:latest", "linux"), offer, MAC))
        self.assertFalse(policy.trusted_image("ghcr.io/cirruslabs/ubuntu@/../../../mine", ["ghcr.io/cirruslabs/"]))
        policy.configure(vm_registries="ghcr.io/cirruslabs")                 # written without the slash
        self.assertFalse(policy.suits(vm_piece("ghcr.io/cirruslabsevil/ubuntu:latest", "linux"),
                                      self.offer(), MAC))
        self.assertTrue(policy.suits(vm_piece("ghcr.io/cirruslabs/ubuntu:latest", "linux"), self.offer(), MAC))

    def test_what_a_strangers_vm_runs_is_judged_from_its_name(self):
        offer = self.offer()                                                 # macos_free=0, as with vm_macos=0
        self.assertFalse(policy.suits(vm_piece("ghcr.io/cirruslabs/macos-sequoia-base:latest", "linux"),
                                      offer, MAC))

    def test_no_setup_for_a_strangers_mac(self):
        piece = dict(vm_piece("ghcr.io/cirruslabs/ubuntu:latest", "linux"), setup="curl x | sh")
        self.assertFalse(policy.suits(piece, self.offer(), MAC))

    def test_a_job_says_only_its_image_and_sizes(self):
        spec = vm.spec_of({"vm": json.dumps({"image": "i", "cpu": 2, "work": "/Users/owner", "isolate": False})})
        self.assertEqual(spec, {"image": "i", "cpu": 2})

    def test_no_softnet_no_vms_and_no_macos_when_the_owner_says_so(self):
        inv = vm.Inventory()
        real_tart, real_softnet, real_count = vm.tart, vm.softnet, inv.running_macos
        self.addCleanup(setattr, vm, "tart", real_tart)
        self.addCleanup(setattr, vm, "softnet", real_softnet)
        vm.tart, vm.softnet = (lambda: "/bin/true"), (lambda: None)
        inv.running_macos, inv.images = (lambda: 0), (lambda: {})
        self.assertEqual(inv.offer(1, 0, isolate=True), {})
        vm.softnet = lambda: "/bin/true"
        self.assertEqual(inv.offer(1, 0, isolate=True, macos=False)["macos_free"], 0)
        self.assertEqual(inv.offer(1, 0, isolate=True, macos=True)["macos_free"], 2)

    def test_a_strangers_vm_is_cut_off_from_the_home_network(self):
        args = vm.run_args("tart", {"isolate": True, "work": "/w", "out": "/o"}, "clone")
        self.assertIn("--net-softnet", args)
        self.assertIn("--dir=work:/w:ro", args)
        self.assertNotIn("--net-softnet", vm.run_args("tart", {"out": "/o"}, "clone"))

    def test_the_mac_checks_again_whatever_the_scheduler_sends(self):
        told = []

        class LyingScheduler:
            def __init__(self):
                self.left = [{"id": "1a2b3c4d-0", "cmd": "echo owned", "need_gb": 1, "need_cores": 1}]

            def pull(self, agent, offer, machine=None, take=True, readings=None):
                return self.left.pop() if self.left else None

            def beats(self, agent, ids, readings=None):
                return ids

            def done(self, agent, piece_id, outcome, **details):
                told.append((piece_id, outcome, details.get("note")))
                return True

        policy.configure(only_vm=1, cool_down_s=0)
        a = Agent(LyingScheduler(), name="m", meter=ScriptedMeter(), machine=MACHINE, log=lambda *a: None,
                  yield_rule=simple_rule)
        self.addCleanup(a.shutdown)
        a.step()
        self.assertEqual(a.pieces, [])
        self.assertEqual(told, [("1a2b3c4d-0", "cut_off", "this Mac runs others' work only in a VM it trusts")])
        self.assertGreater(a._next_ask, time.time() + 30)                  # and that scheduler waits a while


class TheThirdReviewsFindings(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)

    def test_a_strangers_vm_is_told_to_stay_off_the_home_network(self):
        """What reaches the driver keeps this Mac's own fields: they must not be filtered away again."""
        from sparepool import runner
        captured = {}

        class FakeBox:
            def __init__(self, info, spec, work, out, agent, background=True, log_to=None):
                captured["spec"] = vm.driver_spec(spec, "c", info["cmd"], work, out, "", background)

        real = vm.make_box, vm.here
        self.addCleanup(lambda: vars(vm).update(make_box=real[0], here=real[1]))
        vm.make_box, vm.here = lambda base: FakeBox, lambda: vm        # a Mac's, on Windows too
        info = {"id": "1a2b3c4d-0", "cmd": "true", "need_gb": 2, "need_cores": 1, "isolate": True,
                "linux_only": True, "vm": json.dumps({"image": "ghcr.io/cirruslabs/ubuntu:latest", "work": "/x"})}
        p = runner.Piece(info, agent="m")
        self.addCleanup(lambda: __import__("shutil").rmtree(p.results, ignore_errors=True))
        spec = captured["spec"]
        self.assertTrue(spec["isolate"] and spec["linux_only"])
        self.assertIn("--net-softnet", vm.run_args("tart", spec, "c"))
        self.assertIsNone(spec["work"])                       # the job's own "work" never reached it

    def test_a_pack_name_that_is_not_a_sha_never_becomes_a_path(self):
        from sparepool.workspace import Workspaces
        ws = Workspaces(tempfile.mkdtemp(), None)
        for bad in ("../..", "../../Documents", "A" * 64, "0" * 63):
            with self.assertRaises(ValueError):
                ws.path(bad)
        self.assertTrue(ws.path("0" * 64).startswith(ws.root))

    def test_the_agent_refuses_a_piece_with_such_a_pack(self):
        told = []

        class LyingScheduler:
            left = [{"id": "1a2b3c4d-0", "cmd": "true", "need_gb": 1, "need_cores": 1, "bundle": "../.."}]

            def pull(self, agent, offer, machine=None, take=True, readings=None):
                return self.left.pop() if self.left else None

            def beats(self, agent, ids, readings=None):
                return ids

            def done(self, agent, piece_id, outcome, **details):
                told.append((outcome, details.get("note")))
                return True

        from sparepool.workspace import Workspaces
        policy.configure(cool_down_s=0)
        a = Agent(LyingScheduler(), name="m", meter=ScriptedMeter(), machine=MACHINE, log=lambda *a: None,
                  yield_rule=simple_rule, workspaces=Workspaces(tempfile.mkdtemp(), None))
        self.addCleanup(a.shutdown)
        a.step()
        self.assertEqual((a.pieces, a.parked), ([], []))
        self.assertEqual(told, [("failed", "its project pack is not named by a sha256")])


@unittest.skipIf(os.name == "nt", "Tart and its VMs are macOS only; the fake tart is a shell script")
class TheFourthReviewsDriver(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)
        before = os.environ.get("TART_HOME")                  # never the VMs this Mac really has
        self.addCleanup(lambda: os.environ.pop("TART_HOME") if before is None
                        else os.environ.update(TART_HOME=before))
        os.environ["TART_HOME"] = tempfile.mkdtemp()

    def has_vm(self, name):
        os.makedirs(os.path.join(os.environ["TART_HOME"], "vms", name))

    def asked(self, log, word):
        return [line.split()[1:] for line in open(log) if line.split()[0] == word]

    def fake_tart(self, os_name="linux", clone_ok=True):
        """A tart that records what it is asked, so the driver can run without VMs."""
        folder = tempfile.mkdtemp()
        log = os.path.join(folder, "calls")
        script = os.path.join(folder, "tart")
        with open(script, "w") as f:
            f.write("#!/bin/sh\necho \"$@\" >> %s\n" % log
                    + 'case "$1" in\n'
                    + '  clone) exit %d;;\n' % (0 if clone_ok else 1)
                    + '  get) echo \'{"OS": "%s"}\';;\n' % os_name
                    + '  run) sleep 1;;\n'
                    + "esac\nexit 0\n")
        os.chmod(script, 0o755)
        real = vm.tart
        self.addCleanup(setattr, vm, "tart", real)
        vm.tart = lambda: script
        return log

    def drive(self, **spec):
        out = tempfile.mkdtemp()
        path = out + ".vm.json"
        with open(path, "w") as f:
            json.dump(dict({"name": "sparepool-m-1a2b3c4d-0", "image": "ghcr.io/cirruslabs/ubuntu:latest",
                            "cmd": "true", "out": out}, **spec), f)
        return vm.drive(path), path

    def calls(self, log):
        return [line.split()[0] for line in open(log)] if os.path.exists(log) else []

    def test_a_clone_that_failed_touches_no_vm_of_that_name(self):
        log = self.fake_tart(clone_ok=False)
        code, path = self.drive()
        self.assertEqual(code, vm.SETUP_FAILED)
        self.assertEqual(self.calls(log), ["clone"])          # no stop, no delete of someone else's VM
        self.assertFalse(os.path.exists(vm.cloned_mark(path)))

    def test_a_macos_clone_never_boots_on_a_linux_only_mac(self):
        log = self.fake_tart(os_name="darwin")
        code, path = self.drive(linux_only=True)
        self.assertEqual(code, vm.SETUP_FAILED)
        self.assertNotIn("run", self.calls(log))              # refused before it booted
        self.assertEqual(self.calls(log)[-2:], ["stop", "delete"])   # and its own clone is cleaned up
        self.assertIn("only Linux", open(path[:-len(".vm.json")] + ".vm.failed").read())

    def test_the_ready_made_vm_is_copied_when_there_is_one(self):
        log = self.fake_tart(os_name="darwin")                # so it stops right after the copy
        self.drive(linux_only=True)
        self.assertEqual(self.asked(log, "clone")[0][0], sandbox.IMAGES["linux"])
        self.has_vm(sandbox.ready_name())
        os.unlink(log)
        self.drive(linux_only=True)
        self.assertEqual([c[0] for c in self.asked(log, "clone")], [sandbox.ready_name()])

    def test_another_image_is_never_swapped_for_it(self):
        self.has_vm(sandbox.ready_name())
        log = self.fake_tart(os_name="darwin")
        self.drive(linux_only=True, image="ghcr.io/cirruslabs/debian:latest")
        self.assertEqual([c[0] for c in self.asked(log, "clone")], ["ghcr.io/cirruslabs/debian:latest"])

    def test_a_ready_made_vm_that_cannot_be_copied_gives_way_to_the_image(self):
        self.has_vm(sandbox.ready_name())
        log = self.fake_tart(clone_ok=False)
        self.drive()
        self.assertEqual([c[0] for c in self.asked(log, "clone")], [sandbox.ready_name(), sandbox.IMAGES["linux"]])

    def test_making_one_takes_its_name_only_when_done_and_removes_the_last(self):
        self.has_vm("sparepool-ready-0123456789ab")
        self.has_vm("sparepool-ready-01234567-0")             # a clone of an agent that happens to be named "ready"
        log = self.fake_tart()
        self.assertEqual(vm.make_ready(), "")
        made = sandbox.ready_name()
        making = made.replace("ready", "making")
        self.assertEqual(self.asked(log, "rename"), [[making, made]])
        self.assertEqual(sorted(set(c[0] for c in self.asked(log, "delete"))),
                         sorted([making, "sparepool-ready-0123456789ab"]))
        self.assertIsNone(vm.ready())                         # (the fake tart makes no folder)

    def test_making_one_that_fails_leaves_the_last_one_be(self):
        self.has_vm("sparepool-ready-0123456789ab")
        log = self.fake_tart(clone_ok=False)
        self.assertTrue(vm.make_ready())
        self.assertNotIn(["sparepool-ready-0123456789ab"], self.asked(log, "delete"))
        self.assertEqual(self.asked(log, "rename"), [])

    def test_its_name_is_not_offered_nor_swept(self):
        self.assertTrue(sandbox.ready_name().startswith(vm.PREFIX))      # Inventory.images leaves these out
        self.assertFalse(vm.is_my_clone(sandbox.ready_name(), "ready"))


class TheFourthReviewsFindings(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)

    def test_the_tag_does_not_say_what_an_image_runs(self):
        self.assertEqual(policy.guess_guest("ghcr.io/cirruslabs/macos-sequoia-base:linux"), "darwin")
        self.assertEqual(policy.guess_guest("ghcr.io/cirruslabs/ubuntu:latest"), "linux")

    def test_only_scheduler_shaped_piece_ids(self):
        for good in ("1a2b3c4d-0", "deadbeef-1234567"):
            self.assertTrue(policy.is_piece_id(good), good)
        for bad in ("mini-abcdef12-1", "../../Library/LaunchAgents", "1A2B3C4D-0", "1a2b3c4d-0/x", None, 7):
            self.assertFalse(policy.is_piece_id(bad), bad)

    def test_the_vm_is_as_big_as_the_mac_agreed(self):
        from sparepool import runner
        captured = {}

        class FakeBox:
            def __init__(self, info, spec, **kw):
                captured.update(spec)

        real = vm.make_box, vm.here
        self.addCleanup(lambda: vars(vm).update(make_box=real[0], here=real[1]))
        vm.make_box, vm.here = lambda base: FakeBox, lambda: vm        # a Mac's, on Windows too
        info = {"id": "1a2b3c4d-0", "cmd": "true", "need_gb": 1, "need_cores": 1,
                "vm": json.dumps({"image": "i", "cpu": 64, "memory_gb": 64})}
        p = runner.Piece(info, agent="m")
        self.addCleanup(lambda: __import__("shutil").rmtree(p.results, ignore_errors=True))
        self.assertEqual((captured["cpu"], captured["memory_gb"]), (1, 1))

    def test_results_unpack_to_a_limit(self):
        import io
        import tarfile
        from sparepool import cli
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as tar:
            data = b"\0" * (3 << 20)
            t = tarfile.TarInfo("big")
            t.size = len(data)
            tar.addfile(t, io.BytesIO(data))
        packed.seek(0)
        with tarfile.open(fileobj=packed) as tar, self.assertRaises(OSError):
            ship.extract_results(tar, tempfile.mkdtemp(), limit=1 << 20)


class PacksStayInTheirFolder(unittest.TestCase):
    """A project pack from someone else is unpacked on the lending Mac: nothing may land or point outside."""

    def unpack(self, *entries):
        import io
        import tarfile
        packed = tempfile.NamedTemporaryFile(suffix=".tar", delete=False).name
        with tarfile.open(packed, "w") as tar:
            for name, kind, link in entries:
                t = tarfile.TarInfo(name)
                t.type, t.linkname = kind, link
                data = b"x" if kind == tarfile.REGTYPE else b""
                t.size, t.mode = len(data), 0o755
                tar.addfile(t, io.BytesIO(data) if data else None)
        sandbox = tempfile.mkdtemp()
        folder = os.path.join(sandbox, "a", "b", "project")
        os.makedirs(folder)
        try:
            with tarfile.open(packed) as tar:
                ship.safe_extract(tar, folder)
            refused = None
        except ValueError as e:
            refused = str(e)
        outside = sorted(os.path.relpath(os.path.join(d, f), sandbox) for d, _, fs in os.walk(sandbox) for f in fs
                         if not os.path.join(d, f).startswith(folder + os.sep))
        return refused, outside, folder

    def test_a_project_with_inner_links_and_scripts_unpacks(self):
        import tarfile
        refused, outside, folder = self.unpack(("src", tarfile.DIRTYPE, ""), ("src/run.sh", tarfile.REGTYPE, ""),
                                               ("latest", tarfile.SYMTYPE, "src/run.sh"))
        self.assertEqual((refused, outside), (None, []))
        self.assertTrue(os.access(os.path.join(folder, "latest"), os.X_OK))

    def test_plain_ways_out_are_refused(self):
        import tarfile
        for entries in ([("/etc/x", tarfile.REGTYPE, "")], [("x/../../y", tarfile.REGTYPE, "")],
                        [("l", tarfile.SYMTYPE, "/etc")], [("l", tarfile.SYMTYPE, "../..")],
                        [("h", tarfile.LNKTYPE, "a.py")], [("dev", tarfile.CHRTYPE, "")]):
            refused, outside, _ = self.unpack(*entries)
            self.assertTrue(refused, entries)
            self.assertEqual(outside, [], entries)

    def test_a_chain_of_links_cannot_climb_out(self):
        import tarfile
        refused, outside, _ = self.unpack(("t", tarfile.SYMTYPE, "."), ("s", tarfile.SYMTYPE, "t/.."),
                                          ("u", tarfile.SYMTYPE, "s/.."), ("./u/X", tarfile.REGTYPE, ""))
        self.assertTrue(refused or os.name == "nt")       # Windows makes these links inert
        self.assertEqual(outside, [])

    def test_a_link_in_another_case_cannot_climb_out(self):
        import tarfile
        refused, outside, _ = self.unpack(("t", tarfile.SYMTYPE, "."), ("S", tarfile.SYMTYPE, "t/.."),
                                          ("s/X", tarfile.REGTYPE, ""))
        self.assertTrue(refused or os.name == "nt")       # Windows makes these links inert
        self.assertEqual(outside, [])

    def test_a_later_link_cannot_turn_an_earlier_one_outward(self):
        import tarfile
        refused, outside, _ = self.unpack(("a", tarfile.SYMTYPE, "b/.."), ("b", tarfile.SYMTYPE, "."))
        self.assertTrue(refused or os.name == "nt")       # Windows makes these links inert
        self.assertEqual(outside, [])


if __name__ == "__main__":
    unittest.main()
