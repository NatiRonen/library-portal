"""The harvest stages: catalog -> inventory -> images."""

import concurrent.futures as cf
import json
import os
import re
import sys
import threading
import time

from . import config, placeholders
from .client import WithheldError


# ---------------------------------------------------------------------------
# helpers

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# "Books.....[243]" / "■ Cambridge, CUL" — the digitizing-status decoration the
# service adds to display names. It must never reach a path or an export.
_DECOR = re.compile(r"\.{3,}\[\d+\]\s*$")
_MARKS = re.compile(r"^[■□\s]+")


def clean_name(name):
    return _MARKS.sub("", _DECOR.sub("", (name or "").strip())).strip()


def safe(name, maxlen=90):
    """A filesystem-safe component. exFAT rejects the same set NTFS does, and
    trailing dots/spaces silently vanish on it, so strip those too."""
    s = _BAD.sub("_", clean_name(name))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return (s[:maxlen].strip(" .") or "_")


# os.listxattr / os.removexattr are Linux-only in CPython, so on macOS the
# xattr calls have to go through libc directly.
_XATTRS = (b"com.apple.provenance", b"com.apple.quarantine",
           b"com.apple.metadata:kMDItemWhereFroms")
try:
    import ctypes
    import ctypes.util
    _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    _removexattr = _libc.removexattr
    _removexattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    _removexattr.restype = ctypes.c_int
except Exception:                                             # noqa: BLE001
    _removexattr = None


def strip_xattrs(path):
    """macOS tags every newly created file with com.apple.provenance. exFAT has
    nowhere to put an xattr, so the kernel writes an AppleDouble "._name"
    sidecar next to it — doubling the file count on the external drive for no
    content. Drop the xattr, then the sidecar.

    Best-effort by design: never let a cosmetic cleanup fail a download.
    """
    if _removexattr is not None:
        enc = os.fsencode(path)
        for name in _XATTRS:
            try:
                _removexattr(enc, name, 0)
            except Exception:                                 # noqa: BLE001
                pass
    sidecar = os.path.join(os.path.dirname(path), "._" + os.path.basename(path))
    try:
        os.remove(sidecar)
    except OSError:
        pass


def makedirs_clean(d):
    """makedirs, stripping xattrs from every directory it actually creates.

    Directories get the provenance xattr just like files, so on exFAT each new
    folder leaves its own "._<name>" sidecar. Only the leaf was cleaned before,
    which left one sidecar per intermediate level.
    """
    if os.path.isdir(d):
        return
    missing = []
    cur = d
    while cur and not os.path.isdir(cur):
        missing.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    os.makedirs(d, exist_ok=True)
    for created in missing:
        try:
            strip_xattrs(created)
        except Exception:                                     # noqa: BLE001
            pass


def atomic_write(path, data):
    makedirs_clean(os.path.dirname(path))
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        strip_xattrs(path)
    except Exception:                                         # noqa: BLE001
        pass


class Progress:
    def __init__(self, total, label, every=2.0):
        self.total, self.label, self.every = total, label, every
        self.n = 0
        self.bytes = 0
        self.t0 = time.time()
        self._last = 0.0
        self._lock = threading.Lock()

    def tick(self, nbytes=0, extra=""):
        with self._lock:
            self.n += 1
            self.bytes += nbytes
            now = time.time()
            if now - self._last < self.every and self.n < self.total:
                return
            self._last = now
            el = now - self.t0
            rate = self.n / el if el else 0
            eta = (self.total - self.n) / rate if rate else 0
            gb = self.bytes / 1e9
            sys.stderr.write(
                f"\r{self.label}: {self.n:,}/{self.total:,} "
                f"({100*self.n/max(self.total,1):5.1f}%) "
                f"{rate:5.2f}/s  {gb:7.2f} GB  ETA {eta/3600:6.1f}h  {extra}   ")
            sys.stderr.flush()

    def done(self):
        sys.stderr.write("\n")


# ---------------------------------------------------------------------------
# stage 1: the catalogue tree

