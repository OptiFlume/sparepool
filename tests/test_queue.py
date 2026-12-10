"""The queue of tests: what a test wants, which machine gets it, and the commands that fill and change the queue."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

from sparepool import catalog, cli, policy
from sparepool.agent import Agent
from sparepool.client import Client
from sparepool.scheduler import Store

from .helpers import MACHINE, SLEEP_30, TRUE, Pool, ScriptedMeter, py, reading, simple_rule

OFFER = {"gb": 8.0, "cores": 4, "away": True, "direct": True, "has": [], "alone": [], "clock": 12 * 60}


def piece(**want):
    return {"cmd": TRUE, "direct": True, "need_gb": 1, "need_cores": 1, "want": want}


class Wants(unittest.TestCase):
    def suits(self, want, **offer):
        return policy.suits(piece(**want), dict(OFFER, **offer), MACHINE)

    def test_a_test_goes_only_where_what_it_needs_is(self):
        self.assertFalse(self.suits({"has": ["xcode"]}))
        self.assertTrue(self.suits({"has": ["xcode"]}, has=["account", "xcode"]))

    def test_two_tests_that_share_something_never_run_side_by_side(self):
        self.assertTrue(self.suits({"alone": "screen"}))
        self.assertFalse(self.suits({"alone": "screen"}, alone=["screen"]))
        old = {k: v for k, v in OFFER.items() if k != "alone"}      # an agent from before: it may be running one
        self.assertFalse(policy.suits(piece(alone="screen"), old, MACHINE))

    def test_a_test_that_starts_macos_vms_waits_for_room_for_them(self):
        self.assertFalse(self.suits({"mac_vms": 2}, macos_free=1))
        self.assertTrue(self.suits({"mac_vms": 2}, macos_free=2))

    def test_hours_are_the_machines_own(self):
        self.assertFalse(self.suits({"hours": "22:00-07:00"}))
        self.assertTrue(self.suits({"hours": "22:00-07:00"}, clock=23 * 60))
        self.assertFalse(self.suits({"hours": "22:00-07:00"}, clock=None))

    def test_what_cannot_be_wanted_is_refused(self):
        for wrong in ({"nonsense": 1}, {"mac_vms": "2"}, {"hours": "away"}, {"hours": "25:00-07:00"}, ["has"]):
            with self.assertRaises(ValueError, msg=wrong):
                policy.want_text(wrong)
        self.assertIsNone(policy.want_text({"has": [], "alone": ""}))

    def test_an_own_test_uses_the_machines_own_room_and_nothing_else_does(self):
        short = dict(OFFER, gb=0.0, cores=0, own_gb=12.0, own_cores=6)
        self.assertTrue(policy.suits(piece(kept=True), short, MACHINE))
        self.assertFalse(policy.suits(piece(), short, MACHINE))
        self.assertFalse(policy.suits(piece(kept=True), dict(OFFER, gb=0.0), MACHINE))     # its owner did not agree


class Handing(unittest.TestCase):
    def setUp(self):
        self.store = Store()

    def pull(self, name="mac", **offer):
        got = self.store.pull(name, dict(OFFER, **offer), MACHINE)
        return got and got["id"]

    def test_a_test_for_one_machine_is_given_to_no_other(self):
        job = self.store.add_job("t", [piece(machine="studio")])
        self.assertIsNone(self.pull("air"))
        self.assertEqual(self.pull("studio"), job + "-0")

    def test_one_moved_to_the_front_goes_before_a_longer_one(self):
        self.store.add_job("long", [dict(piece(), est_s=999)])
        short = self.store.add_job("short", [dict(piece(), est_s=1)])
        self.assertEqual(self.store.move_first(short), 1)
        self.assertEqual(self.pull(), short + "-0")

    def test_one_taken_out_never_runs_and_one_running_is_no_longer_its_machines(self):
        job = self.store.add_job("t", [piece(), piece()])
        running = self.pull()
        self.assertEqual(self.store.take_out(job), 2)
        self.assertIsNone(self.pull())
        self.assertEqual(self.store.beat_many("mac", [running]), [])
        self.assertEqual(self.store.take_out(job), 0)

    def test_another_groups_queue_cannot_be_seen_or_changed(self):
        group, _ = self.store.add_group("theirs")
        job = self.store.add_job("t", [piece()])
        self.store.keep_tests("shop", {"tests": {}})
        self.assertEqual(self.store.queue(group)["going"], [])
        self.assertEqual(self.store.tests(group), {})
        self.assertEqual((self.store.take_out(job, group), self.store.move_first(job, group)), (0, 0))

    def test_a_test_with_wants_gets_no_second_run(self):
        self.store.slow_min_s, self.store.slow_factor = 0, 0.0
        self.store.add_job("t", [dict(piece(alone="screen"), timed=True, est_s=0.0)])
        self.pull("mac-a")
        time.sleep(0.01)
        self.assertIsNone(self.pull("mac-b"))

    def test_a_pool_file_from_before_the_queue_still_opens(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "pool.db")
        old = Store(path)
        job = old.add_job("t", [piece()])
        for table, column in (("pieces", "want"), ("jobs", "about")):
            try:
                old._db.execute("alter table %s drop column %s" % (table, column))
            except Exception:
                self.skipTest("this SQLite cannot take a column away")
        old._db.close()
        self.assertEqual(Store(path).queue()["going"][0]["id"], job)


class Door(unittest.TestCase):
    def test_a_lend_key_may_not_see_or_change_the_queue(self):
        pool = Pool()
        self.addCleanup(pool.close)
        air = Client(pool.client.url, pool.store.add_key("air", "lend"))
        for ask in (air.queue, air.tests, lambda: air.change_queue("remove", "x"), lambda: air.keep_tests("p", {})):
            with self.assertRaises(urllib.error.HTTPError) as e:
                ask()
            self.assertEqual(e.exception.code, 403)


class OwnTests(unittest.TestCase):
    """On a machine set to own_tests, a kept test goes on while memory is short, and other work gives way."""

    def setUp(self):
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)

    def agent(self, *readings):
        agent = Agent(self.pool.client, "mac", meter=ScriptedMeter(*readings), machine=MACHINE, yield_rule=simple_rule)
        self.addCleanup(lambda: [p.stop() for p in agent.pieces])
        return agent

    def test_it_starts_and_goes_on_when_memory_is_short(self):
        policy.configure(allow_direct=1, own_tests=1)
        job = self.pool.client.submit("t", [dict(piece(kept=True), cmd=SLEEP_30, need_gb=10)])
        agent = self.agent(reading(pressure=2, free=0.1), reading(pressure=4, free=0.1), reading(pressure=4, free=0.1))
        for _ in range(3):
            agent.step()
        self.assertEqual([p.info["id"] for p in agent.pieces], [job + "-0"])
        self.assertFalse(agent.pieces[0].paused)

    def test_other_work_beside_it_gives_way(self):
        policy.configure(allow_direct=1, own_tests=1)
        own = self.pool.client.submit("own", [dict(piece(kept=True), cmd=SLEEP_30)])
        self.pool.client.submit("other", [dict(piece(), cmd=SLEEP_30)])
        agent = self.agent(reading(), reading(pressure=4))
        agent.step()
        self.assertEqual(len(agent.pieces), 2)
        agent.step()
        self.assertEqual([p.info["job"] for p in agent.pieces], [own])

    def test_without_the_owners_yes_it_is_like_any_other_work(self):
        policy.configure(allow_direct=1)
        self.pool.client.submit("t", [dict(piece(kept=True), cmd=SLEEP_30)])
        agent = self.agent(reading(), reading(pressure=4))
        agent.step()
        self.assertEqual(len(agent.pieces), 1)
        agent.step()
        self.assertEqual(agent.pieces, [])


UNIT = {"proves": "It adds up", "run": "echo adding", "in": "folder", "machine": "mac", "folder": "/tmp"}


class Catalog(unittest.TestCase):
    def wrong(self, **fields):
        with self.assertRaises(catalog.Wrong) as e:
            catalog.checked({"project": "shop", "tests": {"unit": dict(UNIT, **fields)}})
        return str(e.exception)

    def test_a_mistake_in_the_file_is_named(self):
        self.assertIn("no field called onn", self.wrong(onn="mac"))
        self.assertIn("proves", self.wrong(proves=""))
        self.assertIn("machine", self.wrong(machine=""))
        self.assertIn("hours", self.wrong(hours="whenever"))
        self.assertIn("kept", self.wrong(kept=1))
        self.assertIn("not Windows", self.wrong(**{"in": "sandbox", "on": "windows"}))

    def test_what_is_given_reaches_the_shell_as_one_word(self):
        test = dict(UNIT, run="check {package}", asks={"package": "the .pkg"})
        self.assertEqual(catalog.fill(test, {"package": "a b; rm x"}), "check 'a b; rm x'")
        for given in ({}, {"package": "x", "other": "y"}):
            with self.assertRaises(catalog.Wrong):
                catalog.fill(test, given)

    @unittest.skipIf(sys.platform == "win32", "a POSIX shell")
    def test_a_missing_prerequisite_ends_it_before_the_test_runs(self):
        def run(**fields):
            out = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, out, True)
            done = subprocess.run(["sh", "-c", catalog.command(dict(UNIT, **fields))], capture_output=True, text=True,
                                  env=dict(os.environ, SPAREPOOL_OUT=out))
            return done, os.listdir(out)
        done, _ = run(needs={"a unicorn": "false"})
        one = {"exit_code": done.returncode, "output": done.stdout}
        self.assertEqual(catalog.not_ready(one), "it needs a unicorn")
        self.assertNotIn("adding", done.stdout)
        done, _ = run(folder="/no/such")
        self.assertIn("no folder /no/such", catalog.not_ready({"exit_code": done.returncode, "output": done.stdout}))
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        done, kept = run(folder=folder, run="echo x > report; exit 3", keep=["report", "gone"], needs={"sh": "true"})
        self.assertEqual((done.returncode, kept), (3, ["report"]))

    @unittest.skipIf(sys.platform == "win32", "a POSIX shell")
    def test_a_folder_that_has_moved_on_since_it_was_queued_is_not_tested(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        git = ["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(git + ["init", "-q"], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "one"], check=True)
        commit, changed = catalog.version(folder)
        self.assertFalse(changed)
        cmd = catalog.command(dict(UNIT, folder=folder), version=commit)
        self.assertEqual(subprocess.run(["sh", "-c", cmd], capture_output=True).returncode, 0)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "two"], check=True)
        self.assertEqual(subprocess.run(["sh", "-c", cmd], capture_output=True).returncode, catalog.NOT_READY)


class Commands(unittest.TestCase):
    def setUp(self):
        self.home, self.folder = (os.path.realpath(tempfile.mkdtemp()) for _ in range(2))
        for d in (self.home, self.folder):
            self.addCleanup(shutil.rmtree, d, True)
        self.addCleanup(policy.reset)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder)
        self.pool = Pool()
        self.addCleanup(self.pool.close)
        for p in (mock.patch.object(cli, "HOME", self.home),
                  mock.patch.object(cli, "_client", lambda url=None: self.pool.client)):
            p.start()
            self.addCleanup(p.stop)
        self.tests(unit=dict(UNIT, run=py("print(6 * 7)"), folder=self.folder),
                   pkg=dict(UNIT, run="true {package}", asks={"package": "the .pkg"}))

    def tests(self, **tests):
        with open(os.path.join(self.folder, catalog.FILE), "w") as f:
            json.dump({"project": "shop", "tests": tests}, f)

    def say(self, *words):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                cli.main(list(words))
            except SystemExit as e:
                out.write(str(e.code))
        return out.getvalue()

    def lend(self):
        policy.configure(allow_direct=1)
        agent = Agent(self.pool.client, "mac", meter=ScriptedMeter(), machine=MACHINE)
        self.addCleanup(lambda: [p.stop() for p in agent.pieces])
        deadline = time.time() + 20
        while time.time() < deadline:
            agent.step()
            if self.pool.client.status()["pieces"].get("ok") or self.pool.client.status()["pieces"].get("failed"):
                return
            time.sleep(0.1)
        self.fail("nothing ran")

    @unittest.skipIf(sys.platform == "win32", "a POSIX shell")
    def test_a_test_is_queued_runs_and_shows_how_it_ended(self):
        self.assertIn("Queued shop/unit", self.say("queue", "add", "unit"))
        self.assertIn("no machine is lending", self.say("queue"))
        self.lend()
        said = self.say("queue")
        self.assertIn("passed", said)
        self.assertIn("Waiting: nothing", said)

    @unittest.skipIf(sys.platform == "win32", "a POSIX shell")
    def test_a_test_that_could_not_run_is_told_from_one_that_failed(self):
        self.tests(unit=dict(UNIT, needs={"a unicorn": "false"}))
        self.say("queue", "add", "unit")
        self.lend()
        said = self.say("queue")
        self.assertIn("not ready shop/unit", said)
        self.assertIn("it needs a unicorn", said)
        self.assertNotIn("FAILED", said)

    def test_queued_from_another_checkout_it_tests_that_one(self):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "-C", self.folder]
        subprocess.run(git + ["init", "-q"], check=True)
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "one"], check=True)
        other = os.path.join(self.home, "branch")
        subprocess.run(git + ["worktree", "add", "-q", other], check=True)
        os.chdir(other)
        with mock.patch.object(cli, "_name_here", lambda: "mac"):
            self.say("queue", "add", "unit")
        about = self.pool.client.queue()["going"][0]["about"]
        self.assertEqual((os.path.realpath(about["folder"]), len(about["version"])), (other, 40))

    def test_the_same_test_is_not_queued_twice(self):
        self.say("queue", "add", "unit")
        self.assertIn("already waiting", self.say("queue", "add", "unit"))
        self.assertIn("Queued", self.say("queue", "add", "unit", "--again"))

    def test_all_leaves_out_what_must_be_asked_for(self):
        said = self.say("queue", "add", "--all")
        self.assertIn("shop/unit", said)
        self.assertNotIn("shop/pkg", said)
        self.assertIn("package=... (the .pkg)", self.say("queue", "add", "pkg"))

    def test_shared_tests_are_queued_from_anywhere(self):
        self.say("tests", "share")
        os.chdir(self.home)
        self.assertIn("It adds up", self.say("tests"))
        self.assertIn("Queued shop/unit", self.say("queue", "add", "shop/unit"))
        self.assertIn("no test called shop/gone", self.say("queue", "add", "shop/gone"))

    def test_one_is_moved_first_and_taken_out(self):
        self.say("queue", "add", "unit")
        job = self.pool.client.queue()["going"][0]["id"]
        self.assertIn("goes first", self.say("queue", "first", job))
        self.assertIn("out of the queue", self.say("queue", "remove", job))
        self.assertIn("taken out", self.say("queue"))
        self.assertNotIn("FAILED", self.say("queue"))
        self.assertIn("No job", self.say("queue", "remove", job))

    def test_waiting_says_what_for(self):
        self.tests(unit=dict(UNIT, has=["xcode"]), busy=dict(UNIT, machine="studio"))
        self.say("queue", "add", "unit", "busy")
        self.pool.client.pull("mac", dict(OFFER), MACHINE)
        said = self.say("queue")
        self.assertIn("no machine here says it has xcode", said)
        self.assertIn("Waiting for studio, which is not lending", said)


if __name__ == "__main__":
    unittest.main()
