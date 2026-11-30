"""The portal: search, image viewing, and live harvest progress.

Search runs against an FTS5 index in its own database file when one has been
built (`fgp.py search-index`), and falls back to LIKE over the shelfmark
columns when it has not — so the portal is useful before the index exists and
fast afterwards.

The index is a separate file on purpose: building FTS5 inside fgp.sqlite needs
a write lock that a running harvest holds for hours.
"""

import base64
import csv
import hashlib
import signal
import subprocess
import sys
import hmac
import json
import mimetypes
import os
import re
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import db as dbmod
from . import imgops
from . import meta as metamod
from .config import SITES

FTS_COLS = ["shelfmark", "library", "collection", "alma", "catalogue"]


def index_path(store):
    """Beside the main database, never on the external drive: SQLite on that
    exFAT volume hung in uninterruptible I/O in the sibling ktiv project, and
    the index is small enough that keeping it on the SSD costs nothing."""
    return pathlib.Path(store.path).parent / "search_index.sqlite"


def build_index(store, out_dir=None, site=None, verbose=True, batch=5000):
    path = index_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path), isolation_level=None)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("DROP TABLE IF EXISTS search")
    c.execute("DROP TABLE IF EXISTS search_sub")
    cols = ", ".join(FTS_COLS)
    c.execute(f"""CREATE VIRTUAL TABLE search USING fts5(
                    site UNINDEXED, inventory UNINDEXED, {cols},
                    tokenize='unicode61 remove_diacritics 2')""")
    # Hebrew glues its prefixes to the word: the catalogue says "קטעים ברפואה",
    # so a word/prefix search for "רפואה" finds nothing. A trigram index
    # matches inside words and rescues exactly that case. Kept as a second
    # table because the tokenizer is a property of the table, not the column.
    c.execute(f"""CREATE VIRTUAL TABLE search_sub USING fts5(
                    site UNINDEXED, inventory UNINDEXED, {cols},
                    tokenize='trigram')""")
    q = ("SELECT s.site, s.inventory, s.text, s.lib_name, s.coll_name, "
         "       s.alma_id, s.full_sm, m.data "
         "FROM shelfmarks s LEFT JOIN meta m "
         "  ON m.site=s.site AND m.inventory=s.inventory")
    args = ()
    if site:
        q += " WHERE s.site=?"
        args = (site,)
    read = store.conn().execute(q, args)
    total = 0
    while True:
        chunk = read.fetchmany(batch)
        if not chunk:
            break
        rows = []
        for r in chunk:
            cat = ""
            if r["data"]:
                try:
                    d = metamod.unpack(r["data"]) or {}
                    parts = []
                    for tab in (d.get("tabs") or {}).values():
                        for sec in (tab.get("fields") or {}).values():
                            parts.extend(str(v) for v in sec.values())
                        for row in (tab.get("rows") or [])[:60]:
                            parts.extend(row)
                    cat = " ; ".join(dict.fromkeys(parts))[:8000]
                except Exception:                             # noqa: BLE001
                    cat = ""
            rows.append((r["site"], r["inventory"], r["text"] or "",
                         r["lib_name"] or "", r["coll_name"] or "",
                         r["alma_id"] or "", cat))
        c.execute("BEGIN")
        c.executemany(
            f"INSERT INTO search(site,inventory,{cols}) "
            f"VALUES (?,?,?,?,?,?,?)", rows)
        c.executemany(
            f"INSERT INTO search_sub(site,inventory,{cols}) "
            f"VALUES (?,?,?,?,?,?,?)", rows)
        c.execute("COMMIT")
        total += len(rows)
        if verbose and total % 50000 == 0:
            print(f"  indexed {total:,}", flush=True)
    c.close()
    if verbose:
        print(f"search index built: {total:,} rows -> {path}")
    return total


def _fts_query(q):
    """Turn user input into an FTS5 MATCH expression, quoting each term so
    punctuation in shelfmarks (T-S A1.1) cannot be read as syntax."""
    terms = [t for t in q.replace('"', " ").split() if t]
    if not terms:
        return None
    return " AND ".join(f'"{t}"*' for t in terms)


def progress(store, site):
    """Rate measured over 10-minute buckets that contain work.

    Wall-clock elapsed would read an overnight pause as a collapse in speed
    and inflate the ETA, so only active buckets count; `active_minutes` is
    reported alongside so the figure stays auditable.
    """
    c = store.conn()
    row = c.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(bytes),0) b FROM images "
        "WHERE site=? AND status='ok'", (site,)).fetchone()
    total = c.execute("SELECT COUNT(*) FROM images WHERE site=?",
                      (site,)).fetchone()[0]
    skipped = c.execute(
        "SELECT COUNT(*) FROM images WHERE site=? AND status LIKE 'skip%'",
        (site,)).fetchone()[0]
    buckets = c.execute(
        "SELECT CAST(fetched_at/600 AS INTEGER) k, COUNT(*) n "
        "FROM images WHERE site=? AND status='ok' AND fetched_at IS NOT NULL "
        "GROUP BY k", (site,)).fetchall()
    active_min = len(buckets) * 10
    done, nbytes = row["n"], row["b"]
    rate = (done / (active_min * 60)) if active_min else 0
    remaining = max(total - done - skipped, 0)
    recent = c.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(bytes),0) b FROM images "
        "WHERE site=? AND status='ok' AND fetched_at > ?",
        (site, time.time() - 3600)).fetchone()
    return {
        "site": site, "total": total, "done": done, "skipped": skipped,
        "remaining": remaining, "bytes": nbytes,
        "mb_per_image": (nbytes / done / 1e6) if done else 0,
        "rate_per_s": rate, "active_minutes": active_min,
        "eta_hours": (remaining / rate / 3600) if rate else None,
        "projected_bytes": nbytes + remaining * (nbytes / done) if done else 0,
        "last_hour": {"images": recent["n"], "bytes": recent["b"]},
        "series": [{"t": k * 600, "n": n} for k, n in
                   sorted((r["k"], r["n"]) for r in buckets)][-144:],
    }


# A page image is a 2 MB, 4000px master. Sending 348 of those to a browser
# because it wants a contact sheet is the difference between a usable gallery
# and a stalled tab, so thumbnails are generated once and cached on the SSD.
# macOS ships `sips`, which avoids adding an imaging dependency.
_THUMB_LOCK = threading.Lock()
_THUMB_INFLIGHT = {}


