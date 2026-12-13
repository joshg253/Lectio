"""Sanitize inline ``<svg>`` markup so it can be served as a standalone image.

Feeds occasionally express an article's hero/icon as a raw inline ``<svg>``
element in the content HTML (e.g. analogue.co firmware notes). Lectio surfaces
that as the list thumbnail / article lead image by extracting the element,
stripping everything that could execute or phone home, and serving the result
as a ``data:image/svg+xml`` URI that CSS sizes — no rasterization, no outbound
fetch, no new dependency.

Security model (this is the whole point of the feature — "no scripts"):
  - parse + rebuild with BeautifulSoup rather than regex-stripping;
  - drop the dangerous element subtrees outright (``script``, ``style``,
    ``foreignObject``, ``image``, ``use``, ``a``, animation/`set`/`handler`);
  - drop every ``on*`` event handler and any ``href``/``xlink:href`` (so no
    external references / SSRF / javascript: URLs survive);
  - only keep a curated presentation/geometry attribute allowlist, and within
    those reject any ``url(...)`` that isn't an internal ``url(#fragment)``.
"""

from __future__ import annotations

import re
from urllib.parse import quote

# Presentation/structure elements we keep. Everything else (including the
# dangerous set below) is dropped subtree-and-all.
_ALLOWED_TAGS = frozenset(
    {
        "svg",
        "g",
        "defs",
        "title",
        "desc",
        "symbol",
        "marker",
        "path",
        "rect",
        "circle",
        "ellipse",
        "line",
        "polyline",
        "polygon",
        "text",
        "tspan",
        "lineargradient",
        "radialgradient",
        "stop",
        "clippath",
        "mask",
    }
)
# Elements that can execute, embed, or fetch — remove with their children.
# Note: ``a`` is intentionally NOT here — it's simply not in _ALLOWED_TAGS, so it
# unwraps (drops the link + its href, keeps any geometry children).
_DROP_TAGS = frozenset(
    {
        "script",
        "style",
        "foreignobject",
        "image",
        "use",
        "iframe",
        "audio",
        "video",
        "animate",
        "animatetransform",
        "animatemotion",
        "set",
        "handler",
        "filter",
        "feimage",
    }
)
# Curated attribute allowlist applied to every kept element. No ``href`` /
# ``xlink:href`` (external refs), no ``style`` (url() leaks), no ``on*``.
_ALLOWED_ATTRS = frozenset(
    {
        "xmlns",
        "viewbox",
        "version",
        "preserveaspectratio",
        "class",
        "width",
        "height",
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "cx",
        "cy",
        "r",
        "rx",
        "ry",
        "points",
        "d",
        "transform",
        "offset",
        "fill",
        "fill-rule",
        "fill-opacity",
        "clip-rule",
        "clip-path",
        "stroke",
        "stroke-width",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-dasharray",
        "stroke-dashoffset",
        "stroke-opacity",
        "stroke-miterlimit",
        "opacity",
        "color",
        "stop-color",
        "stop-opacity",
        "text-anchor",
        "dominant-baseline",
        "font-family",
        "font-size",
        "font-weight",
        "font-style",
        "gradientunits",
        "gradienttransform",
        "spreadmethod",
        "clippathunits",
        "maskunits",
        "maskcontentunits",
        "markerwidth",
        "markerheight",
        "id",
    }
)

# The allowed attributes that are also CSS properties. ``style`` itself is dropped, but art drawn through it (Pikchr diagrams, for one)
# paints solid black, with its labels out of place, without these, so their declarations are carried over to the attributes.
_STYLE_PROPERTIES = frozenset(
    {
        "fill",
        "fill-rule",
        "fill-opacity",
        "clip-rule",
        "clip-path",
        "stroke",
        "stroke-width",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-dasharray",
        "stroke-dashoffset",
        "stroke-opacity",
        "stroke-miterlimit",
        "opacity",
        "color",
        "stop-color",
        "stop-opacity",
        "text-anchor",
        "dominant-baseline",
        "font-family",
        "font-size",
        "font-weight",
        "font-style",
    }
)

