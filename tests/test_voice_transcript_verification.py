"""Comprehensive tests for REC-65: Machine ASR vs Human-Verified Transcript Provenance."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.models import (
    MemoryCurationIn,
    Privacy,
    Provenance,
    RawEventIn,
    classify_transcript_verification,
    now_ms,
)
from context_hub.store import HubStore


def _find_jsdom_node_modules() -> Path | None:
    repo_root = Path(__file__).resolve().parents[1]
    direct = repo_root / "extensions" / "browser" / "node_modules"
    if (direct / "jsdom").exists():
        return direct
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            common_git = Path(res.stdout.strip())
            if not common_git.is_absolute():
                common_git = (repo_root / common_git).resolve()
            cand = common_git.parent / "extensions" / "browser" / "node_modules"
            if (cand / "jsdom").exists():
                return cand
    except Exception:
        pass
    return None


def _run_jsdom_script(tmp_path: Path, name: str, script: str) -> dict:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM UI test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / f"{name}_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM {name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, f"Expected JSON summary line from JSDOM {name}"
    return json.loads(lines[-1])


def test_classify_transcript_verification_explicit_and_historical_inference() -> None:
    # 1. Non-voice / non-transcript returns None
    assert classify_transcript_verification("browser", {"asr_engine": "sensevoice-small"}) is None
    assert classify_transcript_verification("ai_chat", {}, kind="turn") is None

    # 2. Explicit transcript_status / verification_status takes precedence
    exp_human = classify_transcript_verification(
        "voice",
        {
            "asr_engine": "sensevoice-small",
            "transcript_status": "human_verified",
            "verified_at_ms": 1_765_000_000_000,
            "raw_asr_transcript": "原始误识文本",
        },
    )
    assert exp_human == {
        "status": "human_verified",
        "label": "已人工校对",
        "asr_engine": "sensevoice-small",
        "verified_at_ms": 1_765_000_000_000,
        "has_raw_asr_backup": True,
    }

    exp_asr_override = classify_transcript_verification(
        "voice",
        {
            "asr_engine": "manual_import",
            "verification_status": "machine_asr",
        },
        provenance={"connector": "record-for-agent/manual-import"},
    )
    assert exp_asr_override is not None
    assert exp_asr_override["status"] == "machine_asr"
    assert exp_asr_override["label"] == "机器转写 (ASR)"

    # 3. Historical rows without explicit status (zero schema migration)
    hist_asr = classify_transcript_verification(
        "voice",
        {"asr_engine": "apple-speech-transcriber"},
        provenance={"connector": "record-for-agent/library"},
    )
    assert hist_asr == {
        "status": "machine_asr",
        "label": "机器转写 (ASR)",
        "asr_engine": "apple-speech-transcriber",
        "verified_at_ms": None,
        "has_raw_asr_backup": False,
    }

    hist_unknown = classify_transcript_verification("voice", None)
    assert hist_unknown == {
        "status": "machine_asr",
        "label": "机器转写 (ASR)",
        "asr_engine": "unknown",
        "verified_at_ms": None,
        "has_raw_asr_backup": False,
    }

    hist_manual_engine = classify_transcript_verification("voice", {"asr_engine": "manual_import"})
    assert hist_manual_engine is not None
    assert hist_manual_engine["status"] == "human_verified"
    assert hist_manual_engine["label"] == "已人工校对"

    hist_manual_conn = classify_transcript_verification(
        "voice",
        {},
        provenance={"connector": "record-for-agent/manual-import"},
    )
    assert hist_manual_conn is not None
    assert hist_manual_conn["status"] == "human_verified"
    assert hist_manual_conn["asr_engine"] == "manual_import"

    hist_flag = classify_transcript_verification(
        "notes.audio",
        {"human_verified": True, "asr_engine": "whisper-large"},
        kind="transcript_segment",
    )
    assert hist_flag is not None
    assert hist_flag["status"] == "human_verified"
    assert hist_flag["asr_engine"] == "whisper-large"


def test_hubstore_verify_voice_transcript_fts_recall_pack_expand_and_l0_immutability(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_voice"
    store = HubStore(hub_dir)
    ts = now_ms()

    # Ingest a voice event with an ASR homophone error ("南京" instead of "蓝鲸")
    asr_event = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=ts - 120_000,
            t_end=ts - 60_000,
            actor="self",
            project="proj_voice",
            content={
                "title": "[语音 12-08 09:00] 南京把周三的会议改到九点",
                "text": "南京把周三的会议改到九点",
                "transcript": "南京把周三的会议改到九点",
            },
            context={"asr_engine": "sensevoice-small", "duration_seconds": 60.0},
            provenance=Provenance(connector="record-for-agent/library", source_id="v-asr-1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]
    asr_id = asr_event["id"]
    assert asr_event["transcript_verification"]["status"] == "machine_asr"
    assert asr_event["transcript_verification"]["asr_engine"] == "sensevoice-small"

    # Also ingest a second unverified voice event to verify side-by-side distinction in context packs
    asr_event_2 = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=ts - 50_000,
            t_end=ts - 20_000,
            actor="self",
            project="proj_voice",
            content={
                "title": "蓝鲸接口评审录音",
                "text": "蓝鲸接口评审草稿先记下来",
                "transcript": "蓝鲸接口评审草稿先记下来",
            },
            context={"asr_engine": "apple-speech-transcriber", "duration_seconds": 30.0},
            provenance=Provenance(connector="record-for-agent/library", source_id="v-asr-2"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]
    asr_id_2 = asr_event_2["id"]

    # Non-voice event for error-path verification
    browser_event = store.ingest_event(
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=ts - 10_000,
            actor="self",
            content={"title": "Doc", "text": "hello world"},
            provenance=Provenance(connector="browser", source_id="b-1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]
    assert "transcript_verification" not in browser_event

    # Error handling: missing ID -> KeyError; non-voice -> ValueError; empty text -> ValueError
    with pytest.raises(KeyError):
        store.verify_voice_transcript("raw_nonexistent")
    with pytest.raises(ValueError, match="voice"):
        store.verify_voice_transcript(browser_event["id"])
    with pytest.raises(ValueError, match="empty"):
        store.verify_voice_transcript(asr_id, verified_text="   ")

    # Snapshot L0 JSONL before verification so we can prove L0 stays strictly immutable
    l0_files = sorted((hub_dir / "raw").rglob("*.jsonl"))
    assert l0_files, "Expected L0 raw JSONL log"
    l0_before = {p: p.read_text(encoding="utf-8") for p in l0_files}

    # Before verification: search_context and get_context_pack mark asr_event as machine_asr
    pre_search = store.search_context("南京", agent=True, use_semantic=False)
    pre_hit = next(r for r in pre_search["raw_matches"] if r["id"] == asr_id)
    assert pre_hit["transcript_status"] == "machine_asr"
    assert pre_hit["asr_engine"] == "sensevoice-small"

    pre_pack = store.get_context_pack(query="南京", agent=True)
    pre_pack_hit = next(r for r in pre_pack["raw_evidence"] if r["id"] == asr_id)
    assert pre_pack_hit["transcript_status"] == "machine_asr"
    assert pre_pack_hit["asr_engine"] == "sensevoice-small"
    assert "(voice · ASR 机器转写: sensevoice-small)" in pre_pack["rendered_markdown"]

    # Owner corrects homophone "南京" -> "蓝鲸" and verifies
    updated = store.verify_voice_transcript(
        asr_id,
        verified_text="蓝鲸把周三的会议改到九点",
        verified=True,
        actor="owner",
    )
    assert updated["revision"] == 2
    assert updated["body_text"] == "蓝鲸把周三的会议改到九点"
    assert updated["content"]["text"] == "蓝鲸把周三的会议改到九点"
    assert updated["context"]["transcript_status"] == "human_verified"
    assert updated["context"]["verified_by"] == "owner"
    assert isinstance(updated["context"]["verified_at_ms"], int)
    assert updated["context"]["raw_asr_transcript"] == "南京把周三的会议改到九点"
    assert updated["transcript_verification"]["status"] == "human_verified"
    assert updated["transcript_verification"]["has_raw_asr_backup"] is True

    # Second edit must NEVER overwrite the original raw_asr_transcript backup!
    updated2 = store.verify_voice_transcript(
        asr_id,
        verified_text="蓝鲸项目把周三的会议改到九点",
        verified=True,
        actor="owner",
    )
    assert updated2["revision"] == 3
    assert updated2["context"]["raw_asr_transcript"] == "南京把周三的会议改到九点"

    # L0 JSONL stayed 100% immutable
    for p, before_txt in l0_before.items():
        assert p.read_text(encoding="utf-8") == before_txt

    # FTS5 now recalls the corrected term "蓝鲸" with transcript_status="human_verified"
    post_search = store.search_context("蓝鲸", agent=True, use_semantic=False)
    by_id = {r["id"]: r for r in post_search["raw_matches"]}
    assert asr_id in by_id
    assert by_id[asr_id]["transcript_status"] == "human_verified"
    assert by_id[asr_id]["asr_engine"] == "sensevoice-small"
    assert asr_id_2 in by_id
    assert by_id[asr_id_2]["transcript_status"] == "machine_asr"
    assert by_id[asr_id_2]["asr_engine"] == "apple-speech-transcriber"

    # Context pack JSON + rendered Markdown clearly distinguish verified vs ASR side-by-side
    post_pack = store.get_context_pack(query="蓝鲸", agent=True)
    pack_by_id = {r["id"]: r for r in post_pack["raw_evidence"]}
    assert pack_by_id[asr_id]["transcript_status"] == "human_verified"
    assert pack_by_id[asr_id_2]["transcript_status"] == "machine_asr"
    assert "(voice · 已人工校对)" in post_pack["rendered_markdown"]
    assert "(voice · ASR 机器转写: apple-speech-transcriber)" in post_pack["rendered_markdown"]

    # expand(raw) and expand(episode, level="overview") both surface transcript verification
    exp_raw = store.expand(asr_id, kind="raw", agent=True)
    assert exp_raw["record"]["transcript_verification"]["status"] == "human_verified"
    assert exp_raw["record"]["context"]["raw_asr_transcript"] == "南京把周三的会议改到九点"

    ep_id = updated2["episode_id"]
    assert ep_id
    exp_ep = store.expand(ep_id, kind="episode", level="overview", agent=True)
    ep_evs = {e["id"]: e for e in exp_ep["record"]["events"]}
    assert ep_evs[asr_id]["transcript_status"] == "human_verified"
    assert ep_evs[asr_id_2]["transcript_status"] == "machine_asr"

    # Reverting back to machine_asr preserves raw_asr_transcript backup and flips status
    reverted = store.verify_voice_transcript(asr_id, verified=False, actor="owner")
    assert reverted["revision"] == 4
    assert reverted["transcript_verification"]["status"] == "machine_asr"
    assert reverted["context"]["raw_asr_transcript"] == "南京把周三的会议改到九点"


def test_workbench_voice_verify_upload_stream_and_memory_atlas_provenance_apis(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_api"
    store = HubStore(hub_dir)
    ts = now_ms()

    asr_ev = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=ts - 90_000,
            t_end=ts - 30_000,
            actor="self",
            project="proj_atlas",
            content={"title": "语音记录 Alpha", "text": "南京发布计划周四评审"},
            context={"asr_engine": "sensevoice-small", "duration_seconds": 60.0},
            provenance=Provenance(connector="record-for-agent/library", source_id="api-v-1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]
    asr_id = asr_ev["id"]

    # Create a durable memory backed by this voice raw event
    mem = store.save_manual_memory(
        MemoryCurationIn(
            kind="fact",
            title="发布评审时间",
            body="周四进行发布计划评审",
            project="proj_atlas",
            scope="project",
            evidence_ids=[asr_id],
        ),
        author="owner",
    )

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Manual .txt upload defaults to human_verified; verified=False tags machine_asr
    up_verified = client.post(
        "/api/channels/voice/upload",
        json={"filename": "notes_verified.md", "content": "人工整理好的会议纪要"},
    )
    assert up_verified.status_code == 200
    assert up_verified.json()["transcript_status"] == "human_verified"

    up_unverified = client.post(
        "/api/channels/voice/upload",
        json={"filename": "notes_raw.txt", "content": "未校对的转写文本", "verified": False},
    )
    assert up_unverified.status_code == 200
    assert up_unverified.json()["transcript_status"] == "machine_asr"

    # 2. Voice channel events endpoint reports counts & per-item transcript_status
    stream_before = client.get("/api/channels/source/voice/events").json()
    assert stream_before["stats"]["recording_count"] == 3
    assert stream_before["stats"]["verified_count"] == 1
    assert stream_before["stats"]["asr_count"] == 2
    by_id_before = {it["id"]: it for it in stream_before["items"]}
    assert by_id_before[asr_id]["transcript_status"] == "machine_asr"
    assert by_id_before[asr_id]["transcript_status_label"] == "机器转写 (ASR)"
    assert "raw_asr_transcript" not in by_id_before[asr_id]

    # 3. Memory Atlas + Forward Provenance + Reverse Provenance + Graph expose machine_asr before verification
    atlas_before = client.get("/api/memory/atlas").json()
    assert atlas_before["evidence_index"][asr_id]["transcript_status"] == "machine_asr"
    assert atlas_before["evidence_index"][asr_id]["asr_engine"] == "sensevoice-small"

    prov_mem_before = client.get(f"/api/memory/provenance/{mem['id']}").json()
    ev_item_before = prov_mem_before["evidence_groups"][0]["events"][0]
    assert ev_item_before["transcript_status"] == "machine_asr"
    assert ev_item_before["asr_engine"] == "sensevoice-small"

    prov_raw_before = client.get(f"/api/memory/provenance/{asr_id}", params={"target_kind": "raw"}).json()
    assert prov_raw_before["target"]["transcript_status"] == "machine_asr"
    assert prov_raw_before["target"]["asr_engine"] == "sensevoice-small"

    graph_before = client.get("/api/memory/graph").json()
    raw_node_before = next(n for n in graph_before["nodes"] if n["id"] == asr_id)
    assert raw_node_before["meta"]["transcript_status"] == "machine_asr"

    # 4. POST /api/channels/voice/{id}/verify updates text, preserves backup, and returns 404/400 on bad input
    assert client.post("/api/channels/voice/raw_missing/verify", json={"verified": True}).status_code == 404
    assert (
        client.post(f"/api/channels/voice/{asr_id}/verify", json={"verified": True, "verified_text": "  "}).status_code
        == 400
    )

    r_ver = client.post(
        f"/api/channels/voice/{asr_id}/verify",
        json={"verified": True, "verified_text": "蓝鲸发布计划周四评审"},
    )
    assert r_ver.status_code == 200
    vj = r_ver.json()
    assert vj["ok"] is True
    assert vj["transcript_status"] == "human_verified"
    assert vj["body_text"] == "蓝鲸发布计划周四评审"
    assert vj["raw_asr_transcript"] == "南京发布计划周四评审"
    assert vj["verified_at_ms"] is not None

    # 5. Voice stream stats + item and Memory Atlas provenance reflect human_verified immediately
    stream_after = client.get("/api/channels/source/voice/events").json()
    assert stream_after["stats"]["verified_count"] == 2
    assert stream_after["stats"]["asr_count"] == 1
    by_id_after = {it["id"]: it for it in stream_after["items"]}
    assert by_id_after[asr_id]["transcript_status"] == "human_verified"
    assert by_id_after[asr_id]["transcript_status_label"] == "已人工校对"
    assert by_id_after[asr_id]["raw_asr_transcript"] == "南京发布计划周四评审"
    assert by_id_after[asr_id]["verified_at_ms"] is not None

    prov_mem_after = client.get(f"/api/memory/provenance/{mem['id']}").json()
    ev_item_after = prov_mem_after["evidence_groups"][0]["events"][0]
    assert ev_item_after["transcript_status"] == "human_verified"
    assert ev_item_after["has_raw_asr_backup"] is True

    prov_raw_after = client.get(f"/api/memory/provenance/{asr_id}", params={"target_kind": "raw"}).json()
    assert prov_raw_after["target"]["transcript_status"] == "human_verified"
    assert prov_raw_after["target"]["has_raw_asr_backup"] is True


def test_rec65_voice_channel_and_memory_atlas_verification_ui_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#channels',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__verifyPosts = [];
    win.__voiceVerified = false;
    win.__voiceText = '南京把周三的会议改到九点';
    win.__voiceRawBackup = null;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    const now = Date.now();
    win.fetch = async (url, opts) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.includes('/api/channels/voice/raw_voice_asr/verify')) {
        const payload = JSON.parse(String((opts && opts.body) || '{}'));
        win.__verifyPosts.push(payload);
        if (payload.verified_text && payload.verified_text !== win.__voiceText) {
          win.__voiceRawBackup = win.__voiceText;
          win.__voiceText = payload.verified_text;
        }
        win.__voiceVerified = Boolean(payload.verified);
        return ok({
          ok: true,
          id: 'raw_voice_asr',
          transcript_status: win.__voiceVerified ? 'human_verified' : 'machine_asr',
          body_text: win.__voiceText,
          raw_asr_transcript: win.__voiceRawBackup,
        });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'voice', label: '语音记录', collector_name: 'audio', counts: { total: 2 }, is_plugin: false, category: 'core' },
          ],
          im_sessions: [],
          doctors: { audio: { asr: { sherpa_onnx_installed: true, sensevoice_ready: true } } },
        });
      }
      if (u.startsWith('/api/channels/source/voice/events')) {
        return ok({
          total: 2,
          shareable: 2,
          local_only: 0,
          by_kind: { transcript_segment: 2 },
          by_sub: {},
          stats: {
            total_duration_seconds: 120,
            recording_count: 2,
            verified_count: win.__voiceVerified ? 2 : 1,
            asr_count: win.__voiceVerified ? 0 : 1,
          },
          items: [
            {
              id: 'raw_voice_asr',
              source: 'voice',
              kind: 'transcript_segment',
              title: '站会语音转写',
              body_text: win.__voiceText,
              t_start: now - 20000,
              duration_seconds: 60,
              asr_engine: 'sensevoice-small',
              transcript_status: win.__voiceVerified ? 'human_verified' : 'machine_asr',
              transcript_status_label: win.__voiceVerified ? '已人工校对' : '机器转写 (ASR)',
              raw_asr_transcript: win.__voiceRawBackup,
              privacy_tier: 'shareable',
              derived_count: 1,
              spans: [],
            },
            {
              id: 'raw_voice_human',
              source: 'voice',
              kind: 'transcript_segment',
              title: '手工校对纪要',
              body_text: '已人工确认的发布排期',
              t_start: now - 40000,
              duration_seconds: 60,
              asr_engine: 'manual_import',
              transcript_status: 'human_verified',
              transcript_status_label: '已人工校对',
              privacy_tier: 'shareable',
              derived_count: 0,
              spans: [],
            },
          ],
        });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        return ok({
          user_profile: {},
          project_profiles: { 'proj-voice': { summary: '语音项目' } },
          memories: [
            {
              id: 'mem_v1',
              kind: 'fact',
              title: '周三会议时间',
              body: '蓝鲸周三会议定在九点',
              project: 'proj-voice',
              privacy_tier: 'shareable',
              evidence_count: 2,
              shared_evidence_count: 0,
              updated_at: now - 10000,
              evidence_sources: ['voice'],
            },
          ],
          decisions: [],
          summary: { active_memories: 1, active_decisions: 0 },
        });
      }
      if (u.startsWith('/api/memory/provenance/mem_v1')) {
        return ok({
          target_kind: 'memory',
          target_id: 'mem_v1',
          target: { id: 'mem_v1', artifact_type: 'memory', kind: 'fact', title: '周三会议时间', body: '蓝鲸周三会议定在九点', project: 'proj-voice' },
          evidence_groups: [
            {
              episode_id: 'ep_v1',
              title: '晨会录音',
              primary_source: 'voice',
              t_start: now - 60000,
              t_end: now - 10000,
              events: [
                {
                  id: 'raw_voice_asr',
                  raw_id: 'raw_voice_asr',
                  source: 'voice',
                  source_label: '语音记录',
                  title: '站会语音转写',
                  snippet: '南京把周三的会议改到九点',
                  t_start: now - 20000,
                  privacy_tier: 'shareable',
                  shared_by_count: 1,
                  transcript_status: 'machine_asr',
                  asr_engine: 'sensevoice-small',
                  exchange_window: [],
                },
                {
                  id: 'raw_voice_human',
                  raw_id: 'raw_voice_human',
                  source: 'voice',
                  source_label: '语音记录',
                  title: '手工校对纪要',
                  snippet: '已人工确认的发布排期',
                  t_start: now - 40000,
                  privacy_tier: 'shareable',
                  transcript_status: 'human_verified',
                  asr_engine: 'manual_import',
                  exchange_window: [],
                },
              ],
            },
          ],
          shared_artifacts: [],
        });
      }
      if (u.startsWith('/api/memory/provenance/raw_voice_asr')) {
        return ok({
          target_kind: 'raw',
          target_id: 'raw_voice_asr',
          target: {
            id: 'raw_voice_asr',
            raw_id: 'raw_voice_asr',
            source: 'voice',
            source_label: '语音记录',
            title: '站会语音转写',
            body_preview: '南京把周三的会议改到九点',
            t_start: now - 20000,
            privacy_tier: 'shareable',
            transcript_status: 'machine_asr',
            asr_engine: 'sensevoice-small',
          },
          derived_memories: [{ id: 'mem_v1', artifact_type: 'memory', kind: 'fact', title: '周三会议时间' }],
          derived_decisions: [],
          exchange_window: [],
          l1_links: [],
        });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 1, installed_count: 1 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: {} });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  w.switchTab('channels', 'voice');
  await new Promise((r) => setTimeout(r, 220));

  const chTab = doc.getElementById('tab-channels');
  const voiceHtmlInitial = chTab.innerHTML;
  const initialFilled = Array.from(chTab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const initialDanger = Array.from(chTab.querySelectorAll('.md-btn--danger')).map((b) => b.textContent.trim());
  const rowChips = Array.from(chTab.querySelectorAll('.mid-item [data-voice-status]')).map((el) => ({
    status: el.dataset.voiceStatus,
    cls: el.className,
    text: el.textContent.trim(),
  }));
  const detailChipBefore = chTab.querySelector('.detail-head [data-voice-status]')?.textContent?.trim();

  // Open inline correction editor -> CTA invariants MUST still hold!
  chTab.querySelector('[data-ch-action="toggle-voice-edit"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const ta = doc.getElementById('voiceVerifyTextarea');
  const editFilled = Array.from(chTab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const editDanger = Array.from(chTab.querySelectorAll('.md-btn--danger')).map((b) => b.textContent.trim());
  ta.value = '蓝鲸把周三的会议改到九点';
  ta.dispatchEvent(new w.Event('input', { bubbles: true }));
  chTab.querySelector('[data-ch-action="save-voice-verify"]')?.click();
  await new Promise((r) => setTimeout(r, 140));

  const detailChipAfter = chTab.querySelector('.detail-head [data-voice-status]')?.textContent?.trim();
  const hasAsrBackupDetails = chTab.textContent.includes('查看原始机器转写 (ASR) 备份');
  const afterFilled = Array.from(chTab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const afterDanger = Array.from(chTab.querySelectorAll('.md-btn--danger')).map((b) => b.textContent.trim());

  // Check Memory Atlas evidence disclosure + reverse raw provenance drawer chips
  w.switchTab('memory');
  await new Promise((r) => setTimeout(r, 220));
  const memTab = doc.getElementById('tab-memory');
  memTab.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await new Promise((r) => setTimeout(r, 140));
  memTab.querySelector('[data-ma-action="toggle-evidence"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const atlasEvChips = Array.from(memTab.querySelectorAll('[data-ma-voice-status]')).map((el) => ({
    status: el.dataset.maVoiceStatus,
    cls: el.className,
    text: el.textContent.trim(),
  }));

  // Click reverse provenance inspect-raw on ASR evidence
  memTab.querySelector('[data-ma-action="inspect-raw"][data-raw-id="raw_voice_asr"]')?.click();
  await new Promise((r) => setTimeout(r, 140));
  const reverseChip = memTab.querySelector('.mv2-sheet-meta [data-ma-voice-status]');
  const reverseMetaText = memTab.querySelector('.mv2-sheet-meta')?.textContent?.trim() || '';

  console.log(JSON.stringify({
    errs: w.__errs,
    initialFilled,
    initialDanger,
    editFilled,
    editDanger,
    afterFilled,
    afterDanger,
    hasInlineInVoiceView: /\bon(?:click|change|input|keydown|dblclick)\s*=/i.test(voiceHtmlInitial),
    rowChips,
    detailChipBefore,
    detailChipAfter,
    verifyPosts: w.__verifyPosts,
    hasAsrBackupDetails,
    atlasEvChips,
    reverseChipText: reverseChip ? reverseChip.textContent.trim() : null,
    reverseChipStatus: reverseChip ? reverseChip.dataset.maVoiceStatus : null,
    reverseMetaHasVoiceLabel: reverseMetaText.includes('语音记录'),
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "rec65_voice_ui", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["hasInlineInVoiceView"] is False
    assert out["initialFilled"] == ["同步"]
    assert out["initialDanger"] == ["删除"]
    assert out["editFilled"] == ["同步"]
    assert out["editDanger"] == ["删除"]
    assert out["afterFilled"] == ["同步"]
    assert out["afterDanger"] == ["删除"]
    assert [c["status"] for c in out["rowChips"]] == ["machine_asr", "human_verified"]
    assert "amber" not in out["rowChips"][0]["cls"] and out["rowChips"][0]["text"] == "机器转写"
    assert "is-verified" in out["rowChips"][1]["cls"] and out["rowChips"][1]["text"] == "✓ 已人工校对"
    assert out["detailChipBefore"] == "机器转写"
    assert out["detailChipAfter"] == "✓ 已人工校对"
    assert out["verifyPosts"] == [{"verified": True, "verified_text": "蓝鲸把周三的会议改到九点"}]
    assert out["hasAsrBackupDetails"] is True
    assert [c["status"] for c in out["atlasEvChips"]] == ["machine_asr", "human_verified"]
    assert out["atlasEvChips"][0]["text"] == "机器转写 · ASR"
    assert out["atlasEvChips"][1]["text"] == "✓ 已人工校对"
    assert out["reverseChipText"] == "机器转写 · ASR"
    assert out["reverseChipStatus"] == "machine_asr"
    assert out["reverseMetaHasVoiceLabel"] is True

    # Static hygiene check: memory_atlas.js has zero inline handlers
    atlas_js = (
        Path(__file__).resolve().parents[1]
        / "packages"
        / "eval"
        / "src"
        / "context_eval"
        / "workbench_assets"
        / "memory_atlas.js"
    )
    assert not re.search(r"\bon(?:click|change|input|keydown|dblclick)\s*=", atlas_js.read_text(encoding="utf-8"))