def harvest_catalog(client, store, site, verbose=False):
    st = client.site["site_type"]

    libs = client.call("GetLibraries", {
        "siteType": st, "displayDigitizingStatus": True, "monthYearFilter": ""})
    rows = []
    for x in libs:
        name = x["key"]
        m = re.search(r"\.\.\.\.\.\[(\d+)\]", name)
        digitized = int(m.group(1)) if m else None
        name = clean_name(name)
        rows.append({"lib_id": str(x["value"]), "name": name,
                     "is_title": int(bool(x.get("isTitle"))),
                     "digitized": digitized})
    store.put_libraries(site, rows)
    libs = [r for r in rows if not r["is_title"]]
    print(f"libraries: {len(libs)}  digitized items advertised: "
          f"{sum(r['digitized'] or 0 for r in libs):,}")

    total_sm = 0
    for i, lib in enumerate(libs, 1):
        lib_id, lib_name = lib["lib_id"], lib["name"]
        try:
            cols = client.call("GetCollectionByLibary", {
                "siteType": st, "libaryValue": lib_id,
                "displayDigitizingStatus": False, "ignoreCatalogs": False,
                "monthYearFilter": ""}) or []
        except Exception as exc:                              # noqa: BLE001
            print(f"  [{i}/{len(libs)}] {lib_name}: collections failed: {exc}")
            continue
        store.put_collections(site, lib_id, cols)

        n_lib = 0
        for col in cols:
            coll_id, coll_name = str(col["value"]), clean_name(col["key"])
            sms = _shelfmarks_of_collection(client, store, site, st,
                                            lib_id, lib_name, coll_id, coll_name)
            n_lib += sms
        total_sm += n_lib
        print(f"  [{i:>2}/{len(libs)}] {lib_name:<52} {len(cols):>3} coll "
              f"{n_lib:>8,} shelfmarks   (running total {total_sm:,})")

    store.set_state(f"catalog_done:{site}", time.time())
    return total_sm


def _shelfmarks_of_collection(client, store, site, st, lib_id, lib_name,
                              coll_id, coll_name):
    """Collections whose id is negative are UI-side range splits: they hold no
    shelfmarks directly and have to be walked one volume at a time."""
    rows = client.call("GetShelfmarksByCollection", {
        "siteType": st, "collectionId": coll_id, "currFrame": "1",
        "displayDigitizingStatus": False, "monthYearFilter": ""}) or []
    if rows:
        store.put_shelfmarks(site, [
            {"inventory": str(r["Value"]), "text": r["Text"],
             "lib_id": lib_id, "lib_name": lib_name,
             "coll_id": coll_id, "coll_name": coll_name, "vol_id": None,
             "is_microfilm": r.get("IsMicrofilm"), "has_join": r.get("ShowJoin")}
            for r in rows])
        return len(rows)

    vols = client.call("GetVolumeByCollection", {
        "siteType": st, "collectionValue": coll_id,
        "displayDigitizingStatus": False, "monthYearFilter": ""}) or []
    store.put_volumes(site, coll_id, vols)
    n = 0
    for v in vols:
        vid = str(v["value"])
        vrows = client.call("GetShelfmarksByVolume", {
            "siteType": st, "volumeId": vid,
            "displayDigitizingStatus": False, "monthYearFilter": ""}) or []
        if vrows:
            store.put_shelfmarks(site, [
                {"inventory": str(r["Value"]), "text": r["Text"],
                 "lib_id": lib_id, "lib_name": lib_name,
                 "coll_id": coll_id, "coll_name": coll_name, "vol_id": vid,
                 "is_microfilm": r.get("IsMicrofilm"),
                 "has_join": r.get("ShowJoin")} for r in vrows])
            n += len(vrows)
    return n


# ---------------------------------------------------------------------------
# stage 2: FGP numbers (the image inventory) per shelfmark

