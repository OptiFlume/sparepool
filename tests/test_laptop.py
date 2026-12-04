"""A laptop lends only on mains power and while it is cool, whatever give-back rule it follows."""
import unittest

from sparepool import policy

from .helpers import MACHINE, reading


def laptop(on_battery=False, heat=0, **more):
    return dict(reading(**more), on_battery=on_battery, heat=heat)


class Laptop(unittest.TestCase):
    def setUp(self):
        policy.reset()
        self.addCleanup(policy.reset)

    def test_on_battery_it_offers_nothing_and_freezes_work(self):
        self.assertEqual(policy.offer(laptop(on_battery=True), MACHINE, [])["gb"], 0.0)
        self.assertEqual(policy.should_yield(laptop(on_battery=True), []), "pause")
        policy.configure(lend_on_battery=1)
        self.assertGreater(policy.offer(laptop(on_battery=True), MACHINE, [])["gb"], 0)
        self.assertEqual(policy.should_yield(laptop(on_battery=True), []), "keep")

    def test_unplugged_too_long_becomes_a_stop(self):
        frozen = [{"paused": True, "paused_now_s": 500}]
        self.assertEqual(policy.should_yield(laptop(on_battery=True), frozen), "stop")

    def test_heat_freezes_and_critical_heat_stops(self):
        self.assertEqual(policy.should_yield(laptop(heat=1), []), "keep")
        self.assertEqual(policy.should_yield(laptop(heat=2), []), "pause")
        self.assertEqual(policy.offer(laptop(heat=2), MACHINE, [])["cores"], 0)
        self.assertEqual(policy.should_yield(laptop(heat=3), []), "stop")
        policy.configure(max_heat=2)
        self.assertEqual(policy.should_yield(laptop(heat=2), []), "keep")

    def test_the_stricter_of_the_rule_and_the_laptop_wins(self):
        self.assertEqual(policy.should_yield(laptop(pressure=4), []), "stop")         # the rule says stop
        self.assertEqual(policy.should_yield(laptop(pressure=2, heat=3), []), "stop")
        self.assertEqual(policy.should_yield(reading(), []), "keep")                 # a desktop says nothing
