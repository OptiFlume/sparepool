# sparepool.dev

The project's website: one page (`index.html`) served by a Cloudflare Worker
(`worker.js`) on the `sparepool.dev` zone. The coordinator is not here: it is
`pool.sparepool.dev`, a Cloudflare Tunnel to `sparepool serve --hosted` (see
[deploy/README.md](../deploy/README.md)).

`https://sparepool.dev/install.py` serves the one-line installer
(`installer.mjs`): `install.py` from one release on GitHub, pinned by commit
and SHA-256, so a moved tag or a new push cannot change what that address
runs. When a release changes `install.py`, move the pin (the commands are in
`installer.mjs`) and run `node --test site/installer.test.mjs` with
`SPAREPOOL_SITE_ONLINE=1`; CI runs the same.

To publish a change, upload the files as one Worker named `sparepool-site`
(`worker.js` as the main module, which imports `installer.mjs`; `index.html`
as a text module), for example with Wrangler from this folder:

    npx wrangler deploy worker.js --name sparepool-site --compatibility-date 2026-12-01

The Worker's custom domain is `sparepool.dev`.
