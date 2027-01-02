"""Uploading and linking PDFs: the entry, its stored original and images, and what the pane renders."""

from __future__ import annotations

import io

import httpx
import pytest
from _tenancy_helpers import configure_test_tenancy
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient

import main
import routes.home
import routes.saved
import routes.system
from services import tenancy, url_guard
from tests.services.test_pdf_article import make_pdf

URL = "https://example.com/papers/A%20Great%20Paper.pdf"


@pytest.fixture
def configured(tmp_path):
    saved = tenancy._layout
    main.close_thread_db_pools()
    configure_test_tenancy(tmp_path)
    try:
        main.ensure_meta_schema()
        main.ensure_starred_archive_schema()
        yield
    finally:
        main.close_thread_db_pools()
        tenancy._layout = saved


def _entry(entry_id):
    with main.get_reader() as reader:
        return reader.get_entry(("lectio:saved", entry_id))


def _entry_or_none(entry_id):
    with main.get_reader() as reader:
        return reader.get_entry(("lectio:saved", entry_id), None)


def _assets(entry_id):
    return main.starred_archive_service.get_entry_asset_map("lectio:saved", entry_id)


def test_upload_keeps_original_and_images(configured):
    app = FastAPI()
    app.post("/articles/upload-pdf")(routes.saved.upload_pdf_route)
    with TestClient(app) as client:
        r = client.post("/articles/upload-pdf", files={"pdf_file": ("My Great Paper.pdf", make_pdf(["Hello there."], 128))})
        bad = client.post("/articles/upload-pdf", files={"pdf_file": ("x.pdf", b"<html>")})
    assert r.status_code == 200, r.text
    assert bad.status_code == 400
    entry_id = r.json()["entry_id"]
    assert entry_id.startswith("lectio:pdf/")
    entry = _entry(entry_id)
    assert entry.title == "My Great Paper"
    assert entry.link is None
    assets = _assets(entry_id)
    assert sorted(url.rsplit("/", 1)[-1] for url in assets) == ["My Great Paper.pdf", "image-1.png"]
    html = main.starred_archive_service.rewrite_html_assets(entry.content[0].value, assets, main.STARRED_ASSET_URL_PREFIX)
    assert 'src="/starred-asset/' in html
    assert "lectio-pdf:" not in html
    assert "My Great Paper.pdf" in main._render_entry_attachments(entry, None)


def test_upload_over_the_cap_is_refused(configured, monkeypatch):
    monkeypatch.setattr(routes.saved, "ATTACHMENT_MAX_BYTES", 10)
    r = routes.saved.upload_pdf_route(UploadFile(io.BytesIO(b"%PDF-" + b"x" * 20), filename="a.pdf"))
    assert r.status_code == 413


def test_saving_a_pdf_link_builds_the_article(configured, monkeypatch):
    data = make_pdf(["Hello there."], 128)
    monkeypatch.setattr(
        url_guard, "safe_get", lambda client, url, **kw: httpx.Response(200, content=data, request=httpx.Request("GET", url))
    )
    result = main._save_article_for_current_user(URL)
    assert result["ok"] and result["extracted"], result
    assert result["title"] == "A Great Paper"
    assert "Hello there." in _entry(URL).content[0].value
    assert len(_assets(URL)) == 2


def test_archive_worker_does_not_read_the_pdf_as_a_page(configured, monkeypatch):
    data = make_pdf(["Hello there."], 128)
    monkeypatch.setattr(
        url_guard, "safe_get", lambda client, url, **kw: httpx.Response(200, content=data, request=httpx.Request("GET", url))
    )
    main._save_article_for_current_user(URL)

    def _no_fetch(url):
        raise AssertionError(f"archive worker fetched {url}")

    monkeypatch.setattr(main.starred_archive_service, "_fetch_source_page", _no_fetch)
    monkeypatch.setattr(main.starred_archive_service, "_fetch_bytes", _no_fetch)
    main.starred_archive_service._archive_entry("lectio:saved", URL)
    assert len(_assets(URL)) == 2


def test_pdf_is_stored_before_the_archive_worker_hears_of_it(configured, monkeypatch):
    data = make_pdf(["Hello there."], 128)
    monkeypatch.setattr(
        url_guard, "safe_get", lambda client, url, **kw: httpx.Response(200, content=data, request=httpx.Request("GET", url))
    )
    held: list[int] = []
    monkeypatch.setattr(main.starred_archive_service, "enqueue_archive", lambda feed, entry: held.append(len(_assets(entry))))
    main._save_article_for_current_user(URL)
    assert held == [2]


def test_archive_worker_never_parses_a_pdf_body_as_a_page(configured, monkeypatch):
    response = httpx.Response(200, content=make_pdf(["Hello."]), request=httpx.Request("GET", URL))
    monkeypatch.setattr(main.starred_archive_service, "_fetch_guarded", lambda url: response)
    fetched, status = main.starred_archive_service._fetch_source_page(URL)
    assert status == "pdf" and fetched
    assert main.starred_archive_service._fetch_text(URL) is None


def test_offline_copy_embeds_the_pdf_images(configured):
    entry_id = main._save_pdf_upload_for_current_user(make_pdf(["Hello."], 128), "A Great Paper.pdf")["entry_id"]
    body = bytes(routes.home.read_offline_copy(feed_url="lectio:saved", entry_id=entry_id).body).decode()
    assert "data:image/" in body
    assert "lectio-pdf:image" not in body and 'src="lectio-pdf:' not in body and 'src="/starred-asset/' not in body


