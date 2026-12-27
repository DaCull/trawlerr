// trawlerr web UI. Plain JavaScript, no build step. Everything shown comes from
// trawlerr's own /api/v1; text from the API (track names come from Soulseek and
// MusicBrainz) is only ever inserted as text, never as HTML.

const $app = document.getElementById("app");
const $toasts = document.getElementById("toasts");

// -- small helpers ---------------------------------------------------------------
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === "class") el.className = v;
    else if (k === "width") el.style.width = v; // CSSOM, allowed by the page's CSP
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

const SVG = "http://www.w3.org/2000/svg";
function icon(d) {
  const s = document.createElementNS(SVG, "svg");
  for (const [k, v] of Object.entries({ width: 18, height: 18, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 2, "aria-hidden": "true" })) s.setAttribute(k, v);
  for (const part of d) {
    const [tag, attrs] = part;
    const el = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
    s.append(el);
  }
  return s;
}
const ICONS = {
  activity: [["path", { d: "M3 12h4l3 8 4-16 3 8h4" }]],
  wanted: [["path", { d: "M12 3v12M7 10l5 5 5-5M4 21h16" }]],
  library: [["circle", { cx: 12, cy: 12, r: 9 }], ["circle", { cx: 12, cy: 12, r: 3 }]],
  settings: [["circle", { cx: 12, cy: 12, r: 3 }], ["path", { d: "M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M4.9 19.1 7 17M17 7l2.1-2.1" }]],
  system: [["rect", { x: 3, y: 4, width: 18, height: 12, rx: 2 }], ["path", { d: "M8 20h8" }]],
};

function toast(text, bad = false) {
  const t = h("div", { class: bad ? "toast bad" : "toast" }, text);
  $toasts.append(t);
  setTimeout(() => t.remove(), 5000);
}

function clock(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000), now = new Date();
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === now.toDateString() ? time : `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
}
function span(seconds) {
  if (seconds >= 3600 && seconds % 3600 === 0) return `${seconds / 3600} h`;
  if (seconds >= 60) return `${Math.round(seconds / 60)} min`;
  return `${seconds} s`;
}

class Unauthorized extends Error {}

async function api(path, { method = "GET", body } = {}) {
  const res = await fetch(path, {
    method,
    credentials: "same-origin",
    headers: { "X-Trawlerr-Request": "1", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) throw new Unauthorized(data.error || "not signed in");
  if (!res.ok) throw new Error(data.error || `${res.status} ${res.statusText}`);
  return data;
}

// -- the shell -----------------------------------------------------------------------
const NAV = [
  { key: "activity", title: "Activity", items: [["queue", "Queue"], ["history", "History"]] },
  { key: "wanted", title: "Wanted", items: [["review", "Review"], ["albums", "Albums"]] },
  { key: "library", title: "Library", items: [["loose", "Loose Tracks"], ["cleanup", "Cleanup"], ["blocks", "Blocks"]] },
  { key: "settings", title: "Settings", items: [["general", "General"], ["lifecycle", "Lifecycle"], ["gate", "Gate"], ["security", "Security"]] },
  { key: "system", title: "System", items: [["status", "Status"]] },
];
const PAGES = { queue: pageQueue, history: pageHistory, status: pageStatus, albums: pageAlbums, review: pageReview, cleanup: pageCleanup, loose: pageLoose, blocks: pageBlocks, general: pageGeneral, lifecycle: pageLifecycle, gate: pageGate, security: pageSecurity };
let me = null;
let badges = {};
let timer = null;

function route() {
  const [section, page] = (location.hash.replace(/^#\/?/, "") || "activity/queue").split("/");
  return { section, page: page || NAV.find((n) => n.key === section)?.items[0][0] || "queue" };
}

function sidebar(current) {
  const counts = { queue: badges.queue, review: badges.review, albums: badges.albums };
  const warnings = { review: true, albums: true };
  const nav = h("nav", { class: "side", "aria-label": "Main" });
  for (const sec of NAV) {
    const open = sec.key === current.section;
    const total = open ? 0 : sec.items.reduce((n, [k]) => n + (warnings[k] ? counts[k] || 0 : 0), 0);
    nav.append(
      h("a", { href: `#/${sec.key}/${sec.items[0][0]}`, class: open ? "open" : "" }, icon(ICONS[sec.key]), sec.title, total ? h("span", { class: "badge warn" }, total) : null),
    );
    if (open) {
      nav.append(
        h("div", { class: "sub" }, sec.items.map(([k, title]) =>
          h("a", { href: `#/${sec.key}/${k}`, "aria-current": k === current.page ? "page" : null }, title,
            counts[k] ? h("span", { class: warnings[k] ? "badge warn" : "badge" }, counts[k]) : null))),
      );
    }
  }
  return nav;
}

function shell(current, content) {
  const top = h("header", { class: "top" },
    h("a", { class: "brand", href: "#/activity/queue" }, h("img", { src: "/web/logo.svg", alt: "" }), "trawlerr"),
    h("div", { class: "spacer" }),
    h("button", { class: "btn primary", onclick: addNew }, "+ Add New"),
    me && me.how === "session" ? h("button", { class: "btn", onclick: signOut }, `Sign out ${me.username || ""}`.trim()) : null);
  return [top, h("div", { class: "body" }, sidebar(current), h("main", {}, content))];
}

let drawing = 0;
async function render() {
  clearTimeout(timer);
  const current = route();
  const mine = ++drawing; // a slow page mustn't replace the one opened after it
  const make = PAGES[current.page] || pageSoon;
  try {
    badges = await api("/api/v1/ui/badges").catch((e) => { if (e instanceof Unauthorized) throw e; return badges; });
    const content = await make(current);
    if (mine !== drawing) return;
    $app.replaceChildren(...shell(current, content));
  } catch (e) {
    if (mine !== drawing) return;
    if (e instanceof Unauthorized) return signIn();
    $app.replaceChildren(...shell(current, h("div", { class: "soon" }, h("p", { class: "err" }, `Couldn't load this page: ${e.message}`))));
  }
  const again = { queue: 5000, status: 30000, review: 30000 }[current.page];
  if (again && !document.hidden) timer = setTimeout(refresh, again);
}
// The timed refresh waits while something is open: redrawing would close it.
function refresh() {
  if (document.querySelector("dialog[open], details[open]")) timer = setTimeout(refresh, 5000);
  else render();
}

function head(title, lede, ...tools) {
  return h("div", { class: "head" }, h("h1", {}, title), lede ? h("span", { class: "lede" }, lede) : null, h("div", { class: "tools" }, tools));
}

// -- tables: click a heading to sort --------------------------------------------------------
// A column is [title, width, options]. Options: `first: "desc"` starts with the newest or
// largest; `also: [[title, key, first]]` adds a second way to sort the same column. A cell sorts by
// its text unless sortable() gave it a value; empty values always come last.
const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
const SORT_KEY = "trawlerr.sort";
let sorts = {};
try { sorts = JSON.parse(localStorage.getItem(SORT_KEY)) || {}; } catch { /* not allowed or not readable: start fresh */ }

function sortable(td, value, also = {}) {
  td.sortValues = { "": value, ...also };
  return td;
}
const byArtist = (name) => ({ artist: (name || "").replace(/^the\s+/i, "") });
function sortValue(tr, col, key) {
  const td = tr.children[col];
  const v = td?.sortValues && key in td.sortValues ? td.sortValues[key] : td?.textContent.trim();
  return v === undefined || v === null || v === "" || v === "—" || v === "?" ? null : v;
}
function sortRows(rows, col, key, dir) {
  const keyed = rows.map((tr) => [sortValue(tr, col, key), tr]);
  const sign = dir === "desc" ? -1 : 1;
  keyed.sort(([a], [b]) => {
    if (a === null || b === null) return (a === null) - (b === null);
    return sign * (typeof a === "number" && typeof b === "number" ? a - b : collator.compare(String(a), String(b)));
  });
  return keyed.map(([, tr]) => tr);
}

// `id` names the table, so its order is remembered; `pick` adds a column of tick boxes;
// `limit` shows that many rows, counted after sorting.
function table(cols, rows, empty, { id = null, pick = false, limit = Infinity } = {}) {
  const body = h("tbody"), tbl = h("table", { class: "t" }), shift = pick ? 1 : 0;
  const heads = cols.map(([title, width, opts = {}], i) => {
    const ways = id && title && opts.sort !== false ? [[title, "", opts.first], ...(opts.also || [])] : [];
    const buttons = ways.map(([label, key, start]) => {
      const btn = h("button", { class: "sort", type: "button", title: `Sort by ${label.toLowerCase()}` }, label, h("span", { class: "arrow", "aria-hidden": "true" }));
      btn.addEventListener("click", () => {
        const first = start || "asc", other = first === "asc" ? "desc" : "asc";
        const now = sorts[id], same = now && now.col === title && now.key === key;
        // first one way, then the other, then back to the page's own order
        if (!same) sorts[id] = { col: title, key, dir: first };
        else if (now.dir === first) sorts[id] = { col: title, key, dir: other };
        else delete sorts[id];
        try { localStorage.setItem(SORT_KEY, JSON.stringify(sorts)); } catch { /* it lasts until the page closes */ }
        draw();
      });
      return { btn, key, title, col: i + shift };
    });
    return { th: h("th", { scope: "col", width }, buttons.length ? buttons.map((b) => b.btn) : title), buttons };
  });
  function draw() {
    const now = id && sorts[id];
    let shown = rows;
    for (const { th, buttons } of heads) {
      th.removeAttribute("aria-sort");
      for (const { btn, key, title, col } of buttons) {
        const on = now && now.col === title && now.key === key;
        btn.lastChild.textContent = on ? (now.dir === "asc" ? "▲" : "▼") : "";
        btn.classList.toggle("on", Boolean(on));
        if (on) {
          th.setAttribute("aria-sort", now.dir === "asc" ? "ascending" : "descending");
          shown = sortRows(rows, col, key, now.dir);
        }
      }
    }
    body.replaceChildren(...(rows.length ? shown.slice(0, limit) : [h("tr", {}, h("td", { class: "empty", colspan: cols.length + shift }, empty))]));
  }
  tbl.append(h("thead", {}, h("tr", {}, pick ? h("th", { class: "pick", scope: "col" }, pick === "none" ? null : checkAll(tbl)) : null, heads.map((x) => x.th))), body);
  draw();
  const box = h("div", { class: "box" }, tbl);
  box.addRows = (more) => { rows = [...rows, ...more]; draw(); };
  return box;
}
const ARTIST = { also: [["Artist", "artist"]] };

