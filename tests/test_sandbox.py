"""The rule for running a piece on the machine itself, outside a sandbox, and how the request travels."""
import contextlib
import io
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from sparepool import cli, policy, sandbox, scheduler, vm
from sparepool.agent import Agent

from . import REAL_MAY_RUN_DIRECTLY, REAL_SAYS_WHERE
from .helpers import MACHINE, Pool, ScriptedMeter, py, simple_rule

MAC = {"os": "darwin", "memory_gb": 32, "cores": 10}
OFFER = {"gb": 8.0, "cores": 4, "away": True}
ALLOWS = dict(OFFER, direct=True)
PIECE = {"need_gb": 1, "need_cores": 1}


class RealRule(unittest.TestCase):
    def setUp(self):
        stand_in = policy.may_run_directly
        self.addCleanup(setattr, policy, "may_run_directly", stand_in)
        policy.may_run_directly = REAL_MAY_RUN_DIRECTLY


class Rule(RealRule):
    def test_a_machine_as_installed_runs_nothing_directly(self):
        self.assertEqual(policy.DEFAULTS["allow_direct"], 0)
        self.assertFalse(policy.suits(dict(PIECE, direct=1), dict(OFFER, direct=False), MAC))
        self.assertFalse(policy.suits(dict(PIECE, direct=1), OFFER, MAC))    # an older agent says nothing

    def test_the_owners_yes_alone_is_not_enough(self):
        self.assertFalse(policy.suits(PIECE, ALLOWS, MAC))

    def test_the_sender_asks_and_the_owner_allows(self):
        self.assertTrue(policy.suits(dict(PIECE, direct=1), ALLOWS, MAC))

    def test_windows_work_has_no_sandbox_to_go_to_but_still_needs_the_owner(self):
        piece, pc = dict(PIECE, os="win32"), dict(MAC, os="win32")
        self.assertTrue(policy.suits(piece, ALLOWS, pc))
        self.assertFalse(policy.suits(piece, OFFER, pc))

    def test_work_for_any_system_does_not_go_directly_just_because_a_pc_asked(self):
        self.assertFalse(policy.suits(PIECE, ALLOWS, dict(MAC, os="win32")))

    def test_a_sandboxed_piece_needs_no_permission(self):
        piece = dict(PIECE, os="darwin", vm={"image": "ghcr.io/x/ubuntu:latest"})
        self.assertTrue(policy.suits(piece, dict(OFFER, vm_slots=1, macos_free=1), MAC))

    def test_strangers_work_never_runs_directly(self):
        self.assertFalse(policy.suits(dict(PIECE, direct=1), dict(ALLOWS, only_vm=True), MAC))


class Placement(RealRule):
    def setUp(self):
        super().setUp()
        self.store = scheduler.Store(":memory:")

    def test_the_request_reaches_the_machine(self):
        self.store.add_job("j", [{"cmd": "true", "direct": True}])
        piece = self.store.pull("mac", ALLOWS, MAC)
        self.assertEqual((piece["cmd"], piece["direct"]), ("true", 1))

    def test_pieces_that_differ_only_in_the_request_stay_apart(self):
        self.store.add_job("j", [{"cmd": "echo asks", "direct": True}, {"cmd": "echo quiet"}])
        self.assertEqual(self.store.pull("mac", ALLOWS, MAC)["cmd"], "echo asks")
        self.assertIsNone(self.store.pull("mac", ALLOWS, MAC))


class RealAgent(RealRule):
    def setUp(self):
        super().setUp()
        policy.reset()
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)
        self.job = self.pool.client.submit("one", [{"cmd": py("print('ran')"), "direct": True}])

    def agent(self):
        agent = Agent(self.pool.client, name="testmac", meter=ScriptedMeter(), machine=MACHINE,
                      log=lambda *a: None, yield_rule=simple_rule)
        self.addCleanup(agent.shutdown)
        return agent

    def test_it_waits_until_the_owner_allows_it(self):
        self.agent().step()
        self.assertEqual(self.pool.client.job(self.job)["counts"], {"waiting": 1})

    def test_it_runs_once_the_owner_allows_it(self):
        policy.configure(allow_direct=1)
        agent, deadline = self.agent(), time.time() + 20
        while not self.pool.client.job(self.job)["done"] and time.time() < deadline:
            agent.step()
            time.sleep(0.1)
        self.assertEqual(self.pool.client.job(self.job)["counts"], {"ok": 1})


