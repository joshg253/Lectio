"""The HTTP Content-Type header must reach feedparser, whatever its capitalization."""

from __future__ import annotations

import io
import logging

from requests.structures import CaseInsensitiveDict

from services.reader_sanitize import SanitizingFeedparserParser

FEED = '<rss version="2.0"><channel><title>T</title><item><guid>1</guid><title>café</title></item></channel></rss>'


def _parse(body: bytes, content_type: str):
    headers = CaseInsensitiveDict({"Content-Type": content_type})
    return SanitizingFeedparserParser()("https://example.com/feed", io.BytesIO(body), headers)


def test_xml_content_type_is_seen(caplog):
    with caplog.at_level(logging.WARNING):
        _parse(FEED.encode(), "application/rss+xml; charset=utf-8")
    assert "NonXMLContentType" not in caplog.text


def test_header_charset_is_honored():
    _, entries = _parse(FEED.encode("koi8-r", errors="replace").replace(b"caf?", "кафе".encode("koi8-r")), "text/xml; charset=koi8-r")
    assert list(entries)[0].title == "кафе"