def harvest_inventory(client, store, site, workers=config.DEFAULT_WORKERS,
                      limit=None, with_alma=True):
    todo = store.pending_shelfmarks(site, limit)
    if not todo:
        print("inventory: nothing pending")
        return 0
    prog = Progress(len(todo), "inventory")
    n_img = 0
    lock = threading.Lock()

    def one(inv):
        nonlocal n_img
        try:
            raw = client.call("MobileGetFgpsByInventoryId", {"inventoryId": inv})
            fgps = [f for f in (raw or "").split(";") if f.strip()]
            alma = full = None
            if with_alma:
                # retries=1: these are nice-to-haves, and on a site where
                # the method 500s for every row the backoff ladder would cost
                # ~15 s per shelfmark for nothing.
                try:
                    alma = client.call("GetAlmaIdByInventoryId",
                                       {"invId": inv}, retries=1)
                except Exception:                              # noqa: BLE001
                    pass
                try:
                    full = client.call("GetTextualShelfmarkByInventory",
                                       {"InventoryId": inv}, retries=1)
                except Exception:                              # noqa: BLE001
                    pass
            if fgps:
                store.put_images(site, inv, fgps)
            store.set_shelfmark_fgps(site, inv, "ok", len(fgps), alma, full)
            with lock:
                n_img += len(fgps)
        except Exception as exc:                               # noqa: BLE001
            store.set_shelfmark_fgps(site, inv, f"error:{exc}"[:200])
        prog.tick(extra=f"{n_img:,} images")

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    prog.done()
    return n_img


# ---------------------------------------------------------------------------
# stage 3: images

def image_path(root, row):
    """images/<library>/<collection>/<shelfmark>/<fgp>.jpg"""
    return os.path.join(
        root,
        safe(row["lib_name"] or "unknown", 60),
        safe(row["coll_name"] or "unknown", 60),
        safe(row["text"] or row["inventory"], 80),
        f"{row['fgp']}.jpg")


def harvest_images(client, store, site, out, workers=config.DEFAULT_WORKERS,
                   limit=None, max_gb=None, order="inventory", verbose=False):
    conn = store.conn()
    q = ("SELECT i.fgp, i.inventory, i.seq, s.text, s.lib_name, s.coll_name "
         "FROM images i JOIN shelfmarks s "
         "  ON s.site=i.site AND s.inventory=i.inventory "
         "WHERE i.site=? AND (i.status IS NULL OR i.status LIKE 'error%') "
         f"ORDER BY {order}, i.seq")
    if limit:
        q += f" LIMIT {int(limit)}"
    todo = conn.execute(q, (site,)).fetchall()
    if not todo:
        print("images: nothing pending")
        return 0

    root = os.path.join(out, "images", site)
    prog = Progress(len(todo), "images")
    budget = (max_gb or 0) * 1e9
    written = 0
    stop = threading.Event()
    lock = threading.Lock()

    def one(row):
        nonlocal written
        if stop.is_set():
            return
        path = image_path(root, row)
        rel = os.path.relpath(path, root)
        # Disk is the source of truth: a file already there is done, whatever
        # the database thinks.
        if os.path.exists(path):
            sz = os.path.getsize(path)
            card = placeholders.classify_file(path) if sz > 0 else None
            if card and card[0] == "missing":
                store.mark_image(site, row["fgp"],
                                 placeholders.status_for(card), rel, sz)
                prog.tick(0)
                return
            if sz > 0 and not card:
                store.mark_image(site, row["fgp"], "ok", rel, sz, time.time())
                prog.tick(0)
                return
            # A transient error card: fetch again over it.
        try:
            # Two ways to get a download handle, and the cheap one is 5x
            # cheaper: measured over 12 items, MobileGetImageGuid 0.23s
            # against GetImgUrlByFGP 1.20s — and the download itself is only
            # 0.47s, so the slow call was 2.4x the cost of the actual image.
            # They return byte-identical files (verified by sha256).
            #
            # MobileGetImageGuid does not work for the Nachum site's "Y…"
            # numbers, where it answers {guid: null, notDisplayReason: 1}, so
            # GetImgUrlByFGP stays as the fallback rather than being dropped.
            url = None
            try:
                g = client.call("MobileGetImageGuid",
                                {"fgpNumber": row["fgp"]}, retries=2)
                if g and g.get("guid") and not g.get("notDisplayReason"):
                    url = client.image_url(g["guid"])
            except Exception:                                  # noqa: BLE001
                url = None
            if not url:
                url = client.call("GetImgUrlByFGP", {"fgpNumber": row["fgp"]})
            if not url or not str(url).startswith("http"):
                store.mark_image(site, row["fgp"], "skip:no-url")
                prog.tick(0)
                return
            data, _ = client.download(url)
            # The server answers a page it has no photograph of with a card
            # saying so. Kept on disk, so the reason can be seen, but never
            # marked "ok" — see placeholders.py.
            card = placeholders.classify(data)
            atomic_write(path, data)
            store.mark_image(site, row["fgp"],
                             placeholders.status_for(card) if card else "ok",
                             rel, len(data), time.time())
            with lock:
                written += len(data)
                if budget and written >= budget:
                    stop.set()
            prog.tick(len(data))
        except WithheldError:
            store.mark_image(site, row["fgp"], "skip:withheld")
            prog.tick(0)
        except Exception as exc:                               # noqa: BLE001
            store.mark_image(site, row["fgp"], f"error:{exc}"[:200])
            prog.tick(0)

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    prog.done()
    if stop.is_set():
        print(f"stopped at the --max-gb budget ({written/1e9:.2f} GB written)")
    return written


