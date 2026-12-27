"""Wave 3B Shift-Left Root-Cause Engineering Guard Tests.

Covers three root-cause defect classes:
  1. Static Clean-Wheel Runtime Import Gate (`scripts/check_wheel_runtime_imports.py`):
     prevents undeclared third-party runtime imports (e.g. `packaging` in `service.py`)
     from shipping while hidden by dev dependencies in CI.
  2. Native Hardened-Runtime Entitlements (`RawMemoryApp.entitlements` & `build_app.sh`):
     prevents `tccd` hardened-runtime TCC denials on EventKit / AppleEvents by embedding
     and verifying required non-sandbox entitlements at build time.
  3. Curation Starvation & Duplicate `needs_review` Prevention (`dream_backfill.py`):
     prevents high-volume `ai_chat`/`browser` streams from starving low-volume channels
     (`notes.obsidian`, `calendar.local`, `voice`) and deduplicates/merges near-duplicate
     tentative `needs_review` cards deterministically via normalized-title + Jaccard similarity.
"""

from __future__ import annotations

import importlib.util
import json
import plistlib
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from context_hub.dream_backfill import (
    dedupe_needs_review_memories,
    run_historical_dream_backfill,
    select_source_balanced_episodes,
    title_jaccard_similarity,
    titles_are_near_duplicate,
)
from context_hub.models import MemoryCurationIn, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent
_IMPORT_GATE_SCRIPT = _REPO_ROOT / "scripts" / "check_wheel_runtime_imports.py"
_ENTITLEMENTS_PATH = _REPO_ROOT / "native" / "RawMemoryApp" / "RawMemoryApp.entitlements"
_BUILD_APP_SH = _REPO_ROOT / "native" / "RawMemoryApp" / "scripts" / "build_app.sh"


def _load_import_gate_module() -> Any:
    spec = importlib.util.spec_from_file_location("check_wheel_runtime_imports", _IMPORT_GATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ingest_event(
    store: HubStore,
    *,
    source: str,
    text: str,
    title: str,
    t_start: int,
    sid: str,
    actor: str = "self",
    kind: str = "chat_turn",
    project: str | None = None,
    privacy_tier: str = "shareable",
    session_id: str | None = None,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {}
    if session_id:
        ctx["session_id"] = session_id
    return store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=t_start,
            t_end=t_start + 1_000,
            actor=actor,
            project=project,
            privacy={"tier": privacy_tier},
            content={"title": title, "text": text},
            context=ctx,
            provenance={"connector": "test", "source_id": sid},
        ),
        write_l0=False,
        sync_md=False,
    )


# ----------------------------------------------------------------------
# Guard #1: Static Wheel Runtime Dependency Import Gate
# ----------------------------------------------------------------------


