"""Recognise the "Image not available" cards the Friedberg server sends.

When a page has no photograph, the image endpoint still answers 200 with a
JPEG — a white card reading "Image not available: Missing", "Blank Fragment",
"The following images from this shelfmark … are missing" and so on. The
harvester stored those as if they were the page, so the portal showed whole
shelfmarks as photographed when the source holds nothing for them: all 44
images of Schocken 13124/1–22 are the same 28,838-byte "Missing" card.

Measured on the archive of 2026-09-28: 7,600 of 827,596 images were such
cards, across 14 distinct files. Thirteen are fixed — every copy is
byte-identical (checked by sha256 on random samples of each size) — and are
matched by hash. The fourteenth is per shelfmark ("…shelfmark 290 are missing:
1 to 239"), so its bytes vary; it is always a 912x537 card under 120 KB, and
is matched by those dimensions.

`classify(data)` returns None for a real page, else (kind, reason):
  kind "missing"  the source has no image; re-fetching cannot change that.
  kind "retry"    the server's transient error card ("A minor technical
                  problem … Please try again"); a later fetch can succeed.
"""

import hashlib
import struct

# sha256 -> (kind, reason as printed on the card)
KNOWN = {
    "7cf421c24bb41e40736eef89722fb035365e12637c440ca14c53ac83ccf200f0":
        ("missing", "Missing"),
    "f26ac039ecfd183c5533b7f98b681065a68484f252be310c4c73194890e2642b":
        ("missing", "Missing Fragment"),
    "826a7bcab8802914c4b905ac00650fa509c4a3726fce3f5e84002141a2980ef3":
        ("missing", "Not Genizah"),
    "796421dd5d8789dd6d4cc6f279ad555e54dec1f4afae6969d714271a55fb322a":
        ("missing", "Fragment Cannot be Located"),
    "dee2a685f4be799602ea280113f72d3afdbae54d23b44b2125cb5422193c1223":
        ("missing", "Empty Sleeve"),
    "9833957e9cbf1ed6edc7d30b8d1d5d43eea64c7c4cada35e53966667d33a5c20":
        ("missing", "This side is glued"),
    "21191a422de66e19ebd14a0360cb431d85c5e5f3fbc13c3f2030b63c94263a98":
        ("missing", "Verso covered, no images possible"),
    "8a7c7c1f2ad843316704f1090903c47ab638ef5ee07ed3180be7b07744d43511":
        ("missing", "Blank Fragment"),
    "a5d961700fdb5a5c0c5b81452cab62add5432704958293f81e36a4d76abcaa98":
        ("missing", "Composite image not available yet"),
    "57283c36b4aeffb59bd4bb21baaa055dd6748fa409e8d29d58e0e442cd3e4870":
        ("missing", "Images from this shelfmark are missing"),
    "69332a65724f67bb88fcc585cd79427660857d4c9f8a1c54e02183febc10b3da":
        ("missing", "Images from this shelfmark are missing"),
    "b2f7dff160975317d8148242d9fab3ec1bb38d2e78f0362a40ac1aa11d945193":
        ("missing", "Images from this shelfmark are missing"),
    "43ea2de50c434d7103d9011de83169ca8500706601de11072a1bc67362eecdfd":
        ("missing", "Images from this shelfmark are missing"),
    "3401f726267db3aa1355aa0081e56c92d5440841fb1760b178cf14f138b28f6a":
        ("retry", "Technical problem, please try again"),
}

# The largest card is 183,718 bytes; real pages start far above that.
MAX_BYTES = 200_000
# The per-shelfmark "images … are missing" card.
RANGE_CARD = (912, 537)
RANGE_MAX_BYTES = 120_000


def jpeg_size(data):
    """(width, height) from the first SOF marker, or None."""
    i = 2
    n = len(data)
    if data[:2] != b"\xff\xd8":
        return None
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + seg
    return None


def classify(data):
    if len(data) > MAX_BYTES:
        return None
    hit = KNOWN.get(hashlib.sha256(data).hexdigest())
    if hit:
        return hit
    if len(data) <= RANGE_MAX_BYTES and jpeg_size(data) == RANGE_CARD:
        return ("missing", "Images from this shelfmark are missing")
    return None


def classify_file(path):
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError:
        return None
    return classify(data)


def status_for(hit):
    """The images.status value a card is stored under."""
    kind, reason = hit
    return ("missing:" if kind == "missing" else "error:placeholder ") + reason
