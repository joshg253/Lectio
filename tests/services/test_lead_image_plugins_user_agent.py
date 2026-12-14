"""Per-site lead-image plugins identify themselves honestly on every outbound request."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services import lead_image_plugins as plugins
from services import url_guard
from services.user_agents import HONEST_USER_AGENT

# (plugin, entry path, feed content, page served). Hosts come from the plugin, so no site is named here. A page is given where a plugin only
# goes on to its HEAD request after a successful GET.
CASES = [
    (plugins.WordPressComicPlugin, "/comic/post/", None, ""),
    (plugins.TheRockCocksPlugin, "/post/", '<img src="https://{host}/comicsthumbs/1.png">', ""),
    (plugins.PennyArcadePlugin, "/comic/post", None, ""),
    (plugins.MisfilePlugin, "/post/", None, ""),
    (plugins.JohnnyWanderPlugin, "/comic/post", None, ""),
    (plugins.OglafPlugin, "/post/", None, ""),
    (plugins.WinPenPackPlugin, "/post/", None, ""),
    (plugins.AnalogueLeadImagePlugin, "/post/", None, ""),
]
HEAD_USERS = {plugins.TheRockCocksPlugin, plugins.OglafPlugin}


@pytest.mark.parametrize(("plugin", "path", "content", "page"), CASES, ids=[case[0].__name__ for case in CASES])
def test_every_request_sends_the_honest_user_agent(monkeypatch, plugin, path, content, page):
    sent: list[tuple[str, str | None]] = []

    def recorder(method):
        def fake(*args, **kwargs):
            sent.append((method, (kwargs.get("headers") or {}).get("User-Agent")))
            return SimpleNamespace(status_code=404, headers={}, text=page, raise_for_status=lambda: None)

        return fake

    monkeypatch.setattr(url_guard, "safe_get", recorder("get"))
    monkeypatch.setattr(url_guard, "safe_head", recorder("head"))
    monkeypatch.setattr(plugins, "is_safe_outbound_url", lambda url: True)
    plugins._OGLAF_COMIC_ACCESSIBLE.clear()
    host = getattr(plugin, "host", None) or plugin.host_contains[0]
    html = content.format(host=host) if content else None
    plugin().fallback_lead_image_url(entry_link=f"https://{host}{path}", content_html=html, summary=None)
    assert {agent for _, agent in sent} == {HONEST_USER_AGENT}
    assert ("head" in {method for method, _ in sent}) is (plugin in HEAD_USERS)
