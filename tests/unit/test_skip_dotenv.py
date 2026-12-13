"""LECTIO_SKIP_DOTENV keeps a throwaway instance (the browser tests) from picking up the developer's .env."""

from __future__ import annotations

import os

import main


def test_skip_dotenv_loads_nothing(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("LECTIO_DOTENV_PROBE=1\n")
    monkeypatch.delenv("LECTIO_DOTENV_PROBE", raising=False)
    monkeypatch.setenv("LECTIO_SKIP_DOTENV", "1")

    main._load_local_env(env_file)

    assert "LECTIO_DOTENV_PROBE" not in os.environ
