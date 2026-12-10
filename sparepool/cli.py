"""The everyday commands:

    sparepool                        how this machine stands, and what to do next
    sparepool start                  your own pool, kept on this Mac; or join one with a code
    sparepool invite NAME            on that Mac: a join code for another machine
    sparepool test                   run this project's tests (pytest) on your machines
    sparepool run "COMMAND"          run any command on your machines, with this folder
    sparepool schedule               when this machine lends: any time, away, or 10pm-7am
    sparepool pause | lend           stop lending, or start again
    sparepool ui                     all of it on a page in your browser

One queue for all your tests:
    sparepool tests                  this project's tests, and which machine can run each
    sparepool tests share            let your other machines queue them by name too
    sparepool queue                  what is running, what waits and why, what ended today
    sparepool queue add NAME...      put tests in the queue (--all for every one; what=value if it asks)
    sparepool queue first JOB        move one to the front
    sparepool queue remove JOB       take one out, or stop it

Everything else.

With an account on sparepool.dev (no new ones for now):
    sparepool login                  sign in in the browser; this machine joins your group and lends

A group on a coordinator someone hosts for many:
    sparepool create NAME --at URL   make a group; this machine joins it
    sparepool invite NAME [--send]   a join code for another machine of yours
    sparepool forget NAME            take a machine out of the group

On the machine that runs the scheduler:
    sparepool serve                  run the scheduler (an encrypted door)
    sparepool serve --hosted --plain a coordinator behind a proxy, open to new groups
    sparepool key add NAME           a key and join code for one machine
    sparepool key list | remove NAME the keys, and taking one away
    sparepool submit --cmd "..."     give the pool a job (one --cmd per piece)
    sparepool pytest --cwd DIR       give the pool a test suite, cut into pieces
    sparepool submit --vm IMAGE ...  each piece in a sandbox of your choice (default: a throwaway Linux VM)
    sparepool submit --direct ...    outside a sandbox, on machines whose owner allows that
    sparepool results JOB            download what the pieces wrote to $SPAREPOOL_OUT
    sparepool status [JOB]           what the pool, or one job, is doing

On a machine that lends (its owner's commands):
    sparepool selftest               prove this machine's layer works
    sparepool join CODE              join the pool; starts at login, watching only
    sparepool join CODE --lend       join and lend at once
    sparepool sandbox                get this machine ready to run work in a sandbox
    sparepool lend | watch | pause   lend, only report, or hand everything back
    sparepool leave                  stop, and no longer start at login
    sparepool capacity               what this machine could lend right now
    sparepool config [name=value]    show or change this machine's rules
    sparepool agent                  run the agent in this window instead

On any machine:
    sparepool ui                     a page in your browser: this machine, its pool, the jobs
"""
import argparse
import getpass
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import webbrowser

from . import __version__, capacity, catalog, door, login, policy, readings, sandbox, selftest, ship, signin, vm
from .adapters import pytest as pytest_adapter
from .agent import Agent
from .client import Client
from .scheduler import NAME, Hosted, Store, make_server
from .workspace import Workspaces

HOME = os.path.expanduser(os.environ.get("SPAREPOOL_HOME", "~/.sparepool"))
COORDINATOR = "https://pool.sparepool.dev"           # the coordinator OptiFlume runs; --at names another
LOCAL = "https://127.0.0.1:7878"


def _path(name):
    return os.path.join(HOME, name)


def _write_secret(path, text):
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    os.chmod(HOME, 0o700)                                   # the folder holding a key is the owner's alone
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)


def _token(create=False):
    """The owner's own key, on the machine that runs the scheduler: it may do everything."""
    path = _path("token")
    if not os.path.exists(path):
        if not create:
            sys.exit("No owner's key at %s: run `sparepool serve` first on the machine that holds the pool." % path)
        _write_secret(path, secrets.token_urlsafe(32))
    return open(path).read().strip()


