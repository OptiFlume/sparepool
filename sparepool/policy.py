"""The rules.

Every judgement sparepool makes about someone's Mac is in this one file: how
much counts as spare, what to offer, which piece of work goes where, and when
to give the room back.

Each Mac's owner can change them without touching code. The numbers, and the
choice of give-back rule, are settings: `sparepool config` shows them,
`sparepool config give_back=patient` changes one, and a running agent picks
the change up within seconds. Settings belong to the Mac they are set on.
"""
import json
import os
import re
import time

DEFAULTS = {
    "cache_share": 0.5,       # share of the file cache counted as lendable
    "reserve_share": 0.10,    # share of the machine's memory always kept for the owner
    "reserve_min_gb": 1.0,    # and never less than this
    "away_after_s": 300.0,    # seconds without a key press or mouse move before the owner counts as away
    "spare_cores": 1,         # cores never offered
    "over_memory": 1.5,       # a piece using this many times what it asked for is stopped as failed
    "give_back": "cautious",  # which give-back rule this Mac follows (see GIVE_BACK below)
    "pause_limit_s": 120.0,   # a piece frozen longer than this is stopped
    "cool_down_s": 60.0,      # after giving room back, wait this long before asking for more work
    "lend_on_battery": 0,     # 1: a laptop lends on battery too; 0: only on mains power
    "max_heat": 1,            # lend up to this heat (0 nominal, 1 fair, 2 serious); above it, work freezes
    "lend_when": "any time",  # or "away" (only while nobody uses it), or hours: "22:00-07:00" (`sparepool schedule`)
    "vm_slots": 2,            # sandboxed (VM) pieces this Mac may run at once, if it has Tart (0: none)
    "vm_local": 0,            # 1: senders may also name one of this Mac's own VMs, with whatever is inside it
    "allow_direct": 0,        # 1: work may run on this machine itself, outside a sandbox, if its sender asks
    "results_mb": 200,        # the most a piece may send back from $SPAREPOOL_OUT
    "has": "",                # what this machine has that a test may need, comma-separated: "xcode, claude-sign-in"
    "own_tests": 0,           # 1: tests queued as "kept" run here at full speed, and are never put off or stopped
                              # because memory is short (for a machine whose owner queues their own tests)
    "act_as_mac": 0,          # 1: work sent from this machine runs on macOS, on one of your Macs, unless it says
                              # otherwise (for a Windows PC whose owner also has a Mac)
    # For pools with people you do not know (`sparepool join CODE --strangers` sets all three):
    "only_vm": 0,             # 1: run work only inside a throwaway VM, cut off from this home's network
    "vm_macos": 1,            # 0: no macOS VMs for others' work (Apple's licence is about your own use)
    "vm_registries": "ghcr.io/cirruslabs/",   # with only_vm: images only from these places (comma-separated)
}
settings = dict(DEFAULTS)
_source = {"path": None, "stamp": None}


# --- settings -----------------------------------------------------------

def _checked(changes):
    """The changes with their values made the right kind, or ValueError naming what is wrong."""
    out = {}
    for name, value in changes.items():
        if name not in DEFAULTS:
            raise ValueError("unknown setting %r (known: %s)" % (name, ", ".join(sorted(DEFAULTS))))
        if name == "give_back":
            if value not in GIVE_BACK:
                raise ValueError("unknown give-back rule %r (known: %s)" % (value, ", ".join(sorted(GIVE_BACK))))
            out[name] = value
            continue
        if name == "lend_when":
            out[name] = read_when(value)
            continue
        if isinstance(DEFAULTS[name], str):
            out[name] = str(value).strip()
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError("%s must be a number, not %r" % (name, value))
        if number < 0:
            raise ValueError("%s cannot be negative" % name)
        out[name] = int(number) if isinstance(DEFAULTS[name], int) else number
    return out


def configure(**changes):
    """Change settings for this process. A bad name or value is refused and nothing changes."""
    settings.update(_checked(changes))


def reset():
    """Back to the defaults, following no file."""
    settings.clear()
    settings.update(DEFAULTS)
    _source.update(path=None, stamp=None)


def follow(path):
    """Take settings from this JSON file, now and whenever it changes (see refresh)."""
    _source.update(path=path, stamp=None)
    return refresh()


