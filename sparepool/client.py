"""Talk to a scheduler. Used by agents and by the commands."""
import json
import os
import shutil
import urllib.error
import urllib.request

from . import door


class Client:
    def __init__(self, url, token, cafile=None):
        """`cafile`: the scheduler's own certificate, the only one trusted (see door.py)."""
        self.url, self.token = url.rstrip("/"), token
        self._ctx = door.client_context(cafile) if self.url.startswith("https:") and cafile else None

    def _open(self, req, timeout):
        return urllib.request.urlopen(req, timeout=timeout, context=self._ctx)

    def call(self, path, body=None):
        req = urllib.request.Request(
            self.url + path, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        with self._open(req, 15) as r:
            return json.loads(r.read())

    def submit(self, name, pieces, bundle=None, setup=None):
        return self.call("/jobs", {"name": name, "pieces": pieces, "bundle": bundle, "setup": setup})["job"]

    def _bundle(self, sha, method, **more):
        return urllib.request.Request(self.url + "/bundles/" + sha, method=method,
                                      headers=dict({"Authorization": "Bearer " + self.token}, **more.pop("headers", {})), **more)

    def has_bundle(self, sha):
        try:
            with self._open(self._bundle(sha, "HEAD"), 15):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            raise

    def put_bundle(self, sha, path):
        with open(path, "rb") as f:
            req = self._bundle(sha, "PUT", data=f, headers={"Content-Length": str(os.path.getsize(path))})
            with self._open(req, 600) as r:
                return json.loads(r.read())

    def get_bundle(self, sha, dest):
        with self._open(self._bundle(sha, "GET"), 600) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)

    def pull(self, agent, offer, machine=None, take=True):
        return self.call("/pull", {"agent": agent, "offer": offer, "machine": machine, "take": take})["piece"]

    def beat(self, agent, piece_id):
        return self.call("/beat", {"agent": agent, "piece": piece_id})["yours"]

    def done(self, agent, piece_id, outcome, **details):
        return self.call("/done", dict(details, agent=agent, piece=piece_id, outcome=outcome))["taken"]

    def job(self, job_id):
        return self.call("/jobs/" + job_id)

    def status(self):
        return self.call("/status")