def _joined():
    """What `sparepool join` wrote down: {"scheduler", "name"}, or {} on the scheduler's own machine."""
    try:
        with open(_path("join.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _client(url=None):
    """A client for the scheduler, with this machine's key and the one certificate it trusts."""
    joined = _joined()
    url = url or joined.get("scheduler") or LOCAL
    if os.environ.get("SPAREPOOL_TOKEN"):
        key = os.environ["SPAREPOOL_TOKEN"]
    elif os.path.exists(_path("key")):
        key = open(_path("key")).read().strip()            # a joined machine's own key
    elif not joined and not os.path.exists(_path("token")):
        sys.exit("This machine is not connected yet. Run `sparepool start` to keep a pool of your own on this Mac, "
                 "or `sparepool join CODE` with a join code.")
    else:
        key = _token()                                    # the scheduler's machine: the owner's key
    if joined.get("verify") == "ca" and url == joined.get("scheduler"):
        return Client(url, key)                           # a hosted coordinator: a public certificate
    pinned = _path("scheduler.pem")
    cafile = pinned if os.path.exists(pinned) else door.cert_paths(HOME)[0]
    return Client(url, key, cafile if os.path.exists(cafile) else None)


def serve(a):
    if a.plain and a.host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("--plain sends keys unencrypted: only on 127.0.0.1, behind a proxy that holds the certificate.")
    if a.at_login or a.not_at_login:
        os.makedirs(HOME, mode=0o700, exist_ok=True)
        if a.not_at_login:
            gone = login.remove_scheduler(HOME)
            print("The scheduler no longer starts at login%s." % (" (%s removed)" % gone if gone else ""))
            return
        _token(create=True)
        door.ensure_cert(HOME)
        args = ["--host", a.host, "--port", str(a.port), "--pack-mb", str(a.pack_mb)] + (
            ["--hosted"] if a.hosted else []) + (["--closed"] if a.closed else []) + (["--plain"] if a.plain else [])
        path = login.install_scheduler(HOME, args)
        print("The scheduler runs now and from every login on (%s); its log is %s." % (path, _path("scheduler.log")))
        if a.host not in ("127.0.0.1", "localhost", "::1"):
            print("Bring in a Mac: sparepool key add NAME  (then on that Mac: sparepool join CODE --lend)")
        return
    token = _token(create=True)
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    if a.plain and a.host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("--plain sends keys unencrypted: only on 127.0.0.1, behind a proxy that holds the certificate.")
    store = Store(_path("pool.db"), bundles=_path("bundles"))
    site_token = None
    if os.path.exists(_path("site-token")):
        with open(_path("site-token")) as f:
            site_token = f.read().strip() or None
    hosted = Hosted(behind_proxy=a.plain, pack_mb=a.pack_mb, site_token=site_token, closed=a.closed,
                    connect_url=os.environ.get("SPAREPOOL_CONNECT_URL", "https://sparepool.dev/connect")) \
        if a.hosted else None
    server = make_server(store, a.host, a.port, token, ssl_context=None if a.plain else door.server_context(HOME),
                         hosted=hosted)
    print("scheduler on %s://%s:%d  (owner's key in %s)" % ("http" if a.plain else "https", a.host, a.port,
                                                           _path("token")), flush=True)
    if hosted:
        print("hosting groups: %s" % ("no new ones" if a.closed else
                                      "anyone may start one (`sparepool create NAME --at URL`), within its limits"),
              flush=True)
    elif a.host not in ("127.0.0.1", "localhost"):
        print("open to other machines: each needs its own key (`sparepool key add NAME`)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def agent(a):
    if a.log:
        sys.stderr = open(a.log, "a", buffering=1)          # started at login: no window to print to
    client = _client(a.scheduler)
    ag = Agent(client, name=a.name or _joined().get("name"), max_pieces=a.max_pieces,
               workspaces=Workspaces(HOME, client), watch=a.watch, mode_file=_path("mode"),
               watch_log=_path("watch.jsonl"))
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: ag.halt())
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    with open(_path("agent.pid"), "w") as f:
        f.write(str(os.getpid()))
    try:
        ag.run()
    finally:
        try:
            os.unlink(_path("agent.pid"))
        except OSError:
            pass


# --- keys and joining ------------------------------------------------------

def _default_url(port=7878):
    """This machine's address on the home network, as other machines will see it."""
    name = socket.gethostname().split(".")[0]
    if sys.platform == "darwin":                          # its name on the network, which its host name need not be
        try:
            said = subprocess.run(["/usr/sbin/scutil", "--get", "LocalHostName"], capture_output=True, text=True,
                                  timeout=10)
            name = said.stdout.strip() if said.returncode == 0 and said.stdout.strip() else name
        except (OSError, subprocess.SubprocessError):
            pass
    return "https://%s.local:%d" % (name, port)


def key(a):
    store = Store(_path("pool.db"), bundles=_path("bundles"))
    if a.action == "add":
        if not a.name:
            sys.exit("Name the machine: sparepool key add NAME")
        cert, _ = door.ensure_cert(HOME)
        try:
            secret = store.add_key(a.name, a.kind)
        except ValueError as e:
            sys.exit(str(e))
        _hand_over(a.name, a.kind, door.make_code(a.url or _default_url(), a.name, secret,
                                                  door.fingerprint(open(cert).read())), a.no_clipboard)
        print("`sparepool key remove %s` takes it away." % a.name)
    elif a.action == "list":
        for k in store.keys():
            seen = "last seen %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(k["seen"])) if k["seen"] else "never seen"
            print("  %-20s %-5s made %s, %s" % (k["name"], k["kind"],
                                             time.strftime("%Y-%m-%d", time.localtime(k["created"])), seen))
    else:
        if not a.name:
            sys.exit("Name the machine: sparepool key remove NAME")
        print("removed" if store.remove_key(a.name) else "no key named %r" % a.name)


def limits(a):
    """On a coordinator's own machine: show or change one group's limits."""
    store = Store(_path("pool.db"), bundles=_path("bundles"))
    if a.change:
        changes = {}
        for item in a.change:
            name, equals, value = item.partition("=")
            if not equals or not value.isdigit():
                sys.exit("Write a change as name=number, for example machines=50.")
            changes[name] = int(value)
        try:
            store.set_limits(a.group, **dict({k: v for k, v in (store.group(a.group) or {}).get("limits", {}).items()
                                              if k not in changes}, **changes))
        except ValueError as e:
            sys.exit(str(e))
    found = store.group(a.group)
    if not found:
        sys.exit("No group %r on this coordinator." % a.group)
    print("group %s (%s), made %s" % (found["name"], a.group, time.strftime("%Y-%m-%d", time.localtime(found["created"]))))
    for name, value in sorted(found["limits"].items()):
        print("  %-15s %d" % (name, value))


def _this_machine():
    """This machine's name in a pool: its host name, in the letters a name may have."""
    name = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname().split(".")[0]).strip("-._") or "this-machine"
    return name[:63]


def _start(url, name, key, verify, no_login, group=None, lending=False, mine=False, own=False):
    """Write down the pool this machine is in, say hello, and start the agent at login, watching only
    (with lending, _join_extras then says it lends, so nothing here says it takes no work)."""
    _write_secret(_path("key"), key)
    joined = {"scheduler": url, "name": name, "verify": verify}
    if group:
        joined["group"] = group
    if own:
        joined["own"] = True                              # the pool's scheduler is on this machine
    with open(_path("join.json"), "w") as f:
        json.dump(joined, f, indent=2)
    with open(_path("mode"), "w") as f:
        f.write("watch\n")                               # a new machine only reports until its owner says lend
    _client().pull(name, {"gb": 0, "cores": 0, "away": False, "held": "watching"}, capacity.machine(), take=False)
    if not own:
        print("Once a minute it tells %s what it could lend, whether someone is using it, and whether it is on "
              "battery; %d days of that are kept." % ("your account" if mine else "the pool's owner",
                                                     readings.KEEP_S // 86400))
    if no_login:
        print("Start it with: sparepool agent")
    else:
        print("Starts at login%s: %s" % ("" if lending else ", watching only", login.install(HOME)))
    if not lending:
        print("It takes no work yet. `sparepool lend` lets it; `sparepool pause` stops it; `sparepool leave` removes it.")


def _already_in_a_pool(replace, instead=None):
    joined = _joined()
    if joined and not replace:
        sys.exit("This machine is already in the pool at %s. %s"
                 % (joined.get("scheduler"), instead or "Add --replace to leave it for this one."))


def _answers(port):
    """Whether anything on this machine listens on this port."""
    with socket.socket() as s:
        s.settimeout(2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _ask_for_code():
    """The join code someone pastes (it is not shown), or "" for a pool of their own."""
    if not sys.stdout.isatty() or not (sys.platform == "win32" or sys.stdin.isatty()):
        return ""                                         # nobody to ask (Windows asks its window, not the pipe)
    print("Is another machine of yours in a pool already? Then make a join code there (sparepool invite NAME),\n"
          "and paste it here. What you paste is not shown.")
    try:
        return getpass.getpass("Join code, or Return to keep a pool of your own on this Mac: "
                               if sys.platform == "darwin" else "Join code: ").strip()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nStopped; nothing was changed on this machine.")


def start(a):
    """`sparepool start`: one machine keeps the pool (its scheduler), every other joins it with a code."""
    own = bool(_joined().get("own")) and not a.replace     # it keeps one already: start what was stopped
    if not own:
        _already_in_a_pool(a.replace)
    port = a.port or (urllib.parse.urlsplit(_joined()["scheduler"]).port if own else 7878)
    code = "" if own else _ask_for_code()
    a.lend = not a.watch
    if code:
        a.code, a.no_login = code, False
        return join(a)
    if sys.platform != "darwin":
        sys.exit("A pool is kept on a Mac, for now. Run `sparepool start` on one, make a code there with "
                 "`sparepool invite NAME`, then run `sparepool join CODE` here.")
    url = "https://127.0.0.1:%d" % port
    kept = os.path.exists(login.scheduler_plan(HOME, [])[0])
    if not kept and _answers(port):
        sys.exit("Something else on this Mac already uses port %d. Choose another: sparepool start --port %d"
                 % (port, port + 10))
    token = _token(create=True)
    cert, _ = door.ensure_cert(HOME)
    login.install_scheduler(HOME, ["--host", "0.0.0.0", "--port", str(port)])
    for left in range(60, -1, -1):                        # it is starting
        try:
            Client(url, token, cert).status()
            break
        except OSError:
            if not left:
                sys.exit("The scheduler did not start. Its log says why: %s" % _path("scheduler.log"))
            time.sleep(0.5)
    if os.path.exists(_path("scheduler.pem")):
        os.unlink(_path("scheduler.pem"))                 # from a pool it was in before: this one is its own
    _start(url, a.name_here or (_joined().get("name") if own else None) or _this_machine(), token, "pin", False, lending=a.lend, own=True)
    print("Your pool is kept on this Mac, now and from every login on. Its queue and files stay on your machines.")
    _join_extras(a)
    print("\nBring in another machine: sparepool invite NAME\n"
          "If macOS asks whether Python may accept connections, press Allow: your other machines need it.")


def create(a):
    url = (a.at or os.environ.get("SPAREPOOL_COORDINATOR") or COORDINATOR).rstrip("/")
    _already_in_a_pool(a.replace)
    made = Client(url, "").create_group(a.name)
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    if os.path.exists(_path("scheduler.pem")):
        os.unlink(_path("scheduler.pem"))                 # a hosted coordinator has a public certificate
    print("Made the group %s at %s. Its owner's key is in %s: whoever holds it owns the group."
          % (a.name, url, _path("key")))
    _start(url, a.name_here or _this_machine(), made["key"], "ca", a.no_login, made["group"], getattr(a, "lend", False))
    _join_extras(a)
    print("Bring in another machine: sparepool invite NAME")


def _ask_to_connect(client, url, a, port=None):
    """Start a wait for this machine; with `port`, one that the browser's Allow returns to."""
    ask = {"machine": a.name_here or _this_machine(), "os": sys.platform}
    if port:
        ask["port"] = port
    try:
        wait = client.call("/connect", ask)
    except urllib.error.HTTPError as e:
        sys.exit("Cannot connect: the coordinator refused (%s)." % _why(e))
    except OSError as e:
        sys.exit("Cannot reach %s (%s). Is this machine online?" % (url, e))
    if not signin.is_web_page(wait.get("url")):
        sys.exit("Cannot connect: %s sent something other than a secure web page to sign in on. Nothing was opened."
                 % url)
    return wait


def _poll_connect(client, wait, proof=None):
    """One look at a wait: this machine's name and key, or {"waiting": True}."""
    ask = {"secret": wait["secret"]}
    if proof:
        ask["proof"] = proof
    try:
        return client.call("/connect/poll", ask)
    except urllib.error.HTTPError as e:
        if e.code == 410:
            sys.exit("The sign-in ran out before this machine was allowed. Run `sparepool login` again.")
        if e.code != 429 and e.code < 500:            # 5xx: the coordinator is restarting; keep waiting
            sys.exit("Cannot connect: %s" % _why(e))
    except OSError:
        pass                                          # a moment offline: keep waiting
    return {"waiting": True}


def _through_browser(client, url, a):
    """Sign in with nothing to type: Allow in this machine's browser. None where that cannot be done."""
    with signin.Listener() as listener:
        wait = _ask_to_connect(client, url, a, listener.port)
        if not wait.get("browser"):
            return None                               # a coordinator from before browser sign-in
        print("Opening your browser. Sign in there and press Allow.\n\nIf it did not open, go to this address "
              "on this computer:\n\n    %s\n\n(Signing in from another device? Press Ctrl-C and run "
              "`sparepool login --no-browser`.)" % wait["url"], flush=True)
        try:
            opened = webbrowser.open(wait["url"])
        except Exception:
            opened = False
        if not opened:
            print("\nNo browser could be opened here.", flush=True)
            return None
        deadline, proof = time.time() + wait.get("expires_in", 600), None
        while time.time() < deadline:
            proof = listener.proof(max(1, wait.get("interval", 3))) or proof
            if proof:
                answer = _poll_connect(client, wait, proof)
                if not answer.get("waiting"):
                    return answer
    sys.exit("The sign-in ran out before this machine was allowed. Run `sparepool login` again.")


def _by_typed_code(client, url, a):
    """For a machine with no browser to hand: its owner types a short code on another device."""
    wait = _ask_to_connect(client, url, a)
    print("To connect this machine, open\n\n    %s\n\nsign in, and enter this code:\n\n    %s\n\n"
          "Only enter a code this machine shows you: never one someone sent you." % (wait["url"], wait["code"]),
          flush=True)
    deadline = time.time() + wait.get("expires_in", 600)
    while time.time() <= deadline:
        time.sleep(max(1, wait.get("interval", 3)))
        answer = _poll_connect(client, wait)
        if not answer.get("waiting"):
            return answer
    sys.exit("The code ran out before this machine was allowed. Run `sparepool login` again.")


def sign_in(a):
    """`sparepool login`: connect this machine to your account in the browser."""
    url = (a.at or os.environ.get("SPAREPOOL_COORDINATOR") or COORDINATOR).rstrip("/")
    _already_in_a_pool(a.replace, "To connect it to your account instead, or to another one, run the same "
                                  "command with --replace.")
    client = Client(url, "")
    try:
        answer = None
        if not a.no_browser and signin.browser_here():
            answer = _through_browser(client, url, a)
        answer = answer or _by_typed_code(client, url, a)
    except KeyboardInterrupt:
        sys.exit("\nStopped waiting; nothing was changed on this machine.")
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    if os.path.exists(_path("scheduler.pem")):
        os.unlink(_path("scheduler.pem"))                   # a hosted coordinator has a public certificate
    print("Connected: %s is now one of your machines (signed in as %s)."
          % (answer["name"], answer.get("account") or "your account"))
    if answer.get("send") is True:
        print("It runs your work, and it can send work too.")
    elif answer.get("send") is False:                       # an older coordinator does not say
        print("It runs your work. To send work from this machine too, switch that on at %s."
              % answer.get("machines_url", "https://sparepool.dev/machines"))
    a.lend = not a.watch
    _start(url, answer["name"], answer["key"], "ca", a.no_login, answer["group"], a.lend, mine=True)
    _join_extras(a)


def new_invite(name, send=False, url=None):
    """A key for another machine of this pool, as a join code. Raises HTTPError if the scheduler refuses."""
    joined = _joined()
    secret = _client().invite(name, "send" if send else "lend")
    if joined.get("own"):                                  # it knows itself as 127.0.0.1, which is no use to another
        url = url or _default_url(urllib.parse.urlsplit(joined["scheduler"]).port)
        pin = door.fingerprint(open(door.ensure_cert(HOME)[0]).read())
    elif joined.get("verify") == "ca":
        url, pin = joined["scheduler"], ""                 # they check its public certificate, as this one does
    elif joined:
        url, pin = joined["scheduler"], door.fingerprint(open(_path("scheduler.pem")).read())
    else:
        url, pin = url or _default_url(), door.fingerprint(open(door.ensure_cert(HOME)[0]).read())
    return door.make_code(url, name, secret, pin)


def invite(a):
    try:
        code = new_invite(a.name, a.send, a.url)
    except urllib.error.HTTPError as e:
        sys.exit("Cannot invite %s: %s" % (a.name, _why(e)))
    _hand_over(a.name, "send" if a.send else "lend", code, a.no_clipboard)
    print("`sparepool forget %s` takes it away." % a.name)


def save_invite(name, code, no_clipboard=False):
    """Put a join code in a file only this user can read, and on the clipboard. Returns (path, copied)."""
    if not re.fullmatch(NAME, name):
        raise ValueError("not a machine's name: %r" % name)
    os.makedirs(_path("invites"), mode=0o700, exist_ok=True)
    folder = os.path.realpath(_path("invites"))
    path = os.path.realpath(os.path.join(folder, name + ".txt"))
    if not path.startswith(folder + os.sep):              # the name stays a file in the folder, whatever it holds
        raise ValueError("not a machine's name: %r" % name)
    _write_secret(path, code + "\n")
    return path, bool(not no_clipboard and _to_clipboard(code))


def _hand_over(name, kind, code, no_clipboard=False):
    """Give the owner a join code without putting it on the screen, where scrollback and screen shares keep it.

    It goes in a file only this user can read, and on the clipboard (macOS and Windows).
    """
    path, copied = save_invite(name, code, no_clipboard)
    print("A %s key for %s. Its join code is %sin %s (only you can read it)."
          % (kind, name, "on your clipboard and " if copied else "", path))
    print("On that machine, install sparepool (the line is at https://sparepool.dev) and paste the code when it asks.\n"
          "If it has sparepool already, run:  sparepool join <the code>")
    print("The code holds the key: send it like a password, only to that machine, then delete the file.")


def _to_clipboard(text):
    tool = {"darwin": ["pbcopy"], "win32": ["clip"]}.get(sys.platform)
    if not tool:
        return False
    try:
        return subprocess.run(tool, input=text.encode(), capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _why(e):
    try:
        return json.loads(e.read())["error"]
    except (ValueError, KeyError, OSError):
        return str(e)


def forget_machine(name):
    """Take a machine out of the pool. Raises HTTPError if a coordinator refuses."""
    if _joined():
        return _client().forget(name)                      # a machine of a group: ask the coordinator
    return Store(_path("pool.db"), bundles=_path("bundles")).forget(name)


def forget(a):
    try:
        gone = forget_machine(a.name)
    except urllib.error.HTTPError as e:
        sys.exit("Cannot forget %s: %s" % (a.name, _why(e)))
    if not (gone["key"] or gone["machine"]):
        sys.exit("No machine named %r in this pool." % a.name)
    what = [w for w, done in (("its key", gone["key"]), ("its place in the list", gone["machine"])) if done]
    print("Forgot %s: %s." % (a.name, " and ".join(what)))
    if gone["holding"]:
        print("It was running %d piece(s); they go back to waiting when their leases run out." % gone["holding"])
    if not gone["key"]:
        print("It had no key of its own, so it appears again if its agent runs with the owner's key.")


def join(a):
    try:
        code = door.read_code(a.code)
    except ValueError as e:
        sys.exit("Cannot join: %s" % e)
    _already_in_a_pool(a.replace)
    os.makedirs(HOME, mode=0o700, exist_ok=True)          # a machine joining for the first time has no folder yet
    if code["f"]:                                         # a scheduler with its own certificate: pin it
        try:
            door.fetch_and_pin(code["u"], code["f"], _path("scheduler.pem") + ".new")
        except ValueError as e:
            sys.exit("Cannot join: %s" % e)
        except OSError as e:
            sys.exit("Cannot reach the scheduler at %s (%s). Is it running, and on this network?" % (code["u"], e))
        os.replace(_path("scheduler.pem") + ".new", _path("scheduler.pem"))
    elif os.path.exists(_path("scheduler.pem")):
        os.unlink(_path("scheduler.pem"))                 # a hosted coordinator: its public certificate is checked
    try:
        _start(code["u"], code["n"], code["k"], "pin" if code["f"] else "ca", a.no_login, lending=getattr(a, "lend", False))
    except urllib.error.HTTPError as e:
        sys.exit("Cannot join: the coordinator refused (%s)." % _why(e))
    joined = _joined()                                    # not the code, which holds the key
    print("Joined %s as %s: the door and the key work." % (joined["scheduler"], joined["name"]))
    _join_extras(a)


def _join_extras(a):
    """join and create: --vm-slots, --strangers and --lend, so a Mac is ready in one command."""
    if getattr(a, "strangers", False):
        policy.save(_path("config.json"), {"only_vm": 1, "vm_macos": 0,
                                           "vm_slots": a.vm_slots if a.vm_slots is not None else 1})
        print("Strangers: their work runs here only inside a throwaway Linux VM (images from %s), cut off from "
              "this home's network; nothing reaches this Mac's files." % policy.settings["vm_registries"])
        if sys.platform == "win32":
            print("  A Windows PC's sandbox cannot be cut off from your network yet, so this one takes no work in this "
                  "pool.")
        elif not vm.tart() or not vm.softnet():
            print("  Not ready yet: this needs Tart and Softnet (see \"Lending to strangers\" in the README). "
                  "Until then this Mac takes no work in this pool.")
    elif getattr(a, "vm_slots", None) is not None:
        policy.save(_path("config.json"), {"vm_slots": a.vm_slots})
        print("VMs: up to %d at once here (`sparepool config vm_slots=N` changes it)." % a.vm_slots)
    if getattr(a, "lend", False):
        write_mode("lend")
        print("Lending now: work runs when this machine has room. `sparepool pause` stops it.")
        _offer_sandbox() or _say_sandbox()


def _offer_sandbox(ask=input):
    """A machine that starts lending, can have a sandbox and has none ready: offer to set it up now.
    Returns whether it asked."""
    if not _can_have_sandbox() or vm.here().ready():
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    print("\nWork runs in a sandbox, a throwaway Linux VM. This %s needs one first: about %s to download, once."
          % (("PC", "800 MB") if sys.platform == "win32" else ("Mac", "5 GB")))
    try:
        answer = ask("Set it up now? [Y/n] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = "n"
    if answer in ("", "y", "yes"):
        try:
            set_up_sandbox(argparse.Namespace(yes=False))     # it asks again before installing Tart or QEMU
        except (SystemExit, KeyboardInterrupt) as e:          # this machine is connected whatever came of it
            print("%s\nTo try again: sparepool sandbox" % (e if isinstance(e, SystemExit) else ""))
    else:
        print("Run `sparepool sandbox` when you want it.")
    return True


def here(a):
    """`sparepool` on its own: how this machine stands, and what to do next."""
    joined = _joined()
    if not joined and not os.path.exists(_path("token")):
        print("This machine is not connected yet.\n\n"
              "    sparepool start       your own pool, kept on this Mac; or join one with a code\n\n"
              "It then lends the room you are not using to your other machines, and you can run work on them.")
        return
    mode = read_mode()
    name = joined.get("name") or _this_machine()
    print("%s %s" % (name, {"lend": "lends %s. %s" % (policy.say_when(policy.settings["lend_when"]),
                                                      policy.say_now(mode, policy.settings["lend_when"])),
                            "watch": "is connected and takes no work yet. `sparepool lend` starts it.",
                            "pause": "is paused. `sparepool lend` starts it again."}[mode]))
    if mode == "lend":
        _say_sandbox()
    try:
        s = _client().status()
        others = [m for m in s["agents"] if m["name"] != name and s["now"] - m["seen"] < sandbox.HERE_S]
        print("%d other machine%s of yours %s here. Running now: %d." % (
            len(others), "" if len(others) == 1 else "s", "is" if len(others) == 1 else "are",
            s["pieces"].get("running", 0)))
        print("\nIn a project folder:\n"
              "    sparepool test              run its tests\n"
              "    sparepool run \"COMMAND\"     run any command")
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
        print("It runs your work. To send work from it too, switch that on at https://sparepool.dev/machines."
              if joined.get("verify") == "ca" else "It runs work. Ask the pool's owner for a key that also sends.")
    except (OSError, SystemExit):
        print("The pool cannot be reached right now; this machine keeps trying.")
    print("\n    sparepool schedule          change when it lends\n"
          "    sparepool ui                see all of it on a page\n"
          "    sparepool --help            every command")


def schedule(a):
    """`sparepool schedule [WHEN]`: show or set when this machine lends."""
    said = " ".join(a.when)
    if said:
        os.makedirs(HOME, mode=0o700, exist_ok=True)
        try:
            policy.save(_path("config.json"), {"lend_when": said})
        except ValueError as e:
            sys.exit(str(e)[0].upper() + str(e)[1:] + ".")
        policy.follow(_path("config.json"))
    when = policy.settings["lend_when"]
    print("This machine lends %s. %s" % (policy.say_when(when), policy.say_now(read_mode(), when)))
    if not said:
        print("Change it:  sparepool schedule any-time\n"
              "            sparepool schedule away          only while nobody is using it\n"
              "            sparepool schedule 10pm-7am      only between those hours")


MODES = ("lend", "watch", "pause")


def read_mode():
    """What this machine's owner chose: the agent's own reading of the file."""
    try:
        with open(_path("mode")) as f:
            mode = f.read().strip()
    except OSError:
        return "lend"                                     # the agent's own default with no mode file
    return mode if mode in MODES else "pause"             # unreadable: the safe side, as the agent takes it


def write_mode(mode):
    if mode not in MODES:
        raise ValueError("a mode is one of %s" % ", ".join(MODES))
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    with open(_path("mode"), "w") as f:
        f.write(mode + "\n")


def ui(a):
    from . import ui as page
    page.run(a.port, open_browser=not a.no_browser)


def set_mode(a):
    write_mode(a.mode)
    print({"lend": "Lending: work runs when this machine has room, behind you while you work.",
           "watch": "Watching: no work runs; this machine only reports what it could lend.",
           "pause": "Paused: any work running here is handed back, and none is taken."}[a.mode])
    if a.mode == "lend":
        _say_sandbox()


def _say_sandbox():
    """On a machine that lends and has no sandbox yet, the one thing left to do."""
    if sys.platform == "win32" and _can_have_sandbox() and not vm.here().ready():
        print("One more step: `sparepool sandbox`. Work runs in a sandbox, and this PC has none yet.")
    if sys.platform == "darwin" and not vm.tart():
        print("One more step: `sparepool sandbox`. Work runs in a sandbox, and this Mac has none yet.")
    elif sys.platform == "darwin" and not vm.ready():
        print("`sparepool sandbox` gets a Linux VM ready here, so runs start sooner.")


def _can_have_sandbox():
    return (sys.platform, platform.machine().upper()) in (("darwin", "ARM64"), ("win32", "AMD64"))


def set_up_sandbox(a):
    """Tart or QEMU, the Linux image, and a machine that offers them."""
    if not _can_have_sandbox():
        sys.exit("Only a Mac with Apple silicon or a Windows PC (Intel or AMD) has a sandbox for now. Any other machine "
                 "runs work directly, once its owner allows it: sparepool config allow_direct=1")
    if sys.platform == "win32":
        _set_up_windows(a)
    else:
        _set_up_mac(a)
    policy.follow(_path("config.json"))
    if policy.settings["vm_slots"] < 1:
        policy.save(_path("config.json"), {"vm_slots": policy.DEFAULTS["vm_slots"]})
    print("Ready: work runs here in a throwaway Linux VM, deleted when it ends.")


HYPERVISOR_OFF = """Windows's own hypervisor is off, and the sandbox needs it. To switch it on, open PowerShell as
administrator and run this, then restart the PC:

    Enable-WindowsOptionalFeature -Online -All -FeatureName HypervisorPlatform

Then run `sparepool sandbox` again. If it still says this, virtualization is off in the PC's BIOS settings."""


def _set_up_windows(a):
    box = vm.here()
    if not box.hypervisor():
        sys.exit(HYPERVISOR_OFF)
    if not box.qemu():
        if not shutil.which("winget"):
            sys.exit("This needs QEMU. Install it from https://www.qemu.org/download/#windows, then run this again.")
        if not a.yes:
            if not sys.stdin.isatty():
                sys.exit("This would install QEMU (https://www.qemu.org) with winget. Run it with --yes to go ahead.")
            if input("Install QEMU, which runs the sandbox, with winget? [y/N] ").strip().lower() not in ("y", "yes"):
                sys.exit("Nothing was installed.")
        if subprocess.call(["winget", "install", "--exact", "--id", "SoftwareFreedomConservancy.QEMU",
                            "--source", "winget"] + (["--accept-source-agreements", "--accept-package-agreements",
                                                      "--disable-interactivity"] if a.yes else [])) != 0 or not box.qemu():
            sys.exit("winget could not install QEMU.")
    print("Fetching the Linux image (about 600 MB)...", flush=True)
    problem = box.make_ready()
    if problem:
        sys.exit("The sandbox could not be made: %s" % problem)
    print("Work in it can use this PC's network, and programs listening on this PC, but not its files.")


def _set_up_mac(a):
    if not vm.tart():
        brew = shutil.which("brew") or "/opt/homebrew/bin/brew"
        if not os.access(brew, os.X_OK):
            sys.exit("This needs Tart, which Homebrew installs. Get Homebrew from https://brew.sh, then run this again.")
        if not a.yes:
            if not sys.stdin.isatty():
                sys.exit("This would install Tart (https://tart.run) with Homebrew. Run it with --yes to go ahead.")
            if input("Install Tart, which runs the sandbox, with Homebrew? [y/N] ").strip().lower() not in ("y", "yes"):
                sys.exit("Nothing was installed.")
        if subprocess.call([brew, "install", "openai/tools/tart"]) != 0 or not vm.tart():
            sys.exit("Homebrew could not install Tart.")
    print("Fetching the Linux image (about 5 GB the first time)...", flush=True)
    if subprocess.call([vm.tart(), "pull", sandbox.IMAGES["linux"]]) != 0:
        sys.exit("Could not fetch %s." % sandbox.IMAGES["linux"])
    print("Putting pytest in it, so runs start sooner (about a minute)...", flush=True)
    problem = vm.make_ready()
    if problem:
        print("That did not work, so each run will do it: %s" % problem)


def leave(a):
    removed = login.remove(HOME)
    print("Stopped%s." % ("; it no longer starts at login (%s removed)" % removed if removed else ""))
    if _joined().get("own"):
        return print("Your pool is still kept here, for your other machines. To end that too: "
                     "sparepool serve --not-at-login")
    print("This machine's key and copies stay in %s; ask the pool's owner to remove its key." % HOME)


def run_selftest(a):
    return 0 if selftest.run() else 1


def _counts(job):
    return ", ".join("%d %s" % (n, s) for s, n in sorted(job["counts"].items()))


def _wait(client, job, every_s=2.0, say_every_s=30.0):
    """Wait for a job, saying how it stands now and then. Returns (final state, seconds waited)."""
    began = said = heard = time.time()
    while True:
        try:
            state = client.job(job)
            heard = time.time()
        except OSError as e:                              # a coordinator that restarts, a network that drops
            if 400 <= getattr(e, "code", 500) < 500 or time.time() - heard > 300:
                raise
            time.sleep(every_s)
            continue
        if state["done"]:
            return state, time.time() - began
        if time.time() - said >= say_every_s:
            said = time.time()
            print("  %4d s: %s" % (said - began, _why_waiting(client, state) or _counts(state)), flush=True)
        time.sleep(every_s)


WORDS = {"ok": "passed", "failed": "failed", "cut_off": "cut off", "lost": "went silent", "stopped": "stopped",
         "unsuitable": "could not set it up"}


def _runs(piece):
    """Every run of a piece in one line: "failed on mac-a (exit 1), then passed on mac-b"."""
    said = []
    for r in piece.get("attempts") or []:
        what = "%s on %s" % (WORDS.get(r["outcome"], r["outcome"]), r["agent"])
        if r["outcome"] == "failed" and r.get("exit_code") is not None:
            what += " (exit %s)" % r["exit_code"]
        if r.get("copy"):
            what += " (second run)"
        said.append(what)
    return ", then ".join(said)


def _print_summary(job, wall_s):
    """A large job in a few lines: totals, what failed, what was flaky, what was slow or big."""
    pieces = job["pieces"]
    ran = [p for p in pieces if p["seconds"] is not None]
    print("job %s %s: %s" % (job["id"], job["name"], _counts(job)))
    print("  wall time %.0f s; work done %.0f s; cut off %d times; lost %d times; second runs %d" % (
        wall_s, sum(p["seconds"] for p in ran), sum(p["cut_offs"] for p in pieces), sum(p["lost"] for p in pieces),
        sum(p.get("copies") or 0 for p in pieces)))
    peaks = sorted((p["peak_gb"] or 0.0 for p in ran), reverse=True)
    if peaks:
        print("  memory per piece: most %.2f GB, typical %.2f GB" % (peaks[0], peaks[len(peaks) // 2]))
    for p in sorted(ran, key=lambda p: -p["seconds"])[:5]:
        print("  slow: %5.0f s  %.2f GB  %s" % (p["seconds"], p["peak_gb"] or 0.0, " ".join(pytest_adapter.files_of(p)) or sandbox.command(p["cmd"])[:60]))
    for p in pieces:
        if p["state"] == "flaky":
            print("  FLAKY %s: %s" % (" ".join(pytest_adapter.files_of(p)) or sandbox.command(p["cmd"])[:60], _runs(p)))
    for p in pieces:
        if p["state"] == "failed":
            print("  FAILED %s (%s) %s" % (" ".join(pytest_adapter.files_of(p)) or sandbox.command(p["cmd"])[:60],
                                          "exit %s" % p["exit_code"] if p["exit_code"] is not None else "no exit code", p["note"] or ""))
            if len(p.get("attempts") or []) > 1:
                print("      runs: " + _runs(p))
            for line in (p["output"] or "").strip().splitlines()[-6:]:
                print("      " + line)


def _print_job(job):
    print("job %s %s: %s" % (job["id"], job["name"], _counts(job)))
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
        if len(p.get("attempts") or []) > 1:
            extra.append("runs: " + _runs(p))
        if p.get("copy_agent"):
            extra.append("second run on " + p["copy_agent"])
        print("  %-12s %-8s %s   %s" % (p["id"], p["state"], sandbox.command(p["cmd"])[:50], "; ".join(extra)))


SYSTEMS = {"mac": "darwin", "macos": "darwin", "darwin": "darwin", "windows": "win32", "win32": "win32",
           "linux": "linux", "any": None}


def _os_need(value):
    """--os, by the name a person gives it or Python's. "here" means this machine's system, "any" means no need.
    A machine set to act as a Mac (act_as_mac) means a Mac by "here", and by saying nothing."""
    if value in (None, "here"):
        return "darwin" if policy.settings["act_as_mac"] else sys.platform if value else None
    if value.lower() not in SYSTEMS:
        sys.exit("There is no system called %s. Say mac, linux, windows, here or any." % value)
    return SYSTEMS[value.lower()]


def _another_mac(os_need):
    """Does what this machine sends go to a Mac because it acts as one? None of its folders are there."""
    return bool(policy.settings["act_as_mac"]) and os_need == "darwin" != sys.platform


def _ship(client, cwd):
    """Pack the project at `cwd` and make sure the scheduler holds it. Returns (sha256, cwd inside the pack)."""
    try:
        sha, path, inside = ship.pack(cwd)
    except ValueError as e:
        sys.exit("Cannot ship %s: %s" % (cwd, e))
    try:
        if not client.has_bundle(sha):
            client.put_bundle(sha, path)
        print("shipped %s (%.0f MB, %s)" % (cwd, os.path.getsize(path) / 1e6, sha[:8]), flush=True)
    finally:
        os.unlink(path)
    return sha, inside


NO_WINDOWS_SANDBOX = ("A sandbox runs Linux or macOS, not Windows. To run on a Windows PC itself, where its owner "
                      "allows that, add --direct (in a job file, \"direct\": true).")


def _vm_need(a):
    """The VM each piece runs in: --vm IMAGE, else the usual sandbox. None: on the machine itself (--direct)."""
    if a.vm and a.direct:
        sys.exit("--vm asks for a sandbox and --direct for none: give one of them.")
    if not a.vm:
        if not a.direct and _os_need(a.os) == "win32":
            sys.exit(NO_WINDOWS_SANDBOX)
        return None if a.direct else sandbox.vm_for(_os_need(a.os))
    return {"image": a.vm, "insecure": a.vm_insecure, "guest": a.vm_guest or vm.guess_guest(a.vm)}


def _sizes(a, vm_need):
    """--need-gb and --cores, or their defaults: a VM needs more room than a command."""
    if vm_need and not a.vm:
        return sandbox.size(vm_need, a.need_gb, a.cores)
    gb = a.need_gb if a.need_gb is not None else (4.0 if vm_need else 1.0)
    cores = a.cores if a.cores is not None else (2 if vm_need else 1)
    return gb, cores


def fetch_results(client, job, to):
    """Download every piece's results into TO/<piece>/. Returns how many pieces sent some back."""
    got = 0
    for p in job["pieces"]:
        if not p.get("results"):
            continue
        if not policy.is_piece_id(p.get("id")):           # it names a folder here: never ../ or a path
            print("  left out a piece with the id %r" % (p.get("id"),))
            continue
        folder = os.path.join(to, p["id"])
        os.makedirs(folder, exist_ok=True)
        packed = os.path.join(folder, ".results.tar.gz")
        try:
            if client.get_result(p["id"], packed):
                with tarfile.open(packed) as tar:
                    skipped = ship.extract_results(tar, folder)
                if skipped:
                    print("  %s: left out %d entries that were not plain files inside its folder, or whose names this "
                          "machine cannot hold" % (p["id"], skipped))
                got += 1
        except (tarfile.TarError, OSError, ValueError) as e:     # ValueError: a name no system can hold
            print("  %s: its results could not be unpacked (%s)" % (p["id"], e))
        finally:
            if os.path.exists(packed):
                os.unlink(packed)
    return got


def results(a):
    client = _client(a.scheduler)
    job = client.job(a.job)
    to = os.path.abspath(a.to or os.path.join("sparepool-results", a.job))
    got = fetch_results(client, job, to)
    print("%d of %d pieces sent results back%s" % (got, len(job["pieces"]), "; in " + to if got else ""))


def _sandbox_piece(piece):
    """Put a job file's piece in the usual sandbox, unless it names its own or asks for none."""
    if _os_need(piece.get("os")) == "win32" and not (piece.get("vm") or piece.get("direct")):
        sys.exit(NO_WINDOWS_SANDBOX)
    vm_need = None if piece.get("vm") or piece.get("direct") else sandbox.vm_for(_os_need(piece.get("os")))
    if not vm_need:
        if piece.get("direct"):
            piece["os"] = _os_need(piece.get("os"))
        return
    if piece.get("cwd"):
        sys.exit("A sandbox cannot see the folder %s on the machine. For a piece that needs it, add "
                 "\"direct\": true to the job file." % piece["cwd"])
    gb, cores = sandbox.size(vm_need, piece.get("need_gb"), piece.get("need_cores"))
    piece.update(vm=vm_need, os=sandbox.host_of(vm_need), need_gb=gb, need_cores=cores)


def _why_waiting(client, state, job=None):
    """sandbox.why_waiting for a job, or "" if the scheduler cannot be asked: it is only a hint."""
    try:
        return sandbox.why_waiting((state or client.job(job))["pieces"], client.status())
    except OSError:
        return ""


def _say_waiting(client, job):
    """If nothing here can run the job yet, say so on stderr, where it is in nobody's way."""
    why = _why_waiting(client, None, job)
    if why:
        print(why, file=sys.stderr, flush=True)


def _send_job(a):
    """Make the job that submit's arguments describe, and send it. Returns (client, job id)."""
    client = _client(a.scheduler)
    bundle, setup = None, None
    retries = a.retries
    if a.file:
        spec = json.load(open(a.file))
        name, pieces = spec.get("name", a.name), spec["pieces"]
        retries = spec.get("retries", retries)
        for p in pieces:
            _sandbox_piece(p)
    else:
        name, cwd = a.name, a.cwd
        vm_need = _vm_need(a)
        if a.ship or (cwd and (vm_need or _another_mac(_os_need(a.os)))):     # seen there only if it is sent along
            bundle, cwd = _ship(client, os.path.abspath(cwd or "."))
        gb, cores = _sizes(a, vm_need)
        cmds = a.cmd
        if vm_need and a.setup:
            cmds = ["(%s) && (%s)" % (a.setup, c) for c in cmds]   # set up inside each fresh VM, not on the Mac
        elif bundle:
            setup = a.setup
        pieces = [{"cmd": c, "cwd": cwd, "need_gb": gb, "need_cores": cores, "est_s": a.est_s,
                   "limit_s": a.limit_s, "os": sandbox.host_of(vm_need) if vm_need else _os_need(a.os), "full_speed": a.full_speed,
                   "vm": vm_need, "direct": a.direct} for c in cmds]
    if not pieces:
        sys.exit("Nothing to run: give --cmd once per piece, or a job file.")
    try:
        job = client.submit(name, pieces, bundle, setup, retries)
    except ValueError as e:
        sys.exit(str(e))
    return client, job


def submit(a):
    client, job = _send_job(a)
    print(job)
    _say_waiting(client, job)
    if a.wait:
        state, _ = _wait(client, job)
        _print_job(state)
        if a.results:
            got = fetch_results(client, state, os.path.abspath(a.results))
            print("results from %d pieces in %s" % (got, os.path.abspath(a.results)))
        return 0 if state["counts"].get("failed", 0) == 0 else 1


def run_command(a):
    """`sparepool run "COMMAND"`: this folder and one command, in a sandbox on one of your machines, and wait."""
    here = os.getcwd()
    asked = argparse.Namespace(scheduler=a.scheduler, file=None, name=" ".join(a.words)[:60], cmd=[" ".join(a.words)],
                               cwd=here if _in_git(here) else None, vm=a.vm, vm_insecure=False, vm_guest=None, direct=a.direct,
                               os=a.os, ship=False, setup=None, need_gb=a.need_gb, cores=a.cores, est_s=60, limit_s=0,
                               full_speed=False, retries=0)
    if asked.cwd is None:
        print("This folder is not a git project, so its files are not sent: the command runs in an empty one.",
              file=sys.stderr)
    elif a.direct:
        asked.ship = True
    client, job = _send_job(asked)
    print("Sent. Waiting for it to finish (Ctrl-C stops waiting; `sparepool status %s` shows it)." % job, flush=True)
    _say_waiting(client, job)
    state, wall_s = _wait(client, job)
    piece = state["pieces"][0]
    if piece["output"]:
        print(piece["output"].rstrip())
    ok = piece["state"] in ("ok", "flaky")
    print("\n%s on %s in %.0f s.%s" % ("Passed" if ok else "Failed", piece["agent"] or "no machine", wall_s,
                                      "" if ok else " " + (piece["note"] or "Exit code %s." % piece["exit_code"])))
    return 0 if ok else piece["exit_code"] if isinstance(piece["exit_code"], int) and 0 < piece["exit_code"] < 256 else 1


def _in_git(folder):
    try:
        return subprocess.run(["git", "-C", folder, "rev-parse", "--show-toplevel"], capture_output=True).returncode == 0
    except OSError:
        return False


def run_tests(a):
    """`sparepool test`: pytest, with the defaults, and wait."""
    a.wait = True
    return run_pytest(a)


def run_pytest(a):
    client = _client(a.scheduler)
    cwd = os.path.abspath(a.cwd)
    files = pytest_adapter.find_files(cwd, a.paths or ["tests"])
    if not files:
        sys.exit("No test files (test_*.py) under %s in %s." % (", ".join(a.paths or ["tests"]), cwd))
    seconds = pytest_adapter.seconds_from_junit(a.junit, cwd) if a.junit else {}
    seconds.update(pytest_adapter.recall(HOME, cwd))             # our own runs know better than an old report
    vm_need = _vm_need(a)
    if vm_need and os.path.isabs(a.python):
        sys.exit("--python %s is on this machine, and a sandbox cannot see it. Leave it out, or add --direct." % a.python)
    os_need = sandbox.host_of(vm_need) if vm_need else _os_need(a.os or "here")
    gb, cores = _sizes(a, vm_need)
    target_s = a.target_s if a.target_s is not None else 240 if vm_need else 60    # a VM takes a while to get ready
    pieces = pytest_adapter.pieces(cwd, a.python, files, seconds, target_s, gb, cores,
                                   shlex.split(a.pytest_args), a.limit_s, os_need, a.full_speed)
    for p in pieces:
        p.update(direct=a.direct, vm=vm_need)
        if vm_need:
            p["cmd"] = sandbox.prepared(a.setup or sandbox.PYTEST, p["cmd"])
            p["timed"] = False                     # the time known is the tests', without getting the VM ready
            p["limit_s"] = a.limit_s or max(1800.0, p["limit_s"])
    bundle = None
    if a.ship or vm_need or _another_mac(os_need):
        bundle, inside = _ship(client, cwd)
        for p in pieces:
            p["cwd"] = inside                      # each Mac runs it in its own copy of the project
    job = client.submit(a.name or "pytest " + os.path.basename(cwd), pieces, bundle,
                        a.setup if bundle and not vm_need else None, a.retries)
    print("%s: %d test files in %d pieces, %d with a known time (expected work %.0f s)" % (
        job, len(files), len(pieces), sum(1 for f in files if f in seconds), sum(p["est_s"] for p in pieces)), flush=True)
    _say_waiting(client, job)
    if a.wait:
        state, wall_s = _wait(client, job)
        _print_summary(state, wall_s)
        if a.results:
            print("  results from %d pieces in %s" % (fetch_results(client, state, os.path.abspath(a.results)),
                                                     os.path.abspath(a.results)))
        print("  remembered how long %d files took" % pytest_adapter.remember(HOME, cwd, state))
        return 0 if state["counts"].get("failed", 0) == 0 else 1


# --- the queue of tests ---------------------------------------------------------

def _name_here():
    """What the pool calls this machine."""
    return _joined().get("name") or _this_machine()


def _tests_here():
    """(this project's tests file, its folder), or (None, None)."""
    try:
        return catalog.read(os.getcwd())
    except catalog.Wrong as e:
        sys.exit(str(e))


def _who_can(test, status):
    """Which machines that are here could run this test when they are free, as "mac-a, mac-b", or why none can."""
    piece = catalog.piece(test, {n: "" for n in test.get("asks") or {}})
    able = [m["name"] for m in status["agents"] if status["now"] - m["seen"] < sandbox.HERE_S and m.get("offer")
            and policy.for_machine(piece, m["name"])
            and policy.could_ever(piece, m["offer"], m.get("machine") or {}, later=True)]
    if able:
        return "can run on " + ", ".join(able)
    why = sandbox.why_waiting([dict(piece, want=json.dumps(piece["want"]))], status)
    return why or "no machine here is big enough for it"


def show_tests(a):
    """`sparepool tests`: the tests that can be queued, where each runs, and whether anything here can run it."""
    spec, _ = _tests_here()
    client = _client(a.scheduler)
    if a.do == "share":
        if a.file:
            try:
                with open(a.file, encoding="utf-8") as f:
                    spec = catalog.checked(json.load(f), a.file)
            except (OSError, ValueError) as e:
                sys.exit(str(e) if isinstance(e, catalog.Wrong) else "%s cannot be read: %s" % (a.file, e))
        if not spec:
            sys.exit("This folder's project has no %s." % catalog.FILE)
        client.keep_tests(spec["project"], spec)
        return print("Your machines can now queue %s's %d tests by name, for example %s/%s." % (
            spec["project"], len(spec["tests"]), spec["project"], sorted(spec["tests"])[0]))
    known = {p: s["tests"] for p, s in client.tests().items()}
    if spec:
        known[spec["project"]] = spec["tests"]
    if not known:
        sys.exit("No tests to queue yet: list this project's in a file called %s (see the README)." % catalog.FILE)
    status = client.status()
    for project in sorted(known):
        print(project)
        for name, test in sorted(known[project].items()):
            print("  %-18s %s" % (name, test["proves"]))
            print("  %-18s %s; %s" % ("", catalog.where(test), _who_can(test, status)))


def _pick_tests(a, client):
    """The tests `queue add` names: a list of (project, name, test, the project's folder here or None)."""
    spec, folder = _tests_here()
    names = [n for n in a.names if "=" not in n]
    if a.all:
        if not spec:
            sys.exit("This folder's project has no %s." % catalog.FILE)
        names = names + [n for n, t in sorted(spec["tests"].items()) if not t.get("asks") and n not in names]
    if not names:
        sys.exit("Say which tests: `sparepool tests` lists them.")
    out, shared = [], None
    for said in names:
        project, _, name = said.rpartition("/")
        if spec and project in ("", spec["project"]):
            known, project, at = spec["tests"], spec["project"], folder
        else:
            if not project:
                sys.exit("This folder's project has no %s, so say whose test %s is: PROJECT/%s." % (catalog.FILE, name, name))
            shared = client.tests() if shared is None else shared
            known, at = (shared.get(project) or {}).get("tests") or {}, None
        if name not in known:
            sys.exit("There is no test called %s. `sparepool tests` lists them." % said)
        out.append((project, name, known[name], at))
    return out


def _queue_add(a, client):
    given = dict(n.split("=", 1) for n in a.names if "=" in n)
    picked, shipped, made = _pick_tests(a, client), {}, []
    if given and len(picked) > 1:
        sys.exit("Give what=value for one test at a time.")
    waiting = {(j["about"]["project"], j["about"]["test"], j["about"].get("version"), json.dumps(j["about"].get("given")),
                j["about"].get("folder")): j["id"]
               for j in client.queue()["going"] if j.get("about") and not j["counts"].get("running")}
    for project, name, test, folder in picked:
        called = "%s/%s" % (project, name)
        place = test.get("in", "sandbox")
        if place != "folder" and not folder:
            sys.exit("%s runs in a copy of %s: queue it from that project's folder." % (called, project))
        at = folder
        if place == "folder":                              # the folder is on that machine: look only if that is this one
            at = None
            if a.folder:
                test = dict(test, folder=a.folder)
            elif test["machine"] == _name_here():          # queued from another checkout of it: that one is meant
                like = catalog.checkout_like(os.path.expanduser(test["folder"]), os.getcwd())
                test = dict(test, folder=like) if like else test
            if test["machine"] == _name_here():
                at = os.path.expanduser(test["folder"])
        commit, changed = catalog.version(at) if at and os.path.isdir(at) else (None, False)
        try:
            piece = catalog.piece(test, given, commit if place == "folder" else None)
        except catalog.Wrong as e:
            sys.exit("%s: %s" % (called, e))
        key = (project, name, commit, json.dumps(given or None), test["folder"] if place == "folder" else None)
        if key in waiting and not changed and not a.again:
            print("%s is already waiting, as job %s. (--again queues it once more.)" % (called, waiting[key]))
            made.append(waiting[key])
            continue
        bundle = None
        if place != "folder":
            if folder not in shipped:
                new = catalog.new_files(folder)
                if new:
                    print("%d new file%s there not sent: `git add` what the tests need." % (
                        new, " is" if new == 1 else "s are"), file=sys.stderr)
                shipped[folder] = _ship(client, folder)
            bundle, piece["cwd"] = shipped[folder]
        about = {"project": project, "test": name, "folder": test["folder"] if place == "folder" else None,
                 "proves": test["proves"], "version": commit, "changed": changed, "given": given or None}
        try:
            job = client.submit(called, [piece], bundle, None, test.get("retries", 0), about)
        except ValueError as e:
            sys.exit(str(e))
        made.append(job)
        print("Queued %s as job %s.%s" % (called, job, " It has changes that are not committed." if changed else ""))
        _say_waiting(client, job)
    return made


def _minutes_text(seconds):
    return "%d s" % seconds if seconds < 90 else "%d min" % round(seconds / 60) if seconds < 5400 else "%.1f h" % (seconds / 3600)


def _queue_line(job, now):
    """(which list a job of the queue belongs in, its one line)."""
    about, pieces = job.get("about") or {}, job["pieces"]
    called = job["name"] + (" %s" % about["version"][:8] if about.get("version") else "") + \
        (" with changes" if about.get("changed") else "")
    running = [p for p in pieces if p["state"] == "running"]
    if running:
        said = ["on " + ", ".join(sorted({p["agent"] for p in running}))]
        if len(pieces) == 1 and running[0]["started"]:
            said.append("%s of about %s" % (_minutes_text(now - running[0]["started"]), _minutes_text(running[0]["est_s"])))
        else:
            said.append(_counts(job))
        return "running", "%s  %s: %s" % (job["id"], called, ", ".join(said))
    if job["counts"].get("waiting"):
        return "waiting", "%s  %s" % (job["id"], called)
    missing = next(filter(None, map(catalog.not_ready, pieces)), "")
    bad = [p for p in pieces if p["state"] == "failed"]
    one = (bad or pieces or [{}])[0]
    if one.get("note") == policy.TAKEN_OUT:
        return "ended", "%s  %-9s %s" % (job["id"], "taken out", called)
    word = "not ready" if missing else "FAILED" if bad else "passed"
    said = [missing or (one.get("note") if bad else "") or ""]
    if not missing and one.get("seconds") is not None and len(pieces) == 1:
        said.append("%s on %s" % (_minutes_text(one["seconds"]), one["agent"]))
    return "ended", "%s  %-9s %s: %s" % (job["id"], word, called, ", ".join(filter(None, said)) or _counts(job))


def show_queue(client):
    q, status = client.queue(), client.status()
    lists = {"running": [], "waiting": [], "ended": []}
    first = lambda j: max([policy.wants(p).get("first", 0) for p in j["pieces"]] or [0])     # noqa: E731
    for j in sorted(q["going"], key=lambda j: (-first(j), j["created"])) + q["ended"]:
        which, line = _queue_line(j, q["now"])
        if which == "waiting":
            why = sandbox.why_waiting(j["pieces"], status)
            line += ": " + (why or "next when a machine has room").replace("Waiting: ", "").rstrip(".")
        lists[which].append(line)
    for which, title in (("running", "Running"), ("waiting", "Waiting"), ("ended", "Ended in the last day")):
        print("%s: %s" % (title, "" if lists[which] else "nothing"))
        for line in lists[which]:
            print("  " + line)


def queue(a):
    """`sparepool queue`: every test that runs, waits or has ended lately; add one, move one first, take one out."""
    client = _client(a.scheduler)
    if not a.do:
        return show_queue(client)
    if a.do != "add":
        if len(a.names) != 1:
            sys.exit("Say which job: `sparepool queue` lists them.")
        changed = client.change_queue(a.do, a.names[0])
        if not changed:
            sys.exit("No job %s is %s." % (a.names[0], "waiting" if a.do == "first" else "waiting or running"))
        return print("Job %s %s." % (a.names[0], "goes first" if a.do == "first" else "is out of the queue"))
    made, bad = _queue_add(a, client), 0
    for job in made if a.wait else ():
        state, _ = _wait(client, job)
        _print_job(state)
        for p in state["pieces"]:
            if p["state"] == "failed":
                bad = 1
                print((p["output"] or "").rstrip()[-2000:])
    return bad


def status(a):
    client = _client(a.scheduler)
    if a.job:
        _print_job(client.job(a.job))
        return _say_waiting(client, a.job)
    s = client.status()
    if s.get("group"):
        print("group %s (%s)" % (s["group"]["name"], s["group"]["id"]))
    print("pieces: " + (", ".join("%d %s" % (n, st) for st, n in sorted(s["pieces"].items())) or "none"))
    for ag in s["agents"]:
        offer, m = ag["offer"] or {}, ag["machine"] or {}
        doing = offer.get("held") or "offering %s GB, %s cores" % (offer.get("gb"), offer.get("cores"))
        print("  %-20s %s %s, %s GB%s   %s, owner %s   seen %d s ago" % (
            ag["name"], m.get("os", "?"), m.get("model", "?"), m.get("memory_gb", "?"),
            ", laptop" if m.get("battery") else "", doing,
            "away" if offer.get("away") else "working", s["now"] - ag["seen"]))
        if ag.get("resting"):
            print("      resting, no new work for %d s more: %s" % (ag["resting"]["until"] - s["now"], ag["resting"]["why"]))
        for u in ag.get("unsuitable") or []:
            print("      no work from job %s: %s" % (u["job"], u["why"]))
        day = ag.get("day")
        if day:
            print("      last day: could lend %.0f%% of %d minutes, typically %.2f GB and %s cores; "
                  "owner away %.0f%%, on battery %.0f%%" % (
                      100 * day["could_lend"], day["minutes"], day["typical_gb"], day["typical_cores"],
                      100 * day["away"], 100 * day["on_battery"]))
    for j in s["jobs"]:
        print("  job %s %s" % (j["id"], j["name"]))


def watch_report(a):
    lines = _client(a.scheduler).readings(a.name, time.time() - a.hours * 3600)
    said = readings.report(a.name, lines, time.time())
    if not said:
        sys.exit("No minutes from %s in the last %g hours. Has it joined, and is its agent running?" % (a.name, a.hours))
    print("\n".join(said))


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


def _sandbox_args(p):
    """submit and pytest: which sandbox, or none."""
    p.add_argument("--vm", metavar="IMAGE", help="the sandbox each piece runs in: a Tart image, e.g. "
                   "ghcr.io/cirruslabs/macos-sequoia-base:latest (default: a throwaway Linux VM)")
    p.add_argument("--vm-insecure", action="store_true", help="pull --vm over plain HTTP (a registry on your LAN)")
    p.add_argument("--vm-guest", choices=["darwin", "linux"],
                   help="what the --vm image runs (default: guessed from its name; macOS VMs are limited to 2 a Mac)")
    p.add_argument("--direct", action="store_true",
                   help="run on the machine itself, outside a sandbox, where its owner allows that")


def _pytest_args(p):
    p.add_argument("paths", nargs="*", help="test folders or files, relative to --cwd (default: tests)")
    p.add_argument("--cwd", default=".", help="the project folder, sent along (with --direct: only with --ship)")
    p.add_argument("--python", default="python3", help="the Python that has pytest and the project's libraries")
    p.add_argument("--pytest-args", default="", help='extra arguments for every piece, e.g. "--timeout=600"')
    p.add_argument("--junit", help="junit.xml from an earlier run, for how long each file takes")
    p.add_argument("--target-s", type=float,
                   help="group short test files into pieces about this long (default 240; with --direct 60; 0: one "
                        "file per piece)")
    p.add_argument("--limit-s", type=float, default=0,
                   help="stop a piece as hung after this long (0: five times its expected length, at least 600)")
    p.add_argument("--ship", action="store_true",
                   help="send the project (its git-tracked files, as they are now) so any Mac can run it; "
                        "then --python is a path inside the project or a command every Mac has")
    p.add_argument("--setup", help="with --ship: a command each Mac runs once in its copy before any piece")
    p.add_argument("--need-gb", type=float, help="memory one piece needs (default: Linux 2, macOS 4, --direct 1)")
    p.add_argument("--cores", type=int, help="cores one piece needs (default 2; with --direct 1)")
    _sandbox_args(p)
    p.add_argument("--results", metavar="DIR", help="with --wait: download what pieces wrote to $SPAREPOOL_OUT")
    p.add_argument("--os", help="the system it must run on: linux (default; with --direct, here), mac, windows "
                   "(with --direct), here, any")
    p.add_argument("--full-speed", action="store_true", help="only where the owner is away, never behind them")
    p.add_argument("--scheduler")
    p.add_argument("--name")
    p.add_argument("--wait", action="store_true", help="wait for the job and print how it went")
    p.add_argument("--retries", type=int, default=1,
                   help="run a failed piece again, on another machine, up to N times (default 1); a piece that "
                        "fails and then passes is reported as flaky")


def parser():
    """Every command and its options."""
    ap = argparse.ArgumentParser(prog="sparepool", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version="sparepool " + __version__)
    sub = ap.add_subparsers(dest="command", metavar="COMMAND")
    ap.set_defaults(run=here)

    p = sub.add_parser("test", help="run this project's tests (pytest) on your machines, and wait")
    _pytest_args(p)
    p.set_defaults(run=run_tests)

    p = sub.add_parser("run", help="run a command on your machines, with this folder, and wait")
    p.add_argument("words", nargs="+", metavar="COMMAND", help='in quotes, e.g. "npm test"')
    _sandbox_args(p)
    p.add_argument("--os", help="the system it runs on: linux (default), mac, windows (with --direct)")
    p.add_argument("--need-gb", type=float, help="memory it needs (default: Linux 2, macOS 4, --direct 1)")
    p.add_argument("--cores", type=int, help="cores it needs (default 2; with --direct 1)")
    p.add_argument("--scheduler")
    p.set_defaults(run=run_command)

    p = sub.add_parser("tests", help="the tests you can queue, and which machine can run each")
    p.add_argument("do", nargs="?", choices=["share"], help="share: let your other machines queue this project's")
    p.add_argument("file", nargs="?", help="share: the tests file (default: this project's)")
    p.add_argument("--scheduler")
    p.set_defaults(run=show_tests)

    p = sub.add_parser("queue", help="one queue for all your tests: see it, add to it, change it")
    p.add_argument("do", nargs="?", choices=["add", "first", "remove"])
    p.add_argument("names", nargs="*", help="add: tests, and what=value for what one asks; first, remove: a job")
    p.add_argument("--all", action="store_true", help="add: every test of this project that asks for nothing")
    p.add_argument("--again", action="store_true", help="add: even if the same test of the same version waits")
    p.add_argument("--wait", action="store_true", help="add: wait, and print how it went")
    p.add_argument("--folder", help="add: the checkout to test, for a test that runs in a folder on its machine")
    p.add_argument("--scheduler")
    p.set_defaults(run=queue)

    p = sub.add_parser("schedule", help="show or set when this machine lends")
    p.add_argument("when", nargs="*", help="any-time, away (only while nobody is using it), or hours such as 10pm-7am")
    p.set_defaults(run=schedule)

    p = sub.add_parser("serve", help="run the scheduler on this machine")
    p.add_argument("--host", default="127.0.0.1", help="0.0.0.0 lets other machines on the network reach it")
    p.add_argument("--port", type=int, default=7878)
    p.add_argument("--at-login", action="store_true", help="keep it running: now, and from every login on (macOS)")
    p.add_argument("--not-at-login", action="store_true", help="stop it and no longer start it at login")
    p.add_argument("--hosted", action="store_true", help="a coordinator anyone may start a group on, within limits")
    p.add_argument("--closed", action="store_true",
                   help="with --hosted: no new groups; those it has carry on, and may add machines")
    p.add_argument("--plain", action="store_true",
                   help="no encryption here: a proxy in front (e.g. Caddy) holds the public certificate")
    p.add_argument("--pack-mb", type=float, default=500,
                   help="with --hosted: the largest project pack a group may send (Cloudflare's free plan: 95)")
    p.set_defaults(run=serve)

    p = sub.add_parser("limits", help="on a coordinator: show or change one group's limits")
    p.add_argument("group", help="the group's id, e.g. g1a2b3c4d5")
    p.add_argument("change", nargs="*", help="name=number, e.g. machines=50")
    p.set_defaults(run=limits)

    p = sub.add_parser("start", help="keep a pool of your own on this Mac, or join one with a code")
    p.add_argument("--name-here", help="this machine's name in the pool (default: its host name)")
    p.add_argument("--port", type=int, help="where the pool is kept on this Mac (default: 7878)")
    p.add_argument("--replace", action="store_true", help="leave the pool this machine is in")
    p.add_argument("--watch", action="store_true", help="only report what it could lend; lend later with `sparepool lend`")
    p.add_argument("--vm-slots", type=int, help="let this Mac run up to N VM pieces at once (needs Tart; at most 2)")
    p.set_defaults(run=start)

    p = sub.add_parser("create", help="make a group on a hosted coordinator; this machine joins it")
    p.add_argument("name", help="the group's name, e.g. our-macs")
    p.add_argument("--at", help="the coordinator's address (default: $SPAREPOOL_COORDINATOR, else %s)" % COORDINATOR)
    p.add_argument("--name-here", help="this machine's name in the group (default: its host name)")
    p.add_argument("--replace", action="store_true", help="leave the pool this machine is in for the new group")
    p.add_argument("--no-login", action="store_true", help="do not start at login; run `sparepool agent` by hand")
    p.add_argument("--lend", action="store_true", help="lend at once, instead of only watching first")
    p.add_argument("--vm-slots", type=int, help="let this Mac run up to N VM pieces at once (needs Tart; at most 2)")
    p.add_argument("--strangers", action="store_true",
                   help="a pool with people you do not know: their work only in a throwaway VM, off your network")
    p.set_defaults(run=create)

    p = sub.add_parser("invite", help="a join code for another machine of the group")
    p.add_argument("name", help="what the group will call it, e.g. kitchen-air")
    p.add_argument("--send", action="store_true", help="it may also give the group work (default: lend only)")
    p.add_argument("--url", help="on a scheduler's own machine: its address as that machine will reach it")
    p.add_argument("--no-clipboard", action="store_true", help="only write the code to its file")
    p.set_defaults(run=invite)

    p = sub.add_parser("agent", help="run the agent in this window")
    p.add_argument("--scheduler", help="the scheduler's address (default: the one joined, else this machine)")
    p.add_argument("--name", help="what the pool calls this machine (default: the name joined, else its host name)")
    p.add_argument("--max-pieces", type=int, default=4)
    p.add_argument("--watch", action="store_true", help="take no work, only report, whatever the mode is")
    p.add_argument("--log", help="write what it does to this file instead of the window")
    p.set_defaults(run=agent)

    p = sub.add_parser("key", help="keys for the machines in the pool (on the scheduler's machine)")
    p.add_argument("action", choices=["add", "list", "remove"])
    p.add_argument("name", nargs="?", help="the machine, e.g. kitchen-air")
    p.add_argument("--kind", choices=["lend", "send"], default="lend",
                   help="lend: may only take work (default); send: may give the pool work")
    p.add_argument("--url", help="the scheduler's address as that machine will reach it "
                                 "(default: https://<this machine>.local:7878)")
    p.add_argument("--no-clipboard", action="store_true", help="only write the code to its file")
    p.set_defaults(run=key)

    p = sub.add_parser("forget", help="take a machine out of the pool: its key and its place in the list")
    p.add_argument("name")
    p.set_defaults(run=forget)

    p = sub.add_parser("login", help="connect this machine to your account: sign in in your browser")
    p.add_argument("--at", help="the coordinator's address (default: $SPAREPOOL_COORDINATOR, else %s)" % COORDINATOR)
    p.add_argument("--name-here", help="this machine's name in your group (default: its host name)")
    p.add_argument("--replace", action="store_true", help="leave the pool this machine is in for your group")
    p.add_argument("--no-login", action="store_true", help="do not start at login; run `sparepool agent` by hand")
    p.add_argument("--watch", action="store_true", help="only report what it could lend; lend later with `sparepool lend`")
    p.add_argument("--no-browser", action="store_true", help="sign in from another device: shows a code to type there")
    p.add_argument("--vm-slots", type=int, help="let this Mac run up to N VM pieces at once (needs Tart; at most 2)")
    p.set_defaults(run=sign_in)

    p = sub.add_parser("join", help="join a pool with the code its owner gave you")
    p.add_argument("code")
    p.add_argument("--replace", action="store_true", help="leave the pool this machine is in for this one")
    p.add_argument("--no-login", action="store_true", help="do not start at login; run `sparepool agent` by hand")
    p.add_argument("--lend", action="store_true", help="lend at once, instead of only watching first")
    p.add_argument("--vm-slots", type=int, help="let this Mac run up to N VM pieces at once (needs Tart; at most 2)")
    p.add_argument("--strangers", action="store_true",
                   help="a pool with people you do not know: their work only in a throwaway VM, off your network")
    p.set_defaults(run=join)

    for mode, text in (("lend", "lend this machine's spare room"), ("watch", "take no work, only report"),
                       ("pause", "hand back any work and take none")):
        p = sub.add_parser(mode, help=text)
        p.set_defaults(run=set_mode, mode=mode)

    p = sub.add_parser("sandbox", help="get this machine ready to run work in a sandbox (installs Tart, or QEMU on Windows)")
    p.add_argument("--yes", action="store_true", help="install Tart without asking")
    p.set_defaults(run=set_up_sandbox)

    p = sub.add_parser("leave", help="stop the agent and no longer start it at login")
    p.set_defaults(run=leave)

    p = sub.add_parser("ui", help="a page in your browser for this machine and its pool")
    p.add_argument("--port", type=int, default=0, help="the port on 127.0.0.1 (default: any free one)")
    p.add_argument("--no-browser", action="store_true", help="only print the page's address")
    p.set_defaults(run=ui)

    p = sub.add_parser("selftest", help="prove this machine's layer works")
    p.set_defaults(run=run_selftest)

    p = sub.add_parser("submit", help="give the pool a job")
    p.add_argument("file", nargs="?", help='a job file: {"name": ..., "pieces": [{"cmd": ...}, ...]}')
    p.add_argument("--scheduler")
    p.add_argument("--name", default="job")
    p.add_argument("--cmd", action="append", default=[], help="one piece of work; repeat for more")
    p.add_argument("--cwd", help="your project's folder, sent along (with --direct and no --ship: a folder on "
                   "the machine that runs it)")
    p.add_argument("--need-gb", type=float, help="memory one piece needs (default: Linux 2, macOS 4, --direct 1)")
    p.add_argument("--cores", type=int, help="cores one piece needs (default 2; with --direct 1)")
    p.add_argument("--est-s", type=float, default=60, help="roughly how long one piece takes")
    _sandbox_args(p)
    p.add_argument("--results", metavar="DIR", help="with --wait: download what pieces wrote to $SPAREPOOL_OUT")
    p.add_argument("--limit-s", type=float, default=0, help="stop a piece as failed after this long (0: no limit)")
    p.add_argument("--ship", action="store_true",
                   help="send the project at --cwd (its git-tracked files, as they are now) so any Mac can run it")
    p.add_argument("--setup", help="with --ship: a command each Mac runs once in its copy before any piece")
    p.add_argument("--os", help="the system it must run on: any (default: Linux), here, mac, linux, windows "
                   "(with --direct)")
    p.add_argument("--full-speed", action="store_true", help="only where the owner is away, never behind them")
    p.add_argument("--wait", action="store_true", help="wait for the job and print how it went")
    p.add_argument("--retries", type=int, default=0,
                   help="run a failed piece again, on another machine, up to N times (default 0)")
    p.set_defaults(run=submit)

    p = sub.add_parser("pytest", help="give the pool a test suite, cut into pieces")
    _pytest_args(p)
    p.set_defaults(run=run_pytest)

    p = sub.add_parser("results", help="download what a job's pieces wrote to $SPAREPOOL_OUT")
    p.add_argument("job")
    p.add_argument("--to", help="folder to put them in (default: sparepool-results/JOB)")
    p.add_argument("--scheduler")
    p.set_defaults(run=results)

    p = sub.add_parser("status", help="what the pool, or one job, is doing")
    p.add_argument("job", nargs="?")
    p.add_argument("--scheduler")
    p.set_defaults(run=status)

    p = sub.add_parser("watch-report", help="what one machine could lend, from its minute-by-minute record")
    p.add_argument("name")
    p.add_argument("--hours", type=float, default=24.0, help="how far back to look (default 24)")
    p.add_argument("--scheduler")
    p.set_defaults(run=watch_report)

    p = sub.add_parser("capacity", help="what this Mac could lend right now")
    p.add_argument("--seconds", type=float, default=2.0, help="how long to watch the cores")
    p.set_defaults(run=show_capacity)

    p = sub.add_parser("config", help="show or change this Mac's rules")
    p.add_argument("change", nargs="*", help="name=value, for example give_back=patient")
    p.add_argument("--reset", action="store_true", help="back to the defaults")
    p.set_defaults(run=config)

    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    problem = policy.follow(os.path.join(HOME, "config.json"))
    if problem.startswith("settings file"):
        print(problem, file=sys.stderr)
    try:
        return a.run(a) or 0
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
    except urllib.error.HTTPError as e:
        sys.exit("The scheduler refused (%d): %s" % (e.code, _why(e)))
    except OSError as e:
        url = getattr(a, "scheduler", None) or _joined().get("scheduler") or LOCAL
        sys.exit("Cannot reach the pool at %s (%s). %s" % (
            url, getattr(e, "reason", e), "Is `sparepool serve` running?" if url == LOCAL else
            "Check that this machine is online, then try again."))
