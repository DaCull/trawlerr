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
const PAGES = { queue: pageQueue, history: pageHistory, status: pageStatus };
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
  const again = { queue: 5000, status: 30000 }[current.page];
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
    h("td", {}, ["awaiting_review", "waiting_for_uploader"].includes(t.state) ? h("button", { class: "btn small", onclick: () => cancel(t) }, "Cancel") : null)));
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

// -- not built yet ----------------------------------------------------------------------------
const MEANWHILE = {
  review: "reckonerr import review <plan>, or trawlerr get --review",
  albums: "trawlerr albums (and --approve / --reject)",
  loose: "trawlerr cleanup --json",
  cleanup: "trawlerr cleanup (and --remove)",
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
