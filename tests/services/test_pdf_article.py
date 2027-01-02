"""Saving a PDF as an article: extraction, image capture and the upload/save paths."""

from __future__ import annotations

import io
import zlib

import pytest
from PIL import Image

from services import pdf_article


def make_pdf(lines: list[str], image_side: int | None = None, extra: str = "") -> bytes:
    """A one-page PDF with *lines* of text and, optionally, a square RGB image."""
    text = "BT /F1 12 Tf 72 720 Td " + " ".join(f"({line}) Tj 0 -14 Td" for line in lines) + " ET"
    content = text + (" q 200 0 0 200 72 300 cm /Im1 Do Q" if image_side else "") + extra
    resources = "/Font << /F1 5 0 R >>" + (" /XObject << /Im1 6 0 R >>" if image_side else "")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << {resources} >> >>".encode(),
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    if image_side:
        pixels = zlib.compress(Image.new("RGB", (image_side, image_side), (200, 30, 30)).tobytes())
        head = (
            f"<< /Type /XObject /Subtype /Image /Width {image_side} /Height {image_side} /ColorSpace /DeviceRGB"
            f" /BitsPerComponent 8 /Filter /FlateDecode /Length {len(pixels)} >>\nstream\n"
        )
        objects.append(head.encode() + pixels + b"\nendstream")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def test_text_and_images_are_extracted():
    lines = ["A <b>bold</b> claim that wraps onto a hyphen-", "ated second line."]
    doc = pdf_article.build_document(make_pdf(lines, 128), "x/My%20Great%20Paper.pdf")
    assert doc.title == "My Great Paper"
    assert "hyphenated second line." in doc.html
    assert "<b>" not in doc.html and "&lt;b&gt;" in doc.html
    (image,) = doc.images
    assert image.content_type == "image/png"
    assert f'<img src="{image.source_url}"' in doc.html
    assert doc.original.source_url.endswith("/My Great Paper.pdf")


def test_small_images_are_skipped():
    assert pdf_article.build_document(make_pdf(["Hello."], 16), "a.pdf").images == []


def test_title_falls_back_to_the_first_line_for_an_opaque_filename():
    doc = pdf_article.build_document(make_pdf(["Notes on Feed Readers", "Body."]), "https://example.com/dl/2401.12345.pdf")
    assert doc.title == "Notes on Feed Readers"


def test_title_prefers_the_biggest_type_over_the_first_line():
    data = make_pdf(["A notice printed above the heading", "Attention Is Enough", "Body."])
    data = data.replace(b"(Attention Is Enough) Tj", b"/F1 24 Tf (Attention Is Enough) Tj /F1 12 Tf")
    assert pdf_article.build_document(data, "1706.03762.pdf").title == "Attention Is Enough"


def test_damaged_pdf_keeps_the_original():
    doc = pdf_article.build_document(b"%PDF-1.4\ngarbage", "broken.pdf")
    assert doc.original.data.startswith(b"%PDF")
    assert "original PDF is attached" in doc.html


def test_non_pdf_is_refused():
    with pytest.raises(ValueError):
        pdf_article.build_document(b"<html></html>", "page.pdf")


def test_oversized_image_is_not_decoded(monkeypatch):
    monkeypatch.setattr(pdf_article, "MAX_IMAGE_PIXELS", 100 * 100)
    assert pdf_article.build_document(make_pdf(["Hello."], 128), "a.pdf").images == []


def test_text_is_capped(monkeypatch):
    monkeypatch.setattr(pdf_article, "MAX_TEXT_CHARS", 20)
    html = pdf_article.build_document(make_pdf(["A line of text that is long."] * 20), "a.pdf").html
    assert len(html) < 300 and "original" in html


def test_huge_content_stream_is_not_parsed(monkeypatch):
    monkeypatch.setattr(pdf_article, "MAX_CONTENT_STREAM_BYTES", 10)
    assert "Hello" not in pdf_article.build_document(make_pdf(["Hello."]), "a.pdf").html


def test_inline_images_are_never_decoded():
    # pypdf decodes inline images just to list them, before any size check can run, so they are left to the original.
    inline = " q 200 0 0 200 72 100 cm BI /W 128 /H 128 /CS /RGB /BPC 8 /F /AHx ID " + "ff0000" * 128 * 128 + "> EI Q"
    assert pdf_article.build_document(make_pdf(["Hello."], extra=inline), "a.pdf").images == []
