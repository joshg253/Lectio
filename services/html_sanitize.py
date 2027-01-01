"""Allowlist HTML sanitizer for untrusted feed / fetched content.

This is Lectio's single sanitization chokepoint. ``reader`` runs feedparser with
``sanitize_html=True`` and does no sanitizing of its own, but feedparser's
sanitizer *destroys* (rather than escapes) anything off its allowlist — iframes,
SVG, MathML, audio/video, and many attributes — which silently strips embeds
from articles. Lectio instead parses feeds with sanitization disabled and runs
content through this module, so we keep what's safe (including embeds from a
curated host allowlist) and drop only what's dangerous.

Regex sanitizing is unsafe (unquoted ``onerror=``, ``href="javascript:"``, and
countless encoding tricks slip through), so we parse and rebuild with
BeautifulSoup instead.
"""

from __future__ import annotations

import html as html_stdlib
import re
from urllib.parse import urlparse

from services import svg_sanitize

_ALLOWED_TAGS = frozenset(
    {
        "a",
        "abbr",
        "address",
        "article",
        "aside",
        "b",
        "blockquote",
        "br",
        "caption",
        "cite",
        "code",
        "col",
        "colgroup",
        "dd",
        "del",
        "details",
        "dfn",
        "div",
        "dl",
        "dt",
        "em",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "i",
        "img",
        "ins",
        "kbd",
        "li",
        "main",
        "mark",
        "nav",
        "ol",
        "p",
        "picture",
        "pre",
        "q",
        "s",
        "samp",
        "section",
        "small",
        "span",
        "strong",
        "sub",
        "summary",
        "sup",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "time",
        "tr",
        "u",
        "ul",
        "var",
        "wbr",
        "audio",
        "video",
        "source",
        "iframe",
        # Deprecated but purely presentational, and still emitted by older feeds.
        # Unwrapping it (the default for unknown tags) silently lost the author's
        # centering, since we never load feed CSS to restore it another way.
        "center",
    }
)
# Dangerous tags whose entire subtree is dropped. Anything else not in the allow
# list is unwrapped (its text/children kept) rather than deleted. ``svg`` and
# ``math`` are handled specially (sanitized in place), so they're not here.
_DROP_TAGS = frozenset(
    {
        "script",
        "style",
        "object",
        "embed",
        "form",
        "link",
        "meta",
        "base",
        "noscript",
        "template",
        "applet",
        "frame",
        "frameset",
        "title",
        "button",
        "input",
        "select",
        "textarea",
        "option",
    }
)
_ALLOWED_ATTRS = {
    # target/rel are allowed but never trusted: _force_external_link_target below
    # overwrites both on every off-site link and deletes them everywhere else, so
    # a feed cannot choose its own target (or drop the noopener that makes
    # target="_blank" safe). They are in the allowlist only so the second
    # sanitizing pass does not strip what the first pass just set.
    "a": frozenset({"href", "title", "target", "rel"}),
    # width/height feed the lead-image scorer (rank + size-filter); sizes/decoding
    # are harmless responsive hints. data-src/data-srcset/data-lazy-src/data-original/
    # data-image are lazyload sources the lead-image extractor (and lazy-media
    # render normalizer) read — stripping them broke lead images on inline feeds.
    # align is the legacy presentational float/inline alignment some feeds
    # still use (value-constrained, no scripting surface — same reasoning as
    # the td/th/tr align kept below).
    "img": frozenset(
        {
            "src",
            "srcset",
            "alt",
            "title",
            "loading",
            "width",
            "height",
            "sizes",
            "decoding",
            "align",
            "data-src",
            "data-srcset",
            "data-lazy-src",
            "data-original",
            "data-image",
            # A scraper's smaller thumbnail picture for this image; only ever read as a URL by the lead-image scan.
            "data-lectio-thumb",
        }
    ),
    "source": frozenset({"src", "srcset", "type", "media", "width", "height", "sizes", "data-srcset"}),
    "video": frozenset({"src", "controls", "poster", "preload", "width", "height"}),
    "audio": frozenset({"src", "controls", "preload"}),
    "iframe": frozenset(
        {
            "src",
            "width",
            "height",
            "allow",
            "allowfullscreen",
            "frameborder",
            "loading",
            "title",
            "referrerpolicy",
            "scrolling",
        }
    ),
    # align is a legacy presentational attr some feeds still use for table
    # layout (Old New Thing centers its spanning before/after rows with
    # td align="center"); value-constrained, no scripting surface.
    "td": frozenset({"colspan", "rowspan", "align"}),
    "th": frozenset({"colspan", "rowspan", "scope", "align"}),
    "tr": frozenset({"align"}),
    "col": frozenset({"span"}),
    "colgroup": frozenset({"span"}),
    "time": frozenset({"datetime"}),
}
# Legacy block-level `align`, by the same reasoning already applied to img/td/th/
# tr above: value-constrained presentational markup with no scripting surface.
# It had simply never been extended past images and table cells, so a feed
# writing <p align="center"> lost its centering for no security reason.
for _block_tag in ("p", "div", "figure", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6", "table"):
    _ALLOWED_ATTRS[_block_tag] = _ALLOWED_ATTRS.get(_block_tag, frozenset()) | {"align"}
# Attributes kept on every element. class carries no styling effect (feed CSS is
# never loaded) but Lectio's content-cleanup passes key off it — e.g. stripping
# "RELATED STORIES" / NASA-block / Ghost audio-card / embed-container widgets and
# detecting webcomic/YouTube-embed figures. Dropping it silently broke those
# cleanups on freshly-ingested (sanitized) content. (id is deliberately NOT kept:
# a feed id could collide with the app's own element IDs the page JS looks up.)
_GLOBAL_ALLOWED_ATTRS = frozenset({"class", "style"})

# Presentational styles worth preserving, as an ENUMERATED allowlist: property →
# the exact set of values accepted. Nothing free-form is ever kept, so there is
# no place for `url(...)`, `expression(...)`, `-moz-binding`, escapes, or any
# other value-carried payload to survive — an unlisted property or an unlisted
# value is dropped, not sanitized-and-kept. Declarations are re-emitted from
# this table rather than passed through, so the output string is ours.
#
# Layout/positioning properties are deliberately absent: `position`, `z-index`,
# `width`, and friends let feed content escape the pane or overlay the app's own
# UI, which is a real concern even without scripting.
_ALLOWED_STYLE_VALUES: dict[str, frozenset[str]] = {
    "text-align": frozenset({"left", "right", "center", "justify", "start", "end"}),
    "font-style": frozenset({"normal", "italic", "oblique"}),
    "font-weight": frozenset(
        {
            "normal",
            "bold",
            "bolder",
            "lighter",
            "100",
            "200",
            "300",
            "400",
            "500",
            "600",
            "700",
            "800",
            "900",
        }
    ),
    "text-decoration": frozenset({"none", "underline", "line-through", "overline"}),
    "text-transform": frozenset({"none", "uppercase", "lowercase", "capitalize"}),
    "font-variant": frozenset({"normal", "small-caps"}),
    # Floated images with text wrapping around them. This is ordinary prose
    # layout, not a layout escape: a float stays inside its container, so unlike
    # `position`/`z-index` above it cannot overlay the app's own UI. Blogger
    # emits it for every side-set image (`clear: right; float: right`), and
    # without it a post that was written around a right-set cover reflows into a
    # centred block with the text pushed below — a visibly different article.
    #
    # The author's accompanying `margin-*` is deliberately NOT kept: margins are
    # free-form lengths, and taking them would mean matching a value *pattern*
    # rather than a literal, which is the one thing this table promises never to
    # do. The spacing a float needs comes from our own stylesheet instead, keyed
    # off the normalized output below — the same arrangement `text-align:
    # center` already uses, which is why the spacing in these strings matters.
    "float": frozenset({"left", "right", "none"}),
    "clear": frozenset({"left", "right", "both", "none"}),
}


# Inline formatting a feed may use in a TITLE. Deliberately tiny, and applied by
# escaping everything first and then restoring only these — so no attribute can
# survive and no unknown tag is ever interpreted.
#
# The strictness is the point. Measured on the live library, only 21 titles contain
# angle brackets and most are NOT markup: 11 are C++ generics (`std::vector<T>`),
# 2 are headers (`#include <chrono>`), plus <bits>, <dead>, <guitar>. Treating
# titles as HTML would silently DELETE those, mangling a C++ post title, which is
# far worse than showing <em> literally. Only 6 titles actually want formatting.
_TITLE_INLINE_TAGS = (
    "em",
    "i",
    "strong",
    "b",
    "code",
    "sub",
    "sup",
    "mark",
    "small",
    "u",
    "s",
    "del",
    "ins",
    "kbd",
    "var",
    "cite",
    "q",
)
_TITLE_RESTORE_RE = re.compile(r"&lt;(/?)(" + "|".join(_TITLE_INLINE_TAGS) + r")&gt;", re.IGNORECASE)
_TITLE_STRIP_RE = re.compile(r"</?(?:" + "|".join(_TITLE_INLINE_TAGS) + r")>", re.IGNORECASE)


def sanitize_inline_title(value: str | None) -> str:
    """Escape a title, then restore only bare inline formatting tags.

    Escape-then-restore rather than allowlist-then-drop: it is provably safe (an
    attribute or an unknown tag cannot survive a round trip through escaping) and
    it leaves `<T>` and `<chrono>` as the literal text they are.
    """
    if not value:
        return ""
    escaped = html_stdlib.escape(str(value), quote=False)
    return _TITLE_RESTORE_RE.sub(lambda m: f"<{m.group(1)}{m.group(2).lower()}>", escaped)


def title_plain_text(value: str | None) -> str:
    """A title with the inline formatting tags removed, for contexts that cannot
    render HTML at all — attribute values, the browser tab, exports, email."""
    if not value:
        return ""
    return _TITLE_STRIP_RE.sub("", str(value))


def _sanitize_style_attr(value: str) -> str:
    """Rebuild a ``style`` attribute from `_ALLOWED_STYLE_VALUES`.

    Returns the normalized declarations (``"text-align: center"``) or ``""`` when
    nothing survives, in which case the caller drops the attribute. Both property
    and value must match the table exactly — this is an allowlist of literal
    values, not a filter over arbitrary CSS, so nothing is ever "cleaned up" and
    kept. The normalized output is also what the stylesheet's
    ``[style*="text-align: center"]`` rules key off, so the spacing here is
    load-bearing.
    """
    kept: list[str] = []
    for decl in str(value or "").split(";"):
        prop, sep, val = decl.partition(":")
        if not sep:
            continue
        prop = prop.strip().lower()
        # Strip !important before matching; it carries no payload and dropping
        # it keeps the app's own stylesheet able to win where it must.
        val = val.strip().lower().replace("!important", "").strip()
        allowed_values = _ALLOWED_STYLE_VALUES.get(prop)
        if allowed_values and val in allowed_values:
            kept.append(f"{prop}: {val}")
    return "; ".join(kept)


# Single-URL attributes scheme-validated against javascript:/data:/vbscript:. The
# lazyload data-* attrs are included so an unsafe value can't survive sanitization
# and later be promoted into src by the lazy-media normalizer. (srcset/data-srcset
# are multi-URL and not validated here, matching the existing srcset handling.)
_URL_ATTRS = frozenset({"href", "src", "poster", "data-src", "data-lazy-src", "data-original", "data-image"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x20]")
# Sphinx/dvisvgm math (eli.thegreenplace.net etc.) ships each formula's true
# rendered height as an inline ``style="height: Npx"``. We strip inline styles, so
# this height is lifted onto a real (allowlisted) ``height`` attribute instead; CSS
# then honors it plus the valign-* baseline class rather than flattening every
# glyph to one size. _MATH_SCALE is the single tuning lever — 1.0 reproduces the
# author's px faithfully; raise it (e.g. 1.15) to enlarge all math (re-ingest to apply).
_STYLE_HEIGHT_PX_RE = re.compile(r"height\s*:\s*(\d+(?:\.\d+)?)px", re.IGNORECASE)
_MATH_SCALE = 1.0
# General img size lift: feeds often size images ONLY via inline style (e.g.
# NewsBlur's 18px glyph icons, style="width:18px;height:18px"). The style strip
# would leave them rendering at intrinsic/column size, so px values are lifted
# onto the real width/height attributes first. The lookbehind keeps max-width /
# min-width / line-height from matching; %/em/vw sizes can't map to attributes
# and are left to the article CSS.
_STYLE_IMG_WIDTH_PX_RE = re.compile(r"(?<![-\w])width\s*:\s*(\d+(?:\.\d+)?)px", re.IGNORECASE)
_STYLE_IMG_HEIGHT_PX_RE = re.compile(r"(?<![-\w])height\s*:\s*(\d+(?:\.\d+)?)px", re.IGNORECASE)
# Feeds sometimes embed HTML as entity-escaped text inside element text nodes
# (e.g. &lt;em&gt;Title&lt;/em&gt; stored as literal "<em>Title</em>" in the
# NavigableString). Strip these from non-code contexts to prevent raw tag names
# appearing as visible page text.
_PSEUDO_TAG_IN_TEXT_RE = re.compile(
    r"</?(?:a|abbr|b|cite|code|del|em|i|ins|mark|q|s|small|span|strong|sub|sup|u)"
    r"(?:\s[^>]{0,100})?/?>",
    re.IGNORECASE,
)
_NO_STRIP_ANCESTORS = frozenset({"code", "pre", "samp", "kbd", "var"})

# Hosts whose <iframe> embeds are allowed. Matched against the iframe src host by
# exact match or dot-suffix (so "www.youtube.com" and "youtube.com" both match
# "youtube.com"). Players run sandboxed (see _IFRAME_SANDBOX) so they can't reach
# Lectio's origin. Curated for video/audio + a few social/code embeds.
# soundslice.com added 2026-08-31: premierguitar.com lessons embed it as an
# interactive tab/notation player, ~18 per lesson on some pages -- readability
# strips every <iframe> unconditionally, and _reinject_readability_embeds
# (below) shares this same allowlist to recover them, so this one line covers
# both the readability-strip-and-recover path and the general sanitizer pass.
_EMBED_HOST_ALLOWLIST = frozenset(
    {
        "youtube.com",
        "youtube-nocookie.com",
        "youtu.be",
        "player.vimeo.com",
        "vimeo.com",
        "dailymotion.com",
        "twitch.tv",
        "soundcloud.com",
        "bandcamp.com",
        "spotify.com",
        "platform.twitter.com",
        "codepen.io",
        "redditmedia.com",
        "archive.org",
        "soundslice.com",
        "instagram.com",
        "player.mux.com",
    }
)
# allow-same-origin refers to the *embed's* origin (a different host), so the
# player runs while remaining unable to script Lectio's page.
_IFRAME_SANDBOX = "allow-scripts allow-same-origin allow-popups allow-presentation allow-forms"

# MathML elements kept (attribute-stripped except a safe few). Anything else
# inside <math> is unwrapped.
_MATHML_TAGS = frozenset(
    {
        "math",
        "maction",
        "menclose",
        "merror",
        "mfenced",
        "mfrac",
        "mglyph",
        "mi",
        "mlabeledtr",
        "mmultiscripts",
        "mn",
        "mo",
        "mover",
        "mpadded",
        "mphantom",
        "mroot",
        "mrow",
        "ms",
        "mspace",
        "msqrt",
        "mstyle",
        "msub",
        "msubsup",
        "msup",
        "mtable",
        "mtd",
        "mtext",
        "mtr",
        "munder",
        "munderover",
        "semantics",
        "annotation",
        "annotation-xml",
    }
)
_MATHML_ATTRS = frozenset(
    {
        "display",
        "displaystyle",
        "mathvariant",
        "dir",
        "href",
        "mathcolor",
        "mathbackground",
        "scriptlevel",
        "columnalign",
        "rowalign",
        "open",
        "close",
        "separators",
        "stretchy",
        "fence",
        "accent",
        "notation",
    }
)


# Schemes allowed in an href. `safeHttpUrl()` in static/js/app.js guards the
# same values client-side (as `http:`-style protocols) for URLs read back out of
# the DOM; the two lists are deliberately independent — the client guard is
# defense in depth and must not depend on server config to hold — so
# tests/unit/test_safe_link_url.py fails if they drift apart.
SAFE_LINK_SCHEMES = ("http", "https", "mailto", "tel")
# Non-href single-URL attributes (src, poster, …) never need mailto/tel.
SAFE_SRC_SCHEMES = ("http", "https")


def _filter_element_attrs(el, tag_name: str) -> None:
    """Strip a parsed element's attributes down to the allowlist, in place.

    Shared by both passes — the main tree walk and the re-parse of feeds that
    embed entity-escaped HTML as text — which previously carried two copies of
    this policy. They had already drifted once (only one dropped `style`), so a
    single implementation is the point rather than the brevity.
    """
    allowed = _ALLOWED_ATTRS.get(tag_name, frozenset())
    for attr_name in list(el.attrs):
        la = attr_name.lower()
        if la.startswith("on") or (la not in allowed and la not in _GLOBAL_ALLOWED_ATTRS):
            del el.attrs[attr_name]
            continue
        if la == "style":
            kept_style = _sanitize_style_attr(str(el.attrs.get(attr_name, "")))
            if kept_style:
                el.attrs[attr_name] = kept_style
            else:
                del el.attrs[attr_name]
            continue
        if la in _URL_ATTRS and not _is_safe_attr_url(la, str(el.attrs.get(attr_name, ""))):
            del el.attrs[attr_name]
    if tag_name == "a":
        _force_external_link_target(el)


def _force_external_link_target(el) -> None:
    """Send off-site article links to a new tab, and only those.

    Following a link in the same tab replaces Lectio — on a phone that means
    losing your place in the list, and (since Back there toggles the folder
    drawer rather than leaving) no cheap way back to it. A new tab is a tab, not
    a popup: it is the anchor's own target, so nothing is blocked and nothing is
    scripted.

    Applied here rather than in the browser because this is the one choke point
    every rendered article body passes through — the main app, Read Mode (which
    loads none of app.js), and offline captures alike.

    Deliberately narrow: only absolute http(s) links leave. In-page fragments are
    how footnotes and tables of contents work and MUST stay in the tab, and
    mailto:/tel: would hand a blank tab to a mail client.
    """
    href = str(el.attrs.get("href", "") or "").strip()
    if href[:7].lower() in ("http://",) or href[:8].lower() in ("https://",):
        el.attrs["target"] = "_blank"
        # Without noopener the opened page gets a handle on window.opener and can
        # rewrite this tab out from under the reader (reverse tabnabbing).
        el.attrs["rel"] = "noopener noreferrer"
        return
    el.attrs.pop("target", None)
    el.attrs.pop("rel", None)


def _is_safe_attr_url(attr: str, value: str) -> bool:
    """Reject javascript:/vbscript:/data: (and control-char-obfuscated variants);
    allow relative URLs and http(s) (plus mailto/tel for href)."""
    if not value or not value.strip():
        return False
    stripped = _CONTROL_CHARS_RE.sub("", value).lower()
    if stripped.startswith(("javascript:", "vbscript:", "data:")):
        return False
    try:
        scheme = urlparse(value).scheme.lower()
    except ValueError:
        return False
    if scheme == "":
        return True  # relative URL
    if attr == "href":
        return scheme in SAFE_LINK_SCHEMES
    return scheme in SAFE_SRC_SCHEMES


def safe_link_url(value: str | None) -> str:
    """Return *value* if it is safe to render as a link href, else "".

    An entry's own `link` is attacker-controlled: a malicious — or compromised
    — feed can set it to `javascript:...`, which Jinja will happily emit as
    `href="javascript:..."` (escaping protects the attribute *context*, not the
    URL scheme). Clicking it would run script in Lectio's origin, with the
    session cookie and CSRF token. The body-HTML sanitizer already blocks this
    for hrefs *inside* content; this applies the identical rule (http/https
    plus mailto/tel, control-char obfuscation stripped) to the link fields that
    reach templates and data-* attributes, so the UI hides an unsafe link
    instead of rendering it.
    """
    if not value:
        return ""
    return value if _is_safe_attr_url("href", value) else ""


def _embed_host_allowed(src: str) -> bool:
    """True if an iframe src points at a host on the embed allowlist (https only)."""
    try:
        parsed = urlparse(src)
    except ValueError:
        return False
    # Browsers read a backslash as a slash (so `https://evil.test\\@www.youtube.com/` loads evil.test) while urlparse reads it as
    # userinfo; embeds never carry userinfo or control characters, so refuse them outright.
    if "\\" in src or "@" in parsed.netloc or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in src):
        return False
    if parsed.scheme.lower() not in ("https", ""):
        return False  # require TLS for embeds (relative src can't be an embed anyway)
    host = (parsed.hostname or "").lower().lstrip(".")
    if not host:
        return False
    return any(host == h or host.endswith("." + h) for h in _EMBED_HOST_ALLOWLIST)


_INSTAGRAM_PERMALINK_RE = re.compile(r"^https://(?:www\.)?instagram\.com/((?:p|reel|tv)/[A-Za-z0-9_-]+)", re.IGNORECASE)


def _instagram_blockquotes_to_iframes(soup) -> None:
    """Rebuild an Instagram embed from the fallback blockquote the feed ships.

    The live embed is a blockquote that Instagram's embed.js swaps for an iframe; we run no such script, so only the fallback link
    survived. Instagram serves the same player at <permalink>/embed/, which goes through the normal iframe allowlist and sandbox.
    """
    for bq in soup.find_all("blockquote"):
        if "instagram-media" not in (bq.get("class") or []):
            continue
        permalink = None
        for a in bq.find_all("a", href=True):
            m = _INSTAGRAM_PERMALINK_RE.match(str(a["href"]).strip())
            if m:
                permalink = m.group(1)
                break
        if permalink is None:
            continue
        frame = soup.new_tag(
            "iframe",
            src=f"https://www.instagram.com/{permalink}/embed/",
            width="540",
            height="720",
            title="Instagram post",
            allowfullscreen="",
        )
        _sanitize_iframe(frame)  # sandbox/referrer/loading, for callers that don't run the full pass afterwards
        wrapper = bq.parent
        if wrapper is not None and "instagram-embed" in (wrapper.get("class") or []) and len(wrapper.find_all(True, recursive=False)) == 1:
            wrapper.replace_with(frame)
        else:
            bq.replace_with(frame)


def instagram_embeds(content: str) -> str:
    """Display-time form of the Instagram rebuild, for bodies stored before the sanitizer did it."""
    if not content or "instagram-media" not in content:
        return content
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(content, "html.parser")
    _instagram_blockquotes_to_iframes(soup)
    return str(soup)


def _sanitize_iframe(tag) -> bool:
    """Clean an <iframe> in place. Return True to keep it, False to drop it."""
    src = str(tag.attrs.get("src", "")).strip()
    if not src:
        # Lazy-loaded embeds (Thrive/WP lazyload: guitarchalk.com ships ~30 per lesson) carry the
        # URL in data-src (or data-lazy-src) and let JS set src. We run no such JS, so promote it — it is checked
        # against the same host allowlist below.
        src = next((v for v in (str(tag.attrs.get(a, "")).strip() for a in ("data-src", "data-lazy-src")) if v), "")
        if src:
            tag.attrs["src"] = src
    if not _embed_host_allowed(src):
        return False
    allowed = _ALLOWED_ATTRS["iframe"]
    for attr_name in list(tag.attrs):
        if attr_name.lower() not in allowed:
            del tag.attrs[attr_name]
    # Force a sandbox + conservative referrer regardless of what the feed set.
    tag.attrs["sandbox"] = _IFRAME_SANDBOX
    tag.attrs["referrerpolicy"] = "strict-origin-when-cross-origin"
    tag.attrs["loading"] = "lazy"
    return True


def _sanitize_mathml(root) -> None:
    """Strip attributes/unknown tags inside a <math> subtree, in place."""
    for el in root.find_all(True):
        name = (el.name or "").lower()
        if name not in _MATHML_TAGS:
            el.unwrap()
            continue
        for attr_name in list(el.attrs):
            la = attr_name.lower()
            if la not in _MATHML_ATTRS or la.startswith("on"):
                del el.attrs[attr_name]
            elif la == "href" and not _is_safe_attr_url("href", str(el.attrs.get(attr_name, ""))):
                del el.attrs[attr_name]


def _lift_img_style_sizes_on_tag(img) -> bool:
    """Copy px width/height from an <img>'s inline style onto real attributes
    (existing attributes win). Returns True if anything was set."""
    style_value = str(img.attrs.get("style", ""))
    if not style_value:
        return False
    changed = False
    if not img.attrs.get("width"):
        m = _STYLE_IMG_WIDTH_PX_RE.search(style_value)
        if m:
            img.attrs["width"] = str(max(1, round(float(m.group(1)))))
            changed = True
    if not img.attrs.get("height"):
        m = _STYLE_IMG_HEIGHT_PX_RE.search(style_value)
        if m:
            img.attrs["height"] = str(max(1, round(float(m.group(1)))))
            changed = True
    return changed


# Class names that mean "float this" on a figure or an image. WordPress emits
# alignleft/alignright on millions of sites; Bootstrap-derived themes use
# float-*/pull-*; a bare left/right is only unambiguous on a <figure>, which is
# why it is listed separately below.
_FLOAT_CLASS_LEFT = frozenset({"alignleft", "align-left", "float-left", "pull-left"})
_FLOAT_CLASS_RIGHT = frozenset({"alignright", "align-right", "float-right", "pull-right"})
_BARE_FLOAT_LEFT = "left"
_BARE_FLOAT_RIGHT = "right"

_FLOATABLE_TAG_RE = re.compile(r"<(figure|img)\b([^>]*)>", re.IGNORECASE)
_CLASS_ATTR_RE = re.compile(r'\bclass\s*=\s*"([^"]*)"|\bclass\s*=\s*\'([^\']*)\'', re.IGNORECASE)
_STYLE_ATTR_RE = re.compile(r'\bstyle\s*=\s*"([^"]*)"|\bstyle\s*=\s*\'([^\']*)\'', re.IGNORECASE)


def lift_float_classes(html: str) -> str:
    """Turn a class-based float into the inline style the renderer acts on.

    A site floats an image with its own stylesheet, which a feed reader never
    ships — so the class survives sanitization and does nothing, and the picture
    lands full-width with the text that was written to wrap around it pushed
    below. The article CSS already has a complete float treatment (sizing to
    45%, clearfix, unfloating on a narrow pane) but it is keyed on the INLINE
    style, because that is the form the sanitizer preserves. Rewriting the class
    into that form makes one system serve both.

    Bare ``left``/``right`` count only on a <figure>, where they cannot plausibly
    mean anything else. An existing inline float always wins.
    """
    if "class=" not in html.lower():
        return html

    def _rewrite(m: re.Match) -> str:
        tag, attrs = m.group(1), m.group(2)
        cm = _CLASS_ATTR_RE.search(attrs)
        if not cm:
            return m.group(0)
        classes = {c.lower() for c in (cm.group(1) or cm.group(2) or "").split()}
        side = None
        if classes & _FLOAT_CLASS_LEFT:
            side = "left"
        elif classes & _FLOAT_CLASS_RIGHT:
            side = "right"
        elif tag.lower() == "figure" and _BARE_FLOAT_LEFT in classes:
            side = "left"
        elif tag.lower() == "figure" and _BARE_FLOAT_RIGHT in classes:
            side = "right"
        if side is None:
            return m.group(0)
        sm = _STYLE_ATTR_RE.search(attrs)
        existing = (sm.group(1) or sm.group(2) or "") if sm else ""
        if "float" in existing.lower():
            return m.group(0)  # the page already said; do not argue
        decl = f"float: {side}"
        if sm:
            merged = f"{existing.rstrip().rstrip(';')}; {decl}" if existing.strip() else decl
            attrs = attrs[: sm.start()] + f'style="{merged}"' + attrs[sm.end() :]
        else:
            attrs = f'{attrs} style="{decl}"'
        return f"<{tag}{attrs}>"

    return _FLOATABLE_TAG_RE.sub(_rewrite, html)


def lift_img_style_sizes(html: str) -> str:
    """Standalone pre-pass for pipelines whose downstream cleaner strips inline
    styles before sanitize_html runs — python-readability's .summary() drops
    style attributes during extraction, so style-only-sized images (NewsBlur's
    18px glyph icons) lose their size before the sanitizer's own lift can see
    it. Run this on the raw page HTML first; width/height attributes survive
    readability."""
    if not html or "<img" not in html.lower():
        return html
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for img in soup.find_all("img"):
        if _lift_img_style_sizes_on_tag(img):
            changed = True
    return str(soup) if changed else html


_RELATIVE_URL_ATTRS = (
    ("img", "src"),
    ("img", "data-src"),
    ("source", "src"),
    ("a", "href"),
    ("video", "src"),
    ("video", "poster"),
    ("audio", "src"),
    ("iframe", "src"),
    ("embed", "src"),
    ("object", "data"),
    ("track", "src"),
)
_NON_RESOLVABLE_SCHEMES = ("data:", "mailto:", "javascript:", "tel:", "blob:", "about:", "#")


_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_BREAK_RE = re.compile(r"</(p|div|li|h[1-6]|blockquote|tr)>|<br\s*/?>", re.IGNORECASE)
_PARA_SENTINEL = "\x00"


def plain_text_full(html_text: str | None) -> str:
    """Body HTML -> full plain text, paragraph breaks kept, nothing truncated.

    Unlike plain_text_excerpt, real block-level boundaries become paragraph
    breaks instead of single spaces — collapsing a whole article to one run-on
    line the way the excerpt does is unreadable at full length. A sentinel
    marks those boundaries before tags are stripped so that incidental raw
    newlines in the source (pretty-printed feed HTML uses them purely for
    indentation) get collapsed as ordinary whitespace instead of also turning
    into spurious paragraph breaks.
    """
    if not html_text:
        return ""
    text = _BLOCK_BREAK_RE.sub(_PARA_SENTINEL, html_text)
    text = _TAG_RE.sub(" ", text)
    text = html_stdlib.unescape(text)
    paragraphs = [" ".join(para.split()) for para in text.split(_PARA_SENTINEL)]
    return "\n\n".join(p for p in paragraphs if p)


def plain_text_excerpt(html_text: str | None, limit: int = 300) -> str:
    """Body HTML -> a plain-text excerpt for somewhere that cannot render HTML.

    Tags are stripped BEFORE entities are decoded, never after: decoding first
    would turn an escaped ``&lt;script&gt;`` into a real tag for the stripper to
    eat, losing the text a reader is supposed to see.

    Decoding matters because the caller escapes again. Email showed
    ``&lt;chrono&gt;, his date &amp; time library`` in the preview — the body's
    entities survived tag-stripping as literal text, then ``html.escape`` escaped
    the ampersands a second time.
    """
    if not html_text:
        return ""
    plain = _TAG_RE.sub(" ", html_text)
    plain = " ".join(html_stdlib.unescape(plain).split())
    if limit and len(plain) > limit:
        plain = plain[: max(0, limit - 1)].rstrip() + "\u2026"
    return plain


def decode_title_entities(title: str) -> str:
    """Decode HTML entities left in a plain-text title.

    feedparser decodes once; a double-encoded source still arrives as
    ``AT&amp;T`` or ``Apple&rsquo;s``, which is what the reader then sees and what
    a rule keyword has to match letter for letter.

    ``&lt;``/``&gt;`` decode too. A stored title is never rendered raw: the list
    rows and reader head run it through :func:`sanitize_inline_title`, whose
    allowlist re-escapes anything that is not the feed's own ``<em>``-style
    formatting, and 41 titles already hold a literal ``<`` from their publisher
    (``ReadOnlySpan<T>``, ``<chrono> and more``) and have always rendered as text.
    Keeping them encoded was the worse outcome — the ampersand gets escaped in
    turn, so the reader saw a literal ``&lt;details&gt;`` on screen.
    """
    if not title or "&" not in title:
        return title
    return html_stdlib.unescape(title)


def resolve_relative_urls(html: str, base_url: str) -> str:
    """Absolutize relative src/href in *html* against *base_url*.

    feedparser can do this, but only against the document base — which reader
    sets to the FEED url. A generator that copies a page's markup into the item
    verbatim writes paths relative to THAT PAGE, so `<img src="images/x.jpg">` in
    an item at /news/202608/post.html resolves to /news/images/x.jpg and 404s.
    The item's own link is the base those paths were written against.
    """
    if not html or not base_url or "<" not in html:
        return html
    from urllib.parse import urljoin

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for tag_name, attr in _RELATIVE_URL_ATTRS:
        for tag in soup.find_all(tag_name):
            val = str(tag.attrs.get(attr) or "").strip()
            if not val or val.lower().startswith(_NON_RESOLVABLE_SCHEMES):
                continue
            if "://" in val or val.startswith("//"):
                continue
            absolute = urljoin(base_url, val)
            if absolute != val:
                tag.attrs[attr] = absolute
                changed = True
    # srcset is a comma-separated list of "url descriptor" pairs.
    for tag in soup.find_all(["img", "source"]):
        raw = str(tag.attrs.get("srcset") or "").strip()
        if not raw:
            continue
        parts = []
        for url, descriptor in _split_srcset_candidates(raw):
            if url and "://" not in url and not url.startswith(("//", "data:")):
                url = urljoin(base_url, url)
                changed = True
            parts.append(f"{url} {descriptor}".strip())
        if parts:
            tag.attrs["srcset"] = ", ".join(parts)
    return str(soup) if changed else html


def _split_srcset_candidates(srcset: str) -> list[tuple[str, str]]:
    """Split a srcset attribute into (url, descriptor) pairs.

    Splitting the whole attribute on every comma (the naive approach) breaks
    on a CDN URL that embeds its own comma-separated transform params before
    the real path -- Cloudinary/Substack "image fetch" URLs look like
    ``.../fetch/f_auto,q_auto,fl_progressive:steep/https%3A%2F%2F...png 2x``.
    Found 2026-08-12 (joanwestenberg) for a different srcset consumer
    (LeadImageService._parse_srcset_urls_descending) but never ported here --
    found again live 2026-09-18 (kriscox.substack.com): this function's naive
    split cut a Substack URL off mid-path, and `urljoin` then resolved each
    fragment as relative to the entry's own page, producing garbage candidates
    like ``https://kriscox.substack.com/p/w_424`` that a browser prefers over
    the correctly-rewritten `src` fallback, showing a broken image despite the
    real asset serving fine.

    A srcset URL never contains whitespace (unescaped spaces would end it, per
    the format), so each candidate can be scanned as one whitespace-delimited
    token -- commas and all -- with only the *following* descriptor being
    comma-terminated. This mirrors the HTML standard's "parse a srcset
    attribute" algorithm (descriptor scanning respects parens, since a width
    descriptor can theoretically carry one)."""
    out: list[tuple[str, str]] = []
    pos, n = 0, len(srcset)
    while pos < n:
        while pos < n and (srcset[pos].isspace() or srcset[pos] == ","):
            pos += 1
        if pos >= n:
            break
        start = pos
        while pos < n and not srcset[pos].isspace():
            pos += 1
        url = srcset[start:pos]
        stripped = url.rstrip(",")
        if stripped != url:
            # Trailing comma(s) right after the URL: no descriptor.
            url = stripped
            descriptor = ""
        else:
            while pos < n and srcset[pos].isspace():
                pos += 1
            desc_start = pos
            depth = 0
            while pos < n:
                c = srcset[pos]
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth = max(0, depth - 1)
                elif c == "," and depth == 0:
                    break
                pos += 1
            descriptor = srcset[desc_start:pos].strip()
            if pos < n and srcset[pos] == ",":
                pos += 1
        if url:
            out.append((url, descriptor))
    return out


def collect_img_sizes(html: str, base_url: str | None = None) -> dict[str, tuple[str | None, str | None]]:
    """Map absolutized img src → (width, height) attributes from *html*.

    Companion to reapply_img_sizes for pipelines that destroy image size
    attributes entirely — python-readability's clean_attributes regex strips
    width/height/style from its output, so sizes must be captured from the raw
    page and put back afterwards. Run lift_img_style_sizes first so style-only
    sizes are included."""
    from urllib.parse import urljoin

    sizes: dict[str, tuple[str | None, str | None]] = {}
    if not html or "<img" not in html.lower():
        return sizes
    from bs4 import BeautifulSoup

    for img in BeautifulSoup(html, "html.parser").find_all("img"):
        src = str(img.attrs.get("src") or "").strip()
        if not src:
            continue
        w = str(img.attrs.get("width") or "").strip() or None
        h = str(img.attrs.get("height") or "").strip() or None
        if not (w or h):
            continue
        key = urljoin(base_url, src) if base_url else src
        sizes.setdefault(key, (w, h))
    return sizes


def reapply_img_sizes(html: str, sizes: dict[str, tuple[str | None, str | None]], base_url: str | None = None) -> str:
    """Fill missing img width/height attributes in *html* from a collect_img_sizes map."""
    if not html or not sizes or "<img" not in html.lower():
        return html
    from urllib.parse import urljoin

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for img in soup.find_all("img"):
        src = str(img.attrs.get("src") or "").strip()
        if not src:
            continue
        key = urljoin(base_url, src) if base_url else src
        found = sizes.get(key)
        if not found:
            continue
        w, h = found
        if w and not img.attrs.get("width"):
            img.attrs["width"] = w
            changed = True
        if h and not img.attrs.get("height"):
            img.attrs["height"] = h
            changed = True
    return str(soup) if changed else html


def _promote_math_height(tag, style_value: str) -> None:
    """Lift a Sphinx/dvisvgm math element's ``height: Npx`` inline style onto a real
    ``height`` attribute so the true rendered size (and the px-based valign baseline)
    survive the style-strip below. ``height`` is already in the img allowlist."""
    if not style_value or tag.attrs.get("height"):
        return
    m = _STYLE_HEIGHT_PX_RE.search(style_value)
    if m:
        tag.attrs["height"] = str(max(1, round(float(m.group(1)) * _MATH_SCALE)))


def _is_math_img(tag) -> bool:
    """True for Sphinx-math <img> (inline ``valign-*`` or display ``align-center``)."""
    cls = tag.attrs.get("class") or []
    cls = cls if isinstance(cls, list) else [cls]
    return any(str(c).startswith("valign-") or str(c) == "align-center" for c in cls)


def render_markdown(text: str, *extensions) -> str:
    """Markdown source to HTML, for every place a body arrives as Markdown. The result is unsanitized."""
    import markdown

    return markdown.markdown(text, extensions=["fenced_code", "tables", "sane_lists", *extensions])


def sanitize_html(content: str, *, pseudo_tags: bool = True) -> str:
    """Return ``content`` with only allowlisted tags/attributes (embeds kept).

    Parses with the ``lxml`` BeautifulSoup backend rather than ``html.parser`` --
    measured ~1.2-1.4x faster on real entry bodies (Plan.md Tier 1 refresh-contention
    item), with no visible difference: the two backends only disagree on things a
    real browser's own HTML parsing already normalizes away at render time
    (whitespace, and lxml correctly auto-closing a <p> before a block-level child).
    """
    if not content:
        return content
    from bs4 import BeautifulSoup, Comment
    from bs4.element import AttributeValueList

    soup = BeautifulSoup(content, "lxml")
    for comment in soup.find_all(string=lambda t: isinstance(t, Comment)):
        comment.extract()

    # Inline SVG: sanitize the whole subtree via the dedicated SVG cleaner, then
    # splice the cleaned markup back (or drop it if unusable).
    for svg in soup.find_all("svg"):
        cleaned = svg_sanitize.sanitize_svg(str(svg))
        if cleaned:
            svg.replace_with(BeautifulSoup(cleaned, "lxml"))
        else:
            svg.decompose()

    for math in soup.find_all("math"):
        _sanitize_mathml(math)

    # Convert <object type="image/svg+xml" data="url"> to <img src="url">.
    # Sphinx-based blogs (e.g. eli.thegreenplace.net) emit math formulas this way;
    # the element text is the LaTeX source used as alt. Other <object> types stay
    # in _DROP_TAGS and are decomposed below.
    for obj in soup.find_all("object"):
        obj_type = str(obj.attrs.get("type", "")).strip().lower()
        data_url = str(obj.attrs.get("data", "")).strip()
        if obj_type == "image/svg+xml" and data_url and _is_safe_attr_url("src", data_url):
            img = soup.new_tag("img", src=data_url)
            alt = " ".join(obj.get_text(separator=" ", strip=True).split())
            if alt:
                img.attrs["alt"] = alt
            obj_class = obj.attrs.get("class")
            classes = (
                AttributeValueList(obj_class)
                if isinstance(obj_class, list)
                else (AttributeValueList([obj_class]) if obj_class else AttributeValueList())
            )
            classes.append("lectio-math-svg")
            img.attrs["class"] = classes
            # The object's style carries the true rendered px height; the new img has
            # no style of its own, so copy it across before the strip pass below.
            _promote_math_height(img, str(obj.attrs.get("style", "")))
            obj.replace_with(img)

    # Lift style-only px sizes onto real width/height attributes before the
    # generic style-strip loop runs. Math <img> (PNG inline formulas, older
    # display math) keep their dedicated scaled height lift.
    for img in soup.find_all("img"):
        style_value = str(img.attrs.get("style", ""))
        if not style_value:
            continue
        if _is_math_img(img):
            _promote_math_height(img, style_value)
            continue
        _lift_img_style_sizes_on_tag(img)

    _instagram_blockquotes_to_iframes(soup)

    has_svg_or_math = bool(soup.find("svg") or soup.find("math"))
    for tag in soup.find_all(True):
        if tag.parent is None:
            continue  # already removed along with a decomposed ancestor
        name = (tag.name or "").lower()
        # find_parent() walks the whole ancestor chain -- worth paying only when the
        # document actually has an svg/math subtree to be inside of (the common case
        # has neither, and this loop runs once per tag in the document).
        if name in ("svg", "math") or (has_svg_or_math and tag.find_parent(["svg", "math"]) is not None):
            continue  # SVG/MathML subtrees were sanitized in their own passes
        if name in _DROP_TAGS:
            tag.decompose()
            continue
        if name == "iframe":
            if not _sanitize_iframe(tag):
                tag.decompose()
            continue
        if name not in _ALLOWED_TAGS:
            tag.unwrap()  # keep inner text/children, drop the unknown wrapper
            continue
        _filter_element_attrs(tag, name)

    # Render pseudo-HTML tags that feeds sometimes embed as text inside elements
    # (e.g. &lt;em&gt;title&lt;/em&gt; in link text, stored as literal "<em>" in
    # the NavigableString). Re-parse as HTML so they become real elements and
    # render correctly. Skip code/pre contexts where literal angle brackets are
    # intentional. Newly inserted elements are sanitized inline.
    # ``pseudo_tags=False`` is for bodies whose escaped tags are text the author typed (rendered Reddit Markdown).
    for text_node in soup.find_all(string=True) if pseudo_tags else ():
        text = str(text_node)
        if "<" not in text or isinstance(text_node, Comment):
            continue
        if any((p.name or "").lower() in _NO_STRIP_ANCESTORS for p in text_node.parents):
            continue
        if not _PSEUDO_TAG_IN_TEXT_RE.search(text):
            continue
        frag = BeautifulSoup(text, "lxml")
        for el in list(frag.find_all(True)):
            name = (el.name or "").lower()
            if name not in _ALLOWED_TAGS:
                el.unwrap()
                continue
            _filter_element_attrs(el, name)
        # Splice only the parsed children, not the BeautifulSoup document wrapper
        # (replace_with(frag) can introduce <html>/<body> tags around the content).
        for child in list(frag.contents):
            text_node.insert_before(child)
        text_node.extract()

    return str(soup)
