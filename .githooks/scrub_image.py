"""Strip identifying metadata from PNG and Photoshop (PSD) files.

Pixels, layers and layer effects are copied byte for byte. Known metadata is
dropped. Anything unrecognized raises ScrubError, because it might be metadata
or it might be part of the picture, and only a person can tell.
"""

import re
import struct
import zlib

from scrub_common import Result, ScrubError, find_identity

# Color profiles that ship with software. Exact names (not arbitrary prefixes),
# so a calibrated monitor profile like "sRGB - DELL U2720Q" is still blocked.
STANDARD_PROFILE = re.compile(
    r"^(?:"
    r"sRGB(?: IEC61966-2\.1| built-in| Profile| v4(?:\.\d+)?(?: Preference| Appearance)?)?"
    r"|Adobe RGB \(1998\)"
    r"|Apple RGB"
    r"|ColorMatch RGB"
    r"|Display P3"
    r"|Image P3"
    r"|ProPhoto RGB"
    r"|Generic RGB(?: Profile)?"
    r"|Generic Gray(?: Gamma \d+(?:\.\d+)?| Profile)?"
    r"|Dot Gain \d+%"
    r"|Gray Gamma \d+(?:\.\d+)?"
    r"|U\.S\. Web Coated \(SWOP\) v2"
    r"|Coated FOGRA39(?: \(ISO 12647-2:2004\))?"
    r")$"
)
# ICC tags that only appear in display calibration profiles (e.g. monitor serials).
MONITOR_ICC_TAGS = frozenset((b"vcgt", b"mmod"))
# Purely numeric ICC tag data types (curves, matrices, measurements) that cannot hold text.
NUMERIC_ICC_TYPES = frozenset((
    b"XYZ ", b"curv", b"para", b"sf32", b"view", b"meas", b"sig ",
    b"mft1", b"mft2", b"mAB ", b"mBA ", b"cicp", b"chrm",
))
# Standard sRGB profiles include "http://www.iec.ch" in dmnd, so non-desc ICC tags
# check for real file paths (not "p:/" inside "http://") and emails rather than bare URLs.
ICC_TEXT_PATTERNS = (
    ("a file path", re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/(?!/))|\\\\\w|/(?:home|Users|mnt|media|Volumes)/")),
    ("an email address", re.compile(r"[\w.+-]+@[\w-]+\.\w")),
)
EMAIL_PATTERNS = (
    ("an email address", re.compile(r"[\w.+-]+@[\w-]+\.\w")),
)
UTF8_CHAR = (
    rb"(?:[\x20-\x7e]"
    rb"|\xc2[\xa0-\xbf]|[\xc3-\xdf][\x80-\xbf]"
    rb"|\xe0[\xa0-\xbf][\x80-\xbf]|[\xe1-\xec\xee-\xef][\x80-\xbf]{2}|\xed[\x80-\x9f][\x80-\xbf]"
    rb"|\xf0[\x90-\xbf][\x80-\xbf]{2}|[\xf1-\xf3][\x80-\xbf]{3}|\xf4[\x80-\x8f][\x80-\xbf]{2})"
)
UTF8_RUN = re.compile(UTF8_CHAR + rb"{3,}")
PDF_UTF16_STRING = re.compile(rb"\(\xfe\xff((?:\\.|[^\\)])*)\)", re.S)
PDF_ESCAPE = re.compile(rb"\\([0-7]{1,3}|.)")

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_KEEP = frozenset(
    b"IHDR PLTE IDAT IEND tRNS gAMA cHRM sRGB sBIT bKGD hIST pHYs "
    b"cICP mDCV cLLI acTL fcTL fdAT".split())

# Numbered "image resource" blocks in a PSD.
PSD_KEEP = frozenset((
    1003, 1005, 1006, 1007, 1010, 1018, 1019, 1022, 1024, 1025, 1026, 1029, 1032, 1037,
    1038, 1040, 1041, 1042, 1044, 1045, 1046, 1047, 1049, 1053, 1064, 1065, 1066, 1067,
    1069, 1070, 1072, 1073, 1074, 1075, 1076, 1077, 1078, 1080, 1088, 1092, 2999, 3000,
    *range(2000, 2998),  # saved paths
))
PSD_ICC_PROFILE = 1039
PSD_VERSION_INFO = 1057
PSD_DROP = {
    **dict.fromkeys((1001, 1002, 1009, 1011, 1012, 1013, 1014, 1015, 1016, 1017, 1021, 1043,
                     1062, 1071, 1082, 1083, 1084, 1085, 10000), "printer settings"),
    **dict.fromkeys((1033, 1036), "thumbnail"),
    **dict.fromkeys((1035, 1051, 1054), "URLs"),
    **dict.fromkeys((1058, 1059), "EXIF"),
    **dict.fromkeys((1086, 1087), "autosave path"),
    1008: "caption",
    1028: "IPTC",
    1030: "JPEG settings",
    1034: "copyright flag",
    1050: "web slices",
    1052: "ImageReady settings",
    1060: "XMP and edit history",
    1061: "caption digest",
    1097: "tracking IDs",
    8000: "Lightroom settings",
}

