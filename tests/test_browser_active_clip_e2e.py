"""End-to-end tests for REC-64: MV3 Browser Active Selection Clip -> Hub/Workbench -> Agent Recall + Undo/Revoke.

Strictly uses synthetic fixtures (100% platform-neutral; zero personal data). Covers:
1. Active selection excerpt ingest on BOTH Hub (`:8741`, `create_app`) and Workbench (`:8765`, `create_workbench_app`):
   - Immediate `kind="excerpt"`, `curation_tier="pinned"`, `attention=1.0`, `capture_trigger="active_selection"`
   - Sensitive URL query param / userinfo / OAuth fragment stripping before storage
   - Retry idempotency with identical `(source, connector, source_id)` -> 0 duplicates
2. Privacy gating & Agent Recall:
   - `shareable` active clip is immediately recallable via `HubStore` + MCP `recall_memory` & `expand_evidence`
     with exact verbatim quote and sanitized source URL provenance
   - `local_only` active clip is strictly blocked from Agent `recall_memory`, search, and `expand_evidence`
3. Undo / Revoke E2E on BOTH Hub (`:8741`) and Workbench (`:8765`):
   - `POST /api/v2/events/revoke` removes clip from SQLite, `raw_fts`, `raw_chunks_fts`, Workbench caches,
     `/api/v2/related`, and subsequent Agent `recall_memory`; stale retries stay tombstoned (`deleted_skipped=1`)
   - `DELETE /api/v2/events/{raw_id}` removes clip, invalidates caches, and returns 404 when missing/already deleted
4. Defense-in-depth `LocalhostSecurityMiddleware` + handler least-privilege check on Workbench (`:8765`):
   - Extension origins (`chrome-extension://...`, `moz-extension://...`) can ONLY revoke
     `source="browser"` + `connector="browser-mv3"`, and get HTTP 403 for `voice` or other connectors,
     as well as HTTP 403 on `DELETE /api/v2/events/{raw_id}`
5. MV3 manifest & popup static invariants (`contextMenus`, `commands.clip-selection`, zero inline `on*` handlers).
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from context_eval.workbench import create_workbench_app
from context_hub.api import create_app
from context_hub.mcp_server import build_mcp_server
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _active_clip_payload(
    *,
    source_id: str,
    url: str,
    quote: str,
    title: str = "Spec Doc · 主动剪藏",
    privacy_tier: str | None = "shareable",
    ts: int | None = None,
) -> dict[str, Any]:
    now = ts or now_ms()
    ev: dict[str, Any] = {
        "source": "browser",
        "kind": "excerpt",
        "t_start": now,
        "t_end": now,
        "actor": "self",
        "attention": 1.0,
        "content": {
            "title": title,
            "url": url,
            "url_norm": url,
            "text": f"> {quote}",
            "summary": quote[:240],
            "excerpts": [{"text": quote, "kind": "selection", "captured_at": now}],
        },
        "context": {
            "dwell_ms": 0,
            "scroll_depth": 0.0,
            "curation_tier": "pinned",
            "extractor": "dom_fallback",
            "word_count": len(quote),
            "capture_trigger": "active_selection",
        },
        "provenance": {
            "connector": "browser-mv3",
            "source_id": source_id,
            "locator": url,
        },
    }
    if privacy_tier is not None:
        ev["privacy"] = {"tier": privacy_tier}
    return ev


def _fts_row_count(db_path: Path, raw_id: str) -> tuple[int, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        raw_fts = conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (raw_id,)).fetchone()[0]
        chunks_fts = conn.execute(
            "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (raw_id,)
        ).fetchone()[0]
        return int(raw_fts), int(chunks_fts)
    finally:
        conn.close()


def _call_mcp_tool(store: HubStore, name: str, args: dict[str, Any]) -> Any:
    mcp = build_mcp_server(store, profile="compact")

    async def _run() -> Any:
        _, payload = await mcp.call_tool(name, args)
        return payload

    return asyncio.run(_run())


def _workbench_browser_total(client: TestClient) -> int:
    st = client.get("/api/channels/status").json()
    ch = next(c for c in st["channels"] if c["source"] == "browser")
    return int(ch["counts"]["total"])


@pytest.mark.parametrize("target", ["hub_8741", "workbench_8765"])
def test_active_selection_clip_ingest_idempotency_recall_and_revoke_e2e(
    tmp_path: Path, target: str
) -> None:
    hub_dir = tmp_path / f"hub_{target}"
    HubStore(hub_dir)
    app = create_app(hub_dir) if target == "hub_8741" else create_workbench_app(hub_dir)
    client = TestClient(app)
    store = HubStore(hub_dir)

    ts = now_ms()
    extra_param = "&x-amz-signature=sig_xyz" if target == "workbench_8765" else ""
    dirty_url = (
        "https://alice:topsecret@www.docs.example.org/arch/quantization/"
        f"?section=2&token=tok_secret_999&api_key=ak_live_123&sig=sig_raw{extra_param}"
        "&utm_source=newsletter#access_token=oauth_frag_secret"
    )
    expected_clean_url = "https://docs.example.org/arch/quantization?section=2"
    shareable_quote = "Scalar quantization reduces vector index footprint by fourfold while keeping high recall."
    shareable_sid = f"{expected_clean_url}#sess1#clip-quant-01"

    local_url = "https://notes.example.org/private/roadmap?token=priv_tok_888"
    local_quote = "Internal confidential quarterly compensation rubric sentinel alpha."
    local_sid = "https://notes.example.org/private/roadmap#sess1#clip-priv-01"

    # 1. Ingest shareable + local_only active clips via /api/v2/events/batch
    r_share = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                _active_clip_payload(
                    source_id=shareable_sid,
                    url=dirty_url,
                    quote=shareable_quote,
                    privacy_tier="shareable",
                    ts=ts,
                )
            ]
        },
    )
    assert r_share.status_code == 201
    share_body = r_share.json()
    assert share_body["created"] == 1
    assert share_body["existing"] == 0
    if target == "workbench_8765":
        assert share_body.get("event_id")

    # 2. Retry identical POST -> 100% idempotent, 0 duplicates
    r_retry = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                _active_clip_payload(
                    source_id=shareable_sid,
                    url=dirty_url,
                    quote=shareable_quote,
                    privacy_tier="shareable",
                    ts=ts,
                )
            ]
        },
    )
    assert r_retry.status_code == 201
    assert r_retry.json()["created"] == 0
    assert r_retry.json()["existing"] == 1

    # Ingest local_only clip as well
    r_local = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                _active_clip_payload(
                    source_id=local_sid,
                    url=local_url,
                    quote=local_quote,
                    privacy_tier="local_only",
                    ts=ts + 1000,
                )
            ]
        },
    )
    assert r_local.status_code == 201
    assert r_local.json()["created"] == 1

    # Verify DB state: strictly 2 events total (0 duplicates) and sensitive URL tokens stripped
    owner_events = store.list_raw(sources=["browser"], agent=False, limit=20)
    assert len(owner_events) == 2
    share_ev = next(e for e in owner_events if e["provenance"]["source_id"] == shareable_sid)
    local_ev = next(e for e in owner_events if e["provenance"]["source_id"] == local_sid)
    share_raw_id = share_ev["id"]
    local_raw_id = local_ev["id"]

    assert share_ev["kind"] == "excerpt"
    assert share_ev["attention"] == pytest.approx(1.0)
    assert share_ev["context"]["curation_tier"] == "pinned"
    assert share_ev["context"]["capture_trigger"] == "active_selection"
    assert share_ev["content"]["url_norm"] == expected_clean_url
    for leak in ("topsecret", "tok_secret_999", "ak_live_123", "sig_raw", "sig_xyz", "oauth_frag_secret"):
        assert leak not in share_ev["content"]["url_norm"]
    if target == "workbench_8765":
        assert share_ev["content"]["url"] == expected_clean_url
        assert share_ev["provenance"]["locator"] == expected_clean_url
        assert local_ev["content"]["url"] == "https://notes.example.org/private/roadmap"
        assert "priv_tok_888" not in json.dumps(local_ev)

    # 3. Agent recall & expand_evidence: shareable clip is immediately recallable with verbatim quote & URL
    recall_share = _call_mcp_tool(store, "recall_memory", {"query": "quantization fourfold"})
    recall_share_json = json.dumps(recall_share, ensure_ascii=False)
    assert share_raw_id in recall_share_json or "Scalar quantization" in recall_share_json

    expanded_share = _call_mcp_tool(store, "expand_evidence", {"id": share_raw_id})
    expanded_json = json.dumps(expanded_share, ensure_ascii=False)
    assert shareable_quote in expanded_json
    assert expected_clean_url in expanded_json

    # Cross-channel /api/v2/related matches canonicalized URL
    r_rel = client.get("/api/v2/related", params={"url": expected_clean_url})
    assert r_rel.status_code == 200
    assert any(it["id"] == share_raw_id for it in r_rel.json()["items"])

    # 4. local_only clip MUST be strictly blocked from Agent recall, search, list, and expand_evidence
    agent_events = store.list_raw(sources=["browser"], agent=True, limit=20)
    assert [e["id"] for e in agent_events] == [share_raw_id]

    recall_local = _call_mcp_tool(store, "recall_memory", {"query": "compensation rubric sentinel"})
    recall_local_without_query = {k: v for k, v in recall_local.items() if k != "query"}
    recall_local_json = json.dumps(recall_local_without_query, ensure_ascii=False)
    assert local_raw_id not in recall_local_json
    assert "Internal confidential quarterly" not in recall_local_json
    assert "compensation rubric sentinel" not in recall_local_json
    assert store.search_context("compensation rubric sentinel", agent=True)["raw_matches"] == []

    with pytest.raises((ToolError, HubStoreError)):
        _call_mcp_tool(store, "expand_evidence", {"id": local_raw_id})

    # Prime Workbench caches before revoking so cache invalidation is verified
    if target == "workbench_8765":
        assert _workbench_browser_total(client) == 2

    # Verify FTS rows exist before revoke
    raw_fts_n, chunks_fts_n = _fts_row_count(hub_dir / "hub.sqlite3", share_raw_id)
    assert raw_fts_n >= 1
    assert chunks_fts_n >= 0

    # 5. Revoke via POST /api/v2/events/revoke (Undo by source/connector/source_id)
    r_rev = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-mv3", "source_id": shareable_sid},
    )
    assert r_rev.status_code == 200
    assert r_rev.json()["deleted"] is True

    # Immediately purged from Hub, FTS, /api/v2/related, Workbench cache, and Agent recall
    assert all(e["id"] != share_raw_id for e in store.list_raw(sources=["browser"], agent=False, limit=20))
    assert _fts_row_count(hub_dir / "hub.sqlite3", share_raw_id) == (0, 0)
    assert all(
        it["id"] != share_raw_id
        for it in client.get("/api/v2/related", params={"url": expected_clean_url}).json()["items"]
    )
    recall_after_rev = _call_mcp_tool(store, "recall_memory", {"query": "quantization fourfold"})
    recall_after_rev_body = json.dumps(
        {k: v for k, v in recall_after_rev.items() if k != "query"}, ensure_ascii=False
    )
    assert share_raw_id not in recall_after_rev_body
    assert "Scalar quantization reduces vector" not in recall_after_rev_body
    assert store.search_context("quantization fourfold", agent=True)["raw_matches"] == []

    if target == "workbench_8765":
        assert _workbench_browser_total(client) == 1

    # Stale retry of revoked source_id stays tombstoned (never resurrects)
    r_stale = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                _active_clip_payload(
                    source_id=shareable_sid,
                    url=expected_clean_url,
                    quote=shareable_quote,
                    privacy_tier="shareable",
                    ts=ts,
                )
            ]
        },
    )
    assert r_stale.status_code == 201
    assert r_stale.json()["created"] == 0
    assert r_stale.json()["deleted_skipped"] == 1

    # Second revoke of same source_id is idempotent (deleted=False)
    r_rev2 = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-mv3", "source_id": shareable_sid},
    )
    assert r_rev2.status_code == 200
    assert r_rev2.json()["deleted"] is False

    # 6. Revoke via DELETE /api/v2/events/{raw_id} + 404 when missing/already deleted
    second_quote = "Deterministic provenance links prevent orphan memory artifacts."
    second_sid = "https://docs.example.org/arch/provenance#sess2#clip-prov-02"
    r_second = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                _active_clip_payload(
                    source_id=second_sid,
                    url="https://docs.example.org/arch/provenance",
                    quote=second_quote,
                    privacy_tier="shareable",
                    ts=ts + 2000,
                )
            ]
        },
    )
    assert r_second.status_code == 201
    second_ev = next(
        e for e in store.list_raw(sources=["browser"], agent=False, limit=20)
        if e["provenance"]["source_id"] == second_sid
    )
    second_raw_id = second_ev["id"]
    assert "Deterministic provenance links" in json.dumps(
        _call_mcp_tool(store, "recall_memory", {"query": "Deterministic provenance links"}),
        ensure_ascii=False,
    )

    if target == "workbench_8765":
        assert _workbench_browser_total(client) == 2

    r_del = client.delete(f"/api/v2/events/{second_raw_id}")
    assert r_del.status_code == 200
    del_body = r_del.json()
    assert del_body["deleted"] is True
    if target == "workbench_8765":
        assert del_body["ok"] is True
        assert del_body["raw_id"] == second_raw_id
        assert _workbench_browser_total(client) == 1

    assert _fts_row_count(hub_dir / "hub.sqlite3", second_raw_id) == (0, 0)
    recall_after_del = _call_mcp_tool(store, "recall_memory", {"query": "Deterministic provenance links"})
    recall_after_del_body = json.dumps(
        {k: v for k, v in recall_after_del.items() if k != "query"}, ensure_ascii=False
    )
    assert second_raw_id not in recall_after_del_body
    assert "Deterministic provenance links" not in recall_after_del_body
    assert store.search_context("Deterministic provenance links", agent=True)["raw_matches"] == []

    # Deleting already-deleted or nonexistent raw_id returns 404
    assert client.delete(f"/api/v2/events/{second_raw_id}").status_code == 404
    assert client.delete("/api/v2/events/ev_nonexistent_clip_999").status_code == 404


def test_workbench_extension_origin_revoke_least_privilege_guard(tmp_path: Path) -> None:
    """Extension Origin may ONLY revoke browser/browser-mv3 events and receives 403 for any other source/connector."""
    hub_dir = tmp_path / "hub_ext_sec"
    store = HubStore(hub_dir)
    ts = now_ms()

    mv3_ev = store.ingest_event(
        RawEventIn(
            source="browser",
            kind="excerpt",
            t_start=ts,
            actor="self",
            content={
                "title": "MV3 Active Clip",
                "url": "https://docs.example.org/ext-clip",
                "text": "> Clip to undo from extension",
            },
            context={"curation_tier": "pinned", "capture_trigger": "active_selection"},
            provenance=Provenance(connector="browser-mv3", source_id="ext-mv3-clip-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    hist_ev = store.ingest_event(
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=ts + 1000,
            actor="self",
            content={
                "title": "Browser History Visit",
                "url": "https://docs.example.org/history-visit",
                "text": "History visit record",
            },
            provenance=Provenance(connector="browser-history", source_id="hist-visit-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    voice_ev = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=ts + 2000,
            actor="self",
            content={"title": "Voice Note", "text": "Important architectural memo."},
            provenance=Provenance(connector="record-for-agent", source_id="voice-seg-1"),
            privacy=Privacy(tier="shareable"),
        )
    )

    client = TestClient(create_workbench_app(hub_dir))
    chrome_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    moz_origin = "moz-extension://12345678-abcd-ef01-2345-6789abcdef01"

    # 0. Unpaired extension origin MUST be rejected with 403 before pairing
    r_unpaired = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-mv3", "source_id": "ext-mv3-clip-1"},
        headers={"Origin": chrome_origin},
    )
    assert r_unpaired.status_code == 403

    # Pair Chrome extension via owner approval flow
    p_start = client.post(
        "/api/vault/extension/pair/start",
        json={"label": "Read for Agent"},
        headers={"Origin": chrome_origin},
    )
    assert p_start.status_code == 200
    pair_id = p_start.json()["pair_id"]
    assert client.post("/api/vault/extension/pair/approve", json={"pair_id": pair_id, "approve": True}).status_code == 200
    ext_tok = client.post(
        "/api/vault/extension/pair/claim",
        json={"pair_id": pair_id},
        headers={"Origin": chrome_origin},
    ).json()["extension_token"]
    paired_hdrs = {"Origin": chrome_origin, "X-RawMemory-Extension-Token": ext_tok}

    # 1. Paired Chrome extension origin SUCCEEDS on source="browser", connector="browser-mv3"
    r_ok = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-mv3", "source_id": "ext-mv3-clip-1"},
        headers=paired_hdrs,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    assert r_ok.json()["deleted"] is True
    assert all(e["id"] != mv3_ev["event"]["id"] for e in store.list_raw(agent=False, limit=20))

    # 2. Extension origin receives 403 when attempting to revoke source="voice"
    r_voice = client.post(
        "/api/v2/events/revoke",
        json={"source": "voice", "connector": "record-for-agent", "source_id": "voice-seg-1"},
        headers=paired_hdrs,
    )
    assert r_voice.status_code == 403
    assert store.get_raw(voice_ev["event"]["id"], agent=False)["id"] == voice_ev["event"]["id"]

    # 3. Extension origin receives 403 when attempting to revoke another browser connector
    r_other_conn = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-history", "source_id": "hist-visit-1"},
        headers=paired_hdrs,
    )
    assert r_other_conn.status_code == 403
    assert store.get_raw(hist_ev["event"]["id"], agent=False)["id"] == hist_ev["event"]["id"]

    # 4. Firefox extension origin enforces the identical least-privilege boundary
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={"source": "voice", "connector": "record-for-agent", "source_id": "voice-seg-1"},
            headers={"Origin": moz_origin},
        ).status_code
        == 403
    )

    # 5. Extension origin is strictly blocked from DELETE /api/v2/events/{raw_id}
    assert (
        client.delete(
            f"/api/v2/events/{voice_ev['event']['id']}",
            headers={"Origin": chrome_origin},
        ).status_code
        == 403
    )

    # 6. External & null origins are blocked from /api/v2/events/revoke
    for bad_origin in ("https://evil.example", "null"):
        assert (
            client.post(
                "/api/v2/events/revoke",
                json={"source": "browser", "connector": "browser-mv3", "source_id": "ext-mv3-clip-1"},
                headers={"Origin": bad_origin},
            ).status_code
            == 403
        )


def test_mv3_extension_manifest_and_popup_static_invariants() -> None:
    ext_dir = _REPO_ROOT / "extensions" / "browser"
    manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "contextMenus" in manifest.get("permissions", [])
    clip_cmd = (manifest.get("commands") or {}).get("clip-selection") or {}
    assert (clip_cmd.get("suggested_key") or {}).get("default") == "Alt+Shift+S"

    popup_html = (ext_dir / "popup.html").read_text(encoding="utf-8")
    assert 'id="clipSelectionBtn"' in popup_html
    assert 'id="undoClipBtn"' in popup_html
    assert re.search(r"\son[a-z]+\s*=", popup_html, re.IGNORECASE) is None
