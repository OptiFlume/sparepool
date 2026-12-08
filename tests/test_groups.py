"""Groups: many pools on one hosted coordinator, each blind to the others, each within its limits."""
import hashlib
import os
import sqlite3
import tempfile
import time
import unittest
import urllib.error

from sparepool.client import Client
from sparepool.scheduler import Hosted, Store

from .helpers import MACHINE, Pool

OFFER = {"gb": 8, "cores": 4, "away": True}


class Groups(unittest.TestCase):
    def setUp(self):
        self.pool = Pool(hosted=Hosted(groups_per_hour=10))
        self.addCleanup(self.pool.close)
        self.url = self.pool.client.url
        self.anyone = Client(self.url, "")

    def group(self, name):
        made = self.anyone.create_group(name)
        return made["group"], Client(self.url, made["key"])

    def refused(self, call, code):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_two_groups_never_see_each_others_work_or_machines(self):
        _, ours = self.group("ours")
        _, theirs = self.group("theirs")
        our_laptop = Client(self.url, ours.invite("laptop"))
        their_laptop = Client(self.url, theirs.invite("laptop"))       # the same name in another group
        their_job = theirs.submit("theirs", [{"cmd": "echo secret"}])
        self.assertIsNone(our_laptop.pull("laptop", OFFER, MACHINE))    # their piece is not ours to run
        our_job = ours.submit("ours", [{"cmd": "echo hi"}])
        piece = our_laptop.pull("laptop", OFFER, MACHINE)
        self.assertEqual((piece["job"], piece["agent"]), (our_job, "laptop"))
        self.assertTrue(our_laptop.done("laptop", piece["id"], "ok", exit_code=0))
        self.assertEqual(their_laptop.pull("laptop", OFFER, MACHINE)["job"], their_job)

        status = ours.status()
        self.assertEqual([a["name"] for a in status["agents"]], ["laptop"])
        self.assertEqual([j["id"] for j in status["jobs"]], [our_job])
        self.assertEqual(status["pieces"], {"ok": 1})
        self.assertEqual(status["group"]["name"], "ours")
        self.refused(lambda: ours.job(their_job), 404)                 # as if it did not exist
        self.assertEqual(ours.job(our_job)["pieces"][0]["agent"], "laptop")
        self.assertEqual(self.pool.client.status()["agents"], [])      # nor does the home pool see them

    def test_a_send_key_invites_and_forgets_a_lend_key_does_neither(self):
        _, ours = self.group("ours")
        laptop = Client(self.url, ours.invite("laptop"))
        self.assertEqual(sorted(k["name"] for k in ours.keys()), ["laptop", "owner"])
        self.refused(lambda: laptop.invite("sneaky"), 403)
        self.refused(laptop.keys, 403)
        self.refused(lambda: ours.invite("laptop"), 400)               # one key per name
        self.assertTrue(ours.forget("laptop")["key"])
        self.refused(lambda: laptop.pull("laptop", OFFER, MACHINE), 401)

    def test_a_send_key_cannot_speak_for_a_machine_of_another_group(self):
        theirs_id, theirs = self.group("theirs")
        Client(self.url, theirs.invite("laptop"))
        theirs.submit("theirs", [{"cmd": "true"}])
        _, ours = self.group("ours")
        self.refused(lambda: ours.pull(theirs_id + "/laptop", OFFER, MACHINE), 400)
        self.refused(lambda: self.pool.client.pull(theirs_id + "/laptop", OFFER, MACHINE), 400)
        self.assertEqual(ours.readings("../" + theirs_id + "/laptop"), [])

    def test_readings_stay_in_their_group(self):
        _, ours = self.group("ours")
        _, theirs = self.group("theirs")
        laptop = Client(self.url, theirs.invite("laptop"))
        line = {"t": time.time(), "could_lend": {"gb": 1, "cores": 1, "away": False}}
        laptop.pull("laptop", OFFER, MACHINE, take=False, readings=[line])
        self.assertEqual(len(theirs.readings("laptop")), 1)
        self.assertEqual(ours.readings("laptop"), [])

    def test_a_browser_sees_what_a_coordinator_is(self):
        import urllib.request
        page = urllib.request.urlopen(self.url + "/").read().decode()
        self.assertIn("sparepool create", page)
        self.assertIn("Made by <a href=\"https://optiflume.ai/", page)
        home = Pool()
        self.addCleanup(home.close)
        self.refused(lambda: urllib.request.urlopen(home.client.url + "/"), 401)   # a home scheduler shows nothing

    def test_only_a_hosted_coordinator_lets_anyone_make_a_group(self):
        home = Pool()
        self.addCleanup(home.close)
        self.refused(lambda: Client(home.client.url, "").create_group("ours"), 403)

    def test_one_address_makes_only_so_many_groups_an_hour(self):
        strict = Pool(hosted=Hosted(groups_per_hour=2))
        self.addCleanup(strict.close)
        anyone = Client(strict.client.url, "")
        anyone.create_group("a")
        anyone.create_group("b")
        self.refused(lambda: anyone.create_group("c"), 429)
        self.refused(lambda: self.anyone.create_group("no spaces"), 400)

    def test_a_group_stays_within_its_limits(self):
        group, ours = self.group("ours")
        self.pool.store.set_limits(group, machines=2, waiting=3, jobs_per_hour=2)
        ours.invite("laptop")                                          # owner + laptop = 2
        self.assertIn("at most 2 keys", self.refused(lambda: ours.invite("desktop"), 429).read().decode())
        ours.submit("one", [{"cmd": "true"}] * 2)
        self.refused(lambda: ours.submit("too many", [{"cmd": "true"}] * 2), 429)
        ours.submit("two", [{"cmd": "true"}])
        self.refused(lambda: ours.submit("three", [{"cmd": "true"}]), 429)
        self.pool.client.submit("home has no limits", [{"cmd": "true"}] * 10)

    def test_a_key_that_asks_too_fast_is_slowed(self):
        fast = Pool(hosted=Hosted(requests_per_s=0.001, burst=5))
        self.addCleanup(fast.close)
        ours = Client(fast.client.url, Client(fast.client.url, "").create_group("ours")["key"])
        for _ in range(5):
            ours.status()
        self.refused(ours.status, 429)
        for _ in range(10):
            fast.client.status()                                       # the home pool is not slowed

    def test_a_hosted_group_sends_packs_up_to_a_size(self):
        small = Pool(hosted=Hosted(pack_mb=0.001))
        self.addCleanup(small.close)
        ours = Client(small.client.url, Client(small.client.url, "").create_group("ours")["key"])
        path = os.path.join(tempfile.mkdtemp(), "pack")
        with open(path, "wb") as f:
            f.write(b"x" * 4096)
        self.refused(lambda: ours.put_bundle("a" * 64, path), 413)


