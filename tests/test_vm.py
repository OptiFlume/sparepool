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


if __name__ == "__main__":
    unittest.main()
