"""Exercise correlation through both installed batch handlers with synthetic events."""

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.api import create_app
from context_hub.delivery_witness import HEADER, observe_delivery
from context_hub.models import now_ms

SOURCE = "tasks.synthetic"
CONNECTOR = "rawmemory-connector-synthetic"
PATH = "/api/v2/events/batch"
ONE = {"submitted": 1, "created": 1, "updated": 0, "existing": 0, "deleted_skipped": 0}


@pytest.fixture(params=("hub", "workbench"))
def receiver(request, tmp_path, monkeypatch):
    root = tmp_path / "hub"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAW_MEMORY_DATA_DIR", str(root))
    if request.param == "hub":
        app = create_app(root)
    else:
        app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    with TestClient(app) as client:
        yield root, client


def _batch():
    return {"events": [{
        "source": SOURCE, "kind": "note", "t_start": now_ms(),
        "provenance": {"connector": CONNECTOR, "source_id": "fixture-item"},
        "content": {"text": "Synthetic delivery test."},
        "privacy": {"tier": "local_only"},
    }]}


def test_run_header_neither_grants_access_nor_certifies_replay(receiver):
    root, client = receiver
    env, body = {}, _batch()
    with observe_delivery(root, SOURCE, CONNECTOR, env) as denied:
        header = {HEADER: env["RAW_MEMORY_CAPTURE_RUN"]}
        resp = client.post(PATH, headers={**header, "Origin": "null"}, json=body)
        assert resp.status_code == 403
        if hasattr(client.app.state, "agent_token"):
            auth = "Bearer " + client.app.state.agent_token
            resp = client.post(PATH, headers={**header, "Authorization": auth}, json=body)
            assert resp.status_code == 403
    assert denied.result(ONE) == "unobserved" and not env

    with observe_delivery(root, SOURCE, CONNECTOR, env) as accepted:
        tag = env["RAW_MEMORY_CAPTURE_RUN"]
        resp = client.post(PATH, headers={HEADER: tag}, json=body)
        assert resp.status_code == 201 and resp.json()["created"] == 1
        assert tag not in resp.text
        assert accepted.result(ONE) == "unobserved"
        again = client.post(PATH, headers={HEADER: tag}, json=body)
        assert again.status_code == 201 and again.json()["existing"] == 1
    totals = {**ONE, "submitted": 2, "existing": 1}
    assert accepted.result(totals) == "matched" and not env
    assert accepted.result(ONE) == "mismatch"

    with observe_delivery(root, SOURCE, CONNECTOR, env) as next_run:
        assert env["RAW_MEMORY_CAPTURE_RUN"] != tag
        replay = client.post(PATH, headers={HEADER: tag}, json=body)
        assert replay.status_code == 201 and replay.json()["existing"] == 1
    assert next_run.result({**ONE, "created": 0, "existing": 1}) == "unobserved"
    assert accepted.result(totals) == "matched"


@pytest.mark.parametrize("wrong", ["root", "source", "connector"])
def test_matching_totals_in_another_scope_are_rejected(receiver, wrong):
    root, client = receiver
    scope = {"root": root, "source": SOURCE, "connector": CONNECTOR}
    scope[wrong] = root / "other" if wrong == "root" else "other"
    env = {}
    with observe_delivery(**scope, env=env) as observed:
        resp = client.post(PATH, headers={HEADER: env["RAW_MEMORY_CAPTURE_RUN"]}, json=_batch())
        assert resp.status_code == 201 and resp.json()["created"] == 1
    assert observed.result(ONE) == "mismatch"
