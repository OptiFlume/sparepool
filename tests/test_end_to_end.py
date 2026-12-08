"""A real scheduler, a real agent and real processes; only the Mac's readings are scripted."""
import time
import unittest

from sparepool import policy
from sparepool.agent import Agent

from .helpers import MACHINE, SLEEP_30, Pool, ScriptedMeter, py, reading, simple_rule, text

LATER = py("import time; time.sleep(1); print('finished')")


class EndToEnd(unittest.TestCase):
    def setUp(self):
        policy.reset()
        policy.configure(cool_down_s=0)
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)

    def agent(self, *readings, **more):
        more.setdefault("yield_rule", simple_rule)
        a = Agent(self.pool.client, name="testmac", meter=ScriptedMeter(*readings), machine=MACHINE,
                  log=lambda *a: None, **more)
        self.addCleanup(a.shutdown)
        return a

    def until_done(self, agent, job, seconds=20):
        deadline = time.time() + seconds
        while time.time() < deadline:
            agent.step()
            state = self.pool.client.job(job)
            if state["done"]:
                return state
            time.sleep(0.1)
        self.fail("job not done in %d s: %r" % (seconds, self.pool.client.job(job)["counts"]))

    def test_a_job_in_pieces_runs_to_the_end(self):
        job = self.pool.client.submit("three", [{"cmd": py("print('piece %d')" % i)} for i in range(3)])
        state = self.until_done(self.agent(), job)
        self.assertEqual(state["counts"], {"ok": 3})
        self.assertEqual(sorted(text(p["output"]) for p in state["pieces"]), ["piece 0\n", "piece 1\n", "piece 2\n"])

    def test_a_failing_piece_is_reported_as_failed(self):
        job = self.pool.client.submit("bad", [{"cmd": py("import sys; print('no'); sys.exit(7)")}])
        piece = self.until_done(self.agent(), job)["pieces"][0]
        self.assertEqual((piece["state"], piece["exit_code"], text(piece["output"])), ("failed", 7, "no\n"))

    def test_the_mac_takes_its_room_back_and_the_piece_runs_again(self):
        job = self.pool.client.submit("one", [{"cmd": LATER}])
        a = self.agent(reading(), reading(pressure=4))       # quiet, then critically short of memory
        a.step()
        self.assertEqual(len(a.pieces), 1)
        _, action = a.step()
        self.assertEqual((action, len(a.pieces)), ("stop", 0))
        waiting = self.pool.client.job(job)["pieces"][0]
        self.assertEqual((waiting["state"], waiting["cut_offs"]), ("waiting", 1))
        piece = self.until_done(a, job)["pieces"][0]         # readings are quiet again
        self.assertEqual((piece["state"], piece["cut_offs"], text(piece["output"])), ("ok", 1, "finished\n"))

    def test_a_warning_freezes_work_and_calm_wakes_it(self):
        job = self.pool.client.submit("one", [{"cmd": LATER}])
        a = self.agent(reading(), reading(pressure=2), reading(pressure=2))
        a.step()
        a.step()
        self.assertTrue(a.pieces[0].paused)
        time.sleep(1.2)                                      # frozen: it must not have finished meanwhile
        a.step()
        self.assertEqual(self.pool.client.job(job)["counts"], {"running": 1})
        piece = self.until_done(a, job)["pieces"][0]
        self.assertEqual((piece["state"], piece["cut_offs"]), ("ok", 0))

    def test_no_new_work_while_the_owner_is_short_of_memory(self):
        job = self.pool.client.submit("one", [{"cmd": py("print('hi')")}])
        a = self.agent(reading(free=0.5), reading(pressure=2))
        a.step()
        a.step()
        self.assertEqual(self.pool.client.job(job)["counts"], {"waiting": 1})
        self.until_done(a, job)

    def test_a_piece_that_takes_more_memory_than_it_asked_for_is_ended(self):
        hog = py("x = b'x' * (300 * 2**20); import time; time.sleep(30)")
        job = self.pool.client.submit("hog", [{"cmd": hog, "need_gb": 0.02}])
        piece = self.until_done(self.agent(), job)["pieces"][0]
        self.assertEqual(piece["state"], "failed")
        self.assertIn("more memory", piece["note"])

    def test_a_broken_give_back_rule_freezes_the_work(self):
        self.pool.client.submit("one", [{"cmd": SLEEP_30}])
        a = self.agent()
        a.step()
        a.yield_rule = lambda r, running: 1 / 0
        _, action = a.step()
        self.assertEqual((action, a.pieces[0].paused), ("pause", True))
        a.yield_rule = lambda r, running: "carry on"          # not one of the three answers
        self.assertEqual(a.step()[1], "pause")

    def test_the_real_rule_gives_the_reserve_back(self):
        job = self.pool.client.submit("one", [{"cmd": LATER}])
        a = self.agent(reading(), reading(free=0.2), yield_rule=None)     # None: whatever the settings name
        a.step()
        self.assertEqual(a.step()[1], "stop")                              # cautious: reserve touched
        piece = self.until_done(a, job)["pieces"][0]
        self.assertEqual((piece["state"], piece["cut_offs"]), ("ok", 1))

    def test_switching_the_rule_changes_what_the_agent_does(self):
        self.pool.client.submit("one", [{"cmd": SLEEP_30}])
        a = self.agent(reading(), reading(free=0.2), reading(free=0.2), yield_rule=None)
        a.step()
        policy.configure(give_back="patient")
        self.assertEqual((a.step()[1], len(a.pieces)), ("keep", 1))        # patient: macOS is still calm
        policy.configure(give_back="cautious")
        self.assertEqual((a.step()[1], len(a.pieces)), ("stop", 0))

    def test_after_giving_room_back_the_mac_waits_before_taking_more(self):
        job = self.pool.client.submit("one", [{"cmd": LATER}])
        policy.configure(cool_down_s=0.6)
        a = self.agent(reading(), reading(pressure=4))
        a.step()
        a.step()                                                           # stop: room given back
        a.step()                                                           # quiet again, but too soon
        self.assertEqual(self.pool.client.job(job)["counts"], {"waiting": 1})
        time.sleep(0.7)
        self.until_done(a, job)

    def test_a_mac_with_room_takes_several_pieces_at_once(self):
        job = self.pool.client.submit("many", [{"cmd": LATER} for i in range(6)])
        a = self.agent(max_pieces=4)
        a.step()
        self.assertEqual(len(a.pieces), 4)                                 # up to its limit, in one look
        state = self.until_done(a, job)
        self.assertEqual(state["counts"], {"ok": 6})

    def test_it_takes_no_more_than_it_has_room_for(self):
        self.pool.client.submit("big", [{"cmd": SLEEP_30, "need_gb": 4} for _ in range(4)])
        a = self.agent(max_pieces=4)                                       # this Mac can lend 9.45 GB
        a.step()
        self.assertEqual(len(a.pieces), 2)

    def test_the_most_memory_a_piece_held_is_reported(self):
        hog = py("x = b'x' * (200 * 2**20); import time; time.sleep(1.5)")
        job = self.pool.client.submit("hog", [{"cmd": hog}])
        piece = self.until_done(self.agent(), job)["pieces"][0]
        self.assertEqual(piece["state"], "ok")
        self.assertGreater(piece["peak_gb"], 0.15)

    def test_a_piece_that_hangs_is_ended_at_its_time_limit(self):
        job = self.pool.client.submit("hung", [{"cmd": SLEEP_30, "limit_s": 0.5}])
        piece = self.until_done(self.agent(), job)["pieces"][0]
        self.assertEqual(piece["state"], "failed")
        self.assertIn("time limit", piece["note"])

    def test_stopping_the_agent_hands_its_work_back(self):
        job = self.pool.client.submit("one", [{"cmd": SLEEP_30}])
        a = self.agent()
        a.step()
        a.shutdown()
        piece = self.pool.client.job(job)["pieces"][0]
        self.assertEqual((piece["state"], piece["cut_offs"]), ("waiting", 1))


if __name__ == "__main__":
    unittest.main()
