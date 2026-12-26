"""Wave 3I-1 regression tests: Knowledge-Base (`notes.*`) Freshness & Transient Plugin Hysteresis."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.plugin_manager import PluginManager
from context_eval.workbench import create_workbench_app
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

DAY_MS = 86_400_000

_BANNED_UI_JARGON = (
    "LaunchAgent",
    "程序性规则",
    "L0 原文",
    "AutoDream",
    "反查衍生",
    "raw_events",
    "content_hash",
    "upsert",
    "local_only",
    "shareable",
)


def _ingest(
    store: HubStore,
    *,
    source: str,
    source_id: str,
    text: str,
    t_start: int,
    created_at_override: int | None = None,
    title: str = "Test Event",
    kind: str = "note",
) -> str:
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=t_start,
            t_end=t_start + 1000,
            actor="self",
            content={"title": title, "text": text},
            provenance=Provenance(connector="test-conn", source_id=source_id),
            privacy=Privacy(tier="shareable"),
        ),
        write_l0=False,
        sync_md=False,
    )
    ev_id = str(res["event"]["id"])
    if created_at_override is not None:
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET created_at=? WHERE id=?",
                (int(created_at_override), ev_id),
            )
    return ev_id


def _install_scripted_plugin(
    manager: PluginManager,
    source_dir: Path,
    *,
    plugin_id: str,
    name: str,
    source_namespace: str,
    consumption_mode: str = "hybrid",
    mode_file: Path,
) -> None:
    source_dir.mkdir(parents=True, exist_ok=True)
    script_path = source_dir / "sync.py"
    script_path.write_text(
        "import json, pathlib, sys\n"
        f"mode = pathlib.Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
        "if mode == 'ok':\n"
        "    print(json.dumps({'status': 'ok', 'created': 0, 'existing': 1}))\n"
        "elif mode == 'degraded':\n"
        "    print(json.dumps({'status': 'degraded', 'notes': ['prs_unavailable']}))\n"
        "elif mode == 'error':\n"
        "    print(json.dumps({'status': 'error', 'error': 'auth_expired'}))\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    (source_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": plugin_id,
                "name": name,
                "version": "0.3.1",
                "source_namespace": source_namespace,
                "default_privacy": "shareable",
                "consumption_mode": consumption_mode,
                "actions": [
                    {
                        "id": "sync",
                        "label": "Sync",
                        "command": [sys.executable, "{plugin_dir}/sync.py"],
                    },
                    {
                        "id": "diagnose",
                        "label": "Diagnose",
                        "command": [sys.executable, "-c", 'print(\'{"status":"ok"}\')'],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    manager.install_from_local_dir(source_dir)
    manager.set_enabled(plugin_id, True)


# ===========================================================================
# P1-1: Knowledge-Base (`notes.*`) Freshness vs Continuous Streams
# ===========================================================================


def test_idle_obsidian_knowledge_base_healthy_vs_broken_and_stale_sync(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_kb")
    try:
        now = now_ms()
        _ingest(
            store,
            source="notes.obsidian",
            source_id="obs-idle-1",
            text="Evergreen architecture note untouched for 12 days.",
            t_start=now - 12 * DAY_MS,
            created_at_override=now - 12 * DAY_MS,
        )

        # 1. Idle 12d vault + healthy sync 5m ago -> NOT stale, Freshness 100
        healthy_plugin = {
            "id": "rawmemory-connector-obsidian",
            "name": "Obsidian 笔记",
            "source_namespace": "notes.obsidian",
            "consumption_mode": "narrative",
            "enabled": True,
            "last_run": {
                "action": "sync",
                "at_ms": now - 300_000,
                "ok": True,
                "status": "ok",
                "consecutive_degraded": 0,
                "consecutive_failures": 0,
            },
        }
        health_ok = store.get_context_health(plugins=[healthy_plugin], now_ms=now)
        assert health_ok["dimensions"]["freshness"]["metrics"]["stale_sources"] == []
        assert health_ok["dimensions"]["freshness"]["score"] == 100
        assert health_ok["by_source"]["notes.obsidian"]["stale"] is False
        assert not any(a["id"] == "stale:notes.obsidian" for a in health_ok["alerts"])

        # 2. Broken sync (ok=False, even with recent last_success_at_ms) -> MUST flag stale
        broken_plugin = {
            **healthy_plugin,
            "last_run": {
                "action": "sync",
                "at_ms": now - 300_000,
                "last_success_at_ms": now - 3_600_000,
                "ok": False,
                "status": "error",
                "consecutive_degraded": 0,
                "consecutive_failures": 1,
            },
        }
        health_broken = store.get_context_health(plugins=[broken_plugin], now_ms=now)
        assert "notes.obsidian" in health_broken["dimensions"]["freshness"]["metrics"]["stale_sources"]
        assert health_broken["by_source"]["notes.obsidian"]["stale"] is True
        assert health_broken["dimensions"]["freshness"]["score"] == 85

        # 3. Stale sync (ok=True 8 days ago > 7d) -> MUST flag stale
        stale_sync_plugin = {
            **healthy_plugin,
            "last_run": {
                "action": "sync",
                "at_ms": now - 8 * DAY_MS,
                "ok": True,
                "status": "ok",
            },
        }
        health_stale_sync = store.get_context_health(plugins=[stale_sync_plugin], now_ms=now)
        assert "notes.obsidian" in health_stale_sync["dimensions"]["freshness"]["metrics"]["stale_sources"]
        assert health_stale_sync["by_source"]["notes.obsidian"]["stale"] is True
        assert any(a["id"] == "stale:notes.obsidian" for a in health_stale_sync["alerts"])

        # 4. Corrupt/missing timestamp on last_run (ok=True without valid at_ms) -> MUST flag stale (fail-closed)
        corrupt_ts_plugin = {
            **healthy_plugin,
            "last_run": {"action": "sync", "ok": True, "status": "ok"},
        }
        health_corrupt = store.get_context_health(plugins=[corrupt_ts_plugin], now_ms=now)
        assert "notes.obsidian" in health_corrupt["dimensions"]["freshness"]["metrics"]["stale_sources"]
        assert health_corrupt["by_source"]["notes.obsidian"]["stale"] is True

        # 5. No sync telemetry at all -> applies 30-day KB threshold (12d fresh, 31d stale)
        health_no_tel = store.get_context_health(plugins=[], now_ms=now)
        assert health_no_tel["by_source"]["notes.obsidian"]["stale"] is False
        assert health_no_tel["by_source"]["notes.obsidian"]["stale_threshold_days"] == 30
        assert health_no_tel["dimensions"]["freshness"]["metrics"]["stale_sources"] == []

        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET created_at=?, t_start=? WHERE source='notes.obsidian'",
                (now - 31 * DAY_MS, now - 31 * DAY_MS),
            )
        health_no_tel_old = store.get_context_health(plugins=[], now_ms=now)
        assert health_no_tel_old["by_source"]["notes.obsidian"]["stale"] is True
        assert "notes.obsidian" in health_no_tel_old["dimensions"]["freshness"]["metrics"]["stale_sources"]
    finally:
        store.close()


def test_continuous_streams_preserve_strict_event_staleness_even_with_ok_sync(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_streams")
    try:
        now = now_ms()
        for src, sid in (
            ("ai_chat", "chat-old"),
            ("browser", "br-old"),
            ("clipboard", "clip-old"),
            ("window", "win-old"),
            ("wechat", "wc-old"),
            ("voice", "vc-old"),
            ("notes.obsidian", "obs-old"),
            ("dev.github", "gh-old"),
            ("calendar.local", "cal-old"),
        ):
            _ingest(
                store,
                source=src,
                source_id=sid,
                text=f"Payload for {src} from 12 days ago.",
                t_start=now - 12 * DAY_MS,
                created_at_override=now - 12 * DAY_MS,
                kind="calendar_event" if src == "calendar.local" else "note",
            )

        ok_run = {"action": "sync", "at_ms": now - 300_000, "ok": True, "status": "ok"}
        plugins = [
            {
                "id": "p-ai",
                "name": "AI 对话",
                "source_namespace": "ai_chat",
                "consumption_mode": "narrative",
                "enabled": True,
                "last_run": ok_run,
            },
            {
                "id": "p-br",
                "name": "浏览器",
                "source_namespace": "browser",
                "consumption_mode": "narrative",
                "enabled": True,
                "last_run": ok_run,
            },
            {
                "id": "p-wc",
                "name": "微信记录",
                "source_namespace": "wechat",
                "consumption_mode": "narrative",
                "enabled": True,
                "last_run": ok_run,
            },
            {
                "id": "p-vc",
                "name": "语音记录",
                "source_namespace": "voice",
                "consumption_mode": "narrative",
                "enabled": True,
                "last_run": ok_run,
            },
            {
                "id": "rawmemory-connector-obsidian",
                "name": "Obsidian 笔记",
                "source_namespace": "notes.obsidian",
                "consumption_mode": "narrative",
                "enabled": True,
                "last_run": ok_run,
            },
            {
                "id": "rawmemory-connector-github",
                "name": "GitHub",
                "source_namespace": "dev.github",
                "consumption_mode": "hybrid",
                "enabled": True,
                "last_run": ok_run,
            },
            {
                "id": "rawmemory-connector-calendar",
                "name": "日历",
                "source_namespace": "calendar.local",
                "consumption_mode": "live_state",
                "enabled": True,
                "last_run": ok_run,
            },
        ]
        health = store.get_context_health(plugins=plugins, now_ms=now)
        stale = set(health["dimensions"]["freshness"]["metrics"]["stale_sources"])

        # Continuous high-freq (3d) and continuous narrative (7d) streams stay strictly stale
        for must_be_stale in ("ai_chat", "browser", "clipboard", "window", "wechat", "voice"):
            assert must_be_stale in stale, f"Expected {must_be_stale} to remain stale"
            assert health["by_source"][must_be_stale]["stale"] is True

        # Healthy idle KB (`notes.obsidian`) and live/hybrid trackers (`dev.github`, `calendar.local`) stay fresh
        for must_be_fresh in ("notes.obsidian", "dev.github", "calendar.local"):
            assert must_be_fresh not in stale, f"Expected {must_be_fresh} to stay fresh"
            assert health["by_source"][must_be_fresh]["stale"] is False
    finally:
        store.close()


# ===========================================================================
# P1-3: PluginManager Streak Counters & Transient Plugin Hysteresis
# ===========================================================================


def test_plugin_manager_tracks_and_resets_consecutive_degraded_and_failures(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_pm_streak"
    HubStore(hub_dir).close()
    pm = PluginManager(hub_dir)
    mode_file = tmp_path / "mode.txt"
    mode_file.write_text("ok", encoding="utf-8")

    pid = "rawmemory-connector-github"
    _install_scripted_plugin(
        pm,
        tmp_path / "gh_plugin",
        plugin_id=pid,
        name="GitHub",
        source_namespace="dev.github",
        consumption_mode="hybrid",
        mode_file=mode_file,
    )

    # 1. Initial OK sync -> counters = 0
    r1 = pm.run_action(pid, "sync")
    assert r1["ok"] is True
    assert r1["last_run"]["consecutive_degraded"] == 0
    assert r1["last_run"]["consecutive_failures"] == 0
    first_ok_ms = r1["last_run"]["at_ms"]
    assert r1["last_run"]["last_success_at_ms"] == first_ok_ms

    # 2. First transient degraded run -> consecutive_degraded=1, consecutive_failures=1
    mode_file.write_text("degraded", encoding="utf-8")
    r2 = pm.run_action(pid, "sync")
    assert r2["ok"] is False
    assert r2["status"] == "degraded"
    assert r2["last_run"]["consecutive_degraded"] == 1
    assert r2["last_run"]["consecutive_failures"] == 1
    assert r2["last_run"]["last_success_at_ms"] == first_ok_ms

    # Non-delivery diagnose action MUST NOT reset sync counters
    diag = pm.run_action(pid, "diagnose")
    assert diag["ok"] is True
    summary_after_diag = pm.list_plugins_health_summary()[0]["last_run"]
    assert summary_after_diag["consecutive_degraded"] == 1
    assert summary_after_diag["consecutive_failures"] == 1

    # 3. Second consecutive degraded run -> consecutive_degraded=2, consecutive_failures=2
    r3 = pm.run_action(pid, "sync")
    assert r3["ok"] is False
    assert r3["last_run"]["consecutive_degraded"] == 2
    assert r3["last_run"]["consecutive_failures"] == 2
    assert r3["last_run"]["last_success_at_ms"] == first_ok_ms

    # 4. Recovery OK sync -> resets both counters to 0
    mode_file.write_text("ok", encoding="utf-8")
    r4 = pm.run_action(pid, "sync")
    assert r4["ok"] is True
    assert r4["last_run"]["consecutive_degraded"] == 0
    assert r4["last_run"]["consecutive_failures"] == 0
    assert r4["last_run"]["last_success_at_ms"] == r4["last_run"]["at_ms"]

    # 5. Hard error increments consecutive_failures (1) and keeps consecutive_degraded at 0
    mode_file.write_text("error", encoding="utf-8")
    r5 = pm.run_action(pid, "sync")
    assert r5["ok"] is False
    assert r5["status"] == "error"
    assert r5["last_run"]["consecutive_failures"] == 1
    assert r5["last_run"]["consecutive_degraded"] == 0

    # 6. Degraded immediately after error (no recovery) -> consecutive_failures=2, consecutive_degraded=1
    mode_file.write_text("degraded", encoding="utf-8")
    r6 = pm.run_action(pid, "sync")
    assert r6["ok"] is False
    assert r6["status"] == "degraded"
    assert r6["last_run"]["consecutive_failures"] == 2
    assert r6["last_run"]["consecutive_degraded"] == 1

    # Persisted on disk in plugins/plugins_state.json and reloaded cleanly by fresh manager
    pm_reloaded = PluginManager(hub_dir)
    reloaded_last = pm_reloaded.list_plugins_health_summary()[0]["last_run"]
    assert reloaded_last["consecutive_failures"] == 2
    assert reloaded_last["consecutive_degraded"] == 1

    # 7. Legacy state upgrade without consecutive_* keys: next degraded promotes cleanly to 2
    state = pm_reloaded._load_state()
    state["last_syncs"][pid] = {
        "action": "sync",
        "at_ms": now_ms() - 60_000,
        "ok": False,
        "status": "degraded",
    }
    pm_reloaded._save_state(state)
    r7 = pm_reloaded.run_action(pid, "sync")
    assert r7["last_run"]["consecutive_degraded"] == 2
    assert r7["last_run"]["consecutive_failures"] == 2


def test_transient_degraded_hysteresis_end_to_end_and_hard_failure_penalties(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_hysteresis"
    store = HubStore(hub_dir)
    pm = PluginManager(hub_dir)
    mode_file = tmp_path / "gh_mode.txt"
    mode_file.write_text("ok", encoding="utf-8")
    pid = "rawmemory-connector-github"
    try:
        now = now_ms()
        _ingest(
            store,
            source="dev.github",
            source_id="pr-42",
            text="Open pull request #42",
            t_start=now - 3_600_000,
            created_at_override=now - 3_600_000,
            kind="pull_request",
        )
        _install_scripted_plugin(
            pm,
            tmp_path / "gh_src",
            plugin_id=pid,
            name="GitHub",
            source_namespace="dev.github",
            consumption_mode="hybrid",
            mode_file=mode_file,
        )

        # Baseline healthy sync
        assert pm.run_action(pid, "sync")["ok"] is True

        # 1. Single transient degraded blip (consecutive_degraded=1):
        #    NO -25 penalty, surfaced in transient_degraded_plugins (both API + plugins=None discovery)
        mode_file.write_text("degraded", encoding="utf-8")
        assert pm.run_action(pid, "sync")["status"] == "degraded"

        health_1 = store.get_context_health(plugins=pm.list_plugins_health_summary())
        ing_1 = health_1["dimensions"]["ingestion"]
        assert ing_1["score"] == 100
        assert ing_1["status"] == "healthy"
        assert ing_1["metrics"]["failing_plugins"] == 0
        assert ing_1["metrics"]["transient_degraded_plugins"] == ["dev.github"]
        assert health_1["transient_degraded_plugins"] == ["dev.github"]
        assert health_1["by_source"]["dev.github"]["transient_degraded"] is True
        assert health_1["by_source"]["dev.github"]["consecutive_degraded"] == 1
        assert not any(a["id"] == "sync:dev.github" for a in health_1["alerts"])

        # Direct store.get_context_health(plugins=None) also discovers plugins/plugins_state.json cleanly
        health_1_auto = store.get_context_health()
        assert health_1_auto["dimensions"]["ingestion"]["score"] == 100
        assert health_1_auto["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 0
        assert health_1_auto["transient_degraded_plugins"] == ["dev.github"]

        # Workbench HTTP route /api/v2/context/health exposes identical non-penalized payload
        with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
            resp = client.get("/api/v2/context/health?refresh=true")
            assert resp.status_code == 200
            body = resp.json()
            assert body["dimensions"]["ingestion"]["score"] == 100
            assert body["transient_degraded_plugins"] == ["dev.github"]

        # 2. Second consecutive degraded run (consecutive_degraded=2) -> penalizes Ingestion -25!
        assert pm.run_action(pid, "sync")["status"] == "degraded"
        health_2 = store.get_context_health(plugins=pm.list_plugins_health_summary())
        ing_2 = health_2["dimensions"]["ingestion"]
        assert ing_2["score"] == 75
        assert ing_2["status"] == "warn"
        assert ing_2["metrics"]["failing_plugins"] == 1
        assert ing_2["metrics"]["transient_degraded_plugins"] == []
        assert health_2["transient_degraded_plugins"] == []
        assert health_2["by_source"]["dev.github"]["transient_degraded"] is False
        assert health_2["by_source"]["dev.github"]["consecutive_degraded"] == 2
        assert any(a["id"] == "sync:dev.github" for a in health_2["alerts"])

        # 3. Recovery OK -> score back to 100 and transient_degraded_plugins empty
        mode_file.write_text("ok", encoding="utf-8")
        assert pm.run_action(pid, "sync")["ok"] is True
        health_rec = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert health_rec["dimensions"]["ingestion"]["score"] == 100
        assert health_rec["transient_degraded_plugins"] == []

        # 4. Single hard error (status="error") -> immediately penalizes Ingestion -25!
        mode_file.write_text("error", encoding="utf-8")
        assert pm.run_action(pid, "sync")["status"] == "error"
        health_err = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert health_err["dimensions"]["ingestion"]["score"] == 75
        assert health_err["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1
        assert health_err["transient_degraded_plugins"] == []

        # 5. Degraded right after error (consecutive_degraded=1, consecutive_failures=2) -> STILL penalized!
        mode_file.write_text("degraded", encoding="utf-8")
        assert pm.run_action(pid, "sync")["status"] == "degraded"
        health_err_deg = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert health_err_deg["dimensions"]["ingestion"]["score"] == 75
        assert health_err_deg["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1
        assert health_err_deg["transient_degraded_plugins"] == []

        # 6. daemon_degraded (from daemon_health.json) ALWAYS penalizes immediately even with ok/transient sync
        wechat_state = hub_dir / "plugin_state" / "rawmemory-connector-wechat"
        wechat_state.mkdir(parents=True, exist_ok=True)
        (wechat_state / "daemon_health.json").write_text(
            json.dumps({"status": "degraded", "last_error_code": "tcc_accessibility_denied"}),
            encoding="utf-8",
        )
        health_daemon = store.get_context_health(
            plugins=[
                {
                    "id": "rawmemory-connector-wechat",
                    "name": "微信记录",
                    "source_namespace": "wechat",
                    "consumption_mode": "narrative",
                    "enabled": True,
                    "last_run": {
                        "action": "sync",
                        "at_ms": now - 60_000,
                        "ok": False,
                        "status": "degraded",
                        "consecutive_degraded": 1,
                        "consecutive_failures": 1,
                    },
                }
            ],
            now_ms=now,
        )
        assert health_daemon["dimensions"]["ingestion"]["score"] == 75
        assert health_daemon["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1
        assert health_daemon["dimensions"]["ingestion"]["metrics"]["degraded_daemons"] == ["wechat"]
        assert health_daemon["transient_degraded_plugins"] == []

        # 7. Legacy plugins_state.json degraded entry (no consecutive_degraded key) fails closed
        health_legacy = store.get_context_health(
            plugins=[
                {
                    "id": pid,
                    "name": "GitHub",
                    "source_namespace": "dev.github",
                    "consumption_mode": "hybrid",
                    "enabled": True,
                    "last_run": {"action": "sync", "at_ms": now - 60_000, "ok": False, "status": "degraded"},
                }
            ],
            now_ms=now,
        )
        assert health_legacy["dimensions"]["ingestion"]["score"] == 75
        assert health_legacy["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1
        assert health_legacy["transient_degraded_plugins"] == []

        # Zero banned jargon in user-facing text
        texts = [d["summary"] for d in health_2["dimensions"].values()] + [
            f"{a['title']} {a['detail']} {a['action_label']}" for a in health_2["alerts"]
        ]
        joined = "\n".join(texts)
        for banned in _BANNED_UI_JARGON:
            assert banned not in joined
    finally:
        store.close()
