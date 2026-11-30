"""Turn a raw Primo document into a flat dict.

A Primo doc arrives as a list of {"key", "name", "values":[{"text","link"}]}.
Many values are themselves JSON blobs keyed by language code, e.g.
    {"1033": "Berkowitz, Eyal Meir", "1037": "ברקוביץ', איל מאיר", "Default": "..."}
`pick_lang` unwraps those.
"""

import json
import re
import zlib

from . import config


def pack_raw(obj):
    """Store the full Primo field map compressed.

    Uncompressed, `raw` dominates the database: 561 MB across 57k rows, which
    projects to 6.6 GB for the full 485k-record catalogue. zlib gets 4.4x on
    this JSON, bringing the whole DB to under 3 GB, so we keep every field
    instead of having to drop them.
    """
    return zlib.compress(json.dumps(obj, ensure_ascii=False).encode(), 6)


def unpack_raw(blob):
    """Read a `raw` value written either compressed or as plain text."""
    if blob is None:
        return None
    if isinstance(blob, str):
        try:
            return json.loads(blob)
        except json.JSONDecodeError:
            return None
    try:
        return json.loads(zlib.decompress(blob).decode())
    except (zlib.error, UnicodeDecodeError, json.JSONDecodeError):
        return None


def classify(rights):
    """Map the catalogue rights string onto the A / B / C access split.

    Order matters: an item that is premises-only *and* carries the copying ban
    belongs to C, the stricter of the two.
    """
    r = rights or ""
    if "Library premises only" in r or "Staff only" in r:
        return "C"
    if "איסור העתקה" in r:
        return "B"
    return "A"


def flatten(doc):
    """[{key, values:[{text}]}] -> {key: [text, ...]}"""
    out = {}
    for field in doc:
        key = field.get("key")
        if not key:
            continue
        out.setdefault(key, []).extend(
            v.get("text") for v in (field.get("values") or []) if v.get("text"))
    return out


def pick_lang(value, prefer=(config.LANG_HE, "Default", config.LANG_EN, config.LANG_AR)):
    """Unwrap a language-keyed JSON blob, preferring Hebrew then English."""
    if not value:
        return None
    text = value.strip()
    if not (text.startswith("{") and text.endswith("}")):
        return text
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text
    if not isinstance(obj, dict):
        return text
    for key in prefer:
        got = obj.get(key)
        if isinstance(got, list):
            got = got[0] if got else None
        if isinstance(got, str) and got.strip():
            return _strip_subfields(got.strip())
    for got in obj.values():
        if isinstance(got, str) and got.strip():
            return _strip_subfields(got.strip())
    return text


def _strip_subfields(text):
    """Primo leaks MARC subfield markers like `$$Dlabel$$Uurl` into values."""
    if "$$" not in text:
        return text
    parts = [p for p in text.split("$$") if p]
    return " ".join(p[1:].strip() if len(p) > 1 and p[0].isalpha() else p
                    for p in parts).strip()


# Some Primo fields hold a search blob rather than a value: every spelling
# variant of a name concatenated into one string, hundreds of characters long.
# `creatorcontrib` does this for records with no real author, filling in the
# holding institution's variants instead — which printed as an unreadable
# repeated list under "מחבר" on group B and C cover pages.
BLOB_LEN = 110


# Roles that mark a name as something other than the author. Primo puts the
# holding institution into `creatorcontrib` for records with no author, so 38%
# of records were showing "The British Library London England current owner"
# under מחבר.
NON_AUTHOR_ROLE = re.compile(
    r"current owner|former owner|בעלים|מחזיק|repository|holding")


def _norm(text):
    return re.sub(r"[^\w]+", "", (text or "").lower())


def is_institution(value, *holders):
    """Whether `value` is really the holding institution rather than a person."""
    if not value:
        return False
    if NON_AUTHOR_ROLE.search(value):
        return True
    v = _norm(value)
    if not v:
        return False
    for h in holders:
        hn = _norm(h)
        if hn and (v == hn or v in hn or hn in v):
            return True
    return False


def looks_like_blob(text, limit=BLOB_LEN):
    if not text or len(text) <= limit:
        return False
    words = text.split()
    # a genuine name or title rarely repeats the same word several times
    return len(words) != len(set(words))


def first(flat, *keys, lang=True, max_len=None):
    """First non-empty value across a list of candidate Primo field names.

    `max_len` skips candidates that are longer than a real value could be,
    letting the next field in the list answer instead.
    """
    for key in keys:
        for value in flat.get(key) or []:
            if value and value.strip():
                out = pick_lang(value) if lang else value.strip()
                if not out:
                    continue
                if max_len and len(out) > max_len:
                    continue
                return out
    return None


DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def pretty_date(value):
    """YYYYMMDD -> DD/MM/YYYY. Anything else is returned unchanged."""
    if not value:
        return value
    m = DATE_RE.match(str(value).strip())
    if not m:
        return value
    y, mo, d = m.groups()
    if not ("01" <= mo <= "12" and "01" <= d <= "31"):
        return value
    return f"{d}/{mo}/{y}"


