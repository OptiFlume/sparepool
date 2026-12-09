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
  vm text,                       -- JSON {"image", "cpu", "memory_gb"}: run inside a throwaway VM of this image; null = no VM
  state text,                    -- waiting, running, ok, failed
  agent text, lease_until real,
  cut_offs integer default 0,    -- times a Mac took its room back mid-run
  lost integer default 0,        -- times a Mac went silent mid-run
  exit_code integer, seconds real, peak_gb real, output text, note text,
  results integer);              -- bytes of results the machine sent back from $SPAREPOOL_OUT, or null
create table if not exists agents (name text primary key, seen real, offer text, machine text);
create table if not exists readings (agent text, t real, line text, primary key (agent, t)) without rowid;
create index if not exists pieces_by_state on pieces (state, lease_until);
create index if not exists pieces_by_job on pieces (job, idx);
create index if not exists pieces_by_agent on pieces (agent, state);
create table if not exists keys (
  name text primary key,         -- the machine the key was made for (GROUP/name in a hosted group)
  kind text,                     -- lend: may only take work; send: may give the pool work
  hash text unique,              -- sha256 of the key; the key itself is never kept
  created real,
  grp text default '');          -- the group it opens; '' is the pool of whoever runs this scheduler
create table if not exists groups (
  id text primary key,           -- short, random, not secret: the keys are the secret
  name text, created real,
  limits text);                  -- JSON: this group's limits over the defaults in GROUP_LIMITS, or null
create table if not exists packs (sha text, grp text, primary key (sha, grp)) without rowid;
                                 -- which hosted group sent which pack: a group sees only its own
"""
DONE = ("ok", "failed")
KINDS = ("lend", "send")
HOME = ""                        # the group of whoever runs this scheduler: today's one pool
# What one hosted group may hold at once, unless the scheduler's owner sets otherwise (set_limits).
GROUP_LIMITS = {"machines": 25, "waiting": 20000, "jobs_per_hour": 120}
LIMIT_WORDS = {"machines": "keys", "waiting": "pieces waiting", "jobs_per_hour": "jobs an hour"}


class Full(ValueError):
    """A request would take a group past one of its limits."""
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}"


def qualify(group, name):
    """The name a machine is stored under: its own name in the home pool, GROUP/name in a hosted group.

    "/" is not allowed in a name, so two groups can each have a "laptop".
    """
    return name if group == HOME else "%s/%s" % (group, name)


def local(name):
    """A stored machine name as its own group sees it."""
    return name.split("/", 1)[-1] if name else name


def _hash(key):
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()


class ReadyQueue:
    """The waiting pieces, in memory: {shape: heap of (-est_s, rowid, id)}.

    A shape is what decides whether a piece suits a machine: (os, full_speed,
    need_gb, need_cores, vm). Every piece of one shape suits the same machines, so
    only the longest of each shape (the top of its heap) needs to be shown to
    the placement rule.
    """
    COLUMNS = "rowid, id, os, full_speed, need_gb, need_cores, est_s, grp, vm"

    def __init__(self, rows=(), group=""):
        self.shapes, self.size, self.group = {}, 0, group
        for row in rows:
            self.add(row)

    @staticmethod
    def shape(row):
        return (row["os"], int(row["full_speed"] or 0), row["need_gb"], row["need_cores"],
                row["vm"] if "vm" in row.keys() else None)

    def add(self, row):
        heapq.heappush(self.shapes.setdefault(self.shape(row), []), (-row["est_s"], row["rowid"], row["id"]))
        self.size += 1

    def tops(self):
        """The longest waiting piece of each shape, oldest first, as the placement rule reads pieces."""
        out = []
        for (os_name, full_speed, need_gb, need_cores, vm), heap in self.shapes.items():
            neg_est, rowid, piece_id = heap[0]
            out.append({"id": piece_id, "est_s": -neg_est, "os": os_name, "full_speed": full_speed,
                        "need_gb": need_gb, "need_cores": need_cores, "rowid": rowid, "grp": self.group,
                        "vm": vm})
        return sorted(out, key=lambda p: p["rowid"])      # ties between equal lengths go to the older piece

    def take(self, piece):
        heap = self.shapes[self.shape(piece)]
        assert heap[0][2] == piece["id"]
        heapq.heappop(heap)
        if not heap:
            del self.shapes[self.shape(piece)]
        self.size -= 1


class Queues:
    """One ReadyQueue per group: a machine is only ever shown its own group's pieces."""

    def __init__(self, rows=()):
        self.groups = {}
        for row in rows:
            self.add(row)

    @property
    def size(self):
        return sum(q.size for q in self.groups.values())

    def add(self, row):
        group = row["grp"] or ""
        if group not in self.groups:
            self.groups[group] = ReadyQueue(group=group)
        self.groups[group].add(row)

    def tops(self, group):
        queue = self.groups.get(group)
        return queue.tops() if queue else []

    def take(self, piece):
        queue = self.groups[piece["grp"] or ""]
        queue.take(piece)
        if not queue.size:
            del self.groups[queue.group]

    def waiting(self, group):
        queue = self.groups.get(group)
        return queue.size if queue else 0


