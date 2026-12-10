"""The tests a project can queue: what each proves, what it needs, where it runs and how.

A project lists its tests in a file called sparepool.tests.json. The pool can keep a copy (`sparepool tests
share`), so that any of its machines that may send work can queue them by name.

    {"project": "shop",
     "tests": {
       "unit": {
         "proves": "Prices and tax are added up right",       what is tested
         "run": "pytest -q",                                  how
         "setup": "python",                                   how it gets ready
         "in": "sandbox", "on": "linux"                       the environment
       },
       "checkout": {
         "proves": "A person can buy something in the Mac app",
         "run": "./checks/checkout.sh {package}",
         "asks": {"package": "the .pkg to test"},             what to give when queueing it
         "in": "folder", "machine": "studio", "folder": "~/work/shop",
         "needs": {"Python 3.12": "command -v python3.12"},   prerequisites, checked just before it runs
         "has": ["test-account"], "mac_vms": 2, "alone": "mac-vms", "hours": "22:00-07:00", "minutes": 90,
         "keep": ["reports"]
       }}}
"""
import json
import os
import re
import shlex
import subprocess

from . import policy, sandbox

FILE = "sparepool.tests.json"
NOT_READY = 78                   # how a test ends when one of its prerequisites is missing: it never ran
SAYS = "sparepool: not ready: "
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}"
PLACES = {"sandbox": "in a throwaway VM, with a copy of the project",
          "copy": "on the machine itself, in a copy of the project",
          "folder": "on the machine itself, in the project's own folder there"}
SYSTEMS = {"mac": "darwin", "linux": "linux", "windows": "win32", "any": None}
FIELDS = {"proves": str, "run": str, "setup": str, "on": str, "in": str, "machine": str, "folder": str,
          "needs": dict, "asks": dict, "has": list, "alone": str, "mac_vms": int, "hours": str, "kept": bool,
          "memory_gb": (int, float), "cores": int, "minutes": (int, float), "limit_minutes": (int, float),
          "retries": int, "keep": list}


class Wrong(ValueError):
    """Something in a tests file, or in what was asked of it, that its writer must put right."""


# --- reading a tests file -------------------------------------------------

def checked(spec, where=FILE):
    """The file's contents, or Wrong naming the test and what is wrong with it."""
    if not isinstance(spec, dict) or not isinstance(spec.get("tests"), dict) or not spec["tests"]:
        raise Wrong("%s must hold {\"project\": NAME, \"tests\": {NAME: {...}}}." % where)
    if not re.fullmatch(NAME, str(spec.get("project") or "")):
        raise Wrong("%s needs \"project\": a name of letters, digits, dots and dashes." % where)
    for name, test in spec["tests"].items():
        def wrong(what):
            raise Wrong("%s, test %s: %s" % (where, name, what))
        if not re.fullmatch(NAME, name):
            wrong("its name may hold letters, digits, dots and dashes.")
        if not isinstance(test, dict):
            wrong("it must be {...}.")
        for field, value in test.items():
            if field not in FIELDS:
                wrong("there is no field called %s. The fields are %s." % (field, ", ".join(sorted(FIELDS))))
            if not isinstance(value, FIELDS[field]) or isinstance(value, bool) != (FIELDS[field] is bool):
                wrong("%s cannot be %s." % (field, json.dumps(value)))
        for field in ("proves", "run"):
            if not test.get(field, "").strip():
                wrong("it needs \"%s\"." % field)
        place, on = test.get("in", "sandbox"), test.get("on", "linux" if "in" not in test else "any")
        if place not in PLACES:
            wrong("\"in\" is one of %s." % ", ".join(PLACES))
        if on not in SYSTEMS:
            wrong("\"on\" is one of %s." % ", ".join(SYSTEMS))
        if place == "sandbox" and on == "windows":
            wrong("a sandbox runs Linux or macOS, not Windows: say \"in\": \"copy\".")
        if place == "folder" and not (test.get("machine") and test.get("folder")):
            wrong("\"in\": \"folder\" needs \"machine\" and \"folder\": the folder is on that machine.")
        if on == "windows" and (test.get("needs") or test.get("keep")):
            wrong("\"needs\" and \"keep\" do not work on Windows yet.")
        if place == "sandbox" and (test.get("mac_vms") or test.get("kept")):
            wrong("\"mac_vms\" and \"kept\" are for tests that run on the machine itself.")
        for say, cmd in list(test.get("needs", {}).items()) + list(test.get("asks", {}).items()):
            if not isinstance(cmd, str) or "\n" in say:
                wrong("%r is not a line of text." % say)
        try:
            policy.want_text(_wants(test))
        except ValueError as e:
            wrong(str(e))
    return spec


def read(folder):
    """The tests of the project this folder is in: (its tests file's contents, the file's folder), or (None, None)."""
    here = os.path.abspath(folder)
    while True:
        path = os.path.join(here, FILE)
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return checked(json.load(f), path), here
            except (OSError, ValueError) as e:
                raise e if isinstance(e, Wrong) else Wrong("%s cannot be read: %s" % (path, e))
        up = os.path.dirname(here)
        if up == here or os.path.isdir(os.path.join(here, ".git")):
            return None, None
        here = up


# --- from a test to a piece of work -------------------------------------------

def _wants(test):
    return {k: test[k] for k in policy.WANTS if k in test}


