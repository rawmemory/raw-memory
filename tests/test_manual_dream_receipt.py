"""A new curation run never borrows an old receipt on the onboarding page."""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from context_eval import workbench_dream
from context_eval.workbench import create_workbench_app


def test_manual_receipt_has_identity_and_no_content(tmp_path, monkeypatch):
    finish = threading.Event()

    def fake_run(*_, **__):
        assert finish.wait(10)
        return {"ok": True, "status": "succeeded", "run": {"memories_added": 2, "decisions_added": 1,
                                                           "notes": "private narrative"}}

    monkeypatch.setattr(workbench_dream, "run_daily_dream", fake_run)
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False, ui_nudges_home_dir=tmp_path)
    with TestClient(app) as client:
        base = "/api/v1/dream"

        def receipt():
            response = client.get(base + "/manual-progress")
            assert response.is_success
            assert "private narrative" not in response.text
            return response.json()

        def last():
            until = time.monotonic() + 5
            while time.monotonic() < until:
                data = receipt()
                if not data["running_now"]:
                    return data
                time.sleep(0.01)
            raise AssertionError("Manual request did not finish")

        assert receipt()["manual_request_id"] is None
        run = client.post(base + "/run-now", json={"force": True}).json()
        try:
            first = receipt()
            assert first["running_now"] and first["manual_request_id"] == run["manual_request_id"]
            assert first["status"] is None
            assert not client.post(base + "/run-now", json={}).json()["accepted"]
        finally:
            finish.set()
        data = last()
        assert data == {
            "manual_request_id": run["manual_request_id"], "status": "succeeded", "running_now": False,
            "memories_added": 2, "decisions_added": 1,
        }

        def failed(*_, **__):
            raise RuntimeError("private narrative")

        monkeypatch.setattr(workbench_dream, "run_daily_dream", failed)
        retry = client.post(base + "/run-now", json={}).json()
        assert retry["manual_request_id"] != run["manual_request_id"]
        after = last()
        assert after["status"] == "failed" and after["memories_added"] == 0
        assert after["manual_request_id"] == retry["manual_request_id"]
        assert client.get(base + "/manual-progress", headers={"Origin": "https://example.org"}).status_code == 403
