"""Post-refresh automation rule execution: run-log writer, entry excerpting,
keyword-rule matching, the three user-triggerable "run now" rule executors
(deduplicate/mark_as_read/tag_filter), the six after-refresh dispatchers
(email/webhook/instapaper/quire/save_article/youtube_playlist), and
_run_automation_after_refresh itself -- the entry point the scheduled-refresh
loop, WebSub fan-out, and the manual refresh routes (all still in main.py)
call after every refresh.

Extracted out of main.py (Plan.md's main.py/index.html breakup, Step 2,
Stages B-E). This module does `from main import ...` for a handful of
main.py-resident primitives (dedup/pattern helpers staying in main.py -- see
Plan.md's Step 4, `services/dedup.py` -- credential/action helpers like
`_quire_add_entry`/`_instapaper_save_url`, the refresh-hygiene appliers like
`_apply_hide_shorts` -- see Plan.md's Step 8, `services/feed_hygiene.py` --
and scope/setting helpers with no other home yet) -- it is imported late,
from main.py's own bottom-of-file section, for the same reason the
routes/integrations_*.py modules are: those names don't exist yet earlier in
main.py's execution. See routes/__init__.py's docstring for the full
mechanics and the import-order gotcha it creates for anything that imports
this module directly before main has finished loading.

Landmine: email_article (immediate) and webhook deliveries have no
idempotency guard beyond the 15-minute `added` cutoff -- quire is likewise
unguarded (rate-limited, not deduped). instapaper/save_article/
youtube_playlist are all safe (URL/duplicate/INSERT-OR-IGNORE guarded). Don't
ever leave two live copies of one of the unguarded three reachable at once.
"""

from __future__ import annotations

import collections
import json
import re
import sqlite3
from datetime import datetime, timedelta

from main import (
    _DEDUP_MIN_TITLE_WORDS,
    _DEDUP_VALID_MATCH_METHODS,
    LOGGER,
    PROFILE_EMAIL_SETTING_KEY,
    SETTING_INSTAPAPER_PASSWORD,
    SETTING_INSTAPAPER_USERNAME,
    SETTING_YT_PLAYLIST_AUTO_LAST_CHECK,
    _apply_auto_read_age,
    _apply_hide_members_only,
    _apply_hide_paywalled,
    _apply_hide_shorts,
    _bump_unread_counts_generation,
    _clamp_min_title_words,
    _cleanup_intra_feed_slug_dupes,
    _dedup_fuzzy_threshold,
    _flush_email_batch_for_rule,
    _instapaper_save_url,
    _is_youtube_short,
    _is_youtube_unpremiered,
    _quire_add_entry,
    _resolve_dedup_feed_urls,
    _star_entry_for_current_user,
    author_filter_token,
    build_keyword_matcher,
    email_article_extras,
    entry_effective_date,
    feed_display_title,
    feed_in_rule_scope,
    feed_refresh_service,
    get_folder_feed_urls,
    get_highlight_keywords,
    get_manual_tags_for_entry,
    get_meta_connection,
    get_quire_usage_status,
    get_quire_user_token,
    get_reader,
    get_resend_api_key,
    get_resend_from,
    get_runtime_setting,
    get_setting,
    get_youtube_oauth_token,
    get_yt_quota_spent_today,
    is_email_configured,
    is_quire_configured,
    mark_yt_quota_exhausted,
    normalize_tag_value,
    parse_feeds_scope_id,
    parse_folders_scope_id,
    parse_tag_filter_spec,
    quire_project_oid,
    resolve_rule_feed_urls,
    rule_scope_folder_feed_set,
    rule_scope_folder_ids,
    set_setting,
    youtube_duration_service,
    youtube_hide_members_only_global,
    youtube_hide_unpremiered_global,
    youtube_quota_cap,
)
from services import dedup, html_sanitize, rule_duration, youtube_embeds
from services import youtube_oauth as youtube_oauth_service
from services.email import send_article_email
from services.webhooks import build_webhook_batch_payload, build_webhook_payload, send_webhook


def _log_auto_run(
    conn: sqlite3.Connection, now: str, rule_type: str, scope: str, scope_id: str, keyword: str, result: dict, trigger: str = "auto"
) -> None:
    """Write a rule_run_log row (+ matched entries) in the caller's transaction."""
    cur = conn.execute(
        "INSERT INTO rule_run_log (run_at, rule_type, scope, scope_id, keyword, entries_affected, trigger) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (now, rule_type, scope, scope_id, keyword, result["count"], trigger),
    )
    rows = [(e, "marked") for e in (result.get("entries") or [])]
    rows += [(e, "kept") for e in (result.get("kept") or [])]
    if rows and cur.lastrowid:
        conn.executemany(
            "INSERT INTO rule_run_log_entries"
            " (log_id, feed_url, entry_id, title, link, feed_title, role, matched_link)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (cur.lastrowid, e["feed_url"], e["entry_id"], e["title"], e["link"], e["feed_title"], role, e.get("matched_link"))
                for e, role in rows
            ],
        )


def _get_entry_excerpt(entry: object) -> str:
    """Return a short plain-text excerpt from an entry's content or summary."""
    raw = ""
    content = getattr(entry, "content", None) or []
    for c in content:
        val = getattr(c, "value", None) or ""
        if val:
            raw = val
            break
    if not raw:
        raw = str(getattr(entry, "summary", None) or "")
    return html_sanitize.plain_text_excerpt(raw)


def _entry_matches_rule(entry: object, keyword: str, is_regex: bool, search_in: str, allow_duration: bool = False) -> bool:
    if not keyword:
        return False
    # Duration terms belong to Mark as Read rules; any other type reads a duration-shaped keyword as plain text, as it always did.
    duration_spec = rule_duration.parse_duration_term(keyword) if allow_duration else None
    if duration_spec:
        return rule_duration.entry_duration_matches(entry, duration_spec, youtube_duration_service)
    try:
        match_fn = build_keyword_matcher(keyword, is_regex)
    except re.error:
        return False

    title = str(getattr(entry, "title", None) or "")
    body = ""
    if search_in in ("body", "both"):
        for c in getattr(entry, "content", None) or []:
            body += (getattr(c, "value", None) or "") + " "
        body += str(getattr(entry, "summary", None) or "")

    if search_in == "body":
        return match_fn(body)
    if search_in == "both":
        return match_fn(title) or match_fn(body)
    return match_fn(title)


def _dedup_false_matches(conn: sqlite3.Connection) -> set[str]:
    return {r[0] + "||" + r[1] for r in conn.execute("SELECT keep_link, mark_link FROM dedup_false_matches").fetchall()}


def _run_now_dedup(
    conn: sqlite3.Connection,
    scope: str,
    scope_id: str,
    match_method: str,
    window_hours: int,
    max_per_feed: int = 500,
    exclude_scope_ids: str = "",
    fuzzy_threshold: float = 0.80,
    min_title_words: int = _DEDUP_MIN_TITLE_WORDS,
) -> dict:
    """Execute dedup rule on unread entries. Mark newer duplicates as read."""
    feed_urls = _resolve_dedup_feed_urls(conn, scope, scope_id, exclude_scope_ids)
    if isinstance(feed_urls, dict):
        return feed_urls  # {"error": ...}
    if len(feed_urls) < 2:
        return {"count": 0, "message": "Need at least 2 feeds in scope"}
    false_matches = _dedup_false_matches(conn) if match_method == "safe" else set()
    with get_reader() as reader:
        records = dedup.collect_records(
            reader,
            feed_urls,
            per_feed_limit=max_per_feed,
            read=False,
            feed_title=lambda f: feed_display_title(f, str(f.url)),
            effective_date=entry_effective_date,
            safe_fields=match_method == "safe",
        )
        groups = dedup.find_groups(
            records,
            match_method,
            window_hours=window_hours,
            fuzzy_threshold=fuzzy_threshold,
            min_title_words=min_title_words,
            false_matches=false_matches,
        )
        marked, kept = dedup.marks_from_groups(groups)
        for key in marked:
            reader.mark_entry_as_read(key)
    if marked:
        when = datetime.now().isoformat()
        conn.executemany(
            "INSERT INTO entry_read_state (feed_url, entry_id, read_at) VALUES (?, ?, ?)"
            " ON CONFLICT(feed_url, entry_id) DO UPDATE SET read_at = excluded.read_at",
            [(fu, eid, when) for fu, eid in marked],
        )
        _bump_unread_counts_generation()

    def _info(rec: dict, matched_link: str) -> dict:
        # marked: the kept copy it matched; kept: its own link (group anchor).
        return {k: rec[k] for k in ("feed_url", "entry_id", "title", "link", "feed_title")} | {"matched_link": matched_link}

    return {
        "count": len(marked),
        "entries": [_info(r, r["matched_link"]) for r in marked.values()],
        "kept": [_info(r, r["link"]) for r in kept.values()],
    }


