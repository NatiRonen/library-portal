"""Full-text search over the catalogue, plus a small local server for the viewer.

453k records is far too much to ship to a browser as JSON, so search runs
against a SQLite FTS5 index and the page fetches only the rows it displays.
The index covers every manuscript, including ones with no images — which is
what makes the catalogue usable for the non-digitised part of the collection.
"""

import base64
import hmac
import json
import pathlib
import os
import secrets
import signal
import sqlite3
import subprocess
import threading
import datetime
import re
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import db

FTS_FIELDS = ["title", "creator", "shelfmark", "holder", "holder_en", "place",
              "script", "language", "topic", "subject", "extent",
              "creation_date", "sys_num"]

# The extended catalogue lives only in the compressed `raw` blob, not in the
# normalised columns — so without this a search for a colophon, an ownership
# inscription or a copyist's name found nothing, even though the text is on
# every PDF cover page. Concatenated into one indexed column.
EXTENDED_KEYS = [
    "contributor",   # additional persons and their roles
    "lds12", "lsr40",  # colophon
    "lds25",         # ownership inscriptions
    "lds05", "lsr28",  # notes
    "lds03",         # related / sub titles
    "lds13", "lsr23",  # additional places
    "lds16", "lsr41",  # bibliography
    "lds17", "lsr29",  # microfilm numbers
    "lds06",         # full shelfmark citation
    "lds24",         # collection
    "format", "lsr39",  # leaf count
]

ROW_FIELDS = FTS_FIELDS + ["doc_id", "rights", "access", "ie_pid",
                           "item_url", "marc_url", "is_digital"]


def index_file(out_dir):
    return pathlib.Path(out_dir) / "search_index.sqlite"


def build_index(store, out_dir, verbose=True, batch=5000):
    """(Re)build the FTS index, including the extended catalogue.

    Written to its own database file. Creating an FTS5 table inside ktiv.sqlite
    needs a write lock, which a running harvest holds for hours — the build
    failed with "database is locked" *after* dropping the old table, leaving
    search broken. A separate file cannot collide with the harvester at all.
    """
    from . import fields
    path = index_file(out_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path), isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode = WAL")
    c.execute("DROP TABLE IF EXISTS search")
    cols = ", ".join(FTS_FIELDS)
    c.execute(f"""CREATE VIRTUAL TABLE search USING fts5(
                    doc_id UNINDEXED, {cols}, extended,
                    tokenize='unicode61 remove_diacritics 2')""")

    read = store.connect().execute(
        f"SELECT doc_id, {cols}, raw FROM records")
    placeholders = ",".join("?" * (len(FTS_FIELDS) + 2))
    rows, total = [], 0
    while True:
        chunk = read.fetchmany(batch)
        if not chunk:
            break
        rows = []
        for r in chunk:
            raw = fields.unpack_raw(r["raw"]) or {}
            ext = []
            for k in EXTENDED_KEYS:
                for v in (raw.get(k) or []):
                    t = fields.pick_lang(v)
                    if t:
                        ext.append(t)
            rows.append(tuple([r["doc_id"]] + [r[f] for f in FTS_FIELDS]
                              + [" ; ".join(dict.fromkeys(ext))]))
        c.execute("BEGIN")
        c.executemany(
            f"INSERT INTO search (doc_id, {cols}, extended) "
            f"VALUES ({placeholders})", rows)
        c.execute("COMMIT")
        total += len(rows)
        if verbose and total % 50000 == 0:
            print(f"  indexed {total:,}", flush=True)
    c.close()
    if verbose:
        print(f"search index built: {total:,} records (incl. extended catalogue)")
        print(f"  -> {path}")
    return total


# The A / B / C split expressed in SQL, so it can be filtered before LIMIT
# rather than after. Order matters: a premises-only item that also carries the
# copying ban belongs to C, the stricter of the two.
# Filter on the indexed `grp` column rather than re-deriving it with LIKE:
# COUNT(*) over 480k rows with LIKE patterns exceeded the request timeout.
GROUP_SQL = {g: "r.grp = '%s'" % g for g in ("A", "B", "C")}


COLD_MARKER = "/data/pdf/"


# Set by serve() in a delivered copy, where there is no harvest script to
# read the drive's path from: the folder served with -o is then the archive,
# whatever it is called (the package names it "נתונים").
DATA_ROOT = None


def cold_root():
    """The `data` directory on the drive finished batches are moved to."""
    return DATA_ROOT or db._bulk_dest()


def resolve_pdf(path, check=True):
    """Where this PDF actually is now, or None.

    `pdfs.path` records where a file was built, but the bulk job moves finished
    batches to the external drive with `rsync --remove-source-files`, so a
    recorded path stops existing the moment its batch is archived. Everything
    below `data/pdf/` is identical on both sides, which is what makes the
    second guess a straight substitution rather than a search.
    """
    p = pathlib.Path(path)
    if check and p.exists():
        return str(p)
    dest = cold_root()
    if dest is None:
        return None
    # The recorded path as written (on a Mac: forward slashes). str(p) would
    # turn it into \Users\...\data\pdf\... on Windows, the marker was never
    # found, and with no PDF resolved the index fell back to walking the whole
    # drive -- over 40 minutes before the collection could open.
    s = str(path).replace("\\", "/")
    if COLD_MARKER not in s:
        return None
    cand = pathlib.Path(dest) / "pdf" / s.split(COLD_MARKER, 1)[1]
    return str(cand) if (not check or cand.exists()) else None


def register_pdfs_fast(store, pdf_root, index_path):
    """Start on the index left by the last run, and rebuild it behind.

    register_pdfs stats every recorded path — 215,000 of them, most on the
    archive drive — and the viewer could not answer a single request until it
    had. Opening the viewer took minutes on a cold drive. The previous run's
    index is a few minutes stale at worst (it only misses PDFs finished since),
    so serve from it at once and refresh it in a background thread. Returns
    the number of PDFs in whichever index is in force.
    """
    index_path = pathlib.Path(index_path)
    seed_index(store, pdf_root, index_path)   # first start on this computer
    n = 0
    current = False
    if index_path.exists():
        try:
            c = sqlite3.connect(str(index_path))
            n = c.execute("SELECT COUNT(*) FROM pdf_files").fetchone()[0]
            # A read-only corpus (the delivered drive) does not change, so an
            # index built after its database was written is already right.
            # Rebuilding it anyway read 410,000 rows off the USB hard disk for
            # ~50 s on every start, and the reader's first search, queued
            # behind it on the same disk, took 20-70 s.
            current = (store.readonly and _has_side(c, "main") and
                       _has_table(c, "side_rec", "main") and
                       _has_table(c, "side_fts", "main") and
                       _has_scan(c, "main") and
                       index_path.stat().st_mtime > os.path.getmtime(store.path))
            c.close()
        except (sqlite3.Error, OSError):
            n = 0
    if not n:
        return register_pdfs(store, pdf_root, index_path)
    if current:
        return n

    def refresh():
        tmp = index_path.with_suffix(".new.sqlite")
        try:
            tmp.unlink(missing_ok=True)
            m = register_pdfs(store, pdf_root, tmp)
            if m < n // 2:
                # The archive drive was unreachable (unmounted, or macOS
                # refusing a launchd process access to removable volumes).
                # Keep the last good index rather than serve "no PDF" for
                # everything.
                print(f"pdf index refresh found {m:,} of {n:,} — keeping the old index",
                      flush=True)
                tmp.unlink(missing_ok=True)
            elif tmp.exists():
                # A rename is atomic, and connections already open keep the
                # old file until they close — so no request sees a half-built
                # table.
                os.replace(tmp, index_path)
        except Exception:                                    # noqa: BLE001
            import traceback
            traceback.print_exc()
        finally:
            store.close()
    threading.Thread(target=refresh, daemon=True).start()
    return n


def register_pdfs(store, pdf_root, index_path):
    """Resolve every PDF on disk to its record, into its own database file.

    Two reasons this is a separate file rather than a table in the main one.
    Writing it into ktiv.sqlite blocks on the harvester's write lock — the
    viewer hung at startup while a manifests run held it. And matching in
    Python after the query was the original bug: the filter only saw whatever
    rows the LIMIT returned, so `has_pdf` reported zero with files on disk.
    Resolving once, here, lets the filter be part of the SQL.
    """
    from . import pdfbuild
    index_path = pathlib.Path(index_path)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    idx = sqlite3.connect(str(index_path), isolation_level=None)
    idx.execute("DROP TABLE IF EXISTS pdf_files")
    # scan: the PDF holds the manuscript's scans, not only the catalogue
    # cover page that a record without images gets (pdfs.pages counts the
    # image pages; 0 is cover only). "Only with PDF" means a scan PDF.
    idx.execute("CREATE TABLE pdf_files (doc_id TEXT PRIMARY KEY, path TEXT,"
                " scan INTEGER)")

    c = store.connect()
    rows = []
    # A delivered copy (DATA_ROOT set) has every recorded PDF on its own
    # drive, and stat-ing 400,000 files over USB held the first start for
    # minutes; trust the record there. A file is still checked when opened.
    check = DATA_ROOT is None
    try:
        recorded = c.execute("SELECT doc_id, path, pages FROM pdfs"
                             " WHERE path IS NOT NULL").fetchall()
    except sqlite3.OperationalError:       # pdfs from before the pages column
        recorded = [(d, p_, None) for d, p_ in c.execute(
            "SELECT doc_id, path FROM pdfs WHERE path IS NOT NULL")]
    for doc_id, path, pages in recorded:
        found = resolve_pdf(path, check)
        if found:
            rows.append((doc_id, found, 1 if pages is None or pages > 0 else 0))

    if not rows:
        # Nothing recorded (PDFs built by an older version, or copied in by
        # hand). Fall back to deriving names for the whole catalogue — correct
        # but ~50 s on 480k records, which is why the table exists.
        found = scan_pdfs(pdf_root)
        dest = cold_root()
        if dest is not None:
            # Local first, so a file still on the fast disk wins over its
            # archived twin if both somehow exist.
            found = {**scan_pdfs(pathlib.Path(dest) / "pdf"), **found}
        if not found:
            idx.close()
            return 0
        for r in c.execute("SELECT doc_id, shelfmark, sys_num, title FROM records"):
            ident = pdfbuild.safe_name(r).removesuffix(".pdf").split(" - ")[0]
            hit = found.get(ident)
            if hit:
                rows.append((r["doc_id"], hit, 1))        # not known: trust it
    if not rows:
        idx.close()
        return 0
    idx.execute("BEGIN")
    idx.executemany("INSERT OR REPLACE INTO pdf_files VALUES (?,?,?)", rows)
    idx.execute("COMMIT")
    if store.readonly:
        _copy_side(c, idx)
        _copy_records(c, idx)
        _copy_fts(index_file(pathlib.Path(pdf_root).parent), idx)
    _write_root(idx)
    idx.close()
    return len(rows)


