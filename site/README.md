# sparepool.dev

The project's website: one page (`index.html`) served by a Cloudflare Worker
(`worker.js`) on the `sparepool.dev` zone. The coordinator is not here: it is
`pool.sparepool.dev`, a Cloudflare Tunnel to `sparepool serve --hosted` (see
[deploy/README.md](../deploy/README.md)).

`https://sparepool.dev/install.py` serves the one-line installer
(`installer.mjs`): `install.py` from one release on GitHub, pinned by commit
and SHA-256, so a moved tag or a new push cannot change the script that
address hands out. What the script installs is not pinned: it downloads
sparepool's latest release, or the one named by `SPAREPOOL_REF`; if GitHub's
API and its release page both fail, the script stops with a message. If GitHub fails or sends other bytes,
the address answers with a one-line Python error that says so. When a release changes `install.py`, move the pin (the commands are in
`installer.mjs`) and run `node --test site/installer.test.mjs` with
`SPAREPOOL_SITE_ONLINE=1`; CI runs the same, so the Site check needs GitHub
to be reachable.

## Accounts: sign in, connect a machine, my machines

`account.mjs` serves `/signin`, `/connect` and `/machines`. People sign in with
a six-digit code sent by email (Cloudflare Email Service, from
`sign-in@sparepool.dev`) or with GitHub (the `sparepool` OAuth app of the
OptiFlume organisation). There are no passwords and no user table: the
session is a signed cookie holding `email:ADDRESS` or `github:ID`.

A machine runs `sparepool login`, which opens `/connect?request=…` in its own
browser; its owner presses Allow, and the browser returns a one-time proof to a
port on that machine. Without the proof the waiting machine gets no key, so a
link sent to someone else gives the sender nothing. With `--no-browser` the
machine shows a code instead: its owner types it on `/connect`, sees where the
machine asked from (the page warns when that is another network), and clicks
Allow.

Only an account's first machine may send work; the Allow page says which kind
this one is, and `/machines` switches sending on (after a second page that says
what it means) or off.

The Worker asks the coordinator with its own site key (`/site/lookup`,
`/site/allow`, `/site/machines`, `/site/forget`, `/site/may-send`); a machine's
key goes from the coordinator to the machine only.

The coordinator makes each sign-in code, keeps only a salted hash, and
counts every guess and every limit under its one lock (`/site/email-code`,
`/site/email-check`): Workers KV cannot count tries, since a burst of
guesses would each read the same count. A code lasts 10 minutes and five
wrong tries end it; an address gets five codes an hour, a network twenty,
and sixty guesses. Cookies are `__Host-` and each names what it is for.
Tests: `node --test site/*.test.mjs` and `tests/test_connect.py`.

To try it on one machine: a coordinator with a site key, the Worker under
`wrangler dev` (it simulates email and writes each message under
`.wrangler/tmp/email/`), and `sparepool login`. Use Chrome or Firefox:
the sign-in cookies are `Secure`, which Safari refuses on http://localhost.

    echo SOME-RANDOM-TEXT > /tmp/sp/site-token      # the coordinator's home
    SPAREPOOL_HOME=/tmp/sp SPAREPOOL_CONNECT_URL=http://localhost:8787/connect \
      sparepool serve --hosted --plain --port 7990
    printf 'SITE_TOKEN=SOME-RANDOM-TEXT\nSESSION_KEY=OTHER-TEXT\nCOORDINATOR=http://127.0.0.1:7990\n' > site/.dev.vars
    (cd site && npx wrangler dev)
    SPAREPOOL_HOME=/tmp/m sparepool login --at http://127.0.0.1:7990 --no-login

## Publishing

`wrangler.jsonc` holds the Worker (`sparepool-site`, custom domain
`sparepool.dev`, no workers.dev address), its email binding and its public
settings. Three
secrets are set once and never kept here:

    npx wrangler secret put SITE_TOKEN            # the same text as the coordinator's site-token file
    npx wrangler secret put SESSION_KEY           # any long random text; changing it signs everyone out
    npx wrangler secret put GITHUB_CLIENT_SECRET  # from the OAuth app's page on GitHub

Then, from this folder:

    npx wrangler deploy

Until `SESSION_KEY` and `SITE_TOKEN` are set the account pages say accounts are not open yet;
until `GITHUB_CLIENT_SECRET` is set only the email code is offered.
