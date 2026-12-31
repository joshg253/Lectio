"""Carry everything keyed on a feed's URL over to its new URL.

reader, the meta DB and the archive DB cannot share a transaction, so the change is recorded in ``pending_feed_url_changes`` before reader
is touched and removed only once every row has moved. Anything that stops half way is finished by ``main.resume_feed_url_changes``. The
functions take their connections from the caller, which keeps the tenancy scoping there.
"""

from __future__ import annotations

import datetime as dt
import logging
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager

LOGGER = logging.getLogger("lectio")

# Literal SQL per table. A row already under the new URL is a leftover from an earlier subscription, so the live feed's row replaces it.
FEED_URL_TABLES: dict[str, str] = {
    "folder_feeds": "UPDATE OR REPLACE folder_feeds SET feed_url = ? WHERE feed_url = ?",
    "saved_entries": "UPDATE OR REPLACE saved_entries SET feed_url = ? WHERE feed_url = ?",
    "archived_entries": "UPDATE OR REPLACE archived_entries SET feed_url = ? WHERE feed_url = ?",
    "deleted_entries": "UPDATE OR REPLACE deleted_entries SET feed_url = ? WHERE feed_url = ?",
    "orphan_entry_tags": "UPDATE OR REPLACE orphan_entry_tags SET feed_url = ? WHERE feed_url = ?",
    "entry_read_state": "UPDATE OR REPLACE entry_read_state SET feed_url = ? WHERE feed_url = ?",
    "entry_unread_batch": "UPDATE OR REPLACE entry_unread_batch SET feed_url = ? WHERE feed_url = ?",
    "entry_unstar_batch": "UPDATE OR REPLACE entry_unstar_batch SET feed_url = ? WHERE feed_url = ?",
    "read_history": "UPDATE OR REPLACE read_history SET feed_url = ? WHERE feed_url = ?",
    "entry_content_edits": "UPDATE OR REPLACE entry_content_edits SET feed_url = ? WHERE feed_url = ?",
    "entry_content_overrides": "UPDATE OR REPLACE entry_content_overrides SET feed_url = ? WHERE feed_url = ?",
    "entry_title_overrides": "UPDATE OR REPLACE entry_title_overrides SET feed_url = ? WHERE feed_url = ?",
    "entry_link_overrides": "UPDATE OR REPLACE entry_link_overrides SET feed_url = ? WHERE feed_url = ?",
    "entry_date_overrides": "UPDATE OR REPLACE entry_date_overrides SET feed_url = ? WHERE feed_url = ?",
    "entry_lead_images": "UPDATE OR REPLACE entry_lead_images SET feed_url = ? WHERE feed_url = ?",
    "entry_feed_tags": "UPDATE OR REPLACE entry_feed_tags SET feed_url = ? WHERE feed_url = ?",
    "entry_media_audio": "UPDATE OR REPLACE entry_media_audio SET feed_url = ? WHERE feed_url = ?",
    "entry_media_video": "UPDATE OR REPLACE entry_media_video SET feed_url = ? WHERE feed_url = ?",
    "feed_media_scan": "UPDATE OR REPLACE feed_media_scan SET feed_url = ? WHERE feed_url = ?",
    "feed_seen_window": "UPDATE OR REPLACE feed_seen_window SET feed_url = ? WHERE feed_url = ?",
    "feed_fetch_history": "UPDATE OR REPLACE feed_fetch_history SET feed_url = ? WHERE feed_url = ?",
    "feed_failure_state": "UPDATE OR REPLACE feed_failure_state SET feed_url = ? WHERE feed_url = ?",
    "feed_lead_image_strategy": "UPDATE OR REPLACE feed_lead_image_strategy SET feed_url = ? WHERE feed_url = ?",
    "feed_strategy_cache": "UPDATE OR REPLACE feed_strategy_cache SET feed_url = ? WHERE feed_url = ?",
    "feed_display_prefs": "UPDATE OR REPLACE feed_display_prefs SET feed_url = ? WHERE feed_url = ?",
    "feed_url_rewrites": "UPDATE OR REPLACE feed_url_rewrites SET feed_url = ? WHERE feed_url = ?",
    "disabled_feeds": "UPDATE OR REPLACE disabled_feeds SET feed_url = ? WHERE feed_url = ?",
    "kept_feeds": "UPDATE OR REPLACE kept_feeds SET feed_url = ? WHERE feed_url = ?",
    "non_feed_subscriptions": "UPDATE OR REPLACE non_feed_subscriptions SET feed_url = ? WHERE feed_url = ?",
    "feeds_needing_replacement": "UPDATE OR REPLACE feeds_needing_replacement SET feed_url = ? WHERE feed_url = ?",
    "browser_ua_feeds": "UPDATE OR REPLACE browser_ua_feeds SET feed_url = ? WHERE feed_url = ?",
    "proxy_feeds": "UPDATE OR REPLACE proxy_feeds SET feed_url = ? WHERE feed_url = ?",
    "tailscale_feeds": "UPDATE OR REPLACE tailscale_feeds SET feed_url = ? WHERE feed_url = ?",
    "flaresolverr_feeds": "UPDATE OR REPLACE flaresolverr_feeds SET feed_url = ? WHERE feed_url = ?",
    # Dismissed suggestion chips: without these every chip the user waved off comes back.
    "suppressed_feed_tags": "UPDATE OR REPLACE suppressed_feed_tags SET feed_url = ? WHERE feed_url = ?",
    "suppressed_feed_attachment_exts": "UPDATE OR REPLACE suppressed_feed_attachment_exts SET feed_url = ? WHERE feed_url = ?",
    "page_topics_queue": "UPDATE OR REPLACE page_topics_queue SET feed_url = ? WHERE feed_url = ?",
    "full_content_fetch_queue": "UPDATE OR REPLACE full_content_fetch_queue SET feed_url = ? WHERE feed_url = ?",
    # Client APIs hand out these ids, so they keep pointing at the same feed and entries.
    "fever_feed_map": "UPDATE OR REPLACE fever_feed_map SET feed_url = ? WHERE feed_url = ?",
    "fever_entry_map": "UPDATE OR REPLACE fever_entry_map SET feed_url = ? WHERE feed_url = ?",
    "miniflux_feed_map": "UPDATE OR REPLACE miniflux_feed_map SET feed_url = ? WHERE feed_url = ?",
    "miniflux_entry_map": "UPDATE OR REPLACE miniflux_entry_map SET feed_url = ? WHERE feed_url = ?",
    "rule_run_log_entries": "UPDATE OR REPLACE rule_run_log_entries SET feed_url = ? WHERE feed_url = ?",
    "email_batch_queue": "UPDATE OR REPLACE email_batch_queue SET feed_url = ? WHERE feed_url = ?",
    # "Already sent" claims: without them a just-arrived entry can be sent again.
    "automation_dispatched": "UPDATE OR REPLACE automation_dispatched SET feed_url = ? WHERE feed_url = ?",
}