# ---- the index shipped on the drive -----------------------------------------
#
# Building the index on a computer that has never opened the drive copies its
# tables off the USB hard disk: more than ten minutes the first time, with the
# collection shown as unavailable until it is done (and started again from
# nothing if the window is closed meanwhile). The corpus never changes, so an
# index built once is right on every computer: a copy kept next to the data,
# <data>/pdf_index.sqlite, is copied to the local state folder instead.
#
# Its paths are absolute (D:\...\pdf\... or /Volumes/.../pdf/...), so the data
# folder they were built under is recorded with them, and rewritten to where
# the drive is now. To ship it: after a start on the delivered drive, copy the
# state folder's pdf_index.sqlite (or the one in the data folder of a working
# copy run without --state-dir) to <data>/pdf_index.sqlite.

def _write_root(idx):
    if DATA_ROOT is None:
        return
    idx.execute("CREATE TABLE IF NOT EXISTS index_root (path TEXT)")
    idx.execute("DELETE FROM index_root")
    idx.execute("INSERT INTO index_root VALUES (?)", (str(DATA_ROOT),))


def _reroot(path, old, new):
    """<old>/pdf/... -> <new>/pdf/..., in this computer's separators."""
    rest = path[len(old):].replace("\\", "/").lstrip("/")
    return str(pathlib.Path(new).joinpath(*rest.split("/")))


_ROOT_OF = re.compile(r"^(.*?)[\\/]pdf[\\/](?=[^\\/]+[\\/][^\\/]+[\\/][^\\/]+$)")


def _shipped_root(c):
    """The data folder the index's paths were built under. An index from
    before index_root existed (copied from a Mac's state folder, say) does not
    record it: it is read off a path, <root>/pdf/<group>/<folder>/<file> --
    the same shape the viewer relies on (adapters/ktiv.js)."""
    try:
        row = c.execute("SELECT path FROM index_root").fetchone()
        if row and row[0]:
            return row[0]
    except sqlite3.Error:
        pass
    for (p,) in c.execute("SELECT path FROM pdf_files WHERE path IS NOT NULL LIMIT 20"):
        m = _ROOT_OF.match(p)
        if m:
            c.execute("CREATE TABLE IF NOT EXISTS index_root (path TEXT)")
            c.execute("DELETE FROM index_root")
            c.execute("INSERT INTO index_root VALUES (?)", (m.group(1),))
            return m.group(1)
    raise ValueError("the paths in the drive's index have an unknown shape")


def seed_index(store, pdf_root, index_path):
    """Copy the drive's index to <index_path> if there is none there yet.
    Returns True when it did; any doubt about the copy leaves it alone, and
    the index is then built as before."""
    index_path = pathlib.Path(index_path)
    shipped = pathlib.Path(pdf_root).parent / "pdf_index.sqlite"
    if DATA_ROOT is None or not store.readonly or not shipped.is_file():
        return False
    try:
        if shipped.resolve() == index_path.resolve():
            return False                   # served without a state folder
        if index_path.exists():
            c = sqlite3.connect(str(index_path))
            try:
                if c.execute("SELECT COUNT(*) FROM pdf_files").fetchone()[0]:
                    return False           # a local index already: keep it
            except sqlite3.Error:
                pass
            finally:
                c.close()
        # Built before the database was last written: stale, not used.
        if shipped.stat().st_mtime <= os.path.getmtime(store.path):
            return False
        import shutil
        tmp = index_path.with_suffix(".seed.sqlite")
        index_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(shipped, tmp)
        c = sqlite3.connect(str(tmp), isolation_level=None)
        try:
            old = _shipped_root(c)
            new = str(DATA_ROOT)
            if old != new:
                rows = [(_reroot(p, old, new), d) for d, p in c.execute(
                    "SELECT doc_id, path FROM pdf_files WHERE path IS NOT NULL")
                    if p.startswith(old)]
                c.execute("BEGIN")
                c.executemany("UPDATE pdf_files SET path = ? WHERE doc_id = ?", rows)
                c.execute("UPDATE index_root SET path = ?", (new,))
                c.execute("COMMIT")
            n = c.execute("SELECT COUNT(*) FROM pdf_files").fetchone()[0]
        finally:
            c.close()
        if not n:
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, index_path)
        print(f"pdf index: copied from the drive ({n:,} PDFs)", flush=True)
        return True
    except (sqlite3.Error, OSError, TypeError, ValueError) as e:
        print(f"pdf index: the drive's copy was not used ({e})", flush=True)
        try:
            index_path.with_suffix(".seed.sqlite").unlink(missing_ok=True)
        except OSError:
            pass
        return False


# Local copies of the small per-record tables the result list joins, kept in
# the pdf index file. Only for a read-only corpus -- the delivered drive, whose
# database never changes. There every row of the list cost a lookup in
# `manifests` and in `shards` (index, then table: about five seeks a row), and
# the drive is a USB hard disk: 300 rows took 15-20 s cold. Read once, in
# order, they come to a few MB on the local disk.
SIDE = (("side_pages", "manifests", "page_count"),
        ("side_shards", "shards", "shard"),
        ("side_noimg", "no_nli_images", "reason"))


def _copy_side(src, idx):
    for name, table, col in SIDE:
        idx.execute(f"DROP TABLE IF EXISTS {name}")
        idx.execute(f"CREATE TABLE {name} (doc_id TEXT PRIMARY KEY, v) WITHOUT ROWID")
        try:
            rows = src.execute(f"SELECT doc_id, {col} FROM {table}").fetchall()
        except sqlite3.OperationalError:       # an older corpus without it
            rows = []
        idx.execute("BEGIN")
        idx.executemany(f"INSERT OR REPLACE INTO {name} VALUES (?,?)",
                        [tuple(r) for r in rows])
        idx.execute("COMMIT")


def _copy_records(src, idx):
    """side_rec: rowid, doc_id, is_digital, grp and holder of every record,
    read from the drive's own indexes (sequential, ~35 s cold) rather than
    from the 6 GB table. Lets a "with/without PDF" filter be answered on the
    local disk: joined on the drive it needed r.doc_id from the table row of
    every record it passed, and a rare combination (group C + PDF) walked
    all 485,000 of them -- four minutes on the USB hard disk."""
    idx.execute("DROP TABLE IF EXISTS side_rec")
    try:
        rec = {rid: [doc, None, None, None] for rid, doc in src.execute(
            "SELECT rowid, doc_id FROM records INDEXED BY sqlite_autoindex_records_1")}
        for rid, v in src.execute(
                "SELECT rowid, is_digital FROM records INDEXED BY idx_rec_digital"):
            rec[rid][1] = v
        for rid, v in src.execute(
                "SELECT rowid, holder FROM records INDEXED BY idx_rec_holder"):
            rec[rid][3] = v
        gidx = next(n for (n,) in src.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='records'"
            " AND name IN ('records_grp', 'idx_rec_grp') ORDER BY name DESC"))
        for g in GROUP_SQL:
            for (rid,) in src.execute(
                    f"SELECT rowid FROM records INDEXED BY {gidx} WHERE grp=?", (g,)):
                rec[rid][2] = g
    except (sqlite3.OperationalError, StopIteration, KeyError):
        return                                 # an older corpus: no side_rec
    idx.execute("CREATE TABLE side_rec (rid INTEGER PRIMARY KEY, doc_id TEXT,"
                " is_digital INTEGER, grp TEXT, holder TEXT)")
    idx.execute("BEGIN")
    idx.executemany("INSERT INTO side_rec VALUES (?,?,?,?,?)",
                    ((rid, *v) for rid, v in rec.items()))
    idx.execute("CREATE UNIQUE INDEX side_rec_doc ON side_rec(doc_id)")
    idx.execute("COMMIT")


def _copy_fts(search_path, idx):
    """side_fts: full-text rowid -> doc_id. A match costs nothing to find,
    but its doc_id sits in the wide row of search_content, one random read
    per match on the drive: 8,000 matches took 15 s cold, 375,000 rowids
    alone 0.5 s. Read here once, in order."""
    idx.execute("DROP TABLE IF EXISTS side_fts")
    try:
        src = sqlite3.connect("file:" + urllib.parse.quote(str(search_path)) +
                              "?immutable=1", uri=True)
        rows = src.execute("SELECT id, c0 FROM search_content").fetchall()
        src.close()
    except sqlite3.Error:
        return
    idx.execute("CREATE TABLE side_fts (id INTEGER PRIMARY KEY, doc_id TEXT)")
    idx.execute("BEGIN")
    idx.executemany("INSERT INTO side_fts VALUES (?,?)", rows)
    idx.execute("COMMIT")


