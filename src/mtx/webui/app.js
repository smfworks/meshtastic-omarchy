// Meshtastic for Omarchy web UI. Everything from the mesh is rendered as text
// (never as HTML).
import * as maplibregl from "./vendor/maplibre/maplibre-gl.mjs";
import { describeRequestError } from "./errors.js";
import { createFlash } from "./flash.js";

const state = {
  status: null,
  nodes: [],
  channels: [],
  conversations: [],
  current: null, // {kind, peer}
  messages: [],
  map: null,
  markers: new Map(),
};

// ---- helpers --------------------------------------------------------------
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (v !== false && v !== null && v !== undefined) el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
const $ = (id) => document.getElementById(id);

async function api(method, path, body) {
  let res;
  try {
    res = await fetch(path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
      credentials: "same-origin",
    });
  } catch (err) {
    const wrapped = new Error(describeRequestError(err, null, 0));
    wrapped.cause = err;
    throw wrapped;
  }
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) {
    const err = new Error(describeRequestError(null, data, res.status));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function toast(text, bad = false) {
  const t = $("toast");
  t.textContent = text;
  t.className = bad ? "bad" : "";
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.add("hidden"), 4000);
}

function ago(epochSeconds) {
  if (!epochSeconds) return "never";
  const s = Math.max(0, Date.now() / 1000 - epochSeconds);
  if (s < 90) return `${Math.round(s)}s ago`;
  if (s < 5400) return `${Math.round(s / 60)}m ago`;
  if (s < 172800) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}
const clock = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
const bytes = (s) => new TextEncoder().encode(s).length;

function nodeById(id) {
  return state.nodes.find((n) => n.id === id);
}
function nodeName(id) {
  const n = nodeById(id);
  return n ? n.long_name || n.short_name || id : id;
}
function channelName(idx) {
  const c = state.channels.find((x) => String(x.idx) === String(idx));
  return c ? c.name : `Channel ${idx}`;
}
function isPublic(conv) {
  if (!conv || conv.kind !== "channel") return false;
  const c = state.channels.find((x) => String(x.idx) === String(conv.peer));
  return !!(c && c.is_public);
}
const fmt = (v, digits = 1, unit = "") => (v === null || v === undefined ? "—" : `${Number(v).toFixed(digits)}${unit}`);

// ---- tabs -----------------------------------------------------------------
const flash = createFlash({ api, h, toast, root: $("tab-flash") });
document.querySelectorAll("#tabs button").forEach((b) =>
  b.addEventListener("click", () => showTab(b.dataset.tab)),
);
function showTab(name) {
  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((s) => s.classList.toggle("active", s.id === `tab-${name}`));
  if (name === "map") ensureMap();
  if (name === "ai") loadAudit();
  if (name === "nodes") loadNodes();
  if (name === "flash") flash.show();
}