// -- tracks ------------------------------------------------------------------------------
const STATES = {
  queued: ["Queued", "info"], working: ["Working", "info"], awaiting_review: ["Awaiting your review", "warn"],
  waiting_for_uploader: ["Waiting for uploader", "info"], fetched: ["Fetched", "ok"], in_library: ["Already in the library", "ok"],
  not_found: ["Not found", "bad"], failed: ["Failed", "bad"], expired: ["Review expired", "warn"], cancelled: ["Cancelled", "off"], blocked: ["Blocked", "bad"],
};

function trackCell(t) {
  const r = t.request || {}, rec = t.recording || {};
  const title = r.title || rec.title || r.mbid || r.isrc || "?";
  const artist = r.artist || rec.artist || "";
  return h("div", { class: "two" }, h("span", { class: "main" }, title), h("span", { class: "sub" }, [artist, rec.album].filter(Boolean).join(" · ")));
}
function stateCell(t) {
  const [label, tone] = STATES[t.state] || [t.state, "off"];
  const detail = t.state === "waiting_for_uploader" && t.waiting_until ? `${t.progress || ""} · waits until ${clock(t.waiting_until)}` : t.progress || t.reason;
  return h("div", { class: "two" }, h("span", { class: `state ${tone}` }, label), detail ? h("span", { class: "sub" }, detail) : null);
}
function sourceCell(t) {
  const s = t.source;
  return s ? h("span", { class: "dim" }, `${s.format || ""} from ${s.user || "?"}`) : h("span", { class: "dim" }, "—");
}
function whoCell(t) {
  return h("div", { class: "two" }, h("span", {}, t.client || "?"), t.user ? h("span", { class: "sub" }, `for ${t.user}`) : null);
}

function trackTd(t) {
  const r = t.request || {}, rec = t.recording || {};
  return sortable(h("td", {}, trackCell(t)), r.title || rec.title || r.mbid || r.isrc, byArtist(r.artist || rec.artist));
}

async function cancel(t) {
  try {
    await api(`/api/v1/requests/${t.job}/tracks/${t.n}`, { method: "POST", body: { action: "cancel" } });
    toast("Cancelled");
    render();
  } catch (e) { toast(`Not cancelled: ${e.message}`, true); }
}

async function pageQueue() {
  const { tracks } = await api("/api/v1/queue");
  const rows = tracks.map((t) => h("tr", {},
    trackTd(t), h("td", {}, stateCell(t)), h("td", {}, sourceCell(t)), h("td", {}, whoCell(t)),
    h("td", {}, t.state === "awaiting_review" ? h("a", { class: "btn small primary", href: "#/wanted/review" }, "Review")
      : t.state === "waiting_for_uploader" ? h("button", { class: "btn small", onclick: () => cancel(t) }, "Cancel") : null)));
  return [
    head("Queue", "Tracks trawlerr is working on, or waiting for someone", h("button", { class: "btn", onclick: render }, "Refresh")),
    table([["Track", "32%", ARTIST], ["Status", "32%"], ["Source", "14%"], ["Requested by", "14%"], ["", "8%"]], rows, "Nothing in the queue.", { id: "queue" }),
    h("p", { class: "note" }, "Tracks waiting for an uploader or for your review don't hold up other downloads. Refreshes every 5 seconds."),
  ];
}

const HISTORY_FILTERS = [["", "Everything"], ["fetched", "Fetched"], ["in_library", "Already in the library"], ["missed", "Not found or failed"], ["blocked", "Blocked"]];
let historyFilter = "";
async function pageHistory() {
  const box = table([["When", "10%", { first: "desc" }], ["Track", "28%", ARTIST], ["Result", "32%"], ["Source", "16%"], ["Requested by", "14%"]], [], "Nothing here yet.", { id: "history" });
  const more = h("button", { class: "btn" }, "Load more");
  let before = null;
  const keep = (t) => !historyFilter || t.state === historyFilter || (historyFilter === "missed" && ["not_found", "failed", "expired"].includes(t.state));
  async function load() {
    const { tracks } = await api(`/api/v1/history?limit=100${before ? `&before=${encodeURIComponent(before)}` : ""}`);
    box.addRows(tracks.filter(keep).map((t) => h("tr", {}, sortable(h("td", {}, h("span", { class: "dim" }, clock(t.updated))), t.updated), trackTd(t),
      h("td", {}, stateCell(t)), h("td", {}, sourceCell(t)), h("td", {}, whoCell(t)))));
    if (tracks.length) before = tracks[tracks.length - 1].cursor;
    more.disabled = tracks.length < 100;
  }
  more.addEventListener("click", () => load().catch((e) => toast(e.message, true)));
  await load();
  const filter = h("select", { class: "btn", "aria-label": "Show", onchange: (e) => { historyFilter = e.target.value; render(); } },
    HISTORY_FILTERS.map(([v, label]) => h("option", { value: v, selected: v === historyFilter }, `Show: ${label}`)));
  return [
    head("History", "Every finished track, newest first", filter),
    box,
    h("div", { class: "under" }, more, h("span", { class: "note" }, "Sorting covers the tracks loaded so far.")),
  ];
}

// -- system ---------------------------------------------------------------------------------
async function runTask(name) {
  try { await api(`/api/v1/system/tasks/${name}`, { method: "POST" }); toast("Started"); setTimeout(render, 1500); }
  catch (e) { toast(e.message, true); }
}

let tried = null; // read again after ten minutes: it looks at every fetched file
async function triedSongs() {
  if (!tried || Date.now() - tried.at > 600000) tried = { at: Date.now(), n: await api("/api/v1/system/tried") };
  return tried.n;
}
async function bugReport() {
  let text;
  try { text = (await api("/api/v1/system/report")).text; } catch (e) { return toast(e.message, true); }
  const area = h("textarea", { class: "report", readonly: true, rows: 18, "aria-label": "The report" });
  area.value = text;
  const copy = h("button", { class: "btn primary", type: "button", onclick: async () => {
    try { await navigator.clipboard.writeText(text); } catch { area.select(); document.execCommand("copy"); } // no clipboard over plain HTTP
    copy.textContent = "Copied";
  } }, "Copy");
  const dlg = h("dialog", { class: "wide" }, h("form", { method: "dialog" }, h("h2", {}, "Bug report"),
    h("p", { class: "note" }, "Paste this into an issue on GitHub, with what you did and what happened. It names no songs, people, files or addresses, but have a look before you post it."),
    area, h("div", { class: "actions" }, copy, h("a", { class: "btn", href: "https://github.com/DaCull/trawlerr/issues/new/choose", rel: "noreferrer", target: "_blank" }, "Open an issue"), h("button", { class: "btn", value: "no" }, "Close"))));
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
}
async function pageStatus() {
  const [s, n] = await Promise.all([api("/api/v1/system/status"), triedSongs()]);
  const tone = { ok: ["OK", "ok"], warn: ["Warning", "warn"], error: ["Not answering", "bad"], off: ["Off", "off"] };
  const health = s.health.map((c) => h("tr", {}, h("th", { scope: "row" }, c.name),
    h("td", {}, h("span", { class: `state dot ${(tone[c.state] || tone.off)[1]}` }, (tone[c.state] || tone.off)[0])), h("td", {}, h("span", { class: "dim" }, c.detail))));
  const tasks = s.tasks.map((t) => h("tr", {}, h("th", { scope: "row" }, t.title), sortable(h("td", {}, span(t.every_s)), t.every_s), sortable(h("td", {}, t.running ? "running now" : clock(t.last)), t.last),
    sortable(h("td", {}, t.enabled ? clock(t.next) : "off"), t.enabled ? t.next : null), h("td", {}, h("button", { class: "btn small", disabled: !t.enabled || t.running, onclick: () => runTask(t.name) }, "Run now"))));
  const a = s.about;
  return [
    head("Status", null, h("button", { class: "btn", onclick: bugReport }, "Bug report"), h("button", { class: "btn", onclick: render }, "Check again")),
    h("h2", {}, "Songs tried, albums earned"),
    n.songs ? h("div", { class: "strip" },
      h("span", {}, h("span", { class: "k" }, "Songs tried"), `${n.songs.toLocaleString()}, ${n.songs_30_days.toLocaleString()} in the last 30 days`),
      h("span", {}, h("span", { class: "k" }, "From"), `${n.albums_of_songs.toLocaleString()} album${n.albums_of_songs === 1 ? "" : "s"}`),
      h("span", {}, h("span", { class: "k" }, "Albums that came whole"), n.albums_got.toLocaleString() + (n.albums_bytes ? ` (${gb(n.albums_bytes)})` : "")),
      h("span", {}, h("span", { class: "k" }, "Fetched songs here now"), n.kept.toLocaleString() + (n.kept_bytes ? ` (${gb(n.kept_bytes)})` : "")))
      : h("p", { class: "note" }, "No songs fetched yet."),
    h("h2", {}, "Health"),
    table([["Service", "18%"], ["State", "14%"], ["Details", "68%"]], health, "", { id: "health" }),
    h("h2", {}, "Background tasks"),
    table([["Task", "34%"], ["Every", "14%"], ["Last run", "18%", { first: "desc" }], ["Next run", "18%"], ["", "16%"]], tasks, "", { id: "tasks" }),
    h("h2", {}, "About"),
    h("div", { class: "strip" },
      h("span", {}, h("span", { class: "k" }, "Version"), a.version),
      h("span", {}, h("span", { class: "k" }, "Admin"), a.admin || "?"),
      h("span", {}, h("span", { class: "k" }, "Users"), (a.users || []).join(", ") || "?"),
      h("span", {}, h("span", { class: "k" }, "Source"), h("a", { href: a.source, rel: "noreferrer", target: "_blank" }, "github.com/DaCull/trawlerr")),
      h("span", {}, h("span", { class: "k" }, "License"), a.license || "AGPL-3.0-or-later")),
  ];
}

