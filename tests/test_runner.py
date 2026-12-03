import subprocess
import time
import unittest

from sparepool import runner


def state_of(pid):
    return subprocess.run(["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


class PieceTest(unittest.TestCase):
    def start(self, cmd, **more):
        piece = runner.Piece(dict({"id": "t-0", "cmd": cmd, "need_gb": 1, "need_cores": 1}, **more))
        self.addCleanup(piece.cleanup)
        return piece

    def test_it_runs_and_keeps_what_was_printed(self):
        p = self.start("echo hello; echo oops >&2; exit 3")
        self.assertEqual(p.proc.wait(timeout=10), 3)
        self.assertEqual(p.tail(), "hello\noops\n")

    def test_freezing_and_waking(self):
        p = self.start("sleep 30")
        time.sleep(0.3)
        p.pause()
        time.sleep(0.2)
        self.assertTrue(state_of(p.pgid).startswith("T"))
        time.sleep(0.3)
        p.resume()
        time.sleep(0.2)
        self.assertFalse(state_of(p.pgid).startswith("T"))
        self.assertGreater(p.paused_s, 0.3)
        p.stop()

    def test_stopping_ends_everything_it_started(self):
        p = self.start("sleep 60 & sleep 60 & wait")
        time.sleep(0.5)
        self.assertGreaterEqual(len(runner.group_usage()[p.pgid][0]), 3)
        p.pause()                                   # even a frozen piece must go when told
        p.stop()
        time.sleep(0.2)
        self.assertNotIn(p.pgid, runner.group_usage())
        self.assertIsNotNone(p.poll())

    def test_its_memory_is_seen(self):
        p = self.start("/usr/bin/python3 -c \"x = b'x' * (200 * 2**20); import time; time.sleep(30)\"")
        time.sleep(1.5)
        self.assertGreater(p.used_gb(runner.group_usage()), 0.15)
        p.stop()