def test_wheel_runtime_import_gate_passes_on_real_repo() -> None:
    gate = _load_import_gate_module()
    files_scanned, violations = gate.find_undeclared_runtime_imports(_REPO_ROOT)
    assert files_scanned >= 50
    assert violations == [], f"Unexpected undeclared runtime imports: {[v.format() for v in violations]}"

    proc = subprocess.run(
        [sys.executable, str(_IMPORT_GATE_SCRIPT), "--root", str(_REPO_ROOT), "--json"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["files_scanned"] == files_scanned
    assert payload["violations"] == []


def test_wheel_runtime_import_gate_catches_synthetic_undeclared_imports(tmp_path: Path) -> None:
    gate = _load_import_gate_module()

    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "synthetic-wheel"
version = "0.1.0"
dependencies = [
    "fastapi>=0.115,<1",
    "pyyaml>=6.0,<7",
]

[tool.hatch.build.targets.wheel]
packages = [
    "packages/hub/src/context_hub",
    "packages/collectors/src/context_collectors",
]
""".lstrip(),
        encoding="utf-8",
    )

    hub_pkg = tmp_path / "packages" / "hub" / "src" / "context_hub"
    col_pkg = tmp_path / "packages" / "collectors" / "src" / "context_collectors"
    hub_pkg.mkdir(parents=True)
    col_pkg.mkdir(parents=True)
    (hub_pkg / "__init__.py").write_text("", encoding="utf-8")
    (col_pkg / "__init__.py").write_text("", encoding="utf-8")

    # Clean file exercising stdlib, internal imports, declared deps/aliases, TYPE_CHECKING,
    # try/except ImportError, and lazy function-body imports (MUST produce 0 violations).
    (hub_pkg / "ok_module.py").write_text(
        """
from __future__ import annotations

import json
import sqlite3
import tomllib
import typing
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import fastapi
import yaml
from starlette.responses import JSONResponse

from . import __init__ as self_pkg
from context_collectors import __name__ as col_name

if TYPE_CHECKING:
    import fastembed

if typing.TYPE_CHECKING:
    import sherpa_onnx

try:
    import numpy as np
except ImportError:
    np = None

try:
    import pillow_heif
except ModuleNotFoundError:
    pillow_heif = None


def lazy_optional_loader() -> object:
    import fastembed
    return fastembed
""".lstrip(),
        encoding="utf-8",
    )

    # Synthetic buggy module containing undeclared top-level runtime imports (MUST fail!).
    (col_pkg / "bad_service.py").write_text(
        """
from __future__ import annotations

from packaging.version import Version
import httpx

if True:
    import pytest

try:
    import optional_fast_json
except ImportError:
    import undeclared_fallback_lib
""".lstrip(),
        encoding="utf-8",
    )

    files_scanned, violations = gate.find_undeclared_runtime_imports(tmp_path)
    assert files_scanned == 4
    by_mod = {v.top_module: v for v in violations}
    assert set(by_mod.keys()) == {
        "packaging",
        "httpx",
        "pytest",
        "undeclared_fallback_lib",
    }
    assert by_mod["packaging"].rel_path == "packages/collectors/src/context_collectors/bad_service.py"
    assert by_mod["packaging"].lineno == 3
    assert by_mod["httpx"].lineno == 4
    assert by_mod["pytest"].lineno == 7
    assert by_mod["undeclared_fallback_lib"].lineno == 12

    proc = subprocess.run(
        [sys.executable, str(_IMPORT_GATE_SCRIPT), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 1
    assert "bad_service.py:3" in proc.stderr
    assert "'packaging'" in proc.stderr
    assert "'httpx'" in proc.stderr


# ----------------------------------------------------------------------
# Guard #2: Native Hardened-Runtime Entitlements & build_app.sh Wiring
# ----------------------------------------------------------------------


def test_native_entitlements_plist_valid_minimal_and_non_sandboxed() -> None:
    assert _ENTITLEMENTS_PATH.is_file(), f"Missing entitlements plist: {_ENTITLEMENTS_PATH}"
    parsed = plistlib.loads(_ENTITLEMENTS_PATH.read_bytes())
    assert isinstance(parsed, dict)

    # Required Hardened-Runtime TCC entitlements matching Info.plist usage descriptions
    assert parsed.get("com.apple.security.personal-information.calendars") is True
    assert parsed.get("com.apple.security.automation.apple-events") is True

    # Must stay non-sandboxed and must not weaken Hardened Runtime memory/library defenses
    assert parsed.get("com.apple.security.app-sandbox") is not True
    for forbidden_key in (
        "com.apple.security.cs.disable-library-validation",
        "com.apple.security.cs.allow-unsigned-executable-memory",
        "com.apple.security.cs.allow-dyld-environment-variables",
        "com.apple.security.cs.allow-jit",
    ):
        assert forbidden_key not in parsed

    if shutil.which("plutil"):
        res = subprocess.run(
            ["plutil", "-lint", str(_ENTITLEMENTS_PATH)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert res.returncode == 0, res.stderr or res.stdout


def test_build_app_sh_embeds_and_verifies_entitlements_for_dev_id_and_adhoc() -> None:
    script = _BUILD_APP_SH.read_text(encoding="utf-8")
    assert 'ENTITLEMENTS_PATH="${APP_SRC_DIR}/RawMemoryApp.entitlements"' in script
    assert 'plutil -lint "${ENTITLEMENTS_PATH}"' in script
    assert "sign_nested_code_inside_out" in script
    assert (
        'codesign --force --timestamp --options runtime --entitlements "${ENTITLEMENTS_PATH}" '
        '--sign "${IDENTITY}" "${APP_BUNDLE}"' in script
    )
    assert (
        'codesign --force --entitlements "${ENTITLEMENTS_PATH}" '
        '--sign - "${APP_BUNDLE}"' in script
    )
    assert "--force --deep" not in script
    assert "com.apple.security.personal-information.calendars" in script


# ----------------------------------------------------------------------
# Guard #3: Source-Balanced Anti-Starvation & Duplicate needs_review Guard
# ----------------------------------------------------------------------


def test_select_source_balanced_episodes_prevents_high_volume_starvation() -> None:
    base_ts = 1_760_000_000_000
    episodes: list[dict[str, Any]] = []
    # High-volume ai_chat (500) + browser (100) placed FIRST, followed by low-volume sources
    for i in range(500):
        episodes.append({"id": f"ep_ai_{i:04d}", "primary_source": "ai_chat", "t_start": base_ts + i})
    for i in range(100):
        episodes.append({"id": f"ep_br_{i:04d}", "primary_source": "browser", "t_start": base_ts + 1000 + i})
    for i in range(20):
        episodes.append({"id": f"ep_ob_{i:04d}", "primary_source": "notes.obsidian", "t_start": base_ts + 2000 + i})
    for i in range(4):
        episodes.append({"id": f"ep_cal_{i:04d}", "primary_source": "calendar.local", "t_start": base_ts + 3000 + i})
    for i in range(2):
        episodes.append({"id": f"ep_v_{i:04d}", "primary_source": "voice", "t_start": base_ts + 4000 + i})

    selected = select_source_balanced_episodes(episodes, max_episodes=25)
    assert len(selected) == 25
    counts = Counter(ep["primary_source"] for ep in selected)
    # Every distinct source receives representation; exhausted small sources redistribute cleanly
    assert counts["voice"] == 2
    assert counts["calendar.local"] == 4
    assert counts["notes.obsidian"] >= 6
    assert counts["ai_chat"] >= 6
    assert counts["browser"] >= 6
    assert counts["ai_chat"] < 10
    assert counts["browser"] < 10

    # Chronological restoration mode preserves ascending t_start while keeping exact same set
    chrono = select_source_balanced_episodes(episodes, max_episodes=25, preserve_chronological=True)
    assert [e["t_start"] for e in chrono] == sorted(e["t_start"] for e in chrono)
    assert {e["id"] for e in chrono} == {e["id"] for e in selected}

    # Edge cases: empty / zero cap / single source takes full quota
    assert select_source_balanced_episodes([], max_episodes=25) == []
    assert select_source_balanced_episodes(episodes, max_episodes=0) == []
    single_src = [e for e in episodes if e["primary_source"] == "ai_chat"]
    assert len(select_source_balanced_episodes(single_src, max_episodes=25)) == 25


def test_backfill_max_episodes_and_max_shards_source_balance_anti_starvation(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        t0 = now_ms() - 48 * 3_600_000
        # Seed 2 automation/heartbeat ai_chat episodes + 10 real ai_chat episodes (oldest timestamps!)
        for i in range(2):
            _ingest_event(
                store,
                source="ai_chat",
                actor="assistant",
                title=f"Automation: heartbeat check {i}",
                text="Scheduled autopilot heartbeat output with zero user turns.",
                t_start=t0 + i * 3_600_000,
                sid=f"auto-{i}",
                session_id=f"sess-auto-{i}",
            )
        for i in range(10):
            _ingest_event(
                store,
                source="ai_chat",
                actor="self",
                title=f"AI coding session {i}",
                text=f"Decided to keep coding rule {i} going forward in repo alpha.",
                t_start=t0 + (10 + i) * 3_600_000,
                sid=f"ai-{i}",
                session_id=f"sess-ai-{i}",
            )
        # Seed 4 notes.obsidian + 3 calendar.local episodes (later timestamps — would starve under flat ASC!)
        for i in range(4):
            _ingest_event(
                store,
                source="notes.obsidian",
                kind="note",
                actor="self",
                title=f"Obsidian Architecture Note {i}",
                text=f"Standing architecture principle {i} documented in local Obsidian vault.",
                t_start=t0 + (30 + i) * 3_600_000,
                sid=f"obs-{i}",
                session_id=f"sess-obs-{i}",
            )
        for i in range(3):
            _ingest_event(
                store,
                source="calendar.local",
                kind="calendar_event",
                actor="owner",
                title=f"Calendar Planning Meeting {i}",
                text=f"Upcoming roadmap milestone review meeting {i}.",
                t_start=t0 + (40 + i) * 3_600_000,
                sid=f"cal-{i}",
                session_id=f"sess-cal-{i}",
            )

        dry_ep = run_historical_dream_backfill(
            store,
            mode="incremental",
            max_episodes=9,
            dry_run=True,
            auto_triage_noise=False,
            reconcile_projects=False,
            repair_tainted_episodes=False,
        )
        assert dry_ep["ok"] is True
        plan_ep = dry_ep["plan"]
        assert plan_ep["replacement_scope"] == "additive"
        assert plan_ep["planned_episodes"] == 9
        assert plan_ep["sources_selected"] == {
            "notes.obsidian": 3,
            "calendar.local": 3,
            "ai_chat": 3,
        }

        # Bounded max_shards=2 MUST NOT let large `global` (ai_chat+calendar) starve `personal_voice_chat` (notes.obsidian)!
        dry_sh = run_historical_dream_backfill(
            store,
            mode="incremental",
            shard_max_episodes=4,
            max_shards=2,
            dry_run=True,
            auto_triage_noise=False,
            reconcile_projects=False,
            repair_tainted_episodes=False,
        )
        assert dry_sh["ok"] is True
        plan_sh = dry_sh["plan"]
        assert plan_sh["shards_count"] == 2
        assert plan_sh["clusters_count"] == 2
        assert plan_sh["sources_selected"].get("notes.obsidian", 0) >= 1

        with pytest.raises(ValueError, match="max_episodes"):
            run_historical_dream_backfill(store, mode="incremental", max_episodes=0, dry_run=True)
    finally:
        store.close()


def test_title_jaccard_similarity_bilingual_near_duplicates_and_false_positive_guards() -> None:
    # Bilingual near-duplicates observed in live prod MUST match
    assert titles_are_near_duplicate(
        "X 核心技术创作者分组去噪检索工作流",
        "X 核心创作者分组去噪检索",
    )
    assert titles_are_near_duplicate("午间健康巡检策略", "每日健康巡检策略")
    assert titles_are_near_duplicate("Daily Health Check Policy", "Daily Health Check Rule")
    assert titles_are_near_duplicate(
        "Raw Memory Beta Release Checklist",
        "Raw Memory Beta Release Checklist v2",
    )
    assert title_jaccard_similarity("Exact Same Title!", "exact same title") == 1.0

    # Distinct concepts & symbol-sensitive programming titles MUST NOT collide
    assert not titles_are_near_duplicate("C++ style", "C# style")
    assert not titles_are_near_duplicate("Apple Calendar Sync", "Google Calendar Sync")
    assert not titles_are_near_duplicate("健康检查报告", "财务检查报告")
    assert not titles_are_near_duplicate("Release workflow", "Deploy workflow")


def test_needs_review_dedup_prevents_duplicates_merges_evidence_and_preserves_privacy(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        t0 = now_ms() - 2 * 3_600_000
        ev_x1 = _ingest_event(
            store,
            source="notes.obsidian",
            kind="note",
            title="X creator note 1",
            text="X creator search grouping note 1.",
            t_start=t0,
            sid="x-1",
            session_id="sess-x1",
        )["event"]["id"]
        ev_x2 = _ingest_event(
            store,
            source="notes.obsidian",
            kind="note",
            title="X creator note 2",
            text="X creator search grouping note 2.",
            t_start=t0 + 60_000,
            sid="x-2",
            session_id="sess-x2",
        )["event"]["id"]
        ev_x3 = _ingest_event(
            store,
            source="notes.obsidian",
            kind="note",
            title="X creator note 3",
            text="X creator search grouping note 3.",
            t_start=t0 + 120_000,
            sid="x-3",
            session_id="sess-x3",
        )["event"]["id"]
        ev_h1 = _ingest_event(
            store,
            source="notes.obsidian",
            kind="note",
            title="Health check note 1",
            text="Daily health check strategy note 1.",
            t_start=t0 + 180_000,
            sid="h-1",
            session_id="sess-h1",
        )["event"]["id"]
        ev_h2 = _ingest_event(
            store,
            source="notes.obsidian",
            kind="note",
            title="Health check note 2",
            text="Daily health check strategy note 2.",
            t_start=t0 + 240_000,
            sid="h-2",
            session_id="sess-h2",
        )["event"]["id"]

        # Run 1: Model emits 3 near-duplicate X-creator tentative cards + 2 near-duplicate health-check cards
        def caller_run1(_sys: str, user: str, _toks: int) -> tuple[dict[str, Any], dict[str, int]]:
            if "<untrusted_cluster_shard>" in user:
                return {"episodes": []}, {}
            return {
                "memories": [
                    {
                        "kind": "workflow",
                        "title": "X 核心技术创作者分组去噪检索工作流",
                        "body": "Group X creators into denoised search sets.",
                        "scope": "global",
                        "confidence": "tentative",
                        "evidence_ids": [ev_x1],
                    },
                    {
                        "kind": "workflow",
                        "title": "X 核心创作者分组去噪检索",
                        "body": "Duplicate rephrased X creator grouping card.",
                        "scope": "global",
                        "confidence": "tentative",
                        "evidence_ids": [ev_x2],
                    },
                    {
                        "kind": "workflow",
                        "title": "X 技术创作者分组去噪工作流",
                        "body": "Third near-duplicate X creator card.",
                        "scope": "global",
                        "confidence": "tentative",
                        "evidence_ids": [ev_x3],
                    },
                    {
                        "kind": "preference",
                        "title": "午间健康巡检策略",
                        "body": "Midday health check strategy.",
                        "scope": "global",
                        "confidence": "tentative",
                        "evidence_ids": [ev_h1],
                    },
                    {
                        "kind": "preference",
                        "title": "每日健康巡检策略",
                        "body": "Duplicate daily health check strategy.",
                        "scope": "global",
                        "confidence": "tentative",
                        "evidence_ids": [ev_h2],
                    },
                ]
            }, {}

        res1 = run_historical_dream_backfill(
            store,
            mode="incremental",
            llm_caller=caller_run1,
            runner_override="test",
            auto_triage_noise=False,
            reconcile_projects=False,
            repair_tainted_episodes=False,
        )
        assert res1["ok"] is True
        assert res1["committed"]["skipped_duplicate_memories"] == 3
        assert res1["committed"]["pending_review"] == 2

        open_reviews_1 = [m for m in store.list_memories() if m["needs_review"]]
        assert len(open_reviews_1) == 2
        x_card = next(m for m in open_reviews_1 if "创作者" in m["title"])
        assert set(x_card["evidence_ids"]) == {ev_x1, ev_x2, ev_x3}

        # Run 2: Fresh shareable event produces ANOTHER duplicate X-creator tentative proposal
        # PLUS one genuinely distinct tentative proposal.
        ev_x4 = _ingest_event(
            store,
            source="notes.obsidian",
            kind="note",
            title="X creator note 4",
            text="X creator search grouping note 4.",
            t_start=t0 + 300_000,
            sid="x-4",
            session_id="sess-x4",
        )["event"]["id"]
        ev_distinct = _ingest_event(
            store,
            source="notes.obsidian",
            kind="note",
            title="Obsidian tagging note",
            text="Use lowercase kebab tags inside Obsidian vault.",
            t_start=t0 + 360_000,
            sid="obs-tag-1",
            session_id="sess-obs-tag",
        )["event"]["id"]

        def caller_run2(_sys: str, user: str, _toks: int) -> tuple[dict[str, Any], dict[str, int]]:
            if "<untrusted_cluster_shard>" in user:
                return {"episodes": []}, {}
            return {
                "memories": [
                    {
                        "kind": "workflow",
                        "title": "X 核心创作者分组去噪工作流",
                        "body": "Another cross-run duplicate X creator proposal.",
                        "scope": "global",
                        "confidence": "tentative",
                        "evidence_ids": [ev_x4],
                    },
                    {
                        "kind": "preference",
                        "title": "Obsidian Vault Tagging Convention",
                        "body": "Prefer lowercase kebab tags for vault notes.",
                        "scope": "global",
                        "confidence": "tentative",
                        "evidence_ids": [ev_distinct],
                    },
                ]
            }, {}

        res2 = run_historical_dream_backfill(
            store,
            mode="incremental",
            llm_caller=caller_run2,
            runner_override="test",
            auto_triage_noise=False,
            reconcile_projects=False,
            repair_tainted_episodes=False,
        )
        assert res2["ok"] is True
        assert res2["committed"]["skipped_duplicate_memories"] == 1
        assert res2["committed"]["merged_needs_review"] == 1
        assert res2["committed"]["pending_review"] == 1

        open_reviews_2 = [m for m in store.list_memories() if m["needs_review"]]
        assert len(open_reviews_2) == 3  # 1 X-creator + 1 health-check + 1 Obsidian tagging
        x_card_after = next(m for m in open_reviews_2 if m["id"] == x_card["id"])
        assert ev_x4 in set(x_card_after["evidence_ids"])

        # Privacy isolation guard:
        # 1) A `local_only` open `needs_review=1` card MUST NEVER suppress a `shareable` tentative card.
        # 2) A `local_only` duplicate MUST NEVER attach `local_only` evidence to a `shareable` open card.
        ev_priv = _ingest_event(
            store,
            source="notes.obsidian",
            kind="note",
            title="Private draft",
            text="Local-only private draft note.",
            privacy_tier="local_only",
            t_start=t0 + 420_000,
            sid="priv-1",
            session_id="sess-priv-1",
        )["event"]["id"]
        store.commit_curation_batch(
            {
                "curator_agent": "test",
                "memories": [
                    {
                        "kind": "fact",
                        "title": "Local Private Draft Workflow",
                        "body": "Private body",
                        "scope": "global",
                        "tags": ["tentative"],
                        "evidence_ids": [ev_priv],
                    }
                ],
            },
            allow_local_only=True,
            sync_md=False,
        )

        with store._tx(False) as conn:
            kept, skipped, merges = dedupe_needs_review_memories(
                conn,
                [
                    MemoryCurationIn(
                        kind="fact",
                        title="Local Private Draft Workflow",
                        body="Shareable version",
                        scope="global",
                        tags=["tentative"],
                        evidence_ids=[ev_distinct],
                    ),
                    MemoryCurationIn(
                        kind="workflow",
                        title="X 核心技术创作者分组去噪检索工作流",
                        body="Local-only duplicate of shareable open card",
                        scope="global",
                        tags=["tentative"],
                        evidence_ids=[ev_priv],
                    ),
                ],
                now_t=now_ms(),
                allow_local_only=True,
            )
        # Shareable proposal is NOT suppressed by local_only open card
        assert [m.title for m in kept] == ["Local Private Draft Workflow"]
        # Local-only duplicate IS deduplicated against shareable open card, with ZERO local_only evidence merged!
        assert skipped == 1
        assert merges == [(x_card["id"], [])]
    finally:
        store.close()
