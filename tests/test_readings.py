"""Every machine's minute-by-minute record reaches the scheduler, so the pool's owner reads it in one place."""
import os
import tempfile
import time
import unittest
import urllib.error

from sparepool import policy, readings
from sparepool.agent import Agent
from sparepool.client import Client

from .helpers import MACHINE, Pool, ScriptedMeter, reading, simple_rule


NOW = round(time.time()) - 3600          # an hour ago: recent enough to be kept 30 days


def at(minute, **more):
    """A scripted reading taken `minute` minutes after NOW."""
    return dict(reading(**more), t=NOW + 60 * minute)


class Down:
    """The scheduler, unreachable until `up` is set."""

    def __init__(self, client):
        self.client, self.up = client, False

    def __getattr__(self, name):
        def call(*args, **kwargs):
            if not self.up:
                raise ConnectionRefusedError("the scheduler is not there")
            return getattr(self.client, name)(*args, **kwargs)
        return call


class Readings(unittest.TestCase):
    def setUp(self):
        policy.reset()
        policy.configure(cool_down_s=0)
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)
        self.home = tempfile.mkdtemp()
        with open(os.path.join(self.home, "mode"), "w") as f:
            f.write("watch")

    def agent(self, *script, client=None):
        a = Agent(client or self.pool.client, name="air", meter=ScriptedMeter(*script),
                  machine=dict(MACHINE, os="darwin"), log=lambda *a: None, yield_rule=simple_rule,
                  mode_file=os.path.join(self.home, "mode"), watch_log=os.path.join(self.home, "watch.jsonl"))
        self.addCleanup(a.shutdown)
        return a

    def minute(self, a):
        """Let a minute pass, as far as the agent's notes and reports are concerned."""
        a._logged_at, a._next_ask = 0.0, 0.0
        a.step()

    def test_each_minute_reaches_the_scheduler_and_the_machine_keeps_its_own_copy(self):
        a = self.agent(at(0), at(1, idle_s=5), at(2, free=0.2))
        for _ in range(3):
            self.minute(a)
        got = self.pool.client.readings("air")
        self.assertEqual([l["t"] for l in got], [NOW, NOW + 60, NOW + 120])
        self.assertEqual(len(open(os.path.join(self.home, "watch.jsonl")).readlines()), 3)
        self.assertEqual(a._readings, [])                                   # nothing left to send
        self.assertEqual([l["t"] for l in self.pool.client.readings("air", since=NOW + 60)], [NOW + 60, NOW + 120])

    def test_lines_wait_while_the_scheduler_is_away_and_arrive_later(self):
        down = Down(self.pool.client)
        a = self.agent(at(0), at(1), at(2), client=down)
        self.minute(a)
        self.minute(a)
        self.assertEqual(len(a._readings), 2)
        down.up = True
        self.minute(a)
        self.assertEqual([l["t"] for l in self.pool.client.readings("air")], [NOW, NOW + 60, NOW + 120])
        a._readings = [dict(at(m), could_lend={}) for m in range(readings.HELD)]
        a._logged_at = 0.0
        a._note_minute(at(5000), {})
        self.assertEqual(len(a._readings), readings.HELD)                  # a day at most: the oldest goes
        self.assertEqual(a._readings[-1]["t"], NOW + 60 * 5000)

    def test_only_a_send_key_reads_them_and_a_lend_key_writes_only_its_own(self):
        lend = Client(self.pool.client.url, self.pool.store.add_key("air", "lend"))
        line = {"t": float(NOW), "could_lend": {"gb": 1, "cores": 1, "away": False}}
        lend.pull("someone-else", {"gb": 0, "cores": 0, "away": False, "held": "watching"}, MACHINE,
                  take=False, readings=[line])
        self.assertEqual(len(self.pool.client.readings("air")), 1)          # filed under its own name
        self.assertEqual(self.pool.client.readings("someone-else"), [])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            lend.readings("air")
        self.assertEqual(caught.exception.code, 403)

    def test_a_line_sent_twice_is_kept_once_old_ones_go_and_forget_takes_them(self):
        store, now = self.pool.store, time.time()
        line = {"t": now, "could_lend": {"gb": 1, "cores": 1}}
        store.add_readings("air", [line, line])
        self.assertEqual(len(store.readings("air")), 1)
        store._pruned = 0.0
        store.add_readings("air", [{"t": now - readings.KEEP_S - 60, "could_lend": {"gb": 0, "cores": 0}}])
        self.assertEqual([l["t"] for l in store.readings("air")], [now])    # past 30 days: dropped
        self.assertEqual(store.add_readings("air", ["junk", {"t": "soon"}, {"t": now}]), 0)   # not lines
        store.forget("air")
        self.assertEqual(store.readings("air"), [])

    def test_status_shows_each_machines_last_day(self):
        now = time.time()
        lines = [{"t": now - 60 * i, "could_lend": {"gb": gb, "cores": c}, "away": i % 2 == 0,
                  "on_battery": i == 0, "pressure": 1, "pieces": 0}
                 for i, (gb, c) in enumerate([(1.0, 2), (0.5, 1), (0.0, 0), (2.0, 4)])]
        self.pool.store.add_readings("air", lines)
        self.pool.store.pull("air", {"gb": 0, "cores": 0, "away": False, "held": "watching"}, MACHINE, take=False)
        [seen] = self.pool.client.status()["agents"]
        day = seen["day"]
        self.assertEqual((day["minutes"], day["could_lend"], day["typical_gb"], day["most_gb"]), (4, 0.75, 0.75, 2.0))
        self.assertEqual((day["typical_cores"], day["most_cores"], day["away"], day["on_battery"]), (1.5, 4, 0.5, 0.25))
        self.assertIsNone(readings.summary([]))

    def test_the_report_says_when_the_machine_was_asleep_or_off(self):
        def line(minute):
            return {"t": NOW + 60 * minute, "could_lend": {"gb": 1.0, "cores": 2}, "pressure": 1}
        lines = [line(m) for m in (0, 1, 2, 5, 14)]                  # nothing from 2 to 5, nor from 5 to 14
        s = readings.summary(lines)
        self.assertEqual((s["silences"], s["silent_s"], s["longest_silence"]), (2, 600, (NOW + 300, NOW + 840)))
        when = lambda m: time.strftime("%a %H:%M", time.localtime(NOW + 60 * m))

        said = readings.report("air", lines, now=NOW + 60 * 24)
        self.assertEqual(said[0], "air, %s to %s: 5 minutes awake" % (when(0), when(14)))
        self.assertEqual(said[1], "  asleep or off          10 min in 2 stretches, longest %s to %s" % (when(5), when(14)))
        self.assertEqual(said[2], "  silent since           %s (10 min)" % when(14))

        awake = readings.report("air", lines[:3], now=NOW + 150)           # a minute apart, and just heard from
        self.assertFalse(any("asleep" in l or "silent" in l for l in awake))
        self.assertEqual(readings.report("air", [], now=NOW), [])


if __name__ == "__main__":
    unittest.main()
