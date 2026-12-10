# Security

Scan every repository you own for known-vulnerable dependencies, one piece per
repository, and give a fuzzer the idle hours.

Replaces: per-seat scanning plans (GitHub Code Security $30 and Secret
Protection $19 per active committer a month; Snyk Team from $25 a month).
Those also scan your own code, track findings and open fixes; these recipes
only find known-vulnerable dependencies and crashes. Prices and sources:
[README](README.md#what-it-replaces-and-what-that-costs).

A piece **fails** when it finds something, and also when it could not run (a
missing tool, a clone that failed). Tell them apart in `./out`: a finding comes
with its JSON report; a piece that could not run has no report, or an empty
one.

## pip-audit across many repositories

**Ran here,** on two test repositories: 35 known vulnerabilities in pinned
`requests` and `urllib3`, 2 in `flask`; both pieces failed, as they should.

```sh
P='export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH";'
cmds=()
for repo in https://github.com/you/service-a https://github.com/you/service-b; do
  name=$(basename "$repo")
  cmds+=(--cmd "$P cd \"\$(mktemp -d)\" && git clone -q --depth 1 $repo repo && cd repo && uvx pip-audit -r requirements.txt --no-deps --disable-pip --format json -o \"\$SPAREPOOL_OUT/$name.json\"")
done
sparepool submit --direct --os darwin --name pip-audit --need-gb 1 "${cmds[@]}" --wait --results ./out
```

- Each lending machine needs `git` and [uv](https://docs.astral.sh/uv/)
  (`uvx` runs pip-audit without installing it); `pipx run pip-audit` works too.
- `--no-deps --disable-pip` reads the pinned versions as written, with no
  install, and needs every line pinned with `==`. For loose requirements drop
  both flags: pip-audit then resolves them in a fresh venv.
- Private repositories need a way to clone on the lending machine: in a friends
  pool, a read-only deploy key or token for those repositories only.

## npm audit

**Ran here:** one high-severity finding in a pinned `lodash`; the piece failed.

```sh
P='export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH";'
sparepool submit --direct --os darwin --name npm-audit --need-gb 1 \
  --cmd "$P cd \"\$(mktemp -d)\" && git clone -q --depth 1 https://github.com/you/web repo && cd repo && npm audit --json > \"\$SPAREPOOL_OUT/web-npm.json\"" \
  --wait --results ./out
```

`npm audit` reads `package-lock.json`, so the repository must have one.

## osv-scanner, for every ecosystem at once

**Not run here:** osv-scanner was not installed on the test Mac.

[osv-scanner](https://google.github.io/osv-scanner/) reads lock files of many
ecosystems (npm, PyPI, Go, Cargo, Maven and more) against the OSV database:

```sh
P='export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH";'
sparepool submit --direct --os darwin --name osv --need-gb 1 \
  --cmd "$P cd \"\$(mktemp -d)\" && git clone -q --depth 1 https://github.com/you/service-a repo && osv-scanner scan source --recursive --format json --output \"\$SPAREPOOL_OUT/service-a.json\" repo" \
  --wait --results ./out
```

Install it on each lending machine: `brew install osv-scanner`.

## A short fuzzing run

**Not run here:** the test Mac had no Go, and Python's atheris does not build
on macOS (it needs a libFuzzer that Apple's compiler does not ship).

Go's built-in fuzzer needs no libFuzzer, so it runs on a Mac as it is (and on
Windows, with the command rewritten for `cmd.exe`). One piece per fuzz target,
ten minutes each:

```sh
sparepool submit --ship --cwd . --direct --os darwin --name fuzz --need-gb 2 --cores 2 --limit-s 900 \
  --cmd 'export PATH="/usr/local/go/bin:/opt/homebrew/bin:$PATH"; go test -run=^$ -fuzz=^FuzzParse$ -fuzztime=10m ./parser; s=$?; cp -R parser/testdata "$SPAREPOOL_OUT/" 2>/dev/null; exit $s' \
  --cmd 'export PATH="/usr/local/go/bin:/opt/homebrew/bin:$PATH"; go test -run=^$ -fuzz=^FuzzDecode$ -fuzztime=10m ./codec; s=$?; cp -R codec/testdata "$SPAREPOOL_OUT/" 2>/dev/null; exit $s' \
  --wait --results ./out
```

A crash fails the piece, and the input that caused it comes back under
`./out/.../testdata/fuzz/`. Add it to your repository so it becomes a test.

For Python, run atheris in a throwaway Linux VM on a Mac with Tart. **Not
verified:** on an Apple Silicon Mac the VM is arm64 Linux, where atheris may
have no ready-made wheel. pip then builds it from source, which needs clang
with libFuzzer; the setup below installs clang, but whether Ubuntu's clang
package is enough was not checked.

```sh
sparepool submit --ship --cwd . --name fuzz-py --vm ghcr.io/cirruslabs/ubuntu:latest --need-gb 4 \
  --setup 'sudo apt-get update -q && sudo apt-get install -y -q python3-venv clang && python3 -m venv .venv && .venv/bin/pip install -q atheris' \
  --cmd '.venv/bin/python fuzz_parse.py -max_total_time=600 -artifact_prefix="$SPAREPOOL_OUT/"' \
  --wait --results ./out
```