def refresh():
    """Re-read the settings file if it changed.

    Returns a line saying what changed, or "" if nothing did. A file that
    cannot be used is reported in that line and leaves the settings as they were.
    """
    path = _source["path"]
    if not path:
        return ""
    try:
        stamp = os.stat(path).st_mtime_ns
    except OSError:
        stamp = 0                                      # no file means the defaults
    if stamp == _source["stamp"]:
        return ""
    _source["stamp"] = stamp
    before = dict(settings)
    try:
        wanted = {}
        if stamp:
            with open(path) as f:
                wanted = json.load(f)
            if not isinstance(wanted, dict):
                raise ValueError("it must hold one JSON object")
        fresh = dict(DEFAULTS, **_checked(wanted))
    except (OSError, ValueError) as e:
        return "settings file %s ignored: %s" % (path, e)
    settings.clear()
    settings.update(fresh)
    return ", ".join("%s=%s" % (k, settings[k]) for k in DEFAULTS if settings[k] != before[k])


def save(path, changes):
    """Write changes into the settings file, keeping what it already holds. Bad changes are refused."""
    checked = _checked(changes)
    held = {}
    if os.path.exists(path):
        with open(path) as f:
            held = json.load(f)
    held.update(checked)
    with open(path, "w") as f:
        json.dump(held, f, indent=2)
        f.write("\n")


# --- what is spare ------------------------------------------------------

def headroom_gb(reading):
    """Memory beyond the owner's reserve, in GB. Negative means the reserve is being eaten."""
    m = reading["mem_gb"]
    total = m["free"] + m["active"] + m["inactive"] + m["speculative"] + m["wired"] + m["compressor"]
    cache = m["file_backed"] + m["purgeable"]          # what Activity Monitor calls Cached Files
    reserve = max(settings["reserve_min_gb"], settings["reserve_share"] * total)
    return m["free"] + settings["cache_share"] * cache - reserve


def lendable_gb(reading):
    """How many GB could be lent right now without the owner noticing."""
    if reading["pressure"] > 1:                        # the Mac is already short
        return 0.0
    return max(0.0, headroom_gb(reading))


def owner_is_away(reading):
    idle = reading.get("idle_s")
    return idle is not None and idle >= settings["away_after_s"]


def laptop_says(reading):
    """What a laptop's power and heat ask of running work: "keep", "pause" or "stop".

    Unplugged: freeze, and the usual pause limit turns a long unplugging into
    a stop, so a moment off the charger loses nothing. Hotter than max_heat:
    freeze until it cools. Critical heat (3): stop. A reading without power or
    heat (a desktop, or a system that will not say) asks nothing.
    """
    heat = reading.get("heat")
    if heat is not None and heat >= 3:
        return "stop"
    if heat is not None and heat > settings["max_heat"]:
        return "pause"
    if reading.get("on_battery") and not settings["lend_on_battery"]:
        return "pause"
    return "keep"


def offer(reading, machine, running):
    """What this Mac can take on now, on top of the pieces it already runs.

    `running` is a list of piece views (see should_yield). A piece that has
    just started has not taken its memory yet, so what it was promised is held
    back from the offer.
    """
    away = owner_is_away(reading)
    if laptop_says(reading) != "keep":
        return {"gb": 0.0, "cores": 0, "away": away}
    promised = sum(max(0.0, p["need_gb"] - p["used_gb"]) for p in running)
    idle = sum(1 - b for b in reading["busy"])
    # A piece started seconds ago is not yet visible in how busy the cores are.
    cores = idle - settings["spare_cores"] - sum(p["need_cores"] for p in running if p["running_s"] < 10)
    if not away:
        # While the owner works, pieces run at background priority, which
        # macOS keeps on the efficiency cores: offer no more than those.
        cores = min(cores, (machine.get("efficiency_cores") or 2) - sum(p["need_cores"] for p in running))
    return {"gb": round(max(0.0, lendable_gb(reading) - promised), 2), "cores": max(0, int(cores)), "away": away}


# --- when this machine lends: its schedule ---------------------------------

