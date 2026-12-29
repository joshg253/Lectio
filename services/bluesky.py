"""Bluesky (AT Protocol) image recovery for bsky.app RSS feeds.

Bluesky's per-profile RSS (``https://bsky.app/profile/<did>/rss``) is text-only —
posts carry no images, and content-labeled posts (e.g. adult) expose no og:image
on the web page either. But the post's images live in its record and are served
from the public CDN (``cdn.bsky.app``); the content label only gates the official
app UI, not the API or CDN. So we fetch the images straight from the public
AT Protocol API using the post's ``at://`` URI (which the RSS feed stores as the
entry id/guid) and surface them as the entry's lead image + article content.

A video post (``app.bsky.embed.video``) has no ``images`` list, just a static
``thumbnail`` and an HLS ``playlist``. ``fetch_post_images`` surfaces just the
thumbnail (used for the list-view thumb and as a plain-image fallback lead
image); ``fetch_post_video`` returns both, for the entry pane to render an
actual ``<video>`` element (see app.js ``initBskyVideoPlayers``).

No auth is required and no label is honored at this layer — the feed subscription
is the user's explicit opt-in to that account's posts.
"""

from __future__ import annotations

import logging
import re
import threading
import time

import httpx

LOGGER = logging.getLogger(__name__)

# Per-profile RSS feed: https://bsky.app/profile/<did>/rss (DID or handle).
_BSKY_FEED_RE = re.compile(r"^https?://bsky\.app/profile/[^/]+/rss/?$", re.IGNORECASE)

_API_GET_POSTS = "https://public.api.bsky.app/xrpc/app.bsky.feed.getPosts"
_USER_AGENT = "Lectio/1.0 (+https://github.com/joshg253/Lectio)"
# The pane render waits on this call, so it is short.
_HTTP_TIMEOUT = 6.0

# at:// URI -> (fetched_at, post_dict_or_None). Small in-memory TTL cache so list
# thumbnails/pane rendering don't re-hit the API for every render. Caching the
# raw post (not just derived image URLs) lets fetch_post_images and
# fetch_post_video share one fetch instead of each hitting the API separately.
_cache: dict[str, tuple[float, dict | None]] = {}
_cache_lock = threading.Lock()
_TTL_SECONDS = 3600.0
_CACHE_MAX = 2000  # bound the cache so a long-running process can't grow unbounded
# A failed fetch is remembered only this long: long enough that one render asks once, short enough that a timeout clears itself.
_FAILURE_TTL_SECONDS = 60.0


def _evict_locked(now: float, keep: str) -> None:
    """Drop expired entries; if still over the cap, drop the oldest. Caller holds
    ``_cache_lock``."""
    expired = [k for k, (ts, _) in _cache.items() if now - ts >= _TTL_SECONDS]
    for k in expired:
        del _cache[k]
    if len(_cache) > _CACHE_MAX:
        # Oldest-first eviction down to the cap.
        for k in sorted(_cache.keys() - {keep}, key=lambda k: _cache[k][0])[: len(_cache) - _CACHE_MAX]:
            del _cache[k]


def is_bsky_feed(feed_url: str | None) -> bool:
    """True for a Bluesky per-profile RSS feed URL."""
    return bool(feed_url and _BSKY_FEED_RE.match(feed_url))


def _as_list(value: object) -> list:
    """``value`` if it is a list, else [] (API data is untrusted: a malformed field must not abort entry rendering)."""
    return value if isinstance(value, list) else []


def _images_from_embed(embed: object, out: list[str]) -> None:
    """Collect fullsize CDN image URLs from a post-view embed (recursively for
    recordWithMedia). Prefers ``fullsize``, falls back to ``thumb``."""
    if not isinstance(embed, dict):
        return
    etype = str(embed.get("$type") or "")
    if etype.startswith("app.bsky.embed.images"):
        for img in _as_list(embed.get("images")):
            if isinstance(img, dict):
                url = img.get("fullsize") or img.get("thumb")
                if url:
                    out.append(str(url))
    elif etype.startswith("app.bsky.embed.gallery"):
        # A newer, distinct embed shape from the classic "images" one --
        # items carry fullsize/thumbnail directly (not "thumb"), under
        # "items" (not "images"). Found live 2026-09-18: a post using this
        # shape returned zero images through the images-only branch above,
        # despite genuinely having several.
        for img in _as_list(embed.get("items")):
            if isinstance(img, dict):
                url = img.get("fullsize") or img.get("thumbnail")
                if url:
                    out.append(str(url))
    elif etype.startswith("app.bsky.embed.recordWithMedia"):
        _images_from_embed(embed.get("media"), out)
    elif etype.startswith("app.bsky.embed.video"):
        thumb = embed.get("thumbnail")
        if thumb:
            out.append(str(thumb))


