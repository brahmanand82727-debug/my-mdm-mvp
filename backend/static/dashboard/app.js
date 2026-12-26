// MDM Parent Dashboard - vanilla JS (PR B: quick controls).
// Security rules enforced:
//   - All rendering and controls use createElement/textContent only (no HTML-injection sinks,
//     no inline onclick handlers; CSP script-src 'self' blocks inline anyway).
//   - Token stored in sessionStorage only; never in URL.
//   - Clears token on explicit logout or any 401; shows non-sensitive inline errors on
//     403/404/409/5xx without leaking tokens/stack traces.
"use strict";

const TOKEN_KEY = "mdm_admin_token";

function getToken() { return sessionStorage.getItem(TOKEN_KEY); }
function setToken(t) { sessionStorage.setItem(TOKEN_KEY, t); }
function clearToken() { sessionStorage.removeItem(TOKEN_KEY); }

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text; // never HTML
  return node;
}

// --- status banner / toast (non-sensitive) ---
let statusTimer = null;
function showStatus(msg, kind) {
  const b = document.getElementById("status-banner");
  b.textContent = msg;
  b.className = "status-banner " + (kind || "ok");
  clearTimeout(statusTimer);
  statusTimer = setTimeout(() => b.classList.add("hidden"), 6000);
}

function showLogin(msg) {
  document.getElementById("app").classList.add("hidden");
  document.getElementById("auth-section").classList.remove("hidden");
  document.getElementById("login-form").classList.remove("hidden");
  document.getElementById("logout-btn").classList.add("hidden");
  document.getElementById("status-banner").classList.add("hidden");
  if (msg) document.getElementById("login-msg").textContent = msg;
}

function showApp() {
  document.getElementById("auth-section").classList.add("hidden");
  document.getElementById("login-form").classList.add("hidden");
  document.getElementById("logout-btn").classList.remove("hidden");
  document.getElementById("app").classList.remove("hidden");
}

// --- fetch wrapper: handles auth + errors, never throws raw traces to UI ---
async function api(method, path, body) {
  const token = getToken();
  const headers = token ? { Authorization: "Bearer " + token } : {};
  const opts = { method: method, headers: headers };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401) {
    clearToken();
    showLogin("Session expired. Please log in again.");
    throw new Error("unauthorized");
  }
  if (!res.ok) {
    let msg = "Request failed (" + res.status + ")";
    if (res.status === 403) msg = "Not allowed (403).";
    else if (res.status === 404) msg = "Not found (404).";
    else if (res.status === 409) msg = "Conflict (409).";
    else if (res.status >= 500) msg = "Server error (" + res.status + ").";
    throw new Error(msg);
  }
  if (res.status === 204) return null;
  const ct = res.headers.get("content-type") || "";
  if (ct.indexOf("application/json") >= 0) return res.json();
  return null;
}

async function apiGet(path) { return api("GET", path); }

async function apiPost(path, body) { return api("POST", path, body); }

function kvGrid(container, obj) {
  container.textContent = "";
  for (const [k, v] of Object.entries(obj)) {
    const row = el("div", "kv");
    row.appendChild(el("span", "k", k));
    row.appendChild(el("span", "v", String(v)));
    container.appendChild(row);
  }
}

function renderOverview(data) {
  kvGrid(document.getElementById("overview-data"), {
    total_devices: data.total_devices,
    online_devices: data.online_devices,
    offline_devices: data.offline_devices,
    devices_below_20_battery: data.devices_below_20_battery,
    pending_commands: data.pending_commands,
    latest_telemetry_update: data.latest_telemetry_update || "never",
  });
}

function isOnline(lastSeen) {
  if (!lastSeen) return false;
  const t = Date.parse(lastSeen);
  if (Number.isNaN(t)) return false;
  return (Date.now() - t) < 3 * 60 * 1000;
}

