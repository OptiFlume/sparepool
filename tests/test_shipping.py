"""A job that ships its project: packed here, fetched and set up on the Mac that runs it."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error

from sparepool import policy, ship
from sparepool.agent import Agent
from sparepool.workspace import Workspaces

from .helpers import MACHINE, TRUE, Pool, ScriptedMeter, py, reading, simple_rule, text

COUNT = "open(os.path.join(os.environ['SPAREPOOL_CACHE'], 'setups'), 'a').write('x\\n')"
SETUP = py("import os; open('made.txt', 'w').write('made\\n'); " + COUNT)


def cat(*names):
    return py("import sys; [sys.stdout.write(open(n).read()) for n in " + repr(list(names)) + "]")


def git(cwd, *args):
    subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@example.com"] + list(args),
                   check=True, capture_output=True)


class ShippingTest(unittest.TestCase):
    def setUp(self):
        policy.reset()
        policy.configure(cool_down_s=0)
        self.addCleanup(policy.reset)
        self.pool = Pool()
        self.addCleanup(self.pool.close)
        self.repo = tempfile.mkdtemp()
        git(self.repo, "init", "-q")
        os.makedirs(os.path.join(self.repo, "sub"))
        for name, text in (("hello.txt", "hi\n"), ("sub/deep.txt", "deep\n")):
            with open(os.path.join(self.repo, name), "w") as f:
                f.write(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "first")

    def ship(self, cwd=None):
        sha, path, inside = ship.pack(cwd or self.repo)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        if not self.pool.client.has_bundle(sha):
            self.pool.client.put_bundle(sha, path)
        return sha, inside

    def other_mac(self, *readings, **more):
        """An agent with its own home, as on a Mac that has never seen the project."""
        self.home = more.pop("home", None) or tempfile.mkdtemp()
        a = Agent(self.pool.client, name="othermac", meter=ScriptedMeter(*readings), machine=MACHINE,
                  yield_rule=simple_rule, log=lambda *a: None, workspaces=Workspaces(self.home, self.pool.client), **more)
        self.addCleanup(a.shutdown)
        return a

    def until_done(self, agent, job, seconds=30):
        deadline = time.time() + seconds
        while time.time() < deadline:
            agent.step()
            state = self.pool.client.job(job)
            if state["done"]:
                return state
            time.sleep(0.1)
        self.fail("job not done: %r" % (self.pool.client.job(job)["counts"],))

    def setups(self):
        path = os.path.join(self.home, "cache", "setups")
        return len(open(path).read().split()) if os.path.exists(path) else 0

    def test_pieces_run_in_a_copy_fetched_and_set_up_once(self):
        sha, _ = self.ship()
        pieces = [{"cmd": cat("hello.txt", "made.txt")}, {"cmd": cat("deep.txt"), "cwd": "sub"},
                  {"cmd": py("import os; print(os.getcwd())")}]
        a = self.other_mac()
        state = self.until_done(a, self.pool.client.submit("shipped", pieces, sha, SETUP))
        self.assertEqual(state["counts"], {"ok": 3})
        out = [text(p["output"]) for p in state["pieces"]]
        self.assertEqual(out[:2], ["hi\nmade\n", "deep\n"])
        self.assertIn(os.path.realpath(self.home), os.path.realpath(out[2].strip()))     # not in the owner's checkout
        self.assertFalse(os.path.exists(os.path.join(self.repo, "made.txt")))             # which was never touched
        self.assertEqual(self.setups(), 1)
        self.until_done(a, self.pool.client.submit("again", [{"cmd": cat("made.txt")}], sha, SETUP))
        self.assertEqual(self.setups(), 1)                                                # same project: no second setup

    def test_what_is_shipped_is_the_tracked_files_as_they_are_now(self):
        with open(os.path.join(self.repo, "hello.txt"), "w") as f:
            f.write("edited, not committed\n")
        with open(os.path.join(self.repo, "untracked.txt"), "w") as f:
            f.write("secret notes\n")
        sha, _ = self.ship()
        job = self.pool.client.submit("dirty", [{"cmd": py("import os; print(open('hello.txt').read()); print(os.listdir('.'))")}], sha)
        out = self.until_done(self.other_mac(), job)["pieces"][0]["output"]
        self.assertIn("edited, not committed", out)
        self.assertNotIn("untracked.txt", out)
        status = subprocess.run(["git", "-C", self.repo, "status", "--short"], capture_output=True, text=True).stdout
        self.assertEqual(sorted(status.split()), sorted(["M", "hello.txt", "??", "untracked.txt"]))  # repo left as it was
        stashes = subprocess.run(["git", "-C", self.repo, "stash", "list"], capture_output=True, text=True).stdout
        self.assertEqual(stashes, "")

    def test_shipping_from_a_folder_inside_the_project(self):
        sha, inside = self.ship(os.path.join(self.repo, "sub"))
        self.assertEqual(inside, "sub")
        job = self.pool.client.submit("inner", [{"cmd": cat("deep.txt"), "cwd": inside}], sha)
        self.assertEqual(text(self.until_done(self.other_mac(), job)["pieces"][0]["output"]), "deep\n")

    def test_a_setup_that_fails_fails_the_pieces_with_the_reason(self):
        sha, _ = self.ship()
        job = self.pool.client.submit("bad", [{"cmd": cat("hello.txt")}], sha, py("import sys; print('no compiler here'); sys.exit(3)"))
        piece = self.until_done(self.other_mac(), job)["pieces"][0]
        self.assertEqual(piece["state"], "failed")
        self.assertIn("could not prepare the project", piece["note"])
        self.assertIn("no compiler here", piece["note"])

    def test_a_setup_cut_short_starts_again_later(self):
        sha, _ = self.ship()
        slow = py("import os, time; " + COUNT + "; time.sleep(1); open('made.txt', 'w').write('made\\n')")
        job = self.pool.client.submit("slow", [{"cmd": cat("made.txt")}], sha, slow)
        a = self.other_mac()
        deadline = time.time() + 10
        while not any(p.info.get("setup_for") for p in a.pieces):                        # until the setup is running
            self.assertLess(time.time(), deadline)
            a.step()
            time.sleep(0.05)
        a.meter.readings = [reading(pressure=4)]                                          # the Mac needs its room
        self.assertEqual(a.step()[1], "stop")
        self.assertEqual((len(a.pieces), len(a.parked)), (0, 1))                          # setup gone, piece still ours
        piece = self.until_done(a, job)["pieces"][0]
        self.assertEqual((piece["state"], text(piece["output"]), piece["cut_offs"]), ("ok", "made\n", 0))
        self.assertEqual(self.setups(), 2)

    def test_a_pack_that_does_not_match_its_name_is_refused(self):
        _, path, _ = ship.pack(self.repo)
        self.addCleanup(os.unlink, path)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.pool.client.put_bundle("0" * 64, path)
        self.assertEqual(caught.exception.code, 400)
        self.assertFalse(self.pool.client.has_bundle("0" * 64))

    def test_an_agent_that_keeps_no_copies_says_so(self):
        sha, _ = self.ship()
        job = self.pool.client.submit("x", [{"cmd": TRUE}], sha)
        a = Agent(self.pool.client, name="bare", meter=ScriptedMeter(), machine=MACHINE,
                  yield_rule=simple_rule, log=lambda *a: None)
        self.addCleanup(a.shutdown)
        self.assertIn("keeps no project copies", self.until_done(a, job)["pieces"][0]["note"])


class PackTest(unittest.TestCase):
    def test_the_same_files_give_the_same_pack(self):
        repo = tempfile.mkdtemp()
        git(repo, "init", "-q")
        posix = sys.platform != "win32"                     # Windows has no execute bit, and links need rights
        with open(os.path.join(repo, "run.sh"), "w") as f:
            f.write("#!/bin/sh\necho ran\n")
        os.chmod(os.path.join(repo, "run.sh"), 0o755)
        if posix:
            os.symlink("run.sh", os.path.join(repo, "alias"))
        else:
            with open(os.path.join(repo, "alias"), "w") as f:
                f.write("a second file\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "first")
        first, path1, _ = ship.pack(repo)
        time.sleep(1.1)
        second, path2, _ = ship.pack(repo)
        self.assertEqual(first, second)
        os.unlink(os.path.join(repo, "alias"))                # deleted but not committed: left out, no error
        third, path3, _ = ship.pack(repo)
        self.assertNotEqual(first, third)
        if posix:                                            # the link and the execute bit survive the trip
            out = tempfile.mkdtemp()
            subprocess.run(["tar", "-xzf", path1, "-C", out], check=True)
            self.assertEqual(subprocess.run([os.path.join(out, "alias")], capture_output=True, text=True).stdout,
                             "ran\n")
        for p in (path1, path2, path3):
            os.unlink(p)
