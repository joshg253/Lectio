"""A Webtoons episode is a vertical strip cut into slices — 50 on a Backchannel
chapter, 8 on MercWorks, 5 on False Knees — and the RSS feed carries exactly one
image. Good thumbnail, poor article.

The slices are served from `webtoon-phinf`, which 403s anything without a
webtoons.com Referer. The sibling `swebtoon-phinf` host serves the same paths
with no Referer at all and is what the feed itself uses, so the URLs are
rewritten to it rather than forging a header we do not have.
"""

from __future__ import annotations

import re
from unittest.mock import patch

import main

LINK = "https://www.webtoons.com/en/canvas/false-knees/nervous/viewer?title_no=79544&episode_no=385"
FEED_IMG = "https://swebtoon-phinf.pstatic.net/20260512_183/1778519637863srilh_JPEG/77a537b3.jpg"
FEED_BODY = f'<a href="{LINK}"><img src="{FEED_IMG}"/></a><br/>'
SLICES = [
    "https://webtoon-phinf.pstatic.net/20260512_183/aaa_JPEG/one.jpg?type=q90",
    "https://webtoon-phinf.pstatic.net/20260512_21/bbb_JPEG/two.jpg?type=optimize",
    "https://webtoon-phinf.pstatic.net/20260512_99/ccc_JPEG/three.jpg",
]
# The page also embeds a recommendation strip of *other* series — a looser scan
# swept 62 URLs into an episode that has 50.
RECOMMENDED = '<img class="thmb" data-url="https://webtoon-phinf.pstatic.net/x/other.jpg?type=f160_151">'
PAGE = (
    "<div id='_imageList'>" + "".join(f'<img class="_images" data-url="{u}" src="/spinner.gif">' for u in SLICES) + "</div>" + RECOMMENDED
)


class _Entry:
    def __init__(self, link=LINK):
        self.link = link
        self.feed_url = "https://www.webtoons.com/en/challenge/false-knees/rss?title_no=79544"
        self.id = LINK


def _inject(body=FEED_BODY, page=PAGE, entry=None):
    with patch.object(main.lead_image_service, "fetch_source_html_now", return_value=(LINK, page) if page is not None else None):
        return main._inject_webtoons_episode_panels(body, entry or _Entry(), "https://www.webtoons.com/feed", FEED_IMG)


def _srcs(html_out):
    return re.findall(r'src="([^"]+)"', html_out)


def test_every_slice_lands_in_order():
    out, lead = _inject()
    assert len(_srcs(out)) == 3
    assert lead is None


def test_slices_are_rewritten_to_the_ungated_host():
    """webtoon-phinf 403s without a webtoons.com Referer, including from a
    browser loading the image off our page. swebtoon-phinf does not."""
    out, _ = _inject()
    assert all(u.startswith("https://swebtoon-phinf.pstatic.net/") for u in _srcs(out))
    assert "//webtoon-phinf." not in out


def test_the_resize_query_is_dropped():
    out, _ = _inject()
    assert all("?" not in u for u in _srcs(out))


def test_the_recommendation_strip_is_not_part_of_the_episode():
    out, _ = _inject()
    assert "other.jpg" not in out


def test_the_feed_image_is_removed_from_the_body():
    out, _ = _inject()
    assert FEED_IMG not in out


def test_a_page_with_no_slices_keeps_the_feed_image():
    out, lead = _inject(page="<html><body>nothing</body></html>")
    assert out == FEED_BODY and lead == FEED_IMG


def test_a_failed_fetch_keeps_the_feed_image():
    out, lead = _inject(page=None)
    assert out == FEED_BODY and lead == FEED_IMG


def test_other_hosts_are_untouched_and_never_fetched():
    with patch.object(main.lead_image_service, "fetch_source_html_now") as fetch:
        out, lead = main._inject_webtoons_episode_panels(
            FEED_BODY, _Entry("https://example.com/post"), "https://example.com/feed", FEED_IMG
        )
    assert out == FEED_BODY and lead == FEED_IMG
    fetch.assert_not_called()


def test_duplicate_slices_collapse():
    page = PAGE + f'<img class="_images" data-url="{SLICES[0]}">'
    out, _ = _inject(page=page)
    assert len(_srcs(out)) == 3


def test_the_slice_count_is_capped():
    many = "".join(f'<img class="_images" data-url="https://webtoon-phinf.pstatic.net/d/{i}.jpg">' for i in range(200))
    out, _ = _inject(page=many)
    assert len(_srcs(out)) == main._WEBTOONS_MAX_PANELS


def test_a_single_slice_episode_still_renders_it():
    """Sarah's Scribbles: the one slice IS the feed's image. Harmless, and the
    body must not come back empty."""
    only = SLICES[0]
    page = f'<img class="_images" data-url="{only}">'
    out, _ = _inject(page=page)
    assert _srcs(out) == [main._webtoons_public_slice_url(only)]


def test_page_chrome_is_stripped_from_the_body_too():
    """A body that came from a page scrape carries Webtoons' spacer asset;
    it is chrome, not a panel, and must not survive into the article."""
    body = FEED_BODY + '<img src="https://webtoons-static.pstatic.net/image/bg_transparency.png"/>'
    out, _ = _inject(body=body)
    assert "webtoons-static" not in out
    assert len(_srcs(out)) == 3


