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
let openJob = null;
let openJobDone = false;
const openOutput = new Set();   // pieces whose output is open, kept open across refreshes
let lastState = null;
let lastJobs = "";
const forgetButtons = new Map();   // kept across refreshes, so a half-made "click again" is not lost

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

function problem(message) {
  $("problem").textContent = message || "";
  $("problem").hidden = !message;
}

function ago(seconds) {
  if (seconds < 90) return Math.max(0, Math.round(seconds)) + " s ago";
  if (seconds < 5400) return Math.round(seconds / 60) + " min ago";
  if (seconds < 172800) return Math.round(seconds / 3600) + " h ago";
  return Math.round(seconds / 86400) + " days ago";
}

function gb(value) {
  return value === null || value === undefined ? "?" : Number(value).toFixed(value < 10 ? 2 : 1) + " GB";
}

const MODE_SAYS = {
  lend: "Lending: work runs when this machine has room, behind you while you work.",
  watch: "Watching: no work runs; this machine only reports what it could lend.",
  pause: "Paused: any work running here is handed back, and none is taken.",
};

function renderMe(s) {
  const me = s.machine;
  $("me-name").textContent = me.name + (me.runs_scheduler ? " · runs the pool's scheduler" : "");
  for (const button of document.querySelectorAll(".modes button")) {
    button.setAttribute("aria-checked", String(button.dataset.mode === me.mode));
  }
  $("mode-says").textContent = MODE_SAYS[me.mode] || "";

  const facts = $("now");
  facts.replaceChildren();
  const last = me.minutes[me.minutes.length - 1];
  const add = (term, value) => {
    const box = el("div");
    box.append(el("dt", term), el("dd", value));
    facts.append(box);
  };
  if (last) {
    add("Could lend now", gb(last.could_lend.gb) + ", " + last.could_lend.cores + " cores");
    add("Lending now", last.pieces ? gb(last.lending_gb) + " in " + last.pieces + " piece" + (last.pieces > 1 ? "s" : "") : "nothing");
    add("You are", last.away ? "away" : "using it");
    add("Power", last.on_battery ? "on battery" : "plugged in");
    add("Last reading", ago(s.now - last.t));
  } else {
    add("Readings", "none in the last hour: is the agent running? (sparepool agent)");
  }
  drawHour(me.minutes, s.now);
}

function drawHour(minutes, now) {
  const svg = $("hour");
  svg.replaceChildren();
  svg.closest("figure").hidden = !minutes.length;
  if (!minutes.length) return;
  const top = Math.max(1, ...minutes.map((m) => Math.max(m.could_lend.gb || 0, m.lending_gb || 0)));
  const ns = "http://www.w3.org/2000/svg";
  const width = 600 / 60;
  for (const m of minutes) {
    const x = Math.max(0, 600 - ((now - m.t) / 60 + 1) * width);
    for (const [value, cls] of [[m.could_lend.gb || 0, "could"], [m.lending_gb || 0, "lent"]]) {
      if (!value) continue;
      const h = (value / top) * 86;
      const bar = document.createElementNS(ns, "rect");
      bar.setAttribute("x", x.toFixed(1));
      bar.setAttribute("y", (90 - h).toFixed(1));
      bar.setAttribute("width", (width - 1).toFixed(1));
      bar.setAttribute("height", h.toFixed(1));
      bar.setAttribute("class", cls);
      const tip = document.createElementNS(ns, "title");
      tip.textContent = new Date(m.t * 1000).toLocaleTimeString() + ": " + (cls === "could" ? "could lend " : "lending ") + gb(value);
      bar.append(tip);
      svg.append(bar);
    }
  }
}

function renderPool(s) {
  const status = s.status;
  $("pool").textContent = (s.pool.url ? "pool at " + s.pool.url : "") + (s.note ? " · " + s.note : "");
  $("pool-view").hidden = !status;
  $("jobs-view").hidden = !status;
  if (!status) return;
  $("group").textContent = status.group ? status.group.name : "home pool";
  const counts = Object.entries(status.pieces).map(([state, n]) => n + " " + state);
  $("pieces").textContent = "Pieces: " + (counts.join(", ") || "none");

  const body = $("machines").tBodies[0];
  body.replaceChildren();
  for (const agent of status.agents) {
    const offer = agent.offer || {};
    const machine = agent.machine || {};
    const row = el("tr");
    row.append(
      el("td", agent.name + (agent.name === s.machine.name ? " (this one)" : "")),
      el("td", [machine.os, machine.model, machine.memory_gb ? machine.memory_gb + " GB" : null, machine.battery ? "laptop" : null]
        .filter(Boolean).join(", ")),
      el("td", [offer.held || ("offering " + gb(offer.gb) + ", " + (offer.cores ?? "?") + " cores"),
        agent.resting && "resting " + ago(agent.resting.until - status.now).replace(" ago", "") + " more: " + agent.resting.why,
        ...(agent.unsuitable || []).map((u) => "no work from job " + u.job + ": " + u.why)].filter(Boolean).join("; ")),
      el("td", offer.away ? "away" : "working"),
      el("td", ago(status.now - agent.seen)),
    );
    const cell = el("td", null, "right");
    if (agent.name !== s.machine.name) {
      if (!forgetButtons.has(agent.name)) forgetButtons.set(agent.name, forgetButton(agent.name));
      cell.append(forgetButtons.get(agent.name));
    }
    row.append(cell);
    body.append(row);
  }

  const jobsNow = JSON.stringify([status.jobs, openJob]);
  if (jobsNow === lastJobs) return;     // unchanged: leave the list (and the keyboard focus in it) alone
  lastJobs = jobsNow;
  const list = $("jobs");
  list.replaceChildren();
  for (const job of status.jobs) {
    const item = el("li");
    const button = el("button", job.name + " · " + job.id);
    button.type = "button";
    button.setAttribute("aria-current", String(job.id === openJob));
    button.addEventListener("click", () => showJob(job.id));
    item.append(button, el("span", "  " + new Date(job.created * 1000).toLocaleString(), "quiet"));
    list.append(item);
  }
  if (!status.jobs.length) list.append(el("li", "No jobs yet. Give the pool one with sparepool submit or sparepool pytest.", "quiet"));
}

