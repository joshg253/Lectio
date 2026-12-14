"""The opt-in full-app image overlay: who gets it, how it closes, and that it takes the click away from links and Read Mode paging."""

from __future__ import annotations

import io
import re
from datetime import UTC, datetime

import pytest
from PIL import Image
from playwright.sync_api import Page, expect
from reader import make_reader

from tests.browser.seed import feed_url

pytestmark = pytest.mark.browser

BODY = (
    '<p>Strip:</p><p><a href="https://alpha.invalid/next"><img src="https://alpha.invalid/strip.png" alt="strip"></a></p>'
    '<p><a href="https://alpha.invalid/share"><img src="https://alpha.invalid/icon-strip.png" alt="icon"></a></p>'
)


@pytest.fixture
def strip_page(page: Page, lectio):
    """An extra unread entry whose body is a linked picture, served by a stub."""
    png = io.BytesIO()
    Image.new("RGB", (600, 400), "gray").save(png, "PNG")
    page.route(lambda url: "strip.png" in url, lambda route: route.fulfill(body=png.getvalue(), content_type="image/png"))
    icon = io.BytesIO()
    Image.new("RGB", (24, 24), "gray").save(icon, "PNG")
    page.route(lambda url: "icon-strip.png" in url, lambda route: route.fulfill(body=icon.getvalue(), content_type="image/png"))
    with make_reader(str(lectio.user_dir / "lectio_reader.sqlite")) as reader:
        reader.add_entry(
            {
                "feed_url": feed_url("alpha"),
                "id": "alpha-pic",
                "link": "https://alpha.invalid/pic",
                "title": "alpha-pic",
                "published": datetime(2026, 3, 1, tzinfo=UTC),
                "content": [{"value": BODY, "type": "text/html"}],
            }
        )
    return page


def _open(page: Page, lectio):
    page.goto(lectio.url)
    page.locator(".feeds-tree-children .tree-item").filter(has_text="Tech").first.click()
    page.locator('.posts .post-item[data-post-entry-id="alpha-pic"]').click()
    picture = page.locator(".entry-content img[alt='strip'], img.entry-lead-image").first
    expect(picture).to_be_visible()
    return picture


def _enable_folder(page: Page, lectio):
    page.goto(lectio.url)
    page.locator(".feeds-tree-children .tree-item").filter(has_text="Tech").first.click(button="right")
    page.locator("#ctx-folder-properties").click()
    box = page.locator("#folder-prop-image-overlay")
    expect(box).to_have_attribute("data-folder-id", re.compile(r"\d+"))  # the dialog's data has loaded
    with page.expect_response(lambda r: "/folders/image-overlay" in r.url):
        box.check()


def _click_is_taken(picture, **modifiers) -> bool:
    """Click and report whether the app cancelled the link, without letting the browser follow it."""
    return picture.evaluate(
        "(img, modifiers) => { let prevented = true; window.addEventListener('click', e => { prevented = e.defaultPrevented;"
        " e.preventDefault(); }, {once: true}); img.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true,"
        " ...modifiers})); return prevented; }",
        modifiers,
    )


def test_modified_clicks_and_small_icons_keep_their_link(strip_page: Page, lectio):
    page = strip_page
    _enable_folder(page, lectio)
    picture = _open(page, lectio)
    assert _click_is_taken(picture, ctrlKey=True) is False
    assert _click_is_taken(picture, metaKey=True) is False
    icon = page.locator(".entry-content img[alt='icon']")
    expect(icon).to_have_js_property("naturalWidth", 24)
    assert _click_is_taken(icon) is False
    expect(page.locator("dialog.image-overlay")).to_have_count(0)


def test_a_browser_without_modal_dialogs_keeps_the_link(strip_page: Page, lectio):
    page = strip_page
    page.add_init_script("delete HTMLDialogElement.prototype.showModal")
    _enable_folder(page, lectio)
    assert _click_is_taken(_open(page, lectio)) is False


def test_click_outside_closes_and_the_picture_does_not(strip_page: Page, lectio):
    page = strip_page
    _enable_folder(page, lectio)
    _open(page, lectio).click()
    overlay = page.locator("dialog.image-overlay")
    expect(overlay.locator("img")).to_have_attribute("referrerpolicy", "no-referrer")
    overlay.locator("img").click()
    expect(overlay).to_be_visible()
    page.mouse.click(20, 450)
    expect(overlay).to_be_hidden()


def _pick_for_feed(page: Page, value: str) -> None:
    """Choose in Feed Properties once it has loaded: a choice made sooner is ignored and overwritten."""
    select = page.locator("#feed-prop-image-overlay")
    expect(select).to_have_attribute("data-feed-url", re.compile(r"."))
    select.select_option(value)


