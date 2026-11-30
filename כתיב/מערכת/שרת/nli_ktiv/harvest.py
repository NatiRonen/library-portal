"""The four harvest stages: metadata, marc, manifests, images."""

import collections
import concurrent.futures as futures
import json
import pathlib
import re
import sys
import threading
import time

from . import config, fields
from .client import (NOT_AN_IMAGE, Permanent, Stalled, Transient,
                     _is_item_refusal)


def _log(msg):
    print(msg, flush=True)


def _safe(name, fallback="item"):
    """Filesystem-safe directory component."""
    if not name:
        return fallback
    name = re.sub(r"[^\w֐-׿.\-]+", "_", str(name), flags=re.UNICODE)
    return name.strip("._")[:120] or fallback


# --------------------------------------------------------------------------
# Stage 1: metadata sweep over the Primo API
# --------------------------------------------------------------------------

def search_page_checked(client, dyn_query, index, bulk, sort="date",
                        total=None, attempts=4):
    """A search page, retrying when the server returns 200 with no documents.

    Under concurrency this API answers some requests with an empty `Docs` list
    rather than an error. Treating that as end-of-range silently truncated
    whole shards — four of six died at their first offset. An empty page inside
    a range that should still have hits is therefore retried before being
    believed.
    """
    last = None
    for attempt in range(attempts):
        page = search_page(client, dyn_query, index, bulk, sort)
        docs = page.get("Docs") or []
        if docs:
            return page, True
        last = page
        hits = total if total is not None else int(page.get("TotalHits") or 0)
        if index >= hits:
            return page, False          # genuinely past the end
        time.sleep(1.5 * (attempt + 1))
    return last, False


def search_page(client, dyn_query, index, bulk, sort="date"):
    payload = {
        "basicQuery": config.BASIC_QUERY,
        "bulkSize": bulk,
        "index": index,
        "additionalQuery": "",
        "lang": "he",
        "vid": config.VID,
        "multiFacetQuery": "",
        "singleFacetQuery": "",
        "sort": sort,
        "isFullText": False,
        "isTestimonies": False,
        "IsContent": False,
        "isInternetArchive": False,
        "modelParam": None,
        "isAuth": False,
        "searchTextFullText": "",
        "facetBoText": "",
        "isAiContent": False,
        "dynamicQuery": dyn_query,
    }
    return client.json(config.SEARCH_URL, payload=payload)