// -- shared bits for phase 2 ---------------------------------------------------------------
function mmss(s) {
  if (s === null || s === undefined) return "?";
  s = Math.round(s);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}
function left(ts) {
  const s = Math.round(ts - Date.now() / 1000);
  if (s <= 0) return "now";
  if (s < 3600) return `${Math.ceil(s / 60)} min`;
  if (s < 2 * 86400) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} days`;
}
function checkAll(table) {
  const all = h("input", { type: "checkbox", "aria-label": "Select all" });
  all.addEventListener("change", () => table.querySelectorAll("tbody input[type=checkbox]:not(:disabled)").forEach((c) => { c.checked = all.checked; }));
  return all;
}
function picked(root) {
  return [...root.querySelectorAll("tbody input[type=checkbox]:checked")].map((c) => c.value);
}
function confirmDialog(title, text, yes, danger = false) {
  return new Promise((resolve) => {
    const dlg = h("dialog", {}, h("form", { method: "dialog" }, h("h2", {}, title), h("p", { class: "note" }, text),
      h("div", { class: "actions" }, h("button", { class: danger ? "btn danger" : "btn primary", value: "yes" }, yes), h("button", { class: "btn", value: "no" }, "Cancel"))));
    dlg.addEventListener("close", () => { dlg.remove(); resolve(dlg.returnValue === "yes"); });
    document.body.append(dlg);
    dlg.showModal();
  });
}

// -- albums ------------------------------------------------------------------------------------
const ALBUM_STATES = {
  held: ["Held", "warn"], approved: ["Approved", "info"], adding: ["Adding to Lidarr", "info"], searching: ["Searching", "info"],
  imported: ["Imported", "ok"], owned: ["Already in Lidarr", "ok"], rejected: ["Rejected", "off"], merged: ["Merged", "off"],
  not_found: ["Not found", "bad"], failed: ["Failed", "bad"],
};
const APPROVABLE = ["held", "rejected", "not_found", "failed"];
const OPEN_ALBUMS = "held,approved,adding,searching";
let albumFilter = OPEN_ALBUMS;

async function albumAction(id, body, what) {
  try {
    const r = await api(`/api/v1/albums/${id}`, { method: "POST", body });
    toast(`${what}: ${r.artist} - ${r.title}`);
  } catch (e) { toast(`Not done: ${e.message}`, true); }
}
async function albumBulk(ids, action) {
  if (!ids.length) return toast("Tick some albums first", true);
  let ok = 0;
  for (const id of ids) {
    try { await api(`/api/v1/albums/${id}`, { method: "POST", body: { action } }); ok++; }
    catch (e) { toast(`${id}: ${e.message}`, true); }
  }
  if (ok) toast(`${action === "approve" ? "Approved" : "Rejected"} ${ok}`);
  render();
}

function riskBanner(risks, link = true) {
  if (!risks?.length) return null;
  return h("div", { class: "banner danger" }, h("div", { class: "two" },
    h("strong", {}, "The tracker gate is less strict than its defaults:"),
    risks.map((r) => h("span", {}, r.text)),
    link ? h("a", { href: "#/settings/gate" }, "Settings → Gate") : null));
}
function gb(bytes) {
  return `${(bytes / 1e9).toFixed(bytes >= 1e10 ? 0 : 1)} GB`;
}
function usageLine(u) {
  const part = (name, x) => `${name}: ${x.albums}${x.albums_cap ? `/${x.albums_cap}` : ""} albums, ${gb(x.bytes)}${x.bytes_cap ? ` of ${gb(x.bytes_cap)}` : ""}${x.unknown_size ? ` (${x.unknown_size} of unknown size)` : ""}`;
  return `${part("today", u.day)} · ${part("this week", u.week)}`;
}
function albumCell(r) {
  const flag = r.flag ? h("span", { class: `tag ${r.flag}` }, r.flag.toUpperCase()) : null;
  const kids = [h("div", { class: "line" }, h("span", { class: "main" }, r.title), h("span", { class: "dim" }, r.artist), flag || h("span", { class: "dim" }, `· ${r.type || "Album"}`))];
  const canSwitch = APPROVABLE.includes(r.state);
  (r.options || []).forEach((o, i) => {
    const studio = (o.why || "").includes("studio");
    kids.push(h("div", { class: "line alt" },
      h("span", {}, studio ? "Studio alternative:" : canSwitch ? "Alternative:" : "Instead of:"), h("span", { class: "keep" }, h("b", {}, o.title), ` · ${o.artist} · ${o.type || "Album"}`),
      canSwitch ? h("button", { class: "btn small outline", onclick: async () => { await albumAction(r.id, { action: "approve", option: i + 1 }, "Approved instead"); render(); } }, "Approve this instead") : null));
  });
  return h("div", { class: "album" }, kids);
}

async function pageAlbums() {
  const { albums, room, usage, admin, risks } = await api(`/api/v1/albums${albumFilter ? `?state=${albumFilter}` : ""}`);
  const rows = albums.map((r) => {
    const [label, tone] = ALBUM_STATES[r.state] || [r.state, "off"];
    const buttons = [];
    if (APPROVABLE.includes(r.state)) buttons.push(h("button", { class: "btn small primary", onclick: async () => { await albumAction(r.id, { action: "approve" }, "Approved"); render(); } }, ["not_found", "failed"].includes(r.state) ? "Try again" : "Approve"));
    if (r.state === "approved" && (r.note || "").startsWith("waiting for room")) {
      buttons.push(h("button", { class: "btn small primary", title: "Send it to Lidarr now, past the caps (it still counts toward them)", onclick: async () => {
        const yes = await confirmDialog(`Send “${r.title}” now?`, "It goes to Lidarr straight away, past the daily and weekly caps, and still counts toward them. It downloads on the private-tracker account.", "Send now");
        if (yes) { await albumAction(r.id, { action: "send_now" }, "Sent to Lidarr"); render(); }
      } }, "Send now"));
    }
    if (["held", "approved"].includes(r.state)) buttons.push(h("button", { class: "btn small", onclick: async () => { await albumAction(r.id, { action: "reject" }, "Rejected"); render(); } }, "Reject"));
    if (r.state === "imported") buttons.push(h("a", { href: "#/library/cleanup" }, "Loose copy: in Cleanup"));
    return h("tr", {},
      h("td", { class: "pick" }, h("input", { type: "checkbox", value: r.id, "aria-label": `Select ${r.title}`, disabled: r.state !== "approved" && !APPROVABLE.includes(r.state) })),
      sortable(h("td", {}, albumCell(r)), r.title, byArtist(r.artist)),
      h("td", {}, (r.requested_by || []).join(", ")),
      h("td", {}, h("div", { class: "two" }, (r.tracks || []).map((t) => h("span", {}, t.title)))),
      sortable(h("td", {}, h("div", { class: "two" }, h("span", { class: `state ${tone}` }, label), r.size ? h("span", { class: "sub" }, gb(r.size)) : null, r.note ? h("span", { class: "sub" }, r.note) : null)), label, { size: r.size || null }),
      h("td", {}, h("div", { class: "rowbtns" }, buttons)));
  });
  const box = table([["Album", "38%", ARTIST], ["Wanted by", "10%"], ["For the track", "18%"], ["State", "18%", { also: [["Size", "size", "desc"]] }], ["Actions", "16%", { sort: false }]], rows,
    albumFilter ? "No open album requests." : "No album requests yet.", { id: "albums", pick: true });
  const filter = h("select", { class: "btn", "aria-label": "Show", onchange: (e) => { albumFilter = e.target.value; render(); } },
    [[OPEN_ALBUMS, "Open"], ["held", "Held"], ["searching,adding", "In Lidarr"], ["imported,owned", "Done"], ["rejected,merged,not_found,failed", "Closed"], ["", "Everything"]]
      .map(([v, l]) => h("option", { value: v, selected: v === albumFilter }, `Show: ${l}`)));
  return [
    head("Albums", "Album upgrades waiting at the tracker gate",
      h("button", { class: "btn", onclick: render }, "Refresh"),
      h("button", { class: "btn primary", onclick: () => albumBulk(picked(box), "approve") }, "Approve selected"),
      h("button", { class: "btn", onclick: () => albumBulk(picked(box), "reject") }, "Reject selected"),
      filter),
    riskBanner(risks),
    h("div", { class: "banner" },
      h("span", {}, `Album requests download on ${admin ? `${admin}'s` : "the admin's"} private-tracker account, within the tracker's rules and ratio. Approve only what you'd fetch yourself.`),
      h("span", { class: "push" }, room === null ? "Room: no limit now" : `Room: ${room} now`, usage ? ` · ${usageLine(usage)}` : "")),
    box,
    h("p", { class: "note" }, "Approving sends it to Lidarr right away (within the caps). Live and compilation picks always wait for you; their studio album can be approved instead."),
  ];
}

// -- review ---------------------------------------------------------------------------------------
async function answer(t, body, what) {
  try {
    await api(`/api/v1/requests/${t.job}/tracks/${t.n}`, { method: "POST", body });
    toast(what);
  } catch (e) { toast(`Not done: ${e.message}`, true); }
  render();
}

function reviewCard(t) {
  const rv = t.review || {}, rec = t.recording || {};
  const cands = (rv.candidates || []).map((c, i) => {
    const parts = c.file.split(/[\\/]/);
    const lenMark = c.length_matches === true ? h("span", { class: "ok-mark", title: "length matches" }, " ✓") : c.length_matches === false ? h("span", { class: "bad-mark", title: "length differs" }, " ✗") : null;
    const slot = c.free_slot ? "free slot" : `queue ${c.queue ?? "?"}`;
    return h("tr", {},
      sortable(h("td", {}, i === 0 ? h("span", { class: "state ok" }, "Best") : String(i + 1)), i),
      h("td", {}, h("div", { class: "two" }, h("span", { class: "file" }, parts.pop()), h("span", { class: "sub file" }, parts.slice(-2).join(" / ")))),
      h("td", {}, c.format),
      sortable(h("td", {}, mmss(c.length), lenMark), c.length),
      h("td", {}, h("div", { class: "two" }, h("span", {}, c.user), h("span", { class: "sub" }, `${slot}${c.speed ? ` · ${(c.speed / 1e6).toFixed(1)} MB/s` : ""}`))),
      h("td", {}, h("button", { class: i === 0 ? "btn small primary" : "btn small", onclick: () => answer(t, { action: "pick", candidate: c.candidate }, "Fetching that file") }, "Fetch this")));
  });
  const others = (rv.alternatives || []).filter((a) => !a.chosen && a.mbid);
  const recLine = rec.title ? `${rec.artist} - ${rec.title}${rec.album ? ` (${rec.album})` : ""}${rec.length ? `, ${mmss(rec.length)}` : ""}` : "not identified on MusicBrainz";
  const timeout = { expire: "it expires", accept: "trawlerr fetches its pick", skip: "it's skipped" }[rv.on_timeout] || rv.on_timeout;
  return h("section", { class: "card", "aria-label": t.request.title || "track" },
    h("div", { class: "ch" },
      trackCell(t),
      h("div", { class: "two" }, h("span", {}, `${t.client || "?"}${t.user ? ` for ${t.user}` : ""}`), rv.expires_at ? h("span", { class: "sub" }, `In ${left(rv.expires_at)} ${timeout}`) : null),
      h("div", { class: "rowbtns" },
        h("button", { class: "btn small primary", onclick: () => answer(t, { action: "accept" }, "Fetching the best file") }, "Fetch the best"),
        h("button", { class: "btn small", onclick: () => answer(t, { action: "another" }, "Showing the next choice") }, "Not this one"),
        h("button", { class: "btn small danger", onclick: () => answer(t, { action: "cancel" }, "Cancelled") }, "Cancel"))),
    h("div", { class: "cb" },
      rv.note ? h("p", { class: "note" }, rv.note) : null,
      h("p", { class: "note" }, "Recording: ", h("span", { class: "dim" }, recLine)),
      cands.length ? table([["#", "6%"], ["File", "44%"], ["Format", "10%"], ["Length", "9%"], ["Uploader", "19%"], ["", "12%"]], cands, "", { id: "review" }) : h("p", { class: "note" }, "No files left to offer: try another recording, or cancel."),
      others.length ? h("details", { class: "more" }, h("summary", {}, `Other recordings on MusicBrainz (${others.length})`),
        h("div", { class: "recs" }, others.map((a) => h("div", { class: "r" },
          h("span", {}, `${a.artist} - ${a.title}`), h("span", { class: "dim" }, [a.album, a.disambiguation, a.date, a.length ? mmss(a.length) : ""].filter(Boolean).join(" · ")),
          h("button", { class: "btn small", onclick: () => answer(t, { action: "retry", mbid: a.mbid, review: true }, "Searching for that recording") }, "Use this recording"))))) : null));
}

async function pageReview() {
  const { tracks } = await api("/api/v1/queue");
  const waiting = tracks.filter((t) => t.state === "awaiting_review");
  return [
    head("Review", "Tracks waiting for you to choose the file", h("button", { class: "btn", onclick: render }, "Refresh")),
    waiting.length ? waiting.map(reviewCard) : h("div", { class: "soon" }, h("p", {}, "Nothing to review."), h("p", { class: "dim" }, "Tracks requested with review stop here before anything downloads.")),
  ];
}

// -- cleanup ----------------------------------------------------------------------------------------
function why(t) {
  return h("div", { class: "two" }, Object.entries(t.verdicts || {}).map(([u, v]) => h("span", {}, `${u}: ${v.rule || v.verdict}`)));
}
function cleanupTable(id, cols, rows, empty) {
  return table(cols, rows, empty, { id: `cleanup-${id}`, pick: rows.some((r) => r.dataset.pick) ? true : "none" });
}
function pickCell(t, can = true) {
  return h("td", { class: "pick" }, can ? h("input", { type: "checkbox", value: t.id, "aria-label": `Select ${t.title}` }) : null);
}
function nameCell(t) {
  return h("div", { class: "two" }, h("span", { class: "main" }, t.title), h("span", { class: "sub" }, t.artist));
}
function row(t, can, ...cells) {
  // the first cell is always the track's name
  const r = h("tr", {}, pickCell(t, can), ...cells.map((c, i) => (i ? h("td", {}, c) : sortable(h("td", {}, c), t.title, byArtist(t.artist)))));
  if (can) r.dataset.pick = "1";
  return r;
}

async function removeSelected(root) {
  const ids = picked(root);
  if (!ids.length) return toast("Tick some tracks first", true);
  const yes = await confirmDialog(`Remove ${ids.length} loose track${ids.length === 1 ? "" : "s"}?`,
    "They leave the loose library and their files are deleted from disk. Superseded copies move their playlist entries, favourites and ratings to the album copy first. This can't be undone.", "Remove", true);
  if (!yes) return;
  try {
    const out = await api("/api/v1/lifecycle/cleanup", { method: "POST", body: { remove: ids } });
    const refused = Object.entries(out.refused || {});
    toast(`Removed ${out.removed.length}${refused.length ? `; ${refused.length} refused: ${refused[0][1]}` : ""}`, refused.length > 0);
  } catch (e) { toast(`Not removed: ${e.message}`, true); }
  render();
}

async function readSignals(btn) {
  btn.disabled = true;
  btn.textContent = "Reading…";
  try { await api("/api/v1/lifecycle/sync", { method: "POST" }); toast("Signals read"); }
  catch (e) { toast(`Not read: ${e.message}`, true); }
  render();
}

async function pageCleanup() {
  const r = await api("/api/v1/lifecycle/cleanup");
  const read = h("button", { class: "btn" }, "Read signals now");
  read.addEventListener("click", () => readSignals(read));
  const body = h("div", { class: "two" });
  const tools = [read, h("button", { class: "btn danger", onclick: () => removeSelected(body) }, "Remove selected")];
  if (r.note) return [head("Cleanup", null, read), h("div", { class: "soon" }, h("p", {}, r.note))];
  const warnings = [];
  if (r.missing_libraries?.length) warnings.push(`No Navidrome library called ${r.missing_libraries.join(", ")}: check [lifecycle] in the config.`);
  if (r.ambiguous_libraries?.length) warnings.push(`Several libraries differ from ${r.ambiguous_libraries.join(", ")} only in capitals: spell it exactly in [lifecycle].`);
  if (r.waiting_for?.length) warnings.push(`Reading signals failed for ${r.waiting_for.join(", ")}, so nothing is proposed for purging.`);
  const dups = (r.duplicates || []).filter((t) => t.duplicate !== "kept");
  const sup = r.superseded || [];
  body.append(
    h("h2", {}, "To purge"),
    cleanupTable("purge", [["Track", "34%", ARTIST], ["Why", "40%"], ["Then", "26%"]],
      r.purge.map((t) => row(t, Boolean(t.path), nameCell(t), why(t), t.decision?.blocked_for?.length ? `Blocked for ${t.decision.blocked_for.join(", ")}` : h("span", { class: "dim" }, "Can be fetched again"))),
      "Nothing the policy would remove."),
  );
  if (sup.length) {
    body.append(h("h2", {}, "Superseded by an album upgrade"),
      cleanupTable("superseded", [["Loose copy", "40%", ARTIST], ["Now on", "60%"]], sup.map((t) => row(t, true, nameCell(t), `${t.album} (album copy); playlists, favourites and ratings move to it`)), ""));
  }
  if (dups.length) {
    body.append(h("h2", {}, "Duplicate copies"),
      cleanupTable("duplicates", [["Track", "34%", ARTIST], ["Copy that goes", "40%"], ["Copy that stays", "26%"]],
        dups.map((t) => row(t, t.duplicate === "removable", nameCell(t),
          h("div", { class: "two" }, h("span", { class: "file" }, t.path.split("/").pop()), h("span", { class: "sub" }, t.duplicate === "removable" ? t.why : `Check by hand: ${t.why}`)),
          h("span", { class: "file dim" }, (t.keep || "").split("/").pop()))), ""));
  }
  if (r.upgrade.length) {
    body.append(h("h2", {}, "Worth the whole album"),
      cleanupTable("upgrade", [["Track", "34%", ARTIST], ["Why", "34%"], ["Album request", "32%"]],
        r.upgrade.map((t) => row(t, false, nameCell(t), why(t),
          t.album?.id ? h("a", { href: "#/wanted/albums" }, `${t.album.title} (${(ALBUM_STATES[t.album.state] || [t.album.state])[0].toLowerCase()})`)
            : t.path && !t.mbid ? h("div", { class: "two" }, h("span", { class: "sub" }, "Not identified on MusicBrainz"), h("button", { class: "btn small outline", onclick: () => findOnMusicBrainz(t, render) }, "Find on MusicBrainz"))
            : h("span", { class: "dim" }, t.album?.why || "—"))), ""));
  }
  if (r.unjudged.length) {
    body.append(h("details", { class: "more" }, h("summary", {}, `${r.unjudged.length} track${r.unjudged.length === 1 ? "" : "s"} couldn't be judged`),
      cleanupTable("unjudged", [["Track", "40%", ARTIST], ["Why", "60%"]], r.unjudged.slice(0, 200).map((t) => row(t, false, nameCell(t), t.why)), "")));
  }
  return [
    head("Cleanup", "Loose tracks the policy would remove. Nothing goes until you say.", ...tools),
    warnings.map((w) => h("div", { class: "banner" }, w)),
    h("div", { class: "counts" },
      h("div", {}, h("span", { class: "k" }, "Kept"), h("span", { class: "n" }, r.kept)),
      h("div", {}, h("span", { class: "k" }, "No verdict yet"), h("span", { class: "n" }, r.undecided + r.unjudged.length)),
      h("div", {}, h("span", { class: "k" }, "Worth the album"), h("span", { class: "n" }, r.upgrade.length)),
      h("div", {}, h("span", { class: "k" }, "Signals read"), h("span", { class: "n" }, clock(r.signals_read)))),
    body,
  ];
}

