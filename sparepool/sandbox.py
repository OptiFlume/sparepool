"""The sandbox a run gets when its sender names none: a throwaway Linux VM, on a Mac or a Windows PC.

What a run may do without one is the machine's to say (policy.may_run_directly). This file says
which VM, how big, what a test suite needs inside it, and why a run that is waiting waits.
"""
import hashlib
import json

from . import policy

IMAGES = {"linux": "ghcr.io/cirruslabs/ubuntu:latest", "darwin": "ghcr.io/cirruslabs/macos-sequoia-base:latest"}
USUAL = {"linux": (2.0, 2), "darwin": (4.0, 2)}          # GB and cores, when the sender gives no size
LEAST_GB = {"linux": 1.0, "darwin": 4.0}                 # less than this and the VM may not start


def vm_for(os_need):
    """The VM for work that must run on this system (None: any). Linux, unless the work asks for a Mac.
    None for Windows work: there is no sandbox that runs Windows."""
    if os_need == "win32":
        return None
    guest = "darwin" if os_need == "darwin" else "linux"
    return {"image": IMAGES[guest], "guest": guest}


def host_of(vm):
    """The system a machine must have to run this VM; None: any with a sandbox. A Windows PC's runs the usual
    Linux image and no other, and macOS runs only on a Mac: Apple's licence allows it on nothing else."""
    return None if vm == vm_for(None) else "darwin"


def size(vm, gb=None, cores=None):
    """The VM's memory and cores: what the sender asked for, or the usual."""
    usual_gb, usual_cores = USUAL[vm["guest"]]
    return max(LEAST_GB[vm["guest"]], usual_gb if gb is None else gb), usual_cores if cores is None else cores


# --- a Python test suite, in a VM that has only Python ----------------------

READY = " && : ready && "        # between getting the VM ready and the command itself; `command` and ui/app.js cut here

# An environment with pytest in it. A Mac's ready-made VM has it already; any other VM gets it here.
PYTEST_ITSELF = ("{ ! command -v apt-get || { sudo apt-get -qq update && sudo apt-get -qq -o DPkg::Lock::Timeout=120"
                 " install -y python3-venv; }; } >/dev/null && python3 -m venv ~/.sparepool-venv"
                 " && ~/.sparepool-venv/bin/pip install -q pytest")

# The same, then what the project says it needs. `sparepool pytest --setup` replaces it.
PYTEST = ("{ [ -x ~/.sparepool-venv/bin/pytest ] || { " + PYTEST_ITSELF + "; }; }"
          " && . ~/.sparepool-venv/bin/activate"
          " && for f in requirements.txt requirements-dev.txt requirements-test.txt;"
          " do [ ! -f $f ] || pip install -q -r $f || exit 1; done"
          " && if grep -qs '^.project.' pyproject.toml || [ -f setup.py ]; then pip install -q -e .; fi")


def prepared(setup, cmd):
    """`cmd`, run in the same shell after `setup`."""
    return setup + READY + cmd


def command(cmd):
    """What a piece runs, without what got its VM ready: the part worth showing."""
    return cmd.rsplit(READY, 1)[-1]


# --- the ready-made Linux VM a lending Mac keeps (vm.make_ready) ----------------

# Nothing here comes from a sender. Ubuntu's own updates are for machines that last: in a VM that lives minutes
# they only take its time, and hold the lock apt needs.
MAKE_READY = ("sudo systemctl mask --now apt-daily.timer apt-daily-upgrade.timer apt-daily.service"
              " apt-daily-upgrade.service unattended-upgrades.service >/dev/null 2>&1; " + PYTEST_ITSELF +
              # An empty machine-id: each copy makes its own at boot. With the same one, copies that run at the
              # same time could be given the same network address.
              " && sudo truncate -s 0 /etc/machine-id && sync")


def ready_name():
    """The ready-made VM's name. It changes with the image or the recipe, so an old one is never taken for new."""
    return "sparepool-ready-" + hashlib.sha256((IMAGES["linux"] + MAKE_READY).encode()).hexdigest()[:12]


# --- why a run waits -----------------------------------------------------------

SYSTEMS = {"darwin": "Mac", "win32": "Windows PC", "linux": "Linux machine"}
NOT_DIRECTLY = ("Waiting: no machine here allows work outside a sandbox. Its owner can, with "
                "`sparepool config allow_direct=1`.")
