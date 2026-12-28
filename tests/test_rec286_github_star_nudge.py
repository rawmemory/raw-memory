"""Regression tests for REC-286: Restrained In-App GitHub Star Floating Nudge Card."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import time
import urllib.request
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.ui_nudges import (
    GITHUB_REPO_URL,
    MIN_DAYS_SINCE_FIRST_SEEN,
    SNOOZE_COOLDOWN_SECONDS,
    apply_github_star_action,
    evaluate_github_star_nudge,
    ui_nudges_path,
)
from context_eval.workbench import (
    _ASSETS_DIR,
    _WORKBENCH_JS_MODULES,
    _render_workbench_html,
    create_workbench_app,
)
from context_hub.diagnostics_log import record_mcp_daily_counter
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _seed_memory(
    store: HubStore,
    idx: int,
    *,
    needs_review: bool = False,
    expires_at: int | None = None,
    decayed: bool = False,
    deleted: bool = False,
) -> str:
    ts = now_ms()
    ev = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=ts - (1000 * (idx + 1)),
            actor="user",
            project="demo",
            content={"title": f"turn {idx}", "text": f"meaningful note number {idx}", "role": "user"},
            context={"session_id": f"sess_{idx}", "provider": "codex", "turn_index": 0},
            provenance=Provenance(connector="ai_chat", source_id=f"rec286-ev-{idx}"),
            privacy=Privacy(tier="shareable"),
        )
    )
    ev_id = ev["event"]["id"]
    mem = store.save_manual_memory(
        MemoryCurationIn(
            kind="fact",
            title=f"Durable memory #{idx}",
            body=f"Real value insight #{idx} about local workflow",
            scope="global",
            expires_at=expires_at,
            evidence_ids=[ev_id],
        ),
        author="owner",
        allow_local_only=True,
    )
    mem_id = str(mem["id"])
    if needs_review or decayed or deleted:
        with store._tx(write=True) as conn:
            if needs_review:
                conn.execute("UPDATE memories SET needs_review = 1 WHERE id = ?", (mem_id,))
            if decayed:
                conn.execute("UPDATE memories SET decayed = 1 WHERE id = ?", (mem_id,))
            if deleted:
                conn.execute("UPDATE memories SET deleted = 1 WHERE id = ?", (mem_id,))
    return mem_id


def _write_onboarding(hub_dir: Path, *, completed: bool = False, dismissed: bool = False, step: int = 1) -> None:
    (hub_dir / "onboarding_state.json").write_text(
        json.dumps(
            {
                "completed": completed,
                "dismissed": dismissed,
                "current_step": step,
                "updated_at_ms": now_ms(),
            }
        ),
        encoding="utf-8",
    )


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


def test_fresh_blank_install_never_triggers_and_persists_0600_atomically(tmp_path: Path) -> None:
    hub_dir = tmp_path / "blank_hub"
    fake_home = tmp_path / "blank_home"
    fake_home.mkdir()
    store = HubStore(hub_dir)

    res = evaluate_github_star_nudge(
        hub_dir,
        store,
        session_id="boot_1",
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert res["ok"] is True
    assert res["show"] is False
    assert res["reason"] == "onboarding_incomplete"
    assert res["repo_url"] == GITHUB_REPO_URL
    assert res["state"]["session_count"] == 1
    assert res["state"]["status"] == "eligible"

    state_file = ui_nudges_path(hub_dir)
    assert state_file.is_file()
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    assert not list(hub_dir.glob("*.tmp"))

    # Repeated ping with the same session_id is idempotent.
    res_dup = evaluate_github_star_nudge(
        hub_dir,
        store,
        session_id="boot_1",
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert res_dup["state"]["session_count"] == 1
    assert res_dup["show"] is False


def test_corrupt_json_fails_closed_with_backup_without_overwriting_on_get(tmp_path: Path) -> None:
    hub_dir = tmp_path / "corrupt_hub"
    fake_home = tmp_path / "corrupt_home"
    fake_home.mkdir()
    store = HubStore(hub_dir)
    _write_onboarding(hub_dir, completed=True)
    for idx in range(5):
        _seed_memory(store, idx)

    path = ui_nudges_path(hub_dir)
    path.write_text("{not valid json!!!", encoding="utf-8")

    res = evaluate_github_star_nudge(
        hub_dir,
        store,
        session_id="s1",
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert res["show"] is False
    assert res["reason"] == "corrupt_state"
    backups = list(hub_dir.glob("ui_nudges.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{not valid json!!!"
    # GET must fail closed without clobbering the original corrupt file.
    assert path.read_text(encoding="utf-8") == "{not valid json!!!"

    # Schema-corrupt status also fails closed.
    hub_dir2 = tmp_path / "schema_corrupt_hub"
    store2 = HubStore(hub_dir2)
    path2 = ui_nudges_path(hub_dir2)
    path2.write_text(json.dumps({"version": 1, "github_star": {"status": "invalid_state"}}), encoding="utf-8")
    res2 = evaluate_github_star_nudge(hub_dir2, store2, allow_in_pytest=True, home_dir=fake_home)
    assert res2["show"] is False
    assert res2["reason"] == "corrupt_state"
    assert list(hub_dir2.glob("ui_nudges.json.corrupt-*"))

    # Non-numeric top-level version fails closed with backup rather than raising ValueError.
    hub_dir3 = tmp_path / "version_corrupt_hub"
    store3 = HubStore(hub_dir3)
    path3 = ui_nudges_path(hub_dir3)
    path3.write_text(json.dumps({"version": "bad", "github_star": {"status": "eligible"}}), encoding="utf-8")
    res3 = evaluate_github_star_nudge(hub_dir3, store3, allow_in_pytest=True, home_dir=fake_home)
    assert res3["show"] is False
    assert res3["reason"] == "corrupt_state"
    assert list(hub_dir3.glob("ui_nudges.json.corrupt-*"))

    # Explicit POST action recovers atomically after backup.
    post_res = apply_github_star_action(hub_dir, "dismiss")
    assert post_res["ok"] is True
    assert post_res["state"]["status"] == "dismissed"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_pytest_guard_suppresses_by_default_and_allows_explicit_override(tmp_path: Path) -> None:
    hub_dir = tmp_path / "pytest_guard_hub"
    fake_home = tmp_path / "pytest_guard_home"
    fake_home.mkdir()
    store = HubStore(hub_dir)
    _write_onboarding(hub_dir, completed=True)
    for idx in range(5):
        _seed_memory(store, idx)

    t0 = int(time.time()) - (3 * 86400)
    ui_nudges_path(hub_dir).write_text(
        json.dumps(
            {
                "version": 1,
                "github_star": {
                    "status": "eligible",
                    "first_seen_at": t0,
                    "last_session_at": t0,
                    "session_count": 3,
                    "active_session_days": ["2026-12-10", "2026-12-11", "2026-12-12"],
                    "recent_session_ids": ["s1", "s2", "s3"],
                    "snooze_count": 0,
                    "snoozed_until": 0,
                    "starred_at": 0,
                    "dismissed_at": 0,
                    "updated_at": t0,
                },
            }
        ),
        encoding="utf-8",
    )

    # Default Workbench app under PYTEST_CURRENT_TEST MUST NOT auto-pop.
    assert os.environ.get("PYTEST_CURRENT_TEST")
    client_default = TestClient(create_workbench_app(hub_dir, ui_nudges_home_dir=fake_home))
    r_sup = client_default.get("/api/v1/ui/nudges/github-star", params={"session_id": "s1"})
    assert r_sup.status_code == 200
    assert r_sup.json()["show"] is False
    assert r_sup.json()["reason"] == "pytest_suppressed"

    # Explicit test override evaluates normally and shows.
    client_enabled = TestClient(
        create_workbench_app(hub_dir, allow_ui_nudges_in_test=True, ui_nudges_home_dir=fake_home)
    )
    r_ok = client_enabled.get("/api/v1/ui/nudges/github-star", params={"session_id": "s1"})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["show"] is True
    assert body["reason"] == "eligible"
    assert body["repo_url"] == GITHUB_REPO_URL


def test_eligibility_requires_onboarding_tenure_and_value_signal_paths(tmp_path: Path) -> None:
    fake_home = tmp_path / "home_signals"
    fake_home.mkdir()
    base_ts = int(time.time())

    # --- Path A: Active durable memories >= 5 ---
    hub_a = tmp_path / "hub_mem"
    store_a = HubStore(hub_a)
    _write_onboarding(hub_a, completed=False, dismissed=False, step=2)
    for idx in range(5):
        _seed_memory(store_a, idx)

    # Even after 3 sessions, incomplete onboarding blocks display.
    for sid in ("s1", "s2", "s3"):
        r = evaluate_github_star_nudge(
            hub_a, store_a, session_id=sid, now_ts=base_ts, allow_in_pytest=True, home_dir=fake_home
        )
    assert r["show"] is False
    assert r["reason"] == "onboarding_incomplete"

    # Skipped onboarding (dismissed=True) satisfies onboarding requirement, and 3 sessions satisfy tenure!
    _write_onboarding(hub_a, completed=False, dismissed=True, step=2)
    r_ok = evaluate_github_star_nudge(
        hub_a, store_a, session_id="s3", now_ts=base_ts, allow_in_pytest=True, home_dir=fake_home
    )
    assert r_ok["show"] is True
    assert r_ok["reason"] == "eligible"
    assert r_ok["signals"]["active_memories"] == 5

    # --- Verify inactive memories (needs_review / decayed / expired / deleted) do NOT count toward >= 5 ---
    hub_inact = tmp_path / "hub_inactive"
    store_inact = HubStore(hub_inact)
    _write_onboarding(hub_inact, completed=True)
    for idx in range(4):
        _seed_memory(store_inact, idx)
    _seed_memory(store_inact, 10, needs_review=True)
    _seed_memory(store_inact, 11, decayed=True)
    _seed_memory(store_inact, 12, deleted=True)
    _seed_memory(store_inact, 13, expires_at=(base_ts - 60) * 1000)

    # First seen at t0, check after >= 2 days.
    evaluate_github_star_nudge(
        hub_inact, store_inact, session_id="day0", now_ts=base_ts, allow_in_pytest=True, home_dir=fake_home
    )
    r_too_soon = evaluate_github_star_nudge(
        hub_inact,
        store_inact,
        session_id="day0",
        now_ts=base_ts + (MIN_DAYS_SINCE_FIRST_SEEN * 86400) - 60,
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert r_too_soon["show"] is False
    assert r_too_soon["reason"] == "insufficient_tenure"

    r_only_4 = evaluate_github_star_nudge(
        hub_inact,
        store_inact,
        session_id="day0",
        now_ts=base_ts + (MIN_DAYS_SINCE_FIRST_SEEN * 86400) + 10,
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert r_only_4["show"] is False
    assert r_only_4["reason"] == "insufficient_value_signal"
    assert r_only_4["signals"]["active_memories"] == 4

    # Adding the 5th active durable memory crosses the threshold.
    _seed_memory(store_inact, 14)
    r_5 = evaluate_github_star_nudge(
        hub_inact,
        store_inact,
        session_id="day0",
        now_ts=base_ts + (MIN_DAYS_SINCE_FIRST_SEEN * 86400) + 20,
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert r_5["show"] is True
    assert r_5["reason"] == "eligible"

    # --- Path B: Connected Agent + Recall Activity ---
    hub_ag = tmp_path / "hub_agent"
    home_ag = tmp_path / "home_agent"
    (home_ag / ".claude").mkdir(parents=True)
    (home_ag / ".claude.json").write_text(
        json.dumps({"mcpServers": {"raw-memory": {"command": "raw-memory", "args": ["mcp"]}}}),
        encoding="utf-8",
    )
    store_ag = HubStore(hub_ag)
    _write_onboarding(hub_ag, completed=True)
    evaluate_github_star_nudge(
        hub_ag, store_ag, session_id="a1", now_ts=base_ts, allow_in_pytest=True, home_dir=home_ag
    )
    # Connected agent alone with ZERO recalls must NOT trigger.
    r_no_recall = evaluate_github_star_nudge(
        hub_ag,
        store_ag,
        session_id="a1",
        now_ts=base_ts + (3 * 86400),
        allow_in_pytest=True,
        home_dir=home_ag,
    )
    assert r_no_recall["show"] is False
    assert r_no_recall["reason"] == "insufficient_value_signal"

    # Recording an MCP recall unlocks positive value signal for the connected agent.
    record_mcp_daily_counter(hub_ag, "mcp_recalls")
    r_recalled = evaluate_github_star_nudge(
        hub_ag,
        store_ag,
        session_id="a1",
        now_ts=base_ts,
        allow_in_pytest=True,
        home_dir=home_ag,
    )
    # Use >= 3 sessions on today's timestamp so daily MCP counter day matches `now_ts`.
    evaluate_github_star_nudge(
        hub_ag, store_ag, session_id="a2", now_ts=base_ts, allow_in_pytest=True, home_dir=home_ag
    )
    r_recalled = evaluate_github_star_nudge(
        hub_ag, store_ag, session_id="a3", now_ts=base_ts, allow_in_pytest=True, home_dir=home_ag
    )
    assert r_recalled["show"] is True
    assert r_recalled["signals"]["has_connected_agent_recall"] is True

    # --- Path C: >= 1 Succeeded AutoDream / Consolidation Run ---
    hub_dr = tmp_path / "hub_dream"
    store_dr = HubStore(hub_dr)
    _write_onboarding(hub_dr, completed=True)
    for sid in ("d1", "d2", "d3"):
        evaluate_github_star_nudge(
            hub_dr, store_dr, session_id=sid, now_ts=base_ts, allow_in_pytest=True, home_dir=fake_home
        )
    # Failed dream run must NOT trigger.
    run_fail = store_dr.start_dream_run(run_key="2026-12-17", trigger="manual", runner_kind="manual")
    store_dr.finish_dream_run(run_fail["id"], status="failed", error_message="boom")
    r_fail = evaluate_github_star_nudge(
        hub_dr, store_dr, session_id="d3", now_ts=base_ts, allow_in_pytest=True, home_dir=fake_home
    )
    assert r_fail["show"] is False
    assert r_fail["reason"] == "insufficient_value_signal"

    # Succeeded dream run satisfies value signal.
    run_ok = store_dr.start_dream_run(run_key="2026-12-18", trigger="scheduled", runner_kind="claude")
    store_dr.finish_dream_run(run_ok["id"], status="succeeded", summary="consolidated")
    r_dream_ok = evaluate_github_star_nudge(
        hub_dr, store_dr, session_id="d3", now_ts=base_ts, allow_in_pytest=True, home_dir=fake_home
    )
    assert r_dream_ok["show"] is True
    assert r_dream_ok["signals"]["has_consolidation_run"] is True


def test_star_dismiss_and_later_cooldown_max2_snooze_lifecycle(tmp_path: Path) -> None:
    fake_home = tmp_path / "home_life"
    fake_home.mkdir()
    t0 = 1_800_000_000

    def _make_eligible_hub(name: str) -> tuple[Path, HubStore]:
        hub = tmp_path / name
        store = HubStore(hub)
        _write_onboarding(hub, completed=True)
        for idx in range(5):
            _seed_memory(store, idx)
        for sid in ("s1", "s2", "s3"):
            evaluate_github_star_nudge(
                hub, store, session_id=sid, now_ts=t0, allow_in_pytest=True, home_dir=fake_home
            )
        return hub, store

    # 1. `star` permanently silences
    hub_star, store_star = _make_eligible_hub("hub_star")
    assert evaluate_github_star_nudge(
        hub_star, store_star, session_id="s3", now_ts=t0, allow_in_pytest=True, home_dir=fake_home
    )["show"] is True
    act_star = apply_github_star_action(hub_star, "star", now_ts=t0 + 10)
    assert act_star["show"] is False
    assert act_star["state"]["status"] == "starred"
    assert act_star["state"]["starred_at"] == t0 + 10
    r_star_later = evaluate_github_star_nudge(
        hub_star, store_star, session_id="s4", now_ts=t0 + 60 * 86400, allow_in_pytest=True, home_dir=fake_home
    )
    assert r_star_later["show"] is False
    assert r_star_later["reason"] == "starred"

    # 2. `dismiss` permanently silences
    hub_dis, store_dis = _make_eligible_hub("hub_dismiss")
    act_dis = apply_github_star_action(hub_dis, "dismiss", now_ts=t0 + 10)
    assert act_dis["state"]["status"] == "dismissed"
    assert act_dis["state"]["dismissed_at"] == t0 + 10
    r_dis_later = evaluate_github_star_nudge(
        hub_dis, store_dis, session_id="s4", now_ts=t0 + 60 * 86400, allow_in_pytest=True, home_dir=fake_home
    )
    assert r_dis_later["show"] is False
    assert r_dis_later["reason"] == "dismissed"

    # 3. `later` enforces 14-day cooldown and permanently silences on 2nd snooze (snooze_count >= 2)
    hub_lat, store_lat = _make_eligible_hub("hub_later")
    act_lat1 = apply_github_star_action(hub_lat, "later", now_ts=t0 + 100)
    assert act_lat1["state"]["status"] == "snoozed"
    assert act_lat1["state"]["snooze_count"] == 1
    assert act_lat1["state"]["snoozed_until"] == t0 + 100 + SNOOZE_COOLDOWN_SECONDS

    # Still within 14-day cooldown -> suppressed
    r_during = evaluate_github_star_nudge(
        hub_lat,
        store_lat,
        session_id="s4",
        now_ts=t0 + 100 + SNOOZE_COOLDOWN_SECONDS - 5,
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert r_during["show"] is False
    assert r_during["reason"] == "snoozed"

    # After 14-day cooldown expires -> eligible again
    t_after_14d = t0 + 100 + SNOOZE_COOLDOWN_SECONDS + 1
    r_expired = evaluate_github_star_nudge(
        hub_lat,
        store_lat,
        session_id="s5",
        now_ts=t_after_14d,
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert r_expired["show"] is True
    assert r_expired["reason"] == "eligible"
    assert r_expired["state"]["snooze_count"] == 1

    # 2nd `later` hits max-2 snooze limit -> permanently silenced
    act_lat2 = apply_github_star_action(hub_lat, "later", now_ts=t_after_14d + 10)
    assert act_lat2["state"]["snooze_count"] == 2
    assert act_lat2["state"]["status"] == "dismissed"
    assert act_lat2["reason"] == "max_snoozes_reached"

    # Even 30 days later, never shows again
    r_forever = evaluate_github_star_nudge(
        hub_lat,
        store_lat,
        session_id="s6",
        now_ts=t_after_14d + 30 * 86400,
        allow_in_pytest=True,
        home_dir=fake_home,
    )
    assert r_forever["show"] is False
    assert r_forever["reason"] == "dismissed"


def test_api_zero_outbound_network_and_localhost_security_middleware(tmp_path: Path, monkeypatch) -> None:
    hub_dir = tmp_path / "net_hub"
    fake_home = tmp_path / "net_home"
    fake_home.mkdir()
    store = HubStore(hub_dir)
    _write_onboarding(hub_dir, completed=True)
    for idx in range(5):
        _seed_memory(store, idx)

    def _forbid_network(*args, **kwargs):
        raise AssertionError("REC-286 must NEVER initiate any outbound network call")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)

    client = TestClient(
        create_workbench_app(hub_dir, allow_ui_nudges_in_test=True, ui_nudges_home_dir=fake_home)
    )

    # Loopback works; cross-origin / Origin: null / extension origins are blocked by LocalhostSecurityMiddleware
    for bad_origin in ("null", "https://evil.example", "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"):
        assert client.get("/api/v1/ui/nudges/github-star", headers={"Origin": bad_origin}).status_code == 403
        assert (
            client.post(
                "/api/v1/ui/nudges/github-star",
                json={"action": "star"},
                headers={"Origin": bad_origin},
            ).status_code
            == 403
        )

    loop_hdr = {"Origin": "http://127.0.0.1:8765"}
    for sid in ("n1", "n2", "n3"):
        r = client.get("/api/v1/ui/nudges/github-star", params={"session_id": sid}, headers=loop_hdr)
        assert r.status_code == 200
    assert r.json()["show"] is True

    # Invalid action fails validation cleanly
    r_bad = client.post("/api/v1/ui/nudges/github-star", json={"action": "nope"}, headers=loop_hdr)
    assert r_bad.status_code == 422

    # Valid POST star succeeds with zero network
    r_post = client.post("/api/v1/ui/nudges/github-star", json={"action": "star"}, headers=loop_hdr)
    assert r_post.status_code == 200
    assert r_post.json()["state"]["status"] == "starred"
    assert client.get("/api/v1/ui/nudges/github-star", params={"session_id": "n4"}, headers=loop_hdr).json()["show"] is False


def test_static_assets_css_themes_and_macos_webview_external_link_guards() -> None:
    assert "star_nudge.js" in _WORKBENCH_JS_MODULES

    js_path = _ASSETS_DIR / "star_nudge.js"
    assert js_path.is_file()
    js_src = js_path.read_text(encoding="utf-8")
    node_bin = shutil.which("node")
    if node_bin:
        subprocess.run([node_bin, "--check", str(js_path)], check=True, timeout=10.0)
    inline_re = re.compile(r"\bon(?:click|change|input|keydown)\s*=", re.IGNORECASE)
    assert not inline_re.search(js_src), "star_nudge.js must not use inline DOM event handlers"
    assert "喜欢 Raw Memory 吗？" in js_src
    assert "Raw Memory 是开源项目，如果它今天帮到了你，GitHub 星标会帮助更多开发者找到它" in js_src
    assert "在 GitHub 上点击 Star" in js_src
    assert "稍后" in js_src
    assert GITHUB_REPO_URL in js_src

    css_src = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")
    assert css_src.count("{") == css_src.count("}")
    banner = "/* === REC-286 GitHub Star Floating Nudge === */"
    assert banner in css_src
    nudge_css = css_src.split(banner, 1)[1]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", nudge_css), "Star nudge CSS must use semantic M3 tokens (zero hex)"
    assert ".star-nudge" in nudge_css
    assert ':root[data-theme="dark"] .star-nudge' in nudge_css
    assert ':root:not([data-theme="light"]) .star-nudge' in nudge_css
    assert "body.has-star-nudge:not(.has-ob-open) .toast" in nudge_css

    # Verify macOS native WKWebView opens external links in system browser (both normal & target=_blank & nativeAction)
    swift_src = (
        _REPO_ROOT / "native" / "RawMemoryApp" / "Sources" / "RawMemoryApp" / "WorkbenchWebView.swift"
    ).read_text(encoding="utf-8")
    assert "navigationAction.targetFrame == nil" in swift_src
    assert "NSWorkspace.shared.open(" in swift_src
    assert "createWebViewWith" in swift_src
    assert 'case "openExternalUrl":' in swift_src


def test_jsdom_star_nudge_rendering_collision_guards_and_actions(tmp_path: Path) -> None:
    script = r"""
