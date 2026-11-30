"""In-place JPEG rotation for the portal.

Rotation turns the stored pixels, so the file on disk is genuinely rotated for
every reader of it — Finder, Preview, another program, a copy taken off the
drive — and not only for software that consults EXIF.

`jpegtran -rotate` does it by rearranging the existing DCT blocks rather than
decoding and re-encoding. `-perfect` is deliberately not passed: it refuses
whenever the dimensions are not a whole multiple of the MCU, which is nearly
every scan here. What it guards against was measured instead, on real files:

  * No image is lost. Dimensions come back exactly after four quarter turns —
    checked on pages of 2822x4043, 4202x4696 and 7090x2591, all reporting zero
    pixels cropped.
  * Most files round-trip byte for byte identical.
  * Where they do not, the difference is confined to the partial blocks along
    one edge, which are re-encoded; the file grows about 10% and the interior
    is untouched.

So the cost is at most a one-block strip at an edge, against the archive's rule
against recompression — and a rotation that a reader can actually rely on.

The EXIF orientation tag is the fallback for a machine with no jpegtran (the
Windows bundle). It is honoured by Finder, Preview, Quick Look and browsers —
verified: a 400x178 preview of a page tagged orientation 6 comes back 178x400
from Quick Look — but a tool reading raw pixels ignores it, which is exactly
the limitation this module now avoids wherever it can.

A tag left over from an earlier rotation is folded into the turn and cleared,
so a file never carries both a rotation and a tag asking for another one.

Measured over 400 images across 40 libraries: 379 carry no Exif at all, 16
carry Exif without an orientation tag, 5 carry one. All three cases are
handled.
"""

import os
import shutil
import struct
import subprocess
import tempfile

ORIENT_TAG = 0x0112

# EXIF orientation values, keyed by how far clockwise the viewer must turn the
# stored pixels to show the page upright.
_BY_DEGREES = {0: 1, 90: 6, 180: 3, 270: 8}
_DEGREES = {v: k for k, v in _BY_DEGREES.items()}


def _segments(data):
    """Walk the JPEG marker segments up to the first scan.

    Yields (marker, start, length); `start` points at the 0xFF byte and
    `length` spans the whole segment, marker included.
    """
    i = 2
    while i < len(data) - 1 and data[i] == 0xFF:
        m = data[i + 1]
        if m in (0xD8, 0xD9) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        if i + 4 > len(data):
            return
        ln = struct.unpack(">H", data[i + 2:i + 4])[0]
        yield m, i, ln + 2
        if m == 0xDA:                     # start of scan: metadata is behind us
            return
        i += 2 + ln


def _find_exif(data):
    """Locate the Exif APP1 payload. Returns (tiff_start, tiff_end) or None."""
    for m, start, length in _segments(data):
        if m == 0xE1 and data[start + 4:start + 10] == b"Exif\x00\x00":
            return start + 10, start + length
    return None


def _orient_offset(data):
    """Where the orientation value sits in `data`, if the tag is there at all.

    Returns (offset, byte_order) so the caller can overwrite just those two
    bytes and disturb nothing else in the file.
    """
    found = _find_exif(data)
    if not found:
        return None
    t0, t1 = found
    tiff = data[t0:t1]
    if len(tiff) < 8 or tiff[:2] not in (b"MM", b"II"):
        return None
    u = ">" if tiff[:2] == b"MM" else "<"
    try:
        ifd = struct.unpack(u + "I", tiff[4:8])[0]
        n = struct.unpack(u + "H", tiff[ifd:ifd + 2])[0]
    except struct.error:
        return None
    for k in range(n):
        e = ifd + 2 + k * 12
        if e + 12 > len(tiff):
            break
        tag, typ = struct.unpack(u + "HH", tiff[e:e + 4])
        if tag == ORIENT_TAG and typ == 3:
            # A SHORT is left-aligned in the 4-byte value field, in whichever
            # byte order the TIFF header declared.
            return t0 + e + 8, u
    return None


def read_orientation(path):
    """The stored orientation, or 1 when the file does not say."""
    with open(path, "rb") as f:
        head = f.read(128 * 1024)
    hit = _orient_offset(head)
    if not hit:
        return 1
    off, u = hit
    return struct.unpack(u + "H", head[off:off + 2])[0]


