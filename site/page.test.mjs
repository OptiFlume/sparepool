// node --test site/page.test.mjs
// The home page: its one script is the one the Worker allows, and it shows the commands that exist.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { MAC_PACKAGE } from "./installer.mjs";

const read = (name) => readFileSync(new URL(name, import.meta.url), "utf8");

test("the Content-Security-Policy allows exactly the page's script", () => {
  const scripts = read("./index.html").split("<script>").slice(1).map((s) => s.split("</script>")[0]);
  assert.equal(scripts.length, 1);
  const hash = "sha256-" + createHash("sha256").update(scripts[0]).digest("base64");
  assert.ok(read("./worker.js").includes(`script-src '${hash}'`), hash);
});

test("the home page leads to the install lines and to a pool of your own", () => {
  const html = read("./index.html");
  assert.match(html, /href="\/signin"/);
  assert.match(html, /curl -fsSL https:\/\/sparepool\.dev\/install\.py \| python3 -/);
  assert.match(html, /irm https:\/\/sparepool\.dev\/install\.py \| py -/);
  assert.match(html, /href="\/sparepool\.pkg"/);
  assert.match(html, /sparepool test/);
  assert.match(html, /sparepool invite NAME/);
  assert.doesNotMatch(html, /sparepool (create|login)/);      // ours takes no new groups or accounts
  assert.doesNotMatch(html, /runs as you/i);          // the sandbox is the default since 0.5.0
});

test("the Mac package comes from one release, never from the latest", () => {
  assert.match(MAC_PACKAGE, /^https:\/\/github\.com\/OptiFlume\/sparepool\/releases\/download\/v\d+\.\d+\.\d+\/sparepool\.pkg$/);
  assert.match(read("./worker.js"), /"\/sparepool\.pkg"/);
});