const fs = require("fs");
const { JSDOM } = require("jsdom");

const payload = JSON.parse(fs.readFileSync(process.argv[1], "utf8"));

async function bootWorkbench(nudgePayload, opts = {}) {
  const fetchCalls = [];
  const openedUrls = [];
  const nativeCalls = [];
  const dom = new JSDOM(payload.html, {
    url: "http://127.0.0.1:8765/",
    runScripts: "dangerously",
    pretendToBeVisual: true,
    beforeParse(win) {
      win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
      win.open = (url, target, features) => {
        openedUrls.push({ url, target, features });
        return null;
      };
      if (opts.nativeBridge) {
        win.webkit = {
          messageHandlers: {
            nativeAction: {
              postMessage(msg) {
                nativeCalls.push(msg);
                setTimeout(() => {
                  if (win.__onNativeActionResult) {
                    win.__onNativeActionResult({ requestId: msg.requestId, ok: true, url: msg.url });
                  }
                }, 0);
              },
            },
          },
        };
      }
      win.fetch = async (url, init = {}) => {
        const u = String(url);
        const method = String((init && init.method) || "GET").toUpperCase();
        const body = init && init.body ? JSON.parse(init.body) : null;
        fetchCalls.push({ url: u, method, body });
        if (u.startsWith("/api/v1/ui/nudges/github-star")) {
          if (method === "POST") {
            return {
              ok: true,
              status: 200,
              json: async () => ({
                ok: true,
                action: body.action,
                show: false,
                reason: body.action === "star" ? "starred" : body.action,
                repo_url: "https://github.com/rawmemory/raw-memory",
                state: { status: body.action === "star" ? "starred" : "dismissed" },
              }),
            };
          }
          return { ok: true, status: 200, json: async () => nudgePayload };
        }
        if (u.startsWith("/api/v1/onboarding/state")) {
          return {
            ok: true,
            status: 200,
            json: async () => ({ ok: true, completed: true, dismissed: false, should_auto_show: false, summary: {} }),
          };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true, items: [], channels: [], builtin_modules: [], projects: [], clients: [] }),
        };
      };
    },
  });
  await new Promise((r) => setTimeout(r, 40));
  return { dom, win: dom.window, fetchCalls, openedUrls, nativeCalls };
}