def joined(flat, *keys, sep=" | ", limit=12, lang=True):
    """De-duplicated concatenation of every value across candidate fields."""
    seen, out = set(), []
    for key in keys:
        for value in flat.get(key) or []:
            text = pick_lang(value) if lang else value
            if not text:
                continue
            text = text.strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)
            if len(out) >= limit:
                return sep.join(out)
    return sep.join(out) if out else None


def parse_ie_pid(flat):
    """lds20 looks like "IE216477315:997012720575605171-1"."""
    raw = first(flat, "lds20", lang=False)
    if raw and raw.startswith("IE"):
        return raw.split(":", 1)[0]
    return None


def _author(flat):
    """The author, or None when the only candidate is the holding institution.

    max_len drops the search blob; is_institution drops the holder that Primo
    substitutes when a manuscript has no named author. Either one alone left
    "The British Library London England current owner" in the field.
    """
    holders = [first(flat, "lds68"), first(flat, "lds69"),
               first(flat, "lfc11"), first(flat, "lfc21")]
    for key in ("creator", "creatorcontrib", "author", "lfc09"):
        for value in flat.get(key) or []:
            out = pick_lang(value)
            if not out or len(out) > BLOB_LEN:
                continue
            if is_institution(out, *holders):
                continue
            return out
    return None


def build_record(doc):
    """Primo doc -> a row ready for the `records` table."""
    flat = flatten(doc)

    record_id = first(flat, "recordid", "lsr50", lang=False)
    sys_num = first(flat, "sourcerecordid", "lsr30", "lsr08", lang=False)
    # lds32 is "<sysnum>-1"; the IIIF manifest key is PNX_MANUSCRIPTS<that>.
    suffix = first(flat, "lds32", lang=False)
    if suffix:
        doc_id = f"PNX_MANUSCRIPTS{suffix}"
    elif record_id:
        doc_id = f"{record_id}-1"
    else:
        return None

    access = joined(flat, "lsr01", "general", "lfc24", limit=6, lang=False) or ""
    rights = joined(flat, "lds50", "copyright_profile_lad01", "lds74",
                    limit=4, lang=False)

    return {
        "doc_id": doc_id,
        "record_id": record_id,
        "sys_num": sys_num,
        "ie_pid": parse_ie_pid(flat),
        "title": first(flat, "title", "lsr28", "lds05"),
        "creator": _author(flat),
        "creation_date": first(flat, "creationdate", lang=False),
        "start_date": first(flat, "startdate", lang=False),
        "end_date": first(flat, "enddate", lang=False),
        # lfc13 before lds67: lds67 drops a digit ahead of the degree sign
        # ("Ms. Heb. 2°6694" for what the catalogue really calls
        # "Ms. Heb. 28°6694"), which affected 1.4% of a 29,330-record sample.
        "shelfmark": first(flat, "lfc13", "lds67", "lsr29", lang=False),
        "holder": first(flat, "lds68", "lfc11", "lfc02"),
        "holder_en": first(flat, "lds69", "lfc21"),
        "place": first(flat, "lfc10", "lfc20"),
        "language": joined(flat, "lds21", "lfc17", "lsr24", limit=4),
        "script": first(flat, "lds14", "lfc04", "lds19", "lfc15"),
        "form": joined(flat, "lfc30", "lfc14", "lfc29", limit=4),
        "subject": joined(flat, "subject", "lds11", limit=10),
        "topic": joined(flat, "topic", "lds10", "lfc03", limit=8),
        "extent": first(flat, "lds05", "lsr28"),
        "access": access,
        "is_digital": 1 if "DIGITAL" in access.upper() else 0,
        "rights": rights,
        "thumbnail": first(flat, "lds41", lang=False),
        "marc_url": config.MARC_URL.format(sys_num=sys_num) if sys_num else None,
        "catalog_url": first(flat, "lds01", lang=False),
        "item_url": (config.ITEM_PAGE.format(record_id=record_id)
                     if record_id else None),
        "raw": pack_raw(flat),
    }


def manifest_pages(manifest):
    """IIIF v3 manifest -> [{seq, fl_pid, label, width, height}]."""
    pages = []
    for i, canvas in enumerate(manifest.get("items") or [], start=1):
        fl_pid = (canvas.get("id") or "").rstrip("/").rsplit("/", 1)[-1]
        label = canvas.get("label")
        if isinstance(label, dict):          # IIIF v3 language map
            values = next(iter(label.values()), [])
            label = values[0] if isinstance(values, list) and values else None
        pages.append({
            "seq": i,
            "fl_pid": fl_pid or None,
            "label": label if isinstance(label, str) else None,
            "width": canvas.get("width"),
            "height": canvas.get("height"),
        })
    return pages


def manifest_rights(manifest):
    rights = manifest.get("rights")
    if isinstance(rights, list):
        return " | ".join(str(r) for r in rights) or None
    return str(rights) if rights else None


def manifest_label(manifest):
    label = manifest.get("label")
    if isinstance(label, dict):
        values = next(iter(label.values()), [])
        return values[0] if isinstance(values, list) and values else None
    return label if isinstance(label, str) else None