def harvest_metadata(client, store, scope="all", bulk=config.MAX_BULK,
                     limit=None, restart=False, sort="date", overlap=None):
    """Page through the whole result set, upserting records as we go.

    The cursor lives in the `state` table, so an interrupted sweep resumes at
    the next unfetched offset. Records are keyed by doc_id, so re-fetching an
    overlapping window is harmless.

    Primo's `sort` is not a stable total order: rows shuffle between identical
    requests, so a naive `index += bulkSize` walk silently drops records at
    every page boundary. Measured on this collection, stepping by the full page
    size covers only 95% of a 2,000-record span; stepping by 90% of the page
    size covers 100%. So we advance by `bulk - overlap` and let the doc_id
    primary key absorb the duplicates.
    """
    dyn_query = config.SCOPES.get(scope, scope)
    if overlap is None:
        overlap = max(1, bulk // 10)
    overlap = min(int(overlap), bulk - 1)
    step = bulk - overlap

    key = f"metadata_cursor:{scope}:{sort}"
    index = 0 if restart else int(store.get_state(key, 0))
    start_index = index
    before = store.count("records")

    first = search_page(client, dyn_query, 0, 1, sort)
    total = int(first.get("TotalHits") or 0)
    _log(f"scope={scope!r}  total={total:,}  bulk={bulk}  step={step} "
         f"(overlap {overlap})  starting at offset {index:,}")

    fetched = 0
    t0 = time.monotonic()
    while index < total:
        page, got = search_page_checked(client, dyn_query, index, bulk, sort,
                                        total=total)
        docs = page.get("Docs") or [] if page else []
        if not got or not docs:
            _log(f"  empty page at offset {index:,} after retries — stopping")
            break

        rows, skipped = [], 0
        for doc in docs:
            row = fields.build_record(doc)
            if row:
                rows.append(row)
            else:
                skipped += 1
        store.upsert_records(rows)
        fetched += len(docs)
        index += step
        store.set_state(key, index)

        held = store.count("records")
        rate = fetched / max(time.monotonic() - t0, 1e-6)
        _log(f"  offset {min(index, total):>7,}/{total:,}  fetched {fetched:>7,}"
             f"{f'  skipped {skipped}' if skipped else '':<12}"
             f"  distinct held: {held:,}  ({rate:.0f} rec/s)")
        if limit and (index - start_index) >= int(limit):
            break

    after = store.count("records")
    gained = after - before
    _log(f"metadata done: {after:,} distinct records in the store "
         f"(+{gained:,} this run, {fetched:,} rows fetched)")
    if not limit and index >= total and total:
        pct = after / total * 100
        _log(f"  coverage: {after:,}/{total:,} = {pct:.2f}% of TotalHits")
        if pct < 99.5:
            _log("  under 99.5% — rerun with --restart --sort stitle to fill "
                 "the gaps (doc_id dedupes, so passes accumulate)")
    return after


# --------------------------------------------------------------------------
# Record selection shared by the later stages
# --------------------------------------------------------------------------

# Each id in --ids-file is bound twice, once against doc_id and once against
# sys_num, and SQLite refuses a statement with more than 250,000 variables --
# so the placeholder form dies at about 125,000 ids. A 265,335-line list
# produced "too many SQL variables", the run reported "no candidates left",
# and the loop exited as though the work were finished.
IDS_INLINE_MAX = 20_000


def build_filter(args, store=None):
    """Turn CLI filter flags into a SQL WHERE clause.

    `store` is needed only for a large --ids-file: the ids then go into a
    temporary table on that connection and the clause selects from it,
    instead of binding one variable per id.
    """
    where, params = [], []
    if getattr(args, "digital_only", False) or getattr(args, "scanned_only", False):
        where.append("is_digital = 1")
    if getattr(args, "group", None):
        where.append("grp = ?")
        params.append(args.group)
    if getattr(args, "holder", None):
        where.append("(holder LIKE ? OR holder_en LIKE ?)")
        params += [f"%{args.holder}%", f"%{args.holder}%"]
    if getattr(args, "language", None):
        where.append("language LIKE ?")
        params.append(f"%{args.language}%")
    if getattr(args, "script", None):
        where.append("script LIKE ?")
        params.append(f"%{args.script}%")
    if getattr(args, "title", None):
        where.append("(title LIKE ? OR subject LIKE ? OR topic LIKE ?)")
        params += [f"%{args.title}%"] * 3
    if getattr(args, "shelfmark", None):
        where.append("shelfmark LIKE ?")
        params.append(f"%{args.shelfmark}%")
    if getattr(args, "access", None):
        where.append("access LIKE ?")
        params.append(f"%{args.access}%")
    if getattr(args, "year_from", None):
        where.append("CAST(NULLIF(substr(start_date,1,4),'') AS INTEGER) >= ?")
        params.append(int(args.year_from))
    if getattr(args, "year_to", None):
        where.append("CAST(NULLIF(substr(end_date,1,4),'') AS INTEGER) <= ?")
        params.append(int(args.year_to))
    if getattr(args, "ids_file", None):
        ids = [ln.strip() for ln in open(args.ids_file, encoding="utf-8")
               if ln.strip() and not ln.startswith("#")]
        if ids and (len(ids) <= IDS_INLINE_MAX or store is None):
            if store is None and len(ids) > IDS_INLINE_MAX:
                raise ValueError(
                    f"{args.ids_file}: {len(ids):,} ids need a database "
                    "connection to filter on; pass store=")
            where.append(f"(doc_id IN ({','.join('?' * len(ids))}) "
                         f"OR sys_num IN ({','.join('?' * len(ids))}))")
            params += ids + ids
        elif ids:
            # A temp table lives on this connection only and disappears with
            # it, so nothing is left behind in the database file.
            c = store.connect()
            c.execute("DROP TABLE IF EXISTS temp._filter_ids")
            c.execute("CREATE TEMP TABLE _filter_ids (id TEXT PRIMARY KEY)")
            c.executemany("INSERT OR IGNORE INTO _filter_ids VALUES (?)",
                          [(i,) for i in ids])
            where.append("(doc_id IN (SELECT id FROM temp._filter_ids) "
                         "OR sys_num IN (SELECT id FROM temp._filter_ids))")
    return " AND ".join(where), tuple(params)


def _pool(client, store, items, work, workers, label,
          done_before=0, grand_total=None, t_start=None):
    """Run `work(item)` across a thread pool with a live counter.

    `done_before` / `grand_total` / `t_start` let a batched caller report one
    continuous progress line across many pool invocations.
    """
    if not items:
        if not done_before:
            _log(f"{label}: nothing to do")
        return 0, 0
    ok = err = 0
    stalled = None          # set once the breaker gives up; see below
    lock = threading.Lock()
    t0 = t_start or time.monotonic()
    total = grand_total or len(items)
    # Rate over a sliding window rather than since the start. A cumulative
    # average lags badly: after 19 hours it still reported 3.5/s while the
    # server was actually serving 5/s, so the ETA never reflected reality.
    window = collections.deque(maxlen=200)

    def run(item):
        nonlocal ok, err, stalled
        # The breaker has given up, so every remaining item would fail the
        # same way. Drain the queue without touching the network: `pool.map`
        # has already submitted everything and there is no way to recall it.
        if stalled is not None:
            return
        try:
            work(item)
            with lock:
                ok += 1
        except Stalled as e:
            # Not counted as an item failure. It is a statement about the
            # process, and it must leave this pool rather than be absorbed by
            # the catch-all below -- being absorbed is exactly how three
            # outages turned into ten hours of fifteen-minute naps.
            with lock:
                stalled = e
            _log(f"  !! {label}: {e}")
            return
        except (Permanent, Transient) as e:
            with lock:
                err += 1
            if err <= 15:
                _log(f"  ! {label} failed: {str(e)[:140]}")
        except Exception as e:  # noqa: BLE001 - keep the pool alive
            with lock:
                err += 1
            if err <= 15:
                _log(f"  ! {label} crashed: {type(e).__name__}: {str(e)[:140]}")
        finally:
            now = time.monotonic()
            with lock:
                window.append(now)
            done = done_before + ok + err
            if done % 50 == 0 or done == total:
                if len(window) >= 2:
                    span = window[-1] - window[0]
                    rate = (len(window) - 1) / span if span > 0 else 0.0
                else:
                    rate = 0.0
                avg = (done - done_before) / max(now - t0, 1e-6)
                eta = (total - done) / rate if rate > 0 else 0
                _log(f"  {label}: {done:,}/{total:,}  ok={ok:,} err={err:,}  "
                     f"{rate:.1f}/s (avg {avg:.1f})  eta {eta / 3600:.1f}h")

    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(run, items))
    if stalled is not None:
        _log(f"{label} stopped: ok={ok:,} err={err:,} — {stalled}")
        raise stalled
    _log(f"{label} done: ok={ok:,} err={err:,}")
    return ok, err


