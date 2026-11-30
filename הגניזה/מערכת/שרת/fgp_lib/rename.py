"""Rename downloaded images to the names Friedberg itself prints.

The target is the site's own `ImgLabel` with two characters swapped:

    CUL: T-S NS 237.78 Fragment 1r, FGP No. C385344
    ->  CUL T-S NS 237.78 Fragment 1r, FGP No. C385344.jpg

`/` becomes `.` and `:` becomes a space. Those are not cosmetic: 16,080
Genizah shelfmarks contain a slash (`200/A`, `Fr. 27/26`) and 26,879 contain a
colon (`3 (Current: 45/A)`), and a slash cannot appear in a filename at all.

Everything is reversible: every run writes a full old->new mapping before it
touches anything, and `undo` replays it backwards.
"""

import csv
import os
import re
import unicodedata

# Collapsing runs of whitespace matters because ": " becomes "  " otherwise.
_WS = re.compile(r"\s+")
_BAD = re.compile(r'[<>"\\|?*\x00-\x1f]')


def label_to_filename(label, include_library=True, ext=".jpg"):
    """Apply the agreed conversions to one label."""
    s = label or ""
    if not include_library:
        # Drop the leading "<LIB>: " only — later colons belong to the
        # shelfmark itself and must survive as spaces.
        s = re.sub(r"^[^:]{1,40}:\s*", "", s, count=1)
    s = s.replace("/", ".").replace(":", " ")
    s = _BAD.sub("_", s)
    s = _WS.sub(" ", s).strip().strip(".")
    return (s or "unnamed") + ext


def compose_name(lib_short, shelfmark, fgp, include_library=True, ext=".jpg"):
    """Build the filename from catalogue components rather than from the site's
    own caption.

    The caption carries a leaf/side designation ("Fragment 1r") that exists
    nowhere in the harvested data and cannot be inferred: Friedberg's numbering
    reflects how the material is physically arranged, so an item's first
    photograph may be "Fragment 4r", three consecutive shots may be three
    different rectos, and the order can be mixed outright. Guessing it from the
    image sequence measured 86% correct — around 100,000 files described as the
    wrong leaf.

    Dropping that component leaves three parts that are all certain, and the
    FGP number keeps every name unique (verified: 738,868 distinct names for
    738,868 files).
    """
    parts = []
    if include_library and lib_short:
        parts.append(f"{lib_short}: ")
    name = f"{''.join(parts)}{shelfmark or ''}, FGP No. {fgp}"
    name = name.replace("/", ".").replace(":", " ")
    name = _BAD.sub("_", name)
    name = _WS.sub(" ", name).strip().strip(".")
    return (name or fgp) + ext


def library_codes(store, site):
    """lib_name -> the short code Friedberg prints, learned from harvested
    labels. One stable value per library (verified: no library has two)."""
    out = {}
    # Read from every label, not only those provably fetched from the site: a
    # derived label's prefix was itself copied from a fetched one, so the code
    # is authoritative either way — and restricting to label_src='fgp' cut the
    # coverage from 62 libraries to 30.
    q = ("SELECT s.lib_name lib, i.label FROM images i "
         "JOIN shelfmarks s ON s.site=i.site AND s.inventory=i.inventory "
         "WHERE i.site=? AND i.label IS NOT NULL")
    for r in store.conn().execute(q, (site,)):
        m = re.match(r"^(.*?):\s", r["label"] or "")
        if m:
            out.setdefault(r["lib"], m.group(1))
    return out


