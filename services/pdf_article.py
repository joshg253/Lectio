"""Turn a PDF into a readable article: text as paragraphs, each page's images after its text.

Layout, tables and columns are not reconstructed (the original is kept alongside), and there is no OCR. The HTML is built here from
escaped text, so it needs no sanitizing. Images are referenced as ``lectio-pdf:<sha>/image-N.ext``; that scheme is never fetched, it
is only a key the archive's asset map swaps for the stored copy at render time.
"""

from __future__ import annotations

import hashlib
import html
import io
import logging
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlparse

from pypdf import PdfReader

LOGGER = logging.getLogger(__name__)

SCHEME = "lectio-pdf:"
MAX_PAGES = 500
MAX_IMAGES = 100
MAX_IMAGE_BYTES_TOTAL = 50 * 1024 * 1024
# Smaller than this on either side is a bullet, rule or logo fragment rather than a figure.
MIN_IMAGE_SIDE = 64
# A few kilobytes of PDF can declare gigabytes of work, and pypdf is pure Python, so everything is bounded before it is attempted.
MAX_IMAGE_PIXELS = 30_000_000
MAX_IMAGE_ATTEMPTS = 300
MAX_CONTENT_STREAM_BYTES = 3 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
MAX_SECONDS = 60.0
MAX_FORM_DEPTH = 5


@dataclass
class PdfAsset:
    source_url: str
    data: bytes
    content_type: str


@dataclass
class PdfDocument:
    title: str
    html: str
    original: PdfAsset
    images: list[PdfAsset] = field(default_factory=list)

    @property
    def assets(self) -> list[PdfAsset]:
        return [self.original, *self.images]


def looks_like_pdf(data: bytes) -> bool:
    return b"%PDF-" in data[:1024]


# Links seen to serve a PDF without saying so in the path, so page scrapers can leave them alone. Per process and bounded: a miss only
# costs one wasted request.
_known_pdf_urls: dict[str, None] = {}
_KNOWN_PDF_URLS_MAX = 512


def note_pdf_url(url: str) -> None:
    _known_pdf_urls[url] = None
    while len(_known_pdf_urls) > _KNOWN_PDF_URLS_MAX:
        _known_pdf_urls.pop(next(iter(_known_pdf_urls)), None)


def is_pdf_url(url: str) -> bool:
    if url in _known_pdf_urls:
        return True
    try:
        return urlparse(url).path.lower().endswith(".pdf")
    except ValueError:
        return False


def _filename(name: str) -> str:
    """A safe ``something.pdf`` from an upload name or a URL."""
    path = urlparse(name).path if "://" in name else name
    base = unquote(path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1])
    base = re.sub(r'[\\/:*?"<>|#%\x00-\x1f]+', "_", base).strip(". ")
    stem = base[:-4] if base.lower().endswith(".pdf") else base
    return f"{stem[:110] or 'document'}.pdf"


def _largest_text(page) -> str:
    """The text set in the biggest type on *page*, which on a first page is nearly always the title."""
    runs: list[tuple[float, str]] = []

    def visit(text, cm, tm, _font, size):
        if text.strip():
            runs.append((round(abs((size or 0) * (tm[3] or tm[0]) * (cm[3] or cm[0])), 1), text))

    try:
        page.extract_text(visitor_text=visit)
    except Exception:  # noqa: BLE001 — only a better title is lost
        return ""
    if not runs:
        return ""
    biggest = max(size for size, _ in runs)
    # All one size means nothing stands out.
    if all(size == biggest for size, _ in runs):
        return ""
    return " ".join("".join(f"{text} " for size, text in runs if size == biggest).split())


def _title(filename: str, first_page_text: str, largest_text: str = "") -> str:
    """The filename when it reads like words, else the biggest type on page 1, else its first line.

    Embedded PDF titles are too often junk to use."""
    stem = re.sub(r"[_\s]+", " ", filename[:-4]).strip()
    if " " not in stem:
        stem = stem.replace("-", " ")
    if len(re.findall(r"[^\W\d_]{3,}", stem)) >= 2:
        return stem
    for line in [largest_text, *first_page_text.splitlines()]:
        line = " ".join(line.split())
        if 4 <= len(line) <= 150 and re.search(r"[^\W\d_]{3,}", line):
            return line
    return stem or "PDF document"


