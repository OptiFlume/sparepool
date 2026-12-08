"""What a machine could lend, minute by minute, and the plain summary of it.

Every agent notes one line a minute (Agent._note_minute): what the rules in
policy.py would have offered then, what it was lending, and why not more
(owner present or away, battery, heat, memory pressure). The line stays in
the machine's own watch log and goes to the scheduler with the next report,
which keeps KEEP_S of them per machine. `summary` turns lines into the
numbers `sparepool watch-report` and `sparepool status` show, and `report`
into the words.

A machine that is asleep or off, or whose agent is not running, sends no
lines; lines it could not deliver keep their own times and arrive later. So
a stretch with no lines is time the machine was not there, and the report
says so instead of counting only the minutes it was awake.
"""
import statistics
import time

KEEP_S = 30 * 86400     # the scheduler forgets a machine's lines after 30 days
HELD = 1440             # a machine holds at most a day of undelivered lines
GAP_S = 150             # longer than this between two lines: the machine was asleep or off


def silences(lines):
    """[(from, to)]: the times of the lines either side of each stretch with no line."""
    return [(a["t"], b["t"]) for a, b in zip(lines, lines[1:]) if b["t"] - a["t"] > GAP_S]


def summary(lines):
    """{minutes, first, last, could_lend (share of minutes with room for a piece), typical_gb, most_gb,
    typical_cores, most_cores, lending_gb (typical while lending), on_battery, away, memory_short,
    silent_s (asleep or off between the first line and the last), silences (how many stretches),
    longest_silence ((from, to) or None)}, or None for no lines. Shares are 0 to 1."""
    if not lines:
        return None
    n = len(lines)
    gb = [l["could_lend"]["gb"] for l in lines]
    cores = [l["could_lend"]["cores"] for l in lines]
    lending = [l.get("lending_gb", 0) for l in lines if l.get("pieces")]
    gaps = silences(lines)

    def share(test):
        return round(sum(1 for l in lines if test(l)) / n, 3)

    return {"minutes": n, "first": lines[0]["t"], "last": lines[-1]["t"],
            "could_lend": share(lambda l: l["could_lend"]["gb"] > 0 and l["could_lend"]["cores"] > 0),
            "typical_gb": round(statistics.median(gb), 2), "most_gb": round(max(gb), 2),
            "typical_cores": statistics.median(cores), "most_cores": max(cores),
            "lending_gb": round(statistics.median(lending), 2) if lending else 0.0,
            "on_battery": share(lambda l: l.get("on_battery")), "away": share(lambda l: l.get("away")),
            "memory_short": share(lambda l: (l.get("pressure") or 1) > 1),
            "silent_s": round(sum(b - a - 60 for a, b in gaps)), "silences": len(gaps),   # a minute apart is normal
            "longest_silence": max(gaps, key=lambda g: g[1] - g[0]) if gaps else None}


def _when(t):
    return time.strftime("%a %H:%M", time.localtime(t))


def _length(s):
    return "%d min" % round(s / 60) if s < 90 * 60 else "%.1f h" % (s / 3600)


def report(name, lines, now):
    """The words `sparepool watch-report` prints for one machine's lines; [] for none."""
    s = summary(lines)
    if not s:
        return []
    out = ["%s, %s to %s: %d minutes awake" % (name, _when(s["first"]), _when(s["last"]), s["minutes"])]
    if s["silences"]:
        a, b = s["longest_silence"]
        out.append("  asleep or off          %s in %d stretch%s, longest %s to %s" % (
            _length(s["silent_s"]), s["silences"], "" if s["silences"] == 1 else "es", _when(a), _when(b)))
    if now - s["last"] > GAP_S:
        out.append("  silent since           %s (%s)" % (_when(s["last"]), _length(now - s["last"])))
    out += ["  could lend something   %.0f%% of the minutes awake" % (100 * s["could_lend"]),
            "  memory it could lend   typical %.2f GB, most %.2f GB" % (s["typical_gb"], s["most_gb"]),
            "  cores it could lend    typical %s, most %s" % (s["typical_cores"], s["most_cores"])]
    if s["lending_gb"]:
        out.append("  while lending          typical %.2f GB in use" % s["lending_gb"])
    out.append("  owner away %.0f%%, on battery %.0f%%, memory short %.0f%%" % (
        100 * s["away"], 100 * s["on_battery"], 100 * s["memory_short"]))
    return out
