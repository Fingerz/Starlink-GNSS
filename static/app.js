const initialSnapshotEl = document.getElementById("initialSnapshot");
const csrfToken = window.starlinkConsole?.csrfToken;
let currentState = initialSnapshotEl ? JSON.parse(initialSnapshotEl.textContent) : null;

const fmt = {
  coord(value, digits = 6) {
    return value == null ? "—" : Number(value).toFixed(digits);
  },
  distance(value) {
    return value == null ? "—" : `${Number(value).toFixed(1)} m`;
  },
  altitude(value) {
    return value == null ? "—" : `${Number(value).toFixed(1)} m`;
  },
  speed(value) {
    return value == null ? "—" : `${Number(value).toFixed(1)} kt`;
  },
  angle(value) {
    return value == null ? "—" : `${Number(value).toFixed(0)}°`;
  },
  timestamp(value) {
    if (!value) return "—";
    return new Date(value).toLocaleString();
  },
};

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("starlink-theme", theme);
}

function initTheme() {
  const saved = localStorage.getItem("starlink-theme");
  if (saved) {
    setTheme(saved);
    return;
  }
  const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  setTheme(prefersDark ? "dark" : "light");
}

function renderSource(prefix, fix) {
  const set = (id, value) => {
    const el = document.getElementById(`${prefix}${id}`);
    if (el) el.textContent = value;
  };
  if (!fix) {
    ["Position", "Uncertainty", "Reference"].forEach((key) => set(key, "Unavailable"));
    return;
  }
  set("Position", `${fmt.coord(fix.lat)}, ${fmt.coord(fix.lon)}`);
  set("Uncertainty", fmt.distance(fix.uncertainty_m));
  set("Reference", fmt.distance(fix.reference_offset_m));
}

function renderNetwork(network) {
  const container = document.getElementById("networkList");
  if (!container) return;
  container.innerHTML = "";
  network.forEach((iface) => {
    const roles = [];
    if (iface.roles?.starlink) roles.push("Starlink");
    if (iface.roles?.web) roles.push("Web");
    if (iface.roles?.nmea) roles.push("NMEA");
    const item = document.createElement("article");
    item.className = "list-item";
    item.innerHTML = `
      <div>
        <strong>${iface.name}${iface.default_route ? " · default route" : ""}${iface.is_wireless ? " · wireless" : ""}</strong>
        <p>${iface.ipv4 || "no IPv4"} · ${iface.up ? "up" : "down"} · ${iface.speed_mbps || "?"} Mbps · RX ${iface.rx_mb} MB / TX ${iface.tx_mb} MB${roles.length ? ` · roles: ${roles.join(", ")}` : ""}</p>
      </div>
      <span class="status-chip ${iface.up ? "status-chip-ok" : ""}">${iface.up ? "online" : "offline"}</span>
    `;
    container.appendChild(item);
  });
}

function renderWifi(wifi) {
  const set = (id, value) => {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
  };
  set("wifiInterface", wifi?.interface || "wlan0");
  set("wifiState", wifi?.device_state || (wifi?.available === false ? "helper unavailable" : "unknown"));
  set("wifiRadio", wifi ? `${wifi.wifi_radio ? "on" : "off"} / hw ${wifi.hardware_radio ? "ready" : "blocked"}` : "—");
  set("wifiSsid", wifi?.active_profile?.name || wifi?.active_connection || "—");
  set("wifiLastScan", wifi?.last_scan_at ? `Last scan: ${fmt.timestamp(wifi.last_scan_at)}` : (wifi?.error || "No scan run yet."));

  const scanList = document.getElementById("wifiScanList");
  if (scanList) {
    scanList.innerHTML = "";
    const networks = wifi?.scan_results || [];
    if (!networks.length) {
      const empty = document.createElement("article");
      empty.className = "list-item";
      empty.innerHTML = `<div><strong>No scan results</strong><p>Use Scan to populate nearby access points.</p></div>`;
      scanList.appendChild(empty);
    }
    networks.forEach((network) => {
      const item = document.createElement("article");
      item.className = "list-item";
      item.innerHTML = `
        <div>
          <strong>${network.ssid || "(hidden SSID)"} ${network.in_use ? "· current" : ""}</strong>
          <p>Signal ${network.signal ?? "?"}% · ${network.security || "open"} · channel ${network.channel || "?"}</p>
        </div>
        <div class="list-item-actions">
          <button class="button button-ghost button-small" data-wifi-fill="${encodeURIComponent(network.ssid || "")}">Use</button>
        </div>
      `;
      scanList.appendChild(item);
    });
  }

  const savedList = document.getElementById("wifiSavedList");
  if (savedList) {
    savedList.innerHTML = "";
    const profiles = wifi?.saved_connections || [];
    if (!profiles.length) {
      const empty = document.createElement("article");
      empty.className = "list-item";
      empty.innerHTML = `<div><strong>No saved profiles</strong><p>Connected networks will appear here once stored.</p></div>`;
      savedList.appendChild(empty);
    }
    profiles.forEach((profile) => {
      const item = document.createElement("article");
      item.className = "list-item";
      item.innerHTML = `
        <div>
          <strong>${profile.name}</strong>
          <p>${profile.autoconnect ? "autoconnect on" : "manual only"} · ${profile.uuid}</p>
        </div>
        <div class="list-item-actions">
          <button class="button button-danger button-small" data-wifi-forget="${profile.uuid}">Forget</button>
        </div>
      `;
      savedList.appendChild(item);
    });
  }
}

