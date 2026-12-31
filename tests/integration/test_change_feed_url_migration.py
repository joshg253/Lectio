"""Changing a feed URL carries every per-feed row, and a change that stops half way can be finished later."""

from __future__ import annotations

import json
import sqlite3
import threading

import pytest
from _tenancy_helpers import configure_test_tenancy

import main
import routes.feeds
from services import feed_url_change, tenancy

OLD, NEW = "https://old.test/feed.xml", "https://new.test/feed.xml"

# Deliberately left on the old URL: a refusal to re-import that address, and a hub subscription bound to it.
STAYS = {"declined_feeds", "websub_subscriptions", "pending_feed_url_changes"}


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


def _change_url():
    return routes.feeds.change_feed_url_route(old_url=OLD, new_url=NEW, force=1)


def _per_feed_tables(meta) -> list[str]:
    names = [r[0] for r in meta.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return [n for n in names if n not in STAYS and any(c[1] == "feed_url" for c in meta.execute(f"PRAGMA table_info({n})"))]


def _insert(meta, table, feed_url, marker="1"):
    """One row with a value in every required column."""
    values = {}
    for _, name, kind, notnull, default, pk in meta.execute(f"PRAGMA table_info({table})").fetchall():
        rowid = pk and kind.upper() == "INTEGER" and name == "id"
        if name == "feed_url":
            values[name] = feed_url
        elif not rowid and (pk or (notnull and default is None)):
            values[name] = marker if kind.upper() == "TEXT" else 1
    meta.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))


def _urls(meta, table) -> list[str]:
    return [r[0] for r in meta.execute(f"SELECT feed_url FROM {table}")]


def test_every_per_feed_table_follows_the_feed(meta):
    # A dead-feed flag would also re-enable the feed, which clears disabled_feeds; covered by test_disabled_feed_reason.
    tables = [t for t in _per_feed_tables(meta) if t != "feeds_needing_replacement"]
    assert len(tables) > 30
    meta.execute("PRAGMA foreign_keys = OFF")
    with meta:
        for table in tables:
            _insert(meta, table, OLD)
    assert _change_url().status_code == 200
    # feed_failure_state is cleared on purpose, so the new URL is fetched straight away.
    cleared = {"feed_failure_state"}
    # A set: the host change also seeds its own rewrite rule under the new URL.
    assert {t: sorted(set(_urls(meta, t))) for t in tables if t not in cleared} == {t: [NEW] for t in tables if t not in cleared}


def test_a_leftover_row_under_the_new_url_is_replaced(meta):
    with meta:
        meta.execute("INSERT INTO entry_title_overrides VALUES (?, 'e1', 'leftover')", (NEW,))
        meta.execute("INSERT INTO entry_title_overrides VALUES (?, 'e1', 'current')", (OLD,))
    _change_url()
    rows = meta.execute("SELECT feed_url, title FROM entry_title_overrides").fetchall()
    assert [tuple(r) for r in rows] == [(NEW, "current")]


def test_rules_scoped_to_the_feed_follow_it(meta):
    other = "https://other.test/feed.xml"
    listed, moved = f"{other}\n{OLD}", f"{other}\n{NEW}"
    with meta:
        meta.execute("INSERT INTO highlight_keywords (scope, scope_id, keyword) VALUES ('feeds', ?, 'kw')", (listed,))
        meta.execute(
            "INSERT INTO youtube_playlist_added (scope, scope_id, entry_id, video_id, added_at) VALUES ('feed', ?, 'e', 'v', 'x')", (OLD,)
        )
        meta.execute("INSERT INTO rule_run_log (run_at, rule_type, scope, scope_id) VALUES ('x', 'highlight', 'feeds', ?)", (listed,))
    _change_url()
    assert meta.execute("SELECT scope_id FROM highlight_keywords").fetchone()[0] == moved
    assert meta.execute("SELECT scope_id FROM youtube_playlist_added").fetchone()[0] == NEW
    assert meta.execute("SELECT scope_id FROM rule_run_log").fetchone()[0] == moved