# ---------------------------------------------------------------------------
# stage 4: catalogue metadata (and the files the tabs point at)

def harvest_meta(client, store, site, uit, workers=config.DEFAULT_WORKERS,
                 limit=None, rate=config.DEFAULT_RATE):
    """Catalogue records, identifications, bibliography, scans, transcriptions.

    Each worker gets its **own** MetaSession. The selection that these pages
    render from is ASP.NET session state, so threads sharing a cookie jar would
    overwrite each other's basket and file one item's catalogue record under
    another's shelfmark.
    """
    from . import meta as metamod

    todo = store.pending_meta(site, limit)
    if not todo:
        print("metadata: nothing pending")
        return 0
    prog = Progress(len(todo), "metadata")
    local = threading.local()
    counts = {"ok": 0, "err": 0, "files": 0}
    lock = threading.Lock()
    breaker = metamod.TabBreaker()

    def session():
        s = getattr(local, "s", None)
        if s is None:
            s = metamod.MetaSession(uit, site=site, rate=rate / max(workers, 1))
            local.s = s
        return s

    def one(row):
        inv, fgp = row["inventory"], row["fgp"]
        try:
            data, files = session().harvest(
                fgp, breaker=breaker, inventory=inv,
                sm_text=row["text"], sm_name=row["full_sm"])
            store.put_meta(site, inv, fgp, data.get("status", "ok"),
                           metamod.pack(data), time.time())
            n = 0
            for kind, guids in files.items():
                store.put_files(site, inv, kind, guids)
                n += len(guids)
            with lock:
                counts["ok"] += 1
                counts["files"] += n
        except Exception as exc:                               # noqa: BLE001
            store.put_meta(site, inv, fgp, f"error:{exc}"[:200], None,
                           time.time())
            with lock:
                counts["err"] += 1
        prog.tick(extra=f"{counts['ok']:,} ok  {counts['files']:,} files "
                        f"{counts['err']:,} err")

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    prog.done()
    if breaker.disabled():
        print("tabs dropped for this site (kept failing): "
              + ", ".join(breaker.disabled()))
    return counts["ok"]


def file_path(root, row):
    ext = {"transcription": ".pdf", "catalog": ".jpg"}.get(row["kind"], ".bin")
    return os.path.join(
        root,
        safe(row["lib_name"] or "unknown", 60),
        safe(row["coll_name"] or "unknown", 60),
        safe(row["text"] or row["inventory"], 80),
        f"{row['kind']}_{row['seq']:02d}{ext}")