class Store:
    """Everything the scheduler knows, in one SQLite file."""

    def __init__(self, path=":memory:", lease_s=60, max_cut_offs=20, bundles=None, results=None):
        self.lease_s, self.max_cut_offs = lease_s, max_cut_offs
        self.bundles = bundles                     # folder where project packs are kept; None = no shipping
        # Folder where pieces' results are kept; by default beside the packs. None = results are not kept.
        self.results = results or (os.path.join(os.path.dirname(os.path.abspath(bundles)), "results")
                                   if bundles else None)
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
        for column, kind in (("limit_s", "real"), ("os", "text"), ("full_speed", "integer default 0"),
                             ("vm", "text"), ("results", "integer")):
            if column not in have:
                self._db.execute("alter table pieces add column %s %s" % (column, kind))   # an older pool file
        have = {row[1] for row in self._db.execute("pragma table_info(jobs)")}
        for column in ("bundle", "setup"):
            if column not in have:
                self._db.execute("alter table jobs add column %s text" % column)   # from before shipping
        for table in ("keys", "jobs", "pieces", "agents"):                         # from before groups
            if "grp" not in {row[1] for row in self._db.execute("pragma table_info(%s)" % table)}:
                self._db.execute("alter table %s add column grp text default ''" % table)
        self._db.execute("create index if not exists pieces_by_group on pieces (grp, state)")
        self._db.execute("create index if not exists jobs_by_group on jobs (grp, created)")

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
                self._ready = Queues(self._rows(
                    "select %s from pieces where state='waiting' order by rowid" % ReadyQueue.COLUMNS))
            return self._ready

    def _rows(self, sql, args=()):
        return [dict(r) for r in self._db.execute(sql, args)]

    def bundle_path(self, sha):
        """Where the pack with this sha256 is kept, or None if packs are not kept or the name is not one."""
        if not self.bundles or not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
            return None
        return os.path.join(self.bundles, sha + ".tar.gz")

    # --- groups: pools that share this scheduler and never see each other ---

    def add_group(self, name):
        """A new group and its first key, a send key named "owner". Returns (group id, key).

        No account: whoever holds the key is the group's owner, as with the home pool's token.
        """
        if not re.fullmatch(NAME, name or ""):
            raise ValueError("a group's name is letters, digits, dots, dashes and underscores, e.g. our-macs")
        with self._change():
            while True:
                group = "g" + secrets.token_hex(5)
                if not self._db.execute("select 1 from groups where id=?", (group,)).fetchone():
                    break
            self._db.execute("insert into groups (id, name, created) values (?,?,?)", (group, name, time.time()))
        return group, self.add_key("owner", "send", group)

    def group(self, group):
        """{"id", "name", "created", "limits"} of a hosted group, or None. The home pool has no row."""
        with self._lock:
            rows = self._rows("select * from groups where id=?", (group,))
        if not rows:
            return None
        rows[0]["limits"] = dict(GROUP_LIMITS, **json.loads(rows[0]["limits"] or "{}"))
        return rows[0]

    def set_limits(self, group, **limits):
        """Raise or lower one group's limits (the person who runs the scheduler does this)."""
        unknown = set(limits) - set(GROUP_LIMITS)
        if unknown or not self.group(group):
            raise ValueError("no group %r" % group if not unknown else "no limit named %s" % ", ".join(sorted(unknown)))
        with self._lock:
            self._db.execute("update groups set limits=? where id=?", (json.dumps(limits), group))

    def _within(self, group, what, adding=1):
        """Refuse what would take a hosted group past one of its limits. The home pool has none."""
        if group == HOME:
            return
        found = self.group(group)
        if not found:
            raise ValueError("no group %r" % group)
        limit = found["limits"][what]
        if what == "machines":
            have = self._db.execute("select count(*) from keys where grp=?", (group,)).fetchone()[0]
        elif what == "waiting":
            have = self.ready().waiting(group)
        else:                                                         # jobs_per_hour
            have = self._db.execute("select count(*) from jobs where grp=? and created > ?",
                                    (group, time.time() - 3600)).fetchone()[0]
        if have + adding > limit:
            raise Full("this group may have at most %d %s; it has %d" % (limit, LIMIT_WORDS[what], have))

    # --- keys: who may come through the door ---------------------------

    def add_key(self, name, kind="lend", group=HOME):
        """Make a key for one machine and return it. Only its sha256 is kept, so it cannot be shown again."""
        if kind not in KINDS:
            raise ValueError("a key is one of: %s" % ", ".join(KINDS))
        if not re.fullmatch(NAME, name or ""):
            raise ValueError("a key's name is letters, digits, dots, dashes and underscores, e.g. kitchen-laptop")
        key = secrets.token_urlsafe(32)
        with self._lock:
            self._within(group, "machines")
            try:
                self._db.execute("insert into keys (name, kind, hash, created, grp) values (?,?,?,?,?)",
                                 (qualify(group, name), kind, _hash(key), time.time(), group))
            except sqlite3.IntegrityError:
                raise ValueError("there is already a key named %r; remove it first" % name)
        return key

    def remove_key(self, name, group=HOME):
        """Forget a machine's key; False if it had none. Work it holds comes back when its lease runs out."""
        with self._lock:
            return self._db.execute("delete from keys where name=?", (qualify(group, name),)).rowcount == 1

    def forget(self, name, group=HOME):
        """Take a machine out of the pool: its key and its line in the list of machines.

        Its minute-by-minute readings go too. Returns {"key": bool, "machine": bool,
        "holding": number of pieces it is running}.
        Those pieces come back when their leases run out, as with a removed key; what
        it finished keeps its name, so a job's report still says where each piece ran.
        """
        name = qualify(group, name)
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

    def keys(self, group=HOME):
        """Every key of a group: its name, kind, when it was made, and when its machine last asked for work."""
        with self._lock:
            rows = self._rows("select k.name, k.kind, k.created, a.seen from keys k"
                              " left join agents a on a.name = k.name where k.grp=? order by k.name", (group,))
        for r in rows:
            r["name"] = local(r["name"])
        return rows

    def key_for(self, key):
        """{"name", "kind", "group"} of the machine this key was made for, or None. The name is as stored."""
        with self._lock:
            rows = self._rows("select name, kind, grp as \"group\" from keys where hash=?", (_hash(key),))
        if rows:
            rows[0]["group"] = rows[0]["group"] or HOME
        return rows[0] if rows else None

    def keep_pack(self, sha, group):
        """Note that this group sent the pack with this sha256 (it proved it has the contents)."""
        if group != HOME:
            with self._lock:
                self._db.execute("insert or ignore into packs values (?,?)", (sha, group))

    def has_pack(self, sha, group):
        """Is the pack here for this group? The home pool sees every pack; a hosted group, only those it sent."""
        path = self.bundle_path(sha)
        if not path or not os.path.exists(path):
            return False
        if group == HOME:
            return True
        with self._lock:
            return bool(self._db.execute("select 1 from packs where sha=? and grp=?", (sha, group)).fetchone())

    def holds_pack(self, agent, sha):
        """Is this machine running a piece of a job that was shipped with this pack?"""
        with self._lock:
            return bool(self._rows(
                "select 1 from pieces p join jobs j on j.id = p.job"
                " where p.agent=? and p.state='running' and j.bundle=? limit 1", (agent, sha)))

    # --- jobs and pieces -----------------------------------------------

    def add_job(self, name, pieces, bundle=None, setup=None, group=HOME):
        """`pieces` is a list of {"cmd", and optionally "cwd", "need_gb", "need_cores", "est_s", "limit_s",
        "os" (the system it must run on), "full_speed" (true: only where the owner is away)}."""
        if bundle and group != HOME and not self.has_pack(bundle, group):
            raise ValueError("this group has not sent the pack %s" % bundle)
        if setup and any(p.get("vm") for p in pieces):
            raise ValueError("a setup runs on the Mac itself: for VM pieces, put it in front of each command")
        job = uuid.uuid4().hex[:8]
        rows = [("%s-%d" % (job, i), job, i, p["cmd"], p.get("cwd"),
                 float(p.get("need_gb", 1)), int(p.get("need_cores", 1)), float(p.get("est_s", 60)),
                 float(p["limit_s"]) if p.get("limit_s") else None,
                 p.get("os") or None, 1 if p.get("full_speed") else 0, _vm_text(p.get("vm")), group)
                for i, p in enumerate(pieces)]
        with self._change():
            ready = self.ready()
            self._within(group, "jobs_per_hour")
            self._within(group, "waiting", len(rows))
            self._db.execute("insert into jobs (id, name, created, bundle, setup, grp) values (?,?,?,?,?,?)",
                             (job, name, time.time(), bundle, setup, group))
            self._db.executemany(
                "insert into pieces (id, job, idx, cmd, cwd, need_gb, need_cores, est_s, limit_s, os,"
                " full_speed, vm, grp, state) values (?,?,?,?,?,?,?,?,?,?,?,?,?, 'waiting')", rows)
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

    def pull(self, agent, offer, machine=None, take=True, group=HOME):
        """An agent says what room it has; it gets the piece the placement rule picks, or None.

        `agent` is the name as stored (see qualify); it is shown only `group`'s pieces.
        With take=False the machine is only watching: it is recorded, and given nothing.
        """
        now = time.time()
        piece = None
        with self._change():
            ready = self.ready()
            late = self._reclaim(now)
            self._db.execute(
                "insert into agents (name, seen, offer, machine, grp) values (?,?,?,?,?) on conflict(name) do update"
                " set seen=excluded.seen, offer=excluded.offer, machine=coalesce(excluded.machine, agents.machine)",
                (agent, now, json.dumps(offer), json.dumps(machine) if machine else None, group))
            for row in late:
                ready.add(row)
            if take:
                if machine is None:            # an agent that has said what it is before, but not this time
                    known = self._rows("select machine from agents where name=?", (agent,))
                    machine = json.loads(known[0]["machine"] or "null") if known else None
                piece = policy.choose(ready.tops(group), offer, machine or {})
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

    def finish(self, agent, piece_id, outcome, exit_code=None, seconds=None, output="", note="", peak_gb=None,
               results=None):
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
            # `results` is what the machine says it sent; the scheduler keeps its own count (kept_results).
            self._db.execute(
                "update pieces set state=?, exit_code=?, seconds=?, peak_gb=?, output=?, note=? where id=?",
                ("ok" if outcome == "ok" else "failed", exit_code, seconds, peak_gb, output, note, piece_id))
            return True

    # --- results: what a piece wrote to $SPAREPOOL_OUT ----------------------

    def result_path(self, piece_id):
        """Where a piece's results are kept, or None if results are not kept or the id is not one."""
        if not self.results or not re.fullmatch(r"[0-9a-f]{8}-[0-9]{1,7}", piece_id or ""):
            return None
        return os.path.join(self.results, piece_id + ".tar.gz")

    def runs(self, agent, piece_id):
        """Is this machine running this piece now? Only then may it send the piece's results."""
        with self._lock:
            return bool(self._db.execute("select 1 from pieces where id=? and agent=? and state='running'",
                                         (piece_id, agent)).fetchone())

    def kept_results(self, piece_id, size):
        """The scheduler took this many bytes of results for a piece (its own count, not the machine's)."""
        with self._change():
            self._db.execute("update pieces set results=? where id=?", (int(size), piece_id))

    def results_bytes(self, group):
        """Bytes of results this group's pieces sent back in the last week (what the scheduler still keeps)."""
        with self._lock:
            row = self._db.execute("select coalesce(sum(p.results), 0) from pieces p join jobs j on j.id = p.job"
                                   " where p.grp=? and j.created > ?", (group, time.time() - 7 * 86400)).fetchone()
        return row[0]

    def running(self, piece_id):
        with self._lock:
            return bool(self._db.execute("select 1 from pieces where id=? and state='running'",
                                         (piece_id,)).fetchone())

    def piece_group(self, piece_id):
        """The group a piece belongs to, or None if there is no such piece."""
        with self._lock:
            row = self._db.execute("select grp from pieces where id=?", (piece_id,)).fetchone()
        return (row[0] or HOME) if row else None

    def prune_results(self, keep_s=7 * 86400):
        """Results older than a week are deleted: fetch them with `sparepool results JOB` before then."""
        if not self.results or not os.path.isdir(self.results):
            return 0
        gone, now = 0, time.time()
        for name in os.listdir(self.results):
            path = os.path.join(self.results, name)
            try:
                if now - os.path.getmtime(path) > keep_s:
                    os.unlink(path)
                    gone += 1
            except OSError:
                pass
        return gone

    def job(self, job_id, group=HOME):
        """One job of this group, with its pieces; None if there is none (or it is another group's)."""
        with self._lock:
            jobs = self._rows("select * from jobs where id=? and grp=?", (job_id, group))
            if not jobs:
                return None
            pieces = self._rows("select * from pieces where job=? order by idx", (job_id,))
        counts = {}
        for p in pieces:
            p["agent"] = local(p["agent"])
            counts[p["state"]] = counts.get(p["state"], 0) + 1
        return dict(jobs[0], pieces=pieces, counts=counts, done=all(p["state"] in DONE for p in pieces))

    def status(self, group=HOME):
        """One group's machines, how many of its pieces are in each state, and its latest jobs."""
        with self._change():
            ready = self.ready()
            for row in self._reclaim(time.time()):
                ready.add(row)
        with self._lock:
            agents = self._rows("select * from agents where grp=? order by name", (group,))
            counts = self._rows("select state, count(*) n from pieces where grp=? group by state", (group,))
            jobs = self._rows("select id, name, created from jobs where grp=? order by created desc limit 20",
                              (group,))
        day_ago = time.time() - 86400
        for a in agents:
            a["offer"] = json.loads(a["offer"] or "null")
            a["machine"] = json.loads(a["machine"] or "null")
            a["day"] = readings.summary(self.readings(a["name"], day_ago))
            a["name"] = local(a["name"])
            del a["grp"]
        found = self.group(group)
        return {"agents": agents, "pieces": {c["state"]: c["n"] for c in counts}, "jobs": jobs, "now": time.time(),
                "features": FEATURES,
                "group": {"id": group, "name": found["name"], "limits": found["limits"]} if found else None}


