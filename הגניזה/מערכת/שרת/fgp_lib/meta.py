"""Catalogue metadata and transcriptions.

Unlike the catalogue tree, none of this is available as a JSON call. The rich
data lives on seven WebForms "tab" pages that render from ASP.NET *session*
state, so a harvester has to do what the browser does:

    1. GET  SelectionPages/TextualSmPages/TextualSelection.aspx?FgpNumber=<fgp>
       — puts the item in the session's selection basket.
    2. POST that same page back with the toolbar as __EVENTTARGET and
       __EVENTARGUMENT=0 — this *commits* the basket into the session.
    3. GET each tab page directly.

Step 2 is the one that is easy to get wrong. Posting back with the argument of
the tab you actually want (3 for Catalog Records, 6 for Bibliography …) throws
a server-side exception and lands on ErrorPg.aspx; only argument 0 commits
cleanly, after which every tab is a plain GET. And ErrorPg is reached by
*redirect*, so the response is HTTP 200 with a normal-looking page — the check
has to be on the final URL, not the status code.

Because the selection is session state, **each worker thread needs its own
session**. Threads sharing one cookie jar overwrite each other's basket and
silently attribute one item's catalogue record to another.
"""

import json
import re
import threading
import urllib.parse
import urllib.request
import zlib
from html import unescape

from . import config
from .client import Client

SELECT_PAGE = "/SelectionPages/TextualSmPages/TextualSelection.aspx"
TOOLBAR = "ctl00$ContentPlaceHolder1$FunctionsToolBarVertical$FunctionToolBar"

# Tab name -> the page that renders it once the selection is committed.
TABS = {
    "images":          "Image/ImageResults",
    "quickview":       "QV/QVResults",
    "identifications": "Identification/IdentificationResults",
    "catalog_records": "CatalogingDataInfo/CatalogingDataInfoResults",
    "catalog_scans":   "Catalog/CatalogResults",
    "transcriptions":  "Transcription/TranscriptionResults",
    "bibliography":    "Bibliography/BibliographyResults",
}
# The tabs worth parsing for catalogue text. Images/QV are covered by the
# images stage and add nothing here.
META_TABS = ["catalog_records", "identifications", "bibliography",
             "catalog_scans", "transcriptions"]

_INPUT = re.compile(r"<input\b[^>]*>", re.I)
_ATTR = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')
_TAG = re.compile(r"<[^>]+>")
_SCRIPT = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
# Capture the cell's attributes too: these grids carry section markers and
# internal ids in cells with class="NotVisible", which the page hides but a
# naive text extraction would file as catalogue values ("NotVisible: Mention").
_CELL = re.compile(r"<t[dh]\b([^>]*)>(.*?)</t[dh]>", re.S | re.I)
_INFO_TABLE = re.compile(
    r'<table[^>]*class="[^"]*info_table[^"]*"[^>]*>(.*?)</table>', re.S | re.I)
# The tabs do not share a table style. catalog_records renders label/value
# pairs in `info_table`; identifications is a Telerik RadGrid
# (`class="rgMasterTable"`, id `…IdenGridNew_ctl00`); bibliography has both a
# live grid (`…RefGrid`) and a print copy (`…PrintGridView`). Matching only
# `info_table` — which is what the first version did — marked those tabs "ok"
# and extracted nothing from them.
_GRID = re.compile(
    r'<table[^>]*(?:class="[^"]*(?:rgMasterTable|printdiv)[^"]*"'
    r'|id="[^"]*(?:Grid|RefGrid)[^"]*")[^>]*>(.*?)</table>', re.S | re.I)
# Two tabs render prose in a named container rather than a table.
_PANES = {
    "transcriptions": "trans_container",
    "bibliography": "bibliographyResultsWrapper",
}
_DIV_ID = "<div[^>]*id=\"%s\"[^>]*>"
_FILE_LINK = re.compile(
    r"filebyid\.aspx\?id=([0-9a-f-]{36})&(?:amp;)?funcType=(\w+)", re.I)


def clean(html):
    t = _SCRIPT.sub(" ", html or "")
    t = _TAG.sub(" ", t)
    return re.sub(r"\s+", " ", unescape(t)).replace("\xa0", " ").strip()


def form_fields(html):
    """Every field the browser's FormData(form) would submit."""
    out = []
    for tag in _INPUT.findall(html):
        a = dict(_ATTR.findall(tag))
        name = a.get("name")
        if not name:
            continue
        typ = (a.get("type") or "text").lower()
        if typ in ("button", "submit", "image", "reset", "file"):
            continue
        if typ in ("checkbox", "radio") and "checked" not in tag.lower():
            continue
        out.append((name, unescape(a.get("value", ""))))
    return out