def _run_now_pattern(
    conn: sqlite3.Connection,
    scope: str,
    scope_id: str,
    keyword: str,
    is_regex: bool,
    search_in: str,
) -> dict:
    """Execute mark_as_read rule: find matching unread entries and mark them read."""
    if not keyword:
        return {"count": 0}

    duration_spec = rule_duration.parse_duration_term(keyword)
    try:
        match_fn = (lambda _text: False) if duration_spec else build_keyword_matcher(keyword, is_regex)
    except re.error as e:
        return {"error": f"Invalid regex: {e.msg}"}

    if scope == "folder":
        try:
            int(scope_id)
        except ValueError, TypeError:
            return {"error": "invalid scope_id"}
    elif scope == "folders" and not parse_folders_scope_id(scope_id):
        return {"error": "invalid scope_id"}
    feed_urls: set[str] | None = resolve_rule_feed_urls(conn, scope, scope_id)

    to_mark: list[tuple[str, str]] = []
    matched_entries: list[dict] = []
    _ENTRY_DETAIL_CAP = 50

    with get_reader() as reader:
        feed_title_cache: dict[str, str] = {}

        def iter_unread():
            if feed_urls is None:
                yield from reader.get_entries(read=False)
            else:
                for furl in feed_urls:
                    yield from reader.get_entries(feed=furl, read=False)

        for entry in iter_unread():
            title_text = str(entry.title or "")
            body_text = ""
            if search_in in ("body", "both"):
                for c in entry.content or []:
                    body_text += (c.value or "") + " "
                body_text += str(entry.summary or "")

            if duration_spec:
                matched = rule_duration.entry_duration_matches(entry, duration_spec, youtube_duration_service)
            elif search_in == "title":
                matched = match_fn(title_text)
            elif search_in == "body":
                matched = match_fn(body_text)
            else:
                matched = match_fn(title_text) or match_fn(body_text)

            if matched:
                fu = str(entry.feed_url or "")
                to_mark.append((fu, str(entry.id)))
                if len(matched_entries) < _ENTRY_DETAIL_CAP:
                    if fu not in feed_title_cache:
                        try:
                            f = reader.get_feed(fu)
                            feed_title_cache[fu] = feed_display_title(f, fu)
                        except Exception:
                            feed_title_cache[fu] = fu
                    matched_entries.append(
                        {
                            "feed_url": fu,
                            "entry_id": str(entry.id),
                            "title": str(entry.title or ""),
                            "link": str(entry.link or ""),
                            "feed_title": feed_title_cache.get(fu, fu),
                        }
                    )

        for feed_url, entry_id in to_mark:
            reader.mark_entry_as_read((feed_url, entry_id))

    if to_mark:
        when = datetime.now().isoformat()
        conn.executemany(
            "INSERT INTO entry_read_state (feed_url, entry_id, read_at) VALUES (?, ?, ?)"
            " ON CONFLICT(feed_url, entry_id) DO UPDATE SET read_at = excluded.read_at",
            [(fu, eid, when) for fu, eid in to_mark],
        )
        _bump_unread_counts_generation()

    return {"count": len(to_mark), "entries": matched_entries}


def _run_tag_filter(
    conn: sqlite3.Connection,
    scope: str,
    scope_id: str,
    spec: str,
    *,
    apply: bool = True,
) -> dict:
    """Execute (or dry-run) a tag_filter rule over entry_feed_tags with three
    tag strengths: ``-drop`` blocks; ``+good`` rescues from blocks without
    cutting anything by its absence ('+android, -iphone' keeps a post tagged
    with both, and Samsung posts still flow); ``++require`` cuts tagged
    entries lacking any required tag (opt-in whitelist). Untagged entries are
    always kept — a feed that stops tagging must not have its whole firehose
    suppressed.

    ``apply=False`` previews like _dry_run_pattern — read + unread entries,
    newest first — and returns the dry-run shape the Test panel renders
    (matches / total_scanned / total_matches / truncated)."""
    _DRY_MAX_ENTRIES = 1000
    _DRY_RESULT_LIMIT = 20

    require, good, exclude = parse_tag_filter_spec(spec)
    if not require and not good and not exclude:
        return {"error": "at least one tag is required (e.g. +python, -rust)"}
    saving = require | good  # either strength rescues from excludes

    if scope == "folder":
        try:
            int(scope_id)
        except ValueError, TypeError:
            return {"error": "invalid scope_id"}
    elif scope == "folders" and not parse_folders_scope_id(scope_id):
        return {"error": "invalid scope_id"}
    feed_urls: set[str] | None = resolve_rule_feed_urls(conn, scope, scope_id)

    to_mark: list[tuple[str, str]] = []
    matched_entries: list[dict] = []
    _ENTRY_DETAIL_CAP = 50
    # Entries a drop tag caught but a good/required tag let through, and which
    # tags did the rescuing — the dry run's explanation for an empty result.
    rescued = 0
    rescued_by: collections.Counter[str] = collections.Counter()

    with get_reader() as reader:
        feed_title_cache: dict[str, str] = {}
        # Normalized tag lookup per feed, loaded lazily one feed at a time.
        feed_tag_cache: dict[str, dict[str, set[str]]] = {}

        def entry_tags(feed_url: str, entry_id: str) -> set[str]:
            per_feed = feed_tag_cache.get(feed_url)
            if per_feed is None:
                per_feed = {}
                rows = conn.execute(
                    "SELECT entry_id, tag FROM entry_feed_tags WHERE feed_url = ?",
                    (feed_url,),
                ).fetchall()
                for row in rows:
                    normalized = normalize_tag_value(row["tag"])
                    if normalized:
                        per_feed.setdefault(str(row["entry_id"]), set()).add(normalized)
                feed_tag_cache[feed_url] = per_feed
            return per_feed.get(entry_id, set())

        def iter_entries():
            # Apply acts on unread only; dry-run previews read + unread so the
            # Test panel is useful even after the rule has already run.
            read_arg = False if apply else None
            if feed_urls is None:
                yield from reader.get_entries(read=read_arg)
            else:
                for furl in feed_urls:
                    yield from reader.get_entries(feed=furl, read=read_arg)

        def feed_title(fu: str) -> str:
            if fu not in feed_title_cache:
                try:
                    f = reader.get_feed(fu)
                    feed_title_cache[fu] = feed_display_title(f, fu)
                except Exception:
                    feed_title_cache[fu] = fu
            return feed_title_cache[fu]

        total_scanned = 0
        for entry in iter_entries():
            if not apply and total_scanned >= _DRY_MAX_ENTRIES:
                break
            total_scanned += 1
            fu = str(entry.feed_url or "")
            eid = str(entry.id)
            tags = entry_tags(fu, eid)
            # The author rides along as a pseudo-tag (by-<name>), so author
            # tokens work in every position: -by-x drops, +by-x rescues,
            # ++by-x requires. An authored-but-untagged entry is filterable.
            author_tok = author_filter_token(getattr(entry, "authors_str", None))
            if author_tok:
                tags = tags | {author_tok}
            if not tags:
                continue  # untagged (and authorless) entries are always kept
            if require and not (tags & require):
                pass  # whitelist mode: tagged entry lacks every required tag
            elif (tags & exclude) and not (tags & saving):
                pass  # blocked and nothing rescues it
            else:
                # Kept — but record WHY when a drop tag was overruled. A spec
                # like '-mac, +pc' reads as "drop Apple, keep PC" and on a feed
                # that tags platform availability every Mac post is also a PC
                # post, so the rescue silently cancels the whole rule. Zero
                # matches then looks identical to a rule that is working.
                if (tags & exclude) and (tags & saving):
                    rescued += 1
                    rescued_by.update(tags & saving)
                continue
            to_mark.append((fu, eid))
            if apply and len(matched_entries) < _ENTRY_DETAIL_CAP:
                matched_entries.append(
                    {
                        "feed_url": fu,
                        "entry_id": eid,
                        "title": str(entry.title or ""),
                        "link": str(entry.link or ""),
                        "feed_title": feed_title(fu),
                    }
                )
            elif not apply and len(matched_entries) < _DRY_RESULT_LIMIT:
                published = entry_effective_date(entry)
                matched_entries.append(
                    {
                        "feed_url": fu,
                        "entry_id": eid,
                        "title": str(entry.title or ""),
                        "link": str(entry.link or ""),
                        "feed_title": feed_title(fu),
                        "published": published.isoformat() if published else None,
                        "read": bool(entry.read),
                    }
                )

        if apply:
            for feed_url, entry_id in to_mark:
                reader.mark_entry_as_read((feed_url, entry_id))

    if apply and to_mark:
        when = datetime.now().isoformat()
        conn.executemany(
            "INSERT INTO entry_read_state (feed_url, entry_id, read_at) VALUES (?, ?, ?)"
            " ON CONFLICT(feed_url, entry_id) DO UPDATE SET read_at = excluded.read_at",
            [(fu, eid, when) for fu, eid in to_mark],
        )
        _bump_unread_counts_generation()

    if not apply:
        return {
            "matches": matched_entries,
            "total_scanned": total_scanned,
            "total_matches": len(to_mark),
            "truncated": len(to_mark) > _DRY_RESULT_LIMIT,
            "count": len(to_mark),
            "rescued": rescued,
            "rescued_by": [t for t, _n in rescued_by.most_common(4)],
            # A spec of nothing but good tags cuts nothing, ever, by design:
            # good tags rescue from drops and whitelist nothing, so with no
            # drops to rescue from there is nothing for them to do. It is a
            # reasonable thing to write ("+wallpapers" reads as "keep these"),
            # and its result is indistinguishable from a rule that is working,
            # so the preview names it rather than reporting a bare zero.
            "good_only": bool(good and not exclude and not require),
        }
    return {"count": len(to_mark), "entries": matched_entries}