function renderAudit(data) {
  const wrap = document.getElementById("audit-data");
  wrap.textContent = "";
  const items = (data && data.items) || [];
  if (items.length === 0) { wrap.appendChild(el("p", "", "No audit entries.")); return; }
  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const hr = document.createElement("tr");
  ["Time", "Action", "Device", "Actor"].forEach((t) => hr.appendChild(el("th", "", t)));
  thead.appendChild(hr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");
  for (const a of items) {
    const tr = document.createElement("tr");
    tr.appendChild(el("td", "", a.created_at || ""));
    tr.appendChild(el("td", "", a.action || ""));
    tr.appendChild(el("td", "", a.device_id || ""));
    tr.appendChild(el("td", "", a.actor || ""));
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
}

function renderHealth(data) {
  const telegram = (data && data.telegram) || {};
  kvGrid(document.getElementById("health-data"), {
    api: data.api,
    database: data.database,
    active_websocket_connections: data.active_websocket_connections,
    pending_command_queue: data.pending_command_queue,
    telegram_mode: data.telegram_mode,
    telegram_configured_mode: telegram.configured_mode,
    telegram_runtime_state: telegram.runtime_state,
    telegram_remote_webhook_status: telegram.remote_webhook_status,
    telegram_stuck_processing: telegram.stuck_processing_count ?? 0,
  });
}

// --- backups (Phase 4 PR B): list + create verified backup (no HTML sinks) ---
function renderBackups(data) {
  const wrap = document.getElementById("backups-data");
  wrap.textContent = "";
  const items = (data && data.backups) || [];
  if (items.length === 0) { wrap.appendChild(el("p", "", "No backups yet.")); return; }
  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const hr = document.createElement("tr");
  ["Created", "File", "Size", "Verified", "Status"].forEach((t) => hr.appendChild(el("th", "", t)));
  thead.appendChild(hr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");
  for (const b of items) {
    const tr = document.createElement("tr");
    tr.appendChild(el("td", "", b.created_at || ""));
    tr.appendChild(el("td", "", b.filename || ""));
    tr.appendChild(el("td", "", b.size_bytes !== undefined ? b.size_bytes : "-"));
    tr.appendChild(el("td", "", b.verified ? "yes" : "no"));
    tr.appendChild(el("td", "", b.status || ""));
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
}

let backupBusy = false;
async function createBackup() {
  if (backupBusy) return;
  backupBusy = true;
  const btn = document.getElementById("backup-create-btn");
  btn.disabled = true;
  const msg = document.getElementById("backup-msg");
  msg.textContent = "Creating backup...";
  try {
    await apiPost("/admin/backups");
    msg.textContent = "Backup created and verified.";
    await refreshViews();
  } catch (e) {
    msg.textContent = "Backup failed: " + e.message;
  } finally {
    backupBusy = false;
    btn.disabled = false;
  }
}

document.getElementById("backup-create-btn").addEventListener("click", createBackup);

// --- confirmation modal (DOM-built, no inline JS) ---
let modalAction = null;
let modalCancelRestore = null;
function openModal(title, bodyNode, onConfirm, confirmLabel, onCancel) {
  modalAction = onConfirm;
  modalCancelRestore = onCancel || null;
  document.getElementById("modal-title").textContent = title;
  const body = document.getElementById("modal-body");
  body.textContent = "";
  body.appendChild(bodyNode);
  const confirm = document.getElementById("modal-confirm");
  confirm.textContent = confirmLabel || "Confirm";
  document.getElementById("modal").classList.remove("hidden");
  confirm.focus();
}
function closeModal() {
  const restore = modalCancelRestore;
  modalAction = null;
  modalCancelRestore = null;
  document.getElementById("modal").classList.add("hidden");
  if (restore) restore();
}
document.getElementById("modal-cancel").addEventListener("click", closeModal);
document.getElementById("modal-confirm").addEventListener("click", async () => {
  const fn = modalAction;
  const restore = modalCancelRestore;
  modalAction = null;
  modalCancelRestore = null;
  document.getElementById("modal").classList.add("hidden");
  if (restore) restore();
  if (fn) { try { await fn(); } catch (e) { /* handled inside */ } }
});
document.getElementById("modal").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) closeModal();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !document.getElementById("modal").classList.contains("hidden")) closeModal();
});

function confirmNode(deviceName, deviceId, lines, warning) {
  const wrap = document.createElement("div");
  wrap.appendChild(el("p", "", "Device: " + deviceName + " (" + deviceId + ")"));
  lines.forEach((l) => wrap.appendChild(el("p", "", l)));
  if (warning) {
    const w = el("p", "warn", warning);
    wrap.appendChild(w);
  }
  return wrap;
}

// --- per-device actions ---
async function runCommand(deviceId, command, label, params) {
  showStatus(label + " sent to " + deviceId + "...", "ok");
  try {
    await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/commands", params ? { command, params } : { command });
    showStatus(label + " queued on " + deviceId + ".", "ok");
    await refreshViews();
  } catch (e) {
    showStatus(e.message, "err");
  }
}

// Live-location helpers.
async function fetchLiveLocation(deviceId) {
  try { return await apiGet("/admin/devices/" + encodeURIComponent(deviceId) + "/location"); }
  catch (e) { return null; }
}

function mapsLink(loc) {
  if (!loc || loc.lat === undefined || loc.lng === undefined) return null;
  return "https://maps.google.com/?q=" + loc.lat + "," + loc.lng;
}

