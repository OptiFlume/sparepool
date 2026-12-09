"""The one-line installer: code in this user's folder, a command beside it, updates in place."""
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Installer(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env = dict(os.environ, HOME=self.home, USERPROFILE=self.home, XDG_DATA_HOME=os.path.join(self.home, "data"),
                        LOCALAPPDATA=os.path.join(self.home, "local"), SPAREPOOL_HOME=os.path.join(self.home, ".sp"),
                        SPAREPOOL_NO_PATH="1", SPAREPOOL_FROM=ROOT)
        self.env.pop("PYTHONPATH", None)

    def install(self, **env):
        done = subprocess.run([sys.executable, os.path.join(ROOT, "install.py")], env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=120, cwd=self.home)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def command(self):
        if sys.platform == "win32":
            return [os.path.join(self.home, "local", "sparepool", "bin", "sparepool.cmd")]
        return [os.path.join(self.home, ".local", "bin", "sparepool")]

    def test_install_then_update(self):
        said = self.install()
        self.assertIn("Installed sparepool ", said)
        self.assertIn("sparepool create our-macs", said)
        run = subprocess.run(self.command() + ["--version"], env=self.env, capture_output=True, text=True,
                             cwd=self.home)
        self.assertTrue(run.stdout.startswith("sparepool "), run.stdout + run.stderr)
        self.assertIn("Installed", self.install())                 # again: an update in place
        base = os.path.join(self.home, "local" if sys.platform == "win32" else os.path.join("data"), "sparepool")
        self.assertIn("code", os.listdir(base))
        self.assertFalse([n for n in os.listdir(base) if n.endswith((".new", ".old"))])   # nothing left half-done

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

    def test_never_main_when_github_cannot_say(self):
        for github in (self.github(), self.github(api="not json"),
                       self.github(page="https://github.com/OptiFlume/sparepool/releases")):
            with self.assertRaises(SystemExit) as stop:
                self.install.latest_release(github)
            self.assertIn("SPAREPOOL_REF=", str(stop.exception))


if __name__ == "__main__":
    unittest.main()
