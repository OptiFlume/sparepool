"""Each system's layer: the arithmetic of the Windows one (runs anywhere), and the self-test here."""
import io
import sys
import unittest

from sparepool import login, selftest
from sparepool.hosts import windows


class WindowsArithmetic(unittest.TestCase):
    def test_memory_load_becomes_a_pressure_verdict(self):
        self.assertEqual([windows.pressure_from_load(n) for n in (40, 89, 90, 95, 96, 100)], [1, 1, 2, 2, 4, 4])

    def test_processor_share_from_system_times(self):
        # Kernel time includes idle time on Windows.
        self.assertEqual(windows.busy_share((0, 0, 0), (75, 100, 0)), 0.25)
        self.assertEqual(windows.busy_share((0, 0, 0), (0, 0, 0)), 0.0)

    def test_memory_in_the_shape_the_rules_read(self):
        kinds = windows.memory_kinds(16 * 2**30, 4 * 2**30)
        self.assertEqual((kinds["free"], kinds["active"]), (4.0, 12.0))
        self.assertEqual(sum(kinds.values()), 16.0)

    def test_power(self):
        self.assertEqual(windows.power_from_status(0, 1), (True, True))      # laptop, unplugged
        self.assertEqual(windows.power_from_status(1, 8), (True, False))     # laptop, charging
        self.assertEqual(windows.power_from_status(1, 128), (False, False))  # no battery


class LoginItems(unittest.TestCase):
    def test_mac(self):
        path, body = login.plan("/h/.sparepool", "darwin", "/usr/bin/python3", "/Users/x")
        self.assertEqual(path.replace("\\", "/"), "/Users/x/Library/LaunchAgents/com.sparepool.agent.plist")
        self.assertIn("<string>/usr/bin/python3</string>", body)
        self.assertIn("<key>SPAREPOOL_HOME</key>", body)

    def test_windows(self):
        path, body = login.plan(r"C:\Users\x\.sparepool", "win32", r"C:\Python312\python.exe", r"C:\Users\x")
        self.assertTrue(path.endswith("sparepool-agent.cmd"))
        self.assertIn("Startup", path)
        self.assertIn("-m sparepool agent --log", body)
        self.assertIn("\r\n", body)


@unittest.skipUnless(sys.platform in ("darwin", "win32"), "lends only on macOS and Windows")
class SelfTestHere(unittest.TestCase):
    def test_every_check_passes_on_this_machine(self):
        out = io.StringIO()
        ok = selftest.run(say=lambda line: out.write(line + "\n"), hold_mb=60)
        self.assertTrue(ok, out.getvalue())
