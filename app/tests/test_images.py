"""Tests for images.py: metadata stripping on hand-built JPEG, PNG and WebP files (the result must still parse: PNG
CRCs valid, JPEG markers intact, WebP RIFF size right), refusing what can't be cleaned, describing an image with a
fake vision model, and the send / describe / keep-local decision.

Run from app/:  python -m unittest tests.test_images"""
import base64
import json
import os
import struct
import sys
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from privacykit import gatekeeper  # noqa: E402
from privacykit import images  # noqa: E402
from privacykit import sanitize  # noqa: E402
from privacykit import vault  # noqa: E402


def data_url(raw, mime="image/png"):
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode())


def decode(url):
    return images.decode_data_url(url)[1]


# --- PNG ---------------------------------------------------------------------------------------------------------

def make_png(extra_before_idat=(), extra_after_idat=()):
    ihdr = struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0)                 # 2x1 RGB
    idat = zlib.compress(b"\x00\xff\x00\x00\x00\x00\xff")
    chunks = [(b"IHDR", ihdr)] + list(extra_before_idat) + [(b"IDAT", idat)] + list(extra_after_idat) + [(b"IEND", b"")]
    return images.PNG_SIG + b"".join(images.png_chunk(t, d) for t, d in chunks)


PNG_META = [(b"tEXt", b"Author\x00Aino Testinen"), (b"iTXt", b"XML:com.adobe.xmp\x00\x00\x00\x00\x00<x:xmpmeta/>"),
            (b"zTXt", b"Comment\x00\x00" + zlib.compress(b"Esimerkkikatu 12")), (b"eXIf", b"MM\x00*\x00\x00\x00\x08GPS"),
            (b"tIME", struct.pack(">HBBBBB", 2026, 12, 20, 7, 1, 2)), (b"pHYs", struct.pack(">IIB", 2835, 2835, 1)),
            (b"prVt", b"private ancillary data"), (b"sRGB", b"\x00")]


class PngTest(unittest.TestCase):
    def test_strips_text_exif_time_and_unknown_ancillary(self):
        raw = make_png(PNG_META, [(b"tEXt", b"Comment\x00late text")])
        out = decode(images.strip_image_metadata(data_url(raw)))
        chunks = images.png_chunks(out)                                    # raises on any bad CRC
        self.assertEqual([t for t, _ in chunks], [b"IHDR", b"pHYs", b"sRGB", b"IDAT", b"IEND"])
        self.assertEqual(dict(chunks)[b"IDAT"], dict(images.png_chunks(raw))[b"IDAT"])
        for leak in (b"Aino", b"xmpmeta", b"GPS", b"private", b"late text"):
            self.assertNotIn(leak, out)
        self.assertEqual(zlib.decompress(dict(chunks)[b"IDAT"]), b"\x00\xff\x00\x00\x00\x00\xff")

    def test_further_frames_of_an_animation_go(self):
        raw = make_png([(b"acTL", b"\x00\x00\x00\x02\x00\x00\x00\x00")], [(b"fcTL", b"x" * 26), (b"fdAT", b"\x00\x00\x00\x01secret"), (b"VENd", b"x")])
        out = decode(images.strip_image_metadata(data_url(raw)))
        self.assertEqual([t for t, _ in images.png_chunks(out)], [b"IHDR", b"IDAT", b"IEND"])

    def test_clean_png_unchanged(self):
        raw = make_png()
        self.assertEqual(decode(images.strip_image_metadata(data_url(raw))), raw)

    def test_bad_crc_and_truncation_refused(self):
        raw = bytearray(make_png(PNG_META))
        raw[40] ^= 0xFF
        with self.assertRaises(ValueError):
            images.strip_image_metadata(data_url(bytes(raw)))
        with self.assertRaises(ValueError):
            images.strip_image_metadata(data_url(make_png()[:-6]))


# --- JPEG --------------------------------------------------------------------------------------------------------

def seg(marker, payload):
    return bytes((0xFF, marker)) + struct.pack(">H", len(payload) + 2) + payload


SCAN = b"\x12\x34\xff\x00\x56\xff\xd0\x78\x9a\xff\xd1\xbc"                    # entropy data with stuffing + RST


