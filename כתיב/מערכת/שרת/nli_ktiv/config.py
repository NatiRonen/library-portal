"""Endpoints and constants for the NLI "Ktiv" Hebrew manuscripts collection.

All endpoints below are the ones the public Ktiv web app itself calls. None of
them require an API key; they do require a browser-like User-Agent and Referer
because nli.org.il sits behind Cloudflare.
"""

# --- Primo metadata search (POST, JSON) -------------------------------------
SEARCH_URL = "https://nliservices.nli.org.il/Primo/api/SearchResults/GetSearchResults"

# Fixed Primo coordinates for the manuscripts ("Ktiv") view.
BASIC_QUERY = "inst=NNL&tab=default_tab&scope=PNX_MANUSCRIPTS&vid=MANUSCRIPTS"
VID = "MANUSCRIPTS"

# `dynamicQuery` values that scope the sweep. Counts as of the last probe.
SCOPES = {
    "all":        "lsr01,contains,all",                      # ~485,000 records
    "digital":    "lsr01,contains,digital",                  # ~348,000 records
    "openforall": "lsr01,contains,openforall",               # ~310,000 records
    "nli-only":   "lsr01,contains,available%20in%20nli%20only",
}

# --- IIIF ------------------------------------------------------------------
# Presentation API v3 manifest, keyed by Primo doc id (PNX_MANUSCRIPTS<sysnum>-1).
MANIFEST_URL = "https://iiif.nli.org.il/IIIFv3/DOCID/{doc_id}/manifest"
# Image API v3 (level1), keyed by Rosetta file pid (FL...). `size` is a IIIF
# size parameter: "max" for full resolution, "2000," to cap the long edge, etc.
IMAGE_URL = "https://iiif.nli.org.il/IIIFv3/{fl_pid}/{region}/{size}/{rotation}/{quality}.{fmt}"
INFO_URL = "https://iiif.nli.org.il/IIIFv3/{fl_pid}/info.json"

# --- Catalogue -------------------------------------------------------------
# Full MARC21 record (XML) for a bib system number.
MARC_URL = "https://iiif.nli.org.il/IIIFv21/marc/bib/{sys_num}"
# Rosetta representation/file listing for an IE pid (labels, file paths).
FILES_URL = "https://www.nli.org.il/api/ItemsApi/GetFlsByViewer?ie={ie_pid}"
# Human-facing pages, stored for reference.
ITEM_PAGE = "https://www.nli.org.il/he/discover/manuscripts/hebrew-manuscripts/itempage?vid=MANUSCRIPTS&docId={record_id}"
VIEWER_PAGE = "https://www.nli.org.il/he/discover/manuscripts/hebrew-manuscripts/viewerpage?vid=MANUSCRIPTS#d=[[{doc_id}]]"

# --- HTTP ------------------------------------------------------------------
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
REFERER = "https://www.nli.org.il/"
ORIGIN = "https://www.nli.org.il"

# Polite defaults. The API is unauthenticated and unmetered, so these exist to
# keep us from hammering a public library's servers, not to satisfy a quota.
DEFAULT_RATE = 4.0        # requests/second, whole process
DEFAULT_WORKERS = 4
DEFAULT_TIMEOUT = 180
# Page images are ~0.7 MB at `2000,` and normally answer in under a second, so
# the 180 s above is the wrong order of magnitude for them: a stalled request
# on a stale keep-alive connection pins a worker for three minutes, and with
# only four workers that is a quarter of all capacity. Fail fast and retry on
# a fresh connection instead - a genuinely slow image still gets 30x its usual
# time. Only the metadata calls keep the long timeout.
IMAGE_TIMEOUT = 30
# Recycle a reused connection before the server quietly forgets it. A dead
# keep-alive socket doesn't error, it just never answers.
KEEPALIVE_MAX_REQUESTS = 200
KEEPALIVE_MAX_IDLE = 15.0
DEFAULT_RETRIES = 5

# Primo accepts bulkSize up to 1000 and paginates to the very last hit, but
# large pages are unreliable: it answers with HTTP 200 and an EMPTY Docs list
# rather than an error. Measured failure rate over 6 requests each:
#     bulk=1000 -> 2/6 empty, 24.0 s mean
#     bulk=500  -> 1/6 empty, 17.5 s mean
#     bulk=200  -> 0/6 empty,  8.5 s mean
# 200 is the safe default; anything larger truncates a sweep unless every empty
# page is retried (see search_page_checked).
MAX_BULK = 200

# Language codes used inside the multilingual JSON blobs in Primo fields.
LANG_HE, LANG_EN, LANG_AR = "1037", "1033", "1025"