class Sent(unittest.TestCase):
    """What `sparepool submit` and `sparepool pytest` really send."""

    def setUp(self):
        self.pool = Pool()
        self.addCleanup(self.pool.close)
        real = cli._client
        self.addCleanup(setattr, cli, "_client", real)
        cli._client = lambda url=None: self.pool.client
        self.project = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.project, "tests"))
        with open(os.path.join(self.project, "tests", "test_a.py"), "w") as f:
            f.write("def test_a(): pass\n")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com",
                                                    "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", self.project] + args, check=True)

    def send(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            cli.main(list(args))
        self.said = err.getvalue()
        return self.pool.client.job(self.pool.client.status()["jobs"][0]["id"])

    def piece(self, *args):
        piece = self.send(*args)["pieces"][0]
        return piece, vm.spec_of(piece)

    def test_a_run_goes_in_a_linux_vm_unless_it_says_otherwise(self):
        piece, spec = self.piece("submit", "--cmd", "true")
        self.assertEqual(spec, sandbox.vm_for(None))
        self.assertEqual((spec["guest"], piece["os"], piece["direct"]), ("linux", "darwin", 0))
        self.assertEqual((piece["need_gb"], piece["need_cores"]), (2.0, 2))

    def test_asking_for_a_mac_gets_a_macos_vm(self):
        _, spec = self.piece("submit", "--os", "darwin", "--cmd", "true")
        self.assertEqual(spec["guest"], "darwin")

    def test_direct_gets_none(self):
        piece, spec = self.piece("submit", "--direct", "--os", "darwin", "--cmd", "true")
        self.assertEqual((spec, piece["direct"], piece["os"]), (None, 1, "darwin"))

    def test_windows_work_must_be_sent_directly_because_there_is_no_sandbox(self):
        with self.assertRaisesRegex(SystemExit, "--direct"):
            self.send("submit", "--os", "win32", "--cmd", "true")
        piece, spec = self.piece("submit", "--direct", "--os", "win32", "--cmd", "true")
        self.assertEqual((spec, piece["direct"], piece["os"]), (None, 1, "win32"))

    def test_both_a_sandbox_and_none_is_refused(self):
        with self.assertRaises(SystemExit):
            self.send("submit", "--direct", "--vm", "ghcr.io/x/ubuntu:latest", "--cmd", "true")

    def test_a_size_too_small_for_a_vm_is_raised(self):
        self.assertEqual(self.piece("submit", "--need-gb", "0.25", "--cmd", "true")[0]["need_gb"], 1.0)

    def test_the_project_is_sent_along(self):
        job = self.send("submit", "--cwd", self.project, "--cmd", "ls")
        self.assertTrue(job["bundle"])

    def test_a_job_file_is_sandboxed_too(self):
        path = os.path.join(self.project, "job.json")
        with open(path, "w") as f:
            f.write('{"pieces": [{"cmd": "a"}, {"cmd": "b", "direct": true, "cwd": "/somewhere"}]}')
        boxed, direct = self.send("submit", path)["pieces"]
        self.assertEqual((vm.spec_of(boxed)["guest"], vm.spec_of(direct)), ("linux", None))

    def test_a_job_file_that_needs_a_folder_on_the_machine_must_ask(self):
        path = os.path.join(self.project, "job.json")
        with open(path, "w") as f:
            f.write('{"pieces": [{"cmd": "a", "cwd": "/somewhere"}]}')
        with self.assertRaises(SystemExit):
            self.send("submit", path)

    def test_a_test_suite_goes_in_a_linux_vm_with_pytest_put_in_it(self):
        job = self.send("pytest", "--cwd", self.project)
        piece = job["pieces"][0]
        self.assertEqual(vm.spec_of(piece)["guest"], "linux")
        self.assertTrue(job["bundle"])
        self.assertIsNone(job["setup"])                        # never a setup on the Mac itself
        self.assertIn("pip install -q pytest", piece["cmd"])
        self.assertEqual(sandbox.command(piece["cmd"]), "python3 -m pytest -q tests/test_a.py")
        from sparepool.adapters import pytest as adapter
        self.assertEqual(adapter.files_of(piece), ["tests/test_a.py"])

    def test_a_suites_own_setup_replaces_ours(self):
        piece, _ = self.piece("pytest", "--cwd", self.project, "--setup", "make deps")
        self.assertEqual(piece["cmd"], "make deps" + sandbox.READY + "python3 -m pytest -q tests/test_a.py")

    def test_a_suite_run_directly_is_as_it_was(self):
        piece, spec = self.piece("pytest", "--direct", "--cwd", self.project, "--python", "/a/python")
        self.assertEqual((spec, piece["cmd"], piece["need_gb"]), (None, "/a/python -m pytest -q tests/test_a.py", 1.0))

    def test_a_python_the_sandbox_cannot_see_is_refused(self):
        with self.assertRaises(SystemExit):
            self.send("pytest", "--cwd", self.project, "--python", "/a/python")

    def test_the_shell_that_gets_pytest_ready_is_well_formed(self):
        done = subprocess.run(["sh", "-n", "-c", sandbox.prepared(sandbox.PYTEST, "true")], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_a_run_nothing_can_take_says_why(self):
        self.send("submit", "--cmd", "true")
        self.assertIn("no machine is lending", self.said)
        self.pool.client.pull("mac", dict(OFFER), MAC)         # it lends, but has no Tart
        self.send("submit", "--cmd", "true")
        self.assertIn("run `sparepool sandbox`", self.said)
        self.send("submit", "--direct", "--cmd", "true")
        self.assertIn("allow_direct=1", self.said)

    def test_a_run_with_no_room_says_so_and_one_with_room_says_nothing(self):
        self.pool.client.pull("mac", dict(OFFER, vm_slots=2, cores=0), MAC)
        self.send("submit", "--cmd", "true")
        self.assertIn("2 GB and 2 cores", self.said)
        self.pool.client.pull("mac", dict(OFFER, vm_slots=0, held=""), MAC)
        self.send("submit", "--cmd", "true")
        self.assertEqual(self.said, "")


class TheOwnersOwnVms(RealRule):
    """A sandbox is offered from the start, so a Mac's own VMs, and what is signed in inside them, must not be."""

    def agent(self, pool):
        agent = Agent(pool.client, name="testmac", meter=ScriptedMeter(), machine=MACHINE,
                      log=lambda *a: None, yield_rule=simple_rule)
        self.addCleanup(agent.shutdown)
        agent.vms.offer = lambda *a, **k: {"vm_slots": 2, "macos_free": 2, "vm_images": {"my-own-vm": "darwin"}}
        return agent

    def setUp(self):
        super().setUp()
        policy.reset()
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)

    def test_their_names_are_not_told_and_they_are_not_run(self):
        job = self.pool.client.submit("one", [{"cmd": "true", "vm": {"image": "my-own-vm"}}])
        self.agent(self.pool).step()
        status = self.pool.client.status()
        self.assertNotIn("my-own-vm", repr(status["agents"]))
        self.assertEqual(self.pool.client.job(job)["counts"], {"waiting": 1})

    def test_a_scheduler_that_sends_one_anyway_is_refused(self):
        job = self.pool.client.submit("one", [{"cmd": "true", "vm": {"image": "my-own-vm"}}])
        real = policy.suits
        self.addCleanup(setattr, policy, "suits", real)
        policy.suits = lambda *a: True                          # a scheduler that keeps no rules
        agent = self.agent(self.pool)
        agent.step()
        self.assertEqual(agent.pieces, [])
        self.assertEqual(self.pool.client.job(job)["pieces"][0]["cut_offs"], 1)


    def test_a_setup_command_for_a_sandboxed_piece_does_not_run_on_the_machine(self):
        """A setup runs on the machine itself, so a scheduler cannot use one to get round the sandbox."""
        agent, told = self.agent(self.pool), []
        info = {"id": "0123abcd-0", "cmd": "true", "vm": '{"image": "ghcr.io/x/y"}', "bundle": "a" * 64,
                "setup": "touch owned", "need_gb": 1, "need_cores": 1, "job": "0123abcd"}
        agent.client = mock.Mock(wraps=self.pool.client)
        agent.client.pull = lambda *a, **k: dict(info)
        agent.workspaces = mock.Mock()
        agent._tell = lambda *a: told.append(a)
        agent.step()
        self.assertEqual([t[:2] for t in told], [("0123abcd-0", "cut_off")])
        self.assertFalse(agent.workspaces.fetch.called)
        self.assertEqual(agent.parked, [])


class BeforeSandboxes(unittest.TestCase):
    """What a sparepool from before sandboxes sends: work that says nothing of where it may run."""

    def setUp(self):
        self.addCleanup(setattr, policy, "says_where", policy.says_where)
        policy.says_where = REAL_SAYS_WHERE

    def test_is_refused_in_words_and_not_left_waiting_for_ever(self):
        store = scheduler.Store(":memory:")
        with self.assertRaisesRegex(ValueError, "install it again"):
            store.add_job("old", [{"cmd": "true"}])
        for piece in ({"direct": True}, {"vm": {"image": "ghcr.io/x/y"}}, {"os": "win32"}):
            store.add_job("new", [dict(piece, cmd="true")])

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35), "this SQLite cannot drop a column")
    def test_what_waits_when_the_coordinator_is_updated_ends(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "pool.db")
            store = scheduler.Store(path)
            jobs = [store.add_job(n, [dict(p, cmd="true")]) for n, p in
                    (("plain", {"direct": True}), ("boxed", {"vm": {"image": "ghcr.io/x/y"}}))]
            store._db.execute("alter table pieces drop column direct")        # the file as 0.4.0 left it
            store._db.close()
            store = scheduler.Store(path)
            plain, boxed = [store.job(j)["pieces"][0] for j in jobs]
            self.assertEqual((plain["state"], boxed["state"]), ("failed", "waiting"))
            self.assertIn("install it again", plain["note"])
            store._db.close()


