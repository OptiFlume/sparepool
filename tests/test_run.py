"""`sparepool run`: one command, this folder, and its output back."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

from sparepool import cli, policy
from sparepool.agent import Agent
from sparepool.scheduler import Hosted
from sparepool.workspace import Workspaces

from .helpers import MACHINE, Pool, ScriptedMeter, py


class Run(unittest.TestCase):
    def setUp(self):
        self.home, self.folder = tempfile.mkdtemp(), tempfile.mkdtemp()
        for d in (self.home, self.folder):
            self.addCleanup(shutil.rmtree, d, True)
        self.addCleanup(policy.reset)
        self.addCleanup(os.chdir, os.getcwd())
        self.pool = Pool()
        self.addCleanup(self.pool.close)
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump({"allow_direct": 1}, f)
        for p in (mock.patch.object(cli, "HOME", self.home),
                  mock.patch.object(cli, "_client", lambda url=None: self.pool.client)):
            p.start()
            self.addCleanup(p.stop)

    def run_it(self, *args):
        """Run the command with one machine lending; returns (what it returned, stdout, stderr)."""
        policy.configure(allow_direct=1)
        agent = Agent(self.pool.client, "mac", meter=ScriptedMeter(), machine=MACHINE,
                      workspaces=Workspaces(self.home, self.pool.client))
        stop = threading.Event()

        def lend():
            while not stop.is_set():
                agent.step()
                time.sleep(0.1)
        lending = threading.Thread(target=lend, daemon=True)
        lending.start()
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["run", "--direct"] + list(args))
        finally:
            stop.set()
            lending.join()
        return code, out.getvalue(), err.getvalue()

    def test_its_output_comes_back(self):
        os.chdir(self.folder)
        code, out, err = self.run_it(py("print('hello from here')"))
        self.assertEqual(code, 0, out)
        self.assertIn("hello from here", out)
        self.assertIn("Passed on mac", out)
        self.assertIn("not a git project", err)

    def test_the_folder_goes_along_and_a_failure_is_a_failure(self):
        os.chdir(self.folder)
        with open("note.txt", "w") as f:
            f.write("not committed")
        subprocess.run(["git", "init", "-q"], check=True)
        subprocess.run(["git", "add", "note.txt"], check=True)
        code, out, _ = self.run_it(py("import sys; print(open('note.txt').read()); sys.exit(3)"))
        self.assertEqual(code, 3, out)
        self.assertIn("not committed", out)
        self.assertIn("Failed on mac", out)


class Waiting(unittest.TestCase):
    def test_a_coordinator_that_restarts_does_not_end_the_wait(self):
        client = mock.Mock()
        client.job.side_effect = [OSError("refused"), OSError("refused"), {"done": True}]
        self.assertTrue(cli._wait(client, "j", every_s=0)[0]["done"])

    def test_one_that_is_gone_for_long_or_says_no_does(self):
        client = mock.Mock()
        client.job.side_effect = urllib.error.HTTPError("u", 404, "gone", {}, None)
        with self.assertRaises(OSError):
            cli._wait(client, "j", every_s=0)
        client.job.side_effect = OSError("refused")
        clock = iter(range(0, 10000, 100))
        with mock.patch.object(cli.time, "time", lambda: next(clock)), self.assertRaises(OSError):
            cli._wait(client, "j", every_s=0)

    def test_control_c_ends_in_a_word(self):
        with mock.patch.object(cli, "run_command", side_effect=KeyboardInterrupt), \
                self.assertRaisesRegex(SystemExit, "Stopped"):
            cli.main(["run", "true"])