def harvest_files(client, store, site, out, workers=config.DEFAULT_WORKERS,
                  limit=None):
    """Download the transcription / scanned-catalogue PDFs the tabs linked."""
    todo = store.pending_files(site, limit)
    if not todo:
        print("files: nothing pending")
        return 0
    root = os.path.join(out, "files", site)
    prog = Progress(len(todo), "files")
    written = 0
    lock = threading.Lock()

    def one(row):
        nonlocal written
        path = file_path(root, row)
        rel = os.path.relpath(path, root)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            store.mark_file(site, row["inventory"], row["kind"], row["seq"],
                            "ok", rel, os.path.getsize(path), time.time())
            prog.tick(0)
            return
        try:
            ident = row["guid"]
            if row["kind"] == "catalog":
                # For scans the stored id is a SigId; the guid is minted now.
                ident = client.call("GetScanGuid", {"sigId": ident}, retries=2)
                if not ident:
                    store.mark_file(site, row["inventory"], row["kind"],
                                    row["seq"], "skip:no-guid")
                    prog.tick(0)
                    return
            # funcType matters here in a way it does not for page images: a
            # scan fetched as Catalog came back 2816x687 / 497 KB against
            # 1225x539 / 73 KB for every other funcType.
            url = (f"https://{client.host}/FunctionPages/filebyid.aspx"
                   f"?id={ident}&funcType={row['kind'].capitalize()}"
                   f"&mainSiteType={client.site['main_site_type']}")
            data, _ = client.download(url, timeout=config.DEFAULT_TIMEOUT)
            atomic_write(path, data)
            store.mark_file(site, row["inventory"], row["kind"], row["seq"],
                            "ok", rel, len(data), time.time())
            with lock:
                written += len(data)
            prog.tick(len(data))
        except WithheldError:
            store.mark_file(site, row["inventory"], row["kind"], row["seq"],
                            "skip:withheld")
            prog.tick(0)
        except Exception as exc:                               # noqa: BLE001
            store.mark_file(site, row["inventory"], row["kind"], row["seq"],
                            f"error:{exc}"[:200])
            prog.tick(0)

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    prog.done()
    return written


# ---------------------------------------------------------------------------
# stage 6: the site's own image labels (needed to rename files)

def harvest_labels(client, store, site, uit, workers=config.DEFAULT_WORKERS,
                   limit=None, rate=config.DEFAULT_RATE):
    """Fetch `ImgLabel` for every image.

    The label is the caption the site prints under the image:

        CUL: T-S NS 237.78 Fragment 1r, FGP No. C385344

    It is the only source for two things that exist nowhere else in the
    harvested data — the library's *short* code (`CUL`, not the catalogue's
    `Cambridge, CUL`) and the leaf/side designation (`Fragment 1r`). Deriving
    the latter from the image sequence looks safe until you notice 5,082
    Genizah items have an odd number of images, where recto/verso pairing
    cannot hold.

    Comes from GetImagesListData, which needs a committed selection, so this
    reuses MetaSession — and therefore one session per worker thread.
    """
    from . import meta as metamod

    todo = store.pending_labels(site, limit)
    if not todo:
        print("labels: nothing pending")
        return 0
    prog = Progress(len(todo), "labels")
    local = threading.local()
    counts = {"labels": 0, "err": 0}
    lock = threading.Lock()

    def session():
        s = getattr(local, "s", None)
        if s is None:
            s = metamod.MetaSession(uit, site=site, rate=rate / max(workers, 1))
            local.s = s
        return s

    def one(row):
        try:
            s = session()
            if not s.select(row["fgp"]):
                raise RuntimeError("select failed")
            s.tab("images")
            data = s.client.call("GetImagesListData", {"currFrame": "1"},
                                 retries=2) or []
            pairs = [(d.get("FgpNumber"), d.get("ImgLabel")) for d in data
                     if d.get("FgpNumber") and d.get("ImgLabel")]
            if pairs:
                store.put_labels(site, pairs)
            with lock:
                counts["labels"] += len(pairs)
        except Exception:                                      # noqa: BLE001
            with lock:
                counts["err"] += 1
        prog.tick(extra=f"{counts['labels']:,} labels  {counts['err']:,} err")

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    prog.done()
    return counts["labels"]
