# Running a hosted coordinator

A coordinator is the scheduler run for many groups at once. Anyone can make a
group on it with `sparepool create NAME --at https://pool.example.com`, with no
account. Each group sees only its own machines and work. The coordinator never
runs any work itself: it only hands pieces to the group's own machines.

What it needs:

- One small Linux server with Python 3.9 or newer. sparepool uses only the
  standard library.
- A name for it, such as `pool.example.com`, pointing at the server.
- [Caddy](https://caddyserver.com) in front. It gets and renews the public
  certificate, so machines check the coordinator as a browser checks a site,
  and no fingerprint is pinned.

Steps:

1. Install Caddy, and copy [Caddyfile](Caddyfile) to `/etc/caddy/Caddyfile`
   with your name in it.
2. Follow the three commands at the top of
   [sparepool.service](sparepool.service), then
   `sudo systemctl enable --now sparepool`.
3. From any machine: `sparepool create test --at https://pool.example.com`.

`--plain` makes sparepool speak unencrypted HTTP, so it refuses any address
but `127.0.0.1`: only Caddy, on the same machine, can reach it.

## Without a server: Cloudflare Tunnel

`pool.sparepool.dev` runs this way, on one Mac at no cost. The Mac connects out to
Cloudflare, so no port is opened and its address stays hidden.

1. Put your domain on Cloudflare, create a tunnel, and send your name to
   `http://127.0.0.1:7879` (Zero Trust, Networks, Tunnels).
2. Run the coordinator with its own folder, apart from any pool of your own:

       SPAREPOOL_HOME=~/.sparepool-coordinator sparepool serve --hosted --plain --port 7879 --pack-mb 95

3. Run `cloudflared tunnel run --token-file FILE`, with the tunnel's token in
   a file only you can read.

Cloudflare's free plan refuses uploads over 100 MB, so `--pack-mb 95` turns a
larger pack away with a clear message first. Cloudflare passes each caller's
own address on, so the limits per address keep working. Start both at login
(a LaunchAgent on a Mac), and keep the Mac awake: `caffeinate -s` in front of
the coordinator's command does that while it is plugged in.

`--closed` takes no new groups: those it has carry on, and may add machines.
`pool.sparepool.dev` is closed.

## Limits

Each group has its own limits, so one group cannot take over the coordinator:

| limit | default | what it counts |
| --- | --- | --- |
| `machines` | 25 | keys in the group, its owner's included |
| `waiting` | 20000 | pieces waiting to run |
| `jobs_per_hour` | 120 | jobs given in the last hour |

There are also limits that apply to every group, set in `Hosted` in
`sparepool/scheduler.py`:

- Each key may send 20 requests a second, with bursts of up to 200.
- A project pack may be at most 500 MB (`serve --pack-mb N` changes it).
- One address may make at most 3 groups an hour.

To change one group's limits, run this on the coordinator:

    sudo -u sparepool env SPAREPOOL_HOME=/var/lib/sparepool PYTHONPATH=/opt/sparepool \
      python3 -m sparepool limits GROUP machines=50

## What the coordinator holds

For each group, the coordinator keeps:

- its name;
- the sha256 of each key, never the key itself;
- its jobs, with their commands and output;
- the machines' minute-by-minute readings, for 30 days;
- the project packs that were sent with jobs.

A coordinator's operator can read all of this, so the group's owner is
trusting the operator. To trust no one, run your own scheduler instead: see
"Try it on one Mac" in the main README.
