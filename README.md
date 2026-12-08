# sparepool

Run small pieces of work on the spare capacity of machines you and your
household own, and give that capacity back the moment its owner needs it.

A computer in daily use is idle most of the minute. sparepool measures what is
spare, sends it work that fits, and gets out of the way when its owner comes
back. One Mac runs a **scheduler**; every machine that lends room runs an
**agent**; a job is a list of shell commands, each one a **piece**. Machines
that lend can be Macs or Windows PCs.

## Status

Early, and for **machines in one household only**.

- A piece is an ordinary shell command, run as the machine's user. It can read
  anything that user can. Only lend a machine whose owner has agreed, and only
  run work you wrote.
- Every machine has **its own key**, and there are two kinds (see below). A
  lending machine's key cannot give the pool work or see who else is in it.
- The scheduler's door is encrypted, and a joining machine trusts exactly that
  scheduler's certificate. It listens on its own machine only unless started
  with `--host 0.0.0.0`.
- Licensed under Apache 2.0 (see the end of this file); contributions are
  welcome, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Try it on one Mac

Needs nothing beyond the Python that ships with macOS (3.9 or later).

```sh
git clone https://github.com/OptiFlume/sparepool.git && cd sparepool
python3 -m sparepool selftest            # prove this machine's layer works
python3 -m sparepool capacity            # what this Mac could lend right now
python3 -m sparepool serve               # terminal 1: the scheduler
python3 -m sparepool agent               # terminal 2: lend this Mac's spare room
python3 -m sparepool submit --wait \
    --cmd "echo one" --cmd "echo two"    # terminal 3: a job of two pieces
python3 -m sparepool status
```

## Add another machine

On the Mac that runs the scheduler, start it open to the home network and make
a key for the new machine:

```sh
python3 -m sparepool serve --host 0.0.0.0
python3 -m sparepool key add kitchen-air          # prints a join code
```

On the new machine (a Mac, or a Windows PC with Python 3.9 or later from
python.org), copy this folder there, then:

```sh
python3 -m sparepool selftest                     # Windows: py -m sparepool selftest
python3 -m sparepool join spj1....                # the code from above
```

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
it was running go back to waiting when their leases run out.

## Two kinds of key

| Kind | May | May not |
| --- | --- | --- |
| `lend` (default) | ask for work, say a piece is still running, hand in results, and fetch a project's files only while it runs a piece of that project | see the pool or anyone's jobs, give the pool work, store project files |
| `send` | everything | |

A piece is a command that runs on other machines, so a key that may give the
pool work is trusted with every machine in it. Only the scheduler's owner
holds one by default (`~/.sparepool/token`); `sparepool key add NAME --kind
send` makes another, for your own laptop. A lend key also speaks only for the
machine it was made for: it cannot keep, end or report another machine's
pieces. A stolen lend key gets one machine's share of work and nothing more.
The rule is `key_may` in `policy.py`.

## Run a test suite through it

```sh
python3 -m sparepool pytest --cwd ~/code/myproject --python ~/code/myproject/.venv/bin/python --wait
```

This cuts the suite into pieces by test file. Short files are grouped so a
piece lasts about a minute (`--target-s`), because every piece pays to start
Python and load the project again; a file longer than that is a piece by
itself. Give `--junit report.xml` from an earlier run so it knows how long
each file takes. The summary shows what failed, the slowest pieces and how
much memory each piece held.

## Run work on a Mac that does not have the project

Add `--ship` and the job carries the project with it:

```sh
python3 -m sparepool pytest --cwd ~/code/myproject --ship \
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
python3 -m sparepool submit --os win32 --cmd "..."     # only on Windows
python3 -m sparepool pytest --cwd . --full-speed       # only where the owner is away
```

- `--os`: the system a piece must run on (`darwin`, `win32`, `linux`), `here`
  for this machine's, or `any`. A test suite defaults to `here`; other jobs to
  `any`.
- `--full-speed`: for work whose result depends on speed, such as tests with
  tight timings. It goes only to a machine whose owner is away, runs in front
  rather than behind, and is handed back to run elsewhere if the owner
  returns.

## How it is laid out

Each file is one part, and each part can be replaced without touching the rest.

| File | What it is | What could replace it |
| --- | --- | --- |
| `sparepool/policy.py` | **The rules**: what counts as spare, what to offer, which piece goes where, when to give room back. Numbers and the give-back rule are settings | More rules; later, a forecast per Mac |
| `sparepool/hosts/` | **One file per system**: `mac.py` and `windows.py` read memory, processors, the owner's last key press, power and heat, and hold a piece (a process group on macOS, a Job Object on Windows) | `linux.py` |
| `sparepool/capacity.py`, `sparepool/runner.py` | The same on every system: a reading, and one piece held, watched, frozen and ended | A stronger box (another user, a virtual machine), for work you did not write |
| `sparepool/scheduler.py` | Jobs, pieces, leases and keys in one SQLite file written ahead to a log (WAL), the waiting pieces also in memory by shape, behind a small HTTPS door that checks each key | Several schedulers, each owning a slice; other stores |
| `sparepool/door.py` | The scheduler's own certificate, and join codes that pin it | |
| `sparepool/login.py` | Starting the agent at login: a LaunchAgent on macOS, a Startup file on Windows | |
| `sparepool/selftest.py` | Proof, on the machine itself, that its layer works | |
| `sparepool/agent.py` | The loop on each Mac: read, give back if needed, ask for more pieces | |
| `sparepool/readings.py` | Each machine's minute-by-minute record of what it could lend, and its summary | Per-hour summaries sent instead, for very large pools |
| `sparepool/ship.py`, `sparepool/workspace.py` | Packing a project to send with a job, and each Mac's own copies of it | Fetching from a git remote; a shared build cache |
| `sparepool/adapters/` | Cutting one kind of work into pieces. Today: a pytest suite | Xcode builds, other test runners |
| `sparepool/cli.py` | The commands | |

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
python3 -m sparepool config --reset              # back to the defaults
```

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

They start a real scheduler, real agents and real processes, and one test
joins a second machine through the real commands over the encrypted door; only
the readings that drive the rules are scripted. The Windows layer's arithmetic
is tested anywhere; its calls into Windows are proven by `sparepool selftest`
on a Windows machine.

## Not built yet

- **Proof on a Windows PC in use.** `sparepool selftest` passes on GitHub's
  Windows machines on every pull request, but no Windows PC has yet lent while
  its owner worked on it.
- **A stronger box.** A piece runs as the machine's user and can read their
  files. A separate user account per machine, then a virtual machine, before
  anyone's machine but your household's.
- A machine that cannot set a project up still takes its pieces and fails them,
  where it should leave them for another machine.
- Results larger than the last few thousand characters a piece printed.
- Pieces ask for more memory than they use (1 GB asked, 0.14 GB typical in
  a real Python test suite); the scheduler could learn it.
- The one-minute cool-down after giving room back is too short when the owner's
  work keeps pressing for longer.
- Linux machines, and work for Windows machines to do.
- The test suite on Windows. `selftest` passes there (checked on every pull
  request), but 21 of the 87 tests fail there, most because their pieces are
  Unix shell commands (`cat`, `;`, `\n` line endings).

## Licence

Copyright 2026 OptiFlume LLC. Licensed under the Apache License, Version 2.0;
see [LICENSE](LICENSE) and [NOTICE](NOTICE).