def _quoted_record(embed: object) -> dict | None:
    """Return the quoted post's view-record dict for a quote-post embed (``record#view`` or ``recordWithMedia#view``), or None."""
    if not isinstance(embed, dict):
        return None
    etype = str(embed.get("$type") or "")
    if not etype.startswith("app.bsky.embed.record"):
        return None
    rec = embed.get("record")
    # recordWithMedia nests the record view one level deeper.
    if isinstance(rec, dict) and isinstance(rec.get("record"), dict):
        rec = rec["record"]
    return rec if isinstance(rec, dict) else None


def _quoted_embeds(embed: object) -> list[dict]:
    """Return the media embeds of the post a quote-post quotes, or [].

    A quote-post's own embed is just the quoted record; the quoted post's images/video/card sit one level down in
    ``record.embeds``. Only one level is followed -- a quote of a quote is not unrolled."""
    rec = _quoted_record(embed)
    embeds = rec.get("embeds") if rec else None
    if not isinstance(embeds, list):
        return []
    return [e for e in embeds if isinstance(e, dict)]


def _has_media(embed: object) -> bool:
    """True if an embed carries images, a gallery, a video, or an external card of its own (recursing into recordWithMedia)."""
    if not isinstance(embed, dict):
        return False
    etype = str(embed.get("$type") or "")
    if etype.startswith("app.bsky.embed.recordWithMedia"):
        return _has_media(embed.get("media"))
    return etype.startswith(("app.bsky.embed.images", "app.bsky.embed.gallery", "app.bsky.embed.video", "app.bsky.embed.external"))


def _media_embeds(post: dict) -> list[dict]:
    """The embeds to pull images/video/card from: the post's own when it has any media, else the quoted post's.

    Images, video and card all derive from this one list, so a post's own media is never displaced by a quoted post's media of another
    kind."""
    embed = post.get("embed")
    if isinstance(embed, dict) and _has_media(embed):
        return [embed]
    return _quoted_embeds(embed)


def fetch_post_quote(at_uri: str | None) -> dict[str, str] | None:
    """Return {"url", "handle", "own_media"} for the post a quote-post quotes, or None.

    ``handle`` is the display name (the DID when the handle failed verification); ``own_media`` is "1" when the quoting post has media
    of its own, so the caller can place the label after it. Shares the cached fetch with ``fetch_post_images``."""
    if not at_uri or not at_uri.startswith("at://"):
        return None
    post = _fetch_post(at_uri)
    if not post:
        return None
    rec = _quoted_record(post.get("embed"))
    if not rec:
        return None
    m = re.fullmatch(r"at://(did:[a-z]+:[A-Za-z0-9._:%-]+)/app\.bsky\.feed\.post/([A-Za-z0-9]+)", str(rec.get("uri") or ""))
    if not m:
        return None
    did, rkey = m.groups()
    author = rec.get("author")
    handle = str(author.get("handle") or "") if isinstance(author, dict) else ""
    if not re.fullmatch(r"[A-Za-z0-9.-]+", handle) or handle.endswith(".invalid"):
        handle = did
    return {
        "url": f"https://bsky.app/profile/{handle}/post/{rkey}",
        "handle": handle,
        "own_media": "1" if _has_media(post.get("embed")) else "",
    }


def _images_from_post(post: dict) -> list[str]:
    out: list[str] = []
    for embed in _media_embeds(post):
        _images_from_embed(embed, out)
    # De-dupe while preserving order.
    return list(dict.fromkeys(out))