# Four-letter blocks attached to layers, or to the document as a whole.
LAYER_KEEP = frozenset(
    b"lnsr lyid clbl infx knko lspf lclr fxrp iOpa brst tsly lmgm vmgm lsct lsdk "
    b"lrFX lfx2 lmfx lfxs vmsk vsms vogk vscg vstk SoCo GdFl PtFl TySh tySh Txt2 "
    b"brit levl curv expA vibA hue2 blnc blwh phfl mixr clrL nvrt post thrs grdm selc CgEd "
    b"FMsk LMsk Mtrn Mt16 Mt32 Alph artb artd abdd pths lyvr sn2P vowv OCIO".split()) | {b"hue "}
LAYER_DROP = {
    b"shmd": "layer edit times",
    b"cinf": "Photoshop version",
    b"CAI ": "content credentials",
    b"GenI": "generative AI details",
    b"TlpD": "time-lapse recording ID",
    b"extn": "export settings",
}
LAYER_PATTERNS = frozenset(b"Patt Pat2 Pat3".split())
LAYER_NESTED = frozenset(b"Layr Lr16 Lr32".split())
LAYER_EMBEDDED = frozenset(b"PlLd plLd SoLd SoLE lnkD lnk2 lnk3 lnkE".split())


def _unescape_pdf(raw):
    """Undo PDF string escapes inside Photoshop Txt2 EngineData streams."""
    simple = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}

    def repl(m):
        esc = m[1]
        if esc[:1].isdigit():
            return bytes([int(esc, 8) & 0xFF])
        return simple.get(esc, esc)

    return PDF_ESCAPE.sub(repl, raw)


def scan_binary_text(data, terms, patterns=None):
    """Return a description of any identifying text inside a binary block, or None."""
    from scrub_common import IDENTITY_PATTERNS
    if patterns is None:
        patterns = IDENTITY_PATTERNS

    # Photoshop Txt2 EngineData stores UTF-16BE inside PDF-escaped strings.
    for m in PDF_UTF16_STRING.finditer(data):
        raw = _unescape_pdf(m[1])
        text = raw[:len(raw) - len(raw) % 2].decode("utf-16-be", "replace")
        found = find_identity(text, terms, patterns)
        if found:
            return found

    utf8_runs = [m.decode("utf-8") for m in UTF8_RUN.findall(data)]
    be_runs = [m[1::2].decode("ascii") for m in re.findall(rb"(?:\0[\x20-\x7e]){3,}", data)]
    le_runs = [m[0::2].decode("ascii") for m in re.findall(rb"(?:[\x20-\x7e]\0){3,}", data)]
    runs = utf8_runs + be_runs + le_runs

    # Short runs in binary data can look like "C:/" by chance, so require 8+ chars
    # for paths/URLs, 6+ chars for emails, and 3+ chars for explicit identity terms.
    found = (
        find_identity("\n".join(r for r in runs if len(r) >= 8), terms, patterns)
        or (find_identity("\n".join(r for r in runs if len(r) >= 6), terms, EMAIL_PATTERNS)
            if any(lbl == "an email address" for lbl, _ in patterns) else None)
        or find_identity("\n".join(runs), terms, patterns=())
    )
    if found or not terms:
        return found

    # Catch non-ASCII identity terms encoded in UTF-16BE or UTF-16LE at either alignment.
    for codec in ("utf-16-be", "utf-16-le"):
        for offset in (0, 1):
            chunk = data[offset:len(data) - (len(data) - offset) % 2]
            found = find_identity(chunk.decode(codec, "replace"), terms, patterns=())
            if found:
                return found
    return None


