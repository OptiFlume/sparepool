// sparepool's page. Everything shown comes from this machine's own `sparepool ui`,
// which talks to the pool with this machine's key. Text from the pool (names,
// commands, output) is only ever set as text, never as HTML.
"use strict";

// This run's secret arrives in the address's #fragment, which browsers never send anywhere.
// Keep it for this tab and take it out of the address bar, so a screenshot does not show it.
const secret = (() => {
  const found = /[#&]k=([A-Za-z0-9_-]+)/.exec(location.hash);
  if (found) {
    sessionStorage.setItem("sparepool-ui", found[1]);
    history.replaceState(null, "", location.pathname);
  }
  return sessionStorage.getItem("sparepool-ui") || "";
})();

const $ = (id) => document.getElementById(id);
const PAGES = ["runs", "machines", "schedule"];
const SHOWN = 120;              // up to this many pieces, one square each; above it, a bar
let last = null;                // the latest state
let openRun = null;             // the run whose details are open, and the last look at it
let openDetails = null;
let removing = null;            // the machine being asked about: remove it?
let savingWhen = false;         // a change of schedule is on its way
const openOutput = new Set();   // pieces whose output is open, kept open across refreshes
const drawn = {};               // what each list last showed: unchanged lists (and the focus in them) are left alone

async function api(path, body) {
  const options = { headers: { "X-Sparepool-UI": secret } };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let data = {};
  try { data = await response.json(); } catch (e) { /* not JSON */ }
  if (!response.ok) throw new Error(data.error || ("HTTP " + response.status));
  return data;
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function button(text, act, className) {
  const b = el("button", text, className);
  b.type = "button";
  b.addEventListener("click", act);
  return b;
}

function problem(message) {
  $("problem").textContent = message || "";
  $("problem").hidden = !message;
}

const plural = (n, one, many) => n + " " + (n === 1 ? one : many || one + "s");

function ago(seconds) {
  if (seconds < 90) return "just now";
  if (seconds < 5400) return Math.round(seconds / 60) + " min ago";
  if (seconds < 172800) return Math.round(seconds / 3600) + " h ago";
  return Math.round(seconds / 86400) + " days ago";
}

function took(seconds) {
  if (seconds < 90) return Math.max(1, Math.round(seconds)) + " s";
  if (seconds < 5400) return Math.round(seconds / 60) + " min";
  return (seconds / 3600).toFixed(1) + " h";
}

// A list is drawn again only when what it shows has changed.
function redraw(name, value, draw) {
  const now = JSON.stringify(value);
  if (drawn[name] === now) return;
  drawn[name] = now;
  draw();
}

// --- runs --------------------------------------------------------------------

function tally(counts) {
  const c = counts || {};
  const ok = (c.ok || 0) + (c.flaky || 0);
  const bad = c.failed || 0;
  const all = Object.values(c).reduce((a, b) => a + b, 0);
  return { ok, bad, run: c.running || 0, all, wait: Math.max(0, all - ok - bad - (c.running || 0)) };
}

function cells(t) {
  const box = el("div", null, "cells");
  box.setAttribute("role", "img");
  box.setAttribute("aria-label", t.ok + " passed, " + t.bad + " failed, " + t.run + " running, " + t.wait + " waiting");
  const bar = t.all > SHOWN;
  if (bar) box.classList.add("bar");
  for (const [kind, n] of [["ok", t.ok], ["bad", t.bad], ["run", t.run], ["", t.wait]]) {
    for (let i = 0; i < (bar ? Math.min(1, n) : n); i++) {
      const cell = el("i", null, kind);
      if (bar) cell.style.flex = String(n);
      box.append(cell);
    }
  }
  return box;
}

function runSays(job, t, now) {
  if (!t.all) return "";
  const finished = t.ok + t.bad;
  if (finished < t.all) {
    const where = job.running_on ? ", " + t.run + " running on " + plural(job.running_on, "machine") : ", waiting for a machine";
    return finished + " of " + t.all + " done" + where + ". Started " + ago(now - job.created) + ".";
  }
  const result = t.bad ? t.bad + " of " + t.all + " failed" : t.all === 1 ? "Passed" : "All " + t.all + " passed";
  return result + (job.ended ? " in " + took(job.ended - job.created) : "") +
    (job.machines > 1 ? " on " + job.machines + " machines" : "") + ", " + ago(now - (job.ended || job.created)) + ".";
}

function renderRuns(s) {
  const jobs = s.status ? s.status.jobs : [];
  const rows = jobs.map((job) => ({ job, t: tally(job.counts) }));
  const going = rows.filter((r) => r.t.ok + r.t.bad < r.t.all);
  const running = going.reduce((n, r) => n + r.t.run, 0);
  const waiting = going.reduce((n, r) => n + r.t.wait, 0);
  $("runs-say").textContent = !s.status ? (s.note || "") :
    going.length ? plural(going.length, "run") + " going: " + running + " running, " + waiting + " waiting." :
    jobs.length ? "Nothing is running right now." : "Nothing has run yet.";
  $("key").hidden = !jobs.length;
  $("first-run").hidden = !s.status || jobs.length > 0;
  const shown = rows.map((r) => [r.job.id, r.job.name, r.t, runSays(r.job, r.t, s.now)]);
  redraw("runs", [shown, openRun, openDetails], () => {
    $("run-list").replaceChildren(...rows.map(({ job, t }, i) => {
      const row = el("div", null, "row");
      const line = el("div", null, "line");
      const what = el("div", null, "grow");
      what.append(el("strong", job.name), cells(t), el("span", shown[i][3], "quiet"));
      const open = job.id === openRun;
      const details = button(open ? "Hide" : "Details", () => showRun(open ? null : job.id));
      details.setAttribute("aria-expanded", String(open));
      line.append(what, details);
      row.append(line);
      if (open && openDetails) row.append(runDetails(openDetails));
      return row;
    }));
  });
}

const STATES = { ok: "Passed", failed: "Failed", flaky: "Passed on a second try", running: "Running", waiting: "Waiting" };
const OUTCOMES = { ok: "passed", failed: "failed", cut_off: "handed back", lost: "went silent", stopped: "stopped",
  unsuitable: "could not set it up" };

function runDetails(job) {
  const table = el("table");
  const head = el("tr");
  head.append(el("th", "Command"), el("th", "Result"), el("th", "Machine"), el("th", "Took"));
  table.append(head);
  for (const piece of job.pieces) {
    const row = el("tr");
    const command = el("td");
    command.append(el("code", piece.cmd.split(" && : ready && ").pop()));
    const tries = piece.attempts || [];
    const said = [piece.note, piece.copy_agent && "also running on " + piece.copy_agent,
      tries.length > 1 && tries.map((r) => (OUTCOMES[r.outcome] || r.outcome) + " on " + r.agent).join(", then ")].filter(Boolean).join(". ");
    if (said) command.append(el("div", said, "quiet"));
    if (piece.output && piece.output.trim()) {
      const more = el("details");
      more.open = openOutput.has(piece.id);
      more.addEventListener("toggle", () => { if (more.open) openOutput.add(piece.id); else openOutput.delete(piece.id); });
      more.append(el("summary", "Output", "quiet"), el("pre", piece.output.trim().split("\n").slice(-200).join("\n")));
      command.append(more);
    }
    row.append(command, el("td", STATES[piece.state] || piece.state, "state-" + piece.state),
      el("td", piece.agent || ""), el("td", piece.seconds != null ? took(piece.seconds) : ""));
    table.append(row);
  }
  return table;
}

async function showRun(id) {
  if (id !== openRun) { openOutput.clear(); openDetails = null; }
  openRun = id;
  if (last) renderRuns(last);
  if (!id) return;
  try {
    const job = await api("/api/jobs/" + encodeURIComponent(id));
    if (id !== openRun) return;          // another one was opened meanwhile
    openDetails = job;
    if (last) renderRuns(last);
  } catch (e) {
    problem(e.message);
  }
}

// --- machines ----------------------------------------------------------------

function systemOf(machine) {
  const m = machine || {};
  const os = { darwin: "Mac", win32: "Windows PC", linux: "Linux PC" }[m.os] || m.os;
  return [os, m.memory_gb && Math.round(m.memory_gb) + " GB", m.battery && "laptop"].filter(Boolean).join(", ");
}

function doing(agent, now) {
  const offer = agent.offer || {};
  if (now - agent.seen > 300) return "Not reachable. Last seen " + ago(now - agent.seen) + ".";
  if (offer.held === "watching") return "Connected, not lending yet.";
  if (offer.held === "paused") return "Paused by its owner.";
  if (offer.held) return "Not lending: " + offer.held + ".";
  const room = Math.floor(offer.gb || 0) + " GB and " + plural(offer.cores || 0, "core") + " spare.";
  if (agent.working) return "Working on " + plural(agent.working, "piece") + ". " + room;
  if (agent.resting) return "Resting: " + agent.resting.why + ".";
  return offer.gb >= 1 && offer.cores >= 1 ? "Ready. " + room : "Nothing to spare right now.";
}

function renderMachines(s) {
  const me = s.machine;
  const agents = s.status ? s.status.agents : [];
  const now = s.status ? s.status.now : s.now;
  const rows = agents.map((a) => ({ name: a.name, system: systemOf(a.machine), says: doing(a, now), mine: a.name === me.name }));
  if (!rows.some((r) => r.mine)) {
    const m = me.minutes[me.minutes.length - 1];
    rows.unshift({ name: me.name, system: "", mine: true, says: !s.pool.joined && !me.runs_scheduler ? "Not connected yet." :
      m ? (m.pieces ? "Working on " + plural(m.pieces, "piece") + "." : "Ready when there is room.") : "" });
  }
  rows.sort((a, b) => b.mine - a.mine);
  const working = agents.filter((a) => a.working).length;
  $("machines-say").textContent = !s.status ? "" :
    plural(agents.length, "machine") + (working ? ", " + working + " working now." : agents.length ? ", none working right now." : ".");
  $("add").hidden = !s.status;
  $("add-account").hidden = !/^https:\/\/pool\.sparepool\.dev/.test(s.pool.url || "");
  if ($("add-account").hidden) $("add-code").open = true;
  redraw("machines", [rows, me.mode, removing], () => {
    $("machine-list").replaceChildren(...rows.map((r) => {
      const row = el("div", null, "row");
      const line = el("div", null, "line");
      const what = el("div", null, "grow");
      const title = el("p");
      title.append(el("strong", r.name), " ", el("span", [r.mine && "this machine", r.system].filter(Boolean).join(", "), "quiet"));
      what.append(title, el("p", r.mine && me.mode === "pause" ? "Paused. No work runs here." :
        r.mine && me.mode === "watch" ? "Connected, not lending yet." : r.says));
      line.append(what);
      if (r.mine) {
        line.append(me.mode === "lend" ? button("Pause", () => setMode("pause")) :
          button(me.mode === "watch" ? "Start lending" : "Resume", () => setMode("lend"), "main"));
      } else if (removing !== r.name) {
        line.append(button("Remove", () => { removing = r.name; renderMachines(last); }));
      }
      row.append(line);
      if (removing === r.name) {
        const ask = el("div", null, "confirm");
        ask.append(el("span", "Remove " + r.name + "? It stops taking your work until you connect it again."),
          button("Remove it", () => remove(r.name), "yes"),
          button("Keep it", () => { removing = null; renderMachines(last); }));
        row.append(ask);
      }
      return row;
    }));
  });
}

async function setMode(mode) {
  try {
    await api("/api/mode", { mode });
    await refresh();
  } catch (e) {
    problem(e.message);
  }
}

async function remove(name) {
  removing = null;
  try {
    await api("/api/forget", { name });
    await refresh();
  } catch (e) {
    renderMachines(last);
    problem(e.message);
  }
}

$("invite").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const says = $("invite-says");
  says.textContent = "Making it…";
  try {
    const made = await api("/api/invite", { name: form.elements.namedItem("name").value.trim(), send: form.elements.namedItem("send").checked });
    says.textContent = "The join code for " + made.name + " is " + (made.copied ? "on your clipboard and " : "") +
      "in " + made.file + " (only you can read it). Send it like a password, only to that machine, and run " +
      "sparepool join <the code> there.";
    form.reset();
    await refresh();
  } catch (e) {
    says.textContent = e.message;
  }
});

