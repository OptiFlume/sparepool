// node --test site/account.test.mjs
// Signing in on sparepool.dev and connecting a machine, against a fake KV, mailer, GitHub and coordinator.
import assert from "node:assert/strict";
import { test } from "node:test";

import { LIMITS, account, esc } from "./account.mjs";

const ORIGIN = "https://sparepool.dev";

function world() {
  const kv = new Map();
  const mail = [];
  const asked = [];
  const machines = new Map();     // code -> {machine, os, created, address, allowed}
  const env = {
    SESSION_KEY: "test-session-key",
    SITE_TOKEN: "test-site-token",
    COORDINATOR: "https://pool.test",
    MAIL_FROM: "sign-in@sparepool.dev",
    GITHUB_CLIENT_ID: "client-id",
    GITHUB_CLIENT_SECRET: "client-secret",
    ACCOUNTS: {
      get: async (k) => kv.get(k) ?? null,
      put: async (k, v) => void kv.set(k, v),
      delete: async (k) => void kv.delete(k),
    },
    EMAIL: { send: async (m) => { mail.push(m); return { messageId: "m" + mail.length }; } },
  };
  const fetcher = async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : {};
    if (url.startsWith("https://pool.test/")) {
      assert.equal(init.headers.Authorization, "Bearer test-site-token");
      asked.push([url.slice("https://pool.test".length), body]);
      const path = url.slice("https://pool.test".length);
      const json = (status, value) => new Response(JSON.stringify(value), { status });
      if (path === "/site/lookup") {
        const m = machines.get(body.code.toUpperCase());
        return m ? json(200, m) : json(404, { error: "no machine is waiting with that code" });
      }
      if (path === "/site/allow") {
        const m = machines.get(body.code.toUpperCase());
        if (!m || m.allowed) return json(400, { error: "no machine is waiting with that code; it may have expired" });
        m.allowed = true;
        return json(200, { group: "g1", name: m.machine });
      }
      if (path === "/site/machines") return json(200, { group: "g1", machines: [{ name: "air", kind: "send", created: 1, seen: null }] });
      if (path === "/site/forget") return json(200, { key: true, machine: false, holding: 0 });
    }
    if (url === "https://github.com/login/oauth/access_token") {
      assert.equal(body.client_secret, "client-secret");
      return new Response(JSON.stringify(body.code === "good" ? { access_token: "gho_x" } : { error: "bad_verification_code" }));
    }
    if (url === "https://api.github.com/user") return new Response(JSON.stringify({ id: 42, login: "octo" }));
    throw new Error("unexpected fetch " + url);
  };
  // A browser: keeps cookies, sends Origin on posts.
  const jar = new Map();
  const browse = async (path, { form, ip = "203.0.113.5", origin = ORIGIN, fetchSite } = {}) => {
    const headers = new Headers({ "CF-Connecting-IP": ip });
    if (jar.size) headers.set("Cookie", [...jar].map(([k, v]) => `${k}=${v}`).join("; "));
    let init = { method: "GET", headers };
    if (form) {
      headers.set("Origin", origin);
      if (fetchSite) headers.set("Sec-Fetch-Site", fetchSite);
      init = { method: "POST", headers, body: new URLSearchParams(form) };
    }
    const r = await account(new Request(ORIGIN + path, init), env, fetcher);
    for (const c of r.headers.getSetCookie()) {
      const [pair, ...attrs] = c.split("; ");
      const [k, v] = [pair.slice(0, pair.indexOf("=")), pair.slice(pair.indexOf("=") + 1)];
      if (attrs.includes("Max-Age=0")) jar.delete(k); else jar.set(k, v);
      assert.ok(attrs.includes("HttpOnly") && attrs.includes("Secure") && attrs.includes("SameSite=Lax"), c);
    }
    return { status: r.status, to: r.headers.get("Location"), text: await r.text(), headers: r.headers };
  };
  return { env, kv, mail, asked, machines, jar, browse };
}

const codeIn = (m) => m.text.match(/code is (\d{6})/)[1];