def read_when(text):
    """A schedule as its owner may type it, in the form it is kept in: "any time", "away" or "22:00-07:00"."""
    said = " ".join(str(text).strip().lower().replace("-", " - ").replace("–", " - ").split())
    if said in ("any time", "anytime", "any - time", "always"):
        return "any time"
    if said in ("away", "when away", "when i am away", "only away"):
        return "away"
    if said in ("night", "nights", "at night"):
        return "22:00-07:00"
    clock = r"(noon|midnight|\d{1,2}(?::\d\d)? ?(?:am|pm)?)"
    hours = re.fullmatch("(?:from )?%s (?:-|to|until) %s" % (clock, clock), said)
    if not hours:
        raise ValueError("say when it lends: any-time, away, nights, or hours such as 22:00-07:00 or 10pm-7am")
    start, end = (_minutes(t) for t in hours.groups())
    if start == end:
        raise ValueError("those hours start and end at the same time; for all day, say any-time")
    return "%02d:%02d-%02d:%02d" % (start // 60, start % 60, end // 60, end % 60)


def _minutes(clock):
    """Minutes since midnight of "22:00", "10pm" or "noon"."""
    if clock in ("noon", "midnight"):
        return 720 if clock == "noon" else 0
    h, m, half = re.fullmatch(r"(\d{1,2})(?::(\d\d))? ?(am|pm)?", clock).groups()
    h, m = int(h), int(m or 0)
    if half and not 1 <= h <= 12 or h > 24 or m > 59 or (h == 24 and m):
        raise ValueError("%r is not a time of day" % clock)
    if half:
        h = h % 12 + (12 if half == "pm" else 0)
    return (h % 24) * 60 + m


def say_clock(minutes):
    """"10 pm", "7:30 am", "noon", "midnight"."""
    if minutes in (0, 720):
        return "noon" if minutes else "midnight"
    h, m = divmod(minutes, 60)
    return "%d%s %s" % (h % 12 or 12, ":%02d" % m if m else "", "am" if h < 12 else "pm")


def _hours(when):
    return tuple(int(t[:2]) * 60 + int(t[3:]) for t in when.split("-"))


def say_when(when):
    """The schedule in words that finish "This machine lends ..."."""
    if when == "any time":
        return "any time it has room"
    if when == "away":
        return "only while nobody is using it"
    start, end = _hours(when)
    return "every day from %s to %s" % (say_clock(start), say_clock(end))


def inside_hours(when, clock):
    """Whether this time of day (minutes since midnight, the machine's own) is inside hours like "22:00-07:00"."""
    start, end = _hours(when)
    return start <= clock < end if start < end else clock >= start or clock < end


def now_minutes():
    here = time.localtime()
    return here.tm_hour * 60 + here.tm_min


def not_now(reading, clock=None):
    """Why this machine's schedule keeps it from lending right now, or ""."""
    when = settings["lend_when"]
    if when == "any time":
        return ""
    if when == "away":
        return "" if owner_is_away(reading) else "someone is using it"
    if inside_hours(when, now_minutes() if clock is None else clock):
        return ""
    return "outside its hours, %s to %s" % tuple(say_clock(t) for t in _hours(when))


def say_now(mode, when, clock=None):
    """One sentence on how the schedule stands this minute."""
    if mode != "lend":
        return "Lending is off, so nothing runs whatever the schedule says."
    if when == "any time":
        return "It is lending now."
    if when == "away":
        return "It starts when nobody has touched it for %d minutes, and stops when someone does." % (
            settings["away_after_s"] // 60)
    start, end = _hours(when)
    if inside_hours(when, now_minutes() if clock is None else clock):
        return "It is lending now, until %s." % say_clock(end)
    return "It is not lending now. It starts at %s." % say_clock(start)


# --- when to give room back ----------------------------------------------

def _frozen_too_long(running):
    return any(p["paused"] and p["paused_now_s"] > settings["pause_limit_s"] for p in running)


def cautious(reading, running):
    """The owner comes first: stop as soon as the memory kept for them is touched."""
    if reading["pressure"] >= 4 or headroom_gb(reading) < 0:
        return "stop"                                  # memory is short: only stopping gives it back
    if _frozen_too_long(running):
        return "stop"                                  # a frozen piece still holds memory
    if reading["pressure"] == 2:
        return "pause"
    return "keep"


def patient(reading, running):
    """The work comes first: stop only when macOS itself says memory is critical."""
    if reading["pressure"] >= 4 or _frozen_too_long(running):
        return "stop"
    if reading["pressure"] == 2:
        return "pause"
    return "keep"


# The give-back rules a Mac's owner can choose between. To add one, write a
# function like the two above and name it here.
GIVE_BACK = {"cautious": cautious, "patient": patient}


def should_yield(reading, running):
    """Decide, every few seconds, whether running work must give room back.

    Follows whichever rule the `give_back` setting names. Every rule is shown
    the same two things.

    `reading` is the Mac right now (capacity.Meter.read):
      reading["pressure"]     1 normal, 2 warning, 4 critical
      reading["idle_s"]       seconds since the owner last touched the Mac
      reading["busy"]         how busy each core is, 0 to 1
      headroom_gb(reading)    GB beyond the owner's reserve; negative = eating into it
      owner_is_away(reading)  True or False
      reading["on_battery"], reading["heat"]   laptops only; see laptop_says, which
                              is always applied on top of the rule

    `running` is the pieces on this Mac, each a dict:
      "need_gb", "need_cores"   what it asked for
      "used_gb"                 what it holds now
      "running_s"               seconds since it started
      "paused"                  whether it is frozen now
      "paused_now_s"            how long this freeze has lasted
      "paused_s"                all its time frozen, this freeze included

    And every rule answers one of:
      "keep"    carry on (frozen pieces are woken)
      "pause"   freeze every piece: the processor comes back at once, the memory does not
      "stop"    end the newest piece: its memory comes back, its work is lost and
                the scheduler runs it again elsewhere. Asked again a few seconds
                later, so a Mac sheds one piece at a time.
    """
    rule = GIVE_BACK[settings["give_back"]](reading, running)
    laptop = laptop_says(reading)
    return max(rule, laptop, key=("keep", "pause", "stop").index)     # the stricter of the two


# --- which piece goes where (scheduler side) -----------------------------

LINUX_WORDS = {"ubuntu", "debian", "fedora", "linux", "alpine", "archlinux", "rocky", "rockylinux", "almalinux"}


def guess_guest(image):
    """darwin or linux: what a registry image runs, from its name's whole words. Unsure means darwin,
    the side of Apple's two-VM limit that never lets a third macOS VM start."""
    repository = image.lower().rsplit("/", 1)[-1].split("@")[0].split(":")[0]     # the tag says nothing
    words = set(re.split(r"[^a-z0-9]+", repository))
    return "linux" if words & LINUX_WORDS else "darwin"


def is_piece_id(value):
    """A piece id as the scheduler makes them: its job's 8 hex digits, a dash, its number. Anything else
    from a scheduler is refused before it names a file, a folder or a VM."""
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}-[0-9]{1,7}", value) is not None


def trusted_image(image, registries):
    """Is this registry image under one of these places? Compared a whole segment at a time, so
    ghcr.io/cirruslabs never matches ghcr.io/cirruslabsevil, and nothing with . or .. segments passes."""
    if not is_registry_image(image):
        return False
    segments = image.split("@")[0].split("/")
    segments[-1] = segments[-1].split(":")[0]
    if len(segments) < 2 or any(s in ("", ".", "..") for s in segments):
        return False
    for place in registries:
        want = [s for s in place.strip().split("/") if s]
        if want and segments[:len(want)] == want and len(segments) > len(want):
            return True
    return False


def strangers_offer():
    """What this Mac adds to its offer when it lends to people it does not know: {} otherwise."""
    if not settings["only_vm"]:
        return {}
    return {"only_vm": True,
            "vm_registries": [r.strip() for r in settings["vm_registries"].split(",") if r.strip()]}


def may_run_directly(piece, offer, machine):
    """May this piece, which asks for no sandbox, run on the machine itself?

    The sandbox is the rule. Running directly needs the owner's yes every time
    (offer["direct"], `sparepool config allow_direct=1`): a direct run can read
    their files, and sparepool cannot yet tell their own work from a friend's.
    It also needs a reason: the sender asked (piece["direct"]), or the work must
    run on Windows itself (a Windows PC's sandbox runs Linux). Strangers' work never gets this
    far: only_vm refuses it first.
    """
    if not offer.get("direct"):
        return False
    return bool(piece.get("direct")) or piece.get("os") == "win32"


REGISTRY_IMAGE = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)+(?::[0-9]{1,5})?|[a-z0-9][a-z0-9-]*:[0-9]{1,5})"   # a host with a dot or a port
    r"(?:/[a-z0-9]+(?:[._-]+[a-z0-9]+)*)+"                                                        # /org/name: never . or ..
    r"(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?(?:@sha256:[0-9a-f]{64})?")


