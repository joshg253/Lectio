"""A host move re-creates entries under new ids. They must not look newly arrived, or unsent."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from _tenancy_helpers import configure_test_tenancy

import main
import routes.feeds
from services import automation_rules, tenancy

OLD, NEW = "https://old.test/feed.xml", "https://new.test/feed.xml"


@pytest.fixture
def sent(tmp_path, monkeypatch):
    saved = tenancy._layout
    main.close_thread_db_pools()
    configure_test_tenancy(tmp_path)
    main.ensure_meta_schema()
    main.ensure_starred_archive_schema()
    with main.get_meta_connection() as conn:
        main.set_setting(conn, main.SETTING_RESEND_API_KEY, "test-key")
        main.set_setting(conn, main.SETTING_EMAIL_FROM, "noreply@example.test")
    monkeypatch.setattr(main.feed_refresh_service, "update_feeds", lambda *a, **kw: None)
    calls: list[str] = []
    monkeypatch.setattr(automation_rules, "send_article_email", lambda *a, **kw: calls.append(a[3]) or (True, None))
    try:
        yield calls
    finally:
        main.close_thread_db_pools()
        tenancy._layout = saved


def _subscribe(delivery: str) -> None:
    with main.get_reader() as reader:
        reader.add_feed(OLD, allow_invalid_url=True)
        reader.add_entry({"feed_url": OLD, "id": "https://old.test/p1", "link": "https://old.test/p1", "title": "switch"})
    with main.get_meta_connection() as conn:
        main.add_highlight_keyword(
            conn,
            "global",
            "",
            "switch",
            "yellow",
            rule_type="email_article",
            enabled=1,
            search_in="title",
            delivery=delivery,
            email_to="reader@example.test",
            batch_count=0,
        )


def _move_host() -> None:
    assert routes.feeds.change_feed_url_route(old_url=OLD, new_url=NEW, force=1).status_code == 200


def _entries():
    with main.get_reader() as reader:
        return list(reader.get_entries(feed=NEW))


def test_an_old_entry_keeps_its_received_time(sent):
    _subscribe("immediately")
    received = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with main.get_reader() as reader:
        db = reader._storage.get_db()
        with db:
            db.execute("UPDATE entries SET first_updated = '2026-01-01 00:00:00', recent_sort = '2026-01-01 00:00:00'")
    _move_host()
    assert [(e.id, e.added) for e in _entries()] == [("https://new.test/p1", received)]
    with main.get_reader() as reader:
        rows = reader._storage.get_db().execute("SELECT recent_sort FROM entries").fetchall()
    assert [r[0] for r in rows] == ["2026-01-01 00:00:00"]
    main._run_email_rules_after_refresh({NEW})
    assert sent == []


def test_a_just_sent_entry_is_not_sent_again(sent):
    _subscribe("immediately")
    main._run_email_rules_after_refresh({OLD})
    _move_host()
    main._run_email_rules_after_refresh({NEW})
    assert sent == ["switch"]


def test_a_queued_entry_is_listed_once(sent):
    _subscribe("batch")
    main._run_email_rules_after_refresh({OLD})
    _move_host()
    main._run_email_rules_after_refresh({NEW})
    with main.get_meta_connection() as conn:
        rows = conn.execute("SELECT feed_url, entry_id, link FROM email_batch_queue").fetchall()
    # The digest mails the queued link as stored, and the old domain may be dead.
    assert [tuple(r) for r in rows] == [(NEW, "https://new.test/p1", "https://new.test/p1")]
