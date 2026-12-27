"""Owner-only recovery states are distinct from evidence that content arrived."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat.web_capture import WEB_HOSTS
from context_collectors.registry import builtin_modules_config_path, set_builtin_module_config
from context_eval.plugin_manager import PluginManager
from context_eval.workbench import create_workbench_app
from context_eval.workbench_capture_recovery import capture_conditions

END = 1_800_000_000_000
HEALTH = "/api/todos/sources/health"
OWNER = {"X-Raw-Memory-Workbench": "todos"}


def sensor(**changes):
    return {
        "enabled": True,
        "source_namespace": "im.fixture",
        "daemon_status": {"configured": True, "running": True, "started_at_ms": END - 500},
        "sensor_status": {
            "notif_attached": True,
            "notif_subscription_count": 2,
            "notif_state": "attached",
            "accessibility_trusted": True,
            "heartbeat_at_ms": END - 1,
            "arbitrary": "private",
            **changes,
        },
    }


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, "attached"),
        ({"notif_subscription_count": 0}, "unverified"),
        ({"notif_subscription_count": True}, "unverified"),
        ({"notif_subscription_count": 4}, "unverified"),
        ({"notif_attached": False}, "unverified"),
        ({"accessibility_trusted": False}, "accessibility_denied"),
        ({"accessibility_trusted": False, "notif_state": "no_scope"}, "no_scope"),
        ({"notif_state": "no_scope"}, "no_scope"),
        ({"notif_state": "private"}, "unverified"),
        ({"notif_state": ["private"]}, "unverified"),
        ({"notif_state": "center_unavailable"}, "center_unavailable"),
        ({"paused": True}, "paused"),
        ({"heartbeat_at_ms": END - 120_000}, "stale"),
        ({"heartbeat_at_ms": END - 501}, "stale"),
        ({"heartbeat_at_ms": END + 1}, "stale"),
        ({"heartbeat_at_ms": "private"}, "stale"),
    ],
)
def test_sensor_reports_no_private_fields(tmp_path, changes, expected):
    item = sensor(**changes)
    (state,) = capture_conditions(tmp_path, [item], END)["notifications"]
    assert state["state"] == expected
    assert "private" not in json.dumps(state)


def test_legacy_notification_never_confirms_delivery(tmp_path):
    item = sensor()
    item["sensor_status"].pop("notif_state")
    item["sensor_status"].pop("notif_subscription_count")

    def state():
        return capture_conditions(tmp_path, [item], END)["notifications"][0]["state"]

    assert state() == "unverified"
    item["sensor_status"].update(notif_attached=False)
    assert state() == "detached"
    item["sensor_status"].update(accessibility_trusted=False)
    assert state() == "accessibility_denied"
    item["enabled"] = False
    assert state() == "disabled"
    (tmp_path / "privacy_pause.json").write_text('{"paused":true}')
    assert state() == "disabled"
    item["enabled"] = True
    assert state() == "paused"


def test_owner_heartbeat_whitelist(tmp_path, monkeypatch):
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    item = sensor(
        notif_state="registration_failed", notif_attached=False, notif_subscription_count=0
    )
    now = time.time_ns() // 1_000_000
    doc = item.pop("sensor_status")
    item["id"] = "rawmemory-connector-example"
    item["daemon_status"]["started_at_ms"] = now - 10_000
    doc.update(heartbeat_at_ms=now, notif_unavailable_since_ms=now - 1)
    folder = tmp_path / "plugin_state" / item["id"]
    folder.mkdir(parents=True)
    (folder / "daemon_health.json").write_text(json.dumps(doc))
    monkeypatch.setattr(PluginManager, "list_plugins_health_summary", lambda _: [item.copy()])
    with TestClient(app, base_url="http://127.0.0.1:18765") as client:
        assert client.get(HEALTH).status_code == 403
        resp = client.get(HEALTH, headers=OWNER)
        assert resp.status_code == 200
        assert "private" not in resp.text and item["id"] not in resp.text
        assert resp.json()["recovery"]["notifications"] == [
            {
                "source": "im.fixture",
                "state": "registration_failed",
                "since_ms": now - 1,
                "heartbeat_ms": now,
            }
        ]


def test_monitor_does_not_change_corrupt_settings(tmp_path):
    def config():
        return capture_conditions(tmp_path, [], END)

    extension = tmp_path / "ai_web_capture.json"
    assert config()["web"] == "unpaired"
    for bad in ("{", "[]", '{"extension_id":"invalid"}'):
        extension.write_text(bad)
        assert config()["web"] == "unavailable"
        assert extension.read_text() == bad
    builtin_modules_config_path(tmp_path).write_text('{"modules":{"window":{"enabled":"yes"}}}')
    assert config()["window"] == "unavailable"
    (tmp_path / "privacy_pause.json").write_text("not-json")
    assert config()["window"] == config()["web"] == "unavailable"
    assert len(list(tmp_path.iterdir())) == 3


def test_approval_and_history_are_distinct_from_live_capture(tmp_path):
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    endpoint = "/api/v2/ai-chat/capture"
    ext = "a" * 32
    origin = {"Origin": "chrome-extension://" + ext}
    check = {**origin, "x-rm-ai": "check"}
    pair = "/api/channels/ai_chat/extension"
    with TestClient(app, base_url="http://127.0.0.1:18765") as client:

        def health():
            result = client.get(HEALTH, headers=OWNER)
            assert result.status_code == 200
            assert ext not in result.text and "Synthetic" not in result.text
            return result.json()

        assert health()["recovery"]["web"] == "unpaired"
        assert client.post(endpoint, headers=check).status_code == 403
        assert client.post(pair, json={"extension_id": ext}).is_success
        assert client.post(endpoint, headers=check).json() == {"ready": True}
        assert health()["recovery"]["web"] == "approved"
        observed_at = time.time_ns() // 1_000_000 - 2000
        for key, hosts in WEB_HOSTS.items():
            packet = {
                "provider": key,
                "host": sorted(hosts)[0],
                "session": "example-session",
                "title": "Synthetic",
                "observed_at": observed_at,
                "incomplete": False,
                "turns": [
                    {"role": "user", "id": "q", "text": "Synthetic question", "index": 0},
                    {"role": "assistant", "id": "a", "text": "Synthetic answer", "index": 1},
                ],
            }
            for _ in range(2):
                result = client.post(endpoint, headers=origin, json=packet)
                assert result.is_success, result.text
            packet.update(session="past-session", history=True)
            assert client.post(endpoint, headers=origin, json=packet).is_success
        time.sleep(0.005)  # The snapshot excludes events created in its current millisecond.
        stats = health()
        assert {x["provider"] for x in stats["web"]} == set(WEB_HOSTS)
        assert all(x["turns"] == 4 for x in stats["web"])
        assert all(
            x["live_turns"] == 2 and x["last_live_ms"] == observed_at for x in stats["channels"]
        )
        set_builtin_module_config(tmp_path, "ai_chat", enabled=False)
        assert health()["recovery"]["web"] == "disabled"
        assert client.post(endpoint, headers=check).status_code == 403
        (tmp_path / "privacy_pause.json").write_text('{"paused":true}')
        assert health()["recovery"]["web"] == "disabled"
        set_builtin_module_config(tmp_path, "ai_chat", enabled=True)
        assert health()["recovery"]["web"] == "paused"
        assert client.post(endpoint, headers=check).status_code == 423
        (tmp_path / "privacy_pause.json").unlink()
        set_builtin_module_config(tmp_path, "ai_chat", enabled=True)
        assert client.post(pair, json={"extension_id": ""}).is_success
        assert health()["recovery"]["web"] == "unpaired"
        assert client.post(endpoint, headers=check).status_code == 403


def test_old_or_stopped_process_must_not_report_attachment(tmp_path):
    item = sensor()
    item["daemon_status"]["running"] = False
    assert capture_conditions(tmp_path, [item], END)["notifications"][0]["state"] == "stale"
    item["daemon_status"]["running"] = True
    item["installed_at_ms"] = END
    assert capture_conditions(tmp_path, [item], END)["notifications"][0]["state"] == "stale"
    item["installed_at_ms"] = END - 300
    item["sensor_status"].update(
        notif_state="registration_failed", notif_unavailable_since_ms=END - 301
    )
    assert "since_ms" not in capture_conditions(tmp_path, [item], END)["notifications"][0]