def is_registry_image(image):
    """An image in a registry, e.g. ghcr.io/org/name:tag, which any Mac with Tart can pull. A slash alone
    proves nothing: to Tart, "my-vm/" and "x/../my-vm" are the Mac owner's own VM called my-vm."""
    return isinstance(image, str) and REGISTRY_IMAGE.fullmatch(image) is not None


def says_where(piece):
    """Whether a piece says where it may run: in a sandbox, or directly on a machine whose owner allows it.
    A sparepool from before sandboxes says neither, and no machine would ever take it."""
    return bool(piece.get("vm") or piece.get("direct"))


# --- what a test wants besides a system and room -----------------------------

WANTS = {"machine": str,       # only on the machine of this name
         "has": list,          # what the machine's owner must have said it has (the "has" setting)
         "alone": str,         # never beside another piece on that machine that gives the same name
         "mac_vms": int,       # it starts this many macOS VMs itself: that many must be free
         "hours": str,         # only between these hours, the machine's own time: "22:00-07:00"
         "kept": bool,         # its owner's own test: on a machine set to own_tests, it does not give way
         "first": int}         # moved to the front of the queue: the higher number goes first


TAKEN_OUT = "taken out of the queue"           # the note of a piece that ended because its sender said so


def wants(piece):
    """What a piece wants (see WANTS), as a dict."""
    want = piece.get("want")
    return (json.loads(want) if isinstance(want, str) else want) or {}


