"""Talk to a scheduler. Used by agents and by the commands.

One connection is kept open and reused, so a machine pays for the encrypted
handshake once, not on every request. Project packs travel on a connection of
their own, so a long download never holds up a heartbeat.
"""
import http.client
import io
import json
import os
import shutil
import threading
import urllib.error
import urllib.parse

from . import door


class Client:
    def __init__(self, url, token, cafile=None):
        """`cafile`: the scheduler's own certificate, the only one trusted (see door.py)."""
        self.url, self.token = url.rstrip("/"), token
        parts = urllib.parse.urlsplit(self.url)
        self._https = parts.scheme == "https"
        self._host, self._port = parts.hostname, parts.port or (443 if self._https else 80)
        self._ctx = None
        if self._https:
            self._ctx = door.client_context(cafile) if cafile else door.public_context()
        self._conn = None
        self._lock = threading.Lock()

    def _connect(self, timeout):
        if self._https:
            return http.client.HTTPSConnection(self._host, self._port, timeout=timeout, context=self._ctx)
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def _refused(self, path, response, payload):
        return urllib.error.HTTPError(self.url + path, response.status, response.reason, response.headers,
                                      io.BytesIO(payload))

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": "Bearer " + self.token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        with self._lock:
            for attempt in (1, 2):
                conn = self._conn or self._connect(15)
                reused = conn is self._conn
                try:
                    conn.request("GET" if data is None else "POST", path, body=data, headers=headers)
                    response = conn.getresponse()
                    payload = response.read()
                except (http.client.HTTPException, OSError) as e:
                    conn.close()
                    self._conn = None
                    if reused and attempt == 1:
                        continue         # the scheduler had closed a quiet connection: open a new one
                    if isinstance(e, OSError):
                        raise
                    raise ConnectionError("the scheduler's answer was cut off: %r" % (e,))
                self._conn = None if response.will_close else conn
                if response.will_close:
                    conn.close()
                if response.status >= 400:
                    raise self._refused(path, response, payload)
                return json.loads(payload)

    def close(self):
        with self._lock:
            if self._conn:
                self._conn.close()
                self._conn = None

    def submit(self, name, pieces, bundle=None, setup=None, retries=None, about=None):
        """`retries`: how many more times a failed piece runs, each time on another machine (None: the
        scheduler's default, no retries)."""
        if any(p.get("vm") for p in pieces) and "vm" not in self.status().get("features", []):
            # An older scheduler would drop the VM and run the command on the lending Mac itself.
            raise ValueError("this scheduler is older than VM pieces: update it before sending VM work")
        if any(p.get("want") for p in pieces) and "queue" not in self.status().get("features", []):
            # An older scheduler would drop the wants and run the test on any machine, at any time.
            raise ValueError("this scheduler is older than the test queue: update it first")
        body = {"name": name, "pieces": pieces, "bundle": bundle, "setup": setup}
        if about:
            body["about"] = about
        if retries:
            body["retries"] = retries
        return self.call("/jobs", body)["job"]

    # --- project packs: each on a connection of its own ----------------------

    def _pack(self, method, sha, timeout, body=None, size=None, where="/bundles/"):
        conn = self._connect(timeout)
        headers = {"Authorization": "Bearer " + self.token}
        if size is not None:
            headers["Content-Length"] = str(size)
        conn.request(method, where + sha, body=body, headers=headers)
        return conn, conn.getresponse()

    def has_bundle(self, sha):
        conn, response = self._pack("HEAD", sha, 15)
        try:
            response.read()
            if response.status == 404:
                return False
            if response.status >= 400:
                raise self._refused("/bundles/" + sha, response, b"")
            return True
        finally:
            conn.close()

    def put_bundle(self, sha, path):
        with open(path, "rb") as f:
            conn, response = self._pack("PUT", sha, 600, body=f, size=os.path.getsize(path))
        try:
            payload = response.read()
            if response.status >= 400:
                raise self._refused("/bundles/" + sha, response, payload)
            return json.loads(payload)
        finally:
            conn.close()

    def get_bundle(self, sha, dest):
        conn, response = self._pack("GET", sha, 600)
        try:
            if response.status >= 400:
                raise self._refused("/bundles/" + sha, response, response.read())
            with open(dest, "wb") as f:
                shutil.copyfileobj(response, f)
        finally:
            conn.close()

    # --- what a piece wrote to $SPAREPOOL_OUT ---------------------------------

    def put_result(self, piece_id, path, agent=None):
        """Send back a piece's results (a tar.gz), while this machine runs that piece. `agent` names the
        machine sending, for a send key (a lend key is its own machine's): a piece may run on two at once."""
        where = piece_id + ("?agent=" + urllib.parse.quote(agent, safe="") if agent else "")
        with open(path, "rb") as f:
            conn, response = self._pack("PUT", where, 600, body=f, size=os.path.getsize(path), where="/results/")
        try:
            payload = response.read()
            if response.status >= 400:
                raise self._refused("/results/" + piece_id, response, payload)
            return json.loads(payload)
        finally:
            conn.close()

    def get_result(self, piece_id, dest):
        """Download a piece's results to `dest`. False if the piece sent none back."""
        conn, response = self._pack("GET", piece_id, 600, where="/results/")
        try:
            if response.status == 404:
                response.read()
                return False
            if response.status >= 400:
                raise self._refused("/results/" + piece_id, response, response.read())
            with open(dest, "wb") as f:
                shutil.copyfileobj(response, f)
            return True
        finally:
            conn.close()

    # --- a machine's own work -------------------------------------------------

    def pull(self, agent, offer, machine=None, take=True, readings=None):
        body = {"agent": agent, "offer": offer, "machine": machine, "take": take}
        if readings:
            body["readings"] = readings       # this machine's minute lines (see readings.py)
        return self.call("/pull", body)["piece"]

    def beat(self, agent, piece_id):
        return self.call("/beat", {"agent": agent, "piece": piece_id})["yours"]

    def beats(self, agent, piece_ids, readings=None):
        """One heartbeat for all of this machine's pieces: the ids still its own."""
        body = {"agent": agent, "pieces": list(piece_ids)}
        if readings:
            body["readings"] = readings
        return set(self.call("/beats", body)["yours"])

    def done(self, agent, piece_id, outcome, **details):
        return self.call("/done", dict(details, agent=agent, piece=piece_id, outcome=outcome))["taken"]

    def job(self, job_id):
        return self.call("/jobs/" + job_id)

    def status(self):
        return self.call("/status")

    def queue(self):
        return self.call("/queue")

    def change_queue(self, do, job):
        """Move a job to the front ("first") or take it out ("remove"). Returns how many pieces that changed."""
        return self.call("/queue", {"do": do, "job": job})["pieces"]

    def tests(self):
        return self.call("/tests")["tests"]

    def keep_tests(self, project, spec):
        return self.call("/tests", {"project": project, "spec": spec})

    # --- a group's own keys (a send key) -----------------------------------------

    def create_group(self, name):
        """A new group on a hosted coordinator: {"group", "name", "key"}. Needs no key of its own."""
        return self.call("/groups", {"name": name})

    def invite(self, name, kind="lend"):
        """A new key for one machine of this group; the coordinator keeps only its hash."""
        return self.call("/keys", {"name": name, "kind": kind})["key"]

    def keys(self):
        return self.call("/keys")["keys"]

    def forget(self, name):
        return self.call("/forget", {"name": name})

    def readings(self, name, since=0.0):
        """A machine's minute lines from `since` on (a send key only)."""
        return self.call("/readings/%s?since=%d" % (urllib.parse.quote(name, safe=""), since))["readings"]
