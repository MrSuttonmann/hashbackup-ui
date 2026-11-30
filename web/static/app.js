"use strict";

const $ = (sel) => document.querySelector(sel);
const state = { version: null, path: document.body.dataset.start || "/", versions: [] };
let jobTimer = null;

function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) n.setAttribute(k, v);
  }
  for (const kid of kids) if (kid != null) n.append(kid);
  return n;
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    ...opts,
    headers: { "X-HBUI": "1", "Content-Type": "application/json", ...(opts.headers || {}) },
  });
  let body;
  try { body = await res.json(); } catch { body = { error: `Unexpected response (${res.status}).` }; }
  if (!res.ok) throw new Error(body.error || `Request failed (${res.status}).`);
  return body;
}

function versionLabel(v) { return v === null ? "the latest version" : `version ${v}`; }

function notice(text, isError = false) {
  const n = $("#notice");
  n.hidden = !text;
  n.textContent = text || "";
  n.classList.toggle("error", isError);
}

/* ---------- URL state: #v=12&p=/etc ---------- */
function readHash() {
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.has("p")) state.path = h.get("p") || "/";
  if (h.has("v")) state.version = /^\d+$/.test(h.get("v")) ? Number(h.get("v")) : null;
}
function writeHash() {
  const h = new URLSearchParams();
  if (state.version !== null) h.set("v", state.version);
  h.set("p", state.path);
  history.replaceState(null, "", "#" + h.toString());
}

/* ---------- versions ---------- */
async function loadVersions() {
  const list = $("#versions");
  try {
    const data = await api("/api/versions");
    state.versions = data.versions;
    renderVersions();
    if (!data.versions.length) {
      list.append(el("li", { class: "muted note-li", text: "Couldn't read the list of older versions from hb versions." }));
    }
  } catch (e) {
    list.replaceChildren(el("li", { class: "muted", text: e.message }));
  }
}

function renderVersions() {
  const items = [{ version: null, date: "Most recent backup" }, ...state.versions];
  $("#versions").replaceChildren(...items.map((v) =>
    el("li", {},
      el("button", {
        type: "button",
        "aria-current": v.version === state.version ? "true" : "false",
        onclick: () => { state.version = v.version; renderVersions(); loadDir(state.path); },
      },
        el("span", { class: "v", text: v.version === null ? "Latest" : `Version ${v.version}` }),
        v.date ? el("span", { class: "d", text: v.date }) : null,
        v.details ? el("span", { class: "d", text: v.details }) : null))));
}

/* ---------- browsing ---------- */
const ICON_DIR = '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path fill="currentColor" d="M1.5 3A1.5 1.5 0 0 1 3 1.5h3.2l1.6 1.8H13A1.5 1.5 0 0 1 14.5 4.8v7.7A1.5 1.5 0 0 1 13 14H3a1.5 1.5 0 0 1-1.5-1.5z"/></svg>';
const ICON_FILE = '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.3" d="M3.5 1.5h6l3 3v10h-9z M9.5 1.5v3h3"/></svg>';

function icon(type) {
  const t = document.createElement("template");
  t.innerHTML = type === "dir" ? ICON_DIR : ICON_FILE;
  return t.content.firstChild;
}

function renderCrumbs() {
  const parts = state.path.split("/").filter(Boolean);
  const nodes = [];
  const go = (p) => el("button", { type: "button", class: "link", onclick: () => loadDir(p) });
  const root = go("/"); root.textContent = "/";
  if (!parts.length) root.setAttribute("aria-current", "page");
  nodes.push(root);
  parts.forEach((part, i) => {
    const p = "/" + parts.slice(0, i + 1).join("/");
    const b = go(p); b.textContent = part;
    if (i === parts.length - 1) b.setAttribute("aria-current", "page");
    if (i > 0) nodes.push(el("span", { class: "sep", text: "/", "aria-hidden": "true" }));
    nodes.push(b);
  });
  $("#crumbs").replaceChildren(...nodes);
  $("#restore-here").disabled = state.path === "/";
}

function placeholder(text) {
  $("#listing tbody").replaceChildren(el("tr", { class: "placeholder" }, el("td", { colspan: "4", text })));
}

