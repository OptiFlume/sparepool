"""What a piece needs (a system, full speed), and the owner's switches: lend, watch, pause."""
import json
import os
import tempfile
import unittest

from sparepool import policy
from sparepool.agent import Agent

from .helpers import MACHINE, SLEEP_30, TRUE, Pool, ScriptedMeter, reading, simple_rule

ROOM = {"gb": 8, "cores": 4}


class Needs(unittest.TestCase):
    def piece(self, **more):
        return dict({"need_gb": 1, "need_cores": 1, "est_s": 10, "os": None, "full_speed": 0}, **more)

    def test_a_piece_goes_only_to_its_system(self):
        mac, pc = {"os": "darwin"}, {"os": "win32"}
        self.assertTrue(policy.suits(self.piece(os="darwin"), dict(ROOM, away=False), mac))
        self.assertFalse(policy.suits(self.piece(os="darwin"), dict(ROOM, away=False), pc))
        self.assertTrue(policy.suits(self.piece(), dict(ROOM, away=False), pc))

    def test_full_speed_work_waits_for_an_owner_who_is_away(self):
        self.assertFalse(policy.suits(self.piece(full_speed=1), dict(ROOM, away=False), MACHINE))
        self.assertTrue(policy.suits(self.piece(full_speed=1), dict(ROOM, away=True), MACHINE))

    def test_the_scheduler_holds_a_piece_for_a_machine_that_suits_it(self):
        pool = Pool()
        self.addCleanup(pool.close)
        pool.client.submit("mac only", [{"cmd": "true", "os": "darwin"}])
        self.assertIsNone(pool.client.pull("pc", dict(ROOM, away=True), {"os": "win32"}))
        self.assertIsNotNone(pool.client.pull("mac", dict(ROOM, away=True), {"os": "darwin"}))


class Modes(unittest.TestCase):
    def setUp(self):
        policy.reset()
        policy.configure(cool_down_s=0)
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)
        self.home = tempfile.mkdtemp()
        self.mode = os.path.join(self.home, "mode")

    def agent(self, *readings, **more):
        a = Agent(self.pool.client, name="air", meter=ScriptedMeter(*readings), machine=dict(MACHINE, os="darwin"),
                  log=lambda *a: None, yield_rule=simple_rule, mode_file=self.mode, **more)
        self.addCleanup(a.shutdown)
        return a

    def set_mode(self, mode):
        with open(self.mode, "w") as f:
            f.write(mode)

    def test_watching_takes_no_work_but_is_seen(self):
        self.set_mode("watch")
        job = self.pool.client.submit("one", [{"cmd": TRUE}])
        _, said = self.agent().step()
        self.assertEqual(said, "watching")
        self.assertEqual(self.pool.client.job(job)["counts"], {"waiting": 1})
        [seen] = self.pool.client.status()["agents"]
        self.assertEqual((seen["name"], seen["offer"]["held"]), ("air", "watching"))
        self.assertGreater(seen["offer"]["gb"], 0)                    # what it could have lent

    def test_pausing_hands_running_work_back(self):
        job = self.pool.client.submit("one", [{"cmd": SLEEP_30}])
        a = self.agent()
        a.step()
        self.assertEqual(len(a.pieces), 1)
        self.set_mode("pause")
        a.step()
        self.assertEqual(a.pieces, [])
        piece = self.pool.client.job(job)["pieces"][0]
        self.assertEqual((piece["state"], piece["cut_offs"]), ("waiting", 1))
        self.set_mode("lend")
        a.step()
        self.assertEqual(len(a.pieces), 1)

    def test_a_mode_file_it_cannot_read_means_pause(self):
        self.set_mode("lnd")
        self.assertEqual(self.agent().mode(), "pause")
        os.unlink(self.mode)
        self.assertEqual(self.agent().mode(), "lend")

    def test_full_speed_work_is_handed_back_when_the_owner_returns(self):
        job = self.pool.client.submit("timing", [{"cmd": SLEEP_30, "full_speed": True}])
        a = self.agent(reading(idle_s=1000), reading(idle_s=2))
        a.step()
        self.assertEqual(len(a.pieces), 1)
        self.assertFalse(a.pieces[0].background)                       # it runs in front, not behind
        a.step()
        piece = self.pool.client.job(job)["pieces"][0]
        self.assertEqual((piece["state"], piece["cut_offs"]), ("waiting", 1))

    def test_the_watch_log_says_what_could_have_been_lent(self):
        log = os.path.join(self.home, "watch.jsonl")
        self.set_mode("watch")
        self.agent(watch_log=log).step()
        [line] = [json.loads(l) for l in open(log)]
        self.assertEqual(line["pieces"], 0)
        self.assertIn("could_lend", line)
        self.assertEqual(line["t"], 0)                                 # the scripted reading's time
