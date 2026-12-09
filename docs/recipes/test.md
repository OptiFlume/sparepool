# Test

Run the suite across your machines instead of on paid runners or a browser
cloud. Run these from your project's folder.

Replaces: hosted CI minutes (GitHub Actions: Linux $0.006, Windows $0.010,
macOS $0.062 a minute) and browser clouds (BrowserStack Automate from $99 a
month billed annually; TestMu AI $39 per parallel session a month). Prices and
sources: [README](README.md#what-it-replaces-and-what-that-costs).

## A pytest suite, cut by how long each file takes

**Ran here.** 6 test files became 3 pieces of about 4 seconds each, from the
timings of an earlier run; all passed, in 12 seconds of wall time for 16
seconds of work.

```sh
python3 -m pytest -q --junitxml=junit.xml           # once, locally: how long each file takes
sparepool pytest --ship --python python3 --junit junit.xml --target-s 60 --wait
```

What it printed (with `--target-s 4` for the small test project):

```
2fbb026b: 6 test files in 3 pieces, 6 with a known time (expected work 11 s)
job 2fbb026b pytest app: 3 ok
  wall time 12 s; work done 16 s; cut off 0 times; lost 0 times
  memory per piece: most 0.03 GB, typical 0.03 GB
```

- `--target-s` groups short files into pieces of about that many seconds,
  because each piece pays to start Python again. A file longer than that is a
  piece by itself.
- If the suite needs packages, add
  `--setup "python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"`
  and `--python .venv/bin/python`.
- `--os here` (the default) keeps pieces on machines with this machine's
  system; `--os any` adds Windows.

## Playwright across browsers, WebKit included

**Not run here:** Playwright's browsers were not installed on the test Mac.

One piece per browser. A Mac runs real WebKit, the engine of Safari.

```sh
P='export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH";'
sparepool submit --ship --cwd . --os darwin --name e2e --need-gb 2 --cores 2 \
  --setup "$P npm ci && npx playwright install chromium firefox webkit" \
  --cmd "$P PLAYWRIGHT_JUNIT_OUTPUT_NAME=\"\$SPAREPOOL_OUT/chromium.xml\" npx playwright test --project=chromium --reporter=junit" \
  --cmd "$P PLAYWRIGHT_JUNIT_OUTPUT_NAME=\"\$SPAREPOOL_OUT/firefox.xml\" npx playwright test --project=firefox --reporter=junit" \
  --cmd "$P PLAYWRIGHT_JUNIT_OUTPUT_NAME=\"\$SPAREPOOL_OUT/webkit.xml\" npx playwright test --project=webkit --reporter=junit" \
  --wait --results ./out
```

- The project names are the ones in your `playwright.config`.
- A long suite: more pieces with `--shard=1/4`, `--shard=2/4`, and so on.
- The tests must reach the app they test. A site on the internet works from
  any machine; a dev server must start inside the piece (Playwright's
  `webServer` setting does that).

## A matrix across macOS versions

**Not run here:** it starts Tart VMs, which this test did not do.

Each piece runs in a throwaway VM of one macOS version, on a Mac whose owner
turned VMs on (`sparepool config vm_slots=1`) and has Tart.

```sh
for os in sonoma sequoia tahoe; do
  sparepool submit --name "tests-$os" --vm "ghcr.io/cirruslabs/macos-$os-xcode:latest" \
    --ship --cwd . --need-gb 8 --cores 4 \
    --cmd 'xcodebuild test -scheme MyApp -destination "platform=macOS" -resultBundlePath "$SPAREPOOL_OUT/result.xcresult"'
done
sparepool status
```

- Apple's licence allows at most two macOS VMs at once on a Mac, for
  development and testing on a Mac its owner owns or controls. sparepool never
  starts a third. Three versions on one Mac run two, then one.
- An image is a large download the first time on each Mac (tens of GB for the
  Xcode images); after that it is cloned in seconds.
- Linux: `--vm ghcr.io/cirruslabs/ubuntu:latest`, no two-VM limit.