def make_server(store, host="127.0.0.1", port=7878, token="", may=None, ssl_context=None, hosted=None):
    """The scheduler's door. Every request must carry a key, and may do only what its kind of key may.

    `token` is the owner's own key, a send key for the home pool. Every other
    machine gets its own key from `store.add_key`. `may(kind, action,
    holds_pack)` is the rule for what each kind may do; by default
    `policy.key_may`. `ssl_context` makes it an HTTPS door (see door.py).

    `hosted` makes it a coordinator anyone may start a group on: a Hosted()
    with its limits. Without it, POST /groups is refused and only the home
    pool and groups made on this machine exist.
    """
    return Door(store, host, port, token, may or policy.key_may, ssl_context, hosted)


# What a person sees who opens a hosted coordinator's address in a browser. Machines never ask for it.
PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>sparepool coordinator</title>
<style>body{font:16px/1.5 system-ui,sans-serif;max-width:40em;margin:3em auto;padding:0 1em;color:#222}
code{background:#f3f3f3;padding:.1em .3em;border-radius:3px}@media(prefers-color-scheme:dark){
body{background:#111;color:#ddd}code{background:#222}}a{color:inherit}</style></head><body>
<h1>sparepool</h1>
<p>This is a sparepool coordinator. It hands work to the machines in each group: your own Macs and
Windows PCs, run in their spare capacity and handed back the moment their owner needs them. Groups never
see each other.</p>
<p>Start a group of your own machines:</p>
<p><code>curl -fsSL https://raw.githubusercontent.com/OptiFlume/sparepool/main/install.py | python3 -</code><br>
then <code>sparepool create our-macs --at &lt;this address&gt;</code></p>
<p><a href="https://github.com/OptiFlume/sparepool">sparepool on GitHub</a> (open source, Apache 2.0).
Made by <a href="https://optiflume.ai/?utm_source=sparepool&amp;utm_medium=coordinator">OptiFlume</a>.</p>
</body></html>
"""


class Hosted:
    """A coordinator open to anyone: the limits that keep one group, or one address, from taking it over."""

    def __init__(self, groups_per_hour=3, requests_per_s=20.0, burst=200, pack_mb=500, behind_proxy=False,
                 results_mb=2048):
        self.groups_per_hour = groups_per_hour      # new groups from one address in an hour
        self.requests_per_s, self.burst = requests_per_s, burst   # per hosted group's key, a token bucket
        self.pack_bytes = int(pack_mb * 2**20)      # largest project pack a hosted group may send
        self.results_bytes = int(results_mb * 2**20)  # results one hosted group may have kept (a week's)
        self.behind_proxy = behind_proxy            # trust the proxy's X-Forwarded-For for the address
        self._made, self._buckets = {}, {}

    def may_make_group(self, address, now):
        if len(self._made) > 10000:                       # forget addresses that made nothing this hour
            self._made = {a: ts for a, ts in self._made.items() if ts and now - ts[-1] < 3600}
        recent = [t for t in self._made.get(address, []) if now - t < 3600]
        self._made[address] = recent
        if len(recent) >= self.groups_per_hour:
            return False
        recent.append(now)
        return True

    def may_ask(self, key_name, now):
        """One more request from this key, or False if it is asking faster than its share."""
        level, then = self._buckets.get(key_name, (self.burst, now))
        level = min(self.burst, level + (now - then) * self.requests_per_s)
        if level < 1:
            self._buckets[key_name] = (level, now)
            return False
        self._buckets[key_name] = (level - 1, now)
        return True


ACTIONS = {("GET", "/status"): "status", ("POST", "/jobs"): "submit", ("POST", "/pull"): "pull",
           ("POST", "/beat"): "beat", ("POST", "/beats"): "beat", ("POST", "/done"): "done",
           ("GET", "/keys"): "keys", ("POST", "/keys"): "invite", ("POST", "/forget"): "forget"}
MAX_HEADERS = 16 * 1024          # a request's first line and headers together
MAX_JSON = 64 * 2**20            # a request's JSON body (a job of many pieces)
REFUSED_READ = 64 * 1024         # a refused request's body is read (and dropped) up to this size
IDLE_S = 120                     # a kept connection with nothing said for this long is closed
FEATURES = ["vm", "results"]     # what this scheduler understands; a client checks before relying on one
RESULT_MAX = 2 * 2**30           # the most a piece may send back from $SPAREPOOL_OUT, on your own scheduler


class Door:
    """HTTP/1.1 with connections kept open, served by one thread.

    A machine opens one encrypted connection and keeps it: no handshake per
    request. One thread holds every connection (asyncio), so thousands of
    machines cost thousands of sockets, not thousands of threads. Store calls
    take well under a millisecond and run on that thread, in order, so the
    store sees one request at a time.
    """

    def __init__(self, store, host, port, token, may, ssl_context=None, hosted=None):
        self.store, self.token, self.may, self.ssl, self.hosted = store, token, may, ssl_context, hosted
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
            key = {"name": None, "kind": "send", "group": HOME}
        else:
            key = self.store.key_for(sent[len("Bearer "):]) if sent.startswith("Bearer ") else None
        if not key:
            return None, (401, "wrong or missing key")
        if self.hosted and key["group"] != HOME and not self.hosted.may_ask(key["name"], time.time()):
            return None, (429, "too many requests from this key; slow down")
        sha = piece = None
        if path.startswith("/results/") and method in ("GET", "PUT"):
            action, piece = ("put_result" if method == "PUT" else "get_result"), path[len("/results/"):]
            if not self.store.result_path(piece) or self.store.piece_group(piece) != key["group"]:
                return None, (404, "no such piece")
            holds = method == "PUT" and key["name"] is not None and self.store.runs(key["name"], piece)
            if method == "PUT" and not self.store.running(piece):
                return None, (403, "results are taken only while their piece runs")   # whoever sends them
            if not self.may(key["kind"], action, holds):
                return None, (403, "a %s key may not do this" % key["kind"])
            return key, None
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
        if method == "POST" and path == "/groups":
            return await self._new_group(headers, length, reader, writer, keep)
        if self.hosted and method == "GET" and path == "/" and not length:
            await self._reply(writer, 200, PAGE.encode(), keep, content_type="text/html; charset=utf-8")
            return True
        key, refused = self._who(method, path, headers)
        if refused:
            # This connection carries no more requests. A small body is read first: a socket closed with
            # unread data is reset on Windows, and the client then never sees why it was refused.
            if 0 < length <= REFUSED_READ:
                try:
                    await asyncio.wait_for(reader.readexactly(length), 5)
                except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
                    pass
            await self._reply(writer, refused[0], {"error": refused[1]}, keep=False)
            return False
        group = key["group"]
        if path.startswith("/results/"):
            return await self._result(method, path[len("/results/"):], length, reader, writer, keep, group)
        if method == "PUT":
            if self.hosted and group != HOME and length > self.hosted.pack_bytes:
                await self._reply(writer, 413, {"error": "a project pack may be at most %d MB here"
                                                % (self.hosted.pack_bytes // 2**20)}, keep=False)
                return False
            return await self._put(path, length, reader, writer, keep, group)
        if length > MAX_JSON:
            await self._reply(writer, 413, {"error": "request too large"}, keep=False)
            return False
        body = await reader.readexactly(length) if length else b""
        store = self.store
        if method == "HEAD":
            sha = path[len("/bundles/"):]
            exists = store.has_pack(sha, group) or (key["kind"] == "lend" and os.path.exists(store.bundle_path(sha)))
            writer.write(("HTTP/1.1 %d %s\r\nContent-Length: 0\r\n\r\n"
                          % ((200, "OK") if exists else (404, "Not Found"))).encode())
            await writer.drain()
            return True
        if method == "GET":
            if path.startswith("/bundles/"):
                sha = path[len("/bundles/"):]
                if key["kind"] == "send" and not store.has_pack(sha, group):     # a lend key: checked by the door
                    return await self._reply(writer, 404, {"error": "no such pack"}, keep) or True
                return await self._send_pack(store.bundle_path(sha), writer, keep)
            if path == "/status":
                return await self._reply(writer, 200, store.status(group), keep) or True
            if path == "/keys":
                return await self._reply(writer, 200, {"keys": store.keys(group)}, keep) or True
            if path.startswith("/readings/"):
                parts = urllib.parse.urlsplit(path)
                since = float((urllib.parse.parse_qs(parts.query).get("since") or ["0"])[0])
                name = urllib.parse.unquote(parts.path[len("/readings/"):])
                lines = store.readings(qualify(group, name), since) if re.fullmatch(NAME, name) else []
                return await self._reply(writer, 200, {"readings": lines}, keep) or True
            job = store.job(path[len("/jobs/"):], group)
            await self._reply(writer, 200 if job else 404, job or {"error": "no such job"}, keep)
            return True
        try:
            data = json.loads(body or b"{}")
            if path == "/jobs":
                answer = {"job": store.add_job(data.get("name", ""), data["pieces"], data.get("bundle"),
                                               data.get("setup"), group)}
            elif path == "/keys":
                answer = {"key": store.add_key(data["name"], data.get("kind", "lend"), group)}
            elif path == "/forget":
                answer = store.forget(data["name"], group)
            else:
                # A lend key speaks only for the machine it was made for, whatever name the request gives;
                # a send key names the machine, inside its own group.
                agent = key["name"] if key["kind"] == "lend" else qualify(group, _name(data["agent"]))
                if data.get("readings") and path in ("/pull", "/beats"):   # its minute lines ride on its reports
                    store.add_readings(agent, data["readings"])
                if path == "/pull":
                    answer = {"piece": store.pull(agent, data["offer"], data.get("machine"),
                                                  data.get("take", True), group)}
                elif path == "/beat":
                    answer = {"yours": store.beat(agent, data["piece"])}
                elif path == "/beats":
                    answer = {"yours": store.beat_many(agent, data["pieces"])}
                else:
                    answer = {"taken": store.finish(
                        agent, data["piece"], data["outcome"], data.get("exit_code"), data.get("seconds"),
                        data.get("output", ""), data.get("note", ""), data.get("peak_gb"),
                        data.get("results"))}
        except Full as e:
            await self._reply(writer, 429, {"error": str(e)}, keep)
            return True
        except (KeyError, ValueError, TypeError) as e:
            await self._reply(writer, 400, {"error": "bad request: %r" % (e,)}, keep)
            return True
        if path == "/pull" and answer["piece"]:
            answer["piece"]["agent"] = local(answer["piece"]["agent"])
        await self._reply(writer, 200, answer, keep)
        return True

    async def _new_group(self, headers, length, reader, writer, keep):
        """POST /groups {"name"}: a new group and its owner's key. Only on a hosted coordinator."""
        if not self.hosted:
            await self._reply(writer, 403, {"error": "this scheduler does not host groups"}, keep=False)
            return False
        if length > 4096:
            await self._reply(writer, 413, {"error": "request too large"}, keep=False)
            return False
        body = await reader.readexactly(length) if length else b""
        address = self._address(writer, headers)
        if not self.hosted.may_make_group(address, time.time()):
            await self._reply(writer, 429, {"error": "too many new groups from this address; try in an hour"}, keep)
            return True
        try:
            name = json.loads(body or b"{}")["name"]
            group, key = self.store.add_group(name)
        except (KeyError, ValueError, TypeError) as e:
            await self._reply(writer, 400, {"error": "bad request: %s" % (e,)}, keep)
            return True
        await self._reply(writer, 200, {"group": group, "name": name, "key": key}, keep)
        return True

    def _address(self, writer, headers):
        """Who is asking: the caller's address, or the one the proxy in front says it is."""
        if self.hosted.behind_proxy and headers.get("x-forwarded-for"):
            return headers["x-forwarded-for"].split(",")[-1].strip()
        peer = writer.get_extra_info("peername")
        return peer[0] if peer else "?"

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

    async def _result(self, method, piece, length, reader, writer, keep, group=HOME):
        """PUT: a machine sends back what its piece wrote to $SPAREPOOL_OUT (a tar.gz). GET: fetch it."""
        target = self.store.result_path(piece)
        if method == "GET":
            if length:                       # a body nobody reads: this connection carries no more requests
                await self._reply(writer, 400, {"error": "a GET has no body"}, keep=False)
                return False
            if not os.path.exists(target):
                await self._reply(writer, 404, {"error": "this piece sent back no results"}, keep)
                return True
            return await self._send_pack(target, writer, keep)
        limit = self.hosted.pack_bytes if self.hosted else RESULT_MAX
        if length > limit:
            await self._reply(writer, 413, {"error": "results may be at most %d MB" % (limit // 2**20)}, keep=False)
            return False
        if self.hosted and group != HOME and self.store.results_bytes(group) + length > self.hosted.results_bytes:
            await self._reply(writer, 413, {"error": "this group's results of the last week are at their limit of"
                                            " %d MB" % (self.hosted.results_bytes // 2**20)}, keep=False)
            return False
        os.makedirs(self.store.results, mode=0o700, exist_ok=True)
        left = length
        with tempfile.NamedTemporaryFile(dir=self.store.results, delete=False) as tmp:
            while left > 0:
                block = await reader.read(min(left, 1 << 20))
                if not block:
                    break
                tmp.write(block)
                left -= len(block)
        if left:
            os.unlink(tmp.name)
            return False
        os.replace(tmp.name, target)
        self.store.kept_results(piece, length)
        self.store.prune_results()
        await self._reply(writer, 200, {"kept": length}, keep)
        return True

    async def _put(self, path, length, reader, writer, keep, group=HOME):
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
        self.store.keep_pack(os.path.basename(target)[:64], group)
        await self._reply(writer, 200, {"kept": True}, keep)
        return True


def _vm_text(vm):
    """A piece's VM need as the JSON text the scheduler keeps, or None. Only an image name, a CPU count and
    a memory size: nothing else from a job reaches the lending Mac's Tart."""
    if not vm:
        return None
    spec = json.loads(vm) if isinstance(vm, str) else vm
    image = spec.get("image")
    if not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,250}", image):
        raise ValueError("a VM image is a Tart name or a registry reference, e.g. ghcr.io/cirruslabs/macos-sequoia-base:latest")
    out = {"image": image}
    for field, kind in (("cpu", int), ("memory_gb", float)):
        if spec.get(field):
            out[field] = kind(spec[field])
    if spec.get("insecure"):
        out["insecure"] = True
    if spec.get("guest") in ("darwin", "linux"):
        out["guest"] = spec["guest"]
    return json.dumps(out, sort_keys=True)


def _name(name):
    """A machine's own name, as a send key gives it: never one that reaches into another group."""
    if not isinstance(name, str) or not re.fullmatch(NAME, name):
        raise ValueError("a machine's name is letters, digits, dots, dashes and underscores")
    return name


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
