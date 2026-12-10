// node --test site/page.test.mjs
// The home page: its one script is the one the Worker allows, and it shows the commands that exist.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const read = (name) => readFileSync(new URL(name, import.meta.url), "utf8");

test("the Content-Security-Policy allows exactly the page's script", () => {
  const scripts = [...read("./index.html").matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
  assert.equal(scripts.length, 1);
  const hash = "sha256-" + createHash("sha256").update(scripts[0]).digest("base64");
  assert.ok(read("./worker.js").includes(`script-src '${hash}'`), hash);
});

test("the home page leads to sign-in and to the install lines", () => {
  const html = read("./index.html");
  assert.match(html, /href="\/signin"/);
  assert.match(html, /curl -fsSL https:\/\/sparepool\.dev\/install\.py \| python3 -/);
  assert.match(html, /irm https:\/\/sparepool\.dev\/install\.py \| py -/);
  assert.doesNotMatch(html, /sparepool (create|invite|join) /);
});