_EMAIL_AUTO_PER_RUN_CAP = 10  # max immediate emails per refresh cycle


def _rule_claim_key(rule: dict, kind: str) -> str:
    """Stable key for a rule's dispatch claims: rule_uid, else the text identity (older rows)."""
    uid = str(rule.get("rule_uid") or "")
    if uid:
        return f"{kind}:{uid}"
    return f"{kind}:{rule.get('scope', '')}:{rule.get('scope_id') or ''}:{rule.get('keyword', '')}"


def _claim_dispatch(rule_key: str, feed_url: str, entry_id: str) -> bool:
    """Claim (rule, entry) before sending; False means another pass already did, so skip."""
    with get_meta_connection() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO automation_dispatched (rule_key, feed_url, entry_id, dispatched_at) VALUES (?, ?, ?, ?)",
            (rule_key, feed_url, entry_id, datetime.now().isoformat()),
        )
        return cur.rowcount == 1


def _release_dispatch(rule_key: str, feed_url: str, entry_id: str) -> None:
    """Drop a claim after a failed send so the next pass retries it."""
    with get_meta_connection() as conn:
        conn.execute(
            "DELETE FROM automation_dispatched WHERE rule_key=? AND feed_url=? AND entry_id=?",
            (rule_key, feed_url, entry_id),
        )


def _run_email_rules_after_refresh(refreshed_feed_urls: set[str]) -> None:
    """Send or queue email_article rule matches for freshly-refreshed feeds."""
    if not is_email_configured():
        return
    if not refreshed_feed_urls:
        return

    try:
        from datetime import timedelta
        from datetime import timezone as _tz

        cutoff = datetime.now(_tz.utc) - timedelta(minutes=15)

        with get_meta_connection() as conn:
            all_rules = get_highlight_keywords(conn)
            profile_email = get_setting(conn, PROFILE_EMAIL_SETTING_KEY) or ""
            folder_ids_needed: set[int] = set()
            for r in all_rules:
                if r.get("enabled"):
                    folder_ids_needed |= rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or ""))
            folder_feed_map: dict[int, set[str]] = {fid: get_folder_feed_urls(conn, fid) for fid in folder_ids_needed}

        email_rules = [r for r in all_rules if r.get("enabled") and r.get("type") == "email_article" and r.get("email_to")]
        if not email_rules:
            return

        immediate_sent = 0
        now_str = datetime.now().isoformat()

        for rule in email_rules:
            try:
                scope = str(rule.get("scope", ""))
                scope_id = str(rule.get("scope_id") or "")
                keyword = str(rule.get("keyword", ""))
                rule_uid = str(rule.get("rule_uid") or "")
                is_regex = bool(rule.get("is_regex"))
                search_in = str(rule.get("search_in") or "title")
                delivery = str(rule.get("delivery") or "immediately")
                email_to = str(rule.get("email_to") or "")
                batch_count = int(rule.get("batch_count") or 0)
                cc_me = bool(rule.get("cc_me"))
                # Suppress Cc when profile email is already the To recipient
                cc_addr = profile_email if cc_me and profile_email and profile_email.lower() != email_to.lower() else None

                with get_reader() as reader:
                    feed_title_cache: dict[str, str] = {}

                    for feed_url in refreshed_feed_urls:
                        # Scope check
                        _folder_set = rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)
                        in_scope = feed_in_rule_scope(scope, scope_id, feed_url, _folder_set)
                        if not in_scope:
                            continue

                        for entry in reader.get_entries(feed=feed_url):
                            added = getattr(entry, "added", None)
                            if not added or added < cutoff:
                                continue
                            if not _entry_matches_rule(entry, keyword, is_regex, search_in):
                                continue

                            fu = str(entry.feed_url or "")
                            if fu not in feed_title_cache:
                                try:
                                    f = reader.get_feed(fu)
                                    feed_title_cache[fu] = feed_display_title(f, fu)
                                except Exception:
                                    feed_title_cache[fu] = fu

                            article = {
                                "feed_url": fu,
                                "entry_id": str(entry.id),
                                "title": str(entry.title or ""),
                                "link": str(entry.link or ""),
                                "feed_title": feed_title_cache.get(fu, fu),
                                "excerpt": _get_entry_excerpt(entry),
                            }

                            if delivery == "immediately":
                                if immediate_sent >= _EMAIL_AUTO_PER_RUN_CAP:
                                    continue
                                claim_key = _rule_claim_key(rule, "email")
                                if not _claim_dispatch(claim_key, fu, article["entry_id"]):
                                    continue
                                try:
                                    ok, err = send_article_email(
                                        get_resend_api_key(),
                                        get_resend_from(),
                                        email_to,
                                        article["title"],
                                        article["feed_title"],
                                        article["link"],
                                        article["excerpt"],
                                        cc_addr=cc_addr,
                                        **email_article_extras(fu, article["entry_id"], entry),
                                    )
                                except Exception:
                                    _release_dispatch(claim_key, fu, article["entry_id"])
                                    raise
                                if ok:
                                    immediate_sent += 1
                                    with get_meta_connection() as conn:
                                        _log_auto_run(
                                            conn,
                                            now_str,
                                            "email_article",
                                            scope,
                                            scope_id,
                                            keyword,
                                            {
                                                "count": 1,
                                                "entries": [article],
                                            },
                                        )
                                else:
                                    _release_dispatch(claim_key, fu, article["entry_id"])
                                    LOGGER.warning("[email-auto] send failed: %s", err)
                            else:
                                # batch mode — queue for digest. The claim (never released: the queue row is the durable record)
                                # keeps a second pass inside the window from re-queuing an entry whose digest already flushed. It is
                                # taken on the same connection as the queue insert, so a rollback undoes both and the next pass retries.
                                with get_meta_connection() as conn:
                                    claimed = conn.execute(
                                        "INSERT OR IGNORE INTO automation_dispatched (rule_key, feed_url, entry_id, dispatched_at)"
                                        " VALUES (?, ?, ?, ?)",
                                        (_rule_claim_key(rule, "email"), fu, article["entry_id"], datetime.now().isoformat()),
                                    ).rowcount
                                    if claimed != 1:
                                        continue
                                    conn.execute(
                                        "INSERT OR IGNORE INTO email_batch_queue"
                                        " (rule_scope, rule_scope_id, rule_keyword, rule_uid, queued_at,"
                                        "  feed_url, entry_id, title, link, feed_title, excerpt,"
                                        "  email_to, cc_me)"
                                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                        (
                                            scope,
                                            scope_id,
                                            keyword,
                                            rule_uid,
                                            now_str,
                                            fu,
                                            article["entry_id"],
                                            article["title"],
                                            article["link"],
                                            article["feed_title"],
                                            article["excerpt"],
                                            email_to,
                                            1 if cc_me else 0,
                                        ),
                                    )
                                    # Flush immediately if batch_count threshold is reached.
                                    # Counted by rule_uid when this rule has one (always, in
                                    # practice) so a scope/keyword edit mid-backlog still counts
                                    # entries queued under the old text as part of the same rule,
                                    # rather than splitting the count across two identities.
                                    if batch_count > 0:
                                        if rule_uid:
                                            pending = conn.execute(
                                                "SELECT COUNT(*) FROM email_batch_queue WHERE rule_uid=? AND email_to=?",
                                                (rule_uid, email_to),
                                            ).fetchone()[0]
                                        else:
                                            pending = conn.execute(
                                                "SELECT COUNT(*) FROM email_batch_queue"
                                                " WHERE rule_scope=? AND rule_scope_id=? AND rule_keyword=?"
                                                " AND email_to=?",
                                                (scope, scope_id, keyword, email_to),
                                            ).fetchone()[0]
                                        if pending >= batch_count:
                                            _flush_email_batch_for_rule(
                                                conn,
                                                scope,
                                                scope_id,
                                                keyword,
                                                email_to,
                                                cc_addr,
                                                now_str,
                                                rule_uid=rule_uid,
                                            )
            except Exception:
                LOGGER.exception("[email-auto] error processing email rule %s/%s", scope, keyword)
    except Exception:
        LOGGER.exception("[email-auto] error in _run_email_rules_after_refresh")


