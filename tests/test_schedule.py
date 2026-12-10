"""When a machine lends: its owner's schedule, in the agent, the command and the page's words."""
import contextlib
import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

from sparepool import cli, policy
from sparepool.agent import Agent

from .helpers import MACHINE, TRUE, Pool, ScriptedMeter, py, reading


def at(hour, minute=0):
    return mock.patch.object(policy, "now_minutes", lambda: hour * 60 + minute)


class Words(unittest.TestCase):
    def test_hours_are_read_as_people_write_them(self):
        for typed, kept in (("22:00-07:00", "22:00-07:00"), ("10pm-7am", "22:00-07:00"), ("10 pm to 7 am", "22:00-07:00"),
                            ("from 9am until 5:30pm", "09:00-17:30"), ("noon-midnight", "12:00-00:00"),
                            ("12am-12pm", "00:00-12:00"), ("nights", "22:00-07:00"), ("Any time", "any time"),
                            ("any-time", "any time"), ("anytime", "any time"), ("always", "any time"),
                            ("Away", "away")):
            self.assertEqual(policy.read_when(typed), kept, typed)

    def test_what_is_not_a_schedule_is_refused(self):
        for typed in ("", "sometimes", "25:00-03:00", "10:75-11:00", "13pm-2pm", "0am-2am", "9am-9am", "24:30-01:00", "9am"):
            with self.assertRaises(ValueError, msg=typed):
                policy.read_when(typed)

    def test_hours_past_midnight(self):
        for clock, inside in ((21 * 60 + 59, False), (22 * 60, True), (0, True), (6 * 60 + 59, True), (7 * 60, False)):
            self.assertEqual(policy.inside_hours("22:00-07:00", clock), inside, clock)
        for clock, inside in ((8 * 60 + 59, False), (9 * 60, True), (17 * 60 - 1, True), (17 * 60, False), (0, False)):
            self.assertEqual(policy.inside_hours("09:00-17:00", clock), inside, clock)
        self.assertTrue(policy.inside_hours("12:00-00:00", 23 * 60 + 59))
        self.assertFalse(policy.inside_hours("12:00-00:00", 0))

    def test_it_is_said_plainly(self):
        self.assertEqual(policy.say_when("22:00-07:30"), "every day from 10 pm to 7:30 am")
        self.assertEqual(policy.say_when("12:00-00:00"), "every day from noon to midnight")
        self.assertEqual(policy.say_now("lend", "22:00-07:00", 23 * 60), "It is lending now, until 7 am.")
        self.assertEqual(policy.say_now("lend", "22:00-07:00", 8 * 60), "It is not lending now. It starts at 10 pm.")
        self.assertIn("Lending is off", policy.say_now("pause", "any time"))


class Lending(unittest.TestCase):
    def setUp(self):
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)

    def agent(self, *readings):
        agent = Agent(self.pool.client, "mac", meter=ScriptedMeter(*readings), machine=MACHINE)
        self.addCleanup(lambda: [p.stop() for p in agent.pieces])
        return agent

    def state(self, job):
        return self.pool.client.job(job)["pieces"][0]["state"]

    def test_outside_its_hours_a_machine_takes_nothing_and_says_why(self):
        policy.configure(allow_direct=1, lend_when="22:00-07:00")
        job = self.pool.client.submit("j", [{"cmd": TRUE, "direct": True}])
        agent = self.agent()
        with at(12):
            agent.step()
        self.assertEqual(self.state(job), "waiting")
        said = self.pool.client.status()["agents"][0]["offer"]["held"]
        self.assertEqual(said, "outside its hours: it lends from 10 pm to 7 am")
        with at(23):                                        # its hours began: it asks at once
            agent.step()
        self.assertEqual(self.state(job), "running")

    def test_work_is_handed_back_when_the_hours_end(self):
        policy.configure(allow_direct=1, lend_when="22:00-07:00")
        job = self.pool.client.submit("j", [{"cmd": py("import time; time.sleep(30)"), "direct": True}])
        agent = self.agent()
        with at(6, 59):
            agent.step()
            self.assertEqual(self.state(job), "running")
        with at(7):
            agent.step()
        self.assertEqual(agent.pieces, [])
        self.assertEqual(self.state(job), "waiting")

    def test_only_while_away(self):
        policy.configure(allow_direct=1, lend_when="away")
        job = self.pool.client.submit("j", [{"cmd": py("import time; time.sleep(30)"), "direct": True}])
        agent = self.agent(reading(idle_s=5), reading(idle_s=1000), reading(idle_s=0))
        agent.step()
        self.assertEqual(self.state(job), "waiting")
        agent.step()
        self.assertEqual(self.state(job), "running")
        agent.step()                                        # the owner is back
        self.assertEqual(self.state(job), "waiting")


class Commands(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.addCleanup(policy.reset)
        p = mock.patch.object(cli, "HOME", self.home)
        p.start()
        self.addCleanup(p.stop)

    def say(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(list(args))
        return out.getvalue()

    def test_setting_and_showing_it(self):
        with at(12):
            said = self.say("schedule", "10pm-7am")
            self.assertIn("This machine lends every day from 10 pm to 7 am. It is not lending now. It starts at 10 pm.", said)
            self.assertIn("every day from 10 pm to 7 am", self.say("schedule"))
        self.assertIn("any time it has room", self.say("schedule", "any", "time"))

    def test_a_schedule_it_cannot_read_changes_nothing(self):
        self.say("schedule", "away")
        with self.assertRaises(SystemExit) as refused:
            self.say("schedule", "sometimes")
        self.assertIn("Say when it lends", str(refused.exception))
        self.assertIn("only while nobody is using it", self.say("schedule"))

    def test_sparepool_alone_on_a_new_machine_says_to_sign_in(self):
        self.assertIn("sparepool login", self.say())

    def test_sparepool_alone_on_a_paused_machine(self):
        pool = Pool()
        self.addCleanup(pool.close)
        with open(os.path.join(self.home, "join.json"), "w") as f:
            f.write('{"scheduler": "%s", "name": "kitchen-air"}' % pool.client.url)
        with open(os.path.join(self.home, "key"), "w") as f:
            f.write(pool.client.token)
        with open(os.path.join(self.home, "mode"), "w") as f:
            f.write("pause\n")
        with mock.patch.dict(os.environ):
            os.environ.pop("SPAREPOOL_TOKEN", None)
            said = self.say()
        self.assertIn("kitchen-air is paused. `sparepool lend` starts it again.", said)
        self.assertIn("sparepool test", said)