// ---- status ---------------------------------------------------------------
function renderStatus() {
  const st = state.status;
  if (!st) return;
  $("link-dot").className = `dot ${st.connected ? "ok" : "bad"}`;
  const me = st.self || {};
  $("node-name").textContent = me.long_name || "Meshtastic";
  const bits = [];
  setRadioOnline(!!st.connected);
  if (!st.connected) bits.push(st.last_error || "Radio offline");
  if (me.id) bits.push(me.id);
  if (st.battery_level !== null && st.battery_level !== undefined) bits.push(st.battery_level > 100 ? "powered" : `${st.battery_level}%`);
  if (st.channel_utilization !== null && st.channel_utilization !== undefined) bits.push(`ch ${st.channel_utilization.toFixed(1)}%`);
  if (st.airtime) bits.push(`air ${st.airtime.duty_pct.toFixed(2)}%`);
  $("node-meta").textContent = bits.join(" · ");

  const lora = me.lora || {};
  const dev = st.device || {};
  kv($("radio-info"), [
    ["Link", st.connected ? `connected (${dev.link || st.link})` : `offline${st.last_error ? ` — ${st.last_error}` : ""}`],
    ["Configured link", st.link === "auto" ? "auto (USB serial, Meshtastic handshake)" : st.link],
    ["Device", dev.model ? `${dev.model}, firmware ${dev.firmware}${dev.has_wifi ? " · WiFi" : ""}${dev.has_bluetooth ? " · BLE" : ""}` : "—"],
    ["Node", me.long_name ? `${me.long_name} (${me.short_name}) ${me.id}` : "—"],
    ["Role", dev.role || "—"],
    ["Position", me.lat || me.lon ? `${me.lat.toFixed(5)}, ${me.lon.toFixed(5)}` : "none (no GPS fix or fixed position)"],
    ["Battery", st.battery_level === null || st.battery_level === undefined ? "—" : st.battery_level > 100 ? "external power" : `${st.battery_level}% (${fmt(st.voltage, 2, " V")})`],
    ["Channel utilization", fmt(st.channel_utilization, 1, "%")],
    ["Packets heard (1 h)", st.rx_last_hour ? st.rx_last_hour.packets : 0],
    ["Nodes", st.nodes],
  ]);
  kv($("lora-info"), lora.region ? [
    ["Region", lora.region],
    ["Modem", lora.use_preset ? `${lora.modem_preset} preset` : "custom"],
    ["Parameters", `BW ${lora.bw_khz} kHz · SF${lora.sf} · CR 4/${lora.cr}`],
    ["Hop limit", lora.hop_limit],
    ["TX power", lora.tx_power && lora.tx_power.text
      ? lora.tx_power.text
      : lora.tx_power_dbm ? `${lora.tx_power_dbm} dBm` : "region default"],
    ["Transmit", lora.tx_enabled ? "enabled" : "disabled in firmware"],
    ["Frequency slot", lora.override_frequency_mhz ? `override ${lora.override_frequency_mhz} MHz` : lora.frequency_slot || "from primary channel name"],
  ] : [["LoRa", "—"]]);
  $("channel-info").replaceChildren(...(state.channels.length ? state.channels.map((c) => h("tr", {},
    h("td", { class: "mono" }, String(c.idx)), h("td", {}, c.name), h("td", { class: "muted" }, c.role.toLowerCase()),
    h("td", {}, c.encryption), h("td", {}, h("span", { class: `pill ${c.is_public ? "bad" : "ok"}` }, c.is_public ? "public" : "private"))))
    : [h("tr", {}, h("td", { class: "muted" }, "No channels read yet."))]));
  const air = st.airtime || {};
  kv($("airtime"), [
    ["Firmware airUtilTx", st.air_util_tx === null || st.air_util_tx === undefined ? "—" : `${st.air_util_tx.toFixed(3)}% of the hour`],
    ["All transmissions (ledger)", `${(air.used_s || 0).toFixed(2)} s (${(air.duty_pct || 0).toFixed(3)}%)`],
    ["AI bot", `${(air.bot_used_s || 0).toFixed(2)} s of ${(air.bot_budget_s || 0).toFixed(0)} s budget`],
  ]);
  if (st.maps) {
    const m = st.maps;
    kv($("maps-info"), m.state === "absent"
      ? [["State", "not downloaded (run: mtx maps download)"]]
      : [
          ["State", m.state],
          ["Build", m.build],
          ["Chunks", `${m.chunks_done} of ${m.chunks_total}`],
          ["On disk", `${(m.bytes_done / 1e9).toFixed(2)} GB${m.state === "partial" ? ` of ~${(m.bytes_estimated / 1e9).toFixed(1)} GB estimated so far` : ""}`],
          ["Max zoom", m.maxzoom],
        ]);
  }
  const bot = st.bot;
  $("bot-tag").textContent = bot.tag;
  $("bot-state").textContent = bot.killed ? "killed" : bot.active ? "on" : "off";
  $("bot-state").className = `pill ${bot.killed ? "bad" : bot.active ? "ok" : ""}`;
  if (!state.botDirty) {
    $("bot-enabled").checked = bot.enabled;
    $("bot-contacts").value = bot.allow_contacts.join("\n");
    $("bot-channels").value = bot.allow_channels.join("\n");
  }
}
function kv(dl, rows) {
  dl.replaceChildren(...rows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, String(v))]));
}

