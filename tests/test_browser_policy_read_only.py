"""Read-only diagnostics must not mutate or hydrate a browser policy."""
from __future__ import annotations

import pytest

from context_hub import browser_ingest


@pytest.mark.parametrize("content", ["{", '["unit"]', '{"blocked_domains":false}', '{"sync_bookmarks":"yes"}'])
def test_read_only_policy_fails_closed_without_backups(tmp_path, content):
    config = tmp_path / "browser_config.json"
    assert browser_ingest.load_domain_policy(config, read_only=True) == {}
    config.write_text(content)
    assert browser_ingest.load_domain_policy(config, read_only=True) == {"config_error": True}
    assert list(tmp_path.iterdir()) == [config] and config.read_text() == content
    assert browser_ingest.load_domain_policy(config) == {"config_error": True}
    assert len(list(tmp_path.iterdir())) == 2


def test_read_only_policy_refuses_links_and_placeholders(tmp_path, monkeypatch):
    config = tmp_path / "browser_config.json"
    config.write_text('{"blocked_domains": ["example.org"]}')
    assert browser_ingest.load_domain_policy(config, read_only=True) == {"blocked_domains": ["example.org"]}

    def stop(*args, **kwargs):
        pytest.fail("attempted policy read")

    monkeypatch.setattr(browser_ingest, "read_json_dict_safe", stop)
    for name in ["link.json", "stub.icloud"]:
        path = tmp_path / name
        if name.endswith(".icloud"):
            path.touch()
        else:
            path.symlink_to(config)
        assert browser_ingest.load_domain_policy(path, read_only=True) == {"config_error": True}
