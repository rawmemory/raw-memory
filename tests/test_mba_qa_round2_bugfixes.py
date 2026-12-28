"""Regression tests covering all 15 bugs (9 P1 + 6 P2) from the MacBook Air QA Round 2 pass."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.agent_connect import (
    RULE_END_MARK,
    RULE_START_MARK,
    audit_all_agents,
    get_agents_connect_status,
    install_agent_mcp,
    pause_all_agent_injections,
    resume_all_agent_injections,
    slim_down_agent_client,
    slim_down_all_agents,
)
from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_eval.workbench_channels_vault import AgentClientActionIn
from context_hub import cli as hub_cli
from context_hub.api import create_app as create_hub_app
from context_hub.curation_rules import build_always_on_rule_markdown
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.privacy import sanitize_http_url, sanitize_raw_event_urls
from context_hub.store import HubStore
from context_vault.entities import merge_autofill_bundle

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ASSETS_DIR = _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_assets"


def _find_jsdom_node_modules() -> Path | None:
    direct = _REPO_ROOT / "extensions" / "browser" / "node_modules"
    if (direct / "jsdom").exists():
        return direct
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            common_git = Path(res.stdout.strip())
            if not common_git.is_absolute():
                common_git = (_REPO_ROOT / common_git).resolve()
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


# ---------------- Bug #1: URL sanitization on context.url/url_norm + standalone Hub api.py ----------------
def test_bug1_url_sanitization_context_and_standalone_hub_api(tmp_path: Path) -> None:
    dirty_url = (
        "https://alice:topsecret@docs.example.com/guide"
        "?page=2&token=tok_leak_1&api_key=ak_leak_2&access_token=at_leak_3"
        "&X-Amz-Signature=amz_sig_4&x-goog-credential=goog_cred_5&client_secret=cs_leak_6#frag_secret"
    )
    cleaned = sanitize_http_url(dirty_url)
    assert cleaned == "https://docs.example.com/guide?page=2"
    for leaked in (
        "alice",
        "topsecret",
        "tok_leak_1",
        "ak_leak_2",
        "at_leak_3",
        "amz_sig_4",
        "goog_cred_5",
        "cs_leak_6",
        "frag_secret",
    ):
        assert leaked not in cleaned

    ev = RawEventIn(
        source="browser",
        kind="page_read",
        t_start=now_ms(),
        actor="self",
        content={"title": "Doc", "url": dirty_url, "text": "clean reading body"},
        context={
            "url": dirty_url,
            "url_norm": dirty_url,
            "source_url": dirty_url,
            "domain": "docs.example.com",
        },
        provenance=Provenance(connector="browser-mv3", source_id="b1-unit", locator=dirty_url),
        privacy=Privacy(tier="shareable"),
    )
    san = sanitize_raw_event_urls(ev)
    assert san.content["url"] == "https://docs.example.com/guide?page=2"
    assert san.content["url_norm"] == "https://docs.example.com/guide?page=2"
    assert san.context["url"] == "https://docs.example.com/guide?page=2"
    assert san.context["url_norm"] == "https://docs.example.com/guide?page=2"
    assert san.context["source_url"] == "https://docs.example.com/guide?page=2"
    assert san.provenance.locator == "https://docs.example.com/guide?page=2"

    # Standalone Hub API: POST /api/v2/events AND POST /api/v2/events/batch
    hub_dir = tmp_path / "hub_standalone"
    hub_client = TestClient(create_hub_app(hub_dir))
    payload_single = {
        "source": "browser",
        "kind": "page_read",
        "t_start": now_ms(),
        "actor": "self",
        "content": {"title": "Single", "url": dirty_url, "text": "reading content"},
        "context": {"url": dirty_url, "url_norm": dirty_url, "source_url": dirty_url},
        "provenance": {"connector": "browser-mv3", "source_id": "hub-single-1", "locator": dirty_url},
        "privacy": {"tier": "shareable"},
    }
    r1 = hub_client.post("/api/v2/events", json=payload_single)
    assert r1.status_code == 201
    ev1_id = r1.json()["event"]["id"]
    stored1 = hub_client.get(f"/api/v2/events/{ev1_id}").json()
    dump1 = json.dumps(stored1, ensure_ascii=False)
    for leaked in ("topsecret", "tok_leak_1", "ak_leak_2", "amz_sig_4", "goog_cred_5", "cs_leak_6", "frag_secret"):
        assert leaked not in dump1
    assert stored1["context"]["url"] == "https://docs.example.com/guide?page=2"
    assert stored1["context"]["url_norm"] == "https://docs.example.com/guide?page=2"

    payload_batch = {
        "events": [
            {
                **payload_single,
                "provenance": {
                    "connector": "browser-mv3",
                    "source_id": "hub-batch-1",
                    "locator": dirty_url,
                },
            }
        ]
    }
    r2 = hub_client.post("/api/v2/events/batch", json=payload_batch)
    assert r2.status_code == 201
    list_dump = json.dumps(hub_client.get("/api/v2/events").json(), ensure_ascii=False)
    assert "tok_leak_1" not in list_dump
    assert "amz_sig_4" not in list_dump
    assert "goog_cred_5" not in list_dump

    # Workbench API: POST /api/v2/events/batch also sanitizes context.url & context.url_norm
    wb_dir = tmp_path / "hub_workbench"
    wb_client = TestClient(create_workbench_app(wb_dir))
    r3 = wb_client.post("/api/v2/events/batch", json=payload_batch)
    assert r3.status_code == 201
    wb_id = r3.json()["event_ids"][0]
    wb_store = HubStore(wb_dir)
    try:
        wb_ev = wb_store.get_raw(wb_id, agent=False)
    finally:
        wb_store.close()
    assert wb_ev["context"]["url"] == "https://docs.example.com/guide?page=2"
    assert wb_ev["context"]["url_norm"] == "https://docs.example.com/guide?page=2"
    assert "tok_leak_1" not in json.dumps(wb_ev, ensure_ascii=False)


# ---------------- Bugs #2 & #3: CLI plain-text voice tags + Surrounding Context turns ----------------
def test_bug2_and_bug3_cli_plain_voice_tags_and_surrounding_context(tmp_path: Path, capsys) -> None:
    hub_dir = tmp_path / "hub_cli_voice_ctx"
    store = HubStore(hub_dir)
    ts = now_ms()
    try:
        ev_asr = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=ts - 180_000,
                t_end=ts - 120_000,
                actor="self",
                project="proj_qa",
                content={
                    "title": "未校对语音备忘",
                    "text": "蓝鲸引擎语音测试记录一号，保留机器转写状态。",
                },
                context={"asr_engine": "sensevoice-small", "transcript_status": "machine_asr"},
                provenance=Provenance(connector="record-for-agent/library", source_id="v-qa-1"),
                privacy=Privacy(tier="shareable"),
            )
        )["event"]["id"]

        ev_ver = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=ts - 90_000,
                t_end=ts - 45_000,
                actor="self",
                project="proj_qa",
                content={
                    "title": "已校对语音结论",
                    "text": "蓝鲸引擎语音测试记录二号，已人工逐字校对确认。",
                },
                context={"asr_engine": "whisper-local", "transcript_status": "human_verified"},
                provenance=Provenance(connector="record-for-agent/library", source_id="v-qa-2"),
                privacy=Privacy(tier="shareable"),
            )
        )["event"]["id"]

        mem_id = store.save_manual_memory(
            MemoryCurationIn(
                title="蓝鲸语音校对规范",
                body="同时引用未校对与已校对两条语音原文。",
                kind="fact",
                project="proj_qa",
                evidence_ids=[ev_asr, ev_ver],
            )
        )["id"]

        ev_t1 = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="turn",
                t_start=ts - 40_000,
                actor="self",
                project="proj_qa",
                content={"title": "Turn 1", "text": "前文提问：要不要统一 CLI 输出格式？"},
                context={"session_id": "sess_ctx_qa"},
                provenance=Provenance(connector="test", source_id="ctx-t1"),
                privacy=Privacy(tier="shareable"),
            )
        )["event"]["id"]
        ev_t2 = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="turn",
                t_start=ts - 20_000,
                actor="assistant",
                project="proj_qa",
                content={"title": "Turn 2", "text": "后文回答：是的，必须带 raw_id 和原文摘要。"},
                context={"session_id": "sess_ctx_qa"},
                provenance=Provenance(connector="test", source_id="ctx-t2"),
                privacy=Privacy(tier="shareable"),
            )
        )["event"]["id"]
    finally:
        store.close()

    # Bug #2a: `raw-memory recall` plain-text includes voice ASR & verified tags
    rc = hub_cli.main(["recall", "蓝鲸引擎语音测试", "--budget", "800", "--data-dir", str(hub_dir)])
    assert rc == 0
    rec_out = capsys.readouterr().out
    assert "· ASR 机器转写: sensevoice-small" in rec_out
    assert "· 已人工校对" in rec_out

    # Bug #2b: `raw-memory expand` plain-text header on raw voice events
    rc = hub_cli.main(["expand", ev_asr, "--level", "raw", "--data-dir", str(hub_dir)])
    assert rc == 0
    exp_asr = capsys.readouterr().out
    assert "· ASR 机器转写: sensevoice-small" in exp_asr

    rc = hub_cli.main(["expand", ev_ver, "--level", "raw", "--data-dir", str(hub_dir)])
    assert rc == 0
    exp_ver = capsys.readouterr().out
    assert "· 已人工校对" in exp_ver

    # Bug #2c: `raw-memory expand` on memory lists provenance voice tags
    rc = hub_cli.main(["expand", mem_id, "--level", "raw", "--data-dir", str(hub_dir)])
    assert rc == 0
    exp_mem = capsys.readouterr().out
    assert "· ASR 机器转写: sensevoice-small" in exp_mem
    assert "· 已人工校对" in exp_mem

    # Bug #3: `raw-memory expand` Surrounding Context renders real raw_id, actor, quote, and >> marker
    rc = hub_cli.main(["expand", ev_t1, "--level", "raw", "--budget", "800", "--data-dir", str(hub_dir)])
    assert rc == 0
    exp_ctx = capsys.readouterr().out
    assert "## Surrounding Context" in exp_ctx
    assert "[] unknown:" not in exp_ctx
    assert f">> [{ev_t1}] self: 前文提问：要不要统一 CLI 输出格式？" in exp_ctx
    assert f"   [{ev_t2}] assistant: 后文回答：是的，必须带 raw_id 和原文摘要。" in exp_ctx


# ---------------- Bug #4: Shared ~/.gemini/GEMINI.md ownership & token dedup ----------------
def test_bug4_shared_gemini_md_no_false_legacy_and_no_double_counting(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_gemini_shared"
    fake_home = tmp_path / "home_gemini_shared"
    HubStore(hub_dir).close()

    gemini_rule = fake_home / ".gemini" / "GEMINI.md"
    gemini_rule.parent.mkdir(parents=True, exist_ok=True)
    gemini_rule.write_text("# User Shared Gemini Rule\nKeep this intact.\n", encoding="utf-8")

    # Scenario A: Antigravity installs legacy 4-layer, Gemini CLI installs lightweight CLI single-skill
    install_agent_mcp(
        "antigravity",
        data_dir=hub_dir,
        home_dir=fake_home,
        profile="compact",
        install_rule=True,
        install_skills=True,
        install_hook=True,
    )
    install_agent_mcp("gemini_cli", data_dir=hub_dir, home_dir=fake_home)

    aud_a = audit_all_agents(hub_dir, home_dir=fake_home)
    by_id_a = {c["id"]: c for c in aud_a["clients"]}
    assert by_id_a["antigravity"]["channel_mode"] == "legacy_4layer"
    assert by_id_a["antigravity"]["token_bill"]["is_legacy_4layer"] is True
    assert by_id_a["antigravity"]["layers"]["rule"]["installed"] is True

    assert by_id_a["gemini_cli"]["channel_mode"] == "cli"
    assert by_id_a["gemini_cli"]["layers"]["rule"]["installed"] is False
    assert by_id_a["gemini_cli"]["layers"]["rule"]["shared_rule_peer_owns"] is True
    assert by_id_a["gemini_cli"]["token_bill"]["layers"]["rule"] == 0
    assert by_id_a["gemini_cli"]["token_bill"]["is_legacy_4layer"] is False
    assert by_id_a["gemini_cli"]["token_bill"]["startup_tokens"] <= 80
    assert aud_a["legacy_4layer_count"] == 1
    assert aud_a["total_startup_tokens"] == (
        by_id_a["antigravity"]["token_bill"]["startup_tokens"]
        + by_id_a["gemini_cli"]["token_bill"]["startup_tokens"]
    )

    # Scenario B: Pre-existing untagged legacy GEMINI.md (written before owner markers existed)
    gemini_rule.write_text(
        f"# User Shared Gemini Rule\nKeep this intact.\n\n{RULE_START_MARK}\n"
        f"{build_always_on_rule_markdown().rstrip()}\n{RULE_END_MARK}\n",
        encoding="utf-8",
    )
    aud_b = audit_all_agents(hub_dir, home_dir=fake_home)
    by_id_b = {c["id"]: c for c in aud_b["clients"]}
    assert by_id_b["antigravity"]["token_bill"]["is_legacy_4layer"] is True
    assert by_id_b["gemini_cli"]["channel_mode"] == "cli"
    assert by_id_b["gemini_cli"]["layers"]["rule"]["installed"] is False
    assert by_id_b["gemini_cli"]["token_bill"]["is_legacy_4layer"] is False
    assert by_id_b["gemini_cli"]["token_bill"]["startup_tokens"] <= 80
    assert aud_b["legacy_4layer_count"] == 1

    # Scenario C: BOTH Antigravity & Gemini CLI explicitly install 4-layer -> total_startup_tokens deduplicates GEMINI.md!
    install_agent_mcp(
        "gemini_cli",
        data_dir=hub_dir,
        home_dir=fake_home,
        profile="compact",
        install_rule=True,
        install_skills=True,
    )
    st_c = get_agents_connect_status(hub_dir, home_dir=fake_home)
    by_id_c = {c["id"]: c for c in st_c["clients"]}
    assert by_id_c["antigravity"]["layers"]["rule"]["installed"] is True
    assert by_id_c["gemini_cli"]["layers"]["rule"]["installed"] is True
    rule_tok = by_id_c["antigravity"]["token_bill"]["layers"]["rule"]
    assert rule_tok > 100
    raw_sum = (
        by_id_c["antigravity"]["token_bill"]["startup_tokens"]
        + by_id_c["gemini_cli"]["token_bill"]["startup_tokens"]
    )
    # Deduplicated total counts shared GEMINI.md ONCE instead of twice!
    assert st_c["total_startup_tokens"] == raw_sum - rule_tok

    # Clean-Room Pause also deduplicates freed_tokens & resumes accurately
    p_res = pause_all_agent_injections(hub_dir, home_dir=fake_home)
    assert p_res["freed_tokens"] == st_c["total_startup_tokens"]
    assert RULE_START_MARK not in gemini_rule.read_text(encoding="utf-8")
    r_res = resume_all_agent_injections(hub_dir, home_dir=fake_home)
    assert r_res["was_paused"] is True
    assert RULE_START_MARK in gemini_rule.read_text(encoding="utf-8")

    # Slimming ONLY gemini_cli preserves GEMINI.md for antigravity
    slim_g = slim_down_agent_client("gemini_cli", data_dir=hub_dir, home_dir=fake_home)
    assert "antigravity" in slim_g["shared_rule_preserved_for"]
    assert RULE_START_MARK in gemini_rule.read_text(encoding="utf-8")
    assert slim_g["client"]["channel_mode"] == "cli"
    assert slim_g["client"]["layers"]["rule"]["installed"] is False

    # Slimming all removes GEMINI.md managed block cleanly while keeping user content
    slim_all = slim_down_all_agents(hub_dir, home_dir=fake_home)
    assert slim_all["ok"] is True
    assert RULE_START_MARK not in gemini_rule.read_text(encoding="utf-8")
    assert "Keep this intact." in gemini_rule.read_text(encoding="utf-8")


# ---------------- Bug #10: merge_autofill_bundle supports kind == "profile" alias ----------------
def test_bug10_vault_merge_autofill_bundle_supports_profile_alias() -> None:
    recs_flat = [
        {
            "id": "vr_profile_flat",
            "kind": "profile",
            "label": "Basic Profile",
            "secret": {
                "full_name": "Lin Wei",
                "legal_name_en": "Wei Lin",
                "email": "lin.wei@example.com",
                "phone": "13800138000",
                "city": "Shanghai",
                "address": "100 Nanjing Rd, Shanghai",
            },
        }
    ]
    bundle_flat = merge_autofill_bundle("self", recs_flat, masked=False)
    assert bundle_flat["basic_fields"]["full_name"] == "Lin Wei"
    assert bundle_flat["basic_fields"]["legal_name_en"] == "Wei Lin"
    assert bundle_flat["basic_fields"]["city"] == "Shanghai"
    assert bundle_flat["emails"][0]["address"] == "lin.wei@example.com"
    assert bundle_flat["phones"][0]["number"] == "13800138000"
    assert bundle_flat["addresses"][0]["full_address"] == "100 Nanjing Rd, Shanghai"
    assert bundle_flat["addresses"][0]["city"] == "Shanghai"

    recs_nested = [
        {
            "id": "vr_profile_nested",
            "kind": "profile",
            "label": "Nested Profile",
            "secret": {
                "name": "Chen Mo",
                "emails": [{"label": "Work", "address": "mo@example.org", "primary": True}],
                "phones": [{"label": "Mobile", "number": "13900139000", "primary": True}],
                "addresses": [{"label": "Home", "full_address": "88 Zhongshan Ave", "city": "Beijing"}],
            },
        }
    ]
    bundle_nested = merge_autofill_bundle("self", recs_nested, masked=False)
    assert bundle_nested["basic_fields"]["full_name"] == "Chen Mo"
    assert bundle_nested["emails"][0]["address"] == "mo@example.org"
    assert bundle_nested["phones"][0]["number"] == "13900139000"
    assert bundle_nested["addresses"][0]["full_address"] == "88 Zhongshan Ave"


# ---------------- Bug #11: AgentClientActionIn defaults ----------------
def test_bug11_agent_client_action_defaults_and_api_compat(tmp_path: Path, monkeypatch) -> None:
    model_default = AgentClientActionIn(client_id="codex")
    assert model_default.profile == "auto"
    assert model_default.install_rule is False
    assert model_default.install_skills is True
    assert model_default.install_hook is False

    fake_home = tmp_path / "home_api_defaults"
    hub_dir = tmp_path / "hub_api_defaults"
    (fake_home / ".codex").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    wb_client = TestClient(create_workbench_app(hub_dir))
    r_auto = wb_client.post("/api/agents/install", json={"client_id": "codex"})
    assert r_auto.status_code == 200
    d_auto = r_auto.json()
    assert d_auto["mode"] == "cli"
    assert d_auto["installed_layers"] == ["skills"]
    assert d_auto["client"]["layers"]["mcp"]["connected"] is False
    assert d_auto["client"]["layers"]["rule"]["installed"] is False

    # Explicit legacy profile="compact" remains fully backward-compatible
    r_compat = wb_client.post(
        "/api/agents/install",
        json={"client_id": "codex", "profile": "compact", "install_rule": True, "install_skills": True},
    )
    assert r_compat.status_code == 200
    d_compat = r_compat.json()
    assert d_compat["profile"] == "compact"
    assert set(d_compat["installed_layers"]) == {"mcp", "rule", "skills"}


# ---------------- Bug #12: Voice stats.total_duration_seconds fallback ----------------
def test_bug12_voice_stats_total_duration_seconds_fallback(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_voice_dur"
    store = HubStore(hub_dir)
    ts = now_ms()
    try:
        # Recording 1: missing context.duration_seconds -> fallback to (t_end - t_start)/1000 = 42.5s
        store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=ts - 100_000,
                t_end=ts - 57_500,
                actor="self",
                content={"title": "Voice 1", "text": "missing duration_seconds"},
                context={"asr_engine": "sensevoice-small"},
                provenance=Provenance(connector="record-for-agent/library", source_id="vd-1"),
                privacy=Privacy(tier="shareable"),
            )
        )
        # Recording 2: duration_seconds == 0 -> fallback to (t_end - t_start)/1000 = 17.5s
        store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=ts - 50_000,
                t_end=ts - 32_500,
                actor="self",
                content={"title": "Voice 2", "text": "zero duration_seconds"},
                context={"asr_engine": "sensevoice-small", "duration_seconds": 0},
                provenance=Provenance(connector="record-for-agent/library", source_id="vd-2"),
                privacy=Privacy(tier="shareable"),
            )
        )
        # Recording 3: positive explicit duration_seconds == 30.0 -> used directly
        store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=ts - 30_000,
                t_end=ts - 25_000,
                actor="self",
                content={"title": "Voice 3", "text": "explicit duration_seconds"},
                context={"asr_engine": "sensevoice-small", "duration_seconds": 30.0},
                provenance=Provenance(connector="record-for-agent/library", source_id="vd-3"),
                privacy=Privacy(tier="shareable"),
            )
        )
    finally:
        store.close()

    client = TestClient(create_workbench_app(hub_dir))
    res = client.get("/api/channels/source/voice/events")
    assert res.status_code == 200
    body = res.json()
    assert body["stats"]["recording_count"] == 3
    assert body["stats"]["total_duration_seconds"] == 90.0


# ---------------- Bug #13: Trailing --data-dir on dream-status and dream subcommands ----------------
def test_bug13_cli_trailing_data_dir_on_dream_commands(tmp_path: Path, capsys) -> None:
    hub_dir = tmp_path / "hub_dream_trailing"
    HubStore(hub_dir).close()

    for argv in (
        ["dream-status", "--data-dir", str(hub_dir)],
        ["dream", "detect", "--data-dir", str(hub_dir)],
        ["dream", "history", "--limit", "5", "--data-dir", str(hub_dir)],
        ["dream", "config", "--data-dir", str(hub_dir)],
        ["dream", "prepare", "--data-dir", str(hub_dir)],
        ["dream", "run", "--dry-run", "--data-dir", str(hub_dir)],
        ["dream", "triage-chats", "--data-dir", str(hub_dir)],
        ["dream", "repair-episodes", "--dry-run", "--data-dir", str(hub_dir)],
    ):
        rc = hub_cli.main(argv)
        out = capsys.readouterr().out
        assert rc == 0, f"Command {argv} failed with rc={rc}: {out}"
        parsed = json.loads(out)
        assert isinstance(parsed, dict)


# ---------------- Bugs #5-#9, #14-#15: Static CSS/JS + JSDOM UI Regression Tests ----------------
def test_bugs_7_9_14_static_css_and_js_guards() -> None:
    css = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")
    assert css.count("{") == css.count("}")

    # Bug #14: .agent-grid align-items: start
    ag_match = re.search(r"\.agent-grid\s*\{([^}]*)\}", css)
    assert ag_match is not None and "align-items: start" in ag_match.group(1)

    # Bug #7: .kn-lint-item vertical stack, .kn-lint-detail word-break normal, .kn-lint-list scrollable
    lint_item = re.search(r"\.kn-lint-item\s*\{([^}]*)\}", css)
    assert lint_item is not None and "flex-direction: column" in lint_item.group(1)
    lint_detail = re.search(r"\.kn-lint-detail\s*\{([^}]*)\}", css)
    assert lint_detail is not None and "overflow-wrap: break-word" in lint_detail.group(1)
    lint_list = re.search(r"\.kn-lint-list\s*\{([^}]*)\}", css)
    assert lint_list is not None and "max-height: 180px" in lint_list.group(1) and "overflow-y: auto" in lint_list.group(1)

    # Bug #9: voice detail action toolbar does not use unshrinkable `flex:none;`
    ch_src = (_ASSETS_DIR / "channels.js").read_text(encoding="utf-8")
    assert 'data-ch-action="verify-voice-quick"' in ch_src
    assert "flex:0 1 auto;max-width:100%;min-width:0;justify-content:flex-end;" in ch_src


def test_bugs_5_6_7_8_15_ui_regressions_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

// 1. Cold boot directly on #knowledge (Bug #5) + theme toggle repaint (Bug #6) + Settings popover lint & copy (Bugs #7 & #15)
const domKn = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#knowledge',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__themeEvents = [];
    win.__drawCalls = 0;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.addEventListener('rm:themechange', (e) => win.__themeEvents.push(e.detail));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.HTMLCanvasElement.prototype.getContext = function () {
      const target = {
        fillStyle: '',
        strokeStyle: '',
        lineWidth: 1,
        font: '',
        globalAlpha: 1,
        textAlign: 'left',
        textBaseline: 'alphabetic',
        lineJoin: 'miter',
        fillRect() { win.__drawCalls += 1; win.__lastFillStyle = this.fillStyle; },
        measureText() { return { width: 40 }; },
      };
      return new Proxy(target, {
        get(obj, prop) {
          if (prop in obj) return obj[prop];
          return () => {};
        },
        set(obj, prop, val) {
          obj[prop] = val;
          return true;
        },
      });
    };
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v1/knowledge/vault/overview')) {
        return ok({
          configured: true,
          storage: { path: '/tmp/demo-vault', backend: 'local', display_name: 'Demo Vault' },
          config: { trigger_mode: 'manual', mcp_recall_enabled: true, open_mode: 'default', runner_mode: 'auto' },
          context_config: { voice: true, browser: true, ai_chat: true, private_enabled: false },
          counts: { total: 2, maps: 1, concepts: 1, connections: 0 },
          pages: [
            { rel_path: 'maps/overview.md', slug: 'overview', title: '系统总览', category: 'map', category_label: '主题地图', links: ['concepts/alpha'] },
            { rel_path: 'concepts/alpha.md', slug: 'alpha', title: '轻量记忆', category: 'concept', category_label: '概念', links: ['maps/overview'] },
          ],
          graph: { edges: [[0, 1]] },
          logs: [],
          pending_vault_files: [],
          raw_candidates: [],
          trigger_runs: [],
          lint: {
            status: 'warn',
            broken_links_count: 1,
            orphan_pages_count: 1,
            issues: [
              { kind: 'broken_link', page: 'concepts/very-long-note-name-for-layout-check.md', detail: '指向不存在的页面 [[missing-page]]，建议检查链接拼写或补齐笔记。' },
            ],
          },
        });
      }
      if (u.startsWith('/api/v1/knowledge/status')) return ok({ ok: true, configured: true });
      if (u.startsWith('/api/v1/knowledge/vault/lint')) {
        return ok({
          ok: true,
          report: {
            status: 'warn',
            broken_links_count: 1,
            orphan_pages_count: 0,
            issues: [
              { kind: 'broken_link', page: 'concepts/very-long-note-name-for-layout-check.md', detail: '指向不存在的页面 [[missing-page]]，建议检查链接拼写或补齐笔记。' },
            ],
          },
        });
      }
      return ok({ items: [], clients: [], channels: [], plugins: [], memories: [], decisions: [], projects: [], batches: [], runs: [] });
    };
  },
});

async function run() {
  const w = domKn.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));
  const knTab = doc.getElementById('tab-knowledge');
  const coldKnLoaded = Boolean(knTab && !knTab.classList.contains('hidden') && knTab.querySelector('#knAtlasCanvas'));

  // Give canvas bounding rect so _knAtlasDrawFrame draws on theme toggle
  const canvas = doc.getElementById('knAtlasCanvas');
  if (canvas) {
    canvas.getBoundingClientRect = () => ({ width: 800, height: 500, left: 0, top: 0, right: 800, bottom: 500 });
  }
  const drawsBefore = w.__drawCalls;
  w.cycleTheme();
  await new Promise((r) => setTimeout(r, 60));
  const drawsAfter = w.__drawCalls;
  const darkAttr = doc.documentElement.getAttribute('data-theme');

  // Open Settings popover and verify CLI/MCP copy + lint item button class
  knTab.querySelector('[data-kn-action="toggle-settings"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const settingsPop = knTab.querySelector('.kn-settings-pop');
  const settingsText = settingsPop ? settingsPop.textContent : '';
  knTab.querySelector('[data-kn-action="vault-fast-lint"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const hasLintOpenBtn = Boolean(knTab.querySelector('.kn-lint-item .kn-lint-open-btn'));

  // 2. #today hides QuickStart hero when Clean-Room Pause is ON (Bug #8)
  const domToday = new JSDOM(data.html, {
    url: 'http://127.0.0.1:8765/#today',
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(win) {
      win.__errs = [];
      win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
      win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
      win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
      win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
      win.cancelAnimationFrame = (id) => clearTimeout(id);
      win.fetch = async (url) => {
        const u = String(url);
        const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
        if (u.startsWith('/api/agents/status')) {
          return ok({ paused: true, connected_count: 0, installed_count: 2, clients: [] });
        }
        if (u.startsWith('/api/v1/connect/overview')) {
          return ok({
            ok: true,
            sources: { active_count: 1, total_events: 10, items: [] },
            local: { paused: true, connected_count: 0, detected_count: 2, total_count: 9, connected_names: [], clients: [] },
            remote: { running: false, tunnel_mode: 'none', grants: [], recent_audit: [] },
            cloud_presets: [],
          });
        }
        return ok({ items: [], channels: [], plugins: [], memories: [], decisions: [], projects: [], batches: [], runs: [] });
      };
    },
  });
  await new Promise((r) => setTimeout(r, 240));
  const pausedQuickStartCard = Boolean(domToday.window.document.getElementById('quickStartCard'));

  // 3. #agents Tab 2 endpoint label switches based on tunnel_mode === "none" (Bug #15)
  const domAg = new JSDOM(data.html, {
    url: 'http://127.0.0.1:8765/#agents',
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(win) {
      win.__errs = [];
      win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
      win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
      win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
      win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
      win.cancelAnimationFrame = (id) => clearTimeout(id);
      win.fetch = async (url) => {
        const u = String(url);
        const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
        if (u.startsWith('/api/v1/connect/overview')) {
          return ok({
            ok: true,
            sources: { active_count: 1, total_events: 10, items: [] },
            local: { paused: false, connected_count: 0, detected_count: 1, total_count: 9, connected_names: [], clients: [] },
            remote: {
              running: true,
              port: 8766,
              tunnel_mode: 'none',
              public_url: 'http://127.0.0.1:8766',
              mcp_endpoint_url: 'http://127.0.0.1:8766/mcp',
              cloudflared_available: false,
              tailscale_available: false,
              active_grants_count: 0,
              grants: [],
              recent_audit: [],
            },
            cloud_presets: [],
          });
        }
        if (u.startsWith('/api/agents/status')) {
          return ok({ connected_count: 0, installed_count: 1, clients: [], tools: [] });
        }
        return ok({ items: [], channels: [], plugins: [], memories: [], decisions: [], projects: [], batches: [], runs: [] });
      };
    },
  });
  await new Promise((r) => setTimeout(r, 260));
  const agTab = domAg.window.document.getElementById('tab-agents');
  // REC-353: on-demand help covers permissions without layout changes
  agTab.querySelector('[data-ag-action="toggle-how"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const help = domAg.window.document.querySelector('dialog.ag-how-card[open]');
  const howStep1Desc = help?.textContent || '';
  help?.querySelector('button').click();
  agTab.querySelector('[data-chub-action="set-tab"][data-chub-tab="remote"]')?.click();
  await new Promise((r) => setTimeout(r, 50));
  const endpointLblNone = agTab.querySelector('.chub-endpoint-lbl')?.textContent?.trim() || '';

  console.log(JSON.stringify({
    knErrs: w.__errs,
    todayErrs: domToday.window.__errs,
    agErrs: domAg.window.__errs,
    coldKnLoaded,
    themeEventsCount: w.__themeEvents.length,
    darkAttr,
    repaintedOnThemeToggle: drawsAfter > drawsBefore,
    hasCliMcpCopy: settingsText.includes('自动按需检索此知识库内容') || settingsText.includes('通过 CLI / MCP 全库按需召回'),
    hasLintOpenBtn,
    pausedQuickStartCard,
    howStep1Desc,
    endpointLblNone,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "mba_qa_round2_ui", script)
    assert out["knErrs"] == []
    assert out["todayErrs"] == []
    assert out["agErrs"] == []
    assert out["coldKnLoaded"] is True
    assert out["themeEventsCount"] >= 1
    assert out["darkAttr"] == "dark"
    assert out["repaintedOnThemeToggle"] is True
    assert out["hasCliMcpCopy"] is True
    assert out["hasLintOpenBtn"] is True
    assert out["pausedQuickStartCard"] is False
    assert "手动接入" in out["howStep1Desc"]
    assert out["endpointLblNone"] == "本机 /mcp 入口地址（仅调试）"
