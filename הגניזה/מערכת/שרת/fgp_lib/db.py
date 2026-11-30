"""SQLite store. Disk is the source of truth for images; this tracks the
catalogue tree and what has been fetched."""

import os
import pathlib
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS libraries (
    site        TEXT NOT NULL,
    lib_id      TEXT NOT NULL,
    name        TEXT,
    is_title    INTEGER DEFAULT 0,
    digitized   INTEGER,
    PRIMARY KEY (site, lib_id, name)
);

CREATE TABLE IF NOT EXISTS collections (
    site        TEXT NOT NULL,
    coll_id     TEXT NOT NULL,
    lib_id      TEXT NOT NULL,
    name        TEXT,
    PRIMARY KEY (site, coll_id, lib_id)
);

CREATE TABLE IF NOT EXISTS volumes (
    site        TEXT NOT NULL,
    vol_id      TEXT NOT NULL,
    coll_id     TEXT NOT NULL,
    name        TEXT,
    PRIMARY KEY (site, vol_id, coll_id)
);

CREATE TABLE IF NOT EXISTS shelfmarks (
    site        TEXT NOT NULL,
    inventory   TEXT NOT NULL,
    lib_id      TEXT,
    lib_name    TEXT,
    coll_id     TEXT,
    coll_name   TEXT,
    vol_id      TEXT,
    text        TEXT,
    is_microfilm INTEGER DEFAULT 0,
    has_join    INTEGER DEFAULT 0,
    alma_id     TEXT,
    full_sm     TEXT,
    fgp_status  TEXT,          -- NULL | 'ok' | 'error:<msg>'
    n_fgps      INTEGER,
    PRIMARY KEY (site, inventory)
);
CREATE INDEX IF NOT EXISTS ix_sm_lib ON shelfmarks(site, lib_id);
CREATE INDEX IF NOT EXISTS ix_sm_status ON shelfmarks(site, fgp_status);

CREATE TABLE IF NOT EXISTS images (
    site        TEXT NOT NULL,
    fgp         TEXT NOT NULL,   -- e.g. C149605
    inventory   TEXT NOT NULL,
    seq         INTEGER,
    path        TEXT,            -- relative to the images root, once fetched
    bytes       INTEGER,
    status      TEXT,            -- NULL | 'ok' | 'skip:<reason>' | 'error:<msg>'
    fetched_at  REAL,
    label       TEXT,            -- Friedberg's own ImgLabel, e.g.
                                 -- "CUL: T-S NS 237.78 Fragment 1r, FGP No. C385344"
    PRIMARY KEY (site, fgp)
);
CREATE INDEX IF NOT EXISTS ix_img_inv ON images(site, inventory);
CREATE INDEX IF NOT EXISTS ix_img_status ON images(site, status);
/* The portal's "only photographed" filter asks, for each of 257,904
   shelfmarks, whether an ok image exists. With only the two indexes above the
   planner reaches for (site, status) — which matches 738,000 rows — and then
   scans that range looking for the inventory, once per shelfmark. The query did
   not finish inside 30 seconds. Covering all three columns makes each check a
   single seek. */
CREATE INDEX IF NOT EXISTS ix_img_inv_status ON images(site, inventory, status);

CREATE TABLE IF NOT EXISTS meta (
    site        TEXT NOT NULL,
    inventory   TEXT NOT NULL,
    fgp         TEXT,            -- the FGP number used to prime the session
    status      TEXT,            -- NULL | 'ok' | 'error:<msg>'
    fetched_at  REAL,
    data        BLOB,            -- zlib(JSON) of the parsed tabs
    PRIMARY KEY (site, inventory)
);
CREATE INDEX IF NOT EXISTS ix_meta_status ON meta(site, status);

