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
  { key: "settings", title: "Settings", items: [["general", "General"], ["lifecycle", "Lifecycle"], ["gate", "Gate"]] },
  { key: "system", title: "System", items: [["status", "Status"]] },
];
const PAGES = { queue: pageQueue, history: pageHistory, status: pageStatus, albums: pageAlbums, review: pageReview, cleanup: pageCleanup };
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

async function render() {
  clearTimeout(timer);
  const current = route();
  const make = PAGES[current.page] || pageSoon;
  try {
    badges = await api("/api/v1/ui/badges").catch((e) => { if (e instanceof Unauthorized) throw e; return badges; });
    const content = await make(current);
    $app.replaceChildren(...shell(current, content));
  } catch (e) {
    if (e instanceof Unauthorized) return signIn();
    $app.replaceChildren(...shell(current, h("div", { class: "soon" }, h("p", { class: "err" }, `Couldn't load this page: ${e.message}`))));
  }
  const again = { queue: 5000, status: 30000, review: 30000 }[current.page];
  if (again && !document.hidden) timer = setTimeout(render, again);
}

function head(title, lede, ...tools) {
  return h("div", { class: "head" }, h("h1", {}, title), lede ? h("span", { class: "lede" }, lede) : null, h("div", { class: "tools" }, tools));
}

function table(cols, rows, empty) {
  return h("div", { class: "box" }, h("table", { class: "t" },
    h("thead", {}, h("tr", {}, cols.map(([title, width]) => h("th", { scope: "col", width }, title)))),
    h("tbody", {}, rows.length ? rows : h("tr", {}, h("td", { class: "empty", colspan: cols.length }, empty)))));
}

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
    h("td", {}, trackCell(t)), h("td", {}, stateCell(t)), h("td", {}, sourceCell(t)), h("td", {}, whoCell(t)),
    h("td", {}, t.state === "awaiting_review" ? h("a", { class: "btn small primary", href: "#/wanted/review" }, "Review")
      : t.state === "waiting_for_uploader" ? h("button", { class: "btn small", onclick: () => cancel(t) }, "Cancel") : null)));
  return [
    head("Queue", "Tracks trawlerr is working on, or waiting for someone", h("button", { class: "btn", onclick: render }, "Refresh")),
    table([["Track", "32%"], ["Status", "32%"], ["Source", "14%"], ["Requested by", "14%"], ["", "8%"]], rows, "Nothing in the queue."),
    h("p", { class: "note" }, "Tracks waiting for an uploader or for your review don't hold up other downloads. Refreshes every 5 seconds."),
  ];
}

const HISTORY_FILTERS = [["", "Everything"], ["fetched", "Fetched"], ["in_library", "Already in the library"], ["missed", "Not found or failed"], ["blocked", "Blocked"]];
let historyFilter = "";
async function pageHistory() {
  const box = h("tbody");
  const more = h("button", { class: "btn" }, "Load more");
  let before = null;
  const keep = (t) => !historyFilter || t.state === historyFilter || (historyFilter === "missed" && ["not_found", "failed", "expired"].includes(t.state));
  async function load() {
    const { tracks } = await api(`/api/v1/history?limit=100${before ? `&before=${before}` : ""}`);
    for (const t of tracks.filter(keep)) {
      box.append(h("tr", {}, h("td", {}, h("span", { class: "dim" }, clock(t.updated))), h("td", {}, trackCell(t)), h("td", {}, stateCell(t)), h("td", {}, sourceCell(t)), h("td", {}, whoCell(t))));
    }
    if (tracks.length) before = tracks[tracks.length - 1].updated;
    more.disabled = tracks.length < 100;
    if (!box.children.length) box.append(h("tr", {}, h("td", { class: "empty", colspan: 5 }, "Nothing here yet.")));
  }
  more.addEventListener("click", () => load().catch((e) => toast(e.message, true)));
  await load();
  const filter = h("select", { class: "btn", "aria-label": "Show", onchange: (e) => { historyFilter = e.target.value; render(); } },
    HISTORY_FILTERS.map(([v, label]) => h("option", { value: v, selected: v === historyFilter }, `Show: ${label}`)));
  const cols = [["When", "10%"], ["Track", "28%"], ["Result", "32%"], ["Source", "16%"], ["Requested by", "14%"]];
  return [
    head("History", "Every finished track, newest first", filter),
    h("div", { class: "box" }, h("table", { class: "t" }, h("thead", {}, h("tr", {}, cols.map(([c, w]) => h("th", { scope: "col", width: w }, c)))), box)),
    h("div", {}, more),
  ];
}

