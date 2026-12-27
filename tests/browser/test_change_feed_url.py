"""Settings → Feed Properties → Change URL lands on the changed feed's posts."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, expect

from tests.browser.seed import feed_url

pytestmark = pytest.mark.browser


def _change_alpha_url(page: Page, lectio, query: str) -> set[str]:
    """Run Change URL from *query* and return the landing URL's parameter names. The seeded beta feed stands in for the new URL."""
    page.route("**/feeds/change-url", lambda route: route.fulfill(json={"ok": True, "new_url": feed_url("beta")}))
    page.goto(f"{lectio.url}/?{query}")
    page.evaluate(
        """url => {
            document.getElementById('feed-prop-xml').textContent = url;
            document.getElementById('feed-prop-change-url-input').value = url + '?new';
            document.getElementById('feed-prop-change-url-save').click();
        }""",
        feed_url("alpha"),
    )
    page.wait_for_url("**list_feed_url=*")
    expect(page.locator(".post-item", has_text="beta-1")).to_be_visible()
    return set(parse_qs(urlparse(page.url).query))


def test_change_url_from_the_landing_page_opens_the_feed(page: Page, lectio):
    # Only view preferences survive: the landing flag, the search and the open article belong to the page being left.
    query = f"home=1&read_filter=unread&q=alpha&entry_id=alpha-1&feed_url={feed_url('alpha')}"
    assert _change_alpha_url(page, lectio, query) == {"list_feed_url", "read_filter"}


@pytest.mark.parametrize("query", ["read_filter=history", "home=1&star_only=1&read_filter=all&sort_by=starred"])
def test_change_url_from_history_or_saved_opens_the_whole_feed(page: Page, lectio, query):
    # Both are views of their own that would leave the changed feed looking empty.
    assert _change_alpha_url(page, lectio, query) == {"list_feed_url"}