# --------------------------------------------------------------------------
# Stage 2: MARCXML catalogue records
# --------------------------------------------------------------------------

def harvest_marc(client, store, out_dir, where="", params=(), workers=4,
                 limit=None, force=False):
    rows = store.select_records(where, params, limit)
    # `done_marc` lists only status='ok', so failures are retried on every run.
    done = set() if force else store.done_marc()
    todo = []
    seen = set()
    for r in rows:
        sn = r["sys_num"]
        if sn and sn not in done and sn not in seen:
            seen.add(sn)
            todo.append(sn)

    marc_dir = out_dir / "marcxml"

    def work(sys_num):
        # Shard by the last two digits so no directory holds 100k files.
        dest = marc_dir / sys_num[-2:] / f"{sys_num}.xml"
        if dest.exists() and dest.stat().st_size > 0:
            store.upsert_marc(sys_num, path=str(dest),
                              bytes=dest.stat().st_size, status="ok")
            return
        try:
            n = client.download(config.MARC_URL.format(sys_num=sys_num), dest)
            store.upsert_marc(sys_num, path=str(dest), bytes=n, status="ok")
        except (Permanent, Transient) as e:
            store.upsert_marc(sys_num, status="error", error=str(e)[:300])
            raise

    return _pool(client, store, todo, work, workers, "marcxml")


# --------------------------------------------------------------------------
# Stage 3: IIIF manifests (this is what tells us the page inventory)
# --------------------------------------------------------------------------

def harvest_manifests(client, store, out_dir, where="", params=(), workers=4,
                      limit=None, force=False, save_json=True):
    rows = store.select_records(where, params, limit)
    # `done_manifests` lists only status='ok', so failures retry on every run.
    done = set() if force else store.done_manifests()
    todo = [r["doc_id"] for r in rows if r["doc_id"] not in done]
    man_dir = out_dir / "manifests"

    def work(doc_id):
        try:
            manifest = client.json(config.MANIFEST_URL.format(doc_id=doc_id))
        except (Permanent, Transient) as e:
            store.upsert_manifest(doc_id, status="error", error=str(e)[:300],
                                  page_count=0)
            raise

        pages = fields.manifest_pages(manifest)
        path = None
        if save_json:
            path = man_dir / doc_id[-2:] / f"{doc_id}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(manifest, ensure_ascii=False),
                            encoding="utf-8")
            path = str(path)

        store.upsert_manifest(
            doc_id,
            page_count=len(pages),
            rights=fields.manifest_rights(manifest),
            label=fields.manifest_label(manifest),
            status="ok",
            error=None,
            path=path,
        )
        store.upsert_pages([{
            "doc_id": doc_id,
            "seq": p["seq"],
            "fl_pid": p["fl_pid"],
            "label": p["label"],
            "width": p["width"],
            "height": p["height"],
            "image_url": None,
            "status": "pending",
        } for p in pages if p["fl_pid"]])

    try:
        return _pool(client, store, todo, work, workers, "manifests")
    finally:
        # The panel caches page totals because counting 15M rows per request
        # is too slow. New manifests change them, and a cache that outlived a
        # refetch of 9,000 manifests showed 98.5% done for what was 95.8%.
        for key in ("total_pages_A", "total_pages_B", "total_pages_C",
                    "total_pages_N", "catalogue_pages"):
            store.set_state(key, None)


# --------------------------------------------------------------------------
# Stage 4: page images
# --------------------------------------------------------------------------

# MB of JPEG per megapixel of image, measured over 777 verified full-res pages.
MB_PER_MEGAPIXEL = 0.206


def _capped_megapixels(size, mp):
    """Megapixels left after a IIIF size cap like "2000," or ",1500"."""
    digits = "".join(ch for ch in str(size) if ch.isdigit())
    if not digits:
        return mp
    cap = int(digits)
    # Assume a 3:4 page, so long edge = sqrt(mp * 1e6 * 4/3).
    long_edge = (mp * 1e6 * 4 / 3) ** 0.5
    if long_edge <= cap:
        return mp
    scale = cap / long_edge
    return mp * scale * scale


def _free_space_gb(path):
    try:
        import shutil
        return shutil.disk_usage(str(path)).free / 2 ** 30
    except OSError:
        return None


def _is_jpeg(path):
    """Whether `path` exists and starts with the JPEG magic bytes."""
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"\xff\xd8"
    except OSError:
        return False


