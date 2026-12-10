// sparepool.dev accounts: sign in with a code sent by email, or with GitHub, then connect your machines.
//
// The coordinator (pool.sparepool.dev) holds every key. This Worker has a key of its own, the site key,
// and with it may only ask the coordinator for a few things: a sign-in code to email and whether a code
// someone typed is right; and for the person signed in, the machine waiting with a code, allowing it into
// their group, their machines, and forgetting one. A machine's key goes from the coordinator to the
// machine and never passes through here.
//
// The coordinator keeps the codes and counts every guess and every limit under one lock: Workers KV
// cannot, as a burst of guesses would each read the same count of tries.
//
// Bindings (wrangler.jsonc): EMAIL (send_email); COORDINATOR, GITHUB_CLIENT_ID, MAIL_FROM (vars);
// SITE_TOKEN, SESSION_KEY, GITHUB_CLIENT_SECRET (secrets).

export const LIMITS = {
  codeSeconds: 600,          // an emailed code lasts 10 minutes (the coordinator's EMAIL_CODE_S)
  sessionSeconds: 30 * 86400,
};

// Cookie names: __Host- means only this exact host, over HTTPS, may set them, so no subdomain can.
const SESSION = "__Host-sp", MAIL = "__Host-sp_mail", GITHUB = "__Host-sp_gh";

const PATHS = new Set(["/signin", "/signin/email", "/signin/code", "/signout", "/auth/github", "/auth/github/callback",
  "/connect", "/connect/allow", "/machines", "/machines/forget", "/machines/send"]);
