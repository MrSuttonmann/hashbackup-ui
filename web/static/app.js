"use strict";

const $ = (sel) => document.querySelector(sel);
const state = {
  version: null,            // null = latest
  compare: null,            // null = off, "latest" or a version number
  path: document.body.dataset.start || "/",
  versions: [],             // newest first: {version, date, details}
  downloadMax: 0,           // bytes; 0 = downloads off
};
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

async function request(url, opts = {}) {
  const res = await fetch(url, {
    ...opts,
    headers: { "X-HBUI": "1", "Content-Type": "application/json", ...(opts.headers || {}) },
  });
  if (!res.ok) {
    let body;
    try { body = await res.json(); } catch { body = {}; }
    throw new Error(body.error || `Request failed (${res.status}).`);
  }
  return res;
}
async function api(url, opts) { return (await request(url, opts)).json(); }
const post = (url, data) => api(url, { method: "POST", body: JSON.stringify(data || {}) });

const label = (v) => (v === null ? "the latest version" : `version ${v}`);
const shortLabel = (v) => (v === null ? "Latest" : `Version ${v}`);
const versionParam = (v) => (v === null ? "latest" : String(v));

function notice(text, kind = "warn") {
  const n = $("#notice");
  n.hidden = !text;
  n.textContent = text || "";
  n.classList.toggle("error", kind === true || kind === "error");
  n.classList.toggle("info", kind === "info");
}

function humanSize(s) {
  if (s == null || !/^\d+$/.test(s)) return s ?? "";
  let n = Number(s), u = 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  while (n >= 1024 && u < units.length - 1) { n /= 1024; u++; }
  return u === 0 ? `${n} B` : `${n.toFixed(n < 10 ? 1 : 0)} ${units[u]}`;
}

function confirmDialog(title, body, okLabel) {
  const d = $("#confirm");
  $("#confirm-title").textContent = title;
  $("#confirm-text").replaceChildren(...body);
  $("#confirm-ok").textContent = okLabel;
  d.returnValue = "";
  return new Promise((resolve) => {
    d.addEventListener("close", () => resolve(d.returnValue === "ok"), { once: true });
    d.showModal();
  });
}

/* ---------- URL state: #v=12&c=10&p=/etc ---------- */
function readHash() {
  const h = new URLSearchParams(location.hash.slice(1));
  const num = (x) => (/^\d+$/.test(x || "") ? Number(x) : null);
  state.path = h.get("p") || state.path;
  state.version = num(h.get("v"));
  const c = h.get("c");
  state.compare = c === "latest" ? "latest" : num(c);
}
function writeHash() {
  const h = new URLSearchParams();
  if (state.version !== null) h.set("v", state.version);
  if (state.compare !== null) h.set("c", state.compare);
  h.set("p", state.path);
  history.replaceState(null, "", "#" + h.toString());
}
const compareVersion = () => (state.compare === "latest" ? null : state.compare);

/* ---------- versions ---------- */
async function loadVersions() {
  try {
    const data = await api("/api/versions");
    state.versions = data.versions;
    renderVersions();
    renderCompareSelect();
    setupJump();
    if (!data.versions.length) {
      $("#versions").append(el("li", { class: "muted note-li", text: "Couldn't read the list of older versions from hb versions." }));
    }
  } catch (e) {
    $("#versions").replaceChildren(el("li", { class: "muted", text: e.message }));
  }
}

function selectVersion(v) {
  state.version = v;
  if (state.compare !== null && compareVersion() === v) state.compare = null;
  renderVersions();
  renderCompareSelect();
  loadDir(state.path);
}

function renderVersions() {
  const items = [{ version: null, date: "Most recent backup" }, ...state.versions];
  $("#versions").replaceChildren(...items.map((v) =>
    el("li", {},
      el("button", {
        type: "button",
        "data-version": versionParam(v.version),
        "aria-current": v.version === state.version ? "true" : "false",
        onclick: () => selectVersion(v.version),
      },
        el("span", { class: "v", text: shortLabel(v.version) }),
        v.date ? el("span", { class: "d", text: v.date }) : null,
        v.details ? el("span", { class: "d", text: v.details }) : null))));
}

