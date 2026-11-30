"""Build one PDF per manuscript: a catalogue cover page, then the page images.

Requires the project venv (reportlab + python-bidi):
    ./.venv/bin/python ktiv.py pdf ...

Two things matter here and drive the design:

* The cover must be real text, not a rendered image, because the whole point of
  it is to be searchable inside the PDF afterwards.
* The page images must be embedded byte-for-byte. reportlab's drawImage would
  re-encode them; `ImageReader` on a JPEG keeps the original DCT stream, so the
  result is bit-identical to the `full/2000,` file the server sent.
"""

import json
import pathlib
import os
import re

# reportlab and python-bidi are imported where they are used, not here.
# This module also holds the naming and rights-classification helpers, which
# are pure string work and are what the viewer needs — and the viewer ships as
# a standalone binary to machines that will never build a PDF. A module-level
# import would drag the whole PDF toolchain into that build for nothing.


def _rl():
    """The reportlab pieces used for building, imported on demand."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    return A4, mm, pdfmetrics, TTFont, canvas, ImageReader


def get_display(*a, **kw):
    from bidi.algorithm import get_display as _gd
    return _gd(*a, **kw)


# Points per millimetre. reportlab exports this as `reportlab.lib.units.mm`,
# but it is a fixed unit conversion — 72 points to the inch — and defining it
# here keeps the layout code readable without importing the library to lay out
# a page that only the builder ever draws.
mm = 72.0 / 25.4

# The font has to cover Hebrew *and* Latin, digits and the degree sign, because
# shelfmarks look like 'Ms. Heb. 3°9991'. SFHebrew.ttf is Hebrew-only: with it
# that shelfmark silently rendered as '. .' and the system number vanished from
# the cover entirely. Ordered widest-coverage first.
FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
    "/System/Library/Fonts/Supplemental/Tahoma.ttf",
]
FONT_NAME = "NLICover"
# Every glyph the cover page relies on; a font missing any of these is rejected.
REQUIRED_CHARS = "אבגךםۥ" + "MsHeb" + "0123456789" + "°\"'()-.,:/"
FONT = None


def _font():
    global FONT
    if FONT:
        return FONT
    for path in FONT_CANDIDATES:
        if not pathlib.Path(path).exists():
            continue
        missing = _missing_glyphs(path)
        if missing:
            continue
        try:
            _, _, pdfmetrics, TTFont, _, _ = _rl()
            pdfmetrics.registerFont(TTFont(FONT_NAME, path))
            FONT = FONT_NAME
            return FONT
        except Exception:
            continue
    raise RuntimeError(
        "no font found that covers both Hebrew and Latin. Tried:\n  " +
        "\n  ".join(FONT_CANDIDATES) +
        "\nInstall one, or add a path to FONT_CANDIDATES in nli_ktiv/pdfbuild.py."
    )


def _missing_glyphs(path):
    """Characters from REQUIRED_CHARS the font cannot render.

    Checked up front rather than discovered by reading a finished PDF: a
    missing glyph produces a blank, not an error.
    """
    try:
        from fontTools.ttLib import TTFont as _FT
    except ImportError:
        return ""                      # can't verify; assume the font is fine
    try:
        f = _FT(path, fontNumber=0)
        cmap = set()
        for t in f["cmap"].tables:
            cmap |= set(t.cmap.keys())
    except Exception:
        return ""
    return "".join(ch for ch in REQUIRED_CHARS if ord(ch) not in cmap)


_HEB = re.compile(r"[֐-׿]")


def field(rec, key):
    """Read a field from either a dict or a sqlite3.Row.

    Callers pass rows straight out of the database in some paths and plain
    dicts in others; sqlite3.Row supports indexing but not .get, so going
    through here avoids an AttributeError depending on the call site.
    """
    try:
        return rec[key]
    except (KeyError, IndexError):
        return None


def rtl(text):
    """Reorder for display. Only needed when Hebrew is present.

    PDF has no bidi engine: it draws glyphs in the order given. python-bidi
    applies the Unicode algorithm so mixed Hebrew/Latin/digit strings such as
    'הספרייה הלאומית, Ms. Heb. 2°1423' come out in the right visual order.
    """
    if not text:
        return ""
    text = str(text)
    return get_display(text) if _HEB.search(text) else text


def draw_searchable(c, x, y, text, font, size, align="right"):
    """Draw text twice: visible in visual order, invisible in logical order.

    Reordering for display is what makes Hebrew render correctly, but it also
    means the string in the content stream is reversed — so extracting the text
    yields 'םיירבעה' and a search for 'העבריים' finds nothing. Since the cover
    page exists to be searched, the logical-order string is drawn as well in
    render mode 3 (invisible): the page looks right and still matches a normal
    search. Costs a few hundred bytes per page.
    """
    if not text:
        return
    text = str(text)
    c.setFont(font, size)
    if align == "right":
        c.drawRightString(x, y, rtl(text))
    else:
        c.drawString(x, y, rtl(text))
    if _HEB.search(text):
        # Text render mode is part of the PDF graphics state and is NOT reset
        # by BT/ET, so mode 3 would leak into every later draw and turn the
        # whole cover invisible. saveState/restoreState confines it.
        c.saveState()
        t = c.beginText()
        t.setTextRenderMode(3)          # invisible, still indexed
        t.setFont(font, size)
        t.setTextOrigin(x, y)
        t.textOut(text)
        c.drawText(t)
        c.restoreState()


# The cover mirrors the three sections of the item page on the Ktiv site.
# Each entry is (label, [primo field codes]); the first code with content wins,
# except NOTE_FIELDS below which are concatenated.
#
# These are read from the `raw` blob rather than the normalised columns:
# `records` keeps 27 columns, but the extended catalogue — contributors and
# their roles, the colophon, ownership inscriptions, notes, film numbers, leaf
# count, related titles — lives only in the full 130-field Primo record. The
# earlier cover printed the 27 and silently dropped the scholarly content.
BASIC_SECTION = [
    ("כותר",           ["title"]),
    ("מחבר",           ["creator", "creatorcontrib", "lfc09"]),
    ("תאריך",          ["creationdate"]),
    ("שפה",            ["lds21", "lds22", "lfc16"]),
    ("סגנון כתיבה",     ["lds14", "lfc04"]),
]

SHELF_SECTION = [
    ("מספר עכשווי",     ["lds06"]),
    ("מספר סרט",        ["lds17", "lsr29"]),
    ("מספר מערכת",      ["sourcerecordid", "lsr30"]),
]

EXTENDED_SECTION = [
    ("אישים נוספים",    ["contributor"]),
    ("מקומות נוספים",   ["lds13"]),
    ("נושאים",          ["topic", "lds10", "lds11"]),
    ("מספר דפים",       ["format", "lsr39"]),
    ("כותר משנה",       ["lds03"]),
    ("קולופון",         ["lds12", "lsr40"]),
    ("בעלים",           ["lds25"]),
    ("ביבליוגרפיה",     ["lds16", "lsr41"]),
    ("אוסף",            ["lds24", "collection"]),
    ("מוסד מחזיק",      ["lds66", "lfc11"]),
    ("מקום",            ["lfc10", "lfc20"]),
    ("צורה",            ["lfc30", "lfc14"]),
    ("סוג חומר",        ["lfc07"]),
    ("מזהה דיגיטלי",    ["lds20"]),
    ("הרשאות גישה",     ["lsr01"]),
    ("זכויות",          ["lds50", "lds74"]),
    ("תאריך טעינה",     ["lds18"]),
]

# Printed as a numbered list rather than one run-on paragraph.
NOTE_FIELDS = ["lds05", "lsr28"]

LINK_SECTION = [
    ("קטלוג",           ["lds01"]),
    ("MARC21",          ["__marc__"]),
    ("דף הפריט",        ["__item__"]),
]

# Folders are keyed on the catalogue's access group and on whether anything
# was photographed — two independent axes, since the access group is recorded
# against a catalogue entry whether or not images exist. Names are neutral
# labels; the underlying catalogue values stay in the `rights` field.
FOLDER = {
    "A": "group_A",
    "B": "group_B",
    "C": "group_C",
    "N": "not_scanned",
}

# One dry line stating what the file contains. A reader receiving a folder of
# cover pages with no images needs to know the images are absent; anything
# beyond that fact is not this tool's to assert.
FOLDER_NOTE = {
    "B": "הצילומים אינם כלולים בקובץ זה. המידע הקטלוגי מלא.",
    "C": "הצילומים אינם כלולים בקובץ זה. המידע הקטלוגי מלא.",
    "N": "כתב היד אינו סרוק. קיימת רשומה קטלוגית בלבד.",
}


def folder_key(rights, is_digital):
    """Which output folder an item belongs in.

    Not being scanned outranks the rights label: if there is no image, the
    licence is moot.
    """
    if not is_digital:
        return "N"
    return classify(rights)


GROUP_LABEL = {
    "A": "קבוצה A",
    "B": "קבוצה B",
    "C": "קבוצה C",
    "N": "אינו סרוק",
}


from . import config
from . import fields as _fields


def classify(rights):
    """Kept as an alias; the logic lives in fields so the harvest path does
    not need reportlab imported to know an item's group."""
    return _fields.classify(rights)