_WEBHOOK_AUTO_PER_RUN_CAP = 50  # max webhook POSTs per refresh cycle


def _run_webhook_rules_after_refresh(refreshed_feed_urls: set[str]) -> None:
    """POST webhook-rule matches for freshly-refreshed feeds (immediate delivery)."""
    if not refreshed_feed_urls:
        return

    try:
        from datetime import timedelta
        from datetime import timezone as _tz

        cutoff = datetime.now(_tz.utc) - timedelta(minutes=15)

        with get_meta_connection() as conn:
            all_rules = get_highlight_keywords(conn)
            folder_ids_needed: set[int] = set()
            for r in all_rules:
                if r.get("enabled"):
                    folder_ids_needed |= rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or ""))
            folder_feed_map: dict[int, set[str]] = {fid: get_folder_feed_urls(conn, fid) for fid in folder_ids_needed}

        webhook_rules = [r for r in all_rules if r.get("enabled") and r.get("type") == "webhook" and r.get("webhook_url")]
        if not webhook_rules:
            return

        sent = 0
        now_str = datetime.now().isoformat()

        for rule in webhook_rules:
            claimed: list[tuple[str, str]] = []  # batch-mode claims not yet delivered
            try:
                scope = str(rule.get("scope", ""))
                scope_id = str(rule.get("scope_id") or "")
                keyword = str(rule.get("keyword", ""))
                is_regex = bool(rule.get("is_regex"))
                search_in = str(rule.get("search_in") or "title")
                webhook_url = str(rule.get("webhook_url") or "")
                webhook_format = str(rule.get("webhook_format") or "generic")
                webhook_batch = bool(rule.get("webhook_batch"))
                claim_key = _rule_claim_key(rule, "webhook")

                with get_reader() as reader:
                    feed_title_cache: dict[str, str] = {}
                    batch_articles: list[dict] = []

                    for feed_url in refreshed_feed_urls:
                        _folder_set = rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)
                        in_scope = feed_in_rule_scope(scope, scope_id, feed_url, _folder_set)
                        if not in_scope:
                            continue

                        for entry in reader.get_entries(feed=feed_url):
                            added = getattr(entry, "added", None)
                            if not added or added < cutoff:
                                continue
                            if not _entry_matches_rule(entry, keyword, is_regex, search_in):
                                continue
                            if sent >= _WEBHOOK_AUTO_PER_RUN_CAP:
                                continue

                            fu = str(entry.feed_url or "")
                            if fu not in feed_title_cache:
                                try:
                                    f = reader.get_feed(fu)
                                    feed_title_cache[fu] = feed_display_title(f, fu)
                                except Exception:
                                    feed_title_cache[fu] = fu

                            published = getattr(entry, "published", None) or getattr(entry, "updated", None)
                            article = {
                                "feed_url": fu,
                                "entry_id": str(entry.id),
                                "title": str(entry.title or ""),
                                "link": str(entry.link or ""),
                                "feed_title": feed_title_cache.get(fu, fu),
                                "excerpt": _get_entry_excerpt(entry),
                                "published": published.isoformat() if published else "",
                                "tags": get_manual_tags_for_entry(fu, str(entry.id)),
                            }

                            # Claim last, after everything that can raise, so a failure here cannot strand a claim.
                            if not _claim_dispatch(claim_key, fu, str(entry.id)):
                                continue
                            if webhook_batch:
                                claimed.append((fu, str(entry.id)))
                                batch_articles.append(article)
                                sent += 1
                            else:
                                try:
                                    payload = build_webhook_payload(article, webhook_format)
                                    ok, err = send_webhook(webhook_url, payload)
                                except Exception:
                                    _release_dispatch(claim_key, fu, str(entry.id))
                                    raise
                                if ok:
                                    sent += 1
                                    with get_meta_connection() as conn:
                                        _log_auto_run(
                                            conn,
                                            now_str,
                                            "webhook",
                                            scope,
                                            scope_id,
                                            keyword,
                                            {
                                                "count": 1,
                                                "entries": [article],
                                            },
                                        )
                                else:
                                    _release_dispatch(claim_key, fu, str(entry.id))
                                    LOGGER.warning("[webhook-auto] POST failed: %s", err)

                if webhook_batch and batch_articles:
                    payload = build_webhook_batch_payload(batch_articles, webhook_format)
                    ok, err = send_webhook(webhook_url, payload)
                    if ok:
                        claimed.clear()
                        with get_meta_connection() as conn:
                            _log_auto_run(
                                conn,
                                now_str,
                                "webhook",
                                scope,
                                scope_id,
                                keyword,
                                {
                                    "count": len(batch_articles),
                                    "entries": batch_articles,
                                },
                            )
                    else:
                        for c_fu, c_eid in claimed:
                            _release_dispatch(claim_key, c_fu, c_eid)
                        LOGGER.warning("[webhook-auto] batch POST failed: %s", err)
            except Exception:
                for c_fu, c_eid in claimed:  # a batch that never reached its POST
                    _release_dispatch(claim_key, c_fu, c_eid)
                LOGGER.exception("[webhook-auto] error processing webhook rule %s/%s", scope, keyword)
    except Exception:
        LOGGER.exception("[webhook-auto] error in _run_webhook_rules_after_refresh")


_INSTAPAPER_AUTO_PER_RUN_CAP = 50  # max Instapaper saves per refresh cycle


def _run_instapaper_rules_after_refresh(refreshed_feed_urls: set[str]) -> None:
    """Save matching freshly-refreshed entries to Instapaper. Instapaper dedupes by
    URL, so re-saves are harmless; the 15-min cutoff + per-run cap bound the calls."""
    if not refreshed_feed_urls:
        return
    username = get_runtime_setting(SETTING_INSTAPAPER_USERNAME).strip()
    password = get_runtime_setting(SETTING_INSTAPAPER_PASSWORD).strip()
    if not (username and password):
        return

    try:
        from datetime import timedelta
        from datetime import timezone as _tz

        cutoff = datetime.now(_tz.utc) - timedelta(minutes=15)

        with get_meta_connection() as conn:
            all_rules = get_highlight_keywords(conn)
            folder_ids_needed: set[int] = set()
            for r in all_rules:
                if r.get("enabled"):
                    folder_ids_needed |= rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or ""))
            folder_feed_map: dict[int, set[str]] = {fid: get_folder_feed_urls(conn, fid) for fid in folder_ids_needed}

        rules = [r for r in all_rules if r.get("enabled") and r.get("type") == "instapaper"]
        if not rules:
            return

        sent = 0
        now_str = datetime.now().isoformat()
        for rule in rules:
            try:
                scope = str(rule.get("scope", ""))
                scope_id = str(rule.get("scope_id") or "")
                keyword = str(rule.get("keyword", ""))
                is_regex = bool(rule.get("is_regex"))
                search_in = str(rule.get("search_in") or "title")
                with get_reader() as reader:
                    feed_title_cache: dict[str, str] = {}
                    for feed_url in refreshed_feed_urls:
                        _folder_set = rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)
                        if not feed_in_rule_scope(scope, scope_id, feed_url, _folder_set):
                            continue
                        for entry in reader.get_entries(feed=feed_url):
                            if sent >= _INSTAPAPER_AUTO_PER_RUN_CAP:
                                break
                            added = getattr(entry, "added", None)
                            if not added or added < cutoff:
                                continue
                            # Empty keyword = save every new entry in scope.
                            if keyword and not _entry_matches_rule(entry, keyword, is_regex, search_in):
                                continue
                            link = str(entry.link or "")
                            if not link:
                                continue
                            ok, err = _instapaper_save_url(username, password, link, str(entry.title or ""))
                            if not ok:
                                LOGGER.warning("[instapaper-auto] save failed: %s", err)
                                continue
                            sent += 1
                            fu = str(entry.feed_url or "")
                            if fu not in feed_title_cache:
                                try:
                                    feed_title_cache[fu] = str(getattr(reader.get_feed(fu), "title", None) or fu)
                                except Exception:
                                    feed_title_cache[fu] = fu
                            with get_meta_connection() as conn:
                                _log_auto_run(
                                    conn,
                                    now_str,
                                    "instapaper",
                                    scope,
                                    scope_id,
                                    keyword,
                                    {
                                        "count": 1,
                                        "entries": [
                                            {
                                                "feed_url": fu,
                                                "entry_id": str(entry.id),
                                                "title": str(entry.title or ""),
                                                "link": link,
                                                "feed_title": feed_title_cache.get(fu, fu),
                                            }
                                        ],
                                    },
                                )
            except Exception:
                LOGGER.exception("[instapaper-auto] error processing rule %s/%s", scope, keyword)
    except Exception:
        LOGGER.exception("[instapaper-auto] error in _run_instapaper_rules_after_refresh")