def _serve(monkeypatch, data=None, status=200):
    body = data if data is not None else make_pdf(["Hello there."], 128)
    calls: list[str] = []

    def fake(client, url, **kw):
        calls.append(url)
        return httpx.Response(status, content=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(url_guard, "safe_get", fake)
    return calls


def _pane(entry_id):
    detail = main.get_entry_detail("lectio:saved", entry_id)
    assert detail
    return str(detail["content_html"])


def test_images_still_render_once_unstarred_but_archived(configured):
    entry_id = main._save_pdf_upload_for_current_user(make_pdf(["Hello."], 128), "A Great Paper.pdf")["entry_id"]
    with main.get_meta_connection() as conn:
        conn.execute("DELETE FROM saved_entries")
        conn.commit()
    assert "/starred-asset/" in _pane(entry_id)
    assert 'src="lectio-pdf:' not in _pane(entry_id)


def test_refetching_an_unkept_feed_entry_stores_no_unresolvable_images(configured, monkeypatch):
    _serve(monkeypatch)
    feed = "https://example.com/feed"
    with main.get_reader() as reader:
        reader.add_feed(feed, exist_ok=True)
        reader.add_entry({"feed_url": feed, "id": URL, "link": URL, "title": "A Great Paper"})
        db = reader._storage.get_db()
        db.execute("UPDATE entries SET added_by = 'feed' WHERE id = ?", (URL,))  # as ingested, not a capture
        db.commit()
    result = main._refresh_captured_article_for_current_user(feed, URL)
    assert result["ok"], result
    with main.get_reader() as reader:
        body = reader.get_entry((feed, URL)).content[0].value
    assert "Hello there." in body and "lectio-pdf:" not in body
    assert main.starred_archive_service.get_entry_asset_map(feed, URL) == {}


def test_refetch_accepts_a_percent_encoded_name(configured, monkeypatch):
    url = "https://example.com/papers/%47%72eat%20%50aper.pdf"  # "Great Paper": matches only once decoded
    _serve(monkeypatch)
    main._save_article_for_current_user(url)
    result = main._refresh_captured_article_for_current_user("lectio:saved", url)
    assert result["ok"], result


def test_recapture_restores_a_removed_original(configured, monkeypatch):
    _serve(monkeypatch)
    main._save_article_for_current_user(URL)
    main.starred_archive_service.delete_archive("lectio:saved", URL)
    main.starred_archive_service.enqueue_archive("lectio:saved", URL)
    main.starred_archive_service._archive_entry("lectio:saved", URL)
    assert len(_assets(URL)) == 2


def test_failed_first_fetch_is_recovered_by_the_worker(configured, monkeypatch):
    def boom(client, url, **kw):
        raise httpx.ConnectTimeout("slow")

    monkeypatch.setattr(url_guard, "safe_get", boom)
    assert main._save_article_for_current_user(URL)["ok"]
    _serve(monkeypatch)
    main.starred_archive_service._archive_entry("lectio:saved", URL)
    assert len(_assets(URL)) == 2
    assert "Hello there." in str(main.starred_archive_service.get_archived_readability_html("lectio:saved", URL))


def test_upload_that_cannot_be_stored_is_reported(configured, monkeypatch):
    monkeypatch.setattr(main.starred_archive_service, "store_asset", lambda *a: False)
    result = main._save_pdf_upload_for_current_user(make_pdf(["Hello."]), "a.pdf")
    assert not result["ok"]
    assert _entry_or_none(result["entry_id"]) is None


def test_dropping_a_duplicate_capture_keeps_its_pdf_files(configured):
    entry_id = main._save_pdf_upload_for_current_user(make_pdf(["Hello."], 128), "A Great Paper.pdf")["entry_id"]
    service = main.starred_archive_service
    with main.archive_conn() as conn:
        conn.execute(
            "INSERT INTO archived_entry (feed_url, entry_id, status, starred_at) VALUES ('https://x.test/f', 'y', 'complete', 1.0)"
        )
    assert service.rekey_archive("lectio:saved", entry_id, "https://x.test/f", "y")
    assert len(service.get_entry_asset_map("https://x.test/f", "y")) == 2
    with main.archive_conn() as conn:
        assert conn.execute("SELECT content_size_bytes FROM archived_entry WHERE entry_id = 'y'").fetchone()[0] > 0


def test_non_latin_filename_can_be_downloaded(configured):
    entry_id = main._save_pdf_upload_for_current_user(make_pdf(["Hello."]), "\u8ad6\u6587 \u2013 r\u00e9sum\u00e9.pdf")["entry_id"]
    (asset_hash,) = _assets(entry_id).values()
    header = routes.system.starred_asset(asset_hash).headers["content-disposition"]
    assert "filename*=UTF-8''%E8%AB%96" in header


def test_pdf_fetch_honors_the_host_cooldown(configured, monkeypatch):
    main.page_fetcher._state.clear()
    calls = _serve(monkeypatch, status=429)
    for _ in range(2):
        with pytest.raises(Exception):  # noqa: B017, PT011
            main.fetch_readability_article(URL)
    main.page_fetcher._state.clear()
    assert len(calls) == 1


def test_an_image_alone_does_not_count_as_having_the_original(configured):
    service = main.starred_archive_service
    service.store_asset("lectio:saved", URL, "lectio-pdf:abc/image-1.png", b"x", "image/png")
    assert not service._has_pdf_original("lectio:saved", URL)
    service.store_asset("lectio:saved", URL, "lectio-pdf:abc/a.pdf", b"%PDF-", "application/pdf")
    assert service._has_pdf_original("lectio:saved", URL)
