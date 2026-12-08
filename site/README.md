# sparepool.dev

The project's website: one page (`index.html`) served by a Cloudflare Worker
(`worker.js`) on the `sparepool.dev` zone. The coordinator is not here: it is
`pool.sparepool.dev`, a Cloudflare Tunnel to `sparepool serve --hosted` (see
[deploy/README.md](../deploy/README.md)).

To publish a change, upload both files as one Worker named `sparepool-site`
(`worker.js` as the main module, `index.html` as a text module), for example
with Wrangler from this folder:

    npx wrangler deploy worker.js --name sparepool-site --compatibility-date 2026-12-01

The Worker's custom domain is `sparepool.dev`.