def _side_pdf_search(c, store, q, group, holder, digital, has_pdf, shard,
                     limit, offset, doc_ids, holder_exact, **kw):
    """A with/without-PDF list answered from the local side tables, or None
    when it does not apply. Same rows in the same order as the query on the
    drive: that one walks records by the index of its filter -- rowid order
    -- or, with no filter, by the doc_id index."""
    if (has_pdf is None and not q) or holder or shard or doc_ids is not None:
        return None
    if q and not (_has_table(c, "search", "sx") and _has_table(c, "side_fts")):
        return None
    if not _has_table(c, "side_rec"):
        return None
    if has_pdf is True and _pdfs_are_few(c):
        return None                # the drive's own plan is fast then
    where, params = [], []
    if digital is not None:
        where.append("s.is_digital = ?"); params.append(1 if digital else 0)
    if group in GROUP_SQL:
        where.append("s.grp = ?"); params.append(group)
    if holder_exact:
        where.append("s.holder = ?"); params.append(holder_exact)
    if has_pdf is not None:
        where.append(_pdf_cond(c, has_pdf))
    pdf_join = ("" if has_pdf is None else
                ("JOIN" if has_pdf else "LEFT JOIN") +
                " px.pdf_files f ON f.doc_id = s.doc_id ")
    if q:
        # A keyword search walks the full-text index and joins each match;
        # the drive's version reads a records row per match to do it (48 s
        # cold for "קבלה" + PDF). Same walk, joined on the local tables.
        match = _fts_query(q)
        if not match:
            return {"total": 0, "capped": False, "rows": []}
        where.insert(0, "t.search MATCH ?"); params.insert(0, match)
        sql = ("FROM sx.search t JOIN px.side_fts m ON m.id = t.rowid "
               "JOIN px.side_rec s ON s.doc_id = m.doc_id " + pdf_join +
               "WHERE " + " AND ".join(where))
        order = None                      # the full-text index's own order
    else:
        sql = "FROM px.side_rec s " + pdf_join + "WHERE " + " AND ".join(where)
        # With no other filter the drive's "with PDF" query scans the doc_id
        # index; "without PDF" scans the table itself, in rowid order.
        order = "s.doc_id" if len(where) == 1 and has_pdf else "s.rid"
    total = c.execute(f"SELECT COUNT(*) FROM (SELECT 1 {sql} LIMIT 20001)",
                      params).fetchone()[0]
    ids = [r[0] for r in c.execute(
        f"SELECT s.doc_id {sql} {'ORDER BY ' + order if order else ''} LIMIT ? OFFSET ?",
        params + [int(limit), int(offset)])]
    page = search(store, doc_ids=ids, limit=len(ids) or 1, **kw) if ids else {"rows": []}
    at = {d: i for i, d in enumerate(ids)}
    rows = sorted(page["rows"], key=lambda r: at[r["doc_id"]])
    return {"total": min(total, 20000), "capped": total > 20000, "rows": rows}


def _has_table(conn, name, schema="px"):
    try:
        return conn.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE "
                            "type='table' AND name=?", (name,)).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _has_scan(conn, schema="px"):
    try:
        return any(r[1] == "scan" for r in
                   conn.execute(f"PRAGMA {schema}.table_info(pdf_files)"))
    except sqlite3.OperationalError:
        return False


def _pdf_cond(conn, has_pdf):
    """The "with / without PDF" test. With means a PDF of the scans; a PDF
    that is only the catalogue cover counts as without. An index built
    before the scan column falls back to any PDF until it is rebuilt."""
    if _has_scan(conn):
        return ("(f.path IS NOT NULL AND f.scan = 1)" if has_pdf
                else "(f.path IS NULL OR f.scan = 0)")
    return "f.path IS NOT NULL" if has_pdf else "f.path IS NULL"


def _has_side(conn, schema="px"):
    try:
        return conn.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE "
                            "type='table' AND name='side_noimg'").fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _attach(conn, pdf_path, search_path):
    """ATTACH the side databases onto this connection if not already there.

    Asked of the connection itself rather than cached: a global set keyed on
    id(conn) was wrong, because CPython reuses object ids after collection and
    ThreadingHTTPServer builds a thread — and so a fresh connection — per
    request. A recycled id looked "already attached" and the query then failed
    with "no such table: sx.search".
    """
    have = {r[1] for r in conn.execute("PRAGMA database_list")}
    for alias, path in (("px", pdf_path), ("sx", search_path)):
        if not path or alias in have:
            continue
        try:
            conn.execute("ATTACH DATABASE ? AS " + alias, (str(path),))
        except sqlite3.OperationalError:
            pass


def _fts_query(q):
    """Turn user input into an FTS5 MATCH expression.

    Bare Hebrew words are common here and FTS5 would choke on stray quotes or
    operators, so each term is quoted and prefix-matched.
    """
    terms = [t for t in q.replace('"', " ").split() if t]
    if not terms:
        return None
    return " AND ".join(f'"{t}"*' for t in terms)


# Totals of recent searches. Paging asks the same count again for every page,
# and the count — up to 20,000 rows read — is the expensive half; the 100 rows
# shown are cheap. Short-lived, because the harvest keeps writing.
_COUNTS = {}
_COUNTS_LOCK = threading.Lock()
COUNT_TTL = 120


_PDF_RATIO = {}


def _pdfs_are_few(c):
    """True when under a fifth of the records have a PDF. Decides which side a
    PDF-only search walks first (see search). Cached per pdf_index file and
    mtime: the harvest rewrites the index as it builds PDFs."""
    try:
        path = next(r[2] for r in c.execute("PRAGMA database_list") if r[1] == "px")
        key = (path, os.path.getmtime(path))
    except (StopIteration, OSError):
        key = None
    if key in _PDF_RATIO:
        return _PDF_RATIO[key]
    pdfs = c.execute("SELECT COUNT(*) FROM px.pdf_files").fetchone()[0]
    # A real count, not MAX(rowid): upserts push rowids up, and by 2026-11-30
    # MAX(rowid) was 3.5 million against 485,000 records -- so with 410,000
    # PDFs this still said "few" and every PDF-only search took the slow
    # side (20 s cold here, minutes on the delivery drive). COUNT(*) is
    # answered from the smallest index, once per index file.
    recs = c.execute("SELECT COUNT(*) FROM records").fetchone()[0] or 0
    few = pdfs * 5 < recs
    if key:
        _PDF_RATIO.clear()
        _PDF_RATIO[key] = few
    return few


# Totals kept across restarts, for a read-only corpus only (the delivered
# drive), whose answers never change. The "PDFs only" total reads ~24,000 rows
# of the 6 GB records table to find its 20,000, which on the USB hard disk is
# 20 s cold -- paid on every start before this, now once per computer. Keyed
# by the database's size and mtime, so a re-copied database starts afresh.
_SAVED = {}


def _counts_file(index_path):
    return pathlib.Path(index_path).parent / "counts.json"


def _saved_counts(store, index_path):
    f = _counts_file(index_path)
    try:
        st = os.stat(store.path)
        stamp = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return None, {}
    with _COUNTS_LOCK:
        if _SAVED.get("file") != str(f) or _SAVED.get("stamp") != stamp:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                counts = d["counts"] if d.get("stamp") == stamp else {}
            except (OSError, ValueError, KeyError):
                counts = {}
            _SAVED.update(file=str(f), stamp=stamp, counts=counts)
        return stamp, _SAVED["counts"]


def _saved_count(store, index_path, key):
    _, counts = _saved_counts(store, index_path)
    return counts.get(json.dumps(key, ensure_ascii=False))


