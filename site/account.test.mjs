// node --test site/account.test.mjs
// Signing in on sparepool.dev and connecting a machine, against a fake mailer, GitHub and coordinator.
// The coordinator's side of codes and limits (one lock, every guess counted) is in tests/test_connect.py.
import assert from "node:assert/strict";
import { test } from "node:test";

import { account, esc, sameNetwork } from "./account.mjs";

const ORIGIN = "https://sparepool.dev";

function world() {
  const codes = new Map();       // email -> {code, tries}: the fake coordinator's sign-in codes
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
    EMAIL: { send: async (m) => { mail.push(m); return { messageId: "m" + mail.length }; } },
  };
  const fetcher = async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : {};
    if (url.startsWith("https://pool.test/")) {
      assert.equal(init.headers.Authorization, "Bearer test-site-token");
      asked.push([url.slice("https://pool.test".length), body]);
      const path = url.slice("https://pool.test".length);
      const json = (status, value) => new Response(JSON.stringify(value), { status });
      if (path === "/site/email-code") {
        if (world.limit && body.email === world.limit) return json(429, { error: "too many codes asked for; wait an hour" });
        const code = String(100000 + codes.size * 7919 % 900000);
        codes.set(body.email, { code, tries: 0 });
        return json(200, { code });
      }
      if (path === "/site/email-check") {
        const c = codes.get(body.email);
        if (!c) return json(410, { error: "that code ran out" });
        if (body.code.replace(/\D/g, "") === c.code) { codes.delete(body.email); return json(200, { account: "email:" + body.email }); }
        if (++c.tries >= 5) { codes.delete(body.email); return json(410, { error: "tried too often" }); }
        return json(400, { error: "that code is not right" });
      }
      if (path === "/site/lookup") {
        const m = machines.get(body.code.toUpperCase());
        return m ? json(200, m) : json(404, { error: "no machine is waiting with that code" });
      }
      if (path === "/site/allow") {
        const m = machines.get(body.code.toUpperCase());
        if (!m || m.allowed) return json(400, { error: "no machine is waiting with that code; it may have expired" });
        m.allowed = true;
        return json(200, { group: "g1", name: m.machine, ...(m.browser ? { port: m.port, proof: m.proof } : {}) });
      }
      if (path === "/site/machines") return json(200, { group: "g1", machines: [{ name: "air", kind: "send", created: 1, seen: null },
        { name: "mini", kind: "lend", created: 2, seen: null }] });
      if (path === "/site/may-send") return json(200, { name: body.name, send: body.send });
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
  return { env, codes, mail, asked, machines, jar, browse };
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
  assert.deepEqual(w.asked[0], ["/site/email-code", { email: "you@example.com", address: "203.0.113.5" }]);
  const asks = await w.browse("/signin/code");
  assert.match(asks.text, /you@example\.com/);
  const done = await w.browse("/signin/code", { form: { code: codeIn(w.mail[0]) } });
  assert.equal(done.to, "/connect");
  assert.ok(w.jar.has("__Host-sp") && !w.jar.has("__Host-sp_mail"));
  const page = await w.browse("/connect");
  assert.equal(page.status, 200);
  assert.match(page.text, /Signed in as you@example\.com/);
  assert.match(page.headers.get("Content-Security-Policy"), /form-action 'self'/);
  assert.equal(page.headers.get("Cache-Control"), "no-store");
});

test("a wrong code, a code tried too often, and too many codes are each said", async () => {
  const w = world();
  await w.browse("/signin/email", { form: { email: "a@example.com" } });
  const code = codeIn(w.mail[0]);
  const wrong = code === "000000" ? "111111" : "000000";
  for (let i = 1; i < 5; i++) assert.match((await w.browse("/signin/code", { form: { code: wrong } })).text, /not right/);
  assert.match((await w.browse("/signin/code", { form: { code: wrong } })).text, /tried too often/);
  assert.match((await w.browse("/signin/code", { form: { code } })).text, /ran out, or was tried too often/);
  assert.ok(!w.jar.has("__Host-sp"));
  world.limit = "b@example.com";
  const r = await w.browse("/signin/email", { form: { email: "B@example.com" } });
  world.limit = undefined;
  assert.equal(r.status, 429);
  assert.equal(w.mail.length, 1);                                    // no email for a refused code
});