async function revokeDevice(deviceName, deviceId) {
  showStatus("Revoking " + deviceId + "... ", "ok");
  try {
    await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/revoke");
    showStatus("Device " + deviceId + " revoked. Active connections closed and old tokens invalidated.", "ok");
    await refreshViews();
  } catch (e) {
    showStatus(e.message, "err");
  }
}

async function approveDevice(deviceId) {
  showStatus("Approving " + deviceId + "... ", "ok");
  try {
    await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/approve");
    showStatus("Device " + deviceId + " approved.", "ok");
    await refreshViews();
  } catch (e) {
    showStatus(e.message, "err");
  }
}

function attachControls(row, d) {
  const cell = el("td", "actions");
  const id = d.device_id;

  // Grouped action buttons: Row 1 = controls, Row 2 = live location + lifecycle.
  const grid = el("div", "actions-grid");
  const row1 = el("div", "actions-row");
  const row2 = el("div", "actions-row");

  const lock = el("button", "btn btn-warn", "Lock");
  const unlock = el("button", "btn btn-warn", "Unlock");
  const approve = el("button", "btn btn-primary", "Approve");
  const revoke = el("button", "btn btn-revoke", "Revoke");
  const locationBtn = el("button", "btn btn-info", "Location");
  const usageBtn = el("button", "btn btn-info", "Usage");
  const startLiveBtn = el("button", "btn btn-success", "Start Live");
  const stopLiveBtn = el("button", "btn btn-stop", "Stop Live");
  const intervalSel = el("select", "sel");
  ["5", "10", "20", "60"].forEach((v) => {
    const o = el("option", "", v + "s");
    o.value = v;
    if (v === "10") o.selected = true;
    intervalSel.appendChild(o);
  });

  row1.appendChild(lock);
  row1.appendChild(unlock);
  row1.appendChild(locationBtn);
  row1.appendChild(usageBtn);
  row2.appendChild(intervalSel);
  row2.appendChild(startLiveBtn);
  row2.appendChild(stopLiveBtn);
  row2.appendChild(revoke);
  grid.appendChild(row1);
  grid.appendChild(row2);
  cell.appendChild(grid);

  const isRevoked = d.status === "revoked";
  const isPending = d.status === "pending";
  approve.classList.toggle("hidden", !(isPending || isRevoked));
  revoke.classList.toggle("hidden", isRevoked);

  let busy = false;
  function setBusy(b) {
    busy = b;
    [lock, unlock, approve, revoke, locationBtn, usageBtn, startLiveBtn, stopLiveBtn]
      .forEach((btn) => { btn.disabled = b; });
  }

  // Open a confirmation modal; buttons stay disabled from click through the request.
  function ask(actionLabel, bodyNode, onConfirm, confirmLabel) {
    setBusy(true);
    openModal(
      actionLabel,
      bodyNode,
      async () => { try { await onConfirm(); } finally { setBusy(false); refreshViews(); } },
      confirmLabel,
      () => setBusy(false)
    );
  }

  lock.addEventListener("click", () => {
    if (busy) return;
    ask(
      "Confirm Lock",
      confirmNode(d.device_name, id, ["This will lock the device."], null),
      async () => { await runCommand(id, "LOCK", "Lock"); },
      "Lock device"
    );
  });

  unlock.addEventListener("click", () => {
    if (busy) return;
    ask(
      "Confirm Unlock",
      confirmNode(d.device_name, id, ["This will unlock the device."], null),
      async () => { await runCommand(id, "UNLOCK", "Unlock"); },
      "Unlock device"
    );
  });

  approve.addEventListener("click", () => {
    if (busy) return;
    ask(
      "Confirm Approve",
      confirmNode(d.device_name, id, ["This will approve/enable the device and issue a fresh token."], null),
      async () => { await approveDevice(id); },
      "Approve"
    );
  });

  locationBtn.addEventListener("click", () => {
    if (busy) return;
    ask("Confirm Location",
      confirmNode(d.device_name, id, ["This will collect and upload the device's current location."], null),
      async () => { await runCommand(id, "LOCATION", "Location"); },
      "Get location"
    );
  });

  usageBtn.addEventListener("click", () => {
    if (busy) return;
    ask("Confirm Usage",
      confirmNode(d.device_name, id, ["This will collect and upload the device's app usage report."], null),
      async () => { await runCommand(id, "REPORT_USAGE", "Usage"); },
      "Get usage"
    );
  });

  startLiveBtn.addEventListener("click", () => {
    if (busy) return;
    const iv = intervalSel.value;
    ask("Confirm Start Live Location",
      confirmNode(d.device_name, id,
        ["This will start live location streaming at " + iv + " interval."], null),
      async () => { await runCommand(id, "START_LIVE_LOCATION", "Start Live", { interval_sec: parseInt(iv, 10) }); },
      "Start live"
    );
  });

  stopLiveBtn.addEventListener("click", () => {
    if (busy) return;
    ask("Confirm Stop Live Location",
      confirmNode(d.device_name, id, ["This will stop live location streaming on the device."], null),
      async () => { await runCommand(id, "STOP_LIVE_LOCATION", "Stop Live"); },
      "Stop live"
    );
  });

  revoke.addEventListener("click", () => {
    if (busy) return;
    ask(
      "Confirm Revoke",
      confirmNode(
        d.device_name, id,
        ["This will revoke the device, close active connections, and invalidate its token."],
        "This is irreversible until re-approved and will invalidate the current token."
      ),
      async () => { await revokeDevice(d.device_name, id); },
      "Revoke device"
    );
  });

  return cell;
}

