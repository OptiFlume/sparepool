# sparepool

The machines you already own, doing the work you pay vendors for, from first
test to after deploy.

Made by [OptiFlume](https://optiflume.ai/?utm_source=sparepool&utm_medium=readme).

More and more software is written with AI agents, and writing it got fast.
Building, testing, evals, security checks and monitoring still take hours and
vendor bills. sparepool runs that work on the spare room of the Macs and PCs
you already have, and gives the room back the moment their owner needs it.

**Recipes for each stage**, with commands that run today and what each
replaces at the vendor's list price: [build](docs/recipes/build.md),
[test](docs/recipes/test.md), [AI evals on local models](docs/recipes/evals.md),
[security](docs/recipes/security.md), [launch](docs/recipes/launch.md),
[after deploy](docs/recipes/after-deploy.md). The costs side by side:
[docs/recipes](docs/recipes/README.md).

There are two kinds of pool:

- **Friends pool**: you and people you trust. It runs any work. This is
  sparepool today.
- **Public pool**: strangers. Coming, and it starts narrow: only a built-in
  menu of checks (HTTP, TLS, DNS), against targets the sender has proven it
  owns.

A **scheduler** holds the work. Every machine that lends room runs an
**agent**. A job is a list of shell commands, and each command is a
**piece**. Machines that lend can be Macs or Windows PCs, at home or anywhere
else.

## Get started

**1. Add a machine.** On a Mac, [download sparepool](https://sparepool.dev/sparepool.pkg)
and open it, or paste this into Terminal:

```sh
curl -fsSL https://sparepool.dev/install.py | python3 -
```

On Windows, in PowerShell, with Python from python.org:

```powershell
irm https://sparepool.dev/install.py | py -
```

**2. Press Allow.** Your browser opens: sign in, and the machine is yours. Do
the same on every machine you own. Your first one can send work; the others only
run it, until you say otherwise at
[sparepool.dev/machines](https://sparepool.dev/machines).

**3. Run something**, in a project folder:

```sh
sparepool test                  # this project's tests (pytest)
sparepool run "npm test"        # any command
```

Each run gets a fresh Linux VM on one of your machines, with your project's
git-tracked files in it, and the VM is deleted when it ends. A machine needs
`sparepool sandbox`, once (signing in offers it): a Mac with Apple silicon, or
a Windows PC with an Intel or AMD processor.

**That is all.** The rest, when you want it:

| Command | What it does |
| --- | --- |
| `sparepool` | how this machine stands, and what to do next |
| `sparepool ui` | your runs, machines and schedule, on a page in your browser |
| `sparepool schedule 10pm-7am` | lend only at night (or `away`: only while nobody is using it; or `any-time`) |
| `sparepool pause`, `sparepool lend` | stop lending now, and start again |
| `sparepool leave` | take this machine out |

Paste the install line again to update.

### Over SSH, or with no browser

`sparepool login --no-browser` shows a code to type at
[sparepool.dev/connect](https://sparepool.dev/connect) instead.

### Without an account

One machine makes a group; it then holds the group's owner key in
`~/.sparepool/key`, and whoever holds that key owns the group.

```sh
sparepool create our-macs
sparepool invite wifes-air          # its join code goes on your clipboard
```

A join code holds that machine's key, so it goes on your clipboard and into a
file only you can read (`~/.sparepool/invites/NAME.txt`), never onto the screen.
Send it to that machine like a password, and there:

```sh
curl -fsSL https://sparepool.dev/install.py | python3 - join CODE --lend
```

Without `--lend` the machine only **watches**: it reports what it could lend
and runs nothing until its owner runs `sparepool lend`.

Accounts and groups meet at `pool.sparepool.dev`, the coordinator OptiFlume runs
at no cost. It runs on one Mac, so it can be down for a while; your machines
wait and carry on when it is back. A project sent there can be at most 95 MB.
To use another coordinator, add `--at https://...`.

## Status

Early. Today sparepool is a **friends pool**: your own machines, and machines
of people you trust who have agreed.

- A piece is a shell command, run in a throwaway Linux VM. With `--direct`, on a
  machine whose owner allows that, it runs as that machine's user and can read
  anything that user can. Either way it can reach the machine's network, so run
  only work you wrote.
- **The public pool is coming, not open.** It will start with built-in checks
  only (HTTP, TLS, DNS) of targets the sender has proven it owns. A stranger's
  machine can see everything sent to it, so your code and your secrets never
  go there. What is built is the lending Mac's side: a stricter mode for
  lending to senders you do not know, inside throwaway VMs (see
  [Lending to strangers](#lending-to-strangers)), for a pool that you or
  someone you know runs.
- Every machine has **its own key**, and there are two kinds (see below). A
  lending machine's key cannot give the group work or see who else is in it.
- Every connection is encrypted:
  - A hosted coordinator is checked by its public certificate, as a browser
    checks a website.
  - A scheduler of your own makes its own certificate, and a joining machine
    trusts exactly that one.
- Groups on a coordinator never see each other's machines, jobs, output or
  readings. The coordinator's operator can see them all, as any service's
  operator can: [deploy/README.md](deploy/README.md) lists what it holds.
  For work no operator should see, run your own scheduler.
- Licensed under Apache 2.0 (see the end of this file); contributions are
  welcome, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Run your own scheduler

With the scheduler on one of your own Macs, nothing leaves your network.

### Try it on one Mac

Needs nothing beyond the Python that ships with macOS (3.9 or later).

```sh
git clone https://github.com/OptiFlume/sparepool.git && cd sparepool
python3 -m sparepool selftest            # prove this machine's layer works
python3 -m sparepool capacity            # what this Mac could lend right now
python3 -m sparepool serve               # terminal 1: the scheduler
python3 -m sparepool agent               # terminal 2: lend this Mac's spare room
python3 -m sparepool config allow_direct=1   # this Mac may run your own work without a sandbox
python3 -m sparepool submit --direct --wait \
    --cmd "echo one" --cmd "echo two"    # terminal 3: a job of two pieces
python3 -m sparepool status
```

### Add another machine

On the Mac that runs the scheduler, start it open to the home network and make
a key for the new machine:

```sh
python3 -m sparepool serve --host 0.0.0.0             # or --at-login: keep it running from every login on
python3 -m sparepool key add kitchen-air          # its join code goes on your clipboard
```

On the new machine (a Mac, or a Windows PC with Python 3.9 or later from
python.org), install sparepool (see [Get started](#get-started)), then:

```sh
sparepool selftest                     # prove this machine's layer works
sparepool join spj1....                # the code you were sent
```

`sparepool invite NAME` works here too, on the scheduler's Mac, once the
scheduler is running.

Joining checks it reached the right scheduler (by its certificate), stores the
key where only that user can read it, and starts the agent at every login.
**A new machine only watches**: it reports what it could lend and takes no
work, until its owner runs `sparepool lend`.

Its owner stays in charge of it:

| Command | What happens |
| --- | --- |
| `sparepool lend` | work runs when there is room, behind the owner while they work |
| `sparepool watch` | no work runs; it only reports what it could lend |
| `sparepool pause` | any running work is handed back at once, and none is taken |
| `sparepool leave` | the agent stops and no longer starts at login |
| `sparepool config` | this machine's rules (see Changing the rules) |
| `sparepool tests`, `sparepool queue` | the tests you can queue, and the queue (see One queue for all your tests) |

Once a minute each agent writes a line to `~/.sparepool/watch.jsonl`: what it
could have lent, what it was lending, whether the owner was there, power and
heat. That is the record of what a machine really has to spare.

The same line goes to the scheduler with the agent's next report, so the
pool's owner reads every machine's record in one place:

```sh
sparepool watch-report air              # the last 24 hours; --hours 168 for a week
sparepool status                        # adds each machine's last day
```

A machine sends nothing while it is asleep or off, so the report also says how
long it was silent, the longest stretch, and since when it has been silent;
its other numbers are shares of the minutes it was awake.

**These lines say when someone is at their computer.** `join` tells the
lending machine's owner so. The scheduler keeps 30 days of them, only a send
key can read them, and `sparepool forget NAME` deletes a machine's lines with
it. A machine that cannot reach the scheduler keeps up to a day of lines and
sends them when it can.

The join code holds the machine's key: send it like a password, and only to
that machine. `sparepool key list` shows every key and when its machine was
last seen; `sparepool key remove NAME` takes one away, and that machine is
refused from then on. `sparepool forget NAME` also takes the machine off the
pool's list; what it finished keeps its name in the jobs' history, and pieces
it was running go back to waiting when their leases run out. In a hosted
group, `sparepool forget NAME` does both, from any machine with a send key.

## Two kinds of key

| Kind | May | May not |
| --- | --- | --- |
| `lend` (default) | ask for work, say a piece is still running, hand in results, and fetch a project's files only while it runs a piece of that project | see the pool or anyone's jobs, give the pool work, store project files |
| `send` | everything | |

A piece is a command that runs on other machines, so a key that may give the
pool work is trusted with every machine in it. Only the scheduler's owner
holds one by default (`~/.sparepool/token`, or `~/.sparepool/key` for the
machine that made a hosted group); `sparepool invite NAME --send` makes
another, for your own laptop. With an account (`sparepool login`), your first
machine gets a `send` key and every later one a `lend` key; the website switches
one machine between the two. A lend key also speaks only for the
machine it was made for: it cannot keep, end or report another machine's
pieces. A stolen lend key gets one machine's share of work and nothing more.
The rule is `key_may` in `policy.py`.

## Run a test suite through it

```sh
python3 -m sparepool pytest --cwd ~/code/myproject --wait
```

This sends the project along and runs each piece in a throwaway Linux VM,
where it installs the project and its `requirements.txt` first, and pytest too
on a Mac that has not run `sparepool sandbox`. `--setup "..."` runs your own
command instead. To run on the machines
themselves: `--direct --python ~/code/myproject/.venv/bin/python`.

It cuts the suite into pieces by test file. Short files are grouped so a
piece lasts about four minutes, or one with `--direct` (`--target-s`), because
every piece pays to get ready again; a file longer than that is a piece by
itself. Give `--junit report.xml` from an earlier run so it knows how long
each file takes. The summary shows what failed, the slowest pieces and how
much memory each piece held.

## One queue for all your tests

List a project's tests in a file called `sparepool.tests.json`, at its top: what
each proves, where it runs, what must be there first, and how to run it.
[Sparepool's own](sparepool.tests.json) is an example.

```sh
sparepool tests                      # this project's tests, and which machine can run each
sparepool queue add unit site        # put two in the queue; --all for every one
sparepool queue                      # what runs, what waits and what for, what ended today
sparepool queue first JOB            # move one to the front
sparepool queue remove JOB           # take one out, or stop it
sparepool tests share                # your other machines may queue them too: PROJECT/unit
```

| Question | Field | What it says |
| --- | --- | --- |
| What is tested? | `proves` | one sentence a person can read |
| | `asks` | what to give when queueing it: `{"package": "the .pkg to test"}`, then `sparepool queue add mac package=FILE` |
| Where? | `in` | `sandbox` (a throwaway VM, the default), `copy` (the machine itself, in a copy of the project) or `folder` (the machine itself, in the folder that is there) |
| | `on` | `linux`, `mac`, `windows` or `any` |
| | `machine`, `folder` | only on this machine; for `folder`, where the project is there |
| | `memory_gb`, `cores`, `minutes` | the room it needs, and about how long it takes |
| What first? | `needs` | commands that must succeed just before it: `{"Python 3.12": "command -v python3.12"}`. One that fails ends the test as "not ready", not as failed |
| | `has` | what the machine's owner must say it has: `sparepool config has="xcode, test account"` |
| | `mac_vms` | macOS VMs the test starts itself: it waits until that many are free |
| | `alone` | tests that give the same name never run side by side on one machine |
| | `hours` | only then, the machine's own time: `22:00-07:00` |
| How? | `setup`, `run` | the commands; `"setup": "python"` gets pytest and the project's requirements |
| | `keep` | files and folders to send back (`sparepool results JOB`) |
| | `limit_minutes`, `retries` | when to stop it, and how often to try again |

A test in a `folder` remembers the commit it was queued for, and is "not ready" if
the folder has moved on by the time it runs. Queued from another checkout of the
same project on that machine, it tests that checkout.

**Your own tests on your own machine.** Work normally gives way as soon as you
need the memory. For tests you queue yourself, say on that machine:

```sh
sparepool config allow_direct=1 own_tests=1
```

Tests marked `"kept": true` then run there at full speed, however short memory is,
and are not stopped for it. Anyone who may send your pool work can mark a test
so: set it only where those are all you.

## Run work on a Mac that does not have the project

In a sandbox the project always travels with the job. With `--direct`, add
`--ship` and it does too:

```sh
python3 -m sparepool pytest --direct --cwd ~/code/myproject --ship \
    --setup "python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt" \
    --python .venv/bin/python --wait
```

- **What is sent:** the project's git-tracked files as they are right now.
  Changes you have not committed are included; files git does not track are
  not. Your repository is not changed.
- **Where it lands:** each Mac unpacks its own copy under
  `~/.sparepool/work/`. Pieces never run in your checkout, so you can keep
  editing while they run.
- **Setup:** the `--setup` command runs once per Mac per version of the
  project, under the same rules as any piece. If the Mac needs its room back
  the setup is stopped and starts again later, so it must be safe to run
  twice. Anything heavy that should outlive one version (a virtual
  environment, downloaded models) can go in the folder named by
  `$SPAREPOOL_CACHE`.
- **If setup fails on a Mac**, the pieces that Mac took are marked failed,
  with the end of the setup's output as the reason.

The last five copies are kept on each Mac; older ones are removed.

## What a piece can ask for

```sh
python3 -m sparepool run --os mac "swift test"         # on macOS, from any machine
python3 -m sparepool submit --os windows --direct --cmd "..."     # only on Windows
python3 -m sparepool pytest --cwd . --full-speed       # only where the owner is away
python3 -m sparepool submit --direct --cmd "..."       # on the machine itself, no sandbox
```

- `--os`: the system a piece must run on. Left out, or `linux` or `any`: a
  Linux sandbox. `mac`: a macOS one, on a Mac in your pool (about 33 GB the first
  time, and at most two at once on a Mac). `windows`: Windows itself, which no sandbox runs, so
  it needs `--direct` and an owner who allows that. `here`: this machine's
  system.
- `--direct`: no sandbox. It goes only to machines whose owner ran
  `sparepool config allow_direct=1`, because it can read their files.
- `--full-speed`: for work whose result depends on speed, such as tests with
  tight timings. It goes only to a machine whose owner is away, runs in front
  rather than behind, and is handed back to run elsewhere if the owner
  returns.

## Run each piece in a throwaway VM

Work runs in a throwaway Linux VM unless its sender says otherwise. A Mac gets
ready for that with `sparepool sandbox`. To choose another image, a piece can
run inside any fresh [Tart](https://tart.run) virtual machine on the
Mac that takes it, instead of on the Mac itself:

```sh
sparepool submit --vm ghcr.io/cirruslabs/macos-sequoia-base:latest --ship --cwd ~/code/app \
    --cmd "./run-ui-tests.sh" --need-gb 8 --cores 4 --wait --results ./out
```

- **On the lending Mac:** the image is cloned (seconds; a registry image is
  pulled once and kept), the clone boots with no window, the project is copied
  in, the command runs through Tart's guest agent, and the clone is stopped and
  deleted whatever happened. Nothing it does reaches the Mac's own files.
- **Which Macs:** those that have Tart (`sparepool sandbox` installs it; `sparepool
  config vm_slots=0` offers no VMs) and can get the image: a registry image
  (`ghcr.io/...`) can be pulled anywhere, a local VM's name only goes to the
  Macs that have it and whose owner allows that (`sparepool config vm_local=1`).
- **Size:** `--need-gb` and `--cores` are the VM's memory and cores (by default
  2 GB and 2 cores, or 4 GB and 2 with `--vm`). The VM is frozen, slowed and stopped like any other
  piece when the owner needs the room.
- **Apple's licence** lets a Mac run at most two macOS VMs at once, for
  development and testing, on a Mac its owner owns or controls. sparepool
  never starts a macOS VM past two on a Mac, counting the ones other tools
  started. Linux images (`ghcr.io/cirruslabs/ubuntu:latest`) are not limited.
- **The image** needs the Tart Guest Agent (Cirrus Labs' images have it).
  `--setup` runs inside each fresh VM before the command.
- **Results:** whatever a piece writes to `$SPAREPOOL_OUT` comes back. That
  works for every piece, VM or not: `--results DIR` with `--wait`, or
  `sparepool results JOB` later. Each Mac sends at most `results_mb` (200 MB)
  per piece; the scheduler keeps results for a week.

### On a Windows PC

`sparepool sandbox` gets a PC ready: it installs [QEMU](https://www.qemu.org)
with winget, fetches Ubuntu's own cloud image (about 600 MB) and puts pytest in
it. Windows's hypervisor must be on; the command says how if it is not.

- **What it runs:** the usual Linux sandbox, so a PC takes the same work as a
  Mac. Its Linux is x86-64 and a Mac's is arm64. `--vm` images and macOS go to
  Macs: Apple's licence allows macOS on Apple's own computers only.
- **What it can reach:** the internet, the PC's network and programs listening
  on the PC, even those that answer only to the PC itself, but not the PC's
  files. A PC therefore takes no strangers' work.

To make a PC **act as a Mac**, run `sparepool config act_as_mac=1` on it. What
you send from it then runs on macOS, on one of your Macs, unless you add
`--os any`. You need a Mac in your pool that lends.

## Lending to strangers

A pool can hold machines and senders you do not know. A Mac that joins one with
`--strangers` follows stricter rules, kept by the Mac itself (it checks every
piece again, whatever the scheduler sends). This mode is built, for a pool that
you or someone you know runs; it is not a public pool, and none is open. When
the public pool opens, it starts with the built-in check menu only (see
[Status](#status)).

```sh
sparepool join CODE --strangers --lend
```

- **Their work runs only inside a throwaway VM.** No command runs on the Mac
  itself; the project is shared with the VM read-only, and the VM is deleted
  when the piece ends.
- **Cut off from your home network.** The VM runs under Tart's Softnet: it can
  reach the internet, not your router, printer, NAS or other machines.
- **Images only from places you trust:** `ghcr.io/cirruslabs/` by default
  (`sparepool config vm_registries=ghcr.io/cirruslabs/,ghcr.io/your-org/`).
- **Linux VMs only** by default (`vm_macos=0`): Apple's licence allows macOS
  VMs for your own development and testing, not for running other people's
  work.
- A shipped project is unpacked on the Mac before the VM sees it: an entry
  that would reach outside its folder (an absolute path, a `..`, a link out, a
  path through a link) refuses the whole pack.

**Setup, once per Mac:** `brew install openai/tools/tart openai/tools/softnet`,
then give Softnet the rights it needs (it is a packet filter, so it runs as
root): `sudo chown root $(which softnet) && sudo chmod u+s $(which softnet)`.
Until both are there, a strangers Mac takes no work.

**What this does not protect.** The lending Mac's owner can see everything that
runs on their Mac, VM or not: your code, your data, any secret you pass in.
Send strangers only work you would publish. A stranger's Mac can also return a
wrong answer; for results that matter, run each piece on two Macs and compare.

## How it is laid out

Each file is one part, and each part can be replaced without touching the rest.

| File | What it is | What could replace it |
| --- | --- | --- |
| `sparepool/policy.py` | **The rules**: what counts as spare, what to offer, which piece goes where, when to give room back. Numbers and the give-back rule are settings | More rules; later, a forecast per Mac |
| `sparepool/sandbox.py` | Which sandbox a run gets, what a test suite needs inside it, and why a waiting run waits | Another kind of sandbox |
| `sparepool/vm.py`, `sparepool/qemu.py` | The sandbox itself: a Tart VM on a Mac, a QEMU one on a Windows PC | |
| `sparepool/hosts/` | **One file per system**: `mac.py` and `windows.py` read memory, processors, the owner's last key press, power and heat, and hold a piece (a process group on macOS, a Job Object on Windows) | `linux.py` |
| `sparepool/capacity.py`, `sparepool/runner.py` | The same on every system: a reading, and one piece held, watched, frozen and ended | A stronger box (another user, a virtual machine), for work you did not write |
| `sparepool/scheduler.py` | Groups, jobs, pieces, leases and keys in one SQLite file written ahead to a log (WAL), each group's waiting pieces also in memory by shape, behind a small HTTPS door that checks each key and keeps each group within its limits | Several schedulers, each owning a slice; other stores |
| `sparepool/door.py` | The scheduler's own certificate, and join codes that pin it (or, for a hosted coordinator, name it) | |
| `install.py`, `deploy/` | The one-line installer, and how to run a hosted coordinator behind Caddy | |
| `sparepool/login.py` | Starting the agent at login: a LaunchAgent on macOS, a Startup file on Windows | |
| `sparepool/selftest.py` | Proof, on the machine itself, that its layer works | |
| `sparepool/agent.py` | The loop on each Mac: read, give back if needed, ask for more pieces | |
| `sparepool/readings.py` | Each machine's minute-by-minute record of what it could lend, and its summary | Per-hour summaries sent instead, for very large pools |
| `sparepool/ship.py`, `sparepool/workspace.py` | Packing a project to send with a job, and each Mac's own copies of it | Fetching from a git remote; a shared build cache |
| `sparepool/adapters/` | Cutting one kind of work into pieces. Today: a pytest suite | Xcode builds, other test runners |
| `sparepool/cli.py` | The commands | |
| `sparepool/ui.py`, `sparepool/ui/` | `sparepool ui`: a page on `127.0.0.1` that does what the commands do, in plain HTML and JavaScript | A menu bar or tray icon that opens it |

How a piece moves: `waiting` → `running` → `ok` or `failed`. Two things send
it back to `waiting`: the Mac took its room back (**cut off**), or the Mac
went silent and its lease ran out (**lost**). Either way another Mac, or the
same one later, runs it again from the start, so a piece should be small and
safe to run twice.

## What giving room back means

Every few seconds the agent asks `should_yield` in `policy.py`, which answers:

- `keep`: carry on.
- `pause`: freeze every piece. The processor comes back at once; the memory
  stays held.
- `stop`: end the newest piece. Its memory comes back; its work is lost and
  runs again elsewhere.

While the owner is at the machine, pieces run at background priority: macOS
keeps them on the efficiency cores and behind everything the owner does, and
Windows runs them only when nothing else wants the processor. When the owner
has been away for five minutes they are moved to full speed.

**Laptops** follow two more rules, on top of whichever give-back rule they use.
Unplugged, work freezes and nothing new is offered; if it stays unplugged past
`pause_limit_s`, the work is stopped (`lend_on_battery=1` lends on battery
too). When macOS says the laptop is getting hot (heat above `max_heat`, "fair"
by default), work freezes until it cools; at "critical" it is stopped. A
fanless MacBook Air reaches "serious" under long full load. Windows gives no
heat verdict without administrator rights, so on Windows only power counts.

After giving room back, the agent waits a minute before asking for more work,
so a Mac on the edge does not start and stop the same piece over and over.

If the rule itself breaks, the agent freezes the work: when unsure, the
owner's Mac comes first.

## Changing the rules

The rules belong to each Mac's owner and can be changed at any time, with no
restart:

```sh
python3 -m sparepool config                      # show this Mac's settings and the rules on offer
python3 -m sparepool config give_back=patient    # switch the give-back rule
python3 -m sparepool config pause_limit_s=300 reserve_share=0.2
python3 -m sparepool config has="xcode"          # what a queued test may need and this machine has
python3 -m sparepool config own_tests=1          # your own queued tests do not give way (see the queue, above)
python3 -m sparepool config act_as_mac=1         # what is sent from here runs on macOS, on one of your Macs
python3 -m sparepool config --reset              # back to the defaults
```

**When it lends** has a command of its own, and a page in `sparepool ui`:

```sh
sparepool schedule                   # when this machine lends, in words
sparepool schedule away              # only while nobody is using it
sparepool schedule 10pm-7am          # only between those hours, its own time
sparepool schedule any-time          # whenever it has room (the default)
```

When its time ends, work still running there is handed back for another machine.

Two give-back rules ship today (on Windows, "macOS says" means Windows's memory
load: a warning from 90% in use, critical from 96%):

| Rule | Stops work when | Freezes work when |
| --- | --- | --- |
| `cautious` (default) | macOS says memory is critical, **or the memory kept for the owner is touched**, or a piece has been frozen longer than `pause_limit_s` | macOS gives a memory warning |
| `patient` | macOS says memory is critical, or a piece has been frozen longer than `pause_limit_s` | macOS gives a memory warning |

Settings are kept in `~/.sparepool/config.json`. A running agent re-reads the
file within a few seconds; a file it cannot use is reported and ignored. To
add a rule of your own, write a function beside `cautious` in `policy.py` and
name it in `GIVE_BACK`.

## How fast

`python3 bench/load.py` measures the scheduler on this machine. On a Mac Studio
(Mac16,9, 14 cores), 2026-12-04:

| Waiting pieces | Hand-outs a second | Heartbeats a second | Rebuilt after a restart |
| --- | --- | --- | --- |
| 100,000 | 13,500 | 38,000 | 0.1 s |
| 1,000,000 | 13,250 | 25,000 | 1.2 s |

Choosing a piece costs the same at any queue length, because the waiting
pieces are held in memory by shape (see `scheduler.py`). Before that change it
read every waiting piece: 3 hand-outs a second at 100,000 waiting.

`python3 bench/door.py` measures the door: the scheduler in its own process,
64 machines asking at once from eight other processes.

| How machines connect | Requests a second |
| --- | --- |
| A new encrypted connection per request (the door before) | 1,925 |
| One connection kept open per machine | 9,894 |
| Kept, with 5,000 more machines connected and quiet | 9,093 |

The door is one thread (asyncio), so a quiet machine costs one open
connection, not a thread. Machines also say less:

- **One heartbeat per machine** for all its pieces, every 15 seconds (a lease
  lasts a minute).
- **Asking less when there is nothing:** a machine that is given nothing asks
  again later, then later still, up to once a minute, and goes back to asking
  every tick as soon as it gets work. A watching or paused machine says it is
  there once a minute. The owner's `lend`, `watch` and `pause` act at once.

So a typical machine sends a request every 15 to 60 seconds, and one scheduler
can serve tens of thousands of machines. Its limit is then open connections:
the scheduler lifts its own open-file limit to 65,536. Beyond that comes
several schedulers, each with its own slice of machines and work (not built).

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

They start a real scheduler, real agents and real processes. Two tests drive
machines only through the real commands: one joins a second machine over the
encrypted door, and one makes a hosted group, invites a machine and runs work
on it. Only the readings that drive the rules are scripted. Every pull request
runs `sparepool selftest` and the whole suite on macOS and on Windows.

## Not built yet

- **Proof on a Windows PC in use.** `sparepool selftest` passes on GitHub's
  Windows machines on every pull request, but no Windows PC has yet lent while
  its owner worked on it.
- **A sandbox cut off from the home network**, except when lending to strangers,
  which only a Mac can. And one that runs Windows: until then, work that needs
  Windows runs as the PC's user, who must allow it.
- A machine that cannot set a project up still takes its pieces and fails them,
  where it should leave them for another machine.
- Pieces ask for more memory than they use (1 GB asked, 0.14 GB typical in
  a real Python test suite); the scheduler could learn it.
- The one-minute cool-down after giving room back is too short when the owner's
  work keeps pressing for longer.
- Linux machines.
- A piece is one shell command: `sh` on a Mac, `cmd.exe` on Windows. A job
  meant for both must use commands that work in both, such as
  `python -m pytest ...`. `--os` keeps a piece to one system.
- For an open pool of machines you do not know: each piece run on more than
  one machine with the results compared, and a record of which machines can be
  trusted. (The lending Mac's side of lending to strangers is built: see
  above. No public pool is open yet.)

## Licence

Copyright 2026 OptiFlume LLC. Licensed under the Apache License, Version 2.0;
see [LICENSE](LICENSE) and [NOTICE](NOTICE).
