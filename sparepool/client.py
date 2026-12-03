"""Talk to a scheduler. Used by agents and by the commands."""
import json
import urllib.request


class Client:
    def __init__(self, url, token):
        self.url, self.token = url.rstrip("/"), token

    def call(self, path, body=None):
        req = urllib.request.Request(
            self.url + path, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())

    def submit(self, name, pieces):
        return self.call("/jobs", {"name": name, "pieces": pieces})["job"]

    def pull(self, agent, offer, machine=None):
        return self.call("/pull", {"agent": agent, "offer": offer, "machine": machine})["piece"]

    def beat(self, agent, piece_id):
        return self.call("/beat", {"agent": agent, "piece": piece_id})["yours"]

    def done(self, agent, piece_id, outcome, **details):
        return self.call("/done", dict(details, agent=agent, piece=piece_id, outcome=outcome))["taken"]

    def job(self, job_id):
        return self.call("/jobs/" + job_id)

    def status(self):
        return self.call("/status")