_SAVE_ARTICLE_AUTO_PER_RUN_CAP = 50  # archive worker fan-out bound
# NB: saving no longer writes an "inbox" tag. The Saved Inbox is defined by the
# STAR (kept=starred) since 2026-08-03, so the tag stopped carrying meaning and
# only fought the user: untagging a post put it back on the next save, because
# a re-save counts as new or "resurfaced". Existing `inbox` tags are left alone
# — they are the user's data, and the Tags list still lists them.


def _run_save_article_rules_after_refresh(refreshed_feed_urls: set[str]) -> None:
    """Star matching freshly-refreshed entries into the Saved backlog and tag
    them 'inbox' (the Lectio-native counterpart of the Instapaper rule).

    Idempotent per entry: an already-starred entry is skipped, so re-refreshes
    never re-tag something the user already filed out of the Inbox. Bounded by
    the 15-min added cutoff and a per-run cap like the other save-out rules."""
    if not refreshed_feed_urls:
        return
    try:
        from datetime import timedelta
        from datetime import timezone as _tz

        cutoff = datetime.now(_tz.utc) - timedelta(minutes=15)

        with get_meta_connection() as conn:
            all_rules = get_highlight_keywords(conn)
            folder_ids_needed: set[int] = set()
            for r in all_rules:
                if r.get("enabled"):
                    folder_ids_needed |= rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or ""))
            folder_feed_map: dict[int, set[str]] = {fid: get_folder_feed_urls(conn, fid) for fid in folder_ids_needed}

        rules = [r for r in all_rules if r.get("enabled") and r.get("type") == "save_article"]
        if not rules:
            return

        saved = 0
        now_str = datetime.now().isoformat()
        for rule in rules:
            try:
                scope = str(rule.get("scope", ""))
                scope_id = str(rule.get("scope_id") or "")
                keyword = str(rule.get("keyword", ""))
                is_regex = bool(rule.get("is_regex"))
                search_in = str(rule.get("search_in") or "title")
                with get_reader() as reader:
                    feed_title_cache: dict[str, str] = {}
                    for feed_url in refreshed_feed_urls:
                        _folder_set = rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)
                        if not feed_in_rule_scope(scope, scope_id, feed_url, _folder_set):
                            continue
                        for entry in reader.get_entries(feed=feed_url):
                            if saved >= _SAVE_ARTICLE_AUTO_PER_RUN_CAP:
                                break
                            added = getattr(entry, "added", None)
                            if not added or added < cutoff:
                                continue
                            # Empty keyword = save every new entry in scope.
                            if keyword and not _entry_matches_rule(entry, keyword, is_regex, search_in):
                                continue
                            fu = str(entry.feed_url or "")
                            eid = str(entry.id)
                            result = _star_entry_for_current_user(fu, eid)
                            if not result.get("ok") or result.get("duplicate"):
                                continue  # missing, or already in Saved
                            saved += 1
                            if fu not in feed_title_cache:
                                try:
                                    feed_title_cache[fu] = str(getattr(reader.get_feed(fu), "title", None) or fu)
                                except Exception:
                                    feed_title_cache[fu] = fu
                            with get_meta_connection() as conn:
                                _log_auto_run(
                                    conn,
                                    now_str,
                                    "save_article",
                                    scope,
                                    scope_id,
                                    keyword,
                                    {
                                        "count": 1,
                                        "entries": [
                                            {
                                                "feed_url": fu,
                                                "entry_id": eid,
                                                "title": str(entry.title or ""),
                                                "link": str(entry.link or ""),
                                                "feed_title": feed_title_cache.get(fu, fu),
                                            }
                                        ],
                                    },
                                )
            except Exception:
                LOGGER.exception("[save-article-auto] error processing rule %s/%s", scope, keyword)
    except Exception:
        LOGGER.exception("[save-article-auto] error in _run_save_article_rules_after_refresh")


# Cap a run well under the Free-tier 50/min so an automation burst never trips the
# Quire rate limit; the sliding-window meter is also consulted before each add.
_QUIRE_AUTO_PER_RUN_CAP = 20


def _run_quire_rules_after_refresh(refreshed_feed_urls: set[str]) -> None:
    """Add matching freshly-refreshed entries as tasks to the default Quire project.
    Bounded by the 15-min cutoff, a per-run cap, the usage meter, and 429 backoff."""
    if not refreshed_feed_urls:
        return
    if not is_quire_configured():
        return
    project_oid = quire_project_oid()
    token = get_quire_user_token()
    if not token:
        return

    try:
        from datetime import timedelta
        from datetime import timezone as _tz

        cutoff = datetime.now(_tz.utc) - timedelta(minutes=15)

        with get_meta_connection() as conn:
            all_rules = get_highlight_keywords(conn)
            folder_ids_needed: set[int] = set()
            for r in all_rules:
                if r.get("enabled"):
                    folder_ids_needed |= rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or ""))
            folder_feed_map: dict[int, set[str]] = {fid: get_folder_feed_urls(conn, fid) for fid in folder_ids_needed}

        rules = [r for r in all_rules if r.get("enabled") and r.get("type") == "quire"]
        if not rules:
            return

        sent = 0
        now_str = datetime.now().isoformat()
        for rule in rules:
            if sent >= _QUIRE_AUTO_PER_RUN_CAP:
                break
            try:
                scope = str(rule.get("scope", ""))
                scope_id = str(rule.get("scope_id") or "")
                keyword = str(rule.get("keyword", ""))
                is_regex = bool(rule.get("is_regex"))
                search_in = str(rule.get("search_in") or "title")
                with get_reader() as reader:
                    feed_title_cache: dict[str, str] = {}
                    for feed_url in refreshed_feed_urls:
                        _folder_set = rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)
                        if not feed_in_rule_scope(scope, scope_id, feed_url, _folder_set):
                            continue
                        for entry in reader.get_entries(feed=feed_url):
                            if sent >= _QUIRE_AUTO_PER_RUN_CAP:
                                break
                            if get_quire_usage_status()["state"] == "blocked":
                                LOGGER.warning("[quire-auto] rate limit reached; %d added this run", sent)
                                return
                            added = getattr(entry, "added", None)
                            if not added or added < cutoff:
                                continue
                            if keyword and not _entry_matches_rule(entry, keyword, is_regex, search_in):
                                continue
                            link = str(entry.link or "")
                            if not link:
                                continue
                            fu = str(entry.feed_url or "")
                            if fu not in feed_title_cache:
                                try:
                                    feed_title_cache[fu] = str(getattr(reader.get_feed(fu), "title", None) or fu)
                                except Exception:
                                    feed_title_cache[fu] = fu
                            claim_key = _rule_claim_key(rule, "quire")
                            if not _claim_dispatch(claim_key, fu, str(entry.id)):
                                continue
                            ok, err = _quire_add_entry(token, project_oid, str(entry.title or ""), link, feed_title_cache.get(fu, fu))
                            if not ok:
                                _release_dispatch(claim_key, fu, str(entry.id))
                                LOGGER.warning("[quire-auto] add failed: %s", err)
                                if isinstance(err, str) and "rate limit" in err.lower():
                                    return  # back off the whole run on 429
                                continue
                            sent += 1
                            with get_meta_connection() as conn:
                                _log_auto_run(
                                    conn,
                                    now_str,
                                    "quire",
                                    scope,
                                    scope_id,
                                    keyword,
                                    {
                                        "count": 1,
                                        "entries": [
                                            {
                                                "feed_url": fu,
                                                "entry_id": str(entry.id),
                                                "title": str(entry.title or ""),
                                                "link": link,
                                                "feed_title": feed_title_cache.get(fu, fu),
                                            }
                                        ],
                                    },
                                )
            except Exception:
                LOGGER.exception("[quire-auto] error processing rule %s/%s", scope, keyword)
    except Exception:
        LOGGER.exception("[quire-auto] error in _run_quire_rules_after_refresh")


# Each playlistItems.insert costs 50 quota units; cap a run well under the daily
# 10k so auto-add never exhausts the quota on a burst of new uploads.
_YT_PLAYLIST_AUTO_PER_RUN_CAP = 25
# When a run leaves work undone (cap, quota, error, a duration not cached yet, a video not premiered yet) the watermark is held so the
# next pass rescans it, but never further back than this: a video that never resolves must not pin the watermark forever.
_YT_PLAYLIST_AUTO_MAX_LOOKBACK = timedelta(hours=48)
# Feeds still owed work from a held run. Each pass only scans the feeds it refreshed, so the next pass adds these to its scan set.
_YT_PLAYLIST_AUTO_OWED_KEY = "yt_playlist_auto_owed_feeds"