// ---- conversations ----------------------------------------------------------
async function loadConversations() {
  [state.channels, state.conversations] = await Promise.all([
    api("GET", "/api/channels"),
    api("GET", "/api/conversations"),
  ]);
  renderConversations();
}
function renderConversations() {
  // The scratch pad is never sent: it keeps AI draft and shorten usable with no radio and no channels.
  const items = [{ kind: "draft", peer: "", title: "Scratch pad", sub: "AI drafts, never sent" }];
  for (const ch of state.channels) {
    const conv = state.conversations.find((c) => c.kind === "channel" && c.peer === String(ch.idx));
    items.push({ kind: "channel", peer: String(ch.idx), title: `# ${ch.name}`, sub: ch.is_public ? "public" : "private", last: conv?.last_at });
  }
  for (const conv of state.conversations.filter((c) => c.kind === "dm")) {
    items.push({ kind: "dm", peer: conv.peer, title: nodeName(conv.peer), sub: "direct", last: conv.last_at });
  }
  $("conv-list").replaceChildren(
    ...items.map((it) =>
      h("button", {
        class: `conv ${state.current && state.current.kind === it.kind && state.current.peer === it.peer ? "active" : ""}`,
        onclick: () => openConversation(it.kind, it.peer),
      }, h("span", { class: "title" }, it.title), h("span", { class: "muted small" }, it.last ? ago(it.last) : it.sub)),
    ),
  );
}
async function openConversation(kind, peer) {
  state.current = { kind, peer };
  const scratch = kind === "draft";
  showTab("chats");
  $("chat-title").textContent = scratch
    ? "Scratch pad (not sent; copy a draft into a chat to send it)"
    : kind === "channel" ? `# ${channelName(peer)}` : `${nodeName(peer)} (${peer})`;
  $("chat-title").classList.remove("muted");
  $("composer").classList.remove("hidden");
  $("btn-send").classList.toggle("hidden", scratch);
  $("public-warning").classList.toggle("hidden", !isPublic(state.current));
  $("btn-summarize").disabled = scratch;
  $("summary").classList.add("hidden");
  state.messages = scratch ? [] : await api("GET", `/api/messages?kind=${kind}&peer=${encodeURIComponent(peer)}`);
  renderMessages();
  renderConversations();
  updateCounter();
}
function renderMessages() {
  const box = $("messages");
  box.replaceChildren(
    ...state.messages.map((m) => {
      const who = m.direction === "out" ? "me" : m.sender || m.sender_id || "?";
      const meta = [clock(m.at)];
      if (m.direction === "in" && m.snr !== null && m.snr !== undefined) meta.push(`SNR ${m.snr}`);
      if (m.direction === "in" && m.rssi !== null && m.rssi !== undefined) meta.push(`${m.rssi} dBm`);
      if (m.direction === "in" && m.hops !== null && m.hops !== undefined) meta.push(m.hops === 0 ? "direct" : `${m.hops} hop${m.hops === 1 ? "" : "s"}`);
      if (m.pki) meta.push("PKI");
      if (m.direction === "out") meta.push(m.status);
      if (m.ai) meta.push("ai");
      return h("div", { class: `msg ${m.direction}` },
        h("div", { class: "who small" }, who),
        h("div", { class: "body" }, m.text),
        h("div", { class: "meta small muted" }, meta.join(" · ")));
    }),
  );
  box.scrollTop = box.scrollHeight;
}
function onMessage(m) {
  if (!m) return;
  if (state.current && m.kind === state.current.kind && m.peer === state.current.peer) {
    const i = state.messages.findIndex((x) => x.id === m.id);
    if (i >= 0) state.messages[i] = m; else state.messages.push(m);
    renderMessages();
  }
  const conv = state.conversations.find((c) => c.kind === m.kind && c.peer === m.peer);
  if (conv) conv.last_at = m.at; else state.conversations.unshift({ kind: m.kind, peer: m.peer, last_at: m.at });
  renderConversations();
}

function setRadioOnline(online) {
  const note = $("radio-offline-note");
  if (note) note.classList.toggle("hidden", online);
  for (const el of [$("btn-send"), $("btn-refresh"), ...document.querySelectorAll(".needs-radio")]) {
    if (!el) continue;
    el.disabled = !online;
    el.title = online ? "" : "Radio offline — connect a Meshtastic radio to use this";
  }
}