// -- system ---------------------------------------------------------------------------------
async function runTask(name) {
  try { await api(`/api/v1/system/tasks/${name}`, { method: "POST" }); toast("Started"); setTimeout(render, 1500); }
  catch (e) { toast(e.message, true); }
}

async function pageStatus() {
  const s = await api("/api/v1/system/status");
  const tone = { ok: ["OK", "ok"], warn: ["Warning", "warn"], error: ["Not answering", "bad"], off: ["Off", "off"] };
  const health = s.health.map((c) => h("tr", {}, h("th", { scope: "row" }, c.name),
    h("td", {}, h("span", { class: `state dot ${(tone[c.state] || tone.off)[1]}` }, (tone[c.state] || tone.off)[0])), h("td", {}, h("span", { class: "dim" }, c.detail))));
  const tasks = s.tasks.map((t) => h("tr", {}, h("th", { scope: "row" }, t.title), h("td", {}, span(t.every_s)), h("td", {}, t.running ? "running now" : clock(t.last)),
    h("td", {}, t.enabled ? clock(t.next) : "off"), h("td", {}, h("button", { class: "btn small", disabled: !t.enabled || t.running, onclick: () => runTask(t.name) }, "Run now"))));
  const a = s.about;
  return [
    head("Status", null, h("button", { class: "btn", onclick: render }, "Check again")),
    h("h2", {}, "Health"),
    table([["Service", "18%"], ["State", "14%"], ["Details", "68%"]], health, ""),
    h("h2", {}, "Background tasks"),
    table([["Task", "34%"], ["Every", "14%"], ["Last run", "18%"], ["Next run", "18%"], ["", "16%"]], tasks, ""),
    h("h2", {}, "About"),
    h("div", { class: "strip" },
      h("span", {}, h("span", { class: "k" }, "Version"), a.version),
      h("span", {}, h("span", { class: "k" }, "Admin"), a.admin || "?"),
      h("span", {}, h("span", { class: "k" }, "Users"), (a.users || []).join(", ") || "?"),
      h("span", {}, h("span", { class: "k" }, "Source"), h("a", { href: a.source, rel: "noreferrer", target: "_blank" }, "github.com/DaCull/trawlerr"))),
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

function albumCell(r) {
  const flag = r.flag ? h("span", { class: `tag ${r.flag}` }, r.flag.toUpperCase()) : null;
  const kids = [h("div", { class: "line" }, h("span", { class: "main" }, r.title), h("span", { class: "dim" }, r.artist), flag || h("span", { class: "dim" }, `· ${r.type || "Album"}`))];
  const canSwitch = ["held", "rejected"].includes(r.state);
  (r.options || []).forEach((o, i) => {
    const studio = (o.why || "").includes("studio");
    kids.push(h("div", { class: "line alt" },
      h("span", {}, studio ? "Studio alternative:" : canSwitch ? "Alternative:" : "Instead of:"), h("span", { class: "keep" }, h("b", {}, o.title), ` · ${o.artist} · ${o.type || "Album"}`),
      canSwitch ? h("button", { class: "btn small outline", onclick: async () => { await albumAction(r.id, { action: "approve", option: i + 1 }, "Approved instead"); render(); } }, "Approve this instead") : null));
  });
  return h("div", { class: "album" }, kids);
}

async function pageAlbums() {
  const { albums, room, admin } = await api(`/api/v1/albums${albumFilter ? `?state=${albumFilter}` : ""}`);
  const rows = albums.map((r) => {
    const [label, tone] = ALBUM_STATES[r.state] || [r.state, "off"];
    const buttons = [];
    if (["held", "rejected"].includes(r.state)) buttons.push(h("button", { class: "btn small primary", onclick: async () => { await albumAction(r.id, { action: "approve" }, "Approved"); render(); } }, "Approve"));
    if (["held", "approved"].includes(r.state)) buttons.push(h("button", { class: "btn small", onclick: async () => { await albumAction(r.id, { action: "reject" }, "Rejected"); render(); } }, "Reject"));
    if (r.state === "imported") buttons.push(h("a", { href: "#/library/cleanup" }, "Loose copy: in Cleanup"));
    return h("tr", {},
      h("td", { class: "pick" }, h("input", { type: "checkbox", value: r.id, "aria-label": `Select ${r.title}`, disabled: !["held", "approved", "rejected"].includes(r.state) })),
      h("td", {}, albumCell(r)),
      h("td", {}, (r.requested_by || []).join(", ")),
      h("td", {}, h("div", { class: "two" }, (r.tracks || []).map((t) => h("span", {}, t.title)))),
      h("td", {}, h("div", { class: "two" }, h("span", { class: `state ${tone}` }, label), r.note ? h("span", { class: "sub" }, r.note) : null)),
      h("td", {}, h("div", { class: "rowbtns" }, buttons)));
  });
  const tbl = h("table", { class: "t" });
  tbl.append(
    h("thead", {}, h("tr", {}, h("th", { class: "pick", scope: "col" }, checkAll(tbl)), ["Album", "Wanted by", "For the track", "State", "Actions"].map((c, i) => h("th", { scope: "col", width: ["38%", "10%", "18%", "18%", "16%"][i] }, c)))),
    h("tbody", {}, rows.length ? rows : h("tr", {}, h("td", { class: "empty", colspan: 6 }, albumFilter ? "No open album requests." : "No album requests yet."))));
  const filter = h("select", { class: "btn", "aria-label": "Show", onchange: (e) => { albumFilter = e.target.value; render(); } },
    [[OPEN_ALBUMS, "Open"], ["held", "Held"], ["searching,adding", "In Lidarr"], ["imported,owned", "Done"], ["rejected,merged,not_found,failed", "Closed"], ["", "Everything"]]
      .map(([v, l]) => h("option", { value: v, selected: v === albumFilter }, `Show: ${l}`)));
  const box = h("div", { class: "box" }, tbl);
  return [
    head("Albums", "Album upgrades waiting at the tracker gate",
      h("button", { class: "btn", onclick: render }, "Refresh"),
      h("button", { class: "btn primary", onclick: () => albumBulk(picked(box), "approve") }, "Approve selected"),
      h("button", { class: "btn", onclick: () => albumBulk(picked(box), "reject") }, "Reject selected"),
      filter),
    h("div", { class: "banner" },
      h("span", {}, `Album requests download on ${admin ? `${admin}'s` : "the admin's"} private-tracker account, within the tracker's rules and ratio. Approve only what you'd fetch yourself.`),
      h("span", { class: "push" }, room === null ? "No caps" : `Room: ${room} now`)),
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
      h("td", {}, i === 0 ? h("span", { class: "state ok" }, "Best") : String(i + 1)),
      h("td", {}, h("div", { class: "two" }, h("span", { class: "file" }, parts.pop()), h("span", { class: "sub file" }, parts.slice(-2).join(" / ")))),
      h("td", {}, c.format),
      h("td", {}, mmss(c.length), lenMark),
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
      cands.length ? h("div", { class: "box" }, h("table", { class: "t" },
        h("thead", {}, h("tr", {}, [["#", "6%"], ["File", "44%"], ["Format", "10%"], ["Length", "9%"], ["Uploader", "19%"], ["", "12%"]].map(([c, w]) => h("th", { scope: "col", width: w }, c)))),
        h("tbody", {}, cands))) : h("p", { class: "note" }, "No files left to offer: try another recording, or cancel."),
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
function cleanupTable(cols, rows, empty) {
  const tbl = h("table", { class: "t" });
  tbl.append(h("thead", {}, h("tr", {}, h("th", { class: "pick", scope: "col" }, rows.some((r) => r.dataset.pick) ? checkAll(tbl) : null), cols.map(([c, w]) => h("th", { scope: "col", width: w }, c)))),
    h("tbody", {}, rows.length ? rows : h("tr", {}, h("td", { class: "empty", colspan: cols.length + 1 }, empty))));
  return h("div", { class: "box" }, tbl);
}
function pickCell(t, can = true) {
  return h("td", { class: "pick" }, can ? h("input", { type: "checkbox", value: t.id, "aria-label": `Select ${t.title}` }) : null);
}
function nameCell(t) {
  return h("div", { class: "two" }, h("span", { class: "main" }, t.title), h("span", { class: "sub" }, t.artist));
}
function row(t, can, ...cells) {
  const r = h("tr", {}, pickCell(t, can), ...cells.map((c) => h("td", {}, c)));
  if (can) r.dataset.pick = "1";
  return r;
}

async function removeSelected(root) {
  const ids = picked(root);
  if (!ids.length) return toast("Tick some tracks first", true);
  const yes = await confirmDialog(`Remove ${ids.length} loose track${ids.length === 1 ? "" : "s"}?`,
    "They leave the loose library and their files are deleted from disk. Superseded copies move playlist entries to the album copy first. This can't be undone.", "Remove", true);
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
    cleanupTable([["Track", "34%"], ["Why", "40%"], ["Then", "26%"]],
      r.purge.map((t) => row(t, Boolean(t.path), nameCell(t), why(t), t.decision?.blocked_for?.length ? `Blocked for ${t.decision.blocked_for.join(", ")}` : h("span", { class: "dim" }, "Can be fetched again"))),
      "Nothing the policy would remove."),
  );
  if (sup.length) {
    body.append(h("h2", {}, "Superseded by an album upgrade"),
      cleanupTable([["Loose copy", "40%"], ["Now on", "60%"]], sup.map((t) => row(t, true, nameCell(t), `${t.album} (album copy); playlists move to it`)), ""));
  }
  if (dups.length) {
    body.append(h("h2", {}, "Duplicate copies"),
      cleanupTable([["Track", "34%"], ["Copy that goes", "40%"], ["Copy that stays", "26%"]],
        dups.map((t) => row(t, t.duplicate === "removable", nameCell(t),
          h("div", { class: "two" }, h("span", { class: "file" }, t.path.split("/").pop()), h("span", { class: "sub" }, t.duplicate === "removable" ? t.why : `Check by hand: ${t.why}`)),
          h("span", { class: "file dim" }, (t.keep || "").split("/").pop()))), ""));
  }
  if (r.upgrade.length) {
    body.append(h("h2", {}, "Worth the whole album"),
      cleanupTable([["Track", "34%"], ["Why", "34%"], ["Album request", "32%"]],
        r.upgrade.map((t) => row(t, false, nameCell(t), why(t),
          t.album?.id ? h("a", { href: "#/wanted/albums" }, `${t.album.title} (${(ALBUM_STATES[t.album.state] || [t.album.state])[0].toLowerCase()})`) : h("span", { class: "dim" }, t.album?.why || "—"))), ""));
  }
  if (r.unjudged.length) {
    body.append(h("details", { class: "more" }, h("summary", {}, `${r.unjudged.length} track${r.unjudged.length === 1 ? "" : "s"} couldn't be judged`),
      cleanupTable([["Track", "40%"], ["Why", "60%"]], r.unjudged.slice(0, 200).map((t) => row(t, false, nameCell(t), t.why)), "")));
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

// -- not built yet ----------------------------------------------------------------------------
const MEANWHILE = {
  loose: "trawlerr cleanup --json",
  blocks: "the blocks API: /api/v1/lifecycle/blocks",
  general: "the config file, trawlerr.toml",
  lifecycle: "trawlerr cleanup --policy",
  gate: "the [gate] section of trawlerr.toml",
};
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
