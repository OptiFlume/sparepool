"""Two kinds of key: a lend key may only take its own machine's work; a send key may do everything."""
import os
import unittest
import urllib.error

from sparepool import policy
from sparepool.client import Client

from .helpers import MACHINE, Pool

OFFER = {"gb": 8, "cores": 4, "away": True}


class Keys(unittest.TestCase):
    def setUp(self):
        self.pool = Pool()
        self.addCleanup(self.pool.close)
        self.owner = self.pool.client
        self.air = Client(self.owner.url, self.pool.store.add_key("air", "lend"))

    def refused(self, call, code):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)

    def test_a_lend_key_takes_work_and_nothing_else(self):
        self.owner.submit("one", [{"cmd": "echo hi"}])
        piece = self.air.pull("air", OFFER, MACHINE)
        self.assertIsNotNone(piece)
        self.assertTrue(self.air.beat("air", piece["id"]))
        self.assertTrue(self.air.done("air", piece["id"], "ok", exit_code=0))
        self.refused(self.air.status, 403)                                  # who else is in the pool
        self.refused(lambda: self.air.job(piece["job"]), 403)              # other people's commands and output
        self.refused(lambda: self.air.submit("evil", [{"cmd": "true"}]), 403)

    def test_a_lend_key_speaks_only_for_its_own_machine(self):
        job = self.owner.submit("one", [{"cmd": "echo hi"}])
        piece = self.air.pull("someone-else", OFFER, MACHINE)              # the name it gives is ignored
        self.assertEqual(self.owner.job(job)["pieces"][0]["agent"], "air")
        other = Client(self.owner.url, self.pool.store.add_key("pc", "lend"))
        self.assertFalse(other.beat("air", piece["id"]))                    # cannot keep or end another's piece
        self.assertFalse(other.done("air", piece["id"], "failed"))
        self.assertEqual(self.owner.job(job)["pieces"][0]["state"], "running")

    def test_a_lend_key_gets_a_project_only_while_it_runs_a_piece_of_it(self):
        sha, path = "a" * 64, os.path.join(self.pool.store.bundles, "a" * 64 + ".tar.gz")
        with open(path, "wb") as f:
            f.write(b"pack")
        self.refused(lambda: self.air.has_bundle(sha), 403)
        self.owner.submit("shipped", [{"cmd": "true"}], bundle=sha)
        self.air.pull("air", OFFER, MACHINE)
        self.assertTrue(self.air.has_bundle(sha))
        self.refused(lambda: self.air.put_bundle(sha, path), 403)

    def test_a_send_key_may_give_work(self):
        sender = Client(self.owner.url, self.pool.store.add_key("laptop", "send"))
        job = sender.submit("from the laptop", [{"cmd": "true"}])
        self.assertEqual(sender.job(job)["counts"], {"waiting": 1})

    def test_a_removed_key_no_longer_opens_the_door(self):
        self.assertTrue(self.pool.store.remove_key("air"))
        self.refused(lambda: self.air.pull("air", OFFER, MACHINE), 401)
        self.assertFalse(self.pool.store.remove_key("air"))

    def test_forgetting_a_machine_takes_its_key_and_its_line(self):
        job = self.owner.submit("two", [{"cmd": "echo one"}, {"cmd": "echo two"}])
        first = self.air.pull("air", OFFER, MACHINE)
        self.assertTrue(self.air.done("air", first["id"], "ok", exit_code=0))
        self.assertIsNotNone(self.air.pull("air", OFFER, MACHINE))           # and it is still running the other
        self.assertIn("air", [a["name"] for a in self.owner.status()["agents"]])

        self.assertEqual(self.pool.store.forget("air"), {"key": True, "machine": True, "holding": 1})
        self.assertNotIn("air", [a["name"] for a in self.owner.status()["agents"]])
        self.refused(lambda: self.air.pull("air", OFFER, MACHINE), 401)
        done = [p for p in self.owner.job(job)["pieces"] if p["state"] == "ok"]
        self.assertEqual([p["agent"] for p in done], ["air"])                # the history keeps its name
        self.assertFalse(any(self.pool.store.forget("air")[w] for w in ("key", "machine")))

    def test_keys_are_named_once_and_never_kept(self):
        with self.assertRaises(ValueError):
            self.pool.store.add_key("air")
        with self.assertRaises(ValueError):
            self.pool.store.add_key("no spaces")
        with self.assertRaises(ValueError):
            self.pool.store.add_key("pc2", "admin")
        rows = self.pool.store._rows("select * from keys")
        self.assertNotIn(self.air.token, str(rows))                          # only its sha256 is stored
        self.assertEqual([(k["name"], k["kind"]) for k in self.pool.store.keys()], [("air", "lend")])

    def test_the_rule_itself(self):
        for action in policy.KEY_ACTIONS:
            self.assertTrue(policy.key_may("send", action))
        allowed = [a for a in policy.KEY_ACTIONS if policy.key_may("lend", a)]
        self.assertEqual(allowed, ["pull", "beat", "done"])
        self.assertTrue(policy.key_may("lend", "get_pack", holds_pack=True))
        self.assertFalse(policy.key_may("nobody", "pull"))
