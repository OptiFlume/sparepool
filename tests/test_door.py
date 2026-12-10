"""The encrypted door, and joining through the real commands."""
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error

from sparepool import door
from sparepool.client import Client
from sparepool.scheduler import Store, make_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Door(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.server = make_server(Store(), "127.0.0.1", 0, "owner", ssl_context=door.server_context(self.home))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "https://127.0.0.1:%d" % self.server.server_address[1]
        self.cert = door.cert_paths(self.home)[0]

    def test_the_pinned_certificate_opens_it_and_no_other(self):
        self.assertIn("agents", Client(self.url, "owner", self.cert).status())
        stranger = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, stranger, True)
        with self.assertRaises(ssl.SSLError):
            Client(self.url, "owner", door.ensure_cert(stranger)[0]).status()

    def test_a_join_code_pins_the_right_scheduler_only(self):
        fp = door.fingerprint(open(self.cert).read())
        code = door.make_code(self.url, "air", "secret", fp)
        self.assertEqual(door.read_code(code), {"u": self.url, "n": "air", "k": "secret", "f": fp})
        pin = os.path.join(self.home, "pin.pem")
        door.fetch_and_pin(self.url, fp, pin)
        self.assertEqual(door.fingerprint(open(pin).read()), fp)
        with self.assertRaises(ValueError):
            door.fetch_and_pin(self.url, "0" * 64, pin)
        with self.assertRaises(ValueError):
            door.read_code(code[:-6])
        with self.assertRaises(ValueError):
            door.read_code("hello")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Commands(unittest.TestCase):
    """Machines, each with its own home, driven only by `sparepool ...` commands."""

    def run_cmd(self, home, *args, check=True):
        env = dict(os.environ, SPAREPOOL_HOME=home, PYTHONPATH=ROOT)
        env.pop("SPAREPOOL_TOKEN", None)
        done = subprocess.run([sys.executable, "-m", "sparepool"] + list(args), env=env,
                              capture_output=True, text=True, timeout=60)
        if check and done.returncode != 0:
            self.fail("sparepool %s failed:\n%s%s" % (" ".join(args), done.stdout, done.stderr))
        return done

    def start(self, home, *args):
        env = dict(os.environ, SPAREPOOL_HOME=home, PYTHONPATH=ROOT)
        out = open(os.path.join(home, "out.log"), "a")
        self.addCleanup(out.close)
        proc = subprocess.Popen([sys.executable, "-m", "sparepool"] + list(args), env=env,
                                stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.terminate)
        return proc

    def until(self, test, seconds=30, why=lambda: ""):
        deadline = time.time() + seconds
        while time.time() < deadline:
            got = test()
            if got:
                return got
            time.sleep(0.5)
        self.fail("waited %d s\n%s" % (seconds, why()))



class JoinThroughTheCommands(Commands):
    """A scheduler and a second machine on a home network."""

    def test_join_watch_then_lend(self):
        owner, outer = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, owner, True)
        self.addCleanup(shutil.rmtree, outer, True)
        air = os.path.join(outer, ".sparepool")          # a machine that never ran sparepool has no folder yet
        port = free_port()
        url = "https://127.0.0.1:%d" % port
        self.start(owner, "serve", "--port", str(port))
        self.until(lambda: self.run_cmd(owner, "status", "--scheduler", url, check=False).returncode == 0)

        added = self.run_cmd(owner, "key", "add", "air", "--url", url, "--no-clipboard").stdout
        self.assertNotIn(door.CODE_PREFIX, added)                              # never on the screen
        code = open(os.path.join(owner, "invites", "air.txt")).read().strip()
        joined = self.run_cmd(air, "join", code, "--no-login").stdout
        self.assertIn("Joined", joined)
        self.assertEqual(open(os.path.join(air, "mode")).read().strip(), "watch")
        self.assertFalse(os.path.exists(os.path.join(air, "token")))          # it never holds the owner's key

        refused = self.run_cmd(air, "status", check=False)                     # a lend key cannot look around
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("403", refused.stderr)

        # The readings are real, so a small or busy test machine (a CI runner has
        # 3 cores) would lend nothing and the test would wait forever: keep no
        # memory and no core back for this machine's owner, and ask for no core
        # of its own, since a busy runner can have none idle at all.
        with open(os.path.join(air, "config.json"), "w") as f:
            json.dump({"reserve_share": 0, "reserve_min_gb": 0, "spare_cores": 0, "allow_direct": 1}, f)
        job = self.run_cmd(owner, "submit", "--scheduler", url, "--cmd", "echo from-the-air", "--direct",
                           "--need-gb", "0.05", "--cores", "0").stdout.strip()
        self.start(air, "agent")
        self.until(lambda: "watching" in self.run_cmd(owner, "status", "--scheduler", url).stdout)
        self.assertIn("1 waiting", self.run_cmd(owner, "status", "--scheduler", url, job).stdout)
        report = self.until(lambda: (lambda r: r if r.returncode == 0 else None)(
            self.run_cmd(owner, "watch-report", "air", "--scheduler", url, check=False)))
        self.assertIn("air, ", report.stdout)                               # its minutes reached the owner
        self.assertIn("could lend something", report.stdout)

        self.run_cmd(air, "lend")
        self.until(lambda: "ok" in self.run_cmd(owner, "status", "--scheduler", url, job).stdout, 45,
                   why=lambda: self.run_cmd(owner, "status", "--scheduler", url).stdout
                   + "the joined machine's log:\n" + open(os.path.join(air, "out.log")).read())
        self.assertIn("air  ", self.run_cmd(owner, "key", "list").stdout)

        self.run_cmd(owner, "key", "remove", "air")
        own_key = Client(url, open(os.path.join(air, "key")).read().strip(), os.path.join(air, "scheduler.pem"))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            own_key.pull("air", {"gb": 1, "cores": 1, "away": True})
        self.assertEqual(caught.exception.code, 401)

        forgot = self.run_cmd(owner, "forget", "air").stdout                   # its key is gone; now its line too
        self.assertIn("Forgot air: its place in the list.", forgot)
        self.assertNotIn("air ", self.run_cmd(owner, "status", "--scheduler", url).stdout)
        again = self.run_cmd(owner, "forget", "air", check=False)
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("No machine named 'air'", again.stderr)


