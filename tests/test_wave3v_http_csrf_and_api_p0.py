"""Wave 3V-1 adversarial security & performance regression suite.

Covers `#637` findings:
  - P0-1: Cross-port localhost CSRF & CORS simple Content-Type rejection on Workbench (:8765) and Hub (:8741)
  - P0-2: Standalone Hub non-loopback Origin role isolation & cross-extension revoke ownership/pairing guard
  - P0-3 & P2: Hub `GET /api/v2/curation/rules` agent_pause + exit redaction + source_path scrub,
               and agent write pause guard (423) on memories/decisions/curation commit
  - P1-6: Hub `GET /api/v2/context/health` auth, `.md`-only + byte cap on `GET /api/v2/markdown/file`,
          and sanitized 422 `RequestValidationError` responses
  - P1-7 & P2: `fidelity.py` B-tree-seekable indexed query plan & bounds, Workbench JSONL `flock`/`O_NOFOLLOW`/`0o600`
               and tail-bounded reads, payload/query bounds (`PluginUploadIn.content_b64`, `BatchIngestBody.events`,
               `AdjudicationIn`, `QueryFeedbackIn`, Hub `limit`/`offset`/`max_tokens`), and error/path scrubbing.

100% synthetic data only (zero raw secret literals, zero live DB writes).
"""

from __future__ import annotations

import hashlib
import json
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_eval.fidelity import inspect_compression_fidelity
from context_eval.workbench import (
    AdjudicationIn,
    QueryFeedbackIn,
    append_adjudication,
    append_query_feedback,
    create_workbench_app,
    load_adjudications,
    load_query_feedback,
)
from context_eval.workbench_channels_vault import PluginUploadIn
from context_hub import api as hub_api
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.api import create_app
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    Privacy,
    PrivacyRuleIn,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore


def _mv3_clip(
    visit: str,
    *,
    seq: int = 1,
    url: str = "https://docs.example.test/wave3v",
    text: str = "Synthetic MV3 clip paragraph for Wave 3V revoke tests.",
) -> dict[str, Any]:
    return {
        "source": "browser",
        "kind": "excerpt",
        "t_start": now_ms() - 5_000,
        "actor": "self",
        "content": {
            "title": "Synthetic Wave 3V Doc",
            "text": text,
            "url": url,
            "url_norm": url,
        },
        "context": {
            "capture_method": "mv3",
            "engine": "chromium",
            "visit_id": visit,
            "page_ref": "route-w3v",
            "capture_seq": seq,
            "parent_source_id": f"mv3:{visit}",
            "dwell_ms": 2000,
            "scroll_depth": 0.5,
        },
        "privacy": {"tier": "shareable"},
        "provenance": {
            "connector": "browser-mv3",
            "source_id": f"mv3:{visit}#ex-{seq}",
            "locator": url,
        },
    }


# ---------------------------------------------------------------------------
# P0-1: Cross-Port Localhost CSRF & CORS Simple Content-Type Guard
# ---------------------------------------------------------------------------


