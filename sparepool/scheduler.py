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
import asyncio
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
import urllib.parse
import uuid
from http import HTTPStatus

from . import policy, readings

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
create table if not exists readings (agent text, t real, line text, primary key (agent, t)) without rowid;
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
        self._pruned = 0.0                                 # when readings past readings.KEEP_S were last dropped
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

    def forget(self, name):
        """Take a machine out of the pool: its key and its line in the list of machines.

        Its minute-by-minute readings go too. Returns {"key": bool, "machine": bool,
        "holding": number of pieces it is running}.
        Those pieces come back when their leases run out, as with a removed key; what
        it finished keeps its name, so a job's report still says where each piece ran.
        """
        with self._change():
            key = self._db.execute("delete from keys where name=?", (name,)).rowcount == 1
            machine = self._db.execute("delete from agents where name=?", (name,)).rowcount == 1
            self._db.execute("delete from readings where agent=?", (name,))   # what it said about its owner goes too
            holding = self._db.execute("select count(*) from pieces where agent=? and state='running'",
                                       (name,)).fetchone()[0]
        return {"key": key, "machine": machine, "holding": holding}

    # --- readings: what each machine could lend, minute by minute ---------

    def add_readings(self, agent, lines):
        """Keep a machine's minute lines (see readings.py); a line sent twice is kept once. Returns how many came."""
        rows = [(agent, float(l["t"]), json.dumps(l)) for l in lines[:readings.HELD]
                if isinstance(l, dict) and isinstance(l.get("t"), (int, float))
                and isinstance(l.get("could_lend"), dict)]
        now = time.time()
        with self._change():
            self._db.executemany("insert or ignore into readings values (?,?,?)", rows)
            if now - self._pruned > 3600:
                self._db.execute("delete from readings where t < ?", (now - readings.KEEP_S,))
                self._pruned = now
        return len(rows)

    def readings(self, agent, since=0.0):
        """A machine's minute lines from `since` on, oldest first."""
        with self._lock:
            rows = self._rows("select line from readings where agent=? and t>=? order by t", (agent, since))
        return [json.loads(r["line"]) for r in rows]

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

    def beat_many(self, agent, piece_ids):
        """One heartbeat for all of a machine's pieces. Returns the ids that are still that machine's."""
        if not isinstance(piece_ids, list) or not all(isinstance(i, str) for i in piece_ids):
            raise TypeError("pieces must be a list of piece ids")
        if not piece_ids:
            return []
        marks = ",".join("?" * len(piece_ids))
        with self._change():
            self._db.execute("update pieces set lease_until=? where agent=? and state='running' and id in (%s)"
                             % marks, [time.time() + self.lease_s, agent] + piece_ids)
            mine = self._rows("select id from pieces where agent=? and state='running' and id in (%s)" % marks,
                              [agent] + piece_ids)
        return [r["id"] for r in mine]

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
        day_ago = time.time() - 86400
        for a in agents:
            a["offer"] = json.loads(a["offer"] or "null")
            a["machine"] = json.loads(a["machine"] or "null")
            a["day"] = readings.summary(self.readings(a["name"], day_ago))
        return {"agents": agents, "pieces": {c["state"]: c["n"] for c in counts}, "jobs": jobs, "now": time.time()}


def make_server(store, host="127.0.0.1", port=7878, token="", may=None, ssl_context=None):
    """The scheduler's door. Every request must carry a key, and may do only what its kind of key may.

    `token` is the owner's own key, a send key. Every other machine gets its
    own key from `store.add_key`. `may(kind, action, holds_pack)` is the rule
    for what each kind may do; by default `policy.key_may`. `ssl_context`
    makes it an HTTPS door (see door.py).
    """
    return Door(store, host, port, token, may or policy.key_may, ssl_context)


ACTIONS = {("GET", "/status"): "status", ("POST", "/jobs"): "submit", ("POST", "/pull"): "pull",
           ("POST", "/beat"): "beat", ("POST", "/beats"): "beat", ("POST", "/done"): "done"}
MAX_HEADERS = 16 * 1024          # a request's first line and headers together
MAX_JSON = 64 * 2**20            # a request's JSON body (a job of many pieces)
IDLE_S = 120                     # a kept connection with nothing said for this long is closed