# Rules name a feed in their scope: alone ("feed") or in a newline-separated list ("feeds"). (table, one-feed, select lists, rewrite list)
_RULE_SCOPES: tuple[tuple[str, str, str, str], ...] = (
    (
        "highlight_keywords",
        "UPDATE OR IGNORE highlight_keywords SET scope_id = ? WHERE scope = 'feed' AND scope_id = ?",
        "SELECT rowid, scope_id FROM highlight_keywords WHERE scope = 'feeds' AND instr(scope_id, ?) > 0",
        "UPDATE OR IGNORE highlight_keywords SET scope_id = ? WHERE rowid = ?",
    ),
    (
        "youtube_playlist_added",
        "UPDATE OR IGNORE youtube_playlist_added SET scope_id = ? WHERE scope = 'feed' AND scope_id = ?",
        "SELECT rowid, scope_id FROM youtube_playlist_added WHERE scope = 'feeds' AND instr(scope_id, ?) > 0",
        "UPDATE OR IGNORE youtube_playlist_added SET scope_id = ? WHERE rowid = ?",
    ),
    (
        "rule_run_log",
        "UPDATE OR IGNORE rule_run_log SET scope_id = ? WHERE scope = 'feed' AND scope_id = ?",
        "SELECT rowid, scope_id FROM rule_run_log WHERE scope = 'feeds' AND instr(scope_id, ?) > 0",
        "UPDATE OR IGNORE rule_run_log SET scope_id = ? WHERE rowid = ?",
    ),
    (
        "email_batch_queue",
        "UPDATE OR REPLACE email_batch_queue SET rule_scope_id = ? WHERE rule_scope = 'feed' AND rule_scope_id = ?",
        "SELECT rowid, rule_scope_id FROM email_batch_queue WHERE rule_scope = 'feeds' AND instr(rule_scope_id, ?) > 0",
        "UPDATE OR REPLACE email_batch_queue SET rule_scope_id = ? WHERE rowid = ?",
    ),
)

ArchiveConn = Callable[[], AbstractContextManager[sqlite3.Connection]]


def record(conn: sqlite3.Connection, old_url: str, new_url: str) -> None:
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO pending_feed_url_changes (old_url, new_url, started_at) VALUES (?, ?, ?)",
            (old_url, new_url, dt.datetime.now(dt.UTC).isoformat()),
        )


def discard(conn: sqlite3.Connection, old_url: str) -> None:
    with conn:
        conn.execute("DELETE FROM pending_feed_url_changes WHERE old_url = ?", (old_url,))


