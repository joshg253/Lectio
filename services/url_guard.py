"""SSRF guardrail for outbound URL fetches.

Lectio fetches URLs that originate from external feed content (entry links,
og:image targets, source-page scraping). On a VPS with private-network access
(Docker bridges, Tailscale, internal services), an attacker who lands one
malicious feed entry into the user's subscriptions could probe internal
targets via Lectio's HTTP client. This module rejects URLs that resolve to
private/loopback/link-local IP space before the fetch happens.

Usage:
    from services.url_guard import is_safe_outbound_url

    if not is_safe_outbound_url(entry_link):
        return None
    response = httpx.get(entry_link, ...)

Bypass: when LECTIO_DEBUG=1, all checks pass so LAN test feeds and local dev
servers (192.168.x.x, 127.0.0.1) work normally.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import ssl
from urllib.parse import urlparse

import httpx

LOGGER = logging.getLogger("lectio.url_guard")

# Max redirect hops to follow when fetching an externally-influenced URL. Each
# hop is re-validated, so this just bounds work / loops.
DEFAULT_MAX_REDIRECTS = 5

# Largest decompressed body the safe_get helpers read, so a hostile server cannot exhaust memory. Above the 25MB attachment limit.
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


def _build_web_ssl_context() -> ssl.SSLContext:
    """TLS context for fetching arbitrary third-party web content.

    httpx/httpcore's default context advertises a narrower cipher list than
    curl/requests/browsers, which some WAF/CDN edges (e.g. Tumblr) reject at the
    TLS layer — the connection is dropped before any HTTP response ("Server
    disconnected without sending a response"). Resetting to OpenSSL's standard
    ``DEFAULT`` cipher suite matches what ordinary clients present, so those hosts
    stop refusing us. This is a stock TLS config, not JA3/browser spoofing.
    """
    ctx = ssl.create_default_context()
    try:
        ctx.set_ciphers("DEFAULT")
    except ssl.SSLError as exc:
        # Unusual OpenSSL build / FIPS mode may reject the "DEFAULT" string; keep
        # the stock context rather than failing outbound fetches, but log it so
        # the (now environment-dependent) fingerprint is diagnosable.
        LOGGER.warning("could not apply DEFAULT ciphers to web SSL context: %s", exc)
    return ctx


# Built once; shared by all outbound web-content clients.
WEB_SSL_CONTEXT = _build_web_ssl_context()


def build_client(**kwargs) -> httpx.Client:
    """httpx.Client for arbitrary web content, using WEB_SSL_CONTEXT and
    (by default) manual redirect handling so safe_get can revalidate each hop."""
    kwargs.setdefault("verify", WEB_SSL_CONTEXT)
    kwargs.setdefault("follow_redirects", False)
    return httpx.Client(**kwargs)


def build_async_client(**kwargs) -> httpx.AsyncClient:
    """Async counterpart of :func:`build_client` for :func:`safe_get_async`."""
    kwargs.setdefault("verify", WEB_SSL_CONTEXT)
    kwargs.setdefault("follow_redirects", False)
    return httpx.AsyncClient(**kwargs)


class UnsafeURLError(Exception):
    """Raised when a fetch target (initial URL or a redirect hop) is unsafe."""


class ResponseTooLargeError(httpx.RequestError):
    """A response body over the size cap, or compressed in layers. An httpx error, so fetch callers treat it as a failed request."""


def _refuse_stacked_encoding(resp: httpx.Response) -> None:
    """Refuse more than one Content-Encoding layer: httpx decodes each chunk through all of them with no output limit."""
    codings = [c.strip().lower() for c in resp.headers.get_list("content-encoding", split_commas=True)]
    if len([c for c in codings if c and c != "identity"]) > 1:
        raise ResponseTooLargeError("stacked Content-Encoding", request=resp.request)


def _append_capped(buf: bytearray, chunk: bytes, max_bytes: int, resp: httpx.Response) -> None:
    buf.extend(chunk)
    if len(buf) > max_bytes:
        raise ResponseTooLargeError(f"response over {max_bytes} bytes", request=resp.request)


def _read_capped(resp: httpx.Response, max_bytes: int) -> None:
    """``resp.read()`` with a size cap."""
    _refuse_stacked_encoding(resp)
    buf = bytearray()
    for chunk in resp.iter_bytes():
        _append_capped(buf, chunk, max_bytes, resp)
    resp._content = bytes(buf)  # what read() sets; httpx has no public way to read with a limit and keep the Response usable


async def _aread_capped(resp: httpx.Response, max_bytes: int) -> None:
    _refuse_stacked_encoding(resp)
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        _append_capped(buf, chunk, max_bytes, resp)
    resp._content = bytes(buf)


def _debug_bypass_enabled() -> bool:
    return os.getenv("LECTIO_DEBUG", "0") == "1"


def _is_private_or_local(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        # Unparseable address — refuse to fetch.
        return True
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified


def is_safe_outbound_url(url: str) -> bool:
    """Return True if the URL is safe to fetch from a public-internet host.

    Returns False when:
      - URL is malformed or non-http(s)
      - Hostname is missing
      - Hostname resolves to any private / loopback / link-local IP

    Returns True (bypassing all checks) when LECTIO_DEBUG=1 so dev workflows
    pointing at LAN feeds aren't blocked.
    """
    if _debug_bypass_enabled():
        return True

    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False

    # If the hostname is a literal IP, check it directly without going through DNS.
    try:
        ipaddress.ip_address(host)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False
    if is_literal_ip and _is_private_or_local(host):
        return False

    # Resolve the hostname to all addresses; refuse if any are private. (DNS
    # rebinding mitigation: if any returned address is internal, treat the
    # whole URL as unsafe even if other addresses are public.)
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror, UnicodeError:
        # DNS lookup failed; refuse rather than fetch into an unknown target.
        return False
    has_public = False
    for info in infos:
        sockaddr = info[4]
        # sockaddr is (host, port) for AF_INET or (host, port, flowinfo, scopeid)
        # for AF_INET6 — host is always a str.
        ip_str = str(sockaddr[0])
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        # Link-local IPv6 (fe80::/10) addresses are interface artifacts returned
        # by getaddrinfo on some container networking configurations. They are not
        # actual server addresses, so exclude them from the rebinding check.
        if ip.is_link_local:
            continue
        if _is_private_or_local(ip_str):
            return False
        has_public = True
    # Require at least one confirmed public address (guards against all-private results).
    return has_public


def ensure_safe_outbound_url(url: str) -> str:
    """Validate ``url`` for outbound use, returning it unchanged when safe.

    Convenience wrapper for call sites that build a request URL from
    user-supplied input (e.g. migration source servers) and want to fail closed
    inline. Raises :class:`UnsafeURLError` when the URL is malformed, non-http(s),
    or resolves to private / loopback / link-local space. Honors the
    ``LECTIO_DEBUG`` bypass via :func:`is_safe_outbound_url`.
    """
    if not is_safe_outbound_url(url):
        raise UnsafeURLError(url)
    return url


def _redirect_target(resp: httpx.Response) -> str | None:
    """Absolute URL of a redirect response's Location, or None."""
    loc = resp.headers.get("location")
    if not loc:
        return None
    # Resolve relative redirects against the responding request's URL.
    return str(resp.url.join(loc))


def safe_get(
    client: httpx.Client,
    url: str,
    *,
    headers: dict | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> httpx.Response:
    """SSRF-safe sync GET that validates the initial URL AND every redirect hop.

    ``client`` MUST be created with ``follow_redirects=False`` so this function
    controls redirect handling. Each hop is checked with
    :func:`is_safe_outbound_url` before the request is made, closing the gap
    where httpx's automatic redirect following would bounce a public URL to an
    internal address after the pre-check passed. Raises :class:`UnsafeURLError`
    for an unsafe hop or too many redirects, and :class:`ResponseTooLargeError` for a body over ``max_bytes``.
    """
    current = url
    for _ in range(max_redirects + 1):
        if not is_safe_outbound_url(current):
            raise UnsafeURLError(current)
        with client.stream("GET", current, headers=headers) as resp:
            nxt = _redirect_target(resp) if resp.is_redirect else None
            if nxt is not None:
                current = nxt
                continue
            _read_capped(resp, max_bytes)  # includes a 3xx without Location, handed back as-is
            return resp
    raise UnsafeURLError(f"too many redirects starting from {url!r}")


def safe_get_prefix(
    client: httpx.Client,
    url: str,
    *,
    max_bytes: int,
    headers: dict | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
) -> tuple[str, str, int]:
    """SSRF-safe GET that reads at most *max_bytes* of the (decompressed) body, then drops the connection.

    Returns ``(text, final_url, status_code)``. For metadata that lives near the top of a page (``<meta>`` tags): the rest of the
    document, inline scripts included, is never downloaded. Same per-hop validation as :func:`safe_get`; ``client`` MUST be built
    with ``follow_redirects=False``.
    """
    current = url
    for _ in range(max_redirects + 1):
        if not is_safe_outbound_url(current):
            raise UnsafeURLError(current)
        with client.stream("GET", current, headers=headers) as resp:
            if resp.is_redirect:
                nxt = _redirect_target(resp)
                if nxt is None:
                    return "", str(resp.url), resp.status_code
                current = nxt
                continue
            _refuse_stacked_encoding(resp)
            buf = bytearray()
            for chunk in resp.iter_bytes():
                buf.extend(chunk)
                if len(buf) >= max_bytes:
                    break
            text = bytes(buf[:max_bytes]).decode(resp.encoding or "utf-8", errors="replace")
            return text, str(resp.url), resp.status_code
    raise UnsafeURLError(f"too many redirects starting from {url!r}")


def safe_post(
    client: httpx.Client,
    url: str,
    *,
    data: dict | None = None,
    headers: dict | None = None,
) -> httpx.Response:
    """SSRF-safe sync POST. Validates the URL and does NOT follow redirects.

    Unlike :func:`safe_get` there is no hop loop: a redirected POST is not
    something any caller here wants, and re-issuing a body at a new location is
    exactly the shape that turns one guarded request into an unguarded one. A
    3xx is handed back as-is for the caller to reject.
    """
    if not is_safe_outbound_url(url):
        raise UnsafeURLError(url)
    return client.post(url, data=data, headers=headers)


def safe_head_follow(
    url: str,
    *,
    timeout: float = 5.0,
    headers: dict | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
) -> httpx.Response:
    """SSRF-safe HEAD that follows redirects with per-hop validation.

    HEAD counterpart of :func:`safe_get` for liveness probes that need the
    final destination (e.g. the saved-articles URL checker): every hop is
    checked with :func:`is_safe_outbound_url` before the request is made.
    Returns the final (non-3xx) response — its ``.url`` is the destination.
    Raises :class:`UnsafeURLError` for an unsafe hop or too many redirects.
    """
    with build_client(timeout=timeout, headers=headers) as client:
        current = url
        for _ in range(max_redirects + 1):
            if not is_safe_outbound_url(current):
                raise UnsafeURLError(current)
            resp = client.head(current)
            if resp.is_redirect:
                nxt = _redirect_target(resp)
                if nxt is None:
                    return resp
                current = nxt
                continue
            return resp
    raise UnsafeURLError(f"too many redirects starting from {url!r}")


def safe_head(
    url: str,
    *,
    timeout: float = 5.0,
    headers: dict | None = None,
) -> httpx.Response:
    """SSRF-safe HEAD probe with its own ``follow_redirects=False`` client.

    HEAD has no per-hop revalidation counterpart to :func:`safe_get` (a redirect
    just comes back as a 3xx), so this validates the target URL up front and
    refuses to follow redirects, closing the redirect-to-internal bypass for the
    image-fetchability / comic-URL probes. Raises :class:`UnsafeURLError` for an
    unsafe target.
    """
    if not is_safe_outbound_url(url):
        raise UnsafeURLError(url)
    with build_client(timeout=timeout, headers=headers) as client:
        return client.head(url)


async def safe_get_async(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> httpx.Response:
    """Async counterpart of :func:`safe_get`. ``client`` MUST use
    ``follow_redirects=False``."""
    current = url
    for _ in range(max_redirects + 1):
        if not is_safe_outbound_url(current):
            raise UnsafeURLError(current)
        async with client.stream("GET", current, headers=headers) as resp:
            nxt = _redirect_target(resp) if resp.is_redirect else None
            if nxt is not None:
                current = nxt
                continue
            await _aread_capped(resp, max_bytes)
            return resp
    raise UnsafeURLError(f"too many redirects starting from {url!r}")