# The case-sensitive names among the allowed ones. Stored entry bodies have been through an HTML parser, which lowercases them: a browser
# restores the case inline, but a standalone image is XML and ignores ``viewbox`` or ``<lineargradient>``.
_CASED_NAMES: dict[str, str] = {
    name.lower(): name
    for name in (
        "linearGradient",
        "radialGradient",
        "clipPath",
        "viewBox",
        "preserveAspectRatio",
        "gradientUnits",
        "gradientTransform",
        "spreadMethod",
        "clipPathUnits",
        "maskUnits",
        "maskContentUnits",
        "markerWidth",
        "markerHeight",
    )
}

# Default color so a ``currentColor``-driven monochrome icon stays visible in a
# standalone <img> (which has no parent to inherit from). Mid-gray reads on both
# light and dark thumbnail slots; theming it is a future refinement.
_CURRENT_COLOR_FALLBACK = "#888"

_SHAPES = ("path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text")

_MAX_SVG_BYTES = 64_000  # cap; oversized inline SVGs are almost never real thumbnails


def _attr_value_safe(value: str) -> bool:
    """Reject any ``url(...)`` that points outside the document (only ``url(#id)``
    internal fragment references are allowed). A backslash is refused outright: browsers read attributes as CSS, where ``\\75rl(``
    spells ``url(``."""
    if "\\" in value:
        return False
    low = value.lower()
    idx = low.find("url(")
    while idx != -1:
        rest = low[idx + 4 :].lstrip(" '\"")
        if not rest.startswith("#"):
            return False
        idx = low.find("url(", idx + 4)
    return True


# One ``;``-separated declaration, where a quoted string is one unit; an unterminated quote takes the rest, to be refused below.
_DECLARATION_RE = re.compile(r"""(?:[^;'"]|'[^']*'|"[^"]*"|['"].*)+""", re.DOTALL)


def _lift_style(tag) -> None:
    """Turn the paint and text declarations in ``style`` into attributes; a declaration wins over an attribute, as it does in CSS."""
    important: set[str] = set()
    for declaration in _DECLARATION_RE.findall(str(tag.attrs.get("style", ""))):
        prop, _, value = declaration.partition(":")
        prop = prop.strip().lower()
        value, marked = re.subn(r"!\s*important\s*$", "", value.strip(), flags=re.IGNORECASE)
        value = value.strip()
        # An odd quote means an unterminated string.
        whole = value.count("'") % 2 == 0 and value.count('"') % 2 == 0
        if prop not in _STYLE_PROPERTIES or not value or not whole or not _attr_value_safe(value):
            continue
        if marked:
            important.add(prop)
        elif prop in important:
            continue
        tag.attrs[prop] = value


def _draws_something(root) -> bool:
    """True when a shape is outside the containers that only define things, so a hidden sprite sheet isn't taken for a picture."""
    definitions = {"symbol", "defs", "clippath", "mask", "marker"}
    return any(
        (tag.name or "").lower() in _SHAPES and not any((parent.name or "").lower() in definitions for parent in tag.parents)
        for tag in root.find_all(True)
    )