def want_text(want):
    """A piece's wants as the JSON text the scheduler keeps, or None. Anything wrong is refused."""
    if not want:
        return None
    if not isinstance(want, dict):
        raise ValueError("what a piece wants is a JSON object")
    out = {}
    for name, value in want.items():
        if name not in WANTS or not isinstance(value, WANTS[name]):
            raise ValueError("a piece cannot want %s=%r" % (name, value))
        if name == "hours":
            value = read_when(value)
            if "-" not in value:
                raise ValueError("hours are like 22:00-07:00, not %r" % value)
        if name == "has":
            value = sorted({str(v).strip().lower() for v in value} - {""})
        if value:
            out[name] = value
    return json.dumps(out, sort_keys=True) if out else None


def has():
    """What this machine's owner says it has."""
    return sorted({word.strip().lower() for word in settings["has"].split(",")} - {""})


def for_machine(piece, name):
    """Whether a piece may run on the machine of this name."""
    return wants(piece).get("machine") in (None, name)


def unmet(piece, offer):
    """Which of a piece's wants a machine making this offer does not meet now: a list of their names."""
    want, out = wants(piece), []
    if set(want.get("has") or ()) - set(offer.get("has") or ()):
        out.append("has")
    if want.get("alone") and want["alone"] in offer.get("alone", [want["alone"]]):
        out.append("alone")                # an agent that does not say what it runs alone may be running this
    if want.get("mac_vms", 0) > offer.get("macos_free", 0):
        out.append("mac_vms")
    if want.get("hours") and (offer.get("clock") is None or not inside_hours(want["hours"], offer["clock"])):
        out.append("hours")
    return out


def own_offer(reading, machine, kept):
    """What a machine set to own_tests offers its owner's own tests, beside its usual offer: all it has but the
    reserve and what such tests already run there asked for, however short memory is now. {} otherwise."""
    total, cores = float(machine.get("memory_gb") or 0), int(machine.get("cores") or 0)
    if not settings["own_tests"] or laptop_says(reading) != "keep" or not total:
        return {}
    reserve = max(settings["reserve_min_gb"], settings["reserve_share"] * total)
    return {"own_gb": round(max(0.0, total - reserve - sum(p["need_gb"] for p in kept)), 2),
            "own_cores": max(0, cores - settings["spare_cores"] - sum(p["need_cores"] for p in kept))}


def room(piece, offer):
    """The memory and cores an offer has for this piece."""
    if wants(piece).get("kept") and "own_gb" in offer:
        return offer["own_gb"], offer["own_cores"]
    return offer["gb"], offer["cores"]


def could_ever(piece, offer, machine, later=False):
    """Could the machine that made this offer run this piece once its own work is done? Its system, its size (all
    of its memory but the owner's reserve, all its cores but the spare one) and the kind of offer it makes say.
    Work that needs the owner away counts only if they are away now, or with later=True, ever."""
    if offer.get("held") or not machine.get("memory_gb") or not machine.get("cores"):
        return False                                      # watching or paused, or it never said how big it is
    total = float(machine["memory_gb"])
    some = dict(offer, gb=total - max(DEFAULTS["reserve_min_gb"], DEFAULTS["reserve_share"] * total),
                cores=int(machine["cores"]) - DEFAULTS["spare_cores"], away=later or bool(offer.get("away")))
    if "alone" in offer:
        some["alone"] = []
    if "own_gb" in offer:
        some.update(own_gb=some["gb"], own_cores=some["cores"])
    hours = wants(piece).get("hours")
    if hours and "clock" in offer:
        some["clock"] = _hours(hours)[0]
    if "vm_slots" in offer:                               # it lends VMs, even if all its slots are busy now
        some.update(vm_slots=max(1, offer["vm_slots"]),
                    macos_free=max(1, offer.get("macos_free", 0), wants(piece).get("mac_vms", 0)))
    return suits(piece, some, machine)