def _dedup_key(text):
    """Comparison key for near-duplicate catalogue strings.

    The same note often appears in two Primo fields differing only by trailing
    punctuation or whitespace — lds05 and lsr28 both carry the notes, one with
    a final period. Exact matching let both through and the cover listed every
    note twice.
    """
    return re.sub(r"[\s.,;:־–—\-]+$", "", re.sub(r"\s+", " ", str(text))).strip()


def _uniq(values):
    seen, out = set(), []
    for v in values:
        k = _dedup_key(v)
        if k and k not in seen:
            seen.add(k)
            out.append(str(v).strip())
    return out


# Fields whose values are names or dates, where a search blob is never right
# and a YYYYMMDD needs separating. Applied by label so the same rules reach
# both the PDF cover and the viewer.
BLOB_GUARDED = {"מחבר", "אישים נוספים"}
DATE_FIELDS = {"תאריך טעינה"}


def raw_values(raw, keys, label=None):
    """First primo field among `keys` that has content, as a list of strings."""
    holders = [_fields.first(raw, k) for k in
               ("lds68", "lds69", "lfc11", "lfc21")] if label in BLOB_GUARDED else []
    for k in keys:
        vals = [_fields.pick_lang(v) for v in (raw.get(k) or [])]
        vals = [v for v in vals if v and v.strip()]
        if label in BLOB_GUARDED:
            vals = [v for v in vals
                    if not _fields.looks_like_blob(v)
                    and len(v) <= _fields.BLOB_LEN
                    and not _fields.is_institution(v, *holders)]
        if label in DATE_FIELDS:
            vals = [_fields.pretty_date(v) for v in vals]
        out = _uniq(vals)
        if out:
            return out
    return []


