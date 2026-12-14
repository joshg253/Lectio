"""Importing an OPML you exported from Lectio must change nothing.

Found 2026-08-07 while building a test file for the OPML upload route: a
round-trip of the live library's own export subscribed **440 of 2,909** foldered
feeds a second time.

``import_opml`` canonicalizes each incoming ``xmlUrl`` (so ``old.reddit``,
``?alt=rss`` and trailing-slash variants attach to an existing subscription)
but compared the result against the **raw** stored URLs. A stored URL that was
not already canonical therefore never matched, the feed looked new, and it was
subscribed again under the canonical spelling. A trailing slash was enough, and
this is exactly the restore-from-backup path a user is most likely to take.

The duplicates are invisible to a ``GROUP BY feed_url`` check — the two rows
hold different strings — which is why these tests assert on the count of
subscriptions rather than on any per-URL uniqueness.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

import main  # noqa: F401 -- must import before routes.system (see routes/__init__.py)
from routes import system as system_routes


@pytest.fixture
def conn(monkeypatch):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE folders (id INTEGER PRIMARY KEY AUTOINCREMENT,
                              name TEXT NOT NULL, parent_id INTEGER, cadence_minutes INTEGER);
        CREATE TABLE folder_feeds (folder_id INTEGER NOT NULL, feed_url TEXT NOT NULL,
                                   PRIMARY KEY (folder_id, feed_url));
        """
    )
    c.execute("INSERT INTO folders (id, name, parent_id) VALUES (1, 'All Feeds', NULL)")
    c.execute("INSERT INTO folders (id, name, parent_id) VALUES (2, 'Comics', 1)")
    c.commit()

    added: list[str] = []

    class FakeReader:
        def add_feed(self, url, exist_ok=False):
            added.append(url)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    # import_opml moved to routes/system.py (Stage 1 of the main.py
    # route-by-URL-prefix split) and reads its own copied bindings for these.
    monkeypatch.setattr(system_routes, "get_root_folder_id", lambda _c: 1)
    monkeypatch.setattr(system_routes, "get_reader", lambda: FakeReader())
    return c, added


def _opml(*urls: str, folder: str = "Comics") -> bytes:
    entries = "".join(f'<outline type="rss" text="f" xmlUrl="{u}" />' for u in urls)
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><opml version="1.0"><head/><body><outline text="{folder}">{entries}</outline></body></opml>'
    ).encode()


def test_a_trailing_slash_variant_is_not_a_new_feed(conn):
    """The exact shape that duplicated 440 feeds."""
    conn, added = conn
    conn.execute("INSERT INTO folder_feeds VALUES (2, 'https://oglaf.com/feeds/rss/')")
    conn.commit()

    imported = system_routes.import_opml(conn, _opml("https://oglaf.com/feeds/rss/"))

    assert imported == 0
    assert conn.execute("SELECT count(*) FROM folder_feeds").fetchone()[0] == 1
    assert added == []


def test_reimporting_what_was_exported_is_a_no_op(conn):
    conn, added = conn
    stored = [
        "https://oglaf.com/feeds/rss/",  # non-canonical (trailing slash)
        "https://edmocentral.com/feed/",  # non-canonical
        "https://jvns.ca/atom.xml",  # already canonical
    ]
    for url in stored:
        conn.execute("INSERT INTO folder_feeds VALUES (2, ?)", (url,))
    conn.commit()

    imported = system_routes.import_opml(conn, _opml(*stored))

    assert imported == 0
    assert conn.execute("SELECT count(*) FROM folder_feeds").fetchone()[0] == len(stored)


def test_a_genuinely_new_feed_is_still_imported(conn):
    """The dedupe must not become a blanket refusal."""
    conn, added = conn
    conn.execute("INSERT INTO folder_feeds VALUES (2, 'https://oglaf.com/feeds/rss/')")
    conn.commit()

    imported = system_routes.import_opml(conn, _opml("https://danluu.com/atom.xml"))

    assert imported == 1
    assert "https://danluu.com/atom.xml" in added


def test_two_spellings_of_one_feed_in_the_same_file_import_once(conn):
    conn, added = conn
    imported = system_routes.import_opml(conn, _opml("https://oglaf.com/feeds/rss", "https://oglaf.com/feeds/rss/"))
    assert imported == 1
    assert conn.execute("SELECT count(*) FROM folder_feeds").fetchone()[0] == 1