class Packs(unittest.TestCase):
    def test_a_group_sees_only_the_packs_it_sent(self):
        pool = Pool(hosted=Hosted())
        self.addCleanup(pool.close)
        anyone = Client(pool.client.url, "")
        ours = Client(pool.client.url, anyone.create_group("ours")["key"])
        theirs = Client(pool.client.url, anyone.create_group("theirs")["key"])
        data = b"our project"
        sha = hashlib.sha256(data).hexdigest()
        path = os.path.join(tempfile.mkdtemp(), "pack")
        with open(path, "wb") as f:
            f.write(data)
        ours.put_bundle(sha, path)
        self.assertTrue(ours.has_bundle(sha))
        self.assertFalse(theirs.has_bundle(sha))                       # not even that it exists
        with self.assertRaises(urllib.error.HTTPError) as caught:
            theirs.get_bundle(sha, os.path.join(tempfile.mkdtemp(), "x"))
        self.assertEqual(caught.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            theirs.submit("borrowed", [{"cmd": "true"}], bundle=sha)  # a job cannot name another's pack
        self.assertEqual(caught.exception.code, 400)
        theirs.put_bundle(sha, path)                                   # sending the same contents proves it has them
        self.assertTrue(theirs.submit("own copy", [{"cmd": "true"}], bundle=sha))
        laptop = Client(pool.client.url, ours.invite("laptop"))
        ours.submit("shipped", [{"cmd": "true"}], bundle=sha)
        laptop.pull("laptop", OFFER, MACHINE)
        self.assertTrue(laptop.has_bundle(sha))                       # a machine running a piece of it may fetch it


class OldPoolFile(unittest.TestCase):
    def test_a_pool_file_from_before_groups_keeps_working(self):
        path = os.path.join(tempfile.mkdtemp(), "pool.db")
        db = sqlite3.connect(path)
        db.executescript("""
            create table jobs (id text primary key, name text, created real, bundle text, setup text);
            create table pieces (id text primary key, job text, idx integer, cmd text, cwd text, need_gb real,
              need_cores integer, est_s real, limit_s real, os text, full_speed integer default 0, state text,
              agent text, lease_until real, cut_offs integer default 0, lost integer default 0, exit_code integer,
              seconds real, peak_gb real, output text, note text);
            create table agents (name text primary key, seen real, offer text, machine text);
            create table keys (name text primary key, kind text, hash text unique, created real);
            insert into jobs values ('j1', 'old', 1, null, null);
            insert into pieces (id, job, idx, cmd, need_gb, need_cores, est_s, state)
              values ('j1-0', 'j1', 0, 'true', 1, 1, 60, 'waiting');
            insert into keys values ('air', 'lend', 'h', 1);
        """)
        db.commit()
        db.close()
        store = Store(path)
        self.assertEqual(store.pull("air", OFFER, MACHINE)["id"], "j1-0")
        self.assertEqual([k["name"] for k in store.keys()], ["air"])
        self.assertEqual(store.job("j1")["pieces"][0]["agent"], "air")


if __name__ == "__main__":
    unittest.main()