function setupJump() {
  const dated = state.versions.filter((v) => v.date);
  const input = $("#jump-date");
  if (!dated.length) { input.closest("label").hidden = true; return; }
  input.min = dated[dated.length - 1].date.slice(0, 10);
  input.max = dated[0].date.slice(0, 10);
}

$("#jump-date").addEventListener("change", (ev) => {
  const day = ev.target.value;
  if (!day) return;
  // Newest backup that started on or before the end of the chosen day
  const hit = state.versions.find((v) => v.date && v.date.slice(0, 10) <= day);
  if (!hit) { notice(`No backup on or before ${day}.`); return; }
  selectVersion(hit.version);
  document.querySelector(`#versions [data-version="${hit.version}"]`)?.scrollIntoView({ block: "nearest" });
});

function renderCompareSelect() {
  const sel = $("#compare");
  const opts = [el("option", { value: "", text: "Off" })];
  const all = [{ version: null, date: "" }, ...state.versions];
  for (const v of all) {
    if (v.version === state.version) continue;
    const value = versionParam(v.version);
    opts.push(el("option", {
      value,
      text: shortLabel(v.version) + (v.date ? `, ${v.date.slice(0, 10)}` : ""),
      selected: state.compare !== null && versionParam(compareVersion()) === value ? "selected" : null,
    }));
  }
  sel.replaceChildren(...opts);
  if (state.compare === null) sel.value = "";
}

