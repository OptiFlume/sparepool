"""Failover: a failed piece runs again elsewhere, bad machines are avoided, slow pieces get a second run,
and a machine that cannot set a project up leaves its pieces to others."""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import time
import types
import unittest
import urllib.error

from sparepool import cli, policy
from sparepool.adapters import pytest as adapter
from sparepool.agent import Agent
from sparepool.scheduler import Store
from sparepool.workspace import Workspaces

from .helpers import MACHINE, Pool, ScriptedMeter, py, simple_rule

BIG = {"gb": 8, "cores": 8, "away": True}
MAC = {"os": "darwin", "memory_gb": 16, "cores": 8}


def runs(store, job, index=0):
    """(machine, how it ended) for every run of one piece."""
    return [(r["agent"], r["outcome"]) for r in store.job(job)["pieces"][index]["attempts"]]


def started_ago(store, piece_id, seconds):
    """Pretend a piece's run began this long ago."""
    store._db.execute("update pieces set started=? where id=?", (time.time() - seconds, piece_id))


class RetryElsewhere(unittest.TestCase):
    def test_a_failed_piece_runs_again_on_another_machine_and_is_flaky_if_it_passes(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a"}], retries=1)
        piece = s.pull("mac1", BIG, MAC)
        self.assertIsNone(s.pull("mac2", BIG, MAC))                     # mac2 is here, with room
        self.assertTrue(s.finish("mac1", piece["id"], "failed", exit_code=1, output="boom"))
        self.assertIsNone(s.pull("mac1", BIG, MAC))                     # not back to where it failed
        again = s.pull("mac2", BIG, MAC)
        self.assertEqual(again["id"], piece["id"])
        s.finish("mac2", again["id"], "ok", exit_code=0, output="fine")
        state = s.job(job)
        p = state["pieces"][0]
        self.assertEqual((p["state"], p["agent"], p["failures"], state["done"]), ("flaky", "mac2", 1, True))
        self.assertEqual(state["counts"], {"flaky": 1})
        self.assertEqual(runs(s, job), [("mac1", "failed"), ("mac2", "ok")])
        self.assertEqual(p["attempts"][0]["output"], "boom")            # the failed run's output is kept
        self.assertEqual(p["attempts"][0]["exit_code"], 1)

    def test_with_no_retries_a_failure_is_final(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a"}])
        s.finish("mac1", s.pull("mac1", BIG, MAC)["id"], "failed", exit_code=2)
        self.assertEqual(s.job(job)["pieces"][0]["state"], "failed")

    def test_when_the_retries_run_out_it_fails_with_every_run_shown(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a"}], retries=1)
        piece = s.pull("mac1", BIG, MAC)
        s.pull("mac2", BIG, MAC)
        s.finish("mac1", piece["id"], "failed", exit_code=1)
        s.finish("mac2", s.pull("mac2", BIG, MAC)["id"], "failed", exit_code=1)
        p = s.job(job)["pieces"][0]
        self.assertEqual((p["state"], p["failures"]), ("failed", 2))
        self.assertEqual(runs(s, job), [("mac1", "failed"), ("mac2", "failed")])

    def test_the_same_machine_runs_it_again_when_no_other_can(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a", "os": "darwin"}], retries=1)
        s.pull("pc", BIG, {"os": "win32"})                              # here, but it cannot run darwin work
        s.finish("mac1", s.pull("mac1", BIG, MAC)["id"], "failed")
        again = s.pull("mac1", BIG, MAC)
        self.assertEqual(again["id"], job + "-0")

    def test_a_sender_sets_the_retries_within_limits(self):
        s = Store()
        for bad in (-1, 6, "2", 1.5, True):
            with self.assertRaises(ValueError):
                s.add_job("j", [{"cmd": "a"}], retries=bad)

    def test_retries_travel_through_the_door(self):
        pool = Pool()
        self.addCleanup(pool.close)
        job = pool.client.submit("j", [{"cmd": "a"}], retries=2)
        self.assertEqual(pool.client.job(job)["retries"], 2)
        self.assertIn("failover", pool.client.status()["features"])


class AvoidBadMachines(unittest.TestCase):
    def test_a_lost_piece_is_not_handed_back_to_the_machine_that_went_silent(self):
        s = Store(lease_s=0.3)
        job = s.add_job("j", [{"cmd": "a"}])
        s.pull("sleepy", BIG, MAC)
        s.pull("awake", BIG, MAC)
        time.sleep(0.35)
        self.assertIsNone(s.pull("sleepy", BIG, MAC))                   # back, but awake is here to take it
        self.assertEqual(s.pull("awake", BIG, MAC)["id"], job + "-0")
        self.assertEqual(runs(s, job), [("sleepy", "lost")])
        self.assertEqual(s.job(job)["pieces"][0]["avoid"], ["sleepy"])

    def test_several_failures_in_a_row_rest_a_machine_and_status_says_why(self):
        s = Store(bad_streak=3, rest_s=60)
        job = s.add_job("j", [{"cmd": "x"} for _ in range(6)])
        first = s.pull("bad", BIG, MAC)
        s.finish("good", s.pull("good", BIG, MAC)["id"], "ok")          # another machine passes meanwhile
        s.finish("bad", first["id"], "failed")
        for _ in range(2):
            s.finish("bad", s.pull("bad", BIG, MAC)["id"], "failed")
        self.assertIsNone(s.pull("bad", BIG, MAC))                      # resting, though work waits
        self.assertIsNotNone(s.pull("good", BIG, MAC))
        bad = [a for a in s.status()["agents"] if a["name"] == "bad"][0]
        self.assertIn("3 pieces in a row failed here", bad["resting"]["why"])
        self.assertGreater(bad["resting"]["until"], time.time() + 50)
        self.assertEqual(s.job(job)["counts"], {"failed": 3, "ok": 1, "running": 1, "waiting": 1})

    def test_when_every_machine_fails_the_work_is_to_blame_not_the_machines(self):
        s = Store(bad_streak=3)
        s.add_job("j", [{"cmd": "x"} for _ in range(6)])
        for _ in range(3):
            for name in ("mac1", "mac2"):
                s.finish(name, s.pull(name, BIG, MAC)["id"], "failed")
        self.assertTrue(all(a["resting"] is None for a in s.status()["agents"]))

    def test_a_pass_ends_the_run_of_failures(self):
        s = Store(bad_streak=3)
        s.add_job("j", [{"cmd": "x"} for _ in range(8)])
        s.finish("good", s.pull("good", BIG, MAC)["id"], "ok")
        for outcome in ("failed", "failed", "ok", "failed", "failed"):
            s.finish("bad", s.pull("bad", BIG, MAC)["id"], outcome)
        bad = [a for a in s.status()["agents"] if a["name"] == "bad"][0]
        self.assertEqual((bad["resting"], bad["failing"]), (None, 2))
        self.assertIsNotNone(s.pull("bad", BIG, MAC))


class SecondRuns(unittest.TestCase):
    def test_a_piece_far_past_its_measured_time_gets_a_second_run_and_the_first_to_finish_wins(self):
        s = Store(slow_min_s=0)
        job = s.add_job("j", [{"cmd": "a", "est_s": 1, "timed": True}])
        piece = s.pull("slow", BIG, MAC)
        self.assertIsNone(s.pull("idle", BIG, MAC))                     # not overdue yet
        started_ago(s, piece["id"], 10)
        copy = s.pull("idle", BIG, MAC)
        self.assertEqual((copy["id"], copy["copy"], copy["agent"]), (piece["id"], True, "idle"))
        self.assertNotIn("avoid", copy)
        self.assertEqual(s.job(job)["pieces"][0]["copy_agent"], "idle")
        self.assertIsNone(s.pull("third", BIG, MAC))                    # one second run at a time
        self.assertTrue(s.beat("idle", piece["id"]))
        self.assertEqual(s.beat_many("idle", [piece["id"]]), [piece["id"]])
        self.assertTrue(s.finish("idle", piece["id"], "ok", exit_code=0, seconds=0.5))
        self.assertFalse(s.beat("slow", piece["id"]))                   # the slow one is told: no longer yours
        self.assertEqual(s.beat_many("slow", [piece["id"]]), [])
        self.assertFalse(s.finish("slow", piece["id"], "ok"))           # its result is not stored
        p = s.job(job)["pieces"][0]
        self.assertEqual((p["state"], p["agent"], p["copy_agent"], p["copies"]), ("ok", "idle", None, 1))
        self.assertEqual(runs(s, job), [("idle", "ok"), ("slow", "stopped")])

    def test_without_a_measured_time_the_jobs_median_is_expected(self):
        s = Store(slow_min_s=0, min_done=3)
        job = s.add_job("j", [{"cmd": "a"} for _ in range(4)])
        for _ in range(3):
            s.finish("mac1", s.pull("mac1", BIG, MAC)["id"], "ok", seconds=1.0)
        last = s.pull("mac1", BIG, MAC)
        started_ago(s, last["id"], 1.5)
        self.assertIsNone(s.pull("mac2", BIG, MAC))                     # 1.5 s is not twice the median
        started_ago(s, last["id"], 5)
        self.assertEqual(s.pull("mac2", BIG, MAC)["id"], last["id"])
        self.assertEqual(s.job(job)["pieces"][3]["copy_agent"], "mac2")

    def test_no_second_run_while_the_job_still_has_pieces_waiting(self):
        s = Store(slow_min_s=0)
        s.add_job("j", [{"cmd": "a", "est_s": 1, "timed": True}, {"cmd": "big", "need_gb": 100}])
        piece = s.pull("mac1", BIG, MAC)
        started_ago(s, piece["id"], 60)
        self.assertIsNone(s.pull("mac2", BIG, MAC))

    def test_the_first_run_can_win_too(self):
        s = Store(slow_min_s=0)
        job = s.add_job("j", [{"cmd": "a", "est_s": 1, "timed": True}])
        piece = s.pull("mac1", BIG, MAC)
        started_ago(s, piece["id"], 10)
        s.pull("mac2", BIG, MAC)
        s.finish("mac1", piece["id"], "ok")
        self.assertFalse(s.beat("mac2", piece["id"]))
        self.assertEqual(runs(s, job), [("mac1", "ok"), ("mac2", "stopped")])

    def test_a_second_run_that_fails_counts_as_a_failure_and_the_first_carries_on(self):
        s = Store(slow_min_s=0)
        job = s.add_job("j", [{"cmd": "a", "est_s": 1, "timed": True}], retries=1)
        piece = s.pull("mac1", BIG, MAC)
        started_ago(s, piece["id"], 10)
        s.pull("mac2", BIG, MAC)
        s.finish("mac2", piece["id"], "failed", exit_code=1)
        self.assertTrue(s.beat("mac1", piece["id"]))                    # still mac1's
        s.finish("mac1", piece["id"], "ok")
        self.assertEqual(s.job(job)["pieces"][0]["state"], "flaky")

    def test_when_the_first_machine_goes_silent_the_second_run_carries_on(self):
        s = Store(lease_s=0.3, slow_min_s=0)
        job = s.add_job("j", [{"cmd": "a", "est_s": 0.01, "timed": True}])
        piece = s.pull("mac1", BIG, MAC)
        started_ago(s, piece["id"], 10)
        s.pull("mac2", BIG, MAC)
        for _ in range(4):
            time.sleep(0.1)
            s.beat_many("mac2", [piece["id"]])
        s.status()                                                      # mac1's lease has run out
        p = s.job(job)["pieces"][0]
        self.assertEqual((p["state"], p["agent"], p["copy_agent"], p["lost"]), ("running", "mac2", None, 1))
        s.finish("mac2", piece["id"], "ok")
        self.assertEqual(runs(s, job), [("mac1", "lost"), ("mac2", "ok")])

    def test_only_the_winners_results_are_kept(self):
        pool = Pool(slow_min_s=0)
        self.addCleanup(pool.close)
        c = pool.client
        job = c.submit("j", [{"cmd": "a", "est_s": 1, "timed": True}])
        piece = c.pull("mac1", BIG, MAC)
        started_ago(pool.store, piece["id"], 10)
        self.assertTrue(c.pull("mac2", BIG, MAC)["copy"])
        sent = {}
        for name in ("mac1", "mac2"):
            sent[name] = tempfile.NamedTemporaryFile(delete=False)
            sent[name].write(name.encode() * 10)
            sent[name].close()
            c.put_result(piece["id"], sent[name].name, agent=name)
        with self.assertRaises(urllib.error.HTTPError) as unsaid:
            c.put_result(piece["id"], sent["mac1"].name)                # two run it: which one is sending?
        self.assertEqual(unsaid.exception.code, 409)
        self.assertTrue(c.done("mac2", piece["id"], "ok", exit_code=0))
        self.assertFalse(c.done("mac1", piece["id"], "ok", exit_code=0))
        self.assertEqual(os.listdir(pool.store.results), [piece["id"] + ".tar.gz"])   # once, nothing left waiting
        out = os.path.join(tempfile.mkdtemp(), "got")
        self.assertTrue(c.get_result(piece["id"], out))
        with open(out, "rb") as f:
            self.assertEqual(f.read(), b"mac2" * 10)
        self.assertEqual(c.job(job)["pieces"][0]["results"], 40)
        with self.assertRaises(urllib.error.HTTPError) as late:
            c.put_result(piece["id"], sent["mac1"].name, agent="mac1")
        self.assertEqual(late.exception.code, 403)


class SetupFailureHandsWorkOn(unittest.TestCase):
    def test_a_machine_that_cannot_set_a_job_up_leaves_its_pieces_to_others(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a"}, {"cmd": "b"}])
        other = s.add_job("k", [{"cmd": "c"}])
        s.pull("mac2", {"gb": 0, "cores": 0}, MAC)                      # here, busy for now
        piece = s.pull("mac1", BIG, MAC)
        self.assertTrue(s.finish("mac1", piece["id"], "unsuitable", note="setup exited 3: no compiler"))
        self.assertEqual(s.pull("mac1", BIG, MAC)["job"], other)        # no more of that job; others' work, yes
        self.assertEqual({s.pull("mac2", BIG, MAC)["job"] for _ in range(2)}, {job})
        self.assertEqual(runs(s, job), [("mac1", "unsuitable")])
        mac1 = [a for a in s.status()["agents"] if a["name"] == "mac1"][0]
        self.assertEqual(mac1["unsuitable"], [{"job": job, "why": "setup exited 3: no compiler"}])

    def test_with_no_other_machine_the_pieces_fail_with_the_reason(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a"}, {"cmd": "b"}])
        s.finish("mac1", s.pull("mac1", BIG, MAC)["id"], "unsuitable", note="setup exited 3: no compiler")
        state = s.job(job)
        self.assertTrue(state["done"])
        self.assertEqual(state["counts"], {"failed": 2})
        for p in state["pieces"]:
            self.assertIn("no machine here could set the project up", p["note"])
            self.assertIn("no compiler", p["note"])
        self.assertEqual(s.ready().size, 0)

    def test_a_resting_machine_still_counts_as_one_that_could_take_them(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a"}])
        s.pull("mac2", {"gb": 0, "cores": 0}, MAC)
        s._db.execute("update agents set rest_until=? where name='mac2'", (time.time() + 600,))
        s.finish("mac1", s.pull("mac1", BIG, MAC)["id"], "unsuitable", note="no compiler")
        self.assertEqual(s.job(job)["counts"], {"waiting": 1})          # it waits for mac2's rest to end

    def test_an_unknown_outcome_is_refused(self):
        s = Store()
        s.add_job("j", [{"cmd": "a"}])
        with self.assertRaises(ValueError):
            s.finish("mac1", s.pull("mac1", BIG, MAC)["id"], "great")


class TheReviewsFindings(unittest.TestCase):
    def test_a_machine_too_small_for_a_retried_piece_does_not_keep_it_from_the_only_one_that_fits(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a", "need_gb": 16}], retries=1)
        big, small = {"os": "darwin", "memory_gb": 32, "cores": 8}, {"os": "darwin", "memory_gb": 4, "cores": 8}
        piece = s.pull("big", {"gb": 20, "cores": 4, "away": True}, big)
        s.pull("small", {"gb": 3, "cores": 4, "away": True}, small)
        s.finish("big", piece["id"], "failed", exit_code=1)
        self.assertEqual(s.pull("big", {"gb": 20, "cores": 4, "away": True}, big)["id"], piece["id"])

    def test_a_job_no_machine_left_can_fit_fails_when_the_only_one_that_fits_cannot_set_it_up(self):
        s = Store()
        job = s.add_job("j", [{"cmd": "a", "need_gb": 16}])
        s.pull("small", {"gb": 3, "cores": 4, "away": True}, {"os": "darwin", "memory_gb": 4, "cores": 8})
        piece = s.pull("big", {"gb": 20, "cores": 4, "away": True}, {"os": "darwin", "memory_gb": 32, "cores": 8})
        s.finish("big", piece["id"], "unsuitable", note="no compiler")
        self.assertEqual(s.job(job)["counts"], {"failed": 1})

    def test_a_held_back_piece_goes_to_the_avoided_machine_after_a_while(self):
        s = Store(avoid_wait_s=0.2)
        job = s.add_job("j", [{"cmd": "a"}], retries=1)
        piece = s.pull("mac1", BIG, MAC)
        s.pull("mac2", dict(BIG, gb=0, cores=0), MAC)                   # it could, but it is busy all along
        s.finish("mac1", piece["id"], "failed")
        self.assertIsNone(s.pull("mac1", BIG, MAC))
        time.sleep(0.25)
        self.assertEqual(s.pull("mac1", BIG, MAC)["id"], piece["id"])   # nobody took it in time: back to mac1
        self.assertEqual(s.job(job)["pieces"][0]["agent"], "mac1")

    def test_full_speed_work_is_not_held_for_a_machine_whose_owner_is_at_it(self):
        s = Store()
        s.add_job("j", [{"cmd": "a", "full_speed": True}], retries=1)
        piece = s.pull("mac1", BIG, MAC)
        s.pull("mac2", dict(BIG, away=False), MAC)
        s.finish("mac1", piece["id"], "failed")
        self.assertEqual(s.pull("mac1", BIG, MAC)["id"], piece["id"])

    def test_a_failing_second_run_drops_out_and_the_first_run_decides(self):
        s = Store(slow_min_s=0)
        job = s.add_job("j", [{"cmd": "a", "est_s": 1, "timed": True}])      # no retries: submit's default
        piece = s.pull("mac1", BIG, MAC)
        started_ago(s, piece["id"], 10)
        s.pull("mac2", BIG, MAC)
        s.finish("mac2", piece["id"], "failed", exit_code=1)
        self.assertTrue(s.beat("mac1", piece["id"]))                    # mac1 keeps running it
        self.assertTrue(s.finish("mac1", piece["id"], "ok", exit_code=0))
        p = s.job(job)["pieces"][0]
        self.assertEqual((p["state"], p["agent"]), ("flaky", "mac1"))
        self.assertEqual(runs(s, job), [("mac2", "failed"), ("mac1", "ok")])

    def test_a_failing_first_run_drops_out_while_its_second_run_goes_on(self):
        s = Store(slow_min_s=0)
        job = s.add_job("j", [{"cmd": "a", "est_s": 1, "timed": True}])
        piece = s.pull("mac1", BIG, MAC)
        started_ago(s, piece["id"], 10)
        s.pull("mac2", BIG, MAC)
        s.finish("mac1", piece["id"], "failed", exit_code=1)
        s.finish("mac2", piece["id"], "failed", exit_code=1)            # both failed: now it fails
        self.assertEqual(s.job(job)["pieces"][0]["state"], "failed")

    def test_a_second_runs_cut_offs_do_not_use_up_the_pieces(self):
        s = Store(slow_min_s=0, max_cut_offs=1)
        job = s.add_job("j", [{"cmd": "a", "est_s": 1, "timed": True}])
        piece = s.pull("mac1", BIG, MAC)
        for name in ("mac2", "mac3"):
            started_ago(s, piece["id"], 10)
            self.assertTrue(s.pull(name, BIG, MAC)["copy"])
            s.finish(name, piece["id"], "cut_off")
        s.finish("mac1", piece["id"], "cut_off")                       # its own first cut-off
        p = s.job(job)["pieces"][0]
        self.assertEqual((p["state"], p["cut_offs"]), ("waiting", 1))
        self.assertEqual(p["avoid"], ["mac2", "mac3"])                  # where its second runs were cut off

    def test_the_last_machine_that_can_take_the_work_never_rests(self):
        s = Store(bad_streak=3)
        job = s.add_job("j", [{"cmd": "x"} for _ in range(8)])
        p1, p2 = s.pull("bad1", BIG, MAC), s.pull("bad2", BIG, MAC)
        s.finish("good", s.pull("good", BIG, MAC)["id"], "ok")
        s._db.execute("update agents set seen=0 where name='good'")     # and then it left
        s.finish("bad1", p1["id"], "failed")
        for _ in range(2):
            s.finish("bad1", s.pull("bad1", BIG, MAC)["id"], "failed")
        s.finish("bad2", p2["id"], "failed")
        for _ in range(2):
            s.finish("bad2", s.pull("bad2", BIG, MAC)["id"], "failed")
        rest = {a["name"]: a["resting"] for a in s.status()["agents"]}
        self.assertIsNotNone(rest["bad1"])
        self.assertIsNone(rest["bad2"])                                 # bad1 rests, so bad2 is all there is
        self.assertIsNotNone(s.pull("bad2", BIG, MAC))

    def results_pool(self, **more):
        pool = Pool(slow_min_s=0, **more)
        self.addCleanup(pool.close)
        return pool

    def parts(self, pool):
        return [n for n in os.listdir(pool.store.results) if n.endswith(".part")] if os.path.isdir(
            pool.store.results) else []

    def test_results_that_arrive_after_the_piece_ended_are_not_left_behind(self):
        import http.client
        pool = self.results_pool()
        c = pool.client
        c.submit("j", [{"cmd": "a"}])
        piece = c.pull("mac1", BIG, MAC)
        conn = http.client.HTTPConnection("127.0.0.1", pool.server.server_address[1], timeout=10)
        self.addCleanup(conn.close)
        conn.putrequest("PUT", "/results/%s?agent=mac1" % piece["id"])
        conn.putheader("Authorization", "Bearer test-token")
        conn.putheader("Content-Length", "100")
        conn.endheaders()
        time.sleep(0.3)                                                 # the door has checked, and waits for the body
        self.assertTrue(c.done("mac1", piece["id"], "ok", exit_code=0))
        conn.send(b"x" * 100)
        self.assertEqual(conn.getresponse().status, 403)
        self.assertEqual(self.parts(pool), [])
        self.assertIsNone(c.job(piece["job"])["pieces"][0]["results"])

    def test_a_lost_first_runs_results_go_when_its_second_run_takes_over(self):
        pool = Pool(slow_min_s=0, lease_s=0.3)
        self.addCleanup(pool.close)
        c = pool.client
        c.submit("j", [{"cmd": "a", "est_s": 0.01, "timed": True}])
        piece = c.pull("mac1", BIG, MAC)
        sent = tempfile.NamedTemporaryFile(delete=False)
        sent.write(b"partial")
        sent.close()
        c.put_result(piece["id"], sent.name, agent="mac1")
        started_ago(pool.store, piece["id"], 10)
        c.pull("mac2", BIG, MAC)
        for _ in range(4):
            time.sleep(0.1)
            c.beats("mac2", [piece["id"]])
        pool.store.status()                                             # mac1 lost; mac2 carries on
        self.assertEqual(self.parts(pool), [])

    def test_results_still_waiting_count_toward_a_groups_share(self):
        from sparepool.client import Client
        from sparepool.scheduler import Hosted
        pool = Pool(hosted=Hosted(results_mb=0.001))
        self.addCleanup(pool.close)
        group, owner_key = pool.store.add_group("g")
        owner = Client(pool.client.url, owner_key)
        owner.submit("two", [{"cmd": "a"}, {"cmd": "b"}])
        machine = Client(pool.client.url, pool.store.add_key("m1", "lend", group))
        pieces = [machine.pull("m1", BIG, MAC) for _ in range(2)]
        packed = tempfile.NamedTemporaryFile(delete=False)
        packed.write(b"x" * 600)
        packed.close()
        machine.put_result(pieces[0]["id"], packed.name)                # waiting: its piece has not ended
        with self.assertRaises(urllib.error.HTTPError) as full:
            machine.put_result(pieces[1]["id"], packed.name)
        self.assertEqual(full.exception.code, 413)


OLD_SCHEMA = """
create table jobs (id text primary key, name text, created real, bundle text, setup text, grp text default '');
create table pieces (id text primary key, job text, idx integer, cmd text, cwd text, need_gb real,
  need_cores integer, est_s real, limit_s real, os text, full_speed integer default 0, vm text, state text,
  agent text, lease_until real, cut_offs integer default 0, lost integer default 0, exit_code integer,
  seconds real, peak_gb real, output text, note text, results integer, grp text default '');
create table agents (name text primary key, seen real, offer text, machine text, grp text default '');
insert into jobs values ('0123abcd', 'old', 1.0, null, null, '');
insert into pieces (id, job, idx, cmd, need_gb, need_cores, est_s, state, grp)
  values ('0123abcd-0', '0123abcd', 0, 'a', 1, 1, 60, 'waiting', '');
insert into agents (name, seen, offer, machine, grp) values ('mac1', 1.0, '{}', null, '');
"""


class Migration(unittest.TestCase):
    def test_a_pool_file_from_before_failover_opens_and_works(self):
        path = os.path.join(tempfile.mkdtemp(), "pool.db")
        db = sqlite3.connect(path)
        db.executescript(OLD_SCHEMA)
        db.close()
        s = Store(path)
        piece = s.pull("mac1", BIG, MAC)
        self.assertEqual(piece["id"], "0123abcd-0")
        s.finish("mac1", piece["id"], "ok")
        state = s.job("0123abcd")
        self.assertEqual((state["retries"], state["pieces"][0]["state"]), (0, "ok"))
        self.assertEqual(runs(s, "0123abcd"), [("mac1", "ok")])
        self.assertIsNone([a for a in s.status()["agents"] if a["name"] == "mac1"][0]["resting"])


class Timings(unittest.TestCase):
    def test_pieces_with_every_file_timed_are_marked(self):
        pieces = adapter.pieces("/p", "python3", ["tests/test_a.py", "tests/test_b.py"], {"tests/test_a.py": 2.0})
        self.assertEqual([(adapter.files_of(p), p["timed"]) for p in pieces],
                         [(["tests/test_a.py"], True), (["tests/test_b.py"], False)])


class Reports(unittest.TestCase):
    def test_the_summary_says_where_a_flaky_piece_failed_and_passed(self):
        piece = {"id": "0123abcd-0", "state": "flaky", "cmd": "python3 -m pytest -q tests/test_a.py",
                 "seconds": 2.0, "peak_gb": 0.1, "cut_offs": 0, "lost": 0, "exit_code": 0, "note": None,
                 "output": "", "copies": 0, "failures": 1,
                 "attempts": [{"agent": "mac1", "outcome": "failed", "exit_code": 1, "copy": 0},
                              {"agent": "mac2", "outcome": "ok", "exit_code": 0, "copy": 0}]}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._print_summary({"id": "0123abcd", "name": "t", "counts": {"flaky": 1}, "pieces": [piece]}, 3.0)
            cli._print_job({"id": "0123abcd", "name": "t", "counts": {"flaky": 1}, "pieces": [dict(piece, agent="mac2")]})
        said = out.getvalue()
        self.assertIn("FLAKY tests/test_a.py: failed on mac1 (exit 1), then passed on mac2", said)
        self.assertIn("runs: failed on mac1 (exit 1), then passed on mac2", said)

    def test_status_says_why_a_machine_gets_no_work(self):
        now = time.time()
        answer = {"pieces": {}, "jobs": [], "now": now, "agents": [{
            "name": "bad", "seen": now, "offer": {"gb": 4, "cores": 2}, "machine": {}, "day": None,
            "resting": {"until": now + 300, "why": "3 pieces in a row failed here (a, b, c)"},
            "unsuitable": [{"job": "0123abcd", "why": "setup exited 3"}]}]}
        real = cli._client
        self.addCleanup(setattr, cli, "_client", real)
        cli._client = lambda url=None: types.SimpleNamespace(status=lambda: answer)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.status(types.SimpleNamespace(scheduler=None, job=None))
        self.assertIn("resting, no new work for 300 s more: 3 pieces in a row failed here", out.getvalue())
        self.assertIn("no work from job 0123abcd: setup exited 3", out.getvalue())


class WithRealAgents(unittest.TestCase):
    """Real agents and processes; only the Macs' readings are scripted."""

    def setUp(self):
        policy.reset()
        policy.configure(cool_down_s=0)
        self.addCleanup(policy.reset)
        self.marker = os.path.join(tempfile.mkdtemp(), "ran-once")

    def pool(self, **store_args):
        pool = Pool(**store_args)
        self.addCleanup(pool.close)
        return pool

    def agent(self, pool, name, **more):
        a = Agent(pool.client, name=name, meter=ScriptedMeter(), machine=MACHINE, log=lambda *a: None,
                  yield_rule=simple_rule, tick_s=0.1, beat_every_s=0.2, **more)
        self.addCleanup(a.shutdown)
        return a

    def until(self, check, agents, seconds=20):
        deadline = time.time() + seconds
        while time.time() < deadline:
            for a in agents:
                a.step()
            if check():
                return
            time.sleep(0.05)
        self.fail("not in %d s" % seconds)

    def test_a_piece_that_fails_once_passes_on_the_other_machine_and_is_flaky(self):
        pool = self.pool()
        fails_once = py("import os, sys; m = %r; first = not os.path.exists(m); open(m, 'a').close();"
                        " sys.exit(1 if first else 0)" % self.marker)
        job = pool.client.submit("flaky", [{"cmd": fails_once}], retries=1)
        a, b = self.agent(pool, "mac-a"), self.agent(pool, "mac-b")
        a.step()                                                        # a takes it
        b.step()                                                        # b is here, nothing for it yet
        self.until(lambda: pool.client.job(job)["done"], [a, b])
        p = pool.client.job(job)["pieces"][0]
        self.assertEqual((p["state"], p["agent"]), ("flaky", "mac-b"))
        self.assertEqual([(r["agent"], r["outcome"]) for r in p["attempts"]], [("mac-a", "failed"), ("mac-b", "ok")])

    def test_a_slow_piece_is_run_again_and_the_slow_machine_stops_it(self):
        pool = self.pool(slow_min_s=0)
        slow_first = py("import os, time; m = %r; first = not os.path.exists(m); open(m, 'a').close();"
                        " time.sleep(30 if first else 0)" % self.marker)
        job = pool.client.submit("slow", [{"cmd": slow_first, "est_s": 0.2, "timed": True}])
        a, b = self.agent(pool, "mac-a"), self.agent(pool, "mac-b")
        a.step()
        self.assertEqual(len(a.pieces), 1)
        time.sleep(0.6)                                                 # three times what it should take
        self.until(lambda: pool.client.job(job)["done"], [b])
        self.until(lambda: not a.pieces, [a], seconds=5)                # told at its next heartbeat
        p = pool.client.job(job)["pieces"][0]
        self.assertEqual((p["state"], p["agent"]), ("ok", "mac-b"))
        self.assertEqual([(r["agent"], r["outcome"]) for r in p["attempts"]], [("mac-b", "ok"), ("mac-a", "stopped")])

    def test_a_mac_that_cannot_set_the_project_up_hands_its_pieces_to_another(self):
        """GitHub issue 7."""
        from .test_shipping import git
        from sparepool import ship
        repo = tempfile.mkdtemp()
        git(repo, "init", "-q")
        with open(os.path.join(repo, "hello.txt"), "w") as f:
            f.write("hi\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "first")
        pool = self.pool()
        sha, path, _ = ship.pack(repo)
        self.addCleanup(os.unlink, path)
        pool.client.put_bundle(sha, path)
        setup = py("import os, sys; sys.exit(3 if os.path.exists(os.path.join(os.environ['SPAREPOOL_CACHE'],"
                   " 'broken')) else 0)")
        job = pool.client.submit("shipped", [{"cmd": py("print(open('hello.txt').read())")} for _ in range(2)],
                                 sha, setup)
        homes = {name: tempfile.mkdtemp() for name in ("bad", "good")}
        os.makedirs(os.path.join(homes["bad"], "cache"))
        open(os.path.join(homes["bad"], "cache", "broken"), "w").close()   # this Mac lacks what the setup needs
        bad, good = (self.agent(pool, name, workspaces=Workspaces(homes[name], pool.client)) for name in homes)
        bad.step()                                                      # takes a piece, fetches the project
        good.step()
        self.until(lambda: pool.client.job(job)["done"], [bad, good], seconds=30)
        state = pool.client.job(job)
        self.assertEqual(state["counts"], {"ok": 2})
        self.assertEqual({p["agent"] for p in state["pieces"]}, {"good"})
        tried = [(r["agent"], r["outcome"]) for p in state["pieces"] for r in p["attempts"]]
        self.assertIn(("bad", "unsuitable"), tried)
        bad_row = [a for a in pool.client.status()["agents"] if a["name"] == "bad"][0]
        self.assertEqual([u["job"] for u in bad_row["unsuitable"]], [job])
        self.assertIn("could not prepare the project", bad_row["unsuitable"][0]["why"])


if __name__ == "__main__":
    unittest.main()