def _parse_icc_desc(body):
    """Return (primary_names, extra_names) from an ICC desc/mluc tag body."""
    if len(body) < 12:
        raise ScrubError("contains an unreadable color profile")
    kind = body[:4]
    if kind == b"desc":
        ascii_len = struct.unpack_from(">I", body, 8)[0]
        if ascii_len == 0 or 12 + ascii_len > len(body):
            raise ScrubError("contains an unreadable color profile")
        names = [body[12:12 + ascii_len].split(b"\0", 1)[0].decode("latin-1")]
        pos = 12 + ascii_len
        if pos + 8 <= len(body):
            uni_len = struct.unpack_from(">I", body, pos + 4)[0]
            pos += 8
            if uni_len:
                if pos + 2 * uni_len > len(body):
                    raise ScrubError("contains an unreadable color profile")
                s = body[pos:pos + 2 * uni_len].decode("utf-16-be").rstrip("\0")
                if s:
                    names.append(s)
                pos += 2 * uni_len
        if pos + 3 <= len(body):
            sc_len = body[pos + 2]
            if sc_len and pos + 3 + sc_len <= len(body):
                s = body[pos + 3:pos + 3 + sc_len].split(b"\0", 1)[0].decode("latin-1")
                if s:
                    names.append(s)
        return names, []
    if kind == b"mluc":
        if len(body) < 16:
            raise ScrubError("contains an unreadable color profile")
        count, rec_size = struct.unpack_from(">II", body, 8)
        if count == 0 or rec_size < 12 or 16 + count * rec_size > len(body):
            raise ScrubError("contains an unreadable color profile")
        primary, extra = [], []
        for j in range(count):
            lang, length, start = struct.unpack_from(">2s2xII", body, 16 + j * rec_size)
            if length % 2 or start + length > len(body):
                raise ScrubError("contains an unreadable color profile")
            s = body[start:start + length].decode("utf-16-be").rstrip("\0")
            if j == 0 or lang.lower() == b"en":
                primary.append(s)
            else:
                extra.append(s)
        return primary, extra
    raise ScrubError("contains an unreadable color profile")


def check_profile(data, terms=()):
    """Raise ScrubError unless this is a clean, well-known ICC color profile."""
    if len(data) < 132:
        raise ScrubError("contains an unreadable color profile")
    hdr_size = struct.unpack_from(">I", data, 0)[0]
    if hdr_size and hdr_size != len(data):
        raise ScrubError("contains hidden data in its color profile")
    count = struct.unpack_from(">I", data, 128)[0]
    table_end = 132 + 12 * count
    if count == 0 or table_end > len(data):
        raise ScrubError("contains an unreadable color profile")

    covered = bytearray(len(data))
    covered[:table_end] = b"\1" * table_end
    primary_names, extra_names = [], []
    seen_desc = False
    for i in range(count):
        tag, offset, size = struct.unpack_from(">4sII", data, 132 + 12 * i)
        if offset < table_end or offset + size > len(data):
            raise ScrubError("contains an unreadable color profile")
        if tag in MONITOR_ICC_TAGS:
            raise ScrubError("contains monitor calibration data in its color profile; "
                             "convert the image to sRGB")
        covered[offset:offset + size] = b"\1" * size
        body = data[offset:offset + size]
        if tag in (b"desc", b"dscm"):
            if tag == b"desc":
                if seen_desc:
                    raise ScrubError("contains an unreadable color profile")
                seen_desc = True
            try:
                p, e = _parse_icc_desc(body)
            except (struct.error, UnicodeDecodeError):
                raise ScrubError("contains an unreadable color profile") from None
            primary_names += p
            extra_names += e
        elif body[:4] not in NUMERIC_ICC_TYPES:
            found = scan_binary_text(body, terms, ICC_TEXT_PATTERNS)
            if found:
                raise ScrubError(f"color profile contains {found}; convert the image to sRGB")

    if not seen_desc or not primary_names:
        raise ScrubError("contains an unreadable color profile")
    for name in primary_names:
        if not STANDARD_PROFILE.fullmatch(name):
            raise ScrubError(f"contains the color profile {name!r}, which may identify a monitor "
                             "or printer; convert the image to sRGB")
    for name in extra_names:
        found = find_identity(name, terms)
        if found:
            raise ScrubError(f"color profile contains {found}; convert the image to sRGB")
    if any(b for b, used in zip(data, covered) if not used):
        raise ScrubError("contains hidden data in its color profile")


