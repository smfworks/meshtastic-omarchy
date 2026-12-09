// Flash page: pick a board, pick a build (local library or official online release),
// review an exact plan, type its confirmation phrase, watch it run. Shared by the
// Meshtastic and MeshCore apps; app-specific text comes from /api/flash.
// Everything is rendered as text (never HTML).

// The DOM's replaceChildren turns null into the text "null"; conditional parts of the page
// are null when absent, so every render goes through put(), which drops them.
const put = (node, ...kids) =>
  node.replaceChildren(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false));

export function createFlash({ api, h, toast, root }) {
  const st = {
    data: null,
    device: null, // {kind: "serial"|"uf2", path, family}
    build: null,
    plan: null,
    job: null,
    download: null,
    boards: [],
    tag: "",
    loaded: false,
  };
  const mb = (n) => `${(n / 1e6).toFixed(1)} MB`;
  const when = (t) => (t ? new Date(t * 1000).toLocaleString() : "never");
  const el = {};

  // ---- layout ----------------------------------------------------------------
  function layout() {
    el.lib = h("span", { class: "muted small" });
    el.devices = h("div");
    el.builds = h("div");
    el.online = h("div");
    el.plan = h("div");
    el.job = h("div");
    el.logs = h("div");
    el.support = h("div");
    el.upload = h("input", { type: "file", multiple: true, accept: ".bin,.uf2,.json", class: "hidden" });
    el.upload.addEventListener("change", upload);
    put(root,
      h("div", { class: "bar" }, h("strong", {}, "Flash firmware"), el.lib, h("span", { class: "spacer" }),
        h("button", { class: "ghost", onclick: rescanDevices }, "Rescan devices")),
      h("p", { class: "note small" },
        "Flashing works with no internet: builds come from the local firmware library. " +
        "The online list only adds builds to the library. While a board is being flashed the app's own " +
        "radio connection is paused and then resumes."),
      card("1. Board", el.devices),
      card("2. Firmware", el.builds, h("h4", {}, "Official releases (needs internet)"), el.online),
      card("3. Review and flash", el.plan),
      card("Progress", el.job),
      card("Flash logs", el.logs),
      card("What is supported", el.support),
      el.upload,
    );
  }
  const card = (title, ...body) => h("div", { class: "card" }, h("h3", {}, title), ...body);

  // ---- data ------------------------------------------------------------------
  async function rescanDevices() {
    // Also retry the app's radio link (the whole radio.port list) and start meshtasticd if the
    // MeshStick is plugged in; before, this button only re-listed serial boards for flashing.
    try { await api("POST", "/api/radio/rescan"); } catch { /* the device list still reloads */ }
    await load(true);
  }
  async function load(force = false) {
    if (st.loaded && !force) return;
    try {
      st.data = await api("GET", "/api/flash");
      st.loaded = true;
      st.job = st.data.jobs.find((j) => j.kind === "flash") || st.job;
      st.download = st.data.jobs.find((j) => j.kind === "download" && j.state === "running") || st.download;
      if (!st.tag) st.tag = latestStable()?.tag || "";
      renderAll();
      loadLogs();
    } catch (e) {
      toast(e.message, true);
    }
  }
  function latestStable() {
    const rel = (st.data?.online?.releases || []).filter((r) => !r.prerelease);
    return rel.sort((a, b) => (a.published_at < b.published_at ? 1 : -1))[0];
  }
  function renderAll() {
    const lib = st.data.library;
    el.lib.textContent = `Library ${lib.path} · ${mb(lib.usage_bytes)} · ${st.data.builds.length} builds`;
    renderDevices();
    renderBuilds();
    renderOnline();
    renderPlan();
    renderJob();
    renderSupport();
  }

  // ---- 1. board ----------------------------------------------------------------
  function renderDevices() {
    const d = st.data.devices;
    const rows = [];
    for (const s of d.serial) {
      const tags = [];
      if (s.protected) tags.push(h("span", { class: "pill bad" }, "protected: never opened"));
      if (s.held_by.length) tags.push(h("span", { class: "pill" }, `open in ${s.held_by.join(", ")}`));
      if (s.detected) tags.push(h("span", { class: "pill ok" }, `${s.detected.chip_name} ${s.detected.flash_size}`));
      const chosen = st.device?.path === s.path;
      rows.push(h("tr", { class: chosen ? "sel" : "" },
        h("td", {}, h("input", { type: "radio", name: "flash-dev", checked: chosen, disabled: s.protected,
          onchange: () => pickDevice({ kind: "serial", path: s.path, family: s.family }) })),
        h("td", {}, h("div", {}, s.product || s.bridge), h("div", { class: "muted small" }, s.path)),
        h("td", {}, `${s.vid}:${s.pid}`, h("div", { class: "muted small" }, s.bridge)),
        h("td", {}, s.boards || "unknown board", h("div", {}, ...tags)),
        h("td", { class: "actions" }, s.family === "esp32" || s.family === "unknown"
          ? h("button", { class: "ghost small", disabled: s.protected, onclick: () => detect(s) }, "Detect chip")
          : null)));
    }
    for (const u of d.uf2) {
      const chosen = st.device?.path === u.mount;
      rows.push(h("tr", { class: chosen ? "sel" : "" },
        h("td", {}, h("input", { type: "radio", name: "flash-dev", checked: chosen,
          onchange: () => pickDevice({ kind: "uf2", path: u.mount, family: "uf2" }) })),
        h("td", {}, h("div", {}, `UF2 drive: ${u.model || "unknown board"}`), h("div", { class: "muted small" }, u.mount)),
        h("td", {}, u.board_id), h("td", {}, u.softdevice ? `SoftDevice ${u.softdevice}` : ""), h("td")));
    }
    for (const b of d.block.filter((x) => !x.mounted_at)) {
      rows.push(h("tr", {}, h("td"),
        h("td", {}, h("div", {}, `Disk ${b.label || b.model}`), h("div", { class: "muted small" }, b.dev)),
        h("td", {}, mb(b.size_bytes)), h("td", { class: "muted small" }, "Not mounted. A UF2 bootloader drive?"),
        h("td", { class: "actions" }, h("button", { class: "ghost small", onclick: () => mount(b.dev) }, "Mount"))));
    }
    put(el.devices,
      rows.length
        ? h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, h("th"), h("th", {}, "Device"),
            h("th", {}, "USB id"), h("th", {}, "Board"), h("th"))), h("tbody", {}, rows))
        : h("p", { class: "muted" }, "No boards attached. Plug a board in by USB, then Rescan devices."),
      h("p", { class: "muted small" },
        "ESP32 boards (Heltec, T-Beam, T-Deck, Station G2) flash over their serial port. nRF52 boards " +
        "(RAK4631, T-Echo, T114): double-tap reset so a drive appears, then pick the drive, or pick the serial " +
        "port and allow the 1200-baud bootloader touch in step 3."),
    );
  }
  function pickDevice(dev) { st.device = dev; st.plan = null; renderDevices(); renderPlan(); }
  async function detect(s) {
    if (!confirm(`Detecting the chip resets the board on ${s.path}. Continue?`)) return;
    try {
      const r = await api("POST", "/api/flash/detect", { device: s.path });
      toast(`${r.chip_name}, ${r.flash_size} flash`);
      await load(true);
    } catch (e) { toast(e.message, true); }
  }
  async function mount(dev) {
    try { const r = await api("POST", "/api/flash/mount", { dev }); toast(`Mounted at ${r.mount}`); await load(true); }
    catch (e) { toast(e.message, true); }
  }

  // ---- 2. firmware --------------------------------------------------------------
  function renderBuilds() {
    el.filter = el.filter || h("input", { placeholder: "Filter builds", oninput: renderBuildTable });
    el.buildTable = h("div");
    put(el.builds,
      h("div", { class: "row" }, el.filter, h("span", { class: "spacer" }),
        h("button", { class: "ghost", onclick: () => el.upload.click() }, "Add files from disk…"),
        h("button", { class: "ghost", onclick: rescan }, "Scan import folder")),
      h("p", { class: "muted small" },
        `To add builds with no internet, copy them (for example from a USB stick) into ${st.data.library.import_dir} ` +
        "and press Scan import folder, or add files from disk. Official files are recognised by name; " +
        "anything else is checked by its contents (ESP32 image header or UF2 blocks)."),
      el.buildTable,
    );
    renderBuildTable();
  }
  function renderBuildTable() {
    const builds = st.data.builds;
    const filter = el.filter.value.toLowerCase();
    const rows = builds
      .filter((b) => !filter || `${b.board} ${b.board_name} ${b.version} ${b.variant}`.toLowerCase().includes(filter))
      .map((b) => {
        const chosen = st.build?.id === b.id;
        const roles = b.files.map((f) => f.role).join(", ");
        const src = b.source.kind === "official" ? "official" : b.source.kind === "backup" ? "backup" : "imported";
        return h("tr", { class: chosen ? "sel" : "" },
          h("td", {}, h("input", { type: "radio", name: "flash-build", checked: chosen, onchange: () => pickBuild(b) })),
          h("td", {}, h("div", {}, b.board_name), h("div", { class: "muted small" }, b.board)),
          h("td", {}, b.version, h("div", { class: "muted small" }, b.variant)),
          h("td", {}, `${b.method} · ${b.platform}`, h("div", { class: "muted small" }, roles)),
          h("td", {}, h("span", { class: `pill ${src === "official" ? "ok" : ""}` }, src),
            h("div", { class: "muted small", title: b.source.verified || "" }, mb(b.size))),
          h("td", { class: "actions" }, h("button", { class: "ghost small", onclick: () => remove(b) }, "Delete")));
      });
    put(el.buildTable,
      rows.length
        ? h("table", { class: "grid small" }, h("thead", {}, h("tr", {}, h("th"), h("th", {}, "Board"),
            h("th", {}, "Version"), h("th", {}, "Method"), h("th", {}, "Source"), h("th"))), h("tbody", {}, rows))
        : h("p", { class: "muted" }, builds.length ? "No build matches the filter." : "The library is empty."),
      st.build ? h("p", { class: "muted small" }, `Selected: ${st.build.board_name} ${st.build.version} · ` +
        `${st.build.source.verified || ""}`) : null,
    );
  }
  function pickBuild(b) { st.build = b; st.plan = null; renderBuildTable(); renderPlan(); }
  async function remove(b) {
    if (!confirm(`Delete ${b.board_name} ${b.version} (${b.variant}) from the library?`)) return;
    try { await api("DELETE", `/api/flash/builds/${b.id}`); if (st.build?.id === b.id) st.build = null; await load(true); }
    catch (e) { toast(e.message, true); }
  }
  async function upload() {
    const files = [...el.upload.files];
    el.upload.value = "";
    if (!files.length) return;
    const form = new FormData();
    for (const f of files) form.append("file", f, f.name);
    try {
      const res = await fetch("/api/flash/import", { method: "POST", body: form, credentials: "same-origin" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `upload failed (HTTP ${res.status})`);
      toast(`Added ${data.added.length} build(s)`);
      await load(true);
    } catch (e) { toast(e.message, true); }
  }
  async function rescan() {
    try {
      const r = await api("POST", "/api/flash/rescan", {});
      toast(`Added ${r.added.length} build(s)${r.skipped.length ? `, skipped ${r.skipped.length}: ${r.skipped.join("; ")}` : ""}`,
        r.skipped.length > 0);
      await load(true);
    } catch (e) { toast(e.message, true); }
  }

  // ---- online --------------------------------------------------------------------
  function renderOnline() {
    const on = st.data.online;
    const rels = on.releases || [];
    const pick = h("select", { onchange: (e) => { st.tag = e.target.value; st.boards = []; renderOnline(); } },
      rels.map((r) => h("option", { value: r.tag, selected: r.tag === st.tag }, `${r.tag}${r.prerelease ? " (prerelease)" : ""}`)));
    const dl = st.download;
    put(el.online,
      h("p", { class: "muted small" }, `${on.source}. List fetched ${when(on.fetched_at)}. Downloads come only from ` +
        "GitHub release hosts over HTTPS and are checked against the published sha256 before they are added."),
      h("div", { class: "row" },
        h("button", { class: "ghost", onclick: refreshOnline }, "Refresh list"),
        rels.length ? pick : null,
        rels.length ? h("button", { class: "ghost", onclick: loadBoards }, "Show boards") : null,
        h("span", { class: "spacer" }),
        h("button", { onclick: recommended, disabled: !rels.length || (dl && dl.state === "running") }, "Download recommended set")),
      st.boards.length ? boardPicker() : null,
      dl ? h("div", { class: "small" }, `${dl.title}: ${dl.state} ${dl.stage || ""} ${pct(dl)}`,
        dl.error ? h("div", { class: "warn" }, dl.error) : null) : null,
    );
  }
  function boardPicker() {
    el.boardFilter = el.boardFilter || h("input", { placeholder: "Filter boards", oninput: renderBoardList });
    el.boardList = h("div");
    renderBoardList();
    return h("div", {}, h("div", { class: "row" }, el.boardFilter, h("span", { class: "spacer" }),
      h("button", { onclick: downloadPicked }, "Download selected")), el.boardList);
  }
  function renderBoardList() {
    const f = el.boardFilter.value.toLowerCase();
    const shown = st.boards.filter((b) => !f || `${b.board} ${b.name || ""}`.toLowerCase().includes(f));
    const boxes = shown.slice(0, 200).map((b) => h("label", { class: "chk" },
      h("input", { type: "checkbox", checked: !!b.picked, onchange: (e) => { b.picked = e.target.checked; } }),
      ` ${b.name || b.board}`, h("span", { class: "muted small" }, ` ${b.platform}`)));
    put(el.boardList, h("div", { class: "muted small" }, `${shown.length} of ${st.boards.length} boards` +
      (shown.length > 200 ? " (first 200 shown; filter to narrow)" : "")), h("div", { class: "chks" }, boxes));
  }
  const pct = (j) => (j.progress === null || j.progress === undefined ? "" : `${Math.round(j.progress * 100)}%`);
  async function refreshOnline() {
    try { await api("POST", "/api/flash/online/refresh", {}); st.tag = ""; await load(true); }
    catch (e) { toast(e.message, true); }
  }
  async function loadBoards() {
    try { st.boards = (await api("GET", `/api/flash/online/boards?tag=${encodeURIComponent(st.tag)}`)).boards; renderOnline(); }
    catch (e) { toast(e.message, true); }
  }
  async function downloadPicked() {
    const picked = st.boards.filter((b) => b.picked);
    if (!picked.length) { toast("Pick at least one board", true); return; }
    // Each entry is a board, or for apps with role variants a "board:variant" key.
    const body = { tag: st.tag, boards: [...new Set(picked.map((b) => b.key || b.board))] };
    try { st.download = await api("POST", "/api/flash/download", body); renderOnline(); }
    catch (e) { toast(e.message, true); }
  }
  async function recommended() {
    try { st.download = await api("POST", "/api/flash/recommended", {}); renderOnline(); }
    catch (e) { toast(e.message, true); }
  }

  // ---- 3. plan and confirm ----------------------------------------------------------
  function renderPlan() {
    if (!st.data) return;
    const b = st.build;
    const dev = st.device;
    if (!b || !dev) {
      put(el.plan, h("p", { class: "muted" }, "Pick a board in step 1 and a build in step 2."));
      return;
    }
    const isUf2 = b.method === "uf2";
    el.mode = h("select", {}, st.data.modes.filter((m) => !isUf2 || m === "full").map((m) =>
      h("option", { value: m, selected: (st.plan?.mode || "full") === m },
        { full: "Full erase and install", update: "Update (keep settings)", restore: "Restore a backup" }[m])));
    el.backup = h("input", { type: "checkbox", checked: !isUf2, disabled: isUf2 });
    el.touch = h("input", { type: "checkbox", disabled: !isUf2 || dev.kind !== "serial" });
    el.baud = h("select", {}, st.data.bauds.map((n) => h("option", { value: n, selected: n === st.data.baud }, `${n} baud`)));
    const controls = h("div", { class: "row wrap" }, el.mode,
      h("label", { class: "chk" }, el.backup, " Back up the flash first (ESP32)"),
      h("label", { class: "chk" }, el.touch, " Enter the UF2 bootloader over serial (1200-baud touch)"),
      isUf2 ? null : el.baud,
      h("span", { class: "spacer" }), h("button", { onclick: review }, "Review plan"));
    put(el.plan, controls, st.plan ? planView(st.plan) : null);
  }
  async function review() {
    try {
      st.plan = await api("POST", "/api/flash/plan", {
        build: st.build.id, device: st.device.path, mode: el.mode.value, backup: el.backup.checked,
        enter_bootloader: el.touch.checked, baud: Number(el.baud.value),
      });
      renderPlan();
    } catch (e) { st.plan = null; renderPlan(); toast(e.message, true); }
  }
  function planView(p) {
    const phrase = h("input", { placeholder: p.confirm_phrase, autocomplete: "off", spellcheck: "false" });
    const go = h("button", { class: p.erase ? "danger" : "", disabled: true, onclick: () => run(p, phrase.value) },
      p.erase ? "Erase and flash" : p.mode === "restore" ? "Restore" : "Flash");
    phrase.addEventListener("input", () => { go.disabled = phrase.value !== p.confirm_phrase; });
    return h("div", { class: "plan" },
      h("dl", { class: "kv" },
        h("dt", {}, "Board"), h("dd", {}, `${p.board_name} (${p.board}, ${p.platform})`),
        h("dt", {}, "Firmware"), h("dd", {}, `${p.version} · ${p.variant}`),
        h("dt", {}, "Device"), h("dd", {}, p.device_label),
        h("dt", {}, "Method"), h("dd", {}, `${p.method}${p.method === "esptool" ? ` at ${p.baud} baud` : ""}`),
        h("dt", {}, "Mode"), h("dd", {}, p.erase ? "FULL ERASE, then install" : p.mode === "restore" ? "restore backup" : "update, no erase"),
        h("dt", {}, "Backup"), h("dd", {}, p.backup ? "yes, into the library first" : "no")),
      h("ol", { class: "small" }, p.steps.map((s) => h("li", {}, s))),
      p.warnings.map((w) => h("div", { class: "warn" }, `⚠ ${w}`)),
      p.notes.map((n) => h("div", { class: "muted small" }, n)),
      h("div", { class: "row" }, h("span", {}, "Type "), h("code", {}, p.confirm_phrase), h("span", {}, " to confirm:"),
        phrase, go),
      h("div", { class: "muted small" }, "This plan is valid for 15 minutes and runs once."));
  }
  async function run(p, phrase) {
    try {
      st.job = await api("POST", "/api/flash/run", { plan: p.id, confirm: phrase });
      st.plan = null;
      renderPlan();
      renderJob();
    } catch (e) { toast(e.message, true); }
  }

  // ---- progress and logs --------------------------------------------------------------
  function renderJob() {
    const j = st.job;
    if (!j) { put(el.job, h("p", { class: "muted" }, "No flash job yet.")); return; }
    const bar = h("div", { class: "progress" }, h("div", { style: `width:${Math.round((j.progress || 0) * 100)}%` }));
    const result = Object.entries(j.result || {}).map(([k, v]) => h("div", { class: "small" }, `${k}: ${v}`));
    put(el.job,
      h("div", { class: "row" }, h("strong", {}, j.title), h("span", { class: `pill ${j.state === "done" ? "ok" : j.state === "failed" ? "bad" : ""}` }, j.state),
        h("span", { class: "muted small" }, `${j.stage || ""} ${pct(j)}`)),
      bar, j.error ? h("div", { class: "warn" }, j.error) : null, ...result,
      h("pre", { class: "log" }, (j.lines || []).slice(-60).join("\n")));
  }
  async function loadLogs() {
    try {
      const logs = await api("GET", "/api/flash/logs");
      put(el.logs, logs.length
        ? h("ul", { class: "small" }, logs.slice(0, 20).map((l) => h("li", {},
            h("a", { href: "#", onclick: (e) => { e.preventDefault(); showLog(l.name); } }, l.name), ` ${l.size} bytes`)))
        : h("p", { class: "muted" }, "No flash logs yet."), el.logView || null);
    } catch (e) { toast(e.message, true); }
  }
  async function showLog(name) {
    const res = await fetch(`/api/flash/logs/${encodeURIComponent(name)}`, { credentials: "same-origin" });
    el.logView = h("pre", { class: "log" }, res.ok ? await res.text() : `could not read ${name}`);
    loadLogs();
  }
  function renderSupport() {
    put(el.support, h("table", { class: "grid small" },
      h("thead", {}, h("tr", {}, h("th", {}, "Chips"), h("th", {}, "Boards"), h("th", {}, "Method"), h("th", {}, "Backup"), h("th", {}, "Status"))),
      h("tbody", {}, st.data.support.map((r) => h("tr", {}, h("td", {}, r.family), h("td", {}, r.examples),
        h("td", {}, r.method), h("td", {}, r.backup), h("td", {}, r.status))))));
  }

  function onEvent(job) {
    if (job.kind === "flash") { st.job = job; if (st.data) renderJob(); if (job.state !== "running") load(true); }
    if (job.kind === "download") { st.download = job; if (st.data) renderOnline(); if (job.state !== "running") load(true); }
  }

  layout();
  return { show: () => load(false), onEvent };
}