def _content_hide_settings() -> tuple[set[str], set[str]]:
    """Feeds (plus every YouTube feed, when the per-user global toggle is on) hiding unpremiered / members-only videos.

    Read as ``(unpremiered_feeds, members_only_feeds)``; ``{"*"}`` stands for "every YouTube channel feed".
    """
    with get_meta_connection() as conn:
        rows = conn.execute(
            "SELECT feed_url, hide_unpremiered, hide_members_only FROM feed_display_prefs"
            " WHERE hide_unpremiered = 1 OR hide_members_only = 1"
        ).fetchall()
    unpremiered = {str(r["feed_url"]) for r in rows if r["hide_unpremiered"]}
    members_only = {str(r["feed_url"]) for r in rows if r["hide_members_only"]}
    if youtube_hide_unpremiered_global():
        unpremiered.add("*")
    if youtube_hide_members_only_global():
        members_only.add("*")
    return unpremiered, members_only


def _hidden_by_content_setting(feed_url: str, hiding_feeds: set[str]) -> bool:
    # YouTube feeds only, even for the per-feed pref: the column has no host constraint, and a stale one on another feed must not suppress
    # a video merely embedded there (the hide passes and the list scope it the same way).
    if "youtube.com/feeds/videos.xml" not in feed_url:
        return False
    return feed_url in hiding_feeds or "*" in hiding_feeds


def _apply_youtube_playlist_rules(
    refreshed_feed_urls: set[str],
    cutoff: datetime,
    yt_rules: list[dict],
    folder_feed_map: dict[int, set[str]],
    token: str,
    *,
    trigger: str = "auto",
    incomplete: dict[str, set[str]] | None = None,
) -> int:
    """Match+add entries' YouTube videos to each rule's target playlist.

    Shared by the after-refresh automation (``cutoff`` = the persisted
    watermark, ``refreshed_feed_urls`` = whatever this tick refreshed) and the
    one-off backfill script (``cutoff`` = an arbitrary historical date,
    ``refreshed_feed_urls`` = a rule's whole scope) — the matching, dedup-guard,
    and quota handling are identical either way. Returns videos added. When *incomplete* is given, each thing left undone that a later pass
    should retry is recorded as reason -> feeds (the refreshed set when no single feed is to blame), so the caller can hold its watermark.
    """

    def _defer(reason: str, feed: str | None = None) -> None:
        if incomplete is not None:
            incomplete.setdefault(reason, set()).update({feed} if feed else refreshed_feed_urls)

    added_total = 0
    now_str = datetime.now().isoformat()
    # The rule's own Include Shorts wins over Hide Shorts (a deliberate per-rule opt-in); unpremiered and members-only have no
    # per-rule setting, so a feed's (or the global) hide setting applies and the video is not added.
    hide_unpremiered_feeds, hide_members_only_feeds = _content_hide_settings()
    live_status_fetched: set[str] = set()

    for rule in yt_rules:
        if added_total >= _YT_PLAYLIST_AUTO_PER_RUN_CAP:
            _defer("cap")
            break
        scope = str(rule.get("scope", ""))
        scope_id = str(rule.get("scope_id") or "")
        keyword = str(rule.get("keyword", ""))
        rule_uid = str(rule.get("rule_uid") or "")
        is_regex = bool(rule.get("is_regex"))
        search_in = str(rule.get("search_in") or "title")
        playlist_id = str(rule.get("yt_playlist_id") or "")
        include_shorts = bool(rule.get("yt_include_shorts"))
        mark_read = bool(rule.get("yt_mark_read"))
        min_secs = max(0, int(rule.get("yt_min_minutes") or 0)) * 60
        max_secs = max(0, int(rule.get("yt_max_minutes") or 0)) * 60
        run_entries: list[dict] = []
        marked: list[tuple[str, str]] = []
        quota_hit = False
        try:
            with get_reader() as reader:
                feed_title_cache: dict[str, str] = {}
                for feed_url in refreshed_feed_urls:
                    _folder_set = rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)
                    in_scope = feed_in_rule_scope(scope, scope_id, feed_url, _folder_set)
                    if not in_scope:
                        continue
                    # The scheduler runs automation BEFORE the duration/live-status pass, so a brand-new premiere has no cached status
                    # yet and would read as "not unpremiered". Fetch it now for feeds that hide such videos (a no-op for ids already
                    # cached, one videos.list call per 50 otherwise).
                    if feed_url not in live_status_fetched and _hidden_by_content_setting(feed_url, hide_unpremiered_feeds):
                        live_status_fetched.add(feed_url)
                        try:
                            youtube_duration_service.fetch_and_store_durations_for_feed(feed_url)
                        except Exception:  # noqa: BLE001 -- unknown status just means the video is not treated as unpremiered
                            LOGGER.warning("[yt-playlist-auto] live-status fetch failed for %s", feed_url, exc_info=True)

                    for entry in reader.get_entries(feed=feed_url):
                        if added_total >= _YT_PLAYLIST_AUTO_PER_RUN_CAP:
                            _defer("cap", feed_url)
                            break
                        added = getattr(entry, "added", None)
                        if not added or added < cutoff:
                            continue
                        # Empty keyword = add every new video in scope.
                        if keyword and not _entry_matches_rule(entry, keyword, is_regex, search_in):
                            continue
                        if not include_shorts and _is_youtube_short(entry):
                            continue
                        if _hidden_by_content_setting(str(entry.feed_url or ""), hide_unpremiered_feeds) and _is_youtube_unpremiered(entry):
                            _defer("unpremiered", feed_url)  # added once it airs, if that is within the lookback
                            continue
                        fu = str(entry.feed_url or "")
                        # Only the post's own video, and only from YouTube feeds: descriptions mention other videos.
                        link = str(entry.link or "")
                        own_vid = youtube_embeds.own_video_id(fu, link)
                        if not own_vid:
                            continue
                        vids = [own_vid]
                        eid = str(entry.id)
                        entry_added_any = False
                        for vid in vids:
                            if added_total >= _YT_PLAYLIST_AUTO_PER_RUN_CAP:
                                _defer("cap", feed_url)
                                break
                            # Cached verdict only (the after-refresh hide pass fetches it for opted-in feeds); never a network call here.
                            if (
                                _hidden_by_content_setting(fu, hide_members_only_feeds)
                                and youtube_duration_service.get_cached_members_only(vid) is True
                            ):
                                continue
                            # Duration filter (minutes; 0 = no limit). The video's
                            # length comes from the same cache that powers the
                            # [duration] title prefix; an unknown duration is skipped
                            # this run (the held watermark makes the next pass retry it).
                            if min_secs or max_secs:
                                dur = youtube_duration_service.get_cached_duration(vid)[0]
                                if dur is None:
                                    _defer("duration", feed_url)
                                    continue
                                if min_secs and dur < min_secs:
                                    continue
                                if max_secs and dur > max_secs:
                                    continue
                            # Dedup guard: claim the (rule, entry, video) row first;
                            # rowcount 0 means we've added it before — skip. Written
                            # against BOTH identities (the legacy scope/scope_id/
                            # keyword PK and the rule_uid partial unique index, when
                            # rule_uid is set) — OR IGNORE backs off on a conflict
                            # with either, so a rule edited since its last add still
                            # dedupes correctly instead of re-submitting.
                            with get_meta_connection() as conn:
                                cur = conn.execute(
                                    "INSERT OR IGNORE INTO youtube_playlist_added"
                                    " (scope, scope_id, keyword, entry_id, video_id, added_at, rule_uid)"
                                    " VALUES (?,?,?,?,?,?,?)",
                                    (scope, scope_id, keyword, eid, vid, now_str, rule_uid),
                                )
                                claimed = cur.rowcount > 0
                            if not claimed:
                                continue
                            try:
                                # The claim above only knows what THIS rule added; the video may be on the playlist from a
                                # manual or batch add, and a duplicate costs 50 units and never goes away on its own.
                                if youtube_oauth_service.video_in_playlist(token, playlist_id, vid):
                                    entry_added_any = True  # on the playlist is as good as added: mark-read still applies
                                    continue
                                youtube_oauth_service.add_video_to_playlist(token, playlist_id, vid)
                                LOGGER.info(
                                    "[yt-playlist-auto] added %s from entry %r (%s)", vid, eid, fu
                                )  # %r: entry ids are feed-controlled
                                added_total += 1
                                entry_added_any = True
                            except youtube_oauth_service.QuotaExceeded:
                                # Release the claim so it retries once quota resets,
                                # and stop the whole run.
                                with get_meta_connection() as conn:
                                    conn.execute(
                                        "DELETE FROM youtube_playlist_added"
                                        " WHERE scope=? AND scope_id=? AND keyword=? AND entry_id=? AND video_id=?",
                                        (scope, scope_id, keyword, eid, vid),
                                    )
                                mark_yt_quota_exhausted()
                                _defer("quota")
                                LOGGER.warning("[yt-playlist-auto] quota exceeded; %d added this run", added_total)
                                raise
                            except Exception as exc:  # noqa: BLE001
                                with get_meta_connection() as conn:
                                    conn.execute(
                                        "DELETE FROM youtube_playlist_added"
                                        " WHERE scope=? AND scope_id=? AND keyword=? AND entry_id=? AND video_id=?",
                                        (scope, scope_id, keyword, eid, vid),
                                    )
                                LOGGER.warning("[yt-playlist-auto] add failed for %s: %s", vid, exc)
                        if entry_added_any:
                            if fu not in feed_title_cache:
                                try:
                                    feed_title_cache[fu] = str(getattr(reader.get_feed(fu), "title", None) or fu)
                                except Exception:
                                    feed_title_cache[fu] = fu
                            run_entries.append(
                                {
                                    "feed_url": fu,
                                    "entry_id": eid,
                                    "title": str(entry.title or ""),
                                    "link": link,
                                    "feed_title": feed_title_cache.get(fu, fu),
                                }
                            )
                            if mark_read:
                                reader.mark_entry_as_read((fu, eid))
                                marked.append((fu, eid))
        except youtube_oauth_service.QuotaExceeded:
            quota_hit = True
            _defer("quota")
        except Exception:
            _defer("error")
            LOGGER.exception("[yt-playlist-auto] error processing rule %s/%s", scope, keyword)

        if marked:
            when = datetime.now().isoformat()
            with get_meta_connection() as conn:
                conn.executemany(
                    "INSERT INTO entry_read_state (feed_url, entry_id, read_at) VALUES (?, ?, ?)"
                    " ON CONFLICT(feed_url, entry_id) DO UPDATE SET read_at = excluded.read_at",
                    [(fu, eid, when) for fu, eid in marked],
                )
            _bump_unread_counts_generation()
        if run_entries:
            with get_meta_connection() as conn:
                _log_auto_run(
                    conn,
                    now_str,
                    "youtube_playlist",
                    scope,
                    scope_id,
                    keyword,
                    {
                        "count": len(run_entries),
                        "entries": run_entries,
                    },
                    trigger=trigger,
                )
        if quota_hit:
            # Quota is exhausted for the day (units are cumulative across
            # rules) — trying the next rule would just fail the same way.
            LOGGER.warning("[yt-playlist-auto] quota exceeded; stopping remaining rules this run (%d added)", added_total)
            break

    return added_total


