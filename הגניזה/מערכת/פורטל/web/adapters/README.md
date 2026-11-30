# Adapters

The viewer (`web/viewer.js`) is shared by every collection. An adapter is the
only project-specific code: one ES module whose default export turns that
project's backend API into the shapes below. Two projects with the same API
can share one adapter (`"adapter"` in `projects.json`).

Every function receives `ctx` first:

| `ctx.` | |
|---|---|
| `base` | `/p/<id>/b` — prefix for any backend URL (images, PDFs, files) |
| `json(path, params, opts)` | fetch JSON from the backend; throws `{down:true}` when it is not answering |
| `url(path, params)` | the same URL, for `href`/`src` |
| `esc`, `num`, `store` | HTML escape, Hebrew number format, per-project localStorage |

## Fields

```js
export default {
  placeholder: "…",            // search box hint
  per: 50,                     // results per page
  debounce: 280,               // ms between typing and searching
  filters: [{ id, label, value /*default*/, options: [[value, label]], libraries /*reload picker*/ }],

  stats(ctx)                   // → [[label, number], …]  (home-screen card)
  libraries(ctx, filters)      // → [{ name, en?, n }]   (omit to hide the picker)
  search(ctx, { q, library, f, offset, limit })
                               // → { rows: [Row], total, capped?, hint? (HTML) }
  record(ctx, row)             // → Record
  pages(ctx, row)              // → [Page]   (the reel steps across records with this)
  rotate?(ctx, row, page, deg) // persist a rotation; update page.src/thumb; → {ok} | {error}
  deepLink?(ctx, URLSearchParams, state)
                               // → { row, page?, f? } | { error } | null
}
```

**Row** `{ key, title, sub, tags: [{text, kind, title?}], raw }` — `key` must be
unique within the project. Tag kinds: `ok meta file dim fill ga gb gc`.

**Record** (all optional): `title, sub, tags, note (HTML), facts: [{label, value | html}],
actions: [{label, href, download?, newTab?, primary?} | {label, run(ctx, btn, msgEl), primary?}],
pdf: {src, name}, emptyMedia (HTML), pages: {title, onDemand?: buttonLabel, emptyText, toolbar?(pages) → HTML},
files: [{label, href}], filesTitle, sections: [Section], lateSections: Promise<[Section]>, links: [{label, href, internal?}]`.

**Section** `{ id, title, open?, countLabel?, fields: [{label, values: [] | html}],
groups: [{title, fields}], notes: [], table: {head?, rows: [[html]]}, text (HTML) }`.

**Page** `{ id, src, thumb, zoom? (larger rendition used when zoomed), full? (original),
download?, name?, label, caption, sub, rotatable? }`.
