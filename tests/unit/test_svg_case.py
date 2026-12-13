"""Inline SVG from feeds keeps drawing after ingest, both in the article body and as a standalone thumbnail."""

from __future__ import annotations

import html
from urllib.parse import unquote

import pytest

from services import html_sanitize, svg_sanitize
from services.lead_images import LeadImageService
from services.reader_sanitize import SanitizingFeedparserParser

_SVG = (
    '<svg viewBox="0 0 16 10" preserveAspectRatio="none">'
    '<defs><linearGradient id="g" gradientUnits="userSpaceOnUse" gradientTransform="rotate(9)" spreadMethod="pad">'
    '<stop offset="0" stop-color="red"/></linearGradient>'
    '<radialGradient id="r"><stop offset="0"/></radialGradient>'
    '<clipPath id="c" clipPathUnits="userSpaceOnUse"><rect width="5" height="5"/></clipPath>'
    '<mask id="m" maskUnits="userSpaceOnUse" maskContentUnits="userSpaceOnUse"><rect width="5" height="5"/></mask>'
    '<marker id="k" markerWidth="3" markerHeight="3"><path d="M0 0L1 1"/></marker></defs>'
    '<rect width="16" height="10" fill="url(#g)"/><circle cx="8" cy="5" r="4"/></svg>'
)


def test_thumbnail_built_from_a_stored_body_keeps_case_sensitive_svg_names():
    stored = html_sanitize.sanitize_html(f"<p>a</p>{_SVG}")
    uri = svg_sanitize.svg_to_data_uri(stored[stored.index("<svg") : stored.index("</svg>") + 6])
    assert uri is not None
    markup = unquote(uri)
    for name in (
        "viewBox=",
        "preserveAspectRatio=",
        "<linearGradient",
        "</linearGradient>",
        "gradientUnits=",
        "gradientTransform=",
        "spreadMethod=",
        "<radialGradient",
        "<clipPath",
        "clipPathUnits=",
        "maskUnits=",
        "maskContentUnits=",
        "markerWidth=",
        "markerHeight=",
    ):
        assert name in markup, name


def test_self_closing_shapes_stay_siblings_through_feed_ingest():
    item = f"<item><guid>1</guid><description>{html.escape(_SVG)}</description></item>"
    feed = f'<rss version="2.0"><channel><title>t</title>{item}</channel></rss>'
    _, entries = SanitizingFeedparserParser()("https://feed.invalid/rss", feed.encode(), {"content-type": "application/rss+xml"})
    (entry,) = entries
    assert '<rect fill="url(#g)" height="10" width="16"></rect><circle cx="8" cy="5" r="4"></circle>' in entry.summary


def test_paint_set_through_style_survives_as_attributes():
    svg = (
        '<svg viewBox="0 0 9 9" style="max-width:100%"><path d="M0 0L9 9" fill="red" '
        'style="fill: none !important; stroke:rgb(0,0,0); stroke-width:2.16; position:fixed"/>'
        '<rect width="9" height="9" style="fill:url(https://evil.invalid/x); stroke:\\75rl(https://evil.invalid/y)"/></svg>'
    )
    cleaned = svg_sanitize.sanitize_svg(svg)
    assert cleaned is not None
    assert 'fill="none"' in cleaned  # style beats the attribute, as in CSS
    assert 'stroke="rgb(0,0,0)"' in cleaned and 'stroke-width="2.16"' in cleaned
    for dropped in ("style=", "position", "max-width", "evil.invalid"):
        assert dropped not in cleaned, dropped


def test_hidden_sprite_sheet_is_not_a_thumbnail():
    sprites = '<svg class="hidden"><symbol id="a" viewBox="0 0 16 16"><path d="M0 0L9 9"/></symbol><defs><rect width="9"/></defs></svg>'
    assert svg_sanitize.svg_to_data_uri(sprites) is None
    drawn = '<svg viewBox="0 0 9 9"><defs><rect width="9"/></defs><path d="M0 0L9 9"/></svg>'
    assert svg_sanitize.svg_to_data_uri(drawn) is not None