def jpeg_dimensions(path):
    """(width, height) from a JPEG's SOF marker. Standard library only."""
    try:
        with open(path, "rb") as fh:
            if fh.read(2) != b"\xff\xd8":
                return None
            while True:
                b = fh.read(1)
                while b and b != b"\xff":
                    b = fh.read(1)
                while b == b"\xff":
                    b = fh.read(1)
                if not b:
                    return None
                marker = b[0]
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    continue
                seg = fh.read(2)
                if len(seg) < 2:
                    return None
                length = int.from_bytes(seg, "big")
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    data = fh.read(5)
                    if len(data) < 5:
                        return None
                    h = int.from_bytes(data[1:3], "big")
                    w = int.from_bytes(data[3:5], "big")
                    return w, h
                fh.seek(length - 2, 1)
    except OSError:
        return None


def size_matches(path, size):
    """Whether a local file is already at the requested IIIF size.

    The `pages.path` column records whatever was downloaded last, which may be
    a different size than the caller now wants — reusing it blindly produced a
    1.28 GB PDF from `max` images when 2000 was asked for. `max` is accepted as
    a match only when nothing was capped.
    """
    dims = jpeg_dimensions(path)
    if not dims:
        return False
    w, h = dims
    if str(size).strip() in ("max", "full"):
        return True
    digits = "".join(ch for ch in str(size) if ch.isdigit())
    if not digits:
        return False
    return max(w, h) == int(digits)


def clamp_size(size, width):
    """IIIF v3 rejects `2000,` on an image narrower than 2000 with HTTP 400
    ("upscaling should be prefixed with ^"), which failed the whole item.
    0.5% of group B pages and 3.9% of the corpus are narrower than 2000, so
    the request is clamped to the master instead. Only the `<w>,` form is
    handled; anything else is passed through untouched.
    """
    txt = str(size).strip()
    if not width or not txt.endswith(",") or not txt[:-1].isdigit():
        return size
    return "max" if int(txt[:-1]) > int(width) else size


# A cover-page-only PDF is ~45 KB whatever the manuscript's size, while one
# page image at the default `2000,` costs ~0.45 MB. Measured across the built
# corpus the thinnest genuine build still ran 457 KB per image, so a floor of
# 30 KB per image separates the two populations by more than an order of
# magnitude while staying under even a `--size 500,` build.
COVER_ONLY_BYTES = 45_000
MIN_IMAGE_BYTES = 30_000


def has_page_images(dest, n_images):
    """Whether an existing PDF plausibly holds `n_images` page scans.

    That a file exists is not enough to call an item done. A PDF built while
    its group was cover-page-only holds just the catalogue entry, so reusing it
    after `--full-groups` is widened would record the item as complete *with*
    images and never fetch a single scan — the images would be silently skipped
    and reported as finished.

    Size is the test because it needs no parsing and no large read: reportlab
    writes /Count into the middle of the file, so counting pages properly would
    mean reading gigabytes per item.
    """
    try:
        return dest.stat().st_size >= COVER_ONLY_BYTES + MIN_IMAGE_BYTES * n_images
    except OSError:
        return False


def download_page(client, fl_pid, size, dest, width=None):
    """One page image, with the upscaling rule handled twice over.

    The width recorded in the manifest is not always the width the image
    service will serve: some canvases report dimensions larger than the
    master, so clamp_size alone still drew HTTP 400. The 400 itself is the
    authoritative answer, so it is retried once at `max`.
    """
    want = clamp_size(size, width)
    try:
        return client.download(image_url(fl_pid, size=want), dest)
    except Permanent as e:
        if "upscaling" not in str(e) or want == "max":
            raise
        return client.download(image_url(fl_pid, size="max"), dest)


def image_url(fl_pid, size="max", fmt="jpg", region="full", rotation="0",
              quality="default"):
    return config.IMAGE_URL.format(fl_pid=fl_pid, region=region, size=size,
                                   rotation=rotation, quality=quality, fmt=fmt)


def _item_dir(out_dir, rec, subdir=None):
    """images[/<subdir>]/<holder>/<shelfmark-or-sysnum>/ — browsable by a human.

    `subdir` keeps two runs of the same items apart, which is what you want when
    fetching one manuscript at several IIIF sizes to compare them: without it
    every run resolves to the same paths and the second one is skipped as
    already-downloaded.
    """
    holder = _safe(rec["holder_en"] or rec["holder"], "unknown_holder")
    label = _safe(rec["shelfmark"] or rec["sys_num"] or rec["doc_id"], "item")
    base = out_dir / "images"
    if subdir:
        base = base / _safe(subdir, "run")
    return base / holder / f"{label}__{rec['sys_num'] or rec['doc_id']}"


