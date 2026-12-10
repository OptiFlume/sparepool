"""The one-line installer: code in this user's folder, a command beside it, updates in place."""
import io
import os
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Installer(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env = dict(os.environ, HOME=self.home, USERPROFILE=self.home, XDG_DATA_HOME=os.path.join(self.home, "data"),
                        LOCALAPPDATA=os.path.join(self.home, "local"), SPAREPOOL_HOME=os.path.join(self.home, ".sp"),
                        SPAREPOOL_NO_PATH="1", SPAREPOOL_FROM=ROOT)
        self.env.pop("PYTHONPATH", None)

    def install(self, cwd=None, **env):
        done = subprocess.run([sys.executable, os.path.join(ROOT, "install.py")], env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=120, cwd=cwd or self.home)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def command(self):
        if sys.platform == "win32":
            return [os.path.join(self.home, "local", "sparepool", "bin", "sparepool.cmd")]
        return [os.path.join(self.home, ".local", "bin", "sparepool")]

    def test_install_then_update(self):
        said = self.install()
        self.assertIn("Installed sparepool ", said)
        self.assertIn("login (sign in on sparepool.dev)", said)
        run = subprocess.run(self.command() + ["--version"], env=self.env, capture_output=True, text=True,
                             cwd=self.home)
        self.assertTrue(run.stdout.startswith("sparepool "), run.stdout + run.stderr)
        self.assertIn("Installed", self.install())                 # again: an update in place
        base = os.path.join(self.home, "local" if sys.platform == "win32" else os.path.join("data"), "sparepool")
        self.assertIn("code", os.listdir(base))
        self.assertFalse([n for n in os.listdir(base) if n.endswith((".new", ".old"))])   # nothing left half-done

    def test_the_hint_works_in_the_window_that_installed(self):
        """A PATH the installer changes reaches only new windows, so the hint names the command in full."""
        said = self.install()
        full = '& "%s"' % self.command()[0] if sys.platform == "win32" else "~/.local/bin/sparepool"
        self.assertIn("Next: %s login" % full, said)
        bin_dir = os.path.dirname(self.command()[0])
        said = self.install(PATH=bin_dir + os.pathsep + self.env.get("PATH", ""))
        self.assertIn("Next: sparepool login", said)

    def test_a_machine_with_a_pool_is_told_it_was_not_signed_in(self):
        os.makedirs(self.env["SPAREPOOL_HOME"])
        with open(os.path.join(self.env["SPAREPOOL_HOME"], "join.json"), "w") as f:
            f.write('{"scheduler": "https://old.example:7878"}')
        said = self.install(SPAREPOOL_NO_LOGIN="1")
        self.assertIn("already has a pool saved (https://old.example:7878)", said)
        self.assertIn("login --replace", said)
        self.assertNotIn("Next:", said)

    def test_what_runs_after_installing(self):
        sys.path.insert(0, ROOT)
        self.addCleanup(sys.path.remove, ROOT)
        import install
        self.assertEqual(install.then_run([], None, True), ["login"])      # new machine, a person: sign in
        self.assertEqual(install.then_run([], None, False), None)          # a script: install only
        self.assertEqual(install.then_run([], "https://x", True), None)    # never leaves a pool by itself
        self.assertEqual(install.then_run(["join", "c"], "https://x", False), ["join", "c"])

    def test_started_inside_another_copy_of_sparepool(self):
        """A folder that holds a `sparepool` package (a clone of the source, an old copy) where the
        installer or the command is started: the installed code runs, never that one."""
        clone = os.path.join(self.home, "clone")
        os.makedirs(os.path.join(clone, "sparepool"))
        for name, body in (("__init__.py", ""), ("__main__.py", "print('THE OTHER COPY')\n"),
                           ("cli.py", "def main():\n    print('THE OTHER COPY')\n")):
            with open(os.path.join(clone, "sparepool", name), "w") as f:
                f.write(body)
        said = self.install(cwd=clone)
        self.assertIn("Installed sparepool ", said)
        self.assertNotIn("THE OTHER COPY", said)
        run = subprocess.run(self.command() + ["--version"], env=self.env, capture_output=True, text=True, cwd=clone)
        self.assertTrue(run.stdout.startswith("sparepool "), run.stdout + run.stderr)

    def test_an_update_while_the_agent_runs(self):
        """The agent at login runs in the folder above the code: on Windows a process's working folder
        cannot be renamed, and an update replaces the code folder by renaming it."""
        self.install()
        code = os.path.join(self.home, "local" if sys.platform == "win32" else "data", "sparepool", "code")
        folder = subprocess.run([sys.executable, "-c", "from sparepool import login; print(login.agent_folder())"],
                                env=dict(self.env, PYTHONPATH=code), capture_output=True, text=True,
                                cwd=self.home).stdout.strip()
        self.assertEqual(os.path.normcase(folder), os.path.normcase(os.path.dirname(code)))
        agent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=folder)
        self.addCleanup(agent.wait)
        self.addCleanup(agent.kill)
        self.assertIn("Installed", self.install())

    def test_a_machine_in_no_pool_is_told_to_join(self):
        run = subprocess.run([sys.executable, "-m", "sparepool", "status"], env=self.env, capture_output=True,
                             text=True, cwd=ROOT, timeout=60)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("not connected yet", run.stderr)
        self.assertNotIn("sparepool serve", run.stderr)

    def test_a_pack_cannot_write_outside_its_folder(self):
        sys.path.insert(0, ROOT)
        self.addCleanup(sys.path.remove, ROOT)
        import install
        pack = os.path.join(self.home, "pack.tar.gz")
        with tarfile.open(pack, "w:gz") as tar:
            for name, data in (("top/sparepool/__main__.py", b"print('ok')\n"),
                               ("top/sparepool/../../escaped.txt", b"no\n"),
                               ("top/other/file.txt", b"not the package\n")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("top/sparepool/link")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(link)
        out = tempfile.mkdtemp(dir=self.home)
        package = install.unpack(pack, out)
        self.assertEqual(sorted(os.listdir(package)), ["__main__.py"])
        self.assertFalse(os.path.exists(os.path.join(self.home, "escaped.txt")))
        self.assertFalse(os.path.exists(os.path.join(out, "escaped.txt")))


class LatestRelease(unittest.TestCase):
    """Which release the installer picks: a tag, and never the main branch."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        self.addCleanup(sys.path.remove, ROOT)
        import install
        self.install = install

    def github(self, api=None, page=None):
        """A stand-in for urlopen: `api` is the API's JSON body, `page` the URL the release page lands on;
        None for either means that request fails."""
        class Answer(io.BytesIO):
            def __init__(self, body, url):
                super().__init__(body)
                self.url = url

            def geturl(self):
                return self.url

        def open_url(url, timeout):
            if url.startswith("https://api.github.com/") and api is not None:
                return Answer(api.encode(), url)
            if url.endswith("/releases/latest") and url.startswith("https://github.com/") and page is not None:
                return Answer(b"<html>", page)
            raise OSError("HTTP Error 403: rate limit exceeded")
        return open_url

    def test_the_api_names_the_release(self):
        self.assertEqual(self.install.latest_release(self.github(api='{"tag_name": "v0.3.1"}')), "v0.3.1")

    def test_when_the_api_refuses_the_release_page_names_it(self):
        page = "https://github.com/OptiFlume/sparepool/releases/tag/v0.3.1"
        self.assertEqual(self.install.latest_release(self.github(page=page)), "v0.3.1")
        self.assertEqual(self.install.latest_release(self.github(api='{"tag_name": "main"}', page=page)), "v0.3.1")

    def test_a_python_without_certificates_is_named(self):
        def open_url(url, timeout):
            raise urllib.error.URLError(ssl.SSLCertVerificationError(
                1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate"))
        with self.assertRaises(SystemExit) as stop:
            self.install.latest_release(open_url)
        said = str(stop.exception)
        self.assertIn("check GitHub's certificate", said)
        self.assertIn(sys.executable, said)

    def test_another_failure_is_named_too(self):
        with self.assertRaises(SystemExit) as stop:
            self.install.latest_release(self.github())
        self.assertIn("rate limit exceeded", str(stop.exception))

    def test_never_main_when_github_cannot_say(self):
        for github in (self.github(), self.github(api="not json"),
                       self.github(page="https://github.com/OptiFlume/sparepool/releases")):
            with self.assertRaises(SystemExit) as stop:
                self.install.latest_release(github)
            self.assertIn("SPAREPOOL_REF=", str(stop.exception))



@unittest.skipUnless(sys.platform == "darwin", "the Mac's own certificates are a macOS fallback")
class NoCertificates(unittest.TestCase):
    """Python from python.org comes with no certificate authorities until "Install Certificates" is run:
    the installer and the agent then use the Mac's own."""

    def test_both_fall_back_to_the_macs_certificates(self):
        probe = ("import ssl, install; from sparepool import door\n"
                 "print(ssl.create_default_context().cert_store_stats()['x509_ca'],"
                 " install.web_context().cert_store_stats()['x509_ca'],"
                 " door.public_context().cert_store_stats()['x509_ca'])")
        env = dict(os.environ, SSL_CERT_FILE=os.path.join(ROOT, "no-such-file"), SSL_CERT_DIR=os.path.join(ROOT, "no-such-dir"))
        run = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True, cwd=ROOT, timeout=60)
        plain, installer, agent = (int(n) for n in run.stdout.split())
        if plain:
            self.skipTest("this Python always loads the Mac's certificates (Apple's own Python does)")
        self.assertGreater(installer, 0)
        self.assertGreater(agent, 0)


if __name__ == "__main__":
    unittest.main()