def test_non_http_entries_are_refused(conn):
    """reader fetches file:// natively, so an OPML must never be able to add one."""
    conn, added = conn
    imported = system_routes.import_opml(
        conn,
        _opml("file:///data/lectio_meta.sqlite3", "ftp://example.com/f.xml", "just some text"),
    )
    assert imported == 0
    assert added == []


def _cadences(conn) -> dict[str, int | None]:
    return {row["name"]: row["cadence_minutes"] for row in conn.execute("SELECT name, cadence_minutes FROM folders")}


def test_folder_refresh_intervals_survive_a_restore(conn):
    """Export, lose the folders, import: custom intervals come back, All Feeds included."""
    conn, _ = conn
    conn.execute("UPDATE folders SET cadence_minutes = 720 WHERE id = 1")
    conn.execute("UPDATE folders SET cadence_minutes = 15 WHERE id = 2")
    conn.execute("INSERT INTO folders (id, name, parent_id) VALUES (3, 'News', 1)")
    conn.execute("INSERT INTO folder_feeds VALUES (2, 'https://jvns.ca/atom.xml')")
    exported = system_routes.export_opml_text(conn)

    conn.execute("DELETE FROM folder_feeds")
    conn.execute("DELETE FROM folders WHERE id != 1")
    conn.execute("UPDATE folders SET cadence_minutes = NULL")
    system_routes.import_opml(conn, exported.encode())

    assert _cadences(conn) == {"All Feeds": 720, "Comics": 15, "News": None}


def test_import_does_not_overwrite_an_interval_already_set(conn):
    conn, _ = conn
    conn.execute("UPDATE folders SET cadence_minutes = 15 WHERE id IN (1, 2)")
    exported = system_routes.export_opml_text(conn)
    conn.execute("UPDATE folders SET cadence_minutes = 60 WHERE id IN (1, 2)")

    system_routes.import_opml(conn, exported.encode())

    assert _cadences(conn) == {"All Feeds": 60, "Comics": 60}


@pytest.mark.parametrize("value", ["0", "-5", "soon", "", "45", "10000", "9" * 30])
def test_import_ignores_an_unusable_interval(conn, value):
    conn, _ = conn
    opml = f'<opml version="1.0" xmlns:l="{system_routes.OPML_NS}"><body><outline text="Comics" l:refreshMinutes="{value}"/></body></opml>'

    system_routes.import_opml(conn, opml.encode())

    assert _cadences(conn)["Comics"] is None


def test_an_interval_fills_an_existing_folder_that_has_none(conn):
    conn, _ = conn
    opml = f'<opml xmlns:l="{system_routes.OPML_NS}"><body><outline text="Comics" l:refreshMinutes="30"/></body></opml>'

    system_routes.import_opml(conn, opml.encode())

    assert _cadences(conn)["Comics"] == 30


def test_a_nested_outline_interval_is_not_applied_to_its_parent(conn):
    conn, _ = conn
    nested = '<outline text="Sub" l:refreshMinutes="30"/>'
    opml = f'<opml xmlns:l="{system_routes.OPML_NS}"><body><outline text="Comics">{nested}</outline></body></opml>'

    system_routes.import_opml(conn, opml.encode())

    assert _cadences(conn) == {"All Feeds": None, "Comics": None}


def test_import_accepts_exactly_the_intervals_the_folder_dropdowns_offer():
    """A value a dropdown cannot show would read as "Global" there."""
    templates = Path(main.__file__).parent / "templates"
    modal = (templates / "_folder_properties_modal.html").read_text()
    modal = modal.split('id="folder-prop-cadence"')[1].split("</select>")[0]
    table = (templates / "_settings_feeds_folders.html").read_text()
    table = table.split("set cadence_options =")[1].split("%}")[0]

    offered_in_modal = {int(v) for v in re.findall(r'value="(\d+)"', modal)} - {0}
    offered_in_table = {int(v) for v in re.findall(r"\((\d+),", table)} - {0}

    assert offered_in_modal == offered_in_table == system_routes.FOLDER_CADENCE_CHOICES
