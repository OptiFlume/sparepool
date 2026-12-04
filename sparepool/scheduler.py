"""The scheduler: holds jobs cut into pieces, and hands a piece to any machine that offers room.

Agents ask for work; the scheduler never reaches out to them. So a machine can
join from behind a home router, and one that sleeps or vanishes simply stops
asking: its pieces come back when their lease runs out.

Two things keep it fast however long the queue grows:

- The waiting pieces are also held in memory, grouped by shape (the system and
  room they need), each group sorted longest first. Choosing a piece looks at
  one piece per shape, not at every piece: a job's pieces share one shape, so
  a queue of a million pieces from ten jobs is ten looks.
- SQLite writes ahead to a log (WAL) and each change is one transaction, so a
  hand-out costs one small append, not a rewrite of the file.

The file stays the truth: the memory is rebuilt from it when the scheduler starts.
"""
import contextlib
import hashlib
import heapq
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import policy

SCHEMA = """
create table if not exists jobs (id text primary key, name text, created real,
  bundle text,                   -- sha256 of the project pack shipped with the job, or null
  setup text);                   -- command each Mac runs once in the unpacked project, or null
create table if not exists pieces (
  id text primary key, job text, idx integer,
  cmd text, cwd text, need_gb real, need_cores integer, est_s real,
  limit_s real,                  -- stopped as failed after running this long; null = no limit
  os text,                       -- the system it must run on (darwin, win32, linux); null = any
  full_speed integer default 0,  -- 1: only on a machine whose owner is away, never behind the owner
  state text,                    -- waiting, running, ok, failed
  agent text, lease_until real,
  cut_offs integer default 0,    -- times a Mac took its room back mid-run
  lost integer default 0,        -- times a Mac went silent mid-run
  exit_code integer, seconds real, peak_gb real, output text, note text);
create table if not exists agents (name text primary key, seen real, offer text, machine text);
create index if not exists pieces_by_state on pieces (state, lease_until);
create index if not exists pieces_by_job on pieces (job, idx);
create index if not exists pieces_by_agent on pieces (agent, state);
create table if not exists keys (
  name text primary key,         -- the machine the key was made for
  kind text,                     -- lend: may only take work; send: may give the pool work
  hash text unique,              -- sha256 of the key; the key itself is never kept
  created real);
"""
DONE = ("ok", "failed")
KINDS = ("lend", "send")


def _hash(key):
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()


class ReadyQueue:
    """The waiting pieces, in memory: {shape: heap of (-est_s, rowid, id)}.

    A shape is what decides whether a piece suits a machine: (os, full_speed,
    need_gb, need_cores). Every piece of one shape suits the same machines, so
    only the longest of each shape (the top of its heap) needs to be shown to
    the placement rule.
    """
    COLUMNS = "rowid, id, os, full_speed, need_gb, need_cores, est_s"

    def __init__(self, rows=()):
        self.shapes, self.size = {}, 0
        for row in rows:
            self.add(row)

    @staticmethod
    def shape(row):
        return (row["os"], int(row["full_speed"] or 0), row["need_gb"], row["need_cores"])

    def add(self, row):
        heapq.heappush(self.shapes.setdefault(self.shape(row), []), (-row["est_s"], row["rowid"], row["id"]))
        self.size += 1

    def tops(self):
        """The longest waiting piece of each shape, oldest first, as the placement rule reads pieces."""
        out = []
        for (os_name, full_speed, need_gb, need_cores), heap in self.shapes.items():
            neg_est, rowid, piece_id = heap[0]
            out.append({"id": piece_id, "est_s": -neg_est, "os": os_name, "full_speed": full_speed,
                        "need_gb": need_gb, "need_cores": need_cores, "rowid": rowid})
        return sorted(out, key=lambda p: p["rowid"])      # ties between equal lengths go to the older piece

    def take(self, piece):
        heap = self.shapes[self.shape(piece)]
        assert heap[0][2] == piece["id"]
        heapq.heappop(heap)
        if not heap:
            del self.shapes[self.shape(piece)]
        self.size -= 1


