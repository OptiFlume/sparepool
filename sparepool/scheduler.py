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
  setup text,                    -- command each Mac runs once in the unpacked project, or null
  retries integer default 0,     -- times a failed piece is run again, each time on another machine
  about text);                   -- JSON: the test this job runs {"project", "test", "proves", "version"}, or null
create table if not exists tests (   -- the tests a group may queue by name, from any machine (tests.py)
  grp text, project text, spec text, sent real, primary key (grp, project)) without rowid;
create table if not exists pieces (
  id text primary key, job text, idx integer,
  cmd text, cwd text, need_gb real, need_cores integer, est_s real,
  limit_s real,                  -- stopped as failed after running this long; null = no limit
  os text,                       -- the system it must run on (darwin, win32, linux); null = any
  full_speed integer default 0,  -- 1: only on a machine whose owner is away, never behind the owner
  vm text,                       -- JSON {"image", "cpu", "memory_gb"}: run inside a throwaway VM of this image; null = no VM
  direct integer default 0,      -- 1: its sender asked for it to run on the machine itself, outside a sandbox
  state text,                    -- waiting, running, ok, failed
  agent text, lease_until real,
  cut_offs integer default 0,    -- times a Mac took its room back mid-run
  lost integer default 0,        -- times a Mac went silent mid-run
  exit_code integer, seconds real, peak_gb real, output text, note text,
  results integer,               -- bytes of results the machine sent back from $SPAREPOOL_OUT, or null
  failures integer default 0,    -- runs that failed; a piece that fails and then passes is flaky
  avoid text,                    -- JSON list of machines it failed or went silent on: given to them last
  est_known integer default 0,   -- 1: est_s is a measured time (the pytest adapter's), not a guess
  started real,                  -- when its current run began
  copy_agent text, copy_lease real, copy_started real,   -- a second run of a slow piece, on another machine
  copies integer default 0,      -- second runs started for it
  want text);                    -- JSON: what a test wants besides a system and room (policy.WANTS); null: nothing
create table if not exists agents (name text primary key, seen real, offer text, machine text,
  failing text,                  -- JSON list of pieces that failed here one after another, or null
  failing_since real,
  rest_until real default 0,     -- no new work before this: too many failures in a row
  rest_why text);
create table if not exists attempts (   -- every run of a piece: where, and how it ended
  piece text, n integer, agent text, outcome text, exit_code integer, seconds real, note text,
  output text,                   -- kept only for a run that was not the last (the last is the piece's own)
  copy integer default 0, ended real, primary key (piece, n)) without rowid;
create table if not exists unsuitable (   -- machines that could not set a job's project up
  agent text, job text, why text, at real, primary key (agent, job)) without rowid;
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
create table if not exists accounts (
  account text primary key,      -- who signed in on the website: "email:you@example.com" or "github:12345"
  grp text, created real);       -- the group of that person's own machines
create table if not exists connects (
  hash text primary key,         -- sha256 of the secret the machine waits with; the secret is not kept
  user_code text unique,         -- what the person checks in the browser, e.g. KXQR-7JMD
  machine text, os text, created real,
  address text,                  -- where the machine asked from, so the website can show it before Allow
  account text, name text,       -- who allowed it, and its name in their group; null until allowed
  label text,                    -- how the website shows that person: an email address or @login
  port integer,                  -- browser sign-in: where on this machine the approval returns; null: a typed code
  proof text,                    -- browser sign-in: sha256 of what Allow sends back to that port
  kind text);                    -- the key it will get, set at Allow: send for an account's first machine
create table if not exists email_codes (   -- the website sign-in codes: checked here, under one lock, so
  email text primary key,                  -- a burst of guesses cannot each read the same count of tries
  salt text, hash text, tries integer, created real);
create table if not exists packs (sha text, grp text, primary key (sha, grp)) without rowid;
                                 -- which hosted group sent which pack: a group sees only its own
"""
DONE = ("ok", "failed", "flaky")
MAX_RETRIES = 5                  # the most times one failed piece is run again
KINDS = ("lend", "send")
CONNECT_S = 600                   # a machine waiting to be allowed in the browser gives up after this long
CODE_LETTERS = "BCDFGHJKLMNPQRSTVWXZ23456789"    # no vowels (no words), nothing that reads as another letter
ACCOUNT = r"(email|github):[^\s]{1,200}"
EMAIL = r"[^\s@<>\"',;()]{1,64}@[a-z0-9.-]{1,100}\.[a-z]{2,24}"   # fits in an ACCOUNT once lower-cased
EMAIL_CODE_S = 600                # a sign-in code emailed by the website lasts this long
EMAIL_TRIES = 5                   # wrong codes before it is thrown away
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

    A shape is what decides whether a piece suits a machine: (job, os,
    full_speed, need_gb, need_cores, vm, avoid, want). Every piece of one shape suits
    the same machines, so only the longest of each shape (the top of its heap)
    needs to be shown to the placement rule. The job is part of it because a
    machine may be unsuitable for one job (it could not set it up); `avoid`, the
    machines a piece failed or went silent on, because those take it last. A
    job's pieces mostly share one shape, so looks still grow with jobs, not pieces.
    """
    COLUMNS = "rowid, id, os, full_speed, need_gb, need_cores, est_s, grp, vm, direct, job, avoid, want"

    def __init__(self, rows=(), group=""):
        self.shapes, self.size, self.group = {}, 0, group
        for row in rows:
            self.add(row)

    @staticmethod
    def shape(row):
        return (row.get("job"), row["os"], int(row["full_speed"] or 0), row["need_gb"], row["need_cores"],
                row.get("vm"), int(row.get("direct") or 0), row.get("avoid"), row.get("want"))

    def add(self, row):
        heapq.heappush(self.shapes.setdefault(self.shape(row), []), (-row["est_s"], row["rowid"], row["id"]))
        self.size += 1

    def tops(self):
        """The longest waiting piece of each shape, oldest first, as the placement rule reads pieces."""
        out = []
        for (job, os_name, full_speed, need_gb, need_cores, vm, direct, avoid, want), heap in self.shapes.items():
            neg_est, rowid, piece_id = heap[0]
            out.append({"id": piece_id, "est_s": -neg_est, "os": os_name, "full_speed": full_speed,
                        "need_gb": need_gb, "need_cores": need_cores, "rowid": rowid, "grp": self.group,
                        "vm": vm, "direct": direct, "job": job, "avoid": avoid, "want": want})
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

    def __init__(self, path=":memory:", lease_s=60, max_cut_offs=20, bundles=None, results=None,
                 bad_streak=3, rest_s=900, slow_factor=2.0, slow_min_s=60, min_done=3, avoid_wait_s=300):
        self.lease_s, self.max_cut_offs = lease_s, max_cut_offs
        # A machine whose last `bad_streak` pieces all failed, while others passed theirs, rests for rest_s.
        self.bad_streak, self.rest_s = bad_streak, rest_s
        # A piece still running after slow_factor times what it was expected to take, and slow_min_s more,
        # gets a second run on an idle machine once its job has nothing left waiting. Without a measured
        # time, it is expected to take the median of its job's pieces, once min_done of them have passed.
        self.slow_factor, self.slow_min_s, self.min_done = slow_factor, slow_min_s, min_done
        # A piece held back from the machines it failed or went silent on goes to them anyway after this long.
        self.avoid_wait_s = avoid_wait_s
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
                             ("vm", "text"), ("results", "integer"), ("failures", "integer default 0"),
                             ("direct", "integer default 0"),
                             ("avoid", "text default null"), ("est_known", "integer default 0"),
                             ("started", "real default null"), ("copy_agent", "text default null"),
                             ("copy_lease", "real default null"), ("copy_started", "real default null"),
                             ("copies", "integer default 0"), ("want", "text default null")):
            if column not in have:
                self._db.execute("alter table pieces add column %s %s" % (column, kind))   # an older pool file
        have = {row[1] for row in self._db.execute("pragma table_info(jobs)")}
        for column, kind in (("bundle", "text"), ("setup", "text"), ("retries", "integer default 0"),
                             ("about", "text")):
            if column not in have:
                self._db.execute("alter table jobs add column %s %s" % (column, kind))   # from before shipping
        have = {row[1] for row in self._db.execute("pragma table_info(agents)")}
        for column, kind in (("failing", "text default null"), ("failing_since", "real default null"),
                             ("rest_until", "real default 0"), ("rest_why", "text default null")):
            if column not in have:
                self._db.execute("alter table agents add column %s %s" % (column, kind))  # from before failover
        have = {row[1] for row in self._db.execute("pragma table_info(connects)")}
        for column, kind in (("port", "integer"), ("proof", "text"), ("kind", "text")):
            if column not in have:
                self._db.execute("alter table connects add column %s %s" % (column, kind))   # from before browser sign-in
        for table in ("keys", "jobs", "pieces", "agents"):                         # from before groups
            if "grp" not in {row[1] for row in self._db.execute("pragma table_info(%s)" % table)}:
                self._db.execute("alter table %s add column grp text default ''" % table)
        self._db.execute("create index if not exists pieces_by_group on pieces (grp, state)")
        self._db.execute("create index if not exists jobs_by_group on jobs (grp, created)")
        self._db.execute("create index if not exists pieces_by_job_state on pieces (job, state)")
        self._db.execute("create index if not exists pieces_by_copy on pieces (copy_agent, state)")
        self._db.execute("create index if not exists attempts_by_end on attempts (ended)")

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
                # From before sandboxes: no machine would ever take it. Looked for every time the queue is read, not
                # once at an update: an older coordinator may have run on this file since.
                for p in self._rows("select id, vm, direct from pieces where state='waiting'"):
                    if not policy.says_where(p):
                        self._db.execute("update pieces set state='failed', note=? where id=?", (TOO_OLD, p["id"]))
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
            group = self._group_row(name)
        return group, self.add_key("owner", "send", group)

    def _group_row(self, name):
        while True:
            group = "g" + secrets.token_hex(5)
            if not self._db.execute("select 1 from groups where id=?", (group,)).fetchone():
                break
        self._db.execute("insert into groups (id, name, created) values (?,?,?)", (group, name, time.time()))
        return group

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

    # --- connecting a machine from the browser: no join code to carry ---------
    #
    # The machine asks and waits (connect_start, connect_poll). Its owner, signed in on the website, allows
    # it (connect_allow): the machine then gets a key in that person's group. The website never sees a key,
    # and the coordinator keeps only its hash, as for any key.
    #
    # Two ways to know the person allowing is the person at the machine. With a browser on the machine, Allow
    # sends a one-time proof to a port on that same computer (RFC 8252's loopback redirect), and the key is
    # given only for the proof: a link to this page sent to someone else gets its sender nothing. Without
    # one, the owner types the short code the machine shows.

    def connect_start(self, machine, system="", address="", port=None):
        """A new wait: (secret for the machine, short code for its owner). Both last CONNECT_S. With `port`,
        the approval returns to that port on the machine, and no key is given without it."""
        if not isinstance(machine, str) or not re.fullmatch(NAME, machine):
            raise ValueError("a machine's name is letters, digits, dots, dashes and underscores")
        if port is not None and (type(port) is not int or not 1024 <= port <= 65535):
            raise ValueError("a port is a number from 1024 to 65535")
        secret, now = secrets.token_urlsafe(32), time.time()
        with self._change():
            self._db.execute("delete from connects where created < ?", (now - CONNECT_S,))
            while True:
                code = "".join(secrets.choice(CODE_LETTERS) for _ in range(8))
                code = code[:4] + "-" + code[4:]
                if not self._db.execute("select 1 from connects where user_code=?", (code,)).fetchone():
                    break
            self._db.execute("insert into connects (hash, user_code, machine, os, created, address, port)"
                             " values (?,?,?,?,?,?,?)", (_hash(secret), code, machine, str(system or "")[:20], now,
                                                         str(address or "")[:64], port))
        return secret, code

    def _waiting(self, user_code):
        """The fresh wait with this code, however it was typed: kxqr7jmd, KXQR 7JMD, KXQR-7JMD."""
        letters = re.sub(r"[^A-Z0-9]", "", user_code.upper()) if isinstance(user_code, str) else ""
        rows = self._rows("select * from connects where user_code=? and created >= ?",
                          (letters[:4] + "-" + letters[4:], time.time() - CONNECT_S)) if len(letters) == 8 else []
        return rows[0] if rows else None

    def connect_lookup(self, user_code, account=None):
        """{"machine", "os", "created", "address", "allowed", "browser", "send"} of a machine waiting with
        this code, or None. The website shows where it asked from, so a person can tell a code someone else
        sent them, and what `account` allowing it would let it do: "send" is true if it could send work."""
        with self._lock:
            row = self._waiting(user_code)
            send = bool(row and account) and self._first_machine(account)
        return row and {"machine": row["machine"], "os": row["os"], "created": row["created"],
                        "address": row["address"], "allowed": row["account"] is not None,
                        "browser": row["port"] is not None, "send": send}

    def _first_machine(self, account):
        """Whether this person has no machine yet, nor one allowed and still on its way. Only that machine
        may send work from the start: a send key runs commands on all the others, so every later one only
        runs work until its owner says otherwise (account_may_send). Call with the lock held."""
        group = self.account_group(account)
        if group and self._db.execute("select 1 from keys where grp=? limit 1", (group,)).fetchone():
            return False
        return not self._db.execute("select 1 from connects where account=? and name is not null and created >= ?",
                                    (account, time.time() - CONNECT_S)).fetchone()

    @staticmethod
    def _account(account):
        if not isinstance(account, str) or not re.fullmatch(ACCOUNT, account):
            raise ValueError("an account is email:ADDRESS or github:ID")
        return account.lower() if account.startswith("email:") else account

    def account_group(self, account, make=False):
        """The group of this person's own machines; with make, made the first time they connect one."""
        account = self._account(account)
        with self._lock:
            row = self._db.execute("select grp from accounts where account=?", (account,)).fetchone()
            if row or not make:
                return row[0] if row else None
            with self._change():                           # the group and its account land together
                group = self._group_row("my-machines")     # no owner key: each machine gets a key of its own
                self._db.execute("insert into accounts (account, grp, created) values (?,?,?)",
                                 (account, group, time.time()))
            return group

    def connect_allow(self, user_code, account, label=None):
        """The person signed in as `account` allows the machine waiting with this code.
        Returns {"group", "name", "send"}: the name it will have in their group, and whether it may send
        work as well as run it (only an account's first machine). Raises ValueError if no machine
        waits with that code, or Full if their group has no room for another machine."""
        account = self._account(account)
        with self._lock:
            row = self._waiting(user_code)
            if not row or row["account"] is not None:
                raise ValueError("no machine is waiting with that code; it may have expired")
            group = self.account_group(account, make=True)
            promised = self._db.execute("select count(*) from connects where account=? and name is not null"
                                        " and created >= ?", (account, time.time() - CONNECT_S)).fetchone()[0]
            self._within(group, "machines", adding=1 + promised)
            name = self._free_name(group, row["machine"], account)
            send = self._first_machine(account)
            proof = secrets.token_urlsafe(32) if row["port"] is not None else None
            self._db.execute("update connects set account=?, name=?, label=?, proof=?, kind=? where hash=?",
                             (account, name, str(label or account)[:100], proof and _hash(proof),
                              "send" if send else "lend", row["hash"]))
        if proof:                                  # for the browser to take back to the machine
            return {"group": group, "name": name, "send": send, "port": row["port"], "proof": proof}
        return {"group": group, "name": name, "send": send}

    def _free_name(self, group, wanted, account=None):
        """`wanted`, or wanted-2, -3...: a name no machine of the group has, nor is promised while it waits."""
        taken = {local(r[0]) for r in self._db.execute("select name from keys where grp=?", (group,))}
        taken |= {r[0] for r in self._db.execute("select name from connects where account=? and name is not null"
                                                  " and created >= ?", (account, time.time() - CONNECT_S))}
        name, n = wanted, 1
        while name in taken:
            n += 1
            name = "%s-%d" % (wanted[:60], n)
        return name

    def connect_poll(self, secret, proof=None):
        """For the waiting machine: None if its wait is unknown or over, {"waiting": True} until it is
        allowed, then once {"group", "name", "account", "key", "send"}: the key is made here and shown only this
        once, and the account says whose group it joined. {"error"} if the group filled up meanwhile."""
        if not isinstance(secret, str):
            return None
        with self._lock:
            rows = self._rows("select * from connects where hash=? and created >= ?",
                              (_hash(secret), time.time() - CONNECT_S))
            if not rows:
                return None
            row = rows[0]
            if row["account"] is None:
                return {"waiting": True}
            if row["port"] is not None and not (isinstance(proof, str)
                                                and hmac.compare_digest(_hash(proof), row["proof"])):
                return {"waiting": True}           # allowed, but not yet shown by the machine it returned to
            group = self.account_group(row["account"])
            try:
                with self._change():                       # the key and the end of the wait land together
                    name = row["name"]
                    if name in {local(r[0]) for r in self._db.execute("select name from keys where grp=?",
                                                                      (group,))}:
                        name = self._free_name(group, name)   # another machine took the name meanwhile
                    kind = row["kind"] or "lend"      # allowed before there was a kind: the lesser one
                    key = self.add_key(name, kind, group)
                    self._db.execute("delete from connects where hash=?", (row["hash"],))
            except Full as e:
                self._db.execute("delete from connects where hash=?", (row["hash"],))
                return {"error": str(e)}
        return {"group": group, "name": name, "account": row["label"] or row["account"], "key": key,
                "send": kind == "send"}

    # --- sign-in codes the website emails ---------------------------------

    @staticmethod
    def _email(email):
        email = email.strip().lower() if isinstance(email, str) else ""
        if not re.fullmatch(EMAIL, email):
            raise ValueError("that does not look like an email address")
        return email

    @staticmethod
    def _code_mac(key, salt, code):
        # Keyed with the site key, which is not in pool.db: a copy of the database alone cannot
        # recover a live six-digit code (a plain hash of a million values would fall at once).
        key = hmac.new(key.encode(), b"sparepool email code", "sha256").digest()   # not the bearer key itself
        return hmac.new(key, (salt + code).encode(), "sha256").hexdigest()

    def email_code(self, email, key):
        """A new six-digit code for signing in as this address; any earlier one stops working.
        The website emails it; only a salted hash is kept here."""
        email = self._email(email)
        code = "%06d" % secrets.randbelow(10 ** 6)
        salt = secrets.token_hex(16)
        now = time.time()
        with self._change():
            self._db.execute("delete from email_codes where created < ?", (now - EMAIL_CODE_S,))
            self._db.execute("insert or replace into email_codes (email, salt, hash, tries, created)"
                             " values (?,?,?,0,?)", (email, salt, self._code_mac(key, salt, code), now))
        return code

    def email_check(self, email, code, key):
        """"ok" once (the code is then gone), "wrong", or "gone": no fresh code, or its tries are used up.
        Every guess is counted: the read and the write of the tries are one step under the lock."""
        email = self._email(email)
        code = re.sub(r"\D", "", code) if isinstance(code, str) else ""
        with self._change():
            row = self._db.execute("select salt, hash, tries from email_codes where email=? and created >= ?",
                                   (email, time.time() - EMAIL_CODE_S)).fetchone()
            if not row:
                return "gone"
            if hmac.compare_digest(self._code_mac(key, row[0], code), row[1]):
                self._db.execute("delete from email_codes where email=?", (email,))
                return "ok"
            if row[2] + 1 >= EMAIL_TRIES:
                self._db.execute("delete from email_codes where email=?", (email,))
                return "gone"
            self._db.execute("update email_codes set tries = tries + 1 where email=?", (email,))
            return "wrong"

    def account_forget(self, account, name):
        """The website removes one of this person's machines: as `sparepool forget` does."""
        group = self.account_group(account)
        if not group:
            raise ValueError("no such machine")
        return self.forget(_name(name), group)

    def has_account(self, group):
        """Whether a signed-in person owns this group, as against whoever holds its owner key."""
        with self._lock:
            return bool(self._db.execute("select 1 from accounts where grp=?", (group,)).fetchone())

    def account_may_send(self, account, name, send):
        """The website lets one of this person's machines send work, or stops it. Its key stays the same."""
        if not isinstance(send, bool):
            raise ValueError("say whether it may send: send is true or false")
        group = self.account_group(account)
        with self._lock:
            if not group or not self._db.execute("update keys set kind=? where name=?",
                                                 ("send" if send else "lend", qualify(group, _name(name)))).rowcount:
                raise ValueError("no such machine")
        return {"name": name, "send": send}

    def account_machines(self, account):
        """{"group", "machines"} for the website's list of this person's machines; no keys."""
        group = self.account_group(account)
        machines = self.keys(group) if group else []
        if group:
            with self._lock:
                offers = {local(r["name"]): json.loads(r["offer"] or "null") for r in self._rows(
                    "select name, offer from agents where grp=?", (group,))}
                working = {local(r["agent"]): r["n"] for r in self._rows(
                    "select agent, count(*) n from pieces where grp=? and state='running' group by agent", (group,))}
            for m in machines:
                m["held"] = str((offers.get(m["name"]) or {}).get("held") or "")[:200]
                m["working"] = working.get(m["name"], 0)
        return {"group": group, "machines": machines}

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
            holding = self._db.execute("select count(*) from pieces where (agent=? or copy_agent=?)"
                                       " and state='running'", (name, name)).fetchone()[0]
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
                " where (p.agent=? or p.copy_agent=?) and p.state='running' and j.bundle=? limit 1",
                (agent, agent, sha)))

    # --- jobs and pieces -----------------------------------------------

    def add_job(self, name, pieces, bundle=None, setup=None, group=HOME, retries=0, about=None):
        """`pieces` is a list of {"cmd", and optionally "cwd", "need_gb", "need_cores", "est_s", "limit_s",
        "os" (the system it must run on), "full_speed" (true: only where the owner is away), "direct" (true: the
        sender asks for it to run on the machine itself, outside a sandbox), "want" (policy.WANTS), "timed" (true:
        est_s was measured, as the pytest adapter's times are)}.

        `retries`: how many more times a piece that fails is run, each time on a machine it has not
        failed on yet. A piece that fails and then passes ends "flaky", not "ok".

        A piece that does not say where it may run (policy.says_where) ends at once, with the reason as its
        note. Refusing the job would say nothing: a sparepool that old shows its user the status alone.
        """
        if bundle and group != HOME and not self.has_pack(bundle, group):
            raise ValueError("this group has not sent the pack %s" % bundle)
        if setup and any(p.get("vm") for p in pieces):
            raise ValueError("a setup runs on the Mac itself: for VM pieces, put it in front of each command")
        if not isinstance(retries, int) or isinstance(retries, bool) or not 0 <= retries <= MAX_RETRIES:
            raise ValueError("retries is a whole number from 0 to %d" % MAX_RETRIES)
        if about is not None and not (isinstance(about, dict) and len(json.dumps(about)) <= 4096):
            raise ValueError("what a job is about is a small JSON object")
        job = uuid.uuid4().hex[:8]
        rows = [("%s-%d" % (job, i), job, i, p["cmd"], p.get("cwd"),
                 float(p.get("need_gb", 1)), int(p.get("need_cores", 1)), float(p.get("est_s", 60)),
                 float(p["limit_s"]) if p.get("limit_s") else None,
                 p.get("os") or None, 1 if p.get("full_speed") else 0, _vm_text(p.get("vm")),
                 1 if p.get("timed") else 0, group, 1 if p.get("direct") else 0, policy.want_text(p.get("want")))
                + (("waiting", None) if policy.says_where(p) else ("failed", TOO_OLD))
                for i, p in enumerate(pieces)]
        with self._change():
            ready = self.ready()
            self._within(group, "jobs_per_hour")
            self._within(group, "waiting", len(rows))
            self._db.execute("insert into jobs (id, name, created, bundle, setup, retries, grp, about)"
                             " values (?,?,?,?,?,?,?,?)", (job, name, time.time(), bundle, setup, retries, group,
                                                           json.dumps(about) if about else None))
            self._db.executemany(
                "insert into pieces (id, job, idx, cmd, cwd, need_gb, need_cores, est_s, limit_s, os,"
                " full_speed, vm, est_known, grp, direct, want, state, note)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            added = self._rows("select %s from pieces where job=? and state='waiting' order by rowid"
                               % ReadyQueue.COLUMNS, (job,))
        for row in added:
            ready.add(row)
        return job

    # --- runs of a piece: where each ran and how it ended -----------------

    def _attempt(self, piece, agent, outcome, now, copy=False, exit_code=None, seconds=None, note="",
                 output=None):
        """Write down one run of a piece. Call inside a change."""
        n = self._db.execute("select count(*) from attempts where piece=?", (piece["id"],)).fetchone()[0] + 1
        self._db.execute(
            "insert into attempts (piece, n, agent, outcome, exit_code, seconds, note, output, copy, ended)"
            " values (?,?,?,?,?,?,?,?,?,?)",
            (piece["id"], n, agent, outcome, exit_code, seconds, note or None, output or None, 1 if copy else 0, now))

    @staticmethod
    def _avoiding(piece, agent):
        """The piece's list of machines to give it to last, with this one added (JSON text)."""
        return json.dumps(sorted(set(json.loads(piece["avoid"] or "[]")) | {agent}))

    def _promote(self, piece_id, sets="", args=()):
        """The second run of a piece becomes its only run. Call inside a change."""
        self._db.execute("update pieces set agent=copy_agent, lease_until=copy_lease, started=copy_started,"
                         " copy_agent=null, copy_lease=null, copy_started=null%s where id=?" % sets,
                         list(args) + [piece_id])

    def _reclaim(self, now, ready):
        """Runs whose machine went silent end. The piece goes on with its other run if it has one, else back in
        the queue; either way the silent machine is given it last. Call inside a change."""
        for p in self._rows("select * from pieces where state='running' and copy_agent is not null"
                            " and copy_lease < ?", (now,)):
            self._attempt(p, p["copy_agent"], "lost", now, copy=True, seconds=now - (p["copy_started"] or now))
            self._drop_results(p["id"], p["copy_agent"])
            self._db.execute("update pieces set copy_agent=null, copy_lease=null, copy_started=null, lost=lost+1,"
                             " avoid=? where id=?", (self._avoiding(p, p["copy_agent"]), p["id"]))
        for p in self._rows("select rowid, * from pieces where state='running' and lease_until < ?", (now,)):
            self._attempt(p, p["agent"], "lost", now, seconds=now - (p["started"] or now))
            self._drop_results(p["id"], p["agent"])
            avoid = self._avoiding(p, p["agent"])
            if p["copy_agent"]:
                self._promote(p["id"], ", lost=lost+1, avoid=?", (avoid,))
            elif not policy.says_where(p):                    # no machine would ever take it again
                self._db.execute("update pieces set state='failed', started=null, lost=lost+1, note=? where id=?",
                                 (TOO_OLD, p["id"]))
            else:
                self._db.execute("update pieces set state='waiting', agent=null, started=null, lost=lost+1, avoid=?"
                                 " where id=?", (avoid, p["id"]))
                ready.add(dict(p, avoid=avoid))

    # --- which machine runs what ---------------------------------------

    def _live(self, group, now):
        """The group's machines that are here: they asked for work lately, or are running something."""
        return self._rows(
            "select * from agents a where a.grp=? and (a.seen > ?"
            " or exists (select 1 from pieces p where p.agent=a.name and p.state='running')"
            " or exists (select 1 from pieces p where p.copy_agent=a.name and p.state='running'))",
            (group, now - 2 * self.lease_s))

    @staticmethod
    def _could_take(piece, machine_row, later=False):
        """policy.could_ever, of a machine as the file keeps it."""
        return policy.could_ever(piece, json.loads(machine_row["offer"] or "null") or {},
                                 json.loads(machine_row["machine"] or "null") or {}, later)

    def _others(self, piece, but, now, live=None, resting=False):
        """Is there a machine here, other than those in `but`, that could run this piece? With resting=True,
        also one that could later: a resting machine, or one whose owner is not away now. Call inside a change."""
        for other in live if live is not None else self._live(piece["grp"] or HOME, now):
            if not policy.for_machine(piece, local(other["name"])):
                continue
            if other["name"] in but or (not resting and (other["rest_until"] or 0) > now):
                continue
            if self._db.execute("select 1 from unsuitable where agent=? and job=?",
                                (other["name"], piece["job"])).fetchone():
                continue
            if self._could_take(piece, other, later=resting):
                return True
        return False

    def _held_back(self, piece, agent, now, cache):
        """Is this piece kept from this machine? Only when it failed or went silent here, and another
        machine could take it. Call inside a change."""
        if not piece.get("avoid"):
            return False
        avoid = json.loads(piece["avoid"])
        if agent not in avoid:
            return False
        back = self._db.execute("select max(ended) from attempts where piece=?", (piece["id"],)).fetchone()[0]
        if back is not None and now - back > self.avoid_wait_s:
            return False                                  # nobody else took it in time: this machine may
        if "live" not in cache:
            cache["live"] = self._live(piece["grp"] or HOME, now)
        return self._others(piece, set(avoid), now, cache["live"])

    def _choose(self, agent, offer, machine, group, now, ready):
        """The piece for this machine: a waiting one, else a second run of a slow one. Call inside a change."""
        mine = self._rows("select rest_until from agents where name=?", (agent,))
        if mine and (mine[0]["rest_until"] or 0) > now:
            return None                                   # resting after too many failures in a row
        barred = {r["job"] for r in self._rows("select job from unsuitable where agent=?", (agent,))}
        cache = {}
        tops = [t for t in ready.tops(group) if t["job"] not in barred and policy.for_machine(t, local(agent))
                and not self._held_back(t, agent, now, cache)]
        piece = policy.choose(tops, offer, machine)
        if piece:
            self._db.execute("update pieces set state='running', agent=?, lease_until=?, started=? where id=?",
                             (agent, now + self.lease_s, now, piece["id"]))
            ready.take(piece)
            return piece
        return self._second_run(agent, offer, machine, group, now, barred)

    def _expected(self, piece, medians):
        """How long a piece should take: its measured time, else the median of its job's finished pieces."""
        if piece["est_known"]:
            return piece["est_s"]
        job = piece["job"]
        if job not in medians:
            times = sorted(r[0] for r in self._db.execute(
                "select seconds from pieces where job=? and state in ('ok', 'flaky') and seconds is not null", (job,)))
            medians[job] = times[len(times) // 2] if len(times) >= max(1, self.min_done) else None
        return medians[job]

    def _second_run(self, agent, offer, machine, group, now, barred):
        """A copy of the slowest overdue piece, for a machine that would otherwise get nothing.

        Only for a job with nothing left waiting, so a copy never takes a machine from work not yet
        started. The first of the two runs to finish ends the piece. Call inside a change.
        """
        rows = self._rows(
            "select p.*, j.setup from pieces p join jobs j on j.id = p.job where p.grp=? and p.state='running'"
            " and p.want is null and p.copy_agent is null and p.agent != ? and p.started is not null and not exists"
            " (select 1 from pieces w where w.job = p.job and w.state='waiting')", (group, agent))
        best, medians = None, {}
        for p in rows:
            if p["job"] in barred or agent in json.loads(p["avoid"] or "[]"):
                continue
            expected = self._expected(p, medians)
            if expected is None:
                continue
            ran = now - p["started"]
            if ran < max(self.slow_factor * expected, expected + self.slow_min_s):
                continue
            if policy.suits(p, offer, machine) and (best is None or ran / max(expected, 1.0) > best[0]):
                best = (ran / max(expected, 1.0), p)
        if not best:
            return None
        self._db.execute("update pieces set copy_agent=?, copy_lease=?, copy_started=?, copies=copies+1 where id=?",
                         (agent, now + self.lease_s, now, best[1]["id"]))
        return best[1]

    def pull(self, agent, offer, machine=None, take=True, group=HOME):
        """An agent says what room it has; it gets the piece the placement rule picks, or None.

        `agent` is the name as stored (see qualify); it is shown only `group`'s pieces.
        With take=False the machine is only watching: it is recorded, and given nothing.
        """
        now = time.time()
        piece = None
        with self._change():
            ready = self.ready()
            self._reclaim(now, ready)
            self._db.execute(
                "insert into agents (name, seen, offer, machine, grp) values (?,?,?,?,?) on conflict(name) do update"
                " set seen=excluded.seen, offer=excluded.offer, machine=coalesce(excluded.machine, agents.machine)",
                (agent, now, json.dumps(offer), json.dumps(machine) if machine else None, group))
            if take:
                if machine is None:            # an agent that has said what it is before, but not this time
                    known = self._rows("select machine from agents where name=?", (agent,))
                    machine = json.loads(known[0]["machine"] or "null") if known else None
                piece = self._choose(agent, offer, machine or {}, group, now, ready)
        if not piece:
            return None
        with self._lock:
            row = self._rows("select p.*, j.bundle, j.setup from pieces p join jobs j on j.id = p.job"
                             " where p.id=?", (piece["id"],))[0]
        if row["copy_agent"] == agent:
            row.update(agent=agent, copy=True)        # a second run: the machine runs it like any other piece
        for field in ("avoid", "copy_agent", "copy_lease", "copy_started"):
            row.pop(field)                            # other machines' names are none of this one's business
        return row

    def beat(self, agent, piece_id):
        """An agent says a piece is still running. False means it is no longer that agent's."""
        with self._change():
            until = time.time() + self.lease_s
            done = self._db.execute("update pieces set lease_until=? where id=? and agent=? and state='running'",
                                    (until, piece_id, agent)).rowcount
            done += self._db.execute("update pieces set copy_lease=? where id=? and copy_agent=? and state='running'",
                                     (until, piece_id, agent)).rowcount
        return done == 1

    def beat_many(self, agent, piece_ids):
        """One heartbeat for all of a machine's pieces. Returns the ids that are still that machine's."""
        if not isinstance(piece_ids, list) or not all(isinstance(i, str) for i in piece_ids):
            raise TypeError("pieces must be a list of piece ids")
        if not piece_ids:
            return []
        marks = ",".join("?" * len(piece_ids))
        with self._change():
            until = time.time() + self.lease_s
            self._db.execute("update pieces set lease_until=? where agent=? and state='running' and id in (%s)"
                             % marks, [until, agent] + piece_ids)
            self._db.execute("update pieces set copy_lease=? where copy_agent=? and state='running' and id in (%s)"
                             % marks, [until, agent] + piece_ids)
            mine = self._rows("select id from pieces where (agent=? or copy_agent=?) and state='running'"
                              " and id in (%s)" % marks, [agent, agent] + piece_ids)
        return [r["id"] for r in mine]

    def _note_streak(self, agent, piece_id, failed, began, now, group):
        """Count a machine's failures in a row. Enough of them, on different pieces, while other machines
        passed theirs, and it rests: no new work for rest_s. Call inside a change."""
        rows = self._rows("select failing, failing_since from agents where name=?", (agent,))
        if not rows:
            return
        if not failed:
            if rows[0]["failing"]:
                self._db.execute("update agents set failing=null, failing_since=null where name=?", (agent,))
            return
        failing = json.loads(rows[0]["failing"] or "[]")
        if piece_id in failing:
            return
        failing.append(piece_id)
        since = rows[0]["failing_since"] or began
        if len(failing) >= self.bad_streak and self._db.execute(
                "select 1 from attempts a join pieces p on p.id = a.piece where a.ended >= ? and a.outcome='ok'"
                " and a.agent != ? and p.grp=? limit 1", (since, agent, group)).fetchone() and any(
                o["name"] != agent and (o["rest_until"] or 0) <= now
                and not (json.loads(o["offer"] or "null") or {}).get("held") for o in self._live(group, now)):
            # Others passed meanwhile, and another machine is here to take the work: never the last one.
            why = "%d pieces in a row failed here (%s) while other machines passed theirs" % (
                len(failing), ", ".join(failing[-self.bad_streak:]))
            self._db.execute("update agents set rest_until=?, rest_why=?, failing=null, failing_since=null"
                             " where name=?", (now + self.rest_s, why, agent))
        else:
            self._db.execute("update agents set failing=?, failing_since=? where name=?",
                             (json.dumps(failing), since, agent))

    def finish(self, agent, piece_id, outcome, exit_code=None, seconds=None, output="", note="", peak_gb=None,
               results=None):
        """A machine ends its run of a piece. outcome is one of:
          ok           it passed
          failed       it failed: run it again on another machine while the job's retries last
          cut_off      the machine took its room back: run it again, anywhere
          unsuitable   the machine could not set the job's project up: it gets none of the job's pieces,
                       and they go to other machines (when there is none, they fail with its reason)

        A piece that passes after failing ends "flaky". When a piece has two runs (see _second_run), the
        first to end it wins; the other machine hears at its next heartbeat that the piece is no longer its.
        `results` is what the machine says it sent; the scheduler counts what it kept itself.
        """
        if outcome not in ("ok", "failed", "cut_off", "unsuitable"):
            raise ValueError("an outcome is ok, failed, cut_off or unsuitable")
        now = time.time()
        with self._change():
            rows = self._rows("select p.rowid, p.*, j.retries, j.setup from pieces p join jobs j on j.id = p.job"
                              " where p.id=? and p.state='running' and (p.agent=? or p.copy_agent=?)",
                              (piece_id, agent, agent))
            if not rows:
                return False
            p = rows[0]
            copy = p["copy_agent"] == agent
            other = p["agent"] if copy else p["copy_agent"]
            began = (p["copy_started"] if copy else p["started"]) or now
            if outcome in ("ok", "failed"):
                self._note_streak(agent, piece_id, outcome == "failed", began, now, p["grp"] or HOME)
            failures, avoid, final, stuck = p["failures"], p["avoid"], outcome, False
            if outcome == "unsuitable":
                self._db.execute("insert or replace into unsuitable values (?,?,?,?)", (agent, p["job"], note, now))
                stuck = not other and not self._others(p, {agent}, now, resting=True)
                again = not stuck
                if stuck:
                    final, note = "failed", "no machine here could set the project up; on %s: %s" % (local(agent), note)
            elif outcome == "cut_off":
                again = bool(other) or p["cut_offs"] < self.max_cut_offs
                if not again:
                    final, note = "failed", "cut off %d times; no Mac kept room for it" % (p["cut_offs"] + 1)
            elif outcome == "failed":
                failures, avoid = failures + 1, self._avoiding(p, agent)
                again = bool(other) or failures <= p["retries"]   # with another run going, that one decides
            else:
                again = False
            if again and not other and not policy.says_where(p):   # no machine would ever take it again
                again = False
                if outcome != "failed":
                    final, note = "failed", TOO_OLD
            cut = 1 if outcome == "cut_off" and not copy else 0   # a second run's cut-offs are not the piece's
            if outcome == "cut_off" and copy:
                avoid = self._avoiding(p, agent)                  # and that machine gets no second run again soon
            self._attempt(p, agent, outcome, now, copy, exit_code, seconds, note, output if again else None)
            if again:
                self._drop_results(piece_id, agent)
                sets, args = ", failures=?, avoid=?, cut_offs=cut_offs+?", (failures, avoid, cut)
                if copy:                                      # the piece's first run carries on alone
                    self._db.execute("update pieces set copy_agent=null, copy_lease=null, copy_started=null%s"
                                     " where id=?" % sets, list(args) + [piece_id])
                elif other:                                   # its second run carries on alone
                    self._promote(piece_id, sets, args)
                else:
                    self._db.execute("update pieces set state='waiting', agent=null, started=null%s where id=?"
                                     % sets, list(args) + [piece_id])
                    self.ready().add(dict(p, avoid=avoid))
                return True
            if other:                                         # this run ended the piece: the other one stops
                other_began = (p["started"] if copy else p["copy_started"]) or now
                self._attempt(p, other, "stopped", now, not copy, seconds=now - other_began,
                              note="another machine finished it first")
                self._drop_results(piece_id, other)
            state = "failed" if final != "ok" else "flaky" if failures else "ok"
            self._db.execute(
                "update pieces set state=?, agent=?, exit_code=?, seconds=?, peak_gb=?, output=?, note=?, results=?,"
                " failures=?, avoid=?, cut_offs=cut_offs+?, copy_agent=null, copy_lease=null, copy_started=null"
                " where id=?", (state, agent, exit_code, seconds, peak_gb, output, note,
                                self._keep_results(piece_id, agent), failures, avoid, cut, piece_id))
            if stuck:                                         # and so do the job's other waiting pieces
                self._db.execute("update pieces set state='failed', note=? where job=? and state='waiting'",
                                 (note, p["job"]))
                self._ready = None                            # rebuilt from the file at its next use
            return True

    # --- results: what a piece wrote to $SPAREPOOL_OUT ----------------------

    def result_path(self, piece_id):
        """Where a piece's results are kept, or None if results are not kept or the id is not one."""
        if not self.results or not re.fullmatch(r"[0-9a-f]{8}-[0-9]{1,7}", piece_id or ""):
            return None
        return os.path.join(self.results, piece_id + ".tar.gz")

    def pending_result_path(self, piece_id, agent):
        """Where one machine's results for a piece wait until its run ends the piece (see finish).

        A piece may have two runs at once; each machine's results wait apart, and only the winner's are kept.
        """
        final = self.result_path(piece_id)
        if not final or not agent:
            return None
        return "%s.%s.part" % (final[:-len(".tar.gz")], hashlib.sha256(agent.encode()).hexdigest()[:12])

    def _keep_results(self, piece_id, agent):
        """The winning run's results become the piece's. Returns their size, or None if it sent none."""
        pending = self.pending_result_path(piece_id, agent)
        if not pending or not os.path.exists(pending):
            return None
        os.replace(pending, self.result_path(piece_id))
        return os.path.getsize(self.result_path(piece_id))

    def _drop_results(self, piece_id, agent):
        """A run that did not end the piece: its results are not kept."""
        pending = self.pending_result_path(piece_id, agent)
        if pending and os.path.exists(pending):
            try:
                os.unlink(pending)
            except OSError:
                pass

    def runs(self, agent, piece_id):
        """Is this machine running this piece now? Only then may it send the piece's results."""
        with self._lock:
            return bool(self._db.execute("select 1 from pieces where id=? and (agent=? or copy_agent=?)"
                                         " and state='running'", (piece_id, agent, agent)).fetchone())

    def holder(self, piece_id):
        """The one machine running this piece, or None when none is or two are (a second run)."""
        with self._lock:
            row = self._db.execute("select agent, copy_agent from pieces where id=? and state='running'",
                                   (piece_id,)).fetchone()
        return row[0] if row and not row[1] else None

    def results_bytes(self, group):
        """Bytes of results this group's pieces sent back in the last week (what the scheduler still keeps),
        those still waiting for their run to end the piece included."""
        with self._lock:
            row = self._db.execute("select coalesce(sum(p.results), 0) from pieces p join jobs j on j.id = p.job"
                                   " where p.grp=? and j.created > ?", (group, time.time() - 7 * 86400)).fetchone()
            running = self._rows("select id, agent, copy_agent from pieces where grp=? and state='running'", (group,))
        waiting = 0
        for r in running:
            for agent in (r["agent"], r["copy_agent"]):
                path = self.pending_result_path(r["id"], agent)
                if path and os.path.exists(path):
                    waiting += os.path.getsize(path)
        return row[0] + waiting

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
            runs = self._rows("select a.* from attempts a join pieces p on p.id = a.piece where p.job=?"
                              " order by a.piece, a.n", (job_id,))
        by_piece = {}
        for r in runs:
            r["agent"] = local(r["agent"])
            by_piece.setdefault(r.pop("piece"), []).append(r)
        counts = {}
        for p in pieces:
            p["agent"], p["copy_agent"] = local(p["agent"]), local(p["copy_agent"])
            p["avoid"] = [local(a) for a in json.loads(p["avoid"] or "[]")]
            p["attempts"] = by_piece.get(p["id"], [])     # every run so far: where, and how it ended
            counts[p["state"]] = counts.get(p["state"], 0) + 1
        return dict(jobs[0], pieces=pieces, counts=counts, done=all(p["state"] in DONE for p in pieces))

    # --- the queue of tests ---------------------------------------------

    def queue(self, group=HOME, done_s=86400):
        """The group's jobs that wait or run, oldest first, and those that ended lately, newest first. A job's
        pieces come with what says where they may run; of a large job, only some of them."""
        now = time.time()
        with self._change():
            self._reclaim(now, self.ready())
        with self._lock:
            going = self._rows("select * from jobs j where grp=? and exists (select 1 from pieces p where p.job=j.id"
                               " and p.state in ('waiting', 'running')) order by created", (group,))
            ended = self._rows("select * from jobs j where grp=? and created > ? and not exists (select 1 from pieces p"
                               " where p.job=j.id and p.state in ('waiting', 'running'))", (group, now - 7 * 86400))
            for j in going + ended:
                j["about"] = json.loads(j["about"] or "null")
                j["counts"] = {r["state"]: r["n"] for r in self._rows(
                    "select state, count(*) n from pieces where job=? group by state", (j["id"],))}
                j["ended"] = self._rows("select max(a.ended) t from attempts a join pieces p on p.id = a.piece"
                                        " where p.job=?", (j["id"],))[0]["t"] or j["created"]
                j["pieces"] = self._rows(
                    "select id, state, agent, started, est_s, seconds, exit_code, note, os, vm, direct, full_speed,"
                    " need_gb, need_cores, want, job, substr(output, -2000) output from pieces where job=?"
                    " order by state in ('waiting', 'running') desc, state='failed' desc, idx limit 20", (j["id"],))
                for p in j["pieces"]:
                    p["agent"] = local(p["agent"])
        ended = [j for j in ended if j["ended"] > now - done_s]
        return {"going": going, "ended": sorted(ended, key=lambda j: -j["ended"])[:20], "now": now}

    def move_first(self, job, group=HOME):
        """Put a job's waiting pieces at the front of the queue. Returns how many."""
        with self._change():
            waiting = self._rows("select id, want from pieces where job=? and grp=? and state='waiting'", (job, group))
            most = max([policy.wants(r).get("first", 0) for r in self._rows(
                "select distinct want from pieces where grp=? and state='waiting'", (group,))] or [0])
            for p in waiting:
                self._db.execute("update pieces set want=? where id=?",
                                 (policy.want_text(dict(policy.wants(p), first=most + 1)), p["id"]))
            self._ready = None                                # rebuilt from the file, in its new order
        return len(waiting)

    def take_out(self, job, group=HOME):
        """End a job's pieces that wait or run; a machine running one hears so at its next heartbeat.
        Returns how many."""
        now = time.time()
        with self._change():
            going = self._rows("select * from pieces where job=? and grp=? and state in ('waiting', 'running')",
                               (job, group))
            for p in going:
                for agent, began, copy in ((p["agent"], p["started"], False), (p["copy_agent"], p["copy_started"], True)):
                    if p["state"] == "running" and agent:
                        self._attempt(p, agent, "stopped", now, copy, seconds=now - (began or now),
                                      note=policy.TAKEN_OUT)
                        self._drop_results(p["id"], agent)
                self._db.execute("update pieces set state='failed', note=?, copy_agent=null,"
                                 " copy_lease=null, copy_started=null where id=?", (policy.TAKEN_OUT, p["id"]))
            self._ready = None
        return len(going)

    def keep_tests(self, project, spec, group=HOME):
        """Keep a project's tests, so any machine of the group that may send work can queue them by name."""
        if not re.fullmatch(NAME, project or ""):
            raise ValueError("a project's name is letters, digits, dots, dashes and underscores")
        if not isinstance(spec, dict) or len(json.dumps(spec)) > 2**18:
            raise ValueError("a project's tests are one JSON object, of at most 256 KB")
        with self._change():
            if len(set(self.tests(group)) | {project}) > 100:
                raise Full("a group may keep the tests of 100 projects")
            self._db.execute("insert or replace into tests values (?,?,?,?)",
                             (group, project, json.dumps(spec), time.time()))

    def tests(self, group=HOME):
        """{project: its tests}, as keep_tests got them."""
        with self._lock:
            return {r["project"]: json.loads(r["spec"]) for r in
                    self._rows("select project, spec from tests where grp=? order by project", (group,))}

    def status(self, group=HOME):
        """One group's machines, how many of its pieces are in each state, and its latest jobs."""
        now = time.time()
        with self._change():
            self._reclaim(now, self.ready())
        with self._lock:
            agents = self._rows("select * from agents where grp=? order by name", (group,))
            unsuitable = self._rows("select u.agent, u.job, u.why, u.at from unsuitable u join jobs j on j.id = u.job"
                                    " where j.grp=? and j.created > ? order by u.at", (group, now - 7 * 86400))
            counts = self._rows("select state, count(*) n from pieces where grp=? group by state", (group,))
            jobs = self._rows("select id, name, created from jobs where grp=? order by created desc limit 20",
                              (group,))
            by_job = {j["id"]: j for j in jobs}
            for j in jobs:
                j.update(counts={}, machines=0, running_on=0, ended=None)
            these = "in (%s)" % ",".join("?" * len(jobs))
            for r in self._rows("select job, state, count(*) n from pieces where job %s group by job, state" % these,
                                list(by_job)):
                by_job[r["job"]]["counts"][r["state"]] = r["n"]
            for r in self._rows("select p.job, count(distinct a.agent) n, max(a.ended) ended from attempts a"
                                " join pieces p on p.id = a.piece where p.job %s group by p.job" % these, list(by_job)):
                by_job[r["job"]].update(machines=r["n"], ended=r["ended"])
            for r in self._rows("select job, count(distinct agent) n from pieces where state='running' and job %s"
                                " group by job" % these, list(by_job)):
                by_job[r["job"]]["running_on"] = r["n"]
            working = {r["agent"]: r["n"] for r in self._rows(
                "select agent, count(*) n from pieces where grp=? and state='running' group by agent", (group,))}
        day_ago = time.time() - 86400
        for a in agents:
            a["offer"] = json.loads(a["offer"] or "null")
            a["machine"] = json.loads(a["machine"] or "null")
            a["day"] = readings.summary(self.readings(a["name"], day_ago))
            # Why it gets no work now: resting after failures in a row, and the jobs it could not set up.
            a["resting"] = {"until": a["rest_until"], "why": a["rest_why"]} if (a["rest_until"] or 0) > now else None
            a["unsuitable"] = [{"job": u["job"], "why": u["why"]} for u in unsuitable if u["agent"] == a["name"]]
            a["failing"] = len(json.loads(a["failing"] or "[]"))     # pieces failed here in a row, so far
            a["working"] = working.get(a["name"], 0)                 # pieces it is running now
            a["name"] = local(a["name"])
            for field in ("grp", "rest_until", "rest_why", "failing_since"):
                del a[field]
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
    store.ready()                        # what could never run ends now, not when the first machine asks for work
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
%s
<p><a href="https://github.com/OptiFlume/sparepool">sparepool on GitHub</a> (open source, Apache 2.0).
Made by <a href="https://optiflume.ai/?utm_source=sparepool&amp;utm_medium=coordinator">OptiFlume</a>.</p>
</body></html>
"""
RUN_YOUR_OWN = "https://github.com/OptiFlume/sparepool#run-your-own-scheduler"
CLOSED = "this coordinator takes no new groups; keep one on a machine of your own instead: " + RUN_YOUR_OWN
CLOSED_PAGE = PAGE % ('<p>This one takes no new groups. <a href="%s">Keep one on a machine of your own</a>.</p>' % RUN_YOUR_OWN)
PAGE = PAGE % """<p>Start a group of your own machines:</p>
<p><code>curl -fsSL https://raw.githubusercontent.com/OptiFlume/sparepool/main/install.py | python3 -</code><br>
then <code>sparepool create our-macs --at &lt;this address&gt;</code></p>"""


class Hosted:
    """A coordinator open to anyone: the limits that keep one group, or one address, from taking it over."""

    def __init__(self, groups_per_hour=3, requests_per_s=20.0, burst=200, pack_mb=500, behind_proxy=False,
                 results_mb=2048, site_token=None, connect_url="https://sparepool.dev/connect", connects_per_hour=20,
                 codes_per_email=5, codes_per_address=20, guesses_per_address=60, lookups_per_account=60,
                 closed=False):
        self.closed = closed                        # no new groups: those it has carry on, and may add machines
        # The website's own key: it may ask who waits with a code, allow a machine for the person signed in
        # there, and list that person's machines. It never sees a machine's key. None: no website.
        self.site_token = site_token
        self.connect_url = connect_url              # where a waiting machine sends its owner
        self.machines_url = connect_url.rsplit("/", 1)[0] + "/machines"   # and where they say what it may do
        self.connects_per_hour = connects_per_hour  # machines from one address starting to wait, in an hour
        self._connects = {}
        # Sign-in codes the website asks for, per address emailed and per network address, an hour;
        # and code guesses per network address, an hour (each code also dies after EMAIL_TRIES).
        self.codes_per_email, self.codes_per_address = codes_per_email, codes_per_address
        self.guesses_per_address = guesses_per_address
        self.lookups_per_account = lookups_per_account   # machine codes one signed-in person looks up, an hour
        self._windows, self._swept = {}, 0.0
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

    def _within(self, limits, now, seconds=3600):
        """One more of each (key, limit) in the last `seconds`, or False, counting none, if any is at its
        limit. The event loop is one thread: no race. Stale keys are swept at most once a minute, and
        past 50000 keys the oldest go, so a flood of new addresses costs neither time nor memory; but never
        an inbox's count of codes ("mail:"), the limit sign-in rests on. Each of those cost a sent email,
        so there are few, and a flood of other keys must not be able to reset one."""
        if now - self._swept > 60 and len(self._windows) > 5000:
            self._swept = now
            self._windows = {k: ts for k, ts in self._windows.items() if ts and now - ts[-1] < seconds}
            if len(self._windows) > 50000:
                kept = {k: ts for k, ts in self._windows.items() if k.startswith("mail:")}
                rest = sorted((kv for kv in self._windows.items() if not kv[0].startswith("mail:")),
                              key=lambda kv: kv[1][-1])[-25000:]
                self._windows = {**dict(rest), **kept}
        recents = []
        for key, limit in limits:
            recent = [t for t in self._windows.get(key, []) if now - t < seconds]
            if len(recent) >= limit:
                return False
            recents.append((key, recent))
        for key, recent in recents:
            self._windows[key] = recent + [now]
        return True

    def may_email(self, email, address, now):
        return self._within([("mail:" + email, self.codes_per_email),
                             ("mail-from:" + address, self.codes_per_address)], now)

    def may_guess(self, address, now):
        return self._within([("guess:" + address, self.guesses_per_address)], now)

    def may_look(self, account, now):
        return isinstance(account, str) and self._within([("look:" + account, self.lookups_per_account)], now)

    def may_connect(self, address, now):
        recent = [t for t in self._connects.get(address, []) if now - t < 3600]
        if len(self._connects) > 10000:
            self._connects = {a: ts for a, ts in self._connects.items() if ts and now - ts[-1] < 3600}
        self._connects[address] = recent
        if len(recent) >= self.connects_per_hour:
            return False
        recent.append(now)
        return True

    def may_ask(self, key_name, now):
        """One more request from this key, or False if it is asking faster than its share."""
        if len(self._buckets) > 20000:                    # keyed by address too: drop the ones gone quiet
            self._buckets = {k: v for k, v in self._buckets.items() if now - v[1] < 60}
        level, then = self._buckets.get(key_name, (self.burst, now))
        level = min(self.burst, level + (now - then) * self.requests_per_s)
        if level < 1:
            self._buckets[key_name] = (level, now)
            return False
        self._buckets[key_name] = (level - 1, now)
        return True


ACTIONS = {("GET", "/status"): "status", ("POST", "/jobs"): "submit", ("POST", "/pull"): "pull",
           ("POST", "/beat"): "beat", ("POST", "/beats"): "beat", ("POST", "/done"): "done",
           ("GET", "/keys"): "keys", ("POST", "/keys"): "invite", ("POST", "/forget"): "forget",
           ("GET", "/queue"): "queue", ("POST", "/queue"): "change_queue",
           ("GET", "/tests"): "queue", ("POST", "/tests"): "change_queue"}
MAX_HEADERS = 16 * 1024          # a request's first line and headers together
MAX_JSON = 64 * 2**20            # a request's JSON body (a job of many pieces)
REFUSED_READ = 64 * 1024         # a refused request's body is read (and dropped) up to this size
IDLE_S = 120                     # a kept connection with nothing said for this long is closed
FEATURES = ["vm", "results", "failover", "queue"]     # what this scheduler understands; a client checks before relying on one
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
            piece = urllib.parse.urlsplit(path).path[len("/results/"):]
            action = "put_result" if method == "PUT" else "get_result"
            if not self.store.result_path(piece) or self.store.piece_group(piece) != key["group"]:
                return None, (404, "no such piece")
            holds = method == "PUT" and key["name"] is not None and self.store.runs(key["name"], piece)
            if method == "PUT" and not self.store.running(piece):
                return None, (403, "results are taken only while their piece runs")   # whoever sends them
            if not self.may(key["kind"], action, holds):
                return None, (403, self._not_allowed(key))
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
            return None, (403, self._not_allowed(key))
        return key, None

    def _not_allowed(self, key):
        """Why a key is refused: for a run-only machine of an account, where its owner can change that."""
        if self.hosted and key["kind"] == "lend" and self.store.has_account(key["group"]):
            return ("this machine only runs work: it cannot send work or see your other machines. To let it, "
                    "switch sending on at %s" % self.hosted.machines_url)
        return "a %s key may not do this" % key["kind"]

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
        if self.hosted and method == "POST" and path in ("/connect", "/connect/poll"):
            return await self._connect(path, headers, length, reader, writer, keep)
        if self.hosted and path.startswith("/site/"):
            return await self._site(method, path, headers, length, reader, writer, keep)
        if self.hosted and method == "GET" and path == "/" and not length:
            page = CLOSED_PAGE if self.hosted.closed else PAGE
            await self._reply(writer, 200, page.encode(), keep, content_type="text/html; charset=utf-8")
            return True
        key, refused = self._who(method, path, headers)
        if refused:
            return await self._refuse(reader, writer, length, *refused)
        group = key["group"]
        if path.startswith("/results/"):
            parts = urllib.parse.urlsplit(path)
            agent = key["name"]                    # a lend key speaks for its own machine; a send key names one
            if key["kind"] != "lend":
                named = (urllib.parse.parse_qs(parts.query).get("agent") or [None])[0]
                try:
                    agent = qualify(group, _name(named)) if named else self.store.holder(parts.path[len("/results/"):])
                except ValueError:
                    agent = None
            return await self._result(method, parts.path[len("/results/"):], length, reader, writer, keep, group,
                                      agent)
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
            if path == "/queue":
                return await self._reply(writer, 200, store.queue(group), keep) or True
            if path == "/tests":
                return await self._reply(writer, 200, {"tests": store.tests(group)}, keep) or True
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
                                               data.get("setup"), group, data.get("retries") or 0,
                                               data.get("about"))}
            elif path == "/queue":
                changes = {"first": store.move_first, "remove": store.take_out}
                answer = {"pieces": changes[data["do"]](str(data["job"]), group)}
            elif path == "/tests":
                store.keep_tests(data["project"], data["spec"], group)
                answer = {"kept": data["project"]}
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

    async def _refuse(self, reader, writer, length, code, why):
        """Refuse a request; its connection carries no more. A small body is read first: a socket closed
        with unread data is reset on Windows, and the client then never sees why it was refused."""
        if 0 < length <= REFUSED_READ:
            try:
                await asyncio.wait_for(reader.readexactly(length), 5)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
                pass
        await self._reply(writer, code, {"error": why}, keep=False)
        return False

    async def _small_json(self, length, reader, writer):
        """The body of a small JSON request as a dict, or None after refusing it."""
        if length > 4096:
            await self._reply(writer, 413, {"error": "request too large"}, keep=False)
            return None
        try:
            body = json.loads(await reader.readexactly(length) if length else b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            await self._reply(writer, 400, {"error": "send a JSON object"}, keep=False)
            return None
        return body

    async def _connect(self, path, headers, length, reader, writer, keep):
        """A machine connecting from the browser. POST /connect {"machine", "os", "port"?}: a code and a secret
        to wait with. POST /connect/poll {"secret", "proof"?}: 202 while waiting, then once its key."""
        address, now = self._address(writer, headers), time.time()
        allowed = (self.hosted.may_connect(address, now) if path == "/connect"
                   else self.hosted.may_ask("poll:" + address, now))
        if not allowed:
            return await self._refuse(reader, writer, length, 429, "too many requests from this address; slow down")
        body = await self._small_json(length, reader, writer)
        if body is None:
            return False
        if path == "/connect":
            try:
                port = body.get("port")
                secret, code = self.store.connect_start(body.get("machine"), body.get("os"), address, port)
            except (ValueError, TypeError) as e:
                await self._reply(writer, 400, {"error": str(e)}, keep)
                return True
            # A typed code's page does not carry the code: a link with it, sent by someone else, would let that
            # person's machine into your group. A browser sign-in's link can: its key needs the proof that
            # Allow sends only to the computer it was clicked on.
            url = self.hosted.connect_url + ("?request=" + code if port is not None else "")
            await self._reply(writer, 200, {"secret": secret, "code": code, "interval": 3, "expires_in": CONNECT_S,
                                            "url": url, "browser": port is not None}, keep)
            return True
        answer = self.store.connect_poll(body.get("secret"), body.get("proof"))
        if answer and "key" in answer:
            answer["machines_url"] = self.hosted.machines_url
        if answer is None:
            await self._reply(writer, 410, {"error": "this wait is over: start again with `sparepool login`"}, keep)
        elif "error" in answer:
            await self._reply(writer, 409, answer, keep)
        else:
            await self._reply(writer, 202 if answer.get("waiting") else 200, answer, keep)
        return True

    async def _site(self, method, path, headers, length, reader, writer, keep):
        """The website, with its own key: POST /site/lookup {"code", "account"}, /site/allow {"code", "account"},
        /site/machines {"account"}, /site/forget {"account", "name"}, /site/may-send {"account", "name",
        "send"}; and for signing in by email,
        /site/email-code {"email", "address"} and /site/email-check {"email", "code", "address"}, where
        address is the network address of the person at the website."""
        token, sent = self.hosted.site_token, headers.get("authorization", "")
        if not token or not hmac.compare_digest(sent.encode("utf-8", "replace"), ("Bearer " + token).encode()):
            return await self._refuse(reader, writer, length, 401 if token else 404,
                                      "wrong or missing key" if token else "no such path")
        if method != "POST" or path not in ("/site/lookup", "/site/allow", "/site/machines", "/site/forget",
                                            "/site/may-send", "/site/email-code", "/site/email-check"):
            return await self._refuse(reader, writer, length, 404, "no such path")
        body = await self._small_json(length, reader, writer)
        if body is None:
            return False
        try:
            now, who = time.time(), str(body.get("address") or "")[:64]
            if path == "/site/email-code":
                email = self.store._email(body.get("email"))
                if not self.hosted.may_email(email, who, now):
                    answer = (429, "too many codes asked for; wait an hour")
                else:
                    answer = {"code": self.store.email_code(email, self.hosted.site_token)}
            elif path == "/site/email-check":
                if not self.hosted.may_guess(who, now):
                    answer = (429, "too many codes tried; wait an hour")
                else:
                    said = self.store.email_check(body.get("email"), body.get("code"), self.hosted.site_token)
                    answer = ({"account": "email:" + self.store._email(body.get("email"))} if said == "ok" else
                              (400, "that code is not right") if said == "wrong" else
                              (410, "that code ran out or was tried too often; ask for a new one"))
            elif path == "/site/lookup":
                if not isinstance(body.get("account"), str):
                    answer = (400, "say whose lookup this is: account")
                elif not self.hosted.may_look(body.get("account"), now):
                    answer = (429, "too many codes looked up; wait an hour")
                else:
                    found = self.store.connect_lookup(body.get("code"), self.store._account(body.get("account")))
                    answer = found or (404, "no machine is waiting with that code; it may have expired")
            elif path == "/site/allow" and self.hosted.closed and not self.store.account_group(body.get("account")):
                answer = (403, CLOSED)
            elif path == "/site/allow":
                answer = self.store.connect_allow(body.get("code"), body.get("account"), body.get("label"))
            elif path == "/site/machines":
                answer = self.store.account_machines(body.get("account"))
            elif path == "/site/may-send":
                answer = self.store.account_may_send(body.get("account"), body.get("name"), body.get("send"))
            else:
                answer = self.store.account_forget(body.get("account"), body.get("name"))
        except (ValueError, TypeError) as e:
            answer = (400, str(e))
        if isinstance(answer, tuple):
            await self._reply(writer, answer[0], {"error": answer[1]}, keep)
        else:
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
        if self.hosted.closed:
            await self._reply(writer, 403, {"error": CLOSED}, keep)
            return True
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

    async def _result(self, method, piece, length, reader, writer, keep, group=HOME, agent=None):
        """PUT: a machine sends back what its piece wrote to $SPAREPOOL_OUT (a tar.gz). GET: fetch it.

        What is sent waits beside the piece's results until the machine says its run ended the piece:
        of two runs of one piece, only the winner's results are kept (see Store.finish).
        """
        target = self.store.result_path(piece)
        if method == "GET":
            if length:                       # a body nobody reads: this connection carries no more requests
                await self._reply(writer, 400, {"error": "a GET has no body"}, keep=False)
                return False
            if not os.path.exists(target):
                await self._reply(writer, 404, {"error": "this piece sent back no results"}, keep)
                return True
            return await self._send_pack(target, writer, keep)
        if not agent:
            return await self._refuse(reader, writer, length, 409,
                                      "two machines run this piece: say which one sends (?agent=NAME)")
        if not self.store.runs(agent, piece):
            return await self._refuse(reader, writer, length, 403,
                                      "results are taken only from a machine running their piece")
        target = self.store.pending_result_path(piece, agent)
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
        if not self.store.runs(agent, piece):            # the piece ended while its results came in
            os.unlink(tmp.name)
            await self._reply(writer, 403, {"error": "the piece ended before its results arrived"}, keep)
            return True
        os.replace(tmp.name, target)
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


TOO_OLD = ("work now runs in a sandbox, and the sparepool that sent this is from before that: install it again on "
           "that machine, from sparepool.dev")


def _vm_text(vm):
    """A piece's VM need as the JSON text the scheduler keeps, or None. Only an image name, a CPU count and
    a memory size: nothing else from a job reaches the lending Mac's Tart."""
    if not vm:
        return None
    spec = json.loads(vm) if isinstance(vm, str) else vm
    image = spec.get("image")
    if not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,250}", image):
        raise ValueError("a VM image is a Tart name or a registry reference, e.g. ghcr.io/cirruslabs/macos-sequoia-base:latest")
    if "/" in image and not policy.is_registry_image(image):     # to Tart it could be a Mac owner's own VM
        raise ValueError("%s is not a registry reference, e.g. ghcr.io/cirruslabs/macos-sequoia-base:latest" % image)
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