def test_p0_1_cross_port_localhost_csrf_blocked_on_hub_and_workbench(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_csrf"
    HubStore(hub_dir)
    hub_client = TestClient(create_app(hub_dir))
    wb_client = TestClient(create_workbench_app(hub_dir))

    cross_port_origins = (
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:8080",
        "http://[::1]:3000",
        "http://localhost",
        "https://localhost",
        "http://127.0.0.1:8765/injected",
        "http://user:pass@127.0.0.1:8765",
        "http://localhost:99999",
        "null",
    )

    # 1. Cross-port preflightless text/plain POSTs MUST return 403 on Hub (:8741)
    for bad_origin in cross_port_origins:
        for path in (
            "/api/v2/maintenance/rebuild",
            "/api/v2/demo/seed",
            "/api/v1/dream/skill/reset",
        ):
            resp = hub_client.post(
                path,
                content=b"{}",
                headers={"Origin": bad_origin, "Content-Type": "text/plain"},
            )
            assert resp.status_code == 403, f"Hub {path} accepted Origin={bad_origin}: {resp.status_code}"

    # 2. Cross-port preflightless text/plain POSTs MUST return 403 on Workbench (:8765)
    for bad_origin in cross_port_origins:
        for path in (
            "/api/v1/dream/skill/reset",
            "/api/v1/connect/local/resume",
            "/api/debug/adjudicate",
        ):
            resp = wb_client.post(
                path,
                content=b"{}",
                headers={"Origin": bad_origin, "Content-Type": "text/plain"},
            )
            assert resp.status_code == 403, f"Workbench {path} accepted Origin={bad_origin}: {resp.status_code}"

    # 3. Malformed Host header ports fail closed with 403
    for bad_host in ("127.0.0.1:abc", "127.0.0.1:99999", "[::1]:bad", "127.0.0.1:8765:8765", "[::1"):
        assert hub_client.get("/api/v2/health", headers={"Host": bad_host}).status_code == 403
        assert wb_client.get("/api/v2/health", headers={"Host": bad_host}).status_code == 403

    # 4. Explicit custom port Host matches ONLY that port (rejects :3000 and even :8765)
    assert (
        hub_client.get(
            "/api/v2/health",
            headers={"Host": "127.0.0.1:18741", "Origin": "http://127.0.0.1:18741"},
        ).status_code
        == 200
    )
    assert (
        hub_client.post(
            "/api/v2/demo/seed",
            headers={"Host": "127.0.0.1:18741", "Origin": "http://localhost:3000"},
        ).status_code
        == 403
    )
    assert (
        hub_client.post(
            "/api/v2/demo/seed",
            headers={"Host": "127.0.0.1:18741", "Origin": "http://127.0.0.1:8765"},
        ).status_code
        == 403
    )
    assert (
        wb_client.get(
            "/api/v2/health",
            headers={"Host": "[::1]:18765", "Origin": "http://[::1]:18765"},
        ).status_code
        == 200
    )
    assert (
        wb_client.post(
            "/api/v1/dream/skill/reset",
            headers={"Host": "[::1]:18765", "Origin": "http://[::1]:3000"},
        ).status_code
        == 403
    )

    # 5. Same-port / no-Origin mutating /api/* requests with CORS simple Content-Types -> 415
    for bad_ct in (
        "text/plain",
        "text/plain; charset=utf-8",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=----w3v",
    ):
        assert (
            hub_client.post(
                "/api/v2/demo/seed",
                content=b"{}",
                headers={"Origin": "http://127.0.0.1:8741", "Content-Type": bad_ct},
            ).status_code
            == 415
        )
        assert (
            hub_client.post(
                "/api/v2/maintenance/rebuild",
                content=b"{}",
                headers={"Content-Type": bad_ct},
            ).status_code
            == 415
        )
        assert (
            wb_client.post(
                "/api/v1/dream/skill/reset",
                content=b"{}",
                headers={"Origin": "http://127.0.0.1:8765", "Content-Type": bad_ct},
            ).status_code
            == 415
        )
        assert (
            wb_client.post(
                "/api/debug/adjudicate",
                content=b"{}",
                headers={"Content-Type": bad_ct},
            ).status_code
            == 415
        )

    # 6. Legitimate same-port & bodyless requests continue to work
    assert (
        hub_client.post(
            "/api/v2/demo/seed",
            headers={"Origin": "http://127.0.0.1:8741", "Host": "127.0.0.1:8741"},
        ).status_code
        == 200
    )
    assert (
        wb_client.post(
            "/api/v1/dream/skill/reset",
            headers={"Origin": "http://localhost:8765", "Host": "localhost:8765"},
        ).status_code
        == 200
    )

    # 7. Workbench multipart file upload on /api/vault/record/{id}/attach still works for owner,
    #    while cross-port Origin on /attach is blocked with 403!
    pw = "W3vVaultPass!2026"
    assert wb_client.post("/api/vault/init", json={"passphrase": pw}).status_code == 200
    rec = wb_client.post(
        "/api/vault/record",
        json={"subject_id": "self", "kind": "identity_doc", "label": "Upload Test", "payload": {"k": "v"}},
    ).json()["record"]
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    r_mp_ok = wb_client.post(
        f"/api/vault/record/{rec['id']}/attach",
        files={"file": ("ok.png", png_bytes, "image/png")},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_mp_ok.status_code == 200
    r_mp_cross = wb_client.post(
        f"/api/vault/record/{rec['id']}/attach",
        files={"file": ("evil.png", png_bytes, "image/png")},
        headers={"Origin": "http://localhost:3000"},
    )
    assert r_mp_cross.status_code == 403
    # Non-multipart text/plain on /attach is still blocked with 415
    r_txt_attach = wb_client.post(
        f"/api/vault/record/{rec['id']}/attach",
        content=b"plain",
        headers={"Origin": "http://127.0.0.1:8765", "Content-Type": "text/plain"},
    )
    assert r_txt_attach.status_code == 415


# ---------------------------------------------------------------------------
# P0-2: Standalone Hub Cross-Extension Revoke & Non-Loopback Origin Role Guard
# ---------------------------------------------------------------------------


def test_p0_2_hub_cross_extension_revoke_and_non_loopback_origin_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_ext_revoke"
    store = HubStore(hub_dir)
    store.upsert_privacy_rule(
        PrivacyRuleIn(scope="source", match_value="browser", default_tier="shareable", priority=1)
    )
    # Seed owner-ingested browser-mv3 capture and voice capture
    owner_mv3 = store.ingest_event(RawEventIn.model_validate(_mv3_clip("owner-visit", seq=1)))
    owner_voice = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=now_ms() - 9_000,
            actor="self",
            content={"title": "Voice", "text": "Owner voice note"},
            provenance=Provenance(connector="record-for-agent", source_id="voice-1"),
            privacy=Privacy(tier="shareable"),
        )
    )

    clock_ms = [now_ms()]
    monkeypatch.setattr(hub_api, "now_ms", lambda: clock_ms[0])

    app = create_app(hub_dir)
    client = TestClient(app)

    ext_a = "chrome-extension://" + "a" * 32
    ext_b = "chrome-extension://" + "b" * 32
    ext_paired = "chrome-extension://" + "c" * 32

    # 1. Unrelated extension B CANNOT delete owner-ingested browser-mv3 capture -> 403!
    r_rogue_owner = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-mv3", "source_id": "mv3:owner-visit#ex-1"},
        headers={"Origin": ext_b},
    )
    assert r_rogue_owner.status_code == 403
    assert store.get_raw(owner_mv3["event"]["id"], agent=False)["id"] == owner_mv3["event"]["id"]

    # 2. Extension A ingests via /batch and /events -> B cannot revoke or hijack ownership
    clip_batch = _mv3_clip("w3v-batch-1", seq=1)
    r_b = client.post("/api/v2/events/batch", json={"events": [clip_batch]}, headers={"Origin": ext_a})
    assert r_b.status_code == 201 and r_b.json()["created"] == 1

    clip_single = _mv3_clip("w3v-single-1", seq=1)
    r_s = client.post("/api/v2/events", json=clip_single, headers={"Origin": ext_a})
    assert r_s.status_code == 201 and r_s.json()["status"] == "created"

    # B fails to revoke A's clips
    for sid in (clip_batch["provenance"]["source_id"], clip_single["provenance"]["source_id"]):
        assert (
            client.post(
                "/api/v2/events/revoke",
                json={"source": "browser", "connector": "browser-mv3", "source_id": sid},
                headers={"Origin": ext_b},
            ).status_code
            == 403
        )

    # B re-submitting A's clip ("existing") MUST NOT hijack ownership
    r_hijack = client.post("/api/v2/events/batch", json={"events": [clip_batch]}, headers={"Origin": ext_b})
    assert r_hijack.status_code == 201 and r_hijack.json()["existing"] == 1
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={"source": "browser", "connector": "browser-mv3", "source_id": clip_batch["provenance"]["source_id"]},
            headers={"Origin": ext_b},
        ).status_code
        == 403
    )

    # Forged / empty X-RawMemory-Extension-Token fails closed (403) even for creator A
    for bad_tok in ("", "vext_forged_bad_token"):
        assert (
            client.post(
                "/api/v2/events/revoke",
                json={"source": "browser", "connector": "browser-mv3", "source_id": clip_batch["provenance"]["source_id"]},
                headers={"Origin": ext_a, "X-RawMemory-Extension-Token": bad_tok},
            ).status_code
            == 403
        )

    # Creator A self-revokes both of its own clips cleanly -> 200; replay -> 403!
    for sid in (clip_batch["provenance"]["source_id"], clip_single["provenance"]["source_id"]):
        r_ok = client.post(
            "/api/v2/events/revoke",
            json={"source": "browser", "connector": "browser-mv3", "source_id": sid},
            headers={"Origin": ext_a},
        )
        assert r_ok.status_code == 200 and r_ok.json()["deleted"] is True
        assert (
            client.post(
                "/api/v2/events/revoke",
                json={"source": "browser", "connector": "browser-mv3", "source_id": sid},
                headers={"Origin": ext_a},
            ).status_code
            == 403
        )

    # 3. TTL expiry (> 15 min) revokes self-revoke capability -> 403
    clip_ttl = _mv3_clip("w3v-ttl-1", seq=1)
    assert client.post("/api/v2/events/batch", json={"events": [clip_ttl]}, headers={"Origin": ext_a}).status_code == 201
    clock_ms[0] += 900_001
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={"source": "browser", "connector": "browser-mv3", "source_id": clip_ttl["provenance"]["source_id"]},
            headers={"Origin": ext_a},
        ).status_code
        == 403
    )

    # 4. Paired extension requires X-RawMemory-Extension-Token (no tokenless downgrade!)
    ext_token = "vext_" + "synthetic_paired_tok_0123456789"
    vault_dir = hub_dir / "vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "extension_pairing.json").write_text(
        json.dumps(
            {
                "paired": True,
                "extension_origin": ext_paired,
                "token_sha256": hashlib.sha256(ext_token.encode("utf-8")).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    clip_paired = _mv3_clip("w3v-paired-1", seq=1)
    assert (
        client.post("/api/v2/events/batch", json={"events": [clip_paired]}, headers={"Origin": ext_paired}).status_code
        == 201
    )
    # Without token -> 403 even on its own newly-created clip
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={"source": "browser", "connector": "browser-mv3", "source_id": clip_paired["provenance"]["source_id"]},
            headers={"Origin": ext_paired},
        ).status_code
        == 403
    )
    # With valid paired token -> 200 on browser-mv3, still 403 on non-browser source!
    paired_hdrs = {"Origin": ext_paired, "X-RawMemory-Extension-Token": ext_token}
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={"source": "browser", "connector": "browser-mv3", "source_id": clip_paired["provenance"]["source_id"]},
            headers=paired_hdrs,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={"source": "voice", "connector": "record-for-agent", "source_id": "voice-1"},
            headers=paired_hdrs,
        ).status_code
        == 403
    )
    assert store.get_raw(owner_voice["event"]["id"], agent=False)["id"] == owner_voice["event"]["id"]

    # 5. Agent bearer token NEVER gains owner/extension revoke or ingest privileges
    agent_hdrs = {"Authorization": f"Bearer {app.state.agent_token}", "Origin": ext_a}
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={"source": "browser", "connector": "browser-mv3", "source_id": "mv3:owner-visit#ex-1"},
            headers=agent_hdrs,
        ).status_code
        == 403
    )
    assert client.post("/api/v2/events/batch", json={"events": [clip_paired]}, headers=agent_hdrs).status_code == 403

    # 6. allow_loopback_owner=False blocks unauthenticated extension ingest/revoke with 401
    strict_client = TestClient(create_app(hub_dir, allow_loopback_owner=False))
    assert strict_client.post("/api/v2/events/batch", json={"events": []}, headers={"Origin": ext_a}).status_code == 401