class Store:
    """Everything the scheduler knows, in one SQLite file."""

    def __init__(self, path=":memory:", lease_s=60, max_cut_offs=20, bundles=None):
        self.lease_s, self.max_cut_offs = lease_s, max_cut_offs
        self.bundles = bundles                     # folder where project packs are kept; None = no shipping
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            self._db.execute("pragma journal_mode=wal")    # write ahead: a change is an append to a log
            self._db.execute("pragma synchronous=normal")  # safe in WAL: a power cut loses the last moments, never the file
        self._db.execute("pragma busy_timeout=5000")       # `sparepool key ...` may write while the scheduler runs
        self._ready = None                                 # the waiting pieces in memory, built on first use
        self._db.executescript(SCHEMA)
        have = {row[1] for row in self._db.execute("pragma table_info(pieces)")}
        for column, kind in (("limit_s", "real"), ("os", "text"), ("full_speed", "integer default 0")):
            if column not in have:
                self._db.execute("alter table pieces add column %s %s" % (column, kind))   # an older pool file
        have = {row[1] for row in self._db.execute("pragma table_info(jobs)")}
        for column in ("bundle", "setup"):
            if column not in have:
                self._db.execute("alter table jobs add column %s text" % column)   # from before shipping

    @contextlib.contextmanager
    def _change(self):
        """One transaction: every statement inside lands together or not at all."""
        with self._lock:
            self._db.execute("begin immediate")
            try:
                yield
                self._db.execute("commit")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("rollback")
                self._ready = None                         # memory may disagree with the file now: rebuild it
                raise

    def ready(self):
        """The waiting pieces in memory, read from the file the first time."""
        with self._lock:
            if self._ready is None:
                self._ready = ReadyQueue(self._rows(
                    "select %s from pieces where state='waiting' order by rowid" % ReadyQueue.COLUMNS))
            return self._ready

    def _rows(self, sql, args=()):
        return [dict(r) for r in self._db.execute(sql, args)]

    def bundle_path(self, sha):
        """Where the pack with this sha256 is kept, or None if packs are not kept or the name is not one."""
        if not self.bundles or not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
            return None
        return os.path.join(self.bundles, sha + ".tar.gz")

    # --- keys: who may come through the door ---------------------------

    def add_key(self, name, kind="lend"):
        """Make a key for one machine and return it. Only its sha256 is kept, so it cannot be shown again."""
        if kind not in KINDS:
            raise ValueError("a key is one of: %s" % ", ".join(KINDS))
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", name or ""):
            raise ValueError("a key's name is letters, digits, dots, dashes and underscores, e.g. kitchen-laptop")
        key = secrets.token_urlsafe(32)
        with self._lock:
            try:
                self._db.execute("insert into keys (name, kind, hash, created) values (?,?,?,?)",
                                 (name, kind, _hash(key), time.time()))
            except sqlite3.IntegrityError:
                raise ValueError("there is already a key named %r; remove it first" % name)
        return key

    def remove_key(self, name):
        """Forget a machine's key; False if it had none. Work it holds comes back when its lease runs out."""
        with self._lock:
            return self._db.execute("delete from keys where name=?", (name,)).rowcount == 1

    def keys(self):
        """Every key's name, kind, when it was made, and when its machine last asked for work."""
        with self._lock:
            return self._rows("select k.name, k.kind, k.created, a.seen from keys k"
                              " left join agents a on a.name = k.name order by k.name")

    def key_for(self, key):
        """{"name", "kind"} of the machine this key was made for, or None."""
        with self._lock:
            rows = self._rows("select name, kind from keys where hash=?", (_hash(key),))
        return rows[0] if rows else None

    def holds_pack(self, agent, sha):
        """Is this machine running a piece of a job that was shipped with this pack?"""
        with self._lock:
            return bool(self._rows(
                "select 1 from pieces p join jobs j on j.id = p.job"
                " where p.agent=? and p.state='running' and j.bundle=? limit 1", (agent, sha)))

    # --- jobs and pieces -----------------------------------------------

    def add_job(self, name, pieces, bundle=None, setup=None):
        """`pieces` is a list of {"cmd", and optionally "cwd", "need_gb", "need_cores", "est_s", "limit_s",
        "os" (the system it must run on), "full_speed" (true: only where the owner is away)}."""
        job = uuid.uuid4().hex[:8]
        rows = [("%s-%d" % (job, i), job, i, p["cmd"], p.get("cwd"),
                 float(p.get("need_gb", 1)), int(p.get("need_cores", 1)), float(p.get("est_s", 60)),
                 float(p["limit_s"]) if p.get("limit_s") else None,
                 p.get("os") or None, 1 if p.get("full_speed") else 0) for i, p in enumerate(pieces)]
        with self._change():
            ready = self.ready()
            self._db.execute("insert into jobs (id, name, created, bundle, setup) values (?,?,?,?,?)",
                             (job, name, time.time(), bundle, setup))
            self._db.executemany(
                "insert into pieces (id, job, idx, cmd, cwd, need_gb, need_cores, est_s, limit_s, os,"
                " full_speed, state) values (?,?,?,?,?,?,?,?,?,?,?, 'waiting')", rows)
            added = self._rows("select %s from pieces where job=? order by rowid" % ReadyQueue.COLUMNS, (job,))
        for row in added:
            ready.add(row)
        return job

    def _reclaim(self, now):
        """Pieces whose machine went silent go back in the queue. Call inside a change."""
        late = self._rows("select %s from pieces where state='running' and lease_until < ?"
                          % ReadyQueue.COLUMNS, (now,))
        if late:
            self._db.execute("update pieces set state='waiting', agent=null, lost=lost+1"
                             " where state='running' and lease_until < ?", (now,))
        return late

    def pull(self, agent, offer, machine=None, take=True):
        """An agent says what room it has; it gets the piece the placement rule picks, or None.

        With take=False the machine is only watching: it is recorded, and given nothing.
        """
        now = time.time()
        piece = None
        with self._change():
            ready = self.ready()
            late = self._reclaim(now)
            self._db.execute(
                "insert into agents values (?,?,?,?) on conflict(name) do update set"
                " seen=excluded.seen, offer=excluded.offer, machine=coalesce(excluded.machine, agents.machine)",
                (agent, now, json.dumps(offer), json.dumps(machine) if machine else None))
            for row in late:
                ready.add(row)
            if take:
                if machine is None:            # an agent that has said what it is before, but not this time
                    known = self._rows("select machine from agents where name=?", (agent,))
                    machine = json.loads(known[0]["machine"] or "null") if known else None
                piece = policy.choose(ready.tops(), offer, machine or {})
                if piece:
                    self._db.execute("update pieces set state='running', agent=?, lease_until=? where id=?",
                                     (agent, now + self.lease_s, piece["id"]))
                    ready.take(piece)
        if not piece:
            return None
        with self._lock:
            return self._rows("select p.*, j.bundle, j.setup from pieces p join jobs j on j.id = p.job"
                              " where p.id=?", (piece["id"],))[0]

    def beat(self, agent, piece_id):
        """An agent says a piece is still running. False means it is no longer that agent's."""
        with self._lock:
            done = self._db.execute(
                "update pieces set lease_until=? where id=? and agent=? and state='running'",
                (time.time() + self.lease_s, piece_id, agent))
            return done.rowcount == 1

    def finish(self, agent, piece_id, outcome, exit_code=None, seconds=None, output="", note="", peak_gb=None):
        """outcome: "ok", "failed", or "cut_off" (the Mac took its room back; run it again)."""
        with self._change():
            rows = self._rows("select rowid, * from pieces where id=? and agent=? and state='running'",
                              (piece_id, agent))
            if not rows:
                return False
            if outcome == "cut_off" and rows[0]["cut_offs"] < self.max_cut_offs:
                ready = self.ready()
                self._db.execute("update pieces set state='waiting', agent=null, cut_offs=cut_offs+1 where id=?",
                                 (piece_id,))
                ready.add(rows[0])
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
        with self._change():
            ready = self.ready()
            for row in self._reclaim(time.time()):
                ready.add(row)
        with self._lock:
            agents = self._rows("select * from agents order by name")
            counts = self._rows("select state, count(*) n from pieces group by state")
            jobs = self._rows("select id, name, created from jobs order by created desc limit 20")
        for a in agents:
            a["offer"] = json.loads(a["offer"] or "null")
            a["machine"] = json.loads(a["machine"] or "null")
        return {"agents": agents, "pieces": {c["state"]: c["n"] for c in counts}, "jobs": jobs, "now": time.time()}


