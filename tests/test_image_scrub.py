"""Tests for the PNG and Photoshop scrubbers. Run: python -m unittest discover -s tests"""

import os
import struct
import subprocess
import unittest
import zlib

from test_step_scrub import ROOT, HookTestCase  # also puts .githooks on the path

from scrub import scrubber_for
from scrub_common import ScrubError
from scrub_image import PNG_SIGNATURE, scrub_png, scrub_psd


def icc(name, wide=False):
    """Build a minimal ICC profile with the given description."""
    if wide:
        text = name.encode("utf-16-be")
        desc = b"mluc" + struct.pack(">IIIHHII", 0, 1, 12, 0x656E, 0x5553, len(text), 28) + text
    else:
        desc = b"desc" + struct.pack(">II", 0, len(name) + 1) + name.encode() + b"\0"
    return bytes(128) + struct.pack(">I4sII", 1, b"desc", 144, len(desc)) + desc


def chunk(kind, body=b""):
    return (struct.pack(">I", len(body)) + kind + body
            + struct.pack(">I", zlib.crc32(kind + body)))


IHDR = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
PIXELS = chunk(b"gAMA", bytes(4)) + chunk(b"pHYs", bytes(9)) + chunk(b"IDAT", zlib.compress(bytes(4)))
IEND = chunk(b"IEND")
CLEAN_PNG = PNG_SIGNATURE + IHDR + PIXELS + IEND


def png(*extra, tail=b""):
    return PNG_SIGNATURE + IHDR + b"".join(extra) + PIXELS + IEND + tail


def iccp(label, profile, tail=b""):
    return chunk(b"iCCP", label + b"\0\0" + zlib.compress(profile) + tail)


class PngTests(unittest.TestCase):
    def test_removes_metadata_and_keeps_the_picture(self):
        data = png(chunk(b"tEXt", b"Author\0SECRET"), chunk(b"zTXt", b"x\0\0SECRET"),
                   chunk(b"iTXt", b"XML:com.adobe.xmp\0SECRET"), chunk(b"eXIf", b"SECRET"),
                   chunk(b"tIME", bytes(7)), chunk(b"prVt", b"SECRET"), tail=b"SECRET")
        result = scrub_png(data)
        self.assertEqual(result.data, CLEAN_PNG)
        self.assertEqual(result.removed, [
            "tEXt chunk", "zTXt chunk", "iTXt chunk", "eXIf chunk", "tIME chunk", "prVt chunk",
            "data after the end of the image"])
        self.assertEqual(scrub_png(CLEAN_PNG).data, CLEAN_PNG)

    def test_standard_color_profile_is_kept_but_its_label_is_not(self):
        for wide in (False, True):
            profile = icc("sRGB IEC61966-2.1", wide)
            out = scrub_png(png(iccp(b"SECRET", profile))).data
            self.assertEqual(out, png(iccp(b"ICC profile", profile)))
            self.assertEqual(scrub_png(out).data, out)

    def test_refuses_what_it_cannot_verify(self):
        cases = {
            "not a png": b"GIF89a",
            "truncated": CLEAN_PNG[:-6],
            "no end": CLEAN_PNG[:-12],
            "bad checksum": CLEAN_PNG.replace(b"gAMA\0", b"gAMA\1"),
            "unknown required chunk": png(chunk(b"ZZZZ")),
            "monitor profile": png(iccp(b"x", icc("DELL U2720Q SECRET"))),
            "unreadable profile": png(iccp(b"x", b"junk")),
            "damaged profile": png(chunk(b"iCCP", b"x\0\0junk")),
            "data hidden after profile": png(iccp(b"x", icc("sRGB"), tail=b"SECRET")),
        }
        for label, data in cases.items():
            with self.subTest(label), self.assertRaises(ScrubError):
                scrub_png(data)


def sized(data):
    return struct.pack(">I", len(data)) + data


def wide(text):
    return struct.pack(">I", len(text)) + text.encode("utf-16-be")


