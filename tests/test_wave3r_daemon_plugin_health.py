"""Wave 3R-5 regression tests: Stale pre-install & daemon-only plugin health truthfulness.

Covers:
1. Clearing stale `last_runs` & `last_syncs` (including streak counters) on install / upgrade / reinstall
   across zip upload, local dir copy, and in-place local dir paths while preserving runtime artifacts.
2. Superseding pre-install `last_run` (`0 < at_ms < installed_at_ms`) across `/api/plugins`,
   `/api/channels/status`, `/api/channels/warehouse-summary`, `list_plugins_health_summary()`,
   `store.get_context_health()`, and `today.js`.
3. Running daemon-only plugins (`sync_interval_seconds is None`, `daemon_status.configured == True`,
   no scheduled `sync` action): manual `check_permissions` / `request_permissions` failures never
   falsely override an actively running healthy daemon into `degraded` / `warn`.
4. Genuine anomaly preservation: enabled stopped daemon (`running == False`), fresh post-install
   delivery/sync errors (`sync_inbox` / `sync`), and live degraded `daemon_health.json` continue to
   report `degraded` / `warn` truthfully everywhere, while disabled or privacy-paused plugins do not.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_eval.plugin_manager import (
    PluginManager,
    is_daemon_only_plugin,
    is_last_run_superseded,
    resolve_effective_last_run,
)
from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _make_daemon_plugin_dir(
    plugin_dir: Path,
    *,
    plugin_id: str = "rawmemory-connector-live-im",
    version: str = "0.4.5",
    source_namespace: str = "im.live",
    mode_file: Path | None = None,
    with_sync_action: bool = False,
    sync_interval_seconds: int | None = None,
) -> Path:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    daemon_script = plugin_dir / "daemon.py"
    daemon_script.write_text(
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "while True:\n"
        "    time.sleep(0.2)\n",
        encoding="utf-8",
    )
    action_script = plugin_dir / "action.py"
    if mode_file is not None:
        action_script.write_text(
            "import json, pathlib, sys\n"
            f"mode = pathlib.Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
            "if mode == 'ok':\n"
            "    print(json.dumps({'status': 'ok', 'created': 1}))\n"
            "elif mode == 'degraded':\n"
            "    print(json.dumps({'status': 'degraded', 'notes': ['partial_permission']}))\n"
            "elif mode == 'permission_denied':\n"
            "    print(json.dumps({'status': 'permission_denied', 'notes': ['accessibility_missing']}))\n"
            "else:\n"
            "    print(json.dumps({'status': 'error', 'error': 'sync_inbox_failed'}))\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
    else:
        action_script.write_text('print(\'{"status": "ok"}\')\n', encoding="utf-8")

    actions: list[dict[str, Any]] = [
        {
            "id": "sync_inbox",
            "label": "Import Inbox",
            "command": [sys.executable, "{plugin_dir}/action.py"],
        },
        {
            "id": "check_permissions",
            "label": "Check Permissions",
            "command": [sys.executable, "{plugin_dir}/action.py"],
        },
        {
            "id": "request_permissions",
            "label": "Request Permissions",
            "command": [sys.executable, "{plugin_dir}/action.py"],
        },
    ]
    if with_sync_action:
        actions.insert(
            0,
            {
                "id": "sync",
                "label": "Sync Now",
                "command": [sys.executable, "{plugin_dir}/action.py"],
            },
        )

    manifest: dict[str, Any] = {
        "schema_version": 2,
        "id": plugin_id,
        "name": "Live IM Connector",
        "version": version,
        "source_namespace": source_namespace,
        "icon": "chat",
        "default_privacy": "shareable",
        "consumption_mode": "narrative",
        "ui_views": ["im_threads"],
        "daemon": {
            "command": [sys.executable, "{plugin_dir}/daemon.py"],
            "args": [],
            "auto_start": False,
        },
        "actions": actions,
    }
    if sync_interval_seconds is not None:
        manifest["sync_interval_seconds"] = sync_interval_seconds
    (plugin_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return plugin_dir


def _zip_dir(source_dir: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fp in sorted(source_dir.rglob("*")):
            if fp.is_file():
                zf.write(fp, fp.relative_to(source_dir).as_posix())
    return buf.getvalue()


def _ingest_recent(store: HubStore, *, source: str, source_id: str, ts: int) -> None:
    store.ingest_event(
        RawEventIn(
            source=source,
            kind="message",
            t_start=ts,
            t_end=ts + 1000,
            actor="peer",
            content={"title": "Chat Thread", "text": "Fresh live message from daemon."},
            provenance=Provenance(connector="live-daemon-test", source_id=source_id),
            privacy=Privacy(tier="shareable"),
        ),
        write_l0=False,
        sync_md=False,
    )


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


def _run_jsdom(tmp_path: Path, name: str, script: str) -> dict[str, Any]:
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
        timeout=45.0,
    )
    assert proc.returncode == 0, f"JSDOM {name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, f"Expected JSON summary line from JSDOM {name}"
    return json.loads(lines[-1])


# ===========================================================================
# 1. Pure Platform-Neutral Helper Rules & Boundary Proofs
# ===========================================================================


def test_w3r5_superseded_last_run_boundaries_and_daemon_only_rules() -> None:
    inst = 1_798_129_380_424
    running_daemon = {"configured": True, "running": True, "pid": 4242, "started_at_ms": inst + 66}
    stopped_daemon = {"configured": True, "running": False, "pid": None, "started_at_ms": None}
    no_daemon = {"configured": False, "running": False, "pid": None}

    assert is_daemon_only_plugin(daemon_configured=True, sync_interval_seconds=None, has_sync_action=False) is True
    assert is_daemon_only_plugin(daemon_configured=True, sync_interval_seconds=900, has_sync_action=False) is False
    assert is_daemon_only_plugin(daemon_configured=True, sync_interval_seconds=None, has_sync_action=True) is False
    assert is_daemon_only_plugin(daemon_configured=False, sync_interval_seconds=None, has_sync_action=False) is False

    # Strict pre-install boundary: `inst - 1` superseded, `inst` and `inst + 1` NOT superseded (for sync_inbox)
    assert is_last_run_superseded(
        {"at_ms": inst - 1, "action": "sync_inbox", "ok": False, "status": "error"},
        installed_at_ms=inst,
        daemon_status=running_daemon,
    ) is True
    assert is_last_run_superseded(
        {"at_ms": inst, "action": "sync_inbox", "ok": False, "status": "error"},
        installed_at_ms=inst,
        daemon_status=running_daemon,
    ) is False
    assert is_last_run_superseded(
        {"at_ms": inst + 1, "action": "sync_inbox", "ok": False, "status": "error"},
        installed_at_ms=inst,
        daemon_status=running_daemon,
    ) is False

    # Missing installed_at_ms or at_ms fails closed (does not discard real sync errors)
    assert is_last_run_superseded(
        {"at_ms": inst - 5000, "action": "sync", "ok": False, "status": "error"},
        installed_at_ms=0,
        has_sync_action=True,
        daemon_status=no_daemon,
    ) is False
    assert is_last_run_superseded(
        {"action": "sync", "ok": False, "status": "error"},
        installed_at_ms=inst,
        has_sync_action=True,
        daemon_status=no_daemon,
    ) is False

    # Running daemon-only plugin: manual check_permissions / request_permissions non-OK is superseded
    for probe_action in ("check_permissions", "request_permissions"):
        probe_fail = {
            "at_ms": inst + 5000,
            "action": probe_action,
            "ok": False,
            "status": "degraded",
            "trigger": "manual",
        }
        assert resolve_effective_last_run(
            probe_fail,
            installed_at_ms=inst,
            sync_interval_seconds=None,
            has_sync_action=False,
            daemon_status=running_daemon,
        ) is None

        # Same post-install probe failure when daemon is STOPPED must NOT be suppressed
        assert resolve_effective_last_run(
            probe_fail,
            installed_at_ms=inst,
            sync_interval_seconds=None,
            has_sync_action=False,
            daemon_status=stopped_daemon,
        ) == probe_fail

    # Post-install OK check_permissions on running daemon is preserved (harmless positive receipt)
    probe_ok = {
        "at_ms": inst + 5000,
        "action": "check_permissions",
        "ok": True,
        "status": "ok",
        "trigger": "manual",
    }
    assert resolve_effective_last_run(
        probe_ok,
        installed_at_ms=inst,
        sync_interval_seconds=None,
        has_sync_action=False,
        daemon_status=running_daemon,
    ) == probe_ok

    # Post-install sync_inbox failure on running daemon-only plugin is NEVER suppressed
    sync_fail = {
        "at_ms": inst + 5000,
        "action": "sync_inbox",
        "ok": False,
        "status": "error",
        "trigger": "manual",
    }
    assert resolve_effective_last_run(
        sync_fail,
        installed_at_ms=inst,
        sync_interval_seconds=None,
        has_sync_action=False,
        daemon_status=running_daemon,
    ) == sync_fail


# ===========================================================================
# 2. Install / Upgrade / Reinstall Clears Stale last_runs & last_syncs
# ===========================================================================


def test_w3r5_reinstall_and_upgrade_clear_stale_last_run_and_streaks_across_all_install_paths(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_upgrade_clear"
    HubStore(hub_dir).close()
    pm = PluginManager(hub_dir)
    mode_file = tmp_path / "mode.txt"
    mode_file.write_text("degraded", encoding="utf-8")

    pid = "rawmemory-connector-live-im"
    src_v1 = _make_daemon_plugin_dir(
        tmp_path / "src_v1",
        plugin_id=pid,
        version="0.4.4",
        mode_file=mode_file,
    )
    pm.install_from_zip_bytes(_zip_dir(src_v1), origin="upload:v0.4.4.rmplugin")

    # Seed durable state + checkpoint + privacy override + daemon_desired + 2 degraded delivery failures + check_permissions failure
    ckpt = pm.plugins_dir / pid / "checkpoint.json"
    ckpt.write_text(json.dumps({"cursor": "c-99"}), encoding="utf-8")
    state_file = pm.resolve_state_dir(pid) / "durable.json"
    state_file.write_text(json.dumps({"keep": True}), encoding="utf-8")
    pm.set_plugin_privacy_override(pid, "redacted")
    pm._set_daemon_desired(pid, True)

    assert pm.run_action(pid, "sync_inbox")["status"] == "degraded"
    r2 = pm.run_action(pid, "sync_inbox")
    assert r2["last_run"]["consecutive_degraded"] == 2
    assert r2["last_run"]["consecutive_failures"] == 2
    assert pm.run_action(pid, "check_permissions")["status"] == "degraded"
    assert pid in pm._load_state()["last_runs"]
    assert pid in pm._load_state()["last_syncs"]

    # 1. Upgrade via zip -> clears last_runs & last_syncs while preserving checkpoint, state_dir, overrides, daemon_desired
    src_v2 = _make_daemon_plugin_dir(
        tmp_path / "src_v2",
        plugin_id=pid,
        version="0.4.5",
        mode_file=mode_file,
    )
    upgraded_zip = pm.install_from_zip_bytes(_zip_dir(src_v2), origin="upload:v0.4.5.rmplugin")
    assert upgraded_zip["version"] == "0.4.5"
    assert upgraded_zip["last_run"] is None
    st_after_zip = pm._load_state()
    assert pid not in st_after_zip["last_runs"]
    assert pid not in st_after_zip["last_syncs"]
    assert st_after_zip["privacy_overrides"].get(pid) == "redacted"
    assert st_after_zip["daemon_desired"].get(pid) is True
    assert json.loads(ckpt.read_text(encoding="utf-8"))["cursor"] == "c-99"
    assert json.loads(state_file.read_text(encoding="utf-8"))["keep"] is True

    # Next degraded sync starts fresh at streak=1 (NOT inherited 3!)
    r_fresh = pm.run_action(pid, "sync_inbox")
    assert r_fresh["last_run"]["consecutive_degraded"] == 1
    assert r_fresh["last_run"]["consecutive_failures"] == 1

    # 2. Reinstall via local dir (copy) -> clears last_runs & last_syncs again
    reinstalled_dir = pm.install_from_local_dir(src_v2)
    assert reinstalled_dir["last_run"] is None
    st_after_dir = pm._load_state()
    assert pid not in st_after_dir["last_runs"]
    assert pid not in st_after_dir["last_syncs"]

    # 3. Reinstall via in-place local dir -> also clears last_runs & last_syncs
    assert pm.run_action(pid, "check_permissions")["ok"] is False
    assert pid in pm._load_state()["last_runs"]
    reinstalled_inplace = pm.install_from_local_dir(pm.plugins_dir / pid)
    assert reinstalled_inplace["last_run"] is None
    st_after_inplace = pm._load_state()
    assert pid not in st_after_inplace["last_runs"]
    assert pid not in st_after_inplace["last_syncs"]


# ===========================================================================
# 3. End-to-End Daemon-Only Plugin Health Parity Across All Backend Endpoints
# ===========================================================================


def test_w3r5_running_daemon_supersedes_preinstall_and_probe_while_surfacing_real_anomalies(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_e2e_daemon"
    store = HubStore(hub_dir)
    pm = PluginManager(hub_dir)
    mode_file = tmp_path / "action_mode.txt"
    mode_file.write_text("degraded", encoding="utf-8")

    pid = "rawmemory-connector-live-im"
    src_ns = "im.live"
    src_dir = _make_daemon_plugin_dir(
        tmp_path / "live_im_src",
        plugin_id=pid,
        version="0.4.5",
        source_namespace=src_ns,
        mode_file=mode_file,
    )
    pm.install_from_local_dir(src_dir)
    _ingest_recent(store, source=src_ns, source_id="live-msg-1", ts=now_ms() - 60_000)

    try:
        # Start the real background daemon process
        start_res = pm.start_daemon(pid)
        assert start_res["ok"] is True
        assert start_res["running"] is True
        assert isinstance(start_res["started_at_ms"], int) and start_res["started_at_ms"] > 0

        # Plant exact legacy pre-install `check_permissions` failure in plugins_state.json
        st = pm._load_state()
        installed_at_ms = int(st["meta"][pid]["installed_at_ms"])
        st["last_runs"][pid] = {
            "at_ms": installed_at_ms - 5_003_651,
            "action": "check_permissions",
            "ok": False,
            "status": "degraded",
            "created": 0,
            "updated": 0,
            "existing": 0,
            "notes": [],
            "returncode": 0,
            "duration_ms": 43,
            "trigger": "manual",
        }
        # Also plant a legacy pre-install failed sync_inbox in last_syncs
        st["last_syncs"][pid] = {
            "at_ms": installed_at_ms - 4_000_000,
            "action": "sync_inbox",
            "ok": False,
            "status": "error",
            "consecutive_failures": 2,
            "consecutive_degraded": 0,
            "trigger": "manual",
        }
        pm._save_state(st)

        with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
            # A. Running daemon + stale pre-install failures -> HEALTHY across ALL 4 APIs
            r_pl = client.get("/api/plugins")
            assert r_pl.status_code == 200
            pl_item = next(p for p in r_pl.json()["plugins"] if p["id"] == pid)
            assert pl_item["daemon_status"]["running"] is True
            assert pl_item["daemon_status"]["started_at_ms"] > 0
            assert pl_item["last_run"] is None

            r_ch = client.get("/api/channels/status")
            assert r_ch.status_code == 200
            ch_item = next(c for c in r_ch.json()["channels"] if c["source"] == src_ns)
            assert ch_item["last_run"] is None
            assert ch_item["installed_at_ms"] == installed_at_ms
            assert ch_item["sync_interval_seconds"] is None

            r_wh = client.get("/api/channels/warehouse-summary?refresh=true")
            assert r_wh.status_code == 200
            wh_src = next(s for s in r_wh.json()["sources"] if s["source"] == src_ns)
            assert wh_src["health_state"] == "live"
            assert wh_src["health_label"] == "实时"

            r_hp = client.get("/api/v2/context/health?refresh=true")
            assert r_hp.status_code == 200
            hp = r_hp.json()
            assert hp["dimensions"]["ingestion"]["score"] == 100
            assert hp["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 0
            assert hp["by_source"][src_ns]["last_sync_ok"] is True
            assert hp["by_source"][src_ns]["daemon_degraded"] is False

            # B. Fresh post-install manual check_permissions degraded while daemon IS running ->
            #    action returns degraded to caller, but does NOT poison running healthy daemon!
            mode_file.write_text("degraded", encoding="utf-8")
            probe_res = pm.run_action(pid, "check_permissions", trigger="manual")
            assert probe_res["ok"] is False
            assert probe_res["status"] == "degraded"
            assert pm.get_plugin(pid)["last_run"] is None
            wh_after_probe = next(
                s for s in client.get("/api/channels/warehouse-summary?refresh=true").json()["sources"]
                if s["source"] == src_ns
            )
            assert wh_after_probe["health_state"] == "live"
            hp_after_probe = client.get("/api/v2/context/health?refresh=true").json()
            assert hp_after_probe["dimensions"]["ingestion"]["score"] == 100

            # C. Fresh post-install `sync_inbox` error while daemon IS running -> MUST truthfully report warn/degraded!
            mode_file.write_text("error", encoding="utf-8")
            sync_err = pm.run_action(pid, "sync_inbox", trigger="manual")
            assert sync_err["ok"] is False
            assert sync_err["status"] == "error"
            assert pm.get_plugin(pid)["last_run"]["status"] == "error"
            wh_sync_err = next(
                s for s in client.get("/api/channels/warehouse-summary?refresh=true").json()["sources"]
                if s["source"] == src_ns
            )
            assert wh_sync_err["health_state"] == "warn"
            hp_sync_err = client.get("/api/v2/context/health?refresh=true").json()
            assert hp_sync_err["dimensions"]["ingestion"]["score"] == 75
            assert hp_sync_err["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1
            assert hp_sync_err["by_source"][src_ns]["last_sync_ok"] is False

            # Clear sync_inbox error via ok run -> returns to healthy
            mode_file.write_text("ok", encoding="utf-8")
            assert pm.run_action(pid, "sync_inbox", trigger="manual")["ok"] is True
            assert (
                client.get("/api/v2/context/health?refresh=true").json()["dimensions"]["ingestion"]["score"]
                == 100
            )

            # D. Live degraded daemon_health.json while daemon is running -> STILL truthfully degrades Context Health
            dh_path = pm.resolve_state_dir(pid) / "daemon_health.json"
            dh_path.write_text(
                json.dumps({"status": "degraded", "last_error_code": "tcc_accessibility_denied"}),
                encoding="utf-8",
            )
            hp_dh = client.get("/api/v2/context/health?refresh=true").json()
            assert hp_dh["dimensions"]["ingestion"]["score"] == 75
            assert hp_dh["by_source"][src_ns]["daemon_degraded"] is True
            assert hp_dh["by_source"][src_ns]["daemon_error_code"] == "tcc_accessibility_denied"

            # Recover daemon_health.json to ok -> score back to 100
            dh_path.write_text(json.dumps({"status": "ok", "last_error_code": ""}), encoding="utf-8")
            assert (
                client.get("/api/v2/context/health?refresh=true").json()["dimensions"]["ingestion"]["score"]
                == 100
            )

            # E. Stop daemon while plugin remains enabled (even with stale daemon_health.json={"status":"ok"}!)
            #    -> MUST truthfully surface warn / daemon_not_running!
            stop_res = pm.stop_daemon(pid)
            assert stop_res["ok"] is True
            assert stop_res["running"] is False

            wh_stopped = next(
                s for s in client.get("/api/channels/warehouse-summary?refresh=true").json()["sources"]
                if s["source"] == src_ns
            )
            assert wh_stopped["health_state"] == "warn"
            assert wh_stopped["health_label"] == "进程未运行"

            hp_stopped = client.get("/api/v2/context/health?refresh=true").json()
            assert hp_stopped["dimensions"]["ingestion"]["score"] == 75
            assert hp_stopped["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1
            assert hp_stopped["by_source"][src_ns]["daemon_degraded"] is True
            assert hp_stopped["by_source"][src_ns]["daemon_error_code"] == "daemon_not_running"

            # F. Global privacy pause active while daemon is stopped -> MUST NOT false-alarm as warn/degraded
            pause_path = hub_dir / "privacy_pause.json"
            pause_path.write_text(json.dumps({"paused_until_ms": now_ms() + 3_600_000}), encoding="utf-8")
            wh_paused = next(
                s for s in client.get("/api/channels/warehouse-summary?refresh=true").json()["sources"]
                if s["source"] == src_ns
            )
            assert wh_paused["health_state"] != "warn"
            hp_paused = client.get("/api/v2/context/health?refresh=true").json()
            assert hp_paused["dimensions"]["ingestion"]["score"] == 100
            pause_path.unlink()

            # G. Post-install check_permissions failure BEFORE daemon start -> surfaced while stopped,
            #    automatically superseded once daemon starts & runs!
            mode_file.write_text("degraded", encoding="utf-8")
            assert pm.run_action(pid, "check_permissions", trigger="manual")["ok"] is False
            assert pm.get_plugin(pid)["last_run"]["action"] == "check_permissions"
            assert pm.start_daemon(pid)["running"] is True
            assert pm.get_plugin(pid)["last_run"] is None
            wh_restarted = next(
                s for s in client.get("/api/channels/warehouse-summary?refresh=true").json()["sources"]
                if s["source"] == src_ns
            )
            assert wh_restarted["health_state"] == "live"
            assert (
                client.get("/api/v2/context/health?refresh=true").json()["dimensions"]["ingestion"]["score"]
                == 100
            )

            # H. Disabling plugin stops daemon -> Warehouse reports "paused", Context Health stays 100
            pm.set_enabled(pid, False)
            wh_disabled = next(
                s for s in client.get("/api/channels/warehouse-summary?refresh=true").json()["sources"]
                if s["source"] == src_ns
            )
            assert wh_disabled["health_state"] == "paused"
            assert wh_disabled["health_label"] == "已暂停"
            hp_disabled = client.get("/api/v2/context/health?refresh=true").json()
            assert hp_disabled["dimensions"]["ingestion"]["score"] == 100
            assert hp_disabled["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 0
    finally:
        pm.stop_daemon(pid)
        store.close()


def test_w3r5_regular_sync_plugin_preinstall_superseded_but_postinstall_error_preserved(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_sync_plugin"
    store = HubStore(hub_dir)
    pm = PluginManager(hub_dir)
    mode_file = tmp_path / "sync_mode.txt"
    mode_file.write_text("error", encoding="utf-8")

    pid = "rawmemory-connector-sync-demo"
    src_ns = "dev.demo_sync"
    src_dir = tmp_path / "sync_src"
    src_dir.mkdir()
    (src_dir / "sync.py").write_text(
        "import json, pathlib, sys\n"
        f"m = pathlib.Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
        "if m == 'ok':\n"
        "    print(json.dumps({'status': 'ok', 'created': 1}))\n"
        "else:\n"
        "    print(json.dumps({'status': 'error', 'error': 'upstream_500'}))\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    (src_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": pid,
                "name": "Sync Demo",
                "version": "0.2.0",
                "source_namespace": src_ns,
                "default_privacy": "shareable",
                "consumption_mode": "hybrid",
                "actions": [{"id": "sync", "label": "Sync", "command": [sys.executable, "{plugin_dir}/sync.py"]}],
            }
        ),
        encoding="utf-8",
    )
    pm.install_from_local_dir(src_dir)
    _ingest_recent(store, source=src_ns, source_id="s-1", ts=now_ms() - 60_000)

    try:
        st = pm._load_state()
        inst = int(st["meta"][pid]["installed_at_ms"])
        pre_fail = {
            "at_ms": inst - 60_000,
            "action": "sync",
            "ok": False,
            "status": "error",
            "consecutive_failures": 3,
            "consecutive_degraded": 0,
            "trigger": "scheduled",
        }
        st["last_runs"][pid] = pre_fail
        st["last_syncs"][pid] = pre_fail
        pm._save_state(st)

        # Pre-install sync failure is superseded everywhere
        assert pm.get_plugin(pid)["last_run"] is None
        h_pre = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert h_pre["dimensions"]["ingestion"]["score"] == 100

        # Fresh post-install sync error IS truthfully surfaced everywhere
        assert pm.run_action(pid, "sync")["ok"] is False
        assert pm.get_plugin(pid)["last_run"]["status"] == "error"
        h_post = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert h_post["dimensions"]["ingestion"]["score"] == 75
        assert h_post["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1
    finally:
        store.close()


# ===========================================================================
# 4. Frontend `today.js` JSDOM Parity Across Running, Stopped & Post-Install Cases
# ===========================================================================


def test_w3r5_today_js_daemon_only_health_classification_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.requestAnimationFrame = (fn) => setTimeout(() => fn(Date.now()), 0);
    w.cancelAnimationFrame = (id) => clearTimeout(id);
    w.navigator.clipboard = { writeText: async () => {} };
    w.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v1/today/pulse')) {
        return ok({
          recall: { total_recalls: 100, active_memories: 20 },
          rhythm: { streak_days: 7, days: [] },
          recent_recalls: [],
        });
      }
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({
          ok: true,
          sources: { active_count: 3, items: [{ id: 'browser', label: '浏览器', active: true, count: 100 }] },
          local: { connected_count: 1, connected_names: ['Codex'], paused: false, clients: [] },
          remote: { running: false, active_grants_count: 0 },
        });
      }
      if (u.startsWith('/api/v2/context/health')) {
        return ok({
          dimensions: { ingestion: { score: 100, status: 'healthy', failing_plugins: 0, stale_sources: [] } },
          alerts: [],
        });
      }
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], plugins: [], doctors: {}, im_sessions: [] });
      if (u.startsWith('/api/channels/warehouse-summary')) return ok({ sources: [] });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 1 });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false, pending_requests: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 220));

  const INST_MS = 1798129380424;
  const PRE_MS = 1798124376773;
  const POST_MS = INST_MS + 60000;

  const evalScenario = (pluginObj, extraChannel) => {
    const chList = [
      { source: 'browser', category: 'core', counts: { total: 100 } },
      {
        source: pluginObj.source_namespace,
        category: 'plugin',
        is_plugin: true,
        enabled: pluginObj.enabled,
        installed_at_ms: pluginObj.installed_at_ms,
        sync_interval_seconds: pluginObj.sync_interval_seconds,
        actions: pluginObj.actions,
        daemon_status: pluginObj.daemon_status,
        last_run: pluginObj.last_run,
        counts: { total: 500 },
      },
    ];
    if (extraChannel) chList.push(extraChannel);
    w.__scData = { chList, pluginObj };
    return w.eval(`(() => {
      STATE.channels = { channels: window.__scData.chList, plugins: [window.__scData.pluginObj], doctors: {} };
      STATE.plugins = { plugins: [window.__scData.pluginObj], registries: [] };
      STATE.warehouse = { sources: [] };
      CONTEXT_HEALTH_STATE.data = { dimensions: { ingestion: { score: 100, failing_plugins: 0, stale_sources: [] } }, alerts: [] };
      renderTodayRailSlot();
      const summary = _computeTodaySourceHealthSummary({ activeSourceCount: 2, localPaused: false });
      const tag = document.querySelector('#hb-rail-host .hb-status-tag');
      return {
        failingCount: summary.failingCount,
        permMissingCount: summary.permMissingCount,
        hasDegraded: summary.hasDegraded,
        statusLabel: summary.statusLabel,
        tagText: tag ? tag.textContent.trim() : '',
        tagCls: tag ? tag.className : '',
      };
    })()`);
  };

  const basePlugin = {
    id: 'rawmemory-connector-live-im',
    source_namespace: 'im.live',
    enabled: true,
    installed_at_ms: INST_MS,
    sync_interval_seconds: null,
    actions: [{ id: 'sync_inbox' }, { id: 'check_permissions' }],
    daemon_status: { configured: true, running: true, pid: 27251, started_at_ms: INST_MS + 66 },
    last_run: null,
  };

  // 1. Running daemon + stale pre-install check_permissions failure -> HEALTHY
  const preInstallCheck = evalScenario({
    ...basePlugin,
    last_run: { at_ms: PRE_MS, action: 'check_permissions', ok: false, status: 'degraded', trigger: 'manual' },
  });

  // 2. Running daemon + post-install manual check_permissions degraded -> HEALTHY
  const postInstallCheck = evalScenario({
    ...basePlugin,
    last_run: { at_ms: POST_MS, action: 'check_permissions', ok: false, status: 'degraded', trigger: 'manual' },
  });

  // 3. Enabled stopped daemon (running: false, last_run: null) -> FAILING (1 个源同步异常)
  const stoppedDaemon = evalScenario({
    ...basePlugin,
    daemon_status: { configured: true, running: false, pid: null },
    last_run: null,
  });

  // 4. Running daemon + fresh post-install sync_inbox error -> FAILING (1 个源同步异常)
  const postInstallSyncErr = evalScenario({
    ...basePlugin,
    last_run: { at_ms: POST_MS, action: 'sync_inbox', ok: false, status: 'error', trigger: 'manual' },
  });

  // 5. Disabled daemon-only plugin with running: false -> HEALTHY
  const disabledDaemon = evalScenario({
    ...basePlugin,
    enabled: false,
    daemon_status: { configured: true, running: false, pid: null },
    last_run: null,
  });

  // 6. Regular sync plugin with fresh post-install degraded failure -> FAILING
  const regularSyncDegraded = evalScenario(
    { ...basePlugin, last_run: null },
    {
      source: 'dev.demo_sync',
      category: 'plugin',
      is_plugin: true,
      enabled: true,
      installed_at_ms: INST_MS,
      sync_interval_seconds: null,
      actions: [{ id: 'sync' }],
      daemon_status: { configured: false, running: false },
      last_run: { at_ms: POST_MS, action: 'sync', ok: false, status: 'degraded', trigger: 'scheduled' },
      counts: { total: 10 },
    },
  );

  w.eval('_stopVaultPoll()');
  console.log(JSON.stringify({
    errs: w.__errs,
    preInstallCheck,
    postInstallCheck,
    stoppedDaemon,
    postInstallSyncErr,
    disabledDaemon,
    regularSyncDegraded,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3r5_today", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"

    assert out["preInstallCheck"]["failingCount"] == 0
    assert out["preInstallCheck"]["hasDegraded"] is False
    assert out["preInstallCheck"]["statusLabel"] == "正常运转"

    assert out["postInstallCheck"]["failingCount"] == 0
    assert out["postInstallCheck"]["hasDegraded"] is False
    assert out["postInstallCheck"]["statusLabel"] == "正常运转"

    assert out["stoppedDaemon"]["failingCount"] == 1
    assert out["stoppedDaemon"]["hasDegraded"] is True
    assert "1 个源同步异常" in out["stoppedDaemon"]["tagText"]
    assert "is-error" in out["stoppedDaemon"]["tagCls"]

    assert out["postInstallSyncErr"]["failingCount"] == 1
    assert out["postInstallSyncErr"]["hasDegraded"] is True
    assert "1 个源同步异常" in out["postInstallSyncErr"]["tagText"]

    assert out["disabledDaemon"]["failingCount"] == 0
    assert out["disabledDaemon"]["hasDegraded"] is False
    assert out["disabledDaemon"]["statusLabel"] == "正常运转"

    assert out["regularSyncDegraded"]["failingCount"] == 1
    assert out["regularSyncDegraded"]["hasDegraded"] is True
    assert "1 个源同步异常" in out["regularSyncDegraded"]["tagText"]
