# From first test to after deploy

The machines you already own, doing the work you pay vendors for, from first
test to after deploy.

One page per stage. Each has commands that work on today's sparepool, says
what it replaces, and says whether it **ran here** (on a real pool while this
page was written) or was **not run here**, and why.

| Stage | Recipe | What runs | Status |
| --- | --- | --- | --- |
| Build | [build.md](build.md) | a Docker image, a Swift build, a Python wheel; an Xcode app | Docker, Swift, wheel: ran here. Xcode app: not run here |
| Test | [test.md](test.md) | a pytest suite cut by junit timings; Playwright in three browsers; a matrix across macOS versions | pytest: ran here. Playwright, VM matrix: not run here |
| AI evals | [evals.md](evals.md) | batches of prompts through Ollama or MLX on Apple Silicon | Ollama: ran here. MLX: not run here |
| Security | [security.md](security.md) | pip-audit, npm audit, osv-scanner across repos; a short fuzzing run | pip-audit, npm audit: ran here. osv-scanner, fuzzing: not run here |
| Launch | [launch.md](launch.md) | a load test of **your own** site from several machines | locust: ran here. k6: not run here |
| After deploy | [after-deploy.md](after-deploy.md) | uptime, TLS and DNS checks of your own endpoints, on a schedule | checks: ran here. The schedule itself: not installed here |

## Two kinds of pool

- **Friends pool**: you and people you trust. It runs any work, so every
  recipe here is for a friends pool. This is what sparepool is today.
- **Public pool**: strangers. It is coming, and it will be narrow: only a
  built-in menu of checks (HTTP, TLS, DNS), and only against targets the
  sender has proven it owns. A stranger's machine can see everything sent to
  it, so secrets never go there.

## Before you start

These hold for every recipe.

- **Results.** Whatever a piece writes to `$SPAREPOOL_OUT` comes back:
  `--wait --results DIR` downloads it, or `sparepool results JOB` later.
- **PATH.** A Mac that lends from login runs pieces with launchd's short
  PATH (`/usr/bin:/bin:/usr/sbin:/sbin`). Tools from Homebrew, Docker Desktop,
  uv (`~/.local/bin`) or Go (`/usr/local/go/bin`) need them added at the front
  of the command, for example
  `export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH";`.
  Every recipe that needs it has it.
- **`--direct`.** Work runs in a throwaway Linux VM unless it says otherwise.
  Recipes that use something on the machine itself (Docker, Xcode, a model)
  say `--direct`, and go only to machines whose owner allows that:
  `sparepool config allow_direct=1` there.
- **`--os darwin`.** `submit` sends a piece to any system unless told, and a
  Windows PC runs pieces with `cmd.exe`. These commands are written for a Mac's
  `sh`, so they say `--os darwin`. Where a recipe has a Windows version, it says
  so.
- **Pieces can run twice.** When a machine's owner needs the room back, a
  piece is stopped and runs again later, maybe elsewhere. Keep pieces small
  and safe to repeat.
- **`--setup` runs once per machine per version of the project's files.** A
  new setup command with unchanged files does not run again on a machine that
  already set that version up. Change a file (or commit) to make it run.
- **Secrets.** A piece's command, its environment and its shipped files can be
  read on the machine that runs it. In a friends pool that is people you
  trust; still prefer short-lived, narrow tokens.
- **No choosing machines yet.** A piece goes to whichever machine has room.
  There is no way yet to send a piece to one named machine, or one piece to
  every machine.

## What it replaces, and what that costs

List prices as each vendor's own page showed them on **2026-12-09**, before
discounts and taxes. They change: follow the link for today's.

