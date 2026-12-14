"""Entry date resolution shared by the web app and the Fever/GReader/Miniflux surfaces.

Lived in main.py until the compat services needed it too (they cannot import main). main re-exports every name here.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

# A stored date at or before this is a MISSING date that arrived as a sentinel,
# not a publication date. Two clusters exist in a real library — the Unix epoch
# (an importer's "0") and year 0001 (a parser's zero-value) — 312 entries across
# 31 feeds when measured 2026-08-04, with nothing at all between year 1 and 1995.
# The cutoff matches the `_MIN_YEAR = 1990` convention the recovery scripts in
# scripts/ already use.
#
# This matters far more than it looks: every date fallback in this file is an
# `or` chain, and a sentinel is *truthy*. A NULL falls through to the next
# source; epoch-0 stops the chain dead and wins. That is why an entry whose URL
# carries its own date still displayed nothing.
_SENTINEL_DATE_BEFORE = datetime(1990, 1, 1, tzinfo=timezone.utc)


def real_published_date(value: datetime | None) -> datetime | None:
    """*value* if it is a plausible publication date, else None.

    Normalizes the missing-date sentinels to the None they should have been, so
    callers can keep writing plain `or` chains.
    """
    if value is None:
        return None
    try:
        # reader stores naive UTC; an aware value may arrive from an override.
        ref = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return None if ref < _SENTINEL_DATE_BEFORE and value.microsecond != 1 else value
    except AttributeError, TypeError, ValueError, OverflowError:
        return None


# SQL mirror of entry_publication_date's FEED-supplied sources, for the list
# fast paths that order thousands of entries without hydrating them.
#
# `updated` is the load-bearing term and was missing. A feed may ship <updated>
# and no <published> — 2,696 entries across 84 feeds here — and
# entry_publication_date reads both, so the SQL ordering disagreed with the
# ordering everything else uses. The prefetch takes the oldest (or newest) N
# rows by ITS key, so a disagreement does not merely misplace an entry, it
# DROPS it: one art feed's entry is dated 2026-07-21 by
# <updated> and 2026-08-12 by first_updated, so it fell outside a window
# spanning 2026-07-20 to 2026-08-01 and vanished from All Feeds while showing
# correctly in its folder (which has few enough feeds to use reader's own
# per-feed query, and reader reads <updated>).
#
# The URL/title inference tiers of entry_publication_date are deliberately not
# reproduced here: they cannot be expressed in SQL, and they only ever apply to
# entries this expression already treats as undated.


# A feed date this far past the received time is a publisher clock/timezone quirk (e.g. "today" always stamped at a fixed future hour),
# not a publication. Relative to `added`, not now, so an entry's date never changes as time passes.
_FUTURE_DATE_SLACK = timedelta(hours=1)


# A hand-set date is written to reader's `published` column with this fraction, so the SQL sort and the Python clamp can both tell it from a
# feed's date without reading the meta DB's override table. It is never clamped to the received time or dropped as a sentinel.
MANUAL_DATE_MARK = ".000001"


def _entry_sort_sql(prefix: str = "") -> str:
    """SQL mirror of entry_publication_date's feed tiers, including `real_published_date` (a sentinel counts as missing) and
    `_clamp_to_received` (a `published` more than the slack past `first_updated` sorts as `first_updated`). Only `published` is
    clamped: `updated` legitimately advances after first fetch."""
    p, u, f = f"{prefix}published", f"{prefix}updated", f"{prefix}first_updated"
    cutoff = f"'{_SENTINEL_DATE_BEFORE:%Y-%m-%d}'"
    # 'subsec' keeps milliseconds: without it the fraction is dropped and a value just inside the slack is clamped. strftime('%f')
    # does the same about 2.5x slower, which shows on a full-library sort.
    latest = f"datetime({f}, '+{int(_FUTURE_DATE_SLACK.total_seconds())} seconds', 'subsec')"
    return (
        f"CASE WHEN {p} > {latest} AND {p} NOT LIKE '%{MANUAL_DATE_MARK}' THEN {f} "
        f"ELSE coalesce(CASE WHEN {p} >= {cutoff} OR {p} LIKE '%{MANUAL_DATE_MARK}' THEN {p} END, "
        f"CASE WHEN {u} >= {cutoff} THEN {u} END, {f}) END"
    )


_ENTRY_SORT_SQL = _entry_sort_sql()


def _clamp_to_received(value: datetime | None, entry) -> datetime | None:
    """*value*, or the entry's received time when *value* is more than the slack ahead of it."""
    added = getattr(entry, "added", None)
    if value is None or added is None or value.microsecond == 1:
        return value
    try:
        v = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        a = added if added.tzinfo is not None else added.replace(tzinfo=timezone.utc)
        return added if v > a + _FUTURE_DATE_SLACK else value
    except AttributeError, TypeError, ValueError, OverflowError:
        return value


def entry_publication_date(entry) -> datetime | None:
    """When the entry was actually published, or None when nothing says.

    Ordered by how much the source can be trusted: the feed's own dates first,
    then a date the permalink states outright, then a month-precision permalink,
    then one parsed out of the title. Deliberately does NOT fall back to the
    received date — "when Lectio first saw it" is not a publication date, and a
    caller that wants that fallback should say so via `entry_effective_date`.
    Keeping them apart is what lets the UI show "no date" honestly.

    `entry.link` and `entry.id` can differ and the date may live in either.
    """
    return (
        _clamp_to_received(real_published_date(getattr(entry, "published", None)), entry)
        or real_published_date(getattr(entry, "updated", None))
        or url_inferred_pubdate(getattr(entry, "link", None))
        or url_inferred_pubdate(getattr(entry, "id", None))
        or url_inferred_pubmonth(getattr(entry, "link", None))
        or url_inferred_pubmonth(getattr(entry, "id", None))
        or title_inferred_pubdate(getattr(entry, "title", None))
    )


