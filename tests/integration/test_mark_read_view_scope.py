"""Mark-as-read on a filtered folder/feed view must only mark what the filter
actually shows -- tag, star_only, and (via list_entries_for_feeds) every
hide_* display preference -- not every raw unread entry in scope.

Regression: /folders/mark-read, /feeds/mark-read, and
/entries/mark-older-than-read each accepted tag/star_only/read_filter form
fields but only used them to build the redirect URL, silently marking
everything in the folder/feed regardless of what was on screen. Only
/entries/mark-range-read ("Read above/below") was already scoped correctly.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from _tenancy_helpers import configure_test_tenancy
from fastapi import FastAPI
from fastapi.testclient import TestClient

import main
import routes.entries
import routes.feeds
from services import tenancy

FEED_A = "https://a.example.test/feed"
FEED_B = "https://b.example.test/feed"
UNCAT = main.UNCATEGORIZED_FOLDER_ID
OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)
_ASYNC_HEADER = {"X-Requested-With": "lectio-mark-read"}


@pytest.fixture
def configured(tmp_path):
    saved = tenancy._layout
    main.close_thread_db_pools()
    configure_test_tenancy(tmp_path)
    main.ensure_meta_schema()
    with main._app_settings_cache_lock:
        main._app_settings_cache.clear()
    try:
        yield
    finally:
        with main._app_settings_cache_lock:
            main._app_settings_cache.clear()
        main.close_thread_db_pools()
        tenancy._layout = saved


def _seed_entry(reader, *, feed_url: str, entry_id: str, published=OLD) -> None:
    reader.add_entry(
        {
            "feed_url": feed_url,
            "id": entry_id,
            "link": f"{feed_url}#{entry_id}",
            "title": f"Post {entry_id}",
            "published": published,
        }
    )


def _folder_app():
    app = FastAPI()
    app.post("/folders/mark-read")(routes.feeds.mark_folder_as_read)
    return app


def _feed_app():
    app = FastAPI()
    app.post("/feeds/mark-read")(routes.feeds.mark_feed_as_read)
    return app


def _older_than_app():
    app = FastAPI()
    app.post("/entries/mark-older-than-read")(routes.entries.mark_entries_older_than_read)
    return app


def test_folder_mark_read_respects_tag_filter(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id="tagged")
        _seed_entry(reader, feed_url=FEED_A, entry_id="untagged")
    main.set_manual_tags_for_entry(FEED_A, "tagged", "widgets")

    with TestClient(_folder_app()) as client:
        r = client.post(
            "/folders/mark-read",
            data={
                "folder_id": str(UNCAT),
                "tag": "widgets",
            },
            headers=_ASYNC_HEADER,
        )
    assert r.status_code == 200
    assert r.json()["marked"] == 1

    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "tagged")).read
        assert not reader.get_entry((FEED_A, "untagged")).read


def test_folder_mark_read_respects_star_only(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id="starred")
        _seed_entry(reader, feed_url=FEED_A, entry_id="unstarred")
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO saved_entries (feed_url, entry_id) VALUES (?, ?)", (FEED_A, "starred"))
        conn.commit()

    with TestClient(_folder_app()) as client:
        r = client.post(
            "/folders/mark-read",
            data={
                "folder_id": str(UNCAT),
                "star_only": "1",
            },
            headers=_ASYNC_HEADER,
        )
    assert r.status_code == 200
    assert r.json()["marked"] == 1

    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "starred")).read
        assert not reader.get_entry((FEED_A, "unstarred")).read


def test_folder_mark_read_unfiltered_still_marks_everything(configured):
    """No filter active -- must still behave like before this fix (the whole
    folder), not silently narrow to nothing."""
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        reader.add_feed(FEED_B, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id="a1")
        _seed_entry(reader, feed_url=FEED_B, entry_id="b1")

    with TestClient(_folder_app()) as client:
        r = client.post("/folders/mark-read", data={"folder_id": str(UNCAT)}, headers=_ASYNC_HEADER)
    assert r.status_code == 200
    assert r.json()["marked"] == 2

    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "a1")).read
        assert reader.get_entry((FEED_B, "b1")).read


def test_folder_mark_read_respects_locked_comic_hide_pref(configured):
    """A locked comic hide_locked_comics keeps out of the list must not be
    swallowed by "mark folder as read" either -- same principle as the
    unread-badge fix, applied to the mark-read action itself."""
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id="locked")
        _seed_entry(reader, feed_url=FEED_A, entry_id="normal")
    with main.get_meta_connection() as conn:
        conn.execute(
            "INSERT INTO entry_lead_images (feed_url, entry_id, image_url, fetched_at, locked_until) VALUES (?, ?, NULL, ?, ?)",
            (FEED_A, "locked", 0, 4102444800.0),  # locked until year 2100
        )
        main.upsert_feed_display_pref(conn, FEED_A, "hide_locked_comics", 1)

    with TestClient(_folder_app()) as client:
        r = client.post("/folders/mark-read", data={"folder_id": str(UNCAT)}, headers=_ASYNC_HEADER)
    assert r.status_code == 200
    assert r.json()["marked"] == 1

    with main.get_reader() as reader:
        assert not reader.get_entry((FEED_A, "locked")).read
        assert reader.get_entry((FEED_A, "normal")).read


def test_feed_mark_read_respects_tag_filter(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id="tagged")
        _seed_entry(reader, feed_url=FEED_A, entry_id="untagged")
    main.set_manual_tags_for_entry(FEED_A, "tagged", "widgets")

    with TestClient(_feed_app()) as client:
        r = client.post(
            "/feeds/mark-read",
            data={
                "folder_id": str(UNCAT),
                "feed_url": FEED_A,
                "tag": "widgets",
            },
            headers=_ASYNC_HEADER,
        )
    assert r.status_code == 200
    assert r.json()["marked"] == 1

    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "tagged")).read
        assert not reader.get_entry((FEED_A, "untagged")).read


def test_mark_older_than_respects_tag_filter(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id="tagged-old", published=OLD)
        _seed_entry(reader, feed_url=FEED_A, entry_id="untagged-old", published=OLD)
    main.set_manual_tags_for_entry(FEED_A, "tagged-old", "widgets")

    with TestClient(_older_than_app()) as client:
        r = client.post(
            "/entries/mark-older-than-read",
            data={
                "folder_id": str(UNCAT),
                "max_age_days": "1",
                "tag": "widgets",
            },
            headers=_ASYNC_HEADER,
        )
    assert r.status_code == 200
    assert r.json()["marked"] == 1

    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "tagged-old")).read
        assert not reader.get_entry((FEED_A, "untagged-old")).read


def test_feed_and_folder_mark_read_respect_filter_term(configured):
    """With "Filter this view" active the menu sends filter_term; only the posts it matches are marked."""
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        for entry_id in ("games", "other", "applied"):
            _seed_entry(reader, feed_url=FEED_A, entry_id=entry_id)
    main.feed_tag_service.record_entry_tags(FEED_A, [("games", ["Games"]), ("other", ["News"]), ("applied", ["Games"])])
    main.set_manual_tags_for_entry(FEED_A, "applied", "keepme")

    with TestClient(_feed_app()) as client:
        r = client.post(
            "/feeds/mark-read",
            data={"folder_id": str(UNCAT), "feed_url": FEED_A, "filter_term": "tag:games tagged:!keepme"},
            headers=_ASYNC_HEADER,
        )
    assert r.json()["marked"] == 1
    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "games")).read
        assert not reader.get_entry((FEED_A, "other")).read
        assert not reader.get_entry((FEED_A, "applied")).read

    with TestClient(_folder_app()) as client:
        r = client.post(
            "/folders/mark-read",
            data={"folder_id": str(UNCAT), "filter_term": "tag:!games"},
            headers=_ASYNC_HEADER,
        )
    assert r.json()["marked"] == 1
    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "other")).read
        assert not reader.get_entry((FEED_A, "applied")).read


def _seed_pair_around_a_load(entry_ids: tuple[str, str]) -> float:
    """Seed one entry, then another a moment later; return a render time that falls between their arrival times."""
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id=entry_ids[0])
    time.sleep(0.05)
    with main.get_reader() as reader:
        _seed_entry(reader, feed_url=FEED_A, entry_id=entry_ids[1])
        before = reader.get_entry((FEED_A, entry_ids[0])).added
        after = reader.get_entry((FEED_A, entry_ids[1])).added
    assert before is not None and after is not None and before < after
    return (before.timestamp() + after.timestamp()) / 2


def test_mark_read_skips_posts_that_arrived_after_the_list_loaded(configured):
    loaded_at = _seed_pair_around_a_load(("seen", "arrived-later"))

    with TestClient(_folder_app()) as client:
        r = client.post(
            "/folders/mark-read",
            data={"folder_id": str(UNCAT), "loaded_before": str(loaded_at)},
            headers=_ASYNC_HEADER,
        )
    assert r.json()["marked"] == 1
    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "seen")).read
        assert not reader.get_entry((FEED_A, "arrived-later")).read


def test_feed_and_older_than_mark_read_skip_late_arrivals_too(configured):
    loaded_at = _seed_pair_around_a_load(("seen", "arrived-later"))

    with TestClient(_older_than_app()) as client:
        r = client.post(
            "/entries/mark-older-than-read",
            data={"folder_id": str(UNCAT), "max_age_days": "1", "loaded_before": str(loaded_at)},
            headers=_ASYNC_HEADER,
        )
    assert r.json()["marked"] == 1  # both are old by post date; only the one that arrived before the load qualifies
    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "seen")).read
        assert not reader.get_entry((FEED_A, "arrived-later")).read

    with TestClient(_feed_app()) as client:
        r = client.post(
            "/feeds/mark-read",
            data={"folder_id": str(UNCAT), "feed_url": FEED_A, "loaded_before": str(loaded_at)},
            headers=_ASYNC_HEADER,
        )
    assert r.json()["marked"] == 0
    with main.get_reader() as reader:
        assert not reader.get_entry((FEED_A, "arrived-later")).read


def test_non_finite_loaded_before_is_ignored(configured):
    _seed_pair_around_a_load(("a", "b"))
    with TestClient(_folder_app()) as client:
        r = client.post("/folders/mark-read", data={"folder_id": str(UNCAT), "loaded_before": "nan"}, headers=_ASYNC_HEADER)
    assert r.status_code == 200 and r.json()["marked"] == 2


def test_feed_and_folder_mark_read_respect_search_query(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        for entry_id in ("miss", "miss2"):
            _seed_entry(reader, feed_url=FEED_A, entry_id=entry_id)

    with main.get_reader() as reader:
        for entry_id in ("hit", "hit2"):
            reader.add_entry(
                {"feed_url": FEED_A, "id": entry_id, "link": f"{FEED_A}#{entry_id}", "title": f"Needle {entry_id}", "published": OLD}
            )

    with TestClient(_feed_app()) as client:
        r = client.post(
            "/feeds/mark-read",
            data={"folder_id": str(UNCAT), "feed_url": FEED_A, "q": "needle"},
            headers=_ASYNC_HEADER,
        )
    assert r.json()["marked"] == 2
    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "hit")).read
        assert not reader.get_entry((FEED_A, "miss")).read

    with TestClient(_folder_app()) as client:
        r = client.post("/folders/mark-read", data={"folder_id": str(UNCAT), "q": "no-such-term"}, headers=_ASYNC_HEADER)
    assert r.json()["marked"] == 0


def test_older_than_and_newer_than_unread_respect_search_query(configured):
    old, recent = OLD, datetime.now(timezone.utc)
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        for entry_id, title, published in (
            ("hit-old", "Needle old", old),
            ("miss-old", "Plain old", old),
            ("hit-new", "Needle new", recent),
            ("miss-new", "Plain new", recent),
        ):
            reader.add_entry({"feed_url": FEED_A, "id": entry_id, "link": f"{FEED_A}#{entry_id}", "title": title, "published": published})

    with TestClient(_older_than_app()) as client:
        r = client.post(
            "/entries/mark-older-than-read",
            data={"folder_id": str(UNCAT), "max_age_days": "30", "list_feed_url": FEED_A, "q": "needle"},
            headers=_ASYNC_HEADER,
        )
    assert r.json()["marked"] == 1
    with main.get_reader() as reader:
        assert reader.get_entry((FEED_A, "hit-old")).read
        assert not reader.get_entry((FEED_A, "miss-old")).read

    with main.get_reader() as reader:
        for entry_id in ("hit-new", "miss-new"):
            reader.mark_entry_as_read((FEED_A, entry_id))
    app = FastAPI()
    app.post("/entries/mark-newer-than-unread")(routes.entries.mark_entries_newer_than_unread)
    with TestClient(app) as client:
        r = client.post(
            "/entries/mark-newer-than-unread",
            data={"folder_id": str(UNCAT), "min_age_days": "30", "list_feed_url": FEED_A, "q": "needle"},
            headers=_ASYNC_HEADER,
        )
    assert r.json()["unmarked"] == 1
    with main.get_reader() as reader:
        assert not reader.get_entry((FEED_A, "hit-new")).read
        assert reader.get_entry((FEED_A, "miss-new")).read


def _seed_feed_tag_and_inbox_entries():
    """Three posts: "starred" (starred, feed-tagged "gadgets"), "tagged" (manually tagged only), "plain" (neither)."""
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        for entry_id in ("starred", "tagged", "plain"):
            _seed_entry(reader, feed_url=FEED_A, entry_id=entry_id)
    main.set_manual_tags_for_entry(FEED_A, "tagged", "widgets")
    main.feed_tag_service.record_entry_tags(FEED_A, [("starred", ["Gadgets"])])
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO saved_entries (feed_url, entry_id) VALUES (?, ?)", (FEED_A, "starred"))
        conn.commit()


def _read_ids() -> set[str]:
    with main.get_reader() as reader:
        return {entry.id for entry in reader.get_entries(feed=FEED_A, read=True)}


_SCOPED_ACTIONS = [
    (_folder_app, "/folders/mark-read", {}),
    (_feed_app, "/feeds/mark-read", {"feed_url": FEED_A}),
    (_older_than_app, "/entries/mark-older-than-read", {"max_age_days": "1"}),
]
_SCOPES = [{"feed_tag": "gadgets"}, {"star_only": "1", "kept": "starred"}]


@pytest.mark.parametrize("scope", _SCOPES, ids=["feed-tag", "inbox"])
@pytest.mark.parametrize("make_app,path,extra", _SCOPED_ACTIONS, ids=["folder", "feed", "older-than"])
def test_mark_read_respects_feed_tag_and_inbox_scope(configured, make_app, path, extra, scope):
    _seed_feed_tag_and_inbox_entries()

    with TestClient(make_app()) as client:
        r = client.post(path, data={"folder_id": str(UNCAT), **extra, **scope}, headers=_ASYNC_HEADER)
    assert r.status_code == 200
    assert _read_ids() == {"starred"}


def test_mark_newer_than_unread_respects_feed_tag(configured):
    """Kept posts are never un-marked and only the starred post carries the feed tag, so nothing changes. (The Inbox needs no case:
    everything in it is kept.)"""
    _seed_feed_tag_and_inbox_entries()
    with main.get_reader() as reader:
        for entry_id in ("tagged", "plain"):
            reader.mark_entry_as_read((FEED_A, entry_id))
    app = FastAPI()
    app.post("/entries/mark-newer-than-unread")(routes.entries.mark_entries_newer_than_unread)

    with TestClient(app) as client:
        r = client.post(
            "/entries/mark-newer-than-unread",
            data={"folder_id": str(UNCAT), "min_age_days": "100000", "feed_tag": "gadgets"},
            headers={"X-Requested-With": "lectio-mark-read"},
        )
    assert r.status_code == 200
    assert _read_ids() == {"tagged", "plain"}


@pytest.mark.parametrize("scope", _SCOPES, ids=["feed-tag", "inbox"])
def test_mark_range_read_respects_feed_tag_and_inbox_scope(configured, scope):
    """Only the anchor is in view under either scope, so there is nothing above or below it to mark."""
    _seed_feed_tag_and_inbox_entries()
    app = FastAPI()
    app.post("/entries/mark-range-read")(routes.entries.mark_entries_range_read)

    with TestClient(app) as client:
        for direction in ("above", "below"):
            r = client.post(
                "/entries/mark-range-read",
                data={"folder_id": str(UNCAT), "feed_url": FEED_A, "entry_id": "starred", "direction": direction, **scope},
                headers={"X-Requested-With": "lectio-post-range-read"},
            )
            assert r.status_code == 200
    assert _read_ids() == set()


def test_mark_range_read_in_inbox_defaults_to_star_date_order(configured):
    """The Inbox link carries no sort, and the list opens newest-starred first: "above" must follow that order."""
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        for day, entry_id in enumerate(("p1", "p2", "p3"), start=1):
            _seed_entry(reader, feed_url=FEED_A, entry_id=entry_id, published=datetime(2026, 1, day, tzinfo=timezone.utc))
    with main.get_meta_connection() as conn:
        # On screen: p2, p3, p1.
        for entry_id, day in (("p2", 3), ("p3", 2), ("p1", 1)):
            conn.execute(
                "INSERT INTO saved_entries (feed_url, entry_id, saved_at) VALUES (?, ?, ?)",
                (FEED_A, entry_id, f"2026-02-0{day} 00:00:00"),
            )
        conn.commit()
    app = FastAPI()
    app.post("/entries/mark-range-read")(routes.entries.mark_entries_range_read)

    with TestClient(app) as client:
        r = client.post(
            "/entries/mark-range-read",
            data={
                "folder_id": str(UNCAT),
                "feed_url": FEED_A,
                "entry_id": "p3",
                "direction": "above",
                "star_only": "1",
                "kept": "starred",
            },
            headers={"X-Requested-With": "lectio-post-range-read"},
        )
    assert r.status_code == 200
    assert _read_ids() == {"p2"}


@pytest.mark.parametrize("form_id", ["context-mark-read-folder-form", "context-mark-read-feed-form"])
def test_sidebar_mark_read_forms_carry_no_view_filter(form_id):
    """Right-click "Mark as read" marks whatever was clicked, whatever the open view is filtered to (in Saved, JS adds ``star_only``)."""
    template = (Path(main.__file__).parent / "templates" / "index.html").read_text()
    form = template.split(f'<form id="{form_id}"', 1)[1].split("</form>", 1)[0]
    assert set(re.findall(r'name="([^"]+)"', form)) <= {"folder_id", "feed_url", "list_feed_url"}


def _seed_captured_article() -> str:
    """A starred, captured article: it lives in the Saved Articles feed, which belongs to no folder."""
    saved = main.saved_articles_service.SAVED_FEED_URL
    with main.get_reader() as reader:
        reader.add_feed(saved, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=saved, entry_id="captured")
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id="unsaved")
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO saved_entries (feed_url, entry_id) VALUES (?, 'captured')", (saved,))
        conn.commit()
    return saved


def _is_read(feed_url: str, entry_id: str) -> bool:
    with main.get_reader() as reader:
        return bool(reader.get_entry((feed_url, entry_id)).read)


def _root_id() -> int:
    with main.get_meta_connection() as conn:
        return main.get_root_folder_id(conn)


@pytest.mark.parametrize("folder", [_root_id, lambda: UNCAT], ids=["root", "uncategorized"])
@pytest.mark.parametrize(
    "make_app,path,extra",
    [(_folder_app, "/folders/mark-read", {}), (_older_than_app, "/entries/mark-older-than-read", {"max_age_days": "1"})],
    ids=["folder", "older-than"],
)
def test_saved_view_mark_read_includes_captured_articles(configured, make_app, path, extra, folder):
    saved = _seed_captured_article()

    with TestClient(make_app()) as client:
        r = client.post(path, data={"folder_id": str(folder()), "star_only": "1", **extra}, headers=_ASYNC_HEADER)
    assert r.status_code == 200
    assert _is_read(saved, "captured")
    assert not _is_read(FEED_A, "unsaved")


def test_feeds_view_mark_read_leaves_captured_articles_alone(configured):
    saved = _seed_captured_article()

    with TestClient(_folder_app()) as client:
        client.post("/folders/mark-read", data={"folder_id": str(_root_id())}, headers=_ASYNC_HEADER)
    assert not _is_read(saved, "captured")


def test_saved_view_range_read_can_anchor_on_a_captured_article(configured):
    saved = _seed_captured_article()
    with main.get_reader() as reader:
        _seed_entry(reader, feed_url=saved, entry_id="newer", published=datetime(2026, 1, 2, tzinfo=timezone.utc))
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO saved_entries (feed_url, entry_id) VALUES (?, 'newer')", (saved,))
        conn.commit()
    app = FastAPI()
    app.post("/entries/mark-range-read")(routes.entries.mark_entries_range_read)

    with TestClient(app) as client:
        client.post(
            "/entries/mark-range-read",
            data={"folder_id": str(_root_id()), "feed_url": saved, "entry_id": "newer", "direction": "above", "star_only": "1"},
            headers={"X-Requested-With": "lectio-post-range-read"},
        )
    assert _is_read(saved, "captured")


@pytest.mark.parametrize("star_only,marked", [("0", False), (None, True)], ids=["toolbar", "right-click"])
def test_folder_mark_read_and_disabled_feeds(configured, star_only, marked):
    """The Feeds list hides a disabled feed, so the toolbar (which posts the view) leaves it alone; right-click marks what was clicked."""
    with main.get_reader() as reader:
        reader.add_feed(FEED_A, allow_invalid_url=True, exist_ok=True)
        _seed_entry(reader, feed_url=FEED_A, entry_id="hidden")
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO disabled_feeds (feed_url) VALUES (?)", (FEED_A,))
        conn.commit()

    data = {"folder_id": str(UNCAT)} | ({} if star_only is None else {"star_only": star_only})
    with TestClient(_folder_app()) as client:
        client.post("/folders/mark-read", data=data, headers=_ASYNC_HEADER)
    assert _is_read(FEED_A, "hidden") is marked


@pytest.mark.parametrize("make_app,path,extra", _SCOPED_ACTIONS[:2], ids=["folder", "feed"])
def test_saved_mark_read_takes_starred_and_tagged_posts_only(configured, make_app, path, extra):
    """What right-click posts in the Saved tree (``star_only`` alone)."""
    _seed_feed_tag_and_inbox_entries()

    with TestClient(make_app()) as client:
        r = client.post(path, data={"folder_id": str(UNCAT), "star_only": "1", **extra}, headers=_ASYNC_HEADER)
    assert r.status_code == 200
    assert _read_ids() == {"starred", "tagged"}
