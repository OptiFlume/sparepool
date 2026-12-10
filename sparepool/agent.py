"""The agent: runs on each Mac that lends room.

Every few seconds it reads the Mac, asks the rules in policy.py whether
running work must give room back, and, if there is room to spare, asks the
scheduler for more pieces. It never accepts a connection; it only asks.

When a job ships its project (see ship.py), the agent first fetches the pack
and runs the job's setup once (workspace.py). The setup runs under the same
rules as any piece: behind the owner's work, frozen or stopped when the Mac
needs its room, and simply started again later.

Three switches belong to the machine's owner, not to whoever sends work:
  mode file   "lend" (or no file): lend; "watch": take no work, only say what
              this machine could lend; "pause": hand every piece back, take nothing
  watch log   once a minute, write down what this machine could have lent

That minute line also goes to the scheduler with the agent's next report
(a request for work, a heartbeat, or "still watching"), so the pool's owner
sees every machine's record in one place (`sparepool watch-report NAME`).
"""
import json
import os
import socket
import sys
import threading
import time

from . import capacity, policy, readings, runner, vm
from .workspace import is_sha

SETUP_GB = 4.0          # what a setup is assumed to need; it is stopped well past this
VM_REST_S = 600.0       # no VM pieces for this long after one would not start here
SETUP_LIMIT_S = 1800