async function signedIn(w, email = "You@Example.com") {
  await w.browse("/signin/email", { form: { email, next: "/connect" } });
  const r = await w.browse("/signin/code", { form: { code: codeIn(w.mail.at(-1)) } });
  assert.equal(r.to, "/connect");
  return r;
}

test("sign in with an emailed code", async () => {
  const w = world();
  const first = await w.browse("/connect");
  assert.equal(first.to, "/signin?next=/connect");
  const r = await w.browse("/signin/email", { form: { email: " You@Example.com ", next: "/connect" } });
  assert.equal(r.to, "/signin/code");
  assert.equal(w.mail.length, 1);
  assert.equal(w.mail[0].to, "you@example.com");
  assert.deepEqual(w.mail[0].from, { email: "sign-in@sparepool.dev", name: "sparepool" });
  assert.match(w.mail[0].subject, /^\d{6} is your sparepool sign-in code$/);
  for (const v of w.kv.values()) assert.doesNotMatch(v, new RegExp(codeIn(w.mail[0])));   // only a hash is kept
  const asks = await w.browse("/signin/code");
  assert.match(asks.text, /you@example\.com/);
  const done = await w.browse("/signin/code", { form: { code: codeIn(w.mail[0]) } });
  assert.equal(done.to, "/connect");
  assert.ok(w.jar.has("sp") && !w.jar.has("sp_mail"));
  const page = await w.browse("/connect");
  assert.equal(page.status, 200);
  assert.match(page.text, /Signed in as you@example\.com/);
  assert.match(page.headers.get("Content-Security-Policy"), /form-action 'self'/);
  assert.equal(page.headers.get("Cache-Control"), "no-store");
});

test("a code is used once, and wrong codes run out", async () => {
  const w = world();
  await w.browse("/signin/email", { form: { email: "a@example.com" } });
  const code = codeIn(w.mail[0]);
  const wrong = code === "000000" ? "111111" : "000000";
  for (let i = 1; i < LIMITS.codeTries; i++) {
    assert.match((await w.browse("/signin/code", { form: { code: wrong } })).text, /not right/);
  }
  assert.match((await w.browse("/signin/code", { form: { code: wrong } })).text, /Too many wrong codes/);
  assert.match((await w.browse("/signin/code", { form: { code } })).text, /ran out/);    // the right one is gone too
  assert.ok(!w.jar.has("sp"));
});

test("codes sent to one address are limited", async () => {
  const w = world();
  for (let i = 0; i < LIMITS.codesPerEmail; i++) await w.browse("/signin/email", { form: { email: "a@example.com" } });
  const r = await w.browse("/signin/email", { form: { email: "A@example.com" } });
  assert.equal(r.status, 429);
  assert.equal(w.mail.length, LIMITS.codesPerEmail);
});

test("a cookie someone edited, or a post from another site, is refused", async () => {
  const w = world();
  await signedIn(w);
  const [body, mac] = w.jar.get("sp").split(".");
  const forged = Buffer.from(JSON.stringify({ a: "email:boss@example.com", l: "boss", e: 9e9 })).toString("base64url");
  w.jar.set("sp", forged + "." + mac);
  assert.equal((await w.browse("/machines")).to, "/signin?next=/machines");
  w.jar.set("sp", body + "." + mac);
  const csrf = await w.browse("/connect/allow", { form: { code: "ABCD-EFGH" }, origin: "https://evil.example" });
  assert.equal(csrf.status, 403);
  const cross = await w.browse("/connect/allow", { form: { code: "ABCD-EFGH" }, origin: "null", fetchSite: "cross-site" });
  assert.equal(cross.status, 403);
  assert.equal(w.asked.length, 0);
  // A browser that posts this site's own form with Origin: null still gets through on Sec-Fetch-Site.
  const own = await w.browse("/connect/allow", { form: { code: "ABCD-EFGH" }, origin: "null", fetchSite: "same-origin" });
  assert.equal(own.status, 400);
  assert.equal(w.asked.length, 1);
});

