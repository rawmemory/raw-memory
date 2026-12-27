"""Explicit, isolated connections for tests which simulate installed Agent CLIs."""

from pathlib import Path

import pytest


@pytest.fixture
def connect_test_agents(tmp_path, monkeypatch):
    from context_eval.agent_connect import _PROFILE_DIRS, install_agent_mcp

    def connect(library: Path, *clients: str) -> None:
        assert library.resolve().is_relative_to(tmp_path.resolve())
        home = tmp_path / f"home-for-{library.name}"
        home.mkdir(exist_ok=True)
        monkeypatch.setenv("HOME", str(home))
        # This fixture switches to its own home. A profile from the prior
        # home must never redirect the synthetic client's settings.
        for variable, *_ in _PROFILE_DIRS.values():
            monkeypatch.delenv(variable, raising=False)
        monkeypatch.delenv("CONTEXT_HUB_WORKBENCH_URL", raising=False)
        for client in clients:
            install_agent_mcp(client, home_dir=home, data_dir=library, mode="lite")

    return connect