$("#compare").addEventListener("change", (ev) => {
  const v = ev.target.value;
  state.compare = v === "" ? null : v === "latest" ? "latest" : Number(v);
  loadDir(state.path);
});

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
  const go = (p, text) => el("button", { type: "button", class: "link", text, onclick: () => loadDir(p) });
  const root = go("/", "/");
  if (!parts.length) root.setAttribute("aria-current", "page");
  const nodes = [root];
  parts.forEach((part, i) => {
    const b = go("/" + parts.slice(0, i + 1).join("/"), part);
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
  const comparing = state.compare !== null;
  try {
    let data;
    if (comparing) {
      const q = new URLSearchParams({ path, a: versionParam(state.version), b: versionParam(compareVersion()) });
      data = await api("/api/compare?" + q);
    } else {
      const q = new URLSearchParams({ path, version: versionParam(state.version) });
      data = await api("/api/ls?" + q);
    }
    if (data.path !== state.path) return; // navigated away meanwhile
    if (comparing) {
      notice(`Showing what changed in this folder from ${label(data.old)} to ${label(data.new)}. Only this folder is compared; open a subfolder to compare inside it.`, "info");
    }
    if (data.truncated) notice("This listing was cut short because the folder is very large. Some entries may be missing.");
    if (!data.entries.length) {
      placeholder(comparing ? "No differences in this folder."
        : data.messages?.length ? data.messages.join(" ") : `Nothing in this folder in ${label(state.version)}.`);
      return;
    }
    $("#listing tbody").replaceChildren(...data.entries.map(row));
  } catch (e) {
    placeholder("");
    notice(e.message, true);
  }
}

const CHANGE_TEXT = { added: "Added", removed: "Removed", changed: "Changed" };

function row(e) {
  const version = "version" in e ? e.version : state.version;
  const canDownload = e.type === "file" && state.downloadMax > 0 && /^\d+$/.test(e.size || "")
    && Number(e.size) <= state.downloadMax;
  const nameCell = el("td", {}, el("span", { class: "name" }, icon(e.type),
    e.type === "dir"
      ? el("button", { type: "button", class: "link", text: e.name, onclick: () => loadDir(e.path) })
      : el("span", { text: e.name }),
    e.change ? el("span", { class: "tag change-" + e.change, text: CHANGE_TEXT[e.change] }) : null,
    e.note ? el("span", { class: "tag", text: e.note }) : null,
    e.target ? el("span", { class: "target", text: "→ " + e.target }) : null));
  const actions = el("span", { class: "row-actions" },
    e.type !== "dir" ? el("button", { type: "button", class: "quiet", text: "History",
      "aria-label": `History of ${e.name}`, onclick: () => showHistory(e.path) }) : null,
    canDownload ? el("button", { type: "button", class: "quiet", text: "Download",
      "aria-label": `Download ${e.name}`, onclick: () => download(e.path, version) }) : null,
    el("button", { type: "button", text: "Restore", "aria-label": `Restore ${e.name}`,
      onclick: () => confirmRestore(e.path, version) }));
  return el("tr", { class: "t-" + e.type },
    nameCell,
    el("td", { class: "num", text: e.type === "dir" ? "" : humanSize(e.size),
      title: /^\d+$/.test(e.size || "") ? `${e.size} bytes` : null }),
    el("td", { class: "date", text: e.date ?? "" }),
    el("td", { class: "act" }, actions));
}

/* ---------- history ---------- */
// The version to ask hb for when restoring a saved copy: the oldest *active*
// version at or after the one it was saved in, and before the next copy.
// (The version it was saved in may since have been pruned by retain.)
function activeVersionFor(savedIn, nextSavedIn) {
  const candidates = state.versions
    .map((v) => v.version)
    .filter((v) => v >= savedIn && (nextSavedIn == null || v < nextSavedIn));
  return candidates.length ? Math.min(...candidates) : savedIn;
}

async function showHistory(path) {
  const d = $("#history");
  const body = $("#history-rows");
  $("#history-path").textContent = path;
  body.replaceChildren(el("tr", { class: "placeholder" }, el("td", { colspan: "4", text: "Reading the backup…" })));
  d.showModal();
  try {
    const data = await api("/api/history?" + new URLSearchParams({ path }));
    if (!data.copies.length) {
      body.replaceChildren(el("tr", { class: "placeholder" }, el("td", { colspan: "4", text: "HashBackup didn't list any saved copies of this file." })));
      return;
    }
    body.replaceChildren(...data.copies.map((c, i) => {
      const newer = i === 0 ? null : data.copies[i - 1].saved_in;
      const v = activeVersionFor(c.saved_in, newer);
      const info = state.versions.find((x) => x.version === v);
      const canDownload = c.type === "file" && state.downloadMax > 0 && /^\d+$/.test(c.size || "")
        && Number(c.size) <= state.downloadMax;
      return el("tr", {},
        el("td", {}, el("span", { class: "v", text: `Version ${c.saved_in}` }),
          info?.date ? el("span", { class: "d block", text: info.date }) : null,
          v !== c.saved_in ? el("span", { class: "d block", text: `Version ${c.saved_in} was pruned; restores from version ${v}` }) : null,
          c.note ? el("span", { class: "tag", text: c.note }) : null),
        el("td", { class: "num", text: humanSize(c.size) }),
        el("td", { class: "date", text: c.date ?? "" }),
        el("td", { class: "act" }, el("span", { class: "row-actions" },
          canDownload ? el("button", { type: "button", class: "quiet", text: "Download",
            onclick: () => download(path, v) }) : null,
          el("button", { type: "button", text: "Restore",
            onclick: () => { d.close(); confirmRestore(path, v); } }))));
    }));
    if (data.truncated) body.append(el("tr", { class: "placeholder" }, el("td", { colspan: "4", text: "The list was cut short; older copies may be missing." })));
  } catch (e) {
    body.replaceChildren(el("tr", { class: "placeholder" }, el("td", { colspan: "4", text: e.message })));
  }
}

/* ---------- downloads ---------- */
async function download(path, version) {
  const name = path.split("/").pop();
  notice(`Fetching ${name} from ${label(version)}…`);
  try {
    const res = await request("/api/download", { method: "POST", body: JSON.stringify({ path, version }) });
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = el("a", { href: url, download: name });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    notice("");
  } catch (e) {
    notice(e.message, true);
  }
}

/* ---------- restores ---------- */
async function confirmRestore(path, version) {
  const ok = await confirmDialog("Restore a copy?",
    ["Restore ", el("code", { text: path }), ` from ${label(version)} into a new folder in your restore directory? Nothing in its original location is changed.`],
    "Restore");
  if (!ok) return;
  try {
    await post("/api/restore", { path, version });
    notice("");
    loadJobs();
  } catch (e) {
    notice(e.message, true);
  }
}

const STATUS = { running: "Restoring…", done: "Restored", failed: "Failed",
  interrupted: "Interrupted", cancelled: "Cancelled" };

async function loadJobs() {
  clearTimeout(jobTimer);
  let running = false;
  try {
    const data = await api("/api/jobs");
    const changedCap = data.download_max !== state.downloadMax;
    state.downloadMax = data.download_max || 0;
    running = data.jobs.some((j) => j.status === "running");
    $("#jobs").replaceChildren(...(data.jobs.length ? data.jobs.map(jobItem)
      : [el("li", { class: "muted", text: "No restores yet. Pick a file or folder and choose Restore." })]));
    if (changedCap) loadDir(state.path); // show Download buttons once the cap is known
  } catch (e) {
    $("#jobs").replaceChildren(el("li", { class: "muted", text: e.message }));
  }
  jobTimer = setTimeout(loadJobs, running ? 3000 : 30000);
}

async function jobAction(fn) {
  try { await fn(); } catch (e) { notice(e.message, true); }
  loadJobs();
}

function jobItem(j) {
  const cancel = () => jobAction(async () => {
    const ok = await confirmDialog("Cancel this restore?",
      ["Stop restoring ", el("code", { text: j.path }), "? Anything already restored stays in its folder until you delete it."],
      "Cancel restore");
    if (ok) await post(`/api/jobs/${encodeURIComponent(j.id)}/cancel`);
  });
  const del = () => jobAction(async () => {
    const ok = await confirmDialog("Delete this restored copy?",
      ["Delete ", el("code", { text: j.folder }), " and everything in it from your restore directory? Your backup and the original files aren't affected."],
      "Delete copy");
    if (ok) await post(`/api/jobs/${encodeURIComponent(j.id)}/delete`);
  });
  return el("li", { class: "job" },
    el("div", { class: "path", text: j.path }),
    el("div", { class: "meta", text: `${shortLabel(j.version)}, into ${j.folder}` }),
    el("div", { class: "row" },
      el("span", { class: "status " + j.status, text: STATUS[j.status] || j.status }),
      el("span", { class: "row-actions" },
        el("button", { type: "button", class: "quiet", text: "Log", "aria-label": "View log", onclick: () => showLog(j.id) }),
        j.status === "running"
          ? el("button", { type: "button", class: "quiet danger", text: "Cancel", onclick: cancel })
          : el("button", { type: "button", class: "quiet danger", text: "Delete", onclick: del }))));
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

/* ---------- times ---------- */
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

// hb's local "YYYY-MM-DD HH:MM[:SS]" as "1 Dec 2026 02:00"; anything else as given.
function localDate(s) {
  const m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::\d{2})?$/.exec((s || "").trim());
  if (!m || Number(m[2]) < 1 || Number(m[2]) > 12) return s ?? "";
  return `${Number(m[3])} ${MONTHS[Number(m[2]) - 1]} ${m[1]} ${m[4]}:${m[5]}`;
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function agoSeconds(sec) {
  if (sec < 45) return "just now";
  if (sec < 3600) return plural(Math.max(1, Math.round(sec / 60)), "minute") + " ago";
  if (sec < 48 * 3600) return plural(Math.round(sec / 3600), "hour") + " ago";
  return plural(Math.round(sec / 86400), "day") + " ago";
}

// A UTC ISO string from Python's isoformat(), relative to now.
function ago(iso) {
  const t = Date.parse(String(iso || "").replace(/(\.\d{3})\d+/, "$1"));
  return Number.isNaN(t) ? "" : agoSeconds(Math.max(0, (Date.now() - t) / 1000));
}

function hoursAgo(h) {
  if (h < 1) return agoSeconds(h * 3600);
  if (h < 48) return plural(Number(h.toFixed(1)), "hour") + " ago";
  return plural(Math.round(h / 24), "day") + " ago";
}

function setNotice(n, text) {
  n.hidden = !text;
  n.textContent = text || "";
}

/* ---------- status dialog ---------- */
const ALERT_STATUS = { ok: "OK", overdue: "Overdue", error: "Can't read HashBackup", unknown: "Not checked yet" };
const ACTIVE_TEXT = { overdue: "No recent backup (overdue)", error: "Can't read HashBackup" };

async function showStatus() {
  const d = $("#status-dialog");
  setNotice($("#status-overdue"), "");
  $("#status-backup").replaceChildren(el("p", { class: "muted", text: "Loading…" }));
  $("#status-alerts").replaceChildren();
  if (!d.open) d.showModal();
  try {
    const data = await api("/api/status");
    renderStatus(data);
  } catch (e) {
    $("#status-backup").replaceChildren(el("p", { class: "notice error", text: e.message }));
  }
}

function renderStatus(data) {
  const b = data.backup || {};
  const newest = b.newest;
  const overdue = data.overdue_hours != null && newest && newest.age_hours != null
    && newest.age_hours > data.overdue_hours;
  setNotice($("#status-overdue"), overdue
    ? `No backup for ${Math.round(newest.age_hours)} hours (limit ${data.overdue_hours}). The last one was v${newest.version}.`
    : "");

  const backup = $("#status-backup");
  if (b.error) {
    backup.replaceChildren(el("p", { class: "notice", text: b.error }));
  } else if (!newest) {
    backup.replaceChildren(el("p", { class: "muted", text: "No backups yet." }));
  } else {
    const parts = [`v${newest.version}`];
    if (newest.date) {
      parts.push(localDate(newest.date) + (newest.age_hours != null ? ` (${hoursAgo(newest.age_hours)})` : ""));
    }
    if (newest.duration) parts.push(`took ${newest.duration}`);
    backup.replaceChildren(
      el("p", { class: "kv" }, el("span", { class: "k", text: "Newest backup" }), el("span", { text: parts.join(" · ") })),
      el("h3", { text: "Recent backups" }),
      el("div", { class: "table-wrap" }, el("table", {},
        el("thead", {}, el("tr", {}, ...["Version", "Started", "Took", "Files", "Added"].map((h, i) =>
          el("th", { scope: "col", class: i >= 3 ? "num" : i === 1 ? "date" : null, text: h })))),
        el("tbody", {}, ...(b.recent || []).map((r) => el("tr", {},
          el("td", { class: "v", text: `v${r.version}` }),
          el("td", { class: "date", text: localDate(r.date) }),
          el("td", { text: r.duration ?? "" }),
          el("td", { class: "num", text: r.files ?? "" }),
          el("td", { class: "num", text: humanSize(r.space) })))))));
  }

  const box = $("#status-alerts");
  const a = data.alerts;
  if (!a) {
    box.replaceChildren(el("p", { class: "notice error", text: data.alerts_error || "Alerts aren't available." }));
    return;
  }
  const kids = [el("p", { text: `Status: ${ALERT_STATUS[a.status] || a.status}`
    + (a.last_check_utc ? ` · last checked ${ago(a.last_check_utc)}` : "") })];
  if (a.active && a.active.length) {
    kids.push(el("p", { class: "bad", text: "Active alerts: " + a.active.map((k) => ACTIVE_TEXT[k] || k).join(", ") }));
  }
  if (a.last_error) kids.push(el("p", { class: "muted", text: "Last error:" }), el("pre", { text: a.last_error }));
  if (a.last_notify) {
    const n = a.last_notify;
    kids.push(el("p", { class: n.failed ? "bad" : null,
      text: `Last notification: sent ${n.sent} · failed ${n.failed} · ${ago(n.at)}`
        + (n.error ? ` (${n.error})` : "") }));
  }
  if (a.pending > 0) {
    kids.push(el("p", { class: "bad", text: `${plural(a.pending, "notification")} waiting to be retried` }));
  }
  if (a.last_ping) {
    kids.push(el("p", { text: a.last_ping.ok
      ? `Last ping: sent ${ago(a.last_ping.at)}`
      : `Last ping: failed ${ago(a.last_ping.at)}` + (a.last_ping.error ? ` (${a.last_ping.error})` : "") }));
  }
  box.replaceChildren(...kids);
}

/* ---------- settings dialog ---------- */
const NUM_FIELDS = { overdue_hours: "#set-overdue", check_minutes: "#set-check", fail_checks: "#set-fail" };
const PING_FIELDS = {
  ping_url: { input: "#set-ping", clear: "#set-ping-clear" },
  fail_ping_url: { input: "#set-fail-ping", clear: "#set-fail-ping-clear" },
};
const settingsUI = {
  saved: null,          // public view from hb-alerts (redacted targets and pings)
  pending: [],          // notification URLs added but not saved yet
  removed: new Set(),   // saved target ids marked for removal
  cleared: new Set(),   // ping fields the user cleared
  errors: {},           // last 400 errors map
  results: {},          // target id -> test result
  busy: false,
};

function settingsMessage(error, info) {
  setNotice($("#settings-error"), error);
  setNotice($("#settings-info"), info);
}

function settingsEnabled(on) {
  $("#settings-fields").disabled = !on;
  for (const id of ["#set-test-notify", "#set-test-ping", "#set-save"]) $(id).disabled = !on || settingsUI.busy;
}

async function showSettings() {
  const d = $("#settings-dialog");
  Object.assign(settingsUI, { saved: null, pending: [], removed: new Set(), cleared: new Set(), errors: {}, results: {}, busy: false });
  settingsMessage("", "");
  $("#settings-note").textContent = "Loading…";
  $("#set-target-new").value = "";
  clearPingResults();
  settingsEnabled(false);
  if (!d.open) d.showModal();
  try {
    const data = await api("/api/alerts/settings");
    fillSettings(data.settings);
    $("#settings-note").textContent = "";
    settingsEnabled(true);
  } catch (e) {
    $("#settings-note").textContent = "";
    $("#set-targets").replaceChildren();
    settingsMessage(e.message, "");
  }
}

function fillSettings(s) {
  settingsUI.saved = s;
  $("#set-name").value = s.name ?? "";
  for (const [k, sel] of Object.entries(NUM_FIELDS)) $(sel).value = s[k] ?? "";
  $("#set-restore").checked = !!s.restore_alerts;
  $("#set-paths").checked = !!s.include_paths;
  for (const k of Object.keys(PING_FIELDS)) $(PING_FIELDS[k].input).value = "";
  renderPings();
  renderTargets();
  renderFieldErrors();
}

function renderPings() {
  for (const [k, f] of Object.entries(PING_FIELDS)) {
    const saved = settingsUI.saved?.[k] || "";
    $(f.input).placeholder = settingsUI.cleared.has(k) ? "Will be cleared when you save"
      : saved || "Not set";
    $(f.clear).hidden = !saved || settingsUI.cleared.has(k);
  }
}

function testResult(r) {
  if (!r) return null;
  return el("span", { class: "test-result " + (r.ok ? "ok" : "bad"),
    text: r.ok ? "✔ sent" : `✖ ${r.error || "failed"}` });
}

function renderTargets() {
  const saved = settingsUI.saved?.targets || [];
  const items = saved.map((t) => {
    const gone = settingsUI.removed.has(t.id);
    return el("li", { class: gone ? "removed" : null },
      el("span", { class: "target-url", text: t.target }),
      gone ? el("span", { class: "tag", text: "Removed when you save" }) : testResult(settingsUI.results[t.id]),
      el("button", { type: "button", class: "quiet" + (gone ? "" : " danger"), text: gone ? "Undo" : "Remove",
        "aria-label": `${gone ? "Undo removing" : "Remove"} ${t.target}`,
        onclick: () => {
          if (gone) settingsUI.removed.delete(t.id); else settingsUI.removed.add(t.id);
          renderTargets();
        } }));
  });
  settingsUI.pending.forEach((url, i) => {
    const err = settingsUI.errors[`add_targets.${i}`];
    items.push(el("li", { class: "pending" },
      el("span", { class: "target-url", text: url }),
      el("span", { class: "tag", text: "Not saved yet" }),
      el("button", { type: "button", class: "quiet danger", text: "Remove", "aria-label": `Remove ${url}`,
        onclick: () => {
          settingsUI.pending.splice(i, 1);
          // indexes shift, so per-target errors no longer line up
          for (const k of Object.keys(settingsUI.errors)) if (k.startsWith("add_targets.")) delete settingsUI.errors[k];
          renderTargets();
        } }),
      err ? el("span", { class: "field-error", text: err }) : null));
  });
  $("#set-targets").replaceChildren(...(items.length ? items
    : [el("li", { class: "muted", text: "No notification URLs yet." })]));
}

function renderFieldErrors() {
  const errs = settingsUI.errors;
  const shown = new Set();
  for (const span of document.querySelectorAll("#settings-dialog [data-error-for]")) {
    const key = span.dataset.errorFor;
    span.textContent = errs[key] || "";
    if (errs[key]) shown.add(key);
    const input = document.querySelector(`#settings-dialog [aria-describedby~="${span.id}"]`);
    if (input) input.setAttribute("aria-invalid", errs[key] ? "true" : "false");
  }
  const general = Object.entries(errs)
    .filter(([k]) => !shown.has(k) && !/^add_targets\.\d+$/.test(k))
    .map(([, v]) => v);
  if (Object.keys(errs).length) {
    settingsMessage(general.join(" ") || "Some settings need fixing before they can be saved.", "");
  }
}

function settingsChanges() {
  const s = settingsUI.saved;
  const c = {};
  const name = $("#set-name").value;
  if (name !== (s.name ?? "")) c.name = name;
  for (const [k, sel] of Object.entries(NUM_FIELDS)) {
    const v = $(sel).value.trim();
    if (v !== String(s[k] ?? "")) c[k] = /^\d+$/.test(v) ? Number(v) : v;
  }
  if ($("#set-restore").checked !== !!s.restore_alerts) c.restore_alerts = $("#set-restore").checked;
  if ($("#set-paths").checked !== !!s.include_paths) c.include_paths = $("#set-paths").checked;
  for (const [k, f] of Object.entries(PING_FIELDS)) {
    const v = $(f.input).value.trim();
    if (v) c[k] = v;
    else if (settingsUI.cleared.has(k)) c[k] = "";
  }
  if (settingsUI.pending.length) c.add_targets = [...settingsUI.pending];
  if (settingsUI.removed.size) c.remove_targets = [...settingsUI.removed];
  return c;
}

function addPendingTarget() {
  const input = $("#set-target-new");
  const url = input.value.trim();
  if (!url) return;
  settingsUI.pending.push(url);
  input.value = "";
  renderTargets();
  input.focus();
}

// POST that hands back the JSON body of a 400 with an `errors` map instead of throwing.
async function postSettings(data) {
  const res = await fetch("/api/alerts/settings", {
    method: "POST",
    headers: { "X-HBUI": "1", "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  let body;
  try { body = await res.json(); } catch { body = {}; }
  if (res.ok || (res.status === 400 && body.errors)) return body;
  throw new Error(body.error || `Request failed (${res.status}).`);
}

async function settingsTask(fn) {
  settingsUI.busy = true;
  settingsEnabled(true);
  try { await fn(); } catch (e) { settingsMessage(e.message, ""); }
  settingsUI.busy = false;
  settingsEnabled(!!settingsUI.saved);
}

function saveSettings() {
  const changes = settingsChanges();
  if (!Object.keys(changes).length) {
    settingsMessage("", "Nothing has changed.");
    return;
  }
  settingsMessage("", "");
  $("#settings-note").textContent = "Saving…";
  return settingsTask(async () => {
    try {
      const body = await postSettings(changes);
      if (body.errors) {
        settingsUI.errors = body.errors;
        renderTargets();
        renderFieldErrors();
        return;
      }
      Object.assign(settingsUI, { pending: [], removed: new Set(), cleared: new Set(), errors: {}, results: {} });
      fillSettings(body.settings);
      clearPingResults();
      settingsMessage("", "Settings saved.");
    } finally {
      $("#settings-note").textContent = "";
    }
  });
}

function clearPingResults() {
  for (const span of document.querySelectorAll("#settings-dialog [data-ping-result]")) span.replaceChildren();
}

function sendTest(kind) {
  const s = settingsUI.saved;
  settingsMessage("", "");
  if (Object.keys(settingsChanges()).length) {
    $("#settings-note").textContent = "Save first to test your changes.";
    return;
  }
  if (kind === "notify" && !s.targets.length) {
    $("#settings-note").textContent = "There are no saved notification URLs to test.";
    return;
  }
  if (kind === "ping" && !s.ping_url && !s.fail_ping_url) {
    $("#settings-note").textContent = "There are no saved ping URLs to test.";
    return;
  }
  $("#settings-note").textContent = kind === "notify" ? "Sending test notifications…" : "Sending test pings…";
  return settingsTask(async () => {
    try {
      const data = await post("/api/alerts/test", { kind });
      if (kind === "notify") {
        settingsUI.results = Object.fromEntries((data.targets || []).map((r) => [r.id, r]));
        renderTargets();
      } else {
        clearPingResults();
        for (const p of data.pings || []) {
          const span = document.querySelector(`#settings-dialog [data-ping-result="${p.which}"]`);
          if (span) span.replaceChildren(testResult(p));
        }
        if (data.note) settingsMessage("", data.note);
      }
    } finally {
      $("#settings-note").textContent = "";
    }
  });
}

$("#set-target-add").addEventListener("click", addPendingTarget);
$("#set-target-new").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") { ev.preventDefault(); addPendingTarget(); }
});
for (const [k, f] of Object.entries(PING_FIELDS)) {
  $(f.clear).addEventListener("click", () => {
    settingsUI.cleared.add(k);
    $(f.input).value = "";
    renderPings();
    $(f.input).focus();
  });
}
$("#settings-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  if (!settingsUI.busy && settingsUI.saved) saveSettings();
});
$("#set-cancel").addEventListener("click", () => $("#settings-dialog").close());
$("#set-test-notify").addEventListener("click", () => sendTest("notify"));
$("#set-test-ping").addEventListener("click", () => sendTest("ping"));
$("#status-btn").addEventListener("click", showStatus);
$("#settings-btn").addEventListener("click", showSettings);

$("#stats-btn").addEventListener("click", () =>
  showTextDialog("Backup stats", async () => (await api("/api/stats")).text));
$("#restore-here").addEventListener("click", () => confirmRestore(state.path, state.version));
window.addEventListener("hashchange", () => {
  readHash(); renderVersions(); renderCompareSelect(); loadDir(state.path);
});

readHash();
renderVersions();
loadVersions();
loadDir(state.path);
loadJobs();