def thumb_for(cache_dir, src, size=400, quality="best"):
    """`quality` maps straight to sips formatOptions. Measured on a 39 MP page
    downscaled to 400px: low 12 KB, normal 24 KB, high 42 KB (sips' default),
    best 186 KB. Default is `best` — the archive itself is stored byte-for-byte
    as the server sent it, and the preview should not be the one place quality
    is quietly thrown away."""
    src = pathlib.Path(src)
    try:
        st = src.stat()
    except OSError:
        return None
    # The file's mtime and size are part of the key, so rotating a page in the
    # viewer retires its cached thumbnails rather than serving the old angle
    # until someone clears the cache by hand.
    key = hashlib.sha1(
        f"{src}|{size}|{quality}|{st.st_mtime_ns}|{st.st_size}".encode()
    ).hexdigest()
    dest = pathlib.Path(cache_dir) / key[:2] / f"{key}.jpg"
    if dest.is_file() and dest.stat().st_size:
        return dest
    # One worker per key: a gallery opens dozens of requests at once and
    # without this they would all shell out for the same file.
    with _THUMB_LOCK:
        lock = _THUMB_INFLIGHT.setdefault(key, threading.Lock())
    with lock:
        if dest.is_file() and dest.stat().st_size:
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part")
        made = False
        try:
            # sips ships with macOS. Elsewhere fall back to Pillow if it is
            # installed; if neither exists the caller serves the full image,
            # which is heavier but never leaves the gallery blank.
            if shutil.which("sips"):
                subprocess.run(
                    ["sips", "-Z", str(size), "-s", "format", "jpeg",
                     "-s", "formatOptions", quality,
                     str(src), "--out", str(tmp)],
                    check=True, capture_output=True, timeout=120)
                made = True
            else:
                try:
                    from PIL import Image
                except ImportError:
                    return None
                with Image.open(src) as im:
                    im.draft("RGB", (size * 2, size * 2))
                    im.thumbnail((size, size))
                    im.convert("RGB").save(tmp, "JPEG",
                                           quality=95 if quality == "best" else 85)
                made = True
            if made:
                os.replace(tmp, dest)
        except Exception:                                     # noqa: BLE001
            try:
                tmp.unlink()
            except OSError:
                pass
            return None
        finally:
            with _THUMB_LOCK:
                _THUMB_INFLIGHT.pop(key, None)
    return dest


STAGES = ("catalog", "inventory", "images", "meta", "files", "labels")


def running_jobs():
    """Every harvest process, found by scanning ps rather than by pattern-kill.

    `pkill -f` matches on a command-line substring, which will happily kill the
    shell of whoever is inspecting the job — so nothing here ever kills by
    pattern. Signals go to pids that this scan actually verified.
    """
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    jobs = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid, _, cmd = line.partition(" ")
        # Anchored at the start, and the interpreter must be the first token:
        # a plain substring test matches any shell that merely *mentions* the
        # job — a `until ! pgrep -f "fgp.py catalog"` waiter shows up as a
        # catalog job, and "stop" would then kill that shell instead.
        m = re.match(r"\S*[Pp]ython\S*\s+\S*fgp\.py\s+([a-z-]+)", cmd)
        if not m or m.group(1) not in STAGES:
            continue
        site = "genizah"
        ms = re.search(r"--site\s+(\w+)", cmd)
        if ms:
            site = ms.group(1)
        try:
            jobs.append({"pid": int(pid), "stage": m.group(1), "site": site,
                         "cmd": cmd.strip()})
        except ValueError:
            continue
    return jobs


# Rename progress. The stage writes nothing to the database — it renames files
# on a disk that may not even be the one the portal serves — so progress is
# read off the mapping file it wrote before starting. Entries are applied in
# order, so a binary search finds the frontier in ~20 stat calls instead of
# walking 738,864 of them across a spinning drive.
_RENAME_SEEN = {}


def rename_progress(log_dir=None):
    import glob
    log_dir = log_dir or (pathlib.Path(__file__).resolve().parent.parent / "logs")
    maps = sorted(glob.glob(str(pathlib.Path(log_dir) / "rename_*.csv")),
                  key=os.path.getmtime)
    if not maps:
        return {"active": False}
    newest = maps[-1]
    try:
        with open(newest, newline="") as f:
            rows = [r for r in csv.reader(f)][1:]
    except OSError:
        return {"active": False}
    if not rows:
        return {"active": False}
    exists = lambda i: os.path.exists(rows[i][2])          # noqa: E731
    if exists(len(rows) - 1):
        done = len(rows)
    else:
        lo, hi = 0, len(rows) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if exists(mid):
                lo = mid
            else:
                hi = mid - 1
        done = lo + (1 if exists(lo) else 0)
    now = time.time()
    prev = _RENAME_SEEN.get(newest)
    # Keep the last rate we managed to measure. Recomputing from scratch on
    # every request made the figure flicker to null, because each successful
    # call reset the baseline and the next one was then too close to it.
    rate = prev[2] if prev else None
    if prev is None:
        _RENAME_SEEN[newest] = (now, done, None)
    elif now - prev[0] >= 30 and done > prev[1]:
        rate = (done - prev[1]) / (now - prev[0])
        _RENAME_SEEN[newest] = (now, done, rate)
    return {"active": done < len(rows), "done": done, "total": len(rows),
            "rate": rate, "map": os.path.basename(newest),
            "eta_hours": ((len(rows) - done) / rate / 3600) if rate else None}


def download_name(lib_code, shelfmark, collection, fgp, with_collection=False):
    """The name a file carries when the user downloads it.

    Naming happens here rather than on disk: renaming 827,596 files across a
    spinning exFAT drive measured 22 hours, and it has to be redone whenever
    the convention changes. The stored files keep their FGP names, which are
    stable and never collide; the agreed name is applied to the copy the user
    actually receives.
    """
    from .rename import compose_name
    sm = shelfmark or ""
    if with_collection and collection:
        sm = f"{collection} {sm}".strip()
    return compose_name(lib_code, sm, fgp)


