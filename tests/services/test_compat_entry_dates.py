"""Fever, GReader and Miniflux date entries through `entry_effective_date`, like the web app: a publisher date far past the
received time is clamped, and an undated entry falls back to when it was received instead of epoch 0."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from services.fever import FeverService
from services.greader import GReaderService, _in_time_range
from services.miniflux import MinifluxService

RECEIVED = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
FUTURE = RECEIVED + timedelta(days=30)


def _entry(*, published=None, updated=None, added=RECEIVED, feed_url="https://f.test/feed", entry_id="e1"):
    return SimpleNamespace(
        published=published,
        updated=updated,
        added=added,
        link="https://f.test/post",
        id=entry_id,
        title="T",
        feed_url=feed_url,
        read=False,
    )


def _greader():
    return GReaderService(
        get_meta_connection=lambda: sqlite3.connect(":memory:"),
        get_reader=MagicMock(),
        username="u",
        password="p",
    )


def test_greader_clamps_future_published():
    assert _greader()._entry_usec(_entry(published=FUTURE)) == int(RECEIVED.timestamp() * 1_000_000)


def test_greader_undated_entry_uses_received():
    assert _greader()._entry_usec(_entry()) == int(RECEIVED.timestamp() * 1_000_000)


def test_greader_time_range_uses_clamped_date():
    start = int((RECEIVED - timedelta(days=1)).timestamp())
    stop = int((RECEIVED + timedelta(days=1)).timestamp())
    assert _in_time_range(_entry(published=FUTURE), start, stop)


def test_greader_mark_all_as_read_cutoff_uses_clamped_date():
    reader = MagicMock()
    svc = GReaderService(get_meta_connection=lambda: sqlite3.connect(":memory:"), get_reader=lambda: reader, username="u", password="p")
    svc._get_entries_for_stream = lambda *a, **k: [_entry(published=FUTURE)]
    svc.mark_all_as_read("user/-/state/com.google/reading-list", int((RECEIVED + timedelta(days=1)).timestamp()))
    reader.mark_entry_as_read.assert_called_once()


def test_fever_mark_feed_read_before_uses_clamped_date():
    reader = MagicMock()
    reader.get_entries.return_value = [_entry(published=FUTURE)]
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE fever_feed_map (id INTEGER, feed_url TEXT)")
    conn.execute("INSERT INTO fever_feed_map VALUES (1, 'https://f.test/feed')")
    svc = FeverService(get_meta_connection=lambda: conn, get_reader=lambda: reader, fever_api_key="k")
    svc._synced_users.add(svc._current_user())
    svc.mark_feed_read(1, int((RECEIVED + timedelta(days=1)).timestamp()))
    reader.mark_entry_as_read.assert_called_once()


def test_miniflux_entry_dict_clamps_future_published():
    svc = MinifluxService.__new__(MinifluxService)
    feed = SimpleNamespace(url="https://f.test/feed", title="F", user_title=None, link="https://f.test", updated=RECEIVED)
    out = svc._entry_to_dict(_entry(published=FUTURE), 1, 1, feed, None)
    assert out["published_at"].startswith("2026-03-01T12:00:00")


def test_fever_mark_feed_read_marks_undated_entry_received_before_cutoff():
    reader = MagicMock()
    reader.get_entries.return_value = [_entry()]
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE fever_feed_map (id INTEGER, feed_url TEXT)")
    conn.execute("INSERT INTO fever_feed_map VALUES (1, 'https://f.test/feed')")
    svc = FeverService(get_meta_connection=lambda: conn, get_reader=lambda: reader, fever_api_key="k")
    svc.mark_feed_read(1, int((RECEIVED + timedelta(days=1)).timestamp()))
    reader.mark_entry_as_read.assert_called_once()
    reader.mark_entry_as_read.reset_mock()
    svc.mark_feed_read(1, int((RECEIVED - timedelta(days=1)).timestamp()))
    reader.mark_entry_as_read.assert_not_called()


def test_miniflux_changed_at_ignores_sentinel_updated():
    svc = MinifluxService.__new__(MinifluxService)
    feed = SimpleNamespace(url="https://f.test/feed", title="F", user_title=None, link="https://f.test", updated=RECEIVED)
    out = svc._entry_to_dict(_entry(updated=datetime(1970, 1, 1, tzinfo=timezone.utc)), 1, 1, feed, None)
    assert out["changed_at"].startswith("2026-03-01")
