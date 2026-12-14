"""Editing a post's published date: POST /entries/set-date writes the corrected
date into reader's ``entries.published`` column (the list sort happens in SQL on
that column) plus a meta override row, and the refresh service re-pins the
override if a refresh re-ingests the feed's original garbage value."""

from __future__ import annotations

import sqlite3

import pytest
from _tenancy_helpers import configure_test_tenancy
from fastapi import FastAPI
from fastapi.testclient import TestClient

import main
import routes.entries
from services import tenancy

FEED = "https://example.test/feed"


@pytest.fixture
def configured(tmp_path):
    saved = tenancy._layout
    main.close_thread_db_pools()
    configure_test_tenancy(tmp_path)
    main.ensure_meta_schema()
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        reader.add_entry(
            {
                "feed_url": FEED,
                "id": "e1",
                "title": "epoch-dated post",
                "link": "https://example.test/e1",
            }
        )
    try:
        yield
    finally:
        main.close_thread_db_pools()
        tenancy._layout = saved


def _client() -> TestClient:
    app = FastAPI()
    app.post("/entries/set-date")(routes.entries.set_entry_date_route)
    return TestClient(app)


def _reader_published() -> str | None:
    with main.get_reader() as reader:
        row = reader._storage.get_db().execute("SELECT published FROM entries WHERE feed = ? AND id = 'e1'", (FEED,)).fetchone()
    return row[0] if row else None


def _expected_utc(date_only: str) -> str:
    """What a date-only input must be stored as: that LOCAL midnight, in UTC.

    Derived rather than hardcoded, because the offset depends on the runner's
    zone (and on DST for the date in question) — a literal "2023-04-05 00:00:00"
    only passed while the code wrongly treated the input as UTC.
    """
    from datetime import datetime, timezone

    return datetime.fromisoformat(date_only).astimezone().astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def test_set_date_updates_reader_and_records_override(configured):
    with _client() as c:
        r = c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": "2023-04-05"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert _reader_published() == _expected_utc("2023-04-05") + main.MANUAL_DATE_MARK
    with main.get_meta_connection() as conn:
        row = conn.execute("SELECT published FROM entry_date_overrides WHERE feed_url = ? AND entry_id = 'e1'", (FEED,)).fetchone()
    assert row and row[0] == _expected_utc("2023-04-05")


def test_set_date_rejects_garbage_and_unknown(configured):
    with _client() as c:
        assert c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": "not-a-date"}).status_code == 400
        assert c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "nope", "published": "2023-04-05"}).status_code == 404


def test_empty_date_clears_override(configured):
    with _client() as c:
        c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": "2023-04-05"})
        r = c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": ""})
    assert r.json().get("cleared") is True
    with main.get_meta_connection() as conn:
        assert conn.execute("SELECT 1 FROM entry_date_overrides").fetchone() is None


def test_refresh_repins_reverted_date(configured):
    with _client() as c:
        c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": "2023-04-05"})
    # Simulate a refresh re-ingesting the feed's original garbage date.
    with main.get_reader() as reader:
        db = reader._storage.get_db()
        db.execute("UPDATE entries SET published = '1970-01-01 00:00:00' WHERE feed = ? AND id = 'e1'", (FEED,))
        db.commit()

    applied = main.feed_refresh_service.reapply_entry_date_overrides([FEED])

    assert applied == 1
    assert _reader_published() == _expected_utc("2023-04-05") + main.MANUAL_DATE_MARK
    # Idempotent: nothing to re-pin when the value already matches.
    assert main.feed_refresh_service.reapply_entry_date_overrides([FEED]) == 0


def test_a_date_only_input_is_local_midnight_not_utc(configured):
    """ "2023-07-06" from the date picker means midnight where the user is.

    It used to be written straight into reader's naive-UTC column, so it came
    back through format_datetime_for_ui's astimezone() as "Jul 5, 2023 5pm" — the
    day before the one that was typed. Reported after setting a date to 7/6/23 in
    a UTC-7 zone.
    """
    from datetime import datetime, timezone

    routes.entries.set_entry_date_route(feed_url=FEED, entry_id="e1", published="2023-07-06")

    with main.get_meta_connection() as conn:
        stored = conn.execute(
            "SELECT published FROM entry_date_overrides WHERE feed_url = ? AND entry_id = ?",
            (FEED, "e1"),
        ).fetchone()[0]

    # Stored as UTC, so it round-trips back to the local date that was typed.
    as_utc = datetime.fromisoformat(str(stored)).replace(tzinfo=timezone.utc)
    local = as_utc.astimezone()
    assert (local.year, local.month, local.day) == (2023, 7, 6)
    assert (local.hour, local.minute) == (0, 0)