def _save_count(store, index_path, key, total):
    stamp, counts = _saved_counts(store, index_path)
    if stamp is None:
        return
    f = _counts_file(index_path)
    with _COUNTS_LOCK:
        counts[json.dumps(key, ensure_ascii=False)] = total
        if len(counts) > 2000:
            counts.clear()
        try:
            tmp = f.with_suffix(".tmp")
            # UTF-8 explicitly: Windows' default (cp1252) cannot write the
            # Hebrew in the keys, and the search then failed with a 500.
            tmp.write_text(json.dumps({"stamp": stamp, "counts": counts},
                                      ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, f)
        except (OSError, ValueError):
            pass


def search(store, q="", group=None, holder=None, digital=None,
           has_pdf=None, shard=None, limit=100, offset=0, index_path=None,
           search_path=None, holder_exact=None, doc_ids=None):
    from . import pdfbuild
    t0 = time.time()
    c = store.connect()
    _attach(c, index_path, search_path)
    if store.readonly:
        fast = _side_pdf_search(
            c, store, q, group, holder, digital, has_pdf, shard, limit, offset,
            doc_ids, holder_exact, index_path=index_path, search_path=search_path)
        if fast is not None:
            fast["seconds"] = round(time.time() - t0, 2)
            return fast
    # A database written before shards existed has no such table, and a LEFT
    # JOIN against it is a hard error rather than an empty column. The viewer
    # ships with corpora of both vintages.
    side = _has_side(c)
    has_shards = side or bool(c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shards'"
    ).fetchone())
    if side:
        join_shard = " LEFT JOIN px.side_shards sh ON sh.doc_id = r.doc_id"
        join_mf = "LEFT JOIN px.side_pages mf ON mf.doc_id = r.doc_id "
        mf_pages, sh_shard = "mf.v", "sh.v"
    else:
        join_shard = (" LEFT JOIN shards sh ON sh.doc_id = r.doc_id"
                      if has_shards else "")
        join_mf = "LEFT JOIN manifests mf ON mf.doc_id = r.doc_id "
        mf_pages, sh_shard = "mf.page_count", "sh.shard"
    params = []
    if q:
        match = _fts_query(q)
        if not match:
            return {"total": 0, "rows": []}
        base = ("FROM sx.search s JOIN records r ON r.doc_id = s.doc_id "
                + ("JOIN" if has_pdf is True else "LEFT JOIN") +
                " px.pdf_files f ON f.doc_id = r.doc_id "
                + join_mf + join_shard + " "
                # FTS5 MATCH on a table in an ATTACHed schema must go through
                # the alias as `s.search`; neither `s MATCH` nor
                # `sx.search MATCH` resolves.
                "WHERE s.search MATCH ?")
        params.append(match)
    elif has_pdf is True and _pdfs_are_few(c):
        # Only a few hundred records have a PDF against 485k in `records`, so
        # the planner's default — scan `records`, probe pdf_files per row —
        # spends 24 s to find them, and the LIMIT on the count cannot cut it
        # short because so few rows qualify. CROSS JOIN is SQLite's explicit
        # "keep this join order" marker: driving from the small side instead
        # answers the same query in 0.02 s.
        base = ("FROM px.pdf_files f CROSS JOIN records r ON r.doc_id = f.doc_id "
                + join_mf + join_shard + " WHERE 1=1")
    elif has_pdf is True:
        # The opposite case, once most records have a PDF (410k of 485k by
        # 2026-11-30): driving from pdf_files means one random read into the
        # 6 GB records file per row, and the count reads 20,000 of them --
        # over 200 s on the delivery drive. Walking `records` in its own order
        # and probing the small pdf_files table finds 20,000 within the first
        # ~24,000 rows. CROSS JOIN again pins that order.
        base = ("FROM records r CROSS JOIN px.pdf_files f ON f.doc_id = r.doc_id "
                + join_mf + join_shard + " WHERE 1=1")
    else:
        base = ("FROM records r LEFT JOIN px.pdf_files f ON f.doc_id = r.doc_id "
                + join_mf + join_shard + " WHERE 1=1")

    if doc_ids is not None:
        # Exact records, for the shelf-order neighbours: the same row shape
        # the list uses, without a second copy of this query.
        if not doc_ids:
            return {"total": 0, "rows": []}
        base += " AND r.doc_id IN (%s)" % ",".join("?" * len(doc_ids))
        params += list(doc_ids)
    if group in GROUP_SQL:
        base += f" AND {GROUP_SQL[group]}"
    if holder_exact:
        # Picked from the library list, so it is the stored name exactly — and
        # an equality can use idx_rec_holder. The LIKE below cannot: it read
        # all 485k rows, 14.7 s for "Schocken".
        base += " AND r.holder = ?"
        params.append(holder_exact)
    if holder:
        base += " AND (r.holder LIKE ? OR r.holder_en LIKE ?)"
        params += [f"%{holder}%", f"%{holder}%"]
    if digital is not None:
        base += " AND r.is_digital = ?"
        params.append(1 if digital else 0)
    if has_pdf is True:
        base += " AND " + _pdf_cond(c, True)
    elif has_pdf is False:
        base += " AND " + _pdf_cond(c, False)
    if shard and has_shards:
        # "none" means the unclaimed remainder -- what is still free to hand
        # to another machine, which is the number you need when sizing a
        # shard and the one that is hardest to work out by hand.
        base += (f" AND {sh_shard} IS NULL" if shard == "none"
                 else f" AND {sh_shard} = ?")
        if shard != "none":
            params.append(shard)

    # Counting an unfiltered 347k-row result took 13 s on a cold cache and
    # held up the first page load. The count stops at COUNT_CAP and the UI
    # shows "N+" beyond it; an exact total is only interesting once a filter
    # has narrowed things down, and then it is well under the cap.
    COUNT_CAP = 20000
    key = (base, tuple(params))
    with _COUNTS_LOCK:
        hit = _COUNTS.get(key)
    keep = store.readonly and index_path and doc_ids is None
    saved = _saved_count(store, index_path, key) if keep else None
    if saved is not None:
        total = saved
    elif hit and time.time() - hit[1] < COUNT_TTL:
        total = hit[0]
    else:
        total = c.execute(
            f"SELECT COUNT(*) n FROM (SELECT 1 {base} LIMIT {COUNT_CAP + 1})",
            params).fetchone()["n"]
        with _COUNTS_LOCK:
            if len(_COUNTS) > 500:
                _COUNTS.clear()
            _COUNTS[key] = (total, time.time())
        if keep:
            _save_count(store, index_path, key, total)
    capped = total > COUNT_CAP
    if capped:
        total = COUNT_CAP
    # page_count comes from the join. Fetching it per row was an N+1: 300 rows
    # meant 300 extra queries and a 16 s response.
    # Every column but `raw`: the compressed full record is the bulk of each
    # row, the list never shows it, and reading it for 100 rows scattered over
    # a 5.6 GB file was most of a cold search's time.
    # harvested_at too: it is stored after `raw`, so reading it walks raw's
    # overflow pages for every row -- 10x the reads of the columns before it,
    # and the list never shows it. On the delivery drive (a USB hard disk)
    # each of those reads is a seek.
    cols = ", ".join("r." + x[1] for x in c.execute("PRAGMA table_info(records)")
                     if x[1] not in ("raw", "harvested_at"))
    rows = c.execute(
        f"SELECT {cols}, f.path AS pdf_path, {mf_pages} AS page_count, "
        f"{'f.scan' if _has_scan(c) else '1'} AS pdf_scan"
        f"{', ' + sh_shard + ' AS shard' if has_shards else ', NULL AS shard'} "
        f"{base} LIMIT ? OFFSET ?",
        params + [int(limit), int(offset)]).fetchall()

    out = []
    for r in rows:
        rec = {k: r[k] for k in r.keys()
               if k not in ("raw", "pdf_path", "page_count", "pdf_scan")}
        rec["group"] = pdfbuild.classify(r["rights"])
        rec["digital"] = bool(r["is_digital"])
        # What the reader can actually obtain, which needs both axes.
        rec["folder"] = pdfbuild.FOLDER[
            pdfbuild.folder_key(r["rights"], r["is_digital"])]
        # Forward slashes whatever the system: the viewer keeps the part from
        # /pdf/ on and asks for it under the drive the server runs from now.
        # With Windows backslashes it found no /pdf/ and sent the whole path,
        # which names the drive the local index was built on (D:), so on any
        # other drive (F:) every PDF came back "not found".
        rec["pdf"] = r["pdf_path"] and r["pdf_path"].replace("\\", "/")
        # A PDF of the scans, not only the catalogue cover page: what the
        # list's "PDF" tag and its "with PDF" filter mean.
        rec["pdf_scan"] = bool(r["pdf_path"] and r["pdf_scan"])
        rec["pages"] = r["page_count"] or 0
        out.append(rec)

    # Catalogued as scanned, but the library's server has no images for it
    # (see no_nli_images in db.py). One query for the whole page of rows.
    if out:
        ids = [o["doc_id"] for o in out]
        try:
            marked = {x["doc_id"]: x["reason"] for x in c.execute(
                ("SELECT doc_id, v AS reason FROM px.side_noimg" if side else
                 "SELECT doc_id, reason FROM no_nli_images") + " WHERE doc_id IN "
                f"({','.join('?' * len(ids))})", ids)}
        except sqlite3.OperationalError:
            marked = {}
        for o in out:
            if o["doc_id"] in marked:
                o["no_images"] = marked[o["doc_id"]] or True

    return {"total": total, "capped": capped, "rows": out,
            "seconds": round(time.time() - t0, 2)}


def natkey(s):
    """Sort key that reads numbers as numbers: "Ms. Heb. 4°9" before
    "Ms. Heb. 4°10". re.split on a capture group alternates text, digits,
    text…, so every position holds the same type in every key."""
    parts = re.split(r"(\d+)", s or "")
    return [int(p) if i % 2 else p.casefold() for i, p in enumerate(parts)]


_SEQ = {}
_SEQ_LOCK = threading.Lock()
SEQ_TTL = 3600


def neighbors(store, doc_id, n=10, digital=None, **kw):
    """The records just before and after `doc_id` in shelfmark order within
    its holding library — so a reader can walk the shelf from wherever a
    search dropped them, without searching again."""
    c = store.connect()
    r = c.execute("SELECT holder FROM records WHERE doc_id=?",
                  (doc_id,)).fetchone()
    if not r:
        return {"error": "not found"}
    holder = r["holder"]
    key = (holder, digital)
    with _SEQ_LOCK:
        hit = _SEQ.get(key)
    if not hit or time.time() - hit[2] > SEQ_TTL:
        sql = "SELECT doc_id, shelfmark FROM records WHERE holder IS ?"
        args = [holder]
        if digital is not None:
            sql += " AND is_digital = ?"
            args.append(1 if digital else 0)
        rows = c.execute(sql, args).fetchall()
        seq = [x["doc_id"] for x in
               sorted(rows, key=lambda x: (natkey(x["shelfmark"]), x["doc_id"]))]
        hit = (seq, {d: i for i, d in enumerate(seq)}, time.time())
        with _SEQ_LOCK:
            _SEQ[key] = hit
    seq, idx, _ = hit
    i = idx.get(doc_id)
    if i is None:          # opened under another filter: place it, don't fail
        return {"scope": holder, "pos": None, "total": len(seq),
                "prev": [], "next": []}
    n = max(1, min(int(n), 50))
    prev_ids = seq[max(0, i - n):i][::-1]
    next_ids = seq[i + 1:i + 1 + n]
    got = {x["doc_id"]: x for x in search(
        store, doc_ids=prev_ids + next_ids, limit=len(prev_ids) + len(next_ids),
        **kw)["rows"]}
    return {"scope": holder, "pos": i, "total": len(seq),
            "prev": [got[d] for d in prev_ids if d in got],
            "next": [got[d] for d in next_ids if d in got]}


_HOLDERS = {}
_HOLDERS_LOCK = threading.Lock()


HOLDERS_FILE = "holders.json"
PDF_INDEX = None          # set by serve(): the pdf index file


def _downloaded(store):
    """Per holding library: {holder: (scanned, downloaded)}. Downloaded
    ("הורדו") is scanned *and* its scan PDF is here; a cover-only PDF does
    not count. Read from the local pdf index when it carries side_rec (the
    delivered drive), else from the corpus joined to the index. {} when
    there is no index."""
    if not PDF_INDEX or not pathlib.Path(PDF_INDEX).exists():
        return {}
    idx = sqlite3.connect("file:" + urllib.parse.quote(str(PDF_INDEX)) + "?mode=ro",
                          uri=True)
    try:
        scan = "f.scan = 1" if _has_scan(idx, "main") else "f.path IS NOT NULL"
        if _has_table(idx, "side_rec", "main"):
            rows = idx.execute(
                f"SELECT s.holder, COUNT(*), SUM({scan}) FROM side_rec s "
                "LEFT JOIN pdf_files f ON f.doc_id = s.doc_id "
                "WHERE s.is_digital = 1 GROUP BY s.holder").fetchall()
            return {h or "": (n, d or 0) for h, n, d in rows}
    finally:
        idx.close()
    c = store.connect()
    _attach(c, PDF_INDEX, None)
    rows = c.execute(
        f"SELECT r.holder, COUNT(*), SUM({scan}) FROM records r "
        "LEFT JOIN px.pdf_files f ON f.doc_id = r.doc_id "
        "WHERE r.is_digital = 1 GROUP BY r.holder").fetchall()
    return {h or "": (n, d or 0) for h, n, d in rows}


def _local_record_counts(store):
    """(records, digital) from the local pdf index's side_rec, or None.
    The same two counts on the drive scan the 6 GB table: 30 s on a healthy
    USB disk, minutes on a slow one, for the home screen's numbers. side_rec
    holds every record of a read-only corpus, so it gives the same answer."""
    if not store.readonly or not PDF_INDEX or not pathlib.Path(PDF_INDEX).exists():
        return None
    try:
        idx = sqlite3.connect("file:" + urllib.parse.quote(str(PDF_INDEX)) + "?mode=ro",
                              uri=True)
        try:
            if not _has_table(idx, "side_rec", "main"):
                return None
            return idx.execute("SELECT COUNT(*), COALESCE(SUM(is_digital = 1), 0)"
                               " FROM side_rec").fetchone()
        finally:
            idx.close()
    except sqlite3.Error:
        return None


def _with_downloaded(store, rows):
    try:
        got = _downloaded(store)
    except sqlite3.Error:
        got = {}
    if got:
        for r in rows:
            r["sc"], r["dl"] = got.get(r["name"], (0, 0))
    _HOLDERS["dl_total"] = sum(d for _, d in got.values()) if got else None
    return rows