test("a machine is looked up, shown with where it asked from, and allowed for the signed-in person", async () => {
  const w = world();
  await signedIn(w);
  w.machines.set("KXQR-7JMD", { machine: "kitchen-air", os: "darwin", created: Date.now() / 1000 - 60, address: "203.0.113.5", allowed: false });
  const seen = await w.browse("/connect", { form: { code: "kxqr-7jmd" } });
  assert.match(seen.text, /Allow kitchen-air\?/);
  assert.match(seen.text, /from this network/);
  assert.doesNotMatch(seen.text, /another network/);
  const far = await w.browse("/connect", { form: { code: "kxqr-7jmd" }, ip: "198.51.100.9" });
  assert.match(far.text, /on another network/);
  assert.match(far.text, /If someone sent you this code, stop/);
  const ok = await w.browse("/connect/allow", { form: { code: "kxqr-7jmd" } });
  assert.match(ok.text, /kitchen-air is joining your group/);
  assert.deepEqual(w.asked.at(-1), ["/site/allow", { code: "kxqr-7jmd", account: "email:you@example.com", label: "you@example.com" }]);
  const again = await w.browse("/connect/allow", { form: { code: "kxqr-7jmd" } });
  assert.equal(again.status, 400);
  assert.match(again.text, /no machine is waiting/);
  assert.equal((await w.browse("/connect", { form: { code: "NOPE-NOPE" } })).status, 404);
});

test("machine names and addresses are shown as text, never as markup", async () => {
  const w = world();
  await signedIn(w);
  w.machines.set("AAAA-BBBB", { machine: "<img src=x>", os: "<b>", created: 0, address: "<script>", allowed: false });
  const r = await w.browse("/connect", { form: { code: "AAAA-BBBB" } });
  assert.doesNotMatch(r.text, /<img src=x>|<script>|<b>/);
  assert.match(r.text, new RegExp(esc("<img src=x>")));
});

test("my machines lists them and removes one", async () => {
  const w = world();
  await signedIn(w);
  const r = await w.browse("/machines");
  assert.match(r.text, /<strong>air<\/strong>/);
  const gone = await w.browse("/machines/forget", { form: { name: "air" } });
  assert.equal(gone.to, "/machines");
  assert.deepEqual(w.asked.at(-1), ["/site/forget", { account: "email:you@example.com", name: "air" }]);
});

test("sign in with GitHub", async () => {
  const w = world();
  const start = await w.browse("/auth/github?next=/machines");
  const to = new URL(start.to);
  assert.equal(to.origin + to.pathname, "https://github.com/login/oauth/authorize");
  assert.equal(to.searchParams.get("client_id"), "client-id");
  assert.equal(to.searchParams.get("redirect_uri"), ORIGIN + "/auth/github/callback");
  const state = to.searchParams.get("state");
  assert.match((await w.browse(`/auth/github/callback?code=good&state=other`)).text, /did not start here/);
  const done = await w.browse(`/auth/github/callback?code=good&state=${state}`);
  assert.equal(done.to, "/machines");
  assert.match((await w.browse("/machines")).text, /Signed in as @octo/);
  assert.equal(w.asked.at(-1)[1].account, "github:42");
});

test("a GitHub sign-in that did not start in this browser is refused", async () => {
  const w = world();
  const r = await w.browse("/auth/github/callback?code=good&state=anything");
  assert.equal(r.status, 400);
  assert.ok(!w.jar.has("sp"));
});

test("without its keys the site says accounts are not open, and GitHub is offered only when set up", async () => {
  const w = world();
  delete w.env.GITHUB_CLIENT_SECRET;
  assert.doesNotMatch((await w.browse("/signin")).text, /GitHub/);
  delete w.env.SESSION_KEY;
  assert.equal((await w.browse("/signin")).status, 503);
});

test("a next page is only one of ours", async () => {
  const w = world();
  const r = await w.browse("/signin?next=https://evil.example");
  assert.match(r.text, /name="next" value="\/connect"/);
});
