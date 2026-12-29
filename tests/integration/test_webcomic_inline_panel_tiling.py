"""A webcomic feed that ships every panel inline renders them in the same 2-across grid as other webcomics."""

from __future__ import annotations

import main


def _p(n: int, width: int = 800) -> str:
    return f'<p><img class="aligncenter" src="https://example.com/{n:02d}.jpg" width="{width}" height="768" /></p>\n'


def test_run_of_panels_is_tiled():
    body = "".join(_p(i) for i in range(1, 7)) + "<p>Notes.</p>"
    out, tiled = main._tile_inline_webcomic_panels(body)
    assert tiled
    assert out.count("<figure>") == 6
    assert out.count('class="source-gallery"') == 1
    assert out.endswith("<p>Notes.</p>")


def test_single_image_is_left_alone():
    body = _p(1) + "<p>Notes.</p>"
    out, tiled = main._tile_inline_webcomic_panels(body)
    assert not tiled
    assert out.count("<img") == 1 and "source-gallery" not in out


def test_wide_image_ends_the_run_and_stays_stacked():
    body = _p(1) + _p(2) + _p(3, width=2000)
    out, tiled = main._tile_inline_webcomic_panels(body)
    assert tiled
    assert out.count("<figure>") == 2
    assert out.rstrip().endswith("</p>") and 'width="2000"' in out.split("</div>")[1]


def test_text_between_images_splits_runs():
    body = _p(1) + "<p>Hello</p>" + _p(2)
    out, tiled = main._tile_inline_webcomic_panels(body)
    assert not tiled
    assert out.count("<img") == 2


def test_panels_in_one_paragraph_are_tiled():
    imgs = " ".join(f'<img alt="" src="https://example.com/{i}.jpg" width="800" height="768"/>' for i in range(6))
    out, tiled = main._tile_inline_webcomic_panels(f"<p>{imgs}</p><p>Notes.</p>")
    assert tiled and out.count("<figure>") == 6 and out.endswith("<p>Notes.</p>")


def test_untiled_paragraph_is_kept_verbatim():
    body = '<p style="text-align:center" id="a"><img src="a.jpg" width="800" height="700"/></p>'
    assert main._tile_inline_webcomic_panels(body) == (body, False)


def test_tall_slices_and_missing_dimensions_stay_stacked():
    tall = "".join(f'<p><img src="{i}.jpg" width="800" height="1280"/></p>' for i in range(3))
    bare = "".join(f'<p><img src="{i}.jpg"/></p>' for i in range(3))
    assert main._tile_inline_webcomic_panels(tall) == (tall, False)
    assert main._tile_inline_webcomic_panels(bare) == (bare, False)


def test_small_button_next_to_a_panel_does_not_tile():
    body = _p(1).strip() + '<p><img src="patreon.png" width="200" height="50"/></p>'
    assert main._tile_inline_webcomic_panels(body) == (body, False)


def test_width_in_query_string_is_not_the_width_attribute():
    imgs = "".join(f'<p><img src="{i}.jpg?width=1600" width="800" height="700"/></p>' for i in range(2))
    assert main._tile_inline_webcomic_panels(imgs)[1]


def test_floated_images_are_not_tiled():
    body = "".join(f'<p><img style="float:left" src="{i}.jpg" width="800" height="700"/></p>' for i in range(2))
    assert main._tile_inline_webcomic_panels(body) == (body, False)


def test_absurd_dimensions_do_not_raise():
    body = '<p><img src="a.jpg" width="800" height="' + "9" * 5000 + '"/></p>'
    assert main._tile_inline_webcomic_panels(body) == (body, False)


def test_empty_body_is_fine():
    assert main._tile_inline_webcomic_panels("") == ("", False)


def test_banner_panel_spans_both_columns():
    banner = '<img src="https://example.com/b.jpg" width="800" height="333" />'
    tall = '<img src="https://example.com/t.jpg" width="800" height="1000" />'
    out, tiled = main._tile_inline_webcomic_panels(f"<p>{banner} {tall} {tall}</p>")
    assert tiled
    assert out.startswith('<div class="source-gallery"><figure class="source-gallery-wide">')
    assert out.endswith("</figure></div>")
    assert out.count('<figure class="source-gallery-wide">') == 1
    assert out.index("source-gallery-wide") < out.index("t.jpg")
    assert out.count("<figure>") == 2


def _sized(*heights: int) -> str:
    return "".join(f'<p><img src="{i}.jpg" width="800" height="{h}"/></p>' for i, h in enumerate(heights))


def test_tall_pages_of_differing_heights_are_tiled():
    """Separate comic pages, not slices of one strip: a cutter repeats its slice height."""
    out, tiled = main._tile_inline_webcomic_panels(_sized(1371, 1271, 1381, 1304))
    assert tiled and out.count("<figure>") == 4


def test_tall_images_that_repeat_a_height_stay_stacked():
    body = _sized(1280, 1280, 1279, 1270)
    assert main._tile_inline_webcomic_panels(body) == (body, False)


def test_two_tall_images_are_too_few_to_judge():
    body = _sized(1371, 1271)
    assert main._tile_inline_webcomic_panels(body) == (body, False)


def test_images_past_the_page_ratio_stay_stacked():
    body = _sized(1500, 1510, 1520)
    assert main._tile_inline_webcomic_panels(body) == (body, False)


def test_images_outside_panel_paragraphs_do_not_make_tall_slices_pages():
    body = _sized(1280, 1270) + "".join(f'<div>x <img src="o{h}.jpg" width="800" height="{h}"/></div>' for h in (1400, 1410))
    assert main._tile_inline_webcomic_panels(body) == (body, False)
