"""Read event details from attachments: posters (images) and PDFs.

- Digital PDFs: text is read directly (no OCR, no API call).
- Images and scanned PDFs: sent to OCR.space (key in OCR_SPACE_API_KEY).
  The free API takes files up to 1 MB, so images are shrunk first.

Each attachment gives back an `Extract`: the text, the lines with their
size on the page (big text is usually the title), and a JPEG to show as the
poster on the event page.
"""
from __future__ import annotations

import base64
import io
import json
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

OCR_URL = "https://api.ocr.space/parse/image"
MAX_UPLOAD = 950_000          # OCR.space free tier limit is 1 MB
POSTER_MAX_SIDE = 1600        # poster image kept for the site
MAX_FILES = 3                 # posters / PDFs read per email
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif"}


@dataclass
class Extract:
    text: str = ""
    lines: list[tuple[str, float]] = field(default_factory=list)  # (line text, height)
    poster_jpeg: bytes | None = None   # shrunk copy, sent to the AI model
    note: str = ""            # what happened, for the PR body
    original: bytes | None = None      # the file exactly as sent, kept for the site
    ext: str = ""             # its file extension


def _jpeg(img, max_side: int, max_bytes: int | None = None) -> bytes:
    from PIL import Image
    img = img.convert("RGB")
    img.thumbnail((max_side, max_side), Image.LANCZOS)
    for q in (85, 75, 65, 55, 45):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=q, optimize=True)
        if max_bytes is None or buf.tell() <= max_bytes:
            return buf.getvalue()
    img.thumbnail((max_side // 2, max_side // 2))
    return _jpeg(img, max_side // 2, max_bytes)


def _ocr_space(jpeg: bytes, name: str) -> tuple[str, list[tuple[str, float]], str]:
    """Return (text, lines, error)."""
    stub = os.environ.get("OCR_STUB_DIR")  # tests: canned answers instead of the API
    if stub:
        path = os.path.join(stub, name + ".json")
        if os.path.exists(path):
            data = json.load(open(path))
        else:
            return "", [], "no OCR stub"
    else:
        key = os.environ.get("OCR_SPACE_API_KEY")
        if not key:
            return "", [], "OCR_SPACE_API_KEY not set"
        form = urllib.parse.urlencode({
            "apikey": key, "language": "eng", "OCREngine": "2", "scale": "true",
            "detectOrientation": "true", "isOverlayRequired": "true",
            "base64Image": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode(),
        }).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(OCR_URL, data=form), timeout=90) as r:
                data = json.load(r)
        except Exception as exc:  # network trouble: report, don't crash the run
            return "", [], f"OCR request failed: {exc}"
    if data.get("IsErroredOnProcessing"):
        return "", [], f"OCR error: {data.get('ErrorMessage')}"
    text, lines = "", []
    for res in data.get("ParsedResults") or []:
        text += res.get("ParsedText", "") + "\n"
        for ln in (res.get("TextOverlay") or {}).get("Lines") or []:
            words = ln.get("Words") or []
            h = sum(w.get("Height", 0) for w in words) / len(words) if words else 0
            lines.append((ln.get("LineText", "").strip(), h))
    return text.strip(), lines, ""


def _heif():
    try:
        import pillow_heif  # iPhone photos (HEIC), if installed
        pillow_heif.register_heif_opener()
    except ImportError:
        pass


def from_image(data: bytes, name: str) -> Extract:
    from PIL import Image, ImageOps
    _heif()
    try:
        img = Image.open(io.BytesIO(data))
        ext = (img.format or "jpeg").lower().replace("jpeg", "jpg")
        img = ImageOps.exif_transpose(img)  # phones store photos sideways plus a "turn me" note
        img.load()
    except Exception as exc:
        return Extract(note=f"`{name}`: could not open image ({exc})")
    poster = _jpeg(img, POSTER_MAX_SIDE, 450_000)
    upload = poster if len(poster) <= MAX_UPLOAD else _jpeg(img, 1200, MAX_UPLOAD)
    text, lines, err = _ocr_space(upload, name)
    note = f"`{name}`: " + (err or f"read {len(text)} characters by OCR")
    return Extract(text, lines, poster, note, data, ext)


def from_pdf(data: bytes, name: str) -> Extract:
    import pypdfium2 as pdfium
    try:
        pdf = pdfium.PdfDocument(data)
    except Exception as exc:
        return Extract(note=f"`{name}`: could not open PDF ({exc})")
    pages = [pdf[i] for i in range(min(len(pdf), 3))]
    text = "\n".join(p.get_textpage().get_text_range() for p in pages).strip()
    first = pages[0].render(scale=1.5).to_pil() if pages else None
    poster = _jpeg(first, POSTER_MAX_SIDE, 450_000) if first else None
    if len(text) >= 40:  # a digital PDF: real text, no OCR needed
        return Extract(text, [(ln.strip(), 0) for ln in text.splitlines() if ln.strip()], poster,
                       f"`{name}`: read text from PDF", data, "pdf")
    if first is None:
        return Extract(note=f"`{name}`: empty PDF")
    t, lines, err = _ocr_space(_jpeg(first, 1600, MAX_UPLOAD), name)  # scanned: OCR page 1
    return Extract(t, lines, poster, f"`{name}`: " + (err or f"scanned PDF, read {len(t)} characters by OCR"),
                   data, "pdf")


def _pictures_and_pdfs(msg):
    """(name, bytes, 'image' | 'pdf', pasted into the text?) for every part, however deeply nested."""
    parts = [p for p in msg.walk() if not p.is_multipart()]
    html = b"".join(p.get_payload(decode=True) or b"" for p in parts if p.get_content_type() == "text/html")
    for part in parts:
        ctype, name = part.get_content_type(), part.get_filename() or ""
        low = name.lower()
        if ctype in IMAGE_TYPES or low.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic")):
            kind = "image"
        elif ctype == "application/pdf" or low.endswith(".pdf"):
            kind = "pdf"
        else:
            continue
        data = part.get_payload(decode=True) or b""
        cid = str(part.get("Content-ID", "")).strip(" <>").encode()  # the text shows it with src="cid:…"
        pasted = part.get_content_disposition() != "attachment" or bool(cid and b"cid:" + cid in html)
        yield name or ("picture" if kind == "image" else "file.pdf"), data, kind, pasted


def _too_small(data: bytes, pasted: bool) -> bool:
    """Logos, icons and signature banners. Stricter for pictures pasted into the text, where signatures live."""
    from PIL import Image
    try:
        w, h = Image.open(io.BytesIO(data)).size
    except Exception:
        return False  # let from_image report what's wrong with it
    short, long = min(w, h), max(w, h)
    return short < 400 or long > 3 * short if pasted else short < 200


def from_attachments(msg) -> list[Extract]:
    """Read the posters and PDFs in an email, most poster-like first."""
    _heif()
    found, notes, seen = [], [], set()
    for name, data, kind, pasted in _pictures_and_pdfs(msg):
        if not data or data in seen:
            continue
        seen.add(data)
        if len(data) > 20_000_000:
            notes.append(Extract(note=f"`{name}`: skipped, larger than 20 MB"))
        elif kind == "image" and _too_small(data, pasted):
            notes.append(Extract(note=f"`{name}`: skipped, looks like a logo or signature picture"))
        else:
            found.append((pasted, -len(data), name, data, kind))
    found.sort(key=lambda f: f[:2])  # proper attachments before pasted pictures, then the biggest
    for _, _, name, *_ in found[MAX_FILES:]:
        notes.append(Extract(note=f"`{name}`: skipped, only the first {MAX_FILES} files are read"))
    return [(from_image if kind == "image" else from_pdf)(data, name)
            for _, _, name, data, kind in found[:MAX_FILES]] + notes