test("one kind of signed cookie cannot stand in for another", async () => {
  const w = world();
  await w.browse("/signin/email", { form: { email: "a@example.com" } });
  w.jar.set("__Host-sp", w.jar.get("__Host-sp_mail"));                // the pending-email cookie, as a session
  assert.equal((await w.browse("/machines")).to, "/signin?next=/machines");
});

test("signing out takes a post from this site; a link cannot", async () => {
  const w = world();
  await signedIn(w);
  await w.browse("/signout");
  assert.ok(w.jar.has("__Host-sp"));
  await w.browse("/signout", { form: {} });
  assert.ok(!w.jar.has("__Host-sp"));
});

test("same network: IPv4 whole, IPv6 by its first 64 bits", () => {
  assert.ok(sameNetwork("203.0.113.5", "::ffff:203.0.113.5"));
  assert.ok(!sameNetwork("203.0.113.5", "203.0.113.6"));
  assert.ok(sameNetwork("2001:db8:1:2:aaaa::1", "2001:db8:1:2:bbbb:cccc:dddd:eeee"));
  assert.ok(sameNetwork("2001:db8::1", "2001:0db8:0:0:9::"));
  assert.ok(!sameNetwork("2001:db8:1:2::1", "2001:db8:1:3::1"));
  assert.ok(!sameNetwork("", ""));
  assert.ok(!sameNetwork("zz::", "yy::"));
  assert.ok(!sameNetwork("1:2:3:4:5:6:7:8:9", "1:2:3:4:5:6:7:8:9"));
  assert.ok(!sameNetwork(null, "1.2.3.4"));
});

test("an error inside a page is the site's own page, not the platform's", async () => {
  const w = world();
  await signedIn(w);
  w.env.EMAIL = null;
  await w.browse("/signout", { form: {} });
  const r = await w.browse("/signin/email", { form: { email: "a@example.com" } });
  assert.equal(r.status, 502);
  assert.match(r.text, /could not send the email/);
});

test("a cookie someone edited, or a post from another site, is refused", async () => {
  const w = world();
  await signedIn(w);
  const [body, mac] = w.jar.get("__Host-sp").split(".");
  const forged = Buffer.from(JSON.stringify({ a: "email:boss@example.com", l: "boss", e: 9e9 })).toString("base64url");
  w.jar.set("__Host-sp", forged + "." + mac);
  assert.equal((await w.browse("/machines")).to, "/signin?next=/machines");
  w.jar.set("__Host-sp", body + "." + mac);
  const before = w.asked.length;
  const csrf = await w.browse("/connect/allow", { form: { code: "ABCD-EFGH" }, origin: "https://evil.example" });
  assert.equal(csrf.status, 403);
  const cross = await w.browse("/connect/allow", { form: { code: "ABCD-EFGH" }, origin: "null", fetchSite: "cross-site" });
  assert.equal(cross.status, 403);
  assert.equal(w.asked.length, before);
  // A browser that posts this site's own form with Origin: null still gets through on Sec-Fetch-Site.
  const own = await w.browse("/connect/allow", { form: { code: "ABCD-EFGH" }, origin: "null", fetchSite: "same-origin" });
  assert.equal(own.status, 400);
  assert.equal(w.asked.length, before + 1);
});