def scrub_png(data, terms=()):
    """Scrub the bytes of a PNG file."""
    if not data.startswith(PNG_SIGNATURE):
        raise ScrubError("not a PNG file")
    out, removed = [PNG_SIGNATURE], {}
    pos, kind, first = len(PNG_SIGNATURE), None, True
    while kind != b"IEND":
        if pos + 12 > len(data):
            raise ScrubError("damaged or truncated PNG")
        length, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length
        if end > len(data):
            raise ScrubError("damaged or truncated PNG")
        chunk, body = data[pos:end], data[pos + 8:end - 4]
        if chunk[-4:] != struct.pack(">I", zlib.crc32(chunk[4:-4])):
            raise ScrubError("damaged or truncated PNG")
        if first:
            if kind != b"IHDR":
                raise ScrubError("damaged or truncated PNG")
            first = False
        if kind == b"IEND" and length != 0:
            raise ScrubError("contains hidden data in its IEND chunk")
        if kind == b"iCCP":
            _, sep, rest = body.partition(b"\0")
            if not sep or not rest or rest[0] != 0:
                raise ScrubError("contains an unreadable color profile")
            compressed = rest[1:]
            unzip = zlib.decompressobj()
            try:
                check_profile(unzip.decompress(compressed), terms)
            except zlib.error:
                raise ScrubError("contains an unreadable color profile") from None
            if unzip.unused_data:
                raise ScrubError("contains hidden data after its color profile")
            # The label is free text, so replace it.
            new = kind + b"ICC profile\0\0" + compressed
            chunk = struct.pack(">I", len(new) - 4) + new + struct.pack(">I", zlib.crc32(new))
        if kind in PNG_KEEP or kind == b"iCCP":
            out.append(chunk)
        elif kind[:1].isupper():
            raise ScrubError(f"contains an unknown required PNG chunk {kind!r}")
        else:
            removed[f"{kind.decode('latin-1')} chunk"] = None
        pos = end
    if pos != len(data):
        removed["data after the end of the image"] = None
    return Result(b"".join(out), [], list(removed))


class Reader:
    """Read a byte string from the front, refusing to run off the end."""

    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, count):
        if self.pos + count > len(self.data):
            raise ScrubError("damaged or truncated PSD")
        self.pos += count
        return self.data[self.pos - count:self.pos]

    def number(self, fmt=">I"):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def sized(self):
        """Take a block that starts with its own length."""
        return self.take(self.number())

    def left(self):
        return len(self.data) - self.pos

    def rest(self):
        return self.data[self.pos:]


def sized(data):
    return struct.pack(">I", len(data)) + data