def _safe(name, limit=120):
    """Trim a string down to something every filesystem will accept."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "")
    # Strip twice: removing a trailing dot can expose the space in front of it,
    # and a name ending in either upsets Windows.
    return re.sub(r"\s+", " ", name).strip(" .")[:limit].strip(" .")


def resolve_file(directory, stored_name, *candidates):
    """Find a file that may already have been renamed on disk.

    A partial rename pass left some files under their new names and some under
    their FGP names, so neither is guaranteed. Try what the database recorded,
    then the names the convention would produce.
    """
    for n in (stored_name, *candidates):
        if not n:
            continue
        p = pathlib.Path(directory) / n
        if p.is_file():
            return p
    return None


# Sites allowed to ask a reader's local portal whether it holds an item. The
# answer is catalogue data that is public at the source, but "which archive is
# on this person's machine" is not something any page should be able to probe,
# so this is an allowlist and not `*`.
DEFAULT_LINK_ORIGINS = ("https://genizahsearch.com", "https://www.genizahsearch.com")


def serve(store, out_dir, viewer_dir, port=8779, host="127.0.0.1",
          user=None, password=None, token=None, link_origins=None):
    out_dir = pathlib.Path(out_dir)
    viewer_dir = pathlib.Path(viewer_dir)
    idx = index_path(store)
    have_index = idx.exists()
    from .rename import library_codes
    lib_codes = {}
    for _site in ("genizah", "nachum"):
        try:
            lib_codes.update(library_codes(store, _site))
        except Exception:                                     # noqa: BLE001
            pass
    lib_codes.setdefault("Nahum", "Nahum")
    # Cache beside the database when we own that directory; otherwise on the
    # local machine. The portable build runs from an external drive that may be
    # slow, full or write-protected, and a thumbnail cache is disposable.
    if store.readonly:
        thumb_dir = pathlib.Path(tempfile.gettempdir()) / "fgp_thumbs"
    else:
        thumb_dir = pathlib.Path(store.path).parent / "thumbs"
    thumb_dir.mkdir(parents=True, exist_ok=True)

    local = host in ("127.0.0.1", "localhost", "::1")
    if not local and not (user and password) and not token:
        raise SystemExit(
            f"refusing to bind {host} without credentials — that address is "
            "reachable beyond this machine. Pass --user/--password or --token.")
    expected = (base64.b64encode(f"{user}:{password}".encode()).decode()
                if user and password else None)
    COOKIE = "fgp_token"
    ORIGINS = (set(DEFAULT_LINK_ORIGINS) if link_origins is None
               else {o.strip().rstrip("/") for o in link_origins if o.strip()})

    def conn():
        if store.readonly:
            c = sqlite3.connect(dbmod.immutable_uri(store.path),
                                uri=True, timeout=30)
        else:
            c = sqlite3.connect(store.path, timeout=30)
        c.row_factory = sqlite3.Row
        if have_index:
            if store.readonly:
                c.execute("ATTACH DATABASE ? AS ix",
                          (dbmod.immutable_uri(idx),))
            else:
                c.execute("ATTACH DATABASE ? AS ix", (str(idx),))
        return c

    # The archive usually lives on a USB drive, and the first query after the
    # portal starts pays for every page it touches with a seek: on a cold
    # drive, opening one library took long enough to look like a hang, while
    # the same query warm takes 0.3 s. Read the tables a listing needs once,
    # in the background, so the OS cache holds them before the reader asks.
    # About 110 MB, read in index order — mostly sequential.
    def warm():
        try:
            c = conn()
            for sql in (
                    "SELECT COUNT(*) FROM shelfmarks",
                    "SELECT COUNT(*) FROM shelfmarks INDEXED BY ix_sm_lib "
                    "WHERE lib_name IS NOT NULL",
                    "SELECT COUNT(*) FROM images INDEXED BY ix_img_inv_status "
                    "WHERE site IS NOT NULL",
                    "SELECT COUNT(*) FROM meta",
                    "SELECT COUNT(*) FROM files"):
                try:
                    c.execute(sql).fetchone()
                except sqlite3.Error:
                    pass
            c.close()
        except Exception:                                     # noqa: BLE001
            pass
    threading.Thread(target=warm, daemon=True).start()

    # Totals of a search, keyed by everything that decides them. Paging
    # through a result set asks the same count again for every page, and the
    # count — not the 50 rows — is the expensive half. The archive is served
    # read-only, so a total cannot go stale while the portal runs.
    counts = {}
    counts_lock = threading.Lock()

    # Shelf order per library, for walking from one shelfmark to the next by
    # number whatever search the reader came in from. Built on first use (the
    # largest library, CUL, is ~140k rows and sorts in well under a second)
    # and kept: the archive is served read-only.
    seqs = {}
    seqs_lock = threading.Lock()

    def natkey(s):
        """Numbers compared as numbers: "T-S 10J9.2" before "T-S 10J9.10".
        re.split on a capture group alternates text, digits, text…, so every
        position holds the same type in every key."""
        parts = re.split(r"(\d+)", s or "")
        return [int(x) if i % 2 else x.casefold() for i, x in enumerate(parts)]

    ROW_SQL = (
        "SELECT s.site,s.inventory,s.text,s.lib_name,s.coll_name,"
        " s.alma_id,s.n_fgps,"
        " (SELECT COUNT(*) FROM images i WHERE i.site=s.site AND"
        "  i.inventory=s.inventory AND i.status='ok') img_ok,"
        " (SELECT COUNT(*) FROM images i WHERE i.site=s.site AND"
        "  i.inventory=s.inventory AND i.status LIKE 'missing:%') img_missing,"
        " (SELECT COUNT(*) FROM files f WHERE f.site=s.site AND"
        "  f.inventory=s.inventory AND f.status='ok') files_ok,"
        " (m.status IS NOT NULL) has_meta "
        "FROM shelfmarks s LEFT JOIN meta m ON m.site=s.site"
        " AND m.inventory=s.inventory ")

    class Handler(BaseHTTPRequestHandler):
        server_version = "fgp-portal"
        # Chunked transfer is an HTTP/1.1 feature, and the ZIP download streams
        # without knowing its length up front. Every other response already
        # sets Content-Length, which 1.1 requires for keep-alive to work.
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):
            # Silent by default — a gallery opens hundreds of image requests
            # and the console becomes useless. FGP_LOG=1 turns it back on,
            # which is the only way to see what a browser is actually asking
            # for when the screen disagrees with the disk.
            if os.environ.get("FGP_LOG"):
                # Everything arrives from 127.0.0.1, so the address says
                # nothing about who asked. A short client tag is what lets one
                # browser's session be picked out of another's.
                ua = self.headers.get("User-Agent", "") or ""
                who = ("chrome" if "Chrome" in ua and "Edg" not in ua else
                       "safari" if "Safari" in ua else
                       "curl" if "curl" in ua else "other")
                sys.stderr.write("%s [%s] %s\n" % (self.log_date_time_string(),
                                                   who, fmt % a))
                sys.stderr.flush()

        def _authed(self):
            if not expected and not token:
                return True
            if expected:
                got = self.headers.get("Authorization", "")
                if got.startswith("Basic ") and hmac.compare_digest(
                        got[6:], expected):
                    return True
            if token:
                qs = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query)
                if hmac.compare_digest((qs.get("k") or [""])[0] or "", token):
                    return "set"
                for part in self.headers.get("Cookie", "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == COOKIE and hmac.compare_digest(v, token):
                        return True
            return False

        def _send(self, code, body, ctype="application/json; charset=utf-8",
                  extra=None):
            if isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _file(self, path, ctype=None):
            p = pathlib.Path(path)
            if not p.is_file():
                return self._send(404, json.dumps({"error": "not found"}))
            ctype = ctype or (mimetypes.guess_type(str(p))[0]
                              or "application/octet-stream")
            st = p.stat()
            size = st.st_size
            # A validator, and `no-cache` meaning "keep it, but ask first".
            # With a bare max-age and nothing to check against, a browser held
            # every page for a day and never asked again — so a rotated image
            # came back in its old orientation on the next reload, from the
            # browser's own cache, however rotated the file on disk was.
            # Revalidating costs a 304 on loopback, which is nothing.
            etag = '"%x-%x"' % (st.st_mtime_ns, size)
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", self.date_time_string(st.st_mtime))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                with open(p, "rb") as f:
                    while True:
                        chunk = f.read(256 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            return self.do_GET()

        def do_GET(self):
            auth = self._authed()
            if not auth:
                if token:
                    return self._send(401, json.dumps({"error": "token"}))
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="fgp"')
                self.end_headers()
                return
            try:
                self._route(auth)
            except Exception as exc:                          # noqa: BLE001
                self._send(500, json.dumps({"error": str(exc)}))

        # ---- routes ----------------------------------------------------

        def _route(self, auth):
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            one = lambda k, d=None: (qs.get(k) or [d])[0]   # noqa: E731
            extra = {}
            if auth == "set":
                extra["Set-Cookie"] = f"{COOKIE}={token}; Path=/; HttpOnly"

            if u.path in ("/", "/index.html"):
                p = viewer_dir / "index.html"
                if not p.is_file():
                    return self._send(404, "viewer/index.html missing", "text/plain")
                # Sent with no cache headers at all, this page picked up
                # heuristic caching and browsers kept serving an old copy —
                # edits to the viewer simply did not appear until a hard
                # reload. Images and thumbnails still cache for a day; they are
                # addressed by path and mtime, so they can.
                extra["Cache-Control"] = "no-cache, must-revalidate"
                return self._send(200, p.read_bytes(),
                                  "text/html; charset=utf-8", extra)

            if u.path == "/api/jobs":
                return self._send(200, json.dumps(
                    {"jobs": running_jobs()}), extra=extra)

            if u.path == "/api/control" and store.readonly:
                return self._send(403, json.dumps(
                    {"error": "read-only build"}), extra=extra)

            if u.path == "/api/control":
                return self._control(one("action"), one("stage"),
                                     one("site", "genizah"), extra)

            # Served so a browser can install the portal as its own windowed
            # app — no browser chrome, own icon in the dock or taskbar. A page
            # on localhost counts as a secure context, so this works without
            # certificates and without bundling a hundred megabytes of
            # Chromium.
            if u.path in ("/manifest.json", "/icon.svg"):
                f = viewer_dir / u.path.lstrip("/")
                if not f.is_file():
                    return self._send(404, json.dumps({"error": "not found"}))
                ctype = ("application/manifest+json" if u.path.endswith(".json")
                         else "image/svg+xml")
                return self._send(200, f.read_bytes(), ctype, extra)

            if u.path == "/api/stats":
                out = {}
                for site in ("genizah", "nachum"):
                    out[site] = dict(store.counts(site))
                return self._send(200, json.dumps(out), extra=extra)

            if u.path == "/api/size":
                # What the collection weighs on disk, for the portal's home
                # screen. Summed from the byte counts recorded at download --
                # walking 800,000 files on an exFAT drive takes many minutes.
                c = conn()
                img = c.execute("SELECT COALESCE(SUM(bytes),0) FROM images "
                                "WHERE status='ok'").fetchone()[0]
                fil = c.execute("SELECT COALESCE(SUM(bytes),0) FROM files "
                                "WHERE status='ok'").fetchone()[0]
                c.close()
                dbs = 0
                for f in (pathlib.Path(store.path),
                          pathlib.Path(store.path).parent / "search_index.sqlite"):
                    try:
                        dbs += f.stat().st_size
                    except OSError:
                        pass
                return self._send(200, json.dumps(
                    {"bytes": img + fil + dbs,
                     "parts": {"images": img, "files": fil, "databases": dbs}}),
                    extra=extra)

            if u.path == "/api/progress":
                site = one("site", "genizah")
                return self._send(200, json.dumps(progress(store, site)),
                                  extra=extra)

            if u.path == "/api/libraries":
                c = conn()
                rows = c.execute(
                    "SELECT lib_name AS name, COUNT(*) n,"
                    " SUM(CASE WHEN fgp_status='ok' THEN 1 ELSE 0 END) listed "
                    "FROM shelfmarks WHERE site=? AND lib_name IS NOT NULL "
                    "GROUP BY lib_name ORDER BY n DESC",
                    (one("site", "genizah"),)).fetchall()
                c.close()
                return self._send(200, json.dumps([dict(r) for r in rows]),
                                  extra=extra)

            if u.path == "/api/search":
                return self._send(200, json.dumps(self._search(qs, one)),
                                  extra=extra)

            if u.path == "/api/neighbors":
                return self._send(200, json.dumps(self._neighbors(one)),
                                  extra=extra)

            if u.path == "/api/item":
                return self._send(200, json.dumps(self._item(one)), extra=extra)

            if u.path == "/api/rename":
                return self._send(200, json.dumps(rename_progress()),
                                  extra=extra)

            if u.path == "/api/download":
                return self._download(one("site", "genizah"),
                                      one("inventory"), extra)

            # Resolve a catalogue identifier to an item in this archive, so
            # another Genizah tool can turn a shelfmark it is showing into a
            # link into the reader's own copy. An ordinary route: same auth,
            # same origin rules as everything else here.
            if u.path == "/api/resolve":
                return self._send(200, json.dumps(self._resolve(one)),
                                  extra=extra)

            if u.path == "/api/download-list":
                return self._send(200, json.dumps(self._dl_list(
                    one("site", "genizah"), one("inventory"))), extra=extra)

            if u.path == "/api/images":
                return self._send(200, json.dumps(self._images(
                    one("site", "genizah"), one("inventory"))), extra=extra)

            if u.path == "/api/rotate":
                return self._rotate(one("site", "genizah"), one("fgp"),
                                    int(one("deg", "90")), extra)

            if u.path.startswith("/thumb/"):
                rel = urllib.parse.unquote(u.path[len("/thumb/"):])
                site, _, tail = rel.partition("/")
                base = (out_dir / "images" / site).resolve()
                target = (base / tail).resolve()
                if not str(target).startswith(str(base)):
                    return self._send(403, json.dumps({"error": "bad path"}))
                t = thumb_for(thumb_dir, target,
                              int(one("s", "400")),
                              one("q", "best"))
                # No imaging tool on this machine: the full image still shows
                # the page, just slower.
                return self._file(t or target, "image/jpeg")

            if u.path.startswith("/img/"):
                rel = urllib.parse.unquote(u.path[len("/img/"):])
                site, _, tail = rel.partition("/")
                base = (out_dir / "images" / site).resolve()
                target = (base / tail).resolve()
                if not str(target).startswith(str(base)):
                    return self._send(403, json.dumps({"error": "bad path"}))
                if not target.is_file():
                    # Partly-renamed disk: fall back to the FGP number, which
                    # is always part of the new name.
                    fgp = target.stem
                    hit = next((q for q in target.parent.glob(f"*{fgp}*.jpg")),
                               None) if target.parent.is_dir() else None
                    if hit:
                        target = hit
                return self._file(target, "image/jpeg")

            if u.path.startswith("/file/"):
                rel = urllib.parse.unquote(u.path[len("/file/"):])
                site, _, tail = rel.partition("/")
                base = (out_dir / "files" / site).resolve()
                target = (base / tail).resolve()
                if not str(target).startswith(str(base)):
                    return self._send(403, json.dumps({"error": "bad path"}))
                return self._file(target)

            self._send(404, json.dumps({"error": "no route"}))

        # A single file is saved as itself; anything more comes as one ZIP.
        # Saving loose files one by one looked friendlier — 92% of shelfmarks
        # are two images — but the browser stops at the second file to ask
        # "allow this site to download multiple files?", and a reader who
        # missed that prompt got one page and had to click again for each of
        # the others. One click has to mean one download.
        LOOSE_MAX = 1

        def _dl_list(self, site, inv):
            """What the browser should save for this item, one file per entry."""
            c = conn()
            r = c.execute("SELECT text, lib_name, coll_name FROM shelfmarks "
                          "WHERE site=? AND inventory=?", (site, inv)).fetchone()
            if not r:
                c.close()
                return {"error": "not found"}
            libc = lib_codes.get(r["lib_name"]) or r["lib_name"]
            withcoll = (site == "nachum")
            items = []
            for x in c.execute(
                    "SELECT fgp, path FROM images WHERE site=? AND inventory=? "
                    "AND status='ok' AND path IS NOT NULL ORDER BY seq",
                    (site, inv)):
                items.append({
                    "url": "/img/" + site + "/"
                           + urllib.parse.quote(x["path"]),
                    "name": download_name(libc, r["text"], r["coll_name"],
                                          x["fgp"], withcoll)})
            for x in c.execute(
                    "SELECT kind, path FROM files WHERE site=? AND inventory=? "
                    "AND status='ok' AND path IS NOT NULL", (site, inv)):
                stem = pathlib.Path(x["path"])
                items.append({
                    "url": "/file/" + site + "/"
                           + urllib.parse.quote(x["path"]),
                    # Same convention as the images, with the kind appended so
                    # a transcription never lands on top of a page image.
                    "name": _safe(f"{libc or ''} {r['text'] or inv}"
                                  f" — {x['kind']}{stem.suffix}")})
            c.close()
            return {"items": items,
                    "zip": len(items) > self.LOOSE_MAX,
                    "limit": self.LOOSE_MAX}

        def _resolve(self, one):
            """Find an item from an identifier another catalogue would hold.

            Three keys, tried in order of how exactly they pin an item down:

              alma      the NLI Alma system id. 98.1% of the Genizah shelfmarks
                        here carry one, and it is a single unambiguous number —
                        this is the key to prefer.
              fgp       an FGP image number, e.g. C211553. Exact, and the only
                        key that identifies a *page* rather than a shelfmark.
              shelfmark plus an optional library code. Text, so it depends on
                        both sides spelling it the same way; the fallback.

            Returns the deep link to open it here, which is the whole point.
            """
            alma = (one("alma") or one("sys_id") or "").strip()
            fgp = (one("fgp") or "").strip()
            sm = (one("shelfmark") or one("sm") or "").strip()
            libq = (one("library") or one("lib") or "").strip()
            c = conn()
            row = page = None
            try:
                if alma:
                    row = c.execute(
                        "SELECT * FROM shelfmarks WHERE alma_id=? LIMIT 1",
                        (alma,)).fetchone()
                if row is None and fgp:
                    hit = c.execute(
                        "SELECT site, inventory FROM images WHERE fgp=? LIMIT 1",
                        (fgp,)).fetchone()
                    if hit:
                        page = fgp
                        row = c.execute(
                            "SELECT * FROM shelfmarks WHERE site=? AND inventory=?",
                            (hit["site"], hit["inventory"])).fetchone()
                if row is None and sm:
                    q = "SELECT * FROM shelfmarks WHERE text=?"
                    args = [sm]
                    if libq:
                        # Match either the code we use or the full library name,
                        # since a partner may hold either.
                        names = [n for n, code in lib_codes.items()
                                 if code.lower() == libq.lower()]
                        if names:
                            q += " AND lib_name IN (%s)" % ",".join("?" * len(names))
                            args += names
                    row = c.execute(q + " LIMIT 1", args).fetchone()
                if row is None:
                    return {"found": False}
                n_ok, = c.execute(
                    "SELECT COUNT(*) FROM images WHERE site=? AND inventory=? "
                    "AND status='ok'", (row["site"], row["inventory"])).fetchone()
                n_files, = c.execute(
                    "SELECT COUNT(*) FROM files WHERE site=? AND inventory=? "
                    "AND status='ok'", (row["site"], row["inventory"])).fetchone()
            finally:
                c.close()
            link = f"/?site={row['site']}&inventory={urllib.parse.quote(row['inventory'])}"
            if page:
                link += f"&fgp={urllib.parse.quote(page)}"
            return {"found": True, "site": row["site"],
                    "inventory": row["inventory"], "shelfmark": row["text"],
                    "library": lib_codes.get(row["lib_name"]) or row["lib_name"],
                    "library_name": row["lib_name"], "alma_id": row["alma_id"],
                    "images": n_ok, "files": n_files, "url": link}

        def _ver(self, site, rel):
            """A version stamp for an image: the file's modification time.

            It goes into the URL the page requests, so a rotated page is asked
            for under a URL the browser has never seen and cannot answer from
            its cache. Revalidation via ETag would also be correct, but only
            for copies stored under the current policy — anything a browser
            cached earlier under a plain max-age it will not even ask about,
            and those copies outlived several attempts to explain them.
            Measured at 0.2s for the 1,182-image item, the largest here.
            """
            try:
                return int((out_dir / "images" / site / rel).stat().st_mtime)
            except OSError:
                return 0

        def _images(self, site, inv):
            """Just enough to page through an item in the lightbox."""
            c = conn()
            r = c.execute("SELECT text, lib_name, coll_name FROM shelfmarks "
                          "WHERE site=? AND inventory=?", (site, inv)).fetchone()
            if not r:
                c.close()
                return {"error": "not found"}
            libc = lib_codes.get(r["lib_name"]) or r["lib_name"]
            withcoll = (site == "nachum")
            imgs = [{"fgp": x["fgp"], "path": x["path"],
                     "v": self._ver(site, x["path"]),
                     "name": download_name(libc, r["text"], r["coll_name"],
                                           x["fgp"], withcoll)}
                    for x in c.execute(
                        "SELECT fgp, seq, path FROM images WHERE site=? AND "
                        "inventory=? AND status='ok' AND path IS NOT NULL "
                        "ORDER BY seq", (site, inv))]
            c.close()
            return {"site": site, "inventory": inv, "images": imgs,
                    "title": (r["lib_name"] + ": " if r["lib_name"] else "")
                             + (r["text"] or inv)}

        def _rotate(self, site, fgp, deg, extra):
            """Turn one page and keep it turned.

            Loopback only. The portal can be exposed with `--token` for someone
            else to read, and a reader should not be able to alter the archive.
            """
            if self.client_address[0] not in ("127.0.0.1", "::1", "localhost"):
                return self._send(403, json.dumps(
                    {"error": "rotation is localhost only"}), extra=extra)
            c = conn()
            row = c.execute("SELECT path, inventory FROM images "
                            "WHERE site=? AND fgp=?", (site, fgp)).fetchone()
            c.close()
            if not row or not row["path"]:
                return self._send(404, json.dumps({"error": "no such image"}),
                                  extra=extra)
            stored = out_dir / "images" / site / row["path"]
            p = resolve_file(stored.parent, stored.name)
            if p is None and stored.parent.is_dir():
                # Partly-renamed disk, same fallback the /img/ route uses.
                p = next((q for q in stored.parent.glob(f"*{fgp}*.jpg")), None)
            if p is None:
                return self._send(404, json.dumps({"error": "file missing"}),
                                  extra=extra)
            try:
                method, size = imgops.rotate(p, deg)
            except ValueError as exc:
                return self._send(422, json.dumps({"error": str(exc)}),
                                  extra=extra)
            except OSError as exc:
                return self._send(500, json.dumps(
                    {"error": f"cannot write to the archive: {exc}"}),
                    extra=extra)
            if not store.readonly:
                try:
                    with store.conn() as wc:
                        wc.execute("UPDATE images SET bytes=? WHERE site=? "
                                   "AND fgp=?", (size, site, fgp))
                except Exception:                             # noqa: BLE001
                    pass       # the file is what matters; the byte count is not
            return self._send(200, json.dumps(
                {"ok": True, "method": method, "bytes": size}), extra=extra)

        def _download(self, site, inv, extra):
            """Stream the item's images and files as a ZIP.

            Written straight to the socket in chunked encoding rather than
            buffered: a bound codex runs to several hundred MB, and holding
            that in memory per request would not survive two people clicking
            at once. Stored, not deflated — JPEGs do not compress, so
            compressing only burns CPU.
            """
            c = conn()
            r = c.execute("SELECT text, lib_name, coll_name FROM shelfmarks "
                          "WHERE site=? AND inventory=?", (site, inv)).fetchone()
            if not r:
                c.close()
                return self._send(404, json.dumps({"error": "not found"}))
            imgs = c.execute(
                "SELECT fgp, path FROM images WHERE site=? AND inventory=? "
                "AND status='ok' AND path IS NOT NULL ORDER BY seq",
                (site, inv)).fetchall()
            files = c.execute(
                "SELECT kind, seq, path FROM files WHERE site=? AND inventory=? "
                "AND status='ok' AND path IS NOT NULL", (site, inv)).fetchall()
            c.close()
            if not imgs and not files:
                return self._send(404, json.dumps({"error": "nothing to download"}))

            # The short library code, the same one the loose download and the
            # files on disk use — so a reader who takes one item as a ZIP and
            # the next as loose files gets one naming convention, not two.
            libc0 = lib_codes.get(r["lib_name"]) or r["lib_name"]
            base = _safe(f"{libc0 or ''} {r['text'] or inv}", 90)
            zipname = (base or inv) + ".zip"
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''"
                             + urllib.parse.quote(zipname))
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            class Chunked:
                """Minimal write-only stream. ZipFile calls tell() to record
                entry offsets, so the byte count has to be tracked even though
                the socket cannot seek."""
                def __init__(self, w):
                    self.w, self.n = w, 0
                def write(self, b):
                    if b:
                        self.w.write(b"%X\r\n" % len(b))
                        self.w.write(b)
                        self.w.write(b"\r\n")
                        self.n += len(b)
                    return len(b)
                def tell(self):
                    return self.n
                def flush(self):
                    pass

            out = Chunked(self.wfile)
            libc = lib_codes.get(r["lib_name"]) or r["lib_name"]
            withcoll = (site == "nachum")
            try:
                # Flat. Every name already carries its library and shelfmark, so
                # a folder tree adds a level to click through and nothing else.
                with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
                    for row in imgs:
                        stored = out_dir / "images" / site / row["path"]
                        want = download_name(libc, r["text"], r["coll_name"],
                                             row["fgp"], withcoll)
                        p = resolve_file(stored.parent, stored.name, want)
                        if p:
                            z.write(p, want)
                    for row in files:
                        stored = out_dir / "files" / site / row["path"]
                        if stored.is_file():
                            z.write(stored, _safe(
                                f"{base} — {row['kind']}{stored.suffix}"))
                self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:                                 # noqa: BLE001
                # Headers are already on the wire, so there is no way to turn
                # this into a 500 — log it where it can actually be seen.
                import traceback
                traceback.print_exc()

        def _control(self, action, stage, site, extra):
            """Stop or start one harvest stage.

            Loopback only, whatever the credentials: a --token link is for
            reading the corpus, not for starting and stopping processes on the
            machine hosting it.
            """
            if self.client_address[0] not in ("127.0.0.1", "::1", "localhost"):
                return self._send(403, json.dumps(
                    {"error": "control is localhost only"}))
            if stage not in STAGES:
                return self._send(400, json.dumps({"error": "unknown stage"}))

            jobs = [j for j in running_jobs()
                    if j["stage"] == stage and j["site"] == site]

            if action == "stop":
                if not jobs:
                    return self._send(409, json.dumps(
                        {"error": "not running"}), extra=extra)
                # Remember the exact invocation so "start" replays this run
                # rather than guessing at its arguments.
                store.set_state(f"cmd:{stage}:{site}", jobs[0]["cmd"])
                pids = [j["pid"] for j in jobs]
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    for pid in pids:
                        try:
                            os.kill(pid, sig)
                        except (ProcessLookupError, PermissionError):
                            pass
                    time.sleep(1.5)
                    if not [j for j in running_jobs()
                            if j["stage"] == stage and j["site"] == site]:
                        break
                return self._send(200, json.dumps(
                    {"ok": True, "action": "stop", "stopped": pids}),
                    extra=extra)

            if action == "start":
                if jobs:
                    return self._send(409, json.dumps(
                        {"error": "already running"}), extra=extra)
                cmd = store.get_state(f"cmd:{stage}:{site}")
                root = pathlib.Path(store.path).resolve().parent.parent
                if cmd:
                    args = cmd.split()
                    # drop the interpreter path; ./fgp.py is executable
                    args = args[1:] if args and "fgp.py" not in args[0] else args
                    argv = ["caffeinate", "-is", "./fgp.py"] + args[1:]
                else:
                    argv = ["caffeinate", "-is", "./fgp.py", stage,
                            "--site", site, "--db", str(store.path),
                            "-o", str(out_dir)]
                log = open(root / "logs" / f"{stage}_{site}.log", "ab")
                # start_new_session so it outlives this request; caffeinate so
                # a sleeping Mac cannot kill a run that takes days.
                subprocess.Popen(argv, cwd=str(root), stdout=log, stderr=log,
                                 start_new_session=True)
                time.sleep(2.5)
                return self._send(200, json.dumps(
                    {"ok": True, "action": "start",
                     "running": [j for j in running_jobs()
                                 if j["stage"] == stage and j["site"] == site]}),
                    extra=extra)

            return self._send(400, json.dumps({"error": "unknown action"}))

        def _search(self, qs, one):
            site = one("site", "genizah")
            q = (one("q", "") or "").strip()
            lib = one("lib")
            limit = min(int(one("limit", "50")), 500)
            offset = int(one("offset", "0"))
            only = one("with_images")
            c = conn()

            def build(mode):
                where, args, join = ["s.site=?"], [site], ""
                if lib:
                    where.append("s.lib_name=?"); args.append(lib)
                if only == "1":
                    where.append(
                        "EXISTS(SELECT 1 FROM images i WHERE i.site=s.site"
                        " AND i.inventory=s.inventory AND i.status='ok')")
                elif only == "0":
                    # Catalogued but never photographed at source.
                    where.append(
                        "NOT EXISTS(SELECT 1 FROM images i WHERE i.site=s.site"
                        " AND i.inventory=s.inventory)")
                if q:
                    if mode == "word":
                        join = ("JOIN ix.search x ON x.site=s.site "
                                "AND x.inventory=s.inventory")
                        where.append("x.search MATCH ?")
                        args.append(_fts_query(q))
                    elif mode == "sub":
                        join = ("JOIN ix.search_sub x ON x.site=s.site "
                                "AND x.inventory=s.inventory")
                        where.append("x.search_sub MATCH ?")
                        args.append('"%s"' % q.replace('"', " "))
                    else:
                        where.append("(s.text LIKE ? OR s.full_sm LIKE ?)")
                        args += [f"%{q}%", f"%{q}%"]
                return where, args, join

            def run(mode):
                where, args, join = build(mode)
                sql = (f"SELECT s.site,s.inventory,s.text,s.lib_name,s.coll_name,"
                       f" s.alma_id,s.n_fgps,"
                       f" (SELECT COUNT(*) FROM images i WHERE i.site=s.site AND"
                       f"  i.inventory=s.inventory AND i.status='ok') img_ok,"
                       f" (SELECT COUNT(*) FROM images i WHERE i.site=s.site AND"
                       f"  i.inventory=s.inventory AND i.status LIKE 'missing:%')"
                       f" img_missing,"
                       f" (SELECT COUNT(*) FROM files f WHERE f.site=s.site AND"
                       f"  f.inventory=s.inventory AND f.status='ok') files_ok,"
                       f" (m.status IS NOT NULL) has_meta "
                       f"FROM shelfmarks s {join} "
                       f"LEFT JOIN meta m ON m.site=s.site "
                       f" AND m.inventory=s.inventory "
                       f"WHERE {' AND '.join(where)} LIMIT ? OFFSET ?")
                rows = c.execute(sql, args + [limit, offset]).fetchall()
                key = (mode, tuple(where), tuple(args))
                with counts_lock:
                    cnt = counts.get(key)
                if cnt is None:
                    # No LEFT JOIN meta here: it cannot change the count, and
                    # on a cold disk it was one more random read per row.
                    cnt = c.execute(
                        f"SELECT COUNT(*) FROM shelfmarks s {join} "
                        f"WHERE {' AND '.join(where)}", args).fetchone()[0]
                    with counts_lock:
                        counts[key] = cnt
                return rows, cnt

            # No query: "like" mode adds no join and no text clause, so it is
            # just the plain filtered listing.
            modes = ["like"]
            if q and have_index:
                # Word/prefix first — it ranks better and is what most queries
                # want. Substring second: Hebrew glues prefixes to words, so
                # "רפואה" as a word search misses "ברפואה" entirely.
                modes = ["word", "sub"] if _fts_query(q) else ["sub"]

            t0 = time.time()
            used, rows, cnt = None, [], 0
            for mode in modes:
                try:
                    rows, cnt = run(mode)
                except Exception:                             # noqa: BLE001
                    continue
                used = mode
                if cnt:
                    break
            c.close()
            return {"total": cnt, "rows": [dict(r) for r in rows],
                    "indexed": have_index, "matched_by": used,
                    "seconds": round(time.time() - t0, 2)}

        def _neighbors(self, one):
            """The shelfmarks just before and after this one in its library,
            in shelf (natural) order. `with_images=1` walks only the
            photographed ones, matching the list filter."""
            site, inv = one("site", "genizah"), one("inventory")
            only = one("with_images") or ""
            n = max(1, min(int(one("n", "10")), 50))
            c = conn()
            r = c.execute("SELECT lib_name FROM shelfmarks WHERE site=? AND "
                          "inventory=?", (site, inv)).fetchone()
            if not r:
                c.close()
                return {"error": "not found"}
            key = (site, r["lib_name"], only)
            with seqs_lock:
                hit = seqs.get(key)
            if hit is None:
                sql = ("SELECT s.inventory, s.text FROM shelfmarks s "
                       "WHERE s.site=? AND s.lib_name IS ?")
                if only == "1":
                    sql += (" AND EXISTS(SELECT 1 FROM images i WHERE"
                            " i.site=s.site AND i.inventory=s.inventory"
                            " AND i.status='ok')")
                elif only == "0":
                    sql += (" AND NOT EXISTS(SELECT 1 FROM images i WHERE"
                            " i.site=s.site AND i.inventory=s.inventory)")
                rows = c.execute(sql, (site, r["lib_name"])).fetchall()
                seq = [x["inventory"] for x in sorted(
                    rows, key=lambda x: (natkey(x["text"]), x["inventory"]))]
                hit = (seq, {v: i for i, v in enumerate(seq)})
                with seqs_lock:
                    seqs[key] = hit
            seq, idx = hit
            i = idx.get(inv)
            if i is None:
                c.close()
                return {"scope": r["lib_name"], "pos": None,
                        "total": len(seq), "prev": [], "next": []}
            prev_ids = seq[max(0, i - n):i][::-1]
            next_ids = seq[i + 1:i + 1 + n]
            want = prev_ids + next_ids
            got = {}
            if want:
                got = {x["inventory"]: dict(x) for x in c.execute(
                    ROW_SQL + "WHERE s.site=? AND s.inventory IN (%s)"
                    % ",".join("?" * len(want)), [site] + want)}
            c.close()
            return {"scope": r["lib_name"], "pos": i, "total": len(seq),
                    "prev": [got[v] for v in prev_ids if v in got],
                    "next": [got[v] for v in next_ids if v in got]}

        def _item(self, one):
            site, inv = one("site", "genizah"), one("inventory")
            c = conn()
            r = c.execute("SELECT * FROM shelfmarks WHERE site=? AND inventory=?",
                          (site, inv)).fetchone()
            if not r:
                c.close()
                return {"error": "not found"}
            item = dict(r)
            item["source_host"] = SITES.get(site, {}).get("host")
            libc = lib_codes.get(r["lib_name"]) or r["lib_name"]
            withcoll = (site == "nachum")
            imgs = []
            for x in c.execute(
                    "SELECT fgp,seq,path,bytes,status FROM images "
                    "WHERE site=? AND inventory=? ORDER BY seq", (site, inv)):
                d = dict(x)
                # The name the file gets on download — shown so what the portal
                # displays and what lands in the ZIP are the same string.
                d["name"] = download_name(libc, r["text"], r["coll_name"],
                                          x["fgp"], withcoll)
                if x["path"]:
                    d["v"] = self._ver(site, x["path"])
                imgs.append(d)
            item["images"] = imgs
            item["files"] = [dict(x) for x in c.execute(
                "SELECT kind,guid,path,bytes,status FROM files "
                "WHERE site=? AND inventory=?", (site, inv))]
            m = c.execute("SELECT data,status FROM meta WHERE site=? AND inventory=?",
                          (site, inv)).fetchone()
            c.close()
            item["meta"] = None
            if m and m["data"]:
                try:
                    d = metamod.unpack(m["data"]) or {}
                    for tab in (d.get("tabs") or {}).values():
                        # `text` is now the content pane, not the whole page,
                        # so it is small enough to send and worth showing.
                        if len(tab.get("text") or "") > 4000:
                            tab["text"] = tab["text"][:4000] + " …"
                    item["meta"] = d
                except Exception:                             # noqa: BLE001
                    pass
            return item

    srv = ThreadingHTTPServer((host, port), Handler)
    scheme = f"http://{host}:{port}"
    print(f"portal on {scheme}"
          + (f"?k={token}" if token else "")
          + ("" if have_index else "   (no search index — run: fgp.py search-index)"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
