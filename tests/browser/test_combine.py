"""Settings → Utilities duplicate finder: Combine when no candidate can be fetched. It unsubscribes feeds, so it is covered here."""

from __future__ import annotations

import sqlite3
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, expect
from reader import make_reader

pytestmark = pytest.mark.browser


def _subscribe(lectio, urls):
    """Put extra feeds beside the seeded ones, in the Tech folder."""
    with make_reader(str(lectio.user_dir / "lectio_reader.sqlite")) as reader:
        for url in urls:
            reader.add_feed(url)
            reader.disable_feed_updates(url)
    with sqlite3.connect(lectio.user_dir / "lectio_meta.sqlite3") as conn:
        (folder_id,) = conn.execute("SELECT id FROM folders WHERE name = 'Tech'").fetchone()
        conn.executemany("INSERT INTO folder_feeds (folder_id, feed_url) VALUES (?, ?)", [(folder_id, u) for u in urls])


def _feed_urls(lectio) -> set[str]:
    with make_reader(str(lectio.user_dir / "lectio_reader.sqlite")) as reader:
        return {f.url for f in reader.get_feeds()}


def _starred(lectio) -> set[tuple[str, str]]:
    with sqlite3.connect(lectio.user_dir / "lectio_meta.sqlite3") as conn:
        return set(conn.execute("SELECT feed_url, entry_id FROM saved_entries"))


def _star_an_entry(lectio, url):
    with make_reader(str(lectio.user_dir / "lectio_reader.sqlite")) as reader:
        reader.add_entry({"feed_url": url, "id": "kept-1", "link": "https://gamma.invalid/kept-1", "title": "kept"})
    with sqlite3.connect(lectio.user_dir / "lectio_meta.sqlite3") as conn:
        conn.execute("INSERT INTO saved_entries (feed_url, entry_id) VALUES (?, 'kept-1')", (url,))


def _compare_with_every_fetch_failing(page: Page, lectio, urls, starred_in=None):
    _subscribe(lectio, urls)
    if starred_in:
        _star_an_entry(lectio, starred_in)

    def fail_every_fetch(route):
        asked = parse_qs(urlparse(route.request.url).query)["url"]
        route.fulfill(json=[{"error": "HTTP 403"}] * len(asked))

    page.route("**/feeds/compare?*", fail_every_fetch)
    page.goto(lectio.url)
    page.evaluate("window.openSettingsModal('utilities')")
    page.locator("#dedup-feeds-btn").click()
    group = page.locator(".dedup-compare-group").filter(has_text=urls[0]).first  # a pair can be listed by more than one tier
    group.locator(".dedup-title-compare-btn").click()
    return group.locator(".dedup-title-compare-result")


def test_combine_is_offered_for_trivially_different_urls_that_all_fail(page: Page, lectio):
    urls = ["https://gamma.invalid/feed", "http://www.gamma.invalid/feed/"]
    result = _compare_with_every_fetch_failing(page, lectio, urls, starred_in=urls[1])

    expect(result).to_contain_text("Its articles, stars and tags move to the one you keep")
    expect(result.get_by_role("radio")).to_have_count(2)
    result.get_by_role("radio", name=urls[0], exact=True).check()
    page.once("dialog", lambda dialog: dialog.accept())  # "they're then unsubscribed" confirm
    with page.expect_response(lambda r: r.url.endswith("/feeds/combine")):
        result.get_by_role("button", name="Combine 2 feeds").click()

    assert urls[0] in _feed_urls(lectio) and urls[1] not in _feed_urls(lectio)
    assert _starred(lectio) & {(u, "kept-1") for u in urls} == {(urls[0], "kept-1")}  # moved, not copied
    with make_reader(str(lectio.user_dir / "lectio_reader.sqlite")) as reader:
        assert reader.get_entry((urls[0], "kept-1")).read is False  # an article only the removed feed had arrives still unread


@pytest.mark.parametrize(
    "urls",
    [
        # Grouped by the duplicate finder as format variants or query variants, but not the same address.
        ["https://delta.invalid/?feed=atom", "https://delta.invalid/?feed=rss2"],
        ["https://delta.invalid/rss?url=https://y.invalid/a/", "https://delta.invalid/rss?url=https://y.invalid/a"],
    ],
)
def test_combine_is_still_refused_for_different_feeds_that_all_fail(page: Page, lectio, urls):
    result = _compare_with_every_fetch_failing(page, lectio, urls)

    expect(result).to_contain_text("nothing to combine")
    expect(result.get_by_role("radio")).to_have_count(0)
