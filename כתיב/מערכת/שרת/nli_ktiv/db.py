"""SQLite state store. Every stage is resumable because progress lives here."""

import collections
import datetime
import json
import pathlib
import re
import shutil
import sqlite3
import subprocess
import threading
import urllib.parse
import time

def _bulk_dest():
    """Where run_pdf_bulk.sh moves finished PDFs, read from the script itself
    so there is one source of truth for the path."""
    try:
        s = (pathlib.Path(__file__).resolve().parent.parent
             / "scripts" / "run_pdf_bulk.sh").read_text()
    except OSError:
        return None
    m = re.search(r"^DEST=(\S+)", s, re.M)
    return pathlib.Path(m.group(1)) if m else None


def _usage(path):
    try:
        u = shutil.disk_usage(str(path))
        return {"free": u.free, "total": u.total, "used": u.used}
    except OSError:
        return None


def _procs():
    """(pid, comm, args) for every process, or None if ps cannot be run.

    One `ps` rather than several `pgrep -f` calls, because matching on the
    command line alone is treacherous: `pgrep -f rsync` also matches macOS's
    own `postersyncd` (the string sits inside that name) and any shell whose
    command line happens to mention it.
    """
    try:
        out = subprocess.run(["ps", "-axo", "pid=,comm=,args="],
                             capture_output=True, text=True, timeout=8).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit():
            rows.append((int(parts[0]), parts[1], parts[2]))
    return rows


def _build_scope(argv):
    """The flags the running build was given, as a dict.

    Only the ones that change *what* is fetched. `--ids-file` matters most:
    with it the job is confined to one shard, and a progress bar measured
    against the whole group is measuring the wrong thing.
    """
    want = {"--groups": "groups", "--full-groups": "full_groups",
            "--ids-file": "ids_file", "--max-gb": "max_gb", "--order": "order"}
    out = {v: None for v in want.values()}
    for i, a in enumerate(argv):
        key = want.get(a)
        if key and i + 1 < len(argv):
            out[key] = argv[i + 1]
    if out["ids_file"]:
        out["ids_file"] = out["ids_file"].rsplit("/", 1)[-1]
    return out


def harvest_procs():
    """Which stage of the bulk job is alive.

    They are three separate processes and only one works at a time: the shell
    loop, the Python build stage, and the rsync that moves a finished batch to
    cold storage. A panel that only looks for the build stage reports
    "stopped" for the whole duration of a move, which for 75 GB onto a
    spinning exFAT drive is a long time to be lying.
    """
    rows = _procs()
    if rows is None:
        return {"building": None, "loop": None, "moving": None, "pid": None,
                "pids": {"building": [], "loop": [], "moving": []}}
    st = {"building": False, "loop": False, "moving": False, "pid": None,
          "pids": {"building": [], "loop": [], "moving": []},
          # What the running build was actually told to do. Read from its own
          # command line rather than assumed, because the panel used to report
          # progress against all of group A whatever the job was building --
          # and once part of the group was reserved for another machine, that
          # answer was simply wrong.
          "scope": None}
    for pid, _comm, args in rows:
        # The executable is the first argument, not `comm`: macOS truncates
        # comm to 16 characters, so the Homebrew interpreter arrives as
        # "/opt/homebrew/Ce" and no test against it can ever match.
        argv = args.split()
        if not argv:
            continue
        exe = argv[0].rsplit("/", 1)[-1].lower()
        # The name must be what the process is *running*, not something its
        # command line happens to contain. Anything else classes a shell that
        # merely mentions the job as the job — and since these pids get
        # signalled, that means killing the terminal of whoever is inspecting
        # it. That has now happened twice: once via `pkill -f "ktiv.py pdf"`,
        # and again here, to a shell whose script body contained the string
        # "run_pdf_bulk.sh".
        # Scan the arguments for "ktiv.py" followed by "pdf" rather than
        # expecting fixed positions: the real command is
        # `python -u ktiv.py pdf ...`, so the interpreter flag shifts
        # everything along and a positional test silently matched nothing.
        # That left the stop button reporting success while the build kept
        # running — two of them were found racing each other because of it.
        script_at = next((i for i, a in enumerate(argv[1:], 1)
                          if a.endswith("ktiv.py")), None)
        is_build = (script_at is not None and "python" in exe
                    and argv[script_at + 1:script_at + 2] == ["pdf"])
        if is_build:
            st["building"], st["pid"] = True, pid
            st["pids"]["building"].append(pid)
            st["scope"] = _build_scope(argv)
        elif exe in ("bash", "sh", "zsh") and len(argv) > 1 \
                and argv[1].endswith("run_pdf_bulk.sh"):
            st["loop"] = True
            st["pids"]["loop"].append(pid)
        elif exe == "caffeinate" and any(a.endswith("run_pdf_bulk.sh") for a in argv):
            st["loop"] = True
            st["pids"]["loop"].append(pid)
        elif exe == "rsync":
            st["moving"] = True
            st["pids"]["moving"].append(pid)
    return st


# Is the image service answering? "No pages are being written" has two very
# different causes and the difference decides whether anyone needs to do
# anything: a 2026-09-11 outage returned 520 on every path under
# iiif.nli.org.il while the catalogue API and the public site stayed up, and a
# 2026-10-10 one did the same for nine hours. Without asking directly, a dead
# origin and a broken harvester look identical from here.
#
# A 200-pixel thumbnail, so asking costs the server almost nothing.
ORIGIN_PROBE_URL = ("https://iiif.nli.org.il/IIIFv3/FL265377984/"
                    "full/200,/0/default.jpg")
ORIGIN_TTL = 180

_origin = {"up": None, "code": None, "checked": 0.0}
_origin_lock = threading.Lock()


def _probe_origin(timeout=20):
    try:
        r = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "--max-time", str(timeout),
             "-A", ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36"),
             "-e", "https://www.nli.org.il/",
             "-w", "%{http_code}", ORIGIN_PROBE_URL],
            capture_output=True, text=True, timeout=timeout + 10)
    except (OSError, subprocess.SubprocessError):
        code = ""
    else:
        code = (r.stdout or "").strip()
    up = True if code == "200" else (False if code.isdigit() and code != "000"
                                     else None)
    with _origin_lock:
        _origin.update(up=up, code=code or None, checked=time.time())


