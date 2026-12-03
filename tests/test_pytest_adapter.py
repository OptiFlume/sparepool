import os
import tempfile
import unittest

from sparepool.adapters import pytest as adapter

JUNIT = """<testsuites><testsuite>
<testcase classname="tests.test_a.TestThing" name="one" time="1.5"/>
<testcase classname="tests.test_a.TestThing" name="two" time="0.5"/>
<testcase classname="tests.test_b" name="plain_function" time="4.0"/>
<testcase classname="tests.sub.test_c.TestDeep" name="x" time="0.25"/>
<testcase classname="tests.test_gone.TestOld" name="x" time="9.0"/>
</testsuite></testsuites>"""


class PytestAdapterTest(unittest.TestCase):
    def setUp(self):
        self.cwd = tempfile.mkdtemp()
        for name in ("tests/test_a.py", "tests/test_b.py", "tests/sub/test_c.py", "tests/helper.py"):
            path = os.path.join(self.cwd, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
        self.junit = os.path.join(self.cwd, "junit.xml")
        with open(self.junit, "w") as f:
            f.write(JUNIT)

    def test_it_finds_test_files_and_nothing_else(self):
        self.assertEqual(adapter.find_files(self.cwd), ["tests/sub/test_c.py", "tests/test_a.py", "tests/test_b.py"])
        self.assertEqual(adapter.find_files(self.cwd, ["tests/test_b.py"]), ["tests/test_b.py"])

    def test_an_earlier_report_says_how_long_each_file_takes(self):
        self.assertEqual(adapter.seconds_from_junit(self.junit, self.cwd),
                         {"tests/test_a.py": 2.0, "tests/test_b.py": 4.0, "tests/sub/test_c.py": 0.25})

    def test_pieces_cover_every_file_once_and_can_be_read_back(self):
        files = adapter.find_files(self.cwd)
        pieces = adapter.pieces(self.cwd, "/some/python", files, {"tests/test_a.py": 2.0, "tests/test_b.py": 4.0},
                                target_s=0, need_gb=2, extra=["--timeout=60"])
        covered = sorted(f for p in pieces for f in adapter.files_of(p))
        self.assertEqual(covered, sorted(files))
        self.assertTrue(all(p["cwd"] == self.cwd and p["need_gb"] == 2 for p in pieces))
        self.assertIn("/some/python -m pytest -q --timeout=60 ", pieces[0]["cmd"])
        untimed = [p for p in pieces if "test_c" in p["cmd"]][0]
        self.assertEqual(untimed["est_s"], 4.0)                      # never timed: the middle of the known times

    def test_short_files_are_grouped_and_long_ones_stand_alone(self):
        seconds = {"long": 184.0, "mid1": 40.0, "mid2": 35.0, "a": 20.0, "b": 15.0, "c": 5.0, "d": 1.0}
        groups = adapter.pack(list(seconds), seconds, 60)
        self.assertEqual(groups, [["long"], ["mid1", "a"], ["mid2", "b", "c", "d"]])
        self.assertEqual(sorted(f for g in groups for f in g), sorted(seconds))      # every file once
        self.assertTrue(all(sum(seconds[f] for f in g) <= 60 for g in groups if g != ["long"]))

    def test_a_target_of_zero_means_one_file_per_piece(self):
        self.assertEqual(adapter.pack(["a", "b"], {"a": 1.0, "b": 2.0}, 0), [["a"], ["b"]])

    def test_it_remembers_how_long_files_took(self):
        home = tempfile.mkdtemp()
        job = {"pieces": [
            {"cmd": "py -m pytest -q tests/test_a.py", "seconds": 3.0, "note": ""},
            {"cmd": "py -m pytest -q tests/test_b.py", "seconds": 1.0, "note": "used more memory than it asked for"},
            {"cmd": "py -m pytest -q tests/test_a.py tests/test_b.py", "seconds": 7.0, "note": ""},
        ]}
        self.assertEqual(adapter.remember(home, self.cwd, job), 1)   # only the clean single-file piece
        self.assertEqual(adapter.recall(home, self.cwd), {"tests/test_a.py": 3.0})
        self.assertEqual(adapter.recall(home, "/another/project"), {})