function forgetButton(name) {
  const button = el("button", "Forget", "danger");
  button.type = "button";
  let armed = null;
  button.addEventListener("click", async () => {
    if (!armed) {
      button.textContent = "Sure? Forget";
      button.title = "Click again to take " + name + " out of the pool";
      armed = setTimeout(() => { armed = null; button.textContent = "Forget"; button.title = ""; }, 8000);
      return;
    }
    clearTimeout(armed);
    armed = null;
    button.textContent = "Forget";
    button.disabled = true;
    try {
      await api("/api/forget", { name });
      forgetButtons.delete(name);
      await refresh();
    } catch (e) {
      problem(e.message);
      button.disabled = false;
    }
  });
  return button;
}

const OUTCOMES = { ok: "passed", failed: "failed", cut_off: "cut off", lost: "went silent", stopped: "stopped",
  unsuitable: "could not set it up" };

function runWords(run) {
  return (OUTCOMES[run.outcome] || run.outcome) + " on " + run.agent +
    (run.outcome === "failed" && run.exit_code != null ? " (exit " + run.exit_code + ")" : "") +
    (run.copy ? " (second run)" : "");
}

async function showJob(id) {
  if (id !== openJob) openOutput.clear();
  openJob = id;
  try {
    const job = await api("/api/jobs/" + encodeURIComponent(id));
    if (id !== openJob) return;          // another job was opened meanwhile
    openJobDone = job.done;
    $("job").hidden = false;
    const counts = Object.entries(job.counts).map(([state, n]) => n + " " + state).join(", ");
    $("job-title").textContent = job.name + " · " + job.id + " · " + counts + (job.done ? "" : " (running)");
    const body = $("job-pieces").tBodies[0];
    body.replaceChildren();
    for (const piece of job.pieces) {
      const row = el("tr");
      const where = [piece.agent && "on " + piece.agent, piece.seconds != null && Math.round(piece.seconds) + " s",
        piece.cut_offs && "cut off " + piece.cut_offs + "×", piece.lost && "lost " + piece.lost + "×", piece.note,
        piece.copy_agent && "second run on " + piece.copy_agent,
        (piece.attempts || []).length > 1 && "runs: " + piece.attempts.map(runWords).join(", then ")]
        .filter(Boolean).join("; ");
      const command = el("td");
      command.append(el("code", piece.cmd.split(" && : ready && ").pop()));
      if (piece.output && piece.output.trim()) {
        const details = el("details");
        details.open = openOutput.has(piece.id);
        details.addEventListener("toggle", () => {
          if (details.open) openOutput.add(piece.id); else openOutput.delete(piece.id);
        });
        details.append(el("summary", "output" + (piece.exit_code != null ? " (exit " + piece.exit_code + ")" : "")),
          el("pre", piece.output.trim().split("\n").slice(-200).join("\n")));
        command.append(details);
      }
      row.append(el("td", piece.id), el("td", piece.state, "state-" + piece.state), command, el("td", where));
      body.append(row);
    }
    if (lastState) renderPool(lastState);
  } catch (e) {
    problem(e.message);
  }
}

async function refresh() {
  try {
    const s = await api("/api/state");
    lastState = s;
    $("version").textContent = "sparepool " + s.version;
    problem(s.error);
    renderMe(s);
    renderPool(s);
  } catch (e) {
    problem(e.message === "Failed to fetch" ? "sparepool ui has stopped. Run it again to use this page." : e.message);
  }
}

for (const button of document.querySelectorAll(".modes button")) {
  button.addEventListener("click", async () => {
    try {
      await api("/api/mode", { mode: button.dataset.mode });
      await refresh();
    } catch (e) {
      problem(e.message);
    }
  });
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

refresh();
setInterval(() => {
  refresh();
  if (openJob && !openJobDone && !document.hidden) showJob(openJob);
}, 5000);
