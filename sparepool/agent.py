"""The agent: runs on each Mac that lends room.

Every few seconds it reads the Mac, asks the rules in policy.py whether
running work must give room back, and, if there is room to spare, asks the
scheduler for one more piece. It never accepts a connection; it only asks.
"""
import socket
import sys
import threading
import time

from . import capacity, policy, runner


class Agent:
    def __init__(self, client, name=None, tick_s=5.0, max_pieces=4,
                 meter=None, machine=None, yield_rule=None, log=None):
        self.client = client
        self.name = name or socket.gethostname().split(".")[0]
        self.tick_s, self.max_pieces = tick_s, max_pieces
        self.meter = meter or capacity.Meter()
        self.machine = machine or capacity.machine()
        self.yield_rule = yield_rule or policy.should_yield
        self.log = log or (lambda *a: print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True))
        self.pieces = []            # runner.Piece, the work on this Mac now
        self._outbox = []           # results the scheduler has not been told yet
        self._quiet_until = 0.0     # no new work before this time: the cool-down after giving room back
        self._halt = threading.Event()

    # --- telling the scheduler ----------------------------------------

    def _flush(self):
        """Send results that are waiting. Whatever does not get through is kept for next time."""
        waiting, self._outbox = self._outbox, []
        for piece_id, outcome, details in waiting:
            try:
                self.client.done(self.name, piece_id, outcome, **details)
            except OSError:
                self._outbox.append((piece_id, outcome, details))

    def _report(self, piece, outcome, exit_code=None, note=""):
        self.pieces.remove(piece)
        self._outbox.append((piece.info["id"], outcome, {
            "exit_code": exit_code, "note": note, "output": piece.tail(), "peak_gb": round(piece.peak_gb, 2),
            "seconds": round(piece.ran_s(), 1)}))
        piece.cleanup()
        self.log(piece.info["id"], outcome, note)
        self._flush()

    # --- one look at the Mac ------------------------------------------

    def step(self):
        """One tick. Returns (reading, what the give-back rule said)."""
        changed = policy.refresh()                # the owner may have changed this Mac's settings
        if changed:
            self.log("settings:", changed)
        reading = self.meter.read()
        usage = runner.group_usage()
        self._flush()

        for p in list(self.pieces):
            code = p.poll()
            if code is not None:
                self._report(p, "ok" if code == 0 else "failed", exit_code=code)
            elif p.used_gb(usage) > p.info["need_gb"] * policy.settings["over_memory"] + 0.25:
                p.stop()
                self._report(p, "failed", note="used more memory than it asked for")
            elif p.info.get("limit_s") and p.ran_s() > p.info["limit_s"]:
                p.stop()                          # a piece that hangs must not hold its slot for ever
                self._report(p, "failed", note="ran past its time limit of %d s" % p.info["limit_s"])
            else:
                try:
                    if not self.client.beat(self.name, p.info["id"]):
                        # The scheduler gave it to someone else (we were silent too long).
                        p.stop()
                        self.pieces.remove(p)
                        p.cleanup()
                except OSError:
                    pass                          # scheduler unreachable: keep working, try again next tick

        views = [p.view(usage) for p in self.pieces]
        action = self._ask_rule(reading, views) if views else "keep"

        if action != "keep":
            self._quiet_until = time.time() + policy.settings["cool_down_s"]
        if action == "stop":
            newest = max(self.pieces, key=lambda p: p.started)
            newest.stop()
            self._report(newest, "cut_off", note="this Mac needed the room back")
        elif action == "pause":
            for p in self.pieces:
                p.pause()
        else:
            away = policy.owner_is_away(reading)
            for p in self.pieces:
                p.resume()
                p.set_background(not away, usage)
            if len(self.pieces) < self.max_pieces and time.time() >= self._quiet_until:
                self._ask_for_work(reading, views, away)
        return reading, action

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

    def _ask_for_work(self, reading, views, away):
        offer = policy.offer(reading, self.machine, views)
        while len(self.pieces) < self.max_pieces:
            try:
                info = self.client.pull(self.name, offer, self.machine)   # also tells the scheduler we are here
            except OSError:
                return
            if not info:
                return
            self.pieces.append(runner.Piece(info, background=not away))
            self.log(info["id"], "started", "(%s GB, %s cores)" % (info["need_gb"], info["need_cores"]))
            # What this piece was promised is no longer on offer.
            offer = dict(offer, gb=round(offer["gb"] - info["need_gb"], 2), cores=offer["cores"] - info["need_cores"])
            if offer["gb"] <= 0 or offer["cores"] <= 0:
                return

    # --- running until told to stop -----------------------------------

    def run(self):
        self.log("agent %s: %s, %s GB, %s cores" % (
            self.name, self.machine["model"], self.machine["memory_gb"], self.machine["cores"]))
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
        """Leaving: end every piece and hand it back so another Mac can run it."""
        for p in list(self.pieces):
            p.stop()
            self._report(p, "cut_off", note="the agent on this Mac was stopped")