test("a machine is looked up, shown with where it asked from, and allowed for the signed-in person", async () => {
  const w = world();
  await signedIn(w);
  w.machines.set("KXQR-7JMD", { machine: "kitchen-air", os: "darwin", created: Date.now() / 1000 - 60, address: "203.0.113.5", allowed: false });
  const seen = await w.browse("/connect", { form: { code: "kxqr-7jmd" } });
  assert.match(seen.text, /Allow kitchen-air\?/);
  assert.match(seen.text, /same network address as this browser/);
  assert.doesNotMatch(seen.text, /another network/);
  const far = await w.browse("/connect", { form: { code: "kxqr-7jmd" }, ip: "198.51.100.9" });
  assert.match(far.text, /on another network/);
  assert.match(far.text, /If someone sent you this code, stop/);
  const ok = await w.browse("/connect/allow", { form: { code: "kxqr-7jmd" } });
  assert.match(ok.text, /kitchen-air is now one of your machines/);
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
  assert.doesNotMatch(r.text, /<img src=x>|<script>|<b>/i);
  assert.match(r.text, new RegExp(esc("<img src=x>")));
});

const waiting = (extra) => ({ machine: "air", os: "darwin", created: Date.now() / 1000, address: "198.51.100.9",
  allowed: false, browser: true, port: 50123, proof: "p".repeat(43), ...extra });

test("a browser sign-in: one Allow button, then back to the machine, with no machine code typed", async () => {
  const w = world();
  w.machines.set("KXQR-7JMD", waiting());
  const first = await w.browse("/connect?request=KXQR-7JMD");
  assert.equal(first.to, "/signin?next=%2Fconnect%3Frequest%3DKXQR-7JMD");
  await w.browse("/signin/email", { form: { email: "you@example.com", next: "/connect?request=KXQR-7JMD" } });
  const back = await w.browse("/signin/code", { form: { code: codeIn(w.mail.at(-1)) } });
  assert.equal(back.to, "/connect?request=KXQR-7JMD");
  const shown = await w.browse(back.to);
  assert.match(shown.text, /Allow air\?/);
  assert.doesNotMatch(shown.text, /another network|Code from the machine/);
  assert.match(shown.headers.get("Content-Security-Policy"), /form-action 'self' http:\/\/127\.0\.0\.1:\*;/);
  const allowed = await w.browse("/connect/allow", { form: { code: "KXQR-7JMD" } });
  assert.equal(allowed.status, 303);
  assert.equal(allowed.to, "http://127.0.0.1:50123/callback?proof=" + "p".repeat(43));
});

