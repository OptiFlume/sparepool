# Working on sparepool

People lend the spare room of their own Macs and PCs; sparepool runs tests and
builds on it. The parts and how a piece of work moves: "How it is laid out" in
[README.md](README.md). How to contribute: [CONTRIBUTING.md](CONTRIBUTING.md).

## Commands

```sh
python3 -m unittest discover -s tests -t .    # everything, about a minute and a half
python3 -m unittest tests.test_schedule       # one file
node --test site/*.test.mjs                   # the website
python3 -m sparepool --help                   # run it from here
packaging/mac/build.sh 0.0.0 /tmp/try.pkg     # the Mac download, unsigned
```

## What will surprise you

- **Standard library only, Python 3.9.** It runs on the Python macOS ships. No
  `match`, no `X | Y` types, no packages.
- **Every commit is signed off** (`git commit -s`), or the DCO check fails.
- **Tests never touch the real machine:** set `SPAREPOOL_HOME` (or patch
  `cli.HOME`) to a temporary folder, `TART_HOME` for VMs, and keep off the
  clipboard (`cli._to_clipboard`).
- **Keys and join codes never reach the screen, a log or a web page.** A join
  code goes to the clipboard and a file only its owner can read.
- **A lend key sees only its own machine.** `key_may` in `policy.py` decides;
  a new coordinator path needs a line there and a test that a lend key is refused.
- **Old agents stay out there.** The coordinator is updated first, so it must
  understand yesterday's agents and an agent must cope with yesterday's
  coordinator: a new field is one they may lack.
- **The check named "Windows selftest" is required** by main's rules. Do not rename it.
- **The website's one script is allowed by its hash** in `site/worker.js`;
  `site/page.test.mjs` says the new one when you change it.
- macOS memory pressure makes two join tests offer 0 GB on a busy Mac: run them
  again before looking for a bug.

## Change these together

| When you change | Also change |
| --- | --- |
| a command or option | the list at the top of `cli.py`, README (`tests/test_docs.py` checks every `sparepool` line in the docs) |
| a setting in `policy.DEFAULTS` | README, "Changing the rules" |
| `install.py` | after the release, the pin in `site/installer.mjs` |
| the version | `pyproject.toml` and `sparepool/__init__.py`, before the tag `vX.Y.Z` |

## Words people read

- An error says what happened and what to do next.
- Asking "are you sure" says what will be lost. The button names the act: "Remove it", not "OK".
- The same word everywhere: a button that says Pause leads to "Paused".
- A person sees "machine", "run", "pool". "Scheduler", "piece" and "lease" are for code and the long README.
- Waiting always says what for (`sandbox.why_waiting`).

## Tests

- Name the bug a test would catch, or leave it out.
- Wait for the thing itself, never a fixed time, unless the point is that nothing happens.
- No retries: find why.

## Releasing

Merge, update the live coordinator, tag `vX.Y.Z` (`release.yml` publishes), build and attach the Mac package, move
the pins in `site/installer.mjs`, deploy `site/` with `npx wrangler deploy`, then open the live pages.
