"""Export the harvested catalogue to CSV / JSONL for analysis."""

import csv
import json

from . import fields

# The extended catalogue, read out of the compressed `raw` blob. The
# normalised columns cover 29 fields; the contributors and their roles, the
# colophon, ownership inscriptions, notes, film numbers and leaf count exist
# only in the full 130-field Primo record. Leaving them out made the catalogue
# export far less useful than the PDF cover pages built from the same data.
# The extended catalogue, read out of the compressed `raw` blob. The
# normalised columns cover the core fields; contributors and their roles, the
# colophon, ownership inscriptions, notes, film numbers and leaf count exist
# only in the full 130-field Primo record.
EXTENDED_COLUMNS = [
    ("contributors",     ["contributor"]),
    ("other_places",     ["lds13"]),
    ("leaf_count",       ["format", "lsr39"]),
    ("related_titles",   ["lds03"]),
    ("colophon",         ["lds12", "lsr40"]),
    ("ownership_marks",  ["lds25"]),
    ("bibliography",     ["lds16", "lsr41"]),
    ("film_numbers",     ["lds17", "lsr29"]),
    ("collection",       ["lds24", "collection"]),
    ("material_type",    ["lfc07"]),
    ("full_citation",    ["lds06"]),
    ("century",          ["lfc26"]),
    ("loaded_date",      ["lds18"]),
    ("notes",            ["lds05", "lsr28"]),
]

# A neutral code for the access group, for anyone who wants a short label
# instead of the catalogue's own wording. Derived from `rights`, never a
# replacement for it.
RIGHTS_CODE = {"A": "R1", "B": "R2", "C": "R3"}

# Columns dropped by the "share" profile. Omitting a field is a truthful
# export with less in it; rewriting it would make the file disagree with the
# catalogue while still claiming to be one.
SHARE_OMIT = {"rights", "manifest_rights"}


COLUMNS = [
    "doc_id", "record_id", "sys_num", "ie_pid", "title", "creator",
    "creation_date", "start_date", "end_date", "shelfmark", "holder",
    "holder_en", "place", "language", "script", "form", "subject", "topic",
    "extent", "access", "is_digital", "rights", "page_count", "manifest_rights",
    "pages_downloaded", "group", "rights_code", "folder",
] + [c for c, _ in EXTENDED_COLUMNS] + [
    "thumbnail", "marc_url", "catalog_url", "item_url",
]

# Wrapped in a subquery so the caller's WHERE clause sees one flat set of
# column names. Filtering the join directly is ambiguous: `records` and
# `manifests` both have `doc_id` and `rights`, so a filter naming either one
# fails with "ambiguous column name".
QUERY = """
SELECT * FROM (
  SELECT r.*,
         m.page_count            AS page_count,
         m.rights                AS manifest_rights,
         (SELECT COUNT(*) FROM pages p
           WHERE p.doc_id = r.doc_id AND p.status = 'ok') AS pages_downloaded
  FROM records r
  LEFT JOIN manifests m ON m.doc_id = r.doc_id
)
"""


def export_xlsx(store, dest, where="", params=(), limit=None,
                sheet="קטלוג", freeze=True, profile="full"):
    """Excel workbook of the catalogue.

    CSV at this scale is not usable: 484,871 rows across 45 columns is a
    1.1 GB file that Excel opens only grudgingly. The same data as xlsx is
    compressed to a fraction of that and arrives with a frozen header row and
    autofilter, which is what "searchable" actually needs. Written in
    openpyxl's write-only mode so memory stays flat.
    """
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo  # noqa: F401

    sql = QUERY + (f" WHERE {where}" if where else "") + " ORDER BY doc_id"
    if limit:
        sql += f" LIMIT {int(limit)}"
    cur = store.connect().execute(sql, params)

    cols = [c for c in COLUMNS if not (profile == "share" and c in SHARE_OMIT)]
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(sheet)
    ws.sheet_view.rightToLeft = True
    # Widths have to be set before any row is appended in write-only mode.
    for i, col in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(
            max(12, len(col) + 2), 46)
    ws.append(cols)

    n = 0
    while True:
        chunk = cur.fetchmany(2000)
        if not chunk:
            break
        for row in chunk:
            obj, _ = _enrich(row)
            out = []
            for c in cols:
                v = obj.get(c)
                if isinstance(v, str) and len(v) > 32000:
                    v = v[:32000] + " …"        # Excel's per-cell limit
                out.append(v)
            ws.append(out)
            n += 1

    if freeze:
        ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{n + 1}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(dest))
    return n


# Columns holding a YYYYMMDD that should read as a date. The PDF cover formats
# these through raw_values(label=...); the export builds its columns directly,
# so without this the same field came out as "20210125 | 20240208" here.
DATE_COLUMNS = {"loaded_date", "start_date", "end_date"}


def _enrich(row):
    """Row plus the extended catalogue pulled out of `raw`."""
    from . import pdfbuild
    obj = {k: row[k] for k in row.keys()}
    raw = fields.unpack_raw(obj.pop("raw", None)) or {}
    obj["group"] = pdfbuild.classify(obj.get("rights"))
    obj["rights_code"] = RIGHTS_CODE.get(obj["group"])
    obj["folder"] = pdfbuild.FOLDER[
        pdfbuild.folder_key(obj.get("rights"), obj.get("is_digital"))]
    for col, keys in EXTENDED_COLUMNS:
        vals = pdfbuild.merged_values(raw, keys)
        if col in DATE_COLUMNS:
            vals = [fields.pretty_date(v) for v in vals]
        obj[col] = " | ".join(vals) if vals else None
    for col in DATE_COLUMNS:
        if obj.get(col):
            obj[col] = " | ".join(fields.pretty_date(v)
                                  for v in str(obj[col]).split(" | "))
    return obj, raw