| Stage | Paid service | List price | Source |
| --- | --- | --- | --- |
| Build, test | GitHub Actions hosted runner, Linux 2-core | $0.006 a minute | [GitHub docs](https://docs.github.com/en/billing/reference/actions-runner-pricing) |
| Build, test | GitHub Actions hosted runner, Windows 2-core | $0.010 a minute | [GitHub docs](https://docs.github.com/en/billing/reference/actions-runner-pricing) |
| Build, test | GitHub Actions hosted runner, macOS 3- or 4-core | $0.062 a minute | [GitHub docs](https://docs.github.com/en/billing/reference/actions-runner-pricing) |
| Build, test | GitHub Actions larger runner, macOS 5-core (M2 Pro) | $0.102 a minute | [GitHub docs](https://docs.github.com/en/billing/reference/actions-runner-pricing) |
| Build, test | Xcode Cloud | 25 compute hours a month come with the Apple Developer Program; then US$49.99 a month for 100 hours, US$99.99 for 250, US$399.99 for 1,000 | [Apple](https://developer.apple.com/xcode-cloud/) |
| Test | BrowserStack Automate, Desktop | from $99 a month, billed annually | [BrowserStack](https://www.browserstack.com/pricing?product=automate) |
| Test | TestMu AI (formerly LambdaTest), Browser Cloud | $39 per parallel session a month, or $29 billed annually | [TestMu AI](https://www.testmuai.com/pricing/) |
| AI evals | Together AI, hosted Qwen3.5 9B | $0.17 per million input tokens, $0.25 per million output tokens | [Together AI](https://www.together.ai/pricing) |
| Security | GitHub Code Security | $30 per active committer a month | [GitHub](https://github.com/security/plans) |
| Security | GitHub Secret Protection | $19 per active committer a month | [GitHub](https://github.com/security/plans) |
| Security | Snyk Team | starting at $25 a month, for teams of up to 10 developers | [Snyk](https://snyk.io/plans/) |
| Launch | Grafana Cloud k6 | 500 virtual-user hours a month at $0; Pro from $0.15 per virtual-user hour, plus a $19 monthly platform fee | [Grafana](https://grafana.com/pricing/) |
| After deploy | UptimeRobot Solo | $12 a month billed annually, 60-second checks | [UptimeRobot](https://uptimerobot.com/pricing/) |
| After deploy | UptimeRobot Team | $39 a month billed annually, 100 monitors, 30-second checks | [UptimeRobot](https://uptimerobot.com/pricing/) |
| After deploy | Better Stack | 10 monitors at $0; 50 more for $21 a month billed annually ($25 monthly) | [Better Stack](https://betterstack.com/pricing) |
| After deploy | Checkly Starter | $24 a month billed annually, 50 uptime monitors, checks every minute | [Checkly](https://www.checklyhq.com/pricing/) |

**What sparepool does instead:** the same commands run on the spare room of
Macs and PCs you already own. sparepool charges nothing; the machines' power
and wear, and your time to look after them, are the cost.

**What the vendors give that this does not:**

- A clean machine for every run. A sparepool piece runs on a machine in daily
  use, unless it runs in a throwaway VM (`--vm`, Macs with Tart).
- Many places at once. Your machines are where you are: a load test is limited
  by your home's upload speed, and an uptime check from your house is not a
  check from Tokyo.
- Browsers, devices and OS versions you do not own.
- Dashboards, alerts, status pages, retention and someone to call.

## How these recipes were run

On 2026-12-09, on one Mac (Apple M4 Max, Xcode 26.2, Docker 29.2, Ollama
0.40.18), with a throwaway scheduler and one agent:

```sh
export SPAREPOOL_HOME="$(mktemp -d)"; echo "$SPAREPOOL_HOME"   # terminal 1
python3 -m sparepool serve --port 7990
export SPAREPOOL_HOME=<the folder terminal 1 printed>          # terminal 2, and every other terminal
python3 -m sparepool agent --scheduler https://127.0.0.1:7990
echo '{"scheduler": "https://127.0.0.1:7990"}' > "$SPAREPOOL_HOME/join.json"   # once: so submit finds it
```

That Mac was busy with other work, so its agent ran with
`sparepool config give_back=patient reserve_share=0 reserve_min_gb=0.5` and
the pieces asked for less memory (`--need-gb 0.1` to `0.5`) than the recipes
show. Every other part of each command is as written. With one agent, "several
machines" meant several pieces on the one Mac.