def merged_values(raw, keys):
    """Values from ALL the given fields, de-duplicated across them."""
    vals = []
    for k in keys:
        vals += [_fields.pick_lang(v) for v in (raw.get(k) or [])]
    return _uniq(v for v in vals if v and v.strip())


class _Cursor:
    """Right-aligned two-column layout with automatic page breaks."""

    def __init__(self, c, font):
        self.c, self.f = c, font
        self.W, self.H = _rl()[0]
        self.right = self.W - 18 * mm
        self.left = 18 * mm
        self.value_x = self.right - 32 * mm
        self.y = self.H - 20 * mm

    def space(self, mm_):
        self.y -= mm_ * mm

    def _room(self, need_mm=8):
        if self.y < (18 + need_mm) * mm:
            self.c.showPage()
            self.y = self.H - 20 * mm
            return True
        return False

    def rule(self):
        self._room()
        self.c.setStrokeGray(0.78)
        self.c.line(self.left, self.y, self.right, self.y)
        self.y -= 6 * mm

    def heading(self, text, size=11):
        self._room(10)
        self.c.setFillGray(0.32)
        draw_searchable(self.c, self.right, self.y, text, self.f, size)
        self.y -= 6 * mm

    def title(self, text, size=16):
        self.c.setFillGray(0)
        for line in _wrap(text, 44):
            self._room(9)
            draw_searchable(self.c, self.right, self.y, line, self.f, size)
            self.y -= 7.6 * mm

    def row(self, label, values, gap=1.4):
        if not values:
            return
        self._room(9)
        self.c.setFillGray(0.44)
        draw_searchable(self.c, self.right, self.y, label, self.f, 8.5)
        self.c.setFillGray(0)
        first = True
        for v in values:
            for line in _wrap(v, 58):
                self._room(7)
                draw_searchable(self.c, self.value_x, self.y, line, self.f, 9.5)
                self.y -= 5.2 * mm
                first = False
        self.y -= gap * mm

    def note(self, text, rgb=(0.42, 0.42, 0.42), size=9.5):
        self.space(3)
        self.c.setFillColorRGB(*rgb)
        for line in _wrap(text, 60):
            self._room(7)
            draw_searchable(self.c, self.right, self.y, line, self.f, size)
            self.y -= 5.2 * mm
        self.c.setFillGray(0)


