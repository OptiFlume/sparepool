# Contributing to sparepool

Thank you for helping. sparepool is owned by OptiFlume LLC and licensed under
the Apache License, Version 2.0. What you contribute is licensed the same way.

## Sign off every commit

We use the [Developer Certificate of Origin](https://developercertificate.org/)
(DCO) instead of a contributor licence agreement. There is nothing to sign: you
add one line to each commit, saying you wrote the change or otherwise have the
right to give it under this project's licence.

```sh
git commit -s -m "Say what the change does"
```

`-s` adds a line like this, with the name and email address of the commit's
author:

```
Signed-off-by: Your Name <you@example.com>
```

A check on every pull request looks for that line, with the author's email
address, on each commit. To add it to commits you have already made:

```sh
git rebase --signoff main
git push --force-with-lease
```

## Before you open a pull request

- Run the tests on macOS: `python3 -m unittest discover -s tests -t .`
  They start real schedulers, agents and processes, and take about a minute.
- sparepool uses the Python standard library only and runs on the Python that
  ships with macOS (3.9). Please keep it that way.
- A change to how a machine gives room back belongs in `sparepool/policy.py`,
  with a test beside the others in `tests/`.
- Windows code: say in the pull request what `python -m sparepool selftest`
  printed on a Windows machine.

## Security

A piece runs as the lending machine's user and can read that user's files.
Please report a way around a key, the encrypted door or the give-back rules
privately, through GitHub's "Report a vulnerability" on this repository, not
in a public issue.