// ---- composer -------------------------------------------------------------
const TEXT_LIMIT = 200;
let estimateTimer;
function updateCounter() {
  const text = $("text").value;
  $("counter").textContent = `${bytes(text)}/${TEXT_LIMIT} bytes`;
  $("counter").classList.toggle("bad", bytes(text) > TEXT_LIMIT);
  clearTimeout(estimateTimer);
  if (!text || !state.current || state.current.kind === "draft") return;
  estimateTimer = setTimeout(async () => {
    try {
      const est = await api("POST", "/api/estimate", { ...state.current, text });
      $("counter").textContent = `${est.bytes}/${est.limit} bytes · ~${est.airtime_s.toFixed(2)} s on air`;
    } catch { /* keep the byte count */ }
  }, 250);
}
$("text").addEventListener("input", updateCounter);
$("composer").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const text = $("text").value.trim();
  if (!text || !state.current || state.current.kind === "draft") return;
  const body = { ...state.current, text };
  if (isPublic(state.current)) {
    if (!confirm(`Send on the public channel ${channelName(state.current.peer)}? Anyone on the mesh can read:\n\n${text}`)) return;
    body.confirm_public = true;
  }
  $("btn-send").disabled = true;
  try {
    const m = await api("POST", "/api/send", body);
    $("text").value = "";
    updateCounter();
    onMessage(m);
  } catch (e) { toast(e.message, true); }
  finally { $("btn-send").disabled = !(state.status && state.status.connected); }
});
async function aiCall(button, path, body, apply) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "thinking…";
  try { apply(await api("POST", path, body)); }
  catch (e) { toast(e.message, true); }
  finally { button.disabled = false; button.textContent = label; }
}
$("btn-draft").addEventListener("click", () =>
  aiCall($("btn-draft"), "/api/ai/draft", { ...state.current, intent: $("text").value }, (r) => { $("text").value = r.text; updateCounter(); }));
$("btn-compress").addEventListener("click", () =>
  aiCall($("btn-compress"), "/api/ai/compress", { kind: state.current.kind, text: $("text").value }, (r) => { $("text").value = r.text; updateCounter(); }));
$("btn-summarize").addEventListener("click", () =>
  aiCall($("btn-summarize"), "/api/ai/summarize", state.current, (r) => { $("summary").textContent = r.text; $("summary").classList.remove("hidden"); }));

// ---- nodes ------------------------------------------------------------------
async function loadNodes() {
  state.nodes = await api("GET", "/api/nodes");
  renderNodes();
  renderMarkers();
}
function renderNodes() {
  const rows = state.nodes.map((n) =>
    h("tr", { class: n.on_radio ? "" : "muted" },
      h("td", {}, n.long_name || n.id, h("div", { class: "muted small mono" }, `${n.short_name || ""} ${n.id}`)),
      h("td", { class: "small" }, n.hw_model || "—", h("div", { class: "muted small" }, (n.role || "").toLowerCase())),
      h("td", {}, n.hops_away === null || n.hops_away === undefined ? "—" : n.hops_away === 0 ? "direct" : String(n.hops_away)),
      h("td", {}, fmt(n.snr, 1, " dB")),
      h("td", {}, n.battery_level === null || n.battery_level === undefined ? "—" : n.battery_level > 100 ? "powered" : `${n.battery_level}%`),
      h("td", {}, ago(n.last_heard)),
      h("td", { class: "actions" },
        h("button", { class: "ghost small", onclick: () => openConversation("dm", n.id) }, "Message"),
        h("button", { class: "ghost small", onclick: () => openNode(n) }, "Details"))));
  $("nodes").replaceChildren(...(rows.length ? rows : [h("tr", {}, h("td", { colspan: 7, class: "muted" }, "No nodes yet. Nodes appear as the radio hears them."))]));
}
function renderRoute(r) {
  const leg = (hops, snrs) => hops.map((hop, i) => `${hop.name}${i > 0 && snrs[i - 1] !== null && snrs[i - 1] !== undefined ? ` (${snrs[i - 1]} dB)` : ""}`).join(" → ");
  return [`towards: ${leg(r.towards, r.snr_towards)}`, r.back.length ? `back:    ${leg(r.back, r.snr_back)}` : "back:    (no return path reported)"].join("\n");
}
function openNode(n) {
  const panel = $("node-panel");
  const out = h("pre", { class: "small" });
  const run = async (label, kind, render) => {
    if (!confirm(`${label} transmits a request to ${n.long_name || n.id}. Send it?`)) return;
    out.textContent = `${label}… (waiting for the mesh, up to a minute)`;
    try { const r = await api("POST", `/api/node/${encodeURIComponent(n.id)}/request/${kind}`); out.textContent = render ? render(r) : JSON.stringify(r, null, 2); loadNodes(); }
    catch (e) { out.textContent = `${label} failed: ${e.message}`; }
  };
  const facts = [
    ["Node", `${n.long_name} (${n.short_name}) ${n.id}`],
    ["Hardware", `${n.hw_model} · ${(n.role || "").toLowerCase()}${n.via_mqtt ? " · via MQTT" : ""}`],
    ["Position", n.lat || n.lon ? `${n.lat.toFixed(5)}, ${n.lon.toFixed(5)}${n.alt ? ` · ${Math.round(n.alt)} m` : ""} (${ago(n.position_time)})` : "unknown"],
    ["Battery", n.battery_level === null || n.battery_level === undefined ? "—" : `${n.battery_level > 100 ? "powered" : `${n.battery_level}%`} · ${fmt(n.voltage, 2, " V")}`],
    ["Channel util / airUtilTx", `${fmt(n.channel_utilization, 1, "%")} / ${fmt(n.air_util_tx, 2, "%")}`],
  ];
  const dl = h("dl", { class: "kv" });
  kv(dl, facts);
  const btn = (label, kind, render) => h("button", { class: "ghost needs-radio", disabled: !(state.status && state.status.connected), onclick: () => run(label, kind, render) }, label);
  panel.replaceChildren(
    h("div", { class: "bar" }, h("strong", {}, n.long_name || n.id), h("span", { class: "muted small mono" }, ` ${n.id}`),
      h("span", { class: "spacer" }), h("button", { class: "ghost small", onclick: () => panel.classList.add("hidden") }, "Close")),
    dl,
    h("div", { class: "row" }, btn("Telemetry", "telemetry"), btn("Position", "position"), btn("Traceroute", "traceroute", renderRoute)),
    out);
  panel.classList.remove("hidden");
  panel.scrollIntoView({ behavior: "smooth" });
}
$("btn-refresh").addEventListener("click", async () => {
  try { await api("POST", "/api/refresh"); await loadNodes(); await loadConversations(); toast("Re-read nodes and channels"); }
  catch (e) { toast(e.message, true); }
});