def draw_cover(c, rec, page_count, group, restricted_note=None, raw=None):
    """Page 1 of every PDF: the catalogue record as searchable text."""
    raw = raw or {}
    f = _font()
    cur = _Cursor(c, f)

    cur.c.setFillGray(0.48)
    draw_searchable(c, cur.right, cur.y,
                    "הספרייה הלאומית · אוסף כתבי היד העבריים (כתיב)", f, 8)
    cur.y -= 8 * mm

    title = (raw_values(raw, ["title"]) or [field(rec, "title") or "—"])[0]
    cur.title(title)
    cur.rule()

    def emit(section):
        for label, keys in section:
            vals = raw_values(raw, keys, label)
            if not vals:
                # fall back to the normalised column of the same name
                col = {"כותר": "title", "מחבר": "creator", "תאריך": "creation_date",
                       "שפה": "language", "סגנון כתיבה": "script",
                       "מספר מערכת": "sys_num", "מוסד מחזיק": "holder",
                       "מקום": "place", "צורה": "form", "נושאים": "topic",
                       "זכויות": "rights", "הרשאות גישה": "access",
                       "מזהה דיגיטלי": "ie_pid"}.get(label)
                v = field(rec, col) if col else None
                vals = [str(v)] if v else []
            cur.row(label, vals)

    cur.heading("מידע קטלוגי בסיסי")
    emit(BASIC_SECTION)
    cur.space(2)

    cur.heading("מספרי מדף")
    emit(SHELF_SECTION)
    cur.space(2)

    cur.heading("מידע קטלוגי מורחב")
    emit(EXTENDED_SECTION)

    notes = merged_values(raw, NOTE_FIELDS)
    if notes:
        cur.row("הערות", [f"{i}. {n}" for i, n in enumerate(notes, 1)])

    cur.space(2)
    cur.heading("קישורים")
    sysnum = field(rec, "sys_num") or ""
    cur.row("קטלוג", raw_values(raw, ["lds01"]) or
            ([field(rec, "catalog_url")] if field(rec, "catalog_url") else []))
    if sysnum:
        cur.row("MARC21", [config.MARC_URL.format(sys_num=sysnum)])
    if field(rec, "item_url"):
        cur.row("דף הפריט", [field(rec, "item_url")])

    cur.rule()
    cur.c.setFillGray(0.34)
    draw_searchable(c, cur.right, cur.y, GROUP_LABEL[group], f, 9)
    cur.y -= 5.4 * mm
    draw_searchable(c, cur.right, cur.y,
                    f"מספר עמודים סרוקים: {page_count}", f, 9)
    cur.y -= 5.4 * mm
    if restricted_note:
        cur.note(restricted_note)
    c.showPage()


def _wrap(text, width):
    """Wrap on spaces, hard-breaking any single token longer than `width`.

    Catalogue URLs are one unbroken token of 80+ characters, so a space-only
    wrap left them running off the edge of the page.
    """
    lines, cur = [], ""
    for w in str(text).split():
        while len(w) > width:                 # token longer than a whole line
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(w[:width])
            w = w[width:]
        if not w:
            continue
        if len(cur) + len(w) + 1 <= width:
            cur = f"{cur} {w}".strip()
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines or [""]


class MissingPage:
    """Stands in for an image the server would not serve (salvage mode)."""
    def __init__(self, seq, label=None):
        self.seq, self.label = seq, label


def _draw_missing(c, page, A4):
    pw, ph = A4
    c.setPageSize(A4)
    font = _font()
    c.setFont(font, 16)
    lines = [rtl("העמוד אינו זמין בשרת הספרייה הלאומית"),
             "Page image not available from the NLI image server",
             f"#{page.seq}" + (f"  ({page.label})" if page.label else "")]
    y = ph / 2 + 30
    for ln in lines:
        c.drawCentredString(pw / 2, y, ln)
        y -= 30
    c.showPage()


