"""The commands.

    sparepool serve                  run the scheduler on this Mac
    sparepool agent                  lend this Mac's spare room to a scheduler
    sparepool submit --cmd "..."     give the pool a job (one --cmd per piece)
    sparepool status [JOB]           what the pool, or one job, is doing
    sparepool capacity               what this Mac could lend right now
    sparepool config [name=value]    show or change this Mac's rules
"""
import argparse
import json
import os
import secrets
import signal
import sys
import time
import urllib.error

from . import capacity, policy
from .agent import Agent
from .client import Client
from .scheduler import Store, make_server

HOME = os.path.expanduser(os.environ.get("SPAREPOOL_HOME", "~/.sparepool"))
URL = "http://127.0.0.1:7878"


def _token(create=False):
    """The pool's shared secret: whoever holds it can run commands on every Mac in the pool."""
    if os.environ.get("SPAREPOOL_TOKEN"):
        return os.environ["SPAREPOOL_TOKEN"]
    path = os.path.join(HOME, "token")
    if not os.path.exists(path):
        if not create:
            sys.exit("No token at %s. Start `sparepool serve` first, or copy the token file from the Mac that runs it." % path)
        os.makedirs(HOME, mode=0o700, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(32))
    return open(path).read().strip()


def serve(a):
    token = _token(create=True)
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    server = make_server(Store(os.path.join(HOME, "pool.db")), a.host, a.port, token)
    print("scheduler on http://%s:%d  (token in %s)" % (a.host, a.port, os.path.join(HOME, "token")), flush=True)
    if a.host not in ("127.0.0.1", "localhost"):
        print("open to other machines: only Macs you own should hold the token", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def agent(a):
    ag = Agent(Client(a.scheduler, _token()), name=a.name, max_pieces=a.max_pieces)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: ag.halt())
    ag.run()


def _print_job(job):
    print("job %s %s: %s" % (job["id"], job["name"], ", ".join("%d %s" % (n, s) for s, n in sorted(job["counts"].items()))))
    for p in job["pieces"]:
        extra = []
        if p["agent"]:
            extra.append("on " + p["agent"])
        if p["seconds"] is not None:
            extra.append("%.0f s" % p["seconds"])
        if p["cut_offs"]:
            extra.append("cut off %d times" % p["cut_offs"])
        if p["lost"]:
            extra.append("lost %d times" % p["lost"])
        if p["note"]:
            extra.append(p["note"])
        print("  %-12s %-8s %s   %s" % (p["id"], p["state"], p["cmd"][:50], "; ".join(extra)))


def submit(a):
    client = Client(a.scheduler, _token())
    if a.file:
        spec = json.load(open(a.file))
        name, pieces = spec.get("name", a.name), spec["pieces"]
    else:
        name = a.name
        pieces = [{"cmd": c, "cwd": a.cwd, "need_gb": a.need_gb, "need_cores": a.cores, "est_s": a.est_s} for c in a.cmd]
    if not pieces:
        sys.exit("Nothing to run: give --cmd once per piece, or a job file.")
    job = client.submit(name, pieces)
    print(job)
    if a.wait:
        while True:
            state = client.job(job)
            if state["done"]:
                _print_job(state)
                return 0 if state["counts"].get("failed", 0) == 0 else 1
            time.sleep(2)


def status(a):
    client = Client(a.scheduler, _token())
    if a.job:
        return _print_job(client.job(a.job))
    s = client.status()
    print("pieces: " + (", ".join("%d %s" % (n, st) for st, n in sorted(s["pieces"].items())) or "none"))
    for ag in s["agents"]:
        offer, m = ag["offer"] or {}, ag["machine"] or {}
        print("  %-20s %s, %s GB   offering %s GB, %s cores, owner %s   seen %d s ago" % (
            ag["name"], m.get("model", "?"), m.get("memory_gb", "?"), offer.get("gb"), offer.get("cores"),
            "away" if offer.get("away") else "working", s["now"] - ag["seen"]))
    for j in s["jobs"]:
        print("  job %s %s" % (j["id"], j["name"]))


