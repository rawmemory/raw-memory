"""Wave 3E-1 (C14) backend capture security, pairing, CORS preflight, and withdrawal tests."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_collectors.registry import set_builtin_module_config
from context_eval.security import _EXTENSION_ALLOWED_ENDPOINTS
from context_eval.workbench import create_workbench_app
from context_hub.models import now_ms
from context_hub.store import HubStore

BASE = "/api/channels/ai_chat/"
EXT_ROUTE = BASE + "extension"
CAPTURE = "/api/v2/ai-chat/capture"
EXT_ID = "a" * 16 + "p" * 16
OTHER_EXT_ID = "b" * 32
EXT_ORIGIN = "chrome-extension://" + EXT_ID
OTHER_ORIGIN = "chrome-extension://" + OTHER_EXT_ID
EXT_HEADERS = {"Origin": EXT_ORIGIN}
PROBE_HEADERS = {**EXT_HEADERS, "X-RM-AI": "check"}
TIME = 1_740_000_000_000
_ASSETS_DIR = Path(__file__).resolve().parents[1] / "packages/eval/src/context_eval/workbench_assets"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))


def _approve(client: TestClient, ext_id: str = EXT_ID) -> None:
    res = client.post(EXT_ROUTE, json={"extension_id": ext_id})
    assert res.status_code == 200, res.text
    assert res.json() == {"extension_id": ext_id}


def _observation(**overrides) -> dict:
    base = {
        "provider": "chatgpt",
        "session": "c14-sample",
        "host": "chatgpt.com",
        "observed_at": TIME,
        "title": "Wave 3E security check",
        "incomplete": False,
        "turns": [
            {"role": "user", "id": "turn-q1", "text": "What is the kite color?", "index": 0},
            {"role": "assistant", "id": "turn-a1", "text": "Vermilion.", "index": 1},
        ],
    }
    base.update(overrides)
    return base


def test_cors_preflight_allow_and_deny_preserves_pr109_hardening(client: TestClient):
    assert ("POST", CAPTURE) in _EXTENSION_ALLOWED_ENDPOINTS
    assert ("GET", CAPTURE) not in _EXTENSION_ALLOWED_ENDPOINTS
    assert ("GET", EXT_ROUTE) not in _EXTENSION_ALLOWED_ENDPOINTS
    assert ("POST", EXT_ROUTE) not in _EXTENSION_ALLOWED_ENDPOINTS

    # Allowed preflight: chrome-extension + POST on /api/v2/ai-chat/capture
    ok_preflight = client.options(
        CAPTURE,
        headers={
            "Origin": EXT_ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-rm-ai,x-rm-ai-last-observed",
        },
    )
    assert ok_preflight.status_code == 200
    assert ok_preflight.headers.get("access-control-allow-origin") == EXT_ORIGIN

    # PR #109 hardening: disallowed Access-Control-Request-Method must be rejected (403)
    for bad_method in ("GET", "DELETE", "PUT", "PATCH"):
        denied = client.options(
            CAPTURE,
            headers={
                "Origin": EXT_ORIGIN,
                "Access-Control-Request-Method": bad_method,
            },
        )
        assert denied.status_code == 403, f"expected 403 for preflight {bad_method}"

    # Direct wrong method from extension origin must be rejected (403)
    assert client.get(CAPTURE, headers=EXT_HEADERS).status_code == 403

    # Non-extension / null cross-origin preflights must be rejected (403)
    for bad_origin in ("https://chatgpt.com", "https://evil.example", "null"):
        res = client.options(
            CAPTURE,
            headers={
                "Origin": bad_origin,
                "Access-Control-Request-Method": "POST",
            },
        )
        assert res.status_code == 403

    # Extension origin cannot preflight or access owner-only extension pairing endpoint
    assert (
        client.options(
            EXT_ROUTE,
            headers={"Origin": EXT_ORIGIN, "Access-Control-Request-Method": "POST"},
        ).status_code
        == 403
    )
    assert client.get(EXT_ROUTE, headers=EXT_HEADERS).status_code == 403
    assert (
        client.post(EXT_ROUTE, headers=EXT_HEADERS, json={"extension_id": EXT_ID}).status_code
        == 403
    )

    # DNS rebinding Host guard remains enforced
    assert (
        client.post(
            CAPTURE,
            headers={**PROBE_HEADERS, "Host": "attacker.example:8765"},
        ).status_code
        == 403
    )
    assert client.get(EXT_ROUTE, headers={"Host": "attacker.example:8765"}).status_code == 403


def test_owner_extension_id_validation_persistence_and_corrupt_recovery(
    client: TestClient, tmp_path: Path
):
    assert client.get(EXT_ROUTE).json() == {"extension_id": ""}

    # Non-loopback & null origins cannot read or configure owner pairing
    for origin in ("null", "https://chatgpt.com", EXT_ORIGIN):
        assert client.get(EXT_ROUTE, headers={"Origin": origin}).status_code == 403
        assert (
            client.post(
                EXT_ROUTE, headers={"Origin": origin}, json={"extension_id": EXT_ID}
            ).status_code
            == 403
        )

    # Invalid [a-p]{32} formats return 400
    for bad_id in (
        "q" * 32,
        "z" * 32,
        "A" * 32,
        "a" * 31,
        "a" * 33,
        "a" * 32 + "\n",
        "0" * 32,
        " " + "a" * 31,
    ):
        assert client.post(EXT_ROUTE, json={"extension_id": bad_id}).status_code == 400

    # Strict Pydantic schema rejects extra fields and non-strings (422)
    assert client.post(EXT_ROUTE, json={"extension_id": 12345}).status_code == 422
    assert (
        client.post(EXT_ROUTE, json={"extension_id": EXT_ID, "extra": True}).status_code == 422
    )

    # Valid pairing persists with private file mode 0o600
    _approve(client, EXT_ID)
    policy = tmp_path / "ai_web_capture.json"
    assert policy.is_file()
    assert stat.S_IMODE(policy.stat().st_mode) == 0o600
    assert json.loads(policy.read_text(encoding="utf-8")) == {"extension_id": EXT_ID}
    assert client.get(EXT_ROUTE).json() == {"extension_id": EXT_ID}

    # Revocation via empty string clears allowlist
    _approve(client, "")
    assert client.get(EXT_ROUTE).json() == {"extension_id": ""}
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 403

    # Corrupt JSON fails closed with 503 + backup, and explicit owner write repairs it
    policy.write_text("{not-json", encoding="utf-8")
    assert client.get(EXT_ROUTE).status_code == 503
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 503
    assert list(tmp_path.glob("ai_web_capture.json.corrupt-*"))
    _approve(client, EXT_ID)
    assert client.post(CAPTURE, headers=PROBE_HEADERS).json() == {"ready": True}

    # Valid JSON with invalid stored extension_id also fails closed with 503 + backup
    policy.write_text(json.dumps({"extension_id": "z" * 32}), encoding="utf-8")
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 503
    _approve(client, EXT_ID)

    # Symlink policy fails closed with 503
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"extension_id": EXT_ID}), encoding="utf-8")
    policy.unlink()
    policy.symlink_to(target)
    assert client.get(EXT_ROUTE).status_code == 503
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 503


def test_probe_privacy_pause_builtin_disabled_and_unpermitted_origin(
    client: TestClient, tmp_path: Path
):
    # Unpaired -> 403
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 403
    assert client.post(CAPTURE, headers=EXT_HEADERS, json=_observation()).status_code == 403

    # Unpermitted origin while paused must STILL return 403 (no pause-state oracle)
    pause_path = tmp_path / "privacy_pause.json"
    pause_path.write_text(json.dumps({"paused": True}), encoding="utf-8")
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 403
    pause_path.unlink()

    _approve(client, EXT_ID)
    assert client.post(CAPTURE, headers=PROBE_HEADERS).json() == {"ready": True}
    assert client.post(CAPTURE, headers={**EXT_HEADERS, "x-rm-ai": "check"}).json() == {
        "ready": True
    }

    # Unpermitted origins (different extension, moz-extension, loopback, webpage, missing) -> 403
    for bad_origin in (
        OTHER_ORIGIN,
        "chrome-extension://" + EXT_ID.upper(),
        "moz-extension://12345678-1234-1234-1234-1234567890ab",
        "http://127.0.0.1:8765",
        "http://localhost:8765",
        "https://chatgpt.com",
        "null",
    ):
        assert (
            client.post(CAPTURE, headers={"Origin": bad_origin, "X-RM-AI": "check"}).status_code
            == 403
        )
        assert (
            client.post(CAPTURE, headers={"Origin": bad_origin}, json=_observation()).status_code
            == 403
        )
    assert client.post(CAPTURE, json=_observation()).status_code == 403

    # Privacy pause (boolean schema) -> 423 on probe and capture
    pause_path.write_text(json.dumps({"paused": True}), encoding="utf-8")
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 423
    assert client.post(CAPTURE, headers=EXT_HEADERS, json=_observation()).status_code == 423

    # Privacy pause (RawMemoryApp menu-bar paused_until_ms schema via is_capture_privacy_paused) -> 423
    pause_path.write_text(
        json.dumps({"paused_until_ms": now_ms() + 60_000, "updated_at_ms": now_ms()}),
        encoding="utf-8",
    )
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 423
    assert client.post(CAPTURE, headers=EXT_HEADERS, json=_observation()).status_code == 423

    # Corrupt privacy_pause.json fails closed -> 423
    pause_path.write_text("{corrupt", encoding="utf-8")
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 423

    # Expired pause restores readiness
    pause_path.write_text(
        json.dumps({"paused_until_ms": now_ms() - 60_000, "updated_at_ms": now_ms() - 120_000}),
        encoding="utf-8",
    )
    assert client.post(CAPTURE, headers=PROBE_HEADERS).json() == {"ready": True}

    # Builtin ai_chat disabled -> 403 on probe and capture
    set_builtin_module_config(tmp_path, "ai_chat", enabled=False)
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 403
    assert client.post(CAPTURE, headers=EXT_HEADERS, json=_observation()).status_code == 403

    # Re-enabling restores readiness
    set_builtin_module_config(tmp_path, "ai_chat", enabled=True)
    assert client.post(CAPTURE, headers=PROBE_HEADERS).json() == {"ready": True}

    # Corrupt builtin_modules_config.json fails closed -> 403
    (tmp_path / "builtin_modules_config.json").write_text("{broken", encoding="utf-8")
    assert client.post(CAPTURE, headers=PROBE_HEADERS).status_code == 403
    assert client.post(CAPTURE, headers=EXT_HEADERS, json=_observation()).status_code == 403
    assert client.get(BASE + "sessions").json()["total_turns"] == 0


def test_content_type_size_cap_and_payload_validation(client: TestClient, tmp_path: Path):
    _approve(client, EXT_ID)

    # Non-JSON content types -> 415
    assert client.post(CAPTURE, headers=EXT_HEADERS, content=b"{}").status_code == 415
    assert (
        client.post(
            CAPTURE,
            headers={**EXT_HEADERS, "Content-Type": "text/plain"},
            content=json.dumps(_observation()).encode(),
        ).status_code
        == 415
    )
    assert (
        client.post(
            CAPTURE,
            headers={**EXT_HEADERS, "Content-Type": "application/octet-stream"},
            content=json.dumps(_observation()).encode(),
        ).status_code
        == 415
    )

    # Oversized payload (> 2_000_000 bytes) -> 413
    assert (
        client.post(
            CAPTURE,
            headers={**EXT_HEADERS, "Content-Type": "application/json"},
            content=b" " * 2_000_001,
        ).status_code
        == 413
    )

    # Charset parameter on application/json is accepted
    res = client.post(
        CAPTURE,
        headers={**EXT_HEADERS, "Content-Type": "application/json; charset=utf-8"},
        content=json.dumps(_observation()).encode(),
    )
    assert res.status_code == 200
    assert res.json() == {"accepted": 2, "filtered": 0}

    # Invalid observation never echoes turn content back in response body
    bad = _observation(turns=[{"role": "system", "id": "bad", "text": "SECRET-MARKER-99", "index": 0}])
    err = client.post(CAPTURE, headers=EXT_HEADERS, json=bad)
    assert err.status_code == 422
    assert "SECRET-MARKER-99" not in err.text

    # Empty whitespace-only observation -> 422
    empty = _observation(turns=[{"role": "user", "id": "ws", "text": "   \n\t  ", "index": 0}])
    assert client.post(CAPTURE, headers=EXT_HEADERS, json=empty).status_code == 422

    # Invalid X-RM-AI-Last-Observed -> 422/400
    for bad_ts in ("0", "-1", "abc", str(TIME - 1), "253402300799999"):
        r = client.post(
            CAPTURE,
            headers={**EXT_HEADERS, "X-RM-AI-Last-Observed": bad_ts},
            json=_observation(),
        )
        assert r.status_code in (400, 422)

    # Blocked domain in browser_config.json -> 403
    (tmp_path / "browser_config.json").write_text(
        json.dumps({"blocked_domains": ["chatgpt.com"]}), encoding="utf-8"
    )
    assert client.post(CAPTURE, headers=EXT_HEADERS, json=_observation()).status_code == 403


def test_aggregate_only_receipt_persistence_and_55db5ed_withdrawn_keys(
    client: TestClient, tmp_path: Path
):
    _approve(client, EXT_ID)
    batch = _observation(history=True)
    res = client.post(CAPTURE, headers=EXT_HEADERS, json=batch)
    assert res.status_code == 200
    receipt = res.json()
    # Strictly aggregate-only receipt: ZERO per-item IDs or turn details
    assert set(receipt.keys()) == {"accepted", "filtered"}
    assert receipt == {"accepted": 2, "filtered": 0}
    assert "turn-q1" not in res.text
    assert "turn-a1" not in res.text
    assert "c14-sample" not in res.text
    assert "Vermilion" not in res.text

    # The extension receives aggregate counts. Agent reads stay on this device.
    thread = BASE + "session/web~chatgpt~c14-sample/turns"
    turns = client.get(thread).json()["turns"]
    assert len(turns) == 2
    assert [t["body_text"] for t in turns] == ["What is the kite color?", "Vermilion."]
    assert all(t["privacy_tier"] == "shareable" for t in turns)

    store = HubStore(tmp_path)
    try:
        assert {r["id"] for r in store.list_raw(agent=True)} == {t["id"] for t in turns}
        owner_rows = store.list_raw(agent=False)
        assert len(owner_rows) == 2
        assert all(row["privacy"]["tier"] == "shareable" and row["privacy"]["device_bound"] for row in owner_rows)

        # Withdraw first turn -> must record 55db5ed withdrawal tombstones in ai_withdrawn_keys
        withdrawn_id = turns[0]["id"]
        store.delete_raw(withdrawn_id)
        assert [r["id"] for r in store.list_raw(agent=True)] == [turns[1]["id"]]
        with store._tx(False) as db:
            tombstone_count = db.execute("SELECT COUNT(*) FROM ai_withdrawn_keys").fetchone()[0]
        assert tombstone_count >= 1
    finally:
        store.close()

    # Rebuild SQLite from L0 raw files to prove withdrawal tombstones persist across rebuilds
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"hub.sqlite3{suffix}").unlink(missing_ok=True)
    rebuilt = HubStore(tmp_path)
    try:
        assert rebuilt.rebuild_from_l0()["restored_raw_events"] == 1
    finally:
        rebuilt.close()

    # Replaying via history capture skips withdrawn turn + whitespace turn in aggregate count only
    replay_client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    replay = _observation(
        history=True,
        observed_at=TIME + 1000,
        turns=[
            *batch["turns"],
            {"role": "user", "id": "turn-ws", "text": "   ", "index": 2},
        ],
    )
    replay_res = replay_client.post(CAPTURE, headers=EXT_HEADERS, json=replay)
    assert replay_res.status_code == 200
    assert replay_res.json() == {"accepted": 3, "filtered": 2}
    assert set(replay_res.json().keys()) == {"accepted", "filtered"}
    assert withdrawn_id not in replay_res.text

    # Replaying via live capture keeps deletion opaque and still never revives withdrawn turn
    live_replay = replay_client.post(
        CAPTURE, headers=EXT_HEADERS, json=_observation(history=False, observed_at=TIME + 2000)
    )
    assert live_replay.status_code == 200
    assert live_replay.json() == {"accepted": 2, "filtered": 0}

    # Manual visible-chat-v1 import without native ID must ALSO respect the withdrawn web turn
    manual_file = json.dumps(
        {
            "schema": "visible-chat-v1",
            "provider": "chatgpt",
            "host": "chatgpt.com",
            "session": "c14-sample",
            "title": "Wave 3E security check",
            "observed_at": TIME + 3000,
            "turns": [
                {"role": "user", "text": "What is the kite color?"},
                {"role": "assistant", "text": "Vermilion."},
            ],
        }
    ).encode()
    manual_res = replay_client.post(
        BASE + "archive",
        headers={"Content-Type": "application/octet-stream"},
        content=manual_file,
    )
    assert manual_res.status_code == 200
    assert manual_res.json().get("deleted_skipped") == 1

    remaining = replay_client.get(thread).json()["turns"]
    assert len(remaining) == 1
    assert remaining[0]["body_text"] == "Vermilion."

    # Reverse 55db5ed direction: manual visible-chat-v1 turn withdrawn -> extension capture
    # with native ID MUST still skip it even after L0 rebuild
    manual_only = json.dumps(
        {
            "schema": "visible-chat-v1",
            "provider": "chatgpt",
            "host": "chatgpt.com",
            "session": "c14-manual-withdraw",
            "title": "Manual withdrawal check",
            "observed_at": TIME + 4000,
            "turns": [
                {"role": "user", "text": "Withdrawn manual prompt"},
                {"role": "assistant", "text": "Surviving manual reply"},
            ],
        }
    ).encode()
    imp = replay_client.post(
        BASE + "archive",
        headers={"Content-Type": "application/octet-stream"},
        content=manual_only,
    )
    assert imp.status_code == 200 and imp.json()["created"] == 2
    manual_thread = BASE + "session/web~chatgpt~c14-manual-withdraw/turns"
    manual_turns = replay_client.get(manual_thread).json()["turns"]
    store2 = HubStore(tmp_path)
    try:
        store2.delete_raw(manual_turns[0]["id"])
    finally:
        store2.close()
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"hub.sqlite3{suffix}").unlink(missing_ok=True)
    rebuilt2 = HubStore(tmp_path)
    try:
        rebuilt2.rebuild_from_l0()
    finally:
        rebuilt2.close()

    after_manual_client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    ext_retry = after_manual_client.post(
        CAPTURE,
        headers=EXT_HEADERS,
        json=_observation(
            session="c14-manual-withdraw",
            history=True,
            observed_at=TIME + 5000,
            turns=[
                {"role": "user", "id": "native-after-manual", "text": "Withdrawn manual prompt", "index": 0},
                {"role": "assistant", "id": "native-reply", "text": "Surviving manual reply", "index": 1},
            ],
        ),
    )
    assert ext_retry.status_code == 200
    assert ext_retry.json() == {"accepted": 2, "filtered": 1}
    final_manual_turns = after_manual_client.get(manual_thread).json()["turns"]
    assert [t["body_text"] for t in final_manual_turns] == ["Surviving manual reply"]


def test_channels_js_extension_pairing_ui_jsdom(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    modules = root / "extensions/browser/node_modules"
    if not (modules / "jsdom").is_dir():
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"], cwd=root, text=True
        ).strip()
        modules = (root / common).resolve().parent / "extensions/browser/node_modules"
    if not (modules / "jsdom").is_dir():
        pytest.skip("jsdom not installed in extensions/browser/node_modules")

    code = r"""
    const fs = require('node:fs');
    const assert = require('node:assert/strict');
    const {JSDOM} = require('jsdom');
    const win = new JSDOM('<main></main>', {runScripts:'outside-only'}).window;
    const host = win.document.querySelector('main');
    const calls = [];
    const toasts = [];
    let storedId = '';
    win.STATE = {aiShowSources: false};
    win.esc = s => String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
    win.showToast = msg => toasts.push(msg);
    win.eval(fs.readFileSync(process.argv[1],'utf8')+'\nwindow.bind=_bindChannelsEvents;window.panel=_aiWebPanel;window.act=_aiSourceAction;');
    win.renderChannels = () => { host.innerHTML = win.STATE.aiShowSources ? win.panel() : '<button data-ch-action="ai-sources">历史导入</button>'; };
    win.loadAIChatSessions = async () => {};
    win.fetch = async (url, opts) => {
        calls.push([url, opts?.method || 'GET', opts?.body || null]);
        if (url === '/api/channels/ai_chat/extension') {
            if (opts?.method === 'POST') {
                storedId = JSON.parse(opts.body).extension_id;
            }
            return {ok: true, status: 200, json: async () => ({extension_id: storedId})};
        }
        return {ok: false, status: 404, json: async () => ({})};
    };
    win.bind(host);
    win.renderChannels();
    const click = async (action) => {
        host.querySelector('[data-ch-action="'+action+'"]').click();
        await new Promise(r => setImmediate(r));
        await new Promise(r => setImmediate(r));
    };
    (async () => {
        // 1. Opening panel fetches GET /api/channels/ai_chat/extension
        await click('ai-sources');
        assert.deepEqual(calls[0], ['/api/channels/ai_chat/extension', 'GET', null]);
        assert(host.querySelector('#aiExtensionId'));
        assert(host.textContent.includes('尚未连接'));
        assert(!host.querySelector('[data-ch-action="ai-revoke"]'));
        // Archive controls remain intact
        assert(host.querySelector('#aiArchiveFile'));
        assert(host.querySelector('[data-ch-action="ai-compare"]'));
        assert(host.querySelector('[data-ch-action="ai-import"]'));

        // 2. Invalid ID is blocked client-side without issuing POST
        host.querySelector('#aiExtensionId').value = 'z'.repeat(32);
        await click('ai-approve');
        assert.equal(calls.length, 1);
        assert(toasts.length >= 1);

        // 3. Valid [a-p]{32} ID posts to /api/channels/ai_chat/extension and reveals revoke button
        const validId = 'a'.repeat(16) + 'p'.repeat(16);
        host.querySelector('#aiExtensionId').value = validId;
        await click('ai-approve');
        assert.deepEqual(calls[1], ['/api/channels/ai_chat/extension', 'POST', JSON.stringify({extension_id: validId})]);
        assert.equal(win.STATE.aiApprovedId, validId);
        assert(host.textContent.includes('已允许写入'));
        assert(host.querySelector('[data-ch-action="ai-revoke"]'));

        // 4. Revoke posts empty extension_id and clears UI state
        await click('ai-revoke');
        assert.deepEqual(calls[2], ['/api/channels/ai_chat/extension', 'POST', JSON.stringify({extension_id: ''})]);
        assert.equal(win.STATE.aiApprovedId, '');
        assert(host.textContent.includes('尚未连接'));
        assert(!host.querySelector('[data-ch-action="ai-revoke"]'));
        win.close();
    })().catch(err => { console.error(err); process.exitCode = 1; });
    """
    subprocess.run(
        ["node", "-e", code, str(_ASSETS_DIR / "channels.js")],
        check=True,
        cwd=tmp_path,
        env={**os.environ, "NODE_PATH": str(modules)},
        timeout=20,
    )