def _run_youtube_playlist_rules_after_refresh(refreshed_feed_urls: set[str]) -> None:
    """Add newly-refreshed matching entries' YouTube videos to a target playlist.

    A YouTube video can be embedded in any feed, so this is a general rule (any
    feed/folder), and one entry can carry several videos. Extracts all video ids
    from the entry link + content, inserts each into the rule's playlist, and
    optionally marks the post read. Non-idempotent inserts are guarded by the
    youtube_playlist_added table so a video is never added twice.
    """
    if not refreshed_feed_urls:
        return

    try:
        from datetime import timedelta
        from datetime import timezone as _tz

        # Cutoff is a persisted watermark — "everything added since the last
        # time this ran" — not a fixed "now minus N minutes" window. A fixed
        # window silently and PERMANENTLY drops any entry ingested earlier
        # than the window relative to whenever this function happens to run:
        # it's called once after a whole scheduled refresh batch completes,
        # and a large batch (hundreds of feeds, paced) can easily take longer
        # than a short fixed window — the entry's `added` timestamp never
        # moves, so a missed entry is missed forever, not retried next run.
        # Confirmed live 2026-08-28: only ~1-in-7 of one channel's qualifying
        # videos over a week had actually been added, the rest silently lost
        # to exactly this gap. Captured BEFORE the loop (not after) so the
        # next run's watermark can't itself open a gap while this run works.
        run_started_at = datetime.now(_tz.utc)
        with get_meta_connection() as conn:
            last_check_raw = get_setting(conn, SETTING_YT_PLAYLIST_AUTO_LAST_CHECK)
        cutoff = None
        if last_check_raw:
            try:
                cutoff = datetime.fromisoformat(last_check_raw)
                if cutoff.tzinfo is None:
                    cutoff = cutoff.replace(tzinfo=_tz.utc)
            except ValueError, TypeError:
                cutoff = None
        if cutoff is None:
            # First run ever (or a corrupt watermark) — the original fixed
            # window, so this doesn't suddenly bulk-add a backlog of every
            # matching video ever ingested.
            cutoff = run_started_at - timedelta(minutes=15)

        with get_meta_connection() as conn:
            all_rules = get_highlight_keywords(conn)
            yt_rules = [r for r in all_rules if r.get("enabled") and r.get("type") == "youtube_playlist" and r.get("yt_playlist_id")]
            if not yt_rules:
                return
            folder_feed_map: dict[int, set[str]] = {}
            for r in yt_rules:
                for fid in rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or "")):
                    if fid not in folder_feed_map:
                        folder_feed_map[fid] = get_folder_feed_urls(conn, fid)

        token = get_youtube_oauth_token()
        if not token:
            LOGGER.warning("[yt-playlist-auto] %d rule(s) enabled but no YouTube token — reconnect needed", len(yt_rules))
            return

        # Feeds a held run still owes work join this pass's scan: the watermark is user-wide, each pass scans only its refreshed feeds.
        with get_meta_connection() as conn:
            owed_raw = get_setting(conn, _YT_PLAYLIST_AUTO_OWED_KEY)
        try:
            owed = {str(u) for u in json.loads(owed_raw)} if owed_raw else set()
        except ValueError, TypeError:
            owed = set()
        scan_feeds = set(refreshed_feed_urls) | owed

        incomplete: dict[str, set[str]] = {}
        if get_yt_quota_spent_today() >= youtube_quota_cap():
            # Quota already spent today: don't send a doomed call per entry; hold the work for a later pass.
            incomplete["quota"] = scan_feeds
        else:
            _apply_youtube_playlist_rules(scan_feeds, cutoff, yt_rules, folder_feed_map, token, incomplete=incomplete)

        # Advance the watermark to when THIS run started, not to "now" —
        # captured up front so a slow run can't itself open a gap. If the run left
        # work undone, hold it at the old cutoff (bounded by the max lookback) so
        # the next pass rescans; the dedup claims make the rescan cheap and free
        # of API calls for what was already added.
        new_mark = run_started_at
        if incomplete:
            new_mark = max(cutoff, run_started_at - _YT_PLAYLIST_AUTO_MAX_LOOKBACK)
            LOGGER.info("[yt-playlist-auto] run incomplete (%s); watermark held at %s", ", ".join(incomplete), new_mark.isoformat())
        owed_now = set().union(*incomplete.values()) if incomplete else set()
        with get_meta_connection() as conn:
            set_setting(conn, SETTING_YT_PLAYLIST_AUTO_LAST_CHECK, new_mark.isoformat())
            set_setting(conn, _YT_PLAYLIST_AUTO_OWED_KEY, json.dumps(sorted(owed_now)))
    except Exception:
        LOGGER.exception("[yt-playlist-auto] error in _run_youtube_playlist_rules_after_refresh")


def _run_tag_filter_rules_for_feed(feed_url: str) -> None:
    """Run only the enabled tag_filter rules covering *feed_url*. For feeds whose tags arrive after the refresh pass (page topics)."""
    with get_meta_connection() as conn:
        rules = [r for r in get_highlight_keywords(conn) if r.get("enabled") and r.get("type") == "tag_filter"]
        folder_ids: set[int] = set()
        for r in rules:
            folder_ids |= rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or ""))
        folder_feed_map = {fid: get_folder_feed_urls(conn, fid) for fid in folder_ids}
    now = datetime.now().isoformat()
    for rule in rules:
        scope, scope_id, keyword = str(rule.get("scope", "")), str(rule.get("scope_id") or ""), str(rule.get("keyword", ""))
        if not feed_in_rule_scope(scope, scope_id, feed_url, rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)):
            continue
        with get_meta_connection() as conn:
            result = _run_tag_filter(conn, "feed", feed_url, keyword)
            if "error" not in result and result.get("count", 0) > 0:
                _log_auto_run(conn, now, "tag_filter", scope, scope_id, keyword, result)