def suits(piece, offer, machine):
    """Can this machine run this piece now? Its system must match, full-speed work needs the owner away,
    and a VM piece needs a free VM slot and its image (or an image in a registry, which it can pull)."""
    if piece.get("os") and piece["os"] != machine.get("os"):
        return False
    if piece.get("full_speed") and not offer.get("away"):
        return False
    if offer.get("only_vm") and (not piece.get("vm") or piece.get("setup")):
        return False                       # others' work only inside a VM, and no setup on the Mac itself
    if not piece.get("vm") and not may_run_directly(piece, offer, machine):
        return False
    if piece.get("vm"):
        spec = json.loads(piece["vm"]) if isinstance(piece["vm"], str) else piece["vm"]
        if offer.get("vm_slots", 0) < 1:
            return False
        image, local = spec.get("image", ""), offer.get("vm_images") or {}
        if "vm_only" in offer and (piece.get("setup") or image not in (offer["vm_only"] or ())):
            return False                   # a Windows PC's sandbox: the usual Linux image, and no setup outside it
        if offer.get("only_vm"):
            # A stranger's image: only from a registry this Mac's owner trusts, never one of the owner's own
            # VMs, and what it runs is judged from its name, not from what the job says.
            if not trusted_image(image, offer.get("vm_registries") or ()):
                return False
            guest = guess_guest(image)
        else:
            if not is_registry_image(image) and image not in local:
                return False               # a local image only where it is; a registry image anywhere
            guest = local.get(image) or spec.get("guest") or "darwin"
        if guest == "darwin" and offer.get("macos_free", 0) < 1:
            return False                   # Apple's licence: at most two macOS VMs on one Mac
    if unmet(piece, offer):
        return False
    gb, cores = room(piece, offer)
    return piece["need_gb"] <= gb and piece["need_cores"] <= cores


def choose(waiting, offer, machine=None):
    """Which waiting piece goes to a machine making this offer.

    One moved to the front goes first, then the longest that suits it, so the
    short ones are left to fill the gaps at the end. Return None when nothing suits.
    """
    fits = [p for p in waiting if suits(p, offer, machine or {})]
    return max(fits, key=lambda p: (wants(p).get("first", 0), p["est_s"])) if fits else None


# --- keys -----------------------------------------------------------------

KEY_ACTIONS = ("status", "job", "readings", "submit", "put_pack", "get_pack", "pull", "beat", "done",
               "keys", "invite", "forget", "put_result", "get_result", "queue", "change_queue")


def key_may(kind, action, holds_pack=False):
    """May a key of this kind do this at the scheduler's door?

    `action` is one of KEY_ACTIONS:
      status     see the whole pool: every machine, what it offers, the jobs
      job        read one job: its commands and their output
      readings   read any machine's minute-by-minute record of what it could lend
      submit     give the pool a job (commands that run on every machine)
      put_pack   store a project pack
      get_pack   download a project pack; `holds_pack` says whether this
                 machine is running a piece of a job shipped with that pack
      pull       offer room and take a piece
      beat       say a piece is still running
      done       hand in a piece's result
      keys       list the group's keys
      invite     make a key for another machine
      forget     take a machine out of the group
      put_result send back what a piece wrote to $SPAREPOOL_OUT; `holds_pack`
                 here says whether this machine is running that piece now
      get_result download a piece's results
      queue      see the queue, and the tests it knows by name
      change_queue  move a job to the front, take one out, or keep a project's tests

    A send key belongs to someone who gives the pool work. Work is commands
    that run on every machine, so a send key is already trusted with
    everything.

    A lend key belongs to one machine that only takes work. The door already
    makes it speak only for that machine: it cannot touch another machine's
    pieces.
    """
    if kind == "send":
        return True
    if kind != "lend":
        return False
    if action in ("pull", "beat", "done"):
        return True                     # the machine's own work, and nothing else
    if action == "get_pack":
        return holds_pack               # a project's files only while it runs a piece of that project
    if action == "put_result":
        return holds_pack               # results only for the piece it is running, never another's
    # Not "status" (who else is in the pool and what they offer), not "job"
    # (other people's commands and output), not "submit" or "put_pack"
    # (giving work to every machine). A stolen lend key gets one machine's
    # share of work and nothing more.
    return False