def export(store, dest, fmt="csv", where="", params=(), limit=None,
           streaming=True, profile="full"):
    """Write the catalogue. Streams row by row so 480k records fit in memory.

    profile="share" omits the raw rights columns; the derived `group` and
    `rights_code` remain, so the grouping is still usable.
    """
    cols = [c for c in COLUMNS if not (profile == "share" and c in SHARE_OMIT)]
    sql = QUERY + (f" WHERE {where}" if where else "") + " ORDER BY doc_id"
    if limit:
        sql += f" LIMIT {int(limit)}"
    cur = store.connect().execute(sql, params)
    dest.parent.mkdir(parents=True, exist_ok=True)

    n = 0
    if fmt == "jsonl":
        with open(dest, "w", encoding="utf-8") as fh:
            while True:
                chunk = cur.fetchmany(2000)
                if not chunk:
                    break
                for row in chunk:
                    obj, raw = _enrich(row)
                    if profile == "share":
                        for k in SHARE_OMIT:
                            obj.pop(k, None)
                        raw = {k: v for k, v in raw.items()
                               if k not in ("lds50", "lds74", "lad10")}
                    obj["primo_fields"] = raw
                    fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    n += 1
    else:
        with open(dest, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            writer.writeheader()
            while True:
                chunk = cur.fetchmany(2000)
                if not chunk:
                    break
                for row in chunk:
                    obj, _ = _enrich(row)
                    writer.writerow(obj)
                    n += 1
    return n


def stats(store):
    c = store.connect()
    out = {}
    out["records"] = store.count("records")
    out["records_digital"] = store.count("records", "is_digital = 1")
    out["manifests_ok"] = store.count("manifests", "status = 'ok'")
    out["manifests_error"] = store.count("manifests", "status = 'error'")
    out["marc_ok"] = store.count("marc", "status = 'ok'")
    row = c.execute("SELECT COALESCE(SUM(page_count),0) n FROM manifests "
                    "WHERE status='ok'").fetchone()
    out["pages_known"] = row["n"]
    out["pages_ok"] = store.count("pages", "status = 'ok'")
    out["pages_pending"] = store.count("pages", "status = 'pending'")
    out["pages_error"] = store.count("pages", "status = 'error'")
    row = c.execute("SELECT COALESCE(SUM(bytes),0) n FROM pages "
                    "WHERE status='ok'").fetchone()
    out["bytes_downloaded"] = row["n"]
    top = c.execute("""
        SELECT COALESCE(r.holder_en, r.holder, '?') h,
               COUNT(*) items,
               COALESCE(SUM(m.page_count), 0) pages
        FROM records r LEFT JOIN manifests m ON m.doc_id = r.doc_id
        GROUP BY h ORDER BY items DESC LIMIT 15
    """).fetchall()
    out["top_holders"] = [(r["h"], r["items"], r["pages"]) for r in top]
    return out


PAGE_COLUMNS = [
    "sys_num", "shelfmark", "holder_en", "title", "creation_date", "rights",
    "grp", "doc_id", "seq", "label", "width", "height", "megapixels",
    "image_url",
]

PAGE_QUERY = """
SELECT * FROM (
  SELECT r.sys_num, r.shelfmark, r.holder_en, r.holder, r.title,
         r.creation_date, r.rights, r.is_digital, r.grp,
         p.doc_id, p.seq, p.label, p.width, p.height, p.fl_pid
  FROM pages p
  JOIN records r ON r.doc_id = p.doc_id
  WHERE p.fl_pid IS NOT NULL
)
"""


def export_pages(store, dest, fmt="csv", where="", params=(), limit=None,
                 size="2000,"):
    """One row per page, carrying the IIIF URL instead of the image itself.

    The URL is derived, not stored: every page is addressed by its Rosetta file
    pid, so `size` can be changed later without re-harvesting anything. This is
    the whole corpus as ~1.3 GB of index rather than ~3.9 TB of JPEGs.
    """
    from . import config

    sql = PAGE_QUERY + (f" WHERE {where}" if where else "") + " ORDER BY doc_id, seq"
    if limit:
        sql += f" LIMIT {int(limit)}"
    rows = store.connect().execute(sql, params).fetchall()
    dest.parent.mkdir(parents=True, exist_ok=True)

    def url_for(fl_pid):
        return config.IMAGE_URL.format(fl_pid=fl_pid, region="full", size=size,
                                       rotation="0", quality="default", fmt="jpg")

    def shape(row):
        d = {k: row[k] for k in row.keys()}
        d["holder_en"] = d.get("holder_en") or d.get("holder")
        w, h = d.get("width") or 0, d.get("height") or 0
        d["megapixels"] = round(w * h / 1e6, 1) if w and h else None
        d["image_url"] = url_for(d.pop("fl_pid"))
        return d

    if fmt == "jsonl":
        with open(dest, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(shape(row), ensure_ascii=False) + "\n")
    else:
        with open(dest, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=PAGE_COLUMNS,
                                    extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow(shape(row))
    return len(rows)