def resource(number, body, name=b""):
    label = bytes([len(name)]) + name
    return (b"8BIM" + struct.pack(">H", number) + label + bytes(len(label) % 2)
            + sized(body) + bytes(len(body) % 2))


def block(key, body):
    return b"8BIM" + key + sized(body)


LAYER_PIXELS = b"\0\0\x11" * 3
COMPOSITE = b"\0\0\x22\x33\x44"
VERSION = resource(1057, struct.pack(">IB", 1, 1) + bytes(8) + struct.pack(">I", 1))
RESOLUTION = resource(1005, bytes(16))


def layer_info(name="Layer 1", blocks=b"", pixels=LAYER_PIXELS):
    label = bytes([len(name)]) + name.encode("latin-1", "replace")
    extra = sized(b"") + sized(b"") + label + bytes(-len(label) % 4)
    extra += block(b"luni", wide(name) + bytes(2 * (len(name) % 2))) + blocks
    record = struct.pack(">4iH", 0, 0, 1, 1, 3)
    record += b"".join(struct.pack(">hI", i, 3) for i in range(3))
    record += b"8BIMnorm" + bytes([255, 0, 0, 0]) + sized(extra)
    info = struct.pack(">h", 1) + record + pixels
    return info + bytes(len(info) % 2)


def psd(resources=VERSION + RESOLUTION, info=None, doc_blocks=b"", composite=COMPOSITE):
    layers = sized(layer_info() if info is None else info) + sized(b"") + doc_blocks
    return (b"8BPS" + struct.pack(">H6xHIIHH", 1, 3, 1, 1, 8, 3) + sized(b"")
            + sized(resources) + sized(layers) + composite)


def pattern(name, pixels=b""):
    return block(b"Patt", sized(bytes(12) + wide(name) + pixels + bytes(-len(pixels) % 4)))