def _minimal_exif(orientation):
    """An Exif APP1 segment carrying nothing but the orientation."""
    tiff = (b"MM\x00\x2a" + struct.pack(">I", 8)
            + struct.pack(">H", 1)
            + struct.pack(">HHI", ORIENT_TAG, 3, 1)
            + struct.pack(">H", orientation) + b"\x00\x00"
            + struct.pack(">I", 0))
    payload = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def _replace(path, blob):
    """Swap the file's contents, keeping the old bytes until the new ones land."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".rot")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def _add_orient_entry(tiff, value):
    """Return a TIFF block like `tiff` but with an orientation tag in IFD0.

    Inserting a 12-byte entry in place would shift every byte after IFD0, and
    TIFF values larger than four bytes are referenced by absolute offset — so a
    naive insert silently invalidates them, and chasing all of them down
    (sub-IFDs, thumbnail pointers) is how metadata gets corrupted.

    Nothing is moved instead. A fresh copy of IFD0 with the extra entry is
    appended at the end of the block and the header is repointed at it. Every
    copied entry keeps its original value offset, and those values never moved,
    so they all stay valid. The old IFD0 becomes unreferenced padding.
    """
    u = ">" if tiff[:2] == b"MM" else "<"
    ifd = struct.unpack(u + "I", tiff[4:8])[0]
    n = struct.unpack(u + "H", tiff[ifd:ifd + 2])[0]
    entries = [tiff[ifd + 2 + k * 12: ifd + 14 + k * 12] for k in range(n)]
    nxt = tiff[ifd + 2 + n * 12: ifd + 6 + n * 12]
    new = struct.pack(u + "HHI", ORIENT_TAG, 3, 1) + (
        struct.pack(u + "H", value) + b"\x00\x00")
    # The spec wants entries in ascending tag order.
    entries.append(new)
    entries.sort(key=lambda e: struct.unpack(u + "H", e[:2])[0])
    at = len(tiff) + (len(tiff) & 1)                 # keep the block word-aligned
    return (tiff[:4] + struct.pack(u + "I", at) + tiff[8:]
            + b"\x00" * (at - len(tiff))
            + struct.pack(u + "H", len(entries)) + b"".join(entries) + nxt)


def set_orientation(path, value):
    """Write the orientation tag, adding it or a whole Exif segment as needed.

    Returns True on success, False when the tag cannot be written — today only
    when the resulting Exif segment would exceed the 64 KB a JPEG marker can
    hold.
    """
    with open(path, "rb") as f:
        data = f.read()
    hit = _orient_offset(data)
    if hit:
        off, u = hit
        with open(path, "r+b") as f:
            f.seek(off)
            f.write(struct.pack(u + "H", value))
        return True
    found = _find_exif(data)
    if found:
        t0, t1 = found
        tiff = _add_orient_entry(data[t0:t1], value)
        payload = b"Exif\x00\x00" + tiff
        if len(payload) + 2 > 0xFFFF:
            return False
        seg = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
        _replace(path, data[:t0 - 10] + seg + data[t1:])
        return True
    # No Exif at all: splice a minimal segment in after any APP0/JFIF. Readers
    # take the first Exif APP1 they meet.
    at = 2
    for m, start, length in _segments(data):
        if m == 0xE0:
            at = start + length
        break
    _replace(path, data[:at] + _minimal_exif(value) + data[at:])
    return True


def _jpegtran(path, degrees):
    """Turn the stored pixels. True if the file was rewritten.

    No `-perfect`: see the module docstring for what that guard was measured to
    cost here (nothing in image content) and to save (a re-encoded edge block).
    """
    exe = shutil.which("jpegtran")
    if not exe or degrees % 360 == 0:
        return False
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".rot")
    os.close(fd)
    ok = False
    try:
        r = subprocess.run([exe, "-copy", "all", "-rotate", str(degrees % 360),
                            "-outfile", tmp, path], capture_output=True)
        if r.returncode == 0 and os.path.getsize(tmp):
            os.replace(tmp, path)
            ok = True
    except OSError:
        ok = False
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return ok


def rotate(path, degrees):
    """Turn the image `degrees` clockwise, in place.

    Returns (method, size). `method` is "pixels" when the stored image itself
    was turned, or "exif" when only the orientation tag could be written.

    Any orientation tag already on the file is folded into the turn: a viewer
    is currently showing the page at that angle, so the total is what the
    reader asked for, and the tag is cleared once the pixels carry it.
    """
    degrees %= 360
    if degrees % 90:
        raise ValueError("rotation must be a multiple of 90")
    cur = _DEGREES.get(read_orientation(path))
    if cur is None:
        # Mirrored orientations (2, 4, 5, 7) do not reduce to a plain turn, and
        # nothing in this corpus has produced one.
        raise ValueError("image has a mirrored orientation tag")
    total = (cur + degrees) % 360

    if shutil.which("jpegtran"):
        if total and not _jpegtran(path, total):
            raise ValueError("jpegtran could not rotate this image")
        # The pixels now carry the whole angle, so a tag still asking for part
        # of it would turn the page twice.
        if read_orientation(path) != 1:
            set_orientation(path, 1)
        return "pixels", os.path.getsize(path)

    if not set_orientation(path, _BY_DEGREES[total]):
        raise ValueError("no jpegtran here, and this image's Exif block is too"
                         " large to add an orientation tag to")
    return "exif", os.path.getsize(path)
