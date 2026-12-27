"""Round 2 Audit Regression Guards: Native Standalone App, Runbook & Build/Packaging Scripts.

Covers all Round 2 Lane 2 fixes:
  - P1-12: Standalone mode never bootouts/deletes existing core LaunchAgents or enables Launch-at-Login.
  - P1-13: `docs/runbooks/live-fts-vacuum-recovery.md` uses canonical single-row FTS rebuild,
           `_resolve_full_body`, skips `tool_trace`, probes `/api/v2/health`, and cites `logs/ai_diagnostics.jsonl`.
  - P1-14: `scripts/build_deliverables.py` forces `SIGN_IDENTITY="-"` and enforces L8 `codesign -dvv` check.
  - P2-1:  `StandaloneSetup.canStartWorkbench(port:)` guards loopback + wildcard on IPv4 + IPv6,
           and `EngineManager` rejects TOCTOU external-service hijacking in standalone mode.
  - P2-2:  Standalone `allowCollection == false` shows neutral/idle "仅按需使用" status instead of amber "采集器恢复中".
  - P2-4:  `Makefile` unloads loaded `app.rawmemory.{workbench,collectors}` LaunchAgents before `find_orphans()`
           and wires `scripts/check_wheel_runtime_imports.py` into `import-gate` / `check-all`.
  - P2-5:  `native/RawMemoryApp/scripts/bundle_runtime.py` detects nested binaries by 4-byte Mach-O magic.
  - P3:    `StandaloneSetup` SIGKILL escalation + shutdown cancellation, `build_app.sh` trap cleanup,
           `EngineManager.collectionEnabled` lock synchronization, `check_wheel_runtime_imports.py`
           generic worktree discovery, and canonical repo links in `packages/vault/README.md` & PR template.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

REPO_ROOT = Path(__file__).resolve().parent.parent
SWIFT_DIR = REPO_ROOT / "native" / "RawMemoryApp" / "Sources" / "RawMemoryApp"
SCRIPTS_DIR = REPO_ROOT / "scripts"
NATIVE_SCRIPTS_DIR = REPO_ROOT / "native" / "RawMemoryApp" / "scripts"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _extract_swift_func_body(src: str, func_sig: str) -> str:
    idx = src.find(func_sig)
    assert idx != -1, f"Missing Swift signature: {func_sig!r}"
    brace_start = src.find("{", idx)
    assert brace_start != -1, f"Missing opening brace for {func_sig!r}"
    depth = 0
    for pos in range(brace_start, len(src)):
        ch = src[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[idx : pos + 1]
    raise AssertionError(f"Unclosed Swift block for {func_sig!r}")


def _extract_makefile_target(makefile_text: str, target_name: str) -> str:
    lines = makefile_text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.startswith(f"{target_name}:"):
            start = i
            break
    assert start is not None, f"Missing Makefile target: {target_name}"
    collected = [lines[start]]
    for line in lines[start + 1 :]:
        if line.startswith("\t") or line.strip() == "":
            collected.append(line)
        else:
            break
    return "\n".join(collected)


# ---------------------------------------------------------------------------
# P1-12: Standalone Launch-at-Login & LaunchAgent Isolation
# ---------------------------------------------------------------------------


def test_p1_12_standalone_never_bootouts_launch_agents_or_enables_launch_at_login() -> None:
    engine_swift = (SWIFT_DIR / "EngineManager.swift").read_text(encoding="utf-8")
    state_swift = (SWIFT_DIR / "AppState.swift").read_text(encoding="utf-8")
    menubar_swift = (SWIFT_DIR / "MenuBarView.swift").read_text(encoding="utf-8")
    webview_swift = (SWIFT_DIR / "WorkbenchWebView.swift").read_text(encoding="utf-8")

    # 1. EngineManager.disableConflictingBackgroundLaunchAgents & plist probe MUST short-circuit in standalone
    disable_fn = _extract_swift_func_body(
        engine_swift, "func disableConflictingBackgroundLaunchAgents() async"
    )
    assert "guard !Self.isStandalone else { return }" in disable_fn
    assert disable_fn.index("guard !Self.isStandalone else { return }") < disable_fn.index(
        "bootoutLaunchAgent"
    )

    has_plists_fn = _extract_swift_func_body(
        engine_swift, "func hasConflictingBackgroundLaunchAgentPlists() -> Bool"
    )
    assert "guard !Self.isStandalone else { return false }" in has_plists_fn

    # 2. AppState.refreshLoginState, launchAtLoginStatusString, toggleLaunchAtLogin & nativeStatusPayload
    refresh_fn = _extract_swift_func_body(state_swift, "func refreshLoginState()")
    assert "guard !EngineManager.isStandalone else" in refresh_fn
    assert refresh_fn.index("guard !EngineManager.isStandalone else") < refresh_fn.index(
        "SMAppService.mainApp"
    )

    status_str_fn = _extract_swift_func_body(state_swift, "func launchAtLoginStatusString() -> String")
    assert 'guard !EngineManager.isStandalone else { return "unsupported" }' in status_str_fn

    toggle_fn = _extract_swift_func_body(state_swift, "func toggleLaunchAtLogin(_ enabled: Bool)")
    assert "guard !EngineManager.isStandalone else" in toggle_fn
    assert toggle_fn.index("guard !EngineManager.isStandalone else") < toggle_fn.index(
        "SMAppService.mainApp"
    )

    payload_fn = _extract_swift_func_body(state_swift, "func nativeStatusPayload() -> [String: Any]")
    assert '"canManageLaunchAtLogin": !EngineManager.isStandalone' in payload_fn
    assert '"canManageLaunchAtLogin": true' not in payload_fn

    # 3. MenuBarView hides Launch-at-Login toggle in standalone mode
    toggle_idx = menubar_swift.index('Toggle("登录时自动启动"')
    preceding = menubar_swift[max(0, toggle_idx - 120) : toggle_idx]
    assert "if !EngineManager.isStandalone" in preceding

    # 4. WorkbenchWebView bridge refuses setLaunchAtLogin in standalone mode
    case_idx = webview_swift.index('case "setLaunchAtLogin":')
    case_block = webview_swift[case_idx : case_idx + 600]
    assert "if EngineManager.isStandalone" in case_block
    assert '"unsupported_in_standalone"' in case_block


# ---------------------------------------------------------------------------
# P1-13: Runbook `docs/runbooks/live-fts-vacuum-recovery.md` Live Execution
# ---------------------------------------------------------------------------


def test_p1_13_live_fts_vacuum_runbook_executes_cleanly_and_passes_self_check(tmp_path: Path) -> None:
    runbook_path = REPO_ROOT / "docs" / "runbooks" / "live-fts-vacuum-recovery.md"
    text = runbook_path.read_text(encoding="utf-8")

    # Health probe & diagnostic log path fixes
    assert "http://127.0.0.1:8765/api/v2/health" in text
    assert 'http://127.0.0.1:8765/api/health"' not in text
    assert "~/.local/share/context-hub-v2/logs/ai_diagnostics.jsonl" in text
    assert "~/.local/share/context-hub-v2/ai_diagnostics.jsonl" not in text

    # Extract exact Step 4A Python block from the runbook
    py_match = re.search(r'<<\'PY\'\n(.*?)\nPY', text, re.DOTALL)
    assert py_match is not None, "Could not locate Step 4A Python heredoc in runbook"
    step4a_py = py_match.group(1)

    assert "store._build_canonical_raw_fts_rows(raw_id, full_body, header=header)" in step4a_py
    assert "store._resolve_full_body(row)" in step4a_py
    assert "tool_trace" in step4a_py
    assert "chunk_text(" not in step4a_py
    assert "blobs.get_text(" not in step4a_py

    # Build a live HubStore with:
    #  1) Long shareable event (>6000 chars -> L0.5 blob tiered; old multi-chunk loop would fail dup_raw_ids == 0!)
    #  2) Blob-tiered event whose blob file is missing on disk (tests graceful _resolve_full_body fallback)
    #  3) Mechanical tool row tagged curation_tier='tool_trace' (must NOT be re-indexed)
    #  4) local_only event with leaked raw_chunks_fts & duplicate raw_fts
    hub_dir = tmp_path / "runbook_hub"
    store = HubStore(hub_dir)
    ts = now_ms()
    long_text = (
        "RunbookCanonicalHeadToken "
        + ("alpha beta gamma delta " * 300)
        + " RunbookCanonicalTailToken"
    )
    missing_blob_text = "MissingBlobInlineFallbackToken " + ("epsilon zeta " * 400)
    try:
        ev_long = store.ingest_event(
            RawEventIn(
                source="notes.local",
                kind="note",
                t_start=ts - 4000,
                actor="self",
                project="proj_runbook",
                content={"title": "Long Note", "text": long_text},
                provenance=Provenance(connector="test", source_id="rb-long-1"),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        ev_missing_blob = store.ingest_event(
            RawEventIn(
                source="notes.local",
                kind="note",
                t_start=ts - 3000,
                actor="self",
                project="proj_runbook",
                content={"title": "Missing Blob Note", "text": missing_blob_text},
                provenance=Provenance(connector="test", source_id="rb-missing-blob-1"),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        ev_tool = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="turn",
                t_start=ts - 2000,
                actor="assistant",
                project="proj_runbook",
                content={"title": "Tool trace", "text": "[tool_call: grep] ToolTracePrunedSentinel"},
                context={"curation_tier": "tool_trace"},
                provenance=Provenance(connector="test", source_id="rb-tool-1"),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        ev_local = store.ingest_event(
            RawEventIn(
                source="browser",
                kind="page",
                t_start=ts - 1000,
                actor="self",
                project="proj_runbook",
                content={"title": "Private Page", "text": "PrivateRunbookSecretToken " + ("priv " * 400)},
                provenance=Provenance(connector="test", source_id="rb-local-1"),
                privacy=Privacy(tier="local_only"),
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        # Delete the blob file for ev_missing_blob and inject duplicate/leaked/untracked FTS corruption
        with store._tx(True) as conn:
            row_mb = conn.execute(
                "SELECT body_blob_sha256 FROM raw_events WHERE id=?", (ev_missing_blob,)
            ).fetchone()
            assert row_mb is not None and row_mb["body_blob_sha256"], "Expected blob-tiered row"
            blob_sha = str(row_mb["body_blob_sha256"])
            for candidate in (hub_dir / "blobs").rglob(f"*{blob_sha}*"):
                if candidate.is_file():
                    candidate.unlink()
            assert not store.blobs.has_blob(blob_sha)

            # Force curation_tier='tool_trace' explicitly + inject bloated FTS rows
            conn.execute("UPDATE raw_events SET curation_tier='tool_trace' WHERE id=?", (ev_tool,))
            conn.execute("INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)", (ev_tool, "tooltraceprunedsentinel"))
            conn.execute("INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)", (ev_long, "dup row 1"))
            conn.execute("INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)", (ev_long, "dup row 2"))
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=?", (ev_long,))
            if store._has_raw_chunks_fts(conn):
                conn.execute(
                    "INSERT INTO raw_chunks_fts(raw_id, chunk_offset, chunk_len, tokens) VALUES (?, ?, ?, ?)",
                    (ev_local, "0", "10", "leaked private chunk"),
                )
    finally:
        store.close()

    # Execute exact Step 4A script extracted directly from the runbook!
    res = subprocess.run(
        [sys.executable, "-c", step4a_py, str(hub_dir)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    summary = json.loads(res.stdout)
    assert summary["ok"] is True
    assert summary["before_active_raw"] == 4
    assert summary["skipped_tool_trace"] == 1
    assert summary["reindexed_active_raw"] == 3
    assert summary["after_raw_fts"] == 3
    assert summary["after_tracked_raw_fts"] == 3

    # Extract and execute the exact Section 5 verification SELECT query from the runbook!
    sec5_start = text.index("## 5. Post-Repair Verification Queries")
    sec5_text = text[sec5_start:]
    sql_match = re.search(r"SELECT\n(.*?);", sec5_text, re.DOTALL)
    assert sql_match is not None, "Could not locate Section 5 SELECT query in runbook"
    verify_sql = "SELECT\n" + sql_match.group(1)

    conn = sqlite3.connect(f"file:{hub_dir / 'hub.sqlite3'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        gate = dict(conn.execute(verify_sql).fetchone())
        assert gate["active_raw_events"] == 4
        assert gate["deleted_raw_events"] == 0
        assert gate["raw_fts_rows"] == 3
        assert gate["dup_raw_ids"] == 0
        assert gate["orphan_raw_fts_rows"] == 0
        assert gate["untracked_active_events"] == 0
        assert gate["local_only_chunk_leaks"] == 0

        # Confirm tool_trace row is absent from raw_fts & raw_chunks_fts
        assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (ev_tool,)).fetchone()[0] == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (ev_tool,)).fetchone()[0] == 0
        )
        # Confirm long note & missing-blob fallback are searchable in raw_fts
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM raw_fts WHERE raw_fts MATCH 'runbookcanonicaltailtoken'"
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM raw_fts WHERE raw_fts MATCH 'missingblobinlinefallbacktoken'"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# P1-14: `scripts/build_deliverables.py` L8 Clean Ad-Hoc Signing Enforcement
# ---------------------------------------------------------------------------


def test_p1_14_build_deliverables_forces_adhoc_signing_and_rejects_personal_team_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bd = _load_module("build_deliverables_r2_test", SCRIPTS_DIR / "build_deliverables.py")
    out_root = tmp_path / "dist" / "deliverables"
    monkeypatch.setattr(bd, "OUT_ROOT", out_root)
    monkeypatch.setattr(bd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(bd.platform, "machine", lambda: "arm64")
    monkeypatch.setenv("SIGN_IDENTITY", "Apple Development: personal@example.com (TEAM999999)")
    monkeypatch.setenv("CODESIGN_IDENTITY", "TEAM999999")
    monkeypatch.delenv("RAW_MEMORY_DMG_VERSION", raising=False)

    captured_env: dict[str, str] = {}

    def fake_run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
        assert env is not None, "build_macos_desktop_app must pass explicit scrubbed env"
        captured_env.update(env)
        app_out = out_root / "macos-app"
        (app_out / "Raw Memory.app").mkdir(parents=True, exist_ok=True)
        dmg = app_out / f"RawMemory-v{bd.RELEASE_VERSION}-darwin-arm64.dmg"
        dmg.write_bytes(b"synthetic-dmg")

    monkeypatch.setattr(bd, "_run", fake_run)

    # 1. Clean ad-hoc codesign output passes and SIGN_IDENTITY is forced to "-"
    clean_codesign_stderr = (
        "Executable=/tmp/Raw Memory.app/Contents/MacOS/RawMemoryApp\n"
        "Signature=adhoc\n"
        "TeamIdentifier=not set\n"
    )
    monkeypatch.setattr(
        bd.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=clean_codesign_stderr),
    )
    artifacts = bd.build_macos_desktop_app()
    assert captured_env["SIGN_IDENTITY"] == "-"
    assert "CODESIGN_IDENTITY" not in captured_env
    assert len(artifacts) == 1 and artifacts[0]["kind"] == "macos_desktop_dmg"

    # 2. Personal TeamID or Authority or non-adhoc Signature MUST fail closed
    app_bundle = out_root / "macos-app" / "Raw Memory.app"
    for bad_stderr in (
        "Signature=adhoc\nTeamIdentifier=ABCDE12345\n",
        "Authority=Apple Development: dev@example.com (ABCDE12345)\nTeamIdentifier=ABCDE12345\n",
        "Authority=Apple Development: dev@example.com\nSignature=adhoc\nTeamIdentifier=not set\n",
        "TeamIdentifier=not set\n",
    ):
        monkeypatch.setattr(
            bd.subprocess,
            "run",
            lambda *a, _err=bad_stderr, **kw: SimpleNamespace(returncode=0, stdout="", stderr=_err),
        )
        with pytest.raises(RuntimeError, match="L8 clean ad-hoc signing"):
            bd._verify_clean_adhoc_signature(app_bundle)


# ---------------------------------------------------------------------------
# P2-1: `StandaloneSetup.canStartWorkbench(port:)` & TOCTOU Conflict Guard
# ---------------------------------------------------------------------------


def test_p2_1_standalone_port_probe_no_reuseaddr_ipv6_and_toctou_guard() -> None:
    setup_swift = (SWIFT_DIR / "StandaloneSetup.swift").read_text(encoding="utf-8")
    engine_swift = (SWIFT_DIR / "EngineManager.swift").read_text(encoding="utf-8")
    state_swift = (SWIFT_DIR / "AppState.swift").read_text(encoding="utf-8")
    vault_swift = (SWIFT_DIR / "VaultApprovalManager.swift").read_text(encoding="utf-8")

    # 1. Probe both families without reuse first. A TIME_WAIT fallback must also
    # reserve the wildcard address, never just loopback with SO_REUSEADDR.
    fallback = _extract_swift_func_body(setup_swift, "private static func canReserveAfterClose")
    assert setup_swift.count("SOL_SOCKET, SO_REUSEADDR") == 1
    assert "SOL_SOCKET, SO_REUSEADDR" in fallback
    assert "SO_REUSEPORT" not in setup_swift
    assert "bindStatus(localFD, &loopback)" in fallback and "bindStatus(anyFD, &wildcard)" in fallback
    assert "listen(" not in setup_swift and "connect(" not in setup_swift
    v4_fn = _extract_swift_func_body(setup_swift, "private static func canBindIPv4Loopback(port: UInt16)")
    assert "AF_INET" in v4_fn and 'inet_addr("127.0.0.1")' in v4_fn
    assert "SO_REUSEADDR" not in v4_fn
    assert "EADDRINUSE" in v4_fn and "INADDR_ANY" in v4_fn and "canReserveAfterClose(" in v4_fn

    v6_fn = _extract_swift_func_body(setup_swift, "private static func canBindIPv6Loopback(port: UInt16)")
    assert "AF_INET6" in v6_fn and "in6addr_loopback" in v6_fn and "IPV6_V6ONLY" in v6_fn
    assert "SO_REUSEADDR" not in v6_fn
    assert "EADDRINUSE" in v6_fn and "in6addr_any" in v6_fn and "canReserveAfterClose(" in v6_fn

    can_start_fn = _extract_swift_func_body(setup_swift, "static func canStartWorkbench(port: Int) -> Bool")
    assert "canBindIPv4Loopback(port: portNumber)" in can_start_fn
    assert "canBindIPv6Loopback(port: portNumber)" in can_start_fn

    # 2. EngineManager guards standalone against TOCTOU external service attach & HTTP leakage
    assert "var canContactWorkbench: Bool" in engine_swift
    ensure_fn = _extract_swift_func_body(engine_swift, "func ensureRunning(preferAppOwned: Bool = true)")
    assert "if Self.isStandalone" in ensure_fn
    assert "guard StandaloneSetup.canStartWorkbench(port: port) else" in ensure_fn
    assert 'setHostMode("conflict")' in ensure_fn

    health_fn = _extract_swift_func_body(engine_swift, "func fetchHealth() async -> EngineHealth")
    assert "if Self.isStandalone" in health_fn
    assert "ownedWorkbenchPid()" in health_fn
    assert "reportedPid == expectedPid" in health_fn
    assert 'hostMode: "conflict"' in health_fn
    assert health_fn.count('self.setHostMode("conflict")') >= 2

    assert "func setEventPrivacy(" not in engine_swift
    assert "api/channels/source/event/privacy" not in engine_swift
    for http_sig in (
        "func isConnectorEnabled(_ sourceNamespace: String) async -> Bool",
        "func fetchChannelCounts() async -> ChannelCountsSummary?",
        'func fetchMenuBarPulse(recentLimit: Int = 3, mode: String = "full")',
        "func checkAppUpdate(force: Bool = false) async -> PulseAppUpdate?",
        "func dismissAppUpdate(version: String) async -> PulseAppUpdate?",
        "func startPluginDaemon(pluginId: String) async -> Bool",
        "func stopPluginDaemon(pluginId: String) async -> Bool",
        "func testAgentMCPHandshake() async -> AgentHandshakeResult",
        "func triggerCollectorSync(_ collector: String) async -> Bool",
        "func ingestBatchWithStats(_ events: [[String: Any]], chunkSize: Int = 100)",
    ):
        fn_body = _extract_swift_func_body(engine_swift, http_sig)
        assert "guard canContactWorkbench else" in fn_body, f"Missing canContactWorkbench guard in {http_sig}"

    # 3. VaultApprovalCoordinator & AppState never attach vaultApprovals or focusSensor on standalone conflict
    vault_start_fn = _extract_swift_func_body(vault_swift, "func start()")
    assert "guard engine.canContactWorkbench else" in vault_start_fn

    conflict_fn = _extract_swift_func_body(state_swift, "private func enterStandaloneConflictState()")
    assert "standalonePortBusy = true" in conflict_fn
    assert 'engineHostMode = "conflict"' in conflict_fn
    assert "disconnectStandaloneWorkbench()" in conflict_fn
    disconnect_fn = _extract_swift_func_body(state_swift, "private func disconnectStandaloneWorkbench()")
    assert "vaultApprovals.stop()" in disconnect_fn
    assert "focusSensor?.stop()" in disconnect_fn
    assert "engineOnline = false" in disconnect_fn

    ensure_vault_fn = _extract_swift_func_body(
        state_swift, "func ensureVaultApprovalWatcherRunning(forceWake: Bool = false)"
    )
    assert "if isStandaloneEngineBlocked" in ensure_vault_fn
    assert "vaultApprovals.stop()" in ensure_vault_fn

    bootstrap_fn = _extract_swift_func_body(state_swift, "func bootstrap()")
    assert "if !EngineManager.isStandalone" in bootstrap_fn
    assert "self.enterStandaloneConflictState()" in bootstrap_fn
    assert "self.vaultApprovals.start()" not in bootstrap_fn

    restart_fn = _extract_swift_func_body(state_swift, "func restartEngineNow()")
    assert "self.enterStandaloneConflictState()" in restart_fn
    assert "self.vaultApprovals.start()" not in restart_fn

    sleep_fn = _extract_swift_func_body(
        state_swift, "private func handleSleepChange(screenAsleep: Bool?, systemAsleep: Bool?)"
    )
    assert "if isStandaloneEngineBlocked" in sleep_fn
    assert "self.startVaultApprovalsIfAllowed()" in sleep_fn
    assert "self.vaultApprovals.start()" not in sleep_fn

    refresh_step_fn = _extract_swift_func_body(
        state_swift, "private func performSingleRefreshStep(mode: String) async"
    )
    assert refresh_step_fn.count("self.enterStandaloneConflictState()") >= 2
    assert "self.vaultApprovals.start()" not in refresh_step_fn


# ---------------------------------------------------------------------------
# P2-2: Standalone `allowCollection == false` Neutral/Paused MenuBar Status
# ---------------------------------------------------------------------------


def test_p2_2_standalone_collection_paused_menubar_neutral_status() -> None:
    state_swift = (SWIFT_DIR / "AppState.swift").read_text(encoding="utf-8")
    menubar_swift = (SWIFT_DIR / "MenuBarView.swift").read_text(encoding="utf-8")

    assert "var isStandaloneCollectionPaused: Bool" in state_swift
    assert "EngineManager.isStandalone && !collectionEnabled" in state_swift
    assert "self.isAppOwnedEngine && engine.collectionEnabled && !engine.isCollectorsRunning" in state_swift

    overall_fn = _extract_swift_func_body(menubar_swift, "private var overallStatusColor: Color")
    assert "state.isAppOwnedEngine && state.collectionEnabled && !state.collectorProcessRunning" in overall_fn

    subtitle_fn = _extract_swift_func_body(menubar_swift, "private var headerSubtitle: String")
    assert "if state.isStandaloneCollectionPaused" in subtitle_fn
    assert "仅按需使用" in subtitle_fn

    badge_fn = _extract_swift_func_body(
        menubar_swift, "private var channelSummaryBadge: (text: String, color: Color)"
    )
    assert 'if state.isStandaloneCollectionPaused { return ("仅按需使用", palette.inkSecondary) }' in badge_fn
    assert badge_fn.index("isStandaloneCollectionPaused") < badge_fn.index("采集器恢复中")

    meta_fn = _extract_swift_func_body(
        menubar_swift, "private func channelHealthMeta(for ch: PulseChannelItem)"
    )
    assert "if state.isStandaloneCollectionPaused" in meta_fn
    assert '"仅按需使用"' in meta_fn
    assert meta_fn.index("isStandaloneCollectionPaused") < meta_fn.index("恢复中")

    # Optional permissions warning banner is suppressed when standalone collection is disabled
    assert "!state.isStandaloneCollectionPaused && missingPermissionCount > 0" in menubar_swift


# ---------------------------------------------------------------------------
# P2-4: Makefile `app-install` LaunchAgent Unload & `import-gate` Target
# ---------------------------------------------------------------------------


def test_p2_4_makefile_app_install_unloads_launch_agents_and_wires_import_gate(tmp_path: Path) -> None:
    makefile_text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")

    # 1. import-gate target wired cleanly into .PHONY & check-all
    phony_line = next(ln for ln in makefile_text.splitlines() if ln.startswith(".PHONY:"))
    assert "import-gate" in phony_line.split()
    import_gate_recipe = _extract_makefile_target(makefile_text, "import-gate")
    assert "uv run python scripts/check_wheel_runtime_imports.py" in import_gate_recipe
    check_all_line = next(ln for ln in makefile_text.splitlines() if ln.startswith("check-all:"))
    assert "import-gate" in check_all_line.split()

    # 2. app-install unloads loaded workbench/collectors LaunchAgents BEFORE find_orphans()
    #    and NEVER touches app.rawmemory.dream or removes .plist files!
    app_install = _extract_makefile_target(makefile_text, "app-install")
    assert "for label in app.rawmemory.workbench app.rawmemory.collectors" in app_install
    assert 'launchctl print "gui/$$UID_NUM/$$label"' in app_install
    assert 'launchctl bootout "gui/$$UID_NUM/$$label"' in app_install
    assert "app.rawmemory.dream" not in app_install
    assert "LaunchAgents" not in app_install
    assert app_install.index("killall -KILL RawMemoryApp") < app_install.index("launchctl bootout")
    assert app_install.index("launchctl bootout") < app_install.index("find_orphans")

    # 3. Verify `make -n import-gate` and `make -n app-install` parse cleanly
    for target in ("import-gate", "app-install"):
        dry = subprocess.run(
            ["make", "-n", target],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert dry.returncode == 0, f"make -n {target} failed: {dry.stderr}"

    # 4. Simulate the exact LaunchAgent unload loop against a mock `launchctl` where KeepAlive
    #    jobs stay loaded until `bootout` is invoked.
    tools = tmp_path / "bin"
    tools.mkdir()
    state_dir = tmp_path / "launchd_state"
    state_dir.mkdir()
    (state_dir / "app.rawmemory.workbench").write_text("loaded", encoding="utf-8")
    (state_dir / "app.rawmemory.collectors").write_text("loaded", encoding="utf-8")
    (state_dir / "app.rawmemory.dream").write_text("loaded", encoding="utf-8")
    log_file = tmp_path / "launchctl.log"

    mock_launchctl = tools / "launchctl"
    mock_launchctl.write_text(
        "#!/bin/bash\n"
        "set -eu\n"
        'echo "$*" >> "$MOCK_LOG"\n'
        'cmd="$1"; target="$2"; label="${target##*/}"\n'
        'if [ "$cmd" = "print" ]; then\n'
        '  [ -f "$MOCK_STATE/$label" ]\n'
        'elif [ "$cmd" = "bootout" ]; then\n'
        '  rm -f "$MOCK_STATE/$label"\n'
        "fi\n",
        encoding="utf-8",
    )
    mock_launchctl.chmod(0o755)

    unload_snippet = (
        'UID_NUM="$(id -u)"; '
        "for label in app.rawmemory.workbench app.rawmemory.collectors; do "
        '  if launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; then '
        '    launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true; '
        '    i=0; while [ "$i" -lt 15 ] && launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; do sleep 0.05; i=$((i + 1)); done; '
        "  fi; "
        "done"
    )
    subprocess.run(
        ["bash", "-c", unload_snippet],
        env={
            **os.environ,
            "PATH": f"{tools}:/usr/bin:/bin",
            "MOCK_STATE": str(state_dir),
            "MOCK_LOG": str(log_file),
        },
        check=True,
        timeout=10,
    )
    assert not (state_dir / "app.rawmemory.workbench").exists()
    assert not (state_dir / "app.rawmemory.collectors").exists()
    assert (state_dir / "app.rawmemory.dream").exists(), "Nightly AutoDream LaunchAgent must stay loaded"
    logged = log_file.read_text(encoding="utf-8")
    assert "bootout gui/" in logged and "app.rawmemory.workbench" in logged and "app.rawmemory.collectors" in logged


# ---------------------------------------------------------------------------
# P2-5: `bundle_runtime.py` 4-Byte Mach-O Magic Signing
# ---------------------------------------------------------------------------


def test_p2_5_bundle_runtime_signs_extensionless_macho_by_magic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    br = _load_module("bundle_runtime_r2_test", NATIVE_SCRIPTS_DIR / "bundle_runtime.py")
    runtime = tmp_path / "Raw Memory Preview.app" / "Contents" / "Resources" / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "lib").mkdir(parents=True)

    macho_fixtures = {
        runtime / "bin" / "python3.12": b"\xcf\xfa\xed\xfe\x00\x00",
        runtime / "lib" / "libpython3.12.dylib": b"\xfe\xed\xfa\xcf\x00\x00",
        runtime / "lib" / "ext.so": b"\xca\xfe\xba\xbe\x00\x00",
        runtime / "bin" / "extensionless_helper": b"\xcf\xfa\xed\xfe\x00\x00",
        runtime / "lib" / "fat_le_helper": b"\xbe\xba\xfe\xca\x00\x00",
    }
    for path, content in macho_fixtures.items():
        path.write_bytes(content)

    # Non-Mach-O files (shell wrapper & text file with .so suffix) must NOT be signed
    non_macho_1 = runtime / "bin" / "raw-memory"
    non_macho_1.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    non_macho_2 = runtime / "lib" / "not_a_binary.so"
    non_macho_2.write_text("plain text", encoding="utf-8")
    # Valid relative symlink inside runtime must pass without error
    (runtime / "bin" / "python3").symlink_to("python3.12")

    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(br, "run", lambda *args, **kw: calls.append(args))

    br.sign_nested(runtime)

    signed_paths = [
        Path(cmd[-1])
        for cmd in calls
        if cmd[:4] == ("/usr/bin/codesign", "--force", "--sign", "-")
    ]
    verified_paths = [
        Path(cmd[-1])
        for cmd in calls
        if cmd[:3] == ("/usr/bin/codesign", "--verify", "--strict")
    ]
    assert set(signed_paths) == set(macho_fixtures.keys())
    assert set(verified_paths) == set(macho_fixtures.keys())
    assert non_macho_1 not in signed_paths
    assert non_macho_2 not in signed_paths

    # Outside symlink must still fail closed
    outside = tmp_path / "outside.txt"
    outside.write_text("escape", encoding="utf-8")
    (runtime / "bad_link").symlink_to(outside)
    with pytest.raises(RuntimeError, match="Non-portable symlink"):
        br.sign_nested(runtime)


# ---------------------------------------------------------------------------
# P3 Guards: StandaloneSetup SIGKILL/Shutdown, build_app.sh Trap,
#            collectionEnabled Lock, Generic Reexec Discovery & Repo Slugs
# ---------------------------------------------------------------------------


def test_p3_standalone_timeout_sigkill_and_shutdown_cleanup() -> None:
    setup_swift = (SWIFT_DIR / "StandaloneSetup.swift").read_text(encoding="utf-8")
    state_swift = (SWIFT_DIR / "AppState.swift").read_text(encoding="utf-8")

    assert "sigkillGraceSeconds" in setup_swift
    assert "kill(pid, SIGKILL)" in setup_swift
    assert "withTaskCancellationHandler" in setup_swift
    assert "static func cancelActiveProcesses()" in setup_swift

    run_fn = _extract_swift_func_body(
        setup_swift,
        "static func run(python: URL, action: String, home: URL, dataDir: URL) async -> Int32",
    )
    assert "child.terminate()" in run_fn
    assert "kill(pid, SIGKILL)" in run_fn
    assert "onCancel:" in run_fn

    shutdown_fn = _extract_swift_func_body(state_swift, "func shutdown()")
    assert "StandaloneSetup.cancelActiveProcesses()" in shutdown_fn


def test_p3_build_app_sh_trap_cleans_mktemp_dirs_on_error(tmp_path: Path) -> None:
    build_sh = (NATIVE_SCRIPTS_DIR / "build_app.sh").read_text(encoding="utf-8")
    assert "cleanup_tmp_dirs()" in build_sh
    assert "trap cleanup_tmp_dirs EXIT INT TERM" in build_sh
    assert 'ICONSET_PARENT="$(mktemp -d)"' in build_sh
    assert 'STAGE_DIR="$(mktemp -d)"' in build_sh

    # Verify trap cleanup actually removes both mktemp dirs when an error occurs mid-script
    marker = tmp_path / "created_dirs.txt"
    probe = f"""