# ---------------------------------------------------------------------------
# P0-3 & P2: Hub `curation/rules` Pause/Redaction & Agent Write Pause Guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("markdown_first", [True, False], ids=["markdown_first", "sqlite_only"])
def test_p0_3_curation_rules_redaction_and_agent_write_pause_guard(
    tmp_path: Path, markdown_first: bool
) -> None:
    hub_dir = tmp_path / f"hub_pause_{markdown_first}"
    store = HubStore(hub_dir)
    ev = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=now_ms() - 20_000,
            actor="self",
            project="orion",
            content={"title": "Pause Seed", "text": "Orion adopted fail-closed HTTP pause gates."},
            provenance=Provenance(connector="test-w3v", source_id="w3v-seed-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    ev_id = str(ev["event"]["id"])
    committed = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            decisions=[
                DecisionCurationIn(
                    project="orion",
                    topic="Pause Policy",
                    statement="Agent writes fail closed while paused.",
                    authority="user_confirmed",
                    evidence_ids=[ev_id],
                )
            ],
        )
    )
    dec_id = str(committed["committed"]["decisions"][0])

    if markdown_first:
        ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
        ms.upsert_card(kind="user_profile", title="Profile", body="- Concise", reindex=True)

    # Dynamically construct synthetic secrets (zero raw literals)
    syn_key = "sk-" + "proj-" + "Wave3VTestKey0123456789abcdefghij"
    syn_email = "curator-w3v" + "@example.com"
    syn_phone = "138" + "00138999"
    benign_rule = "Keep MEMORY.md <= 200 lines."
    skill_path = hub_dir / "skills" / "context-curator" / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(
        f"---\nname: context-curator\nversion: \"3.0\"\n---\n\n"
        f"- {benign_rule}\n- key: {syn_key}\n- email: {syn_email}\n- phone: {syn_phone}\n",
        encoding="utf-8",
    )

    app = create_app(hub_dir)
    client = TestClient(app)
    agent_hdrs = {"Authorization": f"Bearer {app.state.agent_token}"}
    owner_hdrs = {"Authorization": f"Bearer {app.state.owner_token}"}

    # 1. While unpaused: agent sees redacted curation rules WITHOUT source_path; owner keeps full view
    r_agent_live = client.get("/api/v2/curation/rules", headers=agent_hdrs)
    assert r_agent_live.status_code == 200
    agent_body = r_agent_live.json()
    assert "source_path" not in agent_body
    assert benign_rule in agent_body["rules_markdown"]
    assert "[REDACTED:" in agent_body["rules_markdown"]
    for leaked in (syn_key, syn_email, syn_phone, str(hub_dir)):
        assert leaked not in r_agent_live.text

    r_owner_live = client.get("/api/v2/curation/rules", headers=owner_hdrs)
    assert r_owner_live.status_code == 200
    assert str(skill_path) == r_owner_live.json().get("source_path")

    # 2. Activate agent_pause (both valid JSON and corrupt JSON -> fail closed)
    pause_path = hub_dir / PAUSE_SNAPSHOT_FILENAME
    for raw_pause in ('{"paused": true}', "{corrupt"):
        pause_path.write_text(raw_pause, encoding="utf-8")

        r_rules_paused = client.get("/api/v2/curation/rules", headers=agent_hdrs)
        assert r_rules_paused.status_code == 200
        assert r_rules_paused.json() == {"paused": True, "items": []}
        assert syn_key not in r_rules_paused.text
        assert benign_rule not in r_rules_paused.text

        # Agent writes MUST fail closed with 423 and mutate ZERO state
        mems_before = store.list_memories(limit=50, agent=False)
        decs_before = store.list_decisions(limit=50, agent=False)

        r_mem = client.post(
            "/api/v2/memories",
            json={
                "kind": "fact",
                "title": "Blocked Memory",
                "body": "Must not be saved while paused.",
                "project": "orion",
                "evidence_ids": [ev_id],
            },
            headers=agent_hdrs,
        )
        assert r_mem.status_code == 423

        r_corr = client.post(
            f"/api/v2/decisions/{dec_id}/correct",
            json={"statement": "Blocked override", "evidence_ids": [ev_id]},
            headers=agent_hdrs,
        )
        assert r_corr.status_code == 423

        r_comm = client.post(
            "/api/v2/curation/commit",
            json={
                "curator_agent": "paused-agent",
                "memories": [
                    {
                        "kind": "fact",
                        "title": "Blocked Commit",
                        "body": "Must not commit while paused.",
                        "project": "orion",
                        "evidence_ids": [ev_id],
                    }
                ],
            },
            headers=agent_hdrs,
        )
        assert r_comm.status_code == 423

        assert store.list_memories(limit=50, agent=False) == mems_before
        assert store.list_decisions(limit=50, agent=False) == decs_before

    # Owner is NOT blocked by agent_pause
    assert client.get("/api/v2/curation/rules", headers=owner_hdrs).status_code == 200
    assert (
        client.post(
            "/api/v2/memories",
            json={
                "kind": "fact",
                "title": "Owner Memory While Agent Paused",
                "body": "Owner write still allowed.",
                "project": "orion",
                "evidence_ids": [ev_id],
            },
            headers=owner_hdrs,
        ).status_code
        == 201
    )

    # Unpause -> agent writes resume cleanly
    pause_path.unlink()
    assert (
        client.post(
            "/api/v2/memories",
            json={
                "kind": "fact",
                "title": "Agent Memory Resumed",
                "body": "Agent write succeeds once resumed.",
                "project": "orion",
                "evidence_ids": [ev_id],
            },
            headers=agent_hdrs,
        ).status_code
        == 201
    )


