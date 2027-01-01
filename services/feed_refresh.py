from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterable
from datetime import datetime, timezone
from typing import Any, cast
from urllib.parse import urlparse

import socks  # pysocks — for isinstance checks distinguishing a dead proxy from a refused fetch

from services import bot_challenge, tenancy
from services.entry_dates import MANUAL_DATE_MARK


def _feed_domain(feed_url: str) -> str:
    """Return the netloc (host[:port]) of a feed URL, lower-cased."""
    try:
        return urlparse(feed_url).netloc.lower()
    except Exception:
        return ""


# Domain-level backoff tracks host *reachability* and must re-probe often — much
# sooner than the per-feed backoff cap (~24h). A stuck domain backoff otherwise
# starves every feed on a high-fanout host (e.g. 692 youtube.com subscriptions).
_DOMAIN_BACKOFF_MAX_SECONDS = 3600  # 1h: re-probe an unreachable host hourly.
# Require several consecutive failures before a low-fanout host is treated as
# down. One blip must not skip its batch.
_DOMAIN_BACKOFF_MIN_FAILURES = 3
# Hosts with at least this many feeds in a batch are EXEMPT from domain-level
# backoff. reader doesn't reliably expose an HTTP status on its exceptions (real
# youtube.com 404s arrive with status=None), so a few dead channels look like
# transport failures and would otherwise starve all 692 subscriptions. Per-feed
# backoff already handles the dead ones; the domain guard is only useful for
# small hosts where a burst to a down server is worth avoiding.
_MOVED_MEMORY_SECONDS = 3600.0  # longer than any refresh batch takes to reach its rules pass
_HIGH_FANOUT_DOMAIN_FEEDS = 8
# A tight burst of hundreds of requests to one host gets throttled (YouTube RSS
# returns spurious 404s to a ~700-feed burst even though each feed is fine
# one-at-a-time). Pace requests to a high-fanout host so we stay a polite client
# and don't trip its rate limit; feeds to other hosts run at full speed between.
_HIGH_FANOUT_PACE_SECONDS = 0.7


def _tenant_key() -> str:
    try:
        return tenancy.current_user_id()
    except tenancy.TenancyUnboundError:
        return ""


