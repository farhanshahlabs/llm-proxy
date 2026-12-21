"""PDF attachments for vision models (IDEAS 7).

OpenAI-style clients attach a PDF as a content part {"type": "file", "file": {"file_data": "data:application/pdf;
base64,...", "filename": ...}} (or "input_file"). Local model servers don't read PDFs, so the proxy turns each one
into its text (one text part) and its first pages as images (image_url parts), which any vision model can read.

Rendering uses poppler's `pdftoppm` / `pdftotext` command-line tools (included in the Docker image; on a Mac:
`brew install poppler`). Without them a request with a PDF gets a clear 400 instead of being silently dropped.
"""
import base64
import os
import shutil
import subprocess
import tempfile

MAX_PAGES = int(os.environ.get("LLM_PROXY_PDF_MAX_PAGES") or 20)
DPI = int(os.environ.get("LLM_PROXY_PDF_DPI") or 110)       # ~1250x940 px for A4: readable, not huge
MAX_BYTES = 50 * 1024 * 1024


class PdfError(ValueError):
    pass


def _pdf_of(part):
    if not isinstance(part, dict) or part.get("type") not in ("file", "input_file"):
        return None
    f = part.get("file") if isinstance(part.get("file"), dict) else part
    data = f.get("file_data") or ""
    name = f.get("filename") or "document.pdf"
    if not isinstance(data, str) or not data:
        return None
    if data.startswith("data:"):
        head, _, b64 = data.partition(",")
        if "pdf" not in head:
            return None
    else:
        b64 = data
        if not name.lower().endswith(".pdf"):
            return None
    return name, b64


def tools_available():
    return bool(shutil.which("pdftoppm") and shutil.which("pdftotext"))


def _convert(name, b64):
    try:
        raw = base64.b64decode(b64, validate=False)
    except (ValueError, TypeError):
        raise PdfError(f"The attached file {name} is not valid base64.")
    if len(raw) > MAX_BYTES:
        raise PdfError(f"The attached PDF {name} is larger than {MAX_BYTES // 1024 // 1024} MB.")
    if not tools_available():
        raise PdfError("This proxy can't read PDF attachments: install poppler (pdftoppm, pdftotext) on the proxy "
                       "machine, or send the PDF's pages as images.")
    with tempfile.TemporaryDirectory(prefix="llmproxy-pdf-") as d:
        src = os.path.join(d, "in.pdf")
        with open(src, "wb") as f:
            f.write(raw)
        try:
            text = subprocess.run(["pdftotext", "-layout", "-l", str(MAX_PAGES), src, "-"], capture_output=True,
                                  timeout=60).stdout.decode("utf-8", "replace").strip()
            subprocess.run(["pdftoppm", "-png", "-r", str(DPI), "-l", str(MAX_PAGES), src, os.path.join(d, "p")],
                           capture_output=True, timeout=120, check=True)
        except (subprocess.SubprocessError, OSError) as e:
            raise PdfError(f"Could not read the PDF {name}: {e}")
        pages = sorted(p for p in os.listdir(d) if p.startswith("p") and p.endswith(".png"))
        parts = [{"type": "text", "text": f"[PDF {name}: text of the first {MAX_PAGES} pages]\n{text}"
                  if text else f"[PDF {name}: no text layer; see the page images]"}]
        for p in pages:
            with open(os.path.join(d, p), "rb") as f:
                parts.append({"type": "image_url",
                              "image_url": {"url": "data:image/png;base64," + base64.b64encode(f.read()).decode()}})
        return parts


def expand(body):
    """The request with every PDF part replaced by its text and page images; the same object if it has none."""
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return body
    found = any(isinstance(m, dict) and isinstance(m.get("content"), list) and any(_pdf_of(p) for p in m["content"])
                for m in msgs)
    if not found:
        return body
    out = []
    for m in msgs:
        if isinstance(m, dict) and isinstance(m.get("content"), list):
            parts = []
            for p in m["content"]:
                pdf = _pdf_of(p)
                parts.extend(_convert(*pdf) if pdf else [p])
            m = dict(m, content=parts)
        out.append(m)
    return dict(body, messages=out)