set -euo pipefail
ICONSET_PARENT=""
STAGE_DIR=""
cleanup_tmp_dirs() {{
  if [[ -n "${{ICONSET_PARENT}}" && -d "${{ICONSET_PARENT}}" ]]; then
    rm -rf "${{ICONSET_PARENT}}"
  fi
  if [[ -n "${{STAGE_DIR}}" && -d "${{STAGE_DIR}}" ]]; then
    rm -rf "${{STAGE_DIR}}"
  fi
}}
trap cleanup_tmp_dirs EXIT INT TERM
ICONSET_PARENT="$(mktemp -d "{tmp_path}/iconset.XXXXXX")"
STAGE_DIR="$(mktemp -d "{tmp_path}/stage.XXXXXX")"
printf '%s\\n%s\\n' "$ICONSET_PARENT" "$STAGE_DIR" > "{marker}"
exit 1
"""
    res = subprocess.run(["bash", "-c", probe], capture_output=True, text=True, timeout=10)
    assert res.returncode == 1
    created = [Path(line) for line in marker.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(created) == 2
    for d in created:
        assert not d.exists(), f"trap failed to clean up leaked temp directory: {d}"


def test_p3_engine_manager_collection_enabled_synchronized() -> None:
    engine_swift = (SWIFT_DIR / "EngineManager.swift").read_text(encoding="utf-8")
    assert "private var _collectionEnabled: Bool = !EngineManager.isStandalone" in engine_swift
    prop_block = _extract_swift_func_body(engine_swift, "var collectionEnabled: Bool")
    assert "get { processStateLock.withLock { _collectionEnabled } }" in prop_block
    assert "set { processStateLock.withLock { _collectionEnabled = newValue } }" in prop_block


def test_p3_check_wheel_runtime_imports_no_hardcoded_sibling_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_path = SCRIPTS_DIR / "check_wheel_runtime_imports.py"
    text = script_path.read_text(encoding="utf-8")
    assert "context-instrumentality-project" not in text

    mod = _load_module("check_wheel_runtime_imports_r2_test", script_path)

    # Simulate an arbitrarily named primary repo + linked git worktree
    main_repo = tmp_path / "custom-raw-memory-checkout"
    wt_gitdir = main_repo / ".git" / "worktrees" / "lane-wt"
    wt_gitdir.mkdir(parents=True)
    wt_repo = tmp_path / "worktrees" / "lane-wt"
    wt_repo.mkdir(parents=True)
    (wt_repo / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")

    assert mod._git_common_repo_root(wt_repo) == main_repo.resolve()
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    candidates = mod._discover_reexec_python_candidates(wt_repo)
    assert str(wt_repo / ".venv" / "bin" / "python3") in candidates
    assert str(main_repo.resolve() / ".venv" / "bin" / "python3") in candidates


def test_p3_retired_repo_slugs_updated_in_vault_readme_and_pr_template() -> None:
    vault_readme = (REPO_ROOT / "packages" / "vault" / "README.md").read_text(encoding="utf-8")
    pr_template = (REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")

    assert "context-instrumentality-project" not in vault_readme
    assert "https://github.com/rawmemory/raw-memory/issues/3" in vault_readme

    assert "context-instrumentality-project" not in pr_template
    assert "BENZEMA216" not in pr_template
    assert "https://github.com/rawmemory/raw-memory#app-checklist" in pr_template
