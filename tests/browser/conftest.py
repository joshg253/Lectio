"""A real Lectio server plus a real Chromium, for behavior that lives in static/js/app.js.

One seeded data directory is built per session and copied for each test, so every test starts from the same unread library. Run with
``make test-browser`` (or ``pytest -m browser``; without ``-m`` they are deselected); needs ``uv run playwright install chromium`` once.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import Page, sync_playwright
from reader import make_reader

ROOT = Path(__file__).resolve().parents[2]

# All the server inherits. An allowlist, because importing main in the test process loads the developer's .env into os.environ.
_INHERITED = ("PATH", "HOME", "LANG", "TMPDIR")


def _env(data_dir: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in _INHERITED if k in os.environ}
    env.update(
        LECTIO_SKIP_DOTENV="1",
        LECTIO_DATA_DIR=str(data_dir),
        LECTIO_AUTO_LOGIN="1",
        LECTIO_HTTPS_ONLY="0",
        LECTIO_DEBUG="0",
        LECTIO_DISABLE_STARTUP_BACKFILL="1",
        LECTIO_SECRET_KEY=secrets.token_hex(32),
        PYTHONPATH=str(ROOT),
    )
    return env


@contextlib.contextmanager
def _server(data_dir: Path):
    log = data_dir / "server.log"
    # The server inherits this already-bound socket, so nothing else can take the port first.
    with socket.socket() as sock, log.open("ab") as out:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "main:app", "--fd", str(sock.fileno()), "--log-level", "warning"],
            env=_env(data_dir),
            cwd=ROOT,
            pass_fds=(sock.fileno(),),
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        sock.close()  # the child holds it now; if it dies, connections are refused instead of queueing
        try:
            deadline = time.monotonic() + 60
            while True:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"server did not start:\n{log.read_text(errors='replace')[-3000:]}")
                try:
                    urllib.request.urlopen(url + "/", timeout=5).close()
                    break
                except OSError:
                    time.sleep(0.2)
            yield url
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@pytest.fixture(scope="session")
def _seeded_template(tmp_path_factory) -> Path:
    data_dir = tmp_path_factory.mktemp("browser-template")
    with _server(data_dir):
        pass  # the first request provisions the auto-login user
    (user_dir,) = (data_dir / "users").glob("u_*")
    env = _env(data_dir) | {"LECTIO_SEED_USER_ID": user_dir.name}
    subprocess.run([sys.executable, "-m", "tests.browser.seed"], env=env, cwd=ROOT, check=True)
    return data_dir


class Lectio:
    def __init__(self, url: str, data_dir: Path):
        self.url = url
        (self.user_dir,) = (data_dir / "users").glob("u_*")

    def read_ids(self) -> set[str]:
        """Entry ids marked read, straight from the server's reader DB."""
        with make_reader(str(self.user_dir / "lectio_reader.sqlite")) as reader:
            return {e.id for e in reader.get_entries(read=True)}


@pytest.fixture
def lectio(_seeded_template: Path, tmp_path: Path):
    data_dir = tmp_path / "data"
    shutil.copytree(_seeded_template, data_dir)
    with _server(data_dir) as url:
        yield Lectio(url, data_dir)


@pytest.fixture(scope="session")
def _browser():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def page(_browser, lectio: Lectio):
    # No service worker: it answers same-origin GETs itself, which would slip past a test's page.route stubs.
    context = _browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
    context.set_default_timeout(15_000)
    page: Page = context.new_page()
    # Nothing but the app itself may be reached.
    page.route(lambda url: not url.startswith((lectio.url + "/", "data:")), lambda route: route.abort())
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    yield page
    context.close()
    assert not errors, f"uncaught JavaScript errors: {errors}"
