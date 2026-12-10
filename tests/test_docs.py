"""Every `sparepool` command the docs show is one the program has. They are read, never run."""
import contextlib
import io
import os
import re
import shlex
import unittest

from sparepool import cli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def shown():
    """(where, words) for every sparepool command in a shell block of the docs."""
    files = ["README.md"] + [os.path.join(d, f) for top in ("docs", "deploy") for d, _, fs in os.walk(os.path.join(ROOT, top))
                             for f in fs if f.endswith(".md")]
    for path in files:
        with open(os.path.join(ROOT, path), encoding="utf-8") as f:
            text = f.read()
        for block in re.findall(r"^```(?:sh|bash|powershell)\n(.*?)^```", text, re.S | re.M):
            for line in block.replace("\\\n", " ").splitlines():
                found = re.match(r"\s*(?:python3? -m )?sparepool\s+(\S.*)$", line)
                if found:
                    try:
                        words = shlex.split(found.group(1), comments=True)
                    except ValueError:
                        continue                         # a quote that closes on another line
                    words = list(_before(words))
                    if words and not any(w in ("|", "...") for w in words):
                        yield "%s: sparepool %s" % (os.path.relpath(os.path.join(ROOT, path), ROOT), found.group(1)), words


def _before(words):
    for w in words:
        if w in ("&&", "||", ";", ">", ">>", "&"):
            return
        yield w


class Docs(unittest.TestCase):
    def test_every_command_in_the_docs_exists(self):
        seen = list(shown())
        self.assertGreater(len(seen), 25)
        for where, words in seen:
            said = io.StringIO()
            try:
                with contextlib.redirect_stderr(said), contextlib.redirect_stdout(said):
                    cli.parser().parse_args(words)
            except SystemExit as e:
                if e.code:
                    self.fail("%s\n%s" % (where, said.getvalue()))