def harvest_images(client, store, out_dir, where="", params=(), workers=4,
                   size="max", fmt="jpg", limit_items=None, max_pages=None,
                   force=False, dry_run=False, skip_two_page=False,
                   subdir=None):
    rows = store.select_records(where, params, limit_items)
    recs = {r["doc_id"]: r for r in rows}
    if not recs:
        _log("images: no records match the filter — run `metadata` first?")
        return 0, 0

    conn = store.connect()
    marks = ",".join("?" * min(len(recs), 800))
    counts = {}
    ids = list(recs)
    for i in range(0, len(ids), 800):
        chunk = ids[i:i + 800]
        for row in conn.execute(
                f"SELECT doc_id, page_count FROM manifests "
                f"WHERE status='ok' AND doc_id IN ({','.join('?' * len(chunk))})",
                chunk):
            counts[row["doc_id"]] = row["page_count"] or 0

    if not counts:
        _log("images: no manifests fetched yet — run the `manifests` stage first")
        return 0, 0

    selected = dict(counts)
    if skip_two_page:
        selected = {k: v for k, v in selected.items() if v > 2}
    if max_pages:
        selected = {k: v for k, v in selected.items() if v <= int(max_pages)}

    n_pages = store.stage_pages(list(selected), force=force)
    # Verified against 777 downloaded full-resolution pages: a JPEG costs
    # ~0.206 MB per megapixel. Combined with the real canvas dimensions from the
    # manifests this gives an estimate grounded in the actual pages, rather than
    # a flat per-page constant — which was wrong by 4x, because page size here
    # ranges from 16 MP to 121 MP.
    mp = store.pending_megapixels()
    if mp and size == "max":
        per_mb = mp * MB_PER_MEGAPIXEL
        basis = f"{mp:.1f} MP/page measured"
    elif mp:
        per_mb = min(mp, _capped_megapixels(size, mp)) * MB_PER_MEGAPIXEL
        basis = f"scaled to {size!r}"
    else:
        per_mb = 7.27 if size == "max" else 1.0
        basis = "no dimensions yet, using corpus mean"
    est_gb = n_pages * per_mb / 1024
    secs = n_pages * 1.96 / max(workers, 1)
    _log(f"images: {len(selected):,} items selected, {n_pages:,} pages to fetch"
         f"  (~{est_gb:.1f} GB at ~{per_mb:.2f} MB/page — {basis};"
         f" ~{secs / 3600:.1f}h at {workers} workers)")
    free_gb = _free_space_gb(out_dir)
    if free_gb is not None and est_gb > free_gb * 0.95:
        _log(f"  ! only {free_gb:.1f} GB free at {out_dir} — this needs "
             f"~{est_gb:.1f} GB. Point -o at a bigger disk, or use --size 2000,")

    if dry_run:
        by_holder = {}
        for doc_id in selected:
            rec = recs.get(doc_id)
            if rec:
                by_holder.setdefault(rec["holder_en"] or rec["holder"] or "?", [0, 0])
                by_holder[rec["holder_en"] or rec["holder"] or "?"][0] += 1
                by_holder[rec["holder_en"] or rec["holder"] or "?"][1] += selected[doc_id]
        _log("\n  items / pages by holding library (top 25):")
        for holder, (items, pages) in sorted(
                by_holder.items(), key=lambda kv: -kv[1][1])[:25]:
            _log(f"    {pages:>9,} pages  {items:>7,} items  {holder[:60]}")
        _log("\n  dry run — nothing downloaded")
        return 0, 0

    def work(page):
        doc_id, seq, fl_pid = page["doc_id"], page["seq"], page["fl_pid"]
        rec = recs.get(doc_id)
        if not rec or not fl_pid:
            store.mark_page(doc_id, seq, "skipped", error="no record or fl_pid")
            return
        dest = _item_dir(out_dir, rec, subdir) / f"{seq:04d}_{fl_pid}.{fmt}"
        url = image_url(fl_pid, size=size, fmt=fmt)
        if dest.exists() and dest.stat().st_size > 0:
            store.mark_page(doc_id, seq, "ok", str(dest), dest.stat().st_size)
            return
        try:
            n = client.download(url, dest)
            store.mark_page(doc_id, seq, "ok", str(dest), n)
        except (Permanent, Transient) as e:
            store.mark_page(doc_id, seq, "error", error=str(e)[:300])
            raise

    # Write a small sidecar per item so the folder is self-describing.
    for doc_id in selected:
        rec = recs.get(doc_id)
        if not rec:
            continue
        d = _item_dir(out_dir, rec, subdir)
        meta = d / "metadata.json"
        if not meta.exists():
            d.mkdir(parents=True, exist_ok=True)
            payload = {k: rec[k] for k in rec.keys() if k != "raw"}
            payload["page_count"] = selected[doc_id]
            payload["viewer_url"] = config.VIEWER_PAGE.format(doc_id=doc_id)
            meta.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                            encoding="utf-8")

    # Stream the work in batches so RAM stays flat regardless of corpus size.
    batch_size = max(2000, workers * 500)
    done = ok_total = err_total = 0
    t0 = time.monotonic()
    while True:
        batch = store.next_pending_pages(batch_size)
        if not batch:
            break
        ok, err = _pool(client, store, batch, work, workers, "images",
                        done_before=done, grand_total=n_pages, t_start=t0)
        done += ok + err
        ok_total += ok
        err_total += err
        if ok + err == 0:   # nothing advanced: avoid spinning on a stuck batch
            _log("  images: batch made no progress — stopping")
            break
    _log(f"images done: ok={ok_total:,} err={err_total:,}")
    return ok_total, err_total