def test_an_explicit_offset_is_respected(configured):
    """A caller that states its zone must not be re-interpreted as local."""
    routes.entries.set_entry_date_route(feed_url=FEED, entry_id="e1", published="2023-07-06T00:00:00+00:00")

    with main.get_meta_connection() as conn:
        stored = str(
            conn.execute(
                "SELECT published FROM entry_date_overrides WHERE feed_url = ? AND entry_id = ?",
                (FEED, "e1"),
            ).fetchone()[0]
        )

    assert stored == "2023-07-06 00:00:00"


# --- publish date learned from a re-fetch ---------------------------------
def test_refetch_learns_a_date_only_when_we_have_none(configured):
    """A re-fetch is a free chance to learn a date for the ~1,278 entries still at
    the Unix epoch, whose importer had none to give.

    Deliberately narrow: re-fetch used to MOVE `published` and destroyed 105 real
    dates before that was caught, so this never overwrites a date the entry already
    has.
    """
    page = '<meta property="article:published_time" content="2019-01-22T10:00:00+00:00"/>'

    with main.get_reader() as reader:
        db = reader._storage.get_db()
        db.execute("UPDATE entries SET published = '1970-01-01 00:00:00' WHERE feed = ? AND id = 'e1'", (FEED,))
        db.commit()

    assert main._apply_mined_publish_date(FEED, "e1", page) == "2019-01-22 10:00:00"
    assert _reader_published() == "2019-01-22 10:00:00"

    # A second re-fetch must not move the date it just learned.
    later = '<meta property="article:published_time" content="2024-05-05T00:00:00+00:00"/>'
    assert main._apply_mined_publish_date(FEED, "e1", later) is None
    assert _reader_published() == "2019-01-22 10:00:00"


def test_refetch_never_overrides_a_pinned_date(configured):
    """An explicit correction outranks anything inferred from a page."""
    routes.entries.set_entry_date_route(feed_url=FEED, entry_id="e1", published="2023-04-05")
    pinned = _reader_published()
    with main.get_reader() as reader:
        db = reader._storage.get_db()
        db.execute("UPDATE entries SET published = '1970-01-01 00:00:00' WHERE feed = ? AND id = 'e1'", (FEED,))
        db.commit()

    page = '<meta property="article:published_time" content="2019-01-22T10:00:00+00:00"/>'
    assert main._apply_mined_publish_date(FEED, "e1", page) is None
    assert pinned  # the override row is what protects it


def test_mined_dates_are_range_checked():
    """A 1900 value is a template placeholder and a future date is a clock
    problem, not a publication."""
    assert main.mine_publish_date('<meta name="date" content="1900-01-01">') is None
    assert main.mine_publish_date('<meta name="date" content="2099-01-01">') is None
    assert main.mine_publish_date("<p>nothing here</p>") is None
    mined = main.mine_publish_date('<time datetime="2020-03-04T05:06:07Z">x</time>')
    assert mined is not None
    assert mined.year == 2020


# --- orphan saves: the feed is gone, the entry lives only in the archive -----


ORPHAN_FEED = "https://feeds.feedburner.com/Gone"
ORPHAN_ID = "http://feedproxy.google.com/~r/Gone/~3/abc123/"


@pytest.fixture
def orphan(configured):
    """A saved entry whose feed was unsubscribed: present in the archive, absent
    from reader. Saved still lists it, so its date must still be editable."""
    main.ensure_starred_archive_schema()
    with main.get_starred_archive_connection() as arch:
        arch.execute(
            "INSERT INTO archived_entry (feed_url, entry_id, status, starred_at, title, link) VALUES (?, ?, 'complete', 0, ?, ?)",
            (ORPHAN_FEED, ORPHAN_ID, "orphaned save", "https://gone.test/post"),
        )
    yield


