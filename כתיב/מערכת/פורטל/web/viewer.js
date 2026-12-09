/* The shared viewer. One code base for every collection: search, library
   picker, paged results, a record pane, a full-screen page viewer, and the
   reader's own notes and collections.

   Two ways to walk from one record to the next:
     • בסדר המדף — by shelf number inside the record's library, whatever
       search the reader came in from (the default);
     • בתוצאות — through the current search results.
   The buttons, the arrow keys and the full-screen viewer all follow the
   chosen one.

   Everything project-specific lives in an adapter (web/adapters/<name>.js);
   this file never mentions a project by name. */

import { ic, deco, label } from "/web/icons.js";
import { showVersion } from "/web/version.js";
const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
deco();
export const esc = s => String(s ?? "").replace(/[&<>"]/g, c =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
export const num = n => (n == null ? "—" : Number(n).toLocaleString("he-IL"));

const PID = location.pathname.split("/")[2];
const BASE = `/p/${PID}/b`;
const store = {
  get(k, d) { try { const v = localStorage.getItem(`${PID}:${k}`); return v === null ? d : v; } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem(`${PID}:${k}`, v); } catch (e) {} },
};
const withTimeout = (p, ms) => Promise.race([p, new Promise((_, rej) =>
  setTimeout(() => rej(Object.assign(new Error("timeout"), { timeout: true })), ms))]);

const ctx = {
  base: BASE, esc, num, store,
  url: (path, params) => BASE + path + (params ? "?" + new URLSearchParams(params) : ""),
  async json(path, params, opts) {
    const r = await fetch(ctx.url(path, params), opts);
    if (r.status === 502) {
      const e = new Error("backend_down"); e.down = true;
      e.starting = await r.json().then(d => !!d.starting, () => false);
      throw e;
    }
    if (!r.ok) throw new Error((await r.text()).slice(0, 300));
    return r.json();
  },
};

/* The reader's additions, kept by the portal (portal/userdata.py). */
const U = {
  async get(path, params) {
    const r = await fetch(`/api/user/${path}` + (params ? "?" + new URLSearchParams(params) : ""));
    return r.json();
  },
  async post(path, body) {
    const r = await fetch(`/api/user/${path}`, { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const d = await r.json().catch(() => ({ error: "bad response" }));
    if (d.error) throw new Error(d.error);
    return d;
  },
};

let P = null, A = null;
const S = {
  q: "", library: "", f: {}, page: 0, per: 50,
  rows: [], total: 0, capped: false, sel: -1, seq: 0, extra: [],
};
let MODE = store.get("navmode", "shelf");        // "shelf" | "results"
let MARKS = {}, COLS = [];

/* ---------- boot --------------------------------------------------------- */
async function boot() {
  const reg = await fetch("/api/projects").then(r => r.json());
  P = reg.projects.find(p => p.id === PID);
  // Which collections this copy holds — a folder handed over on its own must
  // not link to one it does not have.
  ctx.projects = reg.projects.map(p => p.id);
  if (!P) { $("#pane").innerHTML = '<div class="none">אין פרויקט כזה</div>'; return; }
  document.title = `${P.name} — פורטל הספרייה`;
  document.documentElement.style.setProperty("--pc", P.accent || "");
  $("#pname").textContent = P.name;
  $("#psub").textContent = P.subtitle || "";
  // A lite copy: the catalogue without photographs or PDFs (package/lite.sh).
  ctx.lite = !!P.lite;
  if (ctx.lite) $("#psub").insertAdjacentHTML("beforeend",
    ' <span class="tag dim" title="גרסה מצומצמת: הקטלוג והחיפוש בלבד, בלי צילומים ובלי קובצי PDF">גרסה מצומצמת</span>');
  showVersion($("#pver"), P.version, reg.update_repo, { short: true });
  $("#switch").innerHTML = reg.projects.filter(p => p.id !== PID)
    .map(p => `<a href="/p/${esc(p.id)}/">${esc(p.name)}</a>`).join("");
  A = (await import(`/web/adapters/${P.adapter || P.id}.js`)).default;
  // An adapter may shape its filters by the copy (ctx.lite).
  if (typeof A.filters === "function") A.filters = A.filters(ctx);
  S.per = A.per || 50;
  $("#q").placeholder = A.placeholder || "חיפוש…";
  if (!P.up) showDown(P.starting);
  if (!A.neighbors) MODE = "results";
  paintModeSwitch();

  const params = new URLSearchParams(location.search);
  $("#filters").innerHTML = (A.filters || []).map(f => `
    <select id="f-${f.id}" title="${esc(f.label || "")}">${f.options.map(([v, l]) =>
      `<option value="${esc(v)}">${esc(l)}</option>`).join("")}</select>`).join("");
  for (const f of A.filters || []) {
    const el = $(`#f-${f.id}`);
    el.value = params.get(f.id) ?? store.get("f:" + f.id, f.value ?? "");
    if (el.selectedIndex < 0) el.value = f.value ?? "";
    S.f[f.id] = el.value;
    el.onchange = async () => {
      S.f[f.id] = el.value; store.set("f:" + f.id, el.value);
      NB.clear();
      if (f.libraries) { await loadLibs(); setLib(""); }
      run(true);
    };
  }
  if (params.get("q")) $("#q").value = params.get("q");
  S.q = $("#q").value;
  if (A.libraries) await loadLibs(); else $("#lp").hidden = true;
  if (params.get("library")) setLib(params.get("library"));
  refreshUser();

  let linked = A.deepLink ? await A.deepLink(ctx, params, S).catch(() => null) : null;
  if (!linked && params.get("open")) {
    // From "my additions": the portal kept a snapshot of the row.
    const d = await U.get("row", { project: PID, key: params.get("open") }).catch(() => null);
    linked = d && d.row ? { row: d.row, page: params.get("page") } : { error: "הפריט לא נמצא בהוספות שלך." };
  }
  for (const [k, v] of Object.entries((linked && linked.f) || {})) {
    if (S.f[k] === v) continue;
    S.f[k] = v; $(`#f-${k}`).value = v;
    if ((A.filters.find(f => f.id === k) || {}).libraries) { await loadLibs(); setLib(""); }
  }
  await run(true);
  if (linked && linked.row) openRecord(linked.row, giOf(linked.row), linked.page);
  else if (linked && linked.error) hint(linked.error);
}

function showDown(starting) {
  $("#down").hidden = false;
  if (starting) {
    // Started and still reading its data: say so, and come back by itself.
    $("#down").innerHTML = `<b>השרת של ${esc(P.name)} עדיין עולה</b>
      הוא קורא את הנתונים שלו מהכונן. מכונן איטי או עסוק זה יכול לקחת כמה דקות,
      והדף יתרענן מעצמו כשהשרת יהיה מוכן.
      <div style="margin-top:12px"><a class="btn" href="/">חזרה לבית</a></div>`;
    waitUp();
    return;
  }
  $("#down").innerHTML = `<b>השרת של ${esc(P.name)} אינו עונה</b>
    ${P.problem ? esc(P.problem) + (P.folder ? ` — בתוך התיקייה „${esc(P.folder)}”.` : ".")
      : `הפורטל מעביר בקשות אל <code dir="ltr">${esc(P.backend)}</code>, ושם אף אחד לא מאזין.`}
    <div style="margin-top:12px"><button class="btn" onclick="location.reload()">רענן</button>
    <a class="btn" href="/">חזרה לבית</a></div>`;
}
let waiting = false;
function waitUp() {
  if (waiting) return;
  waiting = true;
  // Reload once it answers. If it stopped without coming up, say so instead
  // (reloading would start it again, and again).
  const t = setInterval(() => fetch("/api/projects").then(r => r.json()).then(r => {
    const p = r.projects.find(x => x.id === PID);
    if (!p) return;
    if (p.up) { clearInterval(t); location.reload(); }
    else if (!p.starting) { clearInterval(t); waiting = false; showDown(false); }
  }).catch(() => {}), 5000);
}
function hint(html) { $("#hint").hidden = !html; $("#hint").innerHTML = html || ""; }

function paintModeSwitch() {
  const box = $("#navmode");
  box.hidden = !A.neighbors;
  box.querySelectorAll("button").forEach(b => b.classList.toggle("on", b.dataset.m === MODE));
}
$$("#navmode button").forEach(b => b.onclick = () => {
  MODE = b.dataset.m; store.set("navmode", MODE); paintModeSwitch();
  if (cur && cur.rec) paintNav();
});

/* ---------- status line --------------------------------------------------- */
let sbarTimer = null, sbarFade = null;
function sbar(state, text) {
  const el = $("#sbar");
  clearInterval(sbarTimer); clearTimeout(sbarFade);
  el.hidden = false; el.className = "sbar" + (state === "run" ? "" : " " + state);
  if (state === "run") {
    const t0 = Date.now();
    const paint = () => {
      const s = (Date.now() - t0) / 1000;
      el.innerHTML = `<span class="spin"></span>${text}` +
        (s >= 1 ? ` <span class="muted">${s.toFixed(0)} שנ׳</span>` : "");
    };
    paint(); sbarTimer = setInterval(paint, 500);
  } else {
    el.innerHTML = text;
    sbarFade = setTimeout(() => {
      el.classList.add("fade");
      sbarFade = setTimeout(() => { el.hidden = true; }, 400);
    }, 3000);
  }
}

/* ---------- library picker ------------------------------------------------ */
let LIBS = [], libSort = store.get("libsort", "size");
async function loadLibs() {
  LIBS = [];
  try { LIBS = await A.libraries(ctx, S.f); } catch (e) { if (e.down) showDown(e.starting); }
}
function setLib(name) {
  S.library = name;
  const x = LIBS.find(h => h.name === name);
  $("#lplbl").textContent = name
    ? `${name} (${num(x ? x.n : 0)}${x && x.dl != null ? ", הורדו " + num(x.dl) : ""})`
    : "כל הספריות";
  $("#lpbtn").title = name ? name + (x && x.en ? " — " + x.en : "") : "";
}
// Records, and when the backend sends them (Ktiv), scanned and downloaded
// (scanned with its scan PDF here).
function libCounts(h) {
  if (h.dl == null) return num(h.n);
  return `<span title="רשומות">${num(h.n)}</span>` +
    ` · <span title="סרוקים">סרוקים ${num(h.sc)}</span>` +
    ` · <b class="dl" title="סרוקים שה-PDF שלהם נמצא אצלנו">הורדו ${num(h.dl)}</b>`;
}
function paintLibs() {
  const q = $("#lpq").value.trim().toLowerCase();
  let l = LIBS.filter(h => !q || h.name.toLowerCase().includes(q) ||
                           (h.en || "").toLowerCase().includes(q));
  l = l.slice().sort(libSort === "abc"
    ? (a, b) => a.name.localeCompare(b.name, "he", { sensitivity: "base" })
    : (a, b) => b.n - a.n);
  const all = q ? "" : `<div data-n="" class="${S.library ? "" : "sel"}"><span>כל הספריות</span></div>`;
  const cut = l.slice(0, 400);
  $("#lplist").innerHTML = all + (cut.length ? cut.map(h => `
      <div data-n="${esc(h.name)}" class="${h.name === S.library ? "sel" : ""}" role="option">
        <span>${esc(h.name)}${h.en && h.en !== h.name ? `<span class="en">${esc(h.en)}</span>` : ""}</span>
        <small>${libCounts(h)}</small></div>`).join("")
    : '<div class="muted" style="cursor:default">לא נמצאה ספרייה</div>') +
    (l.length > cut.length ? `<div class="muted" style="cursor:default">ועוד ${num(l.length - cut.length)} — הקלד כדי לצמצם</div>` : "");
  $$(".lpsort button").forEach(b => b.classList.toggle("on", b.dataset.s === libSort));
  const first = $("#lplist div[data-n]");
  if (first && q) first.classList.add("hi");
}
function openLibs(on) {
  $("#lp").classList.toggle("open", on);
  if (!on) return;
  $("#lpq").value = ""; paintLibs(); $("#lpq").focus();
  const s = $("#lplist .sel"); if (s) s.scrollIntoView({ block: "nearest" });
}
function pickLib(name) { setLib(name); openLibs(false); run(true); }
$("#lpbtn").onclick = () => openLibs(!$("#lp").classList.contains("open"));
$("#lpq").oninput = paintLibs;
$("#lpq").addEventListener("keydown", e => {
  const items = $$("#lplist div[data-n]");
  let k = items.findIndex(x => x.classList.contains("hi"));
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    if (k >= 0) items[k].classList.remove("hi");
    k = Math.max(0, Math.min(items.length - 1, k + (e.key === "ArrowDown" ? 1 : -1)));
    if (items[k]) { items[k].classList.add("hi"); items[k].scrollIntoView({ block: "nearest" }); }
  } else if (e.key === "Enter") {
    e.preventDefault(); const it = items[k >= 0 ? k : 0]; if (it) pickLib(it.dataset.n);
  } else if (e.key === "Escape") { e.preventDefault(); openLibs(false); $("#lpbtn").focus(); }
});
$("#lplist").onclick = e => { const d = e.target.closest("div[data-n]"); if (d) pickLib(d.dataset.n); };
$$(".lpsort button").forEach(b => b.onclick = () => {
  libSort = b.dataset.s; store.set("libsort", libSort); paintLibs(); $("#lpq").focus();
});
document.addEventListener("click", e => { if (!e.target.closest("#lp")) openLibs(false); });

/* ---------- results --------------------------------------------------------
   Pages of results are cached and the next one is fetched in the background
   as soon as a page is shown, so "הבא" is normally instant. A request that
   hangs is given up after a minute with a retry button, instead of leaving
   the list stuck. */
const query = (offset, limit) => ({ q: S.q, library: S.library, f: { ...S.f }, offset, limit });
const RC = new Map();
function fetchPage(offset, limit = S.per) {
  const qy = query(offset, limit), key = JSON.stringify(qy);
  if (!RC.has(key)) {
    const p = withTimeout(A.search(ctx, qy), 60000);
    RC.set(key, p);
    p.catch(() => RC.delete(key));          // a failure must not be cached
    if (RC.size > 40) RC.delete(RC.keys().next().value);
  }
  return RC.get(key);
}

async function run(reset = true) {
  if (reset) { S.page = 0; S.sel = -1; }
  const mine = ++S.seq, t0 = Date.now();
  sbar("run", "מחפש…");
  $("#list").classList.add("busy");
  const extraP = S.q && S.page === 0
    ? U.get("search", { project: PID, q: S.q }).catch(() => []) : Promise.resolve([]);
  let d;
  try { d = await fetchPage(S.page * S.per); }
  catch (e) {
    if (mine !== S.seq) return;
    $("#list").classList.remove("busy");
    if (e.starting) sbar("run", "השרת עדיין עולה…");
    else sbar("err", e.timeout ? "<b>✕</b> השרת לא ענה תוך דקה" : "<b>✕</b> החיפוש נכשל");
    if (e.down) showDown(e.starting);
    $("#list").innerHTML = `<div class="none">${e.timeout ? "השרת לא ענה בזמן."
      : e.starting ? "התוצאות יופיעו כשהשרת יסיים לעלות." : "טעינת התוצאות נכשלה."}
      <div style="margin-top:12px"><button class="btn" id="retry">נסה שוב</button></div></div>`;
    $("#retry").onclick = () => run(false);
    return;
  }
  if (mine !== S.seq) return;          // a slower earlier search must not win
  $("#list").classList.remove("busy");
  S.rows = d.rows || []; S.total = d.total || 0; S.capped = !!d.capped;
  const seen = new Set(S.rows.map(r => r.key));
  S.extra = (await extraP).filter(r => r && !seen.has(r.key));
  hint(d.hint || "");
  const shown = num(S.total) + (S.capped ? "+" : "");
  $("#count").textContent = `${shown} תוצאות` + (S.extra.length ? ` · ${num(S.extra.length)} בהוספות שלך` : "");
  sbar("done", `<b>✓ החיפוש הסתיים</b> · ${S.total ? shown + " תוצאות" : "לא נמצאו תוצאות"}` +
               ` <span class="muted">· ${((Date.now() - t0) / 1000).toFixed(1)} שנ׳</span>`);
  paintList();
  $("#list").scrollTop = 0;
  // Next page in the background.
  if ((S.page + 1) * S.per < S.total) fetchPage((S.page + 1) * S.per).catch(() => {});
}

/* The sub line; a shelfmark at its head is an identifier, not prose, and is
   set in mono. The adapter says which part it is (row.shelf). */
function subHTML(r) {
  const sub = r.sub || "";
  if (r.shelf && sub.startsWith(r.shelf))
    return `<span class="sm">${esc(r.shelf)}</span>${esc(sub.slice(r.shelf.length))}`;
  return esc(sub);
}
function itemHTML(r, attr) {
  const on = PICK.has(r.key);
  return `<div class="item${attr.sel ? " sel" : ""}${on ? " picked" : ""}" ${attr.data}>
      <input type="checkbox" class="pick" title="סמן (Shift — טווח, ⌘/Ctrl+לחיצה על השורה — סימון)"
        aria-label="סמן את ${esc(r.title || "")}"${on ? " checked" : ""}>
      <b>${esc(r.title || "—")}</b>
      ${r.sub ? `<div class="sub">${subHTML(r)}</div>` : ""}
      <div class="tags">${tagsHTML((r.tags || []).concat(userTags(r.key)))}</div>
    </div>`;
}
function paintList() {
  const l = $("#list");
  if (SHOWPICK) return paintPicked();
  const extra = S.extra.length ? `<div class="mine-hits"><div class="mh">נמצא בהוספות שלך
      <span class="muted">— ההערות והמאגרים שהוספת (${num(S.extra.length)})</span></div>
      ${S.extra.map((r, i) => itemHTML(r, { data: `data-x="${i}"`, sel: cur && cur.row.key === r.key })).join("")}</div>` : "";
  if (!S.rows.length && !extra) { l.innerHTML = '<div class="none">לא נמצאו תוצאות</div>' + bulkHTML(); wireBulk(l); return; }
  l.innerHTML = extra + (S.rows.length ? pagerHTML("top") + S.rows.map((r, i) =>
    itemHTML(r, { data: `data-i="${i}"`, sel: i === S.sel })).join("") + pagerHTML("bot") : "") + bulkHTML();
  l.querySelectorAll(".item[data-i]").forEach(el => el.onclick = e => {
    if (pickClick(e, el)) return;
    show(+el.dataset.i);
  });
  l.querySelectorAll(".item[data-x]").forEach(el => el.onclick = e => {
    if (pickClick(e, el)) return;
    $$(".item").forEach(e => e.classList.remove("sel")); el.classList.add("sel");
    S.sel = -1; openRecord(S.extra[+el.dataset.x], -1);
  });
  wirePager(l);
  wireBulk(l);
}
const rowOf = el => el.dataset.i != null ? S.rows[+el.dataset.i]
  : el.dataset.x != null ? S.extra[+el.dataset.x] : [...PICK.values()][+el.dataset.s];

/* ---------- multi-select: mark several records, act on all of them ---------
   The marks are kept by key across pages and across searches (search, mark,
   search again, mark more), until the reader clears them. */
const PICK = new Map();                // key -> row, in the order marked
let SHOWPICK = false, lastPick = null; // lastPick: the row element of the last click, for Shift
function setPick(row, on) {
  if (!row) return;
  if (on) PICK.set(row.key, row); else PICK.delete(row.key);
}
/* Handles a click on a row that is about marking, not opening. */
function pickClick(e, el) {
  const box = e.target.closest(".pick");
  if (!box && !(e.metaKey || e.ctrlKey)) return false;
  const on = box ? box.checked : !PICK.has(rowOf(el).key);
  const all = [...$$("#list .item")];
  if (e.shiftKey && lastPick && all.includes(lastPick)) {
    const [a, b] = [all.indexOf(lastPick), all.indexOf(el)].sort((x, y) => x - y);
    for (const it of all.slice(a, b + 1)) setPick(rowOf(it), on);
  } else setPick(rowOf(el), on);
  lastPick = el;
  if (SHOWPICK && !on) return paintPicked(), true;
  syncPicks();
  return true;
}
function syncPicks() {
  $$("#list .item").forEach(it => {
    const r = rowOf(it), on = !!r && PICK.has(r.key);
    it.classList.toggle("picked", on);
    const b = it.querySelector(".pick"); if (b) b.checked = on;
  });
  repaintBulk();
}
const pageAll = () => S.rows.length > 0 && S.rows.every(r => PICK.has(r.key));
function repaintBulk() {
  const bar = $("#bulk");
  if (bar) { bar.outerHTML = bulkHTML(); wireBulk($("#list")); }
  $$("#list [data-b=page]").forEach(b => b.checked = pageAll());
}
/* At the foot of the list, floating over it: appearing or growing must not
   push the rows away from under the mouse (a Shift+click would miss). */
function bulkHTML() {
  const n = PICK.size, recent = COLS[0];
  if (!n) return `<div id="bulk" hidden></div>`;
  return `<div id="bulk" class="bulk">
      <b class="bn">${num(n)} נבחרו</b>
      <button class="btn pri" data-b="col">${label("◆ הוסף למאגר…")}</button>
      ${recent ? `<button class="btn" data-b="quick" title="הוספה בלחיצה אחת למאגר האחרון שהשתמשת בו">${label(`◆ ל"${esc(recent.name)}"`)}</button>` : ""}
      <button class="btn" data-b="note" title="אותו מידע נרשם על כל אחד מהנבחרים">${label("✎ מידע לכולם")}</button>
      <button class="btn" data-b="copy" title="העתק את רשימת הנבחרים (כותרת ומדף) ללוח">${label("⧉ העתק רשימה")}</button>
      ${A.downloads ? `<button class="btn" data-b="dl" title="מוריד את הקבצים של כל הנבחרים, כמו כפתור ההורדה של כתב יד אחד. בפעם הראשונה הדפדפן שואל אם לאפשר כמה הורדות מהאתר.">${label("⤓ הורד")}</button>` : ""}
      <button class="btn" data-b="show">${SHOWPICK ? "→ חזרה לתוצאות" : "הצג רק נבחרים"}</button>
      <button class="lnk" data-b="clear">נקה בחירה</button></div>`;
}
function wireBulk(l) {
  l.querySelectorAll("[data-b=page]").forEach(b => b.onchange = () => {
    for (const r of S.rows) setPick(r, b.checked); syncPicks();
  });
  const bar = l.querySelector("#bulk");
  if (!bar) return;
  const targets = () => [...PICK.values()].map(r => target(r));
  const act = {
    col: () => colDialog(targets()),
    quick: () => addToCollection(targets(), { collection_id: COLS[0].id }),
    note: () => noteDialog(targets()),
    copy: async () => {
      const text = [...PICK.values()].map(r => [r.title, r.sub].filter(Boolean).join(" — ")).join("\n");
      try { await navigator.clipboard.writeText(text); toast(`הועתקו ${num(PICK.size)} שורות`); }
      catch (e) { prompt("העתק את הרשימה:", text); }
    },
    dl: e => downloadPicked(e.currentTarget),
    show: () => { SHOWPICK = !SHOWPICK; paintList(); $("#list").scrollTop = 0; },
    clear: () => { PICK.clear(); if (SHOWPICK) { SHOWPICK = false; paintList(); } else syncPicks(); },
  };
  bar.querySelectorAll("[data-b]").forEach(b => b.onclick = e => act[b.dataset.b](e));
}
/* Download the files of every marked record, one after another, the same
   files a record's own download button gives (Ktiv: the PDF; Genizah: the
   photo, or the item's ZIP). Records with nothing to download are counted
   and reported, not silently dropped. */
let downloading = false;
async function downloadPicked(btn) {
  if (downloading) return;
  downloading = true;
  const rows = [...PICK.values()];
  let saved = 0, none = 0, failed = 0;
  const say = k => sbar("run", `מוריד… ${num(k)} / ${num(rows.length)}`);
  if (btn) btn.disabled = true;
  try {
    for (let k = 0; k < rows.length; k++) {
      say(k + 1);
      let files;
      try { files = await withTimeout(A.downloads(ctx, rows[k]), 30000); }
      catch (e) { failed++; continue; }
      if (!files || !files.length) { none++; continue; }
      for (const f of files) {
        const a = document.createElement("a");
        a.href = f.href; if (f.name) a.download = f.name; a.style.display = "none";
        document.body.appendChild(a); a.click(); a.remove();
        saved++;
        // Back-to-back clicks get dropped by the browser.
        await new Promise(r => setTimeout(r, 600));
      }
    }
  } finally {
    downloading = false;
    const b = $('#bulk [data-b="dl"]'); if (b) b.disabled = false;
  }
  const extra = [none && `${num(none)} בלי קובץ להורדה`, failed && `${num(failed)} נכשלו`].filter(Boolean).join(" · ");
  sbar(failed ? "err" : "done", `<b>${saved ? "✓" : "✕"} ${saved ? `ירדו ${num(saved)} קבצים` : "לא ירד אף קובץ"}</b>` +
       (extra ? ` <span class="muted">· ${extra}</span>` : ""));
}
/* The marked records themselves, wherever they were found. */
function paintPicked() {
  const l = $("#list"), rows = [...PICK.values()];
  if (!rows.length) SHOWPICK = false;
  if (!SHOWPICK) return paintList();
  l.innerHTML = `<div class="mh pickhead">הנבחרים (${num(rows.length)}) — מכל החיפושים</div>` +
    rows.map((r, i) => itemHTML(r, { data: `data-s="${i}"`, sel: cur && cur.row.key === r.key })).join("") + bulkHTML();
  l.querySelectorAll(".item[data-s]").forEach(el => el.onclick = e => {
    if (pickClick(e, el)) return;
    $$(".item").forEach(x => x.classList.remove("sel")); el.classList.add("sel");
    S.sel = -1; const r = rowOf(el); openRecord(r, giOf(r));
  });
  wireBulk(l);
}
const tagsHTML = tags => tags.map(t =>
  `<span class="tag ${esc(t.kind || "")}"${t.title ? ` title="${esc(t.title)}"` : ""}>${esc(t.text)}</span>`).join("");
function userTags(key) {
  const m = MARKS[key];
  if (!m) return [];
  const t = m.collections.map(c => ({ text: c, kind: "user", title: "במאגר שלך" }));
  if (m.notes) t.unshift({ text: m.notes === 1 ? "הערה" : m.notes + " הערות", kind: "user", title: "הערות שהוספת" });
  return t;
}

const lastPage = () => Math.max(0, Math.ceil(S.total / S.per) - 1);
function pagerHTML(where) {
  const n = lastPage() + 1, end = S.page >= lastPage();
  return `<div class="pager ${where}">
    ${where === "top" ? `<label class="ball" title="סמן או בטל את כל השורות בעמוד הזה (לפעולה על כמה כתבי יד יחד)">
      <input type="checkbox" data-b="page"${pageAll() ? " checked" : ""}> כל העמוד</label>` : ""}
    <button class="ib" data-go="first" title="עמוד ראשון" aria-label="עמוד ראשון" ${S.page ? "" : "disabled"}>${ic("first")}</button>
    <button class="ib" data-go="prev" title="העמוד הקודם" aria-label="העמוד הקודם" ${S.page ? "" : "disabled"}>${ic("prev")}</button>
    עמוד <input type="number" min="1" max="${n}" value="${S.page + 1}" aria-label="מספר עמוד">
    מתוך ${num(n)}${S.capped ? "+" : ""}
    <span class="rng">${num(S.page * S.per + 1)}–${num(Math.min((S.page + 1) * S.per, S.total))}</span>
    <button class="ib" data-go="next" title="העמוד הבא" aria-label="העמוד הבא" ${end ? "disabled" : ""}>${ic("next")}</button>
    <button class="ib" data-go="last" title="עמוד אחרון" aria-label="עמוד אחרון" ${end ? "disabled" : ""}>${ic("last")}</button>
  </div>`;
}
function wirePager(l) {
  l.querySelectorAll(".pager button[data-go]").forEach(b => b.onclick = () =>
    goPage({ first: 0, prev: S.page - 1, next: S.page + 1, last: lastPage() }[b.dataset.go]));
  l.querySelectorAll(".pager input").forEach(inp => inp.addEventListener("keydown", e => {
    if (e.key === "Enter") goPage(+inp.value - 1);
  }));
}
async function goPage(n) {
  n = Math.max(0, Math.min(lastPage(), n | 0));
  if (n === S.page) return;
  S.page = n; S.sel = -1;
  await run(false);
}
function giOf(row) {
  const i = S.rows.findIndex(r => r.key === row.key);
  return i >= 0 ? S.page * S.per + i : -1;
}

/* ---------- walking: results or shelf order ------------------------------- */
let stepping = false;
async function stepResults(dir) {
  if (S.sel < 0) {
    // Opened from outside the list (shelf walk, a link): start from its place
    // in the results if it has one, else from the top.
    const gi = cur ? giOf(cur.row) : -1;
    if (gi >= 0) S.sel = gi - S.page * S.per; else { if (S.rows.length) show(0); return; }
  }
  const gi = S.page * S.per + S.sel + dir;
  if (gi < 0 || gi >= S.total) return;
  const want = Math.floor(gi / S.per);
  if (want !== S.page) { S.page = want; await run(false); }
  show(gi - S.page * S.per);
}

const NB = new Map();                  // row.key -> neighbours promise
function neighbours(row) {
  if (!NB.has(row.key)) {
    const p = A.neighbors(ctx, row, S.f, 10);
    NB.set(row.key, p); p.catch(() => NB.delete(row.key));
    if (NB.size > 300) NB.delete(NB.keys().next().value);
  }
  return NB.get(row.key);
}
async function stepShelf(dir) {
  if (!cur) { if (S.rows.length) show(0); return; }
  const nb = await neighbours(cur.row);
  const next = (dir > 0 ? nb.next : nb.prev)[0];
  if (!next) { sbar("done", dir > 0 ? "זה המדף האחרון בספרייה" : "זה המדף הראשון בספרייה"); return; }
  const gi = giOf(next);
  S.sel = gi >= 0 ? gi - S.page * S.per : -1;
  $$(".item[data-i]").forEach(e => e.classList.toggle("sel", +e.dataset.i === S.sel));
  const it = S.sel >= 0 && $(`.item[data-i="${S.sel}"]`); if (it) it.scrollIntoView({ block: "nearest" });
  openRecord(next, gi);
}
async function step(dir, mode = MODE) {
  if (stepping) return;
  stepping = true;
  try { await (mode === "shelf" && A.neighbors ? stepShelf(dir) : stepResults(dir)); }
  catch (e) { sbar("err", "<b>✕</b> המעבר נכשל"); }
  finally { stepping = false; }
}

/* ---------- record pane --------------------------------------------------- */
let cur = null;                        // {row, rec, gi, shelf}
function show(i) {
  S.sel = i;
  $$(".item[data-i]").forEach(e => e.classList.toggle("sel", +e.dataset.i === i));
  $$(".item[data-x]").forEach(e => e.classList.remove("sel"));
  const it = $(`.item[data-i="${i}"]`); if (it) it.scrollIntoView({ block: "nearest" });
  openRecord(S.rows[i], S.page * S.per + i);
}

async function openRecord(row, gi, pageHint) {
  const key = row.key;
  cur = { row, rec: null, gi, shelf: null };
  $("#pane").innerHTML = `<div id="nav" class="nav"></div>
    <div class="rec-head"><h2>${esc(row.title || "—")}</h2>
      ${row.sub ? `<div class="rec-sub">${subHTML(row)}</div>` : ""}</div>
    <div class="none"><span class="spin"></span> טוען…</div>`;
  paintNav();
  loadShelf(row);
  let rec;
  try { rec = await A.record(ctx, row); }
  catch (e) {
    if (cur.row.key !== key) return;
    $("#pane").lastElementChild.outerHTML = '<div class="note err">טעינת הפריט נכשלה</div>';
    return;
  }
  if (!cur || cur.row.key !== key) return;
  cur.rec = rec;
  paintRecord(row, rec);
  if (pageHint != null && pageHint !== "") {
    const pages = await pagesOf(row);
    const k = typeof pageHint === "number" ? pageHint : pages.findIndex(p => String(p.id) === String(pageHint));
    if (k >= 0) openReel(row, k);
  }
}

async function loadShelf(row) {
  if (!A.neighbors) return;
  try {
    const nb = await neighbours(row);
    if (!cur || cur.row.key !== row.key) return;
    cur.shelf = nb; paintNav();
    // The next record's neighbours too, so the next click is instant.
    if (nb.next[0]) neighbours(nb.next[0]).catch(() => {});
  } catch (e) { /* the bar just stays without shelf numbers */ }
}

/* Two rows: shelf order and search results. The one the arrow keys follow is
   marked; either can be clicked at any time. */
function paintNav() {
  const box = $("#nav");
  if (!box || !cur) return;
  const gi = cur.gi >= 0 ? cur.gi : giOf(cur.row);
  const rows = [];
  if (A.neighbors) {
    const sh = cur.shelf;
    const pos = sh && sh.pos != null ? `${num(sh.pos + 1)} מתוך ${num(sh.total)}` : sh ? "מחוץ לסינון הנוכחי" : "…";
    rows.push(`<div class="navrow${MODE === "shelf" ? " on" : ""}">
      <span class="lbl" title="לפי מספרי המדף בספרייה, בלי קשר לחיפוש">בסדר המדף</span>
      <button class="ib" data-nav="shelf:-1" aria-label="הקודם בסדר המדף" ${sh && !sh.prev.length ? "disabled" : ""} title="${sh && sh.prev[0] ? "הקודם: " + esc(sh.prev[0].title) : "הקודם"}">${ic("prev")}</button>
      <span class="pos">${pos}${sh && sh.scope ? ` · <span class="muted">${esc(sh.scope)}</span>` : ""}</span>
      <button class="ib" data-nav="shelf:1" aria-label="הבא בסדר המדף" ${sh && !sh.next.length ? "disabled" : ""} title="${sh && sh.next[0] ? "הבא: " + esc(sh.next[0].title) : "הבא"}">${ic("next")}</button></div>`);
  }
  rows.push(`<div class="navrow${MODE === "results" || !A.neighbors ? " on" : ""}">
      <span class="lbl">בתוצאות החיפוש</span>
      <button class="ib" data-nav="results:-1" title="הקודם" aria-label="הקודם בתוצאות" ${gi > 0 ? "" : "disabled"}>${ic("prev")}</button>
      <span class="pos">${gi >= 0 ? `${num(gi + 1)} מתוך ${num(S.total)}${S.capped ? "+" : ""}` : "<span class=muted>אינו בתוצאות</span>"}</span>
      <button class="ib" data-nav="results:1" title="הבא" aria-label="הבא בתוצאות" ${gi >= 0 && gi < S.total - 1 ? "" : (gi < 0 && S.rows.length ? "" : "disabled")}>${ic("next")}</button></div>`);
  box.innerHTML = rows.join("");
  box.querySelectorAll("[data-nav]").forEach(b => b.onclick = () => {
    const [m, d] = b.dataset.nav.split(":"); step(+d, m);
  });
}

function paintRecord(row, rec) {
  const pdf = rec.pdf;
  const h = [`<div id="nav" class="nav"></div>`];
  h.push(`<div class="rec-head" data-ctx="record"><h2>${esc(rec.title || row.title || "—")}</h2>
    ${(rec.sub ?? row.sub) ? `<div class="rec-sub">${subHTML({ ...row, sub: rec.sub ?? row.sub })}</div>` : ""}
    ${(rec.tags || row.tags || []).length ? `<div class="rec-tags">${tagsHTML(rec.tags || row.tags)}</div>` : ""}</div>`);
  if (rec.note) h.push(`<div class="note">${rec.note}</div>`);
  // One row of buttons: the record's actions (the primary one first, the only
  // emphasised button here), the PDF's view controls, then the reader's own
  // (filled by paintMine) as quiet text buttons. Nothing appears twice.
  const acts = (rec.actions || []).map((a, k) => [a, k]).sort((x, y) => !!y[0].primary - !!x[0].primary);
  // With no primary action of its own, viewing the scans is the record's
  // main action.
  const pagesPri = rec.pages && rec.pages.onDemand && !acts.some(([a]) => a.primary);
  h.push(`<div class="actions">${acts.map(([a, k]) =>
    a.href ? `<a class="btn${a.primary ? " pri" : ""}" href="${esc(a.href)}"${a.download != null ? ` download="${esc(a.download)}"` : ""}${a.newTab ? ' target="_blank" rel="noopener"' : ""}${a.title ? ` title="${esc(a.title)}"` : ""}>${label(esc(a.label))}</a>`
           : `<button class="btn${a.primary ? " pri" : ""}" data-act="${k}">${label(esc(a.label))}</button>`).join("")}${pdf ? `<button class="btn" id="pdfFullTop" title="הצגת כתב היד על כל המסך (F)">${ic("maximize")}<span>מסך מלא</span></button>
      <a class="btn" href="${esc(pdf.src)}" target="_blank" rel="noopener" title="פתח את ה-PDF בכרטיסייה חדשה">${ic("external")}<span>כרטיסייה חדשה</span></a>` : ""}<span id="minebtns" class="minebtns"></span><span class="msg" id="actmsg"></span></div>`);
  h.push(`<div id="mine" class="mine"></div>`);
  if (rec.facts && rec.facts.length) h.push(`<div class="facts">${rec.facts.map(f =>
    `<div class="fld"><div class="lbl">${esc(f.label)}</div><div class="val">${f.html ?? esc(f.value)}</div></div>`).join("")}</div>`);
  if (pdf) h.push(`<div class="pdfwrap" id="pdfwrap"><div class="bar">
      <span class="name">${esc(pdf.name || "")}</span></div>
      <embed src="${esc(pdf.src)}" type="application/pdf"></div>`);
  else if (rec.emptyMedia) h.push(`<div class="notice file">${rec.emptyMedia}</div>`);
  if (rec.pages) {
    h.push(`<div id="pagesBox">${rec.pages.onDemand
      ? `<div class="actions"><button class="btn${pagesPri ? " pri" : ""}" id="loadPages">${pagesPri ? "" : ic("images")}<span>${esc(rec.pages.onDemand)}</span></button></div>`
      : `<div class="none"><span class="spin"></span></div>`}</div>`);
  }
  if (rec.files && rec.files.length) h.push(`<h3 class="sh">${esc(rec.filesTitle || "קבצים")}</h3>` +
    rec.files.map(f => `<div class="files"><a href="${esc(f.href)}" target="_blank" rel="noopener">${label(esc(f.label))}</a></div>`).join(""));
  h.push(`<div id="sections">${rec.sections ? sectionsHTML(rec.sections) : ""}</div>`);
  if (rec.links && rec.links.length) h.push(`<div class="links">${rec.links.map(l =>
    `<a href="${esc(l.href)}"${l.internal ? "" : ' target="_blank" rel="noopener"'}>${label(esc(l.label))}</a>`).join("")}</div>`);
  $("#pane").innerHTML = h.join("");
  $("#pane").scrollTop = 0;
  paintNav();
  paintMine();
  wireSections();
  for (const id of ["#pdfFullTop"]) {
    const b = $(id);
    if (b) b.onclick = () => toggleFs($("#pdfwrap"));
  }
  $$("#pane [data-act]").forEach(b => b.onclick = () =>
    rec.actions[+b.dataset.act].run(ctx, b, $("#actmsg")));
  if (rec.pages) {
    const lp = $("#loadPages");
    if (lp) lp.onclick = () => paintThumbs(row);
    else paintThumbs(row);
  }
  if (rec.lateSections) rec.lateSections.then(s => {
    if (cur && cur.row.key === row.key) { $("#sections").innerHTML = sectionsHTML(s); wireSections(); }
  }).catch(() => {
    if (cur && cur.row.key === row.key)
      $("#sections").innerHTML = '<div class="note err">טעינת המידע הקטלוגי נכשלה</div>';
  });
}

const THUMBS_FIRST = 120;
async function paintThumbs(row) {
  const box = $("#pagesBox");
  box.innerHTML = '<div class="none"><span class="spin"></span> טוען עמודים…</div>';
  let pages;
  try { pages = await pagesOf(row); }
  catch (e) { box.innerHTML = '<div class="note err">טעינת רשימת העמודים נכשלה.</div>'; return; }
  if (!cur || cur.row.key !== row.key) return;
  if (!pages.length) { box.innerHTML = `<div class="note">${cur.rec.pages.emptyText || "אין צילומים לפריט זה."}</div>`; return; }
  const extra = cur.rec.pages.toolbar ? cur.rec.pages.toolbar(pages) : "";
  const tile = (p, k) => `<div class="thumb" data-k="${k}" data-ctx="page"><img loading="lazy" src="${esc(p.thumb)}" alt="">
      <span class="badge" data-badge="${esc(String(p.id))}" hidden></span>
      <div class="c" title="${esc(p.caption || "")}">${esc(p.label || p.caption || k + 1)}</div></div>`;
  box.innerHTML = `<h3 class="sh">${esc(cur.rec.pages.title || "צילומים")} <small class="muted">— ${num(pages.length)} · לחיצה פותחת במסך מלא · לחיצה ימנית להוספת מידע או למאגר</small></h3>
    ${extra ? `<div class="actions" style="margin:0 0 14px">${extra.replace(/>\s*⤓\s*/, ">" + ic("download") + " ")}</div>` : ""}
    <div class="thumbs">${pages.slice(0, THUMBS_FIRST).map(tile).join("")}</div>
    ${pages.length > THUMBS_FIRST ? `<div class="more"><button class="btn" id="moreThumbs">הצג את כל ${num(pages.length)} העמודים</button></div>` : ""}`;
  const grid = box.querySelector(".thumbs");
  grid.onclick = e => { const t = e.target.closest(".thumb"); if (t) openReel(row, +t.dataset.k); };
  const more = $("#moreThumbs");
  if (more) more.onclick = () => { grid.innerHTML = pages.map(tile).join(""); more.remove(); paintBadges(); };
  paintBadges();
}

function fieldsHTML(fields) {
  return fields.map(f => `<div class="fld"><div class="lbl">${esc(f.label)}</div>
    <div class="val">${f.html != null ? f.html : (f.values || [f.value]).map(v => `<div>${esc(v)}</div>`).join("")}</div></div>`).join("");
}
function sectionsHTML(secs) {
  return secs.filter(Boolean).map(s => {
    let inner = "", count = 0;
    if (s.fields && s.fields.length) { inner += fieldsHTML(s.fields); count += s.fields.length; }
    for (const g of s.groups || []) {
      inner += (g.title ? `<div class="grp">${esc(g.title)}</div>` : "") + fieldsHTML(g.fields);
      count += g.fields.length;
    }
    if (s.notes && s.notes.length) { inner += `<ol class="notes">${s.notes.map(n => `<li>${esc(n)}</li>`).join("")}</ol>`; count += s.notes.length; }
    if (s.table && s.table.rows.length) {
      inner += `<div class="tbl"><table>${s.table.head ? `<thead><tr>${s.table.head.map(x => `<th>${esc(x)}</th>`).join("")}</tr></thead>` : ""}
        <tbody>${s.table.rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
      count += s.table.rows.length;
    }
    if (s.text) { inner += `<div class="txt">${s.text}</div>`; count = count || 1; }
    if (!inner) return "";
    const open = store.get("acc:" + s.id, s.open === false ? "0" : "1") === "1";
    return `<details class="acc" data-sec="${esc(s.id)}"${open ? " open" : ""}>
      <summary>${esc(s.title)}<span class="cnt">${s.countLabel ? esc(s.countLabel) : num(count) + " שדות"}</span></summary>
      <div class="body">${inner}</div></details>`;
  }).join("");
}
function wireSections() {
  $$("#pane details.acc").forEach(el => el.addEventListener("toggle", () =>
    store.set("acc:" + el.dataset.sec, el.open ? "1" : "0")));
}
function toggleFs(el) {
  try {
    if (document.fullscreenElement) document.exitFullscreen();
    else el.requestFullscreen().catch(() => {
      const m = $("#actmsg");
      if (m) m.textContent = "הדפדפן לא אישר מסך מלא — נסה F11 או ⌃⌘F";
    });
  } catch (e) {}
}

/* ---------- my additions: notes and collections ---------------------------- */
async function refreshUser() {
  try {
    [MARKS, COLS] = await Promise.all([U.get("marks", { project: PID }), U.get("collections", { project: PID })]);
  } catch (e) { MARKS = {}; COLS = []; }
}
const snap = row => ({ key: row.key, title: row.title, sub: row.sub, tags: row.tags, raw: row.raw });
const pageSnap = p => p ? { id: p.id, label: p.label, caption: p.caption, thumb: p.thumb, src: p.src } : null;
function target(row, page) {
  const pages = PAGES.get(row.key);
  return { project: PID, key: row.key, page: page ? String(page.id) : "",
           row: snap(row), pageinfo: pageSnap(page),
           thumb: page ? page.thumb : (pages && pages[0] ? pages[0].thumb : null) };
}
let STATE = null;                      // the open record's notes and collections
async function paintMine() {
  const box = $("#mine");
  if (!box || !cur) return;
  const row = cur.row;
  try { STATE = await U.get("state", { project: PID, key: row.key }); }
  catch (e) { STATE = { notes: [], collections: [] }; }
  if (!cur || cur.row.key !== row.key) return;
  const recent = COLS[0];
  const pageName = x => x.page ? `<a href="#" class="pg" data-page="${esc(x.page)}">${esc(x.page_label || "תמונה " + x.page)}</a>` : "";
  const btns = `<button class="btn" data-mine="note">${label("✎ הוסף מידע")}</button>
      <button class="btn" data-mine="col">${label("◆ הוסף למאגר…")}</button>
      ${recent ? `<button class="btn" data-mine="quick" title="הוספה בלחיצה אחת למאגר האחרון שהשתמשת בו">${label(`◆ הוסף ל"${esc(recent.name)}"`)}</button>` : ""}`;
  const slot = $("#minebtns");
  if (slot) slot.innerHTML = btns;
  const host = slot || box;
  box.innerHTML = `<div class="mine-bar">
      ${slot ? "" : btns}
      ${STATE.collections.filter(c => !c.page).map(c => `<span class="chip" title="כתב היד כולו במאגר הזה">${esc(c.name)}
        <button data-uncol="${c.collection_id}" data-page="" title="הסר מהמאגר" aria-label="הסר מהמאגר">${ic("x", "sm")}</button></span>`).join("")}
    </div>
    ${STATE.collections.some(c => c.page) ? `<div class="mine-pages">${STATE.collections.filter(c => c.page).map(c =>
      `<span class="chip">${esc(c.name)} · ${pageName(c)}<button data-uncol="${c.collection_id}" data-page="${esc(c.page)}" title="הסר מהמאגר" aria-label="הסר מהמאגר">${ic("x", "sm")}</button></span>`).join("")}</div>` : ""}
    ${STATE.notes.length ? `<div class="mine-notes">${STATE.notes.map(n => `
      <div class="unote" data-note="${n.id}">
        <div class="uhead">${n.page ? "על " + pageName(n) : "על כתב היד"} · <span class="muted">${new Date(n.updated * 1000).toLocaleDateString("he-IL")}</span>
          <button class="lnk" data-edit="${n.id}">עריכה</button><button class="lnk" data-del="${n.id}">מחיקה</button></div>
        <div class="utext">${esc(n.text)}</div></div>`).join("")}</div>` : ""}`;
  const mb = box.querySelector(".mine-bar");
  if (mb && !mb.children.length) mb.remove();
  host.querySelector('[data-mine="note"]').onclick = () => noteDialog(target(row));
  host.querySelector('[data-mine="col"]').onclick = () => colDialog(target(row));
  const q = host.querySelector('[data-mine="quick"]');
  if (q) q.onclick = () => addToCollection(target(row), { collection_id: recent.id });
  box.querySelectorAll("[data-uncol]").forEach(b => b.onclick = async () => {
    await U.post("members/delete", { collection_id: +b.dataset.uncol, project: PID, key: row.key, page: b.dataset.page });
    afterChange("הוסר מהמאגר");
  });
  box.querySelectorAll("[data-edit]").forEach(b => b.onclick = () => {
    const n = STATE.notes.find(x => x.id === +b.dataset.edit);
    noteDialog(target(row), n);
  });
  box.querySelectorAll("[data-del]").forEach(b => b.onclick = async () => {
    if (!confirm("למחוק את ההערה?")) return;
    await U.post("notes/delete", { id: +b.dataset.del });
    afterChange("ההערה נמחקה");
  });
  box.querySelectorAll("a.pg").forEach(a => a.onclick = async e => {
    e.preventDefault();
    const pages = await pagesOf(row);
    const k = pages.findIndex(p => String(p.id) === a.dataset.page);
    if (k >= 0) openReel(row, k);
  });
  paintBadges();
}
function paintBadges() {
  if (!STATE) return;
  const per = {};
  for (const n of STATE.notes) if (n.page) (per[n.page] ||= { n: 0, c: 0 }).n++;
  for (const c of STATE.collections) if (c.page) (per[c.page] ||= { n: 0, c: 0 }).c++;
  $$("#pagesBox [data-badge]").forEach(b => {
    const x = per[b.dataset.badge];
    b.hidden = !x;
    if (x) b.innerHTML = (x.n ? ic("pencil", "sm") : "") + (x.c ? ic("bookmark", "sm") : "");
  });
}
async function afterChange(msg) {
  await refreshUser();
  if (cur) paintMine();
  // List tags follow.
  $$("#list .item").forEach(el => {
    const r = rowOf(el);
    if (r) el.querySelector(".tags").innerHTML = tagsHTML((r.tags || []).concat(userTags(r.key)));
  });
  if ($("#lb").open && reel) loadLbState(reel.rows[reel.ri]);
  repaintBulk();
  if (msg) toast(msg);
}
function toast(msg) {
  const host = $("#lb").open ? $("#lbbox") : document.body;
  let t = host.querySelector(".toast");
  if (!t) { t = document.createElement("div"); t.className = "toast"; host.appendChild(t); }
  t.textContent = msg; t.classList.add("on");
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("on"), 2200);
}
const what = t => Array.isArray(t) ? `${num(t.length)} כתבי היד שנבחרו` : t.page ? `התמונה ${t.pageinfo && t.pageinfo.label ? "„" + t.pageinfo.label + "”" : ""} מתוך ${t.row.title}` : `כתב היד „${t.row.title}”`;

function noteDialog(t, existing) {
  const d = $("#ndlg");
  $("#ndt").textContent = (existing ? "עריכת מידע על " : "הוספת מידע על ") + what(t);
  $("#ndx").value = existing ? existing.text : "";
  d.showModal();
  $("#ndx").focus();
  $("#ndsave").onclick = async () => {
    const text = $("#ndx").value.trim();
    if (!text && !existing) return d.close();
    try {
      if (existing) await U.post("notes/edit", { id: existing.id, text });
      else if (Array.isArray(t)) await U.post("notes/add_many", { items: t, text });
      else await U.post("notes/add", { ...t, text });
      d.close(); afterChange(existing ? "נשמר" : Array.isArray(t) ? `המידע נוסף ל-${num(t.length)} כתבי יד` : "המידע נוסף");
    } catch (e) { alert("השמירה נכשלה: " + e.message); }
  };
}
$("#ndx").addEventListener("keydown", e => {
  if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); $("#ndsave").click(); }
});
$("#ndcancel").onclick = () => $("#ndlg").close();

function colDialog(t) {
  const d = $("#cdlg");
  $("#cdt").textContent = "הוספה למאגר: " + what(t);
  $("#cdlist").innerHTML = COLS.length ? COLS.map(c =>
    `<button class="btn" data-cid="${c.id}">${ic("bookmark")}<span>${esc(c.name)}</span> <small class="muted">${num(c.n)}</small></button>`).join("")
    : '<div class="muted">עוד אין מאגרים. צור את הראשון:</div>';
  $("#cdnew").value = "";
  d.showModal();
  (COLS.length ? $("#cdlist button") : $("#cdnew")).focus();
  $("#cdlist").onclick = e => {
    const b = e.target.closest("[data-cid]");
    if (b) { d.close(); addToCollection(t, { collection_id: +b.dataset.cid }); }
  };
  $("#cdadd").onclick = () => {
    const name = $("#cdnew").value.trim();
    if (!name) return $("#cdnew").focus();
    d.close(); addToCollection(t, { name });
  };
}
$("#cdnew").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); $("#cdadd").click(); } });
$("#cdcancel").onclick = () => $("#cdlg").close();

async function addToCollection(t, which) {
  try {
    if (Array.isArray(t)) {
      const r = await U.post("members/add_many", { project: PID, items: t, ...which });
      afterChange(`${num(r.added)} נוספו למאגר "${r.name}"` + (r.already ? ` · ${num(r.already)} כבר היו בו` : ""));
      return fillThumbs(t, r.collection_id);
    }
    const r = await U.post("members/add", { ...t, ...which });
    afterChange(`נוסף למאגר "${r.name}"`);
  } catch (e) { toast("ההוספה נכשלה: " + e.message); }
}

/* Records marked in the list were mostly never opened, so their first page's
   thumbnail is not known yet; the collection screen would show only 📜.
   Fetch them afterwards, a few at a time, and store them with the item. */
async function fillThumbs(ts, cid) {
  const need = ts.filter(t => !t.thumb && !t.page).slice(0, 200);
  const done = [];
  let next = 0;
  const worker = async () => {
    while (next < need.length) {
      const t = need[next++];
      try {
        const pages = await withTimeout(pagesOf(t.row), 15000);
        if (pages && pages[0] && pages[0].thumb) done.push({ ...t, thumb: pages[0].thumb });
      } catch (e) {}
    }
  };
  await Promise.all([worker(), worker(), worker(), worker()]);
  if (done.length) U.post("members/add_many", { project: PID, collection_id: cid, items: done }).catch(() => {});
}

/* Right-click menu, on a list row, the record header, a thumbnail, or the
   page in the full-screen viewer. */
function ctxMenu(e, t, alsoRecord) {
  e.preventDefault();
  const host = $("#lb").open ? $("#lbbox") : document.body;
  let m = host.querySelector(".cmenu");
  if (!m) { m = document.createElement("div"); m.className = "cmenu"; host.appendChild(m); }
  const isPage = !!t.page, many = Array.isArray(t);
  const items = many ? [
    [`◆ הוסף את ${num(t.length)} הנבחרים למאגר…`, () => colDialog(t)],
    ...COLS.slice(0, 6).map(c => [`◆ הוסף את ${num(t.length)} הנבחרים ל"${c.name}"`, () => addToCollection(t, { collection_id: c.id })]),
    "-",
    [`✎ הוסף מידע לכל ${num(t.length)} הנבחרים`, () => noteDialog(t)],
  ] : [
    [`✎ הוסף מידע על ${isPage ? "התמונה הזו" : "כתב היד"}`, () => noteDialog(t)],
    alsoRecord && [`✎ הוסף מידע על כתב היד כולו`, () => noteDialog(alsoRecord)],
    "-",
    ...COLS.slice(0, 6).map(c => [`◆ הוסף ${isPage ? "את התמונה " : ""}ל"${c.name}"`, () => addToCollection(t, { collection_id: c.id })]),
    [`◆ הוסף ${isPage ? "את התמונה " : ""}למאגר אחר / חדש…`, () => colDialog(t)],
    alsoRecord && [`◆ הוסף את כתב היד כולו למאגר…`, () => colDialog(alsoRecord)],
  ];
  items.splice(0, items.length, ...items.filter(Boolean));
  m.innerHTML = items.map((x, k) => x === "-" ? "<hr>" : `<button data-k="${k}">${esc(x[0])}</button>`).join("");
  m.querySelectorAll("button").forEach(b => b.onclick = () => { m.hidden = true; items[+b.dataset.k][1](); });
  m.hidden = false;
  const w = m.offsetWidth, h = m.offsetHeight;
  m.style.left = Math.min(e.clientX, innerWidth - w - 6) + "px";
  m.style.top = Math.min(e.clientY, innerHeight - h - 6) + "px";
}
document.addEventListener("click", e => { if (!e.target.closest(".cmenu")) $$(".cmenu").forEach(m => m.hidden = true); });
document.addEventListener("keydown", e => { if (e.key === "Escape") $$(".cmenu").forEach(m => m.hidden = true); }, true);
document.addEventListener("contextmenu", async e => {
  const it = e.target.closest("#list .item");
  if (it) {
    const r = rowOf(it);
    if (!r) return;
    // Right-click on one of several marked rows acts on all the marked ones.
    if (PICK.size > 1 && PICK.has(r.key)) return ctxMenu(e, [...PICK.values()].map(x => target(x)));
    return ctxMenu(e, target(r));
  }
  if (!cur) return;
  const th = e.target.closest("#pagesBox .thumb");
  if (th) {
    const pages = PAGES.get(cur.row.key) || [];
    const p = pages[+th.dataset.k];
    if (p) return ctxMenu(e, target(cur.row, p), target(cur.row));
  }
  if (e.target.closest("#pane .rec-head")) return ctxMenu(e, target(cur.row));
  if (e.target.closest("#lbw, #lbs img") && reel) {
    const row = reel.rows[reel.ri], pages = PAGES.get(row.key) || [];
    const k = e.target.closest("#lbs img") ? +e.target.dataset.k : reel.i;
    if (pages[k]) return ctxMenu(e, target(row, pages[k]), target(row));
  }
});

/* ---------- pages cache --------------------------------------------------- */
const PAGES = new Map();
async function pagesOf(row) {
  if (!PAGES.has(row.key)) PAGES.set(row.key, await A.pages(ctx, row));
  return PAGES.get(row.key);
}

/* ---------- lightbox reel -------------------------------------------------
   `rows` grows at both ends; `ri`/`i` point at the record and the page in it.
   Paging off the end of one record walks into the next one — by shelf order
   or through the search results, whichever the reader chose. */
let reel = null;
const V = { zoom: 1, rot: 0, fine: 0, x: 0, y: 0, strip: store.get("strip", "1") === "1" };

async function openReel(row, idx) {
  const gi = giOf(row);
  reel = MODE === "shelf" && A.neighbors
    ? { mode: "shelf", rows: [row], ri: 0, i: idx || 0 }
    : gi >= 0
      ? { mode: "results", rows: S.rows.slice(), ri: gi - S.page * S.per, i: idx || 0, off: S.page * S.per }
      : { mode: "single", rows: [row], ri: 0, i: idx || 0 };
  if (!$("#lb").open) { document.documentElement.classList.add("lbopen"); $("#lb").showModal(); }
  busy(true);
  try { await pagesOf(reel.rows[reel.ri]); paintReel(true); }
  finally { busy(false); }
  // Fullscreen only when asked for (the button or F), never on opening.
}
const busy = on => $("#lbst").classList.toggle("busy", on);

async function grow(dir) {
  if (reel.mode === "single") return 0;
  if (reel.mode === "shelf") {
    const edge = dir > 0 ? reel.rows[reel.rows.length - 1] : reel.rows[0];
    const nb = await neighbours(edge);
    const add = dir > 0 ? nb.next : nb.prev.slice().reverse();
    if (!add.length) return 0;
    if (dir > 0) reel.rows.push(...add);
    else { reel.rows.unshift(...add); reel.ri += add.length; }
    return add.length;
  }
  if (dir > 0) {
    const off = reel.off + reel.rows.length;
    if (off >= S.total) return 0;
    const d = await fetchPage(off);
    if (!d.rows || !d.rows.length) return 0;
    reel.rows.push(...d.rows); return d.rows.length;
  }
  if (reel.off === 0) return 0;
  const off = Math.max(0, reel.off - S.per);
  const d = await fetchPage(off, reel.off - off);
  if (!d.rows || !d.rows.length) return 0;
  reel.rows.unshift(...d.rows); reel.ri += d.rows.length; reel.off = off;
  return d.rows.length;
}

async function reelStep(dir) {
  if (!reel) return;
  busy(true);
  try {
    let ri = reel.ri, i = reel.i + dir;
    for (let guard = 0; guard < 400; guard++) {
      const pages = await pagesOf(reel.rows[ri]);
      if (i >= 0 && i < pages.length) {
        const moved = ri !== reel.ri;
        reel.ri = ri; reel.i = i;
        if (moved) lbSay(reel.rows[ri].title, 1400);
        return paintReel(moved);
      }
      let n = ri + dir;
      if (n < 0) {
        const k = await grow(-1);
        if (!k) return lbSay(reel.mode === "shelf" ? "זה המדף הראשון בספרייה" : "זו תחילת התוצאות", 1800);
        n = k - 1;
      } else if (n >= reel.rows.length) {
        if (!await grow(1)) return lbSay(reel.mode === "shelf" ? "זה המדף האחרון בספרייה" : "זה סוף התוצאות", 1800);
      }
      ri = n;
      // A record without pages leaves i out of range, so the loop hops on.
      const np = await pagesOf(reel.rows[ri]);
      i = dir > 0 ? 0 : np.length - 1;
    }
  } catch (e) { lbSay("הטעינה נכשלה", 3000); }
  finally { busy(false); }
}

function paintReel(newRecord) {
  const row = reel.rows[reel.ri], pages = PAGES.get(row.key) || [], p = pages[reel.i];
  if (!p) return;
  V.zoom = 1; V.x = V.y = 0;
  if (newRecord !== false) V.rot = 0;
  setFine(0);
  $("#lbt").textContent = row.title || "";
  $("#lbn").textContent = `${reel.i + 1} / ${pages.length}`;
  $("#lbmode").textContent = reel.mode === "shelf" ? "בסדר המדף" : reel.mode === "results" ? "בתוצאות" : "";
  const img = $("#lbi");
  img.onerror = () => lbSay("השרת סירב להגיש את התמונה (ייתכן שהפריט מוגבל)", 5000);
  img.onload = () => { img.onload = null; applyView(); };
  img.src = p.src;
  $("#lbc").innerHTML = `${esc(p.caption || p.label || "")}${p.sub ? `<i> · ${esc(p.sub)}</i>` : ""}`;
  const dl = $("#lbdl");
  dl.hidden = !p.download; if (p.download) { dl.href = p.download; dl.download = p.name || ""; }
  const full = $("#lbfull");
  full.hidden = !p.full; if (p.full) full.href = p.full;
  applyView();
  [reel.i - 1, reel.i + 1].forEach(k => { if (pages[k]) new Image().src = pages[k].src; });
  paintStrip(newRecord !== false);
  if (newRecord !== false) loadLbState(row); else paintLbMine();
}

/* The page's own notes, shown over the image so the reader sees them while
   reading. */
let LBSTATE = { key: null, notes: [], collections: [] };
async function loadLbState(row) {
  LBSTATE = { key: row.key, notes: [], collections: [] };
  paintLbMine();
  try {
    const s = await U.get("state", { project: PID, key: row.key });
    if (reel && reel.rows[reel.ri].key === row.key) { LBSTATE = { key: row.key, ...s }; paintLbMine(); }
  } catch (e) {}
}
function paintLbMine() {
  if (!reel) return;
  const row = reel.rows[reel.ri], p = (PAGES.get(row.key) || [])[reel.i];
  if (LBSTATE.key !== row.key) return;
  const pid = p ? String(p.id) : "";
  const notes = LBSTATE.notes.filter(n => n.page === pid || !n.page);
  const cols = LBSTATE.collections.filter(c => c.page === pid || !c.page);
  const box = $("#lbnotes");
  box.hidden = !notes.length && !cols.length;
  box.innerHTML = cols.map(c => `<span class="chip">${esc(c.name)}${c.page ? "" : " <small>(כתב היד)</small>"}</span>`).join("") +
    notes.map(n => `<div class="lbnote"><small>${n.page ? "על התמונה" : "על כתב היד"}</small> ${esc(n.text)}</div>`).join("");
}
function lbTarget(whole) {
  const row = reel.rows[reel.ri], p = (PAGES.get(row.key) || [])[reel.i];
  return whole ? target(row) : target(row, p);
}
$("#lbnote").onclick = () => reel && noteDialog(lbTarget());
$("#lbcol").onclick = e => reel && ctxMenu(e, lbTarget(), lbTarget(true));

function paintStrip(rebuild) {
  const s = $("#lbs");
  s.hidden = !V.strip;
  $("#lbstrip").classList.toggle("on", V.strip);
  if (!V.strip) return;
  const row = reel.rows[reel.ri], pages = PAGES.get(row.key) || [];
  if (rebuild || s.dataset.key !== row.key) {
    s.dataset.key = row.key;
    s.innerHTML = pages.map((p, k) => `<img loading="lazy" data-k="${k}" src="${esc(p.thumb)}" alt="">`).join("");
  }
  s.querySelectorAll("img").forEach(el => el.classList.toggle("on", +el.dataset.k === reel.i));
  const on = s.querySelector("img.on"); if (on) on.scrollIntoView({ block: "nearest", inline: "nearest" });
}
$("#lbs").onclick = e => {
  const k = e.target.dataset && e.target.dataset.k;
  if (k !== undefined) { reel.i = +k; paintReel(false); }
};

function applyView() {
  const row = reel && reel.rows[reel.ri], p = row && (PAGES.get(row.key) || [])[reel.i];
  const img = $("#lbi");
  if (!p) return;
  const want = V.zoom > 1 && p.zoom ? p.zoom : p.src;
  if (img.getAttribute("src") !== want) img.src = want;
  // Any angle: scale the page so its rotated bounding box still fits.
  const ang = V.rot + V.fine;
  let fit = 1;
  if (ang % 180 && img.naturalWidth) {
    const st = img.parentElement.getBoundingClientRect();
    const r = ang * Math.PI / 180, c = Math.abs(Math.cos(r)), s = Math.abs(Math.sin(r));
    const w = img.clientWidth, h = img.clientHeight;
    fit = Math.min(1, st.width / (w * c + h * s), st.height / (w * s + h * c));
  }
  img.style.transform = `translate(${V.x}px,${V.y}px) rotate(${ang}deg) scale(${V.zoom * fit})`;
  $("#lbw").classList.toggle("zoomed", V.zoom > 1);
  $("#lbout").disabled = V.zoom <= 1;
}
function zoom(f) {
  V.zoom = Math.max(1, Math.min(8, f === 0 ? 1 : V.zoom * f));
  if (V.zoom === 1) V.x = V.y = 0;
  applyView();
}
(() => {
  const w = $("#lbw"); let d = null;
  w.addEventListener("pointerdown", e => {
    if (V.zoom <= 1 || e.button !== 0) return;
    d = { x: e.clientX - V.x, y: e.clientY - V.y }; w.setPointerCapture(e.pointerId); w.classList.add("drag");
  });
  w.addEventListener("pointermove", e => { if (!d) return; V.x = e.clientX - d.x; V.y = e.clientY - d.y; applyView(); });
  const end = () => { d = null; w.classList.remove("drag"); };
  w.addEventListener("pointerup", end); w.addEventListener("pointercancel", end);
  w.addEventListener("wheel", e => {
    if (!e.ctrlKey && !e.metaKey && V.zoom <= 1) return;
    e.preventDefault(); zoom(e.deltaY < 0 ? 1.25 : 0.8);
  }, { passive: false });
  w.addEventListener("dblclick", () => zoom(V.zoom > 1 ? 0 : 2.5));
})();

function lbSay(text, ms) {
  $("#lbm").innerHTML = text ? `<span>${esc(text)}</span>` : "";
  if (text && ms) setTimeout(() => { if ($("#lbm").textContent === text) $("#lbm").innerHTML = ""; }, ms);
}

let rotating = false;
async function rotate(deg) {
  if (!reel || rotating) return;
  const row = reel.rows[reel.ri], p = (PAGES.get(row.key) || [])[reel.i];
  if (!p) return;
  if (!A.rotate || !p.rotatable) { V.rot = (V.rot + deg + 360) % 360; return applyView(); }
  rotating = true; busy(true); lbSay("מסובב…");
  $$("#lbrl,#lbrr,#lbr2").forEach(b => b.disabled = true);
  try {
    const res = await A.rotate(ctx, row, p, (deg + 360) % 360);
    if (res && res.error) { lbSay(`לא ניתן לסובב: ${res.error}`, 6000); return; }
    await new Promise(done => { const el = $("#lbi"); el.onload = el.onerror = () => { el.onload = el.onerror = null; done(); }; el.src = p.src; });
    lbSay("נשמר", 1600);
    paintStrip(true);
    const t = $(`#pagesBox .thumb[data-k="${reel.i}"] img`);
    if (t && cur && cur.row.key === row.key) t.src = p.thumb;
  } catch (e) { lbSay("הסיבוב נכשל", 6000); }
  finally { rotating = false; busy(false); $$("#lbrl,#lbrr,#lbr2").forEach(b => b.disabled = false); }
}

function goFull(on) {
  try {
    if (on && !document.fullscreenElement) $("#lbbox").requestFullscreen().catch(() => lbSay("הדפדפן לא אישר מסך מלא — נסה F11 או ⌃⌘F", 4000));
    else if (!on && document.fullscreenElement) document.exitFullscreen?.();
  } catch (e) {}
}
$("#lbfs").onclick = () => goFull(!document.fullscreenElement);
$("#lbx").onclick = () => $("#lb").close();
$("#lbnx").onclick = () => reelStep(1);
$("#lbpv").onclick = () => reelStep(-1);
$("#lbin").onclick = () => zoom(1.5);
$("#lbout").onclick = () => zoom(1 / 1.5);
$("#lbfit").onclick = () => zoom(0);
$("#lbrr").onclick = () => rotate(90);
$("#lbrl").onclick = () => rotate(-90);
$("#lbr2").onclick = () => rotate(180);
/* Free rotation over the full 360°, for a fragment photographed at a slant.
   On screen only — the 90°/180° buttons are the ones that can be saved. */
function setFine(a) {
  a = ((Math.round(a) + 540) % 360) - 180;          // keep it in −180…180
  V.fine = a;
  $("#lbangle").value = a;
  $("#lbangleval").textContent = `${a}°`;
}
$("#lbfree").onclick = () => {
  const box = $("#lbfreebox"); box.hidden = !box.hidden;
  $("#lbfree").classList.toggle("on", !box.hidden);
  if (!box.hidden) $("#lbangle").focus();
};
$("#lbangle").oninput = e => { setFine(+e.target.value); applyView(); };
$("#lbangle0").onclick = () => { setFine(0); applyView(); };
$("#lbstrip").onclick = () => { V.strip = !V.strip; store.set("strip", V.strip ? "1" : "0"); paintStrip(true); };
$("#lb").addEventListener("click", e => { if (e.target.id === "lb") $("#lb").close(); });
/* Leaving the viewer lands on the record being read, not the one it was
   opened from. */
$("#lb").addEventListener("close", () => {
  if (document.fullscreenElement) document.exitFullscreen?.().catch(() => {});
  document.documentElement.classList.remove("lbopen");
  goFull(false);
  const row = reel && reel.rows[reel.ri];
  if (!row || (cur && cur.row.key === row.key)) return;
  let gi = giOf(row);
  if (gi < 0 && reel.mode === "results") {
    gi = reel.off + reel.ri;
    S.page = Math.floor(gi / S.per);
    return run(false).then(() => show(gi - S.page * S.per));
  }
  if (gi >= 0) show(gi - S.page * S.per); else { S.sel = -1; $$(".item").forEach(e => e.classList.remove("sel")); openRecord(row, -1); }
});

/* ---------- keyboard ------------------------------------------------------ */
document.addEventListener("keydown", e => {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if ($("#ndlg").open || $("#cdlg").open) return;
  if ($("#lb").open) {
    const k = e.key;
    if (k === "ArrowLeft" || k === "PageDown") { e.preventDefault(); reelStep(1); }
    else if (k === "ArrowRight" || k === "PageUp") { e.preventDefault(); reelStep(-1); }
    else if (k === "f" || k === "F") { e.preventDefault(); goFull(!document.fullscreenElement); }
    else if (k === "r") { e.preventDefault(); rotate(90); }
    else if (k === "R") { e.preventDefault(); rotate(-90); }
    else if (k === "u" || k === "U") { e.preventDefault(); rotate(180); }
    else if (k === "+" || k === "=") { e.preventDefault(); zoom(1.5); }
    else if (k === "-") { e.preventDefault(); zoom(1 / 1.5); }
    else if (k === "0") { e.preventDefault(); zoom(0); }
    else if (k === "t" || k === "T") { e.preventDefault(); $("#lbstrip").click(); }
    else if (k === "n" || k === "N") { e.preventDefault(); $("#lbnote").click(); }
    else if (k === "a" || k === "A") { e.preventDefault(); $("#lbfree").click(); }
    else if (k === "[" || k === "]") { e.preventDefault(); setFine(V.fine + (k === "]" ? 1 : -1)); applyView(); }
    return;
  }
  if (/^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
  if (e.key === "ArrowDown" || e.key === "ArrowLeft") { e.preventDefault(); step(1); }
  else if (e.key === "ArrowUp" || e.key === "ArrowRight") { e.preventDefault(); step(-1); }
  else if (e.key === "f" || e.key === "F") { const b = $("#pdfwrap"); if (b) { e.preventDefault(); toggleFs(b); } }
  else if (e.key === "n" || e.key === "N") { if (cur) { e.preventDefault(); noteDialog(target(cur.row)); } }
  else if (e.key === "/") { e.preventDefault(); $("#q").focus(); }
});

let typing = null;
$("#q").oninput = () => {
  clearTimeout(typing);
  typing = setTimeout(() => { S.q = $("#q").value; run(true); }, A && A.debounce || 280);
};
$("#q").addEventListener("keydown", e => {
  if (e.key === "Enter") { clearTimeout(typing); S.q = $("#q").value; run(true); }
});

boot().catch(e => {
  console.error(e);
  $("#pane").innerHTML = `<div class="note err">הצופה לא נטען: ${esc(e.message)}</div>`;
});
