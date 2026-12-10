"""Cut a pytest suite into pieces: each piece runs one or more test files.

A test file is the smallest unit, so tests that share a file keep sharing a
process, as they do under `pytest-xdist --dist loadfile`.
"""
import glob
import json
import os
import shlex
import xml.etree.ElementTree as ET


def find_files(cwd, paths=("tests",)):
    """Test files under the given paths, relative to `cwd`."""
    out = []
    for p in paths:
        full = os.path.join(cwd, p)
        if os.path.isfile(full):
            out.append(p)
        else:
            found = glob.glob(os.path.join(full, "**", "test_*.py"), recursive=True)
            out += sorted(_posix(os.path.relpath(f, cwd)) for f in found)
    return out


def _posix(path):
    """A test file as every machine's pytest reads it: with / between folders, Windows included."""
    return path.replace(os.sep, "/")


def seconds_from_junit(path, cwd):
    """{test file: seconds} from the junit.xml of an earlier run."""
    totals, known = {}, {}
    for case in ET.parse(path).iter("testcase"):
        name = case.get("classname", "")
        if name not in known:
            # A classname is like tests.test_x.TestClass: the file is the longest prefix that exists.
            parts, known[name] = name.split("."), None
            for n in range(len(parts), 0, -1):
                candidate = "/".join(parts[:n]) + ".py"
                if os.path.exists(os.path.join(cwd, candidate)):
                    known[name] = candidate
                    break
        if known[name]:
            totals[known[name]] = totals.get(known[name], 0.0) + float(case.get("time") or 0)
    return totals


def pack(files, seconds, target_s):
    """Group test files into pieces. Returns a list of lists of files.

    `seconds[file]` is how long each file is expected to take. A piece that is
    cut off runs again from the start, so a long piece risks more lost work;
    but every piece pays to start Python and import the project again, so many
    tiny pieces waste processor time.

    Longest files first, each put in the first piece it still fits in. A file
    longer than the target is a piece by itself. A target of 0 means one file
    per piece.
    """
    if target_s <= 0:
        return [[f] for f in files]
    groups = []                                        # each: [seconds so far, files]
    for f in sorted(files, key=lambda f: -seconds[f]):
        for g in groups:
            if g[0] + seconds[f] <= target_s:
                g[0] += seconds[f]
                g[1].append(f)
                break
        else:
            groups.append([seconds[f], [f]])
    return [g[1] for g in groups]


def pieces(cwd, python, files, seconds=None, target_s=0, need_gb=1.0, need_cores=1, extra=(), limit_s=0,
           os_name=None, full_speed=False):
    """The job's pieces, ready to give to a scheduler.

    With no `limit_s`, a piece may run five times its expected length, and
    never less than ten minutes, before it is stopped as hung. A piece whose
    every file has a known time is marked "timed": the scheduler trusts its
    est_s when it looks for pieces running far too long (see Store._second_run).
    """
    seconds = seconds or {}
    known = sorted(seconds[f] for f in files if f in seconds)
    usual = known[len(known) // 2] if known else 10.0          # a file never timed gets the middle time
    estimate = {f: seconds.get(f, usual) for f in files}
    out = []
    for group in pack(files, estimate, target_s):
        cmd = [python, "-m", "pytest", "-q"] + list(extra) + group
        est = sum(estimate[f] for f in group)
        out.append({"cmd": " ".join(shlex.quote(x) for x in cmd), "cwd": cwd, "need_gb": need_gb,
                    "need_cores": need_cores, "est_s": round(est, 1), "limit_s": limit_s or max(600.0, 5 * est),
                    "os": os_name, "full_speed": full_speed, "timed": all(f in seconds for f in group)})
    return out


def files_of(piece):
    """The test files a piece runs, read back from its command."""
    return [a for a in shlex.split(piece["cmd"].rsplit("-m pytest", 1)[-1]) if a.endswith(".py")]


# --- remembering how long each file took --------------------------------

def _memory_path(home):
    return os.path.join(home, "pytest-seconds.json")


def recall(home, cwd):
    """{test file: seconds} from this project's earlier runs through the pool."""
    try:
        with open(_memory_path(home)) as f:
            return json.load(f).get(cwd, {})
    except (OSError, ValueError):
        return {}


def remember(home, cwd, job):
    """Keep how long each file took, from pieces that ran one file and passed or failed normally. A piece in
    a VM says nothing: most of its time went on getting the VM ready."""
    learned = {}
    for p in job["pieces"]:
        ran = files_of(p)
        if len(ran) == 1 and p["seconds"] is not None and not p["note"] and not p.get("vm"):
            learned[ran[0]] = p["seconds"]
    if not learned:
        return 0
    try:
        with open(_memory_path(home)) as f:
            everything = json.load(f)
    except (OSError, ValueError):
        everything = {}
    everything.setdefault(cwd, {}).update(learned)
    os.makedirs(home, mode=0o700, exist_ok=True)
    with open(_memory_path(home), "w") as f:
        json.dump(everything, f, indent=1, sort_keys=True)
    return len(learned)