def plan_composed(store, site, root, include_library=True,
                  with_collection=False, lib_override=None):
    """The rename list, built from catalogue components.

    `with_collection` prefixes the shelfmark with its collection. The Genizah
    side does not need it — a shelfmark like `T-S NS 237.78` is unique on its
    own — but the Nachum collection numbers its items 1, 2, 3 separately per
    collection, so "Nahum 1" names both a book and a fragment. Friedberg's own
    label has the same ambiguity; the folder disambiguates, a loose file does
    not.
    """
    codes = library_codes(store, site)
    rows, problems, seen = [], [], {}
    q = ("SELECT i.fgp, i.path, s.lib_name, s.text, s.coll_name FROM images i "
         "JOIN shelfmarks s ON s.site=i.site AND s.inventory=i.inventory "
         "WHERE i.site=? AND i.status='ok' AND i.path IS NOT NULL")
    for r in store.conn().execute(q, (site,)):
        lib = lib_override or codes.get(r["lib_name"])
        if include_library and not lib:
            problems.append((r["fgp"], f"no short code for {r['lib_name']}"))
            continue
        sm = r["text"] or ""
        if with_collection and r["coll_name"]:
            sm = f"{r['coll_name']} {sm}".strip()
        old = os.path.join(root, r["path"])
        new = os.path.join(os.path.dirname(old),
                           compose_name(lib, sm, r["fgp"], include_library))
        if new in seen:
            problems.append((r["fgp"], f"collides with {seen[new]}"))
            continue
        seen[new] = r["fgp"]
        if os.path.normpath(old) != os.path.normpath(new):
            rows.append((old, new, r["fgp"]))
    return rows, problems


def plan(store, site, root, include_library=True):
    """Build the rename list. Returns (rows, problems).

    rows: (old_abs, new_abs, fgp)
    """
    rows, problems, seen = [], [], {}
    q = ("SELECT fgp, path, label FROM images "
         "WHERE site=? AND status='ok' AND path IS NOT NULL")
    for r in store.conn().execute(q, (site,)):
        if not r["label"]:
            problems.append((r["fgp"], "no label harvested yet"))
            continue
        old = os.path.join(root, r["path"])
        new_name = label_to_filename(r["label"], include_library)
        new = os.path.join(os.path.dirname(old), new_name)
        if new in seen:
            problems.append((r["fgp"], f"name collides with {seen[new]}"))
            continue
        seen[new] = r["fgp"]
        if os.path.normpath(old) != os.path.normpath(new):
            rows.append((old, new, r["fgp"]))
    return rows, problems


def write_map(rows, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["fgp", "old", "new"])
        for old, new, fgp in rows:
            w.writerow([fgp, old, new])


def apply(rows, store=None, site=None, root=None, verbose=True,
          batch=2000, every=20000):
    """Rename, and keep the database's `path` column in step.

    `path` stays *relative to the images root*, the way every other stage
    stores it — writing an absolute path here would break the portal and the
    disk-is-source-of-truth resume on any other machine.

    The database is written in batches, not once at the end: a full pass over
    the corpus runs for hours, and an earlier run that was killed partway had
    renamed 156,227 files while committing none of them. A file already sitting
    under its new name is therefore still queued for a database update, so a
    resume repairs whatever a lost run left behind.
    """
    done = skipped = failed = 0
    updates = []

    def flush():
        if not (store and site and updates):
            updates.clear()
            return
        with store.conn() as c:
            for new, fgp in updates:
                rel = os.path.relpath(new, root) if root else new
                c.execute("UPDATE images SET path=? WHERE site=? AND fgp=?",
                          (rel, site, fgp))
        updates.clear()

    for i, (old, new, fgp) in enumerate(rows, 1):
        if not os.path.exists(old):
            if os.path.exists(new):
                # Renamed by an earlier run: disk is the source of truth, but
                # the database may not know yet — queue it either way.
                skipped += 1
                updates.append((new, fgp))
            else:
                failed += 1
        elif os.path.exists(new):
            skipped += 1
            updates.append((new, fgp))
        else:
            try:
                os.rename(old, new)
                done += 1
                updates.append((new, fgp))
            except OSError as exc:
                failed += 1
                if verbose:
                    print(f"  failed: {old} -> {new}: {exc}", flush=True)
        if len(updates) >= batch:
            flush()
        if verbose and every and i % every == 0:
            print(f"  {i:,}/{len(rows):,} · שונו {done:,} · דולגו {skipped:,}"
                  f" · נכשלו {failed:,}", flush=True)
    flush()
    return done, skipped, failed


def undo(map_path, verbose=True):
    n = 0
    with open(map_path, newline="") as f:
        for row in reversed(list(csv.DictReader(f))):
            if os.path.exists(row["new"]) and not os.path.exists(row["old"]):
                try:
                    os.rename(row["new"], row["old"])
                    n += 1
                except OSError as exc:
                    if verbose:
                        print(f"  failed: {exc}")
    return n
