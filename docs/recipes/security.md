# Security

Scan every repository you own for known-vulnerable dependencies, one piece per
repository, and give a fuzzer the idle hours.

Replaces: per-seat scanning plans (GitHub Code Security $30 and Secret
Protection $19 per active committer a month; Snyk Team from $25 a month).
Those also scan your own code, track findings and open fixes; these recipes
only find known-vulnerable dependencies and crashes. Prices and sources:
[README](README.md#what-it-replaces-and-what-that-costs).

A piece that finds something **fails**, so `sparepool status` shows which
repositories need work, and the details come back in `./out`.

## pip-audit across many repositories

**Ran here,** on two test repositories: 35 known vulnerabilities in pinned
`requests` and `urllib3`, 2 in `flask`; both pieces failed, as they should.

```sh
cmds=()
for repo in https://github.com/you/service-a https://github.com/you/service-b; do
  name=$(basename "$repo")
  cmds+=(--cmd "cd \"\$(mktemp -d)\" && git clone -q --depth 1 $repo repo && cd repo && uvx pip-audit -r requirements.txt --no-deps --disable-pip --format json -o \"\$SPAREPOOL_OUT/$name.json\"")
done
sparepool submit --name pip-audit --need-gb 1 "${cmds[@]}" --wait --results ./out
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
P='export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH";'
sparepool submit --name npm-audit --need-gb 1 \
  --cmd "$P cd \"\$(mktemp -d)\" && git clone -q --depth 1 https://github.com/you/web repo && cd repo && npm audit --json > \"\$SPAREPOOL_OUT/web-npm.json\"" \
  --wait --results ./out
```

`npm audit` reads `package-lock.json`, so the repository must have one.

## osv-scanner, for every ecosystem at once

**Not run here:** osv-scanner was not installed on the test Mac.

[osv-scanner](https://google.github.io/osv-scanner/) reads lock files of many
ecosystems (npm, PyPI, Go, Cargo, Maven and more) against the OSV database:

```sh
P='export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH";'
sparepool submit --name osv --need-gb 1 \
  --cmd "$P cd \"\$(mktemp -d)\" && git clone -q --depth 1 https://github.com/you/service-a repo && osv-scanner scan source --recursive --format json --output \"\$SPAREPOOL_OUT/service-a.json\" repo" \
  --wait --results ./out
```

Install it on each lending machine: `brew install osv-scanner`.

## A short fuzzing run

**Not run here:** the test Mac had no Go, and Python's atheris does not build
on macOS (it needs a libFuzzer that Apple's compiler does not ship).

Go's built-in fuzzer runs on macOS and Windows as they are. One piece per fuzz
target, ten minutes each:

```sh
sparepool submit --ship --cwd . --name fuzz --need-gb 2 --cores 2 --limit-s 900 \
  --cmd 'go test -run=^$ -fuzz=^FuzzParse$ -fuzztime=10m ./parser; s=$?; cp -R parser/testdata "$SPAREPOOL_OUT/" 2>/dev/null; exit $s' \
  --cmd 'go test -run=^$ -fuzz=^FuzzDecode$ -fuzztime=10m ./codec; s=$?; cp -R codec/testdata "$SPAREPOOL_OUT/" 2>/dev/null; exit $s' \
  --wait --results ./out
```

A crash fails the piece, and the input that caused it comes back under
`./out/.../testdata/fuzz/`. Add it to your repository so it becomes a test.

For Python, run atheris in a throwaway Linux VM on a Mac with Tart:

```sh
sparepool submit --ship --cwd . --name fuzz-py --vm ghcr.io/cirruslabs/ubuntu:latest --need-gb 4 \
  --setup 'sudo apt-get install -y -q python3-venv && python3 -m venv .venv && .venv/bin/pip install -q atheris' \
  --cmd '.venv/bin/python fuzz_parse.py -max_total_time=600 -artifact_prefix="$SPAREPOOL_OUT/"' \
  --wait --results ./out
```