class FeedRefreshService:
    """Encapsulates feed refresh orchestration and failure backoff state."""

    def __init__(
        self,
        *,
        get_meta_connection: Callable[[], sqlite3.Connection],
        get_reader: Callable[[], Any],
        fetch_and_store_youtube_durations: Callable[[str], None],
        fetch_and_store_lead_images: Callable[[str], None],
        format_datetime_for_ui: Callable[[datetime | None], str | None],
        logger: logging.Logger,
        refresh_debug_enabled: bool,
        failed_feed_backoff_base_seconds: int,
        failed_feed_backoff_max_seconds: int,
        on_fetch_refused: Callable[[str], bool] | None = None,
        on_fetch_still_blocked: Callable[[str], bool] | None = None,
        on_bot_challenge_still_blocked: Callable[[str], bool] | None = None,
        on_fetch_still_blocked_via_proxy: Callable[[str], bool] | None = None,
        on_proxy_unreachable: Callable[[str], None] | None = None,
        progress_hook: Callable[[str], None] | None = None,
        on_new_entries: Callable[[str], None] | None = None,
        is_externally_synced: Callable[[str], bool] | None = None,
        sync_externally: Callable[[list[str]], None] | None = None,
    ) -> None:
        self._get_meta_connection = get_meta_connection
        # Feeds another service keeps filled (Reddit via Redlisten): never fetched directly here, and any stale failure is cleared.
        self._is_externally_synced = is_externally_synced
        # Fills those feeds on any refresh except the scheduler's (external_sync=False), which runs its own paced sweep for them.
        self._sync_externally = sync_externally
        # Called with a feed_url right after its refresh stored new entries (only for calls with ``inline_followups``), so per-feed
        # automation (tag-filter and mark-as-read rules) acts while a long paced batch is still running instead of waiting for the
        # end-of-pass dispatch.
        self._on_new_entries = on_new_entries
        self._get_reader = get_reader
        self._fetch_and_store_youtube_durations = fetch_and_store_youtube_durations
        self._fetch_and_store_lead_images = fetch_and_store_lead_images
        self._format_datetime_for_ui = format_datetime_for_ui
        self._logger = logger
        self._in_flight: set[tuple[str, str]] = set()
        self._in_flight_lock = threading.Lock()
        # Narrower than _in_flight, which covers a whole batch from the start: what a pass is fetching or delivering from right now, and
        # what a Change URL or Combine is holding.
        self._feed_state = threading.Condition()
        self._fetching: set[tuple[str, str]] = set()
        self._delivering: Counter[tuple[str, str]] = Counter()
        self._held: set[tuple[str, str]] = set()
        self._moved: dict[tuple[str, str], tuple[str, float]] = {}  # (user, old URL) -> (new URL, when)
        self._refresh_debug_enabled = refresh_debug_enabled
        self._failed_feed_backoff_base_seconds = failed_feed_backoff_base_seconds
        self._failed_feed_backoff_max_seconds = failed_feed_backoff_max_seconds
        # Called with a feed_url when an honest-UA fetch is refused (403/415/429/
        # 503/timeout) or blocked by a challenge page. Should flag the feed for
        # browser-identity escalation and return True if it was newly flagged (so
        # this cycle can retry it). Keeps the good-citizen escalation policy out
        # of the service layer.
        self._on_fetch_refused = on_fetch_refused
        # Called with a feed_url when browser-UA was already in play (flagged
        # this cycle or earlier) and the fetch still failed the same way. Should
        # flag the feed for as-needed proxy escalation (a no-op unless the
        # caller's mode is actually as_needed) and return True if newly flagged.
        self._on_fetch_still_blocked = on_fetch_still_blocked
        # Called with a feed_url when the proxy was already in play and the
        # fetch is STILL specifically a bot-challenge page (not any refusal —
        # see _is_bot_challenge). Should flag the feed for FlareSolverr
        # escalation (a no-op unless configured/opted into) and return True if
        # newly flagged. Sits between on_fetch_still_blocked (proxy) and
        # on_fetch_still_blocked_via_proxy (last-resort) in the chain, gated
        # narrower than either — a real challenge solve is wasted on a failure
        # that isn't one.
        self._on_bot_challenge_still_blocked = on_bot_challenge_still_blocked
        # Called with a feed_url when the outbound proxy was already in play
        # (flagged this cycle or earlier, so this fetch already went through it)
        # and it's still failing the same way. Should flag the feed for the
        # last-resort backend (a no-op unless configured/opted into) and return
        # True if newly flagged. One rung deeper than on_fetch_still_blocked,
        # same shape.
        self._on_fetch_still_blocked_via_proxy = on_fetch_still_blocked_via_proxy
        # Called with a feed_url when an outbound proxy itself refused the
        # connection (not the site) — should mark whichever backend was actually
        # in play for that feed down for a cooldown so this and subsequent
        # fetches skip it and fall back to an earlier tier instead of
        # hard-failing. A dead proxy backend must never be worse than not having
        # one.
        self._on_proxy_unreachable = on_proxy_unreachable
        # Called with a short stage label each time the refresh advances. The
        # scheduler watchdog uses it to tell "slow but moving" (a full-library
        # pass legitimately runs for an hour) from "stuck on one socket read".
        self._progress_hook = progress_hook

    def _note_progress(self, stage: str) -> None:
        if self._progress_hook is None:
            return
        try:
            self._progress_hook(stage)
        except Exception:  # noqa: BLE001 — telemetry must never break a refresh
            pass

    @staticmethod
    def _is_fetch_refusal(exc: Exception) -> bool:
        """True when an exception looks like a host refusing our honest client —
        an HTTP 403/415/429/503 or a connection timeout/hang — i.e. something a
        browser identity might get past. 401/404/410 are NOT refusals of this kind
        (auth/missing/gone), so they don't escalate."""
        status = FeedRefreshService._http_status_of(exc)
        if status in (403, 415, 429, 503):
            return True
        detail = str(exc).lower()
        if any(code in detail for code in ("403", "415", "429", "503")):
            return True
        return "timed out" in detail or "timeout" in detail or "connecttimeout" in detail

    @staticmethod
    def _exception_chain(exc: BaseException) -> "list[BaseException]":
        """Every exception reachable from exc via __cause__ (explicit `raise ...
        from e`) or __context__ (implicit, set automatically when a new exception
        is raised inside an except block) — a real chain can use either or both
        at different hops (confirmed empirically: requests/urllib3/pysocks mix
        both styles wrapping a dead-proxy connection failure), so a type check
        only on __cause__ silently misses exceptions further down. Cycle-safe."""
        seen: set[int] = set()
        chain: list[BaseException] = []
        stack: list[BaseException] = [exc]
        while stack:
            cur = stack.pop()
            if id(cur) in seen:
                continue
            seen.add(id(cur))
            chain.append(cur)
            if cur.__cause__ is not None:
                stack.append(cur.__cause__)
            if cur.__context__ is not None:
                stack.append(cur.__context__)
        return chain

    @staticmethod
    def _is_refusal_or_challenge(exc: Exception) -> bool:
        """_is_fetch_refusal, plus a bot-challenge page (Cloudflare etc.) — a
        different signal (the site served a challenge instead of the feed) but
        one a browser identity or a different exit IP might equally get past.
        reader wraps the original exception, so check the whole chain, not just
        the immediate exception."""
        if any(isinstance(e, bot_challenge.FeedBlockedError) for e in FeedRefreshService._exception_chain(exc)):
            return True
        return FeedRefreshService._is_fetch_refusal(exc)

    @staticmethod
    def _is_bot_challenge(exc: Exception) -> bool:
        """Narrower than _is_refusal_or_challenge: only a real challenge page
        (Cloudflare/DDoS-Guard etc), not a plain 403/429/503/timeout. Gates
        FlareSolverr escalation — it spins up a real headless Chrome to SOLVE a
        challenge, so it is wasted (and slow) on a failure that isn't one; a
        plain IP-reputation block wants a different exit IP instead, not a
        browser that still presents the same IP unless separately stacked with
        one."""
        return any(isinstance(e, bot_challenge.FeedBlockedError) for e in FeedRefreshService._exception_chain(exc))

    @staticmethod
    def _is_proxy_unreachable(exc: Exception) -> bool:
        """True when the failure is the proxy backend itself refusing/failing the
        connection (pysocks' socks.ProxyError and subclasses) — NOT the site.
        Both look like a generic requests.exceptions.ConnectionError at the top
        level (same class, same generic message shape), so the only reliable
        signal is this exception type somewhere down the chain."""
        return any(isinstance(e, socks.ProxyError) for e in FeedRefreshService._exception_chain(exc))

    def compute_failed_feed_backoff_seconds(self, consecutive_failures: int) -> int:
        failures = max(1, int(consecutive_failures))
        backoff = self._failed_feed_backoff_base_seconds * (2 ** (failures - 1))
        return min(backoff, self._failed_feed_backoff_max_seconds)

    def format_retry_epoch_for_ui(self, epoch_seconds: float | int | None) -> str | None:
        if epoch_seconds is None:
            return None
        try:
            dt = datetime.fromtimestamp(float(epoch_seconds), tz=timezone.utc)
        except Exception:
            return None
        return self._format_datetime_for_ui(dt)

    def _reader_retry_times(self, feed_urls: list[str]) -> dict[str, float]:
        """reader's own ``update_after`` per feed that reader still records an error for. Scheduled runs wait for it, and it doubles
        on each failed fetch (up to 7 days), so it can be well past Lectio's ``next_retry_at``. Without an error it is only pacing."""
        if not feed_urls:
            return {}
        times: dict[str, float] = {}
        with self._get_reader() as reader:
            for feed_url in feed_urls:
                try:
                    feed = reader.get_feed(feed_url, None)
                    if feed and feed.update_after and feed.last_exception:
                        times[feed_url] = feed.update_after.timestamp()
                except Exception:
                    self._logger.debug("could not read update_after for %s", feed_url, exc_info=True)
        return times

    def get_problematic_feeds(self, conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, object]]:
        rows = conn.execute(
            """
            SELECT
                s.feed_url,
                s.consecutive_failures,
                s.next_retry_at,
                s.last_error,
                s.last_failure_at,
                s.acknowledged_at,
                MIN(ff.folder_id) AS folder_id
            FROM feed_failure_state s
            JOIN folder_feeds ff ON ff.feed_url = s.feed_url
            WHERE s.consecutive_failures > 0
            GROUP BY s.feed_url, s.consecutive_failures, s.next_retry_at, s.last_error, s.last_failure_at, s.acknowledged_at
            ORDER BY s.acknowledged_at ASC NULLS FIRST, s.next_retry_at DESC, s.consecutive_failures DESC, s.feed_url ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        labels = dict(self.FAILURE_CATEGORIES)
        result: list[dict[str, object]] = []
        # Another service fills externally synced feeds (a stale failure from before, or on a paused feed, is not a failure to show).
        rows = [row for row in rows if not self.is_externally_synced(str(row["feed_url"]))]
        reader_retry = self._reader_retry_times([str(row["feed_url"]) for row in rows])
        for row in rows:
            last_error = str(row["last_error"] or "")
            category = self.categorize_failure(last_error)
            retry_times = [t for t in (row["next_retry_at"], reader_retry.get(str(row["feed_url"]))) if t is not None]
            next_retry_at = float(max(retry_times)) if retry_times else None
            result.append(
                {
                    "feed_url": str(row["feed_url"]),
                    "consecutive_failures": int(row["consecutive_failures"] or 0),
                    "next_retry_at": next_retry_at,
                    "last_failure_at": float(row["last_failure_at"]) if row["last_failure_at"] is not None else None,
                    "next_retry_display": self.format_retry_epoch_for_ui(next_retry_at),
                    "last_error": last_error,
                    "category": category,
                    "category_label": labels.get(category, "Other"),
                    "folder_id": int(row["folder_id"]) if row["folder_id"] is not None else None,
                    "acknowledged_at": float(row["acknowledged_at"]) if row["acknowledged_at"] is not None else None,
                }
            )
        # The query ordered by Lectio's own retry time; reorder (stably) by the one shown.
        result.sort(
            key=lambda r: (r["acknowledged_at"] is not None, cast(float, r["acknowledged_at"] or 0), -cast(float, r["next_retry_at"] or 0))
        )
        return result

    # Fail categories for the Failing Feeds filter. Ordered most-specific first;
    # matched against the stored (already-humanized) last_error text, and robust
    # to a few raw reader phrasings too. Key -> label.
    FAILURE_CATEGORIES: tuple[tuple[str, str], ...] = (
        ("blocked", "Blocked (403)"),
        ("rate_limited", "Rate-limited (429)"),
        ("auth", "Auth required (401)"),
        ("gone", "Gone (410)"),
        ("not_found", "Not found (404)"),
        ("dns", "Host unreachable (DNS)"),
        ("tls", "TLS/cert error"),
        ("timeout", "Timed out"),
        ("not_feed", "Not a valid feed"),
        ("other", "Other"),
    )

    @staticmethod
    def categorize_failure(last_error: str | None) -> str:
        """Bucket a stored last_error into a FAILURE_CATEGORIES key so the
        Failing Feeds list can filter by cause (alive-but-blocked vs moved vs
        truly gone). Deterministic; shared with the tag-as-keep backfill triage."""
        e = (last_error or "").lower()
        if "403" in e or "forbidden" in e:
            return "blocked"
        if "429" in e or "rate-limit" in e or "too many requests" in e:
            return "rate_limited"
        if "401" in e or "unauthorized" in e or "requires authentication" in e:
            return "auth"
        if "410" in e or "gone" in e:
            return "gone"
        if "404" in e or "not found" in e:
            return "not_found"
        if "dns" in e or "resolve the feed host" in e or "name resolution" in e or "name or service not known" in e:
            return "dns"
        if "tls" in e or "ssl" in e or "certificate" in e:
            return "tls"
        if "timed out" in e or "timeout" in e:
            return "timeout"
        if (
            "html" in e
            or "parsed as a valid rss" in e
            or "unknown feed type" in e
            or "no parser" in e
            or "parseerror" in e
            or "not a feed" in e
        ):
            return "not_feed"
        return "other"

    def humanize_feed_exception(self, last_exception: object) -> str:
        raw_detail = str(getattr(last_exception, "value_str", None) or str(last_exception))
        detail = " ".join(raw_detail.split())
        lowered = detail.lower()

        if "connecttimeout" in lowered or "timed out" in lowered:
            return (
                "Connection timed out while contacting this feed server. "
                "The feed host may be down or slow, or the network path may be blocked."
            )
        if "name or service not known" in lowered or "temporary failure in name resolution" in lowered:
            return "Could not resolve the feed host name (DNS lookup failed)."
        if "certificate" in lowered or "ssl" in lowered or "tls" in lowered:
            return "TLS/SSL handshake failed while connecting to the feed URL."
        if "403" in lowered or "forbidden" in lowered:
            return "The feed server denied access (HTTP 403 Forbidden). The server may be blocking this IP or user-agent."
        if "410" in lowered or "gone" in lowered:
            return "The feed has been permanently removed (HTTP 410 Gone). Feed updates have been disabled."
        if "404" in lowered or "not found" in lowered:
            return "The feed URL returned not found (HTTP 404)."
        if "401" in lowered or "unauthorized" in lowered:
            return "The feed requires authentication (HTTP 401 Unauthorized)."
        if "429" in lowered or "too many requests" in lowered:
            return "The feed server is rate-limiting requests (HTTP 429)."
        if "text/html" in lowered or "no parser for mime type" in lowered:
            return (
                "The feed URL returned an HTML page instead of RSS/Atom. The server may be "
                "blocking automated requests or the URL may be wrong."
            )
        if "parseerror" in lowered or "xml" in lowered or "invalid" in lowered:
            return "The feed response could not be parsed as a valid RSS/Atom document."

        if len(detail) > 260:
            return f"{detail[:257]}..."
        return detail or "An unknown feed retrieval error occurred."

    @staticmethod
    def _http_status_of(exc: object) -> int | None:
        """Pull the HTTP status off a reader update exception, if it carries one.

        reader wraps a failed retrieve in a plain ParseError with no ``http_info``; the status then lives on the chained requests
        ``HTTPError.response``. Check ``http_info`` first, then ``response.status_code``, along the ``__cause__`` chain."""
        if not isinstance(exc, BaseException):
            return None
        seen: set[int] = set()
        cur: BaseException | None = exc
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            status = getattr(getattr(cur, "http_info", None), "status", None)
            if not isinstance(status, int):
                status = getattr(getattr(cur, "response", None), "status_code", None)
            if isinstance(status, int):
                return status
            # Only the explicit `raise ... from` link: an implicit __context__ may be an unrelated earlier error, and this status
            # drives the destructive 410 auto-disable.
            cur = cur.__cause__
        return None

    def _record_fetch_history(
        self,
        conn,
        feed_url: str,
        status: str,
        *,
        http_status: int | None = None,
        new_entries: int | None = None,
        duration_ms: int | None = None,
        error: str | None = None,
    ) -> None:
        """Append one row to the per-feed fetch history. Best-effort: history is
        diagnostic, so a logging failure must never break the refresh itself."""
        try:
            conn.execute(
                "INSERT INTO feed_fetch_history"
                " (feed_url, fetched_at, status, http_status, new_entries, duration_ms, error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (feed_url, time.time(), status, http_status, new_entries, duration_ms, error),
            )
        except Exception:
            self._logger.debug("[refresh] fetch-history insert failed for %s", feed_url, exc_info=True)

    def _claim_feeds(self, feed_urls: Iterable[str]) -> list[str]:
        """Return the feeds in *feed_urls* no other pass is updating right now, and mark them in flight."""
        user_id = _tenant_key()
        with self._in_flight_lock:
            claimed = [u for u in dict.fromkeys(feed_urls) if (user_id, u) not in self._in_flight]
            self._in_flight.update((user_id, u) for u in claimed)
        return claimed

    def _release_feeds(self, feed_urls: Iterable[str]) -> None:
        user_id = _tenant_key()
        with self._in_flight_lock:
            self._in_flight.difference_update((user_id, u) for u in feed_urls)

    @contextlib.contextmanager
    def hold_feeds(self, feed_urls: Iterable[str], *, timeout: float) -> Generator[bool]:
        """Keep refresh and delivery passes off *feed_urls* while their URL or ownership changes. Yields False, holding nothing, if
        they are still busy after *timeout* seconds."""
        user_id = _tenant_key()
        keys = {(user_id, u) for u in feed_urls}
        deadline = time.monotonic() + timeout

        def _idle() -> bool:
            return not keys & self._fetching and not any(self._delivering[k] for k in keys)

        with self._feed_state:
            held = self._feed_state.wait_for(lambda: not keys & self._held, timeout)
            if held:
                # Marked before waiting, so no new fetch or delivery can start while the running ones drain.
                self._held |= keys
                held = self._feed_state.wait_for(_idle, max(0.0, deadline - time.monotonic()))
                if not held:
                    self._held -= keys
                    self._feed_state.notify_all()
        try:
            yield held
        finally:
            if held:
                with self._feed_state:
                    self._held -= keys
                    self._feed_state.notify_all()

    @contextlib.contextmanager
    def writing(self, feed_url: str) -> Generator[str]:
        """Keep Change URL and Combine off *feed_url* while another service stores entries for it. Yields its current address."""
        with self.delivering([feed_url]):
            with self._get_reader() as reader:
                live = reader.get_feed(feed_url, None) is not None  # subscribed again since it moved: its posts are its own
            yield feed_url if live else self.current_address(feed_url)

    def moved(self, old_url: str, new_url: str) -> None:
        """Remember a Change URL, so a pass that fetched the feed under its old address still delivers from it."""
        user_id = _tenant_key()
        with self._feed_state:
            self._moved.pop((user_id, new_url), None)  # changing back must not leave a loop
            self._moved[(user_id, old_url)] = (new_url, time.monotonic())

    def current_address(self, feed_url: str) -> str:
        """Where a feed that recently changed URL is now; *feed_url* itself if it has not moved."""
        user_id, seen = _tenant_key(), {feed_url}
        with self._feed_state:
            while True:
                new_url, when = self._moved.get((user_id, feed_url), ("", 0.0))
                if not new_url or new_url in seen or time.monotonic() - when >= _MOVED_MEMORY_SECONDS:
                    return feed_url
                seen.add(new_url)
                feed_url = new_url

    def _with_new_addresses(self, user_id: str, feed_urls: set[str]) -> set[str]:
        result, todo = set(feed_urls), list(feed_urls)
        while todo:
            new_url, when = self._moved.get((user_id, todo.pop()), ("", 0.0))
            if new_url and new_url not in result and time.monotonic() - when < _MOVED_MEMORY_SECONDS:
                result.add(new_url)
                todo.append(new_url)
        return result

    @contextlib.contextmanager
    def delivering(self, feed_urls: Iterable[str]) -> Generator[set[str]]:
        """Mark *feed_urls* as being read, written or sent from, waiting out a hold first. Yields them plus any address one of them
        has moved to."""
        user_id = _tenant_key()
        requested = set(feed_urls)
        current: set[str] = set()

        def _free() -> bool:
            current.clear()
            current.update(self._with_new_addresses(user_id, requested))
            return self._held.isdisjoint((user_id, u) for u in current)

        with self._feed_state:
            self._feed_state.wait_for(_free)
            keys = [(user_id, u) for u in current]
            self._delivering.update(keys)
        try:
            yield current
        finally:
            with self._feed_state:
                self._delivering.subtract(keys)
                self._delivering += Counter()  # drops the zero counts
                self._feed_state.notify_all()

    def _each_unheld(self, feed_urls: Iterable[str], held: list[str] | None = None) -> Generator[str]:
        """Yield the feeds nobody is holding, each marked as being fetched until the next one is asked for. The rest go into *held*."""
        user_id = _tenant_key()
        for feed_url in feed_urls:
            key = (user_id, feed_url)
            with self._feed_state:
                if key in self._held:
                    if held is not None:
                        held.append(feed_url)
                    continue
                self._fetching.add(key)
            try:
                yield feed_url
            finally:
                self._done_fetching([feed_url])

    def _done_fetching(self, feed_urls: Iterable[str]) -> None:
        user_id = _tenant_key()
        with self._feed_state:
            self._fetching.difference_update((user_id, u) for u in feed_urls)
            self._feed_state.notify_all()

    def _clear_failures(self, feed_urls: list[str]) -> None:
        placeholders = ",".join("?" for _ in feed_urls)
        with self._get_meta_connection() as conn:
            conn.execute(
                "UPDATE feed_failure_state SET consecutive_failures = 0, next_retry_at = NULL, last_error = NULL "
                f"WHERE consecutive_failures > 0 AND feed_url IN ({placeholders})",
                feed_urls,
            )

    def is_externally_synced(self, feed_url: str) -> bool:
        return bool(self._is_externally_synced and self._is_externally_synced(feed_url))

    def update_feeds(
        self,
        feed_urls: Iterable[str],
        *,
        enhance: bool = True,
        bypass_backoff: bool = False,
        inline_followups: bool = False,
        external_sync: bool = True,
    ) -> list[str]:
        """Update *feed_urls*, skipping any feed another pass (scheduler, manual refresh) is already updating: two passes inserting
        the same new entries collide on the entries primary key and fail both feeds. Returns the skipped feeds (usually empty)."""
        requested = list(dict.fromkeys(feed_urls))
        if self._is_externally_synced is not None:
            synced = [u for u in requested if self._is_externally_synced(u)]
            if synced:
                self._clear_failures(synced)
                if self._sync_externally is not None and external_sync:
                    try:
                        self._sync_externally(synced)
                    except Exception:  # noqa: BLE001 — a failed external sync must not break the rest of the refresh
                        self._logger.warning("[refresh] external sync failed", exc_info=True)
                requested = [u for u in requested if u not in set(synced)]
        claimed = self._claim_feeds(requested)
        held: list[str] = []
        try:
            self._update_feeds(claimed, enhance=enhance, bypass_backoff=bypass_backoff, inline_followups=inline_followups, held=held)
        finally:
            self._done_fetching(claimed)  # an exception out of the loop leaves its last feed marked
            self._release_feeds(claimed)
        fetched = set(claimed) - set(held)
        return [u for u in requested if u not in fetched]

    def _update_feeds(
        self,
        feed_urls: Iterable[str],
        *,
        enhance: bool = True,
        bypass_backoff: bool = False,
        inline_followups: bool = False,
        held: list[str] | None = None,
    ) -> None:
        """*bypass_backoff* skips the feed- and domain-level backoff checks and
        reader's own update_after, as reader's update_feed() does (scheduled=False).
        For a deliberate single-feed manual refresh only: the same "one request
        is still polite" reasoning already applied to a never-updated feed's
        first fetch, not something a scheduled or bulk-folder refresh should do
        (that would turn "wait out the backoff" into "hit every backed-off feed
        in the folder on every click")."""
        feed_url_list = list(feed_urls)
        if self._refresh_debug_enabled:
            self._logger.info("[refresh] start: feed_count=%d", len(feed_url_list))

        if not feed_url_list:
            if self._refresh_debug_enabled:
                self._logger.info("[refresh] no feeds to update")
            return

        started_at = time.perf_counter()
        success_count = 0
        error_count = 0
        skipped_count = 0
        now_ts = time.time()

        feed_state_map: dict[str, dict[str, int | float | None]] = {}
        domain_state_map: dict[str, dict[str, int | float | None]] = {}
        # Feeds-per-host in this batch: high-fanout hosts are exempt from
        # domain-level backoff (a few dead feeds must not stall the rest) and are
        # paced (below) so a big burst doesn't get rate-limited.
        domain_feed_counts = Counter(_feed_domain(u) for u in feed_url_list if _feed_domain(u))
        domain_last_request: dict[str, float] = {}
        # Short read transaction: load backoff state, then release the lock
        # immediately so the per-feed HTTP fetches below don't hold it open.
        with self._get_meta_connection() as conn:
            placeholders = ",".join("?" for _ in feed_url_list)
            rows = conn.execute(
                f"SELECT feed_url, consecutive_failures, next_retry_at FROM feed_failure_state WHERE feed_url IN ({placeholders})",
                feed_url_list,
            ).fetchall()
            for row in rows:
                feed_state_map[str(row["feed_url"])] = {
                    "consecutive_failures": int(row["consecutive_failures"] or 0),
                    "next_retry_at": float(row["next_retry_at"]) if row["next_retry_at"] is not None else None,
                }

            # Load domain-level failure state for all domains in this batch.
            domains = list({_feed_domain(u) for u in feed_url_list if _feed_domain(u)})
            if domains:
                domain_placeholders = ",".join("?" for _ in domains)
                domain_rows = conn.execute(
                    "SELECT domain, consecutive_failures, next_retry_at, last_failure_at "
                    f"FROM domain_failure_state WHERE domain IN ({domain_placeholders})",
                    domains,
                ).fetchall()
                for row in domain_rows:
                    domain_state_map[str(row["domain"])] = {
                        "consecutive_failures": int(row["consecutive_failures"] or 0),
                        "next_retry_at": float(row["next_retry_at"]) if row["next_retry_at"] is not None else None,
                        "last_failure_at": float(row["last_failure_at"]) if row["last_failure_at"] is not None else None,
                    }
        # Read transaction committed; meta DB lock released before any HTTP fetches.

        with self._get_reader() as reader:
            for idx, feed_url in enumerate(self._each_unheld(feed_url_list, held), start=1):
                # Before the fetch, so a feed that hangs is the one named in
                # the watchdog's log rather than its predecessor.
                self._note_progress(f"feed {idx}/{len(feed_url_list)} {feed_url}")
                feed_started_at = time.perf_counter()
                feed_state = feed_state_map.get(feed_url) or {}
                domain = _feed_domain(feed_url)
                domain_state = domain_state_map.get(domain) or {}

                # Skip if either the feed-level or domain-level backoff is active.
                feed_next_retry = feed_state.get("next_retry_at")
                domain_high_fanout = domain_feed_counts.get(domain, 0) >= _HIGH_FANOUT_DOMAIN_FEEDS
                # High-fanout hosts are never domain-skipped (ignore any state,
                # incl. a stale pre-fix lock). Otherwise clamp an over-long / stuck
                # backoff to re-probe within the cap of when it was SET (relative to
                # last_failure_at, not now, so it actually expires).
                domain_next_retry = None if domain_high_fanout else domain_state.get("next_retry_at")
                if domain_next_retry is not None:
                    _dom_set_at = domain_state.get("last_failure_at")
                    if _dom_set_at is not None:
                        domain_next_retry = min(domain_next_retry, _dom_set_at + _DOMAIN_BACKOFF_MAX_SECONDS)

                # Also respect reader's built-in update_after (Retry-After,
                # Cache-Control max-age, its own pacing) for scheduled runs. A
                # manual refresh (bypass_backoff) skips it, as reader's own
                # update_feed() does by design (scheduled=False).
                reader_update_after: float | None = None
                never_updated = False
                try:
                    _feed_obj = reader.get_feed(feed_url, None)
                    if _feed_obj is None:  # renamed or removed since this batch was listed: fetching it would record a failure
                        skipped_count += 1
                        continue
                    if _feed_obj and _feed_obj.update_after and not bypass_backoff:
                        reader_update_after = _feed_obj.update_after.timestamp()
                    never_updated = bool(_feed_obj) and _feed_obj.last_updated is None
                except Exception:
                    pass

                # A just-subscribed feed (never fetched) gets its first fetch even
                # while its domain is in backoff: the backoff was earned by *other*
                # feeds' failures, and skipping here leaves the new subscription
                # empty (invisible under the unread filter) for hours with no
                # explanation. One first request to a new URL is still polite;
                # feed-level backoff still applies once this feed itself fails.
                if never_updated:
                    domain_next_retry = None

                effective_next_retry = (
                    max(
                        0.0 if bypass_backoff else (feed_next_retry if feed_next_retry is not None else 0.0),
                        0.0 if bypass_backoff else (domain_next_retry if domain_next_retry is not None else 0.0),
                        reader_update_after if reader_update_after is not None else 0.0,
                    )
                    or None
                )
                if effective_next_retry is not None and effective_next_retry > now_ts:
                    skipped_count += 1
                    if self._refresh_debug_enabled:
                        retry_in_seconds = int(max(1, effective_next_retry - now_ts))
                        _rua = reader_update_after or 0.0
                        if _rua >= (feed_next_retry or 0) and _rua >= (domain_next_retry or 0):
                            source = "reader(429/cache-control)"
                        elif (domain_next_retry or 0) >= (feed_next_retry or 0):
                            source = "domain"
                        else:
                            source = "feed"
                        self._logger.info(
                            "[refresh] skipping %d/%d for %ds %s-backoff: %s",
                            idx,
                            len(feed_url_list),
                            retry_in_seconds,
                            source,
                            feed_url,
                        )
                    continue

                # Pace requests to a high-fanout host so a big burst (e.g. ~700
                # youtube.com subscriptions) doesn't get throttled into spurious
                # 404s. Only consecutive requests to the SAME host wait; other
                # hosts interleave at full speed.
                if domain_high_fanout:
                    _last = domain_last_request.get(domain)
                    if _last is not None:
                        _wait = _HIGH_FANOUT_PACE_SECONDS - (time.monotonic() - _last)
                        if _wait > 0:
                            time.sleep(_wait)
                    domain_last_request[domain] = time.monotonic()

                try:
                    if self._refresh_debug_enabled:
                        self._logger.info("[refresh] updating %d/%d: %s", idx, len(feed_url_list), feed_url)
                    _updated = reader.update_feed(feed_url)
                    success_count += 1
                    # update_feed returns an UpdatedFeed (with new/modified
                    # counts) or None when the feed was unchanged (304).
                    _new_entries = int(getattr(_updated, "new", 0)) if _updated else 0
                    if _new_entries:
                        # Purge THIS feed's re-ingested tombstoned entries
                        # immediately: a paced batch (e.g. ~700 YouTube subs)
                        # can run for an hour+, and the batch-end purge left
                        # resurrected entries visible the whole time.
                        feed_started_at += self._after_new_entries(feed_url, followups=inline_followups)
                    _ok_duration_ms = int((time.perf_counter() - feed_started_at) * 1000)
                    if self._refresh_debug_enabled:
                        elapsed_ms = int((time.perf_counter() - feed_started_at) * 1000)
                        self._logger.info(
                            "[refresh] updated %d/%d in %dms: %s",
                            idx,
                            len(feed_url_list),
                            elapsed_ms,
                            feed_url,
                        )

                    # Short write transaction: released immediately after each feed.
                    with self._get_meta_connection() as conn:
                        conn.execute(
                            """
                                INSERT INTO feed_failure_state (feed_url, consecutive_failures, next_retry_at, last_error, last_success_at)
                                VALUES (?, 0, NULL, NULL, ?)
                                ON CONFLICT(feed_url) DO UPDATE SET
                                    consecutive_failures = 0,
                                    next_retry_at = NULL,
                                    last_error = NULL,
                                    last_success_at = excluded.last_success_at,
                                    acknowledged_at = NULL
                                """,
                            (feed_url, now_ts),
                        )
                        feed_state_map[feed_url] = {"consecutive_failures": 0, "next_retry_at": None}
                        # A successful connection to the domain clears the domain-level backoff.
                        if domain:
                            conn.execute(
                                "DELETE FROM domain_failure_state WHERE domain = ?",
                                (domain,),
                            )
                            domain_state_map.pop(domain, None)
                        self._record_fetch_history(
                            conn,
                            feed_url,
                            "ok",
                            new_entries=_new_entries,
                            duration_ms=_ok_duration_ms,
                        )
                except Exception as exc:
                    # 410 Gone: the feed is permanently removed. Disable updates
                    # immediately instead of backing off and retrying forever.
                    try:
                        if self._http_status_of(exc) == 410:
                            disabled = False
                            try:
                                reader.disable_feed_updates(feed_url)
                                disabled = True
                            except Exception:
                                self._logger.warning("[refresh] 410 Gone but disabling updates failed for %s", feed_url, exc_info=True)
                            if disabled:
                                self._logger.info("[refresh] 410 Gone — disabled updates for %s", feed_url)
                                error_count += 1
                                with self._get_meta_connection() as conn:
                                    # Lectio's own Disabled list, so the feed reads as paused in the UI (and is left alone by the
                                    # escalation re-probe), not only paused inside reader.
                                    conn.execute(
                                        "INSERT OR IGNORE INTO disabled_feeds (feed_url, reason) VALUES (?, '410 Gone')", (feed_url,)
                                    )
                                    conn.execute(
                                        """
                                            INSERT INTO feed_failure_state
                                                (feed_url, consecutive_failures, next_retry_at, last_error, last_failure_at)
                                            VALUES (?, 1, NULL, '410 Gone: feed has been permanently removed', ?)
                                            ON CONFLICT(feed_url) DO UPDATE SET
                                                consecutive_failures = excluded.consecutive_failures,
                                                next_retry_at = NULL,
                                                last_error = excluded.last_error,
                                                last_failure_at = excluded.last_failure_at
                                            """,
                                        (feed_url, now_ts),
                                    )
                                    self._record_fetch_history(
                                        conn,
                                        feed_url,
                                        "error",
                                        http_status=410,
                                        duration_ms=int((time.perf_counter() - feed_started_at) * 1000),
                                        error="410 Gone: feed has been permanently removed",
                                    )
                                continue
                    except Exception:
                        pass

                    # Proxy backend itself unreachable (not the site refusing
                    # us) — e.g. gluetun restarting. Mark it down for a
                    # cooldown (skips it for this and subsequent fetches,
                    # across modes) and retry once now, direct. A dead proxy
                    # must never be worse than not having one.
                    if self._on_proxy_unreachable is not None and self._is_proxy_unreachable(exc):
                        try:
                            self._on_proxy_unreachable(feed_url)
                        except Exception:
                            pass
                        try:
                            _updated = reader.update_feed(feed_url)
                            success_count += 1
                            _new_entries = int(getattr(_updated, "new", 0)) if _updated else 0
                            if _new_entries:
                                feed_started_at += self._after_new_entries(feed_url, followups=inline_followups)
                            self._logger.info("[refresh] direct fallback succeeded after proxy-unreachable for %s", feed_url)
                            with self._get_meta_connection() as conn:
                                conn.execute(
                                    """
                                        INSERT INTO feed_failure_state
                                            (feed_url, consecutive_failures, next_retry_at, last_error, last_success_at)
                                        VALUES (?, 0, NULL, NULL, ?)
                                        ON CONFLICT(feed_url) DO UPDATE SET
                                            consecutive_failures = 0,
                                            next_retry_at = NULL,
                                            last_error = NULL,
                                            last_success_at = excluded.last_success_at,
                                            acknowledged_at = NULL
                                        """,
                                    (feed_url, now_ts),
                                )
                                feed_state_map[feed_url] = {"consecutive_failures": 0, "next_retry_at": None}
                                self._record_fetch_history(
                                    conn,
                                    feed_url,
                                    "ok",
                                    new_entries=_new_entries,
                                    duration_ms=int((time.perf_counter() - feed_started_at) * 1000),
                                )
                            continue
                        except Exception as retry_exc:
                            # Direct also failed — a real site problem, not just
                            # the proxy. Carry it forward into the normal
                            # refusal/challenge escalation and failure
                            # bookkeeping below, same as any other failure.
                            exc = retry_exc
                            self._logger.info("[refresh] direct fallback also failed after proxy-unreachable for %s", feed_url)

                    # Refusal/challenge escalation: if the honest UA was refused
                    # (403/415/429/503/timeout) or blocked by a challenge page,
                    # escalate — first to browser identity (if not already
                    # flagged), then, if that was already in play and it's
                    # still failing, to the outbound proxy in as_needed mode.
                    # Good-citizen: only after a real failure, never preemptively.
                    if self._is_refusal_or_challenge(exc):
                        if self._on_fetch_refused is not None:
                            try:
                                newly_flagged = self._on_fetch_refused(feed_url)
                            except Exception:
                                newly_flagged = False
                            if newly_flagged:
                                try:
                                    _updated = reader.update_feed(feed_url)
                                    success_count += 1
                                    _new_entries = int(getattr(_updated, "new", 0)) if _updated else 0
                                    if _new_entries:
                                        feed_started_at += self._after_new_entries(feed_url, followups=inline_followups)
                                    self._logger.info("[refresh] browser-identity retry succeeded for %s", feed_url)
                                    with self._get_meta_connection() as conn:
                                        conn.execute(
                                            """
                                                INSERT INTO feed_failure_state
                                                    (feed_url, consecutive_failures, next_retry_at, last_error, last_success_at)
                                                VALUES (?, 0, NULL, NULL, ?)
                                                ON CONFLICT(feed_url) DO UPDATE SET
                                                    consecutive_failures = 0,
                                                    next_retry_at = NULL,
                                                    last_error = NULL,
                                                    last_success_at = excluded.last_success_at,
                                                    acknowledged_at = NULL
                                                """,
                                            (feed_url, now_ts),
                                        )
                                        feed_state_map[feed_url] = {"consecutive_failures": 0, "next_retry_at": None}
                                        self._record_fetch_history(
                                            conn,
                                            feed_url,
                                            "ok",
                                            new_entries=_new_entries,
                                            duration_ms=int((time.perf_counter() - feed_started_at) * 1000),
                                        )
                                    continue
                                except Exception as retry_exc:
                                    # Retry also failed — carry its exception forward
                                    # (proxy escalation below, and the eventual
                                    # failure bookkeeping, should reflect the most
                                    # recent attempt) and fall through.
                                    exc = retry_exc
                                    self._logger.info("[refresh] browser-identity retry failed for %s", feed_url)

                        # Proxy escalation: browser-UA is now (or was already) in
                        # play for this feed and it's still failing the same way —
                        # a no-op unless the current user's mode is as_needed.
                        if self._on_fetch_still_blocked is not None and self._is_refusal_or_challenge(exc):
                            try:
                                newly_proxied = self._on_fetch_still_blocked(feed_url)
                            except Exception:
                                newly_proxied = False
                            if newly_proxied:
                                try:
                                    _updated = reader.update_feed(feed_url)
                                    success_count += 1
                                    _new_entries = int(getattr(_updated, "new", 0)) if _updated else 0
                                    if _new_entries:
                                        feed_started_at += self._after_new_entries(feed_url, followups=inline_followups)
                                    self._logger.info("[refresh] proxy retry succeeded for %s", feed_url)
                                    with self._get_meta_connection() as conn:
                                        conn.execute(
                                            """
                                                INSERT INTO feed_failure_state
                                                    (feed_url, consecutive_failures, next_retry_at, last_error, last_success_at)
                                                VALUES (?, 0, NULL, NULL, ?)
                                                ON CONFLICT(feed_url) DO UPDATE SET
                                                    consecutive_failures = 0,
                                                    next_retry_at = NULL,
                                                    last_error = NULL,
                                                    last_success_at = excluded.last_success_at,
                                                    acknowledged_at = NULL
                                                """,
                                            (feed_url, now_ts),
                                        )
                                        feed_state_map[feed_url] = {"consecutive_failures": 0, "next_retry_at": None}
                                        self._record_fetch_history(
                                            conn,
                                            feed_url,
                                            "ok",
                                            new_entries=_new_entries,
                                            duration_ms=int((time.perf_counter() - feed_started_at) * 1000),
                                        )
                                    continue
                                except Exception as retry_exc:
                                    exc = retry_exc
                                    self._logger.info("[refresh] proxy retry failed for %s", feed_url)

                        # FlareSolverr escalation: the proxy is now (or was
                        # already) in play and it's STILL specifically a
                        # bot-challenge (not any refusal — see
                        # _is_bot_challenge) — a no-op unless a challenge
                        # solver is configured and the caller has opted in.
                        if self._on_bot_challenge_still_blocked is not None and self._is_bot_challenge(exc):
                            try:
                                newly_solved = self._on_bot_challenge_still_blocked(feed_url)
                            except Exception:
                                newly_solved = False
                            if newly_solved:
                                try:
                                    _updated = reader.update_feed(feed_url)
                                    success_count += 1
                                    _new_entries = int(getattr(_updated, "new", 0)) if _updated else 0
                                    if _new_entries:
                                        feed_started_at += self._after_new_entries(feed_url, followups=inline_followups)
                                    self._logger.info("[refresh] flaresolverr retry succeeded for %s", feed_url)
                                    with self._get_meta_connection() as conn:
                                        conn.execute(
                                            """
                                                INSERT INTO feed_failure_state
                                                    (feed_url, consecutive_failures, next_retry_at, last_error, last_success_at)
                                                VALUES (?, 0, NULL, NULL, ?)
                                                ON CONFLICT(feed_url) DO UPDATE SET
                                                    consecutive_failures = 0,
                                                    next_retry_at = NULL,
                                                    last_error = NULL,
                                                    last_success_at = excluded.last_success_at,
                                                    acknowledged_at = NULL
                                                """,
                                            (feed_url, now_ts),
                                        )
                                        feed_state_map[feed_url] = {"consecutive_failures": 0, "next_retry_at": None}
                                        self._record_fetch_history(
                                            conn,
                                            feed_url,
                                            "ok",
                                            new_entries=_new_entries,
                                            duration_ms=int((time.perf_counter() - feed_started_at) * 1000),
                                        )
                                    continue
                                except Exception as retry_exc:
                                    exc = retry_exc
                                    self._logger.info("[refresh] flaresolverr retry failed for %s", feed_url)

                        # Last-resort escalation: the proxy (or FlareSolverr)
                        # is now (or was already) in play for this feed and
                        # it's STILL failing the same way — a no-op unless a
                        # last-resort backend is configured and the caller
                        # has opted in.
                        if self._on_fetch_still_blocked_via_proxy is not None and self._is_refusal_or_challenge(exc):
                            try:
                                newly_escalated = self._on_fetch_still_blocked_via_proxy(feed_url)
                            except Exception:
                                newly_escalated = False
                            if newly_escalated:
                                try:
                                    _updated = reader.update_feed(feed_url)
                                    success_count += 1
                                    _new_entries = int(getattr(_updated, "new", 0)) if _updated else 0
                                    if _new_entries:
                                        feed_started_at += self._after_new_entries(feed_url, followups=inline_followups)
                                    self._logger.info("[refresh] last-resort retry succeeded for %s", feed_url)
                                    with self._get_meta_connection() as conn:
                                        conn.execute(
                                            """
                                                INSERT INTO feed_failure_state
                                                    (feed_url, consecutive_failures, next_retry_at, last_error, last_success_at)
                                                VALUES (?, 0, NULL, NULL, ?)
                                                ON CONFLICT(feed_url) DO UPDATE SET
                                                    consecutive_failures = 0,
                                                    next_retry_at = NULL,
                                                    last_error = NULL,
                                                    last_success_at = excluded.last_success_at,
                                                    acknowledged_at = NULL
                                                """,
                                            (feed_url, now_ts),
                                        )
                                        feed_state_map[feed_url] = {"consecutive_failures": 0, "next_retry_at": None}
                                        self._record_fetch_history(
                                            conn,
                                            feed_url,
                                            "ok",
                                            new_entries=_new_entries,
                                            duration_ms=int((time.perf_counter() - feed_started_at) * 1000),
                                        )
                                    continue
                                except Exception as retry_exc:
                                    exc = retry_exc
                                    self._logger.info("[refresh] last-resort retry failed for %s", feed_url)

                    error_count += 1
                    raw_failures = feed_state.get("consecutive_failures")
                    if isinstance(raw_failures, (int, float, str)):
                        previous_failures = int(raw_failures)
                    else:
                        previous_failures = 0

                    consecutive_failures = previous_failures + 1
                    backoff_seconds = self.compute_failed_feed_backoff_seconds(consecutive_failures)
                    next_retry = now_ts + backoff_seconds
                    error_message = self.humanize_feed_exception(exc)

                    # Short write transaction: released immediately after each feed.
                    with self._get_meta_connection() as conn:
                        conn.execute(
                            """
                                INSERT INTO feed_failure_state (
                                    feed_url,
                                    consecutive_failures,
                                    next_retry_at,
                                    last_error,
                                    last_failure_at
                                )
                                VALUES (?, ?, ?, ?, ?)
                                ON CONFLICT(feed_url) DO UPDATE SET
                                    consecutive_failures = excluded.consecutive_failures,
                                    next_retry_at = excluded.next_retry_at,
                                    last_error = excluded.last_error,
                                    last_failure_at = excluded.last_failure_at
                                """,
                            (feed_url, consecutive_failures, next_retry, error_message, now_ts),
                        )
                        feed_state_map[feed_url] = {
                            "consecutive_failures": consecutive_failures,
                            "next_retry_at": next_retry,
                        }

                        # Domain-level backoff is a coarse "host looks down" guard,
                        # secondary to per-feed backoff. It is SKIPPED for
                        # high-fanout hosts (e.g. 692 youtube.com subscriptions):
                        # a few dead channels must never stall the rest, and
                        # reader doesn't reliably tag those as HTTP errors. For a
                        # low-fanout host it activates only after several
                        # consecutive failures (host likely down), is capped to
                        # re-probe within the hour, and any success clears it.
                        if domain and not domain_high_fanout:
                            prev_domain = domain_state_map.get(domain) or {}
                            prev_domain_failures = int(prev_domain.get("consecutive_failures") or 0)
                            domain_consecutive = prev_domain_failures + 1
                            if domain_consecutive >= _DOMAIN_BACKOFF_MIN_FAILURES:
                                domain_backoff = min(
                                    self.compute_failed_feed_backoff_seconds(domain_consecutive - _DOMAIN_BACKOFF_MIN_FAILURES + 1),
                                    _DOMAIN_BACKOFF_MAX_SECONDS,
                                )
                                domain_next_retry_new = now_ts + domain_backoff
                            else:
                                domain_next_retry_new = None  # track, but don't skip yet
                            conn.execute(
                                """
                                    INSERT INTO domain_failure_state (domain, consecutive_failures, next_retry_at, last_failure_at)
                                    VALUES (?, ?, ?, ?)
                                    ON CONFLICT(domain) DO UPDATE SET
                                        consecutive_failures = excluded.consecutive_failures,
                                        next_retry_at = excluded.next_retry_at,
                                        last_failure_at = excluded.last_failure_at
                                    """,
                                (domain, domain_consecutive, domain_next_retry_new, now_ts),
                            )
                            domain_state_map[domain] = {
                                "consecutive_failures": domain_consecutive,
                                "next_retry_at": domain_next_retry_new,
                                "last_failure_at": now_ts,
                            }
                        self._record_fetch_history(
                            conn,
                            feed_url,
                            "error",
                            http_status=self._http_status_of(exc),
                            duration_ms=int((time.perf_counter() - feed_started_at) * 1000),
                            error=error_message,
                        )

                    if self._refresh_debug_enabled:
                        elapsed_ms = int((time.perf_counter() - feed_started_at) * 1000)
                        self._logger.warning(
                            "[refresh] failed %d/%d in %dms: %s (%s, failures=%d, retry_in=%ds)",
                            idx,
                            len(feed_url_list),
                            elapsed_ms,
                            feed_url,
                            error_message,
                            consecutive_failures,
                            backoff_seconds,
                        )
                    continue

        # Re-delete tombstoned entries the refresh may have resurrected (the
        # publisher's feed still carries them), before enhancement wastes work
        # on entries that are about to disappear.
        self._note_progress("post-fetch fixups")
        self.purge_tombstoned_entries(feed_url_list)
        # Re-pin user-corrected published dates / titles a refresh may have
        # reverted to the feed's original (garbage) value.
        self.reapply_entry_date_overrides(feed_url_list)
        self.reapply_entry_title_overrides(feed_url_list)
        self.reapply_entry_link_overrides(feed_url_list)
        self.reapply_entry_content_overrides(feed_url_list)
        # reader's FTS index is retired — both search surfaces resolve in SQL,
        # so refresh no longer pays 1.3ms/entry to maintain an index nothing
        # queries. See main._search_entry_keys_in_sql.

        if enhance:
            self.enhance_feeds(feed_url_list)

        if self._refresh_debug_enabled:
            total_ms = int((time.perf_counter() - started_at) * 1000)
            self._logger.info(
                "[refresh] done: total=%d ok=%d failed=%d skipped=%d elapsed_ms=%d",
                len(feed_url_list),
                success_count,
                error_count,
                skipped_count,
                total_ms,
            )

    def after_external_sync(self, feed_url: str) -> None:
        """What a refresh does once a feed gains entries, for feeds filled by another service: tombstone purge, overrides, rules."""
        self._after_new_entries(feed_url, followups=True)

    def _after_new_entries(self, feed_url: str, *, followups: bool) -> float:
        """Per-feed work run as soon as a refresh stores new entries; returns the seconds it took, so the caller can keep it out of the
        feed's fetch time.

        Always purges re-ingested tombstones. With ``followups`` (the scheduler and folder-refresh job, which run off the request path,
        pass it) it also fetches YouTube durations (a no-op for other feeds; ids already cached cost nothing when the batch-end
        enhancement repeats it), re-pins the user's corrected titles, links, dates and content so rules see what the end-of-pass run
        would, and calls the new-entries hook. Each step's failure is logged and never fails the refresh."""
        started = time.perf_counter()
        try:
            self.purge_tombstoned_entries([feed_url])
        except Exception:  # noqa: BLE001
            self._logger.exception("[refresh] tombstone purge failed for %s", feed_url)
        if followups:
            try:
                self._fetch_and_store_youtube_durations(feed_url)
            except Exception:  # noqa: BLE001
                self._logger.exception("[refresh] duration fetch failed for %s", feed_url)
            if self._on_new_entries is not None:
                try:
                    for reapply in (
                        self.reapply_entry_date_overrides,
                        self.reapply_entry_title_overrides,
                        self.reapply_entry_link_overrides,
                        self.reapply_entry_content_overrides,
                    ):
                        reapply([feed_url])
                    self._on_new_entries(feed_url)
                except Exception:  # noqa: BLE001
                    self._logger.exception("[refresh] new-entries hook failed for %s", feed_url)
        return time.perf_counter() - started

    def purge_tombstoned_entries(self, feed_urls: Iterable[str]) -> int:
        """Delete entries the user hard-removed (meta ``deleted_entries``) that a
        refresh re-ingested from the publisher's feed. Feed-provided entries can't
        be deleted through reader's public API, so this uses the storage-level
        delete (same as reader's entry_dedupe plugin). Returns the purge count."""
        feed_url_list = list(feed_urls)
        if not feed_url_list:
            return 0
        try:
            with self._get_meta_connection() as conn:
                placeholders = ",".join("?" for _ in feed_url_list)
                rows = conn.execute(
                    f"SELECT feed_url, entry_id FROM deleted_entries WHERE feed_url IN ({placeholders})",
                    feed_url_list,
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                # Table not migrated yet (fresh meta DB mid-upgrade); nothing to purge.
                return 0
            # Anything else (e.g. "database is locked") used to be silently
            # swallowed here — the purge no-oped for entire refresh cycles and
            # purged entries resurrected from the publisher's feed window.
            self._logger.warning("[refresh] tombstone purge query failed: %s", exc)
            return 0
        if not rows:
            return 0
        # One SQL read per feed, intersected with its tombstones. This used to call reader.get_entry() once per tombstone:
        # with 78k tombstones (26k on a single feed) and only ~100 still present, that was tens of thousands of reader
        # queries per refresh, each rebuilding its SQL text in pure Python with the GIL held -- 78% of GIL time in a live
        # py-spy capture, which stalled every page request during a refresh.
        tombstoned: dict[str, set[str]] = {}
        for row in rows:
            tombstoned.setdefault(str(row["feed_url"]), set()).add(str(row["entry_id"]))
        purged = 0
        with self._get_reader() as reader:
            db = reader._storage.get_db()
            for feed, ids in tombstoned.items():
                try:
                    present = [(feed, str(r[0])) for r in db.execute("SELECT id FROM entries WHERE feed = ?", (feed,)) if str(r[0]) in ids]
                    if present:
                        reader._storage.delete_entries(present)
                        purged += len(present)
                except Exception:  # noqa: BLE001
                    self._logger.exception("[refresh] tombstone purge failed for %s", feed)
        if purged:
            self._logger.info("[refresh] purged %d tombstoned entr%s", purged, "y" if purged == 1 else "ies")
        return purged

    def reapply_entry_date_overrides(self, feed_urls: Iterable[str]) -> int:
        """Re-pin user-corrected published dates (meta ``entry_date_overrides``)
        onto reader's ``entries.published`` column after a refresh — the feed may
        still carry the original garbage date and re-ingest it. Returns the number
        of entries whose date was re-pinned."""
        feed_url_list = list(feed_urls)
        if not feed_url_list:
            return 0
        try:
            with self._get_meta_connection() as conn:
                placeholders = ",".join("?" for _ in feed_url_list)
                rows = conn.execute(
                    f"SELECT feed_url, entry_id, published, source FROM entry_date_overrides WHERE feed_url IN ({placeholders})",
                    feed_url_list,
                ).fetchall()
        except sqlite3.OperationalError:
            return 0
        if not rows:
            return 0
        applied = 0
        with self._get_reader() as reader:
            db = reader._storage.get_db()
            for row in rows:
                published = row["published"][:19] + (MANUAL_DATE_MARK if row["source"] == "manual" else "")
                cur = db.execute(
                    "UPDATE entries SET published = ? WHERE feed = ? AND id = ? AND (published IS NULL OR published != ?)",
                    (published, row["feed_url"], row["entry_id"], published),
                )
                applied += cur.rowcount
            db.commit()
        if applied:
            self._logger.info("[refresh] re-pinned %d overridden entry date(s)", applied)
        return applied

    def reapply_entry_title_overrides(self, feed_urls: Iterable[str]) -> int:
        """Re-pin user-corrected titles (meta ``entry_title_overrides``) onto
        reader's ``entries.title`` column after a refresh — the feed may still
        carry the original value and re-ingest it. Returns the number of
        entries whose title was re-pinned."""
        feed_url_list = list(feed_urls)
        if not feed_url_list:
            return 0
        try:
            with self._get_meta_connection() as conn:
                placeholders = ",".join("?" for _ in feed_url_list)
                rows = conn.execute(
                    f"SELECT feed_url, entry_id, title FROM entry_title_overrides WHERE feed_url IN ({placeholders})",
                    feed_url_list,
                ).fetchall()
        except sqlite3.OperationalError:
            return 0
        if not rows:
            return 0
        applied = 0
        with self._get_reader() as reader:
            db = reader._storage.get_db()
            for row in rows:
                cur = db.execute(
                    "UPDATE entries SET title = ? WHERE feed = ? AND id = ? AND (title IS NULL OR title != ?)",
                    (row["title"], row["feed_url"], row["entry_id"], row["title"]),
                )
                applied += cur.rowcount
            db.commit()
        if applied:
            self._logger.info("[refresh] re-pinned %d overridden entry title(s)", applied)
        return applied

    def reapply_entry_link_overrides(self, feed_urls: Iterable[str]) -> int:
        """Re-pin canonicalized entry links (meta ``entry_link_overrides``) onto
        reader's ``entries.link`` column after a refresh — the feed still ships
        the redirector URL (feedproxy/feedburner) and re-ingests it. Returns
        the number of entries whose link was re-pinned."""
        feed_url_list = list(feed_urls)
        if not feed_url_list:
            return 0
        try:
            with self._get_meta_connection() as conn:
                # placeholders is only comma-joined "?" marks (one per feed);
                # every value is a bound parameter, so this is not injectable.
                placeholders = ",".join("?" for _ in feed_url_list)
                rows = conn.execute(  # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query
                    f"SELECT feed_url, entry_id, link FROM entry_link_overrides WHERE feed_url IN ({placeholders})",
                    feed_url_list,
                ).fetchall()
        except sqlite3.OperationalError:
            return 0
        if not rows:
            return 0
        applied = 0
        with self._get_reader() as reader:
            db = reader._storage.get_db()
            for row in rows:
                cur = db.execute(
                    "UPDATE entries SET link = ? WHERE feed = ? AND id = ? AND (link IS NULL OR link != ?)",
                    (row["link"], row["feed_url"], row["entry_id"], row["link"]),
                )
                applied += cur.rowcount
            db.commit()
        if applied:
            self._logger.info("[refresh] re-pinned %d canonicalized entry link(s)", applied)
        return applied

    def reapply_entry_content_overrides(self, feed_urls: Iterable[str]) -> int:
        """Re-pin re-fetched content (meta ``entry_content_overrides``) onto
        reader's ``entries.content`` after a refresh — the feed re-serves its own
        thinner content and would otherwise clobber the fuller copy the user
        pulled for a starred entry. Returns the number re-pinned."""
        feed_url_list = list(feed_urls)
        if not feed_url_list:
            return 0
        try:
            with self._get_meta_connection() as conn:
                placeholders = ",".join("?" for _ in feed_url_list)
                rows = conn.execute(  # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query
                    f"SELECT feed_url, entry_id, content FROM entry_content_overrides WHERE feed_url IN ({placeholders})",
                    feed_url_list,
                ).fetchall()
        except sqlite3.OperationalError:
            return 0
        if not rows:
            return 0
        applied = 0
        with self._get_reader() as reader:
            db = reader._storage.get_db()
            for row in rows:
                cur = db.execute(
                    "UPDATE entries SET content = ? WHERE feed = ? AND id = ? AND (content IS NULL OR content != ?)",
                    (row["content"], row["feed_url"], row["entry_id"], row["content"]),
                )
                applied += cur.rowcount
            db.commit()
        if applied:
            self._logger.info("[refresh] re-pinned %d re-fetched entry content(s)", applied)
        return applied

    def enhance_feeds(self, feed_urls: Iterable[str]) -> None:
        """Fetch & store YouTube durations and lead images for the given feeds.

        Network-heavy: sequential source-page fetches with per-entry throttling.
        Callers that must return promptly (manual refresh request handlers) should
        run this off the request path; ``update_feeds(enhance=False)`` skips it."""
        for feed_url in feed_urls:
            self._note_progress(f"enhance {feed_url}")
            self._fetch_and_store_youtube_durations(feed_url)
            self._fetch_and_store_lead_images(feed_url)
