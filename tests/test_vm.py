"""VM pieces and results: where a VM piece may go, and what comes back from $SPAREPOOL_OUT."""
import json
import os
import tempfile
import time
import unittest

from sparepool import cli, policy, vm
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
        inv = vm.Inventory()
        inv._list, inv._at = None, time.time() + 3600        # as if `tart list` had just failed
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
            skipped = cli._extract(tar, folder)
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
        self.assertTrue(policy.suits(vm_piece("mine"), offer, MAC))          # the owner's own image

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


class PacksStayInTheirFolder(unittest.TestCase):
    def check(self, *members):
        import tarfile
        from sparepool import ship
        links, out = set(), []
        for name, kind, link in members:
            t = tarfile.TarInfo(name)
            t.type, t.linkname = kind, link
            out.append(ship.unsafe(t, links))
        return out

    def test_files_folders_and_inner_links_are_fine(self):
        import tarfile
        self.assertEqual(self.check(("src", tarfile.DIRTYPE, ""), ("src/a.py", tarfile.REGTYPE, ""),
                                    ("latest", tarfile.SYMTYPE, "src/a.py")), ["", "", ""])

    def test_anything_reaching_out_is_refused(self):
        import tarfile
        self.assertTrue(all(self.check(("/etc/x", tarfile.REGTYPE, ""))))
        self.assertTrue(all(self.check(("a/../../x", tarfile.REGTYPE, ""))))
        self.assertTrue(all(self.check(("l", tarfile.SYMTYPE, "/etc"))))
        self.assertTrue(all(self.check(("l", tarfile.SYMTYPE, "../.."))))
        self.assertTrue(all(self.check(("h", tarfile.LNKTYPE, "a.py"))))
        self.assertTrue(all(self.check(("dev", tarfile.CHRTYPE, ""))))
        self.assertEqual(self.check(("s", tarfile.SYMTYPE, "."), ("s/l", tarfile.SYMTYPE, "../f"))[1],
                         "holds a path that passes through one of its own links")


if __name__ == "__main__":
    unittest.main()