def visible_cells(row):
    """Cell texts, dropping the hidden marker cells."""
    out = []
    for attrs, body in _CELL.findall(row):
        if "NotVisible" in attrs:
            continue
        t = clean(body)
        if t and t != "&nbsp;":
            out.append(t)
    return out


def parse_info_tables(html):
    """The tab pages render label/value pairs in <table class="info_table">,
    with section breaks carried in a `cataloging_header` class rather than in
    the markup structure. Returns {section: {label: value}}."""
    result, section = {}, ""
    for body in _INFO_TABLE.findall(html):
        for row in _ROW.findall(body):
            cells = visible_cells(row)
            if not cells:
                continue
            if "cataloging_header" in row:
                section = cells[0]
                continue
            if len(cells) >= 2:
                label, value = cells[-2], cells[-1]
                if label and value and label != value:
                    result.setdefault(section, {})[label] = value
    return result


def parse_rows(html):
    """Every data grid on the page, as lists of row cells. Duplicate rows are
    dropped because bibliography renders the same data twice (a live grid and
    a hidden print copy)."""
    rows, seen = [], set()
    for pat in (_INFO_TABLE, _GRID):
        for body in pat.findall(html):
            for row in _ROW.findall(body):
                cells = visible_cells(row)
                if len(cells) > 1:
                    key = tuple(cells)
                    if key not in seen:
                        seen.add(key)
                        rows.append(cells)
    return rows


def extract_pane(html, tab):
    """The readable content of a tab, with the site chrome removed.

    Storing clean(whole page) meant every record carried the nav bar, the
    search form and the footer — tens of thousands of identical characters
    that swamp a full-text index.
    """
    name = _PANES.get(tab)
    if name:
        m = re.search(_DIV_ID % name, html, re.I)
        if m:
            # walk to the matching </div>
            i, depth = m.end(), 1
            for tok in re.finditer(r"<div\b|</div>", html[i:], re.I):
                depth += 1 if tok.group(0).lower().startswith("<div") else -1
                if depth == 0:
                    return clean(html[i:i + tok.start()])
    return None


class TabBreaker:
    """Drops a tab for the rest of the run once it has failed `limit` times in
    a row. Shared across threads."""

    def __init__(self, limit=15):
        self.limit = limit
        self._fails = {}
        self._lock = threading.Lock()

    def allowed(self, tab):
        with self._lock:
            return self._fails.get(tab, 0) < self.limit

    def record(self, tab, ok):
        with self._lock:
            self._fails[tab] = 0 if ok else self._fails.get(tab, 0) + 1

    def disabled(self):
        with self._lock:
            return sorted(t for t, n in self._fails.items() if n >= self.limit)


