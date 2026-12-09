/* Friedberg Genizah + Nachum Library → the shared viewer.
   Backend: fgp_lib/serve.py (`fgp.py serve`). Images are local files on the
   archive drive; rotation is written into the file (EXIF), so it holds in
   Finder and Preview too. Catalogue values arrive as HTML from Friedberg and
   are shown as such, the way the original portal did. */

const SITES = { genizah: "גניזת קהיר", nachum: "ספריית נחום" };
const LOOSE_MAX = 5;          // above this many files, one ZIP
const photos = n => n === 1 ? "צילום אחד" : `${Number(n).toLocaleString("he-IL")} צילומים`;

function tags(r) {
  const t = [];
  if (r.img_ok) t.push({ text: photos(r.img_ok), kind: "ok" });
  else if (r.img_missing) t.push({ text: "אין צילום במקור", kind: "dim",
    title: 'באתר פרידברג מופיע במקום הצילום כרטיס "Image not available"' });
  else if (r.n_fgps === 0) t.push({ text: "לא צולם", kind: "dim" });
  else if (r.n_fgps) t.push({ text: photos(r.n_fgps) });
  if (r.has_meta) t.push({ text: "קטלוג", kind: "meta" });
  if (r.files_ok) t.push({ text: "תעתיקים", kind: "file" });
  return t;
}

function row(r) {
  return {
    key: r.site + "/" + r.inventory,
    title: (r.text || String(r.inventory)),
    sub: [r.lib_name, r.coll_name, r.alma_id ? "Alma " + r.alma_id : ""].filter(Boolean).join(" · "),
    tags: tags(r),
    raw: r,
  };
}

/* One Friedberg tab → one section. `rows` re-parses the same table that
   produced `fields`, so it is shown only when there are no fields. */
function tabSection(id, title, tab) {
  if (!tab || tab._state !== "ok") return null;
  const s = { id: "g-" + id, title };
  if (tab.fields) s.groups = Object.entries(tab.fields).map(([sec, kv]) => ({
    title: sec, fields: Object.entries(kv).map(([k, v]) => ({ label: k, html: String(v) })),
  }));
  if (tab.scans && tab.scans.length) s.table = {
    head: ["מדף", "קטלוג המקור", "זכויות"],
    rows: tab.scans.map(x => [x.Shelfmark || "", x.Source || "", x.CopyRight || ""]),
  };
  else if (tab.rows && tab.rows.length && !tab.fields) s.table = { rows: tab.rows.slice(0, 80) };
  if (tab.text) s.text = tab.text;
  return s;
}

function pageOf(ctx, site, im) {
  const v = im.v || 0, q = v ? `?v=${v}` : "";
  const src = `${ctx.base}/img/${site}/${encodeURI(im.path)}${q}`;
  return {
    id: im.fgp, fgp: im.fgp, path: im.path, site,
    src, full: src, download: src, name: im.name || im.fgp + ".jpg",
    thumb: `${ctx.base}/thumb/${site}/${encodeURI(im.path)}?s=400&v=${v}`,
    label: im.name || im.fgp, caption: im.name || im.fgp, sub: im.fgp,
    rotatable: true,
  };
}