def _load_holders(store):
    # A delivered copy never changes, and on a USB hard drive the GROUP BY
    # below reads the whole 6 GB database — many minutes during which the
    # catalogue showed only "טוען…". The list is saved beside the data once
    # (write_holders_file) and read from there instead.
    if DATA_ROOT is not None:
        f = pathlib.Path(DATA_ROOT) / HOLDERS_FILE
        try:
            rows = _with_downloaded(store, json.loads(f.read_text(encoding="utf-8")))
            _HOLDERS["v"] = (rows, float("inf"))     # never stale
            _HOLDERS.pop("busy", None)
            return
        except (OSError, ValueError):
            pass
    try:
        c = store.connect()
        rows = c.execute(
            "SELECT holder AS name, MAX(holder_en) AS en, COUNT(*) AS n "
            "FROM records WHERE holder IS NOT NULL AND holder != '' "
            "GROUP BY holder").fetchall()
        _HOLDERS["v"] = (_with_downloaded(store, [dict(r) for r in rows]),
                         time.time())
    except sqlite3.Error:
        # Requests wait for the first load; leave them an empty list rather
        # than waiting forever. Retried at the next refresh.
        if "v" not in _HOLDERS:
            _HOLDERS["v"] = ([], time.time())
        raise
    finally:
        store.close()
        _HOLDERS.pop("busy", None)


def holders(store, warm=False):
    """Every holding library with its number of records, for the picker.

    One pass over idx_rec_holder — but 16 s on the live machine while the
    harvest writes, so it is loaded when the viewer starts and refreshed in
    the background every ten minutes; a request only waits for the very first
    load. New records only arrive with a metadata harvest anyway.
    """
    hit = _HOLDERS.get("v")
    stale = not hit or time.time() - hit[1] >= 600
    if stale:
        with _HOLDERS_LOCK:
            start = "busy" not in _HOLDERS
            if start:
                _HOLDERS["busy"] = True
        if start:
            if hit or warm:
                threading.Thread(target=_load_holders, args=(store,),
                                 daemon=True).start()
            else:
                _load_holders(store)
                hit = _HOLDERS.get("v")
    while not hit and not warm:
        time.sleep(0.2)
        hit = _HOLDERS.get("v")
    return hit[0] if hit else []


PLAN_KEYS = ("BUILD_GROUPS", "IMAGE_GROUPS", "IDS_FILE")


# One full-size page image (2000px, what the harvest actually asks for) from a
# manuscript known to be served. Thumbnails can pass while 2000px is
# challenged, so a thumbnail would answer the wrong question.
PROBE_PID = "FL69514005"
PROBE_MIN_GAP = 60          # seconds; every probe is a request on our budget
_probe_lock = threading.Lock()
_probe_last = {"at": 0.0, "result": None}


def probe_server():
    """One request to the image server, classified. No retries.

    Rate-limited here, not in the page: after a block, each extra request
    counts against us, and a button is easy to press twice.
    """
    import urllib.request
    import urllib.error
    from . import client as _client, config as _cfg

    with _probe_lock:
        wait = PROBE_MIN_GAP - (time.time() - _probe_last["at"])
        if wait > 0 and _probe_last["result"]:
            return dict(_probe_last["result"], cached=True,
                        retry_in=int(wait) + 1)
        _probe_last["at"] = time.time()

    url = (f"https://iiif.nli.org.il/IIIFv3/{PROBE_PID}"
           "/full/2000,/0/default.jpg")
    req = urllib.request.Request(url, headers={
        "User-Agent": _cfg.USER_AGENT, "Referer": _cfg.REFERER,
        "Accept-Encoding": "gzip"})
    t0 = time.time()
    status, headers, body, err = None, {}, b"", ""
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, headers, body = r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        status, headers = e.code, e.headers or {}
        try:
            body = e.read()
        except Exception:                                  # noqa: BLE001
            pass
    except Exception as e:                                 # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    ms = int((time.time() - t0) * 1000)

    if err:
        state, msg = "down", "אין תשובה מהשרת (" + err[:80] + ")"
    elif status == 200 and body[:2] == b"\xff\xd8":
        state, msg = "ok", "השרת עונה — אפשר להוריד"
    elif _client._is_challenge(headers):
        state, msg = "challenge", "Cloudflare מגביל (429) — עדיין לא"
    elif _client._is_cf_block(status, headers, body):
        state, msg = "blocked", "חסומים ב-Cloudflare (403) — עדיין לא"
    elif status == 429:
        state, msg = "challenge", "השרת מגביל (429) — עדיין לא"
    else:
        state, msg = "error", f"תשובה לא צפויה: HTTP {status}"
    result = {"state": state, "message": msg, "status": status, "ms": ms,
              "at": datetime.datetime.now().strftime("%H:%M:%S")}
    with _probe_lock:
        _probe_last["result"] = result
    return result


def plan_path(root):
    return pathlib.Path(root) / "data" / "harvest_plan.env"


def read_plan(root):
    """What the viewer last chose to build. Missing file means the default."""
    out = {}
    try:
        text = plan_path(root).read_text()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k in PLAN_KEYS:
            out[k] = v.strip().strip('"').strip("'")
    return out


def available_shards(root):
    """Shard name -> ids file, for the shards that actually have a file.

    The name alone is not enough to run one: the builder needs the id list,
    and a shard assigned in the database whose file was never written cannot
    be selected. Listing from disk keeps the menu honest.
    """
    out = {}
    d = pathlib.Path(root) / "shards"
    if not d.is_dir():
        return out
    for f in sorted(d.glob("shard_*.txt")):
        out[f.stem.removeprefix("shard_")] = f.name
    return out


UNASSIGNED = "unassigned"


def build_unassigned_list(store, root, group="A"):
    """Write an id list of group work no shard has claimed and nothing built.

    This is what makes "everything except the other machine's share" a real
    instruction rather than a cosmetic one. Subtracting reserved work from
    the panel's totals only changed the arithmetic on screen; the builder
    went on fetching manuscripts the PC had already been handed.

    The three sets are differenced in Python rather than joined in SQL. The
    anti-join is the obvious query and takes about three minutes here -- the
    planner drives from the 300k side and probes per row -- while three
    indexed reads and a set difference take a couple of seconds.
    """
    c = store.connect()
    have = {r[0] for r in c.execute("SELECT doc_id FROM pdfs")}
    taken = {r[0] for r in c.execute("SELECT doc_id FROM shards")} \
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                     "AND name='shards'").fetchone() else set()
    ids = [r[0] for r in c.execute(
        "SELECT doc_id FROM records WHERE grp = ? AND is_digital = 1",
        (group,)) if r[0] not in have and r[0] not in taken]
    d = pathlib.Path(root) / "shards"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{UNASSIGNED}_{group.lower()}.txt"
    tmp = f.with_suffix(".txt.part")
    tmp.write_text("\n".join(ids) + "\n")
    tmp.replace(f)
    return f.name, len(ids)


def write_plan(root, groups, images, shard, store=None):
    """Save the choice. Returns the plan, or raises ValueError.

    Everything here arrives from a browser, so nothing is taken on trust.
    Groups are checked against the four the builder knows, and the shard is
    resolved against the files actually present rather than sanitised as a
    string -- a name is only valid if it names a real list.
    """
    ok = ("A", "B", "C", "N")
    gs = [g.strip().upper() for g in (groups or "A").split(",") if g.strip()]
    ims = [g.strip().upper() for g in (images or "").split(",") if g.strip()]
    if not gs or any(g not in ok for g in gs):
        raise ValueError("bad groups")
    if any(g not in gs for g in ims):
        raise ValueError("images must be a subset of groups")
    ids = ""
    if shard == UNASSIGNED:
        if store is None:
            raise ValueError("cannot build the unassigned list without a store")
        if len(gs) != 1:
            raise ValueError("the unassigned list is per group")
        name, _n = build_unassigned_list(store, root, gs[0])
        ids = "shards/" + name
    elif shard:
        have = available_shards(root)
        if shard not in have:
            raise ValueError(f"no id list for shard {shard!r}")
        ids = "shards/" + have[shard]
    body = (
        "# Written by the viewer. What the harvest builds when it starts,\n"
        "# including after a reboot -- scripts/start_harvest.sh sources this.\n"
        f"BUILD_GROUPS={','.join(gs)}\n"
        f"IMAGE_GROUPS={','.join(ims) if ims else ','.join(gs)}\n"
        f"IDS_FILE={ids}\n")
    p = plan_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".env.part")
    tmp.write_text(body)
    tmp.replace(p)          # atomic: never leave a half-written plan behind
    return read_plan(root)


# The bulk job runs with --rate 12, so twelve requests a second is a hard
# ceiling on what any round can possibly have fetched.
RATE_CEILING = 12.0

ROUND_STATS_RE = re.compile(
    r"\[(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d)\] === round \d+ stats: "
    r"([\d.]+)GB, (\d+) pages in (\d+)min = ([\d.]+) pages/s "
    r"\([\d.]+GB/h\), (\d+) x HTTP 429")

_rates_cache = {"at": 0.0, "value": None}


def round_rates(log_path, limit=120, max_age=300):
    """Throughput per round, read back out of the production log.

    The honest source for a *rate*. Pages per day divided by 86,400 cannot
    tell a slow day from a day that was mostly stopped, and anything finer
    than a day is meaningless because `built_at` is an assembly time. A round
    is a continuous stretch of work that reports its own pages and its own
    duration, so pages ÷ minutes is throughput and nothing else.

    Cached: the log is several megabytes and this is read on a page load.
    """
    now = time.time()
    if _rates_cache["value"] is not None and now - _rates_cache["at"] < max_age:
        return _rates_cache["value"]
    out = []
    try:
        text = pathlib.Path(log_path).read_text(errors="replace")
    except OSError:
        text = ""
    # The log stamps month-day with no year. Walk backwards from today and
    # step the year down whenever the month jumps forward, so a December to
    # January boundary does not silently put six months in the wrong order.
    today = datetime.date.today()
    year, prev_md = today.year, None
    found = list(ROUND_STATS_RE.finditer(text))
    for m in found:
        mo, da, hh, mi, ss, gb, pages, mins, rate, n429 = m.groups()
        md = (int(mo), int(da))
        if prev_md and md < prev_md:
            year += 1                      # the log runs forward in time
        prev_md = md
        out.append({
            "ended": f"{year:04d}-{int(mo):02d}-{int(da):02d} {hh}:{mi}",
            "gb": float(gb), "pages": int(pages), "minutes": int(mins),
            "rate": float(rate), "n429": int(n429),
        })
    # The year walk assumed the first entry is the oldest; correct the whole
    # run if that put the last one in the future.
    if out:
        drift = year - today.year
        if drift:
            for r in out:
                r["ended"] = f"{int(r['ended'][:4]) - drift:04d}{r['ended'][4:]}"
    # Drop the physically impossible. The job's own rate limiter is capped at
    # RATE_CEILING requests a second, so a round claiming more than that did
    # not measure fetching -- it counted something else. One did: the round
    # running when another machine's 887,106 pages were merged in reported
    # 35.1 pages/s. The counting bug is fixed in run_pdf_bulk.sh, but the
    # false line stays in the log for ever, and one point forty times the
    # others flattens the entire series against the axis.
    bad = [r for r in out if r["rate"] > RATE_CEILING]
    out = [r for r in out
           if r["minutes"] > 0 and r["rate"] <= RATE_CEILING][-limit:]
    val = {"rounds": out,
           "peak": max((r["rate"] for r in out), default=0.0),
           "discarded": len(bad)}
    _rates_cache.update(at=now, value=val)
    return val


