// MDM Parent Dashboard — Apple Clean Bento modular dashboard.
// Security rules enforced:
//   - All rendering uses createElement/textContent only (no HTML-injection sinks
//     and no inline event-handler attributes).
//   - Token stored in sessionStorage only; never in the URL.
//   - Clears token on 401 or explicit logout; shows non-sensitive inline errors.
"use strict";

const TOKEN_KEY = "mdm_admin_token";
const state = {
  devices: [],
  filter: "all",
  query: "",
  selectedId: null,
  liveTimer: null,
};

function getToken() { return sessionStorage.getItem(TOKEN_KEY); }
function setToken(t) { sessionStorage.setItem(TOKEN_KEY, t); }
function clearToken() { sessionStorage.removeItem(TOKEN_KEY); }

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text; // never HTML
  return node;
}

// --- status banner (non-sensitive) ---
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
  if (msg) document.getElementById("login-msg").textContent = msg;
}

function showApp() {
  document.getElementById("auth-section").classList.add("hidden");
  document.getElementById("login-form").classList.add("hidden");
  document.getElementById("logout-btn").classList.remove("hidden");
  document.getElementById("app").classList.remove("hidden");
}

// --- fetch wrapper: handles auth + non-sensitive errors ---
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

function isOnline(lastSeen) {
  if (!lastSeen) return false;
  const t = Date.parse(lastSeen);
  if (Number.isNaN(t)) return false;
  return (Date.now() - t) < 3 * 60 * 1000;
}

// Fallback map link if a location row lacks maps_url (Google Maps).
function mapsLink(lat, lng) {
  if (lat === undefined || lng === undefined) return null;
  return "https://maps.google.com/?q=" + lat + "," + lng;
}
// Format a location timestamp (ms epoch number or ISO string) as local
// Asia/Kolkata "YYYY-MM-DD HH:mm:ss". Handles numeric ms and ISO strings.
function fmtTs(ts) {
  if (ts === undefined || ts === null || ts === "") return "\u2014";
  let d;
  if (typeof ts === "number" || /^\d+$/.test(String(ts))) {
    const n = Number(ts);
    if (n <= 0) return "\u2014";
    // magnitude: >1e11 ms; 1e11..1e12 ambiguous -> treat >1e12 as ms, else seconds
    const ms = n > 1e12 ? n : n * 1000;
    d = new Date(ms);
  } else {
    d = new Date(String(ts).replace(" ", "T"));
  }
  if (isNaN(d.getTime())) return "\u2014";
  // guard against bogus/future: before 2020 or beyond ~now+1yr -> placeholder
  const MIN = new Date("2020-01-01T00:00:00Z").getTime();
  const MAX = Date.now() + 365 * 86400000;
  if (d.getTime() < MIN || d.getTime() > MAX) return "\u2014";
  try {
    return d.toLocaleString("en-IN", {
      timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
    }).replace(/\u200e/g, "").replace(/\u200f/g, "").replace(/\s+/g, " ");
  } catch (e) {
    return d.toISOString().replace("T", " ").slice(0, 19) + " UTC";
  }
}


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
  if (fn) { try { await fn(); } catch (e) { showStatus(e.message, "err"); } }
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
  if (warning) wrap.appendChild(el("p", "warn", warning));
  return wrap;
}

async function runCommand(deviceId, command, label) {
  showStatus(label + " queued on " + deviceId + "...");
  try {
    await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/commands", { command });
    showStatus(label + " sent to " + deviceId + ".");
    await refreshAll();
  } catch (e) { showStatus(e.message, "err"); }
}

// --- Fleet KPIs ---
function renderKpis(overview, devices) {
  const online = devices.filter((d) => isOnline(d.last_seen)).length;
  const live = devices.filter((d) => d.live_location_active).length;
  const kpis = [
    { label: "Total Devices", value: devices.length },
    { label: "Online", value: online },
    { label: "Offline", value: devices.length - online },
    { label: "Live Tracking", value: live },
    { label: "Low Battery", value: (overview && overview.devices_below_20_battery != null) ? overview.devices_below_20_battery : "—" },
  ];
  const wrap = document.getElementById("fleet-kpis");
  wrap.textContent = "";
  for (const k of kpis) {
    const card = el("div", "kpi");
    card.appendChild(el("div", "kpi-label", k.label));
    card.appendChild(el("div", "kpi-value", String(k.value)));
    wrap.appendChild(card);
  }
}

