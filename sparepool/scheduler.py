"""The scheduler: holds jobs cut into pieces, and hands a piece to any Mac that offers room.

Agents ask for work; the scheduler never reaches out to them. So a Mac can
join from behind a home router, and one that sleeps or vanishes simply stops
asking: its pieces come back when their lease runs out.
"""
import hmac
import json
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import policy

SCHEMA = """
create table if not exists jobs (id text primary key, name text, created real);
create table if not exists pieces (
  id text primary key, job text, idx integer,
  cmd text, cwd text, need_gb real, need_cores integer, est_s real,
  limit_s real,                  -- stopped as failed after running this long; null = no limit
  state text,                    -- waiting, running, ok, failed
  agent text, lease_until real,
  cut_offs integer default 0,    -- times a Mac took its room back mid-run
  lost integer default 0,        -- times a Mac went silent mid-run
  exit_code integer, seconds real, peak_gb real, output text, note text);
create table if not exists agents (name text primary key, seen real, offer text, machine text);
"""
DONE = ("ok", "failed")


class Store:
    """Everything the scheduler knows, in one SQLite file."""

    def __init__(self, path=":memory:", lease_s=60, max_cut_offs=20):
        self.lease_s, self.max_cut_offs = lease_s, max_cut_offs
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        if "limit_s" not in {row[1] for row in self._db.execute("pragma table_info(pieces)")}:
            self._db.execute("alter table pieces add column limit_s real")     # a pool file from before limits

    def _rows(self, sql, args=()):
        return [dict(r) for r in self._db.execute(sql, args)]

    def add_job(self, name, pieces):
        """`pieces` is a list of {"cmd", and optionally "cwd", "need_gb", "need_cores", "est_s", "limit_s"}."""
        job = uuid.uuid4().hex[:8]
        with self._lock:
            self._db.execute("insert into jobs values (?,?,?)", (job, name, time.time()))
            for i, p in enumerate(pieces):
                self._db.execute(
                    "insert into pieces (id, job, idx, cmd, cwd, need_gb, need_cores, est_s, limit_s, state)"
                    " values (?,?,?,?,?,?,?,?,?, 'waiting')",
                    ("%s-%d" % (job, i), job, i, p["cmd"], p.get("cwd"),
                     float(p.get("need_gb", 1)), int(p.get("need_cores", 1)), float(p.get("est_s", 60)),
                     float(p["limit_s"]) if p.get("limit_s") else None))
        return job

    def _reclaim(self, now):
        """Pieces whose Mac went silent go back in the queue."""
        self._db.execute("update pieces set state='waiting', agent=null, lost=lost+1"
                         " where state='running' and lease_until < ?", (now,))

    def pull(self, agent, offer, machine=None):
        """An agent says what room it has; it gets the piece the placement rule picks, or None."""
        now = time.time()
        with self._lock:
            self._reclaim(now)
            self._db.execute(
                "insert into agents values (?,?,?,?) on conflict(name) do update set"
                " seen=excluded.seen, offer=excluded.offer, machine=coalesce(excluded.machine, agents.machine)",
                (agent, now, json.dumps(offer), json.dumps(machine) if machine else None))
            piece = policy.choose(self._rows("select * from pieces where state='waiting' order by job, idx"), offer)
            if piece:
                self._db.execute("update pieces set state='running', agent=?, lease_until=? where id=?",
                                 (agent, now + self.lease_s, piece["id"]))
            return piece

    def beat(self, agent, piece_id):
        """An agent says a piece is still running. False means it is no longer that agent's."""
        with self._lock:
            done = self._db.execute(
                "update pieces set lease_until=? where id=? and agent=? and state='running'",
                (time.time() + self.lease_s, piece_id, agent))
            return done.rowcount == 1

    def finish(self, agent, piece_id, outcome, exit_code=None, seconds=None, output="", note="", peak_gb=None):
        """outcome: "ok", "failed", or "cut_off" (the Mac took its room back; run it again)."""
        with self._lock:
            rows = self._rows("select * from pieces where id=? and agent=? and state='running'", (piece_id, agent))
            if not rows:
                return False
            if outcome == "cut_off" and rows[0]["cut_offs"] < self.max_cut_offs:
                self._db.execute("update pieces set state='waiting', agent=null, cut_offs=cut_offs+1 where id=?",
                                 (piece_id,))
                return True
            if outcome == "cut_off":
                outcome, note = "failed", "cut off %d times; no Mac kept room for it" % (rows[0]["cut_offs"] + 1)
            self._db.execute(
                "update pieces set state=?, exit_code=?, seconds=?, peak_gb=?, output=?, note=? where id=?",
                ("ok" if outcome == "ok" else "failed", exit_code, seconds, peak_gb, output, note, piece_id))
            return True

    def job(self, job_id):
        with self._lock:
            jobs = self._rows("select * from jobs where id=?", (job_id,))
            if not jobs:
                return None
            pieces = self._rows("select * from pieces where job=? order by idx", (job_id,))
        counts = {}
        for p in pieces:
            counts[p["state"]] = counts.get(p["state"], 0) + 1
        return dict(jobs[0], pieces=pieces, counts=counts, done=all(p["state"] in DONE for p in pieces))

    def status(self):
        with self._lock:
            self._reclaim(time.time())
            agents = self._rows("select * from agents order by name")
            counts = self._rows("select state, count(*) n from pieces group by state")
            jobs = self._rows("select id, name, created from jobs order by created desc limit 20")
        for a in agents:
            a["offer"] = json.loads(a["offer"] or "null")
            a["machine"] = json.loads(a["machine"] or "null")
        return {"agents": agents, "pieces": {c["state"]: c["n"] for c in counts}, "jobs": jobs, "now": time.time()}


def make_server(store, host="127.0.0.1", port=7878, token=""):
    """The scheduler's door. Every request must carry the token."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _allowed(self):
            if hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                return True
            self._reply(401, {"error": "wrong or missing token"})
            return False

        def do_GET(self):
            if not self._allowed():
                return
            if self.path == "/status":
                return self._reply(200, store.status())
            if self.path.startswith("/jobs/"):
                job = store.job(self.path[len("/jobs/"):])
                return self._reply(200, job) if job else self._reply(404, {"error": "no such job"})
            self._reply(404, {"error": "no such path"})

        def do_POST(self):
            if not self._allowed():
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if self.path == "/jobs":
                    return self._reply(200, {"job": store.add_job(body.get("name", ""), body["pieces"])})
                if self.path == "/pull":
                    return self._reply(200, {"piece": store.pull(body["agent"], body["offer"], body.get("machine"))})
                if self.path == "/beat":
                    return self._reply(200, {"yours": store.beat(body["agent"], body["piece"])})
                if self.path == "/done":
                    return self._reply(200, {"taken": store.finish(
                        body["agent"], body["piece"], body["outcome"], body.get("exit_code"),
                        body.get("seconds"), body.get("output", ""), body.get("note", ""), body.get("peak_gb"))})
            except (KeyError, ValueError, TypeError) as e:
                return self._reply(400, {"error": "bad request: %r" % (e,)})
            self._reply(404, {"error": "no such path"})

    return ThreadingHTTPServer((host, port), Handler)