class JoinAHostedGroup(Commands):
    """A coordinator someone else runs; a group made on it with no account; a second machine invited in."""

    def test_create_invite_join_and_run(self):
        coordinator, studio, outer = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        for folder in (coordinator, studio, outer):
            self.addCleanup(shutil.rmtree, folder, True)
        air = os.path.join(outer, ".sparepool")
        port = free_port()
        url = "http://127.0.0.1:%d" % port                 # in front of it, a proxy would hold the certificate
        self.start(coordinator, "serve", "--hosted", "--plain", "--port", str(port))
        self.until(lambda: self.run_cmd(coordinator, "status", "--scheduler", url, check=False).returncode == 0)

        made = self.run_cmd(studio, "create", "our-macs", "--at", url, "--name-here", "studio", "--no-login").stdout
        self.assertIn("Made the group our-macs", made)
        self.assertEqual(json.load(open(os.path.join(studio, "join.json")))["verify"], "ca")
        again = self.run_cmd(studio, "create", "other", "--at", url, check=False)
        self.assertIn("already in the pool", again.stderr)

        invited = self.run_cmd(studio, "invite", "air", "--no-clipboard").stdout
        self.assertNotIn(door.CODE_PREFIX, invited)
        code = open(os.path.join(studio, "invites", "air.txt")).read().strip()
        self.assertEqual(door.read_code(code)["f"], "")    # nothing to pin: its certificate is a public one
        self.assertIn("Joined", self.run_cmd(air, "join", code, "--no-login").stdout)
        self.assertFalse(os.path.exists(os.path.join(air, "scheduler.pem")))

        status = self.run_cmd(studio, "status").stdout
        self.assertIn("group our-macs", status)
        self.assertIn("air ", status)
        self.assertIn("studio ", status)
        self.assertNotIn("our-macs", self.run_cmd(coordinator, "status", "--scheduler", url).stdout)

        with open(os.path.join(air, "config.json"), "w") as f:
            json.dump({"reserve_share": 0, "reserve_min_gb": 0, "spare_cores": 0, "allow_direct": 1}, f)
        job = self.run_cmd(studio, "submit", "--cmd", "echo from-the-air", "--direct", "--need-gb", "0.05",
                           "--cores", "0").stdout.strip()          # a busy runner may have no idle core
        self.run_cmd(air, "lend")
        self.start(air, "agent")
        self.until(lambda: "ok" in self.run_cmd(studio, "status", job).stdout, 45,
                   why=lambda: self.run_cmd(studio, "status").stdout
                   + "the joined machine's log:\n" + open(os.path.join(air, "out.log")).read())
        self.assertIn("on air", self.run_cmd(studio, "status", job).stdout)

        self.assertIn("Forgot air", self.run_cmd(studio, "forget", "air").stdout)
        refused = self.run_cmd(air, "invite", "sneaky", "--no-clipboard", check=False)
        self.assertIn("Cannot invite sneaky", refused.stderr)