async function loadDir(path) {
  state.path = path;
  writeHash();
  renderCrumbs();
  notice("");
  placeholder("Reading the backup…");
  try {
    const q = new URLSearchParams({ path, version: state.version ?? "latest" });
    const data = await api("/api/ls?" + q);
    if (data.path !== state.path) return; // user navigated away meanwhile
    if (data.truncated) notice("This listing was cut short because the folder is very large. Some entries may be missing.");
    if (!data.entries.length) {
      placeholder(data.messages.length ? data.messages.join(" ") : `Nothing in this folder in ${versionLabel(state.version)}.`);
      return;
    }
    $("#listing tbody").replaceChildren(...data.entries.map(row));
  } catch (e) {
    placeholder("");
    notice(e.message, true);
  }
}

function humanSize(s) {
  if (s == null || !/^\d+$/.test(s)) return s ?? "";
  let n = Number(s), u = 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  while (n >= 1024 && u < units.length - 1) { n /= 1024; u++; }
  return u === 0 ? `${n} B` : `${n.toFixed(n < 10 ? 1 : 0)} ${units[u]}`;
}

function row(e) {
  const nameCell = el("td", {}, el("span", { class: "name" }, icon(e.type),
    e.type === "dir"
      ? el("button", { type: "button", class: "link", text: e.name, onclick: () => loadDir(e.path) })
      : el("span", { text: e.name }),
    e.note ? el("span", { class: "tag", text: e.note }) : null,
    e.target ? el("span", { class: "target", text: "→ " + e.target }) : null));
  return el("tr", { class: "t-" + e.type },
    nameCell,
    el("td", { class: "num", text: e.type === "dir" ? "" : humanSize(e.size), title: e.size && /^\d+$/.test(e.size) ? `${e.size} bytes` : null }),
    el("td", { class: "date", text: e.date ?? "" }),
    el("td", { class: "act" },
      el("button", { type: "button", text: "Restore", "aria-label": `Restore ${e.name}`, onclick: () => confirmRestore(e.path) })));
}

/* ---------- restores ---------- */
function confirmRestore(path) {
  const d = $("#confirm");
  const p = $("#confirm-text");
  p.replaceChildren("Restore ", el("code", { text: path }), ` from ${versionLabel(state.version)} into a new folder in your restore directory? Nothing in its original location is changed.`);
  const version = state.version;
  d.returnValue = "";
  d.onclose = async () => {
    if (d.returnValue !== "ok") return;
    try {
      await api("/api/restore", { method: "POST", body: JSON.stringify({ path, version }) });
      notice("");
      loadJobs();
    } catch (e) {
      notice(e.message, true);
    }
  };
  d.showModal();
}

const STATUS = { running: "Restoring…", done: "Restored", failed: "Failed", interrupted: "Interrupted" };

async function loadJobs() {
  clearTimeout(jobTimer);
  let running = false;
  try {
    const { jobs } = await api("/api/jobs");
    running = jobs.some((j) => j.status === "running");
    $("#jobs").replaceChildren(...(jobs.length ? jobs.map(jobItem)
      : [el("li", { class: "muted", text: "No restores yet. Pick a file or folder and choose Restore." })]));
  } catch (e) {
    $("#jobs").replaceChildren(el("li", { class: "muted", text: e.message }));
  }
  jobTimer = setTimeout(loadJobs, running ? 3000 : 30000);
}

function jobItem(j) {
  return el("li", { class: "job" },
    el("div", { class: "path", text: j.path }),
    el("div", { class: "meta", text: `${j.version === null ? "Latest" : "Version " + j.version}, into ${j.folder}` }),
    el("div", { class: "row" },
      el("span", { class: "status " + j.status, text: STATUS[j.status] || j.status }),
      el("button", { type: "button", class: "quiet", text: "View log", onclick: () => showLog(j.id) })));
}

async function showTextDialog(title, loader) {
  $("#text-title").textContent = title;
  $("#text-body").textContent = "Loading…";
  $("#text-dialog").showModal();
  try { $("#text-body").textContent = (await loader()) || "(no output)"; }
  catch (e) { $("#text-body").textContent = e.message; }
}

function showLog(id) {
  showTextDialog("Restore log", async () => (await api("/api/jobs/" + encodeURIComponent(id))).log);
}

$("#stats-btn").addEventListener("click", () =>
  showTextDialog("Backup stats", async () => (await api("/api/stats")).text));
$("#restore-here").addEventListener("click", () => confirmRestore(state.path));
window.addEventListener("hashchange", () => { readHash(); renderVersions(); loadDir(state.path); });

readHash();
renderVersions();
loadVersions();
loadDir(state.path);
loadJobs();
