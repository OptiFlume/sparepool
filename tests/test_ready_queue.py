"""The in-memory queue must hand out exactly what reading every waiting piece would."""
import os
import random
import tempfile
import time
import unittest

from sparepool import policy
from sparepool.scheduler import Store


def by_full_scan(store, offer, machine):
    """The old way: every waiting piece, oldest first, shown to the placement rule."""
    waiting = store._rows("select * from pieces where state='waiting' order by rowid")
    piece = policy.choose(waiting, offer, machine)
    return piece and piece["id"]


class ReadyQueue(unittest.TestCase):
    def test_it_picks_what_a_full_scan_would(self):
        rnd = random.Random(7)
        path = os.path.join(tempfile.mkdtemp(), "pool.db")
        store = Store(path, max_cut_offs=1000)
        for j in range(12):
            shape = {"need_gb": rnd.choice([0.1, 0.5, 1, 4]), "need_cores": rnd.choice([1, 2]),
                     "os": rnd.choice([None, "darwin", "win32"]), "full_speed": rnd.random() < 0.2}
            store.add_job("job %d" % j, [dict(shape, cmd="true", est_s=rnd.choice([5, 10, 30, 60]))
                                         for _ in range(rnd.randint(1, 60))])
        running = []
        for step in range(3000):
            offer = {"gb": rnd.choice([0.2, 0.6, 2, 8]), "cores": rnd.choice([1, 2, 4]), "away": rnd.random() < 0.5}
            machine = {"os": rnd.choice(["darwin", "win32"])}
            agent = "m%d" % rnd.randint(0, 9)
            expected = by_full_scan(store, offer, machine)
            got = store.pull(agent, offer, machine)
            self.assertEqual(got and got["id"], expected, "step %d" % step)
            if got:
                running.append((agent, got["id"]))
            if running and rnd.random() < 0.4:                       # some come back to be run again
                agent, piece_id = running.pop(rnd.randrange(len(running)))
                store.finish(agent, piece_id, rnd.choice(["cut_off", "cut_off", "ok"]))
            if step == 1500:
                store = Store(path, max_cut_offs=1000)                   # a restart rebuilds memory from the file
        self.assertEqual(store.ready().size,
                         store._rows("select count(*) n from pieces where state='waiting'")[0]["n"])

    def test_lost_leases_come_back_into_the_queue(self):
        store = Store(lease_s=0.05)
        store.add_job("one", [{"cmd": "true"}])
        offer = {"gb": 8, "cores": 4, "away": True}
        self.assertIsNotNone(store.pull("a", offer, {}))
        self.assertIsNone(store.pull("b", offer, {}))
        time.sleep(0.1)
        self.assertIsNotNone(store.pull("b", offer, {}))

    def test_the_file_writes_ahead(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "pool.db"))
        self.assertEqual(store._db.execute("pragma journal_mode").fetchone()[0], "wal")

    def test_a_failed_change_leaves_memory_and_file_agreeing(self):
        store = Store()
        store.add_job("one", [{"cmd": "true"}])
        with self.assertRaises(KeyError):
            store.add_job("bad", [{"cmd": "true"}, {"no cmd": 1}])
        self.assertEqual(store.ready().size, 1)
        self.assertEqual(store._rows("select count(*) n from pieces")[0]["n"], 1)