(async () => {
  // 1. show: false -> card NOT rendered
  const s1 = await bootWorkbench({
    ok: true,
    show: false,
    reason: "insufficient_value_signal",
    repo_url: "https://github.com/rawmemory/raw-memory",
    state: { status: "eligible" },
  });
  await s1.win.__rmStarNudge.checkNow();
  const hiddenWhenIneligible = !s1.win.document.getElementById("starNudgeCard")
    && !s1.win.document.body.classList.contains("has-star-nudge");
  s1.dom.window.close();

  // 2. show: true + collision guards (onboarding, modal, error prompt) + Star action
  const s2 = await bootWorkbench({
    ok: true,
    show: true,
    reason: "eligible",
    repo_url: "https://github.com/rawmemory/raw-memory",
    state: { status: "eligible" },
  });
  await s2.win.__rmStarNudge.checkNow();
  const doc2 = s2.win.document;
  const card2 = doc2.getElementById("starNudgeCard");
  const visibleInitially = Boolean(card2 && !card2.classList.contains("hidden") && doc2.body.classList.contains("has-star-nudge"));
  const titleText = card2 ? card2.querySelector(".star-nudge-title").textContent.trim() : "";
  const descText = card2 ? card2.querySelector(".star-nudge-desc").textContent.trim() : "";
  const closeAria = card2 ? card2.querySelector(".star-nudge-close").getAttribute("aria-label") : "";

  // Open feedback modal -> card MUST hide
  const fbModal = doc2.getElementById("feedbackModal");
  fbModal.classList.remove("hidden");
  s2.win.__rmStarNudge.syncVisibility();
  const hiddenOnFeedbackModal = card2.classList.contains("hidden") && !doc2.body.classList.contains("has-star-nudge");
  fbModal.classList.add("hidden");

  // Open onboarding overlay -> card MUST hide
  const ob = doc2.getElementById("onboardingOverlay");
  ob.classList.remove("hidden");
  s2.win.__rmStarNudge.syncVisibility();
  const hiddenOnOnboarding = card2.classList.contains("hidden");
  ob.classList.add("hidden");

  // Native <dialog open> -> card MUST hide
  const nativeDlg = doc2.createElement("dialog");
  nativeDlg.setAttribute("open", "");
  doc2.body.appendChild(nativeDlg);
  s2.win.__rmStarNudge.syncVisibility();
  const hiddenOnNativeDialog = card2.classList.contains("hidden");
  nativeDlg.remove();

  // Blocking silent error prompt -> card MUST hide
  const errEl = doc2.createElement("div");
  errEl.id = "rmSilentErrorPrompt";
  errEl.className = "rm-bug-prompt";
  doc2.body.appendChild(errEl);
  s2.win.__rmStarNudge.syncVisibility();
  const hiddenOnError = card2.classList.contains("hidden");
  errEl.remove();

  // After overlays close -> card returns
  s2.win.__rmStarNudge.syncVisibility();
  const restoredAfterClear = !card2.classList.contains("hidden") && doc2.body.classList.contains("has-star-nudge");

  // Click Star button
  card2.querySelector('[data-star-nudge-action="star"]').click();
  await new Promise((r) => setTimeout(r, 30));
  const starPost = s2.fetchCalls.find((c) => c.url.includes("/api/v1/ui/nudges/github-star") && c.method === "POST");
  const removedAfterStar = !doc2.getElementById("starNudgeCard") && !doc2.body.classList.contains("has-star-nudge");
  const toastEl = doc2.getElementById("toast");
  const toastShown = Boolean(toastEl && toastEl.classList.contains("show") && toastEl.textContent.includes("感谢"));
  const openedStarUrl = s2.openedUrls[0] || null;
  s2.dom.window.close();

  // 3. Click Later -> posts action: "later", removes card, zero window.open
  const s3 = await bootWorkbench({
    ok: true,
    show: true,
    reason: "eligible",
    repo_url: "https://github.com/rawmemory/raw-memory",
    state: { status: "eligible" },
  });
  await s3.win.__rmStarNudge.checkNow();
  s3.win.document.querySelector('[data-star-nudge-action="later"]').click();
  await new Promise((r) => setTimeout(r, 30));
  const laterPost = s3.fetchCalls.find((c) => c.url.includes("/api/v1/ui/nudges/github-star") && c.method === "POST");
  const laterRemoved = !s3.win.document.getElementById("starNudgeCard") && s3.openedUrls.length === 0;
  s3.dom.window.close();

  // 4. Click Close × -> posts action: "dismiss", removes card, zero window.open
  const s4 = await bootWorkbench({
    ok: true,
    show: true,
    reason: "eligible",
    repo_url: "https://github.com/rawmemory/raw-memory",
    state: { status: "eligible" },
  });
  await s4.win.__rmStarNudge.checkNow();
  s4.win.document.querySelector('[data-star-nudge-action="dismiss"]').click();
  await new Promise((r) => setTimeout(r, 30));
  const dismissPost = s4.fetchCalls.find((c) => c.url.includes("/api/v1/ui/nudges/github-star") && c.method === "POST");
  const dismissRemoved = !s4.win.document.getElementById("starNudgeCard") && s4.openedUrls.length === 0;
  s4.dom.window.close();

  // 5. Native macOS bridge -> calls openExternalUrl via WKScriptMessageHandler
  const s5 = await bootWorkbench(
    {
      ok: true,
      show: true,
      reason: "eligible",
      repo_url: "https://github.com/rawmemory/raw-memory",
      state: { status: "eligible" },
    },
    { nativeBridge: true }
  );
  await s5.win.__rmStarNudge.checkNow();
  s5.win.document.querySelector('[data-star-nudge-action="star"]').click();
  await new Promise((r) => setTimeout(r, 30));
  const nativeOpenCall = s5.nativeCalls.find((m) => m.action === "openExternalUrl") || null;
  s5.dom.window.close();

  console.log(JSON.stringify({
    hiddenWhenIneligible,
    visibleInitially,
    titleText,
    descText,
    closeAria,
    hiddenOnFeedbackModal,
    hiddenOnOnboarding,
    hiddenOnNativeDialog,
    hiddenOnError,
    restoredAfterClear,
    starAction: starPost ? starPost.body.action : null,
    removedAfterStar,
    toastShown,
    openedStarUrl,
    laterAction: laterPost ? laterPost.body.action : null,
    laterRemoved,
    dismissAction: dismissPost ? dismissPost.body.action : null,
    dismissRemoved,
    nativeOpenUrl: nativeOpenCall ? nativeOpenCall.url : null,
  }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = _run_jsdom_script(tmp_path, "rec286_star_nudge", script)
    assert res["hiddenWhenIneligible"] is True
    assert res["visibleInitially"] is True
    assert res["titleText"] == "喜欢 Raw Memory 吗？"
    assert res["descText"] == "Raw Memory 是开源项目，如果它今天帮到了你，GitHub 星标会帮助更多开发者找到它"
    assert res["closeAria"] == "关闭"
    assert res["hiddenOnFeedbackModal"] is True
    assert res["hiddenOnOnboarding"] is True
    assert res["hiddenOnNativeDialog"] is True
    assert res["hiddenOnError"] is True
    assert res["restoredAfterClear"] is True
    assert res["starAction"] == "star"
    assert res["removedAfterStar"] is True
    assert res["toastShown"] is True
    assert res["openedStarUrl"] == {
        "url": GITHUB_REPO_URL,
        "target": "_blank",
        "features": "noopener,noreferrer",
    }
    assert res["laterAction"] == "later"
    assert res["laterRemoved"] is True
    assert res["dismissAction"] == "dismiss"
    assert res["dismissRemoved"] is True
    assert res["nativeOpenUrl"] == GITHUB_REPO_URL
