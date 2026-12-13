"""Per-folder retention ("delete read posts N days after read", nightly) and
the Purge utility (delete posts older than a date from selected folders).
Both run through _prune_entries: any post carrying a keep signal — starred
(TODO), manually tagged (filed), or archived (done) — and the Saved Articles feed
are never deleted; deletes are tombstoned."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from _tenancy_helpers import configure_test_tenancy
from fastapi import FastAPI
from fastapi.testclient import TestClient

import main
import routes.entries
from services import saved_articles as saved_articles_service
from services import tenancy

FEED = "https://example.test/feed"


@pytest.fixture
def configured(tmp_path):
    saved = tenancy._layout
    main.close_thread_db_pools()
    configure_test_tenancy(tmp_path)
    main.ensure_meta_schema()
    try:
        yield
    finally:
        main.close_thread_db_pools()
        tenancy._layout = saved


def _seed(reader, *, entry_id: str, published: datetime, read: bool = False, read_at: datetime | None = None) -> None:
    reader.add_entry(
        {"feed_url": FEED, "id": entry_id, "link": f"https://example.test/{entry_id}", "title": f"Post {entry_id}", "published": published}
    )
    if read:
        reader.mark_entry_as_read((FEED, entry_id))
    if read_at is not None:
        with main.get_meta_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO entry_read_state (feed_url, entry_id, read_at) VALUES (?,?,?)",
                (FEED, entry_id, read_at.isoformat()),
            )


def _exists(reader, entry_id: str) -> bool:
    return reader.get_entry((FEED, entry_id), None) is not None


OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)
LONG_AGO = datetime.now() - timedelta(days=30)
YESTERDAY = datetime.now() - timedelta(days=1)


def test_retention_deletes_only_old_read_unprotected(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="old-read", published=OLD, read=True, read_at=LONG_AGO)
        _seed(reader, entry_id="fresh-read", published=OLD, read=True, read_at=YESTERDAY)
        _seed(reader, entry_id="unread", published=OLD)
        _seed(reader, entry_id="starred", published=OLD, read=True, read_at=LONG_AGO)
        _seed(reader, entry_id="tagged", published=OLD, read=True, read_at=LONG_AGO)
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO saved_entries (feed_url, entry_id) VALUES (?, 'starred')", (FEED,))
    main.set_manual_tags_for_entry(FEED, "tagged", "keep")

    deleted = main._prune_entries([FEED], read_cutoff=datetime.now() - timedelta(days=7))
    assert deleted == 1
    with main.get_reader() as reader:
        assert not _exists(reader, "old-read")
        for kept in ("fresh-read", "unread", "starred", "tagged"):
            assert _exists(reader, kept), kept
    with main.get_meta_connection() as conn:
        assert conn.execute("SELECT 1 FROM deleted_entries WHERE feed_url = ? AND entry_id = 'old-read'", (FEED,)).fetchone()
        assert not conn.execute("SELECT 1 FROM entry_read_state WHERE feed_url = ? AND entry_id = 'old-read'", (FEED,)).fetchone()


def test_retention_protects_archived_posts(configured):
    """Archive is the third keep signal, and the easiest to leave out.

    Archiving *removes* the star and marks the item read — which is exactly the
    shape retention deletes. Without an explicit exemption, "Archive keeps its
    contents" would mean "contents deleted N days later", silently and nightly.
    """
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="archived", published=OLD, read=True, read_at=LONG_AGO)
    main.set_entry_archived(FEED, "archived", True)  # note: no star, no tag

    assert main._prune_entries([FEED], read_cutoff=datetime.now() - timedelta(days=7)) == 0
    with main.get_reader() as reader:
        assert _exists(reader, "archived")


def test_retention_falls_back_to_reader_read_modified(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        # Read via reader only (no meta read_at row) — read_modified is "now",
        # so a 0-day-ish cutoff in the future catches it, a past cutoff doesn't.
        _seed(reader, entry_id="reader-read", published=OLD, read=True)
    assert main._prune_entries([FEED], read_cutoff=datetime.now() - timedelta(days=7)) == 0
    assert main._prune_entries([FEED], read_cutoff=datetime.now() + timedelta(days=1)) == 1


def test_retention_never_touches_saved_articles_feed(configured):
    saved_feed = saved_articles_service.SAVED_FEED_URL
    with main.get_reader() as reader:
        saved_articles_service.ensure_saved_feed(reader)
        reader.add_entry({"feed_url": saved_feed, "id": "https://x.test/a", "link": "https://x.test/a", "title": "A", "published": OLD})
        reader.mark_entry_as_read((saved_feed, "https://x.test/a"))
    assert main._prune_entries([saved_feed], read_cutoff=datetime.now() + timedelta(days=1)) == 0


def test_nightly_maintenance_applies_folder_retention(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="old-read", published=OLD, read=True, read_at=LONG_AGO)
        _seed(reader, entry_id="unread", published=OLD)
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO folders (name, retention_days) VALUES ('Deals', 7)")
        fid = conn.execute("SELECT id FROM folders WHERE name = 'Deals'").fetchone()[0]
        conn.execute("INSERT INTO folder_feeds (folder_id, feed_url) VALUES (?, ?)", (fid, FEED))
    main._daily_maintenance_for_user()
    with main.get_reader() as reader:
        assert not _exists(reader, "old-read")
        assert _exists(reader, "unread")


def test_tombstone_sweep_drops_only_old_out_of_window_tombstones(configured):
    old_ts = (datetime.now() - timedelta(days=120)).isoformat()
    fresh_ts = datetime.now().isoformat()
    with main.get_meta_connection() as conn:
        for eid, ts in (("old-gone", old_ts), ("old-in-window", old_ts), ("fresh", fresh_ts)):
            conn.execute("INSERT INTO deleted_entries (feed_url, entry_id, created_at) VALUES (?, ?, ?)", (FEED, eid, ts))
        # The feed's last parse still carries 'old-in-window' — a quiet channel
        # serving the same posts for years. Its tombstone must survive any age.
        conn.execute("INSERT INTO feed_seen_window (feed_url, entry_id) VALUES (?, 'old-in-window')", (FEED,))
        conn.execute("INSERT INTO feed_seen_window (feed_url, entry_id) VALUES (?, 'current-post')", (FEED,))
    main._daily_maintenance_for_user()
    with main.get_meta_connection() as conn:
        remaining = {r[0] for r in conn.execute("SELECT entry_id FROM deleted_entries WHERE feed_url = ?", (FEED,))}
    assert remaining == {"fresh", "old-in-window"}  # only aged + out-of-window swept


def test_tombstone_sweep_keeps_everything_for_unknown_windows(configured):
    """A feed with no recorded window (never parsed since the upgrade, or a
    quiet 304-forever feed) keeps ALL its tombstones regardless of age."""
    old_ts = (datetime.now() - timedelta(days=400)).isoformat()
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO deleted_entries (feed_url, entry_id, created_at) VALUES (?, 'ancient', ?)", (FEED, old_ts))
    main._daily_maintenance_for_user()
    with main.get_meta_connection() as conn:
        assert conn.execute("SELECT 1 FROM deleted_entries WHERE entry_id = 'ancient'").fetchone()


def test_parser_records_feed_window(configured):
    """The sanitizing parser reports each parse's entry ids through the window
    sink, replacing the previous recording wholesale."""
    main._store_feed_window(FEED, ["e1", "e2"])
    main._store_feed_window(FEED, ["e2", "e3"])
    with main.get_meta_connection() as conn:
        rows = {r[0] for r in conn.execute("SELECT entry_id FROM feed_seen_window WHERE feed_url = ?", (FEED,))}
    assert rows == {"e2", "e3"}


def test_tombstone_sweep_default_and_disable(configured, monkeypatch):
    assert main.get_tombstone_sweep_days() == 90
    monkeypatch.setattr(main, "get_tombstone_sweep_days", lambda: 0)
    old_ts = (datetime.now() - timedelta(days=400)).isoformat()
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO deleted_entries (feed_url, entry_id, created_at) VALUES (?, 'ancient', ?)", (FEED, old_ts))
    main._daily_maintenance_for_user()
    with main.get_meta_connection() as conn:
        assert conn.execute("SELECT 1 FROM deleted_entries WHERE entry_id = 'ancient'").fetchone()


def test_prune_writes_timestamped_tombstones(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="old-read", published=OLD, read=True, read_at=LONG_AGO)
    main._prune_entries([FEED], read_cutoff=datetime.now() - timedelta(days=7))
    with main.get_meta_connection() as conn:
        row = conn.execute("SELECT created_at FROM deleted_entries WHERE feed_url = ? AND entry_id = 'old-read'", (FEED,)).fetchone()
    assert row is not None and row[0]


def _purge_client() -> TestClient:
    app = FastAPI()
    app.post("/entries/purge")(routes.entries.purge_old_entries)
    return TestClient(app)


def test_purge_route_dry_run_and_delete(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="ancient-read", published=OLD, read=True)
        _seed(reader, entry_id="ancient-unread", published=OLD)
        _seed(reader, entry_id="recent-read", published=datetime.now(timezone.utc), read=True)
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO folders (name) VALUES ('Deals')")
        fid = conn.execute("SELECT id FROM folders WHERE name = 'Deals'").fetchone()[0]
        conn.execute("INSERT INTO folder_feeds (folder_id, feed_url) VALUES (?, ?)", (fid, FEED))

    with _purge_client() as c:
        r = c.post("/entries/purge", json={"folder_ids": [fid], "before": "2026-06-01", "dry_run": True})
        assert r.json() == {"ok": True, "count": 1, "dry_run": True}  # read only by default
        r = c.post("/entries/purge", json={"folder_ids": [fid], "before": "2026-06-01", "include_unread": True, "dry_run": True})
        assert r.json()["count"] == 2
        r = c.post("/entries/purge", json={"folder_ids": [fid], "before": "2026-06-01", "include_unread": True})
        assert r.json() == {"ok": True, "count": 2, "dry_run": False}
    with main.get_reader() as reader:
        assert not _exists(reader, "ancient-read")
        assert not _exists(reader, "ancient-unread")
        assert _exists(reader, "recent-read")
    # Folder Properties surfaces the tombstoned count next to the live total.
    props = main.get_folder_properties(fid)
    assert props["deleted_articles"] == 2
    assert props["total_articles"] == 1


def test_purge_route_rejects_bad_input(configured):
    with _purge_client() as c:
        assert c.post("/entries/purge", json={"folder_ids": [], "before": "2026-06-01"}).status_code == 400
        assert c.post("/entries/purge", json={"folder_ids": [1], "before": "not-a-date"}).status_code == 400


def _backdate_received(entry_id: str, first_updated: str) -> None:
    with main.get_reader() as reader:
        db = reader._storage.get_db()
        db.execute("UPDATE entries SET first_updated = ? WHERE feed = ? AND id = ?", (first_updated, FEED, entry_id))
        db.commit()


def test_purge_by_date_clamps_future_published_to_received(configured):
    """A publisher date far past the received time must not shield an old, read post from the age purge."""
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="future-dated", published=datetime(2099, 1, 1, tzinfo=timezone.utc), read=True)
    _backdate_received("future-dated", "2026-01-01 00:00:00")

    assert main._prune_entries([FEED], published_cutoff=datetime(2026, 6, 1), dry_run=True) == 1


def test_feed_last_post_clamps_future_published_to_received(configured):
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="future-dated", published=datetime(2099, 1, 1, tzinfo=timezone.utc))
    _backdate_received("future-dated", "2026-01-01 00:00:00")

    assert main.get_feed_last_post_dates()[FEED].year == 2026
    assert "2099" not in main.get_feed_properties(FEED)["last_post"]


def test_purge_by_date_treats_sentinel_published_as_missing(configured):
    """An epoch `published` is a missing date: age comes from the received time, not 1970."""
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="epoch", published=datetime(1970, 1, 1, tzinfo=timezone.utc), read=True)
    assert main._prune_entries([FEED], published_cutoff=datetime(2026, 6, 1), dry_run=True) == 0
    _backdate_received("epoch", "2026-01-01 00:00:00")
    assert main._prune_entries([FEED], published_cutoff=datetime(2026, 6, 1), dry_run=True) == 1


def test_purge_by_date_keeps_published_within_clamp_slack(configured):
    """A `published` inside the 1h slack past receipt is trusted, so it is not purged early."""
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="slack", published=datetime(2026, 7, 1, 0, 30, tzinfo=timezone.utc), read=True)
    _backdate_received("slack", "2026-07-01 00:00:00")
    # The cutoff sits between receipt (00:00) and published (00:30): trusting `published` keeps it, clamping would purge it.
    assert main._prune_entries([FEED], published_cutoff=datetime(2026, 7, 1, 0, 15), dry_run=True) == 0


def test_folder_properties_ignores_sentinel_dates_in_the_posting_rate(configured):
    """A missing date stored as the epoch must not stretch the feed's history back to 1970."""
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        _seed(reader, entry_id="sentinel", published=datetime(1970, 1, 1, tzinfo=timezone.utc))
        _seed(reader, entry_id="recent", published=datetime.now(timezone.utc) - timedelta(days=1))
    with main.get_meta_connection() as conn:
        conn.execute("INSERT INTO folders (name) VALUES ('Comics')")
        fid = conn.execute("SELECT id FROM folders WHERE name = 'Comics'").fetchone()[0]
        conn.execute("INSERT INTO folder_feeds (folder_id, feed_url) VALUES (?, ?)", (fid, FEED))

    assert main.get_folder_properties(fid)["top_feeds"][0]["avg_per_week"] == 2.0