def _paragraphs(text: str) -> list[str]:
    """Rejoin a page's hard-wrapped lines. A paragraph ends at a blank line, or at a short line ending a sentence."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    width = max((len(line) for line in lines), default=0)
    out: list[str] = []
    current = ""
    for line in lines:
        if line:
            if current.endswith("-") and line[:1].islower():
                current = current[:-1] + line
            else:
                current = f"{current} {line}" if current else line
        ends_here = not line or (len(line) < width * 0.75 and line.endswith((".", "!", "?", ":", '"', "\u201d")))
        if ends_here and current:
            out.append(current)
            current = ""
    if current:
        out.append(current)
    return out


def _image_xobjects(node, path: tuple[str, ...] = (), depth: int = 0) -> Iterator[tuple[list[str] | str, Any]]:
    """``(key for page.images, XObject)`` for each image in *node*'s resources, forms included. Nothing is decoded.

    ``page.images.keys()`` is not used: it decodes inline images while listing them, before any limit can apply."""
    try:
        xobjects = node["/Resources"]["/XObject"]
        names = list(xobjects)
    except Exception:  # noqa: BLE001 — a page with no XObjects has no images
        return
    for name in names:
        try:
            xobject = xobjects[name]
            subtype = xobject.get("/Subtype")
        except Exception:  # noqa: BLE001
            continue
        full = (*path, name)
        if subtype == "/Image":
            yield (list(full) if len(full) > 1 else name), xobject
        elif subtype == "/Form" and depth < MAX_FORM_DEPTH:
            yield from _image_xobjects(xobject, full, depth + 1)


class _ImageBudget:
    """What a document has left to spend on images, and which image objects it has already tried."""

    def __init__(self) -> None:
        self.attempts = 0
        self.seen_objects: set[int] = set()

    def allows(self, xobject) -> bool:
        self.attempts += 1
        if self.attempts > MAX_IMAGE_ATTEMPTS:
            return False
        ref = getattr(xobject, "indirect_reference", None)
        if ref is not None:
            if ref.idnum in self.seen_objects:
                return False
            self.seen_objects.add(ref.idnum)
        # A soft mask is a second image decoded along with this one, with its own dimensions.
        mask = xobject.get("/SMask")
        return all(x.get("/Width", 0) * x.get("/Height", 0) <= MAX_IMAGE_PIXELS for x in (xobject, mask) if x is not None)


def _page_images(page, budget: _ImageBudget, deadline: float) -> list[tuple[bytes, str, str]]:
    """``(data, content_type, extension)`` for each usable image on *page*. One broken image never loses the others."""
    found: list[tuple[bytes, str, str]] = []
    for key, xobject in _image_xobjects(page):
        if time.monotonic() > deadline:
            break
        try:
            if not budget.allows(xobject):
                continue
            item = page.images[key]
            image = item.image
            if image is None or min(image.size) < MIN_IMAGE_SIDE:
                continue
            if image.format == "JPEG" and image.mode in {"RGB", "L"}:
                found.append((item.data, "image/jpeg", "jpg"))
                continue
            buffer = io.BytesIO()
            image.convert("RGBA" if "A" in image.mode else "RGB").save(buffer, "PNG")
            found.append((buffer.getvalue(), "image/png", "png"))
        except Exception as exc:  # noqa: BLE001 — unsupported filters and malformed streams vary too widely to name
            LOGGER.warning("pdf: skipping an unreadable image: %s", exc)
    return found


def _content_size(page) -> int:
    contents = page.get_contents()
    return len(contents.get_data()) if contents is not None else 0


def build_document(data: bytes, name: str) -> PdfDocument:
    """Extract *data*; *name* is the upload filename or source URL. Raises ValueError when it is not a PDF.

    A PDF that can't be parsed (damaged, password-protected) still returns a document: the original is worth keeping."""
    if not looks_like_pdf(data):
        raise ValueError("That file is not a PDF.")
    sha = hashlib.sha256(data).hexdigest()
    filename = _filename(name)
    original = PdfAsset(f"{SCHEME}{sha}/{filename}", data, "application/pdf")
    parts: list[str] = []
    images: list[PdfAsset] = []
    seen: set[str] = set()
    image_bytes = 0
    first_page_text = ""
    largest_text = ""
    text_chars = 0
    budget = _ImageBudget()
    deadline = time.monotonic() + MAX_SECONDS
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            reader.decrypt("")
        for number, page in enumerate(reader.pages):
            if number >= MAX_PAGES:
                parts.append(f"<p><em>Only the first {MAX_PAGES} pages are shown; the original is attached.</em></p>")
                break
            if time.monotonic() > deadline or text_chars >= MAX_TEXT_CHARS:
                parts.append("<p><em>This PDF is too large to show in full; the original is attached.</em></p>")
                break
            try:
                if _content_size(page) > MAX_CONTENT_STREAM_BYTES:
                    parts.append(f"<p><em>Page {number + 1} is too complex to show; see the original.</em></p>")
                    continue
                text = page.extract_text() or ""
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("pdf: no text from page %d: %s", number + 1, exc)
                text = ""
            if len(text) > MAX_TEXT_CHARS - text_chars:
                text = text[: MAX_TEXT_CHARS - text_chars]
                text_chars = MAX_TEXT_CHARS
                parts.extend(f"<p>{html.escape(p)}</p>" for p in _paragraphs(text))
                parts.append("<p><em>This PDF is too large to show in full; the original is attached.</em></p>")
                break
            text_chars += len(text)
            if number == 0:
                first_page_text = text
                largest_text = _largest_text(page)
            parts.extend(f"<p>{html.escape(p)}</p>" for p in _paragraphs(text))
            for raw, content_type, ext in _page_images(page, budget, deadline):
                digest = hashlib.sha256(raw).hexdigest()
                if digest in seen or len(images) >= MAX_IMAGES or image_bytes + len(raw) > MAX_IMAGE_BYTES_TOTAL:
                    continue
                seen.add(digest)
                image_bytes += len(raw)
                source_url = f"{SCHEME}{sha}/image-{len(images) + 1}.{ext}"
                images.append(PdfAsset(source_url, raw, content_type))
                parts.append(f'<p><img src="{source_url}" alt="Image from page {number + 1}"></p>')
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("pdf: could not read %s: %s", filename, exc)
    if not parts:
        parts.append("<p>No text or images could be extracted; the original PDF is attached.</p>")
    return PdfDocument(_title(filename, first_page_text, largest_text), "".join(parts), original, images)
