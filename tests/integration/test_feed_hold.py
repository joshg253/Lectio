"""Change URL and Combine hold their feeds, so no refresh or delivery pass works on them at the same time."""

from __future__ import annotations

import threading
from typing import cast

import httpx
import pytest
from _tenancy_helpers import configure_test_tenancy
from fastapi import Request

import main
import routes.feeds
from services import redlisten, tenancy

OLD, NEW = "https://old.test/feed.xml", "https://new.test/feed.xml"
_REAL_UPDATE_FEEDS = type(main.feed_refresh_service).update_feeds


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
    monkeypatch.setattr(routes.feeds, "_HOLD_TIMEOUT_SECONDS", 0.2)


def _in_thread(work):
    """Run *work* on another thread as the same user, the way a background pass would."""
    thread = threading.Thread(target=main._run_in_user_context, args=(tenancy.current_user_id(), work), daemon=True)
    thread.start()
    return thread


def _busy(context_manager):
    """Enter *context_manager* on another thread and stay inside until the returned function is called."""
    inside, leave = threading.Event(), threading.Event()

    def _work():
        with context_manager:
            inside.set()
            leave.wait(5)

    thread = _in_thread(_work)
    assert inside.wait(5)

    def _finish():
        leave.set()
        thread.join(5)

    return _finish


def test_change_url_refuses_while_the_feed_is_being_delivered_from(meta):
    finish = _busy(main.feed_refresh_service.delivering([OLD]))
    try:
        assert routes.feeds.change_feed_url_route(old_url=OLD, new_url=NEW, force=1).status_code == 409
    finally:
        finish()
    with main.get_reader() as reader:
        assert reader.get_feed(OLD, None) is not None
    assert routes.feeds.change_feed_url_route(old_url=OLD, new_url=NEW, force=1).status_code == 200


def test_combine_refuses_while_a_source_is_being_delivered_from(meta):
    with main.get_reader() as reader:
        reader.add_feed(NEW, allow_invalid_url=True)
    finish = _busy(main.feed_refresh_service.delivering([OLD]))
    try:
        response = routes.feeds.combine_feeds_route(cast(Request, None), survivor_url=NEW, source_url=[OLD], move_unread="")
        assert response.status_code == 409
    finally:
        finish()
    with main.get_reader() as reader:
        assert reader.get_feed(OLD, None) is not None


def test_a_held_feed_is_not_fetched_and_delivery_waits_for_it(meta):
    service = main.feed_refresh_service
    delivered = threading.Event()
    with service.hold_feeds([OLD], timeout=1) as held:
        assert held
        assert list(service._each_unheld([OLD, NEW])) == [NEW]

        def _deliver():
            with service.delivering([OLD]):
                delivered.set()

        thread = _in_thread(_deliver)
        assert not delivered.wait(0.2)
    assert delivered.wait(5)
    thread.join(5)


def test_a_feed_being_fetched_cannot_be_held(meta):
    service = main.feed_refresh_service
    feeds = service._each_unheld([OLD])
    assert next(feeds) == OLD
    with service.hold_feeds([OLD], timeout=0.2) as held:
        assert not held
    feeds.close()
    with service.hold_feeds([OLD], timeout=0.2) as held:
        assert held


def test_the_rules_pass_counts_as_delivering(meta, monkeypatch):
    seen = []

    def _inside(*args):
        with main.feed_refresh_service.hold_feeds([OLD], timeout=0.1) as held:
            seen.append(held)

    monkeypatch.setattr("services.automation_rules._apply_hide_shorts", _inside)
    main._run_automation_after_refresh({OLD})
    assert seen == [False]


def test_a_host_move_claims_the_new_entry_before_creating_it(meta, monkeypatch):
    with main.get_reader() as reader:
        reader.add_entry({"feed_url": OLD, "id": "https://old.test/p", "link": "https://old.test/p", "title": "t"})
        with meta:
            meta.execute("INSERT INTO automation_dispatched VALUES ('email:r1', ?, 'https://old.test/p', 'x')", (OLD,))
        claims_at_creation = []
        real = reader.add_entry

        def _add(entry):
            claims_at_creation.extend(
                tuple(r)
                for r in meta.execute("SELECT rule_key, feed_url, entry_id FROM automation_dispatched WHERE entry_id = ?", (entry["id"],))
            )
            real(entry)

        monkeypatch.setattr(reader, "add_entry", _add)
        main.migrate_entry_to_new_host(reader, meta, OLD, "https://old.test/p", "https://new.test/p", "https://new.test/p")
    assert claims_at_creation == [("email:r1", OLD, "https://new.test/p")]


def test_a_rules_pass_waiting_on_a_change_follows_the_feed_to_its_new_url(meta, monkeypatch):
    seen = []
    assert routes.feeds.change_feed_url_route(old_url=OLD, new_url=NEW, force=1).status_code == 200
    monkeypatch.setattr("services.automation_rules._apply_hide_shorts", lambda urls: seen.append(set(urls)))
    main._run_automation_after_refresh({OLD})
    assert seen == [{OLD, NEW}]