def sanitize_svg(markup: str) -> str | None:
    """Return sanitized standalone ``<svg>`` markup, or ``None`` if unusable.

    ``markup`` should be a single ``<svg>`` element (with its children). The
    result is safe to embed as a ``data:image/svg+xml`` URI.
    """
    if not markup or "<svg" not in markup.lower():
        return None
    from bs4 import BeautifulSoup, Comment

    # The XML parser preserves case (SVG names/attrs are case-sensitive:
    # viewBox, clipPath, linearGradient, …); html.parser would lowercase them
    # and break rendering. Fall back to html.parser if the fragment isn't
    # well-formed enough for the XML parser.
    try:
        soup = BeautifulSoup(markup, "xml")
        if soup.find("svg") is None:
            soup = BeautifulSoup(markup, "html.parser")
    except Exception:
        soup = BeautifulSoup(markup, "html.parser")
    root = soup.find("svg")
    if root is None:
        return None

    for comment in root.find_all(string=lambda t: isinstance(t, Comment)):
        comment.extract()

    # Scrub the root <svg> itself (it can carry e.g. onload=) plus all descendants.
    for tag in [root, *root.find_all(True)]:
        if tag is not root and tag.parent is None:
            continue  # already removed when an ancestor was dropped/unwrapped
        name = (tag.name or "").lower()
        if tag is not root and name in _DROP_TAGS:
            tag.decompose()
            continue
        if tag is not root and name not in _ALLOWED_TAGS:
            if not any(a == "style" or a in _STYLE_PROPERTIES for a in tag.attrs):
                tag.unwrap()  # keep geometry children, drop the unknown wrapper
                continue
            name = tag.name = "g"  # its children inherit its paint, so it stays as a plain group
        _lift_style(tag)
        for attr_name in list(tag.attrs):
            la = attr_name.lower()
            keep = (
                not la.startswith("on")
                and la != "style"
                and "href" not in la  # href, xlink:href, etc.
                and la in _ALLOWED_ATTRS
                and _attr_value_safe(str(tag.attrs.get(attr_name, "")))
            )
            if not keep:
                del tag.attrs[attr_name]
            elif la in _CASED_NAMES:
                tag.attrs[_CASED_NAMES[la]] = tag.attrs.pop(attr_name)
        tag.name = _CASED_NAMES.get(name, tag.name)

    # Re-fetch root attrs after the scrub above.
    if root.name is None or root.name.lower() != "svg":
        return None
    root.attrs.setdefault("xmlns", "http://www.w3.org/2000/svg")

    # Ensure intrinsic dimensions: an SVG with only a viewBox (no width/height)
    # has no intrinsic size, so a standalone <img> renders it at 0×0 (invisible).
    # Many inline SVGs size themselves via CSS classes that don't apply inside an
    # <img>, so derive width/height from the viewBox when absent.
    _attr_keys = {k.lower(): k for k in root.attrs}
    if "width" not in _attr_keys or "height" not in _attr_keys:
        vb = str(root.attrs.get(_attr_keys.get("viewbox", ""), ""))
        parts = vb.replace(",", " ").split()
        if len(parts) == 4:
            try:
                vw, vh = float(parts[2]), float(parts[3])
            except ValueError:
                vw = vh = 0.0
            if vw > 0 and vh > 0:

                def _fmt(n: float) -> str:
                    return str(int(n)) if n == int(n) else str(n)

                if "width" not in _attr_keys:
                    root.attrs["width"] = _fmt(vw)
                if "height" not in _attr_keys:
                    root.attrs["height"] = _fmt(vh)

    rebuilt = str(root)
    if "currentColor".lower() in rebuilt.lower() and "color=" not in rebuilt.lower():
        root.attrs["color"] = _CURRENT_COLOR_FALLBACK
        rebuilt = str(root)

    if not rebuilt or len(rebuilt.encode("utf-8")) > _MAX_SVG_BYTES:
        return None
    # A sanitized shell with no drawing primitives isn't a real image.
    if not any(f"<{shape}" in rebuilt.lower() for shape in _SHAPES):
        return None
    return rebuilt


def svg_to_data_uri(markup: str) -> str | None:
    """Sanitize ``markup`` and return a ``data:image/svg+xml`` URI, or ``None``."""
    cleaned = sanitize_svg(markup)
    if cleaned is None:
        return None
    # Only for a standalone image: in a body, a definitions-only SVG can feed gradients or clip paths to another one.
    from bs4 import BeautifulSoup

    if not _draws_something(BeautifulSoup(cleaned, "xml")):
        return None
    return "data:image/svg+xml," + quote(cleaned, safe="")
