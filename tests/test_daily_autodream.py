"""Tests for REC-121 (Headless AutoDream Runner, Stage-1 Packager, Anti-Echo & Locks)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from context_collectors.ai_chat.parsers import is_human_visible_turn
from context_hub.atomic_io import atomic_write_json
from context_hub.dream_runner import (
    HEADLESS_DREAM_SENTINEL,
    DreamRunLock,
    _build_cli_invocation,
    detect_dream_runners,
    load_dream_config,
    prepare_daily_dream_brief,
    run_daily_dream,
    save_dream_config,
)
from context_hub.models import MemoryCurationIn, RawEventIn, now_ms
from context_hub.store import HubStore
from context_hub.wiki_v6 import is_pseudo_self_turn


def _seed_event(
    store: HubStore,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    text: str,
    title: str = "demo",
    actor: str = "self",
    project: str = "demo-proj",
    privacy_tier: str = "shareable",
    age_minutes: int = 30,
    sid: str | None = None,
) -> dict[str, Any]:
    ts = now_ms() - age_minutes * 60_000
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=ts,
            t_end=ts,
            actor=actor,
            project=project,
            privacy={"tier": privacy_tier},
            content={"title": title, "text": text},
            context={"vault_record_id": "vrec_self_profile", "vault_kind": "person_profile"}
            if source == "vault" else {},
            provenance={
                "connector": "vault-for-agent" if source == "vault" else "test",
                "source_id": sid or f"sid-{abs(hash((source, text, age_minutes)))}",
            },
        )
    )
    return res


def test_dream_config_atomic_fail_closed_and_no_raw_secret_storage(tmp_path: Path) -> None:
    cfg_path = tmp_path / "dream_config.json"
    cfg_path.write_text("{malformed-json", encoding="utf-8")
    loaded = load_dream_config(tmp_path)
    assert loaded["enabled"] is False
    assert loaded["runner_mode"] == "manual"
    assert loaded["schedule_hour"] == 23
    assert loaded["schedule_minute"] == 30
    assert list(tmp_path.glob("dream_config.json.corrupt-*"))

    saved = save_dream_config(
        tmp_path,
        {
            "schedule_hour": 22,
            "schedule_minute": 45,
            "runner_mode": "claude",
            "openai_compat": {
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "qwen2.5:14b",
                "api_key_env": "MY_LOCAL_KEY",
                "api_key": "sk-must-never-be-persisted",
            },
        },
    )
    assert saved["schedule_hour"] == 22
    assert saved["schedule_minute"] == 45
    assert "api_key" not in saved["openai_compat"]
    raw_disk = cfg_path.read_text(encoding="utf-8")
    assert "sk-must-never-be-persisted" not in raw_disk


def test_anti_echo_sentinel_blocked_in_ai_chat_and_wiki_v6() -> None:
    prompt = f"{HEADLESS_DREAM_SENTINEL}\nYou are running a scheduled Raw Memory AutoDream consolidation pass."
    assert is_human_visible_turn("user", prompt) is False
    assert is_human_visible_turn("assistant", prompt) is False
    is_pseudo, _ = is_pseudo_self_turn(prompt)
    assert is_pseudo is True


def test_stage1_brief_redaction_noise_triage_vault_pointers_and_annotations(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    # 1. Pure low-signal window focus episode (>15m old) -> auto-triaged to skipped_low_signal
    res_noise = _seed_event(
        store,
        source="window",
        kind="window_focus",
        title="Finder",
        text="Finder desktop switch",
        project="proj-noise",
        age_minutes=90,
        sid="noise-1",
    )
    # 2. High-signal ai_chat turn with synthetic sensitive data -> kept & outbound redacted
    res_chat = _seed_event(
        store,
        source="ai_chat",
        kind="chat_turn",
        title="Arch Decision",
        text="Decided to standardize local daily dream runs; contact demo.user@example.com or 192.168.5.12",
        project="proj-core",
        age_minutes=45,
        sid="chat-1",
    )
    # 3. local_only note -> MUST NOT leak into agent brief
    _seed_event(
        store,
        source="notes.obsidian",
        kind="note",
        title="Private diary",
        text="STRICTLY_LOCAL_SECRET_MARKER",
        project="proj-private",
        privacy_tier="local_only",
        age_minutes=40,
        sid="priv-1",
    )
    # 4. Safe Vault redacted receipt -> MUST be included as safe catalog pointer
    _seed_event(
        store,
        source="vault",
        kind="vault_receipt",
        title="Vault entity catalog",
        text="Entity vrec_self_profile (redacted catalog pointer only)",
        project="vault",
        privacy_tier="redacted",
        age_minutes=35,
        sid="vault-1",
    )

    # 5. Seed a pending Main Feed user annotation
    m1 = store.save_manual_memory(
        MemoryCurationIn(
            title="Initial memory",
            body="Prefer concise summaries.",
            kind="preference",
            project="proj-core",
            evidence_ids=[res_chat["event"]["id"]],
        )
    )
    dr = store.prune_and_reindex(curator_agent="seed", summary="seed")
    diff_id = dr["dream_diffs"][0]["id"]
    store.annotate_dream_diff(diff_id, "把这条改成只针对周报场景")

    brief = prepare_daily_dream_brief(store, lookback_hours=24, auto_triage_noise=True)
    assert brief["has_work"] is True
    assert brief["triaged_noise_count"] == 1
    assert brief["episodes_count"] == 1
    assert brief["vault_receipts_count"] == 1
    assert brief["pending_annotations_count"] == 1
    assert diff_id in brief["pending_annotation_diff_ids"]

    # Check noise episode status updated while L0 raw event remains intact
    with store._tx(False) as conn:
        ep_st = conn.execute("SELECT status FROM episodes WHERE id=?", (res_noise["episode_id"],)).fetchone()[0]
        raw_exists = conn.execute("SELECT deleted FROM raw_events WHERE id=?", (res_noise["event"]["id"],)).fetchone()[0]
    assert ep_st == "skipped_low_signal"
    assert raw_exists == 0

    brief_md = Path(brief["brief_path"]).read_text(encoding="utf-8")
    assert "demo.user@example.com" not in brief_md
    assert "192.168.5.12" not in brief_md
    assert "[REDACTED:email]" in brief_md
    assert "STRICTLY_LOCAL_SECRET_MARKER" not in brief_md
    assert "vrec_self_profile" in brief_md
    assert "Vault entity catalog" not in brief_md and "redacted catalog pointer only" not in brief_md
    assert "把这条改成只针对周报场景" in brief_md
    assert m1["id"] in brief_md


def test_dream_run_lock_contention_and_stale_pid_eviction(tmp_path: Path) -> None:
    lock1 = DreamRunLock(tmp_path, run_key="daily-2026-12-06")
    lock2 = DreamRunLock(tmp_path, run_key="daily-2026-12-06")
    assert lock1.acquire() is True
    assert lock2.acquire() is False
    lock1.release()
    assert lock2.acquire() is True
    lock2.release()

    # Write a stale lock owned by a non-existent PID
    stale_path = tmp_path / "dream.lock"
    stale_path.write_text(json.dumps({"pid": 99999999, "run_key": "old", "started_at": 1}), encoding="utf-8")
    lock3 = DreamRunLock(tmp_path, run_key="daily-2026-12-06")
    assert lock3.acquire() is True
    lock3.release()


def test_detect_runners_and_claude_strict_mcp_sandbox_argv(tmp_path: Path, monkeypatch, connect_test_agents) -> None:
    connect_test_agents(tmp_path, "claude_code", "codex")
    monkeypatch.setattr(
        "context_hub.dream_runner._which_cli",
        lambda name: f"/usr/local/bin/{name}" if name in {"claude", "codex"} else None,
    )
    info = detect_dream_runners(tmp_path)
    assert info["recommended_runner"] == "claude"
    assert info["active_runner"] == "claude"
    assert info["has_automated_runner"] is True

    argv, stdin_text = _build_cli_invocation(
        "claude",
        executable="/usr/local/bin/claude",
        prompt_text=f"{HEADLESS_DREAM_SENTINEL}\nhello",
        mcp_config_path=tmp_path / "mcp.json",
        timeout_seconds=120,
    )
    assert "--no-session-persistence" in argv
    assert "--tools" in argv
    assert argv[argv.index("--tools") + 1] == ""
    assert "stream-json" in argv
    assert stdin_text and HEADLESS_DREAM_SENTINEL in stdin_text


def test_run_daily_dream_gates_and_mocked_openai_compat_end_to_end(tmp_path: Path, monkeypatch) -> None:
    store = HubStore(tmp_path)
    res_ev = _seed_event(
        store,
        source="ai_chat",
        kind="chat_turn",
        title="Deployment decision",
        text="We decided to run nightly AutoDream at 23:30 local time using the user's existing CLI.",
        project="raw-memory",
        age_minutes=30,
        sid="ev-dream-e2e-1",
    )
    ev_id = res_ev["event"]["id"]
    ep_id = res_ev["episode_id"]

    # 1. Privacy pause blocks `--if-due`
    atomic_write_json(tmp_path / "privacy_pause.json", {"paused": True})
    paused_res = run_daily_dream(store, trigger="scheduled", if_due=True)
    assert paused_res["status"] == "skipped_paused"
    atomic_write_json(tmp_path / "privacy_pause.json", {"paused": False})

    # 2. Configure local loopback Ollama-style openai_compat runner
    save_dream_config(
        tmp_path,
        {
            "enabled": True,
            "runner_mode": "openai_compat",
            "openai_compat": {
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "local-test-model",
                "api_key_env": "",
            },
        },
    )

    # 3. Mock urllib.request.urlopen to return a structured JSON curation payload
    fake_payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "summary": "Consolidated nightly AutoDream schedule preference.",
                            "episodes": [
                                {
                                    "episode_id": ep_id,
                                    "title": "AutoDream nightly schedule setup",
                                    "summary": "Aligned on running nightly AutoDream at 23:30 via local CLI.",
                                    "overview": "User decided to schedule daily AutoDream locally.",
                                    "project": "raw-memory",
                                }
                            ],
                            "decisions": [
                                {
                                    "project": "raw-memory",
                                    "topic": "Nightly AutoDream schedule",
                                    "statement": "Run nightly AutoDream at 23:30 local time using local CLI runners.",
                                    "evidence_ids": [ev_id],
                                }
                            ],
                            "memories": [
                                {
                                    "kind": "preference",
                                    "title": "Prefer 23:30 nightly local AutoDream",
                                    "body": "Run automated daily memory consolidation at 23:30 via local runner.",
                                    "project": "raw-memory",
                                    "scope": "project",
                                    "evidence_ids": [ev_id],
                                }
                            ],
                        },
                        ensure_ascii=False,
                    )
                }
            }
        ]
    }

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(fake_payload, ensure_ascii=False).encode("utf-8")

    monkeypatch.setattr("context_hub.dream_runner._open_model_request", lambda req, timeout=None: _FakeResp())

    # Dry run first: makes no DB dream_runs entry
    dry = run_daily_dream(store, trigger="manual", dry_run=True)
    assert dry["ok"] is True and dry["status"] == "dry_run"
    assert store.list_dream_runs() == []

    # Real run commits memory + decision + curated episode + dream_diffs + dream_runs
    out = run_daily_dream(store, trigger="scheduled", if_due=True)
    assert out["ok"] is True
    assert out["status"] == "succeeded"
    run_rec = out["run"]
    assert run_rec["memories_added"] >= 1
    assert run_rec["decisions_added"] >= 1
    assert run_rec["episodes_curated"] >= 1
    assert run_rec["diffs_created"] >= 1

    # Running `--if-due` again on the same day skips idempotently
    again = run_daily_dream(store, trigger="scheduled", if_due=True)
    assert again["ok"] is True
    assert again["status"] == "skipped_already_done"


def test_rec122_dream_launchagent_plist_and_control_apis(tmp_path: Path) -> None:
    import plistlib

    from fastapi.testclient import TestClient

    from context_collectors.service import (
        DREAM_LABEL,
        install_macos_services,
        uninstall_macos_services,
    )
    from context_eval.workbench import create_workbench_app
    from context_hub.api import create_app

    data_dir = tmp_path / "hub_data"
    agents_dir = tmp_path / "LaunchAgents"
    HubStore(data_dir)
    save_dream_config(data_dir, {"enabled": True, "schedule_hour": 22, "schedule_minute": 15})

    res = install_macos_services(
        data_dir=data_dir,
        agents_dir=agents_dir,
        load=False,
        use_isolated_runtime=False,
    )
    labels = [s["label"] for s in res["services"]]
    assert DREAM_LABEL in labels
    plist_file = agents_dir / f"{DREAM_LABEL}.plist"
    assert plist_file.is_file()
    plist_obj = plistlib.loads(plist_file.read_bytes())
    assert plist_obj["Label"] == DREAM_LABEL
    assert plist_obj["RunAtLoad"] is False
    assert plist_obj["StartCalendarInterval"] == {"Hour": 22, "Minute": 15}
    assert "--if-due" in plist_obj["ProgramArguments"]
    assert "dream" in plist_obj["ProgramArguments"]

    un = uninstall_macos_services(agents_dir=agents_dir, unload=False)
    assert any(r["label"] == DREAM_LABEL and r["existed"] for r in un["removed"])
    assert not plist_file.exists()

    # Workbench /api/v1/dream/* endpoints + LocalhostSecurityMiddleware
    wb_client = TestClient(create_workbench_app(data_dir))
    r_cfg = wb_client.get("/api/v1/dream/config")
    assert r_cfg.status_code == 200
    assert r_cfg.json()["config"]["schedule_hour"] == 22
    assert r_cfg.json()["scheduler"]["schedule_label"] == "22:15"

    r_upd = wb_client.post(
        "/api/v1/dream/config",
        json={"schedule_hour": 23, "schedule_minute": 40, "runner_mode": "manual"},
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["config"]["schedule_hour"] == 23
    assert r_upd.json()["config"]["schedule_minute"] == 40
    assert r_upd.json()["config"]["runner_mode"] == "manual"

    r_dry = wb_client.post("/api/v1/dream/run-now", json={"dry_run": True})
    assert r_dry.status_code == 200
    assert r_dry.json()["status"] == "dry_run"

    # Cross-origin & extension origin MUST be rejected by LocalhostSecurityMiddleware
    assert wb_client.get("/api/v1/dream/config", headers={"Origin": "https://evil.example"}).status_code == 403
    assert (
        wb_client.post(
            "/api/v1/dream/run-now",
            json={"dry_run": True},
            headers={"Origin": "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        ).status_code
        == 403
    )

    # Hub API parity (owner bearer token)
    hub_app = create_app(data_dir)
    tok = hub_app.state.owner_token
    hub_client = TestClient(hub_app)
    r_hub = hub_client.get("/api/v1/dream/config", headers={"Authorization": f"Bearer {tok}"})
    assert r_hub.status_code == 200
    assert r_hub.json()["config"]["schedule_minute"] == 40
    assert hub_client.get("/api/v1/dream/runs", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_rec123_truthful_daily_timeline_bucketing_and_noise_triage(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from context_eval.workbench import create_workbench_app

    store = HubStore(tmp_path)
    ev_today = _seed_event(
        store,
        source="ai_chat",
        kind="chat_turn",
        title="Today discussion",
        text="Working on daily calendar bucketing today.",
        project="proj-tl",
        age_minutes=2,
        sid="tl-today-1",
    )
    ev_noise = _seed_event(
        store,
        source="window",
        kind="window_focus",
        title="Finder",
        text="Finder switch",
        project="proj-noise",
        age_minutes=40,
        sid="tl-noise-1",
    )
    # Triage the 40-minute-old pure window noise episode
    store.triage_low_signal_episodes(min_age_minutes=15)

    m_today = store.save_manual_memory(
        MemoryCurationIn(
            title="Today distilled memory",
            body="Created today.",
            kind="fact",
            project="proj-tl",
            evidence_ids=[ev_today["event"]["id"]],
        )
    )
    m_old = store.save_manual_memory(
        MemoryCurationIn(
            title="Five-day-old evergreen memory",
            body="Created 5 days ago.",
            kind="preference",
            project="proj-tl",
            evidence_ids=[ev_today["event"]["id"]],
        )
    )
    five_days_ago = now_ms() - 5 * 86_400_000
    with store._tx(True) as conn:
        conn.execute(
            "UPDATE memories SET created_at = ?, updated_at = ? WHERE id = ?",
            (five_days_ago, five_days_ago, m_old["id"]),
        )

    client = TestClient(create_workbench_app(tmp_path))

    # 1. `range=today`: separates today's memory (`period_distilled`) from 5-day-old (`evergreen`) & hides noise
    r_today = client.get("/api/timeline/memory", params={"range": "today", "kind": "all"})
    assert r_today.status_code == 200
    body_today = r_today.json()
    by_id = {it["id"]: it for it in body_today["items"]}
    assert by_id[m_today["id"]]["bucket"] == "period_distilled"
    assert by_id[m_today["id"]]["day_key"] == body_today["summary"]["today_day_key"]
    assert by_id[m_old["id"]]["bucket"] == "evergreen"
    assert ev_noise["episode_id"] not in by_id
    assert body_today["summary"]["episodes_noise_triaged"] == 1
    assert body_today["summary"]["period_distilled_count"] >= 1
    assert body_today["summary"]["evergreen_count"] >= 1

    # 2. `range=7d`: 5-day-old memory belongs to `period_distilled` with its own calendar day_key
    r_7d = client.get("/api/timeline/memory", params={"range": "7d", "kind": "all"})
    assert r_7d.status_code == 200
    by_id_7d = {it["id"]: it for it in r_7d.json()["items"]}
    assert by_id_7d[m_old["id"]]["bucket"] == "period_distilled"
    assert by_id_7d[m_old["id"]]["day_key"] != body_today["summary"]["today_day_key"]


def test_auto_mode_multi_runner_failover_and_sticky_preference(tmp_path: Path, monkeypatch, connect_test_agents) -> None:
    store = HubStore(tmp_path)
    seeded = _seed_event(
        store,
        source="ai_chat",
        kind="chat_turn",
        title="Failover test",
        text="Confirm multi-runner auto failover works cleanly.",
        project="proj-failover",
        age_minutes=20,
        sid="ev-fo-1",
    )
    ev_id = seeded["event"]["id"]
    ep_id = seeded["episode_id"]
    connect_test_agents(tmp_path, "claude_code", "antigravity")
    monkeypatch.setattr(
        "context_hub.dream_runner._which_cli",
        lambda name: f"/usr/local/bin/{name}" if name in {"claude", "agy"} else None,
    )

    tried: list[str] = []

    def _fake_subproc(argv, *, stdin_text, cwd, env, timeout_seconds, fast_abort_markers=()):
        exe = Path(argv[0]).name
        tried.append(exe)
        if exe == "claude":
            return -2, '{"error_status":401,"error":"authentication_failed"}\n', "", False
        payload = json.dumps(
            {
                "summary": "Distilled via agy structured JSON",
                "episodes": [
                    {
                        "episode_id": ep_id,
                        "title": "Failover verification",
                        "summary": "Verified auto failover.",
                        "evidence_ids": [ev_id],
                    }
                ],
                "memories": [
                    {
                        "kind": "fact",
                        "title": "AutoDream supports multi-runner failover",
                        "body": "AutoDream automatically fails over across installed local CLIs.",
                        "project": "proj-failover",
                        "scope": "project",
                        "evidence_ids": [ev_id],
                    }
                ],
                "decisions": [],
            },
            ensure_ascii=False,
        )
        return 0, json.dumps({"status": "SUCCESS", "response": payload}, ensure_ascii=False) + "\n", "", False

    monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_subproc)

    res = run_daily_dream(store, trigger="manual", force=True)
    assert res["ok"] is True
    assert res["status"] == "succeeded"
    assert tried == ["claude", "agy"]
    assert res["run"]["runner_kind"] == "agy"
    assert res["run"]["memories_added"] >= 1
    assert res["run"]["episodes_curated"] >= 1
    assert res["run"]["diffs_created"] >= 1
    assert "claude:auth_required" in res["run"]["summary"]

    # Next `auto` dry_run MUST prioritize sticky winning runner (`agy`) first!
    dry2 = run_daily_dream(store, trigger="manual", dry_run=True)
    assert dry2["runner_kind"] == "agy"
    assert dry2["candidate_runners"][0] == "agy"
