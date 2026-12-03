# sparepool

Run small pieces of work on the spare capacity of Macs you own, and give that
capacity back the moment you need it.

A Mac in daily use is idle most of the minute. sparepool measures what is
spare, sends it work that fits, and gets out of the way when its owner comes
back. One Mac runs a **scheduler**; every Mac that lends room runs an
**agent**; a job is a list of shell commands, each one a **piece**.

## Status

Early, and for **Macs you own only**.

- A piece is an ordinary shell command run as you. It can read anything you
  can. Whoever holds the pool's token can run commands on every Mac in the
  pool. Do not give the token, or a place in the pool, to anyone else.
- The scheduler listens on this Mac only unless you start it with
  `--host 0.0.0.0`.
- Not published. No licence has been chosen yet.

## Try it on one Mac

Needs nothing beyond the Python that ships with macOS (3.9 or later).

```sh
python3 -m sparepool capacity            # what this Mac could lend right now
python3 -m sparepool serve               # terminal 1: the scheduler
python3 -m sparepool agent               # terminal 2: lend this Mac's spare room
python3 -m sparepool submit --wait \
    --cmd "echo one" --cmd "echo two"    # terminal 3: a job of two pieces
python3 -m sparepool status
```

To add a second Mac: start the scheduler with `--host 0.0.0.0`, copy
`~/.sparepool/token` to the same path on the other Mac, and run
`python3 -m sparepool agent --scheduler http://<first-mac>:7878` there.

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

## How it is laid out

Each file is one part, and each part can be replaced without touching the rest.

| File | What it is | What could replace it |
| --- | --- | --- |
| `sparepool/policy.py` | **The rules**: what counts as spare, what to offer, which piece goes where, when to give room back. Numbers and the give-back rule are settings | More rules; later, a forecast per Mac |
| `sparepool/capacity.py` | Reads this Mac: memory by kind, memory pressure, how busy each core is, seconds since the owner touched it | Readers for Linux or Windows |
| `sparepool/runner.py` | The box one piece runs in. Today a process group at background priority | A virtual machine, for work you did not write |
| `sparepool/scheduler.py` | Jobs, pieces and leases in one SQLite file, behind a small HTTP door | A hosted scheduler; other stores |
| `sparepool/agent.py` | The loop on each Mac: read, give back if needed, ask for one more piece | |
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

While the owner is at the Mac, pieces run at background priority, which macOS
keeps on the efficiency cores and behind everything the owner does. When the
owner has been away for five minutes they are moved to full speed.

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

Two give-back rules ship today:

| Rule | Stops work when | Freezes work when |
| --- | --- | --- |
| `cautious` (default) | macOS says memory is critical, **or the memory kept for the owner is touched**, or a piece has been frozen longer than `pause_limit_s` | macOS gives a memory warning |
| `patient` | macOS says memory is critical, or a piece has been frozen longer than `pause_limit_s` | macOS gives a memory warning |

Settings are kept in `~/.sparepool/config.json`. A running agent re-reads the
file within a few seconds; a file it cannot use is reported and ignored. To
add a rule of your own, write a function beside `cautious` in `policy.py` and
name it in `GIVE_BACK`.

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

They start a real scheduler, a real agent and real processes; only the Mac's
readings are scripted.

## Not built yet

- Getting your code onto the other Mac (today the folder a piece runs in must
  already exist there).
- Results larger than the last few thousand characters a piece printed.
- Cutting a real job into pieces for you (a test suite, a build).
- A stronger box, and with it anyone's Macs but your own.