def fill(test, given):
    """The test's command with {name} replaced by what was given for each thing it asks."""
    asks = test.get("asks") or {}
    missing = [n for n in asks if n not in given]
    if missing:
        raise Wrong("It also needs %s." % ", ".join("%s=... (%s)" % (n, asks[n]) for n in missing))
    extra = [n for n in given if n not in asks]
    if extra:
        raise Wrong("It does not ask for %s." % ", ".join(extra))
    return re.sub(r"\{(%s)\}" % "|".join(map(re.escape, asks)) if asks else r"(?!)",
                  lambda m: shlex.quote(given[m.group(1)]), test["run"])


def _home(path):
    """A folder for the shell of the machine it is on: ~ is that machine's, whoever sends this."""
    return '"$HOME"/' + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)


def command(test, given=None, version=None):
    """The shell command a machine runs: its prerequisites, its setup, the test, then what to keep of it.

    A missing prerequisite ends it as NOT_READY before anything of the test runs. `version`: the commit the
    folder was at when the test was queued; a folder that has moved on is a missing prerequisite too.
    """
    run = fill(test, given or {})
    if test.get("on") == "windows":
        return "(%s) && (%s)" % (test["setup"], run) if test.get("setup") else run
    lines = []
    place = test.get("in", "sandbox")
    if place != "sandbox":                                  # started at login, a Mac finds only its own commands
        lines.append('PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.cargo/bin"; export PATH')

    def need(say, cmd):
        lines.append("( %s\n) >/dev/null 2>&1 || { echo %s; exit %d; }" % (cmd, shlex.quote(SAYS + say), NOT_READY))
    if place == "folder":
        need("there is no folder %s here" % test["folder"], "cd " + _home(test["folder"]))
        lines.append("cd " + _home(test["folder"]))
        if version:
            need("%s is no longer at %s, the version this was queued for" % (test["folder"], version[:8]),
                 '[ "$(git rev-parse HEAD)" = %s ]' % shlex.quote(version))
    for say, cmd in test.get("needs", {}).items():
        need("it needs " + say, cmd)
    setup = sandbox.PYTEST if test.get("setup") == "python" else test.get("setup")
    lines.append("%s( %s\n)" % ((setup or "true") + sandbox.READY, run))     # ( ): its `exit` ends only itself
    if test.get("keep"):
        lines.append("code=$?")
        for path in test["keep"]:
            lines.append('[ ! -e {0} ] || cp -R {0} "$SPAREPOOL_OUT"/'.format(shlex.quote(str(path))))
        lines.append("exit $code")
    return "\n".join(lines)


def piece(test, given=None, version=None):
    """The test as the scheduler reads pieces (Store.add_job)."""
    place = test.get("in", "sandbox")
    os_need = SYSTEMS[test.get("on", "linux" if place == "sandbox" else "any")]
    minutes = float(test.get("minutes", 5))
    out = {"cmd": command(test, given, version), "est_s": minutes * 60,
           "limit_s": 60 * float(test.get("limit_minutes", max(30.0, 3 * minutes))), "want": _wants(test)}
    if place == "sandbox":
        box = sandbox.vm_for(os_need)
        gb, cores = sandbox.size(box, test.get("memory_gb"), test.get("cores"))
        out.update(vm=box, os=sandbox.host_of(box))
    else:
        gb, cores = test.get("memory_gb", 1), test.get("cores", 1)
        out.update(direct=True, os=os_need)
    out.update(need_gb=float(gb), need_cores=int(cores))
    return out


def checkout_like(folder, here):
    """The top of the checkout `here` is in, if it is another checkout of the same git repository as `folder`; else
    None. So a test queued from a branch's own worktree tests that branch."""
    def ask(at, *words):
        try:
            done = subprocess.run(("git", "-C", at, "rev-parse") + words, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None
    common = "--path-format=absolute", "--git-common-dir"
    theirs = ask(folder, *common)
    return ask(here, "--show-toplevel") if theirs and theirs == ask(here, *common) else None


def version(folder):
    """(the commit a folder is at, whether it holds changes not in that commit); (None, False): not git's."""
    def git(*words):
        try:
            done = subprocess.run(("git", "-C", folder) + words, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None
    commit = git("rev-parse", "HEAD")
    return commit, bool(commit and git("status", "--porcelain", "--untracked-files=no"))


def new_files(folder):
    """How many files there git neither tracks nor ignores: a copy of the project is sent without them."""
    try:
        done = subprocess.run(("git", "-C", folder, "ls-files", "--others", "--exclude-standard"), capture_output=True,
                              text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return 0
    return len(done.stdout.splitlines()) if done.returncode == 0 else 0


# --- in words ------------------------------------------------------------------

def where(test):
    """Where a test runs and what it needs, in a few words."""
    place, on = test.get("in", "sandbox"), test.get("on", "linux" if "in" not in test else "any")
    name = {"mac": "macOS", "linux": "Linux", "windows": "Windows", "any": ""}[on]
    said = [{"sandbox": "%s sandbox" % (name or "Linux"), "copy": "%s, in a copy" % (name or "any machine"),
             "folder": "on " + test.get("machine", "")}[place]]
    if place != "folder" and test.get("machine"):
        said.append("on " + test["machine"])
    if test.get("mac_vms"):
        said.append("%d macOS VMs" % test["mac_vms"])
    if test.get("has"):
        said.append("with " + ", ".join(test["has"]))
    if test.get("hours"):
        said.append("%s to %s" % tuple(policy.say_clock(t) for t in policy._hours(policy.read_when(test["hours"]))))
    return ", ".join(said)


def not_ready(one):
    """The prerequisite a run found missing, or ""."""
    if one.get("exit_code") != NOT_READY:
        return ""
    found = [line for line in (one.get("output") or "").splitlines() if line.startswith(SAYS)]
    return found[-1][len(SAYS):] if found else ""