def entry_effective_date(entry) -> datetime | None:
    """The date the UI treats as an entry's timestamp: publication date (see
    `entry_publication_date`), falling back to the received (`added`) date for
    entries nothing can date.

    Single source of truth so the list render, unread counts, and the bulk
    age actions (mark-older/newer-than) all agree — a mismatch here made
    mark-older skip entries the UI had optimistically marked, so they flashed
    read then reverted.
    """
    return entry_publication_date(entry) or getattr(entry, "added", None)


# Many feeds (web comics in particular) omit <pubDate> but encode the date in
# the entry URL path. Sort breaks badly without it — every undated entry maps
# to -inf and clusters at one end. This regex catches the common /YYYY/MM/DD/
# pattern; we use it only as a sort fallback so display still shows what the
# feed actually said (or '—').
# Both common dated-permalink shapes: /2019/07/06/slug (WordPress) and
# /2025-11-22/slug (Jekyll/Hugo and hand-rolled blogs — brendangregg.com uses
# it). Only the first separator has to be a slash; the rest may be either, so
# one pattern covers both without a second regex to keep in sync.
_URL_PUBDATE_RE = re.compile(r"/(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:/|$|\?|\.)")

# WordPress's other common permalink shape: /YYYY/MM/slug, no day. blog.guitar-pro.com
# uses it for all 67 of its undated entries. Month precision beats no date at all —
# these otherwise sit at the Unix epoch and sort to one end — and the month itself is
# trustworthy, since a WordPress permalink is generated from the publish date.
#
# Deliberately NOT filled in from the page: that site publishes `dateModified` and
# nothing else ("Last update: oct. 21, 2024" on a post whose URL says 2021/04), so
# reading a date off the page would be wrong by three and a half years. A real
# month beats a precise-looking lie.
_URL_PUBMONTH_RE = re.compile(r"/(\d{4})/(\d{1,2})/(?:$|[^0-9])")

_MONTHNAMES = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)

# datagenetics.com's permalink shape: /blog/march112020/, /blog/august42012/ —
# month name + a number + year, run together with no separator. That number is
# NOT the day: the blog's own archive index (blog.html) lists posts within a
# "March 2020" section in descending-number order, and march112020 sits well
# after the feed's own <pubDate> for march102020 (2020-03-27) — it's a per-month
# post sequence, not a day-of-month. datagenetics ships no <pubDate> at all for
# ~35 older posts and no date anywhere on the article page either.
#
# The number is still used as the returned day (clamped to <=28, so it is
# always a valid date) rather than always the 1st: real same-month pubDates
# climb monotonically with it (march1..march10 above run March 4 -> March 27),
# so a higher number reliably sorts later within the month even though it is
# not the true day. A distinct, wrong-but-ordered day beats every post in a
# month colliding on the 1st.
_URL_MONTHNAME_YEAR_RE = re.compile(r"/(" + "|".join(_MONTHNAMES) + r")(\d{1,2})((?:19|20)\d{2})/", re.I)


def url_inferred_pubdate(link: str | None) -> datetime | None:
    if not link:
        return None
    match = _URL_PUBDATE_RE.search(link)
    if not match:
        return None
    try:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    except ValueError:
        return None
    if not (2000 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError, OverflowError:
        return None


def url_inferred_pubmonth(link: str | None) -> datetime | None:
    """The /YYYY/MM/ or month-name+year permalink shape, resolved to that month.

    Month precision — the day is not a claim, only an ordering hint where one is
    available. See ``_URL_PUBMONTH_RE`` and ``_URL_MONTHNAME_YEAR_RE`` for why
    this is still the best signal those posts have, and for why the month-name
    shape's day comes from its counter rather than always being the 1st.
    """
    if not link:
        return None
    day = 1
    match = _URL_PUBMONTH_RE.search(link)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
    else:
        match = _URL_MONTHNAME_YEAR_RE.search(link)
        if not match:
            return None
        month = _MONTHNAMES.index(match.group(1).lower()) + 1
        # Clamped to 1..28: the regex's \d{1,2} accepts 0 (e.g. "march02020"
        # backtracks to sequence "0"), and datetime() raises on day=0 rather
        # than being a plausibility check this function can catch below.
        day = max(1, min(int(match.group(2)), 28))
        year = int(match.group(3))
    if not (2000 <= year <= 2099 and 1 <= month <= 12):
        return None
    return datetime(year, month, day, tzinfo=timezone.utc)


# Some feeds prefix entry titles with the date ("2024-01-15: …", "2024/01/15
# …"). Same idea as URL-based inference — useful as a sort fallback. ISO-ish
# only; ambiguous mm/dd/yyyy vs dd/mm/yyyy patterns intentionally ignored.
_TITLE_PUBDATE_RE = re.compile(r"^\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b")


def title_inferred_pubdate(title: str | None) -> datetime | None:
    if not title:
        return None
    match = _TITLE_PUBDATE_RE.match(title)
    if not match:
        return None
    try:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    except ValueError:
        return None
    if not (2000 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError, OverflowError:
        return None