// --- render devices with action column ---
async function renderDevices(devices) {
  const wrap = document.getElementById("devices-data");
  wrap.textContent = "";
  if (!Array.isArray(devices) || devices.length === 0) {
    wrap.appendChild(el("p", "", "No devices."));
    return;
  }
  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const hr = document.createElement("tr");
  ["Device", "Model", "Status", "Online", "Battery", "Charging", "Network", "Last seen", "Live Location", "Actions"]
    .forEach((t) => hr.appendChild(el("th", "", t)));
  thead.appendChild(hr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");
  for (const d of devices) {
    let health = {};
    try { health = await apiGet("/admin/devices/" + encodeURIComponent(d.device_id) + "/health"); }
    catch (e) { health = {}; }
    const tr = document.createElement("tr");
    const cells = [
      d.device_name + " (" + d.device_id + ")",
      d.model || "-",
      d.status,
      isOnline(d.last_seen) ? "online" : "offline",
      health.battery_percent !== undefined ? health.battery_percent + "%" : "-",
      health.charging_state || "-",
      health.network_type || "-",
      d.last_seen || "-",
    ];
    cells.forEach((c) => tr.appendChild(el("td", "", c)));
    // Live Location column: readable LIVE/IDLE pill + bright map link + timestamp.
    const liveCell = el("td", "liveloc");
    const liveLoc = el("div", "live-loc");
    const badge = el("span", "badge " + (d.live_location_active ? "live" : "idle"),
      d.live_location_active ? "LIVE" : "IDLE");
    liveLoc.appendChild(badge);
    const loc = await fetchLiveLocation(d.device_id).catch(() => null);
    if (loc && mapsLink(loc)) {
      const a = el("a", "map-link", "Open Map ↗️");
      a.href = mapsLink(loc);
      a.target = "_blank";
      a.rel = "noopener";
      liveLoc.appendChild(a);
      const ts = el("span", "ts", (loc.updated_at || "").replace("T", " ").slice(0, 19));
      liveLoc.appendChild(ts);
    } else {
      liveLoc.appendChild(el("span", "ts", "no location yet"));
    }
    liveCell.appendChild(liveLoc);
    tr.appendChild(liveCell);
    tr.appendChild(attachControls(tr, d));
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
}

async function refreshViews() {
  try {
    const [overview, devices, audit, health, backups] = await Promise.all([
      apiGet("/admin/overview"),
      apiGet("/admin/devices"),
      apiGet("/admin/audit?limit=50&offset=0"),
      apiGet("/admin/system-health"),
      apiGet("/admin/backups?limit=20"),
    ]);
    renderOverview(overview);
    await renderDevices(devices);
    renderAudit(audit);
    renderHealth(health);
    renderBackups(backups);
  } catch (e) {
    if (e && e.message === "unauthorized") return;
    showStatus("Refresh failed: " + e.message, "err");
  }
}

async function loadAll() { await refreshViews(); showApp(); }

// --- login/logout ---
document.getElementById("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const password = document.getElementById("password").value;
  const msg = document.getElementById("login-msg");
  msg.textContent = "";
  try {
    const res = await fetch("/auth/admin", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password }),
    });
    if (res.status === 401) { msg.textContent = "Invalid password."; return; }
    if (res.status === 429) { msg.textContent = "Too many attempts. Try again later."; return; }
    if (res.status === 503) { msg.textContent = "Login is not configured."; return; }
    if (!res.ok) { msg.textContent = "Login failed (" + res.status + ")."; return; }
    const data = await res.json();
    if (data.token) {
      setToken(data.token);
      document.getElementById("password").value = "";
      await loadAll();
    }
  } catch (e) {
    msg.textContent = "Network error.";
  }
});

document.getElementById("logout-btn").addEventListener("click", () => {
  clearToken();
  showLogin("Logged out.");
});

window.addEventListener("DOMContentLoaded", () => {
  if (getToken()) {
    loadAll().catch(() => {});
  } else {
    showLogin("");
  }
});