class MetaSession:
    """One authenticated session with its own selection basket."""

    def __init__(self, uit, site="genizah", rate=config.DEFAULT_RATE,
                 retries=3):
        self.client = Client(site=site, uit=uit, rate=rate, retries=retries)
        self.client.authenticate()
        self.host = self.client.host

    def _get(self, path):
        url = f"https://{self.host}{path}"
        req = urllib.request.Request(
            url, headers={"User-Agent": config.UA,
                          "Referer": f"https://{self.host}/"})
        self.client.limiter.wait()
        with self.client.opener.open(req, timeout=config.DEFAULT_TIMEOUT) as r:
            return r.geturl(), r.read().decode("utf-8", errors="replace")

    def select(self, fgp=None, inventory=None, sm_text=None, sm_name=None):
        """Steps 1 and 2: basket, then commit. Returns False if the commit
        did not take.

        Two routes in. By FGP number is the normal one, but an item that was
        never photographed has no FGP number at all — 98 of the Nachum items
        and about 30,000 Genizah ones. Those are reachable by shelfmark:
        `?textualSM=<text>` (note the casing — `TextualSm` silently returns an
        empty panel) loads the page, and the inventory id goes straight into
        the SelectedShelfmarks hidden fields, skipping the results popup that
        the UI would otherwise make a human click through.
        """
        if fgp:
            path = (f"{SELECT_PAGE}?FgpNumber={urllib.parse.quote(fgp)}"
                    f"&CurrentFrame=1")
        else:
            path = (f"{SELECT_PAGE}?textualSM="
                    f"{urllib.parse.quote(sm_text or '')}&CurrentFrame=1")
        url = f"https://{self.host}{path}"
        _, html = self._get(path)
        data = dict(form_fields(html))
        data["__EVENTTARGET"] = TOOLBAR
        data["__EVENTARGUMENT"] = "0"          # only 0 commits; see module docstring
        if fgp:
            data["ctl00$ContentPlaceHolder1$SelectedFGPNumbersIds"] = fgp + ";"
            data["ctl00$ContentPlaceHolder1$SelectedFGPNumbersNames"] = fgp
        else:
            data["ctl00$ContentPlaceHolder1$SelectedShelfmarksIds"] = \
                str(inventory) + ";"
            data["ctl00$ContentPlaceHolder1$SelectedShelfmarksNames"] = \
                (sm_name or sm_text or "") + ";"
        body = urllib.parse.urlencode(list(data.items())).encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"User-Agent": config.UA, "Referer": url,
                     "Content-Type": "application/x-www-form-urlencoded"})
        self.client.limiter.wait()
        with self.client.opener.open(req, timeout=config.DEFAULT_TIMEOUT) as r:
            final = r.geturl()
            r.read()
        return "ErrorPg.aspx" not in final

    def tab(self, name):
        """Fetch one committed tab. Returns (state, html) where state is
        'ok' | 'nodata' | 'error'."""
        page = TABS[name]
        final, html = self._get(
            f"/FunctionPages/{page}.aspx?CurrentFrame=1")
        if "ErrorPg.aspx" in final:
            return "error", html
        if "NoDataInFunction" in final:
            return "nodata", html
        return "ok", html

    def harvest(self, fgp, tabs=META_TABS, breaker=None,
                inventory=None, sm_text=None, sm_name=None):
        """Everything for one item: parsed fields, and any attached files.

        `breaker` is a shared TabBreaker: some tabs fail for a whole site
        rather than for an item (CatalogingDataInfo throws on the Nachum site
        and takes ~32 s to do it, which is ten times the cost of every other
        tab put together). Once a tab has failed enough times in a row it is
        dropped for the rest of the run instead of being paid for per item.
        """
        if not self.select(fgp, inventory=inventory, sm_text=sm_text,
                           sm_name=sm_name):
            return {"status": "error:select"}, {}
        out, files = {}, {}
        for name in tabs:
            if breaker is not None and not breaker.allowed(name):
                out[name] = {"_state": "disabled"}
                continue
            state, html = self.tab(name)
            if breaker is not None:
                breaker.record(name, state != "error")
            if state != "ok":
                out[name] = {"_state": state}
                continue
            entry = {"_state": "ok"}
            pane = extract_pane(html, name)
            if pane:
                entry["text"] = pane[:20000]
            fields = parse_info_tables(html)
            if fields:
                entry["fields"] = fields
            rows = parse_rows(html)
            if rows:
                entry["rows"] = rows[:400]
            out[name] = entry
            for guid, ftype in set(_FILE_LINK.findall(html)):
                if ftype.lower() == "transcription":
                    files.setdefault("transcription", []).append(guid)

        # Scanned catalogue pages are not linked in the HTML at all: the tab
        # renders them through a JSON call, which also carries the source
        # catalogue, its copyright line and a SigId. The SigId — not a guid —
        # is what survives; GetScanGuid mints a fresh guid at download time and
        # works without a primed session.
        if "catalog_scans" in tabs and out.get("catalog_scans", {}).get("_state") == "ok":
            try:
                scans = self.client.call("GetScansListData",
                                         {"currFrame": "1"}, retries=1) or []
            except Exception:                                 # noqa: BLE001
                scans = []
            if scans:
                out["catalog_scans"]["scans"] = [
                    {k: v for k, v in row.items() if k != "__type"}
                    for row in scans]
                sigs = [str(r.get("SigId")) for r in scans if r.get("SigId")]
                if sigs:
                    files["catalog"] = sigs
        return {"status": "ok", "tabs": out}, files

    def download_file(self, guid, ftype):
        url = (f"https://{self.host}/FunctionPages/filebyid.aspx?id={guid}"
               f"&funcType={ftype}"
               f"&mainSiteType={self.client.site['main_site_type']}")
        return self.client.download(url, timeout=config.DEFAULT_TIMEOUT)


def pack(obj):
    return zlib.compress(json.dumps(obj, ensure_ascii=False).encode(), 6)


def unpack(blob):
    if blob is None:
        return None
    return json.loads(zlib.decompress(blob).decode())
