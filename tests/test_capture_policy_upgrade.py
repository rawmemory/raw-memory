"""From explicit source selection to device delivery, including previous installs."""

import json

import pytest

from context_collectors.chat import load_chat_allowlist, parse_pasted_chat_text, save_chat_allowlist
from context_collectors.runtime import HttpHubSink

MESSAGE = "[2026-06-21 13:20] Ada: Plan changed to Friday in Ginkgo Grove."


def _paste(config, **extra):
    return parse_pasted_chat_text(
        MESSAGE, session_name="Orchid team", session_id="orchid", allowlist=config, **extra,
    )


@pytest.mark.parametrize("rule", [
    {"exclude_sessions": ["Orchid"]},
    {"exclude_sessions": ["orchid Team"]},
    {"session_tiers": {"Orchid": "local_only"}},
    {"session_tiers": {"orchid team": "local_only", "orchid": "shareable"}},
    {"exclude_sessions": ["canonical"], "session_aliases": {"orchid": "canonical"}},
    {"allow_sessions": ["orchid"], "default_allowed_tier": "local_only"},
])
def test_chat_exclusions_precede_mapping_and_old_grants(tmp_path, rule):
    path = tmp_path / "chat_allowlist.json"
    save_chat_allowlist(path, {**rule, "project_map": {"orchid": "orchid"}})
    assert not _paste(load_chat_allowlist(path), project="explicit")
    assert _paste(load_chat_allowlist(None))[0].privacy.device_bound


def test_chat_policy_migrates_capture_scope_without_enabling_more_sources(tmp_path):
    path = tmp_path / "chat_allowlist.json"
    path.write_text(json.dumps({
        "ocr_capture_all_local_only": True, "notif_capture_all_local_only": False,
        "project_map": {"orchid": "salon"}, "allow_sessions": ["unrelated"],
    }))
    cfg = load_chat_allowlist(path)
    assert cfg["ocr_capture_all"] and not cfg["notif_capture_all"]
    assert not cfg["ambient_ocr_enabled"] and not cfg["ambient_notif_enabled"]
    save_chat_allowlist(path, cfg)
    assert "_all_local_only" not in path.read_text()
    [event] = _paste(load_chat_allowlist(path))
    assert event.project == "salon"
    assert event.privacy.device_bound and event.privacy.tier == "shareable"


@pytest.mark.parametrize("invalid", ['{"exclude_sessions":false}', "{", '{"notif_capture_all":"yes"}'])
def test_unreadable_policy_cannot_silently_reenable_capture(tmp_path, invalid):
    path = tmp_path / "chat_allowlist.json"
    path.write_text(invalid)
    config = load_chat_allowlist(path)
    assert config["config_error"]
    with pytest.raises(ValueError):
        _paste(config)
    with pytest.raises(ValueError):
        save_chat_allowlist(path, config)
    assert path.read_text() == invalid


def test_offline_retry_requires_local_hub_capability_on_every_delivery(tmp_path, monkeypatch):
    sink = HttpHubSink("http://127.0.0.1:8765", spool_dir=tmp_path)
    seen = []
    support = {"device_bound_supported": 1}

    def request(method, path, body):
        seen.append((method, path))
        if method == "GET":
            return support
        assert body["events"][0]["privacy"]["device_bound"] is True
        return {"created": 1}

    monkeypatch.setattr(sink, "_request_json", request)
    assert sink.emit_batch("chat", _paste(None))["spooled"] == 1
    assert not sink.drain_spool("chat")
    support.update(device_bound_supported=True)
    assert sink.drain_spool("chat") == 1
    assert not sink.drain_spool("chat")
    assert seen == [("GET", "/api/v2/health")] * 3 + [("POST", "/api/v2/events/batch")]
    remote = HttpHubSink("https://example.invalid")
    monkeypatch.setattr(remote, "_request_json", lambda *_: pytest.fail("must not leave loopback"))
    with pytest.raises(OSError):
        remote.emit_batch("chat", _paste(None))