# ---------------------------------------------------------------------------
# P1-6: Standalone Hub Auth (/context/health), `.md`-only / Cap, and 422 Sanitizer
# ---------------------------------------------------------------------------


def test_p1_6_hub_context_health_auth_markdown_restrictions_and_422_sanitizer(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p1_6"
    HubStore(hub_dir)
    ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
    ms.upsert_card(kind="user_profile", title="Profile", body="- Keep diffs small", reindex=True)

    # Seed manifest JSON, oversized .md, and symlink .md inside memory root
    mem_root = memory_root_dir(hub_dir)
    (mem_root / ".raw-memory-manifest.json").write_text('{"secret_manifest": true}', encoding="utf-8")
    (mem_root / "notes.txt").write_text("not markdown", encoding="utf-8")
    (mem_root / "huge.md").write_text("x" * (2 * 1024 * 1024 + 128), encoding="utf-8")
    outside = tmp_path / "outside_secret.md"
    outside.write_text("# Outside Secret\n", encoding="utf-8")
    (mem_root / "escape.md").symlink_to(outside)

    app = create_app(hub_dir, allow_loopback_owner=False)
    client = TestClient(app)
    owner_hdrs = {"Authorization": f"Bearer {app.state.owner_token}"}
    agent_hdrs = {"Authorization": f"Bearer {app.state.agent_token}"}

    # 1. GET /api/v2/context/health requires auth (401 without token) and honors agent_pause
    assert client.get("/api/v2/context/health").status_code == 401
    assert client.get("/api/v2/context/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/v2/context/health", headers=owner_hdrs).status_code == 200
    (hub_dir / PAUSE_SNAPSHOT_FILENAME).write_text('{"paused": true}', encoding="utf-8")
    r_h_paused = client.get("/api/v2/context/health", headers=agent_hdrs)
    assert r_h_paused.status_code == 200 and r_h_paused.json() == {"paused": True, "items": []}
    (hub_dir / PAUSE_SNAPSHOT_FILENAME).unlink()

    # 2. GET /api/v2/markdown/file enforces .md suffix, rejects symlinks/traversal, enforces 2 MiB cap
    for bad_path in (".raw-memory-manifest.json", "notes.txt", "../hub.sqlite3", "escape.md"):
        resp = client.get("/api/v2/markdown/file", params={"path": bad_path}, headers=owner_hdrs)
        assert resp.status_code == 400, f"Expected 400 for path={bad_path}, got {resp.status_code}"
        assert "secret_manifest" not in resp.text
        assert "Outside Secret" not in resp.text

    assert client.get("/api/v2/markdown/file", params={"path": "huge.md"}, headers=owner_hdrs).status_code == 413
    r_ok_md = client.get("/api/v2/markdown/file", params={"path": "MEMORY.md"}, headers=owner_hdrs)
    assert r_ok_md.status_code == 200 and "Memory" in r_ok_md.text

    # 3. 422 RequestValidationError sanitizer never echoes raw `input` or secrets
    canary_secret = "sk-" + "live-" + "Wave3V422CanaryDoNotEcho987654321"
    r_422 = client.post(
        "/api/v1/dream/config",
        json={"schedule_hour": canary_secret},
        headers=owner_hdrs,
    )
    assert r_422.status_code == 422
    assert canary_secret not in r_422.text
    for err in r_422.json()["detail"]:
        assert set(err.keys()) == {"type", "loc", "msg"}


# ---------------------------------------------------------------------------
# P1-7 & P2: Fidelity Query Plan/Bounds, JSONL Locking/Bounds, Payload Bounds & Error Scrubbing
# ---------------------------------------------------------------------------


def test_p1_7_fidelity_indexed_exchange_window_plan_and_bounds(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_fid_w3v"
    store = HubStore(hub_dir)
    base_ts = now_ms() - 12 * 3_600_000

    # Create 3 distinct curated episodes (> 1 hour apart) with interleaved sessions + local_only turns
    ep_ids: list[str] = []
    for ep_idx in range(3):
        ep_t = base_ts + ep_idx * 3_600_000
        ev1 = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=ep_t,
                t_end=ep_t + 500,
                actor="assistant",
                project="orion",
                content={"title": "Q", "text": f"Proposal v{ep_idx + 1}.0 for Orion."},
                context={"session_id": f"sess_{ep_idx}"},
                provenance=Provenance(connector="ai_chat", source_id=f"s:{ep_idx}:1"),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
            sync_md=False,
        )
        ev2 = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=ep_t + 1000,
                t_end=ep_t + 1500,
                actor="self",
                project="orion",
                content={"title": "A", "text": f"Approved proposal v{ep_idx + 1}.0 for Orion."},
                context={"session_id": f"sess_{ep_idx}", "signal_hints": ["user_decision"]},
                provenance=Provenance(connector="ai_chat", source_id=f"s:{ep_idx}:2"),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
            sync_md=False,
        )
        # Interleaved turn from another session + local_only turn in the same episode
        store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=ep_t + 1500,
                t_end=ep_t + 1600,
                actor="self",
                project="orion",
                content={"title": "Other", "text": "OTHER_SESSION_NOISE"},
                context={"session_id": f"other_sess_{ep_idx}"},
                provenance=Provenance(connector="ai_chat", source_id=f"s:{ep_idx}:other"),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=ep_t + 2000,
                t_end=ep_t + 2100,
                actor="self",
                project="orion",
                content={"title": "Private", "text": "LOCAL_ONLY_SECRET_TURN"},
                context={"session_id": f"sess_{ep_idx}"},
                provenance=Provenance(connector="ai_chat", source_id=f"s:{ep_idx}:priv"),
                privacy=Privacy(tier="local_only"),
            ),
            write_l0=False,
            sync_md=False,
        )
        ev3 = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=ep_t + 3000,
                t_end=ep_t + 3500,
                actor="assistant",
                project="orion",
                content={"title": "Next", "text": f"Applied proposal v{ep_idx + 1}.0 cleanly."},
                context={"session_id": f"sess_{ep_idx}"},
                provenance=Provenance(connector="ai_chat", source_id=f"s:{ep_idx}:3"),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
            sync_md=False,
        )
        ep_id = str(ev2["episode_id"])
        ep_ids.append(ep_id)
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                episodes=[
                    {
                        "episode_id": ep_id,
                        "title": f"Orion v{ep_idx + 1}.0",
                        "summary": f"Approved v{ep_idx + 1}.0",
                        "overview": f"Approved v{ep_idx + 1}.0",
                        "project": "orion",
                        "evidence_ids": [ev1["event"]["id"], ev2["event"]["id"], ev3["event"]["id"]],
                    }
                ],
                decisions=[
                    DecisionCurationIn(
                        project="orion",
                        topic=f"release_{ep_idx}",
                        statement=f"Orion approved proposal v{ep_idx + 1}.0.",
                        authority="user_confirmed",
                        valid_at=ep_t + 1500,
                        evidence_ids=[ev2["event"]["id"]],
                    )
                ],
            )
        )

    # Run ANALYZE to confirm SQLite query plan STILL uses idx_raw_episode_time with zero temp B-tree
    with store._tx(True) as conn:
        conn.execute("ANALYZE")
        prev_plan = [
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT id, source, actor, t_start, substr(body_text, 1, 360), "
                "json_extract(event_json, '$.context.session_id') "
                "FROM raw_events "
                "WHERE episode_id = ? AND t_start <= ? AND +deleted = 0 AND +privacy_tier != 'local_only' "
                "ORDER BY t_start DESC LIMIT 16",
                (ep_ids[0], base_ts + 1000),
            ).fetchall()
        ]
        assert any("idx_raw_episode_time" in line for line in prev_plan), prev_plan
        assert not any("idx_raw_privacy_time" in line for line in prev_plan), prev_plan
        assert not any("TEMP B-TREE" in line.upper() for line in prev_plan), prev_plan

    rep = inspect_compression_fidelity(hub_dir, include_quotes=True, max_episodes=2)
    assert len(rep.items) == 3
    assert len(rep.episode_omissions) == 2
    dumped = json.dumps(rep.model_dump(), ensure_ascii=False)
    assert "LOCAL_ONLY_SECRET_TURN" not in dumped
    assert "OTHER_SESSION_NOISE" not in dumped
    win = rep.items[0].evidence_quotes[0]["exchange_window"]
    assert [t["role"] for t in win] == ["prev_context", "cited", "next_context"]