class Agent:
    def __init__(self, client, name=None, tick_s=5.0, max_pieces=4,
                 meter=None, machine=None, yield_rule=None, log=None, workspaces=None,
                 watch=False, mode_file=None, watch_log=None, beat_every_s=15.0, ask_max_s=60.0):
        self.client = client
        self.name = name or socket.gethostname().split(".")[0]
        self.tick_s, self.max_pieces = tick_s, max_pieces
        self.meter = meter or capacity.Meter()
        self.machine = machine or capacity.machine()
        self.yield_rule = yield_rule or policy.should_yield
        self.log = log or (lambda *a: print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True))
        self.workspaces = workspaces  # where shipped projects are kept; None = this agent takes none
        self._packs = None            # the same, kept packed (a Windows PC's sandbox unpacks them itself)
        self.vms = vm.here().Inventory()     # the sandboxes this machine has (vm_slots > 0 only)
        self._no_vms_until = 0.0      # after a VM would not start here: offer none for a while
        self.pieces = []            # runner.Piece: the work, and any setup, running on this Mac now
        self.parked = []            # pieces taken from the scheduler whose project is not ready here yet
        self.sending = []           # finished pieces whose results are on their way (each its own thread)
        self._outbox = []           # results the scheduler has not been told yet
        self._quiet_until = 0.0     # no new work before this time: the cool-down after giving room back
        self._halt = threading.Event()
        self.watch = watch          # True: take no work, only report, whatever the mode file says
        self.mode_file = mode_file
        self.watch_log = watch_log
        self._logged_at = 0.0
        self._readings = []         # minute lines the scheduler has not received yet (at most readings.HELD)
        self._refused = False       # the scheduler turned this machine's key away; said once
        # Talking to the scheduler less: one heartbeat for all pieces every beat_every_s (leases last
        # a minute), and when the pool has nothing for this machine, asking again ever more slowly,
        # up to ask_max_s, until it is given work.
        self.beat_every_s, self.ask_max_s = beat_every_s, ask_max_s
        self._next_beat = 0.0
        self._ask_wait, self._next_ask = 0.0, 0.0
        self._last_mode = None

    # --- telling the scheduler ----------------------------------------

    def _flush(self):
        """Send results that are waiting. Whatever does not get through is kept for next time."""
        waiting, self._outbox = self._outbox, []
        for piece_id, outcome, details in waiting:
            try:
                self.client.done(self.name, piece_id, outcome, **details)
            except OSError:
                self._outbox.append((piece_id, outcome, details))

    def _tell(self, piece_id, outcome, note="", **details):
        self._outbox.append((piece_id, outcome, dict(details, note=note)))
        self.log(piece_id, outcome, note)
        self._flush()

    def _drop(self, piece):
        """Take a finished or stopped piece off this Mac."""
        self.pieces.remove(piece)
        piece.cleanup()

    def _report(self, piece, outcome, exit_code=None, note=""):
        details = {"exit_code": exit_code, "output": piece.tail(), "peak_gb": round(piece.peak_gb, 2),
                   "seconds": round(piece.ran_s(), 1)}
        if outcome in ("ok", "failed") and not piece.info.get("setup_for") and piece.has_results():
            # Results go up in a thread of their own: the loop keeps beating (the piece stays ours meanwhile)
            # and keeps giving room back. The scheduler hears "done" only once they are there.
            self.pieces.remove(piece)
            job = {"piece": piece, "outcome": outcome, "details": details, "note": note}
            job["thread"] = threading.Thread(target=self._send_results, args=(job,), daemon=True)
            job["thread"].start()
            self.sending.append(job)
            return
        self._drop(piece)
        self._tell(piece.info["id"], outcome, note, **details)

    def _sent(self, wait_s=0.0):
        """Report the pieces whose results have gone up (or could not)."""
        for job in list(self.sending):
            job["thread"].join(wait_s)
            if job["thread"].is_alive():
                continue
            self.sending.remove(job)
            job["piece"].cleanup()
            self._tell(job["piece"].info["id"], job["outcome"], job["note"], **job["details"])

    def _send_results(self, job):
        """In its own thread: send back what the piece wrote to $SPAREPOOL_OUT, before it is reported done
        (after that, the scheduler no longer counts it as this Mac's). Trouble goes into the note."""
        piece, trouble = job["piece"], ""
        try:
            path, size = piece.pack_results(policy.settings["results_mb"] * 2**20)
        except OSError as e:
            path, size = None, "its results could not be packed (%s)" % e
        if isinstance(size, str):
            trouble = size
        elif path:
            try:
                self.client.put_result(piece.info["id"], path, agent=self.name)
                job["details"]["results"] = size
            except OSError as e:
                trouble = "its results could not be sent (%s)" % e
            finally:
                os.unlink(path)
        if trouble:
            job["note"] = (job["note"] + "; " if job["note"] else "") + trouble

    # --- one look at the Mac ------------------------------------------

    def step(self):
        """One tick. Returns (reading, what the give-back rule said)."""
        changed = policy.refresh()                # the owner may have changed this Mac's settings
        if changed:
            self.log("settings:", changed)
        reading = self.meter.read()
        usage = runner.usage(self.pieces)
        self._sent()
        self._flush()
        self._note_minute(reading, usage)

        mode = self.mode()
        held = "watching" if mode == "watch" else "paused" if mode == "pause" else policy.not_now(reading)
        if (mode, held) != self._last_mode:       # the owner's switch, or schedule, acts at once
            self._last_mode, self._ask_wait, self._next_ask = (mode, held), 0.0, 0.0
        if held:
            if self.pieces or self.parked:
                self._hand_back("the owner paused lending" if mode == "pause" else
                                "the owner switched to watching" if mode == "watch" else
                                "this machine's schedule stopped it lending")
                self._next_ask = 0.0
            if time.time() < self._next_ask:
                return reading, held
            self._next_ask = time.time() + self.ask_max_s       # only saying it is here: once in a while
            offer = dict(policy.offer(reading, self.machine, []), held=held)
            try:
                self._carrying_readings(lambda lines: self.client.pull(self.name, offer, self.machine,
                                                                       take=False, readings=lines))
                self._refused = False
            except OSError as e:
                self._note_refusal(e)
            return reading, held

        for p in list(self.pieces):
            self._check(p, usage)
        self._check_parked()
        self._beat()

        # Its owner's own tests do not give way to memory; a hot or unplugged laptop stops them too.
        cool = policy.laptop_says(reading) == "keep"
        giving = [p for p in self.pieces if not (cool and self._own(p.info))]
        views = [p.view(usage) for p in giving]
        action = self._ask_rule(reading, views) if views else "keep"

        if action != "keep":
            self._quiet_until = time.time() + policy.settings["cool_down_s"]
        if action == "stop":
            newest = max(giving, key=lambda p: p.started)
            newest.stop()
            if newest.info.get("setup_for"):
                self._drop(newest)                # the setup starts again when there is room
                self.log(newest.info["id"], "put off: this Mac needed the room back")
            else:
                self._report(newest, "cut_off", note="this Mac needed the room back")
        elif action == "pause":
            for p in giving:
                p.pause()
        else:
            away = policy.owner_is_away(reading)
            for p in list(self.pieces):
                if p.info.get("full_speed") and not away:
                    p.stop()                      # its result means nothing at background speed
                    self._report(p, "cut_off", note="the owner came back; it needs full speed")
                    continue
                p.resume()
                p.set_background(not away and not self._own(p.info), usage)
            if time.time() >= self._quiet_until:
                views = [p.view(usage) for p in self.pieces]     # what may be taken on depends on everything here
                self._start_parked(reading, views, away)
                if not self.parked and len(self.pieces) < self.max_pieces:
                    self._ask_for_work(reading, views, away)
        return reading, action

    @staticmethod
    def _own(info):
        """Is this one of its owner's own tests, on a machine set to keep those going?"""
        return bool(policy.settings["own_tests"] and policy.wants(info).get("kept"))

    def _note_refusal(self, e):
        """Say once, plainly, when the scheduler no longer lets this machine in."""
        code = getattr(e, "code", None)
        if code in (401, 403) and not self._refused:
            self._refused = True
            self.log("the scheduler refused this machine's key (%d): ask the pool's owner, or `sparepool leave`" % code)

    def mode(self):
        """"lend", "watch" or "pause": what the machine's owner has chosen, read afresh each tick."""
        if self.watch:
            return "watch"
        try:
            with open(self.mode_file) as f:
                chosen = f.read().strip()
        except (OSError, TypeError):
            return "lend"
        return chosen if chosen in ("lend", "watch", "pause") else "pause"     # unreadable: the safe side

    def _note_minute(self, reading, usage):
        """Once a minute, one line: what this machine could have lent, and why not more.
        It goes in the watch log, if there is one, and to the scheduler with the next report."""
        if time.time() - self._logged_at < 60:
            return
        self._logged_at = time.time()
        views = [p.view(usage) for p in self.pieces]
        line = {"t": round(reading["t"]), "away": policy.owner_is_away(reading),
                "could_lend": policy.offer(reading, self.machine, []),
                "lending_gb": round(sum(v["used_gb"] for v in views), 2), "pieces": len(views),
                "headroom_gb": round(policy.headroom_gb(reading), 2), "pressure": reading["pressure"],
                "on_battery": reading.get("on_battery"), "heat": reading.get("heat"),
                "busy": round(sum(reading["busy"]) / max(1, len(reading["busy"])), 3)}
        self._readings = (self._readings + [line])[-readings.HELD:]   # unreachable for a day: keep the newest
        if not self.watch_log:
            return
        try:
            with open(self.watch_log, "a") as f:
                f.write(json.dumps(line) + "\n")
        except OSError:
            pass

    def _carrying_readings(self, report):
        """Make a report that also carries the undelivered minute lines; forget them once it got through."""
        lines = list(self._readings)
        answer = report(lines)
        del self._readings[:len(lines)]
        return answer

    def _hand_back(self, note):
        """End everything running here and give it back, so another machine can run it."""
        for p in list(self.pieces):
            p.stop()
            if p.info.get("setup_for"):
                self._drop(p)
            else:
                self._report(p, "cut_off", note=note)
        for info in self.parked:
            self._tell(info["id"], "cut_off", note)
        self.parked = []

    def _trouble(self, p, usage):
        """Why a running piece must be ended now, or ""."""
        if not self._own(p.info) and p.used_gb(usage) > p.info["need_gb"] * policy.settings["over_memory"] + 0.25:
            return "used more memory than it asked for"
        if p.info.get("limit_s") and p.ran_s() > p.info["limit_s"]:
            return "ran past its time limit of %d s" % p.info["limit_s"]     # a hung piece must not hold its slot
        if hasattr(p, "results_bytes") and time.time() >= getattr(p, "results_seen_at", 0):
            p.results_seen_at = time.time() + 10      # results fill this Mac's disk while it runs: looked at often
            if p.results_bytes() > policy.settings["results_mb"] * 2**20:
                return "wrote more than this Mac's limit of %d MB of results" % policy.settings["results_mb"]
        return ""

    def _check(self, p, usage):
        """Has this piece finished, misbehaved, or been given to another Mac?"""
        code, trouble, project = p.poll(), self._trouble(p, usage), p.info.get("setup_for")
        if project:                               # a setup: its result is this Mac's business, not the scheduler's
            if code == 0:
                self.workspaces.mark_ready(project)
                self.log(p.info["id"], "done in %.0f s" % p.ran_s())
            elif code is not None or trouble:
                p.stop()
                why = trouble or "exited %d" % code
                self.workspaces.mark_broken(project, "setup %s: %s" % (why, p.tail(600).strip()))
                self.log(p.info["id"], "failed:", why)
            else:
                return
            return self._drop(p)
        if code is not None and p.is_vm() and p.box.setup_failed():
            # The VM could not be made ready here (no room for another macOS VM after all, a pull that
            # failed): not the piece's fault, so it goes back for another Mac.
            self._no_vms_until = time.time() + VM_REST_S
            return self._report(p, "cut_off", note="this Mac could not start its VM: " + p.box.setup_failed())
        if code is not None:
            return self._report(p, "ok" if code == 0 else "failed", exit_code=code)
        if trouble:
            p.stop()
            return self._report(p, "failed", note=trouble)

    def _check_parked(self):
        """Pieces waiting for their project: keep them ours, and give up on a project this Mac cannot prepare.
        That says nothing against the pieces: they go to other machines, and this one gets no more of the job."""
        for info in list(self.parked):
            state = self._copies(info).state(info["bundle"])
            if isinstance(state, tuple):
                self.parked.remove(info)
                self._tell(info["id"], "unsuitable", "this Mac could not prepare the project: " + state[1])

    def _beat(self):
        """One heartbeat for every piece this machine holds. A piece the scheduler no longer
        counts as ours (we were silent too long, and it went elsewhere) is ended here."""
        ids = [p.info["id"] for p in self.pieces if not p.info.get("setup_for")] + [i["id"] for i in self.parked]
        ids += [job["piece"].info["id"] for job in self.sending]
        if not ids or time.time() < self._next_beat:
            return
        try:
            mine = self._carrying_readings(lambda lines: self.client.beats(self.name, ids, readings=lines))
        except OSError as e:
            return self._note_refusal(e)          # unreachable: keep working, try again next tick
        self._next_beat = time.time() + self.beat_every_s
        for p in list(self.pieces):
            if not p.info.get("setup_for") and p.info["id"] not in mine:
                p.stop()
                self._drop(p)
                self.log(p.info["id"], "no longer ours: another machine finished it, or it went to another")
        self.parked = [i for i in self.parked if i["id"] in mine]

    def _ask_rule(self, reading, views):
        """The give-back rule's answer. A rule that breaks or answers nonsense freezes the work:
        when unsure, the owner's Mac comes first."""
        try:
            action = self.yield_rule(reading, views)
        except Exception as e:
            self.log("give-back rule failed, freezing work:", repr(e))
            return "pause"
        if action not in ("keep", "pause", "stop"):
            self.log("give-back rule answered %r, freezing work" % (action,))
            return "pause"
        return action

    # --- starting work ------------------------------------------------

    def _copies(self, info):
        """Where the project this piece runs in is kept."""
        if not info.get("vm") or vm.here() is vm:
            return self.workspaces
        self._packs = self._packs or self.workspaces.packed()
        return self._packs

    def _start(self, info, away):
        env = None
        # Where the VM's project comes from, and how it is fenced in, are this Mac's to say, never the scheduler's.
        info = {k: v for k, v in info.items() if k not in ("work", "vm_cwd", "isolate", "linux_only")}
        if info.get("bundle"):                    # run inside this Mac's copy of the project
            folder = self._copies(info).path(info["bundle"])
            if info.get("vm"):                    # the VM gets the copy, read-only, and runs in its own copy of it
                info = dict(info, work=folder, vm_cwd=info.get("cwd") or "")
            info = dict(info, cwd=os.path.join(folder, info.get("cwd") or ""))
        if info.get("vm") and policy.settings["only_vm"]:
            info = dict(info, isolate=True, linux_only=not policy.settings["vm_macos"])
        if info.get("bundle") or info.get("setup_for"):
            env = self.workspaces.env()           # pieces and setups alike are told where the lasting cache is
        self.pieces.append(runner.Piece(info, background=not (away or info.get("full_speed") or self._own(info)), env=env,
                                        agent=self.name))
        self.log(info["id"], "started", "(%s GB, %s cores)" % (info["need_gb"], info["need_cores"]))

    def _start_parked(self, reading, views, away):
        """Move waiting pieces forward: run the setup once the project has arrived, then the pieces."""
        for info in list(self.parked):
            project, copies = info["bundle"], self._copies(info)
            state = copies.state(project)
            if state in ("fetched", "ready"):
                refused = self._not_allowed(info, self._rules(vms=bool(info.get("vm"))))
                if refused:                                     # its owner changed their mind while it was fetched
                    self.parked.remove(info)
                    self._tell(info["id"], "cut_off", refused)
                    continue
            if state == "fetched" and not info.get("setup"):
                copies.mark_ready(project)                      # nothing to set up
                state = "ready"
            if state == "ready":
                self.parked.remove(info)
                self._start(info, away)
            elif state == "fetched" and not any(p.info.get("setup_for") == project for p in self.pieces):
                room = policy.offer(reading, self.machine, views)
                if room["gb"] >= 1 and room["cores"] >= 1:
                    self._start({"id": "setup " + project[:8], "cmd": info["setup"], "need_gb": SETUP_GB,
                                 "need_cores": 1, "limit_s": SETUP_LIMIT_S, "setup_for": project,
                                 "cwd": self.workspaces.path(project)}, away)

    def _rules(self, vms=True, mine=0, booting=0):
        """What this machine's owner allows as of now: the part of its offer that is about where work runs."""
        allowed = policy.strangers_offer()
        allowed["direct"] = bool(policy.settings["allow_direct"])
        if vms:
            allowed.update(self.vms.offer(policy.settings["vm_slots"], mine, booting,
                                          isolate=bool(policy.settings["only_vm"]),
                                          macos=bool(policy.settings["vm_macos"])))
            if policy.settings["only_vm"] or not policy.settings["vm_local"]:
                allowed.pop("vm_images", None)    # the owner's own VMs, and their names, are theirs
        return allowed

    def _not_allowed(self, info, offer):
        """Why this machine's rules do not let it run this piece, or "". The scheduler is asked to keep them too,
        but an older one does not know them all, and none is trusted to."""
        if offer.get("only_vm") and not policy.suits(
                dict(info, want=None), dict(offer, gb=1e9, cores=10**6, away=True), self.machine):
            return "this Mac runs others' work only in a VM it trusts"
        if info.get("vm") and not policy.settings["vm_local"] and not vm.is_remote(vm.spec_of(info).get("image", "")):
            # A copy of the owner's own VM would hand over whatever is signed in or saved inside it.
            return "this machine does not lend its own VMs"
        if info.get("vm") and offer.get("vm_slots", 0) < 1:
            return "this machine has no sandbox to run it in"
        if info.get("vm") and "vm_only" in offer and vm.spec_of(info).get("image") not in offer["vm_only"]:
            return "this machine's sandbox cannot run that image"
        if info.get("vm") and "vm_only" in offer and info.get("setup"):
            return "this machine's sandbox sees nothing that a setup outside it makes"
        if (not info.get("vm") or info.get("setup")) and not policy.may_run_directly(info, offer, self.machine):
            # A setup command runs on the machine itself, whatever the piece it is for runs in.
            return "this machine runs this work only in a sandbox"
        return ""

    def _ask_for_work(self, reading, views, away):
        if time.time() < self._next_ask:
            return
        offer = policy.offer(reading, self.machine, views)
        mine = sum(1 for p in self.pieces if p.is_vm()) + sum(1 for i in self.parked if i.get("vm"))
        # A macOS VM counts against Apple's limit once it runs; until then (cloning, waiting) it is held here.
        booting = sum(1 for p in self.pieces if p.is_vm() and not p.box.vm_pid() and p.guest() == "darwin")
        booting += sum(1 for i in self.parked if i.get("vm") and vm.guest_of(i, self.vms) == "darwin")
        offer.update(self._rules(time.time() >= self._no_vms_until, mine, booting))
        here = [p.info for p in self.pieces] + self.parked
        offer.update(policy.own_offer(reading, self.machine, [i for i in here if self._own(i)]),
                     has=policy.has(), clock=policy.now_minutes(),
                     alone=sorted({policy.wants(i)["alone"] for i in here if policy.wants(i).get("alone")}))
        got = False
        while len(self.pieces) < self.max_pieces:
            try:
                info = self._carrying_readings(        # also tells the scheduler we are here
                    lambda lines: self.client.pull(self.name, offer, self.machine, readings=lines))
                self._refused = False
            except OSError as e:
                return self._note_refusal(e)
            if not info:
                if not got:                       # nothing for us: ask again later, and later still
                    self._ask_wait = min(self.ask_max_s, max(self.tick_s, 2 * self._ask_wait))
                    self._next_ask = time.time() + self._ask_wait
                return
            got, self._ask_wait, self._next_ask = True, 0.0, 0.0
            held = {p.info["id"] for p in self.pieces} | {i["id"] for i in self.parked}
            if not policy.is_piece_id(info.get("id")) or info["id"] in held:
                # An id names this piece's files and VM: one in another form, or one this Mac already runs,
                # could reach something else. Not answered (it may not even be sayable); asked again later.
                self.log("refused a piece with the id %r from the scheduler" % (info.get("id"),))
                self._next_ask = time.time() + self.ask_max_s
                return
            refused = self._not_allowed(info, offer)
            if refused:                           # and a scheduler that sends such work is not asked again for a while
                self._tell(info["id"], "cut_off", refused)
                self._next_ask = time.time() + self.ask_max_s
                return
            if info.get("bundle"):
                if not self.workspaces:
                    self._tell(info["id"], "unsuitable", "the agent on this Mac keeps no project copies")
                    return
                if not is_sha(info["bundle"]):    # a pack name that is not a sha256 could lead out of the copies
                    self._tell(info["id"], "failed", "its project pack is not named by a sha256")
                    self._next_ask = time.time() + self.ask_max_s
                    return
                copies = self._copies(info)
                if copies.state(info["bundle"]) != "ready":
                    self.parked.append(info)      # take no more until this project is ready here
                    copies.fetch(info["bundle"])
                    self.log(info["id"], "waiting for its project to be fetched and set up")
                    return
            self._start(info, away)
            self._next_beat = min(self._next_beat, time.time() + self.beat_every_s)
            # What this piece was promised is no longer on offer.
            if self._own(info) and "own_gb" in offer:
                offer = dict(offer, own_gb=round(offer["own_gb"] - info["need_gb"], 2),
                             own_cores=offer["own_cores"] - info["need_cores"])
            else:
                offer = dict(offer, gb=round(offer["gb"] - info["need_gb"], 2), cores=offer["cores"] - info["need_cores"])
            if policy.wants(info).get("alone"):
                offer["alone"] = offer["alone"] + [policy.wants(info)["alone"]]
            if info.get("vm"):
                offer["vm_slots"] = offer.get("vm_slots", 1) - 1
                if vm.guest_of(info, self.vms) == "darwin":
                    offer["macos_free"] = offer.get("macos_free", 1) - 1
            if (offer["gb"] <= 0 or offer["cores"] <= 0) and offer.get("own_gb", 0) <= 0:
                return

    # --- running until told to stop -----------------------------------

    def run(self):
        vm.here().sweep(self.name, self.log)             # VMs an earlier run left behind (a crash, a power cut)
        self.log("agent %s: %s, %s GB, %s cores%s" % (
            self.name, self.machine["model"], self.machine["memory_gb"], self.machine["cores"],
            "" if self.mode() == "lend" else ", %s (takes no work)" % self.mode()))
        try:
            while not self._halt.is_set():
                began = time.time()
                try:
                    self.step()
                except Exception as e:            # one bad tick never takes the agent down
                    self.log("tick skipped:", repr(e))
                self._wait(max(0.2, self.tick_s - (time.time() - began)))
        finally:
            self.shutdown()

    def _wait(self, seconds):
        """Until the next tick, or sooner if a piece finishes: its room should not sit empty."""
        deadline = time.time() + seconds
        self._halt.wait(0.2)
        while not self._halt.is_set() and time.time() < deadline:
            if any(p.poll() is not None for p in self.pieces):
                return
            self._halt.wait(0.25)

    def halt(self):
        self._halt.set()

    def shutdown(self):
        """Leaving: end everything and hand the pieces back so another machine can run them."""
        self._hand_back("the agent on this machine was stopped")
        self._sent(wait_s=30.0)                   # results on their way: a moment to arrive
