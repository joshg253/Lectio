"""/folders/rename leaves the root folder alone, as /folders/delete does."""

from __future__ import annotations

import pytest
from _tenancy_helpers import configure_test_tenancy

import main
from routes import feeds as feeds_routes
from services import tenancy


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


def _name(folder_id: int) -> str:
    with main.get_meta_connection() as conn:
        return conn.execute("SELECT name FROM folders WHERE id = ?", (folder_id,)).fetchone()[0]


def test_root_folder_cannot_be_renamed(configured):
    with main.get_meta_connection() as conn:
        root_id = main.get_root_folder_id(conn)
        other = conn.execute("INSERT INTO folders (name) VALUES ('Before')").lastrowid
    assert root_id is not None and other is not None
    before = _name(root_id)

    feeds_routes.rename_folder_route(folder_id=root_id, name="Hijacked")
    feeds_routes.rename_folder_route(folder_id=other, name="After")

    assert (_name(root_id), _name(other)) == (before, "After")
