#!/usr/bin/env python3
"""Harvester for the Friedberg Genizah Project (Cairo Genizah) and the
Nachum Library sites. Standard library only.

    ./fgp.py catalog                  # the library/collection/shelfmark tree
    ./fgp.py inventory                # FGP image numbers per shelfmark
    ./fgp.py images -o /Volumes/...   # the page images
    ./fgp.py stats
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fgp_lib import config, db, harvest          # noqa: E402
from fgp_lib.client import Client                # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
UIT_FILE = os.path.join(HERE, ".uit")


def load_uit(arg):
    if arg:
        with open(UIT_FILE, "w") as f:
            f.write(arg.strip())
        os.chmod(UIT_FILE, 0o600)
        return arg.strip()
    if os.path.exists(UIT_FILE):
        return open(UIT_FILE).read().strip()
    return os.environ.get("FGP_UIT")


def make(args):
    uit = load_uit(getattr(args, "uit", None))
    store = db.Store(args.db or os.path.join(args.out, "fgp.sqlite"))
    client = Client(site=args.site, uit=uit, rate=args.rate,
                    retries=args.retries, verbose=args.verbose)
    client.authenticate()
    if not client.authenticated:
        print("WARNING: no .ASPXAUTH cookie — images will come back as the "
              "terms-of-use page. Pass a fresh --uit.", file=sys.stderr)
    return client, store


def cmd_catalog(args):
    client, store = make(args)
    n = harvest.harvest_catalog(client, store, args.site, args.verbose)
    print(f"\ncatalog: {n:,} shelfmarks")


def cmd_inventory(args):
    client, store = make(args)
    n = harvest.harvest_inventory(client, store, args.site,
                                  workers=args.workers, limit=args.limit)
    print(f"inventory: {n:,} images listed")


def cmd_images(args):
    client, store = make(args)
    w = harvest.harvest_images(client, store, args.site, args.out,
                               workers=args.workers, limit=args.limit,
                               max_gb=args.max_gb, order=args.order,
                               verbose=args.verbose)
    print(f"images: {w/1e9:.2f} GB written this run")


def cmd_meta(args):
    client, store = make(args)
    uit = load_uit(getattr(args, "uit", None))
    n = harvest.harvest_meta(client, store, args.site, uit,
                             workers=args.workers, limit=args.limit,
                             rate=args.rate)
    print(f"metadata: {n:,} items")


def cmd_files(args):
    client, store = make(args)
    w = harvest.harvest_files(client, store, args.site, args.out,
                              workers=args.workers, limit=args.limit)
    print(f"files: {w/1e6:.1f} MB written this run")


def cmd_search_index(args):
    from fgp_lib import serve as srv
    store = db.Store(args.db or os.path.join(args.out, "fgp.sqlite"))
    srv.build_index(store, args.out, site=None)


def cmd_serve(args):
    from fgp_lib import serve as srv
    path = args.db or os.path.join(args.out, "fgp.sqlite")
    if args.readonly:
        # The launchers serve read-only, and the schema is applied only when a
        # database is opened for writing — so an index added to the code would
        # never reach an archive that is only ever served. Without
        # ix_img_inv_status the portal's "only photographed" filter does not
        # return inside 30 seconds. Apply the schema through one brief writable
        # connection first: it is IF NOT EXISTS throughout, so on an up-to-date
        # file it does nothing, and a read-only disc or a held write lock just
        # means it is skipped.
        try:
            import sqlite3
            c = sqlite3.connect(path, timeout=5)
            c.executescript(db.SCHEMA)
            c.commit()
            c.close()
        except Exception:                                     # noqa: BLE001
            pass
    store = db.Store(path, readonly=args.readonly)
    srv.serve(store, args.out, os.path.join(HERE, "viewer"),
              port=args.port, host=args.host, user=args.user,
              password=args.password, token=args.token)


def cmd_labels(args):
    client, store = make(args)
    uit = load_uit(getattr(args, "uit", None))
    n = harvest.harvest_labels(client, store, args.site, uit,
                               workers=args.workers, limit=args.limit,
                               rate=args.rate)
    print(f"labels: {n:,} images labelled")


def cmd_rename(args):
    from fgp_lib import rename as rn
    store = db.Store(args.db or os.path.join(args.out, "fgp.sqlite"))
    root = args.root or os.path.join(args.out, "images", args.site)
    planner = rn.plan if args.from_label else rn.plan_composed
    if args.from_label:
        rows, problems = rn.plan(store, args.site, root,
                                 include_library=not args.no_library)
    else:
        rows, problems = rn.plan_composed(
            store, args.site, root, include_library=not args.no_library,
            with_collection=args.with_collection, lib_override=args.lib)
    print(f"root: {root}")
    print(f"שינויי שם מתוכננים: {len(rows):,}")
    if problems:
        print(f"בעיות: {len(problems):,}  (לדוגמה: {problems[:2]})")
    for old, new, _ in rows[:8]:
        print(f"  {os.path.basename(old)}\n   -> {os.path.basename(new)}")
    if not args.go:
        print("\n(תצוגה מקדימה בלבד — הוסף --go כדי לבצע)")
        return
    mp = args.map or os.path.join(HERE, "logs",
                                  f"rename_{args.site}_{int(time.time())}.csv")
    rn.write_map(rows, mp)
    print(f"מיפוי נשמר: {mp}")
    # Only touch the database when renaming the copy the portal actually
    # serves. Renaming a second drive and updating `path` anyway would point
    # the portal at names that exist on one disk and not the other.
    canonical = os.path.normpath(root) == os.path.normpath(
        os.path.join(args.out, "images", args.site))
    if args.no_db or not canonical:
        print("(לא מעדכן את בסיס הנתונים — זה לא הכונן שהפורטל מגיש)")
        done, skipped, failed = rn.apply(rows, None, None, root)
    else:
        done, skipped, failed = rn.apply(rows, store, args.site, root)
    print(f"שונו {done:,} · דולגו {skipped:,} · נכשלו {failed:,}")


def cmd_rename_undo(args):
    from fgp_lib import rename as rn
    n = rn.undo(args.map)
    print(f"הוחזרו {n:,} שמות")


def cmd_stats(args):
    store = db.Store(args.db or os.path.join(args.out, "fgp.sqlite"))
    c = store.counts(args.site)
    print(f"site: {args.site}")
    for k in ("libraries", "collections", "volumes", "shelfmarks",
              "shelfmarks_listed", "images", "images_ok", "images_skip",
              "images_err", "meta_ok", "meta_err", "files", "files_ok"):
        print(f"  {k:<18} {c[k]:>12,}")
    print(f"  {'bytes':<18} {c['bytes']/1e9:>12,.2f} GB")
    if c["images_ok"]:
        per = c["bytes"] / c["images_ok"]
        rem = c["images"] - c["images_ok"] - c["images_skip"]
        print(f"  {'MB/image':<18} {per/1e6:>12.2f}")
        print(f"  {'projected total':<18} {(c['bytes']+rem*per)/1e12:>12.2f} TB")


def cmd_export(args):
    store = db.Store(args.db or os.path.join(args.out, "fgp.sqlite"))
    rows = store.conn().execute(
        "SELECT s.*, (SELECT COUNT(*) FROM images i WHERE i.site=s.site AND "
        " i.inventory=s.inventory AND i.status='ok') AS images_fetched "
        "FROM shelfmarks s WHERE s.site=?", (args.site,))
    path = os.path.join(args.out, f"catalog_{args.site}.jsonl")
    n = 0
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(dict(r), ensure_ascii=False) + "\n")
            n += 1
    print(f"wrote {n:,} rows to {path}")


def main():
    # Shared options live on a parent parser so they are accepted both before
    # and after the subcommand name.
    # Every shared option defaults to SUPPRESS so that the copy attached to
    # each subparser cannot clobber a value the main parser already read —
    # argparse applies subparser defaults last, which silently reset --site.
    DEFAULTS = {"site": "genizah", "out": os.path.join(HERE, "data"),
                "db": None, "uit": None, "rate": config.DEFAULT_RATE,
                "workers": config.DEFAULT_WORKERS,
                "retries": config.DEFAULT_RETRIES, "limit": None,
                "verbose": False}
    S = argparse.SUPPRESS
    common = argparse.ArgumentParser(add_help=False, argument_default=S)
    common.add_argument("--site", choices=sorted(config.SITES), default=S)
    common.add_argument("-o", "--out", default=S)
    common.add_argument("--db", default=S)
    common.add_argument("--uit", default=S,
                        help="auth token from the site URL; cached in .uit")
    common.add_argument("--rate", type=float, default=S)
    common.add_argument("--workers", type=int, default=S)
    common.add_argument("--retries", type=int, default=S)
    common.add_argument("--limit", type=int, default=S)
    common.add_argument("-v", "--verbose", action="store_true", default=S)

    p = argparse.ArgumentParser(
        description=__doc__, parents=[common],
        formatter_class=argparse.RawDescriptionHelpFormatter)

    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("catalog", parents=[common]).set_defaults(func=cmd_catalog)
    sub.add_parser("inventory", parents=[common]).set_defaults(func=cmd_inventory)
    pi = sub.add_parser("images", parents=[common])
    pi.add_argument("--max-gb", type=float, default=None)
    pi.add_argument("--order", default="i.inventory",
                    help="SQL order for the work queue")
    pi.set_defaults(func=cmd_images)
    sub.add_parser("meta", parents=[common]).set_defaults(func=cmd_meta)
    sub.add_parser("labels", parents=[common]).set_defaults(func=cmd_labels)
    pr = sub.add_parser("rename", parents=[common])
    pr.add_argument("--root", help="images root (defaults to <out>/images/<site>)")
    pr.add_argument("--no-library", action="store_true",
                    help="drop the leading library code from the name")
    pr.add_argument("--map", help="where to write the old->new mapping")
    pr.add_argument("--go", action="store_true", help="actually rename")
    pr.add_argument("--with-collection", action="store_true",
                    help="prefix the shelfmark with its collection")
    pr.add_argument("--lib", help="force the library short code")
    pr.add_argument("--from-label", action="store_true",
                    help="use the site's own caption (needs the labels stage); "
                         "default composes from catalogue fields")
    pr.add_argument("--no-db", action="store_true",
                    help="rename files only, leave the database untouched")
    pr.set_defaults(func=cmd_rename)
    pu = sub.add_parser("rename-undo", parents=[common])
    pu.add_argument("--map", required=True)
    pu.set_defaults(func=cmd_rename_undo)
    sub.add_parser("search-index", parents=[common]).set_defaults(
        func=cmd_search_index)
    ps = sub.add_parser("serve", parents=[common])
    ps.add_argument("--port", type=int, default=8779)
    ps.add_argument("--host", default="127.0.0.1")
    ps.add_argument("--user")
    ps.add_argument("--password")
    ps.add_argument("--token")
    ps.add_argument("--readonly", action="store_true",
                    help="open the databases immutable; for the portable build")
    ps.set_defaults(func=cmd_serve)
    sub.add_parser("files", parents=[common]).set_defaults(func=cmd_files)
    sub.add_parser("stats", parents=[common]).set_defaults(func=cmd_stats)
    sub.add_parser("export", parents=[common]).set_defaults(func=cmd_export)

    args = p.parse_args()
    for k, v in DEFAULTS.items():
        if not hasattr(args, k):
            setattr(args, k, v)
    os.makedirs(args.out, exist_ok=True)
    # Persist --uit here, not inside make(): commands that never authenticate
    # (stats, export, search-index) skip make(), so `--uit <new> stats` used to
    # accept the flag, ignore it, and leave the stale token in place — which
    # reads as "the new token does not work" when nothing was ever saved.
    load_uit(getattr(args, "uit", None))
    args.func(args)


if __name__ == "__main__":
    main()