HERE_S = 300                     # a machine that asked for work this recently is here


def _unmet_by_all(piece, here):
    """Why none of these machines meets what a test wants (policy.WANTS), or ""."""
    want = policy.wants(piece)
    if want.get("machine"):
        here = [a for a in here if a["name"] == want["machine"]]
        if not here:
            return "Waiting for %s, which is not lending right now." % want["machine"]
    missing = [set(want.get("has") or ()) - set(a["offer"].get("has") or ()) for a in here]
    if all(missing):
        few = min(missing, key=len)
        return ("Waiting: no machine here says it has %s. The owner of one that does can, with `sparepool config "
                "has=\"%s\"`." % (" and ".join(sorted(few)), ", ".join(sorted(want["has"]))))
    here = [a for a, m in zip(here, missing) if not m]
    unmet = [policy.unmet(piece, a["offer"]) for a in here]
    if not all(unmet):
        return ""
    first = unmet[0][0]
    if all("hours" in u for u in unmet):
        return "Waiting for its hours, %s to %s." % tuple(policy.say_clock(t) for t in policy._hours(want["hours"]))
    if first == "alone":
        return "Waiting for another test on %s to finish: the two share %s." % (here[0]["name"], want["alone"])
    return "Waiting for %s to have room for %d more macOS VMs (Apple allows two on one Mac)." % (
        here[0]["name"], want["mac_vms"])


def why_waiting(pieces, status):
    """One line saying why no machine here can take the pieces still waiting, or "" if one can."""
    waiting = [p for p in pieces if p.get("state", "waiting") == "waiting"]
    if not waiting or any(p.get("state") == "running" for p in pieces):
        return ""
    here = [a for a in status["agents"]
            if a.get("offer") and not a["offer"].get("held") and status["now"] - a["seen"] < HERE_S]
    if not here:
        return "Waiting: no machine is lending right now."
    unmet = _unmet_by_all(waiting[0], here)
    if unmet:
        return unmet
    boxed = [p for p in waiting if p.get("vm")]
    able = [a for a in here if "vm_slots" in a["offer"]]
    if boxed and not able:
        return "Waiting: no machine here has a sandbox ready. On a machine that lends, run `sparepool sandbox`."
    allowing = [a for a in here if a["offer"].get("direct")]
    if len(boxed) < len(waiting) and not allowing:
        return NOT_DIRECTLY
    if any(policy.suits(p, a["offer"], a.get("machine") or {}) for p in waiting for a in here):
        return ""
    p = waiting[0]
    spec = json.loads(p["vm"]) if isinstance(p.get("vm"), str) else p.get("vm") or {}
    image = spec.get("image", "")
    if image and not policy.is_registry_image(image) and not any(image in (a["offer"].get("vm_images") or {}) for a in able):
        return ("Waiting: no machine here lends a VM called %s. The owner of one that has it can, with "
                "`sparepool config vm_local=1`." % image)
    if p.get("os") and not any((a.get("machine") or {}).get("os") == p["os"] for a in here):
        return "Waiting: no %s is lending right now." % SYSTEMS.get(p["os"], p["os"])
    if p.get("os") and not p.get("vm") and not any((a.get("machine") or {}).get("os") == p["os"] for a in allowing):
        return NOT_DIRECTLY.replace("machine", SYSTEMS.get(p["os"], "machine"))
    if any(a["offer"]["gb"] >= p["need_gb"] and a["offer"]["cores"] >= p["need_cores"]
           for a in (able if p.get("vm") else allowing)):
        if p.get("vm") and all(a["offer"]["vm_slots"] < 1 for a in able):
            return "Waiting: every sandbox here is in use."
        if p.get("full_speed"):
            return "Waiting for a machine that nobody is using, as this run asks."
        return "Waiting: no machine here can take it right now."
    need = "Waiting for room: it needs %g GB and %d cores. " % (p["need_gb"], p["need_cores"])
    most = max(able if boxed else allowing,
               key=lambda a: (a["offer"]["gb"], a["offer"]["cores"]))
    return need + "%s, the roomiest machine here, has %g GB and %d cores to spare right now." % (
        most["name"], most["offer"]["gb"], most["offer"]["cores"])
