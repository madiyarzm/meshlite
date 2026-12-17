"use strict";
// meshlite Studio: a data browser and sync inspector for a meshlite database, plus the
// simulator. Served by `meshlite serve` at /studio (one device), and by `meshlite demo`
// (three devices; every view can inspect any of them through /device/<letter>/...).

// ---- small helpers ---------------------------------------------------------------------

const $ = (id) => document.getElementById(id);

function h(tag, props = {}, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") element.className = value;
    else if (key === "text") element.textContent = value;
    else if (key.startsWith("on")) element.addEventListener(key.slice(2), value);
    else element.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    element.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return element;
}

const ICON_PATHS = {
  data: '<ellipse cx="12" cy="5.5" rx="7.5" ry="2.8"/><path d="M4.5 5.5v6.5c0 1.6 3.4 2.8 7.5 2.8s7.5-1.2 7.5-2.8V5.5M4.5 12v6.5c0 1.6 3.4 2.8 7.5 2.8s7.5-1.2 7.5-2.8V12"/>',
  sync: '<circle cx="6" cy="7" r="2.6"/><circle cx="18" cy="7" r="2.6"/><circle cx="12" cy="18" r="2.6"/><path d="M8.6 7h6.8M7.3 9.3l3.4 6.4M16.7 9.3l-3.4 6.4"/>',
  changes: '<path d="M4 6h16M4 12h10M4 18h13"/><circle cx="19" cy="12" r="1.6"/>',
  simulator: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/><path d="m10 8 4 2-4 2z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  trash: '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 12.5h10L18 7M9 7V4.5h6V7"/>',
  search: '<circle cx="11" cy="11" r="6"/><path d="m20 20-4.2-4.2"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  cross: '<path d="M6 6l12 12M18 6 6 18"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  power: '<path d="M12 3.5v8M7 6.3a7 7 0 1 0 10 0"/>',
  refresh: '<path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3M19.5 4.5v4h-4"/>',
  play: '<path d="M7 5v14l12-7z"/>',
  pause: '<path d="M8 5v14M16 5v14"/>',
  next: '<path d="M6 5v14l10-7zM18 5v14"/>',
  restart: '<path d="M4.5 12a7.5 7.5 0 1 0 2.2-5.3M4.5 4.5v4h4"/>',
};

function icon(name) {
  const span = document.createElement("span");
  span.style.display = "contents";
  span.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON_PATHS[name]}</svg>`;
  return span.firstChild;
}

function ago(ms) {
  if (!ms) return "never";
  const seconds = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (seconds < 3) return "just now";
  if (seconds < 60) return `${seconds} s ago`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  return new Date(ms).toLocaleDateString();
}

function hlcTime(hlc) { return Number(hlc.slice(0, 15)); }
// A clock timestamp as people read it: the time of day to the millisecond, then the counter
// that orders changes made in the same millisecond.
function hlcShort(hlc) {
  const date = new Date(hlcTime(hlc));
  const time = date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  return `${time}.${String(date.getMilliseconds()).padStart(3, "0")} #${Number(hlc.slice(16, 22))}`;
}

function displayValue(value) {
  if (value === null || value === undefined) return { text: "NULL", null: true };
  if (typeof value === "object" && "$blob" in value) return { text: `<blob ${value.$blob} bytes>`, null: true };
  const text = String(value);
  const firstLine = text.split("\n")[0];
  return { text: firstLine + (text.includes("\n") ? " …" : ""), null: false };
}

// ---- app state and API -----------------------------------------------------------------

const app = {
  simulator: null,      // the demo server's info, in simulator mode
  device: "A",          // which device the Data, Sync and Change log views inspect (simulator)
  node: null,           // /api/node of the inspected device
  tables: [],
  view: null,           // the mounted view: { refresh(), destroy() }
  sim: { nextStep: 0, results: [], busy: false, playing: false },
};

function base() {
  return app.simulator ? `/device/${app.device}` : "";
}

async function api(path, { method = "GET", body, device } = {}) {
  const prefix = device ? `/device/${device}` : base();
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.body = JSON.stringify(body);
    options.headers["Content-Type"] = "application/json";
  }
  const response = await fetch(prefix + path, options);
  let data = {};
  try { data = await response.json(); } catch (error) { data = {}; }
  if (!response.ok) throw Object.assign(new Error(data.error || `HTTP ${response.status}`), { status: response.status, data });
  return data;
}

// Who changed something: a small colored badge with the device's letter.
function letterFor(site, name) {
  if (app.simulator && app.simulator.sites[site]) return app.simulator.sites[site];
  return (name || site || "?").trim().charAt(0).toUpperCase();
}

function badgeClass(site) {
  if (app.simulator && app.simulator.sites[site]) return app.simulator.sites[site];
  if (app.node && site === app.node.site) return "A";
  // Other devices: a stable color per device.
  let total = 0;
  for (const character of site || "") total += character.charCodeAt(0);
  return ["B", "C"][total % 2];
}

function badge(site, name) {
  return h("span", { class: `badge ${badgeClass(site)}`, text: letterFor(site, name) });
}

// ---- tooltip -----------------------------------------------------------------------------

