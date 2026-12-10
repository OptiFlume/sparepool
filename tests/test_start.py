"""`sparepool start`: one Mac keeps the pool, and the others join it with a code."""
import contextlib
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import unittest
from unittest import mock

from sparepool import cli, door, login, policy

from .test_door import Commands, free_port


def made_key(home):
    with open(os.path.join(home, "key")) as f:
        return f.read().strip()


def mode(path):
    return oct(os.stat(path).st_mode & 0o777)


@unittest.skipUnless(sys.platform == "darwin", "a pool is kept on a Mac")
class Start(Commands):
    def setUp(self):
        self.studio, self.air = (os.path.join(os.path.realpath(tempfile.mkdtemp()), ".sparepool") for _ in range(2))
        for home in (self.studio, self.air):
            os.makedirs(home)
            self.addCleanup(shutil.rmtree, os.path.dirname(home), True)
        self.addCleanup(policy.reset)
        self.port = free_port()
        self.installed = []
        for p in (mock.patch.object(login, "install", lambda home: "the agent's login item"),
                  mock.patch.object(login, "scheduler_plan", lambda home, args: ("/no/such.plist", "")),
                  mock.patch.object(login, "install_scheduler", self.run_scheduler)):
            p.start()
            self.addCleanup(p.stop)

    def run_scheduler(self, home, args):
        """What the login item would run, but reachable from this machine only."""
        self.installed.append(args)
        self.start(home, "serve", *["127.0.0.1" if a == "0.0.0.0" else a for a in args])
        return "the scheduler's login item"

    def say(self, home, *words, code=""):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(cli, "HOME", home), mock.patch.object(cli, "_ask_for_code", lambda: code):
            try:
                cli.main(list(words))
            except SystemExit as e:
                out.write(str(e.code))
        return out.getvalue()

    def joined(self, home):
        with open(os.path.join(home, "join.json")) as f:
            return json.load(f)

    def test_one_keeps_the_pool_and_another_joins_it(self):
        said = self.say(self.studio, "start", "--port", str(self.port), "--name-here", "studio")
        self.assertIn("Your pool is kept on this Mac", said)
        self.assertNotIn(made_key(self.studio), said)
        self.assertEqual(self.installed, [["--host", "0.0.0.0", "--port", str(self.port)]])   # others can reach it
        self.assertEqual(mode(os.path.join(self.studio, "key")), "0o600")
        self.assertIn("studio", self.run_cmd(self.studio, "status").stdout)

        self.say(self.studio, "invite", "air", "--no-clipboard")                # as it says to
        with open(os.path.join(self.studio, "invites", "air.txt")) as f:
            made = door.read_code(f.read())
        self.assertRegex(made["u"], r"^https://[^/]+\.local:%d$" % self.port)   # never 127.0.0.1: that is the other Mac
        code = door.make_code("https://127.0.0.1:%d" % self.port, made["n"], made["k"], made["f"])

        said = self.say(self.air, "start", code=code)
        self.assertIn("Joined", said)
        self.assertNotIn(made["k"], said)
        self.assertNotIn("own", self.joined(self.air))
        self.assertIn("air", self.run_cmd(self.studio, "status").stdout)
        self.assertNotEqual(self.run_cmd(self.air, "status", check=False).returncode, 0)   # it only lends
        self.assertIn("already in the pool", self.say(self.air, "start"))       # never leaves a pool by itself

    def test_a_port_someone_else_uses_is_left_alone(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            taken = s.getsockname()[1]
            self.assertIn("already uses port %d" % taken, self.say(self.studio, "start", "--port", str(taken)))
        self.assertEqual((self.installed, os.listdir(self.studio)), ([], []))

    def test_a_machine_that_cannot_keep_a_pool_says_what_to_do(self):
        with mock.patch.object(sys, "platform", "win32"):
            said = self.say(self.studio, "start", "--port", str(self.port))
        self.assertIn("sparepool join CODE", said)
        self.assertEqual(self.installed, [])

    def test_a_mac_that_left_its_own_pool_starts_it_again(self):
        self.say(self.studio, "start", "--port", str(self.port), "--name-here", "studio")
        with mock.patch.object(login, "remove", lambda home: None):
            self.assertIn("serve --not-at-login", self.say(self.studio, "leave"))
        with mock.patch.object(login, "scheduler_plan", lambda home, args: (__file__, "")):   # it is still running
            said = self.say(self.studio, "start", code="it must not ask for one")
        self.assertIn("Your pool is kept on this Mac", said)
        self.assertEqual(self.installed[-1][-1], str(self.port))      # at the address its other machines know
        self.assertEqual(self.joined(self.studio)["name"], "studio")


if __name__ == "__main__":
    unittest.main()