// ---- map --------------------------------------------------------------------
async function ensureMap() {
  if (state.map) { state.map.resize(); return; }
  const info = await api("GET", "/api/maps");
  if (info.state === "absent" || !info.chunks_done) {
    $("map-note").textContent = "The offline map has not been downloaded yet. Run: mtx maps download";
    $("map-note").classList.remove("hidden");
  } else if (info.state === "partial") {
    $("map-note").textContent = `Map download in progress (${info.chunks_done}/${info.chunks_total} regions). Missing areas fill in as they finish.`;
    $("map-note").classList.remove("hidden");
  }
  const origin = window.location.origin;
  const style = {
    version: 8,
    glyphs: info.assets ? `${origin}/map-assets/fonts/{fontstack}/{range}.pbf` : undefined,
    sprite: info.assets ? `${origin}/map-assets/sprites/v4/dark` : undefined,
    sources: {
      protomaps: {
        type: "vector",
        tiles: [`${origin}/tiles/{z}/{x}/{y}.mvt`],
        maxzoom: info.tile_maxzoom || 15,
        attribution: "© OpenStreetMap contributors · Protomaps",
      },
    },
    layers: globalThis.basemaps.layers("protomaps", globalThis.basemaps.namedFlavor("dark"), info.assets ? { lang: "en" } : undefined),
  };
  if (!info.assets) style.layers = style.layers.filter((l) => l.type !== "symbol");
  state.map = new maplibregl.Map({ container: "map", style, center: [-98.5, 39.5], zoom: 3.6, maxZoom: 18, attributionControl: { compact: true } });
  state.map.addControl(new maplibregl.NavigationControl(), "top-right");
  state.map.addControl(new maplibregl.ScaleControl({ unit: "imperial" }));
  state.map.on("load", () => { renderMarkers(); fitToNodes(); });
}
function mapNodes() {
  const nodes = state.nodes.filter((n) => n.lat || n.lon).map((n) => ({ ...n, kind: n.hops_away === 0 ? "direct" : "mesh" }));
  const me = state.status?.self;
  if (me && (me.lat || me.lon)) nodes.push({ id: me.id, long_name: me.long_name, short_name: me.short_name, lat: me.lat, lon: me.lon, kind: "self", last_heard: Date.now() / 1000 });
  return nodes;
}
function fitToNodes() {
  const nodes = mapNodes();
  if (!state.map || !nodes.length) return;
  const b = new maplibregl.LngLatBounds();
  for (const n of nodes) b.extend([n.lon, n.lat]);
  state.map.fitBounds(b, { padding: 80, maxZoom: 12, duration: 0 });
}
function renderMarkers() {
  if (!state.map) return;
  const seen = new Set();
  for (const n of mapNodes()) {
    seen.add(n.id);
    let marker = state.markers.get(n.id);
    if (!marker) {
      const el = h("div", { class: `pin ${n.kind}`, title: n.long_name || n.id }, h("span", { class: "pin-label" }, n.short_name || ""));
      marker = new maplibregl.Marker({ element: el });
      marker.addTo(state.map);
      state.markers.set(n.id, marker);
    }
    marker.setPopup(new maplibregl.Popup({ offset: 14 }).setDOMContent(h("div", {},
      h("strong", {}, n.long_name || n.id), h("div", { class: "small mono" }, n.id),
      h("div", { class: "small" }, n.kind === "self" ? "this radio" : `${n.hops_away === 0 ? "direct" : `${n.hops_away ?? "?"} hops`} · heard ${ago(n.last_heard)}`),
      n.battery_level !== null && n.battery_level !== undefined ? h("div", { class: "small" }, n.battery_level > 100 ? "powered" : `battery ${n.battery_level}%`) : null)));
    marker.setLngLat([n.lon, n.lat]);
  }
  for (const [key, marker] of state.markers) if (!seen.has(key)) { marker.remove(); state.markers.delete(key); }
}

