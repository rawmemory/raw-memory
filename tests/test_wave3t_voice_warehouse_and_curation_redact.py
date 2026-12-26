"""Wave 3T-2 regression tests:
1. (#545 P1-4) Context Warehouse voice effective/filtered alignment with canonical
   `rm_voice_allowed(...) >= 1` (including `filtered_ambient_or_unverified` breakdown,
   `<15`-char valid legacy/manual preservation, RO-connection UDF auto-registration,
   L0.5 blob fail-closed parity, legacy pre-blob schema fallback, and index-backed plan).
2. (#539 P2-10) Exit redaction on `context://curation-rules` MCP resource and
   `get_curation_rules` MCP tool so secrets/PII pasted into user-editable skill markdown
   can never cross the MCP boundary.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_eval.workbench_channels_vault import (
    _ensure_voice_policy_registered,
    _warehouse_metrics_snapshot,
    _warehouse_voice_allowed_sql,
)
from context_hub import mcp_server
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.blob_store import BlobStore
from context_hub.evidence_visibility import raw_scope_sql
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _stamp_voice_assessment(store: HubStore, ev_id: str, assessment: str) -> None:
    """Stamp Hub-reviewed `speaker_assessment` into `event_json` (ingest strips untrusted verdicts)."""
    with store._tx(True) as conn:
        raw_json = conn.execute("SELECT event_json FROM raw_events WHERE id = ?", (ev_id,)).fetchone()[0]
        obj = json.loads(raw_json)
        obj.setdefault("context", {})["speaker_assessment"] = assessment
        conn.execute("UPDATE raw_events SET event_json = ? WHERE id = ?", (json.dumps(obj, ensure_ascii=False), ev_id))


def _ingest_voice(
    store: HubStore,
    *,
    source_id: str,
    text: str,
    context: dict[str, Any] | None = None,
    spans: list[dict[str, Any]] | None = None,
    privacy_tier: str = "shareable",
    t_start: int | None = None,
    valid_until: int | None = None,
) -> str:
    ts = int(t_start if t_start is not None else now_ms() - 60_000)
    content: dict[str, Any] = {"title": text[:40], "text": text}
    if spans is not None:
        content["spans"] = spans
    res = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=ts,
            t_end=ts + 5_000,
            actor="self",
            project="wave3t",
            content=content,
            context=context or {},
            provenance=Provenance(connector="record-for-agent/icloud-drive", source_id=source_id),
            privacy=Privacy(tier=privacy_tier),
            valid_until=valid_until,
        )
    )
    return str(res["event"]["id"])


def _ingest_non_voice(
    store: HubStore,
    *,
    source: str,
    source_id: str,
    text: str,
    privacy_tier: str = "shareable",
    t_start: int | None = None,
) -> str:
    ts = int(t_start if t_start is not None else now_ms() - 30_000)
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind="note",
            t_start=ts,
            t_end=ts,
            actor="self",
            project="wave3t",
            content={"title": text[:40], "text": text},
            context={},
            provenance=Provenance(connector=source, source_id=source_id),
            privacy=Privacy(tier=privacy_tier),
        )
    )
    return str(res["event"]["id"])


def _extract_tool_payload(call_result: Any) -> dict[str, Any]:
    if isinstance(call_result, tuple) and len(call_result) == 2 and isinstance(call_result[1], dict):
        return call_result[1]
    if hasattr(call_result, "structuredContent") and isinstance(call_result.structuredContent, dict):
        return call_result.structuredContent
    if isinstance(call_result, list) and call_result:
        return json.loads(call_result[0].text)
    raise AssertionError(f"Unexpected call_tool result shape: {type(call_result)!r}")


# ===========================================================================
# 1. (#545 P1-4) Warehouse Voice Effective-Count & Breakdown Alignment
# ===========================================================================


def test_warehouse_voice_aligns_with_rm_voice_allowed_and_breakdown(tmp_path: Path) -> None:
    """Warehouse voice.effective must match exact Agent-recallable rm_voice_allowed >= 1."""
    store = HubStore(tmp_path)
    base_ts = int(time.time() * 1000)
    try:
        # 1. Legacy/manual substantive (>=15 chars) -> rm_voice_allowed == 2 -> effective
        ev_legacy_long = _ingest_voice(
            store,
            source_id="v-legacy-long",
            text="今天下午三点和研发团队评审了新的仓储指标对齐方案。",
            t_start=base_ts - 10_000,
        )
        # 2. Legacy/manual short valid (<15 chars, >=4 normalized chars) -> rm_voice_allowed == 2 -> effective!
        # Previously wrongly marked as `filtered_short` by body_char_len >= 15 heuristic.
        ev_legacy_short_ok = _ingest_voice(
            store,
            source_id="v-legacy-short-ok",
            text="确认周二发布方案",  # 8 chars (<15), valid utterance
            t_start=base_ts - 20_000,
        )
        # 3. always_on verified dialogue -> rm_voice_allowed == 1 -> effective!
        ev_always_on_dialogue = _ingest_voice(
            store,
            source_id="v-always-on-dialogue",
            text="今天先把语音仓库统计对齐。好的，我下午把回归测试补齐。",
            spans=[
                {"start": 0.0, "end": 2.0, "speaker_slot": 1, "text": "今天先把语音仓库统计对齐。"},
                {"start": 2.0, "end": 4.5, "speaker_slot": 2, "text": "好的，我下午把回归测试补齐。"},
            ],
            context={
                "capture_mode": "always_on",
                "source_device": "iphone",
                "time_zone": "UTC",
            },
            t_start=base_ts - 30_000,
        )
        _stamp_voice_assessment(store, ev_always_on_dialogue, "dialogue")
        # 4. Redacted-tier manual clip -> rm_voice_allowed == 2 -> effective!
        ev_redacted_ok = _ingest_voice(
            store,
            source_id="v-redacted-ok",
            text="提醒自己明天上线前检查密钥脱敏配置与回归用例。",
            privacy_tier="redacted",
            t_start=base_ts - 40_000,
        )
        # 5. always_on ambient_media (>=15 chars) -> rm_voice_allowed == 0 -> filtered_ambient_or_unverified
        # Previously falsely counted as "effective" by body_char_len >= 15!
        ev_ambient = _ingest_voice(
            store,
            source_id="v-always-on-ambient",
            text="欢迎收听本期播客节目，接下来请听嘉宾分享行业趋势和广告时间。",
            context={
                "capture_mode": "always_on",
                "ambient_media": True,
                "source_device": "iphone",
                "time_zone": "UTC",
            },
            t_start=base_ts - 50_000,
        )
        _stamp_voice_assessment(store, ev_ambient, "ambient_media")
        # 6. always_on uncertain (>=15 chars) -> rm_voice_allowed == 0 -> filtered_ambient_or_unverified
        ev_uncertain = _ingest_voice(
            store,
            source_id="v-always-on-uncertain",
            text="这是一段背景人声较杂、说话人尚未核验通过的长语音转写片段。",
            context={
                "capture_mode": "always_on",
                "source_device": "iphone",
                "time_zone": "UTC",
            },
            t_start=base_ts - 60_000,
        )
        _stamp_voice_assessment(store, ev_uncertain, "uncertain")
        # 7. always_on unassessed low-VAD (>=15 chars) -> rm_voice_allowed == 0 -> filtered_ambient_or_unverified
        ev_unassessed = _ingest_voice(
            store,
            source_id="v-always-on-unassessed",
            text="这是一段尚未完成说话人判定的低语音占比环境录音转写内容。",
            context={
                "capture_mode": "always_on",
                "speaker_assessment": "",
                "speech_seconds": 0.2,
                "duration_seconds": 60.0,
                "source_device": "iphone",
                "time_zone": "UTC",
            },
            t_start=base_ts - 70_000,
        )
        # 8. Blocked short utterance (<15 chars & <4 normalized chars) -> rm_voice_allowed == 0 -> filtered_short
        ev_short_noise = _ingest_voice(
            store,
            source_id="v-short-noise",
            text="嗯好",  # 2 chars -> too_short_utterance
            t_start=base_ts - 80_000,
        )
        # 9. local_only voice -> local_only ONLY
        ev_local_only = _ingest_voice(
            store,
            source_id="v-local-only",
            text="本地私密语音备忘录，仅保存在设备端不进入 Agent 召回池。",
            privacy_tier="local_only",
            t_start=base_ts - 90_000,
        )
        # 10. Expired voice -> expired ONLY
        ev_expired = _ingest_voice(
            store,
            source_id="v-expired",
            text="这条语音记录已经超过了有效期，应归入已过期统计而非有效统计。",
            valid_until=base_ts - 5_000,
            t_start=base_ts - 100_000,
        )
        # 11. Deleted voice -> completely excluded
        ev_deleted = _ingest_voice(
            store,
            source_id="v-deleted",
            text="这条语音记录已经被软删除，不应出现在任何仓库统计计数中。",
            t_start=base_ts - 110_000,
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", (ev_deleted,))

        # Non-voice control rows to verify zero behavior regression
        _ingest_non_voice(
            store,
            source="ai_chat",
            source_id="ai-eff-1",
            text="Substantive AI engineering discussion about voice warehouse alignment.",
            t_start=base_ts - 15_000,
        )
        _ingest_non_voice(
            store,
            source="ai_chat",
            source_id="ai-short-1",
            text="ok",
            t_start=base_ts - 25_000,
        )
        _ingest_non_voice(
            store,
            source="calendar.local",
            source_id="cal-1",
            text="Standup",
            t_start=base_ts - 35_000,
        )

        # Ground-truth check via HubStore's own canonical rm_voice_allowed UDF
        expected_scores = {
            ev_legacy_long: 2,
            ev_legacy_short_ok: 2,
            ev_always_on_dialogue: 1,
            ev_redacted_ok: 2,
            ev_ambient: 0,
            ev_uncertain: 0,
            ev_unassessed: 0,
            ev_short_noise: 0,
            ev_local_only: 0,
            ev_expired: 2,  # Passes rm_voice_allowed, but raw_scope_sql excludes it via valid_until -> expired ONLY
        }
        with store._tx(False) as conn:
            for eid, expected_va in expected_scores.items():
                got_va = conn.execute(
                    "SELECT rm_voice_allowed(event_json, body_text, privacy_tier, body_blob_sha256) "
                    "FROM raw_events WHERE id = ?",
                    (eid,),
                ).fetchone()[0]
                assert int(got_va) == expected_va, f"{eid}: expected va={expected_va}, got {got_va}"

            gt_eff, gt_eff_chars = conn.execute(
                f"""SELECT COUNT(*), COALESCE(SUM(COALESCE(body_char_len, 0)), 0)
                    FROM raw_events
                    WHERE deleted = 0 AND source = 'voice' AND {raw_scope_sql(at_ms=base_ts)}
                      AND rm_voice_allowed(event_json, body_text, privacy_tier, body_blob_sha256) >= 1"""
            ).fetchone()
            assert (gt_eff, gt_eff_chars) == (4, gt_eff_chars)
            assert gt_eff_chars > 0

        # Direct snapshot check on a fresh RO connection (auto-registers rm_voice_allowed)
        snap = _warehouse_metrics_snapshot(
            tmp_path / "hub.sqlite3",
            now_ms=base_ts,
            data_dir=tmp_path,
        )
        v_snap = snap["by_source"]["voice"]
        assert v_snap["total"] == 10
        assert v_snap["shareable"] == 9
        assert v_snap["local_only"] == 1
        assert v_snap["expired"] == 1
        assert v_snap["effective"] == gt_eff == 4
        assert v_snap["effective_chars"] == gt_eff_chars
        assert v_snap["filtered_short"] == 1
        assert v_snap["filtered_ambient_or_unverified"] == 3
        assert (
            v_snap["local_only"]
            + v_snap["expired"]
            + v_snap["effective"]
            + v_snap["filtered_short"]
            + v_snap["filtered_ambient_or_unverified"]
            == v_snap["total"]
        )

        # End-to-end API check via /api/channels/warehouse-summary
        app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
        with TestClient(app) as client:
            resp = client.get("/api/channels/warehouse-summary?refresh=true")
            assert resp.status_code == 200, resp.text
            payload = resp.json()

        by_src = {s["source"]: s for s in payload["sources"]}
        v_api = by_src["voice"]
        assert v_api["total"] == 10
        assert v_api["effective"] == 4
        assert v_api["effective_chars"] == gt_eff_chars
        assert v_api["local_only"] == 1
        assert v_api["expired"] == 1
        assert v_api["filtered_short"] == 1
        assert v_api["filtered_ambient_or_unverified"] == 3
        assert v_api["effective_rate"] == round(4 / 10, 4)

        # Non-voice sources preserve existing behavior + uniform zero `filtered_ambient_or_unverified`
        assert by_src["ai_chat"]["total"] == 2
        assert by_src["ai_chat"]["effective"] == 1
        assert by_src["ai_chat"]["filtered_short"] == 1
        assert by_src["ai_chat"]["filtered_ambient_or_unverified"] == 0
        assert by_src["calendar.local"]["effective"] == 1
        assert by_src["calendar.local"]["filtered_ambient_or_unverified"] == 0

        # Top-level summary totals remain exact sums across all emitted sources
        assert payload["total_events"] == sum(s["total"] for s in payload["sources"]) == 13
        assert payload["effective_events"] == sum(s["effective"] for s in payload["sources"]) == 6
        assert payload["effective_chars"] == sum(s["effective_chars"] for s in payload["sources"])
    finally:
        store.close()


def test_warehouse_voice_ro_conn_in_transaction_blobs_and_legacy_schema(tmp_path: Path) -> None:
    """Verify RO-conn UDF auto-registration inside BEGIN..COMMIT, L0.5 blob fail-closed parity, and legacy schema."""
    store = HubStore(tmp_path)
    base_ts = int(time.time() * 1000)
    try:
        ev_blob = _ingest_voice(
            store,
            source_id="v-blob-tiered",
            text="这是一段已经分级到 L0.5 内容寻址存储中的长语音转写记录，应当可被 Agent 召回。",
            t_start=base_ts - 15_000,
        )
        full_text = "这是一段已经分级到 L0.5 内容寻址存储中的长语音转写记录，应当可被 Agent 召回。"
        blobs = BlobStore(tmp_path / "blobs", create=True)
        sha, _ = blobs.put_text(full_text)
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET body_text = ?, body_blob_sha256 = ?, body_char_len = ? WHERE id = ?",
                ("", sha, len(full_text), ev_blob),
            )
    finally:
        store.close()

    # 1. Bare read-only SQLite connection INSIDE BEGIN..COMMIT without pre-registered rm_voice_allowed
    db_path = tmp_path / "hub.sqlite3"
    ro_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, isolation_level=None, timeout=2.0)
    ro_conn.row_factory = sqlite3.Row
    ro_conn.execute("PRAGMA query_only = ON")
    try:
        ro_conn.execute("BEGIN")
        snap1 = _warehouse_metrics_snapshot(db_path, conn=ro_conn, now_ms=base_ts, data_dir=tmp_path)
        snap2 = _warehouse_metrics_snapshot(db_path, conn=ro_conn, now_ms=base_ts, data_dir=tmp_path)
        ro_conn.execute("COMMIT")
        assert snap1["by_source"]["voice"]["effective"] == 1
        assert snap1["by_source"]["voice"]["effective_chars"] == len(full_text)
        assert snap1["by_source"]["voice"]["filtered_ambient_or_unverified"] == 0
        assert snap2["by_source"]["voice"] == snap1["by_source"]["voice"]

        # Corrupt / delete the L0.5 blob -> eligible_voice(strict=True) fails closed -> effective drops to 0!
        blob_path = blobs._path_for(sha)
        blob_path.unlink()
        ro_conn.execute("BEGIN")
        snap_missing_blob = _warehouse_metrics_snapshot(
            db_path, conn=ro_conn, now_ms=base_ts, data_dir=tmp_path
        )
        ro_conn.execute("COMMIT")
        assert snap_missing_blob["by_source"]["voice"]["effective"] == 0
        assert snap_missing_blob["by_source"]["voice"]["filtered_ambient_or_unverified"] == 1
    finally:
        ro_conn.close()

    # 2. Legacy pre-blob schema (raw_events without body_blob_sha256 column) -> 3-arg fallback works cleanly
    legacy_db = tmp_path / "legacy.sqlite3"
    lconn = sqlite3.connect(str(legacy_db))
    lconn.executescript(
        """
        CREATE TABLE raw_events (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            t_start INTEGER NOT NULL,
            privacy_tier TEXT NOT NULL,
            body_text TEXT,
            body_char_len INTEGER,
            event_json TEXT,
            deleted INTEGER NOT NULL DEFAULT 0,
            valid_until INTEGER
        );
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            deleted INTEGER NOT NULL DEFAULT 0,
            needs_review INTEGER DEFAULT 0,
            decayed INTEGER DEFAULT 0,
            expires_at INTEGER
        );
        CREATE TABLE collector_status (
            collector TEXT,
            source TEXT,
            status TEXT,
            watermark TEXT,
            message TEXT,
            updated_at INTEGER
        );
        """
    )
    lconn.execute(
        "INSERT INTO raw_events VALUES (?, 'voice', ?, 'shareable', ?, ?, ?, 0, NULL)",
        ("ev_legacy_1", base_ts - 1000, "确认周二发布方案", 8, "{}"),
    )
    lconn.execute(
        "INSERT INTO raw_events VALUES (?, 'voice', ?, 'shareable', ?, ?, ?, 0, NULL)",
        (
            "ev_legacy_2",
            base_ts - 2000,
            "欢迎收听本期节目，这是一段超过十五字的环境媒体音频。",
            24,
            json.dumps({"context": {"capture_mode": "always_on", "speaker_assessment": "ambient_media"}}),
        ),
    )
    lconn.commit()
    lconn.close()

    legacy_snap = _warehouse_metrics_snapshot(legacy_db, now_ms=base_ts, data_dir=tmp_path / "legacy_dir")
    lv = legacy_snap["by_source"]["voice"]
    assert lv["total"] == 2
    assert lv["effective"] == 1
    assert lv["filtered_short"] == 0
    assert lv["filtered_ambient_or_unverified"] == 1


def test_warehouse_voice_all_local_only_or_expired_and_index_plan(tmp_path: Path) -> None:
    """All-local_only/expired voice yields zero effective; voice query uses idx_raw_warehouse_stats."""
    store = HubStore(tmp_path)
    base_ts = int(time.time() * 1000)
    try:
        _ingest_voice(
            store,
            source_id="v-priv",
            text="本地私密录音内容，完全不应该进入有效召回计数。",
            privacy_tier="local_only",
            t_start=base_ts - 10_000,
        )
        _ingest_voice(
            store,
            source_id="v-exp",
            text="已经过期的语音录音内容，不应计入有效计数。",
            valid_until=base_ts - 1_000,
            t_start=base_ts - 20_000,
        )
    finally:
        store.close()

    db_path = tmp_path / "hub.sqlite3"
    snap = _warehouse_metrics_snapshot(db_path, now_ms=base_ts, data_dir=tmp_path)
    v = snap["by_source"]["voice"]
    assert v["total"] == 2
    assert v["local_only"] == 1
    assert v["expired"] == 1
    assert v["effective"] == 0
    assert v["effective_chars"] == 0
    assert v["filtered_short"] == 0
    assert v["filtered_ambient_or_unverified"] == 0

    # Verify voice query plan hits idx_raw_warehouse_stats (never full table SCAN)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    try:
        _ensure_voice_policy_registered(conn, data_dir=tmp_path)
        va_expr = _warehouse_voice_allowed_sql(conn)
        scope = raw_scope_sql(at_ms=base_ts)
        plan = " ".join(
            str(r[3])
            for r in conn.execute(
                f"""EXPLAIN QUERY PLAN
                    SELECT COALESCE(body_char_len, 0), {va_expr}
                    FROM raw_events
                    WHERE deleted = 0 AND source = 'voice' AND {scope}"""
            ).fetchall()
        )
        assert "SEARCH raw_events USING INDEX idx_raw_warehouse_stats" in plan, plan
        assert "SCAN raw_events" not in plan, plan
    finally:
        conn.close()


# ===========================================================================
# 2. (#539 P2-10) Exit Redaction for context://curation-rules & get_curation_rules
# ===========================================================================


def test_curation_rules_resource_and_tool_redact_pasted_secrets_and_pii(tmp_path: Path) -> None:
    """User-editable curation skill markdown must pass through redact_sensitive_text on MCP exit."""
    hub_dir = tmp_path / "hub_curation_redact"
    store = HubStore(hub_dir)
    secret_openai = "sk-" + "proj-" + "fake1234567890abcdefghij1234567890"
    secret_ghp = "ghp" + "_" + "FakeToken1234567890abcdefghij1234567890"
    secret_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    secret_ip = "192.168.10.42"
    secret_email = "curator-leak" + "@example.com"
    secret_phone = "139" + "12345678"
    secret_pass = "MySecret" + "Pass99!"
    benign_rule = "Keep MEMORY.md <= 200 lines and convert relative dates to YYYY-MM-DD."

    custom_skill = (
        "---\n"
        "name: context-curator\n"
        "version: \"3.0\"\n"
        "description: Custom user curation rules\n"
        "---\n\n"
        f"# Custom Curator Rules\n\n"
        f"- {benign_rule}\n"
        f"- Accidental OpenAI key: {secret_openai}\n"
        f"- Accidental GitHub PAT: {secret_ghp}\n"
        f"- Accidental AWS key: {secret_aws}\n"
        f"- Internal host: {secret_ip}\n"
        f"- Contact: {secret_email} / {secret_phone}\n"
        f"- password: {secret_pass}\n"
    )
    skill_path = hub_dir / "skills" / "context-curator" / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(custom_skill, encoding="utf-8")

    leaked_literals = (
        secret_openai,
        secret_ghp,
        secret_aws,
        secret_ip,
        secret_email,
        secret_phone,
        secret_pass,
    )

    try:
        async def _verify() -> None:
            full_srv = mcp_server.build_mcp_server(store, profile="full")
            compact_srv = mcp_server.build_mcp_server(store, profile="compact")

            # 1. MCP Resource `context://curation-rules`
            res_parts = await full_srv.read_resource("context://curation-rules")
            assert len(res_parts) == 1
            res_text = str(res_parts[0].content)
            assert benign_rule in res_text
            assert "[REDACTED:" in res_text
            for secret in leaked_literals:
                assert secret not in res_text, f"context://curation-rules leaked {secret!r}"

            # 2. MCP Tool `get_curation_rules` (full profile)
            tool_payload = _extract_tool_payload(await full_srv.call_tool("get_curation_rules", {}))
            assert set(tool_payload.keys()) >= {"version", "source_path", "rules_markdown", "outbound_redacted_tags"}
            assert benign_rule in tool_payload["rules_markdown"]
            assert "[REDACTED:" in tool_payload["rules_markdown"]
            assert len(tool_payload["outbound_redacted_tags"]) >= 5
            tool_dumped = json.dumps(tool_payload, ensure_ascii=False)
            for secret in leaked_literals:
                assert secret not in tool_dumped, f"get_curation_rules leaked {secret!r}"

            # 3. Parity with `consolidate_memory(action="rules")` (compact profile)
            compact_payload = _extract_tool_payload(
                await compact_srv.call_tool("consolidate_memory", {"action": "rules"})
            )
            assert compact_payload["rules_markdown"] == tool_payload["rules_markdown"]
            assert compact_payload["rules_markdown"] == res_text

            # 4. Clean skill (no secrets) returns unmodified markdown without spurious redaction tags
            clean_skill = (
                "---\n"
                "name: context-curator\n"
                "version: \"3.0\"\n"
                "description: Clean curation rules\n"
                "---\n\n"
                f"# Clean Rules\n\n- {benign_rule}\n"
            )
            skill_path.write_text(clean_skill, encoding="utf-8")
            clean_res = str((await full_srv.read_resource("context://curation-rules"))[0].content)
            clean_tool = _extract_tool_payload(await full_srv.call_tool("get_curation_rules", {}))
            assert clean_res == clean_skill
            assert clean_tool["rules_markdown"] == clean_skill
            assert "outbound_redacted_tags" not in clean_tool

            # 5. Pause gate still fails closed on both resource and tool
            (hub_dir / PAUSE_SNAPSHOT_FILENAME).write_text('{"paused": true}', encoding="utf-8")
            paused_res = json.loads(
                str((await full_srv.read_resource("context://curation-rules"))[0].content)
            )
            paused_tool = _extract_tool_payload(await full_srv.call_tool("get_curation_rules", {}))
            assert paused_res == {"paused": True}
            assert paused_tool == {"paused": True, "items": []}

        asyncio.run(_verify())
    finally:
        store.close()