class Door:
    """HTTP/1.1 with connections kept open, served by one thread.

    A machine opens one encrypted connection and keeps it: no handshake per
    request. One thread holds every connection (asyncio), so thousands of
    machines cost thousands of sockets, not thousands of threads. Store calls
    take well under a millisecond and run on that thread, in order, so the
    store sees one request at a time.
    """

    def __init__(self, store, host, port, token, may, ssl_context=None):
        self.store, self.token, self.may, self.ssl = store, token, may, ssl_context
        _raise_open_file_limit()
        self.socket = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind((host, port))
        self.socket.listen(1024)
        self.socket.setblocking(False)
        self.server_address = self.socket.getsockname()[:2]
        self.loop = asyncio.new_event_loop()
        self._running, self._stopped = threading.Event(), threading.Event()
        self.connections = 0          # connections opened since it started: few, when they are kept

    # --- running ----------------------------------------------------------

    def serve_forever(self):
        asyncio.set_event_loop(self.loop)
        server = self.loop.run_until_complete(asyncio.start_server(
            self._connection, sock=self.socket, ssl=self.ssl, limit=MAX_HEADERS,
            ssl_handshake_timeout=15 if self.ssl else None))
        self._running.set()
        try:
            self.loop.run_forever()
        finally:
            server.close()
            tasks = [t for t in asyncio.all_tasks(self.loop) if not t.done()]
            for t in tasks:
                t.cancel()
            self.loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            self.loop.run_until_complete(server.wait_closed())
            self.loop.close()
            self._stopped.set()

    def shutdown(self):
        if self._running.wait(5) and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._stopped.wait(10)

    def server_close(self):
        try:
            self.socket.close()
        except OSError:
            pass

    # --- one connection, many requests -------------------------------------

    async def _connection(self, reader, writer):
        self.connections += 1
        try:
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), IDLE_S)
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                parts = line.decode("latin-1").split()
                if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
                    await self._reply(writer, 400, {"error": "not an HTTP request"}, keep=False)
                    break
                method, path, version = parts
                headers, size = {}, len(line)
                while True:
                    h = await asyncio.wait_for(reader.readline(), 30)
                    size += len(h)
                    if size > MAX_HEADERS:
                        raise ValueError("headers too long")
                    if h in (b"\r\n", b"\n", b""):
                        break
                    name, _, value = h.decode("latin-1").partition(":")
                    headers[name.strip().lower()] = value.strip()
                keep = version == "HTTP/1.1" and headers.get("connection", "").lower() != "close"
                if not await self._request(method, path, headers, reader, writer, keep) or not keep:
                    break
        except (ConnectionError, ssl.SSLError, asyncio.IncompleteReadError, asyncio.TimeoutError,
                asyncio.CancelledError, ValueError, OSError):
            pass                     # a machine that hangs up or talks nonsense is its own problem
        finally:
            writer.close()

    async def _reply(self, writer, code, body, keep=True, content_type="application/json", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        head = ["HTTP/1.1 %d %s" % (code, HTTPStatus(code).phrase), "Content-Type: " + content_type,
                "Content-Length: %d" % len(data)] + (extra or [])
        if not keep:
            head.append("Connection: close")
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + data)
        await writer.drain()

    def _who(self, method, path, headers):
        """(key, None) when this request may be made, else (None, (code, why)).

        No key, or an unknown one: 401. A path that does not exist: 404, and
        only for a known key. A key of the wrong kind: 403.
        """
        sent = headers.get("authorization", "")
        if self.token and hmac.compare_digest(sent.encode("utf-8", "replace"), ("Bearer " + self.token).encode()):
            key = {"name": None, "kind": "send"}
        else:
            key = self.store.key_for(sent[len("Bearer "):]) if sent.startswith("Bearer ") else None
        if not key:
            return None, (401, "wrong or missing key")
        sha = None
        if path.startswith("/bundles/") and method in ("HEAD", "GET", "PUT"):
            action, sha = ("put_pack" if method == "PUT" else "get_pack"), path[len("/bundles/"):]
        elif method == "GET" and path.startswith("/jobs/"):
            action = "job"
        elif method == "GET" and path.startswith("/readings/"):
            action = "readings"
        else:
            action = ACTIONS.get((method, path))
        if not action or (sha and not self.store.bundle_path(sha)):
            return None, (404, "no such path")
        holds = bool(sha) and key["name"] is not None and self.store.holds_pack(key["name"], sha)
        if not self.may(key["kind"], action, holds):
            return None, (403, "a %s key may not do this" % key["kind"])
        return key, None

    async def _request(self, method, path, headers, reader, writer, keep):
        """Answer one request. Returns False when the connection cannot carry another one."""
        if "chunked" in headers.get("transfer-encoding", "").lower():
            await self._reply(writer, 411, {"error": "send a Content-Length"}, keep=False)
            return False
        try:
            length = int(headers.get("content-length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            await self._reply(writer, 400, {"error": "bad Content-Length"}, keep=False)
            return False
        key, refused = self._who(method, path, headers)
        if refused:
            # The body, if any, was not read: this connection cannot be trusted for another request.
            await self._reply(writer, refused[0], {"error": refused[1]}, keep=False)
            return False
        if method == "PUT":
            return await self._put(path, length, reader, writer, keep)
        if length > MAX_JSON:
            await self._reply(writer, 413, {"error": "request too large"}, keep=False)
            return False
        body = await reader.readexactly(length) if length else b""
        store = self.store
        if method == "HEAD":
            exists = os.path.exists(store.bundle_path(path[len("/bundles/"):]))
            writer.write(("HTTP/1.1 %d %s\r\nContent-Length: 0\r\n\r\n"
                          % ((200, "OK") if exists else (404, "Not Found"))).encode())
            await writer.drain()
            return True
        if method == "GET":
            if path.startswith("/bundles/"):
                return await self._send_pack(store.bundle_path(path[len("/bundles/"):]), writer, keep)
            if path == "/status":
                return await self._reply(writer, 200, store.status(), keep) or True
            if path.startswith("/readings/"):
                parts = urllib.parse.urlsplit(path)
                since = float((urllib.parse.parse_qs(parts.query).get("since") or ["0"])[0])
                name = urllib.parse.unquote(parts.path[len("/readings/"):])
                return await self._reply(writer, 200, {"readings": store.readings(name, since)}, keep) or True
            job = store.job(path[len("/jobs/"):])
            await self._reply(writer, 200 if job else 404, job or {"error": "no such job"}, keep)
            return True
        try:
            data = json.loads(body or b"{}")
            if path == "/jobs":
                answer = {"job": store.add_job(data.get("name", ""), data["pieces"], data.get("bundle"),
                                               data.get("setup"))}
            else:
                # A lend key speaks only for the machine it was made for, whatever name the request gives.
                agent = key["name"] if key["kind"] == "lend" else data["agent"]
                if data.get("readings") and path in ("/pull", "/beats"):   # its minute lines ride on its reports
                    store.add_readings(agent, data["readings"])
                if path == "/pull":
                    answer = {"piece": store.pull(agent, data["offer"], data.get("machine"), data.get("take", True))}
                elif path == "/beat":
                    answer = {"yours": store.beat(agent, data["piece"])}
                elif path == "/beats":
                    answer = {"yours": store.beat_many(agent, data["pieces"])}
                else:
                    answer = {"taken": store.finish(
                        agent, data["piece"], data["outcome"], data.get("exit_code"), data.get("seconds"),
                        data.get("output", ""), data.get("note", ""), data.get("peak_gb"))}
        except (KeyError, ValueError, TypeError) as e:
            await self._reply(writer, 400, {"error": "bad request: %r" % (e,)}, keep)
            return True
        await self._reply(writer, 200, answer, keep)
        return True

    async def _send_pack(self, path, writer, keep):
        if not os.path.exists(path):
            await self._reply(writer, 404, {"error": "no such pack"}, keep)
            return True
        size = os.path.getsize(path)
        head = "HTTP/1.1 200 OK\r\nContent-Type: application/gzip\r\nContent-Length: %d\r\n%s\r\n" % (
            size, "" if keep else "Connection: close\r\n")
        writer.write(head.encode())
        with open(path, "rb") as f:
            while True:
                block = f.read(1 << 20)
                if not block:
                    break
                writer.write(block)
                await writer.drain()
        return True

    async def _put(self, path, length, reader, writer, keep):
        """Take a project pack. It is kept only if its contents match the sha256 in its name."""
        target = self.store.bundle_path(path[len("/bundles/"):])
        os.makedirs(self.store.bundles, mode=0o700, exist_ok=True)
        digest, left = hashlib.sha256(), length
        with tempfile.NamedTemporaryFile(dir=self.store.bundles, delete=False) as tmp:
            while left > 0:
                block = await reader.read(min(left, 1 << 20))
                if not block:
                    break
                tmp.write(block)
                digest.update(block)
                left -= len(block)
        if left or digest.hexdigest() != os.path.basename(target)[:64]:
            os.unlink(tmp.name)
            await self._reply(writer, 400, {"error": "the pack does not match its sha256"}, keep=not left and keep)
            return not left
        os.replace(tmp.name, target)
        await self._reply(writer, 200, {"kept": True}, keep)
        return True


def _raise_open_file_limit(want=65536):
    """Each kept connection is an open file: lift this process's limit as far as the system allows."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        for n in (want, 32768, 10240):
            target = n if hard == resource.RLIM_INFINITY else min(n, hard)
            if target <= soft:
                return
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
                return
            except (ValueError, OSError):
                continue
    except ImportError:
        pass                         # Windows: no such limit to lift