def read_with_retry(path, tries=4, pause=0.25):
    """Read a file off the archive, tolerating a transient refusal.

    macOS hands back EPERM -- "Operation not permitted" -- on the exFAT
    archive under load, on files that are perfectly readable a moment later.
    It has surfaced three ways: rsync failing to open a directory mid-move,
    and the viewer failing to open a PDF a reader had just clicked. Checked by
    hand each time, the file read fine seconds afterwards.

    So this is a transient condition dressed as a permission error, and the
    answer is the same as for any transient: back off briefly and ask again.
    Raising after the last attempt keeps a genuine permission problem visible
    rather than hiding it behind an endless retry.
    """
    last = None
    for attempt in range(tries):
        try:
            return path.read_bytes()
        except PermissionError as e:
            last = e
            time.sleep(pause * (attempt + 1))
        except OSError:
            raise
    raise last


def daily_history(store, days=60):
    """Pages finished per day, for the progress chart.

    Daily, deliberately, and not finer. `pdfs.built_at` records when a PDF
    was *assembled*, not when its pages were fetched, so a 1,200-page
    manuscript that took three hours to download lands entirely in the minute
    it was bound. At ten-minute resolution that is pure noise; across a day
    it averages out and the number means what it says.

    Split by where the file lives, which is what says who built it: this
    machine writes under /Users and keeps writing there until a batch is
    archived, while everything merged in from the PC is recorded at its
    archive path.

    The chart plots `here` alone. Merged work would otherwise land as a single
    enormous spike on the day it was imported -- 887,106 pages on one day,
    five times the median -- and make this machine's own throughput
    unreadable. The import timestamps have since been corrected from each
    file's mtime, so `from_pc` now falls on the days that machine actually
    built it and is reported beside the series rather than inside it.
    """
    c = store.connect()
    rows = c.execute(
        """SELECT date(built_at) AS d,
                  COUNT(*)                                        AS items,
                  COALESCE(SUM(pages), 0)                         AS pages,
                  COALESCE(SUM(bytes), 0)                         AS bytes,
                  COALESCE(SUM(CASE WHEN path LIKE '/Users/%'
                                    THEN pages ELSE 0 END), 0)    AS here,
                  COALESCE(SUM(CASE WHEN path NOT LIKE '/Users/%'
                                    THEN pages ELSE 0 END), 0)    AS from_pc
           FROM pdfs
           WHERE built_at >= date('now', ?)
           GROUP BY d ORDER BY d""", (f"-{int(days)} days",)).fetchall()
    out = [dict(r) for r in rows]
    best = max((r["here"] for r in out), default=0)
    return {"days": out, "peak_pages": best,
            "peak_total": max((r["pages"] for r in out), default=0)}


def shard_summary(store):
    """Each shard: how much is claimed, how much of it is already built.

    The unclaimed remainder is reported as a shard of its own, because the
    question this answers is "what can I still hand to another machine", and
    that is the number no other view gives.
    """
    c = store.connect()
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                     "AND name='shards'").fetchone():
        return {"shards": []}
    meta = {r["shard"]: dict(r) for r in
            c.execute("SELECT * FROM shard_meta")}
    out = []
    for r in c.execute("""
            SELECT sh.shard                                   AS shard,
                   COUNT(*)                                   AS total,
                   SUM(CASE WHEN p.doc_id IS NULL THEN 0 ELSE 1 END) AS built
            FROM shards sh LEFT JOIN pdfs p ON p.doc_id = sh.doc_id
            GROUP BY sh.shard ORDER BY sh.shard"""):
        m = meta.get(r["shard"], {})
        out.append({"shard": r["shard"], "total": r["total"],
                    "built": r["built"], "colour": m.get("colour"),
                    "target_gb": m.get("target_gb"), "note": m.get("note")})
    # Arithmetic, not an anti-join. Asking SQLite for "group A records with
    # no shard and no PDF" means probing two tables for each of 400k rows and
    # took 90 s, which is not a price a page load can pay. Every term below
    # is either an indexed count on `grp` or a scan of a table with tens of
    # thousands of rows.
    n = lambda sql: c.execute(sql).fetchone()[0]
    # Two different things are called "group A" in this schema and mixing them
    # overstates the work left by about 95,000 manuscripts. `records.grp` is a
    # generated column that reads the rights label alone. What can actually be
    # built is `pdfbuild.folder_key`, which also requires the manuscript to
    # have been photographed -- no image, no PDF, whatever the licence says.
    total_a = n("SELECT COUNT(*) FROM records "
                "WHERE grp = 'A' AND is_digital = 1")
    # `pdfs.grp` already stores the folder key the builder chose, so this is a
    # scan of a small table and needs no join. Joining to `records` instead
    # cost 26 s, because the planner drove from the 397k-row side.
    built_a = n("SELECT COUNT(*) FROM pdfs WHERE grp = 'A'")
    # Claimed-but-unbuilt comes from the rows already gathered above, not
    # from a fourth query. Asking it directly cost 35 s: the planner drove
    # from `records` and probed `shards` for each of 397k rows, and forcing
    # the order with CROSS JOIN still cost 3 s, because `grp` is a generated
    # column whose CASE runs LIKE patterns per row.
    #
    # It is sound because shards are only ever cut from group A -- see
    # assign_shard.py, which filters on folder_key before choosing -- so
    # every member of every shard is a group A record.
    claimed_a = sum(x["total"] - x["built"] for x in out)
    free = total_a - built_a - claimed_a
    out.append({"shard": "none", "total": free, "built": 0,
                "colour": None, "target_gb": None,
                "note": "unassigned, group A, not yet built"})
    return {"shards": out}


def scan_pdfs(root):
    """Map the leading identifier of each PDF filename to its path."""
    found = {}
    root = pathlib.Path(root)
    if root.exists():
        for p in root.rglob("*.pdf"):
            # Skip Finder's AppleDouble sidecars: on exFAT every copied file
            # gets a `._name.pdf` companion, which is metadata, not a document.
            if p.name.startswith("._"):
                continue
            found.setdefault(p.stem.split(" - ")[0], str(p))
    return found