def test_an_unfinished_move_is_reported_and_finished_later(meta, monkeypatch):
    with meta:
        meta.execute("INSERT INTO kept_feeds (feed_url) VALUES (?)", (OLD,))
    real = feed_url_change._move_meta

    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(feed_url_change, "_move_meta", locked)
    response = _change_url()
    assert response.status_code == 200
    assert json.loads(response.body)["warning"]
    assert _urls(meta, "kept_feeds") == [OLD]

    monkeypatch.setattr(feed_url_change, "_move_meta", real)
    main.resume_feed_url_changes()
    assert _urls(meta, "kept_feeds") == [NEW]
    assert meta.execute("SELECT COUNT(*) FROM pending_feed_url_changes").fetchone()[0] == 0


def test_a_recorded_change_that_never_happened_moves_nothing(meta):
    with meta:
        meta.execute("INSERT INTO kept_feeds (feed_url) VALUES (?)", (OLD,))
        meta.execute("INSERT INTO pending_feed_url_changes (old_url, new_url, started_at) VALUES (?, ?, 'x')", (OLD, NEW))
    main.resume_feed_url_changes()
    assert _urls(meta, "kept_feeds") == [OLD]
    assert meta.execute("SELECT COUNT(*) FROM pending_feed_url_changes").fetchone()[0] == 0


def test_a_rejected_change_leaves_nothing_pending(meta):
    with main.get_reader() as reader:
        reader.add_feed(NEW, allow_invalid_url=True)
    assert _change_url().status_code == 409
    assert meta.execute("SELECT COUNT(*) FROM pending_feed_url_changes").fetchone()[0] == 0


def test_the_old_urls_push_subscription_is_dropped(meta, monkeypatch):
    dropped = []

    class _Hub:
        def unsubscribe(self, feed_url, user_id):
            dropped.append((feed_url, user_id))
            done.set()

    done = threading.Event()
    monkeypatch.setattr(main, "websub_service", _Hub())
    assert _change_url().status_code == 200
    assert done.wait(5)
    assert dropped == [(OLD, tenancy.current_user_id())]


def _locked(*args):
    raise sqlite3.OperationalError("database is locked")


def _add_post(path="p"):
    with main.get_reader() as reader:
        reader.add_entry({"feed_url": OLD, "id": f"https://old.test/{path}", "link": f"https://old.test/{path}", "title": "t"})


def _new_url_ids() -> list[str]:
    with main.get_reader() as reader:
        return [e.id for e in reader.get_entries(feed=NEW)]


def test_a_host_change_carries_per_entry_rows_and_deletions(meta):
    _add_post()
    old_id, new_id = "https://old.test/p", "https://new.test/p"
    with meta:
        meta.execute("INSERT INTO entry_title_overrides VALUES (?, ?, 'mine')", (OLD, old_id))
        meta.execute("INSERT INTO entry_link_overrides (feed_url, entry_id, link) VALUES (?, ?, ?)", (OLD, old_id, old_id))
        _insert(meta, "entry_read_state", OLD, old_id)
        _insert(meta, "deleted_entries", OLD, "https://old.test/gone")
    _change_url()
    assert _new_url_ids() == [new_id]
    for table in ("entry_title_overrides", "entry_link_overrides", "entry_read_state"):
        assert [r[0] for r in meta.execute(f"SELECT entry_id FROM {table} WHERE feed_url = ?", (NEW,))] == [new_id], table
    assert "https://new.test/gone" in [r[0] for r in meta.execute("SELECT entry_id FROM deleted_entries WHERE feed_url = ?", (NEW,))]


def test_an_interrupted_host_change_finishes_the_entries_too(meta):
    _add_post()
    # The process died right after reader renamed the feed.
    with meta:
        feed_url_change.record(meta, OLD, NEW)
    with main.get_reader() as reader:
        reader.change_feed_url(OLD, NEW)
    main.resume_feed_url_changes()
    assert _new_url_ids() == ["https://new.test/p"]
    assert _urls(meta, "feed_url_rewrites") == [NEW]


def test_a_second_change_waits_for_an_unfinished_one(meta, monkeypatch):
    monkeypatch.setattr(feed_url_change, "_move_meta", _locked)
    _change_url()
    response = routes.feeds.change_feed_url_route(old_url=NEW, new_url="https://third.test/feed.xml", force=1)
    assert response.status_code == 409
    assert [tuple(r) for r in meta.execute("SELECT old_url, new_url FROM pending_feed_url_changes")] == [(OLD, NEW)]


