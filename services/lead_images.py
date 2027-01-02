from __future__ import annotations

import html
import logging
import queue
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import feedparser
import httpx

from services import bluesky, page_fetch, pdf_article, svg_sanitize, tenancy, url_guard
from services.lead_image_plugins import DEFAULT_LEAD_IMAGE_PLUGINS, LeadImagePlugin
from services.url_guard import is_safe_outbound_url

LOGGER = logging.getLogger(__name__)

# Mirrors main.py's MANUAL_TAG_KEY_PREFIX (and services/saved_articles.py's private copy) --
# not imported to avoid a main.py <-> services dependency.
_MANUAL_TAG_KEY_PREFIX = "lectio.manual_tag."

_TAG_NAME_RE = re.compile(r"<\s*([A-Za-z][\w-]*)")


def _tag_name_of(open_tag: str) -> str:
    """The element name from a matched opening tag, lowercased ('' if unparsable)."""
    m = _TAG_NAME_RE.match(open_tag)
    return m.group(1).lower() if m else ""


def upgrade_image_size_param(url: str, rule: str | None) -> str:
    """Raise a size-parameterized thumbnail URL to a larger size.

    Plenty of image hosts serve one asset at any width through a query
    parameter, and a feed links the small one because that is what its list
    view uses. The feed is then permanently stuck at thumbnail resolution even
    though the full-size render is one number away and costs no extra request.

    *rule* is ``"<param>=<value>"`` (e.g. ``"w=1600"``), stored per feed rather
    than hardcoded: which parameter, and how large it may go before the host
    ignores it, is a fact about one host and belongs with that feed's settings.
    A URL without the named parameter is returned unchanged, so a rule set on
    the wrong feed is inert rather than destructive.
    """
    if not url or not rule or "=" not in rule:
        return url
    param, _, value = rule.partition("=")
    param, value = param.strip(), value.strip()
    if not param or not value.isdigit():
        return url
    try:
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return url
    if not any(k == param for k, _ in query):
        return url
    query = [(k, value if k == param else v) for k, v in query]
    return urlunsplit(parts._replace(query=urlencode(query)))


