"""The repair restores what you chose under a renamed feed's old URL, never over newer data, and a dry run writes nothing."""

from __future__ import annotations

import sqlite3

from scripts import repair_feed_url_leftovers as repair_script

OLD, NEW = "https://old.test/feed.xml", "https://new.test/feed.xml"


def _db(path, *statements):
    conn = sqlite3.connect(path)
    with conn:
        for sql in statements:
            conn.execute(sql)
    conn.close()


def _data_dir(tmp_path):
    user = tmp_path / "users" / "u"
    user.mkdir(parents=True)
    _db(
        user / "lectio_reader.sqlite",
        "CREATE TABLE feeds (url TEXT)",
        "CREATE TABLE entries (id TEXT, feed TEXT, original_feed TEXT)",
        f"INSERT INTO feeds VALUES ('{NEW}')",
        f"INSERT INTO entries VALUES ('e1', '{NEW}', '{OLD}')",
        f"INSERT INTO entries VALUES ('e2', '{NEW}', '{OLD}')",
    )
    statements = []
    for table, _, _ in repair_script._ENTRY_TABLES:
        statements.append(f"CREATE TABLE {table} (feed_url TEXT, entry_id TEXT, v TEXT, PRIMARY KEY (feed_url, entry_id))")
    for table in ("deleted_entries", "suppressed_feed_tags", "suppressed_feed_attachment_exts", "feed_url_rewrites"):
        statements.append(f"CREATE TABLE {table} (feed_url TEXT)")
    statements.append("CREATE TABLE feed_lead_image_strategy (feed_url TEXT PRIMARY KEY, manual INTEGER)")
    title = "INSERT INTO entry_title_overrides VALUES"
    statements += [
        f"{title} ('{OLD}', 'e1', 'stale')",
        f"{title} ('{NEW}', 'e1', 'newer')",
        f"{title} ('{OLD}', 'e2', 'restored')",
        f"{title} ('{OLD}', 'gone', 'no such entry')",
        f"INSERT INTO deleted_entries VALUES ('{OLD}')",
    ]
    _db(user / "lectio_meta.sqlite3", *statements)
    _db(
        user / "lectio_starred_archive.sqlite",
        "CREATE TABLE archived_entry (feed_url TEXT, entry_id TEXT)",
        "CREATE TABLE archived_asset_link (feed_url TEXT, entry_id TEXT)",
    )
    return user


def _rows(user):
    conn = sqlite3.connect(user / "lectio_meta.sqlite3")
    titles = sorted(conn.execute("SELECT feed_url, entry_id, v FROM entry_title_overrides").fetchall())
    deletions = [r[0] for r in conn.execute("SELECT feed_url FROM deleted_entries")]
    conn.close()
    return titles, deletions


def test_dry_run_writes_nothing(tmp_path, capsys):
    user = _data_dir(tmp_path)
    before = _rows(user)
    repair_script.main_cli(["--data-dir", str(tmp_path)])
    assert _rows(user) == before
    assert "entry_title_overrides: 1" in capsys.readouterr().out


def test_apply_restores_only_what_is_missing(tmp_path):
    user = _data_dir(tmp_path)
    repair_script.main_cli(["--data-dir", str(tmp_path), "--apply"])
    titles, deletions = _rows(user)
    assert titles == sorted([(NEW, "e1", "newer"), (NEW, "e2", "restored"), (OLD, "e1", "stale"), (OLD, "gone", "no such entry")])
    assert deletions == [OLD]
    repair_script.main_cli(["--data-dir", str(tmp_path), "--apply", "--include-deletions"])
    assert _rows(user)[1] == [NEW]


def test_the_data_dir_defaults_to_the_configured_one(tmp_path, monkeypatch, capsys):
    _data_dir(tmp_path)
    monkeypatch.setenv("LECTIO_DATA_DIR", str(tmp_path))
    repair_script.main_cli([])
    assert "entry_title_overrides: 1" in capsys.readouterr().out