-- Keyed by position, not by guid. A transcription's guid is minted fresh on
-- every request, so keying on it made each re-harvest insert a duplicate row
-- and re-download the same PDF under a new name. `seq` is stable (the order
-- the tab lists them in); `guid` is just the latest handle, refreshed on each
-- harvest. Scan SigIds are stable and land in the same column.
CREATE TABLE IF NOT EXISTS files (
    site        TEXT NOT NULL,
    inventory   TEXT NOT NULL,
    kind        TEXT NOT NULL,   -- 'transcription' | 'catalog'
    seq         INTEGER NOT NULL,
    guid        TEXT,
    path        TEXT,
    bytes       INTEGER,
    status      TEXT,
    fetched_at  REAL,
    PRIMARY KEY (site, inventory, kind, seq)
);
CREATE INDEX IF NOT EXISTS ix_files_status ON files(site, status);

CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def immutable_uri(path):
    """SQLite URI for a read-only open.

    Windows needs the triple-slash form — `file:D:/x.db` is read as a relative
    path with a hostname, while `file:///D:/x.db` is not — and a `?` or `#`
    anywhere in the path has to be escaped or it starts the query string.
    """
    p = pathlib.Path(path).resolve().as_posix()
    p = p.replace("?", "%3f").replace("#", "%23")
    if not p.startswith("/"):
        p = "/" + p                      # drive-letter paths: /D:/...
    return "file://" + p + "?immutable=1"


