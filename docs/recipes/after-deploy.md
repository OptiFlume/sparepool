# After deploy

Check **your own** endpoints from your machines on a schedule: is it up, how
fast, how long until the TLS certificate ends, what DNS says.

Replaces: uptime monitors (UptimeRobot Solo $12 a month billed annually for
60-second checks; Better Stack 10 monitors at $0, 50 more for $21 a month
billed annually; Checkly Starter $24 a month billed annually). Prices and
sources: [README](README.md#what-it-replaces-and-what-that-costs).
They check from many regions, alert you, keep history and host status pages;
this checks from where your machines are, and alerting is up to you.

## The check

**Ran here,** against `https://sparepool.dev` and `https://pool.sparepool.dev`:
both answered 200, in 102 and 211 ms, with 88 days left on their certificates.

[`scripts/check.py`](scripts/check.py) uses Python's standard library only.
For each URL it prints one JSON line (status, time, TLS days left, DNS
addresses, the machine it ran on) and appends it to
`$SPAREPOOL_OUT/checks.jsonl`. It exits 1 if anything is wrong, so the piece
fails: a status of 400 or more, no answer, a DNS failure, or a certificate
ending within 14 days (`CHECK_TLS_WARN_DAYS`).

Copy it into a folder of its own, commit it, then:

```sh
sparepool submit --ship --cwd . --name checks --need-gb 0.25 \
  --cmd 'python3 check.py https://your-site.example https://api.your-site.example' \
  --cmd 'python3 check.py https://your-site.example https://api.your-site.example' \
  --wait --results ./out
```

```
{"addresses": ["203.0.113.10"], "from": "studio.local", "ms": 102, "ok": true, "problems": [], "status": 200, "tls_days_left": 88, "url": "https://your-site.example"}
```

Two pieces ask from up to two machines. sparepool does not yet put one piece
on each machine, so `from` says where each check ran.

## On a schedule

**Not run here:** no cron entry or launchd job was installed on the test Mac.

From the machine that sends work, every 5 minutes. With cron (`crontab -e`):

```
*/5 * * * * cd ~/checks && ~/.local/bin/sparepool submit --ship --cwd . --name checks --need-gb 0.25 --limit-s 120 --cmd 'python3 check.py https://your-site.example' --cmd 'python3 check.py https://your-site.example' --wait --results ~/checks/out >> ~/checks/log.txt 2>&1 || curl -fsS -d "sparepool: a check failed" https://your-alert-webhook.example
```

Or with launchd, in `~/Library/LaunchAgents/dev.you.checks.plist`, then
`launchctl load ~/Library/LaunchAgents/dev.you.checks.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>dev.you.checks</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string><string>-c</string>
    <string>cd ~/checks &amp;&amp; ~/.local/bin/sparepool submit --ship --cwd . --name checks --need-gb 0.25 --limit-s 120 --cmd 'python3 check.py https://your-site.example' --wait --results ~/checks/out</string>
  </array>
  <key>StartInterval</key><integer>300</integer>
  <key>StandardOutPath</key><string>/tmp/sparepool-checks.log</string>
  <key>StandardErrorPath</key><string>/tmp/sparepool-checks.log</string>
</dict>
</plist>
```

- `--wait` returns non-zero when a piece failed; that is where to hook your
  own alert (above, a POST to a chat or alert webhook of yours). A macOS
  notification (`osascript -e 'display notification ...'`) from cron usually
  does not show, because cron runs outside your login session.
- `--limit-s 120` ends a check that hangs, so runs do not pile up.
- If no machine has room for a while, checks wait. For checks that must run
  every few minutes, keep one machine lending at all times.
- Only check endpoints you own; every 5 minutes from a few machines is light,
  but it is still traffic to someone's server.
