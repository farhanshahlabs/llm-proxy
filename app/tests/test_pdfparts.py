"""PDF attachments -> text + page images (needs poppler's pdftoppm/pdftotext, as in the Docker image)."""
import base64
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pdfparts  # noqa: E402


def tiny_pdf(text="Invoice 42"):
    """A minimal valid one-page PDF showing `text` (built by hand: no PDF library needed)."""
    stream = b"BT /F1 24 Tf 40 100 Td (" + text.encode() + b") Tj ET"
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)


def body_with(pdf):
    return {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "file", "file": {"filename": "a.pdf",
                                  "file_data": "data:application/pdf;base64," + base64.b64encode(pdf).decode()}}]}]}


class TestPdfParts(unittest.TestCase):
    def test_requests_without_pdfs_are_untouched(self):
        body = {"messages": [{"role": "user", "content": "hi"}]}
        self.assertIs(pdfparts.expand(body), body)

    @unittest.skipUnless(pdfparts.tools_available(), "poppler (pdftoppm, pdftotext) not installed")
    def test_pdf_becomes_text_and_page_images(self):
        parts = pdfparts.expand(body_with(tiny_pdf()))["messages"][0]["content"]
        self.assertEqual([p["type"] for p in parts], ["text", "text", "image_url"])
        self.assertIn("Invoice 42", parts[1]["text"])
        self.assertTrue(parts[2]["image_url"]["url"].startswith("data:image/png;base64,"))

    @unittest.skipIf(pdfparts.tools_available(), "poppler is installed")
    def test_without_poppler_a_clear_error(self):
        with self.assertRaises(pdfparts.PdfError):
            pdfparts.expand(body_with(tiny_pdf()))


if __name__ == "__main__":
    unittest.main()