def show_capacity(a):
    meter, machine = capacity.Meter(), capacity.machine()
    time.sleep(a.seconds)
    reading = meter.read()
    print(json.dumps({"machine": machine, "offer": policy.offer(reading, machine, []),
                      "headroom_gb": round(policy.headroom_gb(reading), 2), "reading": reading}, indent=2))


def config(a):
    path = os.path.join(HOME, "config.json")
    if a.reset:
        if os.path.exists(path):
            os.unlink(path)
    elif a.change:
        changes = {}
        for item in a.change:
            name, equals, value = item.partition("=")
            if not equals:
                sys.exit("Write a change as name=value, for example give_back=patient.")
            changes[name] = value
        os.makedirs(HOME, mode=0o700, exist_ok=True)
        try:
            policy.save(path, changes)
        except ValueError as e:
            sys.exit(str(e))
    policy.follow(path)
    print("settings for this Mac (%s):" % path)
    for name, default in policy.DEFAULTS.items():
        value = policy.settings[name]
        print("  %-15s %-10s %s" % (name, value, "" if value == default else "(default %s)" % default))
    print("give-back rules:")
    for name, rule in policy.GIVE_BACK.items():
        print("  %-15s %s" % (name, (rule.__doc__ or "").strip().splitlines()[0]))
    print("A running agent picks up a change within a few seconds.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sparepool", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the scheduler on this Mac")
    p.add_argument("--host", default="127.0.0.1", help="0.0.0.0 lets your other Macs reach it")
    p.add_argument("--port", type=int, default=7878)
    p.set_defaults(run=serve)

    p = sub.add_parser("agent", help="lend this Mac's spare room")
    p.add_argument("--scheduler", default=URL)
    p.add_argument("--name", help="what the pool calls this Mac (default: its host name)")
    p.add_argument("--max-pieces", type=int, default=4)
    p.set_defaults(run=agent)

    p = sub.add_parser("submit", help="give the pool a job")
    p.add_argument("file", nargs="?", help='a job file: {"name": ..., "pieces": [{"cmd": ...}, ...]}')
    p.add_argument("--scheduler", default=URL)
    p.add_argument("--name", default="job")
    p.add_argument("--cmd", action="append", default=[], help="one piece of work; repeat for more")
    p.add_argument("--cwd", help="folder to run in (must exist on the Mac that runs it)")
    p.add_argument("--need-gb", type=float, default=1.0)
    p.add_argument("--cores", type=int, default=1)
    p.add_argument("--est-s", type=float, default=60, help="roughly how long one piece takes")
    p.add_argument("--wait", action="store_true", help="wait for the job and print how it went")
    p.set_defaults(run=submit)

    p = sub.add_parser("status", help="what the pool, or one job, is doing")
    p.add_argument("job", nargs="?")
    p.add_argument("--scheduler", default=URL)
    p.set_defaults(run=status)

    p = sub.add_parser("capacity", help="what this Mac could lend right now")
    p.add_argument("--seconds", type=float, default=2.0, help="how long to watch the cores")
    p.set_defaults(run=show_capacity)

    p = sub.add_parser("config", help="show or change this Mac's rules")
    p.add_argument("change", nargs="*", help="name=value, for example give_back=patient")
    p.add_argument("--reset", action="store_true", help="back to the defaults")
    p.set_defaults(run=config)

    a = ap.parse_args(argv)
    problem = policy.follow(os.path.join(HOME, "config.json"))
    if problem.startswith("settings file"):
        print(problem, file=sys.stderr)
    try:
        return a.run(a) or 0
    except urllib.error.HTTPError as e:
        sys.exit("The scheduler at %s refused: %s" % (getattr(a, "scheduler", URL), e))
    except OSError as e:
        sys.exit("Cannot reach the scheduler at %s (%s). Is `sparepool serve` running?"
                 % (getattr(a, "scheduler", URL), getattr(e, "reason", e)))
