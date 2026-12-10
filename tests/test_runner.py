import subprocess
import sys
import time
import unittest

from sparepool import runner

from .helpers import SLEEP_30, py, text


def state_of(pid):
    return subprocess.run(["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


class PieceTest(unittest.TestCase):
    def start(self, cmd, **more):
        piece = runner.Piece(dict({"id": "t-0", "cmd": cmd, "need_gb": 1, "need_cores": 1}, **more))
        self.addCleanup(piece.cleanup)
        return piece

    def test_it_runs_and_keeps_what_was_printed(self):
        p = self.start(py("import sys; print('hello', flush=True); print('oops', file=sys.stderr); sys.exit(3)"))
        self.assertEqual(p.box.wait(10), 3)
        self.assertEqual(text(p.tail()), "hello\noops\n")

    @unittest.skipUnless(sys.platform == "darwin", "reads the state with ps; selftest checks Windows freezing")
    def test_freezing_and_waking(self):
        p = self.start(SLEEP_30)
        time.sleep(0.3)
        p.pause()
        time.sleep(0.2)
        self.assertTrue(state_of(p.box.pid).startswith("T"))
        time.sleep(0.3)
        p.resume()
        time.sleep(0.2)
        self.assertFalse(state_of(p.box.pid).startswith("T"))
        self.assertGreater(p.paused_s, 0.3)
        p.stop()

    def test_stopping_ends_everything_it_started(self):
        p = self.start(py("import subprocess, sys, time; kids = [subprocess.Popen([sys.executable, '-c', "
                          "'import time; time.sleep(60)']) for _ in range(2)]; time.sleep(60)"))
        deadline = time.time() + 10
        while len(p.pids(runner.usage([p]))) < 3 and time.time() < deadline:
            time.sleep(0.2)
        self.assertGreaterEqual(len(p.pids(runner.usage([p]))), 3)
        p.pause()                                   # even a frozen piece must go when told
        p.stop()
        time.sleep(0.2)
        self.assertEqual(p.pids(runner.usage([p])), [])
        self.assertIsNotNone(p.poll())

    def test_its_memory_is_seen(self):
        p = self.start(py("x = b'x' * (200 * 2**20); import time; time.sleep(30)"))
        deadline = time.time() + 20                 # a slow machine, at background priority, takes a while to fill it
        while p.used_gb(runner.usage([p])) <= 0.15 and time.time() < deadline:
            time.sleep(0.1)
        self.assertGreater(p.used_gb(runner.usage([p])), 0.15)
        p.stop()

    def test_python3_works_in_a_piece_on_every_system(self):
        p = self.start("python3 -c \"import sys; print(sys.version_info[0])\"")
        self.assertEqual(p.box.wait(20), 0, p.tail())
        self.assertEqual(text(p.tail()).strip(), "3")


class PieceEnvironment(unittest.TestCase):
    def test_on_windows_python3_is_the_agents_own(self):
        import os
        import tempfile
        folder = tempfile.mkdtemp()
        env = runner.piece_env({"SPAREPOOL_CACHE": "c"}, system="win32", folder=folder)
        self.assertTrue(env["PATH"].startswith(folder + os.pathsep))
        self.assertEqual(env["SPAREPOOL_CACHE"], "c")
        self.assertIn(sys.executable, open(os.path.join(folder, "python3.cmd")).read())

    def test_elsewhere_nothing_is_added(self):
        self.assertIsNone(runner.piece_env(None, system="darwin"))