def origin_status(max_age=ORIGIN_TTL):
    """The last known state of the image service, refreshed in the background.

    Never blocks: a page load must not wait on a twenty-second network probe,
    and the answer changes on the scale of hours. The first call returns
    "unknown" and the real value lands a second later.
    """
    with _origin_lock:
        snap = dict(_origin)
    if time.time() - snap["checked"] > max_age:
        threading.Thread(target=_probe_origin, daemon=True).start()
    return snap


# Pages written into the scratch tree within this window feed the "right now"
# rate. Long enough to smooth the per-request jitter, short enough that a
# manuscript finishing (which deletes its scratch dir) does not gut the sample.
LIVE_WINDOW = 600

# Samples of (time, pages fetched so far) for the "right now" rate.
#
# The old figure counted page images sitting in the scratch tree with a recent
# mtime, and it was wrong by a factor of three: a manuscript that finishes
# takes its scratch directory with it, so every page it had fetched inside the
# window disappears from the count. Measured against output written to disk,
# it reported 1.49 pages/s while the true rate was 4.66.
#
# `pages_done + pages_inflight` does not have that hole. A completing
# manuscript moves its pages from one term to the other, so the sum only ever
# grows, and the difference between two samples is pages actually fetched
# between them.
_live_samples = collections.deque(maxlen=120)
LIVE_MIN_SPAN = 60        # below a minute the quantisation swamps the signal
LIVE_MAX_SPAN = 900


def _live_rate(total_fetched, now=None):
    """Pages per second between the oldest useful sample and this one."""
    now = now or time.time()
    _live_samples.append((now, total_fetched))
    while _live_samples and now - _live_samples[0][0] > LIVE_MAX_SPAN:
        _live_samples.popleft()
    for t0, v0 in _live_samples:
        span = now - t0
        if span >= LIVE_MIN_SPAN:
            # A restarted build re-reads the same scratch, so the total can
            # step backwards; report nothing rather than a negative rate.
            return max((total_fetched - v0) / span, 0.0)
    return 0.0

# A gap between completions longer than this is treated as the job not having
# been running, and is taken out of the denominator when measuring throughput.
# Chosen from the record rather than guessed: across 673 real gaps the median
# was 1.6 minutes, the 99th percentile 41 minutes, and only four exceeded an
# hour — 7.2 h, 7.5 h, 43.8 h and 85.4 h, which were the guard stopping the run
# and the server outages. Nothing at all falls between 41 minutes and 7 hours,
# so an hour separates working from stopped with room to spare.
IDLE_GAP = 3600