// -- finding a recording on MusicBrainz -----------------------------------------------------------
function findOnMusicBrainz(t, done) {
  const artist = h("input", { class: "in", value: t.artist || "", "aria-label": "Artist" });
  const title = h("input", { class: "in", value: t.title || "", "aria-label": "Title" });
  const results = h("div", { class: "recs" }, h("p", { class: "note" }, "Search, then pick the recording this file is."));
  async function search(e) {
    e?.preventDefault();
    results.replaceChildren(h("p", { class: "note" }, "Searching MusicBrainz…"));
    try {
      const q = new URLSearchParams({ artist: artist.value, title: title.value, limit: "10" });
      const { recordings } = await api(`/api/v1/recordings?${q}`);
      results.replaceChildren(...(recordings.length ? recordings.map((r) => h("div", { class: "r" },
        h("div", { class: "two grow" }, h("span", {}, `${r.artist} - ${r.title}`),
          h("span", { class: "sub" }, [r.album, r.disambiguation || r.version, r.date, r.length ? mmss(r.length) : ""].filter(Boolean).join(" · "))),
        h("button", { class: "btn small primary", type: "button", onclick: () => attach(r) }, "This one"))) : [h("p", { class: "note" }, "Nothing found. Try other words: a shorter title, or the artist alone.")]));
    } catch (err) { results.replaceChildren(h("p", { class: "err" }, err.message)); }
  }
  async function attach(r) {
    try {
      await api(`/api/v1/library/loose/tracks/${t.id}`, { method: "POST", body: { mbid: r.mbid } });
      dlg.close();
      toast(`${t.title}: now ${r.artist} - ${r.title}. Its album request follows shortly.`);
      api("/api/v1/system/tasks/signals", { method: "POST" }).catch(() => {}); // judge again, so the gate sees it
      done?.();
    } catch (err) { toast(`Not attached: ${err.message}`, true); }
  }
  const dlg = h("dialog", { class: "wide" }, h("form", { onsubmit: search },
    h("h2", {}, "Find on MusicBrainz"),
    h("p", { class: "note" }, `For the loose file “${t.title}” by ${t.artist || "?"}. Only its MusicBrainz ID is written: its name, plays, stars and playlists stay.`),
    h("div", { class: "pair" }, h("label", { class: "field" }, "Artist", artist), h("label", { class: "field" }, "Title", title)),
    h("div", { class: "actions" }, h("button", { class: "btn primary", type: "submit" }, "Search"), h("button", { class: "btn", type: "button", onclick: () => dlg.close() }, "Close")),
    results));
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
  search();
}