class PsdScrubber:
    def __init__(self, terms):
        self.terms, self.names, self.removed = terms, {}, {}

    def check_text(self, data):
        """Look for identifying text inside a binary block."""
        found = scan_binary_text(data, self.terms)
        if found:
            raise ScrubError(f"a text field contains {found}")

    def check_patterns(self, data):
        """Check the names of fill patterns, but not their pixels, which can look like text."""
        r = Reader(data)
        while r.left() >= 4:
            pattern = Reader(r.sized())
            r.take(min(-len(pattern.data) % 4, r.left()))
            pattern.take(12)  # version, color mode, size
            name = pattern.take(2 * pattern.number()).decode("utf-16-be", "replace")
            self.add_name("pattern", name)

    def add_name(self, kind, name):
        name = name.rstrip("\0")
        found = find_identity(name, self.terms)
        if found:
            raise ScrubError(f"{kind} name {name!r} contains {found}; rename it")
        if name.strip():
            self.names[name] = None

    def check_channel_names(self, data, unicode=False):
        r = Reader(data)
        while r.left():
            if unicode:
                chars = r.number(">I")
                name = r.take(2 * chars).decode("utf-16-be", "replace")
            else:
                name = r.take(r.number("B")).decode("latin-1")
            self.add_name("channel", name)

    def scrub(self, data):
        r = Reader(data)
        header = r.take(26)
        if header[:4] != b"8BPS":
            raise ScrubError("not a Photoshop file")
        if header[4:6] != b"\0\1":
            raise ScrubError("large-document (PSB) files are not supported; save as PSD")
        color_table = r.sized()
        self.check_text(color_table)
        resources = self.resources(Reader(r.sized()))
        layers = self.layer_section(Reader(r.sized()))
        composite = r.rest()
        self.check_composite(composite, *struct.unpack(">HIIH", header[12:24]))
        out = header + sized(color_table) + sized(resources) + sized(layers) + composite
        return Result(out, list(self.names), list(self.removed))

    @staticmethod
    def check_composite(data, channels, height, width, depth):
        """Make sure nothing is hidden after the flattened image."""
        r = Reader(data)
        compression = r.number(">H")
        if compression == 0:
            r.take(channels * height * ((width * depth + 7) // 8))
        elif compression == 1:
            rows = channels * height
            r.take(sum(struct.unpack(f">{rows}H", r.take(2 * rows))))
        else:
            raise ScrubError("unsupported compression in the flattened image")
        if r.rest().strip(b"\0"):
            raise ScrubError("contains hidden data after the image")

    def resources(self, r):
        out = []
        while r.left():
            start = r.pos
            if r.take(4) not in (b"8BIM", b"MeSa", b"AgHg", b"PHUT", b"DCSR"):
                raise ScrubError("damaged or unsupported PSD")
            number = r.number(">H")
            name = r.take(r.number("B"))
            r.take((len(name) + 1) % 2)
            body = r.sized()
            r.take(len(body) % 2)
            raw = r.data[start:r.pos]
            if number == PSD_VERSION_INFO:
                if len(body) < 5:
                    raise ScrubError("damaged or truncated PSD")
                # Keep the "has a flattened image" flag; blank the program names.
                body = struct.pack(">I", 1) + body[4:5] + bytes(8) + struct.pack(">I", 1)
                out.append(b"8BIM" + struct.pack(">HH", number, 0) + sized(body) + bytes(len(body) % 2))
                if out[-1] != raw:
                    self.removed["Photoshop version"] = None
            elif number in PSD_DROP:
                self.removed[PSD_DROP[number]] = None
            elif number in PSD_KEEP or number == PSD_ICC_PROFILE:
                if name:
                    self.add_name("resource", name.decode("latin-1"))
                if number == PSD_ICC_PROFILE:
                    check_profile(body, self.terms)
                elif number == 1006:
                    self.check_channel_names(body, unicode=False)
                elif number == 1045:
                    self.check_channel_names(body, unicode=True)
                elif number == 2999:
                    pr = Reader(body)
                    self.add_name("clipping path", pr.take(pr.number("B")).decode("latin-1"))
                    self.check_text(pr.rest())
                else:
                    self.check_text(body)
                out.append(raw)
            else:
                raise ScrubError(f"contains an unknown Photoshop block ({number})")
        return b"".join(out)

    def layer_section(self, r):
        if not r.data:
            return b""
        out = sized(self.layer_info(r.sized()))
        if r.left() >= 4:
            out += sized(r.sized())  # global mask
        return out + self.blocks(r, align=4)

    def layer_info(self, data):
        if not data:
            return b""
        r = Reader(data)
        count = r.take(2)
        out, pixel_bytes = [count], 0
        for _ in range(abs(struct.unpack(">h", count)[0])):
            bounds, channels = r.take(16), r.number(">H")
            channel_info, blending = r.take(6 * channels), r.take(12)
            pixel_bytes += sum(n for _, n in struct.iter_unpack(">hI", channel_info))
            extra = Reader(r.sized())
            settings = sized(extra.sized()) + sized(extra.sized())  # mask, blending ranges
            start = extra.pos
            name = extra.take(extra.number("B"))
            extra.take(-(len(name) + 1) % 4)
            self.add_name("layer", name.decode("latin-1"))
            settings += extra.data[start:extra.pos] + self.blocks(extra, align=2)
            out += (bounds, struct.pack(">H", channels), channel_info, blending, sized(settings))
        out.append(r.take(pixel_bytes))
        if r.rest().strip(b"\0"):
            raise ScrubError("contains hidden data after its layers")
        result = b"".join(out)
        pad = r.rest()
        if (len(result) + len(pad)) % 2:
            pad = bytes(len(result) % 2)
        return result + pad

    def blocks(self, r, align):
        out = []
        while r.left():
            if r.left() < 12 and not r.rest().strip(b"\0"):
                out.append(r.rest())
                break
            signature, key = r.take(4), r.take(4)
            if signature not in (b"8BIM", b"8B64"):
                raise ScrubError("damaged or unsupported PSD")
            body = r.sized()
            r.take(min(-len(body) % align, r.left()))
            if key in LAYER_DROP:
                self.removed[LAYER_DROP[key]] = None
                continue
            if key in LAYER_EMBEDDED and body:
                raise ScrubError("contains a smart object, which holds or links to another file; "
                                 "rasterize it")
            if key in LAYER_NESTED:
                body = self.layer_info(body)
            elif key == b"luni":
                length = struct.unpack_from(">I", body)[0]
                self.add_name("layer", body[4:4 + 2 * length].decode("utf-16-be", "replace"))
            elif key in LAYER_PATTERNS:
                self.check_patterns(body)
            elif key in LAYER_KEEP or key in LAYER_EMBEDDED:
                self.check_text(body)
            else:
                raise ScrubError(f"contains an unknown Photoshop layer block {key!r}")
            out += signature, key, sized(body), bytes(-len(body) % align)
        return b"".join(out)


def scrub_psd(data, terms=()):
    """Scrub the bytes of a Photoshop file."""
    try:
        return PsdScrubber(terms).scrub(data)
    except struct.error:
        raise ScrubError("damaged or truncated PSD") from None
