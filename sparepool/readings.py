"""What a machine could lend, minute by minute, and the plain summary of it.

Every agent notes one line a minute (Agent._note_minute): what the rules in
policy.py would have offered then, what it was lending, and why not more
(owner present or away, battery, heat, memory pressure). The line stays in
the machine's own watch log and goes to the scheduler with the next report,
which keeps KEEP_S of them per machine. `summary` turns lines into the
numbers `sparepool watch-report` and `sparepool status` show.
"""
import statistics

KEEP_S = 30 * 86400     # the scheduler forgets a machine's lines after 30 days
HELD = 1440             # a machine holds at most a day of undelivered lines


def summary(lines):
    """{minutes, first, last, could_lend (share of minutes with room for a piece), typical_gb, most_gb,
    typical_cores, most_cores, lending_gb (typical while lending), on_battery, away, memory_short},
    or None for no lines. Shares are 0 to 1."""
    if not lines:
        return None
    n = len(lines)
    gb = [l["could_lend"]["gb"] for l in lines]
    cores = [l["could_lend"]["cores"] for l in lines]
    lending = [l.get("lending_gb", 0) for l in lines if l.get("pieces")]

    def share(test):
        return round(sum(1 for l in lines if test(l)) / n, 3)

    return {"minutes": n, "first": lines[0]["t"], "last": lines[-1]["t"],
            "could_lend": share(lambda l: l["could_lend"]["gb"] > 0 and l["could_lend"]["cores"] > 0),
            "typical_gb": round(statistics.median(gb), 2), "most_gb": round(max(gb), 2),
            "typical_cores": statistics.median(cores), "most_cores": max(cores),
            "lending_gb": round(statistics.median(lending), 2) if lending else 0.0,
            "on_battery": share(lambda l: l.get("on_battery")), "away": share(lambda l: l.get("away")),
            "memory_short": share(lambda l: (l.get("pressure") or 1) > 1)}