function drawScatter(samples, reference) {
  const canvas = document.getElementById("scatterCanvas");
  if (!canvas || !samples?.length || !reference) return;
  const ctx = canvas.getContext("2d");
  const width = canvas.width;
  const height = canvas.height;
  ctx.clearRect(0, 0, width, height);

  const points = samples.slice(-120).map((sample) => {
    const latScale = 111_320;
    const lonScale = Math.cos(reference.latitude * Math.PI / 180) * 111_320;
    return {
      x: (sample.lon - reference.longitude) * lonScale,
      y: (sample.lat - reference.latitude) * latScale,
    };
  });
  const maxAbs = Math.max(20, ...points.flatMap((p) => [Math.abs(p.x), Math.abs(p.y)]));
  const radius = Math.max(maxAbs, 25);
  const pad = 48;
  const plot = { x: pad, y: pad, w: width - pad * 2, h: height - pad * 2 };
  const toCanvas = (x, y) => ({
    x: plot.x + ((x + radius) / (radius * 2)) * plot.w,
    y: plot.y + plot.h - ((y + radius) / (radius * 2)) * plot.h,
  });

  ctx.strokeStyle = getComputedStyle(document.documentElement).getPropertyValue("--border");
  ctx.lineWidth = 1;
  [0.25, 0.5, 1].forEach((factor) => {
    const r = (plot.w / 2) * factor;
    ctx.beginPath();
    ctx.arc(width / 2, height / 2, r, 0, Math.PI * 2);
    ctx.stroke();
  });

  ctx.strokeStyle = "rgba(128,128,128,0.35)";
  ctx.beginPath();
  ctx.moveTo(width / 2, plot.y);
  ctx.lineTo(width / 2, plot.y + plot.h);
  ctx.moveTo(plot.x, height / 2);
  ctx.lineTo(plot.x + plot.w, height / 2);
  ctx.stroke();

  ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--accent");
  points.forEach((point, index) => {
    const p = toCanvas(point.x, point.y);
    const alpha = 0.18 + (index / points.length) * 0.7;
    ctx.globalAlpha = alpha;
    ctx.beginPath();
    ctx.arc(p.x, p.y, 4, 0, Math.PI * 2);
    ctx.fill();
  });
  ctx.globalAlpha = 1;

  ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--text");
  ctx.font = "12px IBM Plex Sans, sans-serif";
  ctx.fillText(`±${radius.toFixed(0)} m`, plot.x, plot.y - 12);
}