class LeadImageService:
    """Encapsulates entry lead-image extraction, caching, and persistence."""

    _IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
    _LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
    # Whole inline <svg>…</svg> element (non-greedy), for feeds that express an
    # article icon/hero as raw inline SVG rather than an <img>.
    _INLINE_SVG_RE = re.compile(r"<svg\b[^>]*>.*?</svg\s*>", re.IGNORECASE | re.DOTALL)
    _IMG_ATTR_RE = re.compile(
        r"([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*"
        r'(?:"([^"]*)"'
        r"|'([^']*)'"
        r'|([^\s"\'`=<>]+))'
    )
    _OG_IMAGE_RE = re.compile(
        r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::url)?|twitter:image(?::src)?)["\'][^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    )
    _OG_IMAGE_RE_REVERSED = re.compile(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image(?::url)?|twitter:image(?::src)?)["\']',
        re.IGNORECASE,
    )
    _OG_IMAGE_WIDTH_RE = re.compile(
        r'<meta[^>]+(?:property|name)=["\']og:image:width["\'][^>]+content=["\']([0-9]+)["\']',
        re.IGNORECASE,
    )
    _OG_IMAGE_WIDTH_RE_REVERSED = re.compile(
        r'<meta[^>]+content=["\']([0-9]+)["\'][^>]+(?:property|name)=["\']og:image:width["\']',
        re.IGNORECASE,
    )
    _OG_IMAGE_HEIGHT_RE = re.compile(
        r'<meta[^>]+(?:property|name)=["\']og:image:height["\'][^>]+content=["\']([0-9]+)["\']',
        re.IGNORECASE,
    )
    _OG_IMAGE_HEIGHT_RE_REVERSED = re.compile(
        r'<meta[^>]+content=["\']([0-9]+)["\'][^>]+(?:property|name)=["\']og:image:height["\']',
        re.IGNORECASE,
    )
    # Whole-feed fetch for media:thumbnail recovery. Bounded so a silent host cannot wedge a background thread.
    _FEED_FETCH_TIMEOUT_SECONDS = 15.0
    _TAG_RE = re.compile(r"<[^>]+>", re.IGNORECASE)
    _HREF_IMAGE_RE = re.compile(r'href=["\']([^"\']+\.(?:jpe?g|png|webp|gif|avif)(?:\?[^"\']*)?)["\']', re.IGNORECASE)
    # Blogger CDN w{W}-h{H} crop-format URLs (used for social share cards) distort
    # square app icons into 16:9 aspect ratio.  Normalise to s1600 to get the
    # full uncropped image.  Matches both blogger.googleusercontent.com and *.bp.blogspot.com.
    _BLOGGER_CROP_RE = re.compile(
        r"^(https://(?:\d+\.bp\.blogspot\.com|(?:blogger|lh\d+)\.googleusercontent\.com)/.+?)/w\d+-h\d+[^/]*/(.+)$",
        re.IGNORECASE,
    )
    # BBCode [img]...[/img] found in some feed content (e.g. Nexus Mods).  Only
    # the img tag is converted here — enough for inline image extraction.
    _BBCODE_IMG_RE = re.compile(r"\[img(?:=[^\]]*)?](https?://[^\[]{1,500})\[/img]", re.IGNORECASE)

    @classmethod
    def _bbcode_img_to_html(cls, text: str) -> str:
        """Convert [img]url[/img] BBCode tags to <img src="url"> for image extraction."""
        return cls._BBCODE_IMG_RE.sub(r'<img src="\1">', text)

    # Bare image URL (image-extension, not already inside an attribute/tag) followed
    # by whitespace, a tag/escaped-tag start, an ampersand, or end-of-string.
    _BARE_IMG_URL_RE = re.compile(
        r'(?<![\w"\'=/])(https?://[^\s<>"\']+?\.(?:png|jpe?g|gif|webp|bmp|svg))(?=[\s<&]|$)',
        re.IGNORECASE,
    )

    @classmethod
    def _promote_bare_image_urls(cls, text: str) -> str:
        """Wrap bare image URLs in ``<img>`` so inline extraction can find them.

        Escaped-plaintext feeds (e.g. tracker.example news) ship the post image as a
        bare URL with no ``<img>`` tag. The article renderer promotes it, but the raw
        feed content the lead-image extractor sees does not — so without this the
        inline strategy finds nothing and the feed falls back to og_scrape (which on a
        login-gated source page picks up the site logo). Only runs when the content
        has no real ``<img>`` already, to avoid touching normal HTML feeds."""
        if "<img" in text.lower():
            return text
        return cls._BARE_IMG_URL_RE.sub(r'<img src="\1">', text)

    # The bare-"logo" lookahead permits letters only (compound words like
    # "imdblogo" stay content) but NOT digits: sites version their wordmark as
    # logo2.png / logo2026.png (questionablecontent's New-Year rename slipped
    # through the old [a-zA-Z0-9] lookahead and became a lead image).
    # NOTE the separators are [-_\s], not [-_]: this pattern is matched against
    # alt/title TEXT as well as URLs (see the alt_title check in the candidate
    # filter), and prose separates words with spaces. blogs.windows.com ships its
    # site icon with alt="Site Icon", which "site[-_]icon" could never match, so
    # the icon sailed through and became the article image.
    #
    # The final alternative is likewise separator-optional: the same image is
    # Windows11Icon.png — CamelCase, so "[-_]icon.png" missed it too. The
    # lookbehind keeps it from firing on a letter-prefixed word (emoticon.png),
    # while still catching a digit or path boundary (Windows11Icon.png, /icon.png).
    _LOGO_URL_PATTERNS = re.compile(
        r"(?:favicon|site[-_\s]logo|wordmark|site[-_\s]icon|app[-_\s]icon|social[-_\s]icon"
        r"|apple-touch-icon|android-chrome|(?<![a-zA-Z0-9])logo(?![a-zA-Z])|sponsor"
        r"|/flags/|/awards?/|btn_donate|donate[-_]btn|divider|separator|share[-_]image"
        r"|(?<![a-z])icon\.(?:png|jpe?g|gif|svg|webp))",
        re.IGNORECASE,
    )
    # Catches pixel/spacer images encoded with tiny dimensions in the filename
    # (e.g. p_1x1a.jpg, blank-2x2.gif). The lookahead is lenient to handle
    # names like "1x1a" where a letter follows the dimension.
    _TINY_DIM_RE = re.compile(r"(?:^|[/_.-])([0-9]{1,2})x([0-9]{1,2})(?:[/_.\-a-z]|$)", re.IGNORECASE)
    # Unresolved client-side template placeholder in a scraped <img src> —
    # ${...} (JS template literal) or {{...}} (mustache/Angular/Vue). Such a URL
    # is a template stub, never a real image.
    _TEMPLATE_PLACEHOLDER_RE = re.compile(r"\$\{[^}]*\}|\{\{[^}]*\}\}")
    # CMS theme/plugin directories and known CMS admin resource CDNs are never
    # article images — always site-level assets. Checked even when skip_logo_patterns=True.
    # Path patterns checked against parsed.path; domain patterns against parsed.netloc.
    _SITE_CHROME_PATH_PATTERNS = re.compile(
        r"/wp-content/(?:themes|plugins)/|/e107_(?:images|themes|plugins)/|hamburger|keyboard[-_]arrow"
        # "/navigation/" — header/menu UI icons served from a nav asset directory
        # (e.g. paizo.com/image/navigation/Personal-Account.png). These are the
        # first <img> on the page and would otherwise win the first-image bonus.
        r"|/navigation/"
        r"|/social/(?:facebook|twitter|instagram|linkedin|youtube|pinterest|reddit|tiktok|discord|digg|tumblr|whatsapp|rss|email|telegram|snapchat|twitterx|bluesky)\."
        # "/social-media/social-*" — per-platform sharing cards (e.g. krita's social-youtube.png)
        r"|/social-media/social-"
        # A social platform's logo as the whole basename is a header/footer link
        # badge (e.g. meetingcpp.com/files/meetup.png — the topbar Meetup badge
        # won the body scan on og:image-less blogroll pages).
        r"|/(?:meetup|mastodon|bluesky|facebook|twitter|linkedin|instagram|discord|slack|telegram|rss)\.(?:png|svg|gif|webp)(?:$|[?#])"
        # Theme/static asset product directories (e.g. pythonguis /static/theme/images/products/)
        r"|/(?:static|assets?)/(?:themes?)/images?/products?/"
        # Sidebar widgets and OG/social-share card images are site chrome, not article content.
        # "sidebar" catches CMS sidebar images (e.g. cad-comic.com/wp-content/uploads/.../sidebar.png).
        # "opengraph" catches brand og:image files stored under a predictable URL
        # (e.g. logo_opengraph.jpg) that slip through the logo-pattern check.
        r"|sidebar|opengraph"
        # "podcast-title-small" is a show-title branding graphic (e.g. techdirt's
        # ii.techdirt.com/s/t/i/podcast-title-small.png) that og:scrape falls back
        # to on a post with no real featured image (e.g. a WP preview entry). Keep
        # the "-small" suffix so per-episode artwork like "E_293_Podcast_Title.jpg"
        # (Real Python) is NOT rejected.
        r"|podcast[-_]title[-_]small"
        # "/TwitterCard/…" — publisher's generic Twitter/OG share-card graphic
        # (e.g. c-sharpcorner's UploadFile/TwitterCard/twitter_card_logo.png), a
        # site-brand logo served as og:image/twitter:image on image-less posts.
        r"|twitter[-_]?card"
        # "csharp-corner-new" — c-sharpcorner's brand wordmark at /images/, shipped
        # as og:image on posts that have no featured image of their own.
        r"|csharp[-_]corner[-_]new"
        # An age-gate / content-warning graphic is the interstitial an adult
        # webcomic shows INSTEAD of the comic, so scraping the page picks it up
        # as though it were the strip — monstersoupcomic.com serves
        # /wp-content/uploads/2025/08/maturecontentwarning.png that way, and it
        # then became the article image for a post about paintbrushes. It is the
        # one image on such a page guaranteed not to be the post's own.
        # Separator-optional because these are written every way going
        # ("maturecontentwarning", "mature-content-warning", "age_gate").
        r"|mature[-_]?content|content[-_]?warning|age[-_]?(?:gate|verif|restrict)|nsfw[-_]?warning"
        # "<name>_on.png" / "<name>_off.png" is the rollover convention for a nav
        # button's two states, and a site that still writes its menu that way
        # (monstersoupcomic.com/images/blog_on.png, 99x44) has no other markup
        # saying so. The size floor cannot help: the dimensions are neither in
        # the URL nor declared on the tag, so nothing measures it without
        # fetching the bytes. Anchored to the whole basename so a real filename
        # that merely ends in those letters is unaffected.
        r"|/[a-z0-9-]+_(?:on|off)\.(?:png|gif|jpe?g|webp)(?:$|[?#])"
        # A comic's prev/next/first/last arrows. main.py already knows these as
        # body chrome (_COMIC_NAV_ALT_RE / _COMIC_NAV_SRC_RE) and strips them
        # from the article, but nothing stopped one becoming the LEAD: dresden
        # codak's feed opens with <img alt="Previous" height="30"
        # src=".../prev_002.png">, so the 30px arrow won the first-image bonus
        # and became both hero and thumbnail.
        #
        # Anchored to a basename that is ONLY the nav word plus an optional
        # number, because these words are ordinary English: "first-contact.jpg"
        # and "next-door.png" are comics, "prev_002.png" and "next.gif" are
        # buttons. main's looser src pattern can afford the ambiguity because it
        # only fires alongside other nav signals; this one stands alone.
        r"|/(?:prev(?:ious)?|next|first|last|back|forward|newer|older)[-_]?\d*\.(?:png|gif|jpe?g|svg|webp)(?:$|[?#])",
        re.IGNORECASE,
    )
    # Domains that serve only CMS admin/template assets (never user content images).
    # www.blogger.com hosts only widget chrome like the "Powered By Blogger" button —
    # Blogger content images live on bp.blogspot.com / blogger.googleusercontent.com.
    # Also includes YouTube image CDNs — YouTube thumbnails are handled explicitly for
    # YouTube feeds (early-return in extract_entry_thumbnail_url lines 343-351); for all
    # other feeds they represent embedded video thumbnails, not the article's lead image.
    _SITE_CHROME_DOMAIN_PATTERNS = re.compile(
        r"(?:resources\.blogblog\.com|www\.blogger\.com|i\.ytimg\.com|img\.youtube\.com"
        # Badge/support-button widgets that webcomic/OG-scrape pages embed near the
        # comic but are never the post's image: shields.io status badges
        # (e.g. img.shields.io/twitter/follow/…) and Ko-fi tip buttons
        # (storage.ko-fi.com/cdn/kofi3.png).
        r"|shields\.io|ko-fi\.com"
        # GOG serves site chrome from dedicated subdomains: menu-static hosts the
        # nav "PATRON" badge (patron_badge.png) and landing-pages hosts generic
        # template hero images. Both appear in the page body before the article's
        # og:image and would otherwise win the first-large-image body scan. Real
        # article images live on images-N.gog-statics.com, which stays allowed.
        r"|menu-static\.gog-statics\.com|landing-pages\.gog-statics\.com"
        # Microsoft Unified Header/Footer serves site-wide chrome assets (RE1Mu3b.png etc),
        # not article content.
        r"|uhf\.microsoft\.com)",
        re.IGNORECASE,
    )
    # Keep old name as alias so callers outside this class still work.
    _SITE_CHROME_URL_PATTERNS = _SITE_CHROME_PATH_PATTERNS
    _URL_DIMENSION_RE = re.compile(r"(?:^|[/_.-])([0-9]{1,4})x([0-9]{1,4})(?:[/_.-]|$)")
    # A whole path segment that IS a size, written with a leading "s" and often a
    # crop suffix: Tumblr serves ".../s1280x1920/..." for a post's image and
    # ".../s64x64u_c1/..." for the blog's avatar. _URL_DIMENSION_RE cannot see
    # either, because it requires the digits to follow a separator and here they
    # follow the "s" — so a 64x64 avatar passed the size floor untouched and was
    # picked as a comic's lead image (theycantalk.com, 2026-08-13). Anchored to a
    # full segment so it cannot fire inside an ordinary filename.
    _PATH_SIZE_SEGMENT_RE = re.compile(r"/s([0-9]{1,4})x([0-9]{1,4})(?:[a-z][a-z0-9_]*)?/", re.IGNORECASE)
    # WordPress responsive-image width-only suffix, e.g. "photo-1000w.jpeg"
    _URL_WIDTH_HINT_RE = re.compile(r"(?:^|[-_.])([0-9]{2,4})w(?:[-_.]|$)", re.IGNORECASE)
    # Substack CDN and similar services encode dimensions as ,w_N,h_N, in the URL path.
    _PATH_WIDTH_RE = re.compile(r"(?:^|[,_])w_([0-9]{1,4})(?:[,_]|$)")
    _PATH_HEIGHT_RE = re.compile(r"(?:^|[,_])h_([0-9]{1,4})(?:[,_]|$)")
    # Matches <source type="image/webp" srcset="..."> in either attribute order.
    _WEBP_SOURCE_SRCSET_RE = re.compile(
        r'<source\b[^>]+type=["\']image/webp["\'][^>]+srcset=["\']([^"\']+)["\']'
        r'|<source\b[^>]+srcset=["\']([^"\']+)["\'][^>]+type=["\']image/webp["\']',
        re.IGNORECASE | re.DOTALL,
    )
    _PLACEHOLDER_URL_PATTERNS = re.compile(
        # "blank.<ext>" covers the WordPress.com placeholder (s0.wp.com/i/blank.jpg)
        # that ships as the og:image on image-less posts — a 200x200 white box.
        #
        # Loading indicators belong here too, and they are the same failure in a
        # different costume: a page with no picture of its own leaves the spinner
        # as the best-scoring image on it. commandlinefu shipped
        # /images/tag-loader.gif as the thumbnail for a shell one-liner.
        # `spinner` was already listed but only as a whole filename, so
        # `tag-loader.gif` and `ajax-loader.gif` both walked straight past it.
        #
        # The word must sit immediately before the EXTENSION, which is what
        # separates a spinner from an article about one. Loading indicators are
        # named for what they are, with any qualifier in front — `tag-loader.gif`,
        # `ajax-loader.gif`, `preloader.png`. A photograph is named for its
        # subject and carries on afterwards: `front-loader-review.jpg` ends in
        # "review", and a bare substring rule rejected it.
        r"(?:grey-placeholder|image-unavailable|placeholder(?:[._-]|$)|no-image(?:[._-]|$)"
        r"|fallback(?:[._-]|$)|bg_transparency|blank\.(?:gif|jpe?g|png|webp)"
        r"|(?:^|[/._-])(?:spinner|loader|loading|throbber|preloader|busy)"
        r"(?=\.[a-z0-9]{2,5}(?:$|[?#]))"
        r"|spacer(?:[0-9._-]|$))",
        re.IGNORECASE,
    )
    # Social/share icons. A post with no images of its own leaves the site's
    # share row as the best-scoring picture on the page — accu.org shipped
    # /img/bsky.png as an article's thumbnail.
    #
    # Matched on the filename STEM, not anywhere in the URL: an article genuinely
    # about Bluesky may well carry "bluesky-screenshot-2026.png", and a substring
    # rule would reject it. Bare names, and the icon-/social- decorations sites
    # put around them, are what identify chrome.
    _BLOGGER_PROXY_RE = re.compile(r"googleusercontent\.com/blogger_img_proxy/", re.I)

    _SOCIAL_ICON_NAMES = (
        "bsky",
        "bluesky",
        "twitter",
        "tweet",
        "facebook",
        "fb",
        "instagram",
        "mastodon",
        "linkedin",
        "youtube",
        "reddit",
        "tumblr",
        "pinterest",
        "telegram",
        "whatsapp",
        "discord",
        "threads",
        "tiktok",
        "github",
        "rss",
        "feed",
        "email",
        "mailto",
        "share",
        "vimeo",
        "flickr",
        "twitch",
        "patreon",
        "kofi",
        "ko-fi",
        "substack",
        "signal",
        "snapchat",
        "x",
    )
    # Ad-server URLs. Once the social row is stripped from an image-less post, the
    # next best-scoring "picture" is whatever the ad slots render — accu.org served
    # ads.accu.org/www/delivery/avw.php. Matched by host prefix and by the Revive/
    # OpenX delivery-script shape, which is what self-hosted ad servers look like.
    _AD_HOST_RE = re.compile(r"^(?:ads?|adserver|adservice|banners?|promo)\d*\.", re.IGNORECASE)
    _AD_NETWORK_HOST_RE = re.compile(
        r"(?:^|\.)(?:doubleclick\.net|googlesyndication\.com|googleadservices\.com|"
        r"adnxs\.com|taboola\.com|outbrain\.com|criteo\.(?:com|net)|"
        r"zedo\.com|openx\.net|pubmatic\.com|rubiconproject\.com)$",
        re.IGNORECASE,
    )
    _AD_PATH_RE = re.compile(r"/(?:www/)?delivery/[a-z]+\.php|/(?:adserver|adframe|ad_?frame|banner(?:s|ad)?)/", re.IGNORECASE)
    # Ad-slot names publishers put in the FILENAME. decibelmagazine.com uploads
    # its house ads to wp-content like any other image, so host and path say
    # nothing — "…-hero-superbanner.gif", "…-content-banner.jpg" do.
    # ⚠ Bare "banner" is deliberately NOT here. Sites name hero/header images
    # banner.jpg all the time — an existing og:image test caught exactly that
    # false positive. Only unambiguous ad-slot vocabulary qualifies; the
    # "…-content-banner.jpg" creative that motivated this is caught instead by its
    # 728x90 size, which is the stronger signal anyway.
    _AD_SLOT_NAME_RE = re.compile(
        r"superbanner|leaderboard|skyscraper|halfpage|billboard|"
        r"\bmpu\b|sponsored|advertisement|house[-_]?ad|ad[-_]?banner",
        re.IGNORECASE,
    )
    # IAB standard ad sizes. An image at exactly one of these is a slot fill, not
    # a photograph — 728x90 is the leaderboard decibelmagazine served mid-article.
    _AD_DIMENSIONS = frozenset(
        {
            (728, 90),
            (970, 250),
            (970, 90),
            (300, 250),
            (336, 280),
            (300, 600),
            (160, 600),
            (120, 600),
            (320, 50),
            (320, 100),
            (468, 60),
            (234, 60),
            (250, 250),
            (200, 200),
            (180, 150),
            (125, 125),
        }
    )

    @classmethod
    def is_ad_dimension(cls, width: object, height: object) -> bool:
        try:
            # width/height are deliberately `object` — callers pass whatever a
            # page's markup gave them (str, int, None, garbage), and int()'s
            # own TypeError/ValueError is exactly the validation this needs.
            return (int(width), int(height)) in cls._AD_DIMENSIONS  # ty: ignore[invalid-argument-type]
        except TypeError, ValueError:
            return False

    @classmethod
    def is_ad_url(cls, url: str) -> bool:
        """True for ad-server image URLs — never an article's own picture."""
        if not url:
            return False
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        host = (parsed.netloc or "").split("@")[-1].split(":")[0].lower()
        if host and (cls._AD_HOST_RE.match(host) or cls._AD_NETWORK_HOST_RE.search(host)):
            return True
        path = parsed.path or ""
        if cls._AD_PATH_RE.search(path):
            return True
        # Filename only, not the whole path: a site section called /sponsors/ is a
        # page about sponsors, while "…-superbanner.gif" is the creative itself.
        return bool(cls._AD_SLOT_NAME_RE.search(path.rsplit("/", 1)[-1]))

    _SOCIAL_ICON_STEM_RE = re.compile(
        r"^(?:(?:icon|social|share|follow|logo)[._-]*)?"
        r"(?:" + "|".join(re.escape(n) for n in _SOCIAL_ICON_NAMES) + r")"
        r"(?:[._-]*(?:icon|social|share|logo|round|circle|sq|small|\d{1,3}(?:x\d{1,3})?))?$",
        re.IGNORECASE,
    )
    _TRACKER_URL_PATTERNS = re.compile(
        # statcounter — c.statcounter.com tracking pixels carry alt="Web Analytics"
        # and ship as a 1x1 transparent GIF, which scales up to a grey thumbnail when
        # mistaken for a lead image on an image-less post.
        # addtoany/addthis/sharethis — social share-button widget sprites (e.g.
        # static.addtoany.com/buttons/share_save_171_16.png, alt="Share"); never article content.
        r"(?:scorecardresearch|doubleclick|googletagmanager|google-analytics|adservice|adsystem|pixel|beacon|analytics|statcounter|piwik|matomo|paypalobjects|paypal\.com|jetpack\.com/redirect|share[-_]image|addtoany|addthis|sharethis)",
        re.IGNORECASE,
    )
    # Emoji image sprites embedded inline in post bodies (WordPress wp-smiley served
    # from s.w.org, and IP.Board/twemoji from the twemoji CDN). They are meaningful
    # inline (and sized to ~1em by CSS at render) but must never be picked as a post's
    # lead image / thumbnail — they're decorative glyphs, not article content.
    _EMOJI_URL_PATTERNS = re.compile(
        r"(?:s\.w\.org/images/core/emoji/|/twemoji[/@]|gh/twitter/twemoji)",
        re.IGNORECASE,
    )
    # Advertisement images embedded in feed content / article bodies. Matched
    # against the URL path: an "ads" directory, or an "-ad"/"_ad" filename token
    # followed by a digit or separator (e.g. .../Software-Pro-Cert-ad1.png).
    # Boundaries avoid false positives in words like "uploads", "download", "lead".
    _AD_URL_PATTERNS = re.compile(
        r"(?:[-_/]ads?[-_./]|[-_]ad[0-9]|/advert|/fblast/)",
        re.IGNORECASE,
    )

    # A basename containing a UUID carries **no naming signal** in that span, so
    # every name-based heuristic can only misfire on it: `…-ad27-…` inside a
    # UUID is not an ad slot, and `[-_]ad[0-9]` above cannot tell it from
    # `Cert-ad1.png`. Two Tapas panels were rejected this way, and the wixmp
    # host-trust in _is_image_url_acceptable was added for exactly the same
    # class ("ad87 in a UUID") one host at a time. This generalizes it.
    # Anywhere in the basename, not just at the very start: Webtoons appends a
    # numeric id straight onto the last group with no separator
    # (`53e3fa05-ad49-…-782469d45a92` + `12398245534840153981.jpg`, UUID at the
    # start), but ArtStation prefixes the UUID with the artist's own slug
    # (`sean-raiko-tay-ddad9lc-2702fb07-6b57-4646-ad1e-200b5c886b11.jpg`, UUID
    # in the middle) — found live 2026-09-16, same "machine-generated segment"
    # reasoning as the start-anchored case, just not anchored to a position. A
    # name-based heuristic still applies to the human-written part around it;
    # only the ad-slot check reads the whole basename today, so that is the
    # only consumer this widens.
    _UUID_BASENAME_RE = re.compile(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        re.IGNORECASE,
    )
    # Advertisement images flagged by their alt/title text (e.g. SE Radio's
    # "banner ad that says ..."). Kept tight to avoid rejecting article images
    # that merely discuss advertising.
    _AD_ALT_PATTERNS = re.compile(
        r"(?:\bbanner ad\b|\bad banner\b|\badvertisement\b)",
        re.IGNORECASE,
    )
    # "profile" and "user" only count as an avatar hint at a real segment
    # boundary (/profile/, profile.jpg, profile_pic, -profile-, user123.png),
    # NOT embedded mid-word inside an unrelated slug — DeviantArt art filenames
    # like "collared_peccary_profile__enclosure__by_…-fullview.jpg" carry
    # "profile" as a title word (preceded by "_") and must not be mistaken for
    # a headshot. "user" needs the identical guard: an ArtStation piece titled
    # "greenhouserez" (the artist's own "Greenhouse" + "rez") lost its lead
    # image because "user" sits mid-word inside "…hous-erez" with no separator
    # at all — found live 2026-09-16, same false-positive class as "profile"
    # but the "user" alternative was never given the same boundary when it was
    # added.
    _AVATAR_HINT_PATTERNS = re.compile(
        r"(?:avatar|author(?:-image)?\b|byline|(?<![a-zA-Z0-9_])profile|headshot|(?<![a-zA-Z0-9_])user(?:-image|pic)?|gravatar)",
        re.IGNORECASE,
    )
    # "round" is a *shape* hint for a cropped avatar (avatar-round.png,
    # user_round.jpg) and is only meaningful in the FILENAME. It used to sit in
    # the pattern above, which is matched against the whole path — so any post
    # whose slug happened to end in the word round was rejected outright.
    # Standard Ebooks' "The Third Round" lost its cover that way: the image at
    # …/the-third-round/downloads/cover.jpg is a perfectly good 1400x2100 JPEG,
    # and "round" was matching in a *directory* segment that is a book title.
    # Same class of false positive the "profile" guard above already documents.
    _ROUND_AVATAR_FILENAME_RE = re.compile(r"(?<![a-zA-Z0-9])round(?![a-zA-Z0-9])", re.IGNORECASE)

    @classmethod
    def _looks_like_avatar_url(cls, url_or_path: str) -> bool:
        """Avatar heuristics for a URL/path, with the round-shape hint confined
        to the filename so a title slug cannot trip it."""
        if cls._AVATAR_HINT_PATTERNS.search(url_or_path or ""):
            return True
        filename = (url_or_path or "").split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        return bool(cls._ROUND_AVATAR_FILENAME_RE.search(filename))

    # Code-forge avatar URLs are a single user segment + .png on the forge host
    # (e.g. github.com/octocat.png, gitea.com/delvh.png) — profile pictures, not
    # article images. Repo/asset paths have more segments and don't match.
    _FORGE_AVATAR_HOSTS = frozenset(
        {
            "github.com",
            "www.github.com",
            "gitea.com",
            "gitlab.com",
            "codeberg.org",
        }
    )
    _FORGE_AVATAR_PATH_RE = re.compile(r"^/[^/]+\.png$", re.IGNORECASE)

    @classmethod
    def is_social_icon_url(cls, url: str) -> bool:
        """True when a URL's filename is a bare social/share icon name."""
        if not url:
            return False
        try:
            path = urlparse(url).path
        except ValueError:
            return False
        stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        return bool(stem) and bool(cls._SOCIAL_ICON_STEM_RE.match(stem))

    # Detects class attributes on surrounding HTML elements that mark author/bio/speaker sections.
    # Used by _extract_preferred_source_image_data to skip headshot images.
    _AUTHOR_CONTEXT_RE = re.compile(
        r'class=["\'][^"\']*(?:\bauthor\b|\bbio\b|\bbyline\b|\bspeaker\b|\bcontributor\b)',
        re.IGNORECASE,
    )
    # Detects site-chrome structural elements (header logo, branding, navigation,
    # and related/recent-post sidebars) that contain decorative images, not article content.
    _SITE_CHROME_CONTEXT_RE = re.compile(
        r'class=["\'][^"\']*(?:\bbranding\b|\bsite-logo\b|\bsite-header\b|\bsite-name\b|\bsubscribe-dropdown\b|\brelated-content\b|\brelated-posts\b|\brecent-posts\b|\bmobile-banner\b|\bcomic-navigation\b|\bnav-links\b'
        # Nav menus and dropdowns (e.g. krita.org's language-picker icon) and
        # CMS sidebar/footer widgets (e.g. Blogger's "Powered By Blogger" button).
        r"|\bnavbar\b|\bnav-item\b|\bnav-link\b|\bdropdown-toggle\b|\bwidget\b)"
        # An image inside a link to a support/social platform is that
        # platform's badge, not article content (meetingcpp.com's topbar wraps
        # meetup.png / patreon.png in such anchors) — matches the enclosing
        # <a href> in the preceding-context window.
        r'|href=["\']https?://(?:www\.)?(?:patreon\.com|meetup\.com|ko-fi\.com|paypal\.(?:com|me)|liberapay\.com|buymeacoffee\.com|github\.com/sponsors)[/"\']',
        re.IGNORECASE,
    )
    # Related/recent/more-posts containers whose thumbnails belong to OTHER posts.
    # The per-image site-chrome check only looks ~500 chars back, so images deep
    # in a long related list escape it; stripping the whole container is reliable.
    _RELATED_BLOCK_OPEN_RE = re.compile(
        r"<(div|section|aside|nav|ul|article)\b[^>]*"
        r'(?:\bclass=["\'][^"\']*'
        r"(?:related[-_]content|related[-_]posts|recent[-_]posts|more[-_]posts|"
        r"you[-_]might|you[-_]may|see[-_]also|read[-_]next|post[-_]nav|"
        # c-sharpcorner renders a "Recommended Videos" widget (class
        # "videos-section" wrapping a "videoList" <ul>) whose thumbnails are
        # OTHER articles' video stills. With no real og:image on the page these
        # would otherwise win the body scan and show a sibling post's image.
        r"videos?[-_]section|recommended[-_]?videos|"
        # WordPress "Megaphone" podcast theme (e.g. se-radio.net): the
        # recent/related-episode widget is `megaphone-items megaphone-posts`,
        # whose thumbnails belong to OTHER episodes. The article's own featured
        # image lives in `megaphone-section`, which does NOT match these tokens.
        r"megaphone[-_]posts|megaphone[-_]items|"
        # WordPress block-theme Query Loop (`wp-block-query`): a list of OTHER
        # posts (featured/recent/related grids) embedded on a single-post page,
        # each carrying a `wp-post-image` featured thumbnail. The article's own
        # featured image is rendered by `wp-block-post-featured-image` directly
        # under <article>, NOT inside a Query Loop, so stripping these is safe
        # and stops a sibling post's thumbnail from winning (e.g. karlkerschl.com).
        r'wp-block-query)[^"\']*["\']'
        # Shopify's "Online Store 2.0" section-id convention names the section
        # after its purpose (`shopify-section-template--<id>__blogs_row`).
        # gamersguildusa.com's article pages render a "Blog posts" recommendation
        # row this way with no matching class name to hook — every one of its
        # card thumbnails is another, unrelated post. Reported live: a cosplay
        # article's resolved lead image turned out to be a completely different
        # "Forks & Boards" post's card, shared by several other entries scraped
        # in the same run — they'd all picked up whichever post this row
        # happened to feature at scrape time, not their own image.
        r'|\bid=["\'][^"\']*shopify-section[^"\']*(?:blogs?[-_]?row|related[-_]?blogs?|recent[-_]?blogs?|blog[-_]?(?:list|grid|posts))[^"\']*["\']'
        # penny-arcade.com's "Feeling Nostalgic?" widget (`class="nostalgia"`,
        # wrapping `<a class="related-comic">`) shows a random OLD strip on
        # every page, comic and non-comic post alike. On a news/editorial post
        # with no comic panel of its own, `_extract_webcomic_panel_image`
        # correctly finds nothing and falls through to this generic scan --
        # which, with nothing else to look at, picked up whichever random
        # strip the widget happened to be showing. Reported live 2026-09-18 as
        # "thumb/img/post: none match" -- the image was real, just not this
        # article's.
        r'|\bclass=["\'][^"\']*nostalgia[^"\']*["\']'
        r")[^>]*>",
        re.IGNORECASE,
    )
    # Allow Blogger/Google CDN URLs where the extension is followed by a size
    # param like =s1600 rather than appearing at the end of the path.
    _IMAGE_PATH_SUFFIX_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif|bmp)(?:[=?#]|$)", re.IGNORECASE)
    # Finds CSS background-image: url(...) values in inline style attributes.
    _CSS_BG_IMAGE_RE = re.compile(
        r'\bstyle=["\'][^"\']*background(?:-image)?\s*:\s*url\(["\']?([^"\')\s]+)["\']?\)',
        re.IGNORECASE,
    )

    # Comic-specific image element identifiers.  When a feed is in webcomic mode
    # these IDs/classes receive a large score bonus so the main comic panel wins
    # over nav buttons, site chrome, and vote/promotion images.
    _WEBCOMIC_IMG_ID_RE = re.compile(
        r"^(?:strip|cc-comic|comic|comicimg|comic-image|comic_image|comicImage|woo-entry-image)$",
        re.IGNORECASE,
    )
    _WEBCOMIC_IMG_CLASS_RE = re.compile(
        # wp-post-image is WordPress's featured-image class — on a webcomic-strategy
        # feed the featured image IS the comic panel (e.g. claycomix), so recognize
        # it alongside the explicit comic-* classes.
        #
        # Hyphen *and* underscore: gunnerkrigg.com marks its panel
        # class="comic_image", which the hyphen-only pattern missed, so the site's
        # Archives banner won the scan and became the lead image for every strip.
        # The id pattern already accepted both spellings; these now agree.
        #
        # Bare `comic` too, for the same reason one step further: qwantz.com marks
        # its panel class="comic", the id pattern has always accepted a bare
        # "comic", and the class pattern did not — so the site's decorative
        # <img class="pteranodon"> (first in document order) won the scan and
        # became the lead image for all 44 strips.
        #
        # The bare alternative uses lookarounds rather than \b so it matches the
        # whole class token only: \b would also fire inside "comic-nav", handing
        # the panel bonus to navigation buttons. Hyphen/underscore spellings stay
        # with the explicit alternatives above.
        r"""
        \b(?:                                   # explicit multi-word spellings
            comic[-_]image | comic[-_]strip
          | comic[-_]img   | comicImg
          | webcomic       | wp-post-image
        )\b
        |
        (?<![-\w]) comic (?![-\w])             # a BARE `comic` class token only:
                                               # lookarounds, not \b, so this does
                                               # not fire inside `comic-nav` and
                                               # hand the panel bonus to buttons
        """,
        re.IGNORECASE | re.VERBOSE,
    )

    # The panel is very often marked on its CONTAINER rather than on the <img>.
    # pbfcomics.com wraps it in <div id="comic"> and gives the image itself only
    # class="lazyload"; mahonoir.com uses <div id="unspliced-comic">. Matching
    # only the img's own id/class means neither site's panel can ever be found,
    # and the scan settles for whatever chrome happens to carry a comic-ish
    # class instead — on PBF, the 79x30 "Home" nav button, because the theme
    # marks nav items with WordPress's wp-post-image featured-image class.
    #
    # Whole tokens from an explicit list, not a fuzzy `comic` substring: this
    # must not match `comic-nav` (the previous/next buttons), PBF's
    # `comic_categories-comic` post class, or `pbf-thumbnail-gallery`.
    #
    # mahonoir ships the same page twice inside one outer `<div id="comic">` —
    # `#spliced-comic` cut into single panels for phones, `#unspliced-comic`
    # whole — and the spliced copy comes FIRST. Excluding it from this list is
    # not enough, because the OUTER container matches and its first image is the
    # spliced one; the spliced container is dropped in _WEBCOMIC_CHROME_OPEN_RE
    # instead, so what remains inside `#comic` is the whole page.
    _WEBCOMIC_CONTAINER_OPEN_RE = re.compile(
        r'<(div|section|article|figure)\b[^>]*\b(?:id|class)=["\'][^"\']*'
        r"(?<![-\w])(?:"
        r"comic|comic[-_]area|comic[-_]body|comic[-_]wrap(?:per)?|"
        r"comic[-_]page|comic[-_]panel|comicpane|unspliced[-_]comic"
        r")(?![-\w])"
        r'[^"\']*["\'][^>]*>',
        re.IGNORECASE,
    )
    # Chrome containers that must never supply a webcomic panel. Applied only on
    # the webcomic path, so the blast radius is feeds already marked webcomic.
    # `wp-post-image` is WordPress's featured-image class and was added to the
    # img-level pattern for claycomix — but claycomix also renders a
    # `pf-summary-widget` sidebar holding ANOTHER post's featured image, and
    # PBF's nav items carry it too. The class alone is not evidence; where it
    # sits is.
    _WEBCOMIC_CHROME_OPEN_RE = re.compile(
        r'<(nav|header|footer|aside|ul|div|li)\b[^>]*\b(?:id|class)=["\'][^"\']*'
        r"(?:menu[-_]item|top[-_]menu|site[-_]header|site[-_]footer|"
        r"widget|sidebar|thumbnail[-_]gallery|pf[-_]summary)"
        r'[^"\']*["\'][^>]*>'
        # …plus the phone-only duplicate rendering of a page that is also
        # published whole (mahonoir's `#spliced-comic` beside `#unspliced-comic`).
        # The lookbehind is what keeps `unspliced-comic` out of this: there,
        # `spliced` is preceded by a word character and so does not match.
        r'|<(div|section)\b[^>]*\b(?:id|class)=["\'][^"\']*'
        r"(?<![-\w])spliced[-_]comic(?![-\w])"
        r'[^"\']*["\'][^>]*>',
        re.IGNORECASE,
    )

    # ComicControl CMS (atomic-robo.com, everblue-comic.com, many others) ships a
    # small /comicsthumbs/<file> image in its RSS enclosure while the full-resolution
    # panel lives at /comics/<same-file> on the page (id="cc-comic"). The thumb and
    # full image share a filename, so we can promote the URL directly — no extra
    # source fetch needed to get the readable comic.
    _COMICCONTROL_THUMB_RE = re.compile(r"(?<=/)comicsthumbs(?=/)", re.IGNORECASE)

    _LEAD_IMAGE_MIN_WIDTH = 200
    _LEAD_IMAGE_MIN_HEIGHT = 100
    # An image whose NAME says placeholder is admitted only at hero scale — well
    # clear of the floor above, because the canonical placeholder (WordPress's
    # 200x200 blank.jpg) sits exactly on it. Full Circle Magazine's real podcast
    # cover art, named covers/podcasts/fallback.webp, is declared 640x360.
    _PLACEHOLDER_OVERRIDE_MIN_WIDTH = 400
    _PLACEHOLDER_OVERRIDE_MIN_HEIGHT = 200
    _NEGATIVE_RETRY_SECONDS = 4 * 60 * 60

    # Per-feed injected-block stripping: maps a host substring to a tuple of
    # CSS class markers.  Divs whose class attribute contains ALL markers are
    # removed before image extraction so sidebar/promo thumbnails don't win.
    #
    # pcgamer.com / guitarplayer.com: Future plc's shared CMS appends a
    # <div class="product"><figure class="van-image-figure">...</figure></a>
    # <p>2026 games: All the upcoming games<br/>Best PC games: ...</p></div>
    # "related roundup" widget to most articles — found live 2026-09-01 on a
    # pcgamer.com post whose feed content had exactly ONE <img> total, and it
    # was this widget's 654x661 thumbnail (uncaptioned, near-square), so it
    # won the lead-image pick by default; the real 2345x1319 article photo
    # never made it into the feed at all. Confirmed at scale before adding
    # this: 366/671 pcgamer.com entries and 7/100 guitarplayer.com entries
    # carry the exact class="product" wrapper. Deliberately narrower than
    # "van-image-figure" alone, which Future's CMS also uses for genuine
    # inline content figures (a real, captioned "(Image credit: Future)"
    # guitar-tab image was found using van-image-figure with no product
    # wrapper) — stripping on that alone would eat real article images too.
    _FEED_STRIP_RULES: dict[str, tuple[str, ...]] = {
        "mynorthwest.com": ("related", "alignright"),
        "pcgamer.com": ("product",),
        "guitarplayer.com": ("product",),
    }

    _FEED_STRIP_DIV_RE = re.compile(r"<(/?)div\b[^>]*>", re.IGNORECASE)
    _POSITIVE_REVALIDATE_SECONDS = 12 * 60 * 60
    _POSITIVE_REVALIDATE_PER_FEED_LIMIT = 12

    @staticmethod
    def _age_scaled_retry_seconds(entry: object, base_seconds: float, now: float) -> float:
        """Back a retry interval off as the post ages.

        A post that is still unread, starred or tagged months later is not going to grow an
        og:image it lacked last week, yet it was re-scraped every 4h (or 12h with an image) forever,
        which is most of the page traffic a restart or refresh produces. Fresh posts keep the base
        interval; the old tail is retried a few times a month, not a few times a day."""
        published = getattr(entry, "published", None) or getattr(entry, "updated", None)
        if published is None:
            return base_seconds
        try:
            stamp = (published if published.tzinfo else published.replace(tzinfo=timezone.utc)).timestamp()
        except AttributeError, ValueError, OverflowError, OSError:
            return base_seconds
        age_days = (now - stamp) / 86400
        if age_days >= 60:
            return base_seconds * 6
        if age_days >= 7:
            return base_seconds * 2
        return base_seconds

    # Re-detect feed strategy weekly (or when still 'unknown')
    _STRATEGY_REDETECT_AFTER_SECONDS = 7 * 24 * 3600
    # Refresh-contention investigation (Plan.md Tier 1): flush the per-feed
    # backfill's batched meta-DB writes every N entries rather than only once at
    # the end, bounding both memory and how much a crash mid-feed could lose.
    _LEAD_IMAGE_WRITE_BATCH_SIZE = 25

    def __init__(
        self,
        *,
        get_meta_connection: Callable[[], sqlite3.Connection],
        get_reader: Callable[[], Any],
        user_agent: str,
        extract_video_id: Callable[[str], str | None],
        cache: dict[tuple[str, str], str | None] | None = None,
        fetched_at_cache: dict[tuple[str, str], float] | None = None,
        plugins: tuple[LeadImagePlugin, ...] | None = None,
        page_fetcher: page_fetch.PageFetcher | None = None,
    ) -> None:
        self._get_meta_connection = get_meta_connection
        self._get_reader = get_reader
        self._user_agent = user_agent
        self._extract_video_id = extract_video_id
        # Defaults to a null-backend fetcher (proxy/FlareSolverr never
        # configured) so a caller that doesn't wire one up in gets the exact
        # honest->browser behavior this always had — main.py passes a real,
        # tenancy-aware one shared with the saved-article re-fetch path (see
        # services/page_fetch.py and Plan.md).
        self._page_fetcher = (
            page_fetcher
            if page_fetcher is not None
            else page_fetch.PageFetcher(
                backends=lambda: page_fetch.FetchBackends(mode="off", proxy_url="", flaresolverr_url=""),
                honest_user_agent=user_agent,
            )
        )
        self._cache = cache if cache is not None else {}
        self._fetched_at_cache = fetched_at_cache if fetched_at_cache is not None else {}
        self._alt_cache: dict[tuple[str, str], str | None] = {}
        self._title_cache: dict[tuple[str, str], str | None] = {}
        # Optional fn(feed_url, entry_id, page_html, entry_link) invoked by the
        # background source-HTML fetch — lets main persist article-page tags
        # (feed_tags) the moment the page arrives instead of waiting for a re-open.
        self._page_tag_sink: Callable[[str, str, str, str], None] | None = None
        # Optional fn(feed_url, entry_id, image_url) invoked whenever a lead
        # image is stored — lets main pin thumbnail-sized bytes for a signed
        # CDN URL (DeviantArt wixmp, etc.) while the signature is still fresh,
        # so the list thumbnail survives token expiry instead of only the
        # article view (see docs/architecture/images.md).
        self._thumb_pin_sink: Callable[[str, str, str], None] | None = None
        self._entry_crop_cache: dict[tuple[str, str], str] = {}
        self._webcomic_feeds: set[str] | None = None
        self._plugins = plugins if plugins is not None else DEFAULT_LEAD_IMAGE_PLUGINS
        # Single background writer for request-path lead-image persistence. A
        # shared worker (vs a thread per write) bounds thread count under load,
        # and serializing the writes through one consumer suits SQLite's
        # single-writer model — they never contend with each other, only with the
        # backfill. Started lazily on first enqueue.
        self._write_queue: queue.Queue[tuple[str, Callable[[], None]]] = queue.Queue()
        self._write_worker_started = False
        self._write_worker_lock = threading.Lock()
        # Semaphore ensures at most one chunk-backfill thread runs at a time;
        # subsequent chunk requests skip rather than pile up.
        self._chunk_backfill_sem = threading.Semaphore(1)
        # Tracks (feed_url, entry_id) pairs for which a background source-page
        # fetch is already in flight, so opening the same entry twice quickly
        # doesn't spawn duplicate fetches.
        self._source_fetch_in_progress: set[tuple[str, str]] = set()
        # Events signalled when a queue_source_fetch completes; used to let the
        # first-open entry render wait briefly for image + alt/title to be ready.
        self._source_fetch_events: dict[tuple[str, str], threading.Event] = {}
        # In-memory set of feed URLs whose cache should be bypassed (debug only).
        self._debug_bypass_feeds: set[str] = set()
        # Feeds manually locked to strategy='none' — no lead image for any entry.
        # Loaded from DB on first access; updated when store_feed_strategy is called.
        self._none_strategy_feeds: set[str] | None = None
        # Small bounded cache of recently-fetched source HTML (entry_link → (final_url, html)).
        # Avoids a second HTTP request when extracting img alt text after lead image resolution.
        self._source_html_cache: OrderedDict[str, tuple[str, str]] = OrderedDict()
        # entry_link -> {(feed_url, entry_id)} awaiting the in-flight source-page fetch, for the page-tag sink.
        self._tag_targets: dict[str, set[tuple[str, str]]] = {}
        self._SOURCE_HTML_CACHE_MAX = 8
        # Events signalled when queue_source_html_fetch completes; lets the first-open entry
        # render wait briefly for caption text rather than deferring to the next open.
        self._source_html_fetch_events: dict[str, threading.Event] = {}

    # ------------------------------------------------------------------
    # Feed lead-image strategy helpers
    # ------------------------------------------------------------------

    def _strip_feed_injected_blocks(self, html: str, feed_url: str) -> str:
        """Strip known injected promo/sidebar div blocks for specific feeds."""
        for host_marker, class_markers in self._FEED_STRIP_RULES.items():
            if host_marker not in feed_url:
                continue
            if not all(m in html for m in class_markers):
                continue
            open_re = re.compile(
                r'<div\b[^>]+class=["\'][^"\']*' + r'[^"\']*'.join(re.escape(m) for m in class_markers) + r'[^"\']*["\'][^>]*>',
                re.IGNORECASE,
            )
            result: list[str] = []
            pos = 0
            for match in open_re.finditer(html):
                start = match.start()
                if start < pos:
                    continue
                result.append(html[pos:start])
                depth = 0
                end = start
                for dm in self._FEED_STRIP_DIV_RE.finditer(html, start):
                    if dm.group(1):
                        depth -= 1
                        if depth == 0:
                            end = dm.end()
                            break
                    else:
                        depth += 1
                pos = end if end > start else match.end()
            result.append(html[pos:])
            html = "".join(result)
        return html

    # Hosts a social/share icon links to. This is the SPELLING-INDEPENDENT signal:
    # accu.org's row of icons is /img/bsky.png, /img/mastadon.png (their typo),
    # /img/facebook.png … and a filename list will always be one misspelling
    # behind. What every one of them has in common is an enclosing <a> pointing at
    # the network itself.
    _SOCIAL_LINK_HOST_RE = re.compile(
        r"(?:^|\.)(?:"
        r"bsky\.app|twitter\.com|x\.com|facebook\.com|fb\.com|instagram\.com|"
        r"linkedin\.com|youtube\.com|youtu\.be|github\.com|gitlab\.com|"
        r"reddit\.com|tumblr\.com|pinterest\.[a-z.]+|t\.me|telegram\.me|"
        r"whatsapp\.com|discord\.(?:com|gg)|threads\.net|tiktok\.com|"
        r"flickr\.com|vimeo\.com|twitch\.tv|patreon\.com|ko-fi\.com|"
        r"substack\.com|snapchat\.com|bandcamp\.com|soundcloud\.com"
        r")$",
        re.IGNORECASE,
    )
    # Mastodon has no single host, so it is matched by shape instead: any host
    # containing "mastodon", or a fediverse profile path (/@handle).
    _FEDIVERSE_PATH_RE = re.compile(r"^/@[^/]+/?$")
    # <a …>…<img …></a>, bounded so a stray unclosed anchor cannot make this scan
    # the rest of the document.
    _ANCHOR_WITH_IMG_RE = re.compile(
        r"<a\b[^>]*\bhref\s*=\s*[\"\']([^\"\']+)[\"\'][^>]*>.{0,400}?</a>",
        re.IGNORECASE | re.DOTALL,
    )

    @classmethod
    def is_social_link_href(cls, href: str) -> bool:
        """True when a link points at a social network rather than at content."""
        if not href:
            return False
        try:
            parsed = urlparse(href)
        except ValueError:
            return False
        host = (parsed.netloc or "").split("@")[-1].split(":")[0].lower()
        if not host:
            return False
        if cls._SOCIAL_LINK_HOST_RE.search(host):
            return True
        if "mastodon" in host:
            return True
        return bool(cls._FEDIVERSE_PATH_RE.match(parsed.path or ""))

    def _strip_social_link_images(self, html: str) -> str:
        """Drop <a href="<social host>">…<img></a> blocks before scoring.

        Same tactic as _strip_related_post_blocks: remove the chrome rather than
        try to recognize it one filename at a time. On an image-less post the
        site's share row is otherwise the best-scoring picture on the page —
        accu.org showed its Bluesky icon, and once that was rejected by name it
        showed the misspelled Mastodon one instead.
        """
        if not html or "<a" not in html.lower():
            return html

        def _drop(m: re.Match[str]) -> str:
            block = m.group(0)
            if "<img" not in block.lower():
                return block
            href = m.group(1)
            if not self.is_social_link_href(href):
                return block
            # ⚠ A social link is NOT enough on its own. A Tumblr-hosted webcomic
            # wraps its comic in a link to its own Tumblr post, so host-only
            # matching deleted the comic (theycantalk.com, and every Tumblr
            # webcomic like it).
            #
            # The discriminator: a share ICON is hosted by the SITE and links OUT
            # to the network, while a platform's own media is hosted BY that
            # platform and links to it. So keep the image when it lives on the
            # same service the link points at.
            src_m = re.search(r"<img\b[^>]*\bsrc\s*=\s*[\"\']([^\"\']+)", block, re.IGNORECASE)
            if src_m and self._same_service(src_m.group(1), href):
                return block
            return ""

        return self._ANCHOR_WITH_IMG_RE.sub(_drop, html)

    @staticmethod
    def _registrable_suffix(url: str) -> str:
        """The last two labels of a URL's host — a cheap "same service" key.

        Good enough for this comparison: 64.media.tumblr.com and
        theycantalk.tumblr.com both reduce to tumblr.com, while accu.org does not.
        """
        try:
            host = (urlparse(url).netloc or "").split("@")[-1].split(":")[0].lower()
        except ValueError:
            return ""
        labels = [p for p in host.split(".") if p]
        return ".".join(labels[-2:]) if len(labels) >= 2 else host

    # Services whose media lives on a different domain from the site. Without
    # these, a YouTube poster image (i.ytimg.com) linking to youtube.com reads as
    # "site icon linking out" and would be stripped.
    _SERVICE_CDN_ALIASES = {
        "ytimg.com": "youtube.com",
        "youtu.be": "youtube.com",
        "fbcdn.net": "facebook.com",
        "cdninstagram.com": "instagram.com",
        "twimg.com": "twitter.com",
        "redd.it": "reddit.com",
        "redditmedia.com": "reddit.com",
        "redditstatic.com": "reddit.com",
        "staticflickr.com": "flickr.com",
        "vimeocdn.com": "vimeo.com",
        "jtvnw.net": "twitch.tv",
        "bsky.network": "bsky.app",
        "sndcdn.com": "soundcloud.com",
        "bcbits.com": "bandcamp.com",
    }

    @classmethod
    def _service_key(cls, url: str) -> str:
        suffix = cls._registrable_suffix(url)
        return cls._SERVICE_CDN_ALIASES.get(suffix, suffix)

    @classmethod
    def _same_service(cls, image_url: str, link_url: str) -> bool:
        """Is the image hosted by the very service the link points at?

        The discriminator between a share icon and a platform's own media: an icon
        is hosted by the SITE and links OUT, while platform media is hosted BY the
        platform. Aliases cover services that serve media from a separate domain.
        """
        a = cls._service_key(image_url)
        b = cls._service_key(link_url)
        return bool(a) and a == b

    @staticmethod
    def _balanced_container_end(html: str, start: int, tag_name: str) -> int:
        # tag_name comes from _tag_name_of(match) rather than a capture group:
        # these patterns are alternations, so which group holds the tag depends
        # on which branch fired, and a wrong group index fails silently by
        # stripping nothing.
        """Index just past the closing tag of the element opening at *start*.

        Returns *start* when the element never closes, so callers can tell the
        walk failed rather than silently swallowing the rest of the document.
        """
        tag_re = re.compile(r"<(/?)" + tag_name + r"\b[^>]*>", re.IGNORECASE)
        depth = 0
        for dm in tag_re.finditer(html, start):
            if dm.group(1):
                depth -= 1
                if depth == 0:
                    return dm.end()
            else:
                depth += 1
        return start

    def _strip_balanced_containers(self, html: str, open_re: re.Pattern) -> str:
        """Remove every balanced element whose opening tag matches *open_re*."""
        result: list[str] = []
        pos = 0
        for match in open_re.finditer(html):
            start = match.start()
            if start < pos:
                continue
            result.append(html[pos:start])
            end = self._balanced_container_end(html, start, _tag_name_of(match.group(0)))
            pos = end if end > start else match.end()
        result.append(html[pos:])
        return "".join(result)

    def _iter_balanced_containers(self, html: str, open_re: re.Pattern):
        """Yield the inner HTML of each balanced element matching *open_re*."""
        pos = 0
        for match in open_re.finditer(html):
            start = match.start()
            if start < pos:
                continue
            end = self._balanced_container_end(html, start, _tag_name_of(match.group(0)))
            if end > start:
                yield html[match.end() : end]
                pos = end

    def _strip_related_post_blocks(self, html: str) -> str:
        """Remove related/recent/more-posts containers from source-page HTML.

        Static-site blogs (Hugo, etc.) often render a "related content" list of
        OTHER posts' thumbnails. With no og:image on the page, lead-image scoring
        would otherwise pick one of those, showing a different post's image. We
        drop the whole balanced container so only the article's own images score.
        """
        return self._strip_balanced_containers(html, self._RELATED_BLOCK_OPEN_RE)

    def _is_feed_none_strategy(self, feed_url: str) -> bool:
        """Return True if this feed is manually locked to strategy='none' (no lead images)."""
        if self._none_strategy_feeds is None:
            try:
                with self._get_meta_connection() as conn:
                    rows = conn.execute("SELECT feed_url FROM feed_lead_image_strategy WHERE strategy = 'none' AND manual = 1").fetchall()
                self._none_strategy_feeds = {str(r["feed_url"]) for r in rows}
            except Exception:
                self._none_strategy_feeds = set()
        return feed_url in self._none_strategy_feeds

    def _is_feed_webcomic(self, feed_url: str) -> bool:
        """Return True if this feed has strategy='webcomic' (auto or manual)."""
        if self._webcomic_feeds is None:
            try:
                with self._get_meta_connection() as conn:
                    rows = conn.execute("SELECT feed_url FROM feed_lead_image_strategy WHERE strategy = 'webcomic'").fetchall()
                self._webcomic_feeds = {str(r["feed_url"]) for r in rows}
            except Exception:
                self._webcomic_feeds = set()
        return feed_url in self._webcomic_feeds

    def get_feed_strategy(self, feed_url: str) -> tuple[str, float, bool]:
        """Return (strategy, detected_at, manual) from DB, or ('unknown', 0.0, False)."""
        try:
            with self._get_meta_connection() as conn:
                row = conn.execute(
                    "SELECT strategy, detected_at, manual FROM feed_lead_image_strategy WHERE feed_url = ?",
                    (feed_url,),
                ).fetchone()
            if row:
                return str(row["strategy"]), float(row["detected_at"]), bool(row["manual"])
        except Exception:
            pass
        return "unknown", 0.0, False

    def store_feed_strategy(self, feed_url: str, strategy: str, *, manual: bool = False) -> None:
        """Persist a lead-image strategy for a feed.

        manual=True locks the strategy so auto-detection never overwrites it.
        """
        try:
            with self._get_meta_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO feed_lead_image_strategy (feed_url, strategy, detected_at, manual)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(feed_url) DO UPDATE SET
                        strategy = excluded.strategy,
                        detected_at = excluded.detected_at,
                        manual = excluded.manual
                    """,
                    (feed_url, strategy, time.time(), int(manual)),
                )
        except Exception:
            pass
        # Keep in-memory none-strategy and webcomic-strategy sets in sync.
        if self._none_strategy_feeds is not None:
            if strategy == "none" and manual:
                self._none_strategy_feeds.add(feed_url)
            else:
                self._none_strategy_feeds.discard(feed_url)
        if self._webcomic_feeds is not None:
            if strategy == "webcomic":
                self._webcomic_feeds.add(feed_url)
            else:
                self._webcomic_feeds.discard(feed_url)

    def warm_cache_from_db(self) -> None:
        """Load stored lead-image records into in-memory caches."""
        try:
            with self._get_meta_connection() as conn:
                rows = conn.execute("SELECT * FROM entry_lead_images").fetchall()
            for row in rows:
                url = row["image_url"]
                key = (str(row["feed_url"]), str(row["entry_id"]))
                if url and not self._is_image_url_acceptable(str(url), None, None, allow_extensionless=True, skip_logo_patterns=True):
                    try:
                        with self._get_meta_connection() as conn:
                            conn.execute(
                                "DELETE FROM entry_lead_images WHERE feed_url = ? AND entry_id = ?",
                                key,
                            )
                    except Exception:
                        pass
                    continue
                self._cache[key] = url
                alt = row["image_alt"]
                if alt is not None:
                    self._alt_cache[key] = str(alt)
                title = row["image_title"] if "image_title" in row.keys() else None
                if title is not None:
                    self._title_cache[key] = str(title)
                ec = row["thumb_crop"] if "thumb_crop" in row.keys() else None
                if ec:
                    self._entry_crop_cache[key] = str(ec)
                try:
                    self._fetched_at_cache[key] = float(row["fetched_at"])
                except Exception:
                    self._fetched_at_cache[key] = 0.0
        except Exception:
            pass

    def get_entry_image_alt(self, feed_url: str, entry_id: str) -> str | None:
        """Return the persisted raw alt-attribute text for an entry's lead image, or None."""
        return self._alt_cache.get((feed_url, entry_id))

    def get_entry_image_title(self, feed_url: str, entry_id: str) -> str | None:
        """Return the persisted raw title-attribute text for an entry's lead image, or None."""
        return self._title_cache.get((feed_url, entry_id))

    def get_entry_thumb_crop(self, feed_url: str, entry_id: str) -> str | None:
        """Return the per-entry thumbnail crop override, or None to use the feed default."""
        return self._entry_crop_cache.get((feed_url, entry_id))

    def store_entry_thumb_crop(self, feed_url: str, entry_id: str, crop: str | None) -> None:
        """Persist (or clear) a per-entry thumbnail crop override."""
        key = (feed_url, entry_id)
        if crop:
            self._entry_crop_cache[key] = crop
        else:
            self._entry_crop_cache.pop(key, None)
        try:
            with self._get_meta_connection() as conn:
                conn.execute(
                    "UPDATE entry_lead_images SET thumb_crop = ? WHERE feed_url = ? AND entry_id = ?",
                    (crop or None, feed_url, entry_id),
                )
        except Exception:
            pass

    def _title_is_feed_boilerplate(self, feed_url: str, entry_id: str, title_text: str) -> bool:
        """Is this caption the site's tagline rather than this post's own text?

        Webcomic caption extraction falls back to ``og:description`` so hover-text
        punchlines still surface. Plenty of sites put a fixed blurb there instead.
        `_extract_webcomic_alt_text` already rejects one that merely repeats
        ``og:site_name`` — pbfcomics — but Penny Arcade ships no ``og:site_name``
        at all and the same sentence on every strip:

            "Videogaming-related online strip by Mike Krahulik and Jerry Holkins.
             Includes news and commentary."

        There is nothing in one page that marks that as boilerplate. What marks
        it is that it does not vary: a punchline belongs to its strip, a tagline
        belongs to the site. So the test is across the feed, not within the page —
        if another entry already carries this exact caption, neither of them is a
        caption.

        Self-healing on purpose. The first entry cannot know, so it stores the
        text; the second one recognises the repeat and the caller clears the whole
        feed. Worst case is a missing caption on one post rather than a wrong one
        on every post.
        """
        try:
            with self._get_meta_connection() as conn:
                row = conn.execute(
                    "SELECT 1 FROM entry_lead_images WHERE feed_url = ? AND entry_id != ? AND image_title = ? LIMIT 1",
                    (feed_url, entry_id, title_text),
                ).fetchone()
            return row is not None
        except Exception:
            return False

    def _clear_feed_boilerplate_title(self, feed_url: str, title_text: str) -> None:
        """Drop a caption from every entry of a feed once it is known boilerplate."""
        try:
            with self._get_meta_connection() as conn:
                conn.execute(
                    "UPDATE entry_lead_images SET image_title = NULL WHERE feed_url = ? AND image_title = ?",
                    (feed_url, title_text),
                )
        except Exception:
            return
        for key in list(self._title_cache):
            if key[0] == feed_url and self._title_cache.get(key) == title_text:
                self._title_cache[key] = None

    def store_entry_image_alt(
        self,
        feed_url: str,
        entry_id: str,
        alt_text: str | None,
        title_text: str | None = None,
        *,
        batch: list[tuple[str, str, str | None, str | None, float]] | None = None,
    ) -> None:
        """Persist alt and title text for an entry's lead image to DB and in-memory cache.

        `batch`, when given, defers only the final per-entry UPSERT (same convention
        as `store_entry_lead_image`'s `batch` param) -- the boilerplate-title
        read/clear above stays synchronous since it touches other entries' rows and
        is rare, not the per-entry volume driver.
        """
        if title_text and self._title_is_feed_boilerplate(feed_url, entry_id, title_text):
            self._clear_feed_boilerplate_title(feed_url, title_text)
            title_text = None
        key = (feed_url, entry_id)
        self._alt_cache[key] = alt_text
        self._title_cache[key] = title_text
        if batch is not None:
            batch.append((feed_url, entry_id, alt_text, title_text, time.time()))
            return
        try:
            with self._get_meta_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO entry_lead_images (feed_url, entry_id, image_url, image_alt, image_title, fetched_at)
                    VALUES (?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(feed_url, entry_id) DO UPDATE SET
                        image_alt = excluded.image_alt,
                        image_title = excluded.image_title
                    """,
                    (feed_url, entry_id, alt_text, title_text, time.time()),
                )
        except Exception:
            pass

    def _flush_pending_image_alts(self, batch: list[tuple[str, str, str | None, str | None, float]]) -> None:
        """Commit a batch of deferred `store_entry_image_alt` rows in one transaction."""
        if not batch:
            return
        try:
            with self._get_meta_connection() as conn:
                conn.executemany(
                    """
                    INSERT INTO entry_lead_images (feed_url, entry_id, image_url, image_alt, image_title, fetched_at)
                    VALUES (?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(feed_url, entry_id) DO UPDATE SET
                        image_alt = excluded.image_alt,
                        image_title = excluded.image_title
                    """,
                    batch,
                )
        except Exception:
            pass
        finally:
            batch.clear()

    def get_cached_lead_image_url(self, feed_url: str, entry_id: str) -> str | None:
        """Return the resolved lead-image URL for an entry (in-memory, DB read-through).

        Unlike get_cached_entry_thumbnail this needs no entry_link and applies no
        YouTube/bypass/promotion logic — it's the raw stored URL, used by callers
        that already know the entry is a webcomic panel (e.g. promoting the inline
        ComicControl thumbnail to the full-resolution panel)."""
        key = (feed_url, entry_id)
        if key in self._cache:
            return self._cache[key]
        return self._load_cached_url_from_db(feed_url, entry_id)

    def _load_cached_url_from_db(self, feed_url: str, entry_id: str) -> str | None:
        """Read one stored lead-image URL from the DB and warm the in-memory cache.

        Caches the result (including an explicit "no row found" miss) so repeat
        lookups stay in memory. A DB *error* is NOT cached: caching None on a
        transient failure would turn it into a permanent negative entry for the
        life of the process, hiding a valid stored image until restart.
        """
        try:
            with self._get_meta_connection() as conn:
                row = conn.execute(
                    "SELECT image_url FROM entry_lead_images WHERE feed_url = ? AND entry_id = ?",
                    (feed_url, entry_id),
                ).fetchone()
        except Exception:
            return None
        url = row["image_url"] if row else None
        self._cache[(feed_url, entry_id)] = url
        return url

    def store_entry_lead_image(
        self,
        feed_url: str,
        entry_id: str,
        image_url: str | None,
        *,
        batch: list[tuple[str, str, str | None, float]] | None = None,
    ) -> None:
        """Persist a discovered (or absent) lead image to DB and in-memory cache.

        `batch`, when given, defers the meta-DB write: the row is appended
        instead of committed immediately, and the caller is responsible for
        flushing it via `_flush_pending_lead_images`. Used by the per-feed
        backfill loop, which processes many entries in a row and would
        otherwise take the meta connection's writer lock once per entry (see
        Plan.md Tier 1's refresh-contention item). Cache and thumb-pin
        behavior are unaffected either way.
        """
        fetched_at = time.time()
        self._cache[(feed_url, entry_id)] = image_url
        self._fetched_at_cache[(feed_url, entry_id)] = fetched_at
        if batch is not None:
            batch.append((feed_url, entry_id, image_url, fetched_at))
        else:
            try:
                with self._get_meta_connection() as conn:
                    conn.execute(
                        """
                        INSERT INTO entry_lead_images (feed_url, entry_id, image_url, fetched_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(feed_url, entry_id) DO UPDATE SET
                            image_url = excluded.image_url,
                            fetched_at = excluded.fetched_at
                        """,
                        (feed_url, entry_id, image_url, fetched_at),
                    )
            except Exception:
                pass
        if image_url and self._thumb_pin_sink is not None:
            try:
                self._thumb_pin_sink(feed_url, entry_id, image_url)
            except Exception:
                LOGGER.warning("thumb-pin sink failed for %s/%s", feed_url, entry_id, exc_info=True)

    def _flush_pending_lead_images(self, batch: list[tuple[str, str, str | None, float]]) -> None:
        """Commit a batch of deferred `store_entry_lead_image` rows in one transaction."""
        if not batch:
            return
        try:
            with self._get_meta_connection() as conn:
                conn.executemany(
                    """
                    INSERT INTO entry_lead_images (feed_url, entry_id, image_url, fetched_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(feed_url, entry_id) DO UPDATE SET
                        image_url = excluded.image_url,
                        fetched_at = excluded.fetched_at
                    """,
                    batch,
                )
        except Exception:
            pass
        finally:
            batch.clear()

    def _write_worker_loop(self) -> None:
        """Drain queued request-path writes, each under its captured tenancy."""
        while True:
            uid, fn = self._write_queue.get()
            try:
                with tenancy.user_context(uid):
                    fn()
            except Exception:  # noqa: BLE001 — background write; log and keep draining
                LOGGER.debug("lead-image background write failed", exc_info=True)
            finally:
                self._write_queue.task_done()

    def _enqueue_write(self, uid: str, fn: Callable[[], None]) -> None:
        """Hand a persistence callable to the single background writer, starting
        it lazily on first use."""
        if not self._write_worker_started:
            with self._write_worker_lock:
                if not self._write_worker_started:
                    threading.Thread(
                        target=self._write_worker_loop,
                        name="leadimage-writer",
                        daemon=True,
                    ).start()
                    self._write_worker_started = True
        self._write_queue.put((uid, fn))

    def persist_lead_image_async(self, feed_url: str, entry_id: str, image_url: str | None) -> None:
        """Request-path lead-image persistence that never blocks the response.

        The article-open path calls this instead of store_entry_lead_image. It
        refreshes the in-memory cache synchronously, then — only when the value
        actually changed — hands the meta-DB write to the shared background writer
        (tenancy re-bound). Re-opening an already-resolved entry skips the write
        entirely. This keeps the request thread off the single-writer meta-DB lock
        that the background lead-image backfill holds; otherwise opens waited up to
        the meta busy_timeout (10s) whenever a backfill write was in flight.
        """
        key = (feed_url, entry_id)
        unchanged = key in self._cache and self._cache[key] == image_url
        self._cache[key] = image_url
        self._fetched_at_cache[key] = time.time()
        if unchanged:
            return
        uid = tenancy.current_user_id()
        self._enqueue_write(uid, lambda: self.store_entry_lead_image(feed_url, entry_id, image_url))

    def persist_image_alt_async(self, feed_url: str, entry_id: str, alt_text: str | None, title_text: str | None = None) -> None:
        """Async + skip-if-unchanged counterpart of store_entry_image_alt for the
        request path (same rationale as persist_lead_image_async)."""
        key = (feed_url, entry_id)
        unchanged = key in self._alt_cache and self._alt_cache[key] == alt_text and self._title_cache.get(key) == title_text
        self._alt_cache[key] = alt_text
        self._title_cache[key] = title_text
        if unchanged:
            return
        uid = tenancy.current_user_id()
        self._enqueue_write(uid, lambda: self.store_entry_image_alt(feed_url, entry_id, alt_text, title_text=title_text))

    def rename_feed_url_in_cache(self, old_url: str, new_url: str) -> None:
        """Re-key all in-memory cache entries from old_url to new_url after a feed URL change."""
        for cache in (self._cache, self._alt_cache, self._title_cache, self._fetched_at_cache):
            old_keys = [k for k in cache if k[0] == old_url]
            for k in old_keys:
                cache[(new_url, k[1])] = cache.pop(k)  # type: ignore[index,assignment]  # ty: ignore[invalid-assignment]
        if old_url in self._debug_bypass_feeds:
            self._debug_bypass_feeds.discard(old_url)
            self._debug_bypass_feeds.add(new_url)

    def toggle_feed_bypass(self, feed_url: str) -> bool:
        """Toggle debug cache bypass for a feed. Returns the new bypass state."""
        if feed_url in self._debug_bypass_feeds:
            self._debug_bypass_feeds.discard(feed_url)
            return False
        self._debug_bypass_feeds.add(feed_url)
        return True

    def get_bypassed_feeds(self) -> frozenset[str]:
        return frozenset(self._debug_bypass_feeds)

    def clear_lead_image_cache(self, feed_url: str | None = None) -> tuple[int, list[str]]:
        """Delete lead image cache entries from DB and in-memory cache.

        If feed_url is given, clears only that feed. Otherwise clears all.
        Returns (rows_deleted, list_of_image_urls_that_were_cached).
        """
        # Collect URLs that are being evicted (for thumb-file purge by the caller).
        if feed_url:
            keys_to_drop = [k for k in self._cache if k[0] == feed_url]
        else:
            keys_to_drop = list(self._cache.keys())
        evicted_urls: list[str] = [u for k in keys_to_drop if (u := self._cache.get(k))]

        try:
            with self._get_meta_connection() as conn:
                if feed_url:
                    deleted = conn.execute("DELETE FROM entry_lead_images WHERE feed_url = ?", (feed_url,)).rowcount
                else:
                    deleted = conn.execute("DELETE FROM entry_lead_images").rowcount
        except Exception:
            deleted = 0

        for k in keys_to_drop:
            self._cache.pop(k, None)
            self._fetched_at_cache.pop(k, None)

        return deleted, evicted_urls

    def clear_entry_lead_image_cache(self, feed_url: str, entry_id: str) -> str | None:
        """Delete the lead image cache entry for a single (feed_url, entry_id).

        Returns the image URL that was cached (for thumb-file purge), or None.
        """
        key = (feed_url, entry_id)
        old_url = self._cache.get(key)
        self._cache.pop(key, None)
        self._fetched_at_cache.pop(key, None)
        try:
            with self._get_meta_connection() as conn:
                conn.execute(
                    "DELETE FROM entry_lead_images WHERE feed_url = ? AND entry_id = ?",
                    (feed_url, entry_id),
                )
        except Exception:
            pass
        return old_url

    def invalidate_image_url(self, image_url: str) -> None:
        """Null out any cached entry whose stored image_url matches.

        Called when the thumbnail proxy discovers the image is gone (404/410).
        Nulling rather than deleting preserves fetched_at so the source-fetch
        isn't re-triggered on the next page open.
        """
        try:
            with self._get_meta_connection() as conn:
                rows = conn.execute(
                    "SELECT feed_url, entry_id FROM entry_lead_images WHERE image_url = ?",
                    (image_url,),
                ).fetchall()
                conn.execute(
                    "UPDATE entry_lead_images SET image_url = NULL WHERE image_url = ?",
                    (image_url,),
                )
                conn.execute(
                    "UPDATE feed_strategy_cache SET image_url = NULL WHERE image_url = ?",
                    (image_url,),
                )
            for row in rows:
                self._cache[(row[0], row[1])] = None
        except Exception:
            pass

    def _is_cache_key_stale(self, cache_key: tuple[str, str], *, max_age_seconds: int) -> bool:
        fetched_at = self._fetched_at_cache.get(cache_key, 0.0)
        return time.time() - fetched_at >= max_age_seconds

    def get_cached_entry_thumbnail(self, feed_url: str, entry_id: str, entry_link: str) -> str | None:
        """Return only the cached lead-image URL for thumb=auto mode.

        Unlike extract_entry_thumbnail_url, this never falls back to inline
        media_thumbnail / enclosure fields. That fallback is wrong when the
        feed strategy is og_scrape: the inline RSS image is not the article's
        hero image, and showing it contradicts the user's "Auto (same as
        article image source)" choice.

        Returns the cached URL (or None for explicit 'no image' or
        uncached entries). YouTube feeds return their computed thumbnail
        directly without a cache lookup.
        """
        if feed_url and "youtube.com/feeds/videos.xml" in feed_url:
            video_id = self._extract_video_id(entry_link)
            return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg" if video_id else None
        if feed_url and self._is_feed_none_strategy(feed_url):
            return None
        key = (feed_url, entry_id)
        if key in self._cache:
            cached = self._cache[key]
        else:
            # Read-through: the in-memory cache is seeded once at startup under the
            # default tenancy, so a restart (or a different user) leaves it cold.
            # Fall back to the per-user DB so stored lead images survive restarts.
            cached = self._load_cached_url_from_db(feed_url, entry_id)
        if not cached:
            return None
        # A site may want a *different crop* in the list than in the article: a
        # webcomic's article image is the whole strip, which is unreadable at
        # thumbnail size, while a single panel reads perfectly. Asked before the
        # bypass check because a plugin offering a thumbnail variant has, by
        # definition, an opinion about this URL — Penny Arcade bypasses panel
        # URLs for the *lead image* and would otherwise leave the list with no
        # thumbnail at all.
        variant = self._plugin_thumbnail_variant(entry_link=entry_link, lead_url=cached)
        if variant:
            return variant
        if self._should_bypass_cached_url(entry_link=entry_link, cached_url=cached):
            return None
        if not self._is_image_url_acceptable(cached, None, None, allow_extensionless=True, skip_logo_patterns=True):
            return None
        return self._promote_known_thumbnail(cached)

    def _plugin_thumbnail_variant(self, *, entry_link: str, lead_url: str) -> str | None:
        """A plugin-supplied thumbnail crop derived from the stored lead image.

        Network-free by contract — it is called on the posts-list render path.
        """
        for plugin in self._plugins:
            fn = getattr(plugin, "thumbnail_from_lead_image", None)
            if fn is None:
                continue
            try:
                url = fn(entry_link=entry_link, lead_url=lead_url)
            except Exception:  # noqa: BLE001 — a plugin must not break the list
                continue
            if url:
                return url
        return None

    def _promote_known_thumbnail(self, url: str | None) -> str | None:
        """Return a small-thumbnail URL unchanged.

        This used to rewrite ComicControl's /comicsthumbs/<ts>-<file> to
        /comics/<ts>-<file>, but the two carry *different* cache-bust
        timestamps, so the rewritten URL names a file that does not exist and
        ComicControl answers it with a 200 placeholder image — atomic-robo's
        real panel is 1.2MB at …494 while the swapped …495 is an 11KB
        placeholder. The promotion is only safe against the panel URL actually
        read from the page, which is what _fetch_source_lead_image returns and
        what main._promote_comicsthumbs_in_content matches on; doing it blind
        here poisoned the cached lead image, and with it the thumbnail and the
        article's lead display.

        Kept as a named seam (rather than deleting the call sites) so the next
        site-specific promotion has an obvious home — one that verifies first.
        """
        return url

    def extract_entry_thumbnail_url(self, entry: object, include_source_lookup: bool = False, fast_only: bool = False) -> str | None:
        return self._promote_known_thumbnail(self._extract_entry_thumbnail_url_inner(entry, include_source_lookup, fast_only))

    def _extract_entry_thumbnail_url_inner(self, entry: object, include_source_lookup: bool = False, fast_only: bool = False) -> str | None:
        entry_link = str(getattr(entry, "link", "") or "")
        feed_url = str(getattr(entry, "feed_url", "") or "")

        if isinstance(feed_url, str) and "youtube.com/feeds/videos.xml" in feed_url and entry_link:
            video_id = self._extract_video_id(entry_link)
            if video_id:
                return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

        # Bluesky RSS is text-only; recover the post's first image (incl. adult-
        # labeled posts) from the public AT Protocol API via the entry's at:// id.
        if bluesky.is_bsky_feed(feed_url):
            bsky_imgs = bluesky.fetch_post_images(str(getattr(entry, "id", "") or ""))
            if bsky_imgs:
                return bsky_imgs[0]
            # No attached images: fall back to the link card's thumbnail so the list isn't blank.
            card = bluesky.fetch_post_card(str(getattr(entry, "id", "") or ""))
            if card and card.get("thumb"):
                return card["thumb"]

        # Respect manual 'none' strategy — skip lead images entirely for this feed.
        if feed_url and self._is_feed_none_strategy(feed_url):
            return None

        entry_id = str(getattr(entry, "id", "") or "")
        if entry_id and feed_url not in self._debug_bypass_feeds and (feed_url, entry_id) in self._cache:
            cached = self._cache[(feed_url, entry_id)]
            if cached is None:
                # Explicitly cached as "no image" — don't fall through to feed scan.
                # Background job retries negatives on its own schedule.
                return None
            if cached:
                if self._should_bypass_cached_url(entry_link=entry_link, cached_url=cached):
                    cached = None
                elif not self._is_image_url_acceptable(cached, None, None, allow_extensionless=True, skip_logo_patterns=True):
                    cached = None
                else:
                    return cached

        # Some feeds (for example NYTimes) expose media thumbnail fields or
        # image enclosures on the entry object. Check common locations before
        # parsing HTML so we can surface thumbnails reliably in the posts list.
        try:
            # media_thumbnail may be a list of dicts or a single dict
            media_thumb = getattr(entry, "media_thumbnail", None)
            if media_thumb:
                # normalize list/dict
                candidates = media_thumb if isinstance(media_thumb, (list, tuple)) else [media_thumb]
                for item in candidates:
                    url = None
                    if isinstance(item, dict):
                        url = item.get("url") or item.get("href")
                    elif isinstance(item, str):
                        url = item
                    if url:
                        resolved = url
                        if self._is_image_url_acceptable(resolved, None, None) and not self._should_bypass_cached_url(
                            entry_link=entry_link, cached_url=resolved
                        ):
                            return resolved

            # media_content is often a list of dicts with 'url' and 'type'
            media_content = getattr(entry, "media_content", None)
            if media_content:
                candidates = media_content if isinstance(media_content, (list, tuple)) else [media_content]
                for item in candidates:
                    if isinstance(item, dict):
                        url = item.get("url")
                        mtype = item.get("type", "")
                        if url and (mtype.startswith("image") or self._is_image_url_acceptable(url, None, None)):
                            if not self._should_bypass_cached_url(entry_link=entry_link, cached_url=url):
                                return url

            # reader stores enclosures on entry.enclosures (tuple of Enclosure objects).
            enclosures = getattr(entry, "enclosures", None)
            if enclosures and isinstance(enclosures, (list, tuple)):
                for enc in enclosures:
                    try:
                        # reader's Enclosure uses .href; feedparser dicts use "href" or "url".
                        if isinstance(enc, dict):
                            url = enc.get("href") or enc.get("url")
                            etype = enc.get("type") or ""
                        else:
                            url = getattr(enc, "href", None) or getattr(enc, "url", None)
                            etype = getattr(enc, "type", None) or ""
                    except Exception:
                        continue
                    if url and etype.startswith("image"):
                        if self._is_image_url_acceptable(url, None, None) and not self._should_bypass_cached_url(
                            entry_link=entry_link, cached_url=url
                        ):
                            return url

            # Some parsers expose enclosure/link entries on `links`.
            links = getattr(entry, "links", None)
            if links and isinstance(links, (list, tuple)):
                for link_obj in links:
                    try:
                        href = link_obj.get("href") if isinstance(link_obj, dict) else getattr(link_obj, "href", None)
                        rel = (link_obj.get("rel") if isinstance(link_obj, dict) else getattr(link_obj, "rel", None)) or ""
                        ltype = (link_obj.get("type") if isinstance(link_obj, dict) else getattr(link_obj, "type", None)) or ""
                    except Exception:
                        continue
                    if not href:
                        continue
                    if rel == "enclosure" and ltype.startswith("image"):
                        if self._is_image_url_acceptable(href, None, None) and not self._should_bypass_cached_url(
                            entry_link=entry_link, cached_url=href
                        ):
                            return href
                    # fallback: if link looks like an image URL
                    if self._is_image_url_acceptable(href, None, None) and not self._should_bypass_cached_url(
                        entry_link=entry_link, cached_url=href
                    ):
                        return href
        except Exception:
            pass

        # A plugin may offer a deterministic, network-free cover URL from the entry
        # link (e.g. Standard Ebooks). Consult it before giving up on the fast path,
        # so the posts list shows the cover immediately instead of waiting for the
        # background backfill / source scrape.
        cheap = self._plugin_cheap_thumbnail_url(entry_link)
        if cheap and self._is_image_url_acceptable(cheap, None, None):
            return cheap

        if fast_only:
            return None

        html_candidates: list[str] = []
        content_html: str | None = None

        try:
            content = getattr(entry, "get_content", lambda **_: None)(prefer_summary=False)
            if content and getattr(content, "value", None) and getattr(content, "is_html", False):
                content_html = str(content.value)
                html_candidates.append(content_html)
        except Exception:
            pass

        summary = getattr(entry, "summary", None)
        if isinstance(summary, str) and summary.strip():
            html_candidates.append(summary)

        base_url = entry_link or feed_url
        _VIDEO_POSTER_RE = re.compile(r'<video\b[^>]+\bposter=["\']([^"\']+)["\']', re.IGNORECASE)
        for html_candidate in html_candidates:
            if feed_url:
                html_candidate = self._strip_feed_injected_blocks(html_candidate, feed_url)
            # Normalize BBCode [img] and bare image URLs (escaped-plaintext feeds ship
            # the post image as a bare URL with no <img> tag) so the extractors below
            # can see them, matching extract_inline_thumb_url.
            html_candidate = self._promote_bare_image_urls(self._bbcode_img_to_html(html_candidate))
            # Check <video poster="..."> before <img> — video posts (e.g. Tumblr)
            # embed the frame thumbnail as the poster, which is the best lead image.
            for vm in _VIDEO_POSTER_RE.finditer(html_candidate):
                poster_url = urljoin(base_url, html.unescape(vm.group(1).strip()))
                if (
                    poster_url
                    and self._is_image_url_acceptable(poster_url, None, None)
                    and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=poster_url)
                ):
                    return poster_url
            # Feed publishers intentionally include images in their content, so
            # extensionless URLs (e.g. server-generated banners) are acceptable here.
            inline_image = self._extract_first_image_url_from_html(html_candidate, base_url, allow_extensionless=True)
            # Skip plugin-flagged wrapper URLs (e.g. PCGamer /flexiimages/) so
            # the background job falls through to a proper source-page fetch
            # rather than being satisfied with an inferior feed thumbnail.
            if (
                inline_image
                and self._is_image_url_acceptable(inline_image, None, None, allow_extensionless=True, source_url=base_url)
                and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=inline_image)
            ):
                return inline_image
            linked_image = self._extract_linked_image_url_from_html(html_candidate, base_url)
            if (
                linked_image
                and self._is_image_url_acceptable(linked_image, None, None, source_url=base_url)
                and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=linked_image)
            ):
                return linked_image

        # Fallback: allow logo-pattern images from feed content that have large
        # declared dimensions — product/brand logos in press-release feeds are
        # valid lead images when the publisher explicitly sized them.
        for html_candidate in html_candidates:
            logo_image = self._extract_logo_with_dimensions_from_feed(html_candidate, base_url)
            if logo_image and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=logo_image):
                return logo_image

        # Plugin fallbacks run regardless of include_source_lookup — they handle
        # site-specific logic and may do their own targeted HTTP fetch.
        if entry_link:
            plugin_fallback = self._plugin_fallback_lead_image_url(entry_link=entry_link, content_html=content_html, summary=summary)
            if plugin_fallback and self._is_image_url_acceptable(plugin_fallback, None, None):
                return plugin_fallback

        if include_source_lookup and entry_link and self._is_short_entry_blurb(content_html, summary):
            try:
                source_image = self._fetch_source_lead_image(entry_link, is_webcomic=self._is_feed_webcomic(feed_url))
                if source_image and self._is_image_url_acceptable(source_image, None, None):
                    return source_image
            except Exception:
                pass

        return None

    def extract_inline_thumb_url(self, entry: object) -> str | None:
        """Return the first inline image from the entry's feed-content HTML.

        Intentionally bypasses the lead-image cache so the result is independent
        of the feed's primary strategy (e.g. og_scrape).  No HTTP requests are
        made; only the content already stored in the reader DB is used.
        """
        entry_link = str(getattr(entry, "link", "") or "")
        feed_url = str(getattr(entry, "feed_url", "") or "")
        base_url = entry_link or feed_url

        prepared = self._prepared_content_html(entry, feed_url)
        for html_candidate in prepared:
            inline_image = self._extract_first_image_url_from_html(html_candidate, base_url, allow_extensionless=True)
            if (
                inline_image
                and self._is_image_url_acceptable(inline_image, None, None, allow_extensionless=True)
                and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=inline_image)
            ):
                return self._promote_known_thumbnail(inline_image)
        # No raster image — fall back to a raw inline <svg> (sanitized → data URI).
        for html_candidate in prepared:
            svg_uri = self._extract_inline_svg_data_uri(html_candidate)
            if svg_uri:
                return svg_uri
        return None

    def _prepared_content_html(self, entry: object, feed_url: str) -> list[str]:
        """Entry content + summary HTML, feed-block-stripped and bbcode-normalized.

        Shared by the inline-image and inline-<svg> thumbnail extractors so both
        see the same prepared content. No HTTP requests; reader-DB content only.
        """
        html_candidates: list[str] = []
        try:
            content = getattr(entry, "get_content", lambda **_: None)(prefer_summary=False)
            if content and getattr(content, "value", None) and getattr(content, "is_html", False):
                html_candidates.append(str(content.value))
        except Exception:
            pass
        summary = getattr(entry, "summary", None)
        if isinstance(summary, str) and summary.strip():
            html_candidates.append(summary)

        prepared: list[str] = []
        for html_candidate in html_candidates:
            if feed_url:
                html_candidate = self._strip_feed_injected_blocks(html_candidate, feed_url)
            prepared.append(self._promote_bare_image_urls(self._bbcode_img_to_html(html_candidate)))
        return prepared

    def extract_inline_svg_thumb_url(self, entry: object) -> str | None:
        """Return a sanitized inline-``<svg>`` data URI from the entry content, or None.

        Last-resort thumbnail/lead source for feeds that express an article icon
        as raw inline SVG. Bypasses the cache; no HTTP requests."""
        feed_url = str(getattr(entry, "feed_url", "") or "")
        for html_candidate in self._prepared_content_html(entry, feed_url):
            uri = self._extract_inline_svg_data_uri(html_candidate)
            if uri:
                return uri
        return None

    def _extract_inline_svg_data_uri(self, html_text: str) -> str | None:
        """Return a sanitized ``data:image/svg+xml`` URI for the first usable inline
        ``<svg>`` in ``html_text``, or None. Scripts/handlers/external refs are
        stripped; see :mod:`services.svg_sanitize`."""
        if not html_text or "<svg" not in html_text.lower():
            return None
        for m in self._INLINE_SVG_RE.finditer(html_text):
            svg = m.group(0)
            # Skip decorative glyphs (download/share/nav icons) — e.g. PlayStation
            # Blog's 20x20 icon--download — so a real inline hero SVG still wins.
            if self._is_decorative_inline_svg(svg):
                continue
            uri = svg_sanitize.svg_to_data_uri(svg)
            if uri:
                return uri
        return None

    _SVG_OPEN_RE = re.compile(r"<svg\b[^>]*>", re.IGNORECASE)
    _SVG_ICON_CLASS_RE = re.compile(r'class\s*=\s*["\'][^"\']*\bicon(?:s|--)?\b', re.IGNORECASE)
    # A class name ending in -bg / _bg marks a backdrop frame behind other content (related-item cards, for one), not art.
    # Only as a suffix, and not has-bg / with-bg / no-bg, which describe real content.
    _SVG_BACKDROP_CLASS_RE = re.compile(
        r'(?<![\w-])class\s*=\s*["\'](?:[^"\'>]*\s)?(?!(?:has|with|no)[-_])[\w-]+[-_]bg(?=[\s"\'])', re.IGNORECASE
    )
    # Font Awesome's own marker, added by its JS to every inline icon. Needed
    # because FA icons defeat both other tests: paizo.com's nav chevron is
    # class="fa-lg svg-inline--fa fa-chevron-left" (no "icon" word anywhere)
    # sized width="320" height="512" (viewBox units, so far over the px floor),
    # and it won the thumbnail slot for a Pathfinder blog post.
    _SVG_FA_CLASS_RE = re.compile(r'class\s*=\s*["\'][^"\']*\bsvg-inline--fa\b', re.IGNORECASE)
    _INLINE_SVG_MIN_SIZE = 64

    def _is_decorative_inline_svg(self, svg_html: str) -> bool:
        """True for icon-sized / icon-classed inline SVGs that are UI glyphs, not
        article art — so they don't win the inline lead-image slot."""
        m = self._SVG_OPEN_RE.search(svg_html)
        open_tag = m.group(0) if m else svg_html
        if self._SVG_ICON_CLASS_RE.search(open_tag):
            return True
        if self._SVG_FA_CLASS_RE.search(open_tag) or self._SVG_BACKDROP_CLASS_RE.search(open_tag):
            return True
        # Explicit small pixel size marks a UI glyph. A real inline-SVG hero scales
        # via viewBox and rarely pins a tiny width/height, so we only judge on the
        # declared width/height attributes (not viewBox, which webcomic art keeps
        # small intentionally).
        for attr in ("width", "height"):
            am = re.search(attr + r'\s*=\s*["\']?\s*([0-9]+)', open_tag, re.IGNORECASE)
            if am:
                try:
                    if int(am.group(1)) < self._INLINE_SVG_MIN_SIZE:
                        return True
                except ValueError:
                    pass
        return False

    def extract_media_rss_thumb_url(self, entry: object) -> str | None:
        """Return a media:thumbnail or image-type media:content URL from the entry's RSS fields.

        Intentionally bypasses the lead-image cache. No HTTP requests; only fields
        already stored in the reader DB are used.
        """
        entry_link = str(getattr(entry, "link", "") or "")
        try:
            media_thumb = getattr(entry, "media_thumbnail", None)
            if media_thumb:
                candidates = media_thumb if isinstance(media_thumb, (list, tuple)) else [media_thumb]
                for item in candidates:
                    url = None
                    if isinstance(item, dict):
                        url = item.get("url") or item.get("href")
                    elif isinstance(item, str):
                        url = item
                    if (
                        url
                        and self._is_image_url_acceptable(url, None, None)
                        and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=url)
                    ):
                        return url
            media_content = getattr(entry, "media_content", None)
            if media_content:
                candidates = media_content if isinstance(media_content, (list, tuple)) else [media_content]
                for item in candidates:
                    if isinstance(item, dict):
                        url = item.get("url")
                        mtype = item.get("type", "")
                        if url and (mtype.startswith("image") or self._is_image_url_acceptable(url, None, None)):
                            if not self._should_bypass_cached_url(entry_link=entry_link, cached_url=url):
                                return url
        except Exception:
            pass
        return None

    def resolve_entry_lead_image_url(self, entry: object, content_html: str | None, summary: str | None) -> str | None:
        entry_link = str(getattr(entry, "link", "") or "")
        feed_url_str = str(getattr(entry, "feed_url", "") or "")
        entry_id_str = str(getattr(entry, "id", "") or "")
        base_url = entry_link or feed_url_str

        cached_negative = False
        if feed_url_str and entry_id_str and feed_url_str not in self._debug_bypass_feeds and (feed_url_str, entry_id_str) in self._cache:
            cache_key = (feed_url_str, entry_id_str)
            cached = self._cache[(feed_url_str, entry_id_str)]
            if cached:
                if self._should_bypass_cached_url(entry_link=entry_link, cached_url=cached):
                    pass  # stale/wrong URL — re-run full resolution (plugin fallback first)
                elif not self._is_image_url_acceptable(cached, None, None, skip_logo_patterns=True):
                    pass  # cached URL now fails our filter (rules may have changed) — re-resolve
                else:
                    should_revalidate = (
                        bool(entry_link)
                        and self._is_short_entry_blurb(content_html, summary)
                        and self._is_cache_key_stale(cache_key, max_age_seconds=self._POSITIVE_REVALIDATE_SECONDS)
                    )
                    if should_revalidate:
                        # Plugin takes priority: if it provides a preferred URL, trust it
                        # over generic source-page scraping (prevents SE cover → OG churn).
                        plugin_preferred = self._plugin_fallback_lead_image_url(
                            entry_link=entry_link, content_html=content_html, summary=summary
                        )
                        if plugin_preferred:
                            if plugin_preferred != cached:
                                return plugin_preferred
                            # plugin confirms cached value — skip source fetch
                        else:
                            source_image = self._fetch_source_lead_image(entry_link, is_webcomic=self._is_feed_webcomic(feed_url_str))
                            if source_image and source_image != cached:
                                return source_image
                    inline_candidate = None
                    if isinstance(content_html, str) and content_html.strip():
                        inline_candidate = self._extract_first_image_url_from_html(content_html, base_url)
                    if entry_link and inline_candidate and inline_candidate == cached:
                        plugin_preferred = self._plugin_fallback_lead_image_url(
                            entry_link=entry_link, content_html=content_html, summary=summary
                        )
                        if plugin_preferred:
                            if plugin_preferred != cached:
                                return plugin_preferred
                            # plugin confirms cached value — skip source fetch
                        else:
                            source_image = self._fetch_source_lead_image(entry_link, is_webcomic=self._is_feed_webcomic(feed_url_str))
                            if source_image and source_image != cached:
                                return source_image
                    return cached
            else:
                cached_negative = True

        # Prefer source-page metadata/image selection when available.
        # This usually picks a truer hero image than the first inline body image.
        strategy_for_feed, _, _ = self.get_feed_strategy(feed_url_str)
        skip_source = strategy_for_feed in ("inline", "artwork", "youtube")
        if not cached_negative and entry_link:
            plugin_fallback = self._plugin_fallback_lead_image_url(entry_link=entry_link, content_html=content_html, summary=summary)
            if plugin_fallback and self._is_image_url_acceptable(plugin_fallback, None, None):
                return plugin_fallback

            if not skip_source and not self._plugin_should_skip_source_lookup(entry_link=entry_link):
                source_image = self._fetch_source_lead_image(entry_link, is_webcomic=self._is_feed_webcomic(feed_url_str))
                if source_image:
                    return source_image

        for candidate_html in (content_html, summary):
            if not isinstance(candidate_html, str) or not candidate_html.strip():
                continue
            # Normalize BBCode [img] and bare image URLs (escaped-plaintext feeds
            # ship the post image as a bare URL with no <img> tag) so the extractor
            # can see them, matching extract_inline_thumb_url.
            candidate_html = self._promote_bare_image_urls(self._bbcode_img_to_html(candidate_html))
            image_url = self._extract_first_image_url_from_html(candidate_html, base_url)
            if image_url and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=image_url):
                return image_url

        if entry_link:
            plugin_fallback = self._plugin_fallback_lead_image_url(entry_link=entry_link, content_html=content_html, summary=summary)
            if plugin_fallback and self._is_image_url_acceptable(plugin_fallback, None, None):
                return plugin_fallback

        # The inline strategy found nothing — try the source page after all.
        #
        # `skip_source` above is an optimization, not a verdict: for feeds whose
        # images are reliably inline, scraping the page rarely beats the feed and
        # often picks up site chrome. But a *hint* that yields nothing has to fall
        # through, or an entry with no inline image at all can never get one.
        # Standard Ebooks is the clean example: the feed is one sentence of prose
        # with an epub enclosure and no <img> anywhere, the page carries a proper
        # og:image cover, and the feed is classified 'inline' — so every release
        # came through with no cover at all.
        #
        # The backfill loop (fetch_and_store_lead_images_for_feed) has always had
        # this fallback and says so in its comment; this path simply never got it.
        if not cached_negative and entry_link and skip_source and not self._plugin_should_skip_source_lookup(entry_link=entry_link):
            source_image = self._fetch_source_lead_image(entry_link, is_webcomic=self._is_feed_webcomic(feed_url_str))
            if source_image:
                return source_image

        return None

    def _plugin_or_source_lead_image(self, entry: object, entry_link: str, *, is_webcomic: bool) -> str | None:
        """What a *storing* path should persist for this entry.

        `should_skip_source_lookup` is a plugin saying "the page will lie to
        you" — but it was only consulted on 3 of the 12 `_fetch_source_lead_image`
        call sites, and the storing paths in the backfill loop below were not
        among them. So a plugin-owned host could have the right image resolved
        on the render path and then overwritten by a background revalidation
        that scraped the page anyway. That is exactly how Webtoons episodes went
        back to showing the series thumbnail hours after the plugin was fixed.

        Storing paths go through here instead: the plugin's own answer wins, a
        plugin that forbids scraping gets no scrape, and everything else is
        unchanged.
        """
        if not self._plugin_should_skip_source_lookup(entry_link=entry_link):
            return self._fetch_source_lead_image(entry_link, is_webcomic=is_webcomic)
        content_html = None
        for chunk in getattr(entry, "content", None) or ():
            value = getattr(chunk, "value", None)
            if isinstance(value, str) and value.strip():
                content_html = value
                break
        preferred = self._plugin_fallback_lead_image_url(
            entry_link=entry_link,
            content_html=content_html,
            summary=getattr(entry, "summary", None),
        )
        if preferred and self._is_image_url_acceptable(preferred, None, None):
            return preferred
        return None

    def fetch_and_store_lead_images_for_feed(self, feed_url: str, force_retry_negative: bool = False) -> None:
        """Backfill source-page lead images for entries missing inline images."""
        try:
            with self._get_reader() as reader:
                entries = list(reader.get_entries(feed=feed_url))
        except Exception:
            return

        saved_entry_ids: set[str] = set()
        try:
            with self._get_meta_connection() as conn:
                rows = conn.execute(
                    "SELECT entry_id FROM saved_entries WHERE feed_url = ?",
                    (feed_url,),
                ).fetchall()
            saved_entry_ids = {str(row["entry_id"]) for row in rows}
        except Exception:
            saved_entry_ids = set()

        manual_tagged_ids: set[str] = set()
        try:
            rows = (
                reader._storage.get_db()
                .execute(
                    "SELECT DISTINCT id FROM entry_tags WHERE feed = ? AND key LIKE ?",
                    (feed_url, _MANUAL_TAG_KEY_PREFIX + "%"),
                )
                .fetchall()
            )
            manual_tagged_ids = {str(row[0]) for row in rows}
        except Exception:
            manual_tagged_ids = set()

        now = time.time()

        # Load stored strategy; skip YouTube and manually-locked none feeds entirely.
        strategy, detected_at, manual = self.get_feed_strategy(feed_url)
        need_redetect = not manual and (strategy == "unknown" or now - detected_at > self._STRATEGY_REDETECT_AFTER_SECONDS)
        if strategy == "youtube":
            return
        if strategy == "none" and manual:
            return

        # Batch this feed's meta-DB writes instead of committing one per entry
        # (see store_entry_lead_image's docstring / Plan.md Tier 1) -- flushed
        # periodically below and always in the `finally` so an early return or
        # an unexpected exception mid-loop can't drop buffered rows. Alt/caption
        # writes (a separate UPSERT on the same table) get their own pending list
        # since they land in fewer branches and use different columns.
        pending: list[tuple[str, str, str | None, float]] = []
        pending_alts: list[tuple[str, str, str | None, str | None, float]] = []
        try:
            _found_inline, _found_media_rss, _found_og_scrape, need_redetect = self._backfill_feed_entries(
                feed_url,
                entries,
                reader,
                saved_entry_ids,
                manual_tagged_ids,
                now,
                force_retry_negative,
                strategy,
                need_redetect,
                pending,
                pending_alts,
            )
        finally:
            self._flush_pending_lead_images(pending)
            self._flush_pending_image_alts(pending_alts)

        # Store detected strategy based on what actually worked this cycle.
        if need_redetect:
            if _found_media_rss:
                self.store_feed_strategy(feed_url, "media_rss")
            elif _found_og_scrape:
                self.store_feed_strategy(feed_url, "og_scrape")
            elif _found_inline:
                self.store_feed_strategy(feed_url, "inline")
            # else: leave as 'unknown' — feed may have no images at all

    def _backfill_feed_entries(
        self,
        feed_url: str,
        entries: list,
        reader,
        saved_entry_ids: set[str],
        manual_tagged_ids: set[str],
        now: float,
        force_retry_negative: bool,
        strategy: str,
        need_redetect: bool,
        pending: list[tuple[str, str, str | None, float]],
        pending_alts: list[tuple[str, str, str | None, str | None, float]],
    ) -> tuple[bool, bool, bool, bool]:
        """Per-entry loop body of fetch_and_store_lead_images_for_feed, split out so
        the caller can guarantee `pending`/`pending_alts` are flushed via try/finally
        regardless of how this returns. Returns (found_inline, found_media_rss,
        found_og_scrape, need_redetect) -- need_redetect can flip False mid-loop
        (media_rss piggyback detection) so the caller needs the final value, not
        just the one it passed in."""
        positive_revalidated = 0
        feed_media_thumbs: dict[str, str] | None = None  # lazy: fetched once if needed
        _found_inline = False
        _found_media_rss = False
        _found_og_scrape = False

        for entry in entries:
            if len(pending) >= self._LEAD_IMAGE_WRITE_BATCH_SIZE:
                self._flush_pending_lead_images(pending)
            if len(pending_alts) >= self._LEAD_IMAGE_WRITE_BATCH_SIZE:
                self._flush_pending_image_alts(pending_alts)

            feed_url_str = str(getattr(entry, "feed_url", "") or "")
            entry_id_str = str(getattr(entry, "id", "") or "")
            if not feed_url_str or not entry_id_str:
                continue

            is_unread = not bool(getattr(entry, "read", False))
            is_saved = entry_id_str in saved_entry_ids
            is_manual_tagged = entry_id_str in manual_tagged_ids

            # Restrict background thumbnail refresh to entries users still care
            # about in active views: unread, saved, or manually tagged.
            if not (is_unread or is_saved or is_manual_tagged):
                continue

            cache_key = (feed_url_str, entry_id_str)

            if cache_key in self._cache and feed_url not in self._debug_bypass_feeds:
                cached = self._cache[cache_key]
                if cached:
                    if self._should_bypass_cached_url(entry_link=str(getattr(entry, "link", "") or ""), cached_url=cached):
                        pass
                    elif not self._is_image_url_acceptable(cached, None, None, allow_extensionless=True):
                        pass
                    elif positive_revalidated >= self._POSITIVE_REVALIDATE_PER_FEED_LIMIT:
                        continue
                    elif (not force_retry_negative) and now - self._fetched_at_cache.get(cache_key, 0.0) < self._age_scaled_retry_seconds(
                        entry, self._POSITIVE_REVALIDATE_SECONDS, now
                    ):
                        continue
                    else:
                        entry_link = str(getattr(entry, "link", "") or "")
                        if not entry_link:
                            continue
                        source_image = self._plugin_or_source_lead_image(entry, entry_link, is_webcomic=self._is_feed_webcomic(feed_url))
                        if source_image:
                            self.store_entry_lead_image(feed_url_str, entry_id_str, source_image, batch=pending)
                        else:
                            # Keep existing image but advance fetch time to avoid repeated stale retries.
                            self.store_entry_lead_image(feed_url_str, entry_id_str, cached, batch=pending)
                        positive_revalidated += 1
                        time.sleep(0.15)
                        continue
                fetched_at = self._fetched_at_cache.get(cache_key, 0.0)
                if (not force_retry_negative) and now - fetched_at < self._age_scaled_retry_seconds(
                    entry, self._NEGATIVE_RETRY_SECONDS, now
                ):
                    continue

            inline = self.extract_entry_thumbnail_url(entry, include_source_lookup=False)
            if inline:
                _found_inline = True
                # Always persist the inline image so fast_only=True lookups at
                # render time find it in the cache without re-parsing the entry.
                self.store_entry_lead_image(feed_url_str, entry_id_str, inline, batch=pending)
                # On an og_scrape feed the source page is the authoritative image
                # source — fall through even when an inline image exists (e.g. an
                # album cover) so we can find the real hero image.
                #
                # This deliberately does NOT require `manual`. A DETECTED
                # og_scrape means source scraping is what has actually been
                # producing this feed's images, and taking the inline shortcut
                # anyway breaks exactly the posts that differ from the rest.
                # sonarsource.com/blog is the case in hand: most of its posts
                # carry no body image at all, so they scrape their og:image
                # correctly and the feed detects as og_scrape — but the two or
                # three posts that DO embed a mid-article screenshot short-
                # circuited here and got that screenshot as their hero and
                # thumbnail, while "the ones surrounding them are fine". A
                # screenshot the author dropped mid-paragraph is not the post's
                # lead image; the og:image the publisher nominated is.
                #
                # The chunk backfill (_do_backfill_entry_list) already scrapes the
                # source for any og_scrape feed regardless of `manual`, so this
                # also stops the two paths from disagreeing about the same entry.
                #
                # Webcomic feeds behave the same way: the inline enclosure is only a
                # small thumbnail (e.g. /comicsthumbs/) with no hover text, while the
                # source page carries the full-resolution comic panel and its alt/title.
                #
                # Falling through cannot lose the inline image: it is already
                # stored above, and the `elif not inline` below refuses to
                # overwrite it with None when the source fetch comes up empty.
                # Nor can it demote the feed — redetection checks
                # _found_og_scrape before _found_inline.
                if not (strategy == "og_scrape" or strategy == "webcomic"):
                    continue

            entry_link = str(getattr(entry, "link", "") or "")
            if not entry_link:
                continue

            # Check feed-level media thumbnails (e.g. NYT's media:thumbnail) before
            # doing a source-page fetch.  These are unavailable on reader Entry objects
            # but are present in the raw RSS XML.  Webcomic feeds skip this entirely:
            # their RSS enclosure is the same small /comicsthumbs/ image, so we must
            # reach the source-page fetch below to get the full-resolution panel and
            # hover text — fetching the feed XML here would just be a wasted request.
            if strategy != "webcomic":
                if feed_media_thumbs is None:
                    feed_media_thumbs = self._fetch_feed_media_thumbnails(feed_url)
                    # Piggyback strategy detection: if the feedparser parse returned any
                    # media thumbnails we know this is a media_rss feed.
                    if need_redetect and feed_media_thumbs:
                        strategy = "media_rss"
                        need_redetect = False
                feed_thumb = feed_media_thumbs.get(entry_link)
                if feed_thumb:
                    _found_media_rss = True
                    self.store_entry_lead_image(feed_url_str, entry_id_str, feed_thumb, batch=pending)
                    time.sleep(0.05)
                    continue

            if self._plugin_should_skip_source_lookup(entry_link=entry_link):
                # Ask the plugin rather than storing None outright: a plugin
                # that refuses the source page may still be able to name the
                # image from the feed body (Webtoons, Tapas), and storing None
                # here would blank a perfectly good panel.
                plugin_image = self._plugin_or_source_lead_image(entry, entry_link, is_webcomic=strategy == "webcomic")
                self.store_entry_lead_image(feed_url_str, entry_id_str, plugin_image, batch=pending)
                time.sleep(0.05)
                continue
            # For feeds whose images are reliably inline, source scraping rarely
            # improves on the feed content and frequently picks up site chrome.
            # Exception: still try source as a fallback when inline extraction
            # found nothing (e.g. the artist omitted the image for this entry
            # or it's behind an age gate that doesn't include it in the feed).
            is_wc = strategy == "webcomic"
            if strategy in ("inline", "artwork") and not need_redetect:
                image_url = self._fetch_source_lead_image(entry_link, is_webcomic=is_wc)
                if image_url:
                    _found_og_scrape = True
                    self._maybe_store_alt_from_cache(
                        feed_url_str, entry_id_str, entry_link, image_url, is_webcomic=is_wc, alt_batch=pending_alts
                    )
                self.store_entry_lead_image(feed_url_str, entry_id_str, image_url, batch=pending)
                time.sleep(0.15)
                continue
            image_url = self._fetch_source_lead_image(entry_link, is_webcomic=is_wc)
            if image_url:
                _found_og_scrape = True
                self._maybe_store_alt_from_cache(
                    feed_url_str, entry_id_str, entry_link, image_url, is_webcomic=is_wc, alt_batch=pending_alts
                )
                self.store_entry_lead_image(feed_url_str, entry_id_str, image_url, batch=pending)
            elif not inline:
                # Source found nothing and there was no inline image — record the
                # negative result. But when we fell through here from an og_scrape
                # manual feed that DID have an inline image (stored above), a
                # transient source miss must NOT overwrite that good image with
                # None — otherwise brand-new posts (whose og:image isn't generated
                # yet at first fetch) lose their thumbnail until the 4h retry.
                self.store_entry_lead_image(feed_url_str, entry_id_str, None, batch=pending)
            time.sleep(0.15)

        return _found_inline, _found_media_rss, _found_og_scrape, need_redetect

    # ------------------------------------------------------------------
    # Chunk-level visible-entry backfill
    # ------------------------------------------------------------------

    def backfill_entry_list(self, posts: list[dict]) -> None:
        """Fire-and-forget: fetch lead images for a specific list of entries.

        Designed for chunk-level prioritization — call this with entries
        currently visible that have no cached thumbnail.  Uses a non-blocking
        semaphore so concurrent chunk requests simply skip rather than queue.
        """
        if not self._chunk_backfill_sem.acquire(blocking=False):
            return
        try:
            self._do_backfill_entry_list(posts)
        finally:
            self._chunk_backfill_sem.release()

    def _do_backfill_entry_list(self, posts: list[dict]) -> None:
        # Group (entry_id, entry_link) by feed_url, skipping already-cached entries.
        by_feed: dict[str, list[tuple[str, str]]] = {}
        for post in posts:
            feed_url = str(post.get("feed_url") or "")
            entry_id = str(post.get("id") or "")
            entry_link = str(post.get("link") or "")
            if not feed_url or not entry_id:
                continue
            cached = self._cache.get((feed_url, entry_id))
            if (
                cached
                and feed_url not in self._debug_bypass_feeds
                and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=cached)
            ):
                continue
            by_feed.setdefault(feed_url, []).append((entry_id, entry_link))

        if not by_feed:
            return

        # Load all feed strategies in one query.
        feed_urls = list(by_feed.keys())
        strategies: dict[str, str] = {}
        try:
            placeholders = ",".join("?" for _ in feed_urls)
            with self._get_meta_connection() as conn:
                rows = conn.execute(
                    f"SELECT feed_url, strategy FROM feed_lead_image_strategy WHERE feed_url IN ({placeholders})",
                    feed_urls,
                ).fetchall()
            strategies = {str(row["feed_url"]): str(row["strategy"]) for row in rows}
        except Exception:
            pass

        # Batch this chunk's meta-DB writes across every feed in it, same
        # rationale/shape as fetch_and_store_lead_images_for_feed (Plan.md Tier 1).
        # A rendered chunk can span many feeds' worth of entries in one call, and
        # the chunk-backfill semaphore already serializes calls to this method, so
        # per-entry commits here were still one lock acquisition per visible entry.
        pending: list[tuple[str, str, str | None, float]] = []
        pending_alts: list[tuple[str, str, str | None, str | None, float]] = []
        try:
            for feed_url, entry_pairs in by_feed.items():
                strategy = strategies.get(feed_url, "unknown")
                if strategy == "youtube":
                    continue

                # One feedparser call per feed to grab any media:thumbnail/content.
                feed_media = self._fetch_feed_media_thumbnails(feed_url)

                for entry_id, entry_link in entry_pairs:
                    if len(pending) >= self._LEAD_IMAGE_WRITE_BATCH_SIZE:
                        self._flush_pending_lead_images(pending)
                    if len(pending_alts) >= self._LEAD_IMAGE_WRITE_BATCH_SIZE:
                        self._flush_pending_image_alts(pending_alts)

                    if not entry_link:
                        continue
                    # Re-check cache — may have been populated by the regular backfill.
                    cached = self._cache.get((feed_url, entry_id))
                    if (
                        cached
                        and feed_url not in self._debug_bypass_feeds
                        and not self._should_bypass_cached_url(entry_link=entry_link, cached_url=cached)
                    ):
                        continue

                    # Only use feed media thumbnails when not explicitly locked to og_scrape.
                    if strategy != "og_scrape":
                        feed_thumb = feed_media.get(entry_link)
                        if feed_thumb:
                            self.store_entry_lead_image(feed_url, entry_id, feed_thumb, batch=pending)
                            time.sleep(0.05)
                            continue

                    # For inline/enclosure/none-classified feeds, source scraping won't help.
                    if strategy in ("inline", "artwork", "none", "enclosure"):
                        continue

                    is_wc = strategy == "webcomic" or self._is_feed_webcomic(feed_url)
                    image_url = self._fetch_source_lead_image(entry_link, is_webcomic=is_wc)
                    if is_wc:
                        # Free: reuses the page HTML the fetch just above cached,
                        # rather than a second request. Runs even when no panel
                        # image was found — a genuinely locked strip's page has no
                        # real comic to extract, which is exactly the case this
                        # exists to catch.
                        self.check_and_cache_webcomic_lock(feed_url, entry_id, entry_link)
                    if not image_url:
                        # Source page yielded nothing — e.g. a JS-only art portfolio
                        # (ArtStation) with no og:image, or a feed whose strategy was
                        # mis-detected. Fall back to the entry's own inline feed-content
                        # image instead of caching a blank thumbnail.
                        image_url = self._inline_from_reader(feed_url, entry_id)
                    if image_url:
                        self._maybe_store_alt_from_cache(
                            feed_url, entry_id, entry_link, image_url, is_webcomic=is_wc, alt_batch=pending_alts
                        )
                    self.store_entry_lead_image(feed_url, entry_id, image_url, batch=pending)
                    time.sleep(0.15)
        finally:
            self._flush_pending_lead_images(pending)
            self._flush_pending_image_alts(pending_alts)

    def _inline_from_reader(self, feed_url: str, entry_id: str) -> str | None:
        """Best-effort inline lead image from an entry's stored feed content.

        Fallback for the chunk backfill when source-page scraping yields nothing:
        some feeds (art portfolios like ArtStation) embed the image directly in
        the feed but live on JS-only pages with no og:image, so the source fetch
        returns None even though the feed itself carries a perfectly good image.
        """
        try:
            with self._get_reader() as reader:
                entry = reader.get_entry((feed_url, entry_id))
        except Exception:
            return None
        if entry is None:
            return None
        try:
            return self.extract_entry_thumbnail_url(entry, include_source_lookup=False)
        except Exception:
            return None

    # Inline decorative-image class patterns — never lead images in any context.
    # Applied unconditionally in _extract_first_image_url_from_html so feed-content
    # paths (source_url=None) are covered as well as source-page paths.
    _INLINE_DECO_CLASS_RE = re.compile(
        r"\bvalign-"  # Sphinx/RST math formula glyphs (e.g. valign-m4, valign-0)
        r"|\bemoji\b"  # emoji sprites from any CDN (class="emoji")
        r"|\bwp-smiley\b"  # WordPress inline smilies
        r"|\bipsEmoji\b",  # Invision Community emoji sprites
        re.IGNORECASE,
    )

    def _extract_first_image_url_from_html(
        self, html_text: str, base_url: str, source_url: str | None = None, allow_extensionless: bool = False
    ) -> str | None:
        for tag_match in self._IMG_TAG_RE.finditer(html_text):
            tag = tag_match.group(0)
            attrs = self._parse_img_attrs(tag)

            # Inline decorative images (math glyphs, emoji sprites) — skip in all
            # contexts, including feed-content paths where source_url is None.
            if self._INLINE_DECO_CLASS_RE.search(attrs.get("class", "")):
                continue
            # Images with percentage-based height (e.g. height="60%") are
            # decorative dividers or CSS-sized banners, not article images.
            if attrs.get("height", "").strip().endswith("%"):
                continue
            # Skip images whose alt/title text flags them as advertisements
            # (e.g. SE Radio's "banner ad that says ...").
            _alt_title = f"{attrs.get('alt', '')} {attrs.get('title', '')}"
            if _alt_title.strip() and self._AD_ALT_PATTERNS.search(_alt_title):
                continue
            # Same avatar-hint check _is_source_image_tag_acceptable applies to a
            # fetched source page — reachable here too (feed-provided body HTML
            # has no fetched source page, so source_url is None and that check
            # below never ran). joanwestenberg's byline avatar had no avatar
            # wording anywhere in its URL, only in alt="…'s avatar" — checked
            # here on the tag's own attributes since candidates aren't resolved
            # to a URL yet at this point in the loop.
            if self._has_avatar_hint(attrs):
                continue
            for image_url in self._collect_img_candidate_urls(attrs, source_url=source_url):
                if not image_url or image_url.startswith("data:"):
                    continue
                resolved = urljoin(base_url, image_url)
                if source_url and not self._is_source_image_tag_acceptable(attrs, resolved):
                    continue
                if self._is_image_url_acceptable(resolved, None, None, allow_extensionless=allow_extensionless, source_url=base_url):
                    return resolved
        return None

    def _extract_logo_with_dimensions_from_feed(self, html_text: str, base_url: str) -> str | None:
        """Scan feed content for logo-URL images that have explicit large dimensions.

        Product/brand logos in press-release feeds are valid lead images even when
        their URL contains "logo" — the publisher's declared width/height signals
        these are intentional content images, not site-chrome icons.
        """
        for tag_match in self._IMG_TAG_RE.finditer(html_text):
            tag = tag_match.group(0)
            attrs = self._parse_img_attrs(tag)
            src = attrs.get("src", "")
            if not src or src.startswith("data:"):
                continue
            resolved = urljoin(base_url, src)
            if not self._LOGO_URL_PATTERNS.search(resolved):
                continue
            if (
                self._TRACKER_URL_PATTERNS.search(resolved)
                or self._looks_like_avatar_url(resolved)
                or self.is_social_icon_url(resolved)
                or self.is_ad_url(resolved)
                or self._PLACEHOLDER_URL_PATTERNS.search(resolved)
            ):
                continue
            if not self._IMAGE_PATH_SUFFIX_RE.search(resolved.split("?")[0].lower()):
                continue
            w = self._parse_positive_int_attr(attrs, "width")
            h = self._parse_positive_int_attr(attrs, "height")
            if w is not None and w >= self._LEAD_IMAGE_MIN_WIDTH and h is not None and h >= self._LEAD_IMAGE_MIN_HEIGHT:
                return resolved
        return None

    def _parse_srcset_urls_descending(self, srcset: str) -> list[str]:
        """Parse a srcset attribute into URLs ranked by descriptor (widest/densest
        first).

        Splitting the whole attribute on every comma (the naive approach) breaks
        on a CDN URL that embeds its own comma-separated transform params before
        the real path — Cloudinary/Substack "image fetch" URLs look like
        ``.../fetch/f_auto,q_auto,fl_progressive:steep/https%3A%2F%2F...png 2x``.
        Found 2026-08-12 (joanwestenberg): naive splitting cut that URL off at
        ``fl_progressive:steep/...``, which `urljoin` then resolved as *relative*
        to the entry's own page — producing a URL under the post's own path that
        404s, and which the avatar heuristics never got a chance to see because
        the true URL was already destroyed.

        A srcset URL never contains whitespace (unescaped spaces would end it,
        per the format), so each candidate can be scanned as one whitespace-
        delimited token — commas and all — with only the *following* descriptor
        being comma-terminated. This mirrors the HTML standard's "parse a
        srcset attribute" algorithm (descriptor scanning respects parens, since
        an `x` descriptor can theoretically carry one)."""
        ranked: list[tuple[float, str]] = []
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
            if not url:
                continue
            score = 0.0
            if descriptor:
                token = descriptor.split()[0].lower() if descriptor.split() else ""
                if token.endswith("w"):
                    try:
                        score = float(token[:-1])
                    except ValueError:
                        score = 0.0
                elif token.endswith("x"):
                    try:
                        score = float(token[:-1]) * 1000.0
                    except ValueError:
                        score = 0.0
            ranked.append((score, url))

        ranked.sort(key=lambda item: item[0], reverse=True)
        return [url for _, url in ranked]

    def _parse_img_attrs(self, tag: str) -> dict[str, str]:
        """Parse an ``<img>`` tag into a lowercased attr-name → unescaped-value dict.

        Consolidates the attribute-scan loop that was copy-pasted across every
        source/feed image extractor."""
        attrs: dict[str, str] = {}
        for attr_match in self._IMG_ATTR_RE.finditer(tag):
            key = attr_match.group(1).strip().lower()
            value = html.unescape((attr_match.group(2) or attr_match.group(3) or attr_match.group(4) or "").strip())
            if key and value:
                attrs[key] = value
        return attrs

    def _iter_acceptable_img_urls(self, attrs: dict[str, str], base_url: str, source_url: str | None = None):
        """Yield resolved, acceptable image URLs from one ``<img>``'s attributes.

        The shared candidate-acceptance inner loop of the source-page scanners
        (preferred-image and gallery): expand lazy/srcset candidates, skip data:/SVG,
        and apply the per-tag and per-URL acceptability checks. Callers add their own
        outer logic (context skipping, scoring, dedup/exclude)."""
        for image_url in self._collect_img_candidate_urls(attrs, source_url=source_url):
            if not image_url or image_url.startswith("data:"):
                continue
            resolved = urljoin(base_url, image_url)
            if urlparse(resolved).path.lower().endswith(".svg"):
                continue
            if not self._is_source_image_tag_acceptable(attrs, resolved):
                continue
            if not self._is_image_url_acceptable(resolved, None, None, allow_extensionless=True, source_url=source_url):
                continue
            yield resolved

    def _collect_img_candidate_urls(self, attrs: dict[str, str], source_url: str | None = None) -> list[str]:
        candidates: list[str] = []
        plugin_candidate_attrs = self._plugin_extra_candidate_attrs(source_url)

        # A scraper that found a smaller picture for this image (a post's thumbnail that links to a different full-size picture)
        # leaves it here, so the list thumbnail comes from it while the post shows the full-size src.
        thumb = attrs.get("data-lectio-thumb")
        if thumb:
            candidates.append(thumb)

        for attr_name in plugin_candidate_attrs:
            value = attrs.get(attr_name)
            if value:
                candidates.append(value)

        for attr_name in (
            "src",
            "data-src",
            "data-lazy-src",
            "data-original",
            "data-image",
        ):
            value = attrs.get(attr_name)
            if value:
                candidates.append(value)

        srcset = attrs.get("srcset") or attrs.get("data-srcset")
        if srcset:
            candidates.extend(self._parse_srcset_urls_descending(srcset))

        deduped: list[str] = []
        seen: set[str] = set()
        for url in candidates:
            normalized = url.strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            deduped.append(normalized)
        return deduped

    def _parse_positive_int_attr(self, attrs: dict[str, str], key: str) -> int | None:
        raw = (attrs.get(key) or "").strip()
        if not raw:
            return None
        m = re.match(r"^([0-9]{1,4})", raw)
        if not m:
            return None
        try:
            value = int(m.group(1))
        except ValueError:
            return None
        return value if value > 0 else None

    def _has_avatar_hint(self, attrs: dict[str, str], resolved_url: str = "") -> bool:
        """True if class/id/alt/title/aria-label/data-testid (or the resolved
        URL) flags this tag as an avatar/headshot. The signal that matters most
        here is textual (a byline avatar's URL rarely says "avatar" — see the
        joanwestenberg case, alt="X's avatar" on a plain wixmp/Cloudinary fetch
        URL with no such words in it), so this checks the tag's own attributes,
        not just the URL path (`_looks_like_avatar_url` is the URL-only check,
        applied separately per candidate once resolved)."""
        combined_hint_text = " ".join(
            [
                attrs.get("class", ""),
                attrs.get("id", ""),
                attrs.get("alt", ""),
                attrs.get("title", ""),
                attrs.get("aria-label", ""),
                attrs.get("data-testid", ""),
                resolved_url,
            ]
        )
        return bool(self._AVATAR_HINT_PATTERNS.search(combined_hint_text))

    def _is_source_image_tag_acceptable(self, attrs: dict[str, str], resolved_url: str) -> bool:
        if self._has_avatar_hint(attrs, resolved_url):
            return False

        # Inline decorative images identified by CSS class:
        # - valign-*: Sphinx/RST inline math formula glyphs (e.g. valign-m4)
        # - emoji / wp-smiley / ipsEmoji: emoji sprites from any CDN (not all
        #   emoji CDNs are in _EMOJI_URL_PATTERNS; class is the reliable signal)
        if self._INLINE_DECO_CLASS_RE.search(attrs.get("class", "")):
            return False

        # Percentage-based height (e.g. height="60%") marks decorative dividers
        # or banner images sized by CSS — not article content images.
        raw_height = attrs.get("height", "").strip()
        if raw_height.endswith("%"):
            return False

        width_attr = self._parse_positive_int_attr(attrs, "width")
        height_attr = self._parse_positive_int_attr(attrs, "height")

        # Explicit tiny dimensions (e.g. width="1" height="1") → tracking/spacer pixel.
        if width_attr is not None and height_attr is not None:
            if width_attr <= 10 and height_attr <= 10:
                return False

        # Reject images whose alt or title text explicitly calls them a logo/icon,
        # even when the URL path doesn't contain those terms — but only when the
        # image lacks explicit qualifying dimensions. An img with declared
        # width/height >= minimums is intentional article content (e.g. "imdb logo"
        # in an article about IMDB piracy); site chrome logos typically have no
        # explicit dimensions or carry them in the URL instead.
        alt_title = f"{attrs.get('alt', '')} {attrs.get('title', '')}".strip()
        # Advertisement banners flag themselves in alt/title text — never article content.
        if alt_title and self._AD_ALT_PATTERNS.search(alt_title):
            return False
        if alt_title and self._LOGO_URL_PATTERNS.search(alt_title):
            _has_qualifying_dims = (
                width_attr is not None
                and width_attr >= self._LEAD_IMAGE_MIN_WIDTH
                and height_attr is not None
                and height_attr >= self._LEAD_IMAGE_MIN_HEIGHT
            )
            if not _has_qualifying_dims:
                return False
        if width_attr is not None and width_attr < self._LEAD_IMAGE_MIN_WIDTH:
            return False
        if height_attr is not None and height_attr < self._LEAD_IMAGE_MIN_HEIGHT:
            return False
        # Square images at small scales are almost always author headshots.
        # Article lead images are virtually never 1:1 aspect ratio at ≤400 px.
        # Exception: WordPress's featured image (wp-post-image) IS the post's own
        # designated image even when square — many podcasts (e.g. se-radio.net) use a
        # square guest photo as the episode featured image.
        _is_featured = bool(self._WEBCOMIC_IMG_CLASS_RE.search(attrs.get("class", "")))
        if not _is_featured and width_attr is not None and height_attr is not None and width_attr == height_attr and width_attr <= 400:
            return False

        # Banner-shaped hero (e.g. PlayStation Blog's 1900x470 "header-image"):
        # the <img> declares no width/height, and its extracted bare src carries
        # no query dims, but its srcset/src resize=W,H reveals a >4:1 ratio.
        # These are site header banners, not article content.
        _bw, _bh = self._banner_dims_from_tag(attrs)
        if _bw and _bh and (_bw / _bh > 4.0 or _bh / _bw > 4.0):
            return False

        # Lazy-loaded site chrome (logos, nav images) uses a data: placeholder src
        # with no srcset and no explicit dimensions. The real URL lives in data-src,
        # but without any sizing signal we can't tell it apart from a logo.
        src_attr = (attrs.get("src") or "").strip()
        if src_attr.startswith("data:"):
            has_srcset = bool(attrs.get("srcset") or attrs.get("data-srcset"))
            if not has_srcset and width_attr is None and height_attr is None:
                return False

        return True

    _TAG_RESIZE_DIMS_RE = re.compile(r"(?:resize|fit)=([0-9]+)(?:%2[Cc]|,)([0-9]+)", re.IGNORECASE)

    def _banner_dims_from_tag(self, attrs: dict[str, str]) -> tuple[int | None, int | None]:
        """Pull the served W,H from a WordPress/Jetpack resize=/fit= hint in the
        tag's src or srcset, so banner-shaped heroes can be rejected even when the
        <img> carries no width/height attributes and the bare src has no query."""
        for val in (attrs.get("src", ""), attrs.get("srcset", ""), attrs.get("data-srcset", "")):
            m = self._TAG_RESIZE_DIMS_RE.search(val or "")
            if m:
                try:
                    return int(m.group(1)), int(m.group(2))
                except ValueError:
                    pass
        return None, None

    def _score_source_image_tag(self, attrs: dict[str, str], resolved_url: str, source_url: str, is_webcomic: bool = False) -> int:
        score = 0

        if is_webcomic:
            img_id = (attrs.get("id") or "").strip()
            if self._WEBCOMIC_IMG_ID_RE.fullmatch(img_id):
                score += 200
            img_class = (attrs.get("class") or "").strip()
            if self._WEBCOMIC_IMG_CLASS_RE.search(img_class):
                score += 80

        class_attr = (attrs.get("class") or "").lower()
        alt_attr = (attrs.get("alt") or "").strip()
        # Fall back to title if alt is empty — some CMS themes use title as the
        # image caption and leave alt blank (e.g. Hugo/Hexo static sites).
        if not alt_attr:
            alt_attr = (attrs.get("title") or "").strip()

        if "hero-image" in class_attr:
            score += 120
        if "hero" in class_attr:
            score += 40
        if any(token in class_attr for token in ("featured", "lead", "article-image", "main-image", "entry-image")):
            score += 30
        if any(token in class_attr for token in ("topic_icon", "topic-icon", "category-icon", "tag-icon")):
            score += 60
        if (attrs.get("fetchpriority") or "").strip().lower() == "high":
            score += 40
        if (attrs.get("data-component-name") or "").strip().lower() == "image":
            score += 20
        if attrs.get("srcset") or attrs.get("data-srcset"):
            score += 10

        if len(alt_attr) >= 40:
            score += 10
        elif len(alt_attr) >= 16:
            score += 5

        # URL path contains keywords typical of article hero/cover images.
        _url_path = resolved_url.lower()
        if any(
            kw in _url_path
            for kw in (
                "/banner",
                "-banner",
                "_banner",
                "/hero",
                "-hero",
                "_hero",
                "/cover",
                "-cover",
                "_cover",
                "/featured",
                "-featured",
                "_featured",
                "/thumbnail",
                "-thumbnail",
            )
        ):
            score += 15

        score += self._plugin_source_score_adjustment(source_url=source_url, attrs=attrs, resolved_url=resolved_url)

        return score

    # cad-comic.com's WordPress theme marks a supporter-exclusive strip with
    # class="single-comic-locked" on its wrapper, and states the unlock date in
    # plain text nearby — confirmed live 2026-09-06 against a real locked strip
    # ("This Comic is Locked ... currently exclusive to $3+ supporters ...
    # Unlocks for everyone in 134 days (January 17, 2027)"). Reported as a lead
    # image failure (a genuinely inaccessible image, not a stale/expired URL)
    # before the actual cause was found.
    _WEBCOMIC_LOCK_RE = re.compile(r'class=["\'][^"\']*\bsingle-comic-locked\b', re.IGNORECASE)
    _WEBCOMIC_UNLOCK_DATE_RE = re.compile(r'class=["\']unlock-date-text["\'][^>]*>\s*\(([^)]+)\)', re.IGNORECASE)

    def _extract_webcomic_lock_until(self, html_text: str) -> float | None:
        """Epoch seconds this webcomic strip unlocks at, or None if it isn't
        locked at all. A locked page whose unlock date doesn't parse (theme
        change, unexpected phrasing) gets a 30-day fallback recheck window
        instead of being treated as permanently unlocked OR permanently
        hidden — the date text is free-form English, not a machine format,
        so this can't be assumed stable long-term.
        """
        if not self._WEBCOMIC_LOCK_RE.search(html_text):
            return None
        m = self._WEBCOMIC_UNLOCK_DATE_RE.search(html_text)
        if m:
            try:
                dt = datetime.strptime(m.group(1).strip(), "%B %d, %Y").replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                pass
        return time.time() + 30 * 86400

    def check_and_cache_webcomic_lock(self, feed_url: str, entry_id: str, entry_link: str) -> None:
        """Detect and persist whether entry_link's webcomic strip is currently
        locked, reusing the page HTML _fetch_source_lead_image already cached
        for the lead image — no extra fetch. hide_locked_comics' render-time
        filter reads entry_lead_images.locked_until directly; comparing it to
        "now" at read time is what lets a strip stop being hidden the moment
        its own stated unlock date passes, with no periodic recheck job."""
        cached = self._source_html_cache.get(entry_link)
        if cached is None:
            return
        _final_url, source_html = cached
        locked_until = self._extract_webcomic_lock_until(source_html)
        try:
            with self._get_meta_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO entry_lead_images (feed_url, entry_id, image_url, fetched_at, locked_until)
                    VALUES (?, ?, NULL, ?, ?)
                    ON CONFLICT(feed_url, entry_id) DO UPDATE SET locked_until = excluded.locked_until
                    """,
                    (feed_url, entry_id, time.time(), locked_until),
                )
        except Exception:
            # A swallowed failure here isn't neutral: detection already ran (the
            # locked_until value is known), so silently dropping the write just
            # means the render-time filter shows a locked strip it should have
            # hidden, with nothing logged to explain why. Logged, not retried --
            # the next open re-derives locked_until from the same cached HTML
            # (or a fresh fetch) and tries the write again.
            LOGGER.exception("[hide-locked-comics] failed to persist locked_until feed=%s entry=%s", feed_url, entry_id)

    def get_locked_until(self, feed_url: str, entry_id: str) -> float | None:
        """Epoch seconds this entry's webcomic strip unlocks at, or None if it
        was never detected as locked. Single-row counterpart to the batch map
        list_entries_for_feeds loads for a whole view — fine here since the
        entry pane only ever looks up one entry at a time."""
        try:
            with self._get_meta_connection() as conn:
                row = conn.execute(
                    "SELECT locked_until FROM entry_lead_images WHERE feed_url = ? AND entry_id = ? AND locked_until IS NOT NULL",
                    (feed_url, entry_id),
                ).fetchone()
            return float(row[0]) if row else None
        except Exception:
            return None

    def _in_open_author_context(self, context_before: str) -> bool:
        """Whether an author/bio/byline element in the text before an <img> is still open at the img — a headshot.

        One that closed first is a sibling: an ``<address class="article-author">`` before the article figure, or a WordPress
        ``<span class="byline">…</span>`` a few hundred characters above the post's first image (dorktower.com, 2026-09-28,
        whose every comic was being skipped as the author's photo)."""
        for m in self._AUTHOR_CONTEXT_RE.finditer(context_before):
            tag_start = context_before.rfind("<", 0, m.start())
            name = re.match(r"<([a-z][a-z0-9]*)", context_before[tag_start:], re.IGNORECASE) if tag_start != -1 else None
            if not name:
                return True  # can't tell what element it is: keep treating it as a headshot container
            tag = re.escape(name.group(1))
            after = context_before[m.end() :]
            opens = len(re.findall(rf"<{tag}\b", after, re.IGNORECASE))
            closes = len(re.findall(rf"</{tag}\s*>", after, re.IGNORECASE))
            if closes <= opens:
                return True
        return False

    def _extract_webcomic_panel_image(self, html_text: str, base_url: str, source_url: str) -> str | None:
        """Return the main comic-panel image for a webcomic source page, or None.

        Scans for an <img> whose id/class marks it as the comic panel (e.g.
        ComicControl's id="cc-comic", SMBC's, etc.). This is the webcomic's lead
        image and must outrank og:image, which on many webcomic CMSes is a single
        generic site banner repeated on every page.
        """
        # Drop related/recent/Query-Loop post listings first: WordPress webcomic
        # themes embed grids of OTHER posts whose thumbnails also carry the
        # comic/featured classes, and the greedy first-match below would otherwise
        # return a sibling post's image (e.g. karlkerschl.com's featured-posts row).
        html_text = self._strip_social_link_images(self._strip_related_post_blocks(html_text))
        # Then site chrome. A comic-ish class on an <img> is not evidence when the
        # img sits in a nav menu or a sidebar widget — see _WEBCOMIC_CHROME_OPEN_RE.
        html_text = self._strip_balanced_containers(html_text, self._WEBCOMIC_CHROME_OPEN_RE)

        # A container marked as the comic outranks anything the img's own
        # attributes say: most CMSes wrap the panel and leave the <img> bare.
        # Inside such a container the first acceptable image IS the panel, so no
        # id/class test is applied to the img at all.
        for inner in self._iter_balanced_containers(html_text, self._WEBCOMIC_CONTAINER_OPEN_RE):
            for tag_match in self._IMG_TAG_RE.finditer(inner):
                attrs = self._parse_img_attrs(tag_match.group(0))
                resolved = self._first_acceptable_img_url(attrs, base_url, source_url)
                if resolved:
                    return resolved

        for tag_match in self._IMG_TAG_RE.finditer(html_text):
            tag = tag_match.group(0)
            attrs = self._parse_img_attrs(tag)
            img_id = (attrs.get("id") or "").strip()
            img_class = (attrs.get("class") or "").strip()
            if not (self._WEBCOMIC_IMG_ID_RE.fullmatch(img_id) or self._WEBCOMIC_IMG_CLASS_RE.search(img_class)):
                continue
            resolved = self._first_acceptable_img_url(attrs, base_url, source_url)
            if resolved:
                return resolved
        return None

    def _first_acceptable_img_url(self, attrs: dict, base_url: str, source_url: str) -> str | None:
        """First candidate URL on this <img> that survives the acceptability rules."""
        for image_url in self._collect_img_candidate_urls(attrs, source_url=source_url):
            if not image_url or image_url.startswith("data:"):
                continue
            resolved = urljoin(base_url, image_url)
            if urlparse(resolved).path.lower().endswith(".svg"):
                continue
            if self._is_image_url_acceptable(resolved, None, None, allow_extensionless=True, source_url=source_url):
                return resolved
        return None

    def _extract_preferred_source_image_url(self, html_text: str, base_url: str, source_url: str, is_webcomic: bool = False) -> str | None:
        url, _ = self._extract_preferred_source_image_data(html_text, base_url, source_url, is_webcomic=is_webcomic)
        return url

    def _extract_preferred_source_image_data(
        self, html_text: str, base_url: str, source_url: str, is_webcomic: bool = False
    ) -> tuple[str | None, str | None]:
        """Like _extract_preferred_source_image_url but also returns the winning img's alt text."""
        # Drop related/recent-post containers so a sibling post's thumbnail can't
        # win when the article itself has no og:image or hero image of its own.
        html_text = self._strip_social_link_images(self._strip_related_post_blocks(html_text))
        best_url: str | None = None
        best_alt: str | None = None
        best_score = -1
        _found_first = False  # tracks whether the first valid candidate has been scored

        for tag_match in self._IMG_TAG_RE.finditer(html_text):
            attrs = self._parse_img_attrs(tag_match.group(0))
            # WordPress's featured image (wp-post-image) IS the article's own image
            # by definition, so trust it even when it sits next to site chrome — some
            # themes (e.g. se-radio.net's Megaphone) render the featured image right
            # after the nav menu, which would otherwise trip the chrome skip below.
            _is_featured = bool(self._WEBCOMIC_IMG_CLASS_RE.search(attrs.get("class", "")))
            # Skip images inside author/speaker/bio sections — they are headshots.
            # Skip images inside site-chrome branding elements (logo, nav header).
            context_before = html_text[max(0, tag_match.start() - 500) : tag_match.start()]
            if not _is_featured and self._in_open_author_context(context_before):
                continue
            if not _is_featured and self._SITE_CHROME_CONTEXT_RE.search(context_before):
                continue

            for resolved in self._iter_acceptable_img_urls(attrs, base_url, source_url):
                # Prefer <source type="image/webp"> from an enclosing <picture> element.
                # The webp source is the browser's preferred format for this image and
                # often carries a larger srcset than the fallback <img src>.
                _pre_ctx = html_text[max(0, tag_match.start() - 600) : tag_match.start()]
                _pic_pos = _pre_ctx.rfind("<picture")
                if _pic_pos != -1:
                    _wm = self._WEBP_SOURCE_SRCSET_RE.search(_pre_ctx[_pic_pos:])
                    if _wm:
                        _wsrcset = _wm.group(1) or _wm.group(2)
                        for _wu in self._parse_srcset_urls_descending(_wsrcset):
                            if not _wu or _wu.startswith("data:"):
                                continue
                            _wr = urljoin(base_url, _wu)
                            if self._is_image_url_acceptable(_wr, None, None, allow_extensionless=True):
                                resolved = _wr
                                break

                score = self._score_source_image_tag(attrs, resolved, source_url, is_webcomic=is_webcomic)
                # First valid image in the document gets a position bonus — publishers
                # typically place the primary article image first.
                if not _found_first:
                    score += 10
                    _found_first = True
                if score > best_score:
                    best_score = score
                    best_url = resolved
                    _alt = (attrs.get("alt") or attrs.get("title") or "").strip()
                    best_alt = _alt if _alt else None

        if best_url and best_score >= 0:
            return best_url, best_alt
        return None, None

    def extract_source_gallery_urls(self, entry_link: str, exclude_urls: set[str] | None = None, limit: int = 20) -> list[str]:
        """Return all acceptable article images from a cached source page, in order.

        For feeds whose body carries no inline images (e.g. paizo blog) the full
        article's images live only on the source page. This collects them — applying
        the same author/site-chrome/related-block/junk filters as the lead-image
        scraper — so the caller can inject them into the entry body. Reads only the
        already-fetched ``_source_html_cache`` (no network here); returns [] on a
        cache miss so the caller can prime it in the background and fill in later."""
        cached = self._source_html_cache.get(entry_link)
        if cached is None:
            return []
        base_url, html_text = cached
        html_text = self._strip_related_post_blocks(html_text)
        exclude_paths = {urlparse(u).path for u in (exclude_urls or set()) if u}
        results: list[str] = []
        seen: set[str] = set()
        entry_path = urlparse(entry_link).path.rstrip("/").lower()
        for tag_match in self._IMG_TAG_RE.finditer(html_text):
            context_before = html_text[max(0, tag_match.start() - 500) : tag_match.start()]
            if self._in_open_author_context(context_before) or self._SITE_CHROME_CONTEXT_RE.search(context_before):
                continue
            attrs = self._parse_img_attrs(tag_match.group(0))
            tag_urls: list[str] = []
            for resolved in self._iter_acceptable_img_urls(attrs, base_url, entry_link):
                if resolved in seen or urlparse(resolved).path in exclude_paths:
                    continue
                # Honour the plugins' verdict here too. They only ever fed the
                # lead-image *scorer*, so a host a plugin scores as chrome
                # (tinyview's skeleton GIF, wordmark and icons8 buttons all live
                # on assets.tinyview.com) sailed straight into the gallery, which
                # takes everything acceptable rather than ranking it.
                if (
                    self._plugin_source_score_adjustment(source_url=entry_link, attrs=attrs, resolved_url=resolved)
                    <= self._PLUGIN_CHROME_SCORE
                ):
                    continue
                tag_urls.append(resolved)
            if not tag_urls:
                continue
            # One URL per <img>, but prefer the copy filed under THIS post.
            # tinyview gives a panel two addresses — the dated
            # /<comic>/<yyyy>/<mm>/<dd>/<slug>/<panel>.jpg (200) and a bare
            # /<comic>/<panel>.jpg (404) — and which one lands in `src` varies
            # between panels of the same strip. Taking the first acceptable URL
            # therefore injected dead images for some panels and not others: a
            # 3-panel strip rendered as one frame, its neighbour rendered whole.
            # _drop_duplicate_basenames below cannot repair that, because it only
            # sees the single URL this loop kept.
            chosen = next(
                (u for u in tag_urls if entry_path and urlparse(u).path.lower().startswith(entry_path + "/")),
                tag_urls[0],
            )
            seen.add(chosen)
            results.append(chosen)
            if len(results) >= limit:
                break
        return self._drop_duplicate_basenames(results, entry_link)[:limit]

    # A plugin scoring a URL this low is calling it site chrome, not a candidate
    # to rank lower. Well below any legitimate demotion.
    _PLUGIN_CHROME_SCORE = -100

    def _drop_duplicate_basenames(self, urls: list[str], entry_link: str) -> list[str]:
        """Collapse candidates that repeat a filename under different paths.

        Server-rendered apps often emit the same image twice — once at its real
        location and once at a fallback path that 404s. tinyview ships both
        ``/<comic>/<yyyy>/<mm>/<dd>/<slug>/IMG_5657-compressed.jpeg`` (200) and
        ``/<comic>/IMG_5657-compressed.jpeg`` (404) for the same panel, so half
        the injected gallery rendered as broken images.

        Which one is real can't be known without fetching, but it can be inferred:
        prefer the URL whose path contains the entry's own slug, since that is
        the copy filed under this post. Falls back to first-seen order, so a site
        without that pattern is unaffected.
        """
        entry_path = urlparse(entry_link).path.rstrip("/").lower()
        by_name: dict[str, list[str]] = {}
        for u in urls:
            name = urlparse(u).path.rsplit("/", 1)[-1].lower()
            by_name.setdefault(name, []).append(u)
        dropped = set()
        for name, group in by_name.items():
            if len(group) < 2 or not name:
                continue
            # Match the entry's whole PATH, not just its last segment. Matching
            # the slug alone accepted either copy here, because tinyview names
            # the panels after the strip: the slug "blizzard" is inside
            # dog_blizzard2.jpg as well as inside the dated directory, so the
            # 404 copy satisfied the test whenever it happened to come first.
            preferred = next(
                (g for g in group if entry_path and urlparse(g).path.lower().startswith(entry_path + "/")),
                group[0],
            )
            dropped.update(g for g in group if g != preferred)
        return [u for u in urls if u not in dropped]

    def fetch_source_html_now(self, entry_link: str) -> tuple[str, str] | None:
        """``(base_url, html_text)`` for a source page, fetching it when the
        session cache has no copy.

        **Synchronous**, so callers on the render path must be narrow — this is
        for the cases where the page is the only place the article's real
        content exists and deferring to the next open would show the wrong
        thing now (see _inject_tapas_episode_panels). Everything that merely
        *enriches* an entry should use queue_source_html_fetch instead.
        """
        cached = self._source_html_cache.get(entry_link)
        if cached:
            return cached
        result = self._fetch_page_html(entry_link)
        if not result:
            return None
        source_html, final_url, _ = result
        self._source_html_cache[entry_link] = (final_url, source_html)
        self._source_html_cache.move_to_end(entry_link)
        if len(self._source_html_cache) > self._SOURCE_HTML_CACHE_MAX:
            self._source_html_cache.popitem(last=False)
        return (final_url, source_html)

    def get_cached_source_html(self, entry_link: str) -> tuple[str, str] | None:
        """Return ``(base_url, html_text)`` for a source page already in the cache,
        or ``None`` on a miss. Network-free — the caller primes the cache via
        ``queue_source_html_fetch`` and fills in on a later open."""
        return self._source_html_cache.get(entry_link)

    def _extract_css_background_image_url(self, html_text: str, base_url: str) -> str | None:
        """Return the first acceptable CSS background-image URL found in inline style attributes."""
        for m in self._CSS_BG_IMAGE_RE.finditer(html_text):
            raw = m.group(1).strip()
            if not raw or raw.startswith("data:"):
                continue
            resolved = urljoin(base_url, raw)
            if self._is_image_url_acceptable(resolved, None, None):
                return resolved
        return None

    def _extract_preloaded_image_url(self, html_text: str, base_url: str) -> str | None:
        for tag_match in self._LINK_TAG_RE.finditer(html_text):
            tag = tag_match.group(0)
            attrs = self._parse_img_attrs(tag)

            rel_attr = (attrs.get("rel") or "").lower()
            as_attr = (attrs.get("as") or "").lower()
            if "preload" not in rel_attr or as_attr != "image":
                continue

            candidates: list[str] = []
            href = attrs.get("href")
            if href:
                candidates.append(href)

            image_srcset = attrs.get("imagesrcset")
            if image_srcset:
                candidates.extend(self._parse_srcset_urls_descending(image_srcset))

            for candidate in candidates:
                if not candidate or candidate.startswith("data:"):
                    continue
                resolved = urljoin(base_url, candidate)
                if self._is_image_url_acceptable(resolved, None, None):
                    return resolved

        return None

    def _extract_og_image_dimensions(self, html_text: str) -> tuple[int | None, int | None]:
        width: int | None = None
        height: int | None = None
        for pattern in (self._OG_IMAGE_WIDTH_RE, self._OG_IMAGE_WIDTH_RE_REVERSED):
            m = pattern.search(html_text)
            if m:
                try:
                    width = int(m.group(1))
                except ValueError:
                    pass
                break
        for pattern in (self._OG_IMAGE_HEIGHT_RE, self._OG_IMAGE_HEIGHT_RE_REVERSED):
            m = pattern.search(html_text)
            if m:
                try:
                    height = int(m.group(1))
                except ValueError:
                    pass
                break
        return width, height

    def _should_bypass_cached_url(self, *, entry_link: str, cached_url: str) -> bool:
        for plugin in self._plugins:
            try:
                if plugin.should_bypass_cached_url(entry_link=entry_link, cached_url=cached_url):
                    return True
            except Exception:
                continue
        return False

    def _plugin_cheap_thumbnail_url(self, entry_link: str) -> str | None:
        """A deterministic, network-free preferred thumbnail from any plugin that
        offers one (only plugins that build a URL from the link — e.g. Standard
        Ebooks covers — implement ``cheap_preferred_thumbnail_url``). Safe to call
        on the posts-list fast path; plugins doing network I/O don't participate."""
        if not entry_link:
            return None
        for plugin in self._plugins:
            fn = getattr(plugin, "cheap_preferred_thumbnail_url", None)
            if fn is None:
                continue
            try:
                url = fn(entry_link=entry_link)
            except Exception:
                continue
            if url:
                return url
        return None

    def _plugin_extra_candidate_attrs(self, source_url: str | None) -> tuple[str, ...]:
        if not source_url:
            return ()

        attrs: list[str] = []
        seen: set[str] = set()
        for plugin in self._plugins:
            try:
                extra = plugin.extra_candidate_attrs(source_url=source_url)
            except Exception:
                continue
            for attr_name in extra:
                normalized = attr_name.strip().lower()
                if not normalized or normalized in seen:
                    continue
                seen.add(normalized)
                attrs.append(normalized)
        return tuple(attrs)

    def _plugin_source_score_adjustment(self, *, source_url: str, attrs: dict[str, str], resolved_url: str) -> int:
        total = 0
        for plugin in self._plugins:
            try:
                total += int(plugin.source_score_adjustment(source_url=source_url, attrs=attrs, resolved_url=resolved_url))
            except Exception:
                continue
        return total

    def _plugin_fallback_lead_image_url(self, *, entry_link: str, content_html: str | None, summary: str | None) -> str | None:
        for plugin in self._plugins:
            try:
                candidate = plugin.fallback_lead_image_url(entry_link=entry_link, content_html=content_html, summary=summary)
            except Exception:
                continue
            if candidate:
                # Plugins fetch og:image themselves and trust what the page
                # says — but an age-gated/redesigned page can serve the SITE
                # LOGO as og:image (therockcocks logo.png, 2026-07-10).
                # Validate like any other candidate; storing nothing lets the
                # render-time gate retry later instead of caching a logo.
                if not self._is_image_url_acceptable(candidate, None, None, allow_extensionless=True):
                    continue
                return candidate
        return None

    def _plugin_should_skip_source_lookup(self, *, entry_link: str) -> bool:
        """Returns True if any plugin requests that source-page lookup be skipped entirely."""
        for plugin in self._plugins:
            try:
                if getattr(plugin, "should_skip_source_lookup", lambda **kw: False)(entry_link=entry_link):
                    return True
            except Exception:
                continue
        return False

    def _plugin_trusts_image_filename(self, image_url: str) -> bool:
        """True when a plugin says this URL's filename carries no ad-slot signal (optional plugin hook)."""
        return any(getattr(plugin, "trusts_image_filename", lambda _u: False)(image_url) for plugin in self._plugins)

    def _is_image_url_acceptable(
        self,
        image_url: str,
        width: int | None,
        height: int | None,
        *,
        allow_extensionless: bool = False,
        skip_logo_patterns: bool = False,
        source_url: str | None = None,
    ) -> bool:
        # Sanitized inline-SVG data URIs (from services.svg_sanitize, e.g. a
        # per-feed plugin's hero SVG) are trusted and carry no remote host to vet —
        # unless they're an icon-classed UI glyph (e.g. a cached download icon),
        # which we reject so the entry re-resolves to real art.
        if image_url.startswith("data:image/svg+xml,"):
            try:
                _decoded = unquote(image_url[len("data:image/svg+xml,") :])
            except Exception:
                _decoded = image_url
            _open = self._SVG_OPEN_RE.search(_decoded)
            if self._SVG_ICON_CLASS_RE.search(_decoded) or (_open and self._SVG_BACKDROP_CLASS_RE.search(_open.group(0))):
                return False
            return True
        # Reject URLs carrying an unresolved client-side template placeholder —
        # ${...} (JS template literal) or {{...}} (mustache/Angular/Vue); bare
        # {token} is deliberately not matched (single braces appear in some real
        # URLs). Some pages (e.g. c-sharpcorner) ship an inline <img> template
        # like src="${challenge.MinorCategoryImage}" that the body scanner would
        # otherwise scrape, yielding a URL the browser can't load (→ thumb flicker).
        if self._TEMPLATE_PLACEHOLDER_RE.search(image_url):
            return False
        parsed = urlparse(image_url)
        if parsed.scheme not in {"http", "https"}:
            return False
        # Query-string dimensions (Shopify/Jetpack-style ?width=&height=) are
        # authoritative for this specific request when present, resolved before
        # any filename-based dimension sniffing runs below (_TINY_DIM_RE and the
        # later path-dimension scan) so neither can second-guess them. Both scan
        # for a bare WxH token in the PATH, and a crop-preset name like Shopify's
        # "_4x3_"/"_4x5_" (aspect ratio, not pixels) reads as a literal 4x3 or
        # 4x5 image — tiny enough for _TINY_DIM_RE to reject outright. Confirmed
        # live on gamersguildusa.com: an og:image already sized 600x500 by its
        # own ?width=&height= was rejected this way, and the body-scan fallback
        # that kicked in instead (combined with an unstripped "recent posts"
        # widget, fixed separately) picked a different, unrelated post's image.
        if width is None or height is None:
            _early_query = parsed.query.lower()
            _qw = _qh = None
            for _m in re.finditer(r"(?:^|&)(?:w|width)=([0-9]{1,4})(?:&|$)", _early_query):
                try:
                    _qw = int(_m.group(1))
                except ValueError:
                    pass
                break
            for _m in re.finditer(r"(?:^|&)(?:h|height)=([0-9]{1,4})(?:&|$)", _early_query):
                try:
                    _qh = int(_m.group(1))
                except ValueError:
                    pass
                break
            if _qw is not None and _qh is not None:
                width, height = _qw, _qh
        # DeviantArt's image CDN (wixmp) serves authoritative deviation images via
        # long auto-generated filenames/UUIDs that trip the junk/avatar/ad heuristics
        # with false positives (e.g. "…profile…" in a title, "ad87" in a UUID). We
        # only ever pass it API-provided content images, so trust the host.
        _nl = parsed.netloc.lower()
        if _nl == "wixmp.com" or _nl.endswith(".wixmp.com"):
            return True
        # An image hosted under the post's own URL directory is the post's own
        # asset, not site chrome — so a content hero named "…-logo.png" (e.g. a
        # product logo that IS the article image) must not be dropped by the
        # logo filter. Site logos live at the site root or on a shared CDN, not
        # under a specific post path, so this stays narrow.
        if source_url and not skip_logo_patterns:
            try:
                _su = urlparse(source_url)
                _su_dir = _su.path if _su.path.endswith("/") else _su.path.rsplit("/", 1)[0] + "/"
                if _su.netloc == parsed.netloc and len(_su_dir) > 1 and parsed.path.startswith(_su_dir):
                    skip_logo_patterns = True
            except ValueError:
                pass
        # Name-based heuristics are meaningless against a machine-generated
        # filename and can only produce false positives there — see
        # _UUID_BASENAME_RE. Path- and dimension-based checks still apply.
        opaque_name = bool(self._UUID_BASENAME_RE.search(parsed.path.rsplit("/", 1)[-1]))
        if (
            self._TRACKER_URL_PATTERNS.search(parsed.netloc)
            or self._TRACKER_URL_PATTERNS.search(parsed.path)
            or self._TRACKER_URL_PATTERNS.search(image_url)
        ):
            return False
        # Match host+path only (not the query string) so a non-emoji asset with
        # e.g. "?ref=twemoji" in its query isn't mistaken for an emoji sprite.
        if self._EMOJI_URL_PATTERNS.search(parsed.netloc + parsed.path):
            return False
        if self.is_social_icon_url(image_url) or self.is_ad_url(image_url):
            return False
        # Blogger re-serves an external image through lh3.googleusercontent.com/
        # blogger_img_proxy/…, and that proxy answers 429 with an HTML body when
        # hotlinked — so it is useless as a thumbnail source. The image it proxies
        # is in the post anyway (darryl-cunningham's comic panels sit on Flickr
        # and load fine), so skipping the wrapper picks the real one.
        if self._BLOGGER_PROXY_RE.search(parsed.netloc + parsed.path):
            return False
        if self._looks_like_avatar_url(parsed.path):
            return False
        if parsed.netloc.lower() in self._FORGE_AVATAR_HOSTS and self._FORGE_AVATAR_PATH_RE.match(parsed.path or ""):
            return False
        if self._SITE_CHROME_PATH_PATTERNS.search(parsed.path):
            return False
        if self._SITE_CHROME_DOMAIN_PATTERNS.search(parsed.netloc):
            return False
        # Skip once real dimensions are already known (declared or resolved from
        # the query string above) — a filename token this scans for is only
        # meaningful as a dimension guess when nothing more authoritative exists.
        if width is None or height is None:
            _path_no_qs = parsed.path.lower()
            for _m in self._TINY_DIM_RE.finditer(_path_no_qs):
                try:
                    if int(_m.group(1)) <= 10 and int(_m.group(2)) <= 10:
                        # ...unless a real, large dimension appears elsewhere in
                        # the same path — an aspect-ratio crop-preset token like
                        # "_4x5_"/"_4x3_" reads as 4x5/4x3 pixels here, but a
                        # served-size token later in the same filename
                        # ("..._4x5_...600x600.png") says the actual image is
                        # nowhere near that tiny. Same reasoning the later
                        # small-vs-large path scan already applies; this earlier,
                        # stricter check just wasn't wired to it.
                        if not any(
                            int(_lg.group(1)) >= self._LEAD_IMAGE_MIN_WIDTH and int(_lg.group(2)) >= self._LEAD_IMAGE_MIN_HEIGHT
                            for _lg in list(self._URL_DIMENSION_RE.finditer(_path_no_qs))
                            + list(self._PATH_SIZE_SEGMENT_RE.finditer(_path_no_qs))
                        ):
                            return False
                except ValueError:
                    pass

        if not skip_logo_patterns and self._LOGO_URL_PATTERNS.search(image_url):
            # Allow logo-pattern URLs when the path encodes a large enough dimension —
            # publisher-sized content images are valid even when "logo" appears in the name.
            _lp_path = image_url.split("?")[0]
            _lp_has_large_dims = False
            # NxN pattern (e.g. "750x476"). Extreme aspect ratios (wider than 4:1
            # or taller than 1:4) are wordmark/banner logos, not article content —
            # e.g. SE Radio's "logo-color-600x100" (6:1) or "site-logo-200x1500"
            # (1:7.5).  Require both a large dimension and a content-like ratio.
            for _m in self._URL_DIMENSION_RE.finditer(_lp_path):
                try:
                    _lpw, _lph = int(_m.group(1)), int(_m.group(2))
                    if _lpw >= self._LEAD_IMAGE_MIN_WIDTH and _lph >= self._LEAD_IMAGE_MIN_HEIGHT and 0.25 <= _lpw / _lph <= 4.0:
                        _lp_has_large_dims = True
                        break
                except ValueError, ZeroDivisionError:
                    pass
            # Width-only hint (e.g. "1000w") — WordPress responsive-image naming
            if not _lp_has_large_dims:
                for _m in self._URL_WIDTH_HINT_RE.finditer(_lp_path):
                    try:
                        if int(_m.group(1)) >= self._LEAD_IMAGE_MIN_WIDTH:
                            _lp_has_large_dims = True
                            break
                    except ValueError:
                        pass
            # WordPress ?fit=W%2CH (URL-encoded comma) and w=/width= query-string hints
            if not _lp_has_large_dims:
                _lp_qs = parsed.query
                for _m in re.finditer(r"(?:^|&)fit=([0-9]+)(?:%2[Cc]|,)([0-9]+)(?:&|$)", _lp_qs, re.IGNORECASE):
                    try:
                        if int(_m.group(1)) >= self._LEAD_IMAGE_MIN_WIDTH and int(_m.group(2)) >= self._LEAD_IMAGE_MIN_HEIGHT:
                            _lp_has_large_dims = True
                            break
                    except ValueError:
                        pass
            if not _lp_has_large_dims:
                for _m in re.finditer(r"(?:^|&)(?:w|width)=([0-9]{1,4})(?:&|$)", parsed.query, re.IGNORECASE):
                    try:
                        if int(_m.group(1)) >= self._LEAD_IMAGE_MIN_WIDTH:
                            _lp_has_large_dims = True
                            break
                    except ValueError:
                        pass
            if not _lp_has_large_dims:
                return False
        if self._PLACEHOLDER_URL_PATTERNS.search(image_url):
            # …unless the markup declares real dimensions for it. A spacer or a
            # spinner is tiny and undeclared; an image the page sizes at 640x360
            # is what the page means to show, whatever it is called. Full Circle
            # Magazine names its genuine podcast cover art
            # covers/podcasts/fallback.webp — "fallback" as in "the art we use
            # when an episode has none of its own", not a placeholder graphic —
            # and every podcast episode lost its image to this rule.
            #
            # Same escape hatch the logo/alt check above already uses, and for
            # the same reason: declared dimensions are the page asserting intent.
            # The bar is HERO SCALE, not merely "above the floor". WordPress's
            # s0.wp.com/i/blank.jpg is a 200x200 white box that clears the bare
            # minimums, so admitting anything at-or-above them would let the
            # canonical placeholder back in — which is what the existing
            # regression test for that image immediately caught.
            _placeholder_has_real_dims = (
                width is not None
                and width >= self._PLACEHOLDER_OVERRIDE_MIN_WIDTH
                and height is not None
                and height >= self._PLACEHOLDER_OVERRIDE_MIN_HEIGHT
            )
            if not _placeholder_has_real_dims:
                return False
        # Advertisement images (e.g. .../Cert-ad1.png) are never article content.
        # Checked against the path so query strings can't introduce false matches.
        # Directory always, filename only when it carries naming signal. The
        # pattern does two jobs — `/ads/` names a directory, `[-_]ad[0-9]` names
        # a file — and only the second one misreads a UUID.
        _ad_dir, _, _ad_name = parsed.path.rpartition("/")
        if self._AD_URL_PATTERNS.search(_ad_dir + "/"):
            return False
        if not opaque_name and self._AD_URL_PATTERNS.search("/" + _ad_name) and not self._plugin_trusts_image_filename(image_url):
            return False

        path = parsed.path.lower()
        query = parsed.query.lower()
        looks_like_image_url = bool(self._IMAGE_PATH_SUFFIX_RE.search(path))
        has_image_hint_in_query = any(marker in query for marker in ("format=", "fm=", "image=", "img=", "ext="))
        if not looks_like_image_url and not has_image_hint_in_query and width is None and height is None:
            if not allow_extensionless:
                return False

        if width is None or height is None:
            query_w: int | None = None
            query_h: int | None = None
            for m in re.finditer(r"(?:^|&)(?:w|width)=([0-9]{1,4})(?:&|$)", query):
                try:
                    query_w = int(m.group(1))
                except ValueError:
                    continue
                break
            for m in re.finditer(r"(?:^|&)(?:h|height)=([0-9]{1,4})(?:&|$)", query):
                try:
                    query_h = int(m.group(1))
                except ValueError:
                    continue
                break
            if query_w is not None and query_w < self._LEAD_IMAGE_MIN_WIDTH:
                return False
            if query_h is not None and query_h < self._LEAD_IMAGE_MIN_HEIGHT:
                return False
            # Jetpack/WP CDN: resize=W,H / fit=W,H (comma or %2C) specify the exact
            # served dimensions — they override filename-embedded dimensions. Reject
            # when a dimension is below minimum, OR when the ratio is banner-shaped
            # (wider than 4:1 / taller than 1:4) — those are site-wide promo banners,
            # not article content, e.g. PlayStation Blog's 1900x470 featured banners.
            for _rm in re.finditer(r"(?:^|&)(?:resize|fit)=([0-9]+)(?:%2[Cc]|,)([0-9]+)(?:&|$)", query, re.IGNORECASE):
                try:
                    _rw, _rh = int(_rm.group(1)), int(_rm.group(2))
                    if _rw < self._LEAD_IMAGE_MIN_WIDTH or _rh < self._LEAD_IMAGE_MIN_HEIGHT:
                        return False
                    if _rh and (_rw / _rh > 4.0 or _rh / _rw > 4.0):
                        return False
                except ValueError, ZeroDivisionError:
                    pass
                break

        if width is None or height is None:
            url_path_no_query = image_url.split("?")[0]
            # Skip URL-dimension filtering for paths that are specifically
            # content/download thumbnail directories — their small dimensions
            # are intentional and they represent the article's primary image.
            _is_download_thumb = bool(re.search(r"/(?:download|file|product|entry)?thumbs?(?:nail)?s?/", url_path_no_query, re.IGNORECASE))
            _url_has_large_dim = False
            _url_has_small_dim = False
            _dim_matches = list(self._URL_DIMENSION_RE.finditer(url_path_no_query))
            _dim_matches += list(self._PATH_SIZE_SEGMENT_RE.finditer(url_path_no_query))
            for m in _dim_matches:
                try:
                    w, h = int(m.group(1)), int(m.group(2))
                    if w >= self._LEAD_IMAGE_MIN_WIDTH and h >= self._LEAD_IMAGE_MIN_HEIGHT:
                        _url_has_large_dim = True
                    elif not _is_download_thumb and (w < self._LEAD_IMAGE_MIN_WIDTH or h < self._LEAD_IMAGE_MIN_HEIGHT):
                        _url_has_small_dim = True
                except ValueError:
                    pass
            # Only reject for small dims when no large dim exists to counteract —
            # e.g. "16x9" format markers don't disqualify "image-1200x675.jpg".
            if _url_has_small_dim and not _url_has_large_dim:
                return False
            # Substack CDN and similar: ,w_N,h_N, path parameters.
            for mw in self._PATH_WIDTH_RE.finditer(url_path_no_query):
                try:
                    if int(mw.group(1)) < self._LEAD_IMAGE_MIN_WIDTH:
                        return False
                except ValueError:
                    pass
            for mh in self._PATH_HEIGHT_RE.finditer(url_path_no_query):
                try:
                    if int(mh.group(1)) < self._LEAD_IMAGE_MIN_HEIGHT:
                        return False
                except ValueError:
                    pass
        if width is not None and width < self._LEAD_IMAGE_MIN_WIDTH:
            return False
        if height is not None and height < self._LEAD_IMAGE_MIN_HEIGHT:
            return False
        return True

    # Minimum for og:image — matches _LEAD_IMAGE_MIN_WIDTH so that square app
    # icons (e.g. 200×200 declared via og:image:width/height) are not blocked.
    _OG_IMAGE_MIN_WIDTH = 200
    _OG_IMAGE_MIN_HEIGHT = 150

    def _extract_meta_image_url_from_html(self, html_text: str, base_url: str) -> str | None:
        og_width, og_height = self._extract_og_image_dimensions(html_text)
        for pattern in (self._OG_IMAGE_RE, self._OG_IMAGE_RE_REVERSED):
            match = pattern.search(html_text)
            if not match:
                continue
            image_url = html.unescape(match.group(1).strip())
            if not image_url or image_url.startswith("data:"):
                continue
            resolved = urljoin(base_url, image_url)
            if not self._is_image_url_acceptable(resolved, og_width, og_height, allow_extensionless=True, skip_logo_patterns=True):
                continue
            if og_width is not None and og_width < self._OG_IMAGE_MIN_WIDTH:
                continue
            if og_height is not None and og_height < self._OG_IMAGE_MIN_HEIGHT:
                continue
            return resolved
        return None

    def _extract_linked_image_url_from_html(self, html_text: str, base_url: str) -> str | None:
        matches = self._HREF_IMAGE_RE.findall(html_text)
        if not matches:
            return None

        prioritized = sorted(
            (html.unescape(match.strip()) for match in matches if match and not match.startswith("data:")),
            key=lambda url: 0 if ("thumbnail" in url.lower() or "cover" in url.lower()) else 1,
        )
        for raw_url in prioritized:
            resolved = urljoin(base_url, raw_url)
            if self._is_image_url_acceptable(resolved, None, None):
                return resolved
        return None

    def _is_short_entry_blurb(self, content_html: str | None, summary: str | None) -> bool:
        source_html = ""
        if isinstance(content_html, str) and content_html.strip():
            source_html = content_html
        elif isinstance(summary, str) and summary.strip():
            source_html = summary
        if not source_html:
            return True

        text_content = self._TAG_RE.sub(" ", source_html)
        text_content = html.unescape(re.sub(r"\s+", " ", text_content)).strip()
        return len(text_content) <= 420

    def _fetch_feed_media_thumbnails(self, feed_url: str) -> dict[str, str]:
        """Fetch the RSS/Atom feed and return {entry_link: best_thumbnail_url} from
        media:thumbnail / media:content elements.  These fields are not stored by
        python-reader on the Entry object so we parse the live feed once per
        background cycle to recover them."""
        try:
            # Fetch the bytes ourselves rather than letting feedparser fetch the URL: feedparser calls
            # urllib.request.urlopen() with no timeout, so a host that accepts the connection and then never
            # answers wedges this thread forever. That is not hypothetical — it stalled the scheduler thread
            # (and this backfill thread) on a real feed until the watchdog restarted the process, roughly
            # hourly. follow_redirects=False so url_guard.safe_get validates every hop (SSRF).
            with httpx.Client(follow_redirects=False, timeout=self._FEED_FETCH_TIMEOUT_SECONDS) as client:
                response = url_guard.safe_get(client, feed_url, headers={"User-Agent": self._user_agent})
            response.raise_for_status()
            # Only media:thumbnail/media:content URLs are read below (element attributes, not
            # sanitized HTML), so both feedparser flags are pure overhead here -- measured ~6x
            # slower per byte with them on. Off matches reader_sanitize's ingest parse args.
            parsed = feedparser.parse(response.content, sanitize_html=False, resolve_relative_uris=False)
        except Exception:
            return {}

        result: dict[str, str] = {}
        for fp_entry in getattr(parsed, "entries", []):
            link = str(getattr(fp_entry, "link", "") or "")
            if not link:
                continue

            best_url: str | None = None
            best_area = -1  # -1 so zero-dimension entries still get selected

            # media:thumbnail — list of dicts with 'url', optional 'width'/'height'
            for thumb in getattr(fp_entry, "media_thumbnail", []) or []:
                url = (thumb.get("url") if isinstance(thumb, dict) else None) or ""
                if not url or not self._is_image_url_acceptable(url, None, None):
                    continue
                try:
                    w = int(thumb.get("width", 0) or 0)
                    h = int(thumb.get("height", 0) or 0)
                except ValueError, TypeError:
                    w = h = 0
                if w and h and (w < self._LEAD_IMAGE_MIN_WIDTH or h < self._LEAD_IMAGE_MIN_HEIGHT):
                    continue
                area = w * h
                if area > best_area:
                    best_area = area
                    best_url = url

            # media:content — may contain images too
            if best_url is None:
                for mc in getattr(fp_entry, "media_content", []) or []:
                    if not isinstance(mc, dict):
                        continue
                    mtype = (mc.get("medium") or mc.get("type") or "").lower()
                    if "image" not in mtype and not mc.get("url", "").lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                        continue
                    url = mc.get("url") or ""
                    if not url or not self._is_image_url_acceptable(url, None, None):
                        continue
                    try:
                        w = int(mc.get("width", 0) or 0)
                        h = int(mc.get("height", 0) or 0)
                    except ValueError, TypeError:
                        w = h = 0
                    if w and h and (w < self._LEAD_IMAGE_MIN_WIDTH or h < self._LEAD_IMAGE_MIN_HEIGHT):
                        continue
                    area = w * h
                    if area > best_area:
                        best_area = area
                        best_url = url

            # <enclosure> — feedparser stores these as fp_entry.enclosures (list of dicts
            # with "url", "type", optional "length").  Used by feeds like Invisible Oranges
            # that attach image enclosures instead of media:thumbnail / media:content.
            if best_url is None:
                for enc in getattr(fp_entry, "enclosures", []) or []:
                    if not isinstance(enc, dict):
                        continue
                    url = enc.get("url") or enc.get("href") or ""
                    etype = (enc.get("type") or "").lower()
                    if url and "image" in etype and self._is_image_url_acceptable(url, None, None):
                        best_url = url
                        break

            if best_url and not self._should_bypass_cached_url(entry_link=link, cached_url=best_url):
                result[link] = best_url

        return result

    def _fetch_page_html(self, url: str) -> tuple[str, str, bool] | None:
        """Fetch a page via the shared escalation ladder (services/page_fetch.py:
        honest -> browser -> proxy -> FlareSolverr identity).

        Returns (html, final_url, corp_restricted) or None on failure.
        corp_restricted is True when the response has Cross-Origin-Resource-Policy:
        same-site or same-origin, meaning browsers will block cross-origin image loads
        from this domain and images should not be used as lead-image candidates.
        """
        if pdf_article.is_pdf_url(url):
            return None
        try:
            result = self._page_fetcher.fetch(url, timeout=15.0, refusal_statuses=frozenset({403, 503}))
        except page_fetch.PageFetchError, url_guard.UnsafeURLError:
            return None
        _corp = result.headers.get("cross-origin-resource-policy", "").lower()
        return self._strip_script_blocks(result.html), result.final_url, _corp in ("same-site", "same-origin")

    # <img> tags written by JavaScript are not images on the page — they are
    # source code. monstersoupcomic's bookmark widget does
    #   document.write('<a …><img src="'+imgTag+'" …>')
    # and the scan dutifully produced the lead image
    # "https://monstersoupcomic.com/'+imgTag+'", a URL that cannot resolve to
    # anything. Stripped once at fetch time rather than at each of the ten
    # _IMG_TAG_RE scan sites, so nothing can forget. Safe here because this class
    # reads no JSON-LD (which also lives in <script>); og/meta tags are in <head>
    # and untouched.
    # The end tag needs `[^>]*` and not `\s*`: an HTML end tag may carry
    # attributes, which parsers ignore but a regex must still consume
    # (`</script foo>`, `</script\t\n bar>`). With `\s*` the block simply did not
    # match, so the script survived and its `document.write('<img …>')` was
    # scanned after all — the bug this strip exists to prevent. Raised by CodeQL
    # (py/bad-tag-filter). `\b` keeps it from eating `</scriptfoo>`, which is not
    # an end tag at all.
    _SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>.*?</script\b[^>]*>", re.IGNORECASE | re.DOTALL)

    @classmethod
    def _strip_script_blocks(cls, html_text: str) -> str:
        if "<script" not in html_text.lower():
            return html_text
        return cls._SCRIPT_BLOCK_RE.sub(" ", html_text)

    def _is_image_url_fetchable(self, image_url: str, domain_cache: dict[str, bool] | None = None) -> bool:
        """Return True if a server-side HEAD request to image_url succeeds (HTTP < 400).

        Uses an optional per-call domain_cache dict so that all images from the
        same CDN domain share a single HEAD result within one background job run.
        """
        domain = urlparse(image_url).netloc
        if domain_cache is not None and domain in domain_cache:
            return domain_cache[domain]
        try:
            resp = url_guard.safe_head(image_url, timeout=4.0, headers={"User-Agent": self._user_agent})
            ok = resp.status_code < 400
        except Exception:
            ok = False
        if domain_cache is not None:
            domain_cache[domain] = ok
        return ok

    # WordPress "Webcomic" plugin (mgsisk) renders the cartoonist's hover/secret
    # text in a hidden balloon: <div class="comic-alt-text"><p>…</p></div>.
    # The comic <img> itself carries no alt/title, so this is the only place the
    # joke lives in the page DOM.
    _WEBCOMIC_ALT_TEXT_RE = re.compile(
        r'<div[^>]*\bclass=["\'][^"\']*\bcomic-alt-text\b[^"\']*["\'][^>]*>(.*?)</div>',
        re.IGNORECASE | re.DOTALL,
    )
    _OG_DESCRIPTION_RE = re.compile(
        r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']*)["\']',
        re.IGNORECASE,
    )
    _OG_SITE_NAME_RE = re.compile(
        r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']*)["\']',
        re.IGNORECASE,
    )

    def _extract_webcomic_alt_text(self, html_text: str) -> str | None:
        """Return the webcomic hover/secret text from a source page, or None.

        Looks first for the `comic-alt-text` balloon used by the WordPress
        Webcomic plugin, then the title/alt attribute on the main comic <img>
        (e.g. SMBC's <img id="cc-comic" title="...">), then falls back to the
        og:description meta tag.
        """
        # Drop related/recent/Query-Loop post listings first: `_WEBCOMIC_IMG_CLASS_RE`
        # matches WordPress's `wp-post-image`, so on a block-theme feed the <img> scan
        # below would otherwise return a sibling post's featured-image alt text (e.g.
        # karlkerschl.com's pinned "How I Built My Own Patreon Alternative").
        html_text = self._strip_related_post_blocks(html_text)
        # And site chrome, for the same reason one step further: PBF marks its nav
        # items with wp-post-image, so the <img> scan below captioned every strip
        # "Home" — the alt text of the navigation button. Whatever supplies the
        # panel must also supply its caption, so this mirrors the strip applied in
        # _extract_webcomic_panel_image.
        html_text = self._strip_balanced_containers(html_text, self._WEBCOMIC_CHROME_OPEN_RE)
        m = self._WEBCOMIC_ALT_TEXT_RE.search(html_text)
        if m:
            text = re.sub(r"<[^>]+>", " ", m.group(1))
            text = html.unescape(text).strip()
            if text:
                return text
        # The hover-text punchline often lives in the title= (or alt=) attribute of
        # the main comic <img> itself, identified by a known webcomic id/class.
        for tag_match in self._IMG_TAG_RE.finditer(html_text):
            tag = tag_match.group(0)
            attrs = self._parse_img_attrs(tag)
            img_id = (attrs.get("id") or "").strip()
            img_class = (attrs.get("class") or "").strip()
            if not (self._WEBCOMIC_IMG_ID_RE.fullmatch(img_id) or self._WEBCOMIC_IMG_CLASS_RE.search(img_class)):
                continue
            text = (attrs.get("title") or attrs.get("alt") or "").strip()
            if text:
                return text
        m = self._OG_DESCRIPTION_RE.search(html_text)
        if m:
            text = html.unescape(m.group(1)).strip()
            # A description equal to the site's own name is boilerplate, not a
            # punchline — pbfcomics.com ships og:description="The Perry Bible
            # Fellowship" on every strip. Returning it would caption the whole
            # feed with the site name, which is worse than no caption at all.
            site = self._OG_SITE_NAME_RE.search(html_text)
            site_name = html.unescape(site.group(1)).strip() if site else ""
            if text and text.casefold() != site_name.casefold():
                return text
        return None

    def fetch_entry_image_caption(
        self, entry_link: str, lead_image_url: str | None = None, is_webcomic: bool = False
    ) -> tuple[str | None, str | None]:
        """Return (alt, title) attribute text separately for the lead image on the source page.

        Uses the same HTML cache and scanning logic as fetch_entry_image_alt, but returns
        the raw alt and title attributes independently instead of combining them.
        When lead_image_url is provided, scans for that specific image URL.
        When is_webcomic is set and the image carries no alt/title, falls back to the
        webcomic hover-text balloon / og:description so the joke still surfaces.
        Returns (None, None) if the image is not found or the page cannot be fetched.
        """
        import re as _re

        def _strip(s):
            return (_re.sub(r"<[^>]+>", "", s).strip() or None) if s else None

        def _finalize(alt: str | None, title: str | None, page_html: str | None) -> tuple[str | None, str | None]:
            # Webcomic hover text lives in a balloon element / og:description, not the
            # <img>.  When the image carries no alt/title, surface that text as the title.
            if is_webcomic and not alt and not title and page_html:
                fallback = self._extract_webcomic_alt_text(page_html)
                if fallback:
                    return alt, fallback
            return alt, title

        # Deathbulge SPA: API returns combined alt_text only; return as title, no alt.
        _db_spa_m = re.match(r"https?://(?:www\.)?deathbulge\.com/#/comics/(\d+)", entry_link)
        if _db_spa_m:
            try:
                import json as _json
                import urllib.request as _ureq

                _api_url = f"http://deathbulge.com/api/comics/{_db_spa_m.group(1)}"
                _req = _ureq.Request(_api_url, headers={"User-Agent": self._user_agent})
                with _ureq.urlopen(_req, timeout=10) as _resp:
                    _api_data = _json.load(_resp)
                _text = (_api_data.get("comic", {}).get("alt_text") or "").strip() or None
                return (None, _text)
            except Exception:
                pass
            return (None, None)

        cached = self._source_html_cache.get(entry_link)
        if cached is None:
            if not is_safe_outbound_url(entry_link):
                return (None, None)
            result = self._fetch_page_html(entry_link)
            if result is None:
                return (None, None)
            source_html, final_url, _corp = result
            self._source_html_cache[entry_link] = (final_url, source_html)
            self._source_html_cache.move_to_end(entry_link)
            if len(self._source_html_cache) > self._SOURCE_HTML_CACHE_MAX:
                self._source_html_cache.popitem(last=False)
        else:
            final_url, source_html = cached

        if lead_image_url:
            for tag_match in self._IMG_TAG_RE.finditer(source_html):
                tag = tag_match.group(0)
                attrs = self._parse_img_attrs(tag)
                for image_url in self._collect_img_candidate_urls(attrs):
                    if not image_url or image_url.startswith("data:"):
                        continue
                    resolved = urljoin(final_url, image_url)
                    if self._urls_equivalent(resolved, lead_image_url):
                        return _finalize(
                            _strip(attrs.get("alt", "")),
                            _strip(attrs.get("title", "")),
                            source_html,
                        )
            # Fallback: lead_image_url may be a WebP srcset URL substituted by
            # _extract_preferred_source_image_data when a <picture>/<source
            # type="image/webp"> element wraps an <img> tag.  The <img src> holds
            # the JPEG/PNG fallback, which won't match above.  Scan for <picture>
            # elements whose WebP srcset contains lead_image_url and return the
            # enclosed <img>'s alt/title.
            for tag_match in self._IMG_TAG_RE.finditer(source_html):
                pre_ctx = source_html[max(0, tag_match.start() - 600) : tag_match.start()]
                pic_pos = pre_ctx.rfind("<picture")
                if pic_pos == -1:
                    continue
                wm = self._WEBP_SOURCE_SRCSET_RE.search(pre_ctx[pic_pos:])
                if not wm:
                    continue
                wsrcset = wm.group(1) or wm.group(2)
                for wu in self._parse_srcset_urls_descending(wsrcset):
                    if not wu:
                        continue
                    wr = urljoin(final_url, wu)
                    if self._urls_equivalent(wr, lead_image_url):
                        tag = tag_match.group(0)
                        wb_attrs: dict[str, str] = {}
                        for am in self._IMG_ATTR_RE.finditer(tag):
                            k = am.group(1).strip().lower()
                            v = html.unescape((am.group(2) or am.group(3) or am.group(4) or "").strip())
                            if k and v:
                                wb_attrs[k] = v
                        return _finalize(
                            _strip(wb_attrs.get("alt", "")),
                            _strip(wb_attrs.get("title", "")),
                            source_html,
                        )
            return _finalize(None, None, source_html)

        # No specific URL: for webcomics, prefer the hover-text balloon over a scored
        # img title (which can pick up site-chrome banners). Otherwise use scored path.
        if is_webcomic:
            wc_text = self._extract_webcomic_alt_text(source_html)
            if wc_text:
                return (None, wc_text)
        _, alt_text = self._extract_preferred_source_image_data(source_html, final_url, entry_link)
        return _finalize(None, _strip(alt_text), source_html)

    def _maybe_store_alt_from_cache(
        self,
        feed_url: str,
        entry_id: str,
        entry_link: str,
        image_url: str,
        is_webcomic: bool = False,
        *,
        alt_batch: list[tuple[str, str, str | None, str | None, float]] | None = None,
    ) -> None:
        """If source HTML is in cache and alt not yet stored, extract and persist alt/title.

        Called immediately after a source-page lead-image fetch so the caption text
        is available on first entry open without a second HTTP round-trip.
        """
        if (feed_url, entry_id) in self._alt_cache:
            return
        alt, title = self.fetch_entry_image_caption(entry_link, lead_image_url=image_url, is_webcomic=is_webcomic)
        self.store_entry_image_alt(feed_url, entry_id, alt, title_text=title, batch=alt_batch)

    def _fetch_source_lead_image(self, entry_link: str, is_webcomic: bool = False) -> str | None:
        parsed = urlparse(entry_link)
        if parsed.scheme not in {"http", "https"}:
            return None
        if not is_safe_outbound_url(entry_link):
            return None

        result = self._fetch_page_html(entry_link)
        if result is None:
            return None

        source_html, final_url, corp_restricted = result
        if corp_restricted:
            # The server sent Cross-Origin-Resource-Policy: same-site/same-origin.
            # Browsers will block cross-origin image loads from this domain, so any
            # image URL we return would appear broken in the reader.
            return None
        # Cache for alt-text lookup without a second HTTP fetch.
        self._source_html_cache[entry_link] = (final_url, source_html)
        self._source_html_cache.move_to_end(entry_link)
        if len(self._source_html_cache) > self._SOURCE_HTML_CACHE_MAX:
            self._source_html_cache.popitem(last=False)

        # Webcomic feeds: the main comic panel (e.g. ComicControl's id="cc-comic")
        # is the lead image, and it takes priority over og:image. Many webcomic
        # CMSes set a single generic site banner as og:image on every page; with a
        # sane aspect ratio that banner would win the og:image early-return below
        # and the actual comic would never be considered. Resolve the panel first.
        if is_webcomic:
            panel_image = self._extract_webcomic_panel_image(source_html, final_url, entry_link)
            if panel_image:
                return panel_image

        # og:image is explicitly curated by the publisher for this article.
        og_width, og_height = self._extract_og_image_dimensions(source_html)
        meta_image = self._extract_meta_image_url_from_html(source_html, final_url)
        # Blogger CDN w{W}-h{H} crop URLs (used for og:image social cards) distort
        # square images into 16:9. Normalise to s1600 to display the full image.
        if meta_image:
            _bc = self._BLOGGER_CROP_RE.match(meta_image)
            if _bc:
                meta_image = f"{_bc.group(1)}/s1600/{_bc.group(2)}"
                og_width = og_height = None  # dimensions are for the cropped version
        # Filter out logo/tracker/avatar og:images early so all the return paths
        # below don't need individual checks.  skip_logo_patterns=False so that
        # site brand images like logo_opengraph.jpg are rejected unless they
        # declare large explicit dimensions (the logo-pattern safety-valve inside
        # _is_image_url_acceptable still allows e.g. logo-design-1200x630.jpg).
        if meta_image and not self._is_image_url_acceptable(
            meta_image, og_width, og_height, allow_extensionless=True, skip_logo_patterns=False
        ):
            meta_image = None

        _og_extreme_ratio = False
        if meta_image and og_width is not None and og_height is not None:
            _og_ratio = og_width / og_height if og_height else 1.0
            if 0.4 <= _og_ratio <= 2.5:
                # Publisher declared explicit dimensions — strong curation signal, trust it.
                return meta_image
            # Extreme aspect ratio (banner/screenshot) — fall through to body scan.
            _og_extreme_ratio = True

        # A <link rel="preload" as="image"> is only a performance hint — sites often
        # preload an above-the-fold widget/chart (e.g. usafacts.org preloads an
        # "answer-page-card" stats image) that is NOT the article's lead image. So a
        # preload hint must NOT trump the publisher's explicit og:image; use it only
        # as a fallback when there's no acceptable og:image.
        preload_image = self._extract_preloaded_image_url(source_html, final_url)
        if preload_image and not meta_image:
            return preload_image

        css_bg_image = self._extract_css_background_image_url(source_html, final_url)

        # If OG image and CSS background-image agree on the same path, both
        # publisher curation signals point to the same image — trust it without
        # scanning body <img> tags (which may only contain nav/chrome icons).
        if meta_image and css_bg_image:
            if urlparse(meta_image).path == urlparse(css_bg_image).path:
                return meta_image

        preferred_image = self._extract_preferred_source_image_url(source_html, final_url, entry_link, is_webcomic=is_webcomic)

        if meta_image and preferred_image and preferred_image != meta_image:
            # og:image has no declared dimensions. If the preferred page image
            # appears before the og:image in the body HTML it is more likely
            # to be the article's primary visual (the og:image may be a later
            # image that the CMS happened to pick for the share preview).
            body_start = source_html.lower().find("<body")
            body_html = source_html[body_start:] if body_start != -1 else source_html
            meta_fname = meta_image.rstrip("/").split("/")[-1].split("?")[0]
            pref_fname = preferred_image.rstrip("/").split("/")[-1].split("?")[0]
            meta_body_pos = body_html.find(meta_fname)
            pref_body_pos = body_html.find(pref_fname)
            if pref_body_pos != -1 and meta_body_pos != -1 and pref_body_pos < meta_body_pos:
                return preferred_image

            # Astro/Vite hashed filenames use the same base stem with different
            # hash suffixes (e.g. foo.D9sM0Dvc_1b0SmR.png vs foo.D9sM0Dvc_1NFnGy.png).
            # The exact filename lookup fails, but the stem before the first dot
            # still matches — confirming the OG is article-specific.
            meta_stem = meta_fname.split(".")[0]
            if len(meta_stem) >= 10 and meta_stem.lower() in body_html.lower():
                return meta_image

        # At this point no strong inline signal (position comparison or Astro stem
        # match) favoured preferred_image over the publisher-curated og:image.
        # Default to og:image — it is the publisher's explicit designation for this
        # article.  preferred_image (first large body image) is a fallback only when
        # og:image is absent.
        # Do NOT call _extract_linked_image_url_from_html on source pages:
        # full-page HTML contains <link rel="apple-touch-icon|icon"> in <head>
        # which would be found as hrefs and mistakenly used as lead images.
        # That method is appropriate only for feed-content HTML snippets.
        # When there's no og:image and a CSS background appears before the body-scanner
        # winner in the page HTML, the publisher deliberately styled it as the article
        # visual (e.g. inside <header class="detail-view-header">).  Prefer it — but
        # try to promote to the full-resolution <img> variant when the css_bg is a
        # responsive-resized crop (e.g. hero-576x324.jpg → find hero-616x347.jpg or hero.jpg).
        if not meta_image and css_bg_image and preferred_image and css_bg_image != preferred_image:
            _body_start = source_html.lower().find("<body")
            _bh = source_html[_body_start:] if _body_start != -1 else source_html
            _css_fname = css_bg_image.rstrip("/").split("/")[-1].split("?")[0]
            _pref_fname = preferred_image.rstrip("/").split("/")[-1].split("?")[0]
            _css_pos = _bh.lower().find(_css_fname.lower())
            _pref_pos = _bh.lower().find(_pref_fname.lower())
            if _css_pos != -1 and (_pref_pos == -1 or _css_pos < _pref_pos):
                # Strip responsive size suffix (e.g. -576x324) from filename stem.
                _css_stem = re.sub(r"-\d{2,4}x\d{2,4}$", "", _css_fname.rsplit(".", 1)[0])
                if len(_css_stem) >= 6:
                    _full_re = re.compile(
                        r'(?:data-)?src=["\']([^"\']*' + re.escape(_css_stem) + r'[^"\']*\.[a-zA-Z]{2,5})["\']',
                        re.IGNORECASE,
                    )
                    _m = _full_re.search(_bh)
                    if _m:
                        _candidate = urljoin(final_url, _m.group(1))
                        if self._is_image_url_acceptable(_candidate, None, None, allow_extensionless=False):
                            return _candidate
                return css_bg_image

        if _og_extreme_ratio:
            return preferred_image or meta_image or css_bg_image
        return meta_image or preferred_image or css_bg_image

    def queue_source_fetch(self, feed_url: str, entry_id: str, entry_link: str) -> None:
        """Fetch the source-page lead image in a background thread and persist it.

        Returns immediately. Deduplicates: if a fetch for this entry is already
        in flight, the call is a no-op.  Callers that need to wait for completion
        can call wait_for_source_fetch() after this returns.
        """
        # A plugin that forbids the source page forbids it here too. This is the
        # *on-open* fetch, so it is the path a user triggers by clicking an
        # entry — which is how Webtoons episodes kept reacquiring the series
        # thumbnail after the storing paths in the backfill were fixed: opening
        # a post scraped its page and persisted the og:image over the panel the
        # plugin had just resolved. Nothing to fetch and nothing to store; the
        # resolve path uses the plugin's own answer.
        if self._plugin_should_skip_source_lookup(entry_link=entry_link):
            return
        key = (feed_url, entry_id)
        if key in self._source_fetch_in_progress:
            return
        self._source_fetch_in_progress.add(key)
        event = threading.Event()
        self._source_fetch_events[key] = event
        is_wc = self._is_feed_webcomic(feed_url)
        # store_entry_lead_image writes through the context-bound meta connection;
        # this bare thread won't inherit the request's tenancy user, so capture it
        # and re-bind inside _bg or the write raises TenancyUnboundError.
        uid = tenancy.current_user_id()

        def _bg() -> None:
            try:
                with tenancy.user_context(uid):
                    image_url = self._fetch_source_lead_image(entry_link, is_webcomic=is_wc)
                    # Only persist a positive result. A None here is ambiguous — a
                    # transient fetch failure (timeout, network blip) looks identical
                    # to a genuine "page has no image", and this interactive on-open
                    # path runs against a single entry with no retry. Storing None
                    # would cement a momentary miss as a permanent negative, blanking
                    # a thumbnail the feed actually has (e.g. Standard Ebooks covers,
                    # which live in media:thumbnail and resolve via the page og:image).
                    # The background backfill owns negative-recording on its own retry
                    # schedule; leaving the entry unresolved lets it (and the next
                    # open) recover the image.
                    if image_url:
                        self.store_entry_lead_image(feed_url, entry_id, image_url)
                        # HTML is now in _source_html_cache from the lead-image fetch.
                        # Extract and persist alt text while we have it — no second HTTP fetch.
                        self._maybe_store_alt_from_cache(feed_url, entry_id, entry_link, image_url, is_webcomic=is_wc)
            except Exception:
                pass
            finally:
                self._source_fetch_in_progress.discard(key)
                event.set()
                self._source_fetch_events.pop(key, None)

        threading.Thread(target=_bg, daemon=True).start()

    def wait_for_source_fetch(self, feed_url: str, entry_id: str, timeout: float = 3.0) -> bool:
        """Block until the in-flight queue_source_fetch for this entry finishes (or timeout).

        Returns True if the fetch completed within the timeout, False otherwise.
        If no fetch is in progress, returns True immediately.
        """
        event = self._source_fetch_events.get((feed_url, entry_id))
        if event is None:
            return True
        return event.wait(timeout=timeout)

    def set_page_tag_sink(self, sink: Callable[[str, str, str, str], None] | None) -> None:
        self._page_tag_sink = sink

    def set_thumb_pin_sink(self, sink: Callable[[str, str, str], None] | None) -> None:
        self._thumb_pin_sink = sink

    def queue_source_html_fetch(
        self,
        entry_link: str,
        feed_url: str | None = None,
        entry_id: str | None = None,
        lead_image_url: str | None = None,
    ) -> None:
        """Fetch the source-page HTML in a background thread.

        Primes _source_html_cache so fetch_entry_image_alt can run on the next
        render without blocking.  When feed_url, entry_id, and lead_image_url are
        provided, also extracts the image alt/title text and persists it to the DB
        so it survives server restarts.
        Returns immediately; deduplicates concurrent requests for the same URL.
        """
        already_cached = entry_link in self._source_html_cache
        alt_already_set = (feed_url and entry_id) and (feed_url, entry_id) in self._alt_cache
        if already_cached and alt_already_set:
            return
        html_key = ("__html__", entry_link)
        if html_key in self._source_fetch_in_progress:
            # The fetch already running may have been queued without feed/entry ids (a list render, say); leaving this call's ids
            # behind lets its sink still run on completion instead of the page tags being silently dropped.
            if feed_url and entry_id:
                self._tag_targets.setdefault(entry_link, set()).add((feed_url, entry_id))
            return
        self._source_fetch_in_progress.add(html_key)
        if feed_url and entry_id:
            self._tag_targets.setdefault(entry_link, set()).add((feed_url, entry_id))
        event = threading.Event()
        self._source_html_fetch_events[entry_link] = event
        # store_entry_image_alt writes through the context-bound meta connection;
        # capture the request's tenancy user so this bare thread re-binds it
        # rather than running unbound.
        uid = tenancy.current_user_id()

        def _bg() -> None:
            try:
                with tenancy.user_context(uid):
                    result = self._fetch_page_html(entry_link)
                    if result:
                        source_html, final_url, _ = result
                        self._source_html_cache[entry_link] = (final_url, source_html)
                        self._source_html_cache.move_to_end(entry_link)
                        if len(self._source_html_cache) > self._SOURCE_HTML_CACHE_MAX:
                            self._source_html_cache.popitem(last=False)
                        if feed_url and entry_id and lead_image_url:
                            alt, title = self.fetch_entry_image_caption(
                                entry_link,
                                lead_image_url=lead_image_url,
                                is_webcomic=self._is_feed_webcomic(feed_url),
                            )
                            self.store_entry_image_alt(feed_url, entry_id, alt, title_text=title)
                        if self._page_tag_sink is not None:
                            for target_feed, target_entry in self._tag_targets.pop(entry_link, set()):
                                try:
                                    self._page_tag_sink(target_feed, target_entry, source_html, entry_link)
                                except Exception:
                                    LOGGER.warning("page-tag sink failed for %s", entry_link, exc_info=True)
            except Exception:
                pass
            finally:
                self._tag_targets.pop(entry_link, None)
                self._source_fetch_in_progress.discard(html_key)
                event.set()
                self._source_html_fetch_events.pop(entry_link, None)

        threading.Thread(target=_bg, daemon=True).start()

    def wait_for_source_html_fetch(self, entry_link: str, timeout: float = 3.0) -> bool:
        """Block until the in-flight queue_source_html_fetch for this entry finishes (or timeout).

        Returns True if the fetch completed within the timeout, False otherwise.
        If no fetch is in progress, returns True immediately — so a True answer
        means "nothing left to wait for", not "the HTML is cached"; callers read
        the cache afterwards and handle a miss. A second, shadowed definition of
        this method used to sit earlier in the class and returned cache
        membership instead; it was dead (this one won) and every caller passes an
        explicit timeout, so removing it changes nothing at runtime.
        """
        event = self._source_html_fetch_events.get(entry_link)
        if event is None:
            return True
        return event.wait(timeout=timeout)

    def test_entry_strategies(self, entry: object) -> list[dict]:
        """Test each lead-image strategy against a single entry in isolation.

        Unlike extract_entry_thumbnail_url, each result only uses sources
        specific to that strategy. Used by the Properties panel Refresh button.

        Returns [{"strategy": str, "image_url": str|None, "image_alt": str|None,
                  "image_title": str|None, "error": str|None}].
        """
        entry_link = str(getattr(entry, "link", "") or "")
        feed_url = str(getattr(entry, "feed_url", "") or "")
        base_url = entry_link or feed_url
        results: list[dict] = []

        # Build feed content HTML candidates once; reused by inline and artwork.
        html_candidates: list[str] = []
        try:
            content = getattr(entry, "get_content", lambda **_: None)(prefer_summary=False)
            if content and getattr(content, "value", None) and getattr(content, "is_html", False):
                html_candidates.append(str(content.value))
        except Exception:
            pass
        summary = getattr(entry, "summary", None)
        if isinstance(summary, str) and summary.strip():
            html_candidates.append(summary)

        # --- inline: first <img> from feed content HTML only ---
        inline_url: str | None = None
        inline_alt: str | None = None
        inline_title: str | None = None
        inline_error: str | None = None
        try:
            for html_candidate in html_candidates:
                if feed_url:
                    html_candidate = self._strip_feed_injected_blocks(html_candidate, feed_url)
                html_candidate = self._promote_bare_image_urls(self._bbcode_img_to_html(html_candidate))
                img = self._extract_first_image_url_from_html(html_candidate, base_url, allow_extensionless=True)
                if img:
                    inline_url = img
                    # Extract alt/title from the matching img tag in feed HTML.
                    for tag_match in self._IMG_TAG_RE.finditer(html_candidate):
                        tag = tag_match.group(0)
                        attrs: dict[str, str] = {}
                        for am in self._IMG_ATTR_RE.finditer(tag):
                            k = am.group(1).strip().lower()
                            v = html.unescape((am.group(2) or am.group(3) or am.group(4) or "").strip())
                            if k and v:
                                attrs[k] = v
                        for candidate_url in self._collect_img_candidate_urls(attrs):
                            if candidate_url and self._urls_equivalent(urljoin(base_url, candidate_url), img):
                                inline_alt = (attrs.get("alt") or "").strip() or None
                                inline_title = (attrs.get("title") or "").strip() or None
                                break
                        if inline_alt is not None or inline_title is not None:
                            break
                    break
                linked = self._extract_linked_image_url_from_html(html_candidate, base_url)
                if linked:
                    inline_url = linked
                    break
            if not inline_url:
                for html_candidate in html_candidates:
                    logo = self._extract_logo_with_dimensions_from_feed(html_candidate, base_url)
                    if logo:
                        inline_url = logo
                        break
        except Exception as exc:
            inline_error = str(exc)
        results.append(
            {
                "strategy": "inline",
                "image_url": inline_url,
                "image_alt": inline_alt,
                "image_title": inline_title,
                "error": inline_error,
            }
        )

        # --- media_rss: media:thumbnail / media:content from the live feed XML,
        #     with fallback to image enclosures on the entry itself ---
        media_url: str | None = None
        media_error: str | None = None
        try:
            if feed_url:
                thumbs = self._fetch_feed_media_thumbnails(feed_url)
                media_url = thumbs.get(entry_link) if entry_link else None
            # Fallback: reader's Enclosure objects (.href) — same fix as the main
            # extraction path.  Lets feeds whose images live in <enclosure> rather
            # than <media:thumbnail> still show a card in the Tuning tab.
            if not media_url:
                for enc in getattr(entry, "enclosures", None) or []:
                    if isinstance(enc, dict):
                        enc_url = enc.get("href") or enc.get("url")
                        enc_type = enc.get("type") or ""
                    else:
                        enc_url = getattr(enc, "href", None) or getattr(enc, "url", None)
                        enc_type = getattr(enc, "type", None) or ""
                    if enc_url and str(enc_type).startswith("image/"):
                        media_url = enc_url
                        break
        except Exception as exc:
            media_error = str(exc)
        results.append(
            {
                "strategy": "media_rss",
                "image_url": media_url,
                "image_alt": None,
                "image_title": None,
                "error": media_error,
            }
        )

        # --- enclosure: per-entry image already stored by reader (no live re-fetch) ---
        encl_url: str | None = None
        encl_error: str | None = None
        try:
            for enc in getattr(entry, "enclosures", None) or []:
                if isinstance(enc, dict):
                    eu = enc.get("href") or enc.get("url")
                    et = enc.get("type") or ""
                else:
                    eu = getattr(enc, "href", None) or getattr(enc, "url", None)
                    et = getattr(enc, "type", None) or ""
                if eu and str(et).startswith("image/"):
                    encl_url = eu
                    break
        except Exception as exc:
            encl_error = str(exc)
        results.append(
            {
                "strategy": "enclosure",
                "image_url": encl_url,
                "image_alt": None,
                "image_title": None,
                "error": encl_error,
            }
        )

        # --- og_scrape: og:image / hero image from the article source page ---
        og_url: str | None = None
        og_alt: str | None = None
        og_title: str | None = None
        og_error: str | None = None
        try:
            if entry_link:
                og_url = self._fetch_source_lead_image(entry_link)
                if og_url:
                    # HTML is already in _source_html_cache from the fetch above.
                    og_alt, og_title = self.fetch_entry_image_caption(entry_link, lead_image_url=og_url)
        except Exception as exc:
            og_error = str(exc)
        results.append(
            {
                "strategy": "og_scrape",
                "image_url": og_url,
                "image_alt": og_alt,
                "image_title": og_title,
                "error": og_error,
            }
        )

        # --- webcomic: source-page scrape with comic-strip image scoring ---
        wc_url: str | None = None
        wc_alt: str | None = None
        wc_title: str | None = None
        wc_error: str | None = None
        try:
            if entry_link:
                wc_url = self._fetch_source_lead_image(entry_link, is_webcomic=True)
                if wc_url:
                    wc_alt, wc_title = self.fetch_entry_image_caption(entry_link, lead_image_url=wc_url, is_webcomic=True)
        except Exception as exc:
            wc_error = str(exc)
        results.append(
            {
                "strategy": "webcomic",
                "image_url": wc_url,
                "image_alt": wc_alt,
                "image_title": wc_title,
                "error": wc_error,
            }
        )

        # --- artwork: first large image from feed content HTML (art-portfolio feeds) ---
        art_url: str | None = None
        art_alt: str | None = None
        art_title: str | None = None
        art_error: str | None = None
        try:
            for html_candidate in html_candidates:
                if feed_url:
                    html_candidate = self._strip_feed_injected_blocks(html_candidate, feed_url)
                img = self._extract_first_image_url_from_html(html_candidate, base_url, allow_extensionless=True)
                if img:
                    art_url = img
                    for tag_match in self._IMG_TAG_RE.finditer(html_candidate):
                        tag = tag_match.group(0)
                        attrs: dict[str, str] = {}
                        for am in self._IMG_ATTR_RE.finditer(tag):
                            k = am.group(1).strip().lower()
                            v = html.unescape((am.group(2) or am.group(3) or am.group(4) or "").strip())
                            if k and v:
                                attrs[k] = v
                        for candidate_url in self._collect_img_candidate_urls(attrs):
                            if candidate_url and self._urls_equivalent(urljoin(base_url, candidate_url), img):
                                art_alt = (attrs.get("alt") or "").strip() or None
                                art_title = (attrs.get("title") or "").strip() or None
                                break
                        if art_url:
                            break
                    break
        except Exception as exc:
            art_error = str(exc)
        results.append(
            {
                "strategy": "artwork",
                "image_url": art_url,
                "image_alt": art_alt,
                "image_title": art_title,
                "error": art_error,
            }
        )

        # --- youtube: hqdefault thumbnail for YouTube video entries ---
        yt_url: str | None = None
        try:
            if entry_link:
                video_id = self._extract_video_id(entry_link)
                if video_id:
                    yt_url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        except Exception:
            pass
        results.append(
            {
                "strategy": "youtube",
                "image_url": yt_url,
                "image_alt": None,
                "image_title": None,
                "error": None,
            }
        )

        return results

    _SMBC_HOST: str = "smbc-comics.com"
    _SMBC_AFTER_RE: re.Pattern[str] = re.compile(
        r'id=["\']aftercomic["\'][^>]*>.*?<img\b[^>]+src=["\']([^"\']+comics/[^"\']+after[^"\']*\.(?:png|jpe?g|gif|webp))["\']',
        re.IGNORECASE | re.DOTALL,
    )

    def fetch_smbc_bonus_panel_url(self, entry_link: str) -> str | None:
        """Return the SMBC bonus-panel image URL for an entry.

        Checks the in-memory source HTML cache first; fetches the source page
        only if it is not already cached (e.g. on cold-start or first open).
        Returns None on failure or if the entry is not an SMBC comic.
        """
        if self._SMBC_HOST not in urlparse(entry_link).netloc.lower():
            return None

        cached = self._source_html_cache.get(entry_link)
        if cached is None:
            if not is_safe_outbound_url(entry_link):
                return None
            result = self._fetch_page_html(entry_link)
            if result is None:
                return None
            source_html, final_url, _corp = result
            self._source_html_cache[entry_link] = (final_url, source_html)
            self._source_html_cache.move_to_end(entry_link)
            if len(self._source_html_cache) > self._SOURCE_HTML_CACHE_MAX:
                self._source_html_cache.popitem(last=False)
        else:
            _, source_html = cached

        m = self._SMBC_AFTER_RE.search(source_html)
        if m:
            url = html.unescape(m.group(1).strip())
            if url.startswith("/"):
                url = f"https://www.{self._SMBC_HOST}{url}"
            return url
        return None

    @staticmethod
    def _urls_equivalent(url1: str, url2: str) -> bool:
        """Loose URL match ignoring scheme (http/https) and www. prefix."""
        try:

            def _norm(u: str) -> str:
                p = urlparse(u)
                host = p.netloc.lower()
                if host.startswith("www."):
                    host = host[4:]
                return host + p.path + ("?" + p.query if p.query else "")

            return _norm(url1) == _norm(url2)
        except Exception:
            return url1 == url2

    def fetch_entry_image_alt(self, entry_link: str, lead_image_url: str | None = None) -> str | None:
        """Return alt/title text for the lead image on the source page.

        Checks the in-memory source HTML cache first; fetches the source page on-demand
        if it is not cached.

        When lead_image_url is provided, scans specifically for that URL (loose
        http/https/www match). Returns the matching img's alt/title, or None if the
        image is not found in the source page body — never falls back to unrelated imgs.

        When lead_image_url is None, uses the scored path to find the best candidate.
        """
        # Deathbulge is an AngularJS SPA; static page fetch returns only a shell.
        # Their JSON API at /api/comics/{id} exposes alt_text directly.
        _db_spa_m = re.match(r"https?://(?:www\.)?deathbulge\.com/#/comics/(\d+)", entry_link)
        if _db_spa_m:
            try:
                import json as _json
                import urllib.request as _ureq

                _api_url = f"http://deathbulge.com/api/comics/{_db_spa_m.group(1)}"
                _req = _ureq.Request(_api_url, headers={"User-Agent": self._user_agent})
                with _ureq.urlopen(_req, timeout=10) as _resp:
                    _api_data = _json.load(_resp)
                return (_api_data.get("comic", {}).get("alt_text") or "").strip() or None
            except Exception:
                pass
            return None

        cached = self._source_html_cache.get(entry_link)
        if cached is None:
            if not is_safe_outbound_url(entry_link):
                return None
            result = self._fetch_page_html(entry_link)
            if result is None:
                return None
            source_html, final_url, _corp = result
            self._source_html_cache[entry_link] = (final_url, source_html)
            self._source_html_cache.move_to_end(entry_link)
            if len(self._source_html_cache) > self._SOURCE_HTML_CACHE_MAX:
                self._source_html_cache.popitem(last=False)
        else:
            final_url, source_html = cached

        if lead_image_url:
            # Scan specifically for the known lead image URL; do not return alt from
            # unrelated images (avoids "hand holding pint glass" for a blog header,
            # "Mature Content Warning" for an age-gated comic page, etc.).
            for tag_match in self._IMG_TAG_RE.finditer(source_html):
                tag = tag_match.group(0)
                attrs = self._parse_img_attrs(tag)
                for image_url in self._collect_img_candidate_urls(attrs):
                    if not image_url or image_url.startswith("data:"):
                        continue
                    resolved = urljoin(final_url, image_url)
                    if self._urls_equivalent(resolved, lead_image_url):
                        # Prefer title over alt: title is the tooltip/hovertext that
                        # users see on the real page (e.g. XKCD, Oglaf punchlines).
                        return (attrs.get("title") or attrs.get("alt") or "").strip() or None
            return None

        # No specific lead URL: use the scored path for best confidence.
        _, alt_text = self._extract_preferred_source_image_data(source_html, final_url, entry_link)
        if alt_text:
            return alt_text

        # Fallback: first acceptable img on the page with non-empty alt/title.
        for tag_match in self._IMG_TAG_RE.finditer(source_html):
            tag = tag_match.group(0)
            attrs = self._parse_img_attrs(tag)
            for image_url in self._collect_img_candidate_urls(attrs):
                if not image_url or image_url.startswith("data:"):
                    continue
                resolved = urljoin(final_url, image_url)
                if not self._is_source_image_tag_acceptable(attrs, resolved):
                    continue
                if not self._is_image_url_acceptable(resolved, None, None):
                    continue
                candidate = (attrs.get("title") or attrs.get("alt") or "").strip()
                if candidate:
                    return candidate
                break  # only consider the first candidate URL per img tag
        return None