def test_stripping_is_linear_on_a_pathological_tag():
    """The one-pattern version was polynomial (py/polynomial-redos, alert 192):
    matching the <img> and its src together needed two `[^"\']*` runs around the
    host, so a tag repeating the host backtracked quadratically. Feed HTML is
    attacker-influenced, so this is a real input."""
    import time

    nasty = "<img " + ('src="//swebtoon-phinf.pstatic.net/a" ' * 4000) + ">"
    start = time.monotonic()
    out, _ = _inject(body=nasty)
    assert time.monotonic() - start < 2.0, "stripping must not backtrack"
    # The injected panels are themselves swebtoon URLs, so the check is that
    # nothing of the body survived: exactly the three slices remain.
    assert _srcs(out) == [main._webtoons_public_slice_url(u) for u in SLICES], (
        "only the three slices survive; the pathological body is gone"
    )


def test_a_src_with_an_html_entity_still_matches_its_host():
    body = '<img src="https://swebtoon-phinf.pstatic.net/x.jpg?a=1&amp;b=2"/>'
    out, _ = _inject(body=body)
    assert len(_srcs(out)) == 3, "the body image is stripped despite the entity"
    assert "x.jpg" not in out


def _sized(dims):
    return "".join(
        f'<img class="_images" width="{w}" height="{h}" data-url="https://webtoon-phinf.pstatic.net/d/{i}.jpg">'
        for i, (w, h) in enumerate(dims)
    )


def test_discrete_panels_tile_two_across_with_a_wide_banner():
    """Table Top: a 800x200 banner then 800x970 panels — discrete, so tiled."""
    out, _ = _inject(page=_sized([(800, 200), (800, 979), (800, 970), (800, 972)]))
    assert out.count('<div class="source-gallery">') == 1
    assert out.count('class="source-gallery-wide"') == 1
    gallery = out.split('<div class="source-gallery">', 1)[1].split("</div>", 1)[0]
    assert gallery.count("<figure") == 4, "banner and all three panels sit inside the gallery"


def test_a_contiguous_strip_stays_stacked():
    """Slices of one tall strip (800x1280) must keep their reading order."""
    out, _ = _inject(page=_sized([(800, 1280)] * 4))
    assert "source-gallery" not in out
    assert len(_srcs(out)) == 4, "every slice is still rendered"


def test_slices_without_dimensions_stay_stacked():
    out, _ = _inject()
    assert "source-gallery" not in out
    assert len(_srcs(out)) == 3, "every slice is still rendered"


def test_trailing_four_panel_composites_replace_the_singles():
    """Table Top: nine singles then two exactly-800x1000 composites of them."""
    dims = [(800, 200)] + [(800, 970 + i) for i in range(9)] + [(800, 1000)] * 2
    out, _ = _inject(page=_sized(dims))
    srcs = _srcs(out)
    assert [u.rsplit("/", 1)[1] for u in srcs] == ["0.jpg", "10.jpg", "11.jpg"]
    assert len(srcs) == 3, "banner plus the two composites"
    assert "source-gallery" not in out


def test_a_short_run_of_1000px_panels_is_not_treated_as_composites():
    dims = [(800, 970), (800, 972), (800, 1000), (800, 1000)]
    out, _ = _inject(page=_sized(dims))
    assert len(_srcs(out)) == 4


def test_composites_followed_by_bonus_art_still_replace_the_singles():
    """Table Top 238: banner, four singles, their composite, then two bonus images."""
    dims = [(800, 200)] + [(800, 970 + i) for i in range(4)] + [(800, 1000), (800, 1135), (800, 565)]
    out, _ = _inject(page=_sized(dims))
    assert [u.rsplit("/", 1)[1] for u in _srcs(out)] == ["0.jpg", "5.jpg", "6.jpg", "7.jpg"]
    assert "source-gallery" not in out


def test_a_1000px_panel_mid_episode_without_four_singles_per_composite_is_kept():
    dims = [(800, 970 + i) for i in range(6)] + [(800, 1000), (800, 900)]
    out, _ = _inject(page=_sized(dims))
    assert len(_srcs(out)) == 8


def _names(out):
    return [u.rsplit("/", 1)[1] for u in _srcs(out)]


def test_strip_slices_before_a_1000px_slice_are_never_dropped():
    for dims in ([(800, 1280)] * 4 + [(800, 1000)] + [(800, 1280)] * 3, [(800, 200)] + [(800, 1280)] * 9 + [(800, 1000)]):
        out, _ = _inject(page=_sized(dims))
        assert _names(out) == [f"{i}.jpg" for i in range(len(dims))]


def test_a_mid_episode_composite_needs_an_opening_banner():
    """Discrete panels where the fifth happens to be 800x1000: nothing marks them as repeated."""
    dims = [(800, 970), (800, 985), (800, 960), (800, 990), (800, 1000), (800, 975)]
    out, _ = _inject(page=_sized(dims))
    assert _names(out) == [f"{i}.jpg" for i in range(6)]


def test_a_later_1000px_bonus_does_not_hide_the_composite():
    dims = [(800, 200)] + [(800, 970)] * 4 + [(800, 1000), (800, 1135), (800, 1000)]
    out, _ = _inject(page=_sized(dims))
    assert _names(out) == ["0.jpg", "5.jpg", "6.jpg", "7.jpg"]
