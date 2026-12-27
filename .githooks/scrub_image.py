"""Strip identifying metadata from PNG and Photoshop (PSD) files.

Pixels, layers and layer effects are copied byte for byte. Known metadata is
dropped. Anything unrecognized raises ScrubError, because it might be metadata
or it might be part of the picture, and only a person can tell.
"""

import re
import struct
import zlib

from scrub_common import Result, ScrubError, find_identity

# Color profiles that ship with software. Others may be calibrations that name
# a particular monitor or printer.
STANDARD_PROFILES = (
    "sRGB", "Adobe RGB (1998)", "Apple RGB", "ColorMatch RGB", "Display P3", "Image P3",
    "ProPhoto RGB", "Generic RGB", "Generic Gray", "Dot Gain ", "Gray Gamma ",
    "U.S. Web Coated (SWOP) v2", "Coated FOGRA39",
)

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


def check_profile(data):
    """Raise ScrubError unless this is a well-known ICC color profile."""
    name = None
    try:
        for i in range(struct.unpack_from(">I", data, 128)[0]):
            tag, offset, size = struct.unpack_from(">4sII", data, 132 + 12 * i)
            text = data[offset:offset + size]
            if tag == b"desc" and text[:4] == b"desc":
                name = text[12:].split(b"\0")[0].decode("latin-1")
            elif tag == b"desc" and text[:4] == b"mluc":
                length, start = struct.unpack_from(">II", text, 20)
                name = text[start:start + length].decode("utf-16-be")
    except (struct.error, UnicodeDecodeError):
        pass
    if name is None:
        raise ScrubError("contains an unreadable color profile")
    if not name.startswith(STANDARD_PROFILES):
        raise ScrubError(f"contains the color profile {name!r}, which may identify a monitor "
                         "or printer; convert the image to sRGB")


def scrub_png(data, terms=()):
    """Scrub the bytes of a PNG file."""
    if not data.startswith(PNG_SIGNATURE):
        raise ScrubError("not a PNG file")
    out, removed = [PNG_SIGNATURE], {}
    pos, kind = len(PNG_SIGNATURE), None
    while kind != b"IEND":
        if pos + 12 > len(data):
            raise ScrubError("damaged or truncated PNG")
        length, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length
        chunk, body = data[pos:end], data[pos + 8:end - 4]
        if chunk[-4:] != struct.pack(">I", zlib.crc32(chunk[4:-4])):
            raise ScrubError("damaged or truncated PNG")
        if kind == b"iCCP":
            compressed = body.partition(b"\0")[2][1:]
            unzip = zlib.decompressobj()
            try:
                check_profile(unzip.decompress(compressed))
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
        ascii_runs = re.findall(rb"[\x20-\x7e]{3,}", data)
        wide_runs = [m[1::2] for m in re.findall(rb"(?:\0[\x20-\x7e]){3,}", data)]
        runs = [r.decode("ascii") for r in ascii_runs + wide_runs]
        # Short runs in binary data can look like "C:/" by chance.
        found = (find_identity("\n".join(r for r in runs if len(r) >= 8), self.terms)
                 or find_identity("\n".join(runs), self.terms, patterns=()))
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
            found = find_identity(name, self.terms)
            if found:
                raise ScrubError(f"pattern name {name!r} contains {found}; rename the pattern")

    def add_layer_name(self, name):
        name = name.rstrip("\0")
        found = find_identity(name, self.terms)
        if found:
            raise ScrubError(f"layer name {name!r} contains {found}; rename the layer")
        if name.strip():
            self.names[name] = None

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
                # Keep the "has a flattened image" flag; blank the program names.
                body = struct.pack(">I", 1) + body[4:5] + bytes(8) + struct.pack(">I", 1)
                out.append(b"8BIM" + struct.pack(">HH", number, 0) + sized(body) + b"\0")
                if out[-1] != raw:
                    self.removed["Photoshop version"] = None
            elif number in PSD_DROP:
                self.removed[PSD_DROP[number]] = None
            elif number in PSD_KEEP or number == PSD_ICC_PROFILE:
                self.check_text(name)
                if number == PSD_ICC_PROFILE:
                    check_profile(body)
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
            self.add_layer_name(name.decode("latin-1"))
            settings += extra.data[start:extra.pos] + self.blocks(extra, align=1)
            out += (bounds, struct.pack(">H", channels), channel_info, blending, sized(settings))
        out.append(r.take(pixel_bytes))
        if r.rest().strip(b"\0"):
            raise ScrubError("contains hidden data after its layers")
        return b"".join(out) + r.rest()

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
                self.add_layer_name(body[4:4 + 2 * length].decode("utf-16-be", "replace"))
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