def harvest_metadata_parallel(client, store, scope="all", bulk=config.MAX_BULK,
                              shards=4, restart=False, sort="date", overlap=None):
    """Same sweep as `harvest_metadata`, split across N offset ranges.

    Each request costs ~24s of server time regardless of our rate limit, so a
    sequential sweep of the full catalogue takes hours while sitting far below
    the polite request budget. Splitting the offset range into contiguous shards
    and walking them concurrently uses that budget properly.

    Every shard keeps its own cursor in `state`, so an interrupted run resumes
    each shard where it stopped. Shards overlap into their neighbour by one page
    so records never fall through a shard seam.
    """
    dyn_query = config.SCOPES.get(scope, scope)
    if overlap is None:
        overlap = max(1, bulk // 10)
    overlap = min(int(overlap), bulk - 1)
    step = bulk - overlap

    total = int(search_page(client, dyn_query, 0, 1, sort).get("TotalHits") or 0)
    if not total:
        _log("no hits — nothing to sweep")
        return 0

    shards = max(1, int(shards))
    width = -(-total // shards)  # ceil
    before = store.count("records")
    _log(f"scope={scope!r}  total={total:,}  bulk={bulk}  step={step}  "
         f"shards={shards} x ~{width:,}")

    counter = {"pages": 0}
    lock = threading.Lock()
    t0 = time.monotonic()

    def run_shard(n):
        lo = n * width
        # Reach one full page past our slice so the seam is covered.
        hi = min(total, lo + width + bulk)
        key = f"metadata_cursor:{scope}:{sort}:shard{n}of{shards}:{bulk}"
        index = lo if restart else int(store.get_state(key, lo))
        while index < hi:
            page, got = search_page_checked(client, dyn_query, index, bulk,
                                            sort, total=total)
            docs = page.get("Docs") or [] if page else []
            if not got or not docs:
                # Still empty after retries. `stitle` and `lso01` genuinely
                # stop paginating past ~offset 80k; the deep-capable sorts
                # should not, so say so rather than ending quietly.
                if index < hi - step:
                    _log(f"  ! shard {n}: still empty at offset {index:,} after "
                         f"retries (range ends {hi:,}); {hi - index:,} offsets "
                         f"skipped with sort={sort!r}")
                break
            rows = [r for r in (fields.build_record(d) for d in docs) if r]
            store.upsert_records(rows)
            index += step
            store.set_state(key, index)
            with lock:
                counter["pages"] += 1
                pages = counter["pages"]
            if pages % 5 == 0:
                held = store.count("records")
                elapsed = max(time.monotonic() - t0, 1e-6)
                _log(f"  {pages:>4} pages  held {held:,}/{total:,} "
                     f"({held / total * 100:.1f}%)  {pages * bulk / elapsed:.0f} rec/s"
                     f"  {elapsed / 60:.0f}m elapsed")

    with futures.ThreadPoolExecutor(max_workers=shards) as pool:
        list(pool.map(run_shard, range(shards)))

    after = store.count("records")
    pct = after / total * 100
    _log(f"metadata done: {after:,} distinct (+{after - before:,} this run) "
         f"= {pct:.2f}% of TotalHits {total:,}")
    if pct < 99.5:
        _log("  under 99.5% — rerun, or add a pass with --sort stitle "
             "(doc_id dedupes, so passes accumulate)")
    return after


# --------------------------------------------------------------------------
# Thumbnails
# --------------------------------------------------------------------------

def _downscale(src, dest, px):
    """Resize a local file. Returns bytes written, or None if we can't.

    Preferred over refetching: a page already downloaded at 2000px contains
    everything a 400px thumbnail needs, so asking the server for it again is
    paying twice for the same page.
    """
    import shutil
    import subprocess
    dest.parent.mkdir(parents=True, exist_ok=True)
    if shutil.which("sips"):                        # macOS, no dependencies
        r = subprocess.run(["sips", "--resampleWidth", str(px),
                            str(src), "--out", str(dest)],
                           capture_output=True)
        if r.returncode == 0 and dest.exists():
            return dest.stat().st_size
    try:                                            # Pillow, if installed
        from PIL import Image
        with Image.open(src) as im:
            im.thumbnail((px, px * 4))
            im.convert("RGB").save(dest, "JPEG", quality=82)
        return dest.stat().st_size
    except Exception:
        return None


def harvest_thumbs(client, store, out_dir, where="", params=(), workers=4,
                   px=400, limit=None, all_pages=False, force=False):
    """One thumbnail per manuscript (or per page with all_pages).

    Derives from an already-downloaded copy of the same page when one exists,
    and only falls back to the network otherwise.
    """
    rows = store.select_records(where, params, limit)
    if not rows:
        _log("thumbs: no records match the filter")
        return 0, 0

    conn = store.connect()
    thumb_root = out_dir / "thumbs"
    jobs = []
    for rec in rows:
        q = ("SELECT seq, fl_pid, path FROM pages WHERE doc_id=? AND fl_pid IS NOT NULL "
             "ORDER BY seq")
        if not all_pages:
            q += " LIMIT 1"
        for p in conn.execute(q, (rec["doc_id"],)):
            jobs.append((rec, p["seq"], p["fl_pid"], p["path"]))

    if not jobs:
        _log("thumbs: no page inventory — run the `manifests` stage first")
        return 0, 0

    derived = [0]
    lock = threading.Lock()

    def work(job):
        rec, seq, fl_pid, local = job
        holder = _safe(rec["holder_en"] or rec["holder"], "unknown_holder")
        label = _safe(rec["shelfmark"] or rec["sys_num"] or rec["doc_id"], "item")
        dest = (thumb_root / holder /
                f"{label}__{rec['sys_num'] or rec['doc_id']}_{seq:04d}.jpg")
        if dest.exists() and dest.stat().st_size > 0 and not force:
            return
        if local:
            src = pathlib.Path(local)
            if src.exists() and src.stat().st_size > 0:
                if _downscale(src, dest, px):
                    with lock:
                        derived[0] += 1
                    return
        client.download(image_url(fl_pid, size=f"{px},"), dest)

    ok, err = _pool(client, store, jobs, work, workers, "thumbs")
    _log(f"  {derived[0]:,} derived from local files (no request), "
         f"{ok - derived[0]:,} fetched")
    return ok, err


# --------------------------------------------------------------------------
# PDF assembly
# --------------------------------------------------------------------------

def harvest_pdf(client, store, out_dir, where="", params=(), workers=2,
                size="2000,", limit=None, force=False, groups="A",
                scanned="any", full_groups="A", max_gb=None, order="doc_id",
                salvage=False):
    """One PDF per manuscript, filed under a folder named for its rights group.

    `groups` is which groups to build at all; `full_groups` is which of them
    get the page images. By default that is A alone: B and C get the cover page
    only, carrying the reason no images are included — the catalogue entry
    still exists so the corpus stays complete and auditable. Widening
    full_groups is a deliberate decision about the rights label in the
    catalogue, which the cover page always reproduces verbatim.
    """
    from . import pdfbuild

    rows = store.select_records(where, params, limit)
    if not rows:
        _log("pdf: no records match the filter")
        return 0, 0
    want = {g.strip().upper() for g in groups.split(",") if g.strip()}
    full = {g.strip().upper() for g in (full_groups or "").split(",") if g.strip()}

    # Detect name collisions up front so the suffix is only added where needed.
    names = {}
    for rec in rows:
        n = pdfbuild.safe_name(rec)
        names.setdefault(n, []).append(rec["doc_id"])
    collide = {d for n, ds in names.items() if len(ds) > 1 for d in ds}

    def keep(r):
        if pdfbuild.classify(r["rights"]) not in want:
            return False
        if scanned == "yes":
            return bool(r["is_digital"])
        if scanned == "no":
            return not r["is_digital"]
        return True

    # Skip by doc_id against the `pdfs` table, not by checking the file on
    # disk — a finished batch may already have been moved off to cold storage
    # (see scripts/run_pdf_bulk.sh), so the file's absence doesn't mean the
    # item still needs building.
    done = set() if force else store.done_pdfs()
    # Refused recently: asking again only spends the rate budget on answers
    # we already have (see the pdf_refused table).
    refused = set() if (force or salvage) else store.recent_refusals()
    # No scans on the library's server at all (no_nli_images): never queued.
    absent = store.no_nli_images()
    jobs = [r for r in rows if keep(r) and r["doc_id"] not in done
            and r["doc_id"] not in refused and r["doc_id"] not in absent]
    if absent:
        _log(f"pdf: leaving out {len(absent):,} items with no scans on the "
             "library's image server")
    if refused:
        _log(f"pdf: leaving out {len(refused):,} items the server refused "
             "in the last 7 days")

    if order == "file":
        # Closest to complete first: pages in the index minus pages already
        # sitting in the scratch dir. Used by --salvage to finish the most
        # manuscripts in the time there is.
        counts = dict(store.connect().execute(
            "SELECT doc_id, COUNT(*) n FROM pages WHERE fl_pid IS NOT NULL "
            "GROUP BY doc_id").fetchall())
        def _left(r):
            s = out_dir / ".pdf_tmp" / r["doc_id"]
            have = sum(1 for f in s.glob("*.jpg") if _is_jpeg(f)) if s.exists() else 0
            return counts.get(r["doc_id"], 0) - have
        jobs.sort(key=_left)
    elif order == "pages":
        # Biggest manuscripts first. Measured page distribution for group A:
        # 182,119 items hold 1-2 images (2.8% of the corpus) while 30,551 hold
        # 151+ (70.8%). In doc_id order the workers spend most of their time on
        # fragments, where a whole item's overhead is amortised over two images
        # and each image is itself slower (~2.5 s vs ~0.5 s for a codex page).
        counts = dict(store.connect().execute(
            "SELECT doc_id, COUNT(*) n FROM pages WHERE fl_pid IS NOT NULL "
            "GROUP BY doc_id").fetchall())
        jobs.sort(key=lambda r: counts.get(r["doc_id"], 0), reverse=True)

    by_folder = collections.Counter(
        pdfbuild.folder_key(r["rights"], r["is_digital"]) for r in jobs)
    _log(f"pdf: {len(jobs):,} of {len(rows):,} records "
         f"(groups {sorted(want)}, scanned={scanned})")
    _log(f"    with page images: {sorted(full & want) or 'none'} "
         f"at size {size}")
    for k in ("A", "B", "C", "N"):
        if by_folder[k]:
            _log(f"    {pdfbuild.FOLDER[k]:<22} {by_folder[k]:>8,}")

    budget_mb = float(max_gb) * 1024 if max_gb else None
    spent = {"mb": 0.0, "skipped": 0}
    budget_lock = threading.Lock()

    def _spend(nbytes):
        with budget_lock:
            spent["mb"] += nbytes / 1e6

    def work(rec):
        if budget_mb is not None:
            with budget_lock:
                if spent["mb"] >= budget_mb:
                    spent["skipped"] += 1
                    return
        # store.connect() is thread-local; a connection opened on the main
        # thread cannot be used here.
        conn = store.connect()
        group = pdfbuild.folder_key(rec["rights"], rec["is_digital"])
        holder = _safe(rec["holder_en"] or rec["holder"], "unknown_holder")
        dest = (out_dir / "pdf" / pdfbuild.FOLDER[group] / holder /
                pdfbuild.safe_name(rec, rec["doc_id"] in collide))
        # Whether an existing file may be reused depends on what it holds, so
        # the answer is deferred until we know how many images this item is
        # supposed to have. `record_pdf` is always given an explicit page
        # count too: its default counts every page of the manuscript, which
        # for a cover-only file claims images that are not in it.
        reuse = dest.exists() and dest.stat().st_size > 0 and not force

        man = conn.execute("SELECT page_count FROM manifests WHERE doc_id=?",
                           (rec["doc_id"],)).fetchone()
        page_count = (man["page_count"] if man else 0) or 0
        meta = {k: rec[k] for k in rec.keys() if k != "raw"}
        raw = fields.unpack_raw(rec["raw"]) or {}

        if group not in full:
            if reuse:
                store.record_pdf(rec["doc_id"], dest, group,
                                 dest.stat().st_size, 0)
                return
            n = pdfbuild.build(meta, [], dest, page_count, group,
                               pdfbuild.FOLDER_NOTE[group], raw=raw)
            store.record_pdf(rec["doc_id"], dest, group, n, 0)
            _spend(n)
            return

        pages = conn.execute(
            "SELECT seq, fl_pid, label, path, width FROM pages WHERE doc_id=? "
            "AND fl_pid IS NOT NULL ORDER BY seq", (rec["doc_id"],)).fetchall()
        if not pages:
            # No page index is not a finished manuscript. This used to write a
            # cover-only PDF and record it, and a row in `pdfs` means "never
            # build again": 7,680 photographed items ended up as covers whose
            # pages the server did serve once the manifests were fetched again.
            # Leave it unrecorded so it is built after the manifests stage.
            _log(f"  skipping {rec['doc_id']}: no page index — "
                 "run the manifests stage for it")
            return

        if reuse:
            if has_page_images(dest, len(pages)):
                store.record_pdf(rec["doc_id"], dest, group,
                                 dest.stat().st_size, len(pages))
                return
            _log(f"  rebuilding {rec['doc_id']}: {dest.stat().st_size / 1e6:.2f} MB "
                 f"on disk is too small for {len(pages):,} page images")

        # Reuse an already-downloaded page; fetch into a scratch dir otherwise.
        scratch = out_dir / ".pdf_tmp" / rec["doc_id"]
        local = []
        # Salvage mode: a page the server will not serve (404, 500, corrupt
        # TIFF master) becomes a notice page instead of sinking the whole
        # manuscript. An item that fails on its first pages with nothing
        # served at all is still a refusal of the item, and is given up.
        missing, got = [], 0
        for p in pages:
            if p["path"] and pathlib.Path(p["path"]).exists() \
                    and size_matches(p["path"], size):
                local.append(pathlib.Path(p["path"]))
                got += 1
                continue
            tmp = scratch / f"{p['seq']:04d}.jpg"
            # A cached file is reused only if it is really a JPEG: error text
            # saved under a .jpg name used to be picked up again every round.
            if not _is_jpeg(tmp):
                try:
                    download_page(client, p["fl_pid"], size, tmp, p["width"])
                except Permanent as e:
                    msg = str(e)
                    refusal = (_is_item_refusal(msg) or msg.startswith("HTTP 404")
                               or msg.startswith(NOT_AN_IMAGE))
                    if salvage and not (got == 0 and (
                            _is_item_refusal(msg) or len(missing) >= 2)):
                        missing.append((p["seq"], p["fl_pid"], msg))
                        local.append(pdfbuild.MissingPage(p["seq"], p["label"]))
                        continue
                    if refusal:
                        store.record_refusal(rec["doc_id"], e)
                    raise
            local.append(tmp)
            got += 1
        if salvage and got == 0:
            store.record_refusal(rec["doc_id"], "salvage: no page served")
            raise Permanent("salvage: no page served")
        n = pdfbuild.build(meta, local, dest, page_count, group, raw=raw)
        store.record_pdf(rec["doc_id"], dest, group, n, got)
        if salvage:
            store.record_missing_pages(rec["doc_id"], missing)
            if missing:
                _log(f"  salvaged {rec['doc_id']}: {got:,} pages, "
                     f"{len(missing):,} missing")
        _spend(n)
        # Cleared only once the pages are safely inside the finished PDF.
        # This used to be a `finally`, which meant any failure part-way — a
        # dropped network above all — deleted every page already fetched for
        # this manuscript. Ordered biggest-first that is the worst possible
        # thing to throw away: the items in flight hold thousands of images
        # each. Leaving the scratch dir behind is what makes a run resumable
        # mid-manuscript; a stale one is harmless and gets reused.
        if scratch.exists():
            for f in scratch.glob("*.jpg"):
                f.unlink()
            scratch.rmdir()

    if budget_mb:
        _log(f"    cap: {float(max_gb):g} GB of new output "
             f"({len(jobs):,} candidates in doc_id order)")
    res = _pool(client, store, jobs, work, workers, "pdf")
    if budget_mb:
        _log(f"pdf: wrote {spent['mb']/1024:.1f} GB; "
             f"{spent['skipped']:,} items left for a later run "
             f"(raise --max-gb and rerun to continue)")
    return res