def test_orphan_save_can_be_dated(orphan):
    """Reported as "Entry not found." — the route gated on reader, and an orphan
    is by definition not in reader."""
    resp = _client().post(
        "/entries/set-date",
        data={
            "feed_url": ORPHAN_FEED,
            "entry_id": ORPHAN_ID,
            "published": "2019-03-14",
        },
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True

    with main.get_starred_archive_connection() as arch:
        stored = arch.execute(
            "SELECT published_at FROM archived_entry WHERE feed_url = ? AND entry_id = ?",
            (ORPHAN_FEED, ORPHAN_ID),
        ).fetchone()[0]
    assert stored is not None
    from datetime import datetime, timezone

    assert datetime.fromtimestamp(stored, tz=timezone.utc).date().isoformat() == "2019-03-14"


def test_orphan_date_is_also_recorded_as_an_override(orphan):
    """So the two agree if the feed is ever re-subscribed and the entry returns
    to reader."""
    _client().post(
        "/entries/set-date",
        data={
            "feed_url": ORPHAN_FEED,
            "entry_id": ORPHAN_ID,
            "published": "2019-03-14",
        },
    )

    with main.get_meta_connection() as conn:
        row = conn.execute(
            "SELECT published FROM entry_date_overrides WHERE feed_url = ? AND entry_id = ?",
            (ORPHAN_FEED, ORPHAN_ID),
        ).fetchone()
    assert row is not None and row[0].startswith("2019-03-14")


def test_orphan_date_can_be_cleared(orphan):
    client = _client()
    client.post(
        "/entries/set-date",
        data={
            "feed_url": ORPHAN_FEED,
            "entry_id": ORPHAN_ID,
            "published": "2019-03-14",
        },
    )

    resp = client.post(
        "/entries/set-date",
        data={
            "feed_url": ORPHAN_FEED,
            "entry_id": ORPHAN_ID,
            "published": "",
        },
    )

    assert resp.status_code == 200
    with main.get_starred_archive_connection() as arch:
        assert (
            arch.execute(
                "SELECT published_at FROM archived_entry WHERE feed_url = ? AND entry_id = ?",
                (ORPHAN_FEED, ORPHAN_ID),
            ).fetchone()[0]
            is None
        )


def test_entry_in_neither_store_still_404s(orphan):
    """The orphan fallback must not turn a genuine miss into a success."""
    resp = _client().post(
        "/entries/set-date",
        data={
            "feed_url": ORPHAN_FEED,
            "entry_id": "no-such-entry",
            "published": "2019-03-14",
        },
    )
    assert resp.status_code == 404


# --- the sentinel gate, and the non-metadata sources ------------------------


def _set_stored_published(value: str) -> None:
    with main.get_reader() as reader:
        db = reader._storage.get_db()
        db.execute("UPDATE entries SET published = ? WHERE feed = ? AND id = 'e1'", (value, FEED))
        db.commit()


def test_year_0001_counts_as_no_date(configured):
    """The gate used to test only for the "1970-01-01" prefix, which silently
    excluded the 129 entries whose importer wrote year 0001 instead — the same
    class of value in a different spelling."""
    _set_stored_published("0001-01-01 00:00:00")
    page = '<meta property="article:published_time" content="2019-01-22T10:00:00+00:00"/>'

    assert main._apply_mined_publish_date(FEED, "e1", page) == "2019-01-22 10:00:00"


def test_a_real_date_is_still_never_overwritten(configured):
    """The guard that matters: re-fetch once MOVED published and destroyed 105
    real dates."""
    _set_stored_published("2015-06-07 00:00:00")
    page = '<meta property="article:published_time" content="2019-01-22T10:00:00+00:00"/>'

    assert main._apply_mined_publish_date(FEED, "e1", page) is None
    assert _reader_published() == "2015-06-07 00:00:00"


def test_a_date_only_printed_for_humans_is_used(configured):
    """hanselman.com ships this and nothing machine-readable, so mining metadata
    correctly found nothing — on a page visibly showing its date."""
    _set_stored_published("1970-01-01 00:00:00")
    page = '<section><span class="blogMetaDate">February 03, 2026</span></section>'

    assert main._apply_mined_publish_date(FEED, "e1", page) == "2026-02-03 00:00:00"


def test_the_site_index_dates_an_article_with_no_date_on_it(configured, monkeypatch):
    """what-if articles carry no date in any form; the site's archive index has
    every one. Note the page HTML here is empty — that is the case."""
    from datetime import datetime, timezone

    from services import publish_date as pd

    monkeypatch.setattr(pd, "_whatif_index", {"157": datetime(2018, 5, 21, tzinfo=timezone.utc)})

    with main.get_reader() as reader:
        reader.add_entry(
            {
                "feed_url": FEED,
                "id": "https://what-if.xkcd.com/157/",
                "title": "Earth-Moon Fire Pole",
                "link": "https://what-if.xkcd.com/157/",
            }
        )
        db = reader._storage.get_db()
        db.execute(
            "UPDATE entries SET published = '1970-01-01 00:00:00' WHERE feed = ? AND id = ?", (FEED, "https://what-if.xkcd.com/157/")
        )
        db.commit()

    got = main._apply_mined_publish_date(FEED, "https://what-if.xkcd.com/157/", "<html></html>")
    assert got == "2018-05-21 00:00:00"


def test_metadata_still_wins_over_the_weaker_sources(configured):
    _set_stored_published("1970-01-01 00:00:00")
    page = (
        '<meta property="article:published_time" content="2019-01-22T10:00:00+00:00"/><span class="blogMetaDate">February 03, 2026</span>'
    )

    assert main._apply_mined_publish_date(FEED, "e1", page) == "2019-01-22 10:00:00"


def _stored_entry():
    with main.get_reader() as reader:
        return reader.get_entry((FEED, "e1"))


def _shown_year() -> int:
    shown = main.entry_publication_date(_stored_entry())
    assert shown is not None
    return shown.year


def _sorted_value() -> str:
    with main.get_reader() as reader:
        db = reader._storage.get_db()
        return db.execute(f"SELECT {main._ENTRY_SORT_SQL} FROM entries WHERE feed = ? AND id = 'e1'", (FEED,)).fetchone()[0]


def test_a_manual_date_after_receipt_is_not_clamped(configured):
    with _client() as c:
        c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": "2099-04-05"})
    assert _shown_year() == 2099
    assert _sorted_value() == _expected_utc("2099-04-05") + main.MANUAL_DATE_MARK


def test_refresh_repins_an_older_unmarked_manual_override(configured):
    """Overrides stored before manual dates were marked must stop being clamped at the next refresh."""
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO entry_date_overrides (feed_url, entry_id, published) VALUES (?, 'e1', '2099-04-05 00:00:00')", (FEED,))
    main.feed_refresh_service.reapply_entry_date_overrides([FEED])
    assert _shown_year() == 2099


def test_clearing_a_manual_date_restores_the_clamp(configured):
    with _client() as c:
        c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": "2099-04-05"})
        c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": ""})
    assert _shown_year() != 2099


def test_a_manual_date_before_the_sentinel_cutoff_is_kept(configured):
    with _client() as c:
        c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": "1985-04-05"})
    assert _shown_year() == 1985
    assert _sorted_value() == _expected_utc("1985-04-05") + main.MANUAL_DATE_MARK


def test_a_failed_clear_keeps_the_override(configured):
    """The row is what repairs the stored date, so it must outlive a reader write that fails."""
    with _client() as c:
        c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": "2099-04-05"})
        with main.get_reader() as reader:
            db = reader._storage.get_db()
            db.execute("CREATE TRIGGER refuse_update BEFORE UPDATE ON entries BEGIN SELECT RAISE(FAIL, 'refused'); END")
            db.commit()
        with pytest.raises(sqlite3.DatabaseError):
            c.post("/entries/set-date", data={"feed_url": FEED, "entry_id": "e1", "published": ""})
    with main.get_meta_connection() as conn:
        assert conn.execute("SELECT 1 FROM entry_date_overrides").fetchone() is not None