function drawTrend(samples) {
  const canvas = document.getElementById("trendCanvas");
  if (!canvas || !samples?.length) return;
  const ctx = canvas.getContext("2d");
  const width = canvas.width;
  const height = canvas.height;
  ctx.clearRect(0, 0, width, height);
  const pad = 42;
  const plot = { x: pad, y: pad, w: width - pad * 2, h: height - pad * 2 };
  const recent = samples.slice(-120);
  const uncertainty = recent.map((sample) => sample.uncertainty_m || 0);
  const offset = recent.map((sample) => sample.reference_offset_m || 0);
  const maxY = Math.max(10, ...uncertainty, ...offset);
  const xFor = (index) => plot.x + (index / Math.max(1, recent.length - 1)) * plot.w;
  const yFor = (value) => plot.y + plot.h - (value / maxY) * plot.h;

  ctx.strokeStyle = getComputedStyle(document.documentElement).getPropertyValue("--border");
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i += 1) {
    const y = plot.y + (plot.h / 4) * i;
    ctx.beginPath();
    ctx.moveTo(plot.x, y);
    ctx.lineTo(plot.x + plot.w, y);
    ctx.stroke();
  }

  const drawLine = (values, color) => {
    ctx.strokeStyle = color;
    ctx.lineWidth = 3;
    ctx.beginPath();
    values.forEach((value, index) => {
      const x = xFor(index);
      const y = yFor(value);
      if (index === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
  };

  drawLine(uncertainty, getComputedStyle(document.documentElement).getPropertyValue("--warning"));
  drawLine(offset, getComputedStyle(document.documentElement).getPropertyValue("--accent"));

  ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--text");
  ctx.font = "12px IBM Plex Sans, sans-serif";
  ctx.fillText(`0 m`, plot.x, plot.y + plot.h + 16);
  ctx.fillText(`${maxY.toFixed(0)} m`, plot.x, plot.y - 12);
  ctx.fillText("Offset", plot.x + 80, plot.y - 12);
  ctx.fillText("Uncertainty", plot.x + 150, plot.y - 12);
}

function renderState(state) {
  currentState = state;
  const selected = state.sources.selected;
  document.getElementById("healthTitle").textContent = state.health.title;
  document.getElementById("healthSummary").textContent = state.health.summary;
  document.getElementById("healthLevel").textContent = state.health.level;
  document.getElementById("healthLevel").className = `health-pill health-${state.health.level}`;
  document.getElementById("lastUpdated").textContent = fmt.timestamp(state.timestamp);
  document.getElementById("selectedSourceLabel").textContent = selected?.source || "none";
  document.getElementById("selectedLat").textContent = fmt.coord(selected?.lat);
  document.getElementById("selectedLon").textContent = fmt.coord(selected?.lon);
  document.getElementById("selectedAlt").textContent = fmt.altitude(selected?.alt_m);
  document.getElementById("selectedUnc").textContent = fmt.distance(selected?.uncertainty_m);
  document.getElementById("selectedSog").textContent = fmt.speed(selected?.sog_kt);
  document.getElementById("selectedCog").textContent = fmt.angle(selected?.cog_deg);
  document.getElementById("grpcStatus").textContent = state.sources.grpc ? "live" : "stale";
  document.getElementById("gdl90Status").textContent = state.sources.gdl90 ? "live" : "stale";
  document.getElementById("nmeaState").textContent = state.nmea?.running ? "running" : "stopped";
  document.getElementById("nmeaModeLabel").textContent = state.config.nmea_mode;
  document.getElementById("nmeaClients").textContent = String(state.nmea?.clients ?? 0);
  document.getElementById("nmeaTcpPort").textContent = state.config.tcp_enabled ? String(state.config.tcp_port) : "disabled";

  renderSource("grpc", state.sources.grpc);
  renderSource("gdl90", state.sources.gdl90);
  renderNetwork(state.network || []);
  renderWifi(state.wifi || {});
  drawScatter(state.history.SELECTED || [], state.reference);
  drawTrend(state.history.SELECTED || []);
}

async function apiPost(url, payload) {
  const response = await fetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": csrfToken,
    },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const detail = await response.text();
    throw new Error(detail || `Request failed: ${response.status}`);
  }
  return response.json();
}

function formToPayload(form) {
  const data = new FormData(form);
  const payload = Object.fromEntries(data.entries());
  form.querySelectorAll('input[type="checkbox"]').forEach((checkbox) => {
    payload[checkbox.name] = checkbox.checked;
  });
  return payload;
}

