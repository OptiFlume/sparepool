# Your own Macs as one test farm

A few Macs at home, one scheduler on the Mac that is always on, and every other
Mac joined in one line. Jobs run in their spare room; each piece can run in a
throwaway Tart VM.

## 1. The scheduler, on the Mac that stays on

```sh
curl -fsSL https://raw.githubusercontent.com/OptiFlume/sparepool/main/install.py | python3 -
sparepool serve --host 0.0.0.0 --at-login
```

It runs now and from every login on; its log is `~/.sparepool/scheduler.log`.
Nothing leaves your network. `sparepool serve --not-at-login` stops it for good.

That Mac can lend too: join it like the others, below.

## 2. Each other Mac: one line in, one line out

On the scheduler's Mac, make a code for the new Mac (it goes on your clipboard):

```sh
sparepool key add kitchen-air
```

On the new Mac:

```sh
curl -fsSL https://raw.githubusercontent.com/OptiFlume/sparepool/main/install.py | python3 - join CODE --lend
```

That installs sparepool, joins, starts it at every login and lends at once.
Drop `--lend` to only watch first.

- `sparepool pause` hands everything back now; `sparepool lend` lends again.
- `sparepool leave` takes the Mac out (and `sparepool key remove kitchen-air` on
  the scheduler's Mac forgets its key).

## 3. Tart on the Macs that run VMs

```sh
sparepool sandbox
```

That installs Tart, fetches the Linux image and keeps a copy of it with pytest
already in, so runs start sooner. Run it again now and then: that brings the
copy up to date. A Mac with Tart offers VM room
(`sparepool config vm_slots=0` turns that off). A registry image
(`ghcr.io/cirruslabs/...`) is pulled there the first time. A local VM (one you
built with `tart clone` and set up by hand) goes only to the Macs that have it,
and only if their owner says so (`sparepool config vm_local=1`): whoever sends
work can read what is inside it.

## 4. Send work

```sh
cd ~/code/app

# Each piece in a fresh macOS VM, the project copied in, results back:
sparepool submit --vm ghcr.io/cirruslabs/macos-sequoia-base:latest --ship \
    --need-gb 8 --cores 4 --cmd "./ci/ui-tests.sh" --wait --results ./out

# Several pieces at once, one VM each (on as many Macs as have room):
sparepool submit --vm my-ready-image --ship --need-gb 8 --cores 4 \
    --cmd "./ci/run.sh part-1" --cmd "./ci/run.sh part-2" --wait --results ./out

# A Python suite cut into pieces, each in a fresh Linux VM:
sparepool pytest --wait

sparepool status                  # the Macs, what each offers, the jobs
sparepool results JOB --to ./out  # results of a job you did not wait for
```

Inside a piece, `$SPAREPOOL_OUT` is a folder: what is written there comes back
to `--results` (each piece in its own sub-folder). Use it for junit.xml,
screenshots and logs.

## What the lending Mac's owner sees

Nothing, mostly. Work runs behind them while they use the Mac and at full speed
when they are away; a VM is frozen the moment memory runs short and stopped if
it stays short, and its piece runs again elsewhere. `sparepool ui` shows what
the Mac lends and the buttons to pause it.

## Limits

- At most two macOS VMs on one Mac at a time (Apple's licence, for development
  and testing on Macs you own or control). Linux VMs are not limited.
- A VM piece's memory is the VM's: ask for what the image needs (`--need-gb`).
- Results: 200 MB per piece by default (`sparepool config results_mb=500` on
  the lending Mac), kept a week on the scheduler.