class Store:
    def __init__(self, path, readonly=False):
        self.path = path
        self.readonly = readonly
        if not readonly:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._local = threading.local()
        with self.conn() as c:
            if not readonly:
                c.executescript(SCHEMA)

    def conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            if self.readonly:
                # immutable=1, not merely mode=ro. Measured opening the 788 MB
                # search index from the exFAT drive: normal 63.7s, read-only
                # 56.3s, immutable 9.3s — and a query went from 0.32s to
                # instant. The cost is real locking and change-detection I/O,
                # which immutable skips entirely by promising no other writer.
                uri = immutable_uri(self.path)
                c = sqlite3.connect(uri, uri=True, timeout=60,
                                    check_same_thread=False)
            else:
                c = sqlite3.connect(self.path, timeout=60, isolation_level=None)
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")
            c.row_factory = sqlite3.Row
            self._local.conn = c
        return c

    # ---- writes ---------------------------------------------------------

    def put_libraries(self, site, rows):
        with self.conn() as c:
            c.executemany(
                "INSERT OR REPLACE INTO libraries(site,lib_id,name,is_title,digitized)"
                " VALUES (?,?,?,?,?)",
                [(site, r["lib_id"], r["name"], r["is_title"], r["digitized"])
                 for r in rows])

    def put_collections(self, site, lib_id, rows):
        with self.conn() as c:
            c.executemany(
                "INSERT OR REPLACE INTO collections(site,coll_id,lib_id,name)"
                " VALUES (?,?,?,?)",
                [(site, str(r["value"]), lib_id, r["key"]) for r in rows])

    def put_volumes(self, site, coll_id, rows):
        with self.conn() as c:
            c.executemany(
                "INSERT OR REPLACE INTO volumes(site,vol_id,coll_id,name)"
                " VALUES (?,?,?,?)",
                [(site, str(r["value"]), coll_id, r["key"]) for r in rows])

    def put_shelfmarks(self, site, rows):
        """rows: dicts with inventory, text, lib_id, lib_name, coll_id,
        coll_name, vol_id, is_microfilm, has_join.

        Catalogue-derived collections return *composite* values — a single
        entry whose Value is "198001;199001", i.e. one catalogue heading
        covering several physical items. Stored whole, that string 500s every
        call downstream. Split it; INSERT OR IGNORE then folds each part into
        the canonical row from the physical collection.
        """
        flat = []
        for r in rows:
            for inv in str(r["inventory"]).split(";"):
                inv = inv.strip()
                if inv:
                    flat.append((
                        site, inv, r.get("lib_id"), r.get("lib_name"),
                        r.get("coll_id"), r.get("coll_name"), r.get("vol_id"),
                        r.get("text"), int(r.get("is_microfilm") or 0),
                        int(r.get("has_join") or 0)))
        with self.conn() as c:
            c.executemany(
                "INSERT OR IGNORE INTO shelfmarks"
                "(site,inventory,lib_id,lib_name,coll_id,coll_name,vol_id,"
                " text,is_microfilm,has_join) VALUES (?,?,?,?,?,?,?,?,?,?)",
                flat)

    def set_shelfmark_fgps(self, site, inventory, status, n_fgps=None,
                           alma_id=None, full_sm=None):
        with self.conn() as c:
            c.execute(
                "UPDATE shelfmarks SET fgp_status=?, n_fgps=COALESCE(?,n_fgps),"
                " alma_id=COALESCE(?,alma_id), full_sm=COALESCE(?,full_sm)"
                " WHERE site=? AND inventory=?",
                (status, n_fgps, alma_id, full_sm, site, inventory))

    def put_images(self, site, inventory, fgps):
        with self.conn() as c:
            c.executemany(
                "INSERT OR IGNORE INTO images(site,fgp,inventory,seq)"
                " VALUES (?,?,?,?)",
                [(site, f, inventory, i + 1) for i, f in enumerate(fgps)])

    def mark_image(self, site, fgp, status, path=None, nbytes=None, ts=None):
        with self.conn() as c:
            c.execute(
                "UPDATE images SET status=?, path=COALESCE(?,path),"
                " bytes=COALESCE(?,bytes), fetched_at=COALESCE(?,fetched_at)"
                " WHERE site=? AND fgp=?",
                (status, path, nbytes, ts, site, fgp))

    def put_meta(self, site, inventory, fgp, status, data=None, ts=None):
        with self.conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO meta(site,inventory,fgp,status,"
                "fetched_at,data) VALUES (?,?,?,?,?,?)",
                (site, inventory, fgp, status, ts, data))

    def put_files(self, site, inventory, kind, guids):
        """Refresh the handle for each position, keeping status and path."""
        with self.conn() as c:
            c.executemany(
                "INSERT INTO files(site,inventory,kind,seq,guid)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(site,inventory,kind,seq) DO UPDATE SET guid=excluded.guid",
                [(site, inventory, kind, i + 1, g)
                 for i, g in enumerate(guids)])

    def mark_file(self, site, inventory, kind, seq, status,
                  path=None, nbytes=None, ts=None):
        with self.conn() as c:
            c.execute(
                "UPDATE files SET status=?, path=COALESCE(?,path),"
                " bytes=COALESCE(?,bytes), fetched_at=COALESCE(?,fetched_at)"
                " WHERE site=? AND inventory=? AND kind=? AND seq=?",
                (status, path, nbytes, ts, site, inventory, kind, seq))

    def pending_meta(self, site, limit=None):
        """Items with no metadata yet.

        LEFT JOIN, not JOIN: an item that was never photographed has no row in
        `images`, and an inner join dropped those silently — 98 items on the
        Nachum site, ~30k on the Genizah one. They have catalogue records all
        the same, reachable by the shelfmark route in `meta.MetaSession`.
        """
        q = ("SELECT s.inventory, MIN(i.fgp) AS fgp, s.text, s.full_sm "
             "FROM shelfmarks s "
             "LEFT JOIN images i ON i.site=s.site AND i.inventory=s.inventory "
             "LEFT JOIN meta m ON m.site=s.site AND m.inventory=s.inventory "
             "WHERE s.site=? AND (m.status IS NULL OR m.status LIKE 'error%') "
             "GROUP BY s.inventory")
        if limit:
            q += f" LIMIT {int(limit)}"
        return self.conn().execute(q, (site,)).fetchall()

    def pending_files(self, site, limit=None):
        q = ("SELECT f.*, s.text, s.lib_name, s.coll_name FROM files f "
             "JOIN shelfmarks s ON s.site=f.site AND s.inventory=f.inventory "
             "WHERE f.site=? AND (f.status IS NULL OR f.status LIKE 'error%')")
        if limit:
            q += f" LIMIT {int(limit)}"
        return self.conn().execute(q, (site,)).fetchall()

    def put_labels(self, site, pairs):
        """pairs: (fgp, ImgLabel). The label is the authoritative caption the
        site itself prints under the image — the only place the library's short
        code and the "Fragment 1r" side designation exist."""
        with self.conn() as c:
            c.executemany(
                "UPDATE images SET label=? WHERE site=? AND fgp=?",
                [(lab, site, fgp) for fgp, lab in pairs])

    def pending_labels(self, site, limit=None):
        """One row per shelfmark: priming the session once yields the labels
        for every image it holds."""
        q = ("SELECT s.inventory, MIN(i.fgp) AS fgp FROM shelfmarks s "
             "JOIN images i ON i.site=s.site AND i.inventory=s.inventory "
             "WHERE s.site=? AND i.label IS NULL GROUP BY s.inventory")
        if limit:
            q += f" LIMIT {int(limit)}"
        return self.conn().execute(q, (site,)).fetchall()

    def set_state(self, key, value):
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO state(key,value) VALUES (?,?)",
                      (key, str(value)))

    def get_state(self, key, default=None):
        r = self.conn().execute("SELECT value FROM state WHERE key=?",
                                (key,)).fetchone()
        return r["value"] if r else default

    # ---- reads ----------------------------------------------------------

    def libraries(self, site):
        return self.conn().execute(
            "SELECT * FROM libraries WHERE site=? AND is_title=0"
            " ORDER BY CAST(lib_id AS INTEGER)", (site,)).fetchall()

    def collections(self, site, lib_id):
        return self.conn().execute(
            "SELECT * FROM collections WHERE site=? AND lib_id=?",
            (site, lib_id)).fetchall()

    def pending_shelfmarks(self, site, limit=None):
        q = ("SELECT inventory FROM shelfmarks WHERE site=? AND "
             "(fgp_status IS NULL OR fgp_status LIKE 'error%')")
        if limit:
            q += f" LIMIT {int(limit)}"
        return [r["inventory"] for r in self.conn().execute(q, (site,))]

    def pending_images(self, site, limit=None, order="inventory"):
        q = ("SELECT fgp, inventory, seq FROM images WHERE site=? AND "
             "(status IS NULL OR status LIKE 'error%') "
             f"ORDER BY {order}, seq")
        if limit:
            q += f" LIMIT {int(limit)}"
        return self.conn().execute(q, (site,)).fetchall()

    def counts(self, site):
        c = self.conn()
        one = lambda q: c.execute(q, (site,)).fetchone()[0]      # noqa: E731
        return {
            "libraries": one("SELECT COUNT(*) FROM libraries WHERE site=? AND is_title=0"),
            "collections": one("SELECT COUNT(*) FROM collections WHERE site=?"),
            "volumes": one("SELECT COUNT(*) FROM volumes WHERE site=?"),
            "shelfmarks": one("SELECT COUNT(*) FROM shelfmarks WHERE site=?"),
            "shelfmarks_listed": one(
                "SELECT COUNT(*) FROM shelfmarks WHERE site=? AND fgp_status='ok'"),
            "images": one("SELECT COUNT(*) FROM images WHERE site=?"),
            "images_ok": one("SELECT COUNT(*) FROM images WHERE site=? AND status='ok'"),
            "images_err": one(
                "SELECT COUNT(*) FROM images WHERE site=? AND status LIKE 'error%'"),
            "images_skip": one(
                "SELECT COUNT(*) FROM images WHERE site=? AND status LIKE 'skip%'"),
            "bytes": one(
                "SELECT COALESCE(SUM(bytes),0) FROM images WHERE site=? AND status='ok'"),
            "meta_ok": one("SELECT COUNT(*) FROM meta WHERE site=? AND status='ok'"),
            "meta_err": one(
                "SELECT COUNT(*) FROM meta WHERE site=? AND status LIKE 'error%'"),
            "files": one("SELECT COUNT(*) FROM files WHERE site=?"),
            "files_ok": one("SELECT COUNT(*) FROM files WHERE site=? AND status='ok'"),
            "labels_ok": one(
                "SELECT COUNT(*) FROM images WHERE site=? AND label IS NOT NULL"),
        }