function initActions() {
  document.getElementById("themeToggle")?.addEventListener("click", () => {
    setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
    if (currentState) renderState(currentState);
  });

  document.getElementById("configForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const status = document.getElementById("configSaveStatus");
    status.textContent = "Saving…";
    try {
      const data = await apiPost("/api/config", formToPayload(event.currentTarget));
      status.textContent = data.restarting ? "Saved. Control panel is restarting on the selected interface." : "Saved and applied.";
      currentState.config = data.config;
    } catch (error) {
      status.textContent = error.message;
    }
  });

  document.getElementById("referenceForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const status = document.getElementById("referenceSaveStatus");
    status.textContent = "Saving…";
    try {
      const data = await apiPost("/api/references", formToPayload(event.currentTarget));
      status.textContent = "Profile saved.";
      const list = document.getElementById("referenceList");
      list.innerHTML = "";
      data.profiles.forEach((ref) => {
        const item = document.createElement("article");
        item.className = "list-item";
        item.innerHTML = `
          <div>
            <strong>${ref.name}</strong>
            <p>${Number(ref.latitude).toFixed(6)}, ${Number(ref.longitude).toFixed(6)} · ${Number(ref.altitude_m).toFixed(1)} m</p>
          </div>
          <span class="status-chip ${ref.is_active ? "status-chip-ok" : ""}">${ref.is_active ? "active" : "stored"}</span>
        `;
        list.appendChild(item);
      });
    } catch (error) {
      status.textContent = error.message;
    }
  });

  document.getElementById("passwordForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const status = document.getElementById("passwordSaveStatus");
    status.textContent = "Updating…";
    try {
      await apiPost("/api/account/password", formToPayload(event.currentTarget));
      status.textContent = "Password updated.";
      event.currentTarget.reset();
    } catch (error) {
      status.textContent = error.message;
    }
  });

  document.querySelectorAll("[data-action]").forEach((button) => {
    button.addEventListener("click", async () => {
      const action = button.dataset.action;
      const status = document.getElementById("wifiActionStatus");
      if (action.startsWith("wifi-")) {
        try {
          status.textContent = "Applying…";
          if (action === "wifi-scan") {
            await apiPost("/api/wifi/scan", {});
            status.textContent = "Scan complete.";
          } else if (action === "wifi-radio-on") {
            await apiPost("/api/wifi/radio", { enabled: true });
            status.textContent = "Wi-Fi radio enabled.";
          } else if (action === "wifi-radio-off") {
            await apiPost("/api/wifi/radio", { enabled: false });
            status.textContent = "Wi-Fi radio disabled.";
          } else if (action === "wifi-disconnect") {
            await apiPost("/api/wifi/disconnect", {});
            status.textContent = "Wi-Fi disconnected.";
          }
        } catch (error) {
          status.textContent = error.message;
        }
        return;
      }
      await apiPost(`/api/nmea/${action.replace("-nmea", "")}`, {});
    });
  });

  document.getElementById("wifiConnectForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const status = document.getElementById("wifiActionStatus");
    status.textContent = "Connecting…";
    try {
      const payload = formToPayload(event.currentTarget);
      await apiPost("/api/wifi/connect", payload);
      status.textContent = `Connection request sent for ${payload.ssid}.`;
    } catch (error) {
      status.textContent = error.message;
    }
  });

  document.addEventListener("click", async (event) => {
    const fillButton = event.target.closest("[data-wifi-fill]");
    if (fillButton) {
      const ssid = decodeURIComponent(fillButton.dataset.wifiFill);
      const form = document.getElementById("wifiConnectForm");
      form.querySelector('[name="ssid"]').value = ssid;
      form.querySelector('[name="password"]').focus();
      return;
    }
    const forgetButton = event.target.closest("[data-wifi-forget]");
    if (forgetButton) {
      const status = document.getElementById("wifiActionStatus");
      status.textContent = "Removing profile…";
      try {
        await apiPost("/api/wifi/forget", { uuid: forgetButton.dataset.wifiForget });
        status.textContent = "Profile removed.";
      } catch (error) {
        status.textContent = error.message;
      }
    }
  });
}

function initStream() {
  const source = new EventSource("/api/stream");
  source.onmessage = (event) => {
    renderState(JSON.parse(event.data));
  };
}

initTheme();
initActions();
if (currentState) renderState(currentState);
initStream();