def pending(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute("SELECT old_url, new_url FROM pending_feed_url_changes ORDER BY started_at").fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    return "locked" in str(exc) or "busy" in str(exc)


def _needs_revive(conn: sqlite3.Connection, old_url: str) -> bool:
    """Disabled by the system (410 Gone, ...) rather than paused by the user, or flagged for replacement: both belonged to the old URL."""
    return (
        conn.execute("SELECT 1 FROM disabled_feeds WHERE feed_url = ? AND reason != ''", (old_url,)).fetchone() is not None
        or conn.execute("SELECT 1 FROM feeds_needing_replacement WHERE feed_url = ?", (old_url,)).fetchone() is not None
    )


def _move_meta(conn: sqlite3.Connection, old_url: str, new_url: str, revive: bool) -> list[str]:
    """Move every meta row in one transaction. Returns the tables that failed.

    A locked DB aborts the whole move (every later statement would wait out its own timeout and fail too); any other failure is
    logged and the remaining tables still move.
    """
    failed: list[str] = []

    def _run(table: str, work: Callable[[], object]) -> None:
        try:
            work()
        except sqlite3.OperationalError as exc:
            if _is_busy(exc):
                raise
            failed.append(table)
            LOGGER.warning("[change-url] could not migrate %s", table, exc_info=True)
        except sqlite3.Error:
            failed.append(table)
            LOGGER.warning("[change-url] could not migrate %s", table, exc_info=True)

    with conn:
        if revive:
            conn.execute("DELETE FROM disabled_feeds WHERE feed_url IN (?, ?)", (old_url, new_url))
        for table, sql in FEED_URL_TABLES.items():
            _run(table, lambda sql=sql: conn.execute(sql, (new_url, old_url)))
        for table, one_sql, select_sql, rewrite_sql in _RULE_SCOPES:

            def _rescope(one_sql: str = one_sql, select_sql: str = select_sql, rewrite_sql: str = rewrite_sql) -> None:
                conn.execute(one_sql, (new_url, old_url))
                for rowid, scope_id in conn.execute(select_sql, (old_url,)).fetchall():
                    # Exact list items only: one feed URL can be a prefix of another.
                    rewritten = "\n".join(new_url if u.strip() == old_url else u for u in str(scope_id).split("\n"))
                    if rewritten != scope_id:
                        conn.execute(rewrite_sql, (rewritten, rowid))

            _run(table, _rescope)
        # The new URL is fetched straight away, and a URL change IS the replacement a dead feed was waiting for.
        _run("feed_failure_state", lambda: conn.execute("DELETE FROM feed_failure_state WHERE feed_url = ?", (new_url,)))
        _run(
            "feeds_needing_replacement",
            lambda: conn.execute("DELETE FROM feeds_needing_replacement WHERE feed_url IN (?, ?)", (old_url, new_url)),
        )
    return failed


def _move_archive(archive_conn: ArchiveConn, old_url: str, new_url: str) -> list[str]:
    failed: list[str] = []
    try:
        with archive_conn() as conn:
            # A capture already under the new URL is never overwritten: the live one stays behind, together with its asset links. An
            # asset link under the new URL for a capture that does move has no capture of its own, so it is replaced.
            for sql, params in (
                ("UPDATE OR IGNORE archived_entry SET feed_url = ? WHERE feed_url = ?", (new_url, old_url)),
                (
                    "UPDATE OR REPLACE archived_asset_link SET feed_url = ? WHERE feed_url = ?"
                    " AND entry_id NOT IN (SELECT entry_id FROM archived_entry WHERE feed_url = ?)",
                    (new_url, old_url, old_url),
                ),
            ):
                try:
                    conn.execute(sql, params)
                except sqlite3.Error:
                    failed.append("offline captures")
                    LOGGER.warning("[change-url] could not migrate offline captures", exc_info=True)
    except Exception:  # noqa: BLE001 — opening the archive can fail in more ways than sqlite3.Error
        failed.append("offline captures")
        LOGGER.warning("[change-url] could not open the offline archive", exc_info=True)
    return failed


def move(
    conn: sqlite3.Connection,
    archive_conn: ArchiveConn,
    enable_feed: Callable[[str], None],
    old_url: str,
    new_url: str,
) -> list[str]:
    """Move all state for a feed reader has already renamed. Returns what did not move; the caller drops the pending record."""
    try:
        revive = _needs_revive(conn, old_url)
        # Before the rows move: if this fails, the old URL's rows still say the feed needs reviving on the retry.
        if revive:
            enable_feed(new_url)
        failed = _move_meta(conn, old_url, new_url, revive)
    except sqlite3.Error:
        LOGGER.warning("[change-url] could not migrate the meta DB; will retry", exc_info=True)
        return ["settings and history"]
    return failed + _move_archive(archive_conn, old_url, new_url)
