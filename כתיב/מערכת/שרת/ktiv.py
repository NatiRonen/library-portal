#!/usr/bin/env python3
"""ktiv — harvest the National Library of Israel's Hebrew manuscripts (Ktiv).

Four stages, each independently resumable:

  1. metadata   sweep the Primo catalogue           -> SQLite `records`
  2. marc       full MARC21 XML per record          -> out/marcxml/
  3. manifests  IIIF manifests (the page inventory) -> out/manifests/ + `pages`
  4. images     page images via the IIIF Image API  -> out/images/

Run `metadata` first; `manifests` before `images`. Ctrl-C is safe at any point —
rerun the same command to pick up where it stopped.

Examples
--------
  # Full catalogue metadata (~485k records, ~490 requests, a few minutes)
  ./ktiv.py metadata --scope all

  # See what the images would cost before fetching any
  ./ktiv.py images --digital-only --dry-run

  # One library's codices, full resolution
  ./ktiv.py manifests --holder "Cambridge" --digital-only
  ./ktiv.py images    --holder "Cambridge" --digital-only --skip-two-page

  # A shortlist of shelfmarks from a file
  ./ktiv.py manifests --ids-file my_ids.txt
  ./ktiv.py images    --ids-file my_ids.txt --size max
"""

import argparse
import pathlib
import sys

# The embeddable Python used on Windows does not put the script's own
# folder on the path, so say it here.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from nli_ktiv import config, db, export, harvest
from nli_ktiv.client import Client


def add_filters(p):
    g = p.add_argument_group("record filters")
    g.add_argument("--digital-only", action="store_true",
                   help="only records flagged DIGITAL")
    g.add_argument("--holder", help="holding library, substring match")
    g.add_argument("--language", help="language, substring match")
    g.add_argument("--script", help="script/hand, e.g. אשכנזית or Ashkenazic")
    g.add_argument("--title", help="title/subject/topic substring")
    g.add_argument("--shelfmark", help="shelfmark substring")
    g.add_argument("--access", help="access flag, e.g. OPENFORALL")
    g.add_argument("--group", choices=["A", "B", "C"],
                   help="rights group (uses the indexed grp column)")
    g.add_argument("--scanned-only", action="store_true",
                   help="only records that were actually photographed")
    g.add_argument("--year-from", type=int, help="earliest start year")
    g.add_argument("--year-to", type=int, help="latest end year")
    g.add_argument("--ids-file", help="file of doc_ids or sys_nums, one per line")
    g.add_argument("--limit", type=int, help="cap the number of records")


