"""Restore your own data that Change URL used to leave behind under a feed's old address.

reader remembers each entry's original feed, which gives the old-to-new mapping. Only things you chose are restored (article cleanups and
edits, corrected titles, links and dates, read and archived marks, offline captures, lead-image choice, dismissed suggestions).
Caches, transport flags, queues, client API ids and host aliases (an old one can point the wrong way after a later move) are left alone.
Nothing under the current URL is ever overwritten, and an old address you are subscribed to again is skipped.

Limits: reader keeps only a feed's first address, so leftovers under a middle one (A to B to C) are not found, nor are rows of entries
whose ids changed with a host move. Marking a post unread removes its read mark, so an old mark can come back over a newer choice.

    uv run python scripts/repair_feed_url_leftovers.py                      # dry run on an in-memory copy
    uv run python scripts/repair_feed_url_leftovers.py --apply
    uv run python scripts/repair_feed_url_leftovers.py --include-deletions  # also restore deletions: those posts are removed again

Restart the app after --apply: it caches some of these rows.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

# (table, select the old URL's entry ids, move one of them)
_ENTRY_TABLES = (
    (
        "entry_content_edits",
        "SELECT entry_id FROM entry_content_edits WHERE feed_url = ?",
        "UPDATE OR IGNORE entry_content_edits SET feed_url = ? WHERE feed_url = ? AND entry_id = ?",
    ),
    (
        "entry_content_overrides",
        "SELECT entry_id FROM entry_content_overrides WHERE feed_url = ?",
        "UPDATE OR IGNORE entry_content_overrides SET feed_url = ? WHERE feed_url = ? AND entry_id = ?",
    ),
    (
        "entry_title_overrides",
        "SELECT entry_id FROM entry_title_overrides WHERE feed_url = ?",
        "UPDATE OR IGNORE entry_title_overrides SET feed_url = ? WHERE feed_url = ? AND entry_id = ?",
    ),
    (
        "entry_link_overrides",
        "SELECT entry_id FROM entry_link_overrides WHERE feed_url = ?",
        "UPDATE OR IGNORE entry_link_overrides SET feed_url = ? WHERE feed_url = ? AND entry_id = ?",
    ),
    (
        "entry_date_overrides",
        "SELECT entry_id FROM entry_date_overrides WHERE feed_url = ?",
        "UPDATE OR IGNORE entry_date_overrides SET feed_url = ? WHERE feed_url = ? AND entry_id = ?",
    ),
    (
        "entry_read_state",
        "SELECT entry_id FROM entry_read_state WHERE feed_url = ?",
        "UPDATE OR IGNORE entry_read_state SET feed_url = ? WHERE feed_url = ? AND entry_id = ?",
    ),
    (
        "archived_entries",
        "SELECT entry_id FROM archived_entries WHERE feed_url = ?",
        "UPDATE OR IGNORE archived_entries SET feed_url = ? WHERE feed_url = ? AND entry_id = ?",
    ),
)
_DELETIONS = "UPDATE OR IGNORE deleted_entries SET feed_url = ? WHERE feed_url = ?"
_FEED_TABLES = (
    (
        "feed_lead_image_strategy",
        "UPDATE OR IGNORE feed_lead_image_strategy SET feed_url = ? WHERE feed_url = ? AND manual = 1",
    ),
    ("suppressed_feed_tags", "UPDATE OR IGNORE suppressed_feed_tags SET feed_url = ? WHERE feed_url = ?"),
    ("suppressed_feed_attachment_exts", "UPDATE OR IGNORE suppressed_feed_attachment_exts SET feed_url = ? WHERE feed_url = ?"),
)


def renamed_feeds(reader_db: sqlite3.Connection) -> dict[str, str]:
    """Old URL -> current URL, for old addresses that are no longer subscribed and map to exactly one subscribed feed."""
    live = {str(r[0]) for r in reader_db.execute("SELECT url FROM feeds")}
    targets: defaultdict[str, set[str]] = defaultdict(set)
    for old, new in reader_db.execute("SELECT DISTINCT original_feed, feed FROM entries WHERE original_feed != feed"):
        if old not in live and new in live:
            targets[str(old)].add(str(new))
    return {old: next(iter(new)) for old, new in targets.items() if len(new) == 1}


def repair(
    reader_db: sqlite3.Connection, meta: sqlite3.Connection, archive: sqlite3.Connection, *, include_deletions: bool = False
) -> Counter[str]:
    """Move the restorable rows on *meta* and *archive*; returns rows moved per table. The caller commits or throws the copy away."""
    moved: Counter[str] = Counter()
    for old, new in renamed_feeds(reader_db).items():
        entry_ids = {str(r[0]) for r in reader_db.execute("SELECT id FROM entries WHERE feed = ?", (new,))}
        for table, select, move in _ENTRY_TABLES:
            for (entry_id,) in meta.execute(select, (old,)).fetchall():
                if entry_id in entry_ids:
                    moved[table] += meta.execute(move, (new, old, entry_id)).rowcount
        if include_deletions:
            moved["deleted_entries"] += meta.execute(_DELETIONS, (new, old)).rowcount
        for table, sql in _FEED_TABLES:
            moved[table] += meta.execute(sql, (new, old)).rowcount
        # A capture already under the new URL stays; asset links only follow a capture that moved.
        moved["offline captures"] += archive.execute(
            "UPDATE OR IGNORE archived_entry SET feed_url = ? WHERE feed_url = ?", (new, old)
        ).rowcount
        archive.execute(
            "UPDATE OR REPLACE archived_asset_link SET feed_url = ? WHERE feed_url = ?"
            " AND entry_id NOT IN (SELECT entry_id FROM archived_entry WHERE feed_url = ?)",
            (new, old, old),
        )
    return +moved


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)


def _open(path: Path, apply: bool) -> sqlite3.Connection:
    if apply:
        return sqlite3.connect(path, timeout=30)
    copy = sqlite3.connect(":memory:")
    source = _read_only(path)
    source.backup(copy)
    source.close()
    return copy


def main_cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    ap.add_argument("--include-deletions", action="store_true", help="also restore deletions made under the old URL")
    default_dir = Path(os.environ.get("LECTIO_DATA_DIR") or Path(__file__).resolve().parents[1] / "data")
    ap.add_argument("--data-dir", type=Path, default=default_dir, help="default: $LECTIO_DATA_DIR, else ./data")
    args = ap.parse_args(argv)

    for user_dir in sorted((args.data_dir / "users").glob("*")):
        paths = [user_dir / n for n in ("lectio_reader.sqlite", "lectio_meta.sqlite3", "lectio_starred_archive.sqlite")]
        if not all(p.exists() for p in paths):
            continue
        reader_db, meta, archive = _read_only(paths[0]), _open(paths[1], args.apply), _open(paths[2], args.apply)
        try:
            with meta, archive:
                moved = repair(reader_db, meta, archive, include_deletions=args.include_deletions)
            print(f"[{user_dir.name}] {len(renamed_feeds(reader_db))} renamed feed(s)")
            for table, count in moved.most_common():
                print(f"    {table}: {count}")
        finally:
            for conn in (reader_db, meta, archive):
                conn.close()
    if not args.apply:
        print("dry run: nothing written. Re-run with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
