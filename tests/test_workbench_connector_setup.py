"""Owner Workbench connection flows with synthetic sources. No active agent or installed app."""

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app


def test_bundled_mount_and_owner_workbench_refresh(tmp_path):
    selected = tmp_path / "selected"
    selected.mkdir()
    app = create_workbench_app(tmp_path / "test-hub", enable_plugin_scheduler=False, allow_collector_probes=False)
    endpoint = "/api/plugins/bundled"
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        def source():
            return next(
                item for item in client.get(endpoint).json()["items"] if item["source_namespace"] == "files.local"
            )

        connector = source()
        assert connector["available"] and not connector["installed"]
        connect = f"{endpoint}/{connector['id']}/connect"
        payload = {"confirm": True, "config": {"watch_paths": [str(selected)]}}
        for origin in ["https://example.invalid", "chrome-extension://" + "a" * 32]:
            headers = {"Origin": origin}
            assert client.get(endpoint, headers=headers).status_code == 403
            assert client.post(connect, headers=headers, json=payload).status_code == 403

        assert client.post(connect, json={"config": payload["config"]}).status_code == 400
        assert client.post(connect, json={"confirm": True, "config": {}}).status_code == 422
        assert source() == connector
        assert not client.get("/api/plugins").json()["plugins"]
        result = client.post(connect, json=payload)
        assert result.status_code == 200 and result.json()["enabled"]
        assert source()["installed"] and source()["enabled"]
        [installed] = client.get("/api/plugins").json()["plugins"]
        assert installed["id"] == connector["id"] and installed["enabled"]
        assert not installed.get("last_run")
        assert client.post(connect, json=payload).status_code == 409