def serve(store, out_dir, viewer_dir, port=8778, host="127.0.0.1",
          user=None, password=None, token=None, state_dir=None):
    """Run the viewer.

    Binding beyond localhost is only allowed with credentials: the corpus is
    the whole point of the server, and an open port serving it to anyone who
    finds the URL is a different thing from browsing it yourself.

    `state_dir` is where the viewer may write. It defaults to the data
    directory, which is right when serving your own working copy, but the
    packaged app points it at the local machine instead: the corpus ships on
    an exFAT drive whose locking SQLite cannot rely on, and the drive may be
    write-protected or shared.
    """
    global DATA_ROOT
    if db._bulk_dest() is None:
        DATA_ROOT = pathlib.Path(out_dir).resolve()
    state_dir = pathlib.Path(state_dir or out_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    index_path = state_dir / "pdf_index.sqlite"
    search_path = index_file(out_dir)
    n_pdf = register_pdfs_fast(store, pathlib.Path(out_dir) / "pdf", index_path)
    global PDF_INDEX
    PDF_INDEX = index_path
    holders(store, warm=True)
    viewer_dir = pathlib.Path(viewer_dir)
    project_root = pathlib.Path(out_dir).parent

    # A Tailscale address is already an authenticated network: joining the
    # tailnet requires device authorisation, so binding only to that interface
    # delegates access control to Tailscale and needs no password of its own.
    # 0.0.0.0 is different — it also exposes the LAN and any public interface —
    # so that still requires credentials.
    def _is_tailnet(h):
        try:
            import ipaddress
            return ipaddress.ip_address(h) in ipaddress.ip_network("100.64.0.0/10")
        except ValueError:
            return False

    local = host in ("127.0.0.1", "localhost", "::1")
    tailnet = _is_tailnet(host)
    if not local and not tailnet and not (user and password) and not token:
        raise SystemExit(
            f"refusing to bind {host} without credentials.\n"
            "That address is reachable beyond your private network.\n"
            "Either bind your Tailscale address (tailscale ip -4) for\n"
            "password-free access limited to the tailnet, or pass --token."
        )
    expected = None
    if user and password:
        expected = base64.b64encode(f"{user}:{password}".encode()).decode()

    # A link is far easier to hand to someone than a Basic-auth dialog, which
    # renders as a blank page in some embedded browsers and — if credentials
    # are put in the URL instead — makes fetch() throw outright. The token
    # arrives once as ?k=..., is stored in a cookie, and the URL is cleaned.
    COOKIE = "ktiv_token"

    def token_ok(handler):
        if not token:
            return False
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        given = (qs.get("k") or [None])[0]
        if given and hmac.compare_digest(given, token):
            return "set"
        cookie = handler.headers.get("Cookie", "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and hmac.compare_digest(v, token):
                return True
        return False

    class Handler(BaseHTTPRequestHandler):
        server_version = "ktiv"

        def log_message(self, *a):
            pass

        def _authed(self):
            if not expected and not token:
                return True

            state = token_ok(self)
            if state == "set":
                # Store the token and bounce to the same path without ?k=,
                # so the secret does not linger in the address bar or in
                # anything the page later shares.
                u = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(u.query)
                qs.pop("k", None)
                clean = u.path + (
                    "?" + urllib.parse.urlencode(qs, doseq=True) if qs else "")
                self.send_response(302)
                self.send_header("Set-Cookie",
                                 f"{COOKIE}={token}; Path=/; SameSite=Lax; "
                                 f"Max-Age=31536000")
                self.send_header("Location", clean or "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            if state:
                return True

            if expected:
                got = self.headers.get("Authorization", "")
                # constant-time compare so the password can't be probed by timing
                if got.startswith("Basic ") and \
                        hmac.compare_digest(got[6:].strip(), expected):
                    return True

            # An explanatory page rather than a bare 401: a Basic-auth challenge
            # shows up as an empty window in embedded browsers with no hint why.
            body = ("<!doctype html><meta charset=utf-8>"
                    "<title>כתיב</title>"
                    "<style>body{font:15px/1.6 system-ui;margin:14vh auto;"
                    "max-width:34rem;padding:0 1.5rem;direction:rtl;"
                    "color:#241f19;background:#f6f4ef}code{background:#e8e2d6;"
                    "padding:.15em .4em;border-radius:4px;direction:ltr;"
                    "display:inline-block}</style>"
                    "<h2>נדרשת הרשאה</h2>"
                    "<p>הכתובת הזאת דורשת קישור עם אסימון גישה. "
                    "פתח את הקישור המלא שנשלח לך, בצורה:</p>"
                    "<p><code>http://HOST:PORT/?k=YOUR_TOKEN</code></p>"
                    "<p>האסימון נשמר בעוגייה, כך שצריך לפתוח אותו פעם אחת בלבד."
                    "</p>").encode()
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="ktiv"')
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _scans_zip(self, doc, size):
            """All of a manuscript's scans as one ZIP, for one click.

            The pages are fetched from iiif.nli.org.il as the ZIP is written
            — nothing is kept here — through the harvest's own client, so the
            same rate limit and retry rules apply and a download cannot
            hammer the server the harvest depends on. Stored, not deflated:
            JPEGs do not compress.
            """
            import zipfile
            from . import client as _client, harvest as _h, pdfbuild as _pb
            if size not in ("1200,", "2000,", "max"):
                size = "2000,"
            c = store.connect()
            rec = c.execute("SELECT * FROM records WHERE doc_id=?",
                            (doc,)).fetchone()
            pages = c.execute(
                "SELECT seq, fl_pid FROM pages WHERE doc_id=? AND "
                "fl_pid IS NOT NULL ORDER BY seq", (doc,)).fetchall()
            if not rec or not pages:
                return self._send(404, b'{"error":"no pages"}')
            stem = _pb.safe_name(rec).removesuffix(".pdf")[:90] or doc
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''"
                             + urllib.parse.quote(stem + ".zip"))
            self.end_headers()
            cl = _client.Client()
            width = max(3, len(str(len(pages))))
            try:
                with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED) as z:
                    for p in pages:
                        url = _h.image_url(p["fl_pid"], size=size)
                        data = cl.fetch(url, keepalive=True)
                        z.writestr(f"{stem} - {p['seq']:0{width}d}.jpg", data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _control_stop_quiet(self):
            """Stop the loop and the build, by verified pid, and wait."""
            procs = db.harvest_procs()
            targets = procs["pids"]["loop"] + procs["pids"]["building"]
            for sig in (signal.SIGTERM, signal.SIGKILL):
                for pid in targets:
                    try:
                        os.kill(pid, sig)
                    except (ProcessLookupError, PermissionError):
                        pass
                time.sleep(1.5)

        def _spawn_bulk(self, root, plan):
            """Launch the loop with this plan, detached.

            Through start_harvest.sh rather than the bulk script directly, so
            the same guard against a second concurrent build applies whether
            the job is started from here, from launchd, or by hand.
            """
            log = open(pathlib.Path(out_dir).parent / "logs"
                       / "pdf_production.log", "ab")
            env = dict(os.environ)
            env["IDS_FILE"] = plan.get("IDS_FILE", "")
            env["BUILD_GROUPS"] = plan.get("BUILD_GROUPS", "A")
            env["IMAGE_GROUPS"] = plan.get("IMAGE_GROUPS",
                                           env["BUILD_GROUPS"])
            subprocess.Popen(
                ["bash", str(root / "scripts" / "start_harvest.sh")],
                cwd=str(root), stdout=log, stderr=log, env=env,
                start_new_session=True)
            time.sleep(2.5)

        def _control(self, action):
            """Stop or start the bulk PDF job.

            Loopback only, whatever the credentials: a shared --token link is
            for reading the corpus, not for starting and stopping processes on
            the machine hosting it.
            """
            if self.client_address[0] not in ("127.0.0.1", "::1", "localhost"):
                return self._send(403, b'{"error":"control is localhost only"}')

            if action == "stop":
                procs = db.harvest_procs()
                # A move in progress is NOT a reason to refuse. This used to
                # return 409 whenever rsync was running, on the theory that
                # stopping mid-copy would split a batch across both disks — but
                # the kill below only ever signals the build and the loop, and
                # never rsync, so the move completes either way. The guard's
                # only real effect was to block the stop button at exactly the
                # moment it was needed: a disk down to 13 GB, a long move under
                # way, and a build that had to be paused to let it finish.

                # By pid, from the verified scan — never `pkill -f`. Matching on
                # a command-line substring kills anything that merely mentions
                # the job, including the shell of whoever is inspecting it.
                # The loop first, so it cannot open a fresh round underneath us.
                targets = procs["pids"]["loop"] + procs["pids"]["building"]
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    for pid in targets:
                        try:
                            os.kill(pid, sig)
                        except (ProcessLookupError, PermissionError):
                            pass
                    time.sleep(1.5)
                return self._send(200, json.dumps(
                    {"ok": True, "action": "stop", "signalled": targets,
                     "running": db.harvest_running()}).encode())

            if action == "move":
                # Move what is already built without waiting for the round to
                # end. The loop only moves at a round boundary, which can be
                # ten hours of output sitting on the build disk: fine when
                # there is room, and exactly what you want a button for when
                # there is not, or when the drive is about to be unplugged.
                procs = db.harvest_procs()
                if procs["moving"]:
                    return self._send(409, json.dumps(
                        {"error": "a move is already running"}).encode())
                dest = db._bulk_dest()
                if dest is None or not pathlib.Path(dest).exists():
                    return self._send(409, json.dumps(
                        {"error": "destination not mounted",
                         "dest": str(dest)}).encode())
                src = pathlib.Path(out_dir) / "pdf"
                pending = [f for f in src.rglob("*.pdf")
                           if not f.name.startswith("._")]
                if not pending:
                    return self._send(200, json.dumps(
                        {"ok": True, "action": "move", "files": 0,
                         "note": "nothing to move"}).encode())
                nbytes = sum(f.stat().st_size for f in pending)
                root = pathlib.Path(__file__).resolve().parent.parent
                log = open(pathlib.Path(out_dir).parent / "logs" / "pdf_production.log", "ab")
                # The loop's own flags: --exclude leaves half-written PDFs
                # behind, and detaching lets the copy outlive this request.
                subprocess.Popen(
                    ["rsync", "-a", "--remove-source-files", "--exclude=*.part",
                     str(src) + "/", str(pathlib.Path(dest) / "pdf") + "/"],
                    cwd=str(root), stdout=log, stderr=log,
                    start_new_session=True)
                time.sleep(1.5)
                return self._send(200, json.dumps(
                    {"ok": True, "action": "move", "files": len(pending),
                     "bytes": nbytes,
                     "moving": db.harvest_procs()["moving"]}).encode())

            if action == "plan":
                root = pathlib.Path(__file__).resolve().parent.parent
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    return self._send(400, b'{"error":"bad json"}')
                try:
                    plan = write_plan(root, body.get("groups"),
                                      body.get("images"), body.get("shard"),
                                      store=store)
                except ValueError as e:
                    return self._send(
                        400, json.dumps({"error": str(e)}).encode())
                # Saving alone changes nothing until the next round, which for
                # a run ordered biggest-first can be ten hours away. Restarting
                # is what makes the choice take effect now, so it is the
                # default -- but the caller can decline it.
                restarted = False
                if body.get("restart", True) and db.harvest_running():
                    self._control_stop_quiet()
                    restarted = True
                if body.get("restart", True):
                    self._spawn_bulk(root, plan)
                return self._send(200, json.dumps(
                    {"ok": True, "action": "plan", "plan": plan,
                     "restarted": restarted,
                     "running": db.harvest_running()}).encode())

            if action == "probe":
                return self._send(200, json.dumps(
                    probe_server(), ensure_ascii=False).encode())

            if action == "resume":
                # After a block lifts, a running build is usually asleep in
                # the breaker (up to 15 minutes a nap) or has given up. A
                # fresh process starts fetching at once. Only when the server
                # actually answers: restarting into a block just earns more.
                probe = probe_server()
                if probe.get("state") != "ok":
                    return self._send(409, json.dumps(
                        {"error": "server not ready", "probe": probe},
                        ensure_ascii=False).encode())
                root = pathlib.Path(__file__).resolve().parent.parent
                was_running = db.harvest_running()
                if was_running:
                    self._control_stop_quiet()
                self._spawn_bulk(root, read_plan(root))
                return self._send(200, json.dumps(
                    {"ok": True, "action": "resume", "probe": probe,
                     "restarted": was_running,
                     "running": db.harvest_running()},
                    ensure_ascii=False).encode())

            if action == "start":
                if db.harvest_running():
                    return self._send(409, b'{"error":"already running"}')
                # Through start_harvest.sh, like every other way of starting,
                # so its settings are the only ones. This used to replay the
                # command line saved at the last stop, which carried
                # --rate 12 past the switch to 3 and kept the harvest behind
                # a Cloudflare challenge for two days (2026-11-17..19).
                root = pathlib.Path(__file__).resolve().parent.parent
                self._spawn_bulk(root, read_plan(root))
                return self._send(200, json.dumps(
                    {"ok": True, "action": "start",
                     "running": db.harvest_running()}).encode())

            return self._send(404, b'{"error":"unknown action"}')

        def do_POST(self):
            try:
                if not self._authed():
                    return
                u = urllib.parse.urlparse(self.path)
                if u.path.startswith("/api/harvest/"):
                    return self._control(u.path.rsplit("/", 1)[-1])
                return self._send(404, b'{"error":"not found"}')
            except BrokenPipeError:
                pass
            except Exception as e:                       # noqa: BLE001
                import traceback
                traceback.print_exc()
                try:
                    self._send(500, json.dumps(
                        {"error": f"{type(e).__name__}: {e}"}).encode())
                except Exception:
                    pass
            finally:
                store.close()

        def do_GET(self):
            try:
                self._route()
            except BrokenPipeError:
                pass
            except Exception as e:                       # noqa: BLE001
                # Without this an exception just closed the socket, and the
                # client saw "Remote end closed connection without response"
                # with nothing in the log to explain it.
                import traceback
                traceback.print_exc()
                body = json.dumps({"error": f"{type(e).__name__}: {e}"}).encode()
                try:
                    self._send(500, body)
                except Exception:
                    pass
            finally:
                # One thread per request means one connection per request, and
                # each holds four descriptors. Letting the collector reclaim
                # them was fine under a shell's million-descriptor limit and
                # fatal under launchd's 256.
                store.close()

        def _route(self):
            if not self._authed():
                return
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            one = lambda k, d=None: (qs.get(k) or [d])[0]

            if u.path == "/api/search":
                digital = one("digital")
                has_pdf = one("haspdf")
                res = search(
                    store, q=one("q", "") or "", group=one("group") or None,
                    holder=one("holder") or None,
                    holder_exact=one("holder_exact") or None,
                    digital=None if digital in (None, "") else digital == "1",
                    has_pdf=None if has_pdf in (None, "") else has_pdf == "1",
                    shard=one("shard") or None,
                    limit=int(one("limit", "100")),
                    offset=int(one("offset", "0")), index_path=index_path,
                    search_path=search_path)
                return self._send(200, json.dumps(res, ensure_ascii=False).encode())

            if u.path == "/api/neighbors":
                digital = one("digital")
                res = neighbors(
                    store, one("doc_id") or "", n=one("n", "10"),
                    digital=None if digital in (None, "") else digital == "1",
                    index_path=index_path, search_path=search_path)
                return self._send(200, json.dumps(res, ensure_ascii=False).encode())

            if u.path == "/api/holders":
                return self._send(200, json.dumps(
                    holders(store), ensure_ascii=False).encode())

            if u.path == "/api/scans-zip":
                return self._scans_zip(one("doc_id") or "",
                                       one("size", "2000,"))

            if u.path == "/api/plan":
                root = pathlib.Path(__file__).resolve().parent.parent
                have = available_shards(root)
                summary = {x["shard"]: x for x in
                           shard_summary(store).get("shards", [])}
                # Only shards with both a database record and an id list can
                # actually be run, so the menu offers exactly those.
                opts = [{"shard": name, "file": f,
                         "total": summary.get(name, {}).get("total"),
                         "built": summary.get(name, {}).get("built"),
                         "colour": summary.get(name, {}).get("colour")}
                        for name, f in have.items()]
                return self._send(200, json.dumps(
                    {"plan": read_plan(root), "shards": opts},
                    ensure_ascii=False).encode())

            if u.path == "/api/rates":
                return self._send(200, json.dumps(
                    round_rates(pathlib.Path(out_dir).parent / "logs"
                                / "pdf_production.log"),
                    ensure_ascii=False).encode())

            if u.path == "/api/history":
                days = max(7, min(int(one("days", "45")), 365))
                return self._send(200, json.dumps(
                    daily_history(store, days), ensure_ascii=False).encode())

            if u.path == "/api/shards":
                return self._send(
                    200, json.dumps(shard_summary(store), ensure_ascii=False
                                    ).encode())

            if u.path == "/api/record":
                # Full extended catalogue for one record, in the same three
                # sections the PDF cover uses. Kept off the list endpoint on
                # purpose: it decompresses `raw`, which is far too expensive
                # to do for 300 rows per keystroke.
                from . import fields as _f, pdfbuild as _pb
                doc = one("doc_id") or ""
                c = store.connect()
                r = c.execute("SELECT * FROM records WHERE doc_id=?",
                              (doc,)).fetchone()
                if not r:
                    return self._send(404, b'{"error":"not found"}')
                raw = _f.unpack_raw(r["raw"]) or {}
                def sect(spec):
                    out = []
                    for label, keys in spec:
                        vals = _pb.merged_values(raw, keys) \
                            if keys is _pb.NOTE_FIELDS else _pb.raw_values(raw, keys)
                        if vals:
                            out.append({"label": label, "values": vals})
                    return out
                payload = {
                    "doc_id": doc,
                    "basic": sect(_pb.BASIC_SECTION),
                    "shelf": sect(_pb.SHELF_SECTION),
                    "extended": sect(_pb.EXTENDED_SECTION),
                    "notes": _pb.merged_values(raw, _pb.NOTE_FIELDS),
                    "field_count": len(raw),
                }
                return self._send(200, json.dumps(
                    payload, ensure_ascii=False).encode())

            if u.path == "/api/pages":
                # The page list for one manuscript, with IIIF URLs. Images are
                # referenced, never copied: the browser loads them straight
                # from iiif.nli.org.il. Verified to serve without a Referer
                # for groups A and B; group C answers 503, which the UI says.
                from . import harvest as _h
                doc = one("doc_id") or ""
                size = one("size", "1200,")
                c = store.connect()
                rows = c.execute(
                    "SELECT seq, fl_pid, label, width, height FROM pages "
                    "WHERE doc_id=? AND fl_pid IS NOT NULL ORDER BY seq",
                    (doc,)).fetchall()
                out = [{
                    "seq": r["seq"], "label": r["label"],
                    "w": r["width"], "h": r["height"],
                    "url": _h.image_url(r["fl_pid"], size=size),
                    "thumb": _h.image_url(r["fl_pid"], size="200,"),
                    "full": _h.image_url(r["fl_pid"], size="max"),
                } for r in rows]
                return self._send(200, json.dumps(
                    {"doc_id": doc, "pages": out}, ensure_ascii=False).encode())

            if u.path == "/api/progress":
                # One group, or a set the bulk job builds together ("A,B").
                grp = one("group", "A")
                parts = [g.strip().upper() for g in grp.split(",") if g.strip()]
                if not parts or any(g not in ("A", "B", "C", "N") for g in parts):
                    return self._send(400, b'{"error":"bad group"}')
                grp = ",".join(dict.fromkeys(parts))
                return self._send(200, json.dumps(
                    store.pdf_progress(grp), ensure_ascii=False).encode())

            if u.path == "/api/harvest":
                return self._send(200, json.dumps(
                    db.harvest_status(store, out_dir), ensure_ascii=False).encode())

            if u.path == "/api/size":
                # What the collection weighs on disk, for the portal's home
                # screen: the recorded size of every built PDF plus the
                # databases. Not a walk of the drive -- 410,000 files on exFAT
                # take many minutes to stat.
                c = store.connect()
                pdf = c.execute("SELECT COALESCE(SUM(bytes),0) n FROM pdfs"
                                ).fetchone()["n"]
                dbs = 0
                for f in (pathlib.Path(store.path),
                          pathlib.Path(out_dir) / "search_index.sqlite",
                          pathlib.Path(out_dir) / "pdf_index.sqlite"):
                    try:
                        dbs += f.stat().st_size
                    except OSError:
                        pass
                return self._send(200, json.dumps(
                    {"bytes": pdf + dbs,
                     "parts": {"pdfs": pdf, "databases": dbs}}).encode())

            if u.path == "/api/stats":
                if DATA_ROOT is not None and "dl_total" not in _HOLDERS:
                    holders(store)   # the drive's list is quick: wait for it
                counts = _local_record_counts(store)
                if counts is None:
                    c = store.connect()
                    counts = (c.execute("SELECT COUNT(*) n FROM records").fetchone()["n"],
                              c.execute("SELECT COUNT(*) n FROM records WHERE is_digital=1").fetchone()["n"])
                st = {"records": counts[0],
                      "digital": counts[1],
                      "pdfs": n_pdf,
                      # scanned and its scan PDF is here; None until the
                      # library list has loaded once (it is computed there)
                      "downloaded": _HOLDERS.get("dl_total")}
                return self._send(200, json.dumps(st).encode())

            if u.path.startswith("/pdf/"):
                rel = urllib.parse.unquote(u.path[len("/pdf/"):])
                # The client sends a path relative to the project, e.g.
                # "data/pdf/group_A/...". The same tail is valid under the
                # cold-storage drive, so try both bases — a manuscript is on
                # one or the other depending on whether its batch was archived.
                # The archive folder need not be called "data" (the package
                # names it "נתונים"), so under it the tail after "data/" is
                # what is looked up.
                tail = rel[len("data/"):] if rel.startswith("data/") else rel
                tries = [(project_root, rel), (pathlib.Path(out_dir), tail)]
                dest = cold_root()
                if dest is not None:
                    tries.append((pathlib.Path(dest), tail))
                for base, sub in tries:
                    base = base.resolve()
                    target = (base / sub).resolve()
                    # Containment check per base, so "../" cannot climb out.
                    if str(target).startswith(str(base)) and target.is_file():
                        try:
                            body = read_with_retry(target)
                        except PermissionError as e:
                            # Worth its own status and message: a reader
                            # seeing "not found" would conclude the
                            # manuscript is missing from the corpus, which is
                            # the wrong thing to believe and the wrong thing
                            # to report.
                            return self._send(503, json.dumps(
                                {"error": "the archive refused the file; "
                                          "it is usually readable a moment "
                                          "later — try again",
                                 "detail": str(e)[:200]},
                                ensure_ascii=False).encode())
                        return self._send(200, body, "application/pdf")
                return self._send(404, b'{"error":"not found"}')

            name = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
            f = (viewer_dir / name).resolve()
            if not str(f).startswith(str(viewer_dir.resolve())) or not f.is_file():
                return self._send(404, b"not found")
            ctype = {"html": "text/html; charset=utf-8",
                     "js": "text/javascript", "css": "text/css",
                     "json": "application/json"}.get(f.suffix.lstrip("."),
                                                     "application/octet-stream")
            return self._send(200, f.read_bytes(), ctype)

    srv = ThreadingHTTPServer((host, port), Handler)
    where = "localhost" if host in ("127.0.0.1", "localhost") else host
    print(f"viewer on http://{where}:{port}   ({n_pdf:,} PDFs indexed)")
    if token:
        print(f"share this link:  http://{where}:{port}/?k={token}")
    if expected:
        print(f"basic auth also accepted for user {user!r}")
    if not token and not expected:
        if tailnet:
            print("auth: none — reachable only from your tailnet "
                  "(Tailscale handles who gets in)")
        else:
            print("auth: none (localhost only)")
    srv.serve_forever()