export default {
  placeholder: "חיפוש: מדף, ספרייה, תוכן קטלוגי…",
  per: 300,
  debounce: 350,

  filters: [
    { id: "site", label: "אוסף", value: "genizah", libraries: true,
      options: Object.entries(SITES) },
    { id: "with_images", label: "צילומים", value: "",
      options: [["", "עם צילומים ובלי"], ["1", "רק עם צילומים"], ["0", "רק לא מצולמים"]] },
  ],

  async stats(ctx) {
    const s = await ctx.json("/api/stats");
    const g = s.genizah || {}, n = s.nachum || {};
    // A lite copy holds none of the photographs: the count is the source's.
    return [["פריטים בגניזה", g.shelfmarks], [ctx.lite ? "צילומים במקור" : "צילומים בגניזה", g.images_ok],
            ["פריטים בספריית נחום", n.shelfmarks]];
  },

  libraries: (ctx, f) => ctx.json("/api/libraries", { site: f.site || "genizah" }),

  async search(ctx, { q, library, f, offset, limit }) {
    const p = { site: f.site || "genizah", q, lib: library || "", limit, offset };
    if (f.with_images) p.with_images = f.with_images;
    const d = await ctx.json("/api/search", p);
    const hint = !d.indexed
      ? "אינדקס החיפוש עוד לא נבנה — החיפוש מוגבל לשם המדף. הרץ: <code>./fgp.py search-index</code>"
      : d.matched_by === "sub" ? "לא נמצאה התאמת מילה — הוצגו התאמות בתוך מילה (חיפוש תת-מחרוזת)." : "";
    return { rows: (d.rows || []).map(row), total: d.total || 0, hint };
  },

  /* The files of one item, for the list's "download the marked ones": a
     single file as itself, several as the item's ZIP (one file per item). */
  async downloads(ctx, { raw: r }) {
    if (ctx.lite) return [];
    const l = await ctx.json("/api/download-list", { site: r.site, inventory: r.inventory });
    const items = l.items || [];
    if (!items.length) return [];
    if (items.length === 1) return [{ href: ctx.base + items[0].url, name: items[0].name }];
    return [{ href: ctx.url("/api/download", { site: r.site, inventory: r.inventory }) }];
  },

  async record(ctx, { raw: r }) {
    const site = r.site, inv = r.inventory, esc = ctx.esc;
    const d = await ctx.json("/api/item", { site, inventory: inv });
    const all = d.images || [];
    const imgs = all.filter(i => i.status === "ok" && i.path);
    // Pages the source has no photograph of: Friedberg sends a card reading
    // "Image not available: <reason>" in their place.
    const gone = all.filter(i => (i.status || "").startsWith("missing:"));
    const why = [...new Set(gone.map(i => i.status.slice(8)))].join(", ");
    const files = (d.files || []).filter(f => f.status === "ok" && f.path);
    const fgp = (all[0] && all[0].fgp) || "";

    const facts = [{ label: "מזהה פריט", html: `<code>${esc(d.inventory)}</code>` }];
    if (d.full_sm) facts.push({ label: "מדף מלא", value: d.full_sm });
    facts.push({ label: "אוסף", value: d.coll_name || "—" });
    facts.push({ label: "צילומים", html: all.length === 0
      ? '<span class="tag dim">אין צילומים באתר המקור</span> <span class="muted">— הפריט מופיע בקטלוג אך לא צולם</span>'
      : gone.length === all.length
      ? `<span class="tag dim">אין צילום במקור</span> <span class="muted">— באתר פרידברג מופיע כרטיס "Image not available: ${esc(why)}"</span>`
      : photos(imgs.length) + (gone.length ? ` <span class="muted">— ${gone.length} ללא צילום במקור (${esc(why)})</span>` : "")
        + (all.length - imgs.length - gone.length > 0 ? ` <span class="muted">— ${all.length - imgs.length - gone.length} חסרים</span>` : "") });

    const links = [];
    if (fgp && d.source_host) links.push({ label: "הפריט באתר פרידברג ↗",
      href: `https://${d.source_host}/SelectionPages/TextualSmPages/TextualSelection.aspx?FgpNumber=${encodeURIComponent(fgp)}&CurrentFrame=1` });
    if (d.alma_id) {
      // The same manuscript in this portal's Ktiv collection, and on NLI's site.
      if ((ctx.projects || []).includes("ktiv"))
        links.push({ label: "אותו כתב יד בכתיב (כאן)", href: `/p/ktiv/?doc=${encodeURIComponent(d.alma_id)}`, internal: true });
      links.push({ label: "באתר כתיב ↗", href: `https://www.nli.org.il/he/manuscripts/NNL_ALEPH${d.alma_id}` });
    }

    // A lite copy (no photographs, no files): the catalogue only.
    if (ctx.lite && imgs.length) facts.find(f => f.label === "צילומים").html +=
      ' <span class="muted">— לא כלולים בגרסה המצומצמת</span>';
    const n = ctx.lite ? 0 : imgs.length + files.length;
    const actions = n ? [{
      label: `⤓ הורד ${n > 1 ? "הכל" : ""} (${imgs.length} צילומים${files.length ? ` · ${files.length} קבצים` : ""})`,
      primary: true,
      // Up to five files are saved as themselves, one after another (the
      // browser asks once to allow several downloads from this site, then
      // remembers). More than five come as one ZIP: one click, one file.
      async run(ctx, btn, msg) {
        btn.disabled = true; msg.textContent = "מכין…";
        try {
          const l = await ctx.json("/api/download-list", { site, inventory: inv });
          const save = (href, name) => {
            const a = document.createElement("a");
            a.href = href; if (name) a.download = name; a.style.display = "none";
            document.body.appendChild(a); a.click(); a.remove();
          };
          if (l.items.length > LOOSE_MAX) {
            save(ctx.url("/api/download", { site, inventory: inv }));
            msg.textContent = `${l.items.length} קבצים — יורדים כקובץ ZIP אחד`;
          } else {
            for (let k = 0; k < l.items.length; k++) {
              save(ctx.base + l.items[k].url, l.items[k].name);
              msg.textContent = `${k + 1} / ${l.items.length}`;
              if (k < l.items.length - 1) await new Promise(r => setTimeout(r, 400));
            }
            msg.textContent = l.items.length > 1 ? `נשמרו ${l.items.length} קבצים` : "נשמר";
          }
        } catch (e) { msg.textContent = "שגיאה בהכנת ההורדה"; }
        finally { btn.disabled = false; }
      },
    }] : [];

    const t = d.meta && d.meta.tabs;
    const sections = t ? [
      tabSection("cat", "רשומת קטלוג", t.catalog_records),
      tabSection("ids", "זיהויים", t.identifications),
      tabSection("bib", "ביבליוגרפיה", t.bibliography),
      tabSection("scans", "קטלוגים סרוקים", t.catalog_scans),
      tabSection("tr", "תעתיקים", t.transcriptions),
    ] : [{ id: "g-none", title: "קטלוג", text: "טרם נאסף" }];

    return {
      title: (d.lib_name ? d.lib_name + ": " : "") + (d.text || inv),
      sub: SITES[site] + (d.coll_name ? " · " + d.coll_name : ""),
      facts, actions, links, sections,
      files: (ctx.lite ? [] : files).map(f => ({ label: `${f.kind} — ${(f.bytes / 1e6).toFixed(1)} MB`,
                               href: `${ctx.base}/file/${site}/${encodeURI(f.path)}` })),
      filesTitle: "תעתיקים וסריקות",
      pages: imgs.length && !ctx.lite ? { title: "צילומים", emptyText: "אין צילומים לפריט זה." } : null,
      emptyMedia: ctx.lite && (imgs.length || files.length)
        ? "בגרסה המצומצמת אין צילומים ותעתיקים." +
          (fgp && d.source_host ? "<br>אפשר לצפות בפריט באתר פרידברג (נדרש חיבור לאינטרנט)." : "")
        : null,
    };
  },

  /* Shelf order inside the item's library, by shelfmark number. Follows the
     photographs filter. */
  async neighbors(ctx, { raw: r }, f, n) {
    const d = await ctx.json("/api/neighbors", { site: r.site, inventory: r.inventory, n,
                                                 with_images: f.with_images || "" });
    return { scope: d.scope, pos: d.pos, total: d.total,
             prev: (d.prev || []).map(row), next: (d.next || []).map(row) };
  },

  async pages(ctx, { raw: r }) {
    if (ctx.lite) return [];
    const d = await ctx.json("/api/images", { site: r.site, inventory: r.inventory });
    return (d.images || []).map(im => pageOf(ctx, r.site, im));
  },

  async rotate(ctx, row, p, deg) {
    const res = await fetch(ctx.url("/api/rotate", { site: p.site, fgp: p.fgp, deg }), { method: "POST" });
    if (!res.ok) return { error: ((await res.json().catch(() => ({}))).error) || "הסיבוב נכשל" };
    // A URL the browser has never held, so it cannot answer from cache.
    Object.assign(p, pageOf(ctx, p.site, { fgp: p.fgp, path: p.path, name: p.name, v: Date.now() }));
    return { ok: true };
  },

  /* Deep links, by whichever identifier another tool holds:
       ?alma=990052326940205171   ?fgp=C211553 (opens on that page)
       ?shelfmark=T-S AS 194.244&library=CUL   ?site=genizah&inventory=126201107 */
  async deepLink(ctx, params, S) {
    const keys = ["alma", "sys_id", "fgp", "shelfmark", "sm"];
    let site = params.get("site") || "genizah", inv = params.get("inventory");
    if (!inv && !keys.some(k => params.get(k))) return null;
    if (!inv) {
      const q = {};
      for (const k of keys) if (params.get(k)) q[k] = params.get(k);
      if (params.get("library") || params.get("lib")) q.library = params.get("library") || params.get("lib");
      const d = await ctx.json("/api/resolve", q).catch(() => null);
      if (!d || !d.found) {
        const what = keys.map(k => params.get(k)).find(Boolean) || "";
        return { error: `<span class="tag">לא נמצא</span> הפריט <code>${ctx.esc(what)}</code> אינו באוסף שכאן.` };
      }
      site = d.site; inv = d.inventory;
    }
    const it = await ctx.json("/api/images", { site, inventory: inv });
    return {
      row: { key: site + "/" + inv, title: it.title || inv, sub: SITES[site], tags: [],
             raw: { site, inventory: inv } },
      page: params.get("fgp") || null,
      f: { site },
    };
  },
};
