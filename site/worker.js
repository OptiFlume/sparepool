// sparepool.dev: the project's website, one page, served by a Cloudflare Worker.
// The coordinator is elsewhere (pool.sparepool.dev); this Worker never sees a machine's key.
// Signing in and connecting machines: account.mjs.
import page from "./index.html";
import { account, isAccountPath } from "./account.mjs";
import { MAC_PACKAGE, installer } from "./installer.mjs";

const HEADERS = {
  "Content-Type": "text/html; charset=utf-8",
  "Cache-Control": "public, max-age=300",
  // The one script on the page (the Copy buttons) is allowed by its hash: page.test.mjs keeps the two in step.
  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; script-src 'sha256-DgkNX6rI0R1D804BtyMQ20lrZFfA8zylwV8H0rPI1oY='",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
};

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (isAccountPath(url.pathname)) {
      return account(request, env);
    }
    if (url.pathname === "/" || url.pathname === "/index.html") {
      return new Response(request.method === "HEAD" ? null : page, { headers: HEADERS });
    }
    if (url.pathname === "/install.py") {
      return installer(request);
    }
    if (url.pathname === "/sparepool.pkg") {
      return Response.redirect(MAC_PACKAGE, 302);
    }
    if (url.pathname === "/robots.txt") {
      return new Response("User-agent: *\nAllow: /\n", { headers: { "Content-Type": "text/plain" } });
    }
    return Response.redirect(url.origin + "/", 302);
  },
};
