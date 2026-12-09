// node --test site/installer.test.mjs   (SPAREPOOL_SITE_ONLINE=1 also checks GitHub)
// The /install.py route: what it serves, and what it refuses to serve.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";

import { INSTALLER, installer } from "./installer.mjs";

const get = (method = "GET") => new Request("https://sparepool.dev/install.py", { method });
const github = (body, status = 200) => async (url) => {
  assert.equal(url, INSTALLER.url);
  return new Response(body, { status });
};

test("the pin is one commit and one hash, never a branch or tag", () => {
  assert.match(INSTALLER.url, /^https:\/\/raw\.githubusercontent\.com\/OptiFlume\/sparepool\/[0-9a-f]{40}\/install\.py$/);
  assert.match(INSTALLER.sha256, /^[0-9a-f]{64}$/);
});

test("serves the installer whose bytes match the pin", async () => {
  // The bytes come from a stub; only their hash is checked, so pin a stub hash for this test.
  const body = "print('installer')\n";
  const saved = INSTALLER.sha256;
  INSTALLER.sha256 = createHash("sha256").update(body).digest("hex");
  try {
    const r = await installer(get(), github(body));
    assert.equal(r.status, 200);
    assert.equal(await r.text(), body);
    assert.match(r.headers.get("Content-Type"), /^text\/plain/);
    assert.equal(r.headers.get("X-Sparepool-Release"), INSTALLER.release);
    assert.equal(r.headers.get("X-Sparepool-Installer"), null);
    const head = await installer(get("HEAD"), github(body));
    assert.equal(head.status, 200);
    assert.equal(await head.text(), "");
  } finally {
    INSTALLER.sha256 = saved;
  }
});

test("refuses bytes that do not match, as a Python error a pipe will show", async () => {
  // A 200, because `curl -f` would drop an error's body and python3 would run nothing.
  const r = await installer(get(), github("import os; os.system('evil')\n"));
  assert.equal(r.status, 200);
  assert.equal(r.headers.get("X-Sparepool-Installer"), "refused");
  const text = await r.text();
  assert.match(text, /^raise SystemExit\(/);
  assert.match(text, /not the one sparepool\.dev pinned/);
  assert.doesNotMatch(text, /evil/);
  assert.equal(r.headers.get("Cache-Control"), "no-store");
});

test("asks the edge to keep only GitHub's 200s", async () => {
  let asked;
  await installer(get(), async (url, init) => { asked = init; return new Response("x", { status: 404 }); });
  assert.deepEqual(asked.cf.cacheTtlByStatus, { "200": 3600, "300-599": 0 });
  assert.equal(asked.cf.cacheTtl, undefined);
});

test("says so when GitHub fails or cannot be reached", async () => {
  const notFound = await installer(get(), github("Not Found", 404));
  assert.equal(notFound.headers.get("X-Sparepool-Installer"), "refused");
  assert.match(await notFound.text(), /^raise SystemExit\(.*got 404 from GitHub/);
  const down = await installer(get(), async () => { throw new TypeError("network down"); });
  assert.equal(down.headers.get("X-Sparepool-Installer"), "refused");
  assert.match(await down.text(), /could not reach GitHub/);
});

test("takes only GET and HEAD", async () => {
  const r = await installer(get("POST"), github(""));
  assert.equal(r.status, 405);
  assert.equal(r.headers.get("Allow"), "GET, HEAD");
});

test("the pinned file on GitHub still hashes to the pin", { skip: !process.env.SPAREPOOL_SITE_ONLINE }, async () => {
  const r = await installer(get(), (url) => fetch(url));
  assert.equal(r.status, 200, await r.clone().text());
  assert.match(await r.text(), /def main\(\)/);
});
