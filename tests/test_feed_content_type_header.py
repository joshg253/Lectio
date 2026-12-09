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


def test_other_headers_do_not_change_entry_identity():
    """A server-sent Content-Location must not start rebasing relative links: they are entry ids for GUID-less items."""
    body = b'<rss version="2.0"><channel><title>T</title><item><link>/post/1</link><title>a</title></item></channel></rss>'
    headers = CaseInsensitiveDict({"Content-Type": "application/rss+xml", "Content-Location": "https://other.example.net/x/feed"})
    _, entries = SanitizingFeedparserParser()("https://example.com/feed", io.BytesIO(body), headers)
    assert list(entries)[0].id == "/post/1"


def test_helper_passes_only_content_type():
    import httpx

    from services.reader_sanitize import feedparser_response_headers

    mixed = {"Content-Type": "text/xml", "Content-Location": "https://x.test/", "Content-Language": "de"}
    assert feedparser_response_headers(CaseInsensitiveDict(mixed)) == {"content-type": "text/xml"}
    assert feedparser_response_headers(httpx.Headers(mixed)) == {"content-type": "text/xml"}
    assert feedparser_response_headers(None) == {}


def test_match_episode_audio_honors_header_charset():
    """A host feed with no XML prolog and a header-only charset must decode its titles, or title matching misses."""
    from services.podcast_feed_discovery import match_episode_audio

    body = (
        '<rss version="2.0"><channel><title>H</title><item><title>кафе</title>'
        '<enclosure url="https://cdn.test/a.mp3" type="audio/mpeg"/></item></channel></rss>'
    ).encode("koi8-r")
    assert match_episode_audio(body, {"e1": "кафе"}, headers={"Content-Type": "text/xml; charset=koi8-r"}) == {
        "e1": "https://cdn.test/a.mp3"
    }
