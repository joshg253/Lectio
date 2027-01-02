"""Startup under ``LECTIO_DEBUG=1`` subscribes the dev feeds for each user; lifespan itself runs with no user bound."""

from __future__ import annotations

from pathlib import Path

import pytest
from _tenancy_helpers import TEST_USER_ID, configure_test_tenancy, unbound_tenancy
from fastapi.testclient import TestClient

import main
from services import tenancy


@pytest.fixture(autouse=True)
def _isolate_dbs(monkeypatch, tmp_path: Path):
    saved = tenancy._layout
    main.close_thread_db_pools()
    configure_test_tenancy(tmp_path)
    monkeypatch.setattr(main, "THUMB_DB_PATH", tmp_path / "thumb.sqlite")
    try:
        yield
    finally:
        main.close_thread_db_pools()
        tenancy._layout = saved


def test_debug_startup_subscribes_dev_feeds_for_admins_only(monkeypatch):
    users = [
        {"user_id": TEST_USER_ID, "is_admin": True, "disabled": False},
        {"user_id": "reader2", "is_admin": False, "disabled": False},
    ]
    tenancy.ensure_user_data_dir("reader2")
    monkeypatch.setattr(main, "DEBUG_MODE", True)
    monkeypatch.setenv("LECTIO_DISABLE_STARTUP_BACKFILL", "1")  # a running scheduler would call update_feeds on its own
    monkeypatch.setattr(main.user_store, "list_users", lambda: users)
    monkeypatch.setattr(main, "websub_service", None)  # with a public URL set, subscribing would start hub discovery threads
    fetched: list[str] = []
    monkeypatch.setattr(main.feed_refresh_service, "update_feeds", fetched.extend)

    def dev_feed_count() -> int:
        with main.get_meta_connection() as conn:
            return conn.execute("SELECT COUNT(*) FROM folder_feeds WHERE feed_url LIKE '%/dev/feeds/%'").fetchone()[0]

    def start() -> None:
        with unbound_tenancy(), TestClient(main.app):
            pass

    start()
    assert dev_feed_count() == 6
    with main.get_meta_connection() as conn:  # the admin moves one out to Uncategorized, which is stored as no folder row
        conn.execute("DELETE FROM folder_feeds WHERE feed_url LIKE '%/dev/feeds/email-skip.json'")
    start()

    assert dev_feed_count() == 5
    with tenancy.user_context("reader2"):
        assert dev_feed_count() == 0
    assert fetched == []  # the server is not listening yet during startup, so a fetch of its own URL can only fail


@pytest.mark.parametrize(("configured", "port"), [(None, "8000"), ("", "8000"), ("8001", "8001")])
def test_dev_feeds_use_the_configured_port(monkeypatch, configured, port):
    if configured is None:
        monkeypatch.delenv("LECTIO_DEV_PORT", raising=False)
    else:
        monkeypatch.setenv("LECTIO_DEV_PORT", configured)
    monkeypatch.setattr(main.user_store, "list_users", lambda: [{"user_id": TEST_USER_ID, "is_admin": True}])
    added: list[str] = []
    monkeypatch.setattr(main, "_get_lectio_folder_id", lambda conn: 1)
    monkeypatch.setattr(main, "add_feed_to_folder", lambda url, folder_id: added.append(url))
    main.ensure_meta_schema()

    main._subscribe_dev_feeds()

    assert len(added) == 6
    assert all(url.startswith(f"http://127.0.0.1:{port}/dev/feeds/") for url in added)
