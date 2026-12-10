# Build

Build on a spare Mac instead of a paid build minute. Run these from your
project's folder; `--ship` sends its git-tracked files, so the lending machine
needs only sparepool and the build tool.

Replaces: hosted build runners (GitHub Actions macOS at $0.062 a minute), Xcode
Cloud hours past the 25 that come with the Apple Developer Program. Prices and
sources: [README](README.md#what-it-replaces-and-what-that-costs).

## A Docker image

**Ran here.** The image built on the agent and `docker run` printed its output.

```sh
sparepool submit --ship --cwd . --direct --os darwin --name docker-build --need-gb 1 \
  --cmd 'export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"; docker build -q -t myapp:pool . && docker run --rm myapp:pool > "$SPAREPOOL_OUT/run.txt"' \
  --wait --results ./out
```

- The machine needs Docker running. Docker's memory is its VM's, not the
  piece's, so `--need-gb` does not hold it back: lend Docker only on machines
  with room to spare.
- To keep the image, push it from the piece (`docker push`). That needs a
  registry login on that machine: in a friends pool only, with a token that can
  push to that one repository and nothing else.
- An image built on an Apple Silicon Mac is `linux/arm64`. Add
  `--platform linux/amd64` for x86 servers (slower: emulated).

## A Swift package, or an Xcode app

**Swift package: ran here.** The binary came back in `./out` and ran.
**Xcode app: not run here** (no app project in the test).

```sh
sparepool submit --ship --cwd . --direct --os darwin --name swift-build --need-gb 2 --cores 2 \
  --cmd 'swift build -c release && cp "$(swift build -c release --show-bin-path)/hello" "$SPAREPOOL_OUT/"' \
  --wait --results ./out
```

For an app, the same with `xcodebuild`, one piece per scheme or destination:

```sh
sparepool submit --ship --cwd . --direct --os darwin --name ios-build --need-gb 4 --cores 4 \
  --cmd 'xcodebuild -scheme MyApp -destination "generic/platform=iOS Simulator" -derivedDataPath "$SPAREPOOL_CACHE/dd" build' \
  --wait
```

- The lending Mac needs the Xcode your project needs. Signing for a device or
  the App Store needs your certificates on that Mac: keep that on your own
  Macs.
- `$SPAREPOOL_CACHE` outlives each version of the project, so derived data is
  reused from build to build.
- For a clean machine each time, add `--vm ghcr.io/cirruslabs/macos-sequoia-xcode:latest`
  (see [test.md](test.md#a-matrix-across-macos-versions)).

## A Python wheel

**Ran here.** `demo-0.1.0-py3-none-any.whl` came back in `./out`.

```sh
sparepool submit --ship --cwd . --direct --os darwin --name wheel --need-gb 1 \
  --setup 'python3 -m venv .venv && .venv/bin/python -m pip install -q --upgrade pip build' \
  --cmd '.venv/bin/python -m build --wheel --outdir "$SPAREPOOL_OUT" .' \
  --wait --results ./out
```

- Build in a venv with a current pip. The pip that comes with macOS's Python
  (21.2) builds a wheel named `UNKNOWN-0.0.0` from a modern `pyproject.toml`.
- Wheels with compiled parts need one job per system. On Windows the command
  runs in `cmd.exe`, so it needs Windows paths (not run here: no Windows PC in
  the test):

  ```sh
  sparepool submit --ship --cwd . --direct --os win32 --name wheel-win --need-gb 1 \
    --setup 'python3 -m venv .venv && .venv\Scripts\python -m pip install -q --upgrade pip build' \
    --cmd '.venv\Scripts\python -m build --wheel --outdir %SPAREPOOL_OUT% .' \
    --wait --results ./out
  ```

  In a piece on Windows, `python3` is the agent's own Python.