// --- schedule ----------------------------------------------------------------

function renderSchedule(s) {
  for (const n of document.querySelectorAll(".my-name")) n.textContent = s.machine.name;
  const form = $("when");
  if (savingWhen || form.contains(document.activeElement) && document.activeElement.type === "time") return;   // being changed
  const when = s.schedule.when;
  const hours = /^(\d\d:\d\d)-(\d\d:\d\d)$/.exec(when);
  form.elements.namedItem("when").value = hours ? "hours" : when;
  if (hours) {
    form.elements.namedItem("from").value = hours[1];
    form.elements.namedItem("to").value = hours[2];
  }
  $("when-says").textContent = s.schedule.now;
}

async function saveWhen() {
  const form = $("when");
  const value = (name) => form.elements.namedItem(name).value;
  if (value("when") === "hours" && !(value("from") && value("to"))) return;      // a time half typed
  savingWhen = true;
  try {
    const set = await api("/api/schedule", { when: value("when") === "hours" ? value("from") + "-" + value("to") : value("when") });
    if (last) last.schedule = set;
    $("when-says").textContent = "Saved. " + set.now;
    problem("");
  } catch (e) {
    $("when-says").textContent = e.message;
  }
  savingWhen = false;
}

$("when").addEventListener("change", (event) => {
  if (event.target.type === "time") $("when").elements.namedItem("when").value = "hours";
  saveWhen();
});
$("when").addEventListener("submit", (event) => event.preventDefault());

// --- the page ----------------------------------------------------------------

function showPage() {
  const page = PAGES.includes(location.hash.slice(1)) ? location.hash.slice(1) : "runs";
  for (const id of PAGES) $(id).hidden = id !== page;
  for (const a of document.querySelectorAll("nav a")) {
    if (a.hash === "#" + page) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  window.scrollTo(0, 0);
}

async function refresh() {
  try {
    const s = await api("/api/state");
    last = s;
    problem(s.error);
    $("note").textContent = s.note || "";
    $("note").hidden = !s.note;
    $("version").textContent = "sparepool " + s.version;
    $("pool").textContent = s.pool.url ? "connected to " + s.pool.url.replace(/^https?:\/\//, "") : "";
    renderRuns(s);
    renderMachines(s);
    renderSchedule(s);
  } catch (e) {
    problem(e.message === "Failed to fetch" ? "This page stopped. Run `sparepool ui` again to open it." : e.message);
  }
}

addEventListener("hashchange", showPage);
showPage();
refresh();
setInterval(async () => {
  if (document.hidden) return;
  await refresh();
  if (openRun && !(openDetails && openDetails.done)) showRun(openRun);
}, 5000);