def add_common(p):
    p.add_argument("-o", "--out", default="./data",
                   help="output directory (default ./data)")
    p.add_argument("--db", help="SQLite path (default <out>/ktiv.sqlite)")
    p.add_argument("--rate", type=float, default=config.DEFAULT_RATE,
                   help=f"requests/second across all workers "
                        f"(default {config.DEFAULT_RATE})")
    p.add_argument("--workers", type=int, default=config.DEFAULT_WORKERS,
                   help=f"concurrent workers (default {config.DEFAULT_WORKERS})")
    p.add_argument("--timeout", type=int, default=config.DEFAULT_TIMEOUT)
    p.add_argument("--retries", type=int, default=config.DEFAULT_RETRIES)
    p.add_argument("--force", action="store_true",
                   help="re-fetch items already completed. Failed items are "
                        "always retried on the next run without this flag.")
    p.add_argument("-v", "--verbose", action="store_true")


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="ktiv", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("metadata", help="sweep the Primo catalogue")
    add_common(p)
    p.add_argument("--scope", default="all", choices=list(config.SCOPES),
                   help="which slice of the collection (default all)")
    p.add_argument("--bulk", type=int, default=config.MAX_BULK,
                   help=f"records per request (default {config.MAX_BULK})")
    p.add_argument("--sort", default="date",
                   help="Primo sort key: date, lso01, stitle, lso09, lso10")
    p.add_argument("--overlap", type=int,
                   help="rows of overlap between pages (default 10%% of --bulk). "
                        "Primo's sort is unstable; without overlap a sweep drops "
                        "~5%% of records at page boundaries.")
    p.add_argument("--limit", type=int, help="stop after this many records")
    p.add_argument("--restart", action="store_true",
                   help="ignore the saved cursor and sweep from offset 0")
    p.add_argument("--shards", type=int, default=1,
                   help="split the offset range across N concurrent shards. "
                        "Each request costs ~24s server-side, so the full "
                        "catalogue takes ~2.5h at --shards 1 and ~30m at 6.")

    p = sub.add_parser("marc", help="fetch MARC21 XML per record")
    add_common(p); add_filters(p)

    p = sub.add_parser("manifests", help="fetch IIIF manifests / page inventory")
    add_common(p); add_filters(p)
    p.add_argument("--no-save-json", action="store_true",
                   help="record page lists in SQLite but do not keep the JSON")

    p = sub.add_parser("images", help="download page images")
    add_common(p); add_filters(p)
    p.add_argument("--size", default="max",
                   help="IIIF size: max (full res), or e.g. 2000, / ,2000 / pct:50")
    p.add_argument("--format", dest="fmt", default="jpg", choices=["jpg", "png"])
    p.add_argument("--max-pages", type=int,
                   help="skip items with more pages than this")
    p.add_argument("--skip-two-page", action="store_true",
                   help="skip 2-image items (mostly Genizah fragment recto/verso)")
    p.add_argument("--subdir",
                   help="write under images/<SUBDIR>/ instead of images/. Use it "
                        "with --force to fetch the same items at another --size "
                        "without overwriting the first run.")
    p.add_argument("--dry-run", action="store_true",
                   help="report the page count and size estimate, download nothing")

    p = sub.add_parser("pdf", help="one PDF per manuscript: cover page + images")
    add_common(p); add_filters(p)
    p.add_argument("--size", default="2000,", help="IIIF size for page images")
    p.add_argument("--groups", default="A",
                   help="rights groups to build: A, or e.g. A,B,C. By default "
                        "only A gets page images; the rest get the cover page "
                        "only.")
    p.add_argument("--full-groups", default="A",
                   help="which of --groups get the page images (default A). "
                        "e.g. --groups B --full-groups B builds group B with "
                        "its photographs instead of a cover page alone.")
    p.add_argument("--max-gb", type=float, default=None,
                   help="stop once this many GB of new PDFs have been written, "
                        "counting real bytes rather than an estimate. Items "
                        "are taken in doc_id order, so raising the cap and "
                        "rerunning continues where the last run stopped.")
    p.add_argument("--scanned", default="any", choices=["any", "yes", "no"],
                   help="filter by whether the manuscript was photographed. "
                        "Unscanned items land in not_scanned/ regardless of "
                        "their rights group.")
    p.add_argument("--salvage", action="store_true",
                   help="retry refused items and build them with a notice page "
                        "in place of each image the server will not serve. "
                        "Missing pages are listed in pdf_missing_pages.")
    p.add_argument("--order", default="doc_id", choices=["doc_id", "pages", "file"],
                   help="`pages` builds the biggest manuscripts first. 60%% of "
                        "group A is 1-2 page Genizah fragments carrying 2.8%% "
                        "of the images, while 10%% of the items carry 71%%, so "
                        "this front-loads most of the corpus and keeps the "
                        "per-item overhead off the critical path.")

    p = sub.add_parser("thumbs", help="one thumbnail per manuscript (or per page)")
    add_common(p); add_filters(p)
    p.add_argument("--px", type=int, default=400, help="long edge (default 400)")
    p.add_argument("--all-pages", action="store_true",
                   help="every page, not just the first")

    p = sub.add_parser("export", help="write CSV / JSONL of the catalogue")
    add_common(p); add_filters(p)
    p.add_argument("--format", dest="fmt", default="csv",
                   choices=["csv", "jsonl", "xlsx"])
    p.add_argument("--file", help="output path (default <out>/catalog.<ext>)")
    p.add_argument("--level", default="records", choices=["records", "pages"],
                   help="'records' = one row per manuscript (default); "
                        "'pages' = one row per page, carrying its IIIF URL")
    p.add_argument("--size", default="2000,",
                   help="IIIF size baked into the URLs for --level pages")
    p.add_argument("--profile", default="full", choices=["full", "share"],
                   help="'share' omits the raw rights columns and keeps the "
                        "derived group / rights_code")

    p = sub.add_parser("search-index", help="build the full-text search index")
    add_common(p)

    p = sub.add_parser("serve", help="run the local search + PDF viewer")
    add_common(p)
    p.add_argument("--port", type=int, default=8778)
    p.add_argument("--viewer", default="./viewer")
    p.add_argument("--host", default="127.0.0.1",
                   help="bind address. Anything other than localhost requires "
                        "--user and --password.")
    p.add_argument("--user", help="username for HTTP basic auth")
    p.add_argument("--password", help="password for HTTP basic auth")
    p.add_argument("--token", help="shared-link token. Visitors open "
                                   "http://host:port/?k=TOKEN once; it is "
                                   "stored in a cookie. Easier to hand over "
                                   "than a basic-auth dialog.")
    p.add_argument("--readonly", action="store_true",
                   help="open the databases read-only and write nothing next "
                        "to them: for a corpus served off a delivered drive")
    p.add_argument("--state-dir",
                   help="where the viewer may write its own files (default: "
                        "beside the data)")

    p = sub.add_parser("stats", help="show what has been harvested so far")
    add_common(p)

    args = ap.parse_args(argv)

    out = pathlib.Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    store = db.Store(args.db or out / "ktiv.sqlite",
                     readonly=bool(getattr(args, "readonly", False)))
    client = Client(rate=args.rate, timeout=args.timeout,
                    retries=args.retries, verbose=args.verbose)

    if args.cmd == "metadata":
        if args.shards > 1:
            if args.limit:
                ap.error("--limit is not supported with --shards; "
                         "use --shards 1 for a bounded test run")
            harvest.harvest_metadata_parallel(
                client, store, scope=args.scope, bulk=args.bulk,
                shards=args.shards, restart=args.restart, sort=args.sort,
                overlap=args.overlap)
        else:
            harvest.harvest_metadata(client, store, scope=args.scope,
                                     bulk=args.bulk, limit=args.limit,
                                     restart=args.restart, sort=args.sort,
                                     overlap=args.overlap)
        return 0

    if args.cmd == "search-index":
        from nli_ktiv import search as _s
        _s.build_index(store, out)
        return 0

    if args.cmd == "serve":
        from nli_ktiv import search as _s
        _s.serve(store, out, args.viewer, args.port, host=args.host,
                 user=args.user, password=args.password, token=args.token,
                 state_dir=args.state_dir)
        return 0

    if args.cmd == "stats":
        s = export.stats(store)
        print(f"records            {s['records']:>12,}")
        print(f"  flagged DIGITAL  {s['records_digital']:>12,}")
        print(f"marcxml fetched    {s['marc_ok']:>12,}")
        print(f"manifests ok       {s['manifests_ok']:>12,}"
              f"   (errors {s['manifests_error']:,})")
        print(f"pages known        {s['pages_known']:>12,}")
        print(f"pages downloaded   {s['pages_ok']:>12,}"
              f"   (pending {s['pages_pending']:,}, errors {s['pages_error']:,})")
        print(f"bytes downloaded   {s['bytes_downloaded'] / 2**30:>12.2f} GB")
        if s["top_holders"]:
            print("\ntop holding libraries (items / known pages):")
            for holder, items, pages in s["top_holders"]:
                print(f"  {items:>7,}  {pages:>9,}  {(holder or '?')[:60]}")
        return 0

    where, params = harvest.build_filter(args, store=store)

    if args.cmd == "marc":
        harvest.harvest_marc(client, store, out, where, params,
                             workers=args.workers, limit=args.limit,
                             force=args.force)
    elif args.cmd == "manifests":
        harvest.harvest_manifests(client, store, out, where, params,
                                  workers=args.workers, limit=args.limit,
                                  force=args.force,
                                  save_json=not args.no_save_json)
    elif args.cmd == "images":
        harvest.harvest_images(client, store, out, where, params,
                               workers=args.workers, size=args.size,
                               fmt=args.fmt, limit_items=args.limit,
                               max_pages=args.max_pages,
                               force=args.force,
                               subdir=args.subdir,
                               dry_run=args.dry_run,
                               skip_two_page=args.skip_two_page)
    elif args.cmd == "pdf":
        harvest.harvest_pdf(client, store, out, where, params,
                            workers=args.workers, size=args.size,
                            limit=args.limit, force=args.force,
                            groups=args.groups, scanned=args.scanned,
                            full_groups=args.full_groups,
                            max_gb=args.max_gb, order=args.order,
                            salvage=args.salvage)
    elif args.cmd == "thumbs":
        harvest.harvest_thumbs(client, store, out, where, params,
                               workers=args.workers, px=args.px,
                               limit=args.limit, all_pages=args.all_pages,
                               force=args.force)
    elif args.cmd == "export":
        ext = "csv" if args.fmt == "csv" else "jsonl"
        if args.fmt == "xlsx":
            dest = pathlib.Path(args.file) if args.file else out / "catalog.xlsx"
            n = export.export_xlsx(store, dest, where, params, args.limit,
                                   profile=args.profile)
            print(f"wrote {n:,} rows -> {dest}")
            return 0
        if args.level == "pages":
            dest = pathlib.Path(args.file) if args.file else out / f"pages.{ext}"
            n = export.export_pages(store, dest, args.fmt, where, params,
                                    args.limit, args.size)
        else:
            dest = pathlib.Path(args.file) if args.file else out / f"catalog.{ext}"
            n = export.export(store, dest, args.fmt, where, params,
                              args.limit, profile=args.profile)
        print(f"wrote {n:,} rows -> {dest}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted — progress is saved, rerun to resume", file=sys.stderr)
        sys.exit(130)