def test_background_decoration_is_not_picked_as_a_thumbnail():
    path = '<path d="M0 0L9 9" stroke="red"/>'
    frame = f'<svg class="related_item_img-bg" viewBox="0 0 217 268">{path}</svg>'
    art = f'<svg class="bg-white chart" viewBox="0 0 217 268">{path}</svg>'
    service = LeadImageService.__new__(LeadImageService)  # the check reads only class-level patterns
    assert service._is_decorative_inline_svg(frame)
    assert not service._is_decorative_inline_svg(art)


def test_text_layout_survives_so_labels_stay_put():
    names = ("text-anchor", "dominant-baseline", "font-family", "font-size", "font-weight", "font-style")
    attrs = " ".join(f'{n}="1"' for n in names)
    cleaned = svg_sanitize.sanitize_svg(f'<svg viewBox="0 0 9 9"><text {attrs}>a</text><text style="font-size:12px">b</text></svg>')
    assert cleaned is not None
    for name in names:
        assert f'{name}="1"' in cleaned, name
    assert 'font-size="12px"' in cleaned


@pytest.mark.parametrize(
    "escaped", [r"\75rl(https://evil.invalid/x)", "&#92;75rl(https://evil.invalid/x)", r"u\72l(https://evil.invalid/x)"]
)
def test_css_escaped_url_in_an_attribute_never_reaches_the_body(escaped):
    svg = f'<svg viewBox="0 0 9 9"><rect width="9" height="9" fill="{escaped}" clip-path="{escaped}" stroke="red"/></svg>'
    cleaned = html_sanitize.sanitize_html(svg)
    assert 'stroke="red"' in cleaned
    assert "evil.invalid" not in cleaned


def test_style_values_are_not_cut_at_important_or_quotes():
    cleaned = svg_sanitize.sanitize_svg(
        '<svg viewBox="0 0 9 9"><text style="font-family:\'Foo!Bar\', serif; fill:red ! IMPORTANT">a</text>'
        '<text style="font-family:\'a;fill:blue">b</text></svg>'
    )
    assert cleaned is not None
    assert "Foo!Bar" in cleaned and 'fill="red"' in cleaned
    assert 'font-family="\'a"' not in cleaned


@pytest.mark.parametrize(
    ("attrs", "backdrop"),
    [
        ('class="img_bg"', True),
        ('class="card related-bg"', True),
        ('class="card has-bg"', False),
        ('class="hero-bg.svg"', False),
        ('data-class="x-bg"', False),
    ],
)
def test_backdrop_rule_reads_whole_class_names(attrs, backdrop):
    service = LeadImageService.__new__(LeadImageService)
    svg = f'<svg {attrs} viewBox="0 0 217 268"><path d="M0 0L9 9"/></svg>'
    assert service._is_decorative_inline_svg(svg) is backdrop


def test_semicolons_inside_quotes_do_not_split_a_declaration():
    svg = '<svg viewBox="0 0 9 9"><text style="font-family:\'a;fill:red;b\', serif; stroke:blue">a</text></svg>'
    cleaned = svg_sanitize.sanitize_svg(svg)
    assert cleaned is not None
    assert 'fill="red"' not in cleaned
    assert "a;fill:red;b" in cleaned and 'stroke="blue"' in cleaned


def test_important_declaration_is_not_overridden_by_a_later_one():
    cleaned = svg_sanitize.sanitize_svg('<svg viewBox="0 0 9 9"><path d="M0 0L9 9" style="fill:red !important; fill:blue"/></svg>')
    assert cleaned is not None
    assert 'fill="red"' in cleaned


def test_paint_on_an_unsupported_wrapper_still_reaches_its_shapes():
    svg = '<svg viewBox="0 0 9 9"><a href="https://x.invalid/" style="fill:red"><path d="M0 0L9 9"/></a></svg>'
    cleaned = svg_sanitize.sanitize_svg(svg)
    assert cleaned is not None
    assert '<g fill="red"><path' in cleaned
    assert "x.invalid" not in cleaned