def _round_start(pid):
    """(local ISO, naive UTC, cap_gb) for the running build stage.

    Read from the process rather than a log file so the figures survive a
    restart of anything else. `pdfs.built_at` is stored in UTC while ps reports
    local time, hence both forms.
    """
    if not pid:
        return None, None, None
    try:
        ps = subprocess.run(["ps", "-p", str(pid), "-o", "lstart=,command="],
                            capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, None, None
    m = re.match(r"(\w{3} \w{3} +\d+ \d\d:\d\d:\d\d \d{4})\s+(.*)", ps)
    if not m:
        return None, None, None
    cap = re.search(r"--max-gb\s+(\d+(?:\.\d+)?)", m.group(2))
    try:
        started = datetime.datetime.strptime(m.group(1), "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None, None, None
    utc = started.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return started.isoformat(), utc, (float(cap.group(1)) if cap else None)


def active_seconds(stamps, start, now):
    """Wall time between `start` and `now`, minus the stretches nothing ran.

    Throughput used to be pages divided by plain elapsed time, which is right
    while the job is working and badly wrong the moment it is not: after a
    three-day outage the panel reported 0.01 pages/s and an ETA of 15,546 days,
    because the denominator counted three days in which the circuit breaker was
    deliberately asleep. Counting only the time work was actually possible is
    what makes the number mean something across a run that stops and restarts.

    `stamps` are completion times in epoch seconds, ascending. A gap longer
    than IDLE_GAP contributes only IDLE_GAP, so a manuscript that genuinely
    took an hour still counts while a dead weekend does not.
    """
    total = max(now - start, 0.0)
    prev = start
    for s in list(stamps) + [now]:
        gap = s - prev
        if gap > IDLE_GAP:
            total -= gap - IDLE_GAP
        prev = s
    return max(total, 1.0)


def harvest_status(store, out_dir):
    """Process, batch, disk and move state for the bulk PDF job.

    Four things the `pdfs` table cannot answer on its own: which stage is
    running, how close this round is to the batch cap that triggers the move to
    the external drive, whether either disk still has room, and — while a move
    is under way — how far along it is. The batch cap and the round's start
    come from the running process itself rather than a log file, so the figures
    stay right across restarts.
    """
    out = pathlib.Path(out_dir)
    procs = harvest_procs()
    st = {"running": procs["building"], "moving": procs["moving"],
          "loop": procs["loop"], "pid": procs["pid"],
          "cap_gb": None, "round_gb": None, "round_started": None,
          "pending_files": 0, "pending_bytes": 0, "moved_files": 0,
          "internal": _usage(out), "external": None, "external_path": None,
          "external_mounted": False, "move": None}

    iso, utc, cap = _round_start(procs["pid"])
    st["round_started"], st["cap_gb"] = iso, cap
    if utc is not None:
        try:
            row = store.connect().execute(
                "SELECT COALESCE(SUM(bytes),0) b FROM pdfs WHERE built_at > ?",
                (utc.strftime("%Y-%m-%d %H:%M:%S"),)).fetchone()
            st["round_gb"] = row["b"] / 1e9
        except sqlite3.Error:
            pass

    # What is built but not yet moved to cold storage.
    try:
        for f in (out / "pdf").rglob("*.pdf"):
            st["pending_files"] += 1
            st["pending_bytes"] += f.stat().st_size
    except OSError:
        pass

    dest = _bulk_dest()
    if dest is not None:
        st["external_path"] = str(dest)
        st["external_mounted"] = dest.exists()
        if dest.exists():
            st["external"] = _usage(dest)
            # Counting them means walking the whole destination tree, which is
            # cheap at 70 files and won't be at 300,000 on a spinning drive.
            # Cache it, and never walk while a move is saturating that disk.
            cached = store.get_state("moved_files_cache") or {}
            if (not st["moving"]
                    and time.time() - (cached.get("t") or 0) > 300):
                try:
                    # `._name.pdf` sidecars match *.pdf too. exFAT cannot hold
                    # extended attributes, so Finder writes one per file it
                    # copies here; counting them doubles the tally.
                    n = sum(1 for f in (dest / "pdf").rglob("*.pdf")
                            if not f.name.startswith("._"))
                    cached = {"n": n, "t": time.time()}
                    store.set_state("moved_files_cache", cached)
                except OSError:
                    pass
            st["moved_files"] = cached.get("n", 0)

    st["move"] = _move_progress(store, st)
    return st


def _move_progress(store, st):
    """How far the current rsync to cold storage has got.

    Measured by what has landed on the external drive, not by what has left the
    internal one. The obvious reading — rsync runs with --remove-source-files,
    so watch the local tree drain — is wrong in practice: measured against a
    live move, the destination grew at 51 MB/s while the source kept all 186
    files and every byte. rsync does not unlink the sources as it goes, so that
    metric sits at 0% for the whole transfer and then snaps to 100%, which
    looks exactly like nothing happening.

    The destination's used space is the honest signal and costs one statfs
    rather than a walk of a tree that will eventually hold 300,000 files. It
    assumes nothing else is writing to that drive during a move, which holds
    here: the only writer is this job.
    """
    now = time.time()
    if not st["moving"] or not st["external"]:
        if store.get_state("move_snapshot") is not None:
            store.set_state("move_snapshot", None)
        return None

    used = st["external"]["used"]
    snap = store.get_state("move_snapshot")
    if not snap or not snap.get("total"):
        snap = {"total": st["pending_bytes"], "files": st["pending_files"],
                "ext0": used, "t0": now, "last_used": used, "last_t": now}
        store.set_state("move_snapshot", snap)

    total = snap["total"] or 1
    done = min(max(used - snap.get("ext0", used), 0), total)
    remaining = max(total - done, 0)
    # Rate from the change since the previous poll rather than since the start,
    # so a drive that slows down partway shows it instead of averaging it away.
    dt = now - snap.get("last_t", now)
    grew = used - snap.get("last_used", used)
    rate = (grew / dt) if dt > 2 and grew > 0 else None
    if dt > 2:
        snap["last_used"], snap["last_t"] = used, now
        store.set_state("move_snapshot", snap)
    return {"pct": done / total * 100, "done_bytes": done,
            "total_bytes": total, "total_files": snap.get("files"),
            "remaining_bytes": remaining,
            "elapsed": now - snap.get("t0", now),
            "bytes_per_sec": rate,
            "eta_seconds": (remaining / rate) if rate else None}


def harvest_running():
    """Whether the Python build stage is alive.

    Deliberately a process check and not a pidfile: the bulk job is a shell
    loop that restarts the Python stage every round, so a pidfile would go
    stale between rounds and during the rsync to cold storage. Returns None if
    the question cannot be answered rather than guessing "no".
    """
    return harvest_procs()["building"]


SCHEMA = """
PRAGMA journal_mode = WAL;

-- One row per manuscript record from the Primo catalogue.
CREATE TABLE IF NOT EXISTS records (
    doc_id        TEXT PRIMARY KEY,   -- PNX_MANUSCRIPTS<sysnum>-1  (IIIF key)
    record_id     TEXT,               -- PNX_MANUSCRIPTS<sysnum>    (item page key)
    sys_num       TEXT,               -- Alma MMS id                (MARC key)
    ie_pid        TEXT,               -- Rosetta IE pid
    title         TEXT,
    creator       TEXT,
    creation_date TEXT,
    start_date    TEXT,
    end_date      TEXT,
    shelfmark     TEXT,
    holder        TEXT,
    holder_en     TEXT,
    place         TEXT,
    language      TEXT,
    script        TEXT,
    form          TEXT,
    subject       TEXT,
    topic         TEXT,
    extent        TEXT,
    access        TEXT,               -- OPENFORALL / DIGITAL / ALL flags
    is_digital    INTEGER DEFAULT 0,
    rights        TEXT,
    -- Access group A / B / C, DERIVED from rights rather than stored.
    -- As a plain column an `INSERT OR REPLACE` that did not list it wiped it
    -- to NULL on every re-upsert, which silently emptied the viewer's group
    -- filter mid-harvest. Generated columns cannot be written, so they cannot
    -- be clobbered, and they can never drift from `rights`.
    grp           TEXT GENERATED ALWAYS AS (
                    CASE
                      WHEN rights LIKE '%Library premises only%'
                        OR rights LIKE '%Staff only%' THEN 'C'
                      WHEN rights LIKE '%איסור העתקה%' THEN 'B'
                      ELSE 'A' END) VIRTUAL,
    thumbnail     TEXT,
    marc_url      TEXT,
    catalog_url   TEXT,
    item_url      TEXT,
    raw           TEXT,               -- full flattened Primo record as JSON
    harvested_at  TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_rec_holder   ON records(holder);
CREATE INDEX IF NOT EXISTS idx_rec_digital  ON records(is_digital);
CREATE INDEX IF NOT EXISTS idx_rec_lang     ON records(language);
CREATE INDEX IF NOT EXISTS idx_rec_start    ON records(start_date);
CREATE INDEX IF NOT EXISTS idx_rec_sysnum   ON records(sys_num);
-- Counting a group with LIKE over 480k rows took longer than the HTTP timeout;
-- this makes the viewer's group filter instant.
CREATE INDEX IF NOT EXISTS idx_rec_grp      ON records(grp);
CREATE INDEX IF NOT EXISTS idx_rec_grp_dig  ON records(grp, is_digital);

-- One row per IIIF manifest (i.e. per digitised object).
CREATE TABLE IF NOT EXISTS manifests (
    doc_id     TEXT PRIMARY KEY,
    page_count INTEGER,
    rights     TEXT,
    label      TEXT,
    status     TEXT,                  -- ok | error
    error      TEXT,
    path       TEXT,                  -- saved manifest JSON, if kept
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_man_status ON manifests(status);

-- One row per page image.
CREATE TABLE IF NOT EXISTS pages (
    doc_id        TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    fl_pid        TEXT,
    label         TEXT,
    width         INTEGER,
    height        INTEGER,
    image_url     TEXT,
    path          TEXT,
    bytes         INTEGER,
    status        TEXT,               -- pending | ok | error | skipped
    error         TEXT,
    downloaded_at TEXT,
    PRIMARY KEY (doc_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_pg_status ON pages(status);
CREATE INDEX IF NOT EXISTS idx_pg_doc    ON pages(doc_id);

-- MARCXML catalogue records.
CREATE TABLE IF NOT EXISTS marc (
    sys_num    TEXT PRIMARY KEY,
    path       TEXT,
    bytes      INTEGER,
    status     TEXT,
    error      TEXT,
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Where each built PDF landed. Written by the `pdf` stage so the viewer never
-- has to re-derive filenames for the whole catalogue just to find them.
CREATE TABLE IF NOT EXISTS pdfs (
    doc_id   TEXT PRIMARY KEY,
    path     TEXT,
    grp      TEXT,
    bytes    INTEGER,
    -- Page images embedded. Recorded here so progress and the ETA are a single
    -- indexed read rather than a join across 15M `pages` rows, and so both
    -- survive a restart: the harvest's in-memory counters do not.
    pages    INTEGER,
    built_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Which machine has claimed a manuscript. The first split was a text file of
-- ids handed to a second machine, and the cost showed up a week later: the PC
-- built 193 GB, nothing here recorded that it had, and the same manuscripts
-- were still queued on this machine. An assignment is a fact about a record,
-- so it belongs beside the record.
CREATE TABLE IF NOT EXISTS shards (
    doc_id      TEXT PRIMARY KEY,
    shard       TEXT NOT NULL,
    assigned_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS shards_by_name ON shards(shard);

CREATE TABLE IF NOT EXISTS shard_meta (
    shard      TEXT PRIMARY KEY,
    colour     TEXT,          -- fixed, so renaming a shard keeps its colour
    target_gb  REAL,
    -- Size at the moment of assignment. Recorded because the panel has to
    -- subtract work owned by another machine from its own queue on every
    -- refresh, and counting it live means joining `shards` to the 15M-row
    -- `pages` table.
    items      INTEGER,
    pages      INTEGER,
    note       TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Manuscripts the image server refused outright (unauthorized, 404). They are
-- not recorded anywhere else, so ordered biggest-first every round opened on
-- the same ~100 of them, fired them off at the full rate in seconds, and drew
-- a Cloudflare challenge -- every round, for two days (2026-11-17..19).
-- Remembered for a while, not for ever: during a block the server answers
-- "unauthorized" for items that are perfectly available, so a refusal is only
-- trusted until it expires and the item is tried again.
CREATE TABLE IF NOT EXISTS pdf_refused (
    doc_id     TEXT PRIMARY KEY,
    error      TEXT,
    refused_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Catalogued as digitised, but the library's image server has nothing for
-- them: the manifest answers 404 "error in the DocId", and the record carries
-- no IE pid and no thumbnail. The scans live with the holding library
-- (Alberta, Terracini, ÖNB, Berlin...). Unlike pdf_refused this does not
-- expire -- it is a fact about the catalogue, not a mood of the server -- so
-- these leave the queue and the progress count, and the viewer tags them.
-- Marked 2026-11-26 (694 items); delete a row to put an item back.
CREATE TABLE IF NOT EXISTS no_nli_images (
    doc_id    TEXT PRIMARY KEY,
    reason    TEXT,
    marked_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_pdfs_built ON pdfs(built_at);
CREATE INDEX IF NOT EXISTS idx_pdfs_grp ON pdfs(grp);

-- Pages left out of a PDF built in salvage mode (`ktiv.py pdf --salvage`):
-- the server refused that one image (404, 500, corrupt TIFF master) while
-- serving the rest, so the PDF carries a notice page in its place. Added
-- 2026-11-26, when 433 manuscripts were being dropped whole over a few
-- broken pages each.
CREATE TABLE IF NOT EXISTS pdf_missing_pages (
    doc_id  TEXT NOT NULL,
    seq     INTEGER NOT NULL,
    fl_pid  TEXT,
    error   TEXT,
    PRIMARY KEY (doc_id, seq)
);

-- Free-form progress markers, e.g. the metadata sweep cursor.
CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

RECORD_COLS = [
    "doc_id", "record_id", "sys_num", "ie_pid", "title", "creator", "creation_date",
    "start_date", "end_date", "shelfmark", "holder", "holder_en", "place", "language",
    "script", "form", "subject", "topic", "extent", "access", "is_digital", "rights",
    "thumbnail", "marc_url", "catalog_url", "item_url", "raw",
]


class Store:
    def __init__(self, path, readonly=False):
        self.path = str(path)
        self.readonly = readonly
        # Where pages in flight are written. Beside the database by default,
        # which is right whenever the two live together. They do not on the
        # Windows machine: SQLite cannot be trusted to lock on exFAT, so the
        # database sits on C: while the output -- and the scratch tree the
        # progress panel reads to see what is being fetched right now -- is
        # on the drive. Without this the panel there looked permanently idle.
        self.scratch_dir = None
        self._local = threading.local()
        if readonly:
            # Nothing to create: the caller has asked for a database it may
            # not change. Running the schema anyway raised "attempt to write
            # a readonly database" on any file not already in WAL mode, since
            # SCHEMA opens with `PRAGMA journal_mode = WAL` -- which is every
            # database shipped to another machine, because those are written
            # in DELETE mode so no -wal sidecar travels beside them. It went
            # unnoticed here only because the working copy is already WAL and
            # the pragma is then a no-op.
            return
        with self.connect() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c):
        """Additive column adds, for databases created before they existed."""
        have = {r["name"] for r in c.execute("PRAGMA table_info(pdfs)")}
        if "pages" not in have:
            c.execute("ALTER TABLE pdfs ADD COLUMN pages INTEGER")

    def connect(self):
        """One connection per thread; SQLite objects are not thread-safe.

        `readonly` matters on the external drive: exFAT has no real POSIX
        locking, so SQLite taking a write lock there is what hung the viewer
        (see docs/HANDOVER.md 7). Reads off that volume are fine — measured at
        0.01 s for an indexed lookup — so the shipped viewer opens read-only
        and keeps every write on the local machine.
        """
        conn = getattr(self._local, "conn", None)
        if conn is None:
            if self.readonly:
                uri = "file:" + urllib.parse.quote(str(self.path)) + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=60,
                                       isolation_level=None)
            else:
                conn = sqlite3.connect(self.path, timeout=60,
                                       isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 60000")
            if not self.readonly:
                conn.execute("PRAGMA synchronous = NORMAL")
            self._local.conn = conn
        return conn

    def close(self):
        """Drop this thread's connection, if it has one.

        The viewer runs on ThreadingHTTPServer, which builds a thread per
        request, and `connect()` gives each thread its own connection. Nothing
        closed them: a dead thread's connection was left to the collector,
        which did not reclaim it promptly, and each one holds four descriptors
        open -- the catalogue, its WAL, and the two attached index databases.

        That was invisible for as long as the viewer was started from a shell,
        where the soft limit on open files is 1,048,576. Under launchd the
        limit is 256, and the viewer died with "Too many open files" after a
        few hundred requests.
        """
        conn = getattr(self._local, "conn", None)
        if conn is None:
            return
        try:
            conn.close()
        except Exception:                                # noqa: BLE001
            pass
        self._local.conn = None

    # --- records -----------------------------------------------------------
    def upsert_records(self, rows):
        if not rows:
            return 0
        cols = ",".join(RECORD_COLS)
        marks = ",".join("?" * len(RECORD_COLS))
        sql = f"INSERT OR REPLACE INTO records ({cols}) VALUES ({marks})"
        data = [tuple(r.get(c) for c in RECORD_COLS) for r in rows]
        c = self.connect()
        c.execute("BEGIN")
        c.executemany(sql, data)
        c.execute("COMMIT")
        return len(data)

    def select_records(self, where="", params=(), limit=None):
        sql = "SELECT * FROM records"
        if where:
            sql += " WHERE " + where
        sql += " ORDER BY doc_id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self.connect().execute(sql, params).fetchall()

    # --- manifests ---------------------------------------------------------
    def upsert_manifest(self, doc_id, **kw):
        keys = ["doc_id"] + list(kw)
        sql = (f"INSERT OR REPLACE INTO manifests ({','.join(keys)}) "
               f"VALUES ({','.join('?' * len(keys))})")
        self.connect().execute(sql, [doc_id] + list(kw.values()))

    def done_manifests(self):
        rows = self.connect().execute(
            "SELECT doc_id FROM manifests WHERE status='ok'").fetchall()
        return {r["doc_id"] for r in rows}

    # --- pages -------------------------------------------------------------
    def upsert_pages(self, rows):
        if not rows:
            return 0
        cols = ["doc_id", "seq", "fl_pid", "label", "width", "height",
                "image_url", "status"]
        sql = (f"INSERT OR IGNORE INTO pages ({','.join(cols)}) "
               f"VALUES ({','.join('?' * len(cols))})")
        c = self.connect()
        c.execute("BEGIN")
        c.executemany(sql, [tuple(r.get(k) for k in cols) for r in rows])
        c.execute("COMMIT")
        return len(rows)

    def mark_page(self, doc_id, seq, status, path=None, nbytes=None, error=None):
        self.connect().execute(
            "UPDATE pages SET status=?, path=?, bytes=?, error=?, "
            "downloaded_at=CURRENT_TIMESTAMP WHERE doc_id=? AND seq=?",
            (status, path, nbytes, error, doc_id, seq))

    def stage_pages(self, doc_ids, force=False):
        """Mark the selected items' work as pending and return how much there is.

        Holding the whole work list in memory is not an option: a `pages` row
        costs ~550 bytes as a sqlite3.Row, so the full 18M-image corpus would
        need ~9 GB of RAM before a single byte was downloaded. Instead the
        caller pulls fixed-size batches via `next_pending_pages`.

        Failed pages are always flipped back to 'pending' here, once, up front,
        rather than by widening the batch query — otherwise a page that keeps
        failing would be handed out forever and the loop would never end.
        Recovering them by default matters: a transient network blip can mark
        thousands of pages 'error', and silently skipping those on the next run
        would quietly leave holes in the corpus. `force` additionally re-does
        pages already downloaded.
        """
        c = self.connect()
        total = 0
        ids = list(doc_ids)
        for i in range(0, len(ids), 800):
            chunk = ids[i:i + 800]
            marks = ",".join("?" * len(chunk))
            states = "('error','ok')" if force else "('error')"
            c.execute(f"UPDATE pages SET status='pending', error=NULL "
                      f"WHERE status IN {states} AND doc_id IN ({marks})", chunk)
            row = c.execute(
                f"SELECT COUNT(*) n FROM pages "
                f"WHERE status='pending' AND doc_id IN ({marks})", chunk).fetchone()
            total += row["n"]
        c.execute("DROP TABLE IF EXISTS _batch_scope")
        c.execute("CREATE TEMP TABLE _batch_scope (doc_id TEXT PRIMARY KEY)")
        c.executemany("INSERT OR IGNORE INTO _batch_scope VALUES (?)",
                      [(i,) for i in ids])
        return total

    def pending_megapixels(self):
        """Mean megapixels over the staged pending pages.

        Page size varies enormously across this collection — 16 MP at the 10th
        percentile, 121 MP at the top — so a flat MB-per-page constant is not
        good enough to plan storage with. The manifests already carry every
        canvas's width and height, so the estimate can come from the real
        dimensions instead of a guess.
        """
        row = self.connect().execute(
            "SELECT AVG(CAST(p.width AS REAL) * p.height) mp, COUNT(*) n "
            "FROM pages p JOIN _batch_scope s ON s.doc_id = p.doc_id "
            "WHERE p.status='pending' AND p.width > 0 AND p.height > 0").fetchone()
        if not row or not row["n"] or not row["mp"]:
            return None
        return row["mp"] / 1e6

    def next_pending_pages(self, limit):
        """One batch of pending work inside the staged scope."""
        return self.connect().execute(
            "SELECT p.* FROM pages p JOIN _batch_scope s ON s.doc_id = p.doc_id "
            "WHERE p.status = 'pending' ORDER BY p.doc_id, p.seq LIMIT ?",
            (int(limit),)).fetchall()

    # --- marc --------------------------------------------------------------
    def upsert_marc(self, sys_num, **kw):
        keys = ["sys_num"] + list(kw)
        sql = (f"INSERT OR REPLACE INTO marc ({','.join(keys)}) "
               f"VALUES ({','.join('?' * len(keys))})")
        self.connect().execute(sql, [sys_num] + list(kw.values()))

    def done_marc(self):
        rows = self.connect().execute(
            "SELECT sys_num FROM marc WHERE status='ok'").fetchall()
        return {r["sys_num"] for r in rows}

    def record_pdf(self, doc_id, path, grp, nbytes, npages=None):
        if npages is None:
            npages = self.connect().execute(
                "SELECT COUNT(*) n FROM pages WHERE doc_id=? AND fl_pid IS NOT NULL",
                (doc_id,)).fetchone()["n"]
        self.connect().execute(
            "INSERT OR REPLACE INTO pdfs (doc_id, path, grp, bytes, pages) "
            "VALUES (?,?,?,?,?)", (doc_id, str(path), grp, nbytes, npages))

    def pdf_progress(self, grp="A", bucket_min=10, window_days=7):
        """Build progress and an ETA that survives being stopped and resumed.

        `grp` is one group or a comma-separated set ("A,B") — the bulk job can
        build several at once, and reporting only the first would understate
        both the work done and the work left.

        The rate is measured over `bucket_min` buckets that actually contain
        work, so hours when nothing was running don't drag it down — wall-clock
        elapsed would make an overnight pause look like a collapse in speed.
        It is computed once over the whole set rather than per group and
        summed: two groups built by the same four workers share one throughput
        budget, so adding their separately-measured rates would double-count.

        Total page images per group is expensive to count (a join across 15M
        rows), so each is computed once and cached in `state`.
        """
        c = self.connect()
        groups = [g.strip().upper() for g in str(grp).split(",") if g.strip()]
        ph = ",".join("?" * len(groups))

        totals = {}
        for g in groups:
            key = f"total_pages_{g}"
            n = self.get_state(key)
            if not n:
                n = c.execute(
                    "SELECT COUNT(*) n FROM pages p JOIN records r "
                    "ON r.doc_id = p.doc_id "
                    "WHERE r.grp = ? AND p.fl_pid IS NOT NULL", (g,)).fetchone()["n"]
                self.set_state(key, n)
            totals[g] = n
        total = sum(totals.values())

        done = {r["grp"]: r for r in c.execute(
            f"SELECT grp, COUNT(*) items, COALESCE(SUM(pages),0) pages, "
            f"COALESCE(SUM(bytes),0) bytes FROM pdfs WHERE grp IN ({ph}) "
            f"GROUP BY grp", groups)}
        # A read-only copy made before the table existed has no such table.
        absent_sql = (" AND doc_id NOT IN (SELECT doc_id FROM no_nli_images)"
                      if c.execute("SELECT 1 FROM sqlite_master WHERE "
                                   "name='no_nli_images'").fetchone() else "")
        items_tot = {r["grp"]: r["n"] for r in c.execute(
            f"SELECT grp, COUNT(*) n FROM records WHERE grp IN ({ph}) "
            f"AND is_digital = 1{absent_sql} GROUP BY grp", groups)}

        pages_done = sum((done[g]["pages"] if g in done else 0) for g in groups)
        items_done = sum((done[g]["items"] if g in done else 0) for g in groups)
        bytes_done = sum((done[g]["bytes"] if g in done else 0) for g in groups)
        items_total = sum(items_tot.get(g, 0) for g in groups)

        # pages per active bucket -> pages/sec, ignoring idle stretches
        secs = bucket_min * 60
        buckets = c.execute(
            f"""SELECT COUNT(*) n, COALESCE(SUM(pg),0) pages FROM (
                  SELECT strftime('%s', built_at) / {secs} AS b,
                         SUM(pages) AS pg
                  FROM pdfs
                  WHERE grp IN ({ph}) AND pages > 0
                    AND built_at >= datetime('now', ?)
                  GROUP BY b)""",
            groups + [f"-{window_days} days"]).fetchone()

        # Pages fetched for manuscripts still in flight. Without this the panel
        # looks frozen for hours whenever the run is ordered biggest-first: the
        # four largest items in group A hold 2,000-3,344 pages each, and a row
        # only reaches `pdfs` once the whole manuscript is assembled.
        #
        # The scratch tree is keyed by doc_id and knows nothing about groups,
        # so each in-flight directory is attributed to its own group. Only a
        # handful are open at a time, which is what makes that lookup cheap.
        #
        # The same pass yields the newest page written, which is what tells the
        # viewer the harvest is alive right now. Completed items are useless
        # for that: ordered biggest-first an active run can look frozen for an
        # hour, while a scratch JPEG lands every ~0.5 s while fetching.
        inflight = {}
        newest = None
        recent = 0
        now_t = time.time()
        scratch = pathlib.Path(self.scratch_dir) if self.scratch_dir \
            else pathlib.Path(self.path).parent / ".pdf_tmp"
        try:
            dirs = [d for d in scratch.iterdir() if d.is_dir()]
        except OSError:
            dirs = []
        if dirs:
            owner = {r["doc_id"]: r["grp"] for r in c.execute(
                "SELECT doc_id, grp FROM records WHERE doc_id IN "
                f"({','.join('?' * len(dirs))})", [d.name for d in dirs])}
            for d in dirs:
                g = owner.get(d.name)
                try:
                    for f in d.glob("*.jpg"):
                        if g in totals:
                            inflight[g] = inflight.get(g, 0) + 1
                        try:
                            m = f.stat().st_mtime
                        except OSError:   # finished and cleaned mid-scan
                            continue
                        if newest is None or m > newest:
                            newest = m
                        if now_t - m <= LIVE_WINDOW:
                            recent += 1
                except OSError:
                    continue
        n_inflight = sum(inflight.values())
        idle = (time.time() - newest) if newest else None

        procs = harvest_procs()

        # The rate this used to report was pages-per-bucket-containing-work,
        # and it was wrong twice over. `pdfs.built_at` is when a PDF was
        # *assembled*, not when its pages were fetched, so a 1,200-page
        # manuscript that took hours to download lands entirely in one
        # ten-minute bucket and reads as 2 pages/s of throughput. And counting
        # only buckets that contain a completion drops the hours spent
        # downloading a large item without finishing it — exactly the busiest
        # hours. Together they overstated a measured 2.5 pages/s as 3.45.
        #
        # Wall time since the round began is the honest denominator: within a
        # round the job runs continuously, so pages recorded divided by elapsed
        # is throughput. It is slightly conservative — pages already fetched
        # for manuscripts still in flight are not counted until they finish —
        # which is the right direction for an ETA to err in.
        _, round_utc, _ = _round_start(procs["pid"])
        rate, basis, worked = 0.0, "none", None
        per_group_rate = {}
        if round_utc is not None:
            # utcnow() is deprecated in 3.12+; build the naive UTC value explicitly.
            now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            start_s = round_utc.replace(tzinfo=datetime.timezone.utc).timestamp()
            now_s = now_utc.replace(tzinfo=datetime.timezone.utc).timestamp()
            done_rows = c.execute(
                f"SELECT grp, strftime('%s', built_at) AS ts, pages FROM pdfs "
                f"WHERE grp IN ({ph}) AND built_at > ? AND pages > 0 "
                f"ORDER BY built_at",
                groups + [round_utc.strftime("%Y-%m-%d %H:%M:%S")]).fetchall()
            stamps = [int(r["ts"]) for r in done_rows if r["ts"]]
            worked = active_seconds(stamps, start_s, now_s)
            total_p = sum(r["pages"] or 0 for r in done_rows)
            # Below half an hour of actual work a round has usually finished
            # nothing, and dividing by a tiny denominator swings wildly.
            if worked > 1800 and total_p > 0:
                rate, basis = total_p / worked, "round"
            # Per group, over the same window: the groups are built by one set
            # of workers and share a single throughput budget, so a group that
            # is not being built simply has no pages here and gets no estimate
            # — which is the honest answer, not an optimistic one.
            for g in groups:
                gp = sum(r["pages"] or 0 for r in done_rows if r["grp"] == g)
                per_group_rate[g] = (gp / worked) if (worked > 1800 and gp) else 0.0
        if not rate:
            active_b = buckets["n"] or 0
            rate = (buckets["pages"] / (active_b * secs)) if active_b else 0.0
            basis = "buckets" if rate else "none"

        # What the scratch tree says is happening this minute. Approximate by
        # construction: a manuscript that completes takes its directory with
        # it, so this can only understate.
        live_rate = _live_rate(pages_done + n_inflight)

        active = buckets["n"] or 0

        # --- the whole catalogue, as a denominator ---------------------------
        # Progress against the queue answers "when is this job done". It does
        # not answer "how much of Ktiv do we hold", which is a different and
        # slower-moving number, and the one worth quoting to anyone outside
        # this machine. Counting 15.2M page rows is far too slow per request,
        # so the fixed parts are cached; only what we have built is live.
        cat = {}
        for key, sql in (
            ("records", "SELECT COUNT(*) FROM records"),
            ("scanned", "SELECT COUNT(*) FROM records WHERE is_digital = 1"),
            ("pages", "SELECT COUNT(*) FROM pages WHERE fl_pid IS NOT NULL"),
            ("obtainable",
             "SELECT COUNT(*) FROM records WHERE is_digital = 1 "
             "AND grp IN ('A','B')"),
        ):
            v = self.get_state("catalogue_" + key)
            if not v:
                v = c.execute(sql).fetchone()[0]
                self.set_state("catalogue_" + key, v)
            cat[key] = int(v)
        built = c.execute(
            "SELECT COUNT(*) items, COALESCE(SUM(pages), 0) pages "
            "FROM pdfs").fetchone()
        cat["built_items"] = built["items"]
        cat["built_pages"] = built["pages"]
        cat["pct_records"] = (built["items"] / cat["records"] * 100
                              if cat["records"] else 0.0)
        cat["pct_scanned"] = (built["items"] / cat["scanned"] * 100
                              if cat["scanned"] else 0.0)
        cat["pct_obtainable"] = (built["items"] / cat["obtainable"] * 100
                                 if cat["obtainable"] else 0.0)
        cat["pct_pages"] = (built["pages"] / cat["pages"] * 100
                            if cat["pages"] else 0.0)

        # --- the project as a whole: downloaded vs. not yet -------------------
        # The target is what is built with page images: groups A and B, *and*
        # photographed, the same rule as `pdfbuild.folder_key`. A row in `pdfs`
        # is not the same as downloaded -- an item whose page index was empty
        # when the manifests were fetched gets a cover-only PDF and a row, and
        # would otherwise be counted as done though no image was fetched.
        # ...minus what the image server has no scans for at all
        # (no_nli_images): those can never be downloaded from here.
        try:
            no_imgs = c.execute(
                "SELECT COUNT(*) FROM no_nli_images n JOIN records r "
                "USING(doc_id) WHERE r.is_digital = 1 AND r.grp IN ('A','B') "
                "AND n.doc_id NOT IN (SELECT doc_id FROM pdfs)").fetchone()[0]
        except sqlite3.OperationalError:
            no_imgs = 0
        target = cat["obtainable"] - no_imgs
        a = c.execute(
            "SELECT SUM(COALESCE(pages, 0) > 0) imgs, "
            "SUM(COALESCE(pages, 0) = 0) cover FROM pdfs "
            "WHERE grp IN ('A','B')").fetchone()
        imgs, cover = a["imgs"] or 0, a["cover"] or 0
        cat["project"] = {
            "target": target,
            "with_images": imgs,
            "cover_only": cover,
            "not_yet": max(target - imgs - cover, 0),
            "refused": c.execute("SELECT COUNT(*) FROM pdf_refused "
                                 "WHERE doc_id NOT IN (SELECT doc_id FROM pdfs)"
                                 ).fetchone()[0],
            "no_images": no_imgs,
            "out_of_scope": cat["records"] - target - no_imgs,
            "pct": imgs / target * 100 if target else 0.0,
        }

        # --- what this machine is actually queued to build -------------------
        # Group totals count every manuscript in the group. Once part of the
        # group is reserved for another machine, the panel was counting work
        # this machine will never do: with 1.24M pages handed to the PC, the
        # estimate here was three weeks too long.
        scope = procs.get("scope") or {}
        has_shards = bool(c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shards'"
        ).fetchone())
        shard_name, reserved, reserved_items = None, 0, 0
        if has_shards:
            if scope.get("ids_file"):
                # Confined to one shard: the queue *is* that shard.
                cand = scope["ids_file"].removeprefix("shard_").removesuffix(".txt")
                row = c.execute("SELECT shard FROM shard_meta WHERE shard = ?",
                                (cand,)).fetchone()
                shard_name = row["shard"] if row else None
            # Pages promised to a shard and not yet built. Read from
            # shard_meta, which records the size at assignment, minus what has
            # since been finished -- both small tables, no page-level join.
            assigned = c.execute(
                "SELECT COALESCE(SUM(pages), 0) n FROM shard_meta"
                + (" WHERE shard <> ?" if shard_name else ""),
                (shard_name,) if shard_name else ()).fetchone()["n"]
            built_in = c.execute(
                "SELECT COALESCE(SUM(p.pages), 0) n FROM pdfs p "
                "JOIN shards sh ON sh.doc_id = p.doc_id"
                + (" AND sh.shard <> ?" if shard_name else ""),
                (shard_name,) if shard_name else ()).fetchone()["n"]
            reserved = max(assigned - built_in, 0)
            # The same subtraction in manuscripts. Without it the panel showed
            # a page count that excluded the other machine's share beside an
            # item count that included it, and the two disagreed on screen.
            assigned_items = c.execute(
                "SELECT COALESCE(SUM(items), 0) n FROM shard_meta"
                + (" WHERE shard <> ?" if shard_name else ""),
                (shard_name,) if shard_name else ()).fetchone()["n"]
            built_items = c.execute(
                "SELECT COUNT(*) n FROM pdfs p "
                "JOIN shards sh ON sh.doc_id = p.doc_id"
                + (" AND sh.shard <> ?" if shard_name else ""),
                (shard_name,) if shard_name else ()).fetchone()["n"]
            reserved_items = max(assigned_items - built_items, 0)

        if shard_name:
            # Progress against the shard itself, not the group around it.
            shard_pages = c.execute(
                "SELECT COALESCE(pages, 0) n FROM shard_meta WHERE shard = ?",
                (shard_name,)).fetchone()["n"]
            shard_done = c.execute(
                "SELECT COALESCE(SUM(p.pages), 0) n FROM pdfs p "
                "JOIN shards sh ON sh.doc_id = p.doc_id WHERE sh.shard = ?",
                (shard_name,)).fetchone()["n"]
            queue_total, queue_done = shard_pages, shard_done
        else:
            queue_total, queue_done = max(total - reserved, 0), pages_done

        remaining = max(queue_total - queue_done - n_inflight, 0)
        return {
            "group": ",".join(groups),
            "groups": groups,
            # What the running job was told to build, straight from its own
            # command line, so the panel can name it instead of guessing.
            "scope": scope or None,
            "shard": shard_name,
            # Whose fault the silence is. Without this the panel can only
            # say "stalled", which sends someone looking for a bug in here
            # when the answer is that the library's image service is down.
            "origin": origin_status(),
            "catalogue": cat,
            "reserved_pages": reserved,
            "queue_pages_total": queue_total,
            "queue_pages_done": queue_done,
            # Liveness, so the panel can say "running" rather than infer it
            # from a counter that only moves when a manuscript completes.
            # `moving` and `loop` matter as much: between rounds the build
            # process is gone for the whole length of the rsync to cold
            # storage, and calling that "stopped" is simply wrong.
            "running": procs["building"],
            "moving": procs["moving"],
            "loop": procs["loop"],
            "idle_seconds": idle,
            "pages_inflight": n_inflight,
            "pages_done": pages_done,
            "pages_total": total,
            "pages_remaining": remaining,
            "items_done": items_done,
            "items_total": max(items_total - reserved_items, 0),
            "reserved_items": reserved_items,
            "bytes_done": bytes_done,
            "pct": ((queue_done + n_inflight) / queue_total * 100)
                   if queue_total else 0.0,
            "pages_per_sec": rate,
            "pages_per_sec_live": live_rate,
            "rate_basis": basis,
            "active_seconds": worked,
            "round_started": (round_utc.isoformat() if round_utc else None),
            "active_minutes": active * bucket_min,
            "eta_seconds": (remaining / rate) if rate else None,
            # Projected total size from what has actually been written, rather
            # than the 0.78 MB/page estimate.
            "bytes_projected": (bytes_done / pages_done * total)
                               if pages_done else None,
            # Reserved work is subtracted from group A alone: shards are only
            # ever cut from group A (assign_shard.py filters on folder_key
            # before choosing), so that is where the promised pages come from.
            # Leaving it in made this card disagree with the totals above it.
            "by_group": {g: {
                "pages_done": done[g]["pages"] if g in done else 0,
                "pages_total": max(totals[g] - (reserved if g == "A" else 0), 0),
                "pages_inflight": inflight.get(g, 0),
                "items_done": done[g]["items"] if g in done else 0,
                "items_total": max(items_tot.get(g, 0)
                                   - (reserved_items if g == "A" else 0), 0),
                "bytes_done": done[g]["bytes"] if g in done else 0,
                "pct": (((done[g]["pages"] if g in done else 0)
                         + inflight.get(g, 0))
                        / max(totals[g] - (reserved if g == "A" else 0), 1)
                        * 100) if totals[g] else 0.0,
                "pages_per_sec": per_group_rate.get(g, 0.0),
                "eta_seconds": (
                    max(totals[g] - (reserved if g == "A" else 0)
                        - (done[g]["pages"] if g in done else 0)
                        - inflight.get(g, 0), 0) / per_group_rate[g]
                    if per_group_rate.get(g) else None),
            } for g in groups},
        }

    def done_pdfs(self):
        """doc_ids already recorded as built, regardless of whether the file
        still lives at the recorded path — a batch may have been moved off to
        cold storage after being built. This is what makes a build/move/purge
        cycle safe: completion is tracked here, not by the file's presence."""
        rows = self.connect().execute("SELECT doc_id FROM pdfs").fetchall()
        return {r["doc_id"] for r in rows}

    def record_refusal(self, doc_id, error):
        self.connect().execute(
            "INSERT OR REPLACE INTO pdf_refused (doc_id, error) VALUES (?,?)",
            (doc_id, str(error)[:300]))

    def record_missing_pages(self, doc_id, missing):
        """missing: [(seq, fl_pid, error)] left out of a salvaged PDF."""
        c = self.connect()
        c.execute("DELETE FROM pdf_missing_pages WHERE doc_id=?", (doc_id,))
        c.executemany(
            "INSERT INTO pdf_missing_pages (doc_id, seq, fl_pid, error) "
            "VALUES (?,?,?,?)",
            [(doc_id, s, f, str(e)[:300]) for s, f, e in missing])
        c.execute("DELETE FROM pdf_refused WHERE doc_id=?", (doc_id,))

    def no_nli_images(self):
        """doc_ids the library's image server has no scans for (see schema)."""
        try:
            rows = self.connect().execute(
                "SELECT doc_id FROM no_nli_images").fetchall()
        except sqlite3.OperationalError:     # a database from before the table
            return set()
        return {r["doc_id"] for r in rows}

    def recent_refusals(self, days=7):
        """doc_ids the image server refused within the last `days`."""
        rows = self.connect().execute(
            "SELECT doc_id FROM pdf_refused WHERE refused_at > "
            "datetime('now', ?)", (f"-{int(days)} days",)).fetchall()
        return {r["doc_id"] for r in rows}

    # --- state -------------------------------------------------------------
    def get_state(self, key, default=None):
        row = self.connect().execute(
            "SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_state(self, key, value):
        self.connect().execute(
            "INSERT OR REPLACE INTO state (key, value) VALUES (?,?)",
            (key, json.dumps(value)))

    def count(self, table, where="", params=()):
        sql = f"SELECT COUNT(*) n FROM {table}"
        if where:
            sql += " WHERE " + where
        return self.connect().execute(sql, params).fetchone()["n"]
