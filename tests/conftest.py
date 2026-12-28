"""Explicit, isolated connections for tests which simulate installed Agent CLIs."""

from pathlib import Path

import pytest


@pytest.fixture
def use_default_agent_home(tmp_path, monkeypatch):
    """Select a disposable home without inheriting another home's Agent profiles."""
    from context_eval.agent_connect import _PROFILE_DIRS

    def select(home: Path) -> None:
        assert home.resolve().is_relative_to(tmp_path.resolve())
        monkeypatch.setenv("HOME", str(home))
        for variable, *_ in _PROFILE_DIRS.values():
            monkeypatch.delenv(variable, raising=False)
        monkeypatch.delenv("CONTEXT_HUB_WORKBENCH_URL", raising=False)

    return select


@pytest.fixture
def connect_test_agents(tmp_path, use_default_agent_home):
    from context_eval.agent_connect import install_agent_mcp

    def connect(library: Path, *clients: str) -> None:
        assert library.resolve().is_relative_to(tmp_path.resolve())
        home = tmp_path / f"home-for-{library.name}"
        home.mkdir(exist_ok=True)
        use_default_agent_home(home)
        for client in clients:
            install_agent_mcp(client, home_dir=home, data_dir=library, mode="lite")

    return connect
