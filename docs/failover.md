# When a machine fails or is slow

A long run spread over several machines should finish even when one of them
breaks, falls asleep or crawls. The scheduler handles five cases. None needs
setting up, apart from the retry count.

| What happens | What the scheduler does |
|---|---|
| A machine goes silent (asleep, unplugged, off the network) | After its 60 s lease runs out, its pieces go back in the queue. That machine gets them last. |
| A piece fails | It runs again on a machine it has not failed on, up to the job's retry count. It ends **flaky** if it then passes. |
| A machine fails several pieces in a row while the others pass theirs | It rests: no new work for 15 minutes. `sparepool status` says why. |
| A piece runs far longer than expected, and its job has nothing left waiting | An idle machine starts a second run. Whichever run finishes first counts, and the other machine is told to stop. |
| A machine cannot set the job's project up (`--setup` fails, or the project cannot be fetched) | Its pieces go to other machines, and it gets no more pieces of that job. |

## Retries

```sh
sparepool pytest --retries 1 ...    # the default for test suites
sparepool submit --retries 2 --cmd ...   # the default for other jobs is 0
```

A job file can say `"retries": 2`. The most is 5. Each new run goes to a
machine the piece has not failed on, unless no other machine here could take
it: one big enough (all its memory but the owner's reserve), of the right
system, and for `--full-speed` work, with its owner away. If no other machine
has taken it after 5 minutes, the machine it failed on may run it again. A piece that fails and then passes is reported as **flaky**, not ok. The
job's summary shows every run and the machine it ran on:

```
  FLAKY tests/test_sync.py: failed on studio (exit 1), then passed on kitchen-air
```

`sparepool status JOB` and the job's page in `sparepool ui` show the same
runs. A flaky piece does not fail the command (it exits 0), but it is listed so
you can fix it.

## Avoiding a bad machine

A machine is not to blame for a piece that fails everywhere. So it rests only
when three different pieces in a row failed on it **and** another machine
passed a piece in that time. A pass on that machine starts the count again.
The last machine here that can take work never rests.
While it rests, `sparepool status` shows a line like:

```
      resting, no new work for 840 s more: 3 pieces in a row failed here (…) while other machines passed theirs
```

## Second runs for slow pieces

What a piece is expected to take:

- `sparepool pytest` with `--junit` (or the times it remembers from earlier
  runs): the measured time of the piece's test files.
- Otherwise: the median time of the job's pieces that have finished, once
  three have.

A piece gets a second run once it has run more than twice its expected time,
and at least a minute past it. This only happens when its job has nothing left waiting,
so a second run never holds back work that has not started. Each piece gets
one second run at a time. The first run to pass wins. A run that fails while the
other is still going only drops out (it counts as a failure, so a later pass is
flaky); the other run decides. Only the winning run's results and output are
kept, and a second run's cut-offs never use up the piece's own.

## A machine that cannot set a project up

(GitHub issue 7.) The machine reports the setup's error for that job only. It
keeps taking other jobs' work. `sparepool status` lists it:

```
      no work from job 1a2b3c4d: this Mac could not prepare the project: setup exited 3: …
```

The job's pieces fail with that reason only when no other machine here could
take them.
