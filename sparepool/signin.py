"""Browser sign-in: Allow on the website comes back to this computer (RFC 8252's loopback redirect).

`sparepool login` listens on a port of this machine only, opens sparepool.dev, and waits there for the
one-time proof that Allow sends back. Nothing is typed. The proof alone is no key: the coordinator gives
one only to whoever also holds this wait's secret.
"""
import http.server
import os
import queue
import re
import sys
import threading
import urllib.parse

PAGE = """<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>sparepool</title><style>
body { background:#0b0d12; color:#f2efe7; font:17px/1.6 system-ui,sans-serif; max-width:30rem; margin:18vh auto; padding:0 1.25rem; text-align:center }
h1 { font:500 2.6rem/1.1 ui-serif,"Iowan Old Style",Georgia,serif; margin:0 0 1rem } p { color:#a2a7b4 }
@media (prefers-color-scheme: light) { body { background:#fbfbfa; color:#14161b } p { color:#5a606d } }
</style><h1>Allowed</h1><p>Go back to your terminal: it says when this machine is connected. You can close this tab.</p>
"""


def browser_here(environ=os.environ, platform=sys.platform):
    """Whether a browser on this machine can be expected to open and reach it: not over SSH, and on Linux
    only with a screen."""
    if environ.get("SSH_CONNECTION") or environ.get("SSH_TTY"):
        return False
    if platform in ("darwin", "win32"):
        return True
    return bool(environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"))


WEB_PAGE = re.compile(r"(?:https://[A-Za-z0-9.-]+|http://(?:localhost|127\.0\.0\.1))(?::[0-9]{1,5})?"
                      r"(?:/[A-Za-z0-9._~/-]*)?(?:\?[A-Za-z0-9._~=&%-]*)?")


def is_web_page(address):
    """Whether an address the coordinator sent may be shown and opened: a secure web page, or one on this
    computer. Opened unchecked, it could name a file or a program, and Windows would run it."""
    return isinstance(address, str) and WEB_PAGE.fullmatch(address) is not None


class Listener:
    """The port Allow returns to. Reachable from this computer only; use as `with Listener() as l:`."""

    def __init__(self):
        proofs = self.proofs = queue.Queue()

        class Return(http.server.BaseHTTPRequestHandler):
            timeout = 10                                   # a connection that says nothing is dropped

            def do_GET(self):
                asked = urllib.parse.urlsplit(self.path)
                proof = (urllib.parse.parse_qs(asked.query).get("proof") or [""])[0]
                if asked.path != "/callback" or not proof:
                    self.send_error(404)
                    return
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                proofs.put(proof)

            def log_message(self, *args):                  # the address bar's proof stays out of the terminal
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Return)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()

    def proof(self, seconds):
        """The next proof the browser brought back, or None after `seconds`."""
        try:
            return self.proofs.get(timeout=seconds)
        except queue.Empty:
            return None
