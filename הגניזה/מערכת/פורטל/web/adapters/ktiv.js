/* Ktiv (NLI Hebrew manuscripts) → the shared viewer.
   Backend: nli_ktiv/search.py (`ktiv.py serve`). Pages are IIIF images that
   the browser loads straight from iiif.nli.org.il; nothing is copied. */

const GROUP_NOTE = {
  N: "כתב היד אינו סרוק. קיימת רשומה קטלוגית בלבד.",
  C: "הצילומים אינם זמינים לצפייה מרחוק.",
};
// Catalogued as scanned, but the library's image server has nothing for it:
// the scans are with the holding library (backend: no_nli_images).
const NO_IMAGES_NOTE = "הקטלוג מסמן את כתב היד כסרוק, אבל בשרת התמונות של הספרייה " +
  "הלאומית אין לו צילומים — הם נמצאים כנראה אצל הספרייה המחזיקה. לכן לא ייבנה לו PDF.";
// Scans exist, but the server answers "not found" for some of the pages, so a
// complete PDF can't be built (reason starts with "pages missing").
const PARTIAL_NOTE = "בשרת התמונות של הספרייה חסרים חלק מהצילומים של כתב היד הזה " +
  "(השרת עונה שהם לא קיימים), ולכן לא ייבנה לו PDF מלא.";
const partial = r => typeof r.no_images === "string" && r.no_images.startsWith("pages missing");
const scannable = r => r.digital && r.group !== "C" && !r.no_images;

function tags(r) {
  const g = r.digital ? r.group : "N";
  const t = [{ text: r.digital ? "קבוצה " + r.group : "—", kind: "g" + g.toLowerCase() }];
  t.push(r.digital ? { text: "סרוק", kind: "g" + g.toLowerCase() } : { text: "אינו סרוק", kind: "dim" });
  if (r.no_images) t.push({ text: partial(r) ? "חסרים צילומים בשרת" : "אין צילומים בספרייה", kind: "file" });
  // Only a PDF of the scans; a catalogue-cover-only PDF gets no tag, as the
  // "רק עם PDF" filter leaves it out. An older server sends no pdf_scan.
  if (r.pdf && r.pdf_scan !== false) t.push({ text: "PDF", kind: "fill" });
  return t;
}

function row(r) {
  return {
    key: r.doc_id,
    title: r.title || "—",
    shelf: r.shelfmark || "",
    sub: [r.shelfmark, r.holder_en || r.holder, r.creation_date,
          r.pages ? r.pages + " עמ׳" : ""].filter(Boolean).join(" · "),
    tags: tags(r),
    raw: r,
  };
}

