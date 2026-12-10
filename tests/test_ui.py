"""`sparepool ui`: the page's server, with a real hosted coordinator behind it."""
import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from sparepool import cli, policy, ui
from sparepool.client import Client
from sparepool.scheduler import Hosted

from .helpers import TRUE, Pool


class PageTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        patches = [mock.patch.object(cli, "HOME", self.home),
                   mock.patch.object(cli, "_to_clipboard", lambda text: False)]   # leave the real clipboard alone
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.pool = Pool(hosted=Hosted(), path=os.path.join(self.home, "coordinator.db"))
        self.addCleanup(self.pool.close)
        self.url = self.pool.client.url
        self.server, address = ui.make_server()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.secret = address.split("#k=")[1]

    def join_group(self, kind="send"):
        """This machine is the owner of a group on the coordinator (or a lending machine of it)."""
        made = Client(self.url, "").create_group("family")
        key = made["key"]
        if kind == "lend":
            key = Client(self.url, made["key"]).invite("air", "lend")
        cli._write_secret(cli._path("key"), key)
        with open(cli._path("join.json"), "w") as f:
            json.dump({"scheduler": self.url, "name": "studio" if kind == "send" else "air", "verify": "ca",
                       "group": made["group"]}, f)
        return made

    def ask(self, method, path, body=None, secret=None, host=None, kind="application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        headers = {"Host": host or "127.0.0.1:%d" % self.port, "X-Sparepool-UI": self.secret if secret is None else secret}
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers["Content-Type"] = kind
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        try:
            return response.status, json.loads(raw), response
        except ValueError:
            return response.status, raw, response

    # --- who may use it ------------------------------------------------------------


class Page(PageTest):
    def test_the_api_needs_this_runs_secret(self):
        self.join_group()
        self.assertEqual(self.ask("GET", "/api/state", secret="")[0], 403)
        self.assertEqual(self.ask("GET", "/api/state", secret="x" * 32)[0], 403)
        self.assertEqual(self.ask("POST", "/api/mode", {"mode": "pause"}, secret="")[0], 403)
        self.assertFalse(os.path.exists(cli._path("mode")))
        self.assertEqual(self.ask("GET", "/api/state")[0], 200)

    def test_another_host_name_is_refused(self):
        """A website that points its own name at 127.0.0.1 (DNS rebinding) is not this page."""
        self.assertEqual(self.ask("GET", "/", host="evil.example:%d" % self.port)[0], 421)
        self.assertEqual(self.ask("GET", "/api/state", host="evil.example")[0], 421)
        self.assertEqual(self.ask("GET", "/", host="localhost:%d" % self.port)[0], 200)

    def test_the_page_allows_only_its_own_scripts(self):
        status, body, response = self.ask("GET", "/", secret="")      # the page itself needs no secret
        self.assertEqual(status, 200)
        self.assertIn(b"<script src=\"/app.js\"", body)
        policy = response.getheader("Content-Security-Policy")
        self.assertIn("script-src 'self'", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
        for path in ("/app.js", "/app.css"):
            self.assertEqual(self.ask("GET", path, secret="")[0], 200, path)
        self.assertEqual(self.ask("GET", "/../cli.py", secret="")[0], 404)

    # --- what it shows -----------------------------------------------------------------

    def test_state_shows_this_machine_and_its_group(self):
        made = self.join_group()
        Client(self.url, made["key"]).pull("studio", {"gb": 2, "cores": 4, "away": False}, {"os": "darwin"}, take=False)
        with open(cli._path("watch.jsonl"), "w") as f:
            f.write("half a line\n")
            f.write(json.dumps({"t": __import__("time").time(), "away": False, "could_lend": {"gb": 2, "cores": 4},
                                "lending_gb": 0, "pieces": 0}) + "\n")
        status, s, _ = self.ask("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIsNone(s["error"])
        self.assertEqual(s["machine"]["name"], "studio")
        self.assertEqual(s["machine"]["mode"], "lend")
        self.assertEqual(len(s["machine"]["minutes"]), 1)               # the cut line is skipped
        self.assertEqual(s["status"]["group"]["name"], "family")
        self.assertEqual([a["name"] for a in s["status"]["agents"]], ["studio"])
        self.assertNotIn(open(cli._path("key")).read(), json.dumps(s))   # the key never reaches the page

    def test_a_lending_machine_sees_itself_not_the_pool(self):
        self.join_group(kind="lend")
        status, s, _ = self.ask("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIsNone(s["status"])
        self.assertIn("only machines that give it work see the whole pool", s["note"])
        self.assertIsNone(s["error"])
        self.assertEqual(s["machine"]["name"], "air")

    def test_a_machine_in_no_pool_says_so(self):
        status, s, _ = self.ask("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("not connected yet. Run `sparepool login`", s["error"])

    def test_a_job_and_its_output(self):
        made = self.join_group()
        job = Client(self.url, made["key"]).submit("checks", [{"cmd": TRUE}])
        status, j, _ = self.ask("GET", "/api/jobs/" + job)
        self.assertEqual(status, 200)
        self.assertEqual(j["name"], "checks")
        self.assertEqual(len(j["pieces"]), 1)
        self.assertEqual(self.ask("GET", "/api/jobs/..%2fstatus")[0], 400)

    # --- what it changes -------------------------------------------------------------

    def test_mode_buttons_write_the_mode_file(self):
        for mode in ("pause", "watch", "lend"):
            status, answer, _ = self.ask("POST", "/api/mode", {"mode": mode})
            self.assertEqual((status, answer), (200, {"mode": mode}))
            self.assertEqual(open(cli._path("mode")).read().strip(), mode)
        self.assertEqual(self.ask("POST", "/api/mode", {"mode": "everything"})[0], 400)
        self.assertEqual(self.ask("POST", "/api/mode", b"mode=pause", kind="application/x-www-form-urlencoded")[0], 415)
        self.assertEqual(self.ask("POST", "/api/mode", b"[1]")[0], 400)
        self.assertEqual(open(cli._path("mode")).read().strip(), "lend")

    def test_invite_puts_the_code_in_a_file_never_on_the_page(self):
        self.join_group()
        status, answer, _ = self.ask("POST", "/api/invite", {"name": "kitchen-air"})
        self.assertEqual(status, 200)
        self.assertEqual(answer["name"], "kitchen-air")
        self.assertFalse(answer["copied"])
        code = open(answer["file"]).read().strip()
        self.assertTrue(code)
        self.assertNotIn(code, json.dumps(answer))
        if os.name == "posix":
            self.assertEqual(os.stat(answer["file"]).st_mode & 0o777, 0o600)
        self.assertEqual(self.ask("POST", "/api/invite", {"name": "../../evil"})[0], 400)
        self.assertEqual(self.ask("POST", "/api/invite", {"name": ""})[0], 400)

    def test_forget_takes_a_machine_out(self):
        self.join_group()
        self.ask("POST", "/api/invite", {"name": "kitchen-air"})
        status, gone, _ = self.ask("POST", "/api/forget", {"name": "kitchen-air"})
        self.assertEqual(status, 200)
        self.assertTrue(gone["key"])
        self.assertEqual(self.ask("POST", "/api/forget", {"name": "kitchen-air"})[0], 404)
        self.assertEqual(self.ask("POST", "/api/nothing", {"name": "x"})[0], 404)

    def test_an_invite_file_stays_in_its_folder(self):
        for bad in ("../../evil", "a/b", "", ".hidden"):
            with self.assertRaises(ValueError, msg=bad):
                cli.save_invite(bad, "code")
        path, _ = cli.save_invite("kitchen-air", "code")
        self.assertEqual(os.path.dirname(path), os.path.realpath(cli._path("invites")))

    def test_the_address_goes_to_a_private_file_not_the_screen(self):
        import contextlib, io
        out = io.StringIO()
        with mock.patch.object(ui.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stdout(out):
            seen = {}
            real = cli._write_secret
            with mock.patch.object(cli, "_write_secret", lambda p, t: (seen.update(path=p, text=t), real(p, t))):
                ui.run(open_browser=False)
        self.assertIn("#k=", seen["text"])
        self.assertNotIn("#k=", out.getvalue())
        self.assertIn(seen["path"], out.getvalue())
        self.assertFalse(os.path.exists(seen["path"]))       # gone once the page stops


if __name__ == "__main__":
    unittest.main()


class Schedule(PageTest):
    def test_the_page_sets_when_this_machine_lends(self):
        self.addCleanup(policy.reset)
        self.join_group()
        self.assertEqual(self.ask("GET", "/api/state")[1]["schedule"]["when"], "any time")
        status, said, _ = self.ask("POST", "/api/schedule", {"when": "22:00-07:00"})
        self.assertEqual((status, said["when"], said["says"]), (200, "22:00-07:00", "every day from 10 pm to 7 am"))
        self.assertEqual(self.ask("GET", "/api/state")[1]["schedule"]["when"], "22:00-07:00")
        with open(cli._path("config.json")) as f:
            self.assertEqual(json.load(f), {"lend_when": "22:00-07:00"})     # what the agent reads

    def test_one_it_cannot_read_is_refused_and_nothing_changes(self):
        self.addCleanup(policy.reset)
        self.join_group()
        for bad in ("sometimes", "", None, "9am-9am"):
            status, said, _ = self.ask("POST", "/api/schedule", {"when": bad})
            self.assertEqual(status, 400, bad)
        self.assertEqual(self.ask("GET", "/api/state")[1]["schedule"]["when"], "any time")

    def test_the_page_hears_how_each_run_stands(self):
        made = self.join_group()
        own = Client(self.url, made["key"])
        job = own.submit("suite", [{"cmd": TRUE, "direct": True} for _ in range(3)])
        offer = {"gb": 8, "cores": 8, "away": True, "direct": True}
        got = own.pull("studio", offer, {})
        own.done("studio", got["id"], "ok", exit_code=0)
        own.pull("studio", offer, {})
        status = self.ask("GET", "/api/state")[1]["status"]
        shown = status["jobs"][0]
        self.assertEqual((shown["id"], shown["counts"]), (job, {"ok": 1, "running": 1, "waiting": 1}))
        self.assertEqual((shown["machines"], shown["running_on"]), (1, 1))
        self.assertEqual(status["agents"][0]["working"], 1)
