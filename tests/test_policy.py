import json
import os
import tempfile
import unittest

from sparepool import policy

from .helpers import reading

QUIET, SHORT = reading(), reading(free=0.2)          # SHORT: the owner's reserve is being eaten
WARNING, CRITICAL = reading(pressure=2), reading(pressure=4)


def piece(paused_now_s=0.0):
    return {"id": "j-0", "need_gb": 1, "need_cores": 1, "used_gb": 0.5, "running_s": 30.0,
            "paused": paused_now_s > 0, "paused_now_s": paused_now_s, "paused_s": paused_now_s}


class RulesTest(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)

    def test_the_reserve_reading_really_is_short(self):
        self.assertAlmostEqual(policy.headroom_gb(SHORT), -0.35)
        self.assertAlmostEqual(policy.headroom_gb(QUIET), 9.45)

    def test_cautious_puts_the_owner_first(self):
        ask = lambda r, p=piece(): policy.should_yield(r, [p])
        self.assertEqual(policy.settings["give_back"], "cautious")
        self.assertEqual(ask(QUIET), "keep")
        self.assertEqual(ask(WARNING), "pause")
        self.assertEqual(ask(CRITICAL), "stop")
        self.assertEqual(ask(SHORT), "stop")                       # reserve touched, macOS still calm
        self.assertEqual(ask(WARNING, piece(paused_now_s=119)), "pause")
        self.assertEqual(ask(WARNING, piece(paused_now_s=121)), "stop")

    def test_patient_waits_for_macos_to_complain(self):
        policy.configure(give_back="patient")
        ask = lambda r, p=piece(): policy.should_yield(r, [p])
        self.assertEqual(ask(SHORT), "keep")                       # the one place the two rules differ
        self.assertEqual(ask(WARNING), "pause")
        self.assertEqual(ask(CRITICAL), "stop")
        self.assertEqual(ask(WARNING, piece(paused_now_s=121)), "stop")

    def test_the_numbers_can_be_changed(self):
        policy.configure(pause_limit_s="30", reserve_share=0.5)
        self.assertEqual(policy.should_yield(WARNING, [piece(paused_now_s=31)]), "stop")
        self.assertAlmostEqual(policy.headroom_gb(QUIET), 10 + 1.05 - 8)   # half of a 16 GB Mac is now kept back

    def test_a_bad_change_is_refused_and_nothing_changes(self):
        for bad in ({"give_back": "reckless"}, {"pause_limit": 5}, {"pause_limit_s": "soon"}, {"cool_down_s": -1}):
            with self.assertRaises(ValueError):
                policy.configure(give_back="patient", **bad) if "give_back" not in bad else policy.configure(**bad)
        self.assertEqual(policy.settings, policy.DEFAULTS)


class SettingsFileTest(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)
        folder = tempfile.mkdtemp()
        self.path = os.path.join(folder, "config.json")

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)
        os.utime(self.path, ns=(self.stamp, self.stamp))           # a visibly newer file each time
        self.stamp += 10**9

    stamp = 10**18

    def test_a_missing_file_means_the_defaults(self):
        self.assertEqual(policy.follow(self.path), "")
        self.assertEqual(policy.settings, policy.DEFAULTS)

    def test_a_change_to_the_file_is_picked_up(self):
        policy.follow(self.path)
        policy.save(self.path, {"give_back": "patient"})
        self.assertEqual(policy.refresh(), "give_back=patient")
        self.assertEqual(policy.refresh(), "")                     # nothing new the second time
        self.write(json.dumps({"pause_limit_s": 45}))
        self.assertEqual(policy.refresh(), "give_back=cautious, pause_limit_s=45.0")
        os.unlink(self.path)
        self.assertEqual(policy.refresh(), "pause_limit_s=120.0")

    def test_saving_keeps_what_the_file_already_holds(self):
        policy.save(self.path, {"give_back": "patient"})
        policy.save(self.path, {"cool_down_s": "10"})
        self.assertEqual(json.load(open(self.path)), {"give_back": "patient", "cool_down_s": 10.0})

    def test_a_file_that_cannot_be_used_changes_nothing(self):
        policy.save(self.path, {"give_back": "patient"})
        policy.follow(self.path)
        for broken in ("{not json", '["a list"]', '{"give_back": "reckless"}'):
            self.write(broken)
            self.assertIn("ignored", policy.refresh())
            self.assertEqual(policy.settings["give_back"], "patient")
