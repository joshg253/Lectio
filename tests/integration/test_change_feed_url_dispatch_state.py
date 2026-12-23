"""Changing a feed URL must carry its automation state: the sent-claims and the queued digest rows."""

from __future__ import annotations

import pytest
from _tenancy_helpers import configure_test_tenancy

import main
import routes.feeds
from services import tenancy

OLD, NEW = "https://old.test/feed.xml", "https://new.test/feed.xml"


@pytest.fixture
def meta(tmp_path):
    saved = tenancy._layout
    main.close_thread_db_pools()
    configure_test_tenancy(tmp_path)
    main.ensure_meta_schema()
    main.ensure_starred_archive_schema()
    with main.get_reader() as reader:
        reader.add_feed(OLD, allow_invalid_url=True)
    try:
        yield main.get_meta_connection()
    finally:
        main.close_thread_db_pools()
        tenancy._layout = saved


@pytest.fixture(autouse=True)
def _no_refresh(monkeypatch):
    monkeypatch.setattr(main.feed_refresh_service, "update_feeds", lambda *a, **kw: None)


def _queue(meta, feed_url, entry_id, title):
    with meta:
        meta.execute(
            "INSERT INTO email_batch_queue (rule_scope, rule_scope_id, rule_keyword, rule_uid, queued_at, feed_url, entry_id, title,"
            " email_to) VALUES ('global', '', 'kw', 'r1', '2026-01-01', ?, ?, ?, 'a@example.test')",
            (feed_url, entry_id, title),
        )


def _change_url():
    assert routes.feeds.change_feed_url_route(old_url=OLD, new_url=NEW, force=1).status_code == 200


def test_sent_claims_follow_the_feed(meta):
    with meta:
        meta.execute("INSERT INTO automation_dispatched VALUES ('email:r1', ?, 'e1', '2026-01-01')", (OLD,))
        meta.execute("INSERT INTO automation_dispatched VALUES ('email:r1', ?, 'e1', '2025-01-01')", (NEW,))
    _change_url()
    assert [r[0] for r in meta.execute("SELECT feed_url FROM automation_dispatched")] == [NEW]


def test_queued_duplicate_does_not_strand_the_other_rows(meta):
    _queue(meta, NEW, "e1", "leftover")
    _queue(meta, OLD, "e1", "current")
    _queue(meta, OLD, "e2", "other")
    _change_url()
    rows = meta.execute("SELECT feed_url, entry_id, title FROM email_batch_queue ORDER BY entry_id").fetchall()
    assert [tuple(r) for r in rows] == [(NEW, "e1", "current"), (NEW, "e2", "other")]


def test_archive_duplicate_does_not_strand_the_other_captures(meta):
    with main.archive_conn() as arch:
        for feed_url, entry_id in ((NEW, "e1"), (OLD, "e1"), (OLD, "e2")):
            arch.execute(
                "INSERT INTO archived_entry (feed_url, entry_id, status, starred_at) VALUES (?, ?, 'done', 0)", (feed_url, entry_id)
            )
            arch.execute(
                "INSERT INTO archived_asset_link (feed_url, entry_id, source_url, asset_hash) VALUES (?, ?, ?, 'h')",
                (feed_url, entry_id, feed_url + entry_id),
            )
    _change_url()
    # The conflicting capture stays behind whole: its asset links must not move without it.
    expected = [(NEW, "e1"), (NEW, "e2"), (OLD, "e1")]
    with main.archive_conn() as arch:
        for table in ("archived_entry", "archived_asset_link"):
            rows = arch.execute(f"SELECT feed_url, entry_id FROM {table}").fetchall()
            assert sorted(tuple(r) for r in rows) == sorted(expected), table
