"""Seed the browser-test library. Run as a subprocess so it picks up LECTIO_DATA_DIR before importing the app.

Feeds sit on ``.invalid`` hosts with updates disabled, so nothing is ever fetched.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import main as app
from services import tenancy

FEEDS = {"Tech": "alpha", "Art": "beta"}
# Stars are applied in this order, which is deliberately not the publish order: the Inbox sorts by star date.
STARRED = ("alpha-3", "alpha-1", "beta-2")
TAGGED = "alpha-4"


def feed_url(slug: str) -> str:
    return f"https://{slug}.invalid/feed.xml"


def main() -> None:
    tenancy.set_current_user(os.environ["LECTIO_SEED_USER_ID"])
    app.ensure_meta_schema()
    app.ensure_starred_archive_schema()

    base = datetime(2026, 1, 1, tzinfo=UTC)
    with app.get_meta_connection() as conn, app.get_reader() as reader:
        for offset, (folder, slug) in enumerate(FEEDS.items()):
            url = feed_url(slug)
            folder_id = app._get_or_create_folder_by_name(conn, folder)
            reader.add_feed(url)
            reader.disable_feed_updates(url)
            conn.execute("INSERT INTO folder_feeds (folder_id, feed_url) VALUES (?, ?)", (folder_id, url))
            for n in range(1, 5):
                entry_id = f"{slug}-{n}"
                reader.add_entry(
                    {
                        "feed_url": url,
                        "id": entry_id,
                        "link": f"https://{slug}.invalid/{n}",
                        "title": entry_id,
                        "published": base + timedelta(days=n * 2 + offset),
                    }
                )
        # Written directly: the app's star helper also queues archiving, which would try to fetch the page.
        for days, entry_id in enumerate(STARRED):
            conn.execute(
                "INSERT INTO saved_entries (feed_url, entry_id, saved_at) VALUES (?, ?, ?)",
                (feed_url(entry_id.split("-")[0]), entry_id, f"2026-02-0{days + 1} 00:00:00"),
            )
        reader.set_tag((feed_url("alpha"), TAGGED), f"{app.MANUAL_TAG_KEY_PREFIX}later")
        conn.commit()


if __name__ == "__main__":
    main()