// -- loose tracks ------------------------------------------------------------------------------------
const LOOSE_STATUS = {
  kept: ["Kept", "ok"], upgrade: ["Worth the album", "info"], purge: ["To purge", "warn"], undecided: ["No verdict", "off"],
  unjudged: ["Not judged", "off"], duplicate: ["Duplicate", "warn"],
};
let looseFilter = "", looseText = "";
function signalCell(t) {
  const entries = Object.entries(t.signals || {});
  if (!entries.length) return h("span", { class: "dim" }, t.why || "—");
  return h("div", { class: "two" }, entries.map(([u, s]) => h("span", { class: "sub" },
    `${u}: ${s.plays} play${s.plays === 1 ? "" : "s"}${s.rating ? ` · ${"★".repeat(s.rating)}` : ""}${s.starred ? " · starred" : ""}`)));
}
// Plays are added up over the users; for ratings the best one counts.
function total(t, what) {
  const all = Object.values(t.signals || {}).map((s) => s[what] || 0);
  if (!all.length) return null;
  return what === "rating" ? Math.max(...all) || null : all.reduce((n, x) => n + x, 0);
}
async function pageLoose() {
  const { tracks } = await api("/api/v1/library/loose/tracks");
  const words = looseText.toLowerCase();
  const shown = tracks.filter((t) => (!looseFilter || (looseFilter === "unidentified" ? !t.mbid : t.status === looseFilter))
    && (!words || `${t.title} ${t.artist}`.toLowerCase().includes(words)));
  shown.sort((a, b) => (b.added || 0) - (a.added || 0) || a.artist.localeCompare(b.artist));
  const rows = shown.map((t) => {
    const [label, tone] = LOOSE_STATUS[t.status] || [t.status, "off"];
    return h("tr", {},
      sortable(h("td", {}, nameCell(t)), t.title, byArtist(t.artist)),
      h("td", {}, t.mbid ? h("span", { class: "dim", title: t.mbid }, "Identified")
        : h("button", { class: "btn small outline", onclick: () => findOnMusicBrainz(t, render) }, "Find on MusicBrainz")),
      sortable(h("td", {}, signalCell(t)), total(t, "plays"), { rating: total(t, "rating") }),
      h("td", {}, h("span", { class: `state ${tone}` }, label)),
      sortable(h("td", {}, h("span", { class: "dim" }, t.added ? new Date(t.added * 1000).toLocaleDateString() : "—")), t.added));
  });
  const counts = {};
  for (const t of tracks) counts[t.status] = (counts[t.status] || 0) + 1;
  const unidentified = tracks.filter((t) => !t.mbid).length;
  const filter = h("select", { class: "btn", "aria-label": "Show", onchange: (e) => { looseFilter = e.target.value; render(); } },
    [["", `Everything (${tracks.length})`], ...Object.entries(LOOSE_STATUS).filter(([k]) => counts[k]).map(([k, [l]]) => [k, `${l} (${counts[k]})`]), ["unidentified", `Not on MusicBrainz (${unidentified})`]]
      .map(([v, l]) => h("option", { value: v, selected: v === looseFilter }, `Show: ${l}`)));
  const search = h("input", { class: "in search", type: "search", placeholder: "Filter by title or artist", value: looseText, "aria-label": "Filter" });
  search.addEventListener("change", () => { looseText = search.value; render(); });
  return [
    head("Loose Tracks", "Single tracks fetched for playlists and bots", search, filter),
    table([["Track", "30%", ARTIST], ["MusicBrainz", "16%"], ["Plays", "26%", { first: "desc", also: [["Rating", "rating", "desc"]] }], ["Status", "14%"], ["Added", "14%", { first: "desc" }]], rows,
      "No loose tracks match.", { id: "loose", limit: 500 }),
    shown.length > 500 ? h("p", { class: "note" }, `Showing 500 of ${shown.length}: narrow it with the filter.`) : null,
    h("p", { class: "note" }, "Status is what the lifecycle policy makes of each track (Settings → Lifecycle). Tracks not on MusicBrainz can't become album requests until you find their recording."),
  ];
}

