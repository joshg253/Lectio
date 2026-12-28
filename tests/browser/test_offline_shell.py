"""What the service worker has cached before any article with math was ever opened."""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.browser

VENDOR = Path(__file__).resolve().parents[2] / "static/vendor"


def test_installing_the_worker_caches_all_of_katex(_browser, lectio):
    (katex,) = VENDOR.glob("katex-*")
    files = [p for p in katex.rglob("*") if p.suffix in {".js", ".css", ".woff2"}]
    wanted = {f"/static/vendor/{katex.name}/{p.relative_to(katex).as_posix()}" for p in files}
    context = _browser.new_context()
    try:
        page = context.new_page()
        page.goto(lectio.url + "/read")  # the list page, which loads no KaTeX itself
        page.evaluate("navigator.serviceWorker.register('/sw.js').then(() => navigator.serviceWorker.ready)")
        # Polled inside evaluate: wait_for_function takes an async predicate's promise as true.
        missing = page.evaluate(
            """async (wanted) => {
                for (let tries = 0; ; tries++) {
                    const keys = await (await caches.open('lectio-offline-v3')).keys();
                    const have = new Set(keys.map((r) => new URL(r.url).pathname));
                    const missing = wanted.filter((p) => !have.has(p));
                    if (!missing.length || tries === 50) return missing;
                    await new Promise((done) => setTimeout(done, 100));
                }
            }""",
            sorted(wanted),
        )
        assert not missing
    finally:
        context.close()