def test_p1_7_jsonl_locking_nofollow_0600_bounds_and_workbench_error_scrubbing(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_bounds"
    HubStore(hub_dir)
    wb_client = TestClient(create_workbench_app(hub_dir))
    hub_client = TestClient(create_app(hub_dir))

    # 1. Concurrent JSONL appends under flock -> 0600 mode & zero corrupt/interleaved lines
    def _write_adj(i: int) -> None:
        append_adjudication(
            hub_dir,
            AdjudicationIn(target_kind="decision", target_id=f"dec_{i}", verdict="accurate", note=f"n{i}"),
        )

    def _write_qf(i: int) -> None:
        append_query_feedback(
            hub_dir,
            QueryFeedbackIn(query=f"query {i}", rating="good", expected_note=f"ok {i}"),
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_write_adj, range(40)))
        list(pool.map(_write_qf, range(40)))

    adj_path = hub_dir / "eval" / "human_adjudications.jsonl"
    qf_path = hub_dir / "eval" / "human_queries.jsonl"
    assert stat.S_IMODE(adj_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(qf_path.stat().st_mode) == 0o600
    assert len(load_adjudications(hub_dir)) == 40
    assert len(load_query_feedback(hub_dir)) == 40

    # 2. Symlink JSONL target MUST be rejected (O_NOFOLLOW) on both read and write
    decoy = tmp_path / "decoy_target.jsonl"
    decoy.write_text('{"target_kind":"decision","target_id":"poison","verdict":"noise"}\n', encoding="utf-8")
    adj_path.unlink()
    adj_path.symlink_to(decoy)
    assert load_adjudications(hub_dir) == {}
    r_sym = wb_client.post(
        "/api/debug/adjudicate",
        json={"target_kind": "decision", "target_id": "d1", "verdict": "accurate"},
    )
    assert r_sym.status_code == 400
    assert len(decoy.read_text(encoding="utf-8").splitlines()) == 1
    adj_path.unlink()

    # 3. Payload & query bounds enforced (422)
    assert (
        wb_client.post(
            "/api/debug/adjudicate",
            json={"target_kind": "decision", "target_id": "d1", "verdict": "accurate", "note": "x" * 4001},
        ).status_code
        == 422
    )
    assert (
        wb_client.post(
            "/api/debug/query-feedback",
            json={
                "query": "q",
                "rating": "good",
                "returned_raw_ids": [f"ev_{i}" for i in range(101)],
            },
        ).status_code
        == 422
    )
    with pytest.raises(ValueError):
        PluginUploadIn(filename="big.zip", content_b64="A" * (67_108_864 + 1))

    assert (
        hub_client.post(
            "/api/v2/events/batch",
            json={"events": [_mv3_clip(f"v{i}", seq=1) for i in range(501)]},
        ).status_code
        == 422
    )
    assert hub_client.get("/api/v2/events", params={"limit": 501}).status_code == 422
    assert hub_client.get("/api/v2/events", params={"offset": -1}).status_code == 422
    assert hub_client.get("/api/v2/search", params={"q": "x", "max_tokens": 99_999}).status_code == 422
    assert hub_client.get("/api/v2/context-pack", params={"max_tokens": 99_999}).status_code == 422
    assert hub_client.get("/api/v2/curation/queue", params={"limit": 500}).status_code == 422

    # 4. Workbench /api/debug/benchmarks/run-personal scrubs local paths & raw exception text
    r_missing = wb_client.post("/api/debug/benchmarks/run-personal")
    assert r_missing.status_code == 200
    assert r_missing.json()["configured"] is False
    assert str(hub_dir) not in r_missing.text
    assert "personal_bench_v1.json" in r_missing.json()["error"]

    bench_path = hub_dir / "eval" / "personal_bench_v1.json"
    secret_marker = "SECRET_PARSE_KEY_9981"
    bench_path.write_text(json.dumps({"cases": [{secret_marker: "bad"}]}), encoding="utf-8")
    r_bad = wb_client.post("/api/debug/benchmarks/run-personal")
    assert r_bad.status_code == 400
    assert r_bad.json()["ok"] is False
    assert r_bad.json()["error"].startswith("个人评测集格式有误：")
    assert secret_marker not in r_bad.text
    assert str(hub_dir) not in r_bad.text
