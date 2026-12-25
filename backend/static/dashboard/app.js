// MDM Parent Dashboard - vanilla JS, read-only (PR A).
// Security rules enforced:
//   - All rendering uses textContent/createElement only (no HTML-injection sinks).
//   - Token stored in sessionStorage only; never in URL.
//   - Clears token on explicit logout or any 401.
"use strict";

const TOKEN_KEY = "mdm_admin_token";
const API = "/admin";

function getToken() {
  return sessionStorage.getItem(TOKEN_KEY);
}
function setToken(t) {
  sessionStorage.setItem(TOKEN_KEY, t);
}
function clearToken() {
  sessionStorage.removeItem(TOKEN_KEY);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text; // never HTML
  return node;
}

async function apiGet(path) {
  const token = getToken();
  const headers = token ? { Authorization: "Bearer " + token } : {};
  const res = await fetch(path, { headers });
  if (res.status === 401) {
    clearToken();
    showLogin("Session expired. Please log in again.");
    throw new Error("unauthorized");
  }
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res.json();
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
  return (Date.now() - t) < 3 * 60 * 1000; // 3 min window (matches backend ONLINE_WINDOW_SEC)
}

function renderAudit(data) {
  const wrap = document.getElementById("audit-data");
  wrap.textContent = "";
  const items = (data && data.items) || [];
  if (items.length === 0) {
    wrap.appendChild(el("p", "", "No audit entries."));
    return;
  }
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
    telegram_stuck_processing: telegram.stuck_processing,
  });
}

async function loadAll() {
  try {
    const [overview, devices, audit, health] = await Promise.all([
      apiGet("/admin/overview"),
      apiGet("/admin/devices"),
      apiGet("/admin/audit?limit=50&offset=0"),
      apiGet("/admin/system-health"),
    ]);
    renderOverview(overview);
    // Render device rows (fetch health per device sequentially to keep it simple).
    const wrap = document.getElementById("devices-data");
    wrap.textContent = "";
    const table = document.createElement("table");
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    ["Device", "Model", "Status", "Online", "Battery", "Charging", "Network", "Last seen"]
      .forEach((t) => hr.appendChild(el("th", "", t)));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = document.createElement("tbody");
    for (const d of devices) {
      let health = {};
      try {
        health = await apiGet("/admin/devices/" + encodeURIComponent(d.device_id) + "/health");
      } catch (e) {
        health = {};
      }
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
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    wrap.appendChild(table);

    renderAudit(audit);
    renderHealth(health);
    showApp();
  } catch (e) {
    if (e && e.message === "unauthorized") return;
    showLogin("Failed to load data: " + (e && e.message ? e.message : "error"));
  }
}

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

// Auto-login if a token already exists in sessionStorage.
window.addEventListener("DOMContentLoaded", () => {
  if (getToken()) {
    loadAll().catch(() => {});
  } else {
    showLogin("");
  }
});