def make_jpeg():
    return (b"\xff\xd8"
            + seg(0xE0, b"JFIF\x00\x01\x02\x00\x00\x01\x00\x01\x01\x02" + b"thumbs")     # with a thumbnail of 1x2 pixels
            + seg(0xE0, b"JFXX\x00\x10another thumb")
            + seg(0xE1, b"Exif\x00\x00MM\x00*GPSLatitude 60.123456")
            + seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta>Aino</x:xmpmeta>")
            + seg(0xE2, b"ICC_PROFILE\x00\x01\x01fakeicc")
            + seg(0xE2, b"FPXR\x00\x00flashpix")
            + seg(0xED, b"Photoshop 3.0\x008BIM iptc byline")
            + b"\xff"                                                       # a fill byte before the next marker
            + seg(0xFE, b"taken at Esimerkkikatu 12")
            + seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x01")
            + seg(0xDB, b"\x00" + bytes(range(64)))
            + seg(0xC0, b"\x08\x00\x01\x00\x02\x01\x01\x11\x00")
            + seg(0xC4, b"\x00" + b"\x00" * 16)
            + seg(0xDA, b"\x01\x01\x00\x00\x3f\x00")
            + SCAN + b"\xff\xd9")


def jpeg_markers(data):
    """Markers up to SOS, by walking the segments (fails on a broken structure)."""
    assert data[:2] == b"\xff\xd8"
    i, out = 2, []
    while True:
        assert data[i] == 0xFF, "marker expected at %d" % i
        m = data[i + 1]
        out.append(m)
        n = struct.unpack(">H", data[i + 2:i + 4])[0]
        if m == 0xDA:
            return out, data[i + 2 + n:]
        i += 2 + n