// -- blocks ----------------------------------------------------------------------------------------------
async function pageBlocks() {
  const { blocks } = await api("/api/v1/lifecycle/blocks");
  async function unblock(b) {
    const yes = await confirmDialog(`Unblock “${b.title}” for ${b.user}?`,
      "It can be fetched for them again. If the song is still in Navidrome with the rating that blocked it, it's blocked again at the next judging: change the rating there instead.", "Unblock");
    if (!yes) return;
    try { await api("/api/v1/lifecycle/blocks", { method: "POST", body: { action: "unblock", user: b.user, artist: b.artist, title: b.title } }); toast("Unblocked"); }
    catch (e) { toast(`Not unblocked: ${e.message}`, true); }
    render();
  }
  const rows = blocks.map((b) => h("tr", {},
    sortable(h("td", {}, nameCell(b)), b.title, byArtist(b.artist)),
    h("td", {}, b.user), h("td", {}, b.rule || "—"), sortable(h("td", {}, h("span", { class: "dim" }, clock(b.at))), b.at),
    h("td", {}, h("button", { class: "btn small", onclick: () => unblock(b) }, "Unblock"))));
  return [
    head("Blocks", "Songs a user never wants fetched again", h("button", { class: "btn", onclick: render }, "Refresh")),
    table([["Track", "36%", ARTIST], ["For", "14%"], ["Because", "24%"], ["Since", "14%", { first: "desc" }], ["", "12%"]], rows, "Nobody has blocked anything.", { id: "blocks" }),
    h("p", { class: "note" }, "A block is per user: other users can still get the song. Bots leave a blocked song out of that user's playlists. Blocks come from the lifecycle rules (by default a 1-star rating) and lift when the rating changes."),
  ];
}

// -- settings (read-only) -----------------------------------------------------------------------------------
let settingsCache = null;
async function settings() {
  settingsCache = await api("/api/v1/system/settings");
  return settingsCache;
}
function show(v) {
  if (v === true) return h("span", { class: "state ok" }, "yes");
  if (v === false) return h("span", { class: "state off" }, "no");
  if (v === null || v === undefined || v === "") return h("span", { class: "dim" }, "—");
  if (Array.isArray(v)) return v.length ? v.join(", ") : h("span", { class: "dim" }, "none");
  if (typeof v === "object") return Object.entries(v).map(([k, x]) => `${k}: ${x}`).join(" · ");
  return String(v);
}
function kv(title, values, labels = {}, keys = null) {
  const rows = Object.entries(values).filter(([k]) => !keys || keys.includes(k)).map(([k, v]) => {
    const isKey = k.endsWith("api_key");
    return h("tr", {}, h("th", { scope: "row" }, labels[k] || k), h("td", {}, isKey ? h("span", { class: v ? "state ok" : "state bad" }, v ? "set (hidden)" : "not set") : show(v)));
  });
  return [h("h2", {}, title), h("div", { class: "box" }, h("table", { class: "t kv" }, h("tbody", {}, rows)))];
}
const READONLY = () => h("div", { class: "banner info" }, "Connections, keys and users are set in trawlerr.toml (see the guide in trawlerr's docs): change them there and restart trawlerr. The gate and lifecycle settings can be changed on their own pages.");

async function pageGeneral() {
  const s = await settings();
  const users = s.users.length ? s.users.map((u) => h("tr", {}, h("th", { scope: "row" }, u.name), h("td", {}, h("span", { class: u.navidrome_api_key ? "state ok" : "state bad" }, u.navidrome_api_key ? "set (hidden)" : "not set")), h("td", {}, u.own_rules ? "their own rules" : "the default rules")))
    : [h("tr", {}, h("td", { colspan: 3, class: "empty" }, "None listed: the owner of the Navidrome key is the only user."))];
  return [
    head("General", "Connections and how tracks are fetched"),
    READONLY(),
    h("h2", {}, "Users"),
    h("div", { class: "box" }, h("table", { class: "t" }, h("thead", {}, h("tr", {}, ["User", "Navidrome API key", "Lifecycle"].map((c) => h("th", { scope: "col" }, c)))), h("tbody", {}, users))),
    kv("slskd (Soulseek)", s.slskd), kv("Navidrome", s.navidrome), kv("Library", s.library), kv("MusicBrainz", s.musicbrainz),
    kv("Fetching", s.acquire), kv("Server", s.server), kv("Web UI", s.web),
  ];
}

const COND_LABEL = {
  starred: "Starred", rating_min: "Rating ≥", rating_max: "Rating ≤", unrated: "Unrated", plays_min: "Plays ≥", plays_max: "Plays ≤",
  never_played: "Never played", days_added_min: "Days in library ≥", days_added_max: "Days in library ≤", days_since_played_min: "Days since played ≥", in_playlist: "In playlist",
};
function matrix(rules, conditions) {
  const used = Object.keys(conditions).filter((c) => rules.some((r) => c in r.when));
  return h("div", { class: "box" }, h("table", { class: "t matrix" },
    h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "#"), h("th", { scope: "col" }, "Rule"), used.map((c) => h("th", { scope: "col", title: conditions[c] }, COND_LABEL[c] || c)), h("th", { scope: "col" }, "Then"))),
    h("tbody", {}, rules.map((r, i) => h("tr", {}, h("td", { class: "dim" }, String(i + 1)), h("th", { scope: "row" }, r.name),
      used.map((c) => h("td", { class: c in r.when ? "" : "dim" }, c in r.when ? show(r.when[c]) : "·")),
      h("td", {}, h("span", { class: `verdict ${r.then}` }, r.then)))))));
}
// -- editable settings: changes kept by trawlerr over trawlerr.toml ------------------------------------
const CHOICE_TEXT = {
  hold: { all: "All: every request waits for the admin", others: "Others: only other users' requests wait", none: "None: nothing waits (the caps still apply)" },
  loose_after_upgrade: { propose: "Propose it in Cleanup", remove: "Remove it automatically", keep: "Keep it" },
  combine: { any: "when any user's rules say so", all: "only when every user's rules say so", never: "never" },
};
function sameValue(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
function fileText(row) {
  const v = row.file;
  if (row.kind === "combine") return Object.entries(v).map(([k, x]) => `${k} ${x}`).join(", ");
  if (row.kind === "bool") return v ? "on" : "off";
  if (row.kind === "list") return v.length ? v.join(", ") : "(none)";
  if (row.kind === "user") return v || "(the first user)";
  if (row.kind === "rules") return `${v.length} rule${v.length === 1 ? "" : "s"}`;
  return String(v);
}

// The rules matrix, editable: a row per rule, a column per condition in use.
function rulesEditor(row, rf, onChange) {
  const state = JSON.parse(JSON.stringify(row.value));
  const order = Object.keys(rf.conditions);
  const extra = new Set();
  const wrap = h("div", { class: "rules-edit" });
  const columns = () => order.filter((c) => extra.has(c) || state.some((r) => c in r.when));
  const changed = () => { onChange(); };
  const redraw = () => { draw(); changed(); };
  function cell(rule, c) {
    const type = rf.conditions[c].type, has = c in rule.when, label = `${COND_LABEL[c] || c}`;
    let el;
    if (type === "bool") {
      el = h("select", { class: "in tiny", "aria-label": label }, [["", "·"], ["true", "yes"], ["false", "no"]].map(([v, t]) => h("option", { value: v, selected: has && String(rule.when[c]) === v }, t)));
      el.addEventListener("change", () => { if (el.value === "") delete rule.when[c]; else rule.when[c] = el.value === "true"; changed(); });
    } else if (type === "int") {
      el = h("input", { class: "in tiny", type: "number", min: "0", step: "1", value: has ? String(rule.when[c]) : "", placeholder: "·", "aria-label": label });
      el.addEventListener("input", () => { const n = Number.parseInt(el.value, 10); if (el.value === "" || Number.isNaN(n)) delete rule.when[c]; else rule.when[c] = n; changed(); });
    } else {
      el = h("select", { class: "in tiny long", "aria-label": label }, ["", ...rf.playlist].map((v) => h("option", { value: v, selected: has && rule.when[c] === v }, v || "·")));
      el.addEventListener("change", () => { if (el.value === "") delete rule.when[c]; else rule.when[c] = el.value; changed(); });
    }
    return h("td", {}, el);
  }
  function draw() {
    const cols = columns();
    const rows = state.map((rule, i) => {
      const name = h("input", { class: "in", value: rule.name || "", placeholder: Object.entries(rule.when).map(([k, v]) => `${k}=${v}`).join(", ") || "always", "aria-label": `Rule ${i + 1} name` });
      name.addEventListener("input", () => { rule.name = name.value; changed(); });
      const then = h("select", { class: "in", "aria-label": `Rule ${i + 1} verdict` }, rf.verdicts.map((v) => h("option", { value: v, selected: v === rule.then }, v)));
      then.addEventListener("change", () => { rule.then = then.value; changed(); });
      const move = (d) => { const j = i + d; if (j < 0 || j >= state.length) return; [state[i], state[j]] = [state[j], state[i]]; redraw(); };
      return h("tr", {},
        h("td", { class: "dim" }, String(i + 1)),
        h("td", {}, name),
        cols.map((c) => cell(rule, c)),
        h("td", {}, then),
        h("td", { class: "rowbtns nowrap" },
          h("button", { class: "btn small", type: "button", title: "Move up", "aria-label": `Move rule ${i + 1} up`, disabled: i === 0, onclick: () => move(-1) }, "↑"),
          h("button", { class: "btn small", type: "button", title: "Move down", "aria-label": `Move rule ${i + 1} down`, disabled: i === state.length - 1, onclick: () => move(1) }, "↓"),
          h("button", { class: "btn small danger", type: "button", title: "Remove", "aria-label": `Remove rule ${i + 1}`, disabled: state.length === 1, onclick: () => { state.splice(i, 1); redraw(); } }, "✕")));
    });
    const unused = order.filter((c) => !cols.includes(c));
    const addCond = h("select", { class: "in", "aria-label": "Add a condition column" },
      h("option", { value: "" }, "+ Add a condition…"), unused.map((c) => h("option", { value: c }, `${COND_LABEL[c] || c}: ${rf.conditions[c].means}`)));
    addCond.addEventListener("change", () => { if (addCond.value) { extra.add(addCond.value); draw(); } });
    wrap.replaceChildren(
      h("div", { class: "box scroll" }, h("table", { class: "t matrix edit" },
        h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "#"), h("th", { scope: "col" }, "Rule"),
          cols.map((c) => h("th", { scope: "col", title: rf.conditions[c].means }, COND_LABEL[c] || c)), h("th", { scope: "col" }, "Then"), h("th", { scope: "col" }))),
        h("tbody", {}, rows))),
      h("div", { class: "rules-tools" },
        h("button", { class: "btn", type: "button", onclick: () => { state.push({ name: "", when: {}, then: "none" }); redraw(); } }, "+ Add rule"),
        unused.length ? addCond : null,
        h("span", { class: "dim" }, "First match wins. An empty cell (·) means the rule doesn't look at it.")));
  }
  draw();
  return { el: wrap, read: () => state };
}

