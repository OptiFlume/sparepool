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


if __name__ == "__main__":
    unittest.main()