class JpegTest(unittest.TestCase):
    def test_strips_exif_xmp_iptc_comments_keeps_structure(self):
        out = decode(images.strip_image_metadata(data_url(make_jpeg(), "image/jpeg")))
        markers, rest = jpeg_markers(out)
        self.assertEqual(markers, [0xE0, 0xE2, 0xEE, 0xDB, 0xC0, 0xC4, 0xDA])
        self.assertEqual(rest, SCAN + b"\xff\xd9")
        for leak in (b"Exif", b"GPS", b"xmpmeta", b"Aino", b"FPXR", b"8BIM", b"Esimerkkikatu", b"thumb"):
            self.assertNotIn(leak, out)
        self.assertIn(b"ICC_PROFILE", out)

    def test_trailers_after_eoi_dropped_and_progressive_segments_walked(self):
        second = b"\xff\xd8" + seg(0xE1, b"Exif\x00\x00GPS secondary") + seg(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x01\xff\xd9"
        progressive = make_jpeg()[:-2] + seg(0xC4, b"\x10" + b"\x00" * 16) + seg(0xFE, b"comment between scans") \
            + seg(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x55\xff\x00\x66" + b"\xff\xd9"
        out = images.strip_jpeg(progressive + second + b"ftypmp42 motion photo")
        self.assertTrue(out.endswith(b"\x55\xff\x00\x66\xff\xd9"))
        self.assertEqual(out.count(b"\xff\xd9"), 1)
        for leak in (b"GPS", b"secondary", b"comment between", b"ftyp"):
            self.assertNotIn(leak, out)
        self.assertIn(seg(0xC4, b"\x10" + b"\x00" * 16), out)
        self.assertIn(SCAN, out)

    def test_broken_jpeg_refused(self):
        raw = make_jpeg()
        for bad in (raw[:20], raw[:2] + b"\x00" + raw[3:], b"\xff\xd8\xff\xe1\x00\x01", raw[:-2]):
            with self.assertRaises(ValueError):
                images.strip_jpeg(bad)


# --- WebP --------------------------------------------------------------------------------------------------------

def riff_chunk(fourcc, data):
    return fourcc + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")


def make_webp():
    vp8x = bytes((0x20 | 0x08 | 0x04, 0, 0, 0)) + b"\x01\x00\x00" + b"\x00\x00\x00"   # ICC + EXIF + XMP, 2x1
    body = (b"WEBP" + riff_chunk(b"VP8X", vp8x) + riff_chunk(b"ICCP", b"fakeicc")
            + riff_chunk(b"VP8L", b"\x2f\x01\x00\x00\x00") + riff_chunk(b"EXIF", b"MM\x00*GPS 60.12")
            + riff_chunk(b"XMP ", b"<x:xmpmeta>Aino</x:xmpmeta>"))
    return b"RIFF" + struct.pack("<I", len(body)) + body


class WebpTest(unittest.TestCase):
    def test_strips_exif_xmp_and_flags(self):
        out = decode(images.strip_image_metadata(data_url(make_webp(), "image/webp")))
        self.assertEqual(struct.unpack("<I", out[4:8])[0], len(out) - 8)
        chunks = images.webp_chunks(out)
        self.assertEqual([c for c, _ in chunks], [b"VP8X", b"ICCP", b"VP8L"])
        flags = chunks[0][1][0]
        self.assertEqual(flags & 0x0C, 0)
        self.assertEqual(flags & 0x20, 0x20)
        self.assertEqual(dict(chunks)[b"VP8L"], b"\x2f\x01\x00\x00\x00")       # odd length, padding kept
        for leak in (b"GPS", b"Aino", b"EXIF", b"XMP "):
            self.assertNotIn(leak, out)

    def test_an_animation_is_refused_and_unknown_parts_go(self):
        def webp(*parts):
            body = b"WEBP" + b"".join(riff_chunk(*p) for p in parts)
            return data_url(b"RIFF" + struct.pack("<I", len(body)) + body, "image/webp")
        with self.assertRaises(ValueError):
            images.strip_image_metadata(webp((b"VP8X", b"\x02" + b"\x00" * 9), (b"ANIM", b"\x00" * 6), (b"ANMF", b"\x00" * 24)))
        self.assertNotIn(b"Aino", decode(images.strip_image_metadata(webp((b"VP8L", b"\x2f\x01\x00\x00\x00"), (b"NOTE", b"Aino")))))

    def test_truncated_webp_refused(self):
        raw = make_webp()
        bad = raw[:4] + struct.pack("<I", len(raw)) + raw[8:40]
        with self.assertRaises(ValueError):
            images.strip_image_metadata(data_url(bad, "image/webp"))


class RefuseTest(unittest.TestCase):
    def test_refuses_what_it_cannot_clean(self):
        for bad in ("https://example.com/cat.png", "data:image/png,notbase64", "data:image/png;base64,@@@",
                    data_url(b"GIF89a\x01\x00\x01\x00", "image/gif"), data_url(b"\x00\x00\x00\x18ftypheic"), None):
            with self.assertRaises(ValueError, msg=repr(bad)[:60]):
                images.strip_image_metadata(bad)

    def test_format_comes_from_the_bytes_not_the_label(self):
        out = images.strip_image_metadata(data_url(make_png(PNG_META), "image/jpeg"))
        self.assertTrue(out.startswith("data:image/png;base64,"))


# --- describing and deciding ------------------------------------------------------------------------------------

def says(text, finish="stop"):
    return {"text": text, "finish": finish, "by": "eye on m1"}


def read_number(url):
    """As an eye would: compares the dots of the picture with the digits."""
    chunks = dict(images.png_chunks(decode(url)))
    width = struct.unpack(">I", chunks[b"IHDR"][:4])[0]
    raw, dot = zlib.decompress(chunks[b"IDAT"]), images._DOT
    rows = [raw[y * dot * (width + 1) + 1:][:width][dot // 2::dot] for y in range(2, 9)]
    bits = ["".join("1" if v < 128 else "0" for v in row) for row in rows]
    return "".join(str(images._DIGITS.index(" ".join(r[x:x + 5] for r in bits))) for x in range(2, len(bits[0]) - 2, 7))


class DescribeTest(unittest.TestCase):
    def test_describe_sends_image_and_prompt(self):
        seen = {}

        def ask_vision(messages, max_tokens, timeout):
            seen.update(messages=messages, max_tokens=max_tokens, timeout=timeout)
            return says("<think></think>\nSEEN: yes\nText: Living room\nLayout: a dashboard with one card.\n**COMPLETE: Yes.**\n")

        url = data_url(make_png())
        text, who = images.describe_image(ask_vision, url, timeout=30)
        self.assertEqual((text, who), ("Text: Living room\nLayout: a dashboard with one card.", "eye on m1"))
        parts = seen["messages"][0]["content"]
        self.assertIn("ALL visible text", parts[0]["text"])
        self.assertEqual(parts[1], {"type": "image_url", "image_url": {"url": url}})
        self.assertEqual(seen["timeout"], 30)

    def test_unfinished_reasoning_refused(self):
        with self.assertRaises(ValueError):
            images.describe_image(lambda *a: says("<think>The image shows Sara's"), data_url(make_png()))

    def test_a_reading_that_is_not_provably_whole_is_refused(self):
        whole = "SEEN: yes\nA letter.\nCOMPLETE: yes"
        self.assertEqual(images.describe_image(lambda *a: says(whole), data_url(make_png()))[0], "A letter.")
        for answer in (says(whole, "length"), says(whole, None), says("I can't see any image."), says("A letter."), says(""), says(None),
                       says("SEEN: no\nCOMPLETE: yes"), says("SEEN: yes\nA letter."), says("SEEN: yes\nA letter.\nCOMPLETE: no"),
                       says("A letter.\nCOMPLETE: yes"), says("SEEN: yes")):
            with self.assertRaises(ValueError, msg=answer):
                images.describe_image(lambda *a, answer=answer: answer, data_url(make_png()))

    def test_only_who_reads_the_test_picture_can_see(self):
        shown = []

        def eye(messages, max_tokens, timeout):
            url = messages[0]["content"][1]["image_url"]["url"]
            shown.append(url)
            return says(" ".join(read_number(url)))         # "4 0 7 1 9 3"
        self.assertEqual(images.can_see(eye), "eye on m1")
        self.assertEqual(images.can_see(eye), "eye on m1")
        self.assertNotEqual(shown[0], shown[1])             # never the same number: it can't be learned
        self.assertIsNone(images.can_see(lambda *a: says("The picture shows the number 123456.")))
        self.assertIsNone(images.can_see(lambda *a: says(None)))

    def test_every_digit_is_drawn(self):
        for n in ("012345", "678901"):
            self.assertEqual(read_number(images.number_picture(n)), n)

    def test_describe_refuses_links_and_propagates_errors(self):
        with self.assertRaises(ValueError):
            images.describe_image(lambda *a: "x", "https://example.com/a.png")

        def down(*_a):
            raise ConnectionError("M5 offline")

        with self.assertRaises(ConnectionError):
            images.describe_image(down, data_url(make_png()))


def fake_gk(items=(), fail=False):
    def ask(messages, max_tokens, timeout):
        if fail:
            raise TimeoutError("M5 busy")
        chunk = messages[-1]["content"]
        found = [{"text": t, "type": k} for t, k in items if t in chunk]
        return json.dumps({"verdict": "anonymise" if found else "send", "items": found})
    return gatekeeper.Gatekeeper(ask, {})


class VerdictTest(unittest.TestCase):
    plain = "Text: Living room, Kitchen, 21.5 °C\nLayout: a Home Assistant dashboard with two thermostat cards."

    def test_nothing_sensitive_sends_original(self):
        self.assertEqual(images.image_verdict(self.plain, sanitize, fake_gk()), ("send_original", self.plain))

    def test_model_finding_sends_description_only(self):
        desc = "Text: Sara's room\nLayout: a light card for Sara's room."
        decision, text = images.image_verdict(desc, sanitize, fake_gk([("Sara", "person")]))
        self.assertEqual(decision, "send_description")
        self.assertNotIn("Sara", text)
        self.assertIn("[person]", text)

    def test_code_finding_with_vault_session(self):
        desc = "Text: Router admin 192.168.40.1, password: Hunter2-Example-99, owner Sara"
        session = vault.Vault(None).session("img")
        r = images.image_review(desc, sanitize, fake_gk([("Sara", "person")]), session=session)
        self.assertEqual(r["decision"], "send_description")
        for leak in ("192.168.40.1", "Hunter2-Example-99", "Sara"):
            self.assertNotIn(leak, r["description"])
        self.assertIn("__PERSON_1__", r["description"])

    def test_failures_keep_local(self):
        self.assertEqual(images.image_verdict(self.plain, sanitize, fake_gk(fail=True)), ("keep_local", ""))
        self.assertEqual(images.image_verdict("", sanitize, fake_gk()), ("keep_local", ""))
        self.assertEqual(images.image_verdict(None, sanitize, fake_gk()), ("keep_local", ""))

    def test_private_key_in_image_keeps_local(self):
        pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"
        self.assertEqual(images.image_verdict("Text:\n" + pem, sanitize, fake_gk())[0], "keep_local")

    def test_without_gatekeeper_fails_closed_unless_turned_off(self):
        self.assertEqual(images.image_verdict(self.plain, sanitize, None), ("keep_local", ""))
        self.assertEqual(images.image_verdict(self.plain, sanitize, None, model_check=False)[0], "send_original")
        self.assertEqual(images.image_verdict("password: Hunter2-Example-99", sanitize, None,
                                              model_check=False)[0], "send_description")


if __name__ == "__main__":
    unittest.main()
