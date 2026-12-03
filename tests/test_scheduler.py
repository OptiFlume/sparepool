import time
import unittest
import urllib.error

from sparepool.client import Client
from sparepool.scheduler import Store

from .helpers import Pool

BIG = {"gb": 8, "cores": 8}


class StoreTest(unittest.TestCase):
    def test_longest_piece_that_fits_goes_first(self):
        s = Store()
        s.add_job("j", [{"cmd": "a", "est_s": 10}, {"cmd": "b", "est_s": 300, "need_gb": 6},
                        {"cmd": "c", "est_s": 90}])
        self.assertEqual(s.pull("mac", BIG)["cmd"], "b")
        self.assertEqual(s.pull("mac", {"gb": 2, "cores": 1})["cmd"], "c")

    def test_nothing_is_handed_to_a_mac_without_room(self):
        s = Store()
        s.add_job("j", [{"cmd": "a", "need_gb": 4}])
        self.assertIsNone(s.pull("air", {"gb": 2, "cores": 4}))
        self.assertIsNone(s.pull("air", {"gb": 8, "cores": 0}))

    def test_a_cut_off_piece_waits_for_another_mac(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a"}])
        piece = s.pull("mac1", BIG)
        self.assertTrue(s.finish("mac1", piece["id"], "cut_off"))
        again = s.pull("mac2", BIG)
        self.assertEqual(again["id"], piece["id"])
        s.finish("mac2", again["id"], "ok", exit_code=0, seconds=1, output="hi")
        state = s.job(job)
        self.assertTrue(state["done"])
        self.assertEqual((state["pieces"][0]["state"], state["pieces"][0]["cut_offs"]), ("ok", 1))

    def test_a_piece_nobody_can_keep_fails_in_the_end(self):
        s = Store(max_cut_offs=2)
        job = s.add_job("j", [{"cmd": "a"}])
        for _ in range(3):
            s.finish("mac", s.pull("mac", BIG)["id"], "cut_off")
        piece = s.job(job)["pieces"][0]
        self.assertEqual(piece["state"], "failed")
        self.assertIn("cut off 3 times", piece["note"])

    def test_a_silent_mac_loses_its_piece(self):
        s = Store(lease_s=0.05)
        s.add_job("j", [{"cmd": "a"}])
        piece = s.pull("sleepy", BIG)
        time.sleep(0.1)
        self.assertEqual(s.pull("awake", BIG)["id"], piece["id"])
        self.assertFalse(s.beat("sleepy", piece["id"]))
        self.assertFalse(s.finish("sleepy", piece["id"], "ok"))      # too late: it is not theirs any more
        self.assertTrue(s.beat("awake", piece["id"]))

    def test_a_heartbeat_keeps_the_piece(self):
        s = Store(lease_s=0.2)
        s.add_job("j", [{"cmd": "a"}])
        piece = s.pull("mac", BIG)
        for _ in range(4):
            time.sleep(0.1)
            self.assertTrue(s.beat("mac", piece["id"]))
        self.assertIsNone(s.pull("other", BIG))


class DoorTest(unittest.TestCase):
    def test_the_wrong_token_is_refused(self):
        pool = Pool()
        self.addCleanup(pool.close)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            Client(pool.client.url, "guess").status()
        self.assertEqual(caught.exception.code, 401)
        self.assertEqual(pool.client.status()["pieces"], {})