const NEXT = new Set(["/connect", "/machines"]);
const SYSTEMS = { darwin: "a Mac", win32: "a Windows PC", linux: "a Linux machine" };
const EMAIL = /^[^\s@<>"',;()]{1,64}@[a-z0-9.-]{1,100}\.[a-z]{2,24}$/;   // as the coordinator's EMAIL

// --- small helpers -----------------------------------------------------------------------------------

const enc = new TextEncoder();

function b64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function fromB64url(text) {
  const bin = atob(text.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

async function sign(key, text) {
  const k = await crypto.subtle.importKey("raw", enc.encode(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return b64url(new Uint8Array(await crypto.subtle.sign("HMAC", k, enc.encode(text))));
}

function same(a, b) {                                   // compares without stopping at the first difference
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}

function random(bytes = 32) {
  return b64url(crypto.getRandomValues(new Uint8Array(bytes)));
}

export function esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

// A signed cookie value: base64url(JSON) + "." + HMAC. It names what it is for, so one kind cannot be
// passed off as another. Tampered, expired or other-purpose values read as null.
async function seal(env, purpose, value, seconds) {
  const body = b64url(enc.encode(JSON.stringify({ ...value, p: purpose, e: Math.floor(Date.now() / 1000) + seconds })));
  return body + "." + (await sign(env.SESSION_KEY, body));
}

async function unseal(env, purpose, text) {
  if (!text || !env.SESSION_KEY) return null;
  const [body, mac] = text.split(".");
  if (!body || !mac || !same(mac, await sign(env.SESSION_KEY, body))) return null;
  try {
    const value = JSON.parse(new TextDecoder().decode(fromB64url(body)));
    return value.p === purpose && value.e > Date.now() / 1000 ? value : null;
  } catch {
    return null;
  }
}

function cookies(request) {
  const out = {};
  for (const part of (request.headers.get("Cookie") || "").split(";")) {
    const i = part.indexOf("=");
    if (i > 0) out[part.slice(0, i).trim()] = part.slice(i + 1).trim();
  }
  return out;
}

function cookie(name, value, seconds) {
  return `${name}=${value}; Path=/; Max-Age=${seconds}; HttpOnly; Secure; SameSite=Lax`;
}

// A machine signing in through the browser: its page, remembered while the person signs in.
const REQUEST = /^\/connect\?request=[A-Z2-9]{4}-[A-Z2-9]{4}$/;

function nextPath(text) {
  return NEXT.has(text) || REQUEST.test(text || "") ? text : "/machines";
}

// How a person adds a machine, wherever it is said.
// Alone, the installer starts a pool on the machine itself; `login` is what joins it to an account.
const ADD = `<div class="card">
<p>On a Mac, in Terminal:</p><pre>curl -fsSL https://sparepool.dev/install.py | python3 - login</pre>
<p>On Windows, in PowerShell:</p><pre>irm https://sparepool.dev/install.py | py - login</pre>
<p>Your browser then asks you to press <strong>Allow</strong>.</p></div>`;

// Existing accounts carry on; nobody new gets one (the coordinator is --closed).
const CLOSED = `<h1>No new accounts for now</h1>
<p>You do not need one: your machines can keep a pool themselves, and nothing passes through us.</p>
<p class="actions"><a class="button" href="/#start">Set up your first Mac</a></p>`;

// What a machine is doing, in a few words.
function doing(m, now = Date.now() / 1000) {
  if (!(Number.isFinite(m.seen) && m.seen > 0)) return "Not seen yet";
  const away = now - m.seen;
  if (away > 300) {
    const ago = away < 5400 ? Math.round(away / 60) + " minutes" : away < 172800 ? Math.round(away / 3600) + " hours" : Math.round(away / 86400) + " days";
    return `Not reachable for ${ago}`;
  }
  if (m.working) return `Working on ${m.working} ${m.working === 1 ? "piece" : "pieces"}`;
  if (m.held === "watching") return "Connected, not lending yet";
  if (m.held === "paused") return "Paused";
  return m.held ? `Not lending: ${m.held}` : "Ready";
}

// --- pages ------------------------------------------------------------------------------------------

const STYLE = `
:root { --bg:#0b0d12; --panel:#12151d; --fg:#f2efe7; --quiet:#a2a7b4; --line:#242936; --grid:#ffffff08; --spare:#7ee0b0; --sky:#8db9ff;
  --btn:#f2efe7; --btn-fg:#0b0d12; --warn:#2a2114; --warn-line:#8a6a35; }
@media (prefers-color-scheme: light) { :root { --bg:#fbfbfa; --panel:#fff; --fg:#14161b; --quiet:#5a606d; --line:#e3e4e8; --grid:#0b0d1208;
  --spare:#17815a; --sky:#2760c4; --btn:#14161b; --btn-fg:#fbfbfa; --warn:#fff4e5; --warn-line:#e8b36b; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg); font: 17px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif;
  background-image: linear-gradient(var(--grid) 1px, transparent 1px), linear-gradient(90deg, var(--grid) 1px, transparent 1px);
  background-size: 28px 28px; }
.wrap { max-width: 32rem; margin: 0 auto; padding: 0 1.25rem 3rem; }
nav { display: flex; justify-content: space-between; align-items: center; padding: 1.25rem 0 3rem; }
nav a { color: var(--quiet); text-decoration: none; font-size: .95rem; margin-left: 1.25rem; }
nav a.name { margin-left: 0; }
nav a:hover { color: var(--fg); }
nav a { white-space: nowrap; }
@media (max-width: 26rem) { nav a { font-size: .85rem; margin-left: .75rem; } }
nav .name { display: flex; align-items: center; gap: .55rem; font-weight: 700; color: var(--fg); margin: 0; font-size: 1.05rem; }
nav .name .mark { display: grid; grid-template-columns: 6px 6px; gap: 2px; }
nav .name .mark i { width: 6px; height: 6px; background: var(--spare); border-radius: 1px; }
nav .name .mark i:first-child { background: var(--line); }
h1 { font-family: ui-serif, "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif; font-weight: 500; font-size: 2.3rem;
  letter-spacing: -.015em; line-height: 1.12; margin: 0 0 1rem; text-align: center; overflow-wrap: anywhere; }
h1 + p { text-align: center; }
p { margin: 0 0 1rem; }
.quiet { color: var(--quiet); font-size: .95rem; text-align: center; }
.card { background: var(--panel); border: 1px solid var(--line); border-radius: 16px; padding: 1.4rem; margin: 1.5rem 0 1.25rem; }
.warn { background: var(--warn); border: 1px solid var(--warn-line); border-radius: 12px; padding: 1rem 1.2rem; margin: 0 0 1.25rem; }
label { display: block; font-weight: 600; margin: 0 0 .4rem; }
input[type=email], input[type=text] { width: 100%; font: inherit; padding: .75rem .9rem; border: 1px solid var(--line); border-radius: 10px;
  background: var(--bg); color: var(--fg); margin: 0 0 1rem; }
input.code { font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: 1.4rem; letter-spacing: .2em; text-transform: uppercase; text-align: center; }
button, .button { display: inline-block; font: inherit; font-weight: 600; background: var(--btn); color: var(--btn-fg); border: 1px solid var(--btn);
  border-radius: 999px; padding: .65rem 1.5rem; cursor: pointer; text-decoration: none; text-align: center; }
form.card > button { width: 100%; }
.actions { display: flex; flex-wrap: wrap; justify-content: center; gap: .6rem; }
.actions form { display: contents; }
.plain { background: transparent; color: var(--fg); border-color: var(--line); }
button:focus-visible, a:focus-visible, input:focus-visible { outline: 2px solid var(--sky); outline-offset: 2px; }
.or { text-align: center; color: var(--quiet); margin: 1.25rem 0; font-size: .9rem; }
table { width: 100%; border-collapse: separate; border-spacing: 0 .6rem; margin-top: 1rem; }
td { padding: .8rem 1rem; background: var(--panel); border: 1px solid var(--line); vertical-align: middle; }
td:first-child { border-radius: 12px 0 0 12px; border-right: 0; overflow-wrap: anywhere; }
td:last-child { border-radius: 0 12px 12px 0; border-left: 0; }
td form { text-align: right; margin: 0; }
td form + form { margin-top: .4rem; }
.access { font-size: .95rem; }
h2 { font-size: 1.05rem; margin: 1.4rem 0 .5rem; }
.card > h2:first-child { margin-top: 0; }
pre { font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: .82rem; background: var(--bg); border: 1px solid var(--line);
  border-radius: 10px; padding: .7rem .9rem; margin: 0 0 1rem; white-space: pre-wrap; overflow-wrap: anywhere; }
td button { padding: .3rem .9rem; font-size: .85rem; white-space: nowrap; }
.signout { margin-top: 2.5rem; }
.signout button { padding: .2rem .8rem; font-size: .85rem; margin-left: .4rem; }
a { color: var(--sky); }
code { font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: .9em; }
`;

const HEADERS = {
  "Content-Type": "text/html; charset=utf-8",
  "Cache-Control": "no-store",
  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",          // "no-referrer" would make browsers post with Origin: null
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
};

function page(title, body, who, status = 200, extra = {}) {
  const nav = who
    ? `<span><a href="/machines">My machines</a><a href="/connect">Add a machine</a></span>`
    : `<span><a href="/signin">Sign in</a></span>`;
  const signout = who
    ? `<form method="post" action="/signout" class="quiet signout">Signed in as ${esc(who.l)}. <button class="plain">Sign out</button></form>`
    : "";
  const html = `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>${esc(title)} · sparepool</title><meta name="robots" content="noindex"><style>${STYLE}</style></head>
<body><div class="wrap"><nav><a class="name" href="/"><span class="mark"><i></i><i></i><i></i><i></i></span>sparepool</a>${nav}</nav>${body}${signout}</div></body></html>`;
  const headers = new Headers(HEADERS);
  if (extra.csp) {
    headers.set("Content-Security-Policy", extra.csp);
    delete extra.csp;
  }
  for (const [k, v] of Object.entries(extra)) {
    for (const one of [].concat(v)) headers.append(k, one);
  }
  return new Response(html, { status, headers });
}

function go(to, setCookies = []) {
  const headers = new Headers({ Location: to, "Cache-Control": "no-store" });
  for (const c of setCookies) headers.append("Set-Cookie", c);
  return new Response(null, { status: 303, headers });
}

function problem(text, who, status = 400) {
  const back = who ? "/connect" : "/signin";
  return page("Something went wrong", `<h1>That did not work</h1><p>${esc(text)}</p><p><a href="${back}">Start again</a></p>`, who, status);
}

// --- the coordinator ---------------------------------------------------------------------------------

async function coordinator(env, path, body, fetcher) {
  let r;
  try {
    r = await fetcher(env.COORDINATOR + path, {
      method: "POST",
      headers: { Authorization: "Bearer " + env.SITE_TOKEN, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    return { status: 502, json: { error: "sparepool.dev could not reach the coordinator. Try again in a minute." } };
  }
  let json = {};
  try {
    json = await r.json();
  } catch { /* an empty or non-JSON answer: the status says enough */ }
  return { status: r.status, json };
}

// --- the routes --------------------------------------------------------------------------------------

export function isAccountPath(pathname) {
  return PATHS.has(pathname);
}

export async function account(request, env, fetcher = fetch) {
  try {
    return await route(request, env, fetcher);
  } catch (e) {
    console.log("account page failed", String(e && e.stack || e));
    return problem("Something went wrong on sparepool.dev. Try again in a minute.", null, 500);
  }
}

// IPv4 addresses compare whole; IPv6 by their first 64 bits, the part one network keeps.
export function sameNetwork(a, b) {
  const norm = (x) => String(x || "").toLowerCase().replace(/^::ffff:(?=\d+\.)/, "");
  const [x, y] = [norm(a), norm(b)];
  const v4 = /^\d{1,3}(\.\d{1,3}){3}$/;
  if (v4.test(x) || v4.test(y)) return x === y;
  const prefix = (ip) => {                              // the first four groups, or null if not IPv6
    if (!/^[0-9a-f:]{2,39}$/.test(ip) || (ip.match(/::/g) || []).length > 1) return null;
    const [head, tail = ""] = ip.split("::");
    const h = head ? head.split(":") : [], t = tail ? tail.split(":") : [];
    const full = ip.includes("::") ? [...h, ...Array(Math.max(0, 8 - h.length - t.length)).fill("0"), ...t] : h;
    if (full.length !== 8 || full.some((p) => !/^[0-9a-f]{1,4}$/.test(p))) return null;
    return full.slice(0, 4).map((p) => parseInt(p, 16)).join(":");
  };
  const [p, q] = [prefix(x), prefix(y)];
  return p !== null && p === q;
}

async function route(request, env, fetcher) {
  const url = new URL(request.url);
  const path = url.pathname;
  if (request.method === "POST") {
    // Forms are posted only from these pages: a post another site makes a browser send is refused.
    // Browsers say where a request comes from in Sec-Fetch-Site; older ones only in Origin.
    const site = request.headers.get("Sec-Fetch-Site");
    const ours = site ? site === "same-origin" : request.headers.get("Origin") === url.origin;
    if (!ours) return problem("This form must be sent from sparepool.dev.", null, 403);
  } else if (request.method !== "GET" && request.method !== "HEAD") {
    return new Response("Method not allowed\n", { status: 405 });
  }
  if (!env.SESSION_KEY || !env.SITE_TOKEN) {
    return page("Not open yet", "<h1>Accounts are not open yet</h1><p>Check back soon.</p>", null, 503);
  }
  const jar = cookies(request);
  const who = await unseal(env, "session", jar[SESSION]);
  const form = request.method === "POST" ? await request.formData().catch(() => new FormData()) : null;
  const field = (name) => String(form?.get(name) ?? "").trim();
  const ip = request.headers.get("CF-Connecting-IP") || "";

  if (path === "/signout") {
    return request.method === "POST" ? go("/", [cookie(SESSION, "", 0)]) : go("/");
  }

  if (path === "/signin" && request.method === "GET") {
    const next = nextPath(url.searchParams.get("next"));
    if (who) return go(next);
    const github = env.GITHUB_CLIENT_ID && env.GITHUB_CLIENT_SECRET
      ? `<p><a class="button" href="/auth/github?next=${encodeURIComponent(next)}">Sign in with GitHub</a></p><p class="or">or</p>` : "";
    return page("Sign in", `<h1>Sign in to sparepool</h1>
<p class="quiet">For existing accounts. <a href="/#start">New here? You do not need one.</a></p>
<p class="quiet">No password: we email you a code${github ? ", or you use GitHub" : ""}.</p>
${github}<form method="post" action="/signin/email" class="card">
<input type="hidden" name="next" value="${esc(next)}">
<label for="email">Email</label><input id="email" type="email" name="email" autocomplete="email" required>
<button>Email me a code</button></form>`, null);
  }

  if (path === "/signin/email" && request.method === "POST") {
    const email = field("email").toLowerCase();
    if (!EMAIL.test(email)) return problem("That does not look like an email address.", null);
    const made = await coordinator(env, "/site/email-code", { email, address: ip }, fetcher);
    if (made.status === 429) return problem("Too many codes asked for. Wait an hour and try again.", null, 429);
    if (made.status !== 200 || !/^\d{6}$/.test(made.json.code || "")) {
      return problem(made.json.error || "sparepool.dev could not make a code just now.", null, made.status === 400 ? 400 : 502);
    }
    const code = made.json.code;
    try {
      await env.EMAIL.send({
        to: email,
        from: { email: env.MAIL_FROM, name: "sparepool" },
        subject: `${code} is your sparepool sign-in code`,
        text: `Your sparepool sign-in code is ${code}\n\nIt lasts 10 minutes. If you did not ask for it, ignore this email: nobody can sign in without it.\n\nsparepool.dev`,
        html: `<p>Your sparepool sign-in code is</p><p style="font:600 28px ui-monospace,Menlo,monospace;letter-spacing:4px">${code}</p><p style="color:#5f5f5a">It lasts 10 minutes. If you did not ask for it, ignore this email: nobody can sign in without it.</p><p style="color:#5f5f5a">sparepool.dev</p>`,
      });
    } catch (e) {
      console.log("email send failed", e && e.code);
      return problem("We could not send the email just now. Try again in a few minutes.", null, 502);
    }
    const pending = await seal(env, "mail", { m: email, n: nextPath(field("next")) }, LIMITS.codeSeconds);
    return go("/signin/code", [cookie(MAIL, pending, LIMITS.codeSeconds)]);
  }

  if (path === "/signin/code") {
    const pending = await unseal(env, "mail", jar[MAIL]);
    if (!pending) return go("/signin");
    if (request.method === "GET") {
      return page("Enter your code", `<h1>Check your email</h1>
<p>We sent a code to <strong>${esc(pending.m)}</strong>. It lasts 10 minutes.</p>
<form method="post" action="/signin/code" class="card"><label for="code">Code</label>
<input id="code" class="code" type="text" name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" required>
<button>Sign in</button></form><p class="quiet"><a href="/signin">Use another address</a></p>`, null);
    }
    const r = await coordinator(env, "/site/email-check", { email: pending.m, code: field("code"), address: ip }, fetcher);
    if (r.status === 400) return problem("That code is not right. Check the email and try again.", null);
    if (r.status === 410) return problem("That code ran out, or was tried too often. Ask for a new one.", null);
    if (r.status === 429) return problem("Too many codes tried. Wait an hour and try again.", null, 429);
    if (r.status !== 200 || r.json.account !== "email:" + pending.m) return problem("sparepool.dev could not check the code just now.", null, 502);
    const session = await seal(env, "session", { a: r.json.account, l: pending.m }, LIMITS.sessionSeconds);
    return go(pending.n, [cookie(SESSION, session, LIMITS.sessionSeconds), cookie(MAIL, "", 0)]);
  }

  if (path === "/auth/github") {
    if (!env.GITHUB_CLIENT_ID || !env.GITHUB_CLIENT_SECRET) return go("/signin");
    const state = random(18);
    const sealed = await seal(env, "github", { s: state, n: nextPath(url.searchParams.get("next")) }, 600);
    const to = new URL("https://github.com/login/oauth/authorize");
    to.searchParams.set("client_id", env.GITHUB_CLIENT_ID);
    to.searchParams.set("redirect_uri", url.origin + "/auth/github/callback");
    to.searchParams.set("state", state);
    to.searchParams.set("scope", "");                   // public profile only: the id and login
    return go(to.toString(), [cookie(GITHUB, sealed, 600)]);
  }

  if (path === "/auth/github/callback") {
    const started = await unseal(env, "github", jar[GITHUB]);
    const out = [cookie(GITHUB, "", 0)];
    const fail = (text, status = 400) => {
      const r = problem(text, null, status);
      for (const c of out) r.headers.append("Set-Cookie", c);
      return r;
    };
    if (!started || !same(started.s, url.searchParams.get("state") || "")) {
      return fail("This GitHub sign-in did not start here, or took too long. Start again.");
    }
    try {
      const token = await (await fetcher("https://github.com/login/oauth/access_token", {
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/json" },
        body: JSON.stringify({ client_id: env.GITHUB_CLIENT_ID, client_secret: env.GITHUB_CLIENT_SECRET,
          code: url.searchParams.get("code") || "", redirect_uri: url.origin + "/auth/github/callback" }),
      })).json();
      if (!token.access_token) return fail("GitHub did not sign you in. Start again.");
      const user = await (await fetcher("https://api.github.com/user", {
        headers: { Authorization: "Bearer " + token.access_token, Accept: "application/vnd.github+json",
          "User-Agent": "sparepool.dev" },
      })).json();
      if (!Number.isInteger(user.id)) return fail("GitHub did not say who you are. Start again.");
      const session = await seal(env, "session", { a: "github:" + user.id, l: "@" + String(user.login) }, LIMITS.sessionSeconds);
      out.push(cookie(SESSION, session, LIMITS.sessionSeconds));
      return go(started.n, out);
    } catch {
      return fail("sparepool.dev could not reach GitHub. Try again.", 502);
    }
  }

  // Everything below is for a signed-in person.
  if (!who) {
    const wanted = path === "/connect" ? path + url.search : path;
    return go("/signin?next=" + (REQUEST.test(wanted) ? encodeURIComponent(wanted) : nextPath(wanted)));
  }

  // The page of a waiting machine, with its Allow button.
  const allowPage = (m, code) => {
    const system = esc((Object.hasOwn(SYSTEMS, m.os) && SYSTEMS[m.os]) || m.os || "unknown system");
    const minutes = Math.max(0, Math.round((Date.now() / 1000 - (Number(m.created) || 0)) / 60));
    // A typed code could have come from someone else, so where the machine asked from is shown. A browser
    // sign-in cannot: Allow returns to this computer, and does nothing for a machine anywhere else.
    const where = m.browser ? ""
      : sameNetwork(m.address, ip)
        ? `<p class="quiet">It asked ${minutes} min ago from the same network address as this browser (${esc(m.address)}).</p>`
        : `<div class="warn"><p><strong>This machine is on another network</strong> (${esc(m.address || "unknown")}; you are on ${esc(ip || "unknown")}).</p><p>That is fine if you are connecting a machine somewhere else, such as an office Mac. If someone sent you this code, stop: allowing it would add their machine to your account.</p></div>`;
    // What allowing it gives: only an account's first machine may send work from the start.
    const access = m.send === true ? "This is your first machine: it runs your work, and it can send work too."
      : m.send === false ? "It will run your work when it has room. It cannot send work unless you switch that on under My machines."
        : "It is added to your machines. You can remove it any time.";   // an older coordinator does not say
    return page("Allow this machine?", `<h1>Allow ${esc(m.machine)}?</h1>
<div class="card"><p><strong>${esc(m.machine)}</strong>, ${system}</p>${where}
<p>${access}</p>
<form method="post" action="/connect/allow"><input type="hidden" name="code" value="${esc(code)}">
<div class="actions"><button>Allow</button> <a class="button plain" href="/connect">Cancel</a></div></form></div>
<p class="quiet">Only allow a machine you are setting up yourself, right now.</p>`, who, 200,
    // Allow answers with a redirect to this computer; the policy must let the form follow it.
    m.browser ? { csp: HEADERS["Content-Security-Policy"].replace("form-action 'self'", "form-action 'self' http://127.0.0.1:*") } : {});
  };

  if (path === "/connect" && request.method === "GET") {
    const asked = url.searchParams.get("request");
    if (asked) {
      const r = await coordinator(env, "/site/lookup", { code: asked, account: who.a }, fetcher);
      if (r.status === 429) return problem("Too many tries. Wait an hour and try again.", who, 429);
      // Only a browser sign-in is shown from a link: a typed code's page must be reached by typing it.
      if (r.status === 200 && r.json.browser === true && !r.json.allowed) return allowPage(r.json, asked);
      return problem("That sign-in has ended or was already used. Run sparepool login again on the machine.", who, 404);
    }
    return page("Add a machine", `<h1>Add a machine</h1>
${ADD}
<p>Is sparepool on it already? Run <code>sparepool login</code> there.</p>
<h2>No browser on that machine?</h2>
<p>Over SSH, run <code>sparepool login --no-browser</code> there and type the code it shows here.</p>
<form method="post" action="/connect" class="card"><label for="code">Code from the machine</label>
<input id="code" class="code" type="text" name="code" autocomplete="off" placeholder="XXXX-XXXX" maxlength="9" required>
<button>Continue</button></form>`, who);
  }

  if (path === "/connect" && request.method === "POST") {
    const code = field("code");
    const r = await coordinator(env, "/site/lookup", { code, account: who.a }, fetcher);
    if (r.status === 429) return problem("Too many codes tried. Wait an hour and try again.", who, 429);
    if (r.status === 404) return problem("No machine is waiting with that code. Check it, or run sparepool login again.", who, 404);
    if (r.status !== 200 || typeof r.json.machine !== "string") return problem(r.json.error || "The coordinator did not answer.", who, r.status >= 400 && r.status < 500 ? r.status : 502);
    if (r.json.allowed) return problem("That machine was already allowed.", who);
    return allowPage(r.json, code);
  }

  if (path === "/connect/allow" && request.method === "POST") {
    const r = await coordinator(env, "/site/allow", { code: field("code"), account: who.a, label: who.l }, fetcher);
    if (r.status === 403) return page("No new accounts", CLOSED, who, 403);
    if (r.status !== 200 || typeof r.json.name !== "string") return problem(r.json.error || "The coordinator did not answer.", who, r.status === 400 ? 400 : 502);
    const { port, proof } = r.json;
    if (port !== undefined) {
      if (!Number.isInteger(port) || port < 1024 || port > 65535 || !/^[A-Za-z0-9_-]{20,100}$/.test(proof || "")) {
        return problem("The coordinator did not answer as expected.", who, 502);
      }
      return go(`http://127.0.0.1:${port}/callback?proof=${proof}`);   // back to the machine that asked
    }
    return page("Connected", `<h1>${esc(r.json.name)} is now one of your machines</h1>
<p>Its terminal will say <strong>Connected</strong> within a few seconds, then it is ready for your work.</p>
<p class="actions"><a class="button" href="/machines">My machines</a> <a class="button plain" href="/connect">Add another</a></p>`, who);
  }

  if (path === "/machines" && request.method === "GET") {
    const r = await coordinator(env, "/site/machines", { account: who.a }, fetcher);
    if (r.status !== 200) return problem(r.json.error || "The coordinator did not answer.", who, 502);
    const rows = (r.json.machines || []).map((m) => {
      const sends = m.kind === "send";
      // Turning sending on asks first (a page of its own); turning it off takes one press.
      const change = sends
        ? `<form method="post" action="/machines/send"><input type="hidden" name="name" value="${esc(m.name)}"><input type="hidden" name="send" value="no"><button class="plain">Stop sending</button></form>`
        : `<form method="get" action="/machines/send"><input type="hidden" name="name" value="${esc(m.name)}"><button class="plain">Let it send</button></form>`;
      return `<tr><td><strong>${esc(m.name)}</strong><br><span class="access">${sends ? "Sends and runs work" : "Runs work only"}</span><br><span class="access quiet">${esc(doing(m))}</span></td>
<td>${change}<form method="post" action="/machines/forget"><input type="hidden" name="name" value="${esc(m.name)}"><button class="plain">Remove</button></form></td></tr>`;
    }).join("");
    return page("My machines", rows ? `<h1>My machines</h1><table>${rows}</table>
<div class="card"><h2>Run something</h2><p>On a machine that sends work, in a project folder:</p>
<pre>sparepool test              # its tests
sparepool run "npm test"    # any command</pre>
<p class="quiet">To see runs, pause a machine or set when it lends, type <code>sparepool ui</code> there.</p></div>
<p class="actions"><a class="button" href="/connect">Add a machine</a></p>`
      : CLOSED, who);
  }

  if (path === "/machines/send" && request.method === "GET") {
    const r = await coordinator(env, "/site/machines", { account: who.a }, fetcher);
    if (r.status !== 200) return problem(r.json.error || "The coordinator did not answer.", who, 502);
    const m = (r.json.machines || []).find((x) => x.name === url.searchParams.get("name"));
    if (!m) return problem("No such machine.", who, 404);
    return page("Let it send work?", `<h1>Let ${esc(m.name)} send work?</h1>
<div class="card"><p>Whoever uses <strong>${esc(m.name)}</strong> could then run any command on all your other machines.</p>
<form method="post" action="/machines/send"><input type="hidden" name="name" value="${esc(m.name)}"><input type="hidden" name="send" value="yes">
<div class="actions"><button>Let it send</button> <a class="button plain" href="/machines">Cancel</a></div></form></div>
<p class="quiet">Say yes only for a machine that you, and nobody you do not trust, can use.</p>`, who);
  }

  if (path === "/machines/send" && request.method === "POST") {
    const send = field("send");
    if (send !== "yes" && send !== "no") return problem("Say whether it may send work.", who);
    const r = await coordinator(env, "/site/may-send", { account: who.a, name: field("name"), send: send === "yes" }, fetcher);
    if (r.status !== 200) return problem(r.json.error || "The coordinator did not answer.", who, r.status === 400 ? 400 : 502);
    return go("/machines");
  }

  if (path === "/machines/forget" && request.method === "POST") {
    const r = await coordinator(env, "/site/forget", { account: who.a, name: field("name") }, fetcher);
    if (r.status !== 200) return problem(r.json.error || "The coordinator did not answer.", who, 502);
    return go("/machines");
  }

  return go("/connect");
}
