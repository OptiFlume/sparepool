"""Connecting a machine from the browser: it waits with a short code, its owner allows it on the website,
and it gets a key in that person's group. The website never sees a key."""
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

from sparepool import cli, signin
from sparepool.client import Client
from sparepool.scheduler import Hosted, Store

from .helpers import Pool

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = "the-website's-key"


def read(path):
    with open(path) as f:
        return f.read()


class Connect(unittest.TestCase):
    def setUp(self, **hosted):
        self.pool = Pool(hosted=Hosted(site_token=SITE, connect_url="https://site.test/connect", **hosted))
        self.addCleanup(self.pool.close)
        self.url = self.pool.client.url
        self.machine = Client(self.url, "")            # a machine with no key yet
        self.site = Client(self.url, SITE)

    def refused(self, call, code):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def wait(self, machine="air"):
        return self.machine.call("/connect", {"machine": machine, "os": "darwin"})

    def allow(self, code, account="email:you@example.com"):
        return self.site.call("/site/allow", {"code": code, "account": account})

    def poll(self, wait):
        return self.machine.call("/connect/poll", {"secret": wait["secret"]})

    def test_a_machine_gets_its_key_once_its_owner_allows_it(self):
        wait = self.wait()
        self.assertRegex(wait["code"], r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")
        self.assertEqual(wait["url"], "https://site.test/connect")      # no code in the link: its owner types it
        self.assertEqual(self.poll(wait), {"waiting": True})
        for typed in (wait["code"].lower(), wait["code"].replace("-", ""), wait["code"].replace("-", " ")):
            seen = self.site.call("/site/lookup", {"code": typed, "account": "email:you@example.com"})
            self.assertEqual((seen["machine"], seen["os"], seen["allowed"]), ("air", "darwin", False))
        self.assertEqual(seen["address"], "127.0.0.1")                  # where it asked from, for the page to show
        allowed = self.site.call("/site/allow", {"code": wait["code"], "account": "email:You@Example.com",
                                                 "label": "you@example.com"})
        self.assertEqual(allowed["name"], "air")
        self.assertNotIn("key", allowed)                                  # the website never sees a key
        got = self.poll(wait)
        self.assertEqual((got["name"], got["group"], got["account"]), ("air", allowed["group"], "you@example.com"))
        self.assertEqual(self.site.call("/site/machines", {"account": "email:you@example.com"})["group"],
                         allowed["group"])                               # one account, however the address is cased
        own = Client(self.url, got["key"])
        self.assertEqual(own.status()["group"]["id"], allowed["group"])   # the key works, in their group
        self.refused(lambda: self.poll(wait), 410)                        # handed out once only

    def test_one_account_one_group_and_two_machines_with_one_name(self):
        first, second = self.wait("air"), self.wait("air")
        group = self.allow(first["code"])["group"]
        self.assertEqual(self.allow(second["code"]), {"group": group, "name": "air-2", "send": False})
        self.poll(first), self.poll(second)
        listed = self.site.call("/site/machines", {"account": "email:you@example.com"})
        self.assertEqual(listed["group"], group)
        self.assertEqual([m["name"] for m in listed["machines"]], ["air", "air-2"])   # no unheld "owner" key
        self.assertFalse([m for m in listed["machines"] if "key" in m or "hash" in m])
        other = self.wait("air")
        self.assertNotEqual(self.allow(other["code"], "github:4242")["group"], group)
        self.assertEqual(self.site.call("/site/machines", {"account": "github:7"}), {"group": None, "machines": []})

    def test_the_website_hears_what_each_machine_is_doing(self):
        wait = self.wait()
        self.allow(wait["code"])
        own = Client(self.url, self.poll(wait)["key"])
        machine = lambda: self.site.call("/site/machines", {"account": "email:you@example.com"})["machines"][0]
        self.assertEqual((machine()["held"], machine()["working"]), ("", 0))      # it has not called yet
        own.pull("air", {"gb": 0, "cores": 0, "held": "paused"}, {}, take=False)
        self.assertEqual(machine()["held"], "paused")
        own.submit("j", [{"cmd": "true", "direct": True}])
        own.pull("air", {"gb": 4, "cores": 4, "away": True, "direct": True}, {})
        self.assertEqual((machine()["held"], machine()["working"]), ("", 1))

    def test_the_website_forgets_a_machine(self):
        wait = self.wait()
        self.allow(wait["code"])
        key = self.poll(wait)["key"]
        gone = self.site.call("/site/forget", {"account": "email:you@example.com", "name": "air"})
        self.assertTrue(gone["key"])
        self.refused(lambda: Client(self.url, key).status(), 401)

    def test_a_code_is_allowed_once_and_runs_out(self):
        wait = self.wait()
        self.allow(wait["code"])
        self.refused(lambda: self.allow(wait["code"]), 400)
        late = self.wait("late")
        self.pool.store._db.execute("update connects set created = created - 700 where user_code=?", (late["code"],))
        self.refused(lambda: self.site.call("/site/lookup", {"code": late["code"], "account": "email:you@example.com"}), 404)
        self.refused(lambda: self.allow(late["code"]), 400)
        self.refused(lambda: self.poll(late), 410)
        self.refused(lambda: self.machine.call("/connect/poll", {"secret": "made-up"}), 410)

    def test_only_the_website_may_allow(self):
        wait = self.wait()
        for key in ("", "a guess", wait["secret"]):
            self.refused(lambda: Client(self.url, key).call("/site/allow", {"code": wait["code"],
                                                                         "account": "email:me@example.com"}), 401)
        self.refused(lambda: self.site.call("/site/allow", {"code": wait["code"], "account": "someone"}), 400)
        self.assertEqual(self.poll(wait), {"waiting": True})

    def test_bad_requests(self):
        self.refused(lambda: self.machine.call("/connect", {"machine": "../etc"}), 400)
        self.refused(lambda: self.site.call("/site/nothing", {}), 404)
        self.refused(lambda: self.machine.call("/connect", {"machine": 5}), 400)        # answered, not dropped
        self.refused(lambda: self.machine.call("/connect/poll", {"secret": 5}), 410)
        for path, body in (("/site/machines", {"account": 5}), ("/site/allow", {"code": 5, "account": 5}),
                           ("/site/forget", {"account": ["x"], "name": 5}), ("/site/lookup", {"code": 5})):
            self.refused(lambda: self.site.call(path, body), 400)

    def test_a_full_group_is_refused_at_allow_and_said_at_poll(self):
        first = self.wait("one")
        group = self.allow(first["code"])["group"]
        self.pool.store.set_limits(group, machines=2)
        second, third = self.wait("two"), self.wait("three")
        self.allow(second["code"])                                       # one key promised, one more promised
        self.assertIn("at most 2", str(self.refused(lambda: self.allow(third["code"]), 400).read()))
        self.pool.store.set_limits(group, machines=1)                    # it fills up before the machines poll
        self.poll(first)
        refused = self.refused(lambda: self.poll(second), 409)
        self.assertIn("at most 1", refused.read().decode())
        self.refused(lambda: self.poll(second), 410)                     # and its wait is over


class EmailCodes(Connect):
    """Sign-in codes the website emails: kept and checked here, so every guess counts, even all at once."""

    def code(self, email="you@example.com", address="198.51.100.7"):
        return self.site.call("/site/email-code", {"email": email, "address": address})["code"]

    def check(self, code, email="you@example.com", address="198.51.100.7"):
        return self.site.call("/site/email-check", {"email": email, "code": code, "address": address})

    def test_a_code_signs_in_once(self):
        code = self.code("You@Example.com ")
        self.assertRegex(code, r"^\d{6}$")
        self.assertEqual(self.check(code[:3] + " " + code[3:]), {"account": "email:you@example.com"})
        self.refused(lambda: self.check(code), 410)
        row = self.pool.store._db.execute("select count(*) from email_codes").fetchone()[0]
        self.assertEqual(row, 0)

    def test_only_a_salted_hash_is_kept(self):
        code = self.code()
        salt, digest = self.pool.store._db.execute("select salt, hash from email_codes").fetchone()
        self.assertNotIn(code, salt + digest)
        store = self.pool.store                                   # keyed with a secret that is not in pool.db
        self.assertEqual(store._code_mac(SITE, salt, code), digest)
        self.assertNotEqual(store._code_mac("another key", salt, code), digest)

    def test_guesses_all_at_once_each_count(self):
        code = self.code()
        wrong = "000000" if code != "000000" else "111111"
        answers = []

        def guess():
            try:
                self.check(wrong)
                answers.append(200)
            except urllib.error.HTTPError as e:
                answers.append(e.code)
        threads = [threading.Thread(target=guess) for _ in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(answers.count(400), 4)                  # four wrong tries are told so...
        self.assertEqual(answers.count(410), 36)                 # ...the fifth ends the code, and the rest find none
        self.refused(lambda: self.check(code), 410)               # so the right code no longer works

    def test_limits_per_address_emailed_and_per_network(self):
        for _ in range(5):
            self.code("a@example.com", address="198.51.100.1")
        self.refused(lambda: self.code("A@example.com", address="198.51.100.2"), 429)
        for i in range(20):
            self.code("b%d@example.com" % i, address="198.51.100.3")
        self.refused(lambda: self.code("c@example.com", address="198.51.100.3"), 429)

    def test_guesses_from_one_network_are_limited(self):
        for i in range(13):
            self.code("g%d@example.com" % i, address="198.51.100.%d" % i)
            for _ in range(5):
                try:
                    self.check("99999", "g%d@example.com" % i, address="203.0.113.9")   # never a code
                except urllib.error.HTTPError as e:
                    if e.code == 429:
                        self.assertEqual(i, 12)                # the 61st guess
                        return
        self.fail("60 guesses from one network were never refused")

    def test_a_refused_network_uses_up_none_of_an_inbox_s_codes(self):
        for i in range(20):
            self.code("n%d@example.com" % i, address="198.51.100.9")
        for _ in range(3):
            self.refused(lambda: self.code("victim@example.com", address="198.51.100.9"), 429)
        for _ in range(5):
            self.code("victim@example.com", address="198.51.100.10")   # all five are still there

    def test_a_flood_of_other_keys_never_resets_an_inbox_count(self):
        hosted, now = Hosted(), 1000.0
        for _ in range(5):
            self.assertTrue(hosted.may_email("victim@example.com", "198.51.100.1", now))
        self.assertFalse(hosted.may_email("victim@example.com", "198.51.100.2", now))
        for i in range(50001):
            hosted.may_guess("2001:db8::%x" % i, now + 1)
        self.assertTrue(hosted.may_guess("2001:db8::new", now + 120))       # sweeps and caps
        self.assertLess(len(hosted._windows), 30000)
        self.assertFalse(hosted.may_email("victim@example.com", "198.51.100.3", now + 121))

    def test_machine_codes_looked_up_by_one_person_are_limited(self):
        for _ in range(60):
            self.refused(lambda: self.site.call("/site/lookup", {"code": "AAAA-BBBB", "account": "github:5"}), 404)
        self.refused(lambda: self.site.call("/site/lookup", {"code": "AAAA-BBBB", "account": "github:5"}), 429)
        self.refused(lambda: self.site.call("/site/lookup", {"code": "AAAA-BBBB", "account": "github:6"}), 404)

    def test_not_an_address(self):
        for bad in ("someone", "a@b", 5, "x" * 70 + "@example.com"):
            self.refused(lambda: self.site.call("/site/email-code", {"email": bad, "address": "1.2.3.4"}), 400)


class Closed(Connect):
    """A coordinator that takes no new groups: for an account it has, every test above still holds."""

    def setUp(self):
        super().setUp()
        for account in ("email:you@example.com", "github:4242"):               # accounts from before it closed
            self.pool.store.account_group(account, make=True)
        self.pool.server.hosted.closed = True

    def test_nobody_new_gets_a_group(self):
        groups = len(self.pool.store._rows("select id from groups"))
        wait = self.wait()
        e = self.refused(lambda: self.allow(wait["code"], "email:new@example.com"), 403)
        self.assertIn("no new groups", json.loads(e.read())["error"])
        self.refused(lambda: self.machine.create_group("ours"), 403)
        self.assertEqual(len(self.pool.store._rows("select id from groups")), groups)
        self.assertIsNone(self.pool.store.account_group("email:new@example.com"))
        self.assertEqual(self.allow(wait["code"])["name"], "air")              # refusing one spends no code


class NoWebsite(unittest.TestCase):
    def test_a_coordinator_without_a_website_has_no_site_paths(self):
        pool = Pool(hosted=Hosted())
        self.addCleanup(pool.close)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            Client(pool.client.url, "anything").call("/site/lookup", {"code": "ABCD-EFGH"})
        self.assertEqual(caught.exception.code, 404)


class Limits(Connect):
    def setUp(self):
        super().setUp(connects_per_hour=2)

    def test_one_address_starts_few_waits(self):
        self.wait(), self.wait()
        self.refused(self.wait, 429)

    # the other tests start more waits than this limit allows
    test_one_account_one_group_and_two_machines_with_one_name = None
    test_a_code_is_allowed_once_and_runs_out = None
    test_a_full_group_is_refused_at_allow_and_said_at_poll = None


class BrowserSignIn(Connect):
    """Nothing typed: Allow returns a one-time proof to a port on the machine, and only that gets the key."""

    def start(self, port=50123):
        return self.machine.call("/connect", {"machine": "air", "os": "darwin", "port": port})

    def test_the_key_needs_the_proof_allow_sends_back(self):
        wait = self.start()
        self.assertEqual((wait["browser"], wait["url"]), (True, "https://site.test/connect?request=" + wait["code"]))
        seen = self.site.call("/site/lookup", {"code": wait["code"], "account": "email:you@example.com"})
        self.assertTrue(seen["browser"])
        allowed = self.allow(wait["code"])
        self.assertEqual((allowed["port"], allowed["name"]), (50123, "air"))
        self.assertNotIn("key", allowed)
        # whoever started the wait, and sent its link to someone else, has the secret but never the proof
        for body in ({}, {"proof": "a guess"}, {"proof": 5}, {"proof": wait["secret"]}):
            self.assertEqual(self.machine.call("/connect/poll", {"secret": wait["secret"], **body}), {"waiting": True})
        self.assertEqual(self.site.call("/site/machines", {"account": "email:you@example.com"})["machines"], [])
        got = self.machine.call("/connect/poll", {"secret": wait["secret"], "proof": allowed["proof"]})
        self.assertEqual(Client(self.url, got["key"]).status()["group"]["id"], allowed["group"])
        self.refused(lambda: self.machine.call("/connect/poll", {"secret": wait["secret"],
                                                                 "proof": allowed["proof"]}), 410)

    def test_a_port_is_a_port(self):
        for port in (80, 65536, "50123", True, "127.0.0.1:50123", 1.5):
            self.refused(lambda: self.start(port), 400)

    def test_a_pool_file_from_before_gains_the_columns(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "pool.db")
        old = sqlite3.connect(path)
        old.execute("create table connects (hash text primary key, user_code text unique, machine text, os text,"
                    " created real, address text, account text, name text, label text)")
        old.commit()
        old.close()
        store = Store(path)
        self.addCleanup(store._db.close)
        secret, code = store.connect_start("air", "darwin", "", 50123)
        self.assertEqual(store.connect_poll(secret), {"waiting": True})

    # the typed-code tests above already ran in Connect
    test_a_machine_gets_its_key_once_its_owner_allows_it = None
    test_one_account_one_group_and_two_machines_with_one_name = None
    test_the_website_forgets_a_machine = None
    test_a_code_is_allowed_once_and_runs_out = None
    test_only_the_website_may_allow = None
    test_bad_requests = None
    test_a_full_group_is_refused_at_allow_and_said_at_poll = None


class WhoMaySend(unittest.TestCase):
    """A send key runs commands on every other machine, so only an account's first machine gets one."""

    setUp, refused, wait, allow, poll = Connect.setUp, Connect.refused, Connect.wait, Connect.allow, Connect.poll
    ME = "email:you@example.com"

    def machine_for(self, name, account=ME):
        wait = self.wait(name)
        self.allow(wait["code"], account)
        got = self.poll(wait)
        client = Client(self.url, got["key"])
        self.addCleanup(client.close)
        return client, got

    def may_send(self, name, send, account=ME):
        return self.site.call("/site/may-send", {"account": account, "name": name, "send": send})

    def kinds(self):
        return {m["name"]: m["kind"] for m in self.site.call("/site/machines", {"account": self.ME})["machines"]}

    def test_only_the_first_machine_may_send(self):
        first, got = self.machine_for("studio")
        later, said = self.machine_for("air")
        self.assertEqual((got["send"], said["send"]), (True, False))
        self.assertEqual(said["machines_url"], "https://site.test/machines")
        self.assertEqual(self.kinds(), {"studio": "send", "air": "lend"})
        first.status()
        for tried in (later.status, later.keys, lambda: later.forget("studio"), lambda: later.invite("x", "send"),
                      lambda: later.call("/jobs", {"name": "n", "pieces": [{"argv": ["true"]}]})):
            why = json.loads(self.refused(tried, 403).read())["error"]
            self.assertIn("switch sending on at https://site.test/machines", why)
        later.pull("air", {"gb": 0, "cores": 0, "away": False}, {}, take=False)      # it still takes work

    def test_allow_says_beforehand_what_it_gives(self):
        seen = lambda code, account=self.ME: self.site.call("/site/lookup", {"code": code, "account": account})["send"]
        one, two = self.wait("one"), self.wait("two")
        self.assertTrue(seen(one["code"]))
        self.assertTrue(seen(two["code"]))
        self.assertTrue(self.allow(one["code"])["send"])
        self.assertFalse(seen(two["code"]))          # one is allowed and on its way: it has not polled yet
        self.assertFalse(self.allow(two["code"])["send"])
        self.assertFalse(self.poll(two)["send"])     # whichever asks for its key first
        self.assertTrue(self.poll(one)["send"])
        self.assertTrue(seen(self.wait("theirs")["code"], "github:7"))

    def test_the_owner_switches_sending_on_and_off(self):
        self.machine_for("studio")
        later, _ = self.machine_for("air")
        self.assertEqual(self.may_send("air", True), {"name": "air", "send": True})
        later.status()                               # the same key, now allowed
        self.may_send("air", False)
        self.refused(later.status, 403)

    def test_only_the_owner_switches_it(self):
        self.machine_for("studio")
        self.machine_for("air")
        self.machine_for("other", "github:7")
        self.refused(lambda: self.may_send("air", True, "github:7"), 400)       # not their machine
        self.refused(lambda: self.may_send("air", True, "github:8"), 400)       # no machines at all
        self.refused(lambda: self.may_send("nothing", True), 400)
        self.refused(lambda: self.may_send("air", "yes"), 400)
        self.refused(lambda: self.machine.call("/site/may-send", {"account": self.ME, "name": "air",
                                                                 "send": True}), 401)
        self.assertEqual(self.kinds()["air"], "lend")


# Stands in for the person and their browser: signs the request's page and presses Allow, then follows the
# redirect back to the machine.
PERSON = """import sys, urllib.parse, urllib.request
sys.path.insert(0, %r)
from sparepool.client import Client
code = urllib.parse.parse_qs(urllib.parse.urlsplit(sys.argv[1]).query)["request"][0]
said = Client(%r, %r).call("/site/allow", {"code": code, "account": "github:99", "label": "@octo"})
urllib.request.urlopen("http://127.0.0.1:%%d/callback?proof=%%s" %% (said["port"], said["proof"]), timeout=10).read()
"""


class LoginCommand(unittest.TestCase):
    """`sparepool login`, as a person runs it: it prints a page and a code, waits, then joins and lends."""

    @unittest.skipIf(sys.platform == "win32", "BROWSER with a Windows path is not parsed; the flow is the same code")
    def test_login_in_the_browser_types_nothing(self):
        pool = Pool(hosted=Hosted(site_token=SITE, connect_url="https://site.test/connect"))
        self.addCleanup(pool.close)
        home = tempfile.mkdtemp()
        person = os.path.join(home, "person.py")
        with open(person, "w") as f:
            f.write(PERSON % (ROOT, pool.client.url, SITE))
        env = dict(os.environ, SPAREPOOL_HOME=os.path.join(home, "sp"), PYTHONPATH=ROOT,
                   BROWSER="%s %s %%s" % (shlex.quote(sys.executable), shlex.quote(person)))
        for ssh in ("SSH_CONNECTION", "SSH_TTY"):
            env.pop(ssh, None)
        env.setdefault("DISPLAY", ":0")
        done = subprocess.run([sys.executable, "-m", "sparepool", "login", "--at", pool.client.url, "--no-login",
                               "--name-here", "kitchen-air"], env=env, cwd=ROOT, capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Connected: kitchen-air is now one of your machines (signed in as @octo).", done.stdout)
        self.assertNotIn("enter this code", done.stdout)
        self.assertNotIn("pool's owner", done.stdout)
        own = Client(pool.client.url, read(os.path.join(home, "sp", "key")).strip())
        self.addCleanup(own.close)
        self.assertEqual(own.status()["group"]["name"], "my-machines")

    def wait_for_a_second_machine(self, pool):
        """A home folder of a second machine signed in to the same account, as login leaves it."""
        machine, site = Client(pool.client.url, ""), Client(pool.client.url, SITE)
        wait = machine.call("/connect", {"machine": "air", "os": "darwin"})
        site.call("/site/allow", {"code": wait["code"], "account": "github:99"})
        key = machine.call("/connect/poll", {"secret": wait["secret"]})["key"]
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        with open(os.path.join(home, "key"), "w") as f:
            f.write(key)
        with open(os.path.join(home, "join.json"), "w") as f:
            json.dump({"scheduler": pool.client.url, "name": "air", "verify": "ca"}, f)
        return home

    def test_when_a_browser_can_be_expected(self):
        self.assertTrue(signin.browser_here({}, "darwin"))
        self.assertTrue(signin.browser_here({}, "win32"))
        self.assertFalse(signin.browser_here({"SSH_CONNECTION": "x"}, "darwin"))
        self.assertFalse(signin.browser_here({}, "linux"))
        self.assertTrue(signin.browser_here({"DISPLAY": ":0"}, "linux"))

    def test_login_joins_once_allowed(self):
        pool = Pool(hosted=Hosted(site_token=SITE, connect_url="https://site.test/connect"))
        self.addCleanup(pool.close)
        home = tempfile.mkdtemp()
        env = dict(os.environ, SPAREPOOL_HOME=home, PYTHONPATH=ROOT)
        run = subprocess.Popen([sys.executable, "-m", "sparepool", "login", "--at", pool.client.url, "--no-browser",
                                "--no-login", "--name-here", "kitchen-air"], env=env, cwd=ROOT,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: run.poll() is None and run.kill())
        said, code = "", None
        while code is None:
            line = run.stdout.readline()
            self.assertTrue(line, "login ended early: " + said)
            said += line
            found = re.fullmatch(r"\s+([A-Z2-9]{4}-[A-Z2-9]{4})\s*", line)
            code = found and found.group(1)
        self.assertIn("https://site.test/connect", said)
        self.assertNotIn("?code=", said)
        Client(pool.client.url, SITE).call("/site/allow", {"code": code, "account": "github:99", "label": "@octo"})
        out, _ = run.communicate(timeout=60)
        self.assertEqual(run.returncode, 0, said + out)
        self.assertIn("Connected: kitchen-air is now one of your machines (signed in as @octo).", out)
        self.assertIn("Lending now", out)
        self.assertIn("It runs your work, and it can send work too.", out)     # the account's first
        second = self.wait_for_a_second_machine(pool)
        said = subprocess.run([sys.executable, "-m", "sparepool", "status"], env=dict(env, SPAREPOOL_HOME=second),
                              cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertIn("switch sending on at https://site.test/machines", said.stderr)   # the person is told
        self.assertNotIn("takes no work yet", out)                       # it does: nothing says otherwise
        joined = json.loads(read(os.path.join(home, "join.json")))
        self.assertEqual((joined["scheduler"], joined["name"], joined["verify"]), (pool.client.url, "kitchen-air", "ca"))
        self.assertEqual(read(os.path.join(home, "mode")).strip(), "lend")
        own = Client(pool.client.url, read(os.path.join(home, "key")).strip())
        self.addCleanup(own.close)
        self.assertEqual(own.status()["group"]["id"], joined["group"])


class WhereItSendsYou(unittest.TestCase):
    """The coordinator says which page to sign in on. It is opened, so it must be a page."""

    def test_only_a_web_page_is_ever_opened(self):
        for good in ("https://sparepool.dev/connect?request=ABCD-1234", "https://pool.example.com:8443/connect",
                     "http://localhost:8787/connect?request=ABCD-1234", "http://127.0.0.1:8787/connect"):
            self.assertTrue(signin.is_web_page(good), good)
        for bad in (r"\\evil.example\share\payload.exe", "file:///Applications/Calculator.app", "C:/Windows/calc.exe",
                    "http://evil.example/connect", "javascript:alert(1)", "ms-settings:", "https://", "", None, 7,
                    "https://x.dev/\x1b[2J", "https://x.dev/a b", "https://x.dev/\n", "https://you@evil.example/",
                    "http://localhost.evil.example/", "HTTPS://x.dev/\" & calc"):
            self.assertFalse(signin.is_web_page(bad), bad)
            for through in (cli._through_browser, cli._by_typed_code):
                client = mock.Mock()
                client.call.return_value = {"browser": True, "url": bad, "code": "ABCD-1234", "secret": "s",
                                            "expires_in": 0}
                with mock.patch("webbrowser.open") as opened, self.assertRaisesRegex(SystemExit, "Nothing was opened"):
                    through(client, "https://pool.example.com", mock.Mock(name_here="mac"))
                opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