// One form of changeable settings. `rows` from GET /api/v1/settings; `meta[key]` = {label, help}.
function settingsForm(rows, meta, users, rf, risks = []) {
  const fields = [];
  const id = `settings-${rows[0]?.section || "x"}`;
  const save = h("button", { class: "btn primary", type: "submit", form: id, disabled: true }, "Save Changes");
  const form = h("form", { class: "settings", id });
  const refresh = () => { save.disabled = !fields.some((f) => !sameValue(f.read(), f.row.value)); };
  for (const row of rows) {
    const m = meta[row.key] || { label: row.key };
    let control, read;
    if (row.kind === "bool") {
      control = h("input", { type: "checkbox", checked: row.value });
      read = () => control.checked;
    } else if (row.kind === "int" || row.kind === "number") {
      control = h("input", { class: "in num", type: "number", min: String(row.min ?? 0), step: row.kind === "int" ? "1" : "0.5", value: String(row.value), required: true });
      read = () => (control.value === "" ? NaN : row.kind === "int" ? Number.parseInt(control.value, 10) : Number(control.value));
    } else if (row.kind === "choice" || row.kind === "user") {
      const opts = row.kind === "user" ? ["", ...users] : row.choices;
      control = h("select", { class: "in" }, opts.map((o) => h("option", { value: o, selected: o === row.value },
        row.kind === "user" ? (o || `The first user (${users[0] || "?"})`) : (CHOICE_TEXT[row.key]?.[o] || o))));
      read = () => control.value;
    } else if (row.kind === "list") {
      control = h("input", { class: "in", value: row.value.join(", "), placeholder: row.key === "read_libraries" ? "the judged libraries" : "" });
      read = () => control.value.split(",").map((x) => x.trim()).filter(Boolean);
    } else if (row.kind === "rules") {
      const ed = rulesEditor(row, rf, () => refresh());
      control = ed.el;
      read = ed.read;
    } else if (row.kind === "combine") {
      const sel = {};
      control = h("div", { class: "combine" }, Object.entries(row.value).map(([verdict, how]) => {
        sel[verdict] = h("select", { class: "in", "aria-label": verdict }, row.choices.map((o) => h("option", { value: o, selected: o === how }, CHOICE_TEXT.combine[o] || o)));
        return h("label", {}, h("span", { class: `verdict ${verdict}` }, verdict), sel[verdict]);
      }));
      read = () => Object.fromEntries(Object.entries(sel).map(([k, el]) => [k, el.value]));
    }
    control.addEventListener("input", refresh);
    control.addEventListener("change", refresh);
    const err = h("p", { class: "err" });
    const badge = row.source === "ui" ? h("span", { class: "state info" }, `Changed here${row.changed_by ? ` by ${row.changed_by}` : ""}`)
      : row.source === "ignored" ? h("span", { class: "state bad" }, "Changed here, not valid with this file: the file's value is used") : null;
    const reset = row.source !== "file" ? h("button", { class: "linkish", type: "button", onclick: async () => {
      try { await api("/api/v1/settings", { method: "POST", body: { section: row.section, key: row.key, reset: true } }); toast(`${m.label}: back to the file's value`); }
      catch (e) { toast(e.message, true); }
      render();
    } }, "Reset to file") : null;
    fields.push({ row, read, err, label: m.label });
    form.append(h("div", { class: row.kind === "rules" ? "setting wide" : "setting" },
      h("div", { class: "what" }, h("label", {}, m.label), m.help ? h("p", { class: "note" }, m.help) : null),
      h("div", { class: "how" }, control, err,
        risks.filter((r) => r.key === row.key).map((r) => h("p", { class: "risk" }, r.text)),
        h("div", { class: "src" }, badge, row.source !== "file" ? h("span", { class: "dim" }, `File: ${fileText(row)}`) : null, reset))));
  }
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    let saved = 0, failed = 0;
    for (const f of fields) {
      f.err.textContent = "";
      const value = f.read();
      if (sameValue(value, f.row.value)) continue;
      try { await api("/api/v1/settings", { method: "POST", body: { section: f.row.section, key: f.row.key, value } }); saved++; }
      catch (ex) { f.err.textContent = ex.message; failed++; }
    }
    if (failed) { toast(`${failed} setting${failed === 1 ? "" : "s"} not saved: see the red notes`, true); if (saved) toast(`${saved} saved`); return; }
    toast(`Saved ${saved} setting${saved === 1 ? "" : "s"}: in effect now`);
    render();
  });
  return { form, save };
}

async function editable(section) {
  const [{ settings: rows, problems, rules_form: rf }, s] = await Promise.all([api("/api/v1/settings"), settings()]);
  return { rows: rows.filter((r) => r.section === section), problems, s, rf, users: (s.users || []).map((u) => u.name) };
}
const EDIT_NOTE = () => h("p", { class: "note" }, "Changes are kept by trawlerr, over trawlerr.toml, and take effect at once. Reset to file goes back to the file's value. Connections and keys are set in the file.");
function problemBanner(problems) {
  return problems.length ? h("div", { class: "banner" }, h("div", { class: "two" }, h("span", {}, "Some settings changed here aren't used, because the file changed:"), problems.map((p) => h("span", { class: "sub" }, p)))) : null;
}

const LIFECYCLE_META = {
  signals_every_s: { label: "Read Navidrome's signals every (seconds)", help: "Stars, ratings, plays and playlists. 300 or more." },
  playlist_active_days: { label: "A playlist is active for (days)", help: "After the last play of anything in it." },
  read_libraries: { label: "Libraries signals are read from", help: "Names, separated by commas. Empty: just the judged ones (other libraries are only skimmed once per round, for album upgrades)." },
  judge_libraries: { label: "Libraries judged and reported", help: "Only loose tracks are ever removed." },
  combine: { label: "With several users", help: "When a verdict holds for the track as a whole." },
  rules: { label: "Rules", help: "Each user's signals go through the rules from the top; the first rule that matches gives that user's verdict. Block is per user. Users with rules of their own in trawlerr.toml keep those." },
};
async function pageLifecycle() {
  const { rows, problems, s, users, rf } = await editable("lifecycle");
  const p = s.policy, d = p.default;
  const { form, save } = settingsForm(rows, LIFECYCLE_META, users, rf);
  return [
    head("Lifecycle", "How each loose track is judged from Navidrome's signals", save),
    problemBanner(problems),
    form,
    EDIT_NOTE(),
    Object.entries(p.users || {}).map(([u, rules]) => [h("h2", {}, `${u}'s own rules (trawlerr.toml)`), matrix(rules, d.conditions)]),
    h("details", { class: "more" }, h("summary", {}, "What the conditions mean"),
      h("div", { class: "box" }, h("table", { class: "t kv" }, h("tbody", {}, Object.entries(d.conditions).map(([c, what]) => h("tr", {}, h("th", { scope: "row" }, COND_LABEL[c] || c), h("td", {}, h("code", {}, c), " ", what))))))),
  ];
}

const GATE_META = {
  hold: { label: "Which requests wait for approval" },
  hold_flagged: { label: "Live and compilation picks always wait", help: "Whatever the setting above says." },
  admin: { label: "Admin", help: "The tracker account holder: the one who approves." },
  per_day: { label: "Albums a day", help: "0: no cap." },
  per_week: { label: "Albums a week", help: "0: no cap." },
  size_per_day_gb: { label: "Size budget a day (GB)", help: "Counted from what Lidarr grabbed. 0: no budget." },
  size_per_week_gb: { label: "Size budget a week (GB)", help: "0: no budget." },
  search_timeout_days: { label: "Give up searching after (days)" },
  poll_minutes: { label: "Follow Lidarr every (minutes)" },
  loose_after_upgrade: { label: "The loose copy, once the album is in" },
};
async function pageGate() {
  const [{ rows, problems, s, users }, { risks }] = await Promise.all([editable("gate"), api("/api/v1/albums?state=held")]);
  const { form, save } = settingsForm(rows, GATE_META, users, undefined, risks);
  return [
    head("Gate", "Album upgrades on the private-tracker account", save),
    riskBanner(risks, false),
    h("div", { class: "banner" }, "Album requests download on the admin's private-tracker account. Keep approvals on unless you're sure: trackers forbid account sharing and count ratio."),
    problemBanner(problems),
    form,
    EDIT_NOTE(),
    kv("Lidarr (set in the file)", s.lidarr),
  ];
}