def _video_from_embed(embed: object) -> dict[str, str] | None:
    """Return {"thumbnail", "playlist", "width", "height"} for a video embed
    (recursing into recordWithMedia), or None if the post has no video.

    width/height (from the embed's own aspectRatio, when present) are the
    video's real dimensions -- a portrait clip (height > width, common for a
    phone-shot vertical video) stretched to the article's full column width
    via the plain CSS width:100%/height:auto rule renders extremely tall.
    Carried through as HTML width/height attributes so the same portrait-cap
    treatment images already get (applyPortraitImageCap) can size it correctly
    without needing metadata to load first -- the video is preload="none",
    so videoWidth/videoHeight aren't available until playback starts.
    """
    if not isinstance(embed, dict):
        return None
    etype = str(embed.get("$type") or "")
    if etype.startswith("app.bsky.embed.video"):
        thumb, playlist = embed.get("thumbnail"), embed.get("playlist")
        if thumb and playlist:
            out = {"thumbnail": str(thumb), "playlist": str(playlist)}
            aspect = embed.get("aspectRatio")
            if isinstance(aspect, dict) and aspect.get("width") and aspect.get("height"):
                try:
                    out["width"], out["height"] = str(int(aspect["width"])), str(int(aspect["height"]))
                except TypeError, ValueError, OverflowError:
                    pass
            return out
        return None
    if etype.startswith("app.bsky.embed.recordWithMedia"):
        return _video_from_embed(embed.get("media"))
    return None


def _fetch_post(at_uri: str) -> dict | None:
    """Fetch and cache the raw post-view dict for an ``at://`` URI. Returns
    None on any error or if the post isn't found."""
    now = time.time()
    with _cache_lock:
        hit = _cache.get(at_uri)
        if hit and now - hit[0] < _TTL_SECONDS:
            return hit[1]
    post: dict | None = None
    stored_at = now
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
            resp = client.get(_API_GET_POSTS, params={"uris": at_uri})
            resp.raise_for_status()
            posts = resp.json().get("posts", [])
            if posts:
                post = posts[0]
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("[bsky] getPosts failed for %s: %s", at_uri, exc)
        post = None
        # A 4xx (429 included) is the server saying no: keep the full TTL. Otherwise backdate so the entry expires early.
        if not (isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500):
            stored_at = time.time() - _TTL_SECONDS + _FAILURE_TTL_SECONDS
    with _cache_lock:
        hit = _cache.get(at_uri)
        # A concurrent lookup may have succeeded while this one was failing: keep its post.
        if post is None and hit and hit[1] is not None and now - hit[0] < _TTL_SECONDS:
            return hit[1]
        _cache[at_uri] = (stored_at, post)
        _evict_locked(now, at_uri)
    return post


def fetch_post_images(at_uri: str | None) -> list[str]:
    """Return the CDN image URLs for a Bluesky post given its ``at://`` URI —
    a video post's static thumbnail counts as an "image" here too.

    Cached in-memory for an hour (see ``_fetch_post`` for failures). Returns [] on any error or for a post with no
    images (e.g. text-only or external-link embeds)."""
    if not at_uri or not at_uri.startswith("at://"):
        return []
    post = _fetch_post(at_uri)
    return _images_from_post(post) if post else []


def _card_from_embed(embed: object) -> dict[str, str] | None:
    """Return {"uri", "title", "description", "thumb"} for an external link-card embed (recursing into recordWithMedia)."""
    if not isinstance(embed, dict):
        return None
    etype = str(embed.get("$type") or "")
    if etype.startswith("app.bsky.embed.external"):
        ext = embed.get("external")
        if isinstance(ext, dict) and ext.get("uri"):
            card = {k: str(ext.get(k) or "") for k in ("uri", "title", "description", "thumb")}
            # The card is author-controlled: only http(s) may become a link or image src (no javascript:/data:).
            if not card["uri"].lower().startswith(("http://", "https://")):
                return None
            if not card["thumb"].lower().startswith(("http://", "https://")):
                card["thumb"] = ""
            return card
        return None
    if etype.startswith("app.bsky.embed.recordWithMedia"):
        return _card_from_embed(embed.get("media"))
    return None


def fetch_post_card(at_uri: str | None) -> dict[str, str] | None:
    """Return the link card (uri/title/description/thumb) for a post with an external embed, or None.

    Shares the cached fetch with ``fetch_post_images``."""
    if not at_uri or not at_uri.startswith("at://"):
        return None
    post = _fetch_post(at_uri)
    if not post:
        return None
    return next((c for c in map(_card_from_embed, _media_embeds(post)) if c), None)


def fetch_post_video(at_uri: str | None) -> dict[str, str] | None:
    """Return {"thumbnail", "playlist"} for a Bluesky video post given its
    ``at://`` URI, or None if the post isn't a video (or on any error).

    Shares ``fetch_post_images``'s cached fetch — calling both for the same
    post costs one API request, not two."""
    if not at_uri or not at_uri.startswith("at://"):
        return None
    post = _fetch_post(at_uri)
    if not post:
        return None
    return next((v for v in map(_video_from_embed, _media_embeds(post)) if v), None)