export default {
  placeholder: "כותר, מחבר, מדף, נושא, מקום, מספר מערכת…",
  per: 100,
  debounce: 220,

  // A lite copy has no PDFs, so it has no PDF filter (ctx.lite).
  filters: ctx => [
    { id: "group", label: "קבוצת זכויות", value: "",
      options: [["", "כל הקבוצות"], ["A", "קבוצה A"], ["B", "קבוצה B"], ["C", "קבוצה C"]] },
    { id: "digital", label: "סריקה", value: "1",
      options: [["1", "סרוקים בלבד"], ["", "סרוקים ולא סרוקים"], ["0", "לא סרוקים בלבד"]] },
    // PDF-only by default: that is what a reader can actually open, and the
    // shorter list answers faster. "הכל" widens it to the whole catalogue.
    { id: "haspdf", label: "PDF", value: "1",
      options: [["1", "רק עם PDF"], ["", "הכל (עם PDF ובלי)"], ["0", "רק בלי PDF"]] },
  ].filter(f => !(ctx.lite && f.id === "haspdf")),

  async stats(ctx) {
    const s = await ctx.json("/api/stats");
    // הורדו: scanned and the PDF of its scans is here (a cover-only PDF is
    // not). An older server sends no "downloaded"; then it is left out.
    const out = [["רשומות", s.records], ["סרוקים", s.digital]];
    if (s.downloaded != null && !ctx.lite) out.push(["הורדו (PDF אצלנו)", s.downloaded]);
    return out;
  },

  libraries: ctx => ctx.json("/api/holders"),

  async search(ctx, { q, library, f, offset, limit }) {
    const d = await ctx.json("/api/search", {
      q, group: f.group || "", digital: f.digital ?? "", haspdf: f.haspdf || "",
      holder_exact: library || "", limit, offset,
    });
    return { rows: (d.rows || []).map(row), total: d.total || 0, capped: !!d.capped };
  },

  /* The list's "download the marked ones": the manuscript's PDF, when built. */
  async downloads(ctx, row) {
    if (ctx.lite) return [];
    const { pdf } = await this.record(ctx, row);
    return pdf ? [{ href: pdf.src, name: pdf.name }] : [];
  },

  async record(ctx, { raw: r }) {
    const note = !r.digital ? GROUP_NOTE.N
      : r.no_images ? (partial(r) ? PARTIAL_NOTE : NO_IMAGES_NOTE) : GROUP_NOTE[r.group] || "";
    const pdf = r.pdf && !ctx.lite ? {
      src: ctx.base + "/pdf/" + encodeURI(r.pdf.replace(/^.*?\/pdf\/(?=[^/]+\/[^/]+\/[^/]+$)/, "data/pdf/")),
      name: r.pdf.split("/").pop(),
    } : null;
    const links = [];
    if (r.item_url) links.push({ label: "דף הפריט באתר כתיב ↗", href: r.item_url });
    if (r.marc_url) links.push({ label: "MARC21 XML ↗", href: r.marc_url });
    return {
      note,
      pdf,
      actions: pdf ? [{ label: "⤓ הורד את כתב היד (PDF)", href: pdf.src, download: pdf.name, primary: true }] : [],
      emptyMedia: pdf ? null : ctx.lite
        ? (r.no_images ? (partial(r) ? "חלק מהצילומים חסרים בשרת התמונות של הספרייה."
                                     : "בשרת התמונות של הספרייה אין צילומים לפריט זה.")
           : "בגרסה המצומצמת אין קובצי PDF." +
             (scannable(r) ? "<br>אפשר לצפות בצילומים המקוריים מהשרת של הספרייה (נדרש חיבור לאינטרנט)." : ""))
        : r.no_images
        ? (partial(r) ? "חלק מהצילומים חסרים בשרת התמונות של הספרייה, ולכן לא ייבנה PDF לפריט זה."
                      : "בשרת התמונות של הספרייה אין צילומים לפריט זה, ולכן לא ייבנה לו PDF.") :
        "טרם נבנה קובץ PDF לפריט זה." +
        (scannable(r) ? "<br>אפשר לצפות בצילומים המקוריים מהשרת." : ""),
      // On request only: the scans come from the same rate-limited IIIF
      // service the harvest depends on.
      pages: scannable(r) ? {
        onDemand: "צפייה בצילומים המקוריים מהשרת",
        title: "צילומים מהשרת של הספרייה",
        emptyText: "אין אינדקס עמודים לפריט זה — שלב המניפסטים לא הגיע אליו עדיין.",
        toolbar: pages => `<a class="btn" download
            title="כל הצילומים כקובץ ZIP אחד — נשלפים מהשרת של הספרייה, לכן זה לוקח זמן"
            href="${ctx.url("/api/scans-zip", { doc_id: r.doc_id })}">⤓ כל ${ctx.num(pages.length)} הצילומים כ-ZIP</a>`,
      } : null,
      links,
      lateSections: ctx.json("/api/record", { doc_id: r.doc_id }).then(d => [
        { id: "basic", title: "מידע קטלוגי בסיסי", fields: d.basic },
        { id: "shelf", title: "מספרי מדף", fields: d.shelf },
        { id: "ext", title: "מידע קטלוגי מורחב", fields: d.extended },
        { id: "notes", title: "הערות", notes: d.notes, open: false,
          countLabel: String(d.notes.length) },
      ]),
    };
  },

  /* Shelf order inside the holding library, by shelfmark number. Follows the
     scan filter, so "scanned only" walks only scanned manuscripts. */
  async neighbors(ctx, { raw: r }, f, n) {
    const d = await ctx.json("/api/neighbors", { doc_id: r.doc_id, n, digital: f.digital ?? "" });
    return { scope: d.scope, pos: d.pos, total: d.total,
             prev: (d.prev || []).map(row), next: (d.next || []).map(row) };
  },

  async pages(ctx, { raw: r }) {
    if (!scannable(r)) return [];
    const d = await ctx.json("/api/pages", { doc_id: r.doc_id, size: "1200," });
    return (d.pages || []).map(p => ({
      id: p.seq,
      src: p.url,
      thumb: p.thumb,
      zoom: p.url.replace("/full/1200,/", "/full/2500,/"),
      full: p.full,
      label: p.label || `עמ׳ ${p.seq}`,
      caption: `עמוד ${p.seq}` + (p.label ? ` · ${p.label}` : ""),
      sub: p.w ? `${p.w}×${p.h}` : "",
    }));
  },

  /* ?doc=<doc_id or system number> opens that record. */
  async deepLink(ctx, params, S) {
    const doc = params.get("doc") || params.get("sys");
    if (!doc) return null;
    const d = await ctx.json("/api/search", { q: doc, digital: "", limit: 5, offset: 0 });
    const hit = (d.rows || []).find(x => x.doc_id === doc || x.sys_num === doc) || (d.rows || [])[0];
    return hit ? { row: row(hit) } : { error: `<span class="tag">לא נמצא</span> הפריט <code>${ctx.esc(doc)}</code> אינו בקטלוג.` };
  },
};