test("a link never shows the Allow page of a typed code, or sends a browser anywhere but this computer", async () => {
  const w = world();
  await signedIn(w);
  w.machines.set("AAAA-BBBB", waiting({ browser: false }));
  const typed = await w.browse("/connect?request=AAAA-BBBB");
  assert.equal(typed.status, 404);
  assert.doesNotMatch(typed.text, /\/connect\/allow/);
  w.machines.set("CCCC-DDDD", waiting({ port: "80@evil.example" }));
  assert.equal((await w.browse("/connect/allow", { form: { code: "CCCC-DDDD" } })).status, 502);
  const plain = await w.browse("/machines");
  assert.doesNotMatch(plain.headers.get("Content-Security-Policy"), /127\.0\.0\.1/);
  assert.equal((await w.browse("/signin?next=/connect?request=<x>")).to, "/machines");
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

test("Allow says whether the machine will be able to send work", async () => {
  const w = world();
  await signedIn(w);
  w.machines.set("KXQR-7JMD", waiting({ send: true }));
  assert.match((await w.browse("/connect?request=KXQR-7JMD")).text, /first machine: it runs your work, and it can send work/);
  w.machines.set("KXQR-7JMD", waiting({ send: false }));
  assert.match((await w.browse("/connect?request=KXQR-7JMD")).text, /cannot send work unless you switch that on/);
});

test("sending is switched on after a page that says what it means, and off with one press", async () => {
  const w = world();
  await signedIn(w);
  const list = (await w.browse("/machines")).text;
  assert.match(list, /air<\/strong><br><span class="access">Sends and runs work/);
  assert.match(list, /mini<\/strong><br><span class="access">Runs work only/);
  const ask = await w.browse("/machines/send?name=mini");
  assert.match(ask.text, /run any command on all your other machines/);
  assert.ok(!w.asked.some(([path]) => path === "/site/may-send"));          // looking changes nothing
  assert.equal((await w.browse("/machines/send?name=nothing")).status, 404);
  assert.equal((await w.browse("/machines/send", { form: { name: "mini", send: "yes" } })).to, "/machines");
  assert.equal((await w.browse("/machines/send", { form: { name: "air", send: "no" } })).to, "/machines");
  assert.deepEqual(w.asked.filter(([path]) => path === "/site/may-send").map(([, b]) => [b.name, b.send]),
    [["mini", true], ["air", false]]);
  assert.equal((await w.browse("/machines/send", { form: { name: "mini", send: "perhaps" } })).status, 400);
  const forged = await w.browse("/machines/send", { form: { name: "mini", send: "yes" }, origin: "https://evil.example" });
  assert.equal(forged.status, 403);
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
  assert.match((await w.browse(`/auth/github/callback?code=good&state=${state}`)).text, /did not start here/);  // that try ended it
  const again = new URL((await w.browse("/auth/github?next=/machines")).to).searchParams.get("state");
  const done = await w.browse(`/auth/github/callback?code=good&state=${again}`);
  assert.equal(done.to, "/machines");
  assert.match((await w.browse("/machines")).text, /Signed in as @octo/);
  assert.equal(w.asked.at(-1)[1].account, "github:42");
});

test("a GitHub sign-in that did not start in this browser is refused", async () => {
  const w = world();
  const r = await w.browse("/auth/github/callback?code=good&state=anything");
  assert.equal(r.status, 400);
  assert.ok(!w.jar.has("__Host-sp"));
});

test("without its keys the site says accounts are not open, and GitHub is offered only when set up", async () => {
  const w = world();
  delete w.env.GITHUB_CLIENT_SECRET;
  assert.doesNotMatch((await w.browse("/signin")).text, /GitHub/);
  delete w.env.SITE_TOKEN;
  assert.equal((await w.browse("/signin")).status, 503);
});

test("a next page is only one of ours", async () => {
  const w = world();
  const r = await w.browse("/signin?next=https://evil.example");
  assert.match(r.text, /name="next" value="\/machines"/);
});

test("someone with no account is sent to a pool of their own, whichever way they came", async () => {
  const w = world();
  await signedIn(w);
  const ask = async (path, answer, init = {}) => {
    const headers = { Cookie: [...w.jar].map(([k, v]) => k + "=" + v).join("; "), "Sec-Fetch-Site": "same-origin" };
    return account(new Request("https://sparepool.dev" + path, { headers, ...init }), w.env, async () => answer);
  };
  const none = await ask("/machines", new Response(JSON.stringify({ group: null, machines: [] })));
  const refused = await ask("/connect/allow", new Response(JSON.stringify({ error: "this coordinator takes no new groups" }), { status: 403 }),
    { method: "POST", body: new URLSearchParams({ code: "KXQR-7JMD" }) });
  for (const [page, status] of [[none, 200], [refused, 403]]) {
    assert.equal(page.status, status);
    assert.match(await page.text(), /No new accounts for now[^]*href="\/#start"/);
  }
});

test("my machines says what each is doing", async () => {
  const w = world();
  await signedIn(w);
  const now = Date.now() / 1000;
  const machines = [{ name: "a", kind: "send", seen: now - 5, held: "", working: 2 }, { name: "b", kind: "lend", seen: now - 5, held: "paused", working: 0 },
    { name: "c", kind: "lend", seen: now - 7200, held: "", working: 0 }, { name: "d", kind: "lend", seen: now - 5, held: "", working: 0 },
    { name: "e", kind: "lend", seen: null }, { name: "f", kind: "lend", seen: now, held: "<b>outside its hours" }];
  const request = new Request("https://sparepool.dev/machines", { headers: { Cookie: [...w.jar].map(([k, v]) => k + "=" + v).join("; ") } });
  const text = await (await account(request, w.env, async () => new Response(JSON.stringify({ machines })))).text();
  for (const said of ["Working on 2 pieces", "Paused", "Not reachable for 2 hours", "Ready", "Not seen yet", "Not lending: &lt;b&gt;outside its hours"]) {
    assert.ok(text.includes(said), said);
  }
});