def build(rec, image_paths, dest, page_count=None, group=None,
          restricted_note=None, raw=None):
    """Cover page + one page per image. Returns bytes written."""
    group = group or classify(field(rec, "rights"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Built under a scratch name and renamed at the end, the same rule the page
    # images already follow: a partial file must never be mistaken for a
    # finished one. reportlab writes the canvas out progressively, so without
    # this a PDF still being assembled is byte-for-byte indistinguishable from
    # a complete one — and the mover that carries finished PDFs to the external
    # drive would copy a truncated file and delete the source behind it. It is
    # what lets that move run alongside the build instead of after it.
    tmp = dest.with_name(dest.name + ".part")
    A4, _mm, _pm, _tt, canvas, ImageReader = _rl()
    c = canvas.Canvas(str(tmp), pagesize=A4)
    c.setTitle(field(rec, "title") or dest.stem)
    c.setAuthor(field(rec, "creator") or "")
    c.setSubject(f"{field(rec, 'shelfmark') or ''} — {field(rec, 'holder') or ''}")
    kw = []
    for section in (BASIC_SECTION, SHELF_SECTION, EXTENDED_SECTION):
        for _, keys in section:
            kw += raw_values(raw or {}, keys, _)
    c.setKeywords(" ; ".join(kw[:80]))

    draw_cover(c, rec, page_count if page_count is not None else len(image_paths),
               group, restricted_note, raw=raw)

    for p in image_paths:
        if isinstance(p, MissingPage):
            _draw_missing(c, p, A4)
            continue
        img = ImageReader(str(p))
        iw, ih = img.getSize()
        pw, ph = (A4 if ih >= iw else (A4[1], A4[0]))
        c.setPageSize((pw, ph))
        scale = min(pw / iw, ph / ih)
        w, h = iw * scale, ih * scale
        c.drawImage(img, (pw - w) / 2, (ph - h) / 2, w, h)
        c.showPage()

    c.save()
    tmp.replace(dest)
    return dest.stat().st_size


# Windows rejects these outright, where macOS accepts all but the first three.
# Dropping them would be wrong: the shelfmark and title are how a manuscript
# is identified, and `חז"ל` without its quote is a different word. They are
# replaced with the closest character that is allowed, so the name stays
# readable and stays unique.
#
# This matters more than it looks. 2,963 manuscripts in one shard carry a
# quotation mark in the title and 18 carry a question mark: without the
# substitution each one downloads every page and then fails on the final
# write, every run, for ever.
#
# The substitution is deliberately confined to Windows. Doing it everywhere
# would rename files the archive already holds under their plain spelling.
# The two spellings are reconciled when work comes back, by the fold in
# scripts/register_copied_pdfs.py.
NT_SUBSTITUTES = {
    '"': "\u05f4",    # Hebrew gershayim -- what the quote means here anyway
    "?": "\uff1f", "*": "\uff0a", "<": "\uff1c",
    ">": "\uff1e", "|": "\uff5c",
}


def _fs_safe(text):
    """Strip only what a filename cannot contain: / \\ : and control codes."""
    out = re.sub(r"[/\\:\x00-\x1f]", " ", str(text))
    if os.name == "nt":
        for bad, good in NT_SUBSTITUTES.items():
            out = out.replace(bad, good)
    return re.sub(r"\s+", " ", out).strip()


def safe_name(rec, collide=False):
    """`Ms. Heb. 28°6694 - ספר הגלגל.pdf`.

    The shelfmark exactly as the catalogue records it — spaces, periods and the
    degree sign included — then the Hebrew title. Only characters a filesystem
    cannot hold are removed. A system number is appended when the plain name
    would collide with another record's.
    """
    ident = _fs_safe(field(rec, "shelfmark") or "") \
        or (field(rec, "sys_num") or "item")
    if collide:
        ident = f"{ident}_{field(rec, 'sys_num')}"
    title = _fs_safe(field(rec, "title") or "")
    name = f"{ident} - {title}" if title else ident
    while len(name.encode("utf-8")) > 200:            # leave room for ".pdf"
        name = name[:-1]
    return name.rstrip(" .") + ".pdf"