def make_server(store, host="127.0.0.1", port=7878, token="", may=None):
    """The scheduler's door. Every request must carry a key, and may do only what its kind of key may.

    `token` is the owner's own key, a send key. Every other machine gets its
    own key from `store.add_key`. `may(kind, action, holds_pack)` is the rule
    for what each kind may do; by default `policy.key_may`.
    """
    may = may or policy.key_may
    actions = {("GET", "/status"): "status", ("POST", "/jobs"): "submit", ("POST", "/pull"): "pull",
               ("POST", "/beat"): "beat", ("POST", "/done"): "done"}

    class Handler(BaseHTTPRequestHandler):
        timeout = 60                       # a machine that connects and goes quiet does not hold a thread

        def log_message(self, *args):
            pass

        def _reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _who(self, method):
            """The key behind this request, if it may make it; else None, after saying why not.

            No key, or an unknown one: 401. A path that does not exist: 404,
            and only for a known key. A key of the wrong kind: 403.
            """
            sent = self.headers.get("Authorization", "")
            if token and hmac.compare_digest(sent.encode("utf-8", "replace"), ("Bearer " + token).encode()):
                key = {"name": None, "kind": "send"}
            else:
                key = store.key_for(sent[len("Bearer "):]) if sent.startswith("Bearer ") else None
            if not key:
                return self._reply(401, {"error": "wrong or missing key"})
            sha = None
            if self.path.startswith("/bundles/"):
                action, sha = ("put_pack" if method == "PUT" else "get_pack"), self.path[len("/bundles/"):]
            elif method == "GET" and self.path.startswith("/jobs/"):
                action = "job"
            else:
                action = actions.get((method, self.path))
            if not action or (sha and not store.bundle_path(sha)):
                return self._reply(404, {"error": "no such path"})
            holds = bool(sha) and key["name"] is not None and store.holds_pack(key["name"], sha)
            if not may(key["kind"], action, holds):
                return self._reply(403, {"error": "a %s key may not do this" % key["kind"]})
            return key

        def do_HEAD(self):
            if self._who("HEAD"):
                path = store.bundle_path(self.path[len("/bundles/"):])
                self.send_response(200 if os.path.exists(path) else 404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_PUT(self):
            """Take a project pack. It is kept only if its contents match the sha256 in its name."""
            if not self._who("PUT"):
                return
            path = store.bundle_path(self.path[len("/bundles/"):])
            os.makedirs(store.bundles, mode=0o700, exist_ok=True)
            left, digest = int(self.headers.get("Content-Length", 0)), hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=store.bundles, delete=False) as tmp:
                while left > 0:
                    block = self.rfile.read(min(left, 1 << 20))
                    if not block:
                        break
                    tmp.write(block)
                    digest.update(block)
                    left -= len(block)
            if digest.hexdigest() != os.path.basename(path)[:64]:
                os.unlink(tmp.name)
                return self._reply(400, {"error": "the pack does not match its sha256"})
            os.replace(tmp.name, path)
            self._reply(200, {"kept": True})

        def do_GET(self):
            if not self._who("GET"):
                return
            if self.path.startswith("/bundles/"):
                path = store.bundle_path(self.path[len("/bundles/"):])
                if not os.path.exists(path):
                    return self._reply(404, {"error": "no such pack"})
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(os.path.getsize(path)))
                self.end_headers()
                with open(path, "rb") as f:
                    shutil.copyfileobj(f, self.wfile)
                return
            if self.path == "/status":
                return self._reply(200, store.status())
            job = store.job(self.path[len("/jobs/"):])
            return self._reply(200, job) if job else self._reply(404, {"error": "no such job"})

        def do_POST(self):
            key = self._who("POST")
            if not key:
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if self.path == "/jobs":
                    return self._reply(200, {"job": store.add_job(
                        body.get("name", ""), body["pieces"], body.get("bundle"), body.get("setup"))})
                # A lend key speaks only for the machine it was made for, whatever name the request gives.
                agent = key["name"] if key["kind"] == "lend" else body["agent"]
                if self.path == "/pull":
                    return self._reply(200, {"piece": store.pull(agent, body["offer"], body.get("machine"),
                                                                 body.get("take", True))})
                if self.path == "/beat":
                    return self._reply(200, {"yours": store.beat(agent, body["piece"])})
                return self._reply(200, {"taken": store.finish(
                    agent, body["piece"], body["outcome"], body.get("exit_code"),
                    body.get("seconds"), body.get("output", ""), body.get("note", ""), body.get("peak_gb"))})
            except (KeyError, ValueError, TypeError) as e:
                return self._reply(400, {"error": "bad request: %r" % (e,)})

    return _Server((host, port), Handler)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """A machine that fails the handshake or hangs up is its own problem, not one to print."""
        if isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, socket.timeout)):
            return
        super().handle_error(request, client_address)