def test_a_held_feed_is_reported_as_skipped(meta):
    service = main.feed_refresh_service
    with service.hold_feeds([OLD], timeout=1):
        assert _REAL_UPDATE_FEEDS(service, [OLD]) == [OLD]


def test_reparse_of_a_moved_feed_uses_its_new_address(meta, monkeypatch):
    assert routes.feeds.change_feed_url_route(old_url=OLD, new_url=NEW, force=1).status_code == 200
    parsed = []
    with main.get_reader() as reader:
        monkeypatch.setattr(type(reader), "update_feed", lambda self, url: parsed.append(url))
    assert routes.feeds.reparse_feed_route(feed_url=OLD).status_code == 200
    assert parsed == [NEW]


REDDIT, MOVED = "https://www.reddit.com/r/old/.rss", "https://www.reddit.com/r/new/.rss"


@pytest.fixture
def reddit_feed(meta, monkeypatch):
    with main.get_reader() as reader:
        reader.add_feed(REDDIT, allow_invalid_url=True)
    monkeypatch.setattr(main, "get_redlisten_api_key", lambda: "rl_live_x")
    post = {"subreddit": "old", "permalink": "/r/old/comments/a/t/", "title": "a", "created_utc": 1700000000, "is_self": True}
    monkeypatch.setattr(redlisten, "_get_listing", lambda *a, **kw: [post])
    return post


def _titles(feed_url):
    with main.get_reader() as reader:
        return [e.title for e in reader.get_entries(feed=feed_url)]


def test_redlisten_sync_waits_for_a_held_feed(reddit_feed, monkeypatch):
    fetched = threading.Event()
    monkeypatch.setattr(redlisten, "_get_listing", lambda *a, **kw: fetched.set() or [reddit_feed])
    with main.feed_refresh_service.hold_feeds([REDDIT], timeout=1):
        thread = _in_thread(lambda: main._redlisten_manual_sync([REDDIT]))
        assert fetched.wait(5)  # past the request, so what follows is the wait for the hold
        thread.join(0.5)
        assert thread.is_alive()
        assert _titles(REDDIT) == []
    thread.join(5)
    assert _titles(REDDIT) == ["a"]


def test_redlisten_posts_follow_a_url_change_made_during_the_fetch(reddit_feed, monkeypatch):
    def _listing(*args, **kwargs):
        assert routes.feeds.change_feed_url_route(old_url=REDDIT, new_url=MOVED, force=1).status_code == 200
        return [reddit_feed]

    monkeypatch.setattr(redlisten, "_get_listing", _listing)
    main._redlisten_manual_sync([REDDIT])
    assert _titles(MOVED) == ["a"]


def test_redlisten_sync_skips_a_feed_removed_during_the_fetch(reddit_feed, monkeypatch):
    fetched = []

    def _listing(*args, **kwargs):
        fetched.append(True)
        with main.get_reader() as reader:
            reader.delete_feed(REDDIT)
        return [reddit_feed]

    monkeypatch.setattr(redlisten, "_get_listing", _listing)
    main._redlisten_manual_sync([REDDIT])
    assert fetched and redlisten.last_error(main.get_meta_connection()) == ""
    assert _titles(REDDIT) == []


def test_redlisten_posts_stay_with_an_old_address_subscribed_again(reddit_feed):
    assert routes.feeds.change_feed_url_route(old_url=REDDIT, new_url=MOVED, force=1).status_code == 200
    with main.get_reader() as reader:
        reader.add_feed(REDDIT, allow_invalid_url=True)
    main._redlisten_manual_sync([REDDIT])
    assert (_titles(REDDIT), _titles(MOVED)) == (["a"], [])


def test_resolving_a_redirector_does_not_need_the_whole_body(meta, monkeypatch):
    """Only the final address is wanted, so a large file behind a redirector still resolves."""
    final = "https://media.test/episode.mp3"

    def _handler(request):
        if request.url.host == "feedproxy.google.com":
            return httpx.Response(302, headers={"location": final})
        return httpx.Response(200, stream=httpx.ByteStream(b"x" * 4096))

    real = main.url_guard.build_client
    monkeypatch.setattr(main.url_guard, "build_client", lambda **kw: real(**kw, transport=httpx.MockTransport(_handler)))
    monkeypatch.setattr(main.url_guard, "is_safe_outbound_url", lambda _u: True)
    monkeypatch.setattr(main.url_guard, "MAX_RESPONSE_BYTES", 1024)
    monkeypatch.setattr(main.url_guard.safe_get, "__kwdefaults__", {**(main.url_guard.safe_get.__kwdefaults__ or {}), "max_bytes": 1024})
    assert main._resolve_redirector_url("https://feedproxy.google.com/~r/x") == final