def test_feed_properties_can_turn_it_on_for_one_feed(strip_page: Page, lectio):
    page = strip_page
    page.goto(lectio.url)
    page.get_by_role("button", name="Toggle feeds").last.click()
    page.get_by_role("link", name="alpha.invalid").first.click(button="right")
    page.locator("#ctx-feed-properties").click()
    page.locator('[data-feed-prop-tab="content"]').click()
    with page.expect_response(lambda r: "/feeds/display-prefs" in r.url and r.request.method == "POST"):
        _pick_for_feed(page, "1")
    _open(page, lectio).click()
    expect(page.locator("dialog.image-overlay")).to_be_visible()
    page.keyboard.press("Escape")
    page.locator(".feeds-tree-children .tree-item").filter(has_text="Art").first.click()
    page.locator('.posts .post-item[data-post-entry-id="beta-1"]').click()
    expect(page.locator(".entry-pane-title")).to_have_attribute("data-post-image-overlay", "0")


@pytest.mark.parametrize("level", ["feed", "folder"])
def test_changing_the_setting_applies_to_the_article_already_open(strip_page: Page, lectio, level):
    page = strip_page
    _open(page, lectio)
    if level == "feed":
        page.get_by_role("button", name="Toggle feeds").last.click()
        page.get_by_role("link", name="alpha.invalid").first.click(button="right")
        page.locator("#ctx-feed-properties").click()
        page.locator('[data-feed-prop-tab="content"]').click()
        _pick_for_feed(page, "1")
    else:
        page.locator(".feeds-tree-children .tree-item").filter(has_text="Tech").first.click(button="right")
        page.locator("#ctx-folder-properties").click()
        box = page.locator("#folder-prop-image-overlay")
        expect(box).to_have_attribute("data-folder-id", re.compile(r"\d+"))
        box.check()
    expect(page.locator(".entry-pane-title")).to_have_attribute("data-post-image-overlay", "1")


def test_off_by_default_so_a_linked_image_follows_its_link(strip_page: Page, lectio):
    picture = _open(strip_page, lectio)
    clicked = picture.evaluate(
        "img => { let prevented; document.addEventListener('click', e => { prevented = e.defaultPrevented; e.preventDefault(); },"
        " {once: true}); img.click(); return prevented; }"
    )
    assert clicked is False
    expect(strip_page.locator("dialog.image-overlay")).to_have_count(0)


def test_folder_setting_opens_the_image_over_the_app_and_closes(strip_page: Page, lectio):
    page = strip_page
    _enable_folder(page, lectio)
    picture = _open(page, lectio)
    address = page.url
    overlay = page.locator("dialog.image-overlay")

    picture.click()
    expect(overlay).to_be_visible()
    expect(overlay.locator("img")).to_have_attribute("alt", "strip")
    assert page.url == address and len(page.context.pages) == 1

    page.keyboard.press("j")  # app shortcuts must not reach the list behind
    expect(page.locator(".entry-pane-title")).to_have_attribute("data-post-entry-id", "alpha-pic")
    page.keyboard.press("Escape")
    expect(overlay).to_be_hidden()

    picture.click()
    overlay.get_by_role("button", name="Close").click()
    expect(overlay).to_be_hidden()
    expect(page.locator(".entry-pane-title")).to_have_attribute("data-post-entry-id", "alpha-pic")


def test_feed_setting_off_beats_the_folder(strip_page: Page, lectio):
    page = strip_page
    _enable_folder(page, lectio)
    page.evaluate(
        "url => fetch('/feeds/display-prefs', {method: 'POST', body: new URLSearchParams({feed_url: url, key: 'image_overlay',"
        " value: '0'})}).then(r => { if (!r.ok) throw new Error(r.status); })",
        feed_url("alpha"),
    )
    assert _click_is_taken(_open(page, lectio)) is False


def test_read_mode_opens_the_image_instead_of_turning_the_page(strip_page: Page, lectio):
    page = strip_page
    _enable_folder(page, lectio)
    page.goto(f"{lectio.url}/read?scope=feeds&feed_url={feed_url('alpha')}&entry_id=alpha-pic")
    address = page.url

    page.locator("#reader-article img[alt='strip']").click()
    overlay = page.locator("dialog.image-overlay")
    expect(overlay).to_be_visible()
    page.keyboard.press("ArrowRight")  # would turn the page or go to the next article
    page.keyboard.press("Escape")
    expect(overlay).to_be_hidden()
    assert page.url == address and len(page.context.pages) == 1
