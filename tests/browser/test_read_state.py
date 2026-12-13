"""Behavior in app.js that loses data or changes read state."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.browser


def _posts(page: Page):
    return page.locator(".posts .post-item")


def _post(page: Page, entry_id: str):
    return page.locator(f'.posts .post-item[data-post-entry-id="{entry_id}"]')


def _folder(page: Page, tree: str, name: str):
    return page.locator(f".{tree} .tree-item").filter(has_text=name)


def test_settings_save_before_the_form_loads_posts_nothing(page: Page, lectio):
    held, posted = [], []

    def hold_load(route):
        if route.request.method == "GET":
            held.append(route)  # never answered: the form stays empty
        else:
            posted.append(route.request.post_data)
            route.continue_()

    page.route("**/settings/all", hold_load)
    page.goto(lectio.url)
    page.evaluate("window.openSettingsModal('account')")
    page.locator('[data-settings-save="account"]').click()

    expect(page.get_by_text("Settings have not loaded yet. Try again.")).to_be_visible()
    assert held and not posted


def test_mark_read_menu_follows_in_app_navigation(page: Page, lectio):
    page.goto(lectio.url)
    _folder(page, "feeds-tree-children", "Tech").click()
    expect(_post(page, "alpha-1")).to_be_visible()
    page.evaluate("window.notReloaded = true")
    _folder(page, "feeds-tree-children", "Art").click()
    expect(_post(page, "beta-1")).to_be_visible()
    assert page.evaluate("window.notReloaded"), "the folder switch reloaded the page, so this proves nothing"

    page.locator(".mark-read-summary").click()
    with page.expect_response(lambda r: r.request.method == "POST" and "mark-read" in r.url):
        page.get_by_role("menuitem", name="This folder").click()

    assert lectio.read_ids() == {f"beta-{n}" for n in range(1, 5)}


@pytest.mark.parametrize(("button", "slice_"), [("above", slice(0, 1)), ("below", slice(2, None))])
def test_read_above_and_below_in_the_inbox_follow_star_order(page: Page, lectio, button, slice_):
    page.goto(f"{lectio.url}/?star_only=1")
    page.locator(".saved-inbox-item").click()
    expect(_posts(page)).to_have_count(3)
    order = [_posts(page).nth(i).get_attribute("data-post-entry-id") for i in range(3)]
    assert order == ["beta-2", "alpha-1", "alpha-3"]  # newest star first, unlike either publish order

    _post(page, order[1]).click(button="right")
    with page.expect_response(lambda r: r.url.endswith("/entries/mark-range-read")):
        page.locator(f"#ctx-post-mark-{button}-read").click()

    # Neither the tagged-only alpha-4 nor anything unsaved.
    assert lectio.read_ids() == set(order[slice_])


def test_right_click_mark_read_in_saved_marks_only_saved_posts(page: Page, lectio):
    page.goto(f"{lectio.url}/?star_only=1")
    _folder(page, "saved-tree-children", "Tech").click(button="right")
    with page.expect_response(lambda r: r.url.endswith("/folders/mark-read")):
        page.locator("#ctx-mark-read").click()

    assert lectio.read_ids() == {"alpha-1", "alpha-3", "alpha-4"}


def test_read_above_uses_the_folder_on_screen_after_in_app_navigation(page: Page, lectio):
    page.goto(lectio.url)
    _folder(page, "feeds-tree-children", "Tech").click()
    expect(_post(page, "alpha-1")).to_be_visible()
    page.evaluate("window.notReloaded = true")
    _folder(page, "feeds-tree-children", "Art").click()
    expect(_post(page, "beta-1")).to_be_visible()
    assert page.evaluate("window.notReloaded"), "the folder switch reloaded the page, so this proves nothing"

    ids = [_posts(page).nth(i).get_attribute("data-post-entry-id") for i in range(4)]
    _post(page, ids[2]).click(button="right")
    with page.expect_response(lambda r: r.url.endswith("/entries/mark-range-read")):
        page.locator("#ctx-post-mark-above-read").click()

    assert lectio.read_ids() == set(ids[:2])