// -- security: named keys -------------------------------------------------------------------------
function newKeyDialog(users) {
  const name = h("input", { class: "in", required: true, maxlength: "40", placeholder: "e.g. reckonerr, phone app", "aria-label": "Name" });
  const scope = h("select", { class: "in", "aria-label": "Scope" },
    h("option", { value: "fetch", selected: true }, "Fetch: read, ask for tracks, answer its own reviews"),
    h("option", { value: "admin" }, "Admin: everything, including approving albums and removing files"));
  const picks = users.map((u) => h("input", { type: "checkbox", value: u }));
  const err = h("p", { class: "err", role: "alert" });
  const form = h("form", { method: "dialog" },
    h("h2", {}, "New key"),
    h("label", { class: "field" }, "Name (the client it's for)", name),
    h("label", { class: "field" }, "Scope", scope),
    users.length ? h("fieldset", { class: "users" }, h("legend", {}, "Only for these users (none ticked: any user)"),
      users.map((u, i) => h("label", { class: "check" }, picks[i], u))) : null,
    err,
    h("div", { class: "actions" }, h("button", { class: "btn primary", value: "make" }, "Make key"), h("button", { class: "btn", value: "cancel", formnovalidate: true }, "Cancel")));
  const dlg = h("dialog", { class: "wide" }, form);
  form.addEventListener("submit", async (e) => {
    if (e.submitter?.value !== "make") return;
    e.preventDefault();
    const chosen = picks.filter((c) => c.checked).map((c) => c.value);
    try {
      const out = await api("/api/v1/keys", { method: "POST", body: { name: name.value, scope: scope.value, users: chosen.length ? chosen : null } });
      const secret = h("input", { class: "in mono", readonly: true, value: out.secret, "aria-label": "The new key" });
      const copy = h("button", { class: "btn", type: "button", onclick: async () => {
        try { await navigator.clipboard.writeText(out.secret); copy.textContent = "Copied"; } catch { secret.select(); }
      } }, "Copy");
      form.replaceChildren(
        h("h2", {}, `Key for ${out.key.name}`),
        h("p", { class: "note" }, "This is the only time it's shown. Put it in the client's config, and in your password manager, now."),
        h("div", { class: "pair key" }, secret, copy),
        h("div", { class: "actions" }, h("button", { class: "btn primary", value: "done" }, "Done")));
      secret.select();
    } catch (ex) { err.textContent = ex.message; }
  });
  dlg.addEventListener("close", () => { dlg.remove(); render(); });
  document.body.append(dlg);
  dlg.showModal();
  name.focus();
}

async function pageSecurity() {
  if (me?.how === "local") {
    return [head("Security", "API keys: one per client"),
      h("div", { class: "soon" }, h("p", {}, "Sign in with your password to manage keys."),
        h("p", { class: "dim" }, "Signing in is skipped on the local network (local_no_auth), but making keys isn't: any device here could otherwise make a key that works from elsewhere."),
        h("button", { class: "btn primary", onclick: () => signIn() }, "Sign in"))];
  }
  const [{ keys, config: cfgKeys }, s] = await Promise.all([api("/api/v1/keys"), settings()]);
  const users = (s.users || []).map((u) => u.name);
  async function revoke(k) {
    const yes = await confirmDialog(`Revoke the key for ${k.name}?`, "It stops working at once. The client needs a new key to connect again.", "Revoke", true);
    if (!yes) return;
    try { await api(`/api/v1/keys/${k.id}`, { method: "POST", body: { action: "revoke" } }); toast(`Revoked: ${k.name}`); }
    catch (e) { toast(`Not revoked: ${e.message}`, true); }
    render();
  }
  const scopeTag = (sc) => h("span", { class: `verdict ${sc === "admin" ? "block" : "keep"}` }, sc);
  const rows = [
    h("tr", {}, h("th", { scope: "row" }, "Admin key ", h("span", { class: "dim" }, "(trawlerr.toml)")), h("td", {}, scopeTag("admin")), h("td", {}, "any"),
      h("td", {}, h("span", { class: cfgKeys.admin ? "state ok" : "state bad" }, cfgKeys.admin ? "set" : "not set")), h("td", {}, "—"), h("td", {})),
    h("tr", {}, h("th", { scope: "row" }, "Fetch key ", h("span", { class: "dim" }, "(trawlerr.toml)")), h("td", {}, scopeTag("fetch")), h("td", {}, "any"),
      h("td", {}, h("span", { class: cfgKeys.fetch ? "state ok" : "state off" }, cfgKeys.fetch ? "set" : "not set")), h("td", {}, "—"), h("td", {})),
    ...keys.map((k) => h("tr", {},
      h("th", { scope: "row" }, k.name, " ", h("span", { class: "dim" }, k.id)),
      h("td", {}, scopeTag(k.scope)),
      h("td", {}, k.users ? k.users.join(", ") : "any"),
      h("td", {}, k.revoked ? h("span", { class: "state off" }, `revoked ${clock(k.revoked)}`) : h("span", { class: "state ok" }, `made ${clock(k.created)}`)),
      sortable(h("td", {}, h("span", { class: "dim" }, k.last_used ? clock(k.last_used) : "never")), k.last_used),
      h("td", {}, k.revoked ? null : h("button", { class: "btn small danger", onclick: () => revoke(k) }, "Revoke")))),
  ];
  return [
    head("Security", "API keys: one per client", h("button", { class: "btn primary", onclick: () => newKeyDialog(users) }, "New key")),
    table([["Key", "28%"], ["Scope", "10%"], ["Users", "16%"], ["State", "20%"], ["Last used", "14%", { first: "desc" }], ["", "12%"]], rows, "", { id: "keys" }),
    h("p", { class: "note" }, "Give each bot or app its own fetch key: its requests are recorded under the key's name, it can only answer its own requests, and you can revoke it alone. A key limited to some users must name one of them on every request. Keys are stored hashed: a lost key can't be shown again, only replaced."),
  ];
}

// -- not built yet ----------------------------------------------------------------------------
const MEANWHILE = {};
async function pageSoon(current) {
  const title = NAV.flatMap((n) => n.items).find(([k]) => k === current.page)?.[1] || "Not found";
  return [
    head(title, null),
    h("div", { class: "soon" }, h("p", {}, "This page comes in the next phase of the web UI."),
      MEANWHILE[current.page] ? h("p", { class: "dim" }, "Meanwhile: ", h("code", {}, MEANWHILE[current.page])) : null),
  ];
}

// -- add new ------------------------------------------------------------------------------------
function addNew() {
  const text = h("input", { class: "in", name: "track", required: true, placeholder: "Artist - Title", autocomplete: "off" });
  const review = h("input", { type: "checkbox", name: "review" });
  const err = h("p", { class: "err" });
  const dlg = h("dialog", {}, h("form", { method: "dialog" },
    h("h2", {}, "Add New"),
    h("label", { class: "field" }, "Track", text),
    h("label", { class: "check" }, review, "Let me choose the file before it downloads"),
    err,
    // Fetch first, so Enter fetches; the row is shown reversed (Cancel, then Fetch)
    h("div", { class: "actions" }, h("button", { class: "btn primary", value: "add" }, "Fetch"), h("button", { class: "btn", value: "cancel", formnovalidate: true }, "Cancel"))));
  dlg.addEventListener("close", async () => {
    dlg.remove();
    if (dlg.returnValue !== "add") return;
    const [artist, ...rest] = text.value.split(" - ");
    if (!rest.length) return toast("Write it as Artist - Title", true);
    try {
      await api("/api/v1/requests", { method: "POST", body: { client: "web", review: review.checked, tracks: [{ artist: artist.trim(), title: rest.join(" - ").trim() }] } });
      toast("Asked for it: see the queue");
      location.hash = "#/activity/queue";
      render();
    } catch (e) { toast(`Not asked: ${e.message}`, true); }
  });
  document.body.append(dlg);
  dlg.showModal();
  text.focus();
}

// -- signing in ------------------------------------------------------------------------------------
async function signIn() {
  clearTimeout(timer);
  drawing++; // a page still loading mustn't replace the sign-in form
  const state = await api("/api/v1/me").catch(() => ({ password_set: true }));
  const user = h("input", { class: "in", name: "username", autocomplete: "username", required: true, value: "admin" });
  const pass = h("input", { class: "in", name: "password", type: "password", autocomplete: "current-password", required: true });
  const err = h("p", { class: "err", role: "alert" });
  const form = h("form", { class: "signin" },
    h("div", { class: "brand" }, h("img", { src: "/web/logo.svg", alt: "" }), "trawlerr"));
  if (!state.password_set) {
    form.append(h("p", {}, "No password is set yet. On the server, run:"), h("code", {}, "docker exec -it trawlerr trawlerr set-password"), h("p", { class: "dim" }, "then reload this page."));
  } else {
    form.append(h("label", { class: "field" }, "Username", user), h("label", { class: "field" }, "Password", pass), err, h("button", { class: "btn primary", type: "submit" }, "Sign in"));
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/v1/login", { method: "POST", body: { username: user.value, password: pass.value } });
        await start();
      } catch (ex) { err.textContent = ex.message; pass.value = ""; pass.focus(); }
    });
  }
  $app.replaceChildren(form);
  (state.password_set ? pass : form).focus?.();
}

async function signOut() {
  await api("/api/v1/logout", { method: "POST" }).catch(() => {});
  me = null;
  signIn();
}

async function start() {
  me = await api("/api/v1/me");
  if (!me.signed_in) return signIn();
  render();
}

window.addEventListener("hashchange", render);
document.addEventListener("visibilitychange", () => { if (!document.hidden && me?.signed_in) render(); });
start();
