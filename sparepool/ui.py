"""`sparepool ui`: a page in the browser for this machine and its pool.

The page is served by this machine, on 127.0.0.1 only, for as long as the
command runs. It does what the commands do, with this machine's own key, so
the key never reaches the browser.

A page on 127.0.0.1 can still be reached by other websites open in the same
browser. So:
  - every request to /api/ must carry the secret made for this run, in a header
    (other sites cannot set it, and do not know it: it is in the address's
    #fragment, which the browser never sends anywhere);
  - the Host header must be this server's own address (DNS rebinding);
  - the page allows no scripts or styles but its own, and no framing.
"""
import hmac
import json
import os
import secrets
import threading
import time
import urllib.error
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from . import cli, policy

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/app.css": ("app.css", "text/css; charset=utf-8")}
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}
MAX_BODY = 64 * 1024
LAST_HOUR = 61                        # minute lines of this machine shown on the page


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def _tail_lines(path, n):
    """The last `n` JSON lines of a file that only grows, without reading all of it."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 400 * (n + 1)))
            raw = f.read().splitlines()[-n:]
    except OSError:
        return []
    lines = []
    for line in raw:
        try:
            lines.append(json.loads(line))
        except ValueError:
            pass                          # the first line may be cut, or one being written
    return lines


def _schedule():
    """When this machine lends, as its owner set it (`sparepool schedule`)."""
    policy.follow(cli._path("config.json"))
    when = policy.settings["lend_when"]
    return {"when": when, "says": policy.say_when(when), "now": policy.say_now(cli.read_mode(), when)}


def _pool_url():
    joined = cli._joined()
    if joined:
        return joined.get("scheduler")
    return cli.LOCAL if os.path.exists(cli._path("token")) else None


def state():
    """Everything the page shows, in one answer."""
    joined = cli._joined()
    lines = _tail_lines(cli._path("watch.jsonl"), LAST_HOUR)
    now = time.time()
    url = _pool_url()
    answer = {
        "version": __version__,
        "now": now,
        "machine": {"name": joined.get("name") or cli._this_machine(), "mode": cli.read_mode(),
                    "runs_scheduler": not joined and url is not None,
                    "minutes": [l for l in lines if now - l.get("t", 0) < 3600]},
        "schedule": _schedule(),
        "pool": {"url": url, "group": joined.get("group"), "joined": bool(joined)},
        "status": None,
        "note": None,                     # how things are, not a fault
        "error": None,
    }
    if url is None:
        answer["error"] = "This machine is not connected yet. Run `sparepool login` in a terminal."
        return answer
    try:
        answer["status"] = cli._client().status()
    except urllib.error.HTTPError as e:
        if e.code == 403:                 # a lend key may not see the pool: that is the design, not a fault
            why = cli._why(e)             # an account's coordinator says where its owner can change this
            answer["note"] = (why[0].upper() + why[1:] + "." if "only runs work" in why else
                              "This machine lends to the pool; only machines that give it work see the whole pool.")
        else:
            answer["error"] = "The scheduler refused: %s" % cli._why(e)
    except (OSError, ValueError) as e:
        answer["error"] = "Cannot reach the scheduler at %s (%s)." % (url, e)
    except SystemExit as e:               # a helper that would end a command: no key on this machine
        answer["error"] = str(e)
    return answer


def _check_name(value):
    import re
    from .scheduler import NAME
    if not isinstance(value, str) or not re.fullmatch(NAME, value):
        raise Refused(400, "A name is 1 to 63 letters, digits, dots, dashes or underscores, starting with a "
                           "letter or digit.")
    return value


def act(path, body):
    """One change asked for by the page. Returns what to tell it."""
    if path == "/api/mode":
        mode = body.get("mode")
        if mode not in cli.MODES:
            raise Refused(400, "A mode is lend, watch or pause.")
        cli.write_mode(mode)
        return {"mode": mode}
    if path == "/api/schedule":
        try:
            os.makedirs(cli.HOME, mode=0o700, exist_ok=True)
            policy.save(cli._path("config.json"), {"lend_when": str(body.get("when"))})
        except ValueError as e:
            raise Refused(400, str(e)[0].upper() + str(e)[1:] + ".")
        return _schedule()
    if path == "/api/invite":
        name = _check_name(body.get("name"))
        try:
            code = cli.new_invite(name, bool(body.get("send")))
        except urllib.error.HTTPError as e:
            raise Refused(e.code, "Cannot invite %s: %s" % (name, cli._why(e)))
        where, copied = cli.save_invite(name, code)
        return {"name": name, "file": where, "copied": copied}   # the code itself never goes to the page
    if path == "/api/forget":
        name = _check_name(body.get("name"))
        try:
            gone = cli.forget_machine(name)
        except urllib.error.HTTPError as e:
            raise Refused(e.code, "Cannot forget %s: %s" % (name, cli._why(e)))
        if not (gone["key"] or gone["machine"]):
            raise Refused(404, "No machine named %s in this pool." % name)
        return gone
    raise Refused(404, "no such action")


def job(job_id):
    if not job_id.replace("-", "").isalnum() or len(job_id) > 40:
        raise Refused(400, "no such job")
    try:
        return cli._client().job(job_id)
    except urllib.error.HTTPError as e:
        raise Refused(e.code, cli._why(e))


class Handler(BaseHTTPRequestHandler):
    server_version = "sparepool-ui"
    secret = ""                           # set per server
    hosts = ()

    def log_message(self, *args):
        pass                              # the terminal shows only what the command prints

    def _send(self, status, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self):
        if self.headers.get("Host", "") not in self.hosts:
            self._send(421, {"error": "wrong host"})
            return False
        if self.path.startswith("/api/"):
            given = self.headers.get("X-Sparepool-UI", "")
            if not hmac.compare_digest(given.encode(), self.secret.encode()):
                self._send(403, {"error": "Open the page that `sparepool ui` opened, or the address in its ui-address.txt."})
                return False
        return True

    def do_GET(self):
        if not self._allowed():
            return
        try:
            if self.path in FILES:
                name, kind = FILES[self.path]
                with open(os.path.join(STATIC, name), "rb") as f:
                    return self._send(200, f.read(), kind)
            if self.path == "/api/state":
                return self._send(200, state())
            if self.path.startswith("/api/jobs/"):
                return self._send(200, job(self.path[len("/api/jobs/"):]))
            self._send(404, {"error": "not found"})
        except Refused as e:
            self._send(e.status, {"error": e.message})

    def do_POST(self):
        if not self._allowed():
            return
        try:
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                raise Refused(415, "send JSON")
            size = int(self.headers.get("Content-Length") or 0)
            if size > MAX_BODY:
                raise Refused(413, "too large")
            try:
                body = json.loads(self.rfile.read(size) or b"{}")
            except ValueError:
                raise Refused(400, "send JSON")
            if not isinstance(body, dict):
                raise Refused(400, "send a JSON object")
            self._send(200, act(self.path, body))
        except Refused as e:
            self._send(e.status, {"error": e.message})
        except (OSError, ValueError) as e:
            self._send(500, {"error": str(e)})


def make_server(port=0):
    """The page's server on 127.0.0.1. Returns (server, address to open)."""
    secret = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    bound = server.server_address[1]
    handler = type("PageHandler", (Handler,), {
        "secret": secret, "hosts": ("127.0.0.1:%d" % bound, "localhost:%d" % bound)})
    server.RequestHandlerClass = handler
    return server, "http://127.0.0.1:%d/#k=%s" % (bound, secret)


def run(port=0, open_browser=True):
    server, address = make_server(port)
    # The address holds this run's secret, so like a join code it goes in a file only this user can
    # read (and to the browser), never on the screen.
    where = cli._path("ui-address.txt")
    cli._write_secret(where, address + "\n")
    print("sparepool's page is on 127.0.0.1:%d%s. Its address, with this run's secret, is in %s."
          % (server.server_address[1], ", opening in your browser" if open_browser else "", where), flush=True)
    print("It works while this command runs; Ctrl-C stops it.", flush=True)
    if open_browser:
        threading.Timer(0.3, webbrowser.open, (address,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            os.unlink(where)                  # this run's secret is no use once it stops
        except OSError:
            pass