// --- Device Bento card (click opens its dedicated dashboard) ---
function deviceCard(d) {
  const card = el("div", "device-card");
  const head = el("div", "dc-head");
  const nameWrap = el("div");
  nameWrap.appendChild(el("div", "dc-name", d.device_name || d.device_id));
  nameWrap.appendChild(el("div", "dc-model", (d.model || "Unknown") + (d.android_version ? " · " + d.android_version : "")));
  head.appendChild(nameWrap);
  const online = isOnline(d.last_seen);
  head.appendChild(el("span", "badge " + (online ? "online" : "offline"), online ? "Online" : "Offline"));
  card.appendChild(head);

  const meta = el("div", "dc-meta");
  meta.appendChild(el("span", "k", "Battery"));
  meta.appendChild(el("span", "v", "—"));
  meta.appendChild(el("span", "k", "Network"));
  meta.appendChild(el("span", "v", "—"));
  meta.appendChild(el("span", "k", "Live Location"));
  meta.appendChild(el("span", "v", d.live_location_active ? "● LIVE" : "Idle"));
  meta.appendChild(el("span", "k", "Last seen"));
  meta.appendChild(el("span", "v", d.last_seen || "—"));
  card.appendChild(meta);

  const foot = el("div", "dc-foot");
  foot.appendChild(el("span", "badge " + (d.live_location_active ? "live" : "idle"), d.live_location_active ? "● LIVE" : "IDLE"));
  card.appendChild(foot);

  card.addEventListener("click", () => openDevice(d.device_id));
  return card;
}