// ---- AI tab -----------------------------------------------------------------
async function loadAudit() {
  const rows = await api("GET", "/api/ai/audit");
  $("audit").replaceChildren(...(rows.length ? rows.map((r) => h("tr", {},
    h("td", { class: "muted" }, clock(r.at)), h("td", {}, r.action), h("td", {}, r.outcome), h("td", { class: "muted" }, r.peer), h("td", {}, r.detail)))
    : [h("tr", {}, h("td", { class: "muted" }, "Nothing yet."))]));
}
for (const id of ["bot-enabled", "bot-contacts", "bot-channels"]) $(id).addEventListener("input", () => { state.botDirty = true; });
const lines = (id) => $(id).value.split("\n").map((s) => s.trim()).filter(Boolean);
$("bot-save").addEventListener("click", async () => {
  try {
    await api("POST", "/api/bot", { enabled: $("bot-enabled").checked, allow_contacts: lines("bot-contacts"), allow_channels: lines("bot-channels") });
    state.botDirty = false;
    $("bot-msg").textContent = "Saved.";
    $("bot-msg").className = "small ok";
  } catch (e) { $("bot-msg").textContent = e.message; $("bot-msg").className = "small bad"; }
  refreshStatus();
});
$("btn-rescan-radio")?.addEventListener("click", async () => {
  try {
    const r = await api("POST", "/api/radio/rescan");
    toast(r.meshtasticd === "start requested" ? "Rescanning radios; starting meshtasticd for the MeshStick" : "Rescanning radios");
    setTimeout(refreshStatus, 3000);
  } catch (e) { toast(e.message, true); }
});
$("bot-kill").addEventListener("click", async () => { await api("POST", "/api/bot/kill"); refreshStatus(); loadAudit(); });
$("bot-revive").addEventListener("click", async () => { await api("POST", "/api/bot/revive"); refreshStatus(); loadAudit(); });

// ---- live updates -----------------------------------------------------------
async function refreshStatus() {
  try { state.status = await api("GET", "/api/status"); renderStatus(); }
  catch (e) { if (e.status === 401) document.body.replaceChildren(h("p", { class: "note" }, "Session expired. Reopen with: mtx open")); }
}
function connectSocket() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    switch (msg.type) {
      case "status": case "stats": {
        const maps = state.status?.maps;
        state.status = { ...msg.data, maps: msg.data.maps || maps };
        renderStatus();
        break;
      }
      case "message": onMessage(msg.data); break;
      case "nodes": state.nodes = msg.data; renderNodes(); renderMarkers(); renderConversations(); break;
      case "channels": state.channels = msg.data; renderConversations(); renderStatus(); break;
      case "flash": flash.onEvent(msg.data); break;
      case "audit": if ($("tab-ai").classList.contains("active")) loadAudit(); break;
    }
  };
  ws.onclose = () => { $("link-dot").className = "dot bad"; setTimeout(connectSocket, 3000); };
}

try {
  await Promise.all([loadNodes(), loadConversations()]);
  await refreshStatus();
} catch (e) {
  state.status = {
    connected: false,
    last_error: e.message || describeRequestError(e, e.data, e.status),
    bot: { tag: "[ai]", enabled: false, active: false, killed: false, allow_contacts: [], allow_channels: [] },
  };
  renderStatus();
  toast(state.status.last_error, true);
}
connectSocket();
setInterval(refreshStatus, 60000);
const firstChannel = state.channels.find((c) => !c.is_public) || state.channels[0];
if (firstChannel) await openConversation("channel", String(firstChannel.idx));
const wantTab = new URLSearchParams(location.hash.slice(1)).get("tab");
if (wantTab && document.getElementById(`tab-${wantTab}`)) showTab(wantTab);