function showTip(event, html) {
  const tip = $("tip");
  tip.innerHTML = html;
  tip.hidden = false;
  const x = Math.min(event.clientX + 14, window.innerWidth - tip.offsetWidth - 10);
  const y = Math.min(event.clientY + 16, window.innerHeight - tip.offsetHeight - 10);
  tip.style.left = `${x}px`;
  tip.style.top = `${y}px`;
}
function hideTip() { $("tip").hidden = true; }
function escapeHTML(text) {
  return String(text ?? "").replace(/[&<>"]/g, (character) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[character]));
}

// ---- the shell: navigation, tables, this device -------------------------------------------

const VIEWS = [
  { id: "data", label: "Data", icon: "data" },
  { id: "sync", label: "Sync", icon: "sync" },
  { id: "changes", label: "Change log", icon: "changes" },
  { id: "simulator", label: "Simulator", icon: "simulator" },
];

function parseRoute() {
  const [view, table] = location.hash.replace(/^#/, "").split("/");
  const known = VIEWS.some((entry) => entry.id === view);
  return { view: known ? view : (app.simulator ? "simulator" : "data"), table: table ? decodeURIComponent(table) : null };
}

function renderNav(route) {
  const nav = $("nav");
  nav.replaceChildren();
  for (const entry of VIEWS) {
    const link = h("a", { href: `#${entry.id}`, class: route.view === entry.id ? "active" : null }, icon(entry.icon), entry.label);
    nav.append(link);
  }
}

function renderTableList(route) {
  const list = $("table-list");
  list.replaceChildren();
  for (const table of app.tables) {
    const active = route.view === "data" && (route.table || app.tables[0]?.name) === table.name;
    list.append(h("button", {
      class: active ? "active" : null, type: "button",
      onclick: () => { location.hash = `#data/${encodeURIComponent(table.name)}`; },
    }, table.name, h("span", { text: table.rows })));
  }
}

function renderDeviceCard() {
  const card = $("device-card");
  card.replaceChildren();
  const node = app.node;
  if (!node) return;
  const state = node.offline ? h("span", { class: "pill bad" }, h("i", { class: "dot" }), "Offline")
                             : h("span", { class: "pill ok" }, h("i", { class: "dot" }), "Online");
  card.append(
    h("div", { class: "row" }, badge(node.site, node.name), h("b", { text: node.name }), h("span", { style: "margin-left:auto" }, state)),
    h("small", { text: `site ${node.site}` }),
    h("small", { text: `${node.peers.length} other device${node.peers.length === 1 ? "" : "s"}, port ${node.port}` }),
  );
}

function renderCrumbs(route) {
  const crumbs = $("crumbs");
  crumbs.replaceChildren();
  const view = VIEWS.find((entry) => entry.id === route.view);
  if (route.view === "simulator") {
    crumbs.append(h("b", { text: "Simulator" }));
  } else {
    crumbs.append(app.node ? app.node.name : "This device", icon("chevron"), route.view === "data" ? view.label : h("b", { text: view.label }));
    if (route.view === "data") crumbs.append(icon("chevron"), h("b", { text: route.table || app.tables[0]?.name || "" }));
  }
  const actions = $("top-actions");
  actions.replaceChildren();
  if (app.simulator && route.view !== "simulator") {
    const switcher = h("div", { class: "switcher", role: "group", "aria-label": "Device to inspect" });
    for (const device of app.simulator.devices) {
      switcher.append(h("button", {
        type: "button", class: device.letter === app.device ? "active" : null,
        onclick: () => { app.device = device.letter; refreshShell().then(() => mount(parseRoute())); },
      }, h("span", { class: `badge ${device.letter}`, text: device.letter }), device.name));
    }
    actions.append(h("span", { class: "crumbs", text: "Inspect" }), switcher);
  }
  if (!app.simulator) actions.append(h("a", { href: "/", class: "btn quiet small" }, "Open the notes app"));
}

async function refreshShell() {
  try {
    const [node, tables] = await Promise.all([api("/api/node"), api("/api/tables")]);
    app.node = node;
    app.tables = tables.tables;
  } catch (error) {
    app.node = null;
  }
  const route = parseRoute();
  renderTableList(route);
  renderDeviceCard();
  renderCrumbs(route);
}

// ---- Data: the table browser ----------------------------------------------------------------

function DataView(page, tableName) {
  const state = { data: null, versions: {}, arrivedAt: {}, editing: null, filter: "", armed: null, first: true };
  const table = tableName || app.tables[0]?.name;
  const count = h("p");
  const addButton = h("button", { class: "btn primary", type: "button", onclick: addRow }, icon("plus"), "Add row");
  const search = h("input", { placeholder: "Filter rows", "aria-label": "Filter rows", oninput: () => { state.filter = search.value.toLowerCase(); render(); } });
  const grid = h("div", { class: "table-wrap" });

  page.append(
    h("div", { class: "page-head" },
      h("div", {}, h("h1", { class: "mono", style: "font-size:19px", text: table || "No tables" }), count),
      h("div", { class: "actions" }, addButton)),
    h("div", { class: "toolbar" },
      h("label", { class: "search" }, icon("search"), search),
      h("span", { class: "spacer" }),
      h("span", { class: "hint", text: "The badge in each cell is the device that changed it last. Double-click to edit." })),
    grid,
  );

  async function refresh() {
    if (!table) {
      grid.replaceChildren(h("div", { class: "empty-state" }, h("b", { text: "No synced tables yet" }), "Track a table with db.track(\"name\")."));
      return;
    }
    let data;
    try { data = await api(`/api/tables/${encodeURIComponent(table)}/rows`); } catch (error) { return; }
    // Which cells just changed on another device: flash them.
    for (const row of data.rows) {
      for (const [column, changed] of Object.entries(row.changed)) {
        const key = `${row.id}\u0000${column}`;
        const before = state.versions[key];
        if (!state.first && before !== changed.at + changed.by && !changed.here) state.arrivedAt[key] = Date.now();
        state.versions[key] = changed.at + changed.by;
      }
    }
    state.first = false;
    const changedData = !state.data || state.data.digest !== data.digest;
    state.data = data;
    if (changedData && !state.editing) render();
  }

  function render() {
    const data = state.data;
    if (!data) return;
    count.textContent = `${data.rows.length} row${data.rows.length === 1 ? "" : "s"}, synced with every device this one knows`;
    const head = h("tr", {}, h("th", {}, data.pk, h("small", { text: "key" })));
    for (const column of data.columns) head.append(h("th", { text: column }));
    head.append(h("th", { "aria-label": "Row actions" }));
    const body = h("tbody");
    let shown = 0;
    for (const row of data.rows) {
      const haystack = [row.id, ...Object.values(row.values).map((value) => displayValue(value).text)].join(" ").toLowerCase();
      if (state.filter && !haystack.includes(state.filter)) continue;
      shown += 1;
      const tr = h("tr", {}, h("td", { class: "key", title: row.id, text: row.id }));
      for (const column of data.columns) tr.append(cell(row, column));
      const removeButton = h("button", { class: "btn quiet small", type: "button", "aria-label": "Delete row", onclick: () => removeRow(row.id, removeButton) }, icon("trash"));
      if (state.armed === row.id) { removeButton.classList.add("danger", "armed"); removeButton.replaceChildren(icon("trash"), "Delete"); }
      tr.append(h("td", { class: "row-actions" }, removeButton));
      body.append(tr);
    }
    const tableElement = h("table", { class: "data" }, h("thead", {}, head), body);
    if (shown === 0) {
      grid.replaceChildren(tableElement, h("div", { class: "empty-state" },
        h("b", { text: state.filter ? "No rows match" : "No rows yet" }),
        state.filter ? "Try another filter." : "Add a row here, or from any device: it appears everywhere."));
    } else {
      grid.replaceChildren(tableElement);
    }
  }

  function cell(row, column) {
    const value = displayValue(row.values[column]);
    const changed = row.changed[column];
    const td = h("td", { class: `cell${value.null ? " null" : ""}`, tabindex: "0" });
    if (changed) td.append(h("span", { class: "who" }, badge(changed.by, changed.by_name)));
    td.append(value.text);
    const key = `${row.id}\u0000${column}`;
    const since = Date.now() - (state.arrivedAt[key] || 0);
    if (since < 2600) { td.classList.add("arrived"); td.style.animationDelay = `-${since}ms`; }
    td.addEventListener("mousemove", (event) => {
      if (state.editing) return;
      const where = changed ? (changed.here ? "on this device" : `on ${escapeHTML(changed.by_name)}`) : "";
      showTip(event, changed
        ? `<b>${escapeHTML(column)}</b> changed ${where}, ${ago(changed.at)}`
        : `<b>${escapeHTML(column)}</b> has no change logged yet`);
    });
    td.addEventListener("mouseleave", hideTip);
    td.addEventListener("dblclick", () => edit(td, row, column));
    td.addEventListener("keydown", (event) => { if (event.key === "Enter") edit(td, row, column); });
    return td;
  }

  function edit(td, row, column) {
    hideTip();
    const original = row.values[column];
    const input = h("input", { value: original === null || typeof original === "object" ? "" : String(original), "aria-label": `Edit ${column}` });
    state.editing = { row: row.id, column };
    td.replaceChildren(input);
    td.classList.add("editing");
    input.focus();
    input.select();
    let finished = false;
    async function finish(save) {
      if (finished) return;
      finished = true;
      state.editing = null;
      if (save && input.value !== (original ?? "")) {
        try { await api(`/api/tables/${encodeURIComponent(table)}/rows/${encodeURIComponent(row.id)}`, { method: "POST", body: { values: { [column]: input.value } } }); }
        catch (error) { alertInline(error.message); }
      }
      state.data = null;
      await refresh();
    }
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") finish(true);
      if (event.key === "Escape") finish(false);
    });
    input.addEventListener("blur", () => finish(true));
  }

  async function addRow() {
    const created = await api(`/api/tables/${encodeURIComponent(table)}/rows`, { method: "POST", body: { values: {} } });
    state.data = null;
    await refresh();
    const firstColumn = state.data.columns[0];
    const row = state.data.rows.find((entry) => entry.id === created.id);
    const td = [...grid.querySelectorAll("tbody tr")].find((tr) => tr.firstChild.textContent === created.id)?.children[1];
    if (row && td) edit(td, row, firstColumn);
  }

  async function removeRow(id) {
    if (state.armed !== id) {
      state.armed = id;  // ask twice instead of a browser dialog
      render();
      setTimeout(() => { if (state.armed === id) { state.armed = null; render(); } }, 3000);
      return;
    }
    state.armed = null;
    await api(`/api/tables/${encodeURIComponent(table)}/rows/${encodeURIComponent(id)}`, { method: "DELETE" });
    state.data = null;
    await refresh();
  }

  function alertInline(text) {
    count.textContent = text;
    count.style.color = "var(--bad)";
    setTimeout(() => { count.style.color = ""; }, 4000);
  }

  return { refresh, interval: 1000 };
}

// ---- topology drawing (Sync view and simulator) -----------------------------------------------

const SVG = "http://www.w3.org/2000/svg";
function svg(tag, attrs = {}) {
  const element = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
  return element;
}

const DEVICE_COLORS = { A: "#5b8cff", B: "#b08cff", C: "#36d3c3" };
const STATE_COLORS = { ok: "#3ecf8e", warn: "#f2b24c", bad: "#f26d6d", none: "#27375a" };

function drawTopology(root, nodes, links) {
  // The layers are made once: redrawing links and nodes must not cut short a packet in flight.
  if (!root.layers) {
    root.layers = { links: svg("g"), packets: svg("g"), nodes: svg("g") };
    root.append(root.layers.links, root.layers.packets, root.layers.nodes);
  }
  const linkLayer = root.layers.links;
  const packetLayer = root.layers.packets;
  const nodeLayer = root.layers.nodes;
  linkLayer.replaceChildren();
  nodeLayer.replaceChildren();
  const byId = {};
  for (const node of nodes) byId[node.id] = node;
  for (const link of links) {
    const a = byId[link.a];
    const b = byId[link.b];
    if (!a || !b) continue;
    linkLayer.append(svg("line", { class: `link ${link.up ? "up" : "down"}`, x1: a.x, y1: a.y, x2: b.x, y2: b.y }));
  }
  for (const node of nodes) {
    const group = svg("g");
    group.append(svg("circle", { class: "halo", cx: node.x, cy: node.y, r: node.r + 7, stroke: STATE_COLORS[node.state] || STATE_COLORS.none, "stroke-dasharray": node.offline ? "4 5" : "none" }));
    group.append(svg("circle", { cx: node.x, cy: node.y, r: node.r, fill: node.color }));
    const letter = svg("text", { class: "letter", x: node.x, y: node.y });
    letter.textContent = node.letter;
    const label = svg("text", { class: "node-label", x: node.x, y: node.y + node.r + 26 });
    label.textContent = node.label;
    const sub = svg("text", { class: `node-sub${node.offline ? " bad" : ""}`, x: node.x, y: node.y + node.r + 42 });
    sub.textContent = node.sub;
    group.append(letter, label, sub);
    nodeLayer.append(group);
  }
  return { byId, packetLayer };
}

// A packet of changes travelling from one device to another.
function animatePacket(layer, from, to, color, label) {
  const dot = svg("circle", { r: 6, fill: color, class: "packet", style: `color:${color}` });
  const text = svg("text", { class: "packet-label", fill: color });
  text.textContent = label;
  layer.append(dot, text);
  const started = performance.now();
  const duration = 900;
  function frame(now) {
    const progress = Math.min(1, (now - started) / duration);
    const eased = progress < 0.5 ? 2 * progress * progress : 1 - Math.pow(-2 * progress + 2, 2) / 2;
    const x = from.x + (to.x - from.x) * eased;
    const y = from.y + (to.y - from.y) * eased;
    dot.setAttribute("cx", x); dot.setAttribute("cy", y);
    text.setAttribute("x", x); text.setAttribute("y", y - 12);
    const fade = progress > 0.8 ? 1 - (progress - 0.8) / 0.2 : 1;
    dot.setAttribute("opacity", fade); text.setAttribute("opacity", fade);
    if (progress < 1) requestAnimationFrame(frame);
    else { dot.remove(); text.remove(); }
  }
  requestAnimationFrame(frame);
}

// ---- Sync: this device, its peers, what it has seen, activity -------------------------------

function SyncView(page) {
  const state = { lastEvent: 0, startedEvents: false };
  const title = h("h1");
  const subtitle = h("p");
  const offlineButton = h("button", { class: "btn", type: "button", onclick: toggleOffline }, icon("power"), "Go offline");
  const syncButton = h("button", { class: "btn", type: "button", onclick: () => api("/api/sync-now", { method: "POST", body: {} }) }, icon("refresh"), "Sync now");
  const stats = h("div", { class: "stats" });
  const topology = svg("svg", { class: "topology large", viewBox: "0 0 1000 270", role: "img", "aria-label": "This device and its peers" });
  const peersBody = h("tbody");
  const seenBody = h("tbody");
  const feed = h("ul", { class: "feed" }, h("li", { class: "empty", text: "Nothing yet. Edits and syncs show up here as they happen." }));

  page.append(
    h("div", { class: "page-head" }, h("div", {}, title, subtitle), h("div", { class: "actions" }, offlineButton, syncButton)),
    stats,
    h("div", { class: "grid-2" },
      h("section", { class: "panel" }, h("div", { class: "panel-head" }, h("h2", { text: "Network" }), h("p", { text: "This device in the middle; a green line is a working connection" })), h("div", { class: "panel-body" }, topology)),
      h("section", { class: "panel" }, h("div", { class: "panel-head" }, h("h2", { text: "Devices" })),
        h("table", { class: "list" }, h("thead", {}, h("tr", {}, h("th", { text: "Device" }), h("th", { text: "Connection" }), h("th", { text: "Last sync" }), h("th", { text: "Data" }))), peersBody))),
    h("div", { class: "grid-2" },
      h("section", { class: "panel" }, h("div", { class: "panel-head" }, h("h2", { text: "Has every change up to" }), h("p", { text: "Per device; syncs send only what's newer" })),
        h("table", { class: "list" }, h("thead", {}, h("tr", {}, h("th", { text: "From" }), h("th", { text: "Up to" }), h("th", { text: "Clock" }))), seenBody)),
      h("section", { class: "panel" }, h("div", { class: "panel-head" }, h("h2", { text: "Activity" })), feed)),
  );

  async function toggleOffline() {
    await api("/api/offline", { method: "POST", body: { offline: !app.node.offline } });
    await refreshShell();
    refresh();
  }

  async function refresh() {
    let node;
    try { node = await api("/api/node"); } catch (error) { return; }
    app.node = node;
    title.textContent = node.name;
    subtitle.textContent = `Site ${node.site}, port ${node.port}. Syncs with every device it knows every 2 s, and right after a change.`;
    offlineButton.replaceChildren(icon("power"), node.offline ? "Go online" : "Go offline");
    offlineButton.classList.toggle("offline", node.offline);
    syncButton.disabled = node.offline;

    let rows = 0;
    for (const count of Object.values(node.tables)) rows += count;
    stats.replaceChildren(
      stat("Rows", rows), stat("Log entries", node.log_entries), stat("Delete markers", node.tombstones),
      stat("Devices known", node.known_devices.length + 1), stat("Data fingerprint", node.digest.slice(0, 10), true),
    );

    // Network: this device in the middle, peers around it.
    const center = { id: node.site, x: 500, y: 100, r: 32, color: DEVICE_COLORS[badgeClass(node.site)], letter: letterFor(node.site, node.name), label: node.name, sub: node.offline ? "offline" : "this device", state: node.offline ? "bad" : "ok", offline: node.offline };
    const nodes = [center];
    const links = [];
    node.peers.forEach((peer, index) => {
      // Around a wide ellipse, starting on the left: two peers sit left and right.
      const angle = Math.PI + (index * 2 * Math.PI) / node.peers.length;
      const up = !node.offline && peer.state === "ok";
      nodes.push({ id: peer.site, x: 500 + 330 * Math.cos(angle), y: 100 + 70 * Math.sin(angle), r: 26, color: DEVICE_COLORS[badgeClass(peer.site)], letter: letterFor(peer.site, peer.name), label: peer.name, sub: peer.same_data ? "same data" : peerStateText(peer), state: peer.same_data ? "ok" : up ? "warn" : "bad", offline: !up });
      links.push({ a: node.site, b: peer.site, up });
    });
    drawTopology(topology, nodes, links);

    peersBody.replaceChildren();
    if (node.peers.length === 0) peersBody.append(h("tr", {}, h("td", { colspan: 4, class: "mono", text: "Looking for devices on this network…" })));
    for (const peer of node.peers) {
      const result = peer.last_result;
      peersBody.append(h("tr", {},
        h("td", {}, h("span", { style: "display:inline-flex;gap:8px;align-items:center" }, badge(peer.site, peer.name), h("b", { text: peer.name })), h("span", { class: "sub mono", text: peer.site })),
        h("td", {}, statePill(peer, node.offline), h("span", { class: "sub", text: `${peer.address}, found by ${peer.source}` })),
        h("td", {}, peer.last_sync ? ago(peer.last_sync * 1000) : "never", result ? h("span", { class: "sub", text: `got ${result.pulled_new}, sent ${result.pushed_new}, ${Math.round(result.elapsed_ms)} ms` }) : null),
        h("td", {}, peer.same_data ? h("span", { class: "pill ok" }, h("i", { class: "dot" }), "Same") : h("span", { class: "pill warn" }, h("i", { class: "dot" }), "Different")),
      ));
    }

    seenBody.replaceChildren();
    const names = { [node.site]: node.name };
    for (const peer of node.peers) names[peer.site] = peer.name;
    const seen = Object.entries(node.seen).sort((a, b) => b[1].localeCompare(a[1]));
    if (seen.length === 0) seenBody.append(h("tr", {}, h("td", { colspan: 3, class: "mono", text: "No changes yet" })));
    for (const [site, hlc] of seen) {
      seenBody.append(h("tr", {},
        h("td", {}, h("span", { style: "display:inline-flex;gap:8px;align-items:center" }, badge(site, names[site]), site === node.site ? `${node.name} (this one)` : names[site] || site.slice(0, 8))),
        h("td", { text: ago(hlcTime(hlc)) }),
        h("td", { class: "mono", title: hlc, text: hlcShort(hlc) })));
    }

    let events;
    try { events = await api(`/api/events?after=${state.lastEvent}`); } catch (error) { return; }
    for (const event of events.events) {
      state.lastEvent = Math.max(state.lastEvent, event.n);
      const [tone, text] = describeEvent(event, names);
      if (!text) continue;
      if (feed.firstChild && feed.firstChild.classList.contains("empty")) feed.replaceChildren();
      feed.prepend(h("li", {}, h("time", { text: new Date(event.time * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) }), h("i", { class: `icon ${tone}` }), h("span", { text })));
    }
  }

  return { refresh, interval: 1000 };
}

function stat(label, value, mono = false) {
  return h("div", { class: "stat" }, h("small", { text: label }), h("b", { class: mono ? "mono" : null, text: value }));
}

function peerStateText(peer) {
  return { ok: "connected", new: "connecting", offline: "offline", unreachable: "can't reach", refused: "refused" }[peer.state] || peer.state;
}

function statePill(peer, selfOffline) {
  if (selfOffline) return h("span", { class: "pill bad" }, h("i", { class: "dot" }), "Not syncing");
  const tone = { ok: "ok", new: "accent", offline: "bad", unreachable: "bad", refused: "bad" }[peer.state] || "";
  return h("span", { class: `pill ${tone}`, title: peer.last_error || null }, h("i", { class: "dot" }), peerStateText(peer).replace(/^./, (c) => c.toUpperCase()));
}

function describeEvent(event, names) {
  const peer = names[event.peer] || (event.peer ? event.peer.slice(0, 6) : "");
  const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
  switch (event.kind) {
    case "sync": {
      let text = `Synced with ${peer}: got ${event.got} new, sent ${event.sent} new (${event.ms} ms, ${event.bytes} bytes)`;
      if (event.dropped) text += `; ${plural(event.dropped, "edit")} to deleted rows dropped`;
      if (event.removed_own) text += `; ${plural(event.removed_own, "row")} changed here deleted there`;
      return ["ok", text];
    }
    case "push": {
      if (event.stale) return ["warn", `${peer} sent an old batch that arrived late; ignored`];
      let text = `${peer} sent ${plural(event.received, "change")}, ${event.new} new`;
      if (event.dropped) text += `; ${plural(event.dropped, "edit")} to deleted rows dropped`;
      if (event.cleaned) text += `; cleaned up ${plural(event.cleaned, "delete marker")} every device has`;
      return ["ok", text];
    }
    case "pull": return ["accent", `${peer} asked what it's missing: sent ${plural(event.sent, "change")}`];
    case "local": return ["accent", `You ${event.text}`];
    case "peer": return ["accent", `${peer}: ${event.text}`];
    case "offline": return ["warn", peer ? `${peer} is offline` : "This device went offline"];
    case "online": return ["ok", "This device is back online"];
    case "refused": return ["bad", event.error];
    case "error": return ["bad", peer ? `${peer}: ${event.text}` : event.text];
    default: return ["", event.text || ""];
  }
}

// ---- Change log -----------------------------------------------------------------------------

function ChangesView(page) {
  const state = { device: null, table: null, data: null };
  const subtitle = h("p");
  const chips = h("div", { class: "chips" });
  const body = h("tbody");
  page.append(
    h("div", { class: "page-head" }, h("div", {}, h("h1", { text: "Change log" }), subtitle)),
    h("div", { class: "toolbar" }, chips),
    h("div", { class: "panel" }, h("table", { class: "list" },
      h("thead", {}, h("tr", {}, ...["When", "Device", "Table", "Row", "Column", "Value", "Clock"].map((label) => h("th", { text: label })))),
      body)),
  );

  async function refresh() {
    let data;
    try { data = await api("/api/changes?limit=400"); } catch (error) { return; }
    state.data = data;
    render();
  }

  function render() {
    const data = state.data;
    subtitle.textContent = `${data.total} entries: one per cell, the newest change. A replaced value is dropped, so the log stays the size of the data.`;
    const devices = new Map();
    for (const entry of data.changes) devices.set(entry.by, entry.by_name);
    chips.replaceChildren(h("button", { class: `chip${state.device ? "" : " active"}`, type: "button", onclick: () => { state.device = null; render(); } }, "All devices"));
    for (const [site, name] of devices) {
      chips.append(h("button", { class: `chip${state.device === site ? " active" : ""}`, type: "button", onclick: () => { state.device = site; render(); } }, badge(site, name), name));
    }
    body.replaceChildren();
    let shown = 0;
    for (const entry of data.changes) {
      if (state.device && entry.by !== state.device) continue;
      if (shown >= 300) break;
      shown += 1;
      const value = displayValue(entry.value);
      body.append(h("tr", {},
        h("td", { text: ago(entry.at) }),
        h("td", {}, h("span", { style: "display:inline-flex;gap:8px;align-items:center" }, badge(entry.by, entry.by_name), entry.here ? `${entry.by_name} (here)` : entry.by_name)),
        h("td", { class: "mono", text: entry.table }),
        h("td", { class: "mono", title: entry.row, text: entry.row.length > 22 ? `…${entry.row.slice(-14)}` : entry.row }),
        h("td", {}, entry.deleted ? h("span", { class: "pill bad", text: "Row deleted" }) : h("span", { class: "mono", text: entry.column })),
        h("td", { class: "value", style: value.null ? "color:var(--text-3)" : null, text: entry.deleted ? "" : value.text }),
        h("td", { class: "mono", title: entry.hlc, text: hlcShort(entry.hlc) }),
      ));
    }
    if (shown === 0) body.append(h("tr", {}, h("td", { colspan: 7, class: "mono", text: "No changes yet" })));
  }

  return { refresh, interval: 1500 };
}

// ---- Simulator --------------------------------------------------------------------------------

const SIM_POSITIONS = { A: { x: 300, y: 58 }, B: { x: 700, y: 58 }, C: { x: 500, y: 166 } };

function SimulatorView(page) {
  if (!app.simulator) {
    page.append(
      h("div", { class: "page-head" }, h("div", {}, h("h1", { text: "Simulator" }), h("p", { text: "Three devices on this computer, a scripted scenario, and a check after every step." }))),
      h("div", { class: "callout" }, "Start it from a terminal with ", h("code", { text: "uv run meshlite demo" }), ". It runs three devices as separate processes, each with its own database file, and opens this Studio with the simulator."),
    );
    return { refresh() {}, interval: 0 };
  }
  const sim = app.sim;
  const info = app.simulator;
  const nextButton = h("button", { class: "btn primary", type: "button", onclick: runNext });
  const playButton = h("button", { class: "btn", type: "button", onclick: play });
  const restartButton = h("button", { class: "btn quiet", type: "button", onclick: restart }, icon("restart"), "Start over");
  const stepper = h("ol", { class: "stepper" });
  // The drawing area is cropped to the devices, so they fill the panel at any width.
  const topology = svg("svg", { class: "topology large", viewBox: "180 0 640 262", role: "img", "aria-label": "Laptops A, B and C and the links between them" });
  const verdict = h("span", { class: "pill" });
  const stepNo = h("p", { class: "step-no" });
  const stepTitle = h("h2");
  const stepText = h("p", { class: "text" });
  const checks = h("ul", { class: "checks" });
  const panes = {};
  const paneRow = h("div", { class: "devices-row" });
  const lastEvents = {};
  const lastVersions = {};
  const arrivedAt = {};
  let drawn = null;
  let firstNotes = {};

  page.append(
    h("div", { class: "page-head" },
      h("div", {}, h("h1", { text: "Simulator" }), h("p", { text: "Three laptops run on this computer as separate processes, each with its own SQLite file, syncing over HTTP. Each step acts through their APIs, the way a person would, and checks the result." })),
      h("div", { class: "actions" }, restartButton, playButton, nextButton)),
    h("div", { class: "sim-top" },
      h("section", { class: "panel" }, h("div", { class: "panel-head" }, h("h2", { text: "Scenario" })), stepper),
      h("section", { class: "panel stage" }, h("div", { class: "panel-head" }, h("h2", { text: "Network" }), h("span", { class: "spacer" }), verdict), topology,
        h("div", { class: "legend" }, h("span", {}, h("i"), "Connected"), h("span", {}, h("i", { class: "down" }), "No connection"), h("span", { text: "Moving dots: changes being synced" }))),
      h("section", { class: "panel step-card" }, h("div", { class: "panel-body" }, stepNo, stepTitle, stepText, checks))),
    paneRow,
  );

  for (const device of info.devices) {
    const stateTag = h("span", { class: "pill" });
    const dataTag = h("span", { class: "pill data-tag" });
    const list = h("div", { class: "notes" });
    const pane = h("section", { class: "panel pane" },
      h("div", { class: "panel-head" }, h("span", { class: `badge ${device.letter}`, text: device.letter }), h("b", { text: device.name }), h("span", { class: "spacer" }), dataTag, stateTag),
      list);
    panes[device.letter] = { pane, stateTag, dataTag, list };
    paneRow.append(pane);
    lastEvents[device.letter] = null;
  }

  function renderStepper() {
    stepper.replaceChildren();
    info.steps.forEach((step, index) => {
      const result = sim.results[index];
      let className = "";
      if (result) className = result.checks.every((check) => check.ok) ? "done" : "failed";
      if (index === sim.nextStep && !result) className = sim.busy ? "current" : "";
      if (sim.busy && index === sim.nextStep) className = "current";
      const mark = result ? (className === "failed" ? icon("cross") : icon("check")) : String(index + 1);
      const num = h("span", { class: "num" }, mark);
      if (result) num.querySelector("svg").setAttribute("style", "width:12px;height:12px");
      stepper.append(h("li", { class: className }, num, h("span", { text: step.title })));
    });
  }

  function renderStepCard(index, result) {
    checks.replaceChildren();
    if (index < 0) {
      stepNo.textContent = `${info.steps.length} steps`;
      stepTitle.textContent = "Scenario not started";
      stepText.textContent = "Start runs the first step. Next step (or Space) runs one step at a time; Play runs all steps in sequence.";
      return;
    }
    const step = info.steps[index];
    stepNo.textContent = `Step ${index + 1} of ${info.steps.length}`;
    stepTitle.textContent = step.title;
    stepText.textContent = step.text;
    if (!result) {
      checks.append(h("li", { class: "running" }, h("span", { text: "…" }), h("span", { text: "Running" })));
      return;
    }
    result.checks.forEach((check, position) => {
      const item = h("li", { class: check.ok ? "ok" : "bad", style: `animation-delay:${position * 120}ms` }, icon(check.ok ? "check" : "cross"), h("span", {}, check.text, check.detail ? h("small", { text: check.detail }) : null));
      checks.append(item);
    });
  }

  function renderButtons() {
    const done = sim.nextStep >= info.steps.length;
    nextButton.replaceChildren(icon("next"), sim.nextStep === 0 ? "Start" : done ? "Done" : "Next step");
    nextButton.disabled = sim.busy || done || sim.playing;
    playButton.replaceChildren(icon(sim.playing ? "pause" : "play"), sim.playing ? "Pause" : "Play");
    playButton.disabled = done && !sim.playing;
    restartButton.disabled = sim.busy;
  }

  async function runNext() {
    if (sim.busy || sim.nextStep >= info.steps.length) return;
    sim.busy = true;
    const index = sim.nextStep;
    renderButtons(); renderStepper(); renderStepCard(index, null);
    await new Promise((resolve) => setTimeout(resolve, 900));  // a beat to read the title
    const result = await fetch(`/demo/step/${index}`, { method: "POST", body: "{}" }).then((response) => response.json());
    sim.results[index] = result;
    sim.nextStep = index + 1;
    sim.busy = false;
    renderStepCard(index, result); renderStepper(); renderButtons();
  }

  async function play() {
    if (sim.playing) { sim.playing = false; renderButtons(); return; }
    sim.playing = true;
    renderButtons();
    while (sim.playing && sim.nextStep < info.steps.length) {
      await runNext();
      if (sim.nextStep < info.steps.length) await new Promise((resolve) => setTimeout(resolve, 5000));
    }
    sim.playing = false;
    renderButtons();
  }

  async function restart() {
    sim.playing = false;
    sim.busy = true;
    renderButtons();
    stepTitle.textContent = "Starting three fresh devices…";
    stepText.textContent = "Each gets a new, empty database.";
    checks.replaceChildren();
    app.simulator = await fetch("/demo/reset", { method: "POST", body: "{}" }).then((response) => response.json());
    Object.assign(sim, { nextStep: 0, results: [], busy: false, playing: false });
    mount(parseRoute());
  }

  // Network, panes and packets
  async function refresh() {
    let status;
    try { status = await fetch("/demo/status").then((response) => response.json()); } catch (error) { return; }
    const byLetter = {};
    const groupSize = {};
    for (const device of status.devices) {
      byLetter[device.letter] = device;
      groupSize[device.digest] = (groupSize[device.digest] || 0) + 1;
    }
    const largestGroup = Math.max(...Object.values(groupSize));
    const nodes = [];
    for (const device of info.devices) {
      const now = byLetter[device.letter] || {};
      const same = [];
      for (const other of info.devices) {
        if (other.letter !== device.letter && byLetter[other.letter]?.digest === now.digest) same.push(other.letter);
      }
      const allSame = same.length === info.devices.length - 1;
      const dataText = allSame ? "same data" : same.length ? `same as ${same.join(", ")}` : "different data";
      const position = SIM_POSITIONS[device.letter];
      // The version most devices have reads as normal; a device that differs stands out.
      const inMainGroup = groupSize[now.digest] === largestGroup && largestGroup > 1;
      const tone = allSame ? "ok" : inMainGroup ? "ok" : "warn";
      nodes.push({ id: device.letter, x: position.x, y: position.y, r: 32, color: DEVICE_COLORS[device.letter], letter: device.letter, label: device.name, sub: now.offline ? `offline, ${dataText}` : dataText, state: now.offline ? "bad" : tone, offline: now.offline });
      const pane = panes[device.letter];
      pane.pane.classList.toggle("offline", Boolean(now.offline));
      pane.stateTag.className = `pill ${now.offline ? "bad" : "ok"}`;
      pane.stateTag.replaceChildren(h("i", { class: "dot" }), now.offline ? "Offline" : "Online");
      pane.dataTag.className = `pill data-tag ${tone}`;
      pane.dataTag.textContent = allSame ? "Same data" : `data ${(now.digest || "").slice(0, 6)}`;
      pane.dataTag.title = `Fingerprint of this device's data: ${now.digest}`;
    }
    const links = [];
    for (const [a, b] of [["A", "B"], ["A", "C"], ["B", "C"]]) {
      links.push({ a, b, up: !byLetter[a]?.offline && !byLetter[b]?.offline });
    }
    drawn = drawTopology(topology, nodes, links);
    const digests = new Set(status.devices.map((device) => device.digest));
    verdict.className = digests.size === 1 ? "pill ok" : "pill warn";
    verdict.replaceChildren(h("i", { class: "dot" }), digests.size === 1 ? "All three identical" : "Data differs");

    for (const device of info.devices) {
      refreshPane(device.letter);
      refreshPackets(device.letter);
    }
  }

  async function refreshPane(letter) {
    let data;
    try { data = await api("/api/tables/notes/rows", { device: letter }); } catch (error) { return; }
    const pane = panes[letter];
    pane.list.replaceChildren();
    if (data.rows.length === 0) pane.list.append(h("p", { class: "none", text: "No notes yet" }));
    const rows = [...data.rows].sort((a, b) => newest(b) - newest(a));
    for (const row of rows) {
      const card = h("article", { class: "note-card" });
      for (const column of ["title", "body"]) {
        const changed = row.changed[column];
        const key = `${letter}\u0000${row.id}\u0000${column}`;
        const version = changed ? changed.at + changed.by : "";
        if (firstNotes[letter] && lastVersions[key] !== version && changed && !changed.here) arrivedAt[key] = Date.now();
        lastVersions[key] = version;
        const field = h("div", { class: "field" },
          changed ? badge(changed.by, changed.by_name) : h("span"),
          h("div", { class: column, text: row.values[column] ?? "" }));
        const since = Date.now() - (arrivedAt[key] || 0);
        if (since < 2600) { field.classList.add("arrived"); field.style.animationDelay = `-${since}ms`; }
        field.addEventListener("mousemove", (event) => {
          if (!changed) return;
          showTip(event, `<b>${column}</b> last changed on ${escapeHTML(changed.by_name)}, ${ago(changed.at)}`);
        });
        field.addEventListener("mouseleave", hideTip);
        card.append(field);
      }
      pane.list.append(card);
    }
    firstNotes[letter] = true;
  }

  function newest(row) {
    let latest = 0;
    for (const changed of Object.values(row.changed)) latest = Math.max(latest, changed.at || 0);
    return latest;
  }

  async function refreshPackets(letter) {
    let events;
    const first = lastEvents[letter] === null;  // the first fetch is history, not news
    try { events = await api(`/api/events?after=${lastEvents[letter] ?? 0}`, { device: letter }); } catch (error) { return; }
    for (const event of events.events) {
      lastEvents[letter] = Math.max(lastEvents[letter] ?? 0, event.n);
      if (first || event.kind !== "sync" || !drawn) continue;
      const peer = info.sites[event.peer];
      if (!peer) continue;
      const here = drawn.byId[letter];
      const there = drawn.byId[peer];
      if (event.got > 0) animatePacket(drawn.packetLayer, there, here, DEVICE_COLORS[peer], `+${event.got}`);
      if (event.sent > 0) animatePacket(drawn.packetLayer, here, there, DEVICE_COLORS[letter], `+${event.sent}`);
    }
  }

  renderStepper();
  if (sim.nextStep > 0) renderStepCard(sim.nextStep - 1, sim.results[sim.nextStep - 1]);
  else renderStepCard(-1);
  renderButtons();
  const keyHandler = (event) => {
    if ((event.key === " " || event.key === "ArrowRight") && (event.target === document.body || event.target.tagName === "BUTTON")) {
      event.preventDefault();
      runNext();
    }
  };
  document.addEventListener("keydown", keyHandler);
  return { refresh, interval: 300, destroy: () => document.removeEventListener("keydown", keyHandler) };
}

// ---- mounting views and the refresh loop ------------------------------------------------------

let refreshTimer = null;

function mount(route) {
  if (app.view && app.view.destroy) app.view.destroy();
  clearTimeout(refreshTimer);
  hideTip();
  renderNav(route);
  renderCrumbs(route);
  renderTableList(route);
  const page = $("page");
  page.replaceChildren();
  const views = { data: () => DataView(page, route.table), sync: () => SyncView(page), changes: () => ChangesView(page), simulator: () => SimulatorView(page) };
  const view = views[route.view]();
  app.view = view;
  const loop = async () => {
    if (app.view !== view) return;
    await view.refresh();
    if (view.interval) refreshTimer = setTimeout(loop, view.interval);
  };
  loop();
}

async function start() {
  try {
    const response = await fetch("/demo/info");
    if (response.ok) {
      app.simulator = await response.json();
      app.sim.nextStep = app.simulator.next_step || 0;
      app.sim.results = app.simulator.results || [];
    }
  } catch (error) { /* a plain device, not the simulator */ }
  await refreshShell();
  mount(parseRoute());
  window.addEventListener("hashchange", () => mount(parseRoute()));
  setInterval(refreshShell, 2000);
}
start();