def _prefetch_durations_for_rule(feed_url: str, keyword: str) -> None:
    """Automation runs before the scheduler's duration pass, so a duration rule would see brand-new videos with no cached length until the
    next refresh. Fetch them first (a no-op for cached ids and non-YouTube feeds)."""
    if rule_duration.parse_duration_term(keyword):
        try:
            youtube_duration_service.fetch_and_store_durations_for_feed(feed_url)
        except Exception:
            LOGGER.exception("[automation] duration prefetch failed for %s", feed_url)  # never skip the other rules over it


def _run_mark_as_read_rules_for_feed(feed_url: str) -> None:
    """Run only the enabled mark_as_read rules covering *feed_url*, right after that feed stored new entries (the end-of-pass dispatch
    can be 20+ minutes later on a paced batch). Idempotent: it only touches unread entries, so the later pass finds nothing new."""
    with get_meta_connection() as conn:
        rules = [r for r in get_highlight_keywords(conn) if r.get("enabled") and r.get("type") == "mark_as_read"]
        if not rules:
            return
        folder_ids: set[int] = set()
        for r in rules:
            folder_ids |= rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or ""))
        folder_feed_map = {fid: get_folder_feed_urls(conn, fid) for fid in folder_ids}
    now = datetime.now().isoformat()
    for rule in rules:
        scope, scope_id, keyword = str(rule.get("scope", "")), str(rule.get("scope_id") or ""), str(rule.get("keyword", ""))
        if not feed_in_rule_scope(scope, scope_id, feed_url, rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)):
            continue
        _prefetch_durations_for_rule(feed_url, keyword)
        with get_meta_connection() as conn:
            result = _run_now_pattern(conn, "feed", feed_url, keyword, bool(rule.get("is_regex")), str(rule.get("search_in") or "title"))
            if "error" not in result and result.get("count", 0) > 0:
                _log_auto_run(conn, now, "mark_as_read", scope, scope_id, keyword, result)


def _run_automation_after_refresh(refreshed_feed_urls: set[str]) -> None:
    """Run the rules pass with its feeds marked as being delivered from, so a Change URL or Combine cannot move them mid-send."""
    with feed_refresh_service.delivering(refreshed_feed_urls) as feed_urls:
        _apply_after_refresh_rules(feed_urls)


def _apply_after_refresh_rules(refreshed_feed_urls: set[str]) -> None:
    """Run the after-refresh pass for refreshed feeds: hide-shorts, mark_as_read, dedup, tag-filter, then the email, webhook, Instapaper,
    save-article, Quire and YouTube playlist dispatchers (which run even when no mark-read/dedup/email/tag-filter rule exists)."""
    if not refreshed_feed_urls:
        return

    # GUID-churn suppression: auto-mark re-issued entries (same slug, new GUID) as read.
    try:
        suppressed_total = 0
        with get_reader() as reader:
            with get_meta_connection() as conn:
                for feed_url in refreshed_feed_urls:
                    suppressed_total += dedup._suppress_guid_churn(reader, conn, feed_url)
        if suppressed_total:
            _bump_unread_counts_generation()
            LOGGER.info("[guid-churn] suppressed %d re-issued entries", suppressed_total)
    except Exception:
        LOGGER.exception("[guid-churn] error during suppression")

    # Cross-feed identical-link dedup: catches syndication dupes (blog + planet, etc.)
    # that the web UI hides at render time but GReader clients see as separate items.
    try:
        with get_reader() as reader:
            with get_meta_connection() as conn:
                cross_suppressed = _cleanup_intra_feed_slug_dupes(reader, conn)
        if cross_suppressed:
            _bump_unread_counts_generation()
            LOGGER.info("[guid-churn] suppressed %d cross-feed duplicate entries", cross_suppressed)
    except Exception:
        LOGGER.exception("[guid-churn] error during cross-feed dedup")

    _apply_hide_shorts(refreshed_feed_urls)
    _apply_hide_paywalled(refreshed_feed_urls)
    _apply_auto_read_age(refreshed_feed_urls)
    _apply_hide_members_only(refreshed_feed_urls)
    try:
        # ── Read phase (no write lock held) ──────────────────────────────────
        with get_meta_connection() as conn:
            all_rules = get_highlight_keywords(conn)
            folder_ids_needed: set[int] = set()
            for r in all_rules:
                if r.get("enabled"):
                    folder_ids_needed |= rule_scope_folder_ids(str(r.get("scope", "")), str(r.get("scope_id") or ""))
            folder_feed_map: dict[int, set[str]] = {fid: get_folder_feed_urls(conn, fid) for fid in folder_ids_needed}

        enabled_rules = [
            r for r in all_rules if r.get("enabled") and r.get("type") in ("mark_as_read", "deduplicate", "email_article", "tag_filter")
        ]
        now = datetime.now().isoformat()
        ran_dedup_keys: set[tuple[str, str, str]] = set()

        # ── Run phase: each result gets its own short write transaction ───────
        for rule in enabled_rules:
            try:
                rule_type = str(rule.get("type", ""))
                scope = str(rule.get("scope", ""))
                scope_id = str(rule.get("scope_id") or "")
                keyword = str(rule.get("keyword", ""))
                is_regex = bool(rule.get("is_regex"))
                search_in = str(rule.get("search_in") or "title")

                if rule_type == "mark_as_read":
                    for feed_url in refreshed_feed_urls:
                        _folder_set = rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)
                        in_scope = feed_in_rule_scope(scope, scope_id, feed_url, _folder_set)

                        if not in_scope:
                            continue

                        _prefetch_durations_for_rule(feed_url, keyword)
                        with get_meta_connection() as conn:
                            result = _run_now_pattern(conn, "feed", feed_url, keyword, is_regex, search_in)
                            if "error" not in result and result.get("count", 0) > 0:
                                _log_auto_run(conn, now, rule_type, scope, scope_id, keyword, result)

                elif rule_type == "tag_filter":
                    for feed_url in refreshed_feed_urls:
                        _folder_set = rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)
                        if not feed_in_rule_scope(scope, scope_id, feed_url, _folder_set):
                            continue

                        with get_meta_connection() as conn:
                            result = _run_tag_filter(conn, "feed", feed_url, keyword)
                            if "error" not in result and result.get("count", 0) > 0:
                                _log_auto_run(conn, now, rule_type, scope, scope_id, keyword, result)

                elif rule_type == "deduplicate":
                    rule_key = (scope, scope_id, keyword)
                    if rule_key in ran_dedup_keys:
                        continue

                    if scope == "global":
                        in_scope = True
                    elif scope in ("folder", "folders"):
                        in_scope = bool(refreshed_feed_urls & (rule_scope_folder_feed_set(scope, scope_id, folder_feed_map) or set()))
                    elif scope == "feeds":
                        in_scope = bool(refreshed_feed_urls & set(parse_feeds_scope_id(scope_id)))
                    else:
                        in_scope = False  # dedup requires global / folder(s) / multi-feed scope

                    if not in_scope:
                        continue

                    ran_dedup_keys.add(rule_key)
                    match_method = keyword if keyword in _DEDUP_VALID_MATCH_METHODS else "slug"
                    window_hours = max(1, int(rule.get("dedup_window_hours") or 24))
                    exclude_scope_ids = str(rule.get("exclude_scope_ids") or "")
                    with get_meta_connection() as conn:
                        result = _run_now_dedup(
                            conn,
                            scope,
                            scope_id,
                            match_method,
                            window_hours,
                            exclude_scope_ids=exclude_scope_ids,
                            fuzzy_threshold=_dedup_fuzzy_threshold(rule.get("dedup_fuzzy_pct")),
                            min_title_words=_clamp_min_title_words(rule.get("dedup_min_title_words")),
                        )
                        if "error" not in result and result.get("count", 0) > 0:
                            _log_auto_run(conn, now, rule_type, scope, scope_id, keyword, result)
                elif rule_type == "email_article":
                    pass  # handled separately by _run_email_rules_after_refresh below
            except Exception:
                LOGGER.exception("[automation] error processing rule %s/%s/%s", rule_type, scope, keyword)

        # Email rules run after mark_as_read/dedup to avoid re-emailing articles
        # that were just auto-marked as read.
        _run_email_rules_after_refresh(refreshed_feed_urls)
        # Webhook rules likewise fire after mark_as_read/dedup.
        _run_webhook_rules_after_refresh(refreshed_feed_urls)
        _run_instapaper_rules_after_refresh(refreshed_feed_urls)
        _run_save_article_rules_after_refresh(refreshed_feed_urls)
        _run_quire_rules_after_refresh(refreshed_feed_urls)
        # YouTube auto-add-to-playlist rules (after mark_as_read so a "mark read after
        # add" doesn't fight an earlier rule).
        _run_youtube_playlist_rules_after_refresh(refreshed_feed_urls)
    except Exception:
        LOGGER.exception("[automation] error running automation rules after refresh")