class PsdTests(unittest.TestCase):
    def test_pattern_pixels_that_look_like_text_are_not_a_problem(self):
        data = psd(doc_blocks=pattern("Dots", b"7<69>A://:@4$ C:/abcdefg"))
        self.assertEqual(scrub_psd(data).data, data)

    def test_clean_file_is_unchanged(self):
        result = scrub_psd(psd())
        self.assertEqual(result.data, psd())
        self.assertEqual((result.names, result.removed), (["Layer 1"], []))

    def test_removes_metadata_and_keeps_the_picture(self):
        version = struct.pack(">IB", 1, 1) + wide("SECRET") + wide("SECRET") + struct.pack(">I", 1)
        printer = "\\\\SECRET\\HP LaserJet".encode("utf-16-be")
        dirty = psd(
            resources=resource(1060, b"<x:xmpmeta>SECRET</x:xmpmeta>") + resource(1082, printer)
            + resource(1085, b"SECRET!") + resource(1036, b"SECRET jpeg")
            + resource(1057, version) + resource(1058, b"MM SECRET") + resource(1028, b"SECRET")
            + resource(1086, b"C:\\SECRET", name=b"SECRET") + RESOLUTION,
            info=layer_info(blocks=block(b"lyid", bytes(4)) + block(b"shmd", b"layerXMP SECRET!")
                            + block(b"fxrp", bytes(16))),
            doc_blocks=block(b"cinf", b"SECRET 1") + block(b"CAI ", b"SECRET 1") + block(b"extn", b"SECRET 1") + block(b"Patt", b""))
        clean = psd(
            info=layer_info(blocks=block(b"lyid", bytes(4)) + block(b"fxrp", bytes(16))),
            doc_blocks=block(b"Patt", b""))
        result = scrub_psd(dirty)
        self.assertEqual(result.data, clean)
        for removed in ("XMP and edit history", "printer settings", "thumbnail", "EXIF", "IPTC",
                        "autosave path", "Photoshop version", "content credentials", "layer edit times"):
            self.assertIn(removed, result.removed)

    def test_scrubs_layers_of_16_bit_files(self):
        def nested(blocks):
            body = layer_info(blocks=blocks)
            return psd(info=b"", doc_blocks=block(b"Lr16", body) + bytes(-len(body) % 4))
        self.assertEqual(scrub_psd(nested(block(b"shmd", b"SECRET!!"))).data, nested(b""))

    def test_files_without_layers(self):
        data = psd()[:26] + sized(b"") + sized(RESOLUTION) + sized(b"") + COMPOSITE
        self.assertEqual(scrub_psd(data).data, data)

    def test_blocks_identity_in_kept_text(self):
        cases = {
            "layer name": psd(info=layer_info("JDoe logo")),
            "unicode layer name": psd(info=layer_info("zo\u00eb logo")),
            "text layer": psd(info=layer_info(blocks=block(b"TySh", b"\0" + wide("by jdoe!")[3:]))),
            "path in effect": psd(info=layer_info(blocks=block(b"lfx2", b"C:\\work\\a.pat "))),
            "pattern name": psd(doc_blocks=pattern("jdoe dots")),
            "channel name": psd(resources=resource(1006, b"\x04jdoe")),
            "saved path name": psd(resources=resource(2000, bytes(26), name=b"jdoe")),
        }
        for label, data in cases.items():
            with self.subTest(label), self.assertRaisesRegex(ScrubError, "contains"):
                scrub_psd(data, ["jdoe", "zo\u00eb"])

    def test_refuses_what_it_cannot_verify(self):
        cases = {
            "not a psd": b"\x89PNG",
            "psb": psd().replace(b"8BPS\0\1", b"8BPS\0\2"),
            "truncated": psd()[:-1],
            "truncated in layers": psd()[:120],
            "unknown resource": psd(resources=resource(4242, b"SECRET")),
            "unknown layer block": psd(info=layer_info(blocks=block(b"zzzz", b"SECRET"))),
            "smart object": psd(doc_blocks=block(b"lnk2", b"SECRET")),
            "monitor profile": psd(resources=resource(1039, icc("DELL U2720Q SECRET"))),
            "data after image": psd(composite=COMPOSITE + b"SECRET"),
            "data after layers": psd(info=layer_info(pixels=LAYER_PIXELS + b"SECRET")),
            "zipped image": psd(composite=b"\0\2SECRET"),
        }
        for label, data in cases.items():
            with self.subTest(label), self.assertRaises(ScrubError):
                scrub_psd(data)

    def test_standard_color_profile_is_kept(self):
        data = psd(resources=resource(1039, icc("Adobe RGB (1998)")))
        self.assertEqual(scrub_psd(data).data, data)


class ImageHookTests(HookTestCase):
    def test_images_are_scrubbed_on_commit(self):
        self.write("a.PNG", png(chunk(b"tEXt", b"Author\0SECRET")))
        self.write("b.psd", psd(resources=resource(1082, b"SECRET") + VERSION + RESOLUTION))
        self.git("add", ".")
        self.assertIn("printer settings", self.git("commit", "-m", "x"))
        for name, clean in (("a.PNG", CLEAN_PNG), ("b.psd", psd())):
            self.assertEqual(self.committed(name), clean)
            self.assertEqual(self.read(name), clean)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_smart_object_blocks_the_commit(self):
        self.write("b.psd", psd(doc_blocks=block(b"lnk2", b"SECRET")))
        self.git("add", ".")
        self.assertIn("smart object", self.git("commit", "-m", "x", ok=False))


class RepositoryTests(unittest.TestCase):
    def test_every_tracked_file_is_already_clean(self):
        r = subprocess.run(("git", "ls-files", "-z"), cwd=ROOT, stdout=subprocess.PIPE)
        for path in filter(None, r.stdout.decode().split("\0")):
            scrubber = scrubber_for(path)
            if scrubber:
                with self.subTest(path), open(os.path.join(ROOT, path), "rb") as f:
                    data = f.read()
                    self.assertTrue(scrubber(data).data == data, "not clean")


if __name__ == "__main__":
    unittest.main()