def test_the_new_url_is_held_while_its_state_moves(meta, monkeypatch):
    fetchable = []
    real = feed_url_change._move_meta

    def watching(*args):
        fetchable.extend(main.feed_refresh_service._each_unheld([NEW]))
        return real(*args)

    monkeypatch.setattr(feed_url_change, "_move_meta", watching)
    _change_url()
    assert fetchable == []


def test_a_dead_feed_is_still_revived_when_the_first_attempt_fails(meta, monkeypatch):
    with meta:
        meta.execute("INSERT INTO disabled_feeds (feed_url, reason) VALUES (?, '410 Gone')", (OLD,))
    real = main.enable_feed
    for module in (main, routes.feeds):
        monkeypatch.setattr(module, "enable_feed", _locked)
    _change_url()
    for module in (main, routes.feeds):
        monkeypatch.setattr(module, "enable_feed", real)
    main.resume_feed_url_changes()
    assert meta.execute("SELECT COUNT(*) FROM disabled_feeds").fetchone()[0] == 0
    assert _urls(meta, "folder_feeds") in ([], [NEW])


def test_the_scheduler_retries_an_unfinished_change(meta, monkeypatch):
    with meta:
        meta.execute("INSERT INTO kept_feeds (feed_url) VALUES (?)", (OLD,))
    real = feed_url_change._move_meta
    monkeypatch.setattr(feed_url_change, "_move_meta", _locked)
    _change_url()
    monkeypatch.setattr(feed_url_change, "_move_meta", real)
    monkeypatch.setattr(main, "_effective_auto_refresh_minutes", lambda: 0)
    main._scheduled_refresh_tick()
    assert _urls(meta, "kept_feeds") == [NEW]


def test_a_later_host_pass_does_not_delete_the_moved_post(meta):
    _add_post()
    old_id, new_id = "https://old.test/p", "https://new.test/p"
    _change_url()
    assert old_id not in [r[0] for r in meta.execute("SELECT entry_id FROM deleted_entries")]
    # A tombstone for the old id can survive from a host move made before this one.
    with meta:
        _insert(meta, "deleted_entries", NEW, old_id)
    main.migrate_feed_host_rewrite(NEW, {"old.test": "new.test"})
    main.feed_refresh_service.purge_tombstoned_entries([NEW])
    assert _new_url_ids() == [new_id]


def test_a_host_change_rekeys_tags_queues_and_playlist_records(meta):
    _add_post()
    old_id = "https://old.test/p"
    tables = ("orphan_entry_tags", "page_topics_queue", "full_content_fetch_queue", "rule_run_log_entries", "youtube_playlist_added")
    meta.execute("PRAGMA foreign_keys = OFF")
    with meta:
        for table in tables[:-1]:
            _insert(meta, table, OLD, old_id)
        meta.execute(
            "INSERT INTO youtube_playlist_added (scope, scope_id, entry_id, video_id, added_at) VALUES ('feed', ?, ?, 'v', 'x')",
            (OLD, old_id),
        )
    _change_url()
    for table in tables:
        assert [r[0] for r in meta.execute(f"SELECT entry_id FROM {table}")] == ["https://new.test/p"], table


def test_a_corrected_link_keeps_its_own_address_across_a_host_change(meta):
    _add_post()
    with meta:
        meta.execute(
            "INSERT INTO entry_link_overrides (feed_url, entry_id, link) VALUES (?, 'https://old.test/p', 'https://else.test/x')", (OLD,)
        )
    _change_url()
    assert meta.execute("SELECT link FROM entry_link_overrides").fetchone()[0] == "https://else.test/x"


def test_entries_wait_until_every_row_has_moved(meta):
    _add_post()
    with meta:
        meta.execute("DROP TABLE kept_feeds")
    _change_url()
    assert _new_url_ids() == ["https://old.test/p"]


def test_an_unfinished_change_is_not_overwritten_by_a_racing_request(meta):
    with meta:
        feed_url_change.record(meta, OLD, NEW)
    assert routes.feeds._change_feed_url(OLD, "https://third.test/feed.xml").status_code == 409
    assert [tuple(r) for r in meta.execute("SELECT old_url, new_url FROM pending_feed_url_changes")] == [(OLD, NEW)]