class OwnersVM(unittest.TestCase):
    """A slash does not make a name a registry's: to Tart these are the machine owner's own VM."""
    TRICKS = ("dev/", "x/../dev", "dev/../dev", "dev/.", "ghcr.io/../dev", "ghcr.io/x/..", "dev/x", "ghcr.io//dev")

    def test_is_never_reached_by_a_name_that_looks_like_a_registrys(self):
        offer = {"gb": 9, "cores": 9, "vm_slots": 2, "macos_free": 2}
        for image in self.TRICKS:
            piece = {"need_gb": 1, "need_cores": 1, "vm": {"image": image}}
            self.assertFalse(vm.is_remote(image), image)
            self.assertFalse(policy.suits(piece, offer, MACHINE), image)
            with self.assertRaises(ValueError, msg=image):
                scheduler.Store(":memory:").add_job("one", [dict(piece, cmd="true")])

    def test_real_registry_names_still_work(self):
        for image in ("ghcr.io/cirruslabs/ubuntu:latest", "ghcr.io/a/b/c_d-e:1.2", "localhost:5000/x", "10.0.0.4:5000/x/y",
                      "ghcr.io/x/y@sha256:" + "a" * 64):
            self.assertTrue(vm.is_remote(image), image)


class Waiting(unittest.TestCase):
    """A run that waits says what for."""
    PIECE = {"state": "waiting", "vm": {"image": "x"}, "need_gb": 2, "need_cores": 2}

    def why(self, *offers, pieces=None):
        agents = [{"name": "mac-%d" % n, "offer": o, "seen": 100} for n, o in enumerate(offers)]
        return sandbox.why_waiting(pieces or [self.PIECE], {"agents": agents, "now": 110})

    def test_for_room(self):
        self.assertEqual(self.why({"gb": 0, "cores": 1, "vm_slots": 2}, {"gb": 1.5, "cores": 4, "vm_slots": 2}),
                         "Waiting for room: it needs 2 GB and 2 cores. mac-1, the roomiest machine here, has 1.5 GB "
                         "and 4 cores to spare right now.")
        self.assertEqual(self.why({"gb": 3, "cores": 4, "vm_slots": 2}), "")

    def test_for_a_machine_or_a_sandbox_or_leave(self):
        self.assertIn("no machine is lending", self.why({"gb": 9, "cores": 9, "vm_slots": 2, "held": "paused"}))
        self.assertIn("sparepool sandbox", self.why({"gb": 9, "cores": 9}))
        self.assertIn("allow_direct", self.why({"gb": 9, "cores": 9, "vm_slots": 2}, pieces=[dict(self.PIECE, vm=None)]))


if __name__ == "__main__":
    unittest.main()
