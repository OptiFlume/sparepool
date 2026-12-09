"""Connecting a machine from the browser: it waits with a short code, its owner allows it on the website,
and it gets a key in that person's group. The website never sees a key."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error

from sparepool.client import Client
from sparepool.scheduler import Hosted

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
            seen = self.site.call("/site/lookup", {"code": typed})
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
        self.assertEqual(self.allow(second["code"]), {"group": group, "name": "air-2"})
        self.poll(first), self.poll(second)
        listed = self.site.call("/site/machines", {"account": "email:you@example.com"})
        self.assertEqual(listed["group"], group)
        self.assertEqual([m["name"] for m in listed["machines"]], ["air", "air-2"])   # no unheld "owner" key
        self.assertFalse([m for m in listed["machines"] if "key" in m or "hash" in m])
        other = self.wait("air")
        self.assertNotEqual(self.allow(other["code"], "github:4242")["group"], group)
        self.assertEqual(self.site.call("/site/machines", {"account": "github:7"}), {"group": None, "machines": []})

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
        self.refused(lambda: self.site.call("/site/lookup", {"code": late["code"]}), 404)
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
            self.refused(lambda: self.site.call(path, body), 404 if path == "/site/lookup" else 400)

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


class LoginCommand(unittest.TestCase):
    """`sparepool login`, as a person runs it: it prints a page and a code, waits, then joins and lends."""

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
        self.assertIn("Connected: this machine is kitchen-air, in the group of @octo.", out)
        self.assertIn("Lending now", out)
        self.assertNotIn("takes no work yet", out)                       # it does: nothing says otherwise
        joined = json.loads(read(os.path.join(home, "join.json")))
        self.assertEqual((joined["scheduler"], joined["name"], joined["verify"]), (pool.client.url, "kitchen-air", "ca"))
        self.assertEqual(read(os.path.join(home, "mode")).strip(), "lend")
        own = Client(pool.client.url, read(os.path.join(home, "key")).strip())
        self.addCleanup(own.close)
        self.assertEqual(own.status()["group"]["id"], joined["group"])


if __name__ == "__main__":
    unittest.main()