@pytest.mark.parametrize(
    ("failures", "last_error", "expected"),
    [(3, True, True), (0, False, False), (3, False, False)],  # the last: succeeded since, counter not yet cleared
)
def test_feed_properties_cooldown_includes_readers_backoff_for_a_failing_feed(configured, failures, last_error, expected):
    """reader's longer update_after holds scheduled fetches of a failing feed; after a success it is just pacing."""
    with main.get_reader() as reader:
        reader.add_feed(FEED, exist_ok=True)
        reader._storage.get_db().execute("UPDATE feeds SET update_after = '2099-06-01 00:00:00' WHERE url = ?", (FEED,))
        if last_error:
            reader._storage.get_db().execute(
                "UPDATE feeds SET last_exception = ? WHERE url = ?",
                ('{"type_name": "reader.exceptions.ParseError", "value_str": "boom", "traceback_str": ""}', FEED),
            )
        reader._storage.get_db().commit()
    with main.get_meta_connection() as conn:
        conn.execute(
            "INSERT INTO feed_failure_state (feed_url, consecutive_failures, next_retry_at, last_error) VALUES (?, ?, ?, ?)",
            (FEED, failures, None, "boom"),
        )

    props = main.get_feed_properties(FEED)

    assert props["backoff_active"] is expected
    assert ("2099" in (props["backoff_retry_at"] or "")) is expected