function renderDevices(devices) {
  state.devices = devices || [];
  const grid = document.getElementById("device-grid");
  grid.textContent = "";
  const q = state.query.trim().toLowerCase();
  const items = state.devices.filter((d) => {
    if (state.filter === "online" && !isOnline(d.last_seen)) return false;
    if (state.filter === "offline" && isOnline(d.last_seen)) return false;
    if (state.filter === "live" && !d.live_location_active) return false;
    if (q) {
      const hay = (d.device_name + " " + (d.model || "") + " " + d.device_id).toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  if (items.length === 0) {
    grid.appendChild(el("p", "hint", "No devices match the current filter."));
    return;
  }
  for (const d of items) grid.appendChild(deviceCard(d));
}

// --- System health / backups ---
function renderHealth(data) {
  const tg = data.telegram || {};
  kvGrid(document.getElementById("health-data"), {
    api: data.api,
    database: data.database,
    active_websocket_connections: data.active_websocket_connections,
    pending_command_queue: data.pending_command_queue,
    telegram_configured_mode: tg.configured_mode || "-",
    telegram_runtime_state: tg.runtime_state || "-",
    telegram_remote_webhook_status: tg.remote_webhook_status || "-",
    telegram_stuck_processing: tg.stuck_processing_count ?? 0,
  });
}

function renderBackups(data) {
  const wrap = document.getElementById("backups-data");
  wrap.textContent = "";
  const items = (data && data.backups) || [];
  if (items.length === 0) { wrap.appendChild(el("p", "hint", "No backups yet.")); return; }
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

// --- Per-device view ---
async function openDevice(deviceId) {
  state.selectedId = deviceId;
  location.hash = "#dev/" + encodeURIComponent(deviceId);
  document.getElementById("view-fleet").classList.add("hidden");
  document.getElementById("view-device").classList.remove("hidden");
  await loadDevice(deviceId);
}

function closeDevice() {
  state.selectedId = null;
  if (state.liveTimer) { clearInterval(state.liveTimer); state.liveTimer = null; }
  document.getElementById("view-device").classList.add("hidden");
  document.getElementById("view-fleet").classList.remove("hidden");
  if (location.hash && location.hash.startsWith("#dev/")) history.replaceState(null, "", "#");
}

async function loadDevice(deviceId) {
  try {
    const list = await apiGet("/admin/devices");
    const dev = list.find((d) => d.device_id === deviceId) || { device_id: deviceId };
    const [health, locs, usage] = await Promise.all([
      apiGet("/admin/devices/" + encodeURIComponent(deviceId) + "/health"),
      apiGet("/admin/devices/" + encodeURIComponent(deviceId) + "/locations?limit=50"),
      apiGet("/admin/devices/" + encodeURIComponent(deviceId) + "/usage"),
    ]);
    renderDeviceHeader(dev, health);
    renderLiveTab(locs);
    renderUsageTab(usage);
    renderDeviceAudit(deviceId);
  } catch (e) {
    if (e && e.message === "unauthorized") return;
    showStatus("Failed to load device: " + e.message, "err");
  }
}

function renderDeviceHeader(dev, health) {
  const wrap = document.getElementById("device-header");
  wrap.textContent = "";
  const card = el("div", "card device-header");
  const online = isOnline(dev.last_seen);
  const top = el("div", "dh-top");
  const left = el("div");
  left.appendChild(el("div", "dh-name", dev.device_name || dev.device_id));
  left.appendChild(el("div", "dh-sub", dev.device_id || ""));
  top.appendChild(left);
  const badges = el("div");
  badges.appendChild(el("span", "badge " + (online ? "online" : "offline"), online ? "Online" : "Offline"));
  if (dev.live_location_active) badges.appendChild(el("span", "badge live", "● Live Location"));
  card.appendChild(top);

  const bat = health && health.battery_percent !== undefined ? health.battery_percent + "%" : "—";
  const net = (health && health.network_type) || "—";
  const meta = el("div", "dh-meta");
  const kv1 = el("div", "kv"); kv1.appendChild(el("span", "k", "Model")); kv1.appendChild(el("span", "v", dev.model || "—")); meta.appendChild(kv1);
  const kv2 = el("div", "kv"); kv2.appendChild(el("span", "k", "Battery")); kv2.appendChild(el("span", "v", bat)); meta.appendChild(kv2);
  const kv3 = el("div", "kv"); kv3.appendChild(el("span", "k", "Network")); kv3.appendChild(el("span", "v", net)); meta.appendChild(kv3);
  const kv4 = el("div", "kv"); kv4.appendChild(el("span", "k", "Last Seen")); kv4.appendChild(el("span", "v", dev.last_seen || "—")); meta.appendChild(kv4);
  card.appendChild(meta);

  const actions = el("div", "quick-actions");
  const lock = el("button", "pill warn", "Lock");
  const unlock = el("button", "pill warn", "Unlock");
  const revoke = el("button", "pill danger", "Revoke");
  lock.addEventListener("click", () => confirmAction("Lock device", dev.device_id, "LOCK", "Lock"));
  unlock.addEventListener("click", () => confirmAction("Unlock device", dev.device_id, "UNLOCK", "Unlock"));
  revoke.addEventListener("click", () => confirmAction("Revoke device (irreversible)", dev.device_id, "REVOKE", "Revoke"));
  actions.appendChild(lock); actions.appendChild(unlock); actions.appendChild(revoke);
  card.appendChild(actions);
  wrap.appendChild(card);
}

function confirmAction(title, deviceId, action, confirmLabel) {
  const body = el("p", "", "This will send " + action + " to device " + deviceId + ".");
  openModal(title, body,
    async () => {
      if (action === "REVOKE") {
        await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/revoke", {});
      } else {
        await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/commands", { command: action });
      }
      await refreshAll();
    },
    confirmLabel);
}

// --- Live Location tab ---
function updateLiveBadgeFrom(active) {
  const b = document.getElementById("live-badge");
  b.className = "badge " + (active ? "live" : "idle");
  b.textContent = active ? "● LIVE" : "IDLE";
}

async function renderLiveTab(locs) {
  updateLiveBadgeFrom(!!locs.live_location_active);
  const pings = document.getElementById("pings-counter");
  pings.textContent = "Pings (Last 1 Hr): " + (locs.pings_last_hour !== undefined ? locs.pings_last_hour : "—");

  const track = document.getElementById("live-track");
  track.textContent = "";
  const rows = locs.locations || [];
  if (rows.length === 0) { track.appendChild(el("p", "hint", "No location records yet. Start Live Location or fetch once.")); return; }
  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const hr = document.createElement("tr");
  ["Time", "Coordinates", "Accuracy", "Map"].forEach((t) => hr.appendChild(el("th", "", t)));
  thead.appendChild(hr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");
  for (const r of rows) {
    const tr = document.createElement("tr");
    tr.appendChild(el("td", "", fmtTs(r.timestamp)));
    tr.appendChild(el("td", "", r.latitude + ", " + r.longitude));
    tr.appendChild(el("td", "", (r.accuracy !== undefined && r.accuracy !== null) ? r.accuracy + " m" : "-"));
    const td = el("td", "");
    const href = r.maps_url || mapsLink(r.latitude, r.longitude);
    if (href) {
      const a = el("a", "map-link", "Open Map ↗️");
      a.href = href;
      a.target = "_blank";
      a.rel = "noopener";
      td.appendChild(a);
    }
    tr.appendChild(td);
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  track.appendChild(table);
}

async function refreshLive(deviceId) {
  if (!deviceId) return;
  try {
    const locs = await apiGet("/admin/devices/" + encodeURIComponent(deviceId) + "/locations?limit=50");
    renderLiveTab(locs);
  } catch (e) { /* non-fatal auto-refresh */ }
}

const LIVE_INTERVAL_FIELD = "interval_sec";

async function startLive(deviceId) {
  const iv = parseInt(document.getElementById("interval-sel").value, 10);
  try {
    const payload = {};
    payload[LIVE_INTERVAL_FIELD] = iv;
    await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/start-live-location", payload);
    showStatus("Live location started at " + iv + "s.");
    await refreshAll();
  } catch (e) { showStatus(e.message, "err"); }
}
async function stopLive(deviceId) {
  try {
    await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/stop-live-location", {});
    showStatus("Live location stopped.");
    await refreshAll();
  } catch (e) { showStatus(e.message, "err"); }
}
async function fetchOnce(deviceId) {
  try {
    await apiPost("/admin/devices/" + encodeURIComponent(deviceId) + "/commands", { command: "LOCATION" });
    showStatus("Location fetch queued.");
    await refreshAll();
    setTimeout(() => refreshLive(deviceId), 4000);
  } catch (e) { showStatus(e.message, "err"); }
}

// --- App Usage tab ---
function renderUsageTab(usage) {
  const wrap = document.getElementById("usage-data");
  wrap.textContent = "";
  const apps = (usage && usage.apps) || [];
  if (apps.length === 0) { wrap.appendChild(el("p", "hint", "No usage reported yet.")); return; }
  const vals = apps.map((a) => a.seconds || a.duration || a.time || 0);
  const max = Math.max.apply(null, vals.concat([1]));
  for (const a of apps.slice(0, 15)) {
    const name = a.app || a.package || a.name || "—";
    const secs = a.seconds || a.duration || a.time || 0;
    const row = el("div", "usage-row");
    row.appendChild(el("span", "usage-name", name));
    const bar = el("div", "usage-bar");
    const fill = el("span");
    fill.style.width = Math.min(100, (secs / max) * 100) + "%";
    bar.appendChild(fill);
    row.appendChild(bar);
    row.appendChild(el("span", "usage-val", secs + "s"));
    wrap.appendChild(row);
  }
}

// --- Per-device audit (filtered by device_id) ---
async function renderDeviceAudit(deviceId) {
  const wrap = document.getElementById("audit-data");
  wrap.textContent = "";
  try {
    const data = await apiGet("/admin/audit?device_id=" + encodeURIComponent(deviceId) + "&limit=50&offset=0");
    const items = (data && data.items) || [];
    if (items.length === 0) { wrap.appendChild(el("p", "hint", "No audit entries for this device.")); return; }
    const table = document.createElement("table");
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    ["Time", "Action", "Command", "Actor"].forEach((t) => hr.appendChild(el("th", "", t)));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = document.createElement("tbody");
    for (const a of items) {
      const tr = document.createElement("tr");
      tr.appendChild(el("td", "", a.created_at || ""));
      tr.appendChild(el("td", "", a.action || ""));
      tr.appendChild(el("td", "", a.command_id || "-"));
      tr.appendChild(el("td", "", a.actor || ""));
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    wrap.appendChild(table);
  } catch (e) {
    wrap.appendChild(el("p", "hint", "Failed to load audit: " + e.message));
  }
}

// --- tab switching (active modules + module slots) ---
function activateTab(name) {
  document.querySelectorAll("#tab-bar .tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
  if (name === "live") {
    document.getElementById("tab-live").classList.remove("hidden");
    if (state.selectedId) {
      refreshLive(state.selectedId);
      if (state.liveTimer) clearInterval(state.liveTimer);
      state.liveTimer = setInterval(() => refreshLive(state.selectedId), 5000);
    }
  } else if (name === "usage") {
    document.getElementById("tab-usage").classList.remove("hidden");
  } else if (name === "audit") {
    document.getElementById("tab-audit").classList.remove("hidden");
  } else {
    const meta = {
      camera: ["📷 Camera", "Camera module", "Captures still/video on the device. Not yet implemented — a clean placeholder that plugs in when the feature lands."],
      audio: ["🎙 Audio", "Audio module", "Audio capture/streaming. Not yet implemented — a clean placeholder that plugs in when the feature lands."],
      video: ["🎥 Video", "Video module", "Live video streaming. Not yet implemented — a clean placeholder that plugs in when the feature lands."],
      calls: ["📞 Calls", "Calls module", "Call recording/insight. Not yet implemented — a clean placeholder that plugs in when the feature lands."],
    }[name] || ["Module", "Coming soon"];
    document.getElementById("tab-module").classList.remove("hidden");
    document.getElementById("module-icon").textContent = meta[0];
    document.getElementById("module-title").textContent = meta[1];
    document.getElementById("module-desc").textContent = meta[2];
  }
  if (state.liveTimer) { clearInterval(state.liveTimer); state.liveTimer = null; }
}

// --- refresh whole fleet / current view ---
async function refreshAll() {
  const onDevice = !document.getElementById("view-device").classList.contains("hidden");
  if (onDevice) { await loadDevice(state.selectedId); return; }
  try {
    const [overview, devices, health, backups] = await Promise.all([
      apiGet("/admin/overview"),
      apiGet("/admin/devices"),
      apiGet("/admin/system-health"),
      apiGet("/admin/backups?limit=20"),
    ]);
    renderKpis(overview, devices);
    renderDevices(devices);
    renderHealth(health);
    renderBackups(backups);
  } catch (e) {
    if (e && e.message === "unauthorized") return;
    showStatus("Refresh failed: " + e.message, "err");
  }
}

// --- wiring ---
document.getElementById("backup-create-btn").addEventListener("click", async () => {
  try {
    await apiPost("/admin/backups", {});
    showStatus("Verified backup created.");
    await refreshAll();
  } catch (e) { showStatus(e.message, "err"); }
});
document.getElementById("back-btn").addEventListener("click", () => { closeDevice(); });
document.getElementById("start-live").addEventListener("click", () => { if (state.selectedId) startLive(state.selectedId); });
document.getElementById("stop-live").addEventListener("click", () => { if (state.selectedId) stopLive(state.selectedId); });
document.getElementById("fetch-once").addEventListener("click", () => { if (state.selectedId) fetchOnce(state.selectedId); });
document.getElementById("usage-refresh").addEventListener("click", async () => {
  if (!state.selectedId) return;
  try {
    const usage = await apiGet("/admin/devices/" + encodeURIComponent(state.selectedId) + "/usage");
    renderUsageTab(usage);
    showStatus("Usage refreshed.");
  } catch (e) { showStatus(e.message, "err"); }
});

document.querySelectorAll("#filter-pills .filter").forEach((b) => {
  b.addEventListener("click", () => {
    document.querySelectorAll("#filter-pills .filter").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    state.filter = b.dataset.filter;
    renderDevices(state.devices);
  });
});
document.getElementById("device-search").addEventListener("input", (e) => {
  state.query = e.target.value;
  renderDevices(state.devices);
});

document.querySelectorAll("#tab-bar .tab").forEach((t) => {
  t.addEventListener("click", () => activateTab(t.dataset.tab));
});

window.addEventListener("hashchange", () => {
  const m = location.hash.match(/^#dev\/(.+)$/);
  if (m) { if (state.selectedId !== decodeURIComponent(m[1])) openDevice(decodeURIComponent(m[1])); }
  else if (state.selectedId) closeDevice();
});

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
      await refreshAll();
      showApp();
    }
  } catch (e) {
    msg.textContent = "Network error.";
  }
});

document.getElementById("logout-btn").addEventListener("click", () => {
  clearToken();
  if (state.liveTimer) { clearInterval(state.liveTimer); state.liveTimer = null; }
  showLogin("Logged out.");
});

window.addEventListener("DOMContentLoaded", () => {
  if (getToken()) {
    refreshAll().then(() => showApp()).catch(() => showLogin(""));
  } else {
    showLogin("");
  }
});
