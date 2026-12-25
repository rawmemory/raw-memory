"""Restrained, positive-value-gated in-app UI nudges (REC-286: GitHub Star card).

Design invariants:
- Zero silent external network calls: NEVER calls GitHub API or any external endpoint.
- Fail-closed atomic state persistence in `<data_dir>/ui_nudges.json` (`0o600` via
  `context_hub.atomic_io`); malformed JSON is copied aside as `*.corrupt-<ts>` and
  suppresses nudges without blindly overwriting the broken file on read.
- Strict positive-value eligibility: never shown on fresh blank installs, during
  `PYTEST_CURRENT_TEST` (unless explicitly overridden in tests), before onboarding
  is completed/skipped, before minimum tenure (>= 2 days or >= 3 distinct sessions),
  or without a real local product value signal.
- Clear permanent silence & cooldown semantics:
  - `star` -> permanent silence (`status="starred"`)
  - `dismiss` -> permanent silence (`status="dismissed"`)
  - `later` -> 14-day cooldown (`14 * 86400`s); after 2 snoozes (`snooze_count >= 2`)
    transitions automatically to permanent silence (`status="dismissed"`).
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel

from context_hub.atomic_io import (
    atomic_write_json,
    backup_corrupt_file,
    exclusive_file_lock,
    read_json_dict_safe,
)
from context_hub.diagnostics_log import read_mcp_daily_counters
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import is_markdown_memory_active, memory_root_dir
from context_hub.models import now_ms
from context_hub.store import HubStore

from .agent_connect import get_agents_connect_status

GITHUB_REPO_URL = "https://github.com/rawmemory/raw-memory"
UI_NUDGES_FILENAME = "ui_nudges.json"
ONBOARDING_STATE_FILENAME = "onboarding_state.json"

MIN_DAYS_SINCE_FIRST_SEEN = 2
MIN_ACTIVE_SESSIONS = 3
MIN_ACTIVE_MEMORIES = 5
SNOOZE_COOLDOWN_SECONDS = 14 * 86400
MAX_SNOOZE_COUNT = 2
SESSION_GAP_SECONDS = 30 * 60
_MAX_STORED_DAYS = 90
_MAX_RECENT_SESSION_IDS = 20

_VALID_STATUSES = frozenset({"eligible", "snoozed", "starred", "dismissed"})
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_STATE_LOCK = threading.RLock()

GitHubStarAction = Literal["star", "later", "dismiss"]


class GitHubStarActionIn(BaseModel):
    action: GitHubStarAction


def ui_nudges_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / UI_NUDGES_FILENAME


def _ui_nudges_lock_path(data_dir: Path) -> Path:
    root = Path(data_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root / ".ui_nudges.lock"


def _utc_day_str(ts_seconds: int) -> str:
    return datetime.fromtimestamp(ts_seconds, tz=UTC).strftime("%Y-%m-%d")


def _sanitize_session_id(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = str(raw).strip()[:64]
    return cleaned if _SESSION_ID_RE.match(cleaned) else ""


def _default_github_star_state() -> dict[str, Any]:
    return {
        "status": "eligible",
        "first_seen_at": 0,
        "last_session_at": 0,
        "session_count": 0,
        "active_session_days": [],
        "recent_session_ids": [],
        "snooze_count": 0,
        "snoozed_until": 0,
        "starred_at": 0,
        "dismissed_at": 0,
        "updated_at": 0,
    }


def _safe_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if val is None:
        return 0
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return max(0, iv)


def _normalize_github_star_entry(raw_entry: Any) -> tuple[dict[str, Any] | None, bool]:
    """Validate and normalize the `github_star` sub-object. Returns `(state, is_corrupt)`."""
    if not isinstance(raw_entry, dict):
        return None, True

    status = str(raw_entry.get("status") or "eligible").strip().lower()
    if status not in _VALID_STATUSES:
        return None, True

    first_seen_at = _safe_nonneg_int(raw_entry.get("first_seen_at"))
    last_session_at = _safe_nonneg_int(raw_entry.get("last_session_at"))
    session_count = _safe_nonneg_int(raw_entry.get("session_count"))
    snooze_count = _safe_nonneg_int(raw_entry.get("snooze_count"))
    snoozed_until = _safe_nonneg_int(raw_entry.get("snoozed_until"))
    starred_at = _safe_nonneg_int(raw_entry.get("starred_at"))
    dismissed_at = _safe_nonneg_int(raw_entry.get("dismissed_at"))
    updated_at = _safe_nonneg_int(raw_entry.get("updated_at"))
    if None in (
        first_seen_at,
        last_session_at,
        session_count,
        snooze_count,
        snoozed_until,
        starred_at,
        dismissed_at,
        updated_at,
    ):
        return None, True

    raw_days = raw_entry.get("active_session_days")
    if raw_days is None:
        days_list: list[str] = []
    elif isinstance(raw_days, list):
        days_set = {
            str(d).strip()
            for d in raw_days
            if isinstance(d, str) and _DAY_RE.match(str(d).strip())
        }
        days_list = sorted(days_set)[-_MAX_STORED_DAYS:]
    else:
        return None, True

    raw_sids = raw_entry.get("recent_session_ids")
    if raw_sids is None:
        sids_list: list[str] = []
    elif isinstance(raw_sids, list):
        sids_list = []
        for s in raw_sids:
            cs = _sanitize_session_id(s if isinstance(s, str) else "")
            if cs and cs not in sids_list:
                sids_list.append(cs)
        sids_list = sids_list[-_MAX_RECENT_SESSION_IDS:]
    else:
        return None, True

    return {
        "status": status,
        "first_seen_at": int(first_seen_at or 0),
        "last_session_at": int(last_session_at or 0),
        "session_count": int(session_count or 0),
        "active_session_days": days_list,
        "recent_session_ids": sids_list,
        "snooze_count": int(snooze_count or 0),
        "snoozed_until": int(snoozed_until or 0),
        "starred_at": int(starred_at or 0),
        "dismissed_at": int(dismissed_at or 0),
        "updated_at": int(updated_at or 0),
    }, False


def _load_nudges_doc_locked(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool, bool]:
    """Read `ui_nudges.json` safely under lock.

    Returns `(full_doc, github_star_state, file_existed, is_corrupt)`.
    """
    existed = path.is_file()
    raw, is_corrupt = read_json_dict_safe(path)
    if is_corrupt:
        return None, None, existed, True
    if raw is None:
        default_gs = _default_github_star_state()
        return {"version": 1, "github_star": default_gs}, default_gs, False, False

    raw_version = raw.get("version")
    parsed_version = _safe_nonneg_int(raw_version) if raw_version is not None else 1
    if parsed_version is None:
        backup_corrupt_file(path)
        return None, None, True, True
    version = parsed_version or 1

    if "github_star" not in raw:
        default_gs = _default_github_star_state()
        doc = {**raw, "version": version, "github_star": default_gs}
        return doc, default_gs, True, False

    gs, entry_corrupt = _normalize_github_star_entry(raw.get("github_star"))
    if entry_corrupt or gs is None:
        backup_corrupt_file(path)
        return None, None, True, True
    doc = {**raw, "version": version, "github_star": gs}
    return doc, gs, True, False


def _public_state(gs: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": str(gs.get("status") or "eligible"),
        "first_seen_at": int(gs.get("first_seen_at") or 0),
        "session_count": int(gs.get("session_count") or 0),
        "active_session_days": list(gs.get("active_session_days") or []),
        "snooze_count": int(gs.get("snooze_count") or 0),
        "snoozed_until": int(gs.get("snoozed_until") or 0),
        "starred_at": int(gs.get("starred_at") or 0),
        "dismissed_at": int(gs.get("dismissed_at") or 0),
        "updated_at": int(gs.get("updated_at") or 0),
    }


def load_github_star_state(data_dir: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read normalized GitHub Star nudge state safely. Returns `(state_or_none, is_corrupt)`."""
    path = ui_nudges_path(data_dir)
    lock_path = _ui_nudges_lock_path(data_dir)
    with _STATE_LOCK, exclusive_file_lock(lock_path):
        _, gs, _, is_corrupt = _load_nudges_doc_locked(path)
        if is_corrupt or gs is None:
            return None, True
        return dict(gs), False


def record_github_star_session_ping(
    data_dir: Path,
    *,
    session_id: str | None = None,
    now_ts: int | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Idempotently record a workbench session ping in `<data_dir>/ui_nudges.json`.

    Never overwrites a corrupt state file (fails closed and preserves `.corrupt-*` backup).
    """
    ts = int(time.time()) if now_ts is None else int(now_ts)
    today = _utc_day_str(ts)
    clean_sid = _sanitize_session_id(session_id)
    path = ui_nudges_path(data_dir)
    lock_path = _ui_nudges_lock_path(data_dir)

    with _STATE_LOCK, exclusive_file_lock(lock_path):
        doc, gs, file_existed, is_corrupt = _load_nudges_doc_locked(path)
        if is_corrupt or doc is None or gs is None:
            return None, True

        dirty = not file_existed
        days = list(gs["active_session_days"])
        sids = list(gs["recent_session_ids"])

        if gs["first_seen_at"] <= 0:
            gs["first_seen_at"] = ts
            gs["last_session_at"] = ts
            gs["session_count"] = max(1, int(gs["session_count"]))
            if today not in days:
                days.append(today)
            if clean_sid and clean_sid not in sids:
                sids.append(clean_sid)
            dirty = True
        else:
            if today not in days:
                days.append(today)
                dirty = True
            if clean_sid:
                if clean_sid not in sids:
                    gs["session_count"] = int(gs["session_count"]) + 1
                    gs["last_session_at"] = ts
                    sids.append(clean_sid)
                    dirty = True
            else:
                last_at = int(gs["last_session_at"] or 0)
                if last_at <= 0 or (ts - last_at) >= SESSION_GAP_SECONDS:
                    gs["session_count"] = int(gs["session_count"]) + 1
                    gs["last_session_at"] = ts
                    dirty = True

        # Transition expired snooze back to eligible when under the max snooze cap.
        if (
            gs["status"] == "snoozed"
            and int(gs["snooze_count"]) < MAX_SNOOZE_COUNT
            and int(gs["snoozed_until"]) > 0
            and ts >= int(gs["snoozed_until"])
        ):
            gs["status"] = "eligible"
            gs["snoozed_until"] = 0
            dirty = True

        gs["active_session_days"] = sorted(set(days))[-_MAX_STORED_DAYS:]
        gs["recent_session_ids"] = sids[-_MAX_RECENT_SESSION_IDS:]

        if dirty:
            gs["updated_at"] = ts
            doc["github_star"] = gs
            atomic_write_json(path, doc, mode=0o600)

        return dict(gs), False


def apply_github_star_action(
    data_dir: Path,
    action: GitHubStarAction,
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Atomically record a user action (`star` | `later` | `dismiss`) on the GitHub Star nudge."""
    if action not in {"star", "later", "dismiss"}:
        raise ValueError(f"Unsupported github-star action: {action!r}")

    ts = int(time.time()) if now_ts is None else int(now_ts)
    today = _utc_day_str(ts)
    path = ui_nudges_path(data_dir)
    lock_path = _ui_nudges_lock_path(data_dir)

    with _STATE_LOCK, exclusive_file_lock(lock_path):
        doc, gs, _, is_corrupt = _load_nudges_doc_locked(path)
        if is_corrupt or doc is None or gs is None:
            # Corrupt file was already backed up to `.corrupt-<ts>` by `_load_nudges_doc_locked`.
            gs = _default_github_star_state()
            doc = {"version": 1, "github_star": gs}

        if gs["first_seen_at"] <= 0:
            gs["first_seen_at"] = ts
        if gs["last_session_at"] <= 0:
            gs["last_session_at"] = ts
        if gs["session_count"] <= 0:
            gs["session_count"] = 1
        days = list(gs["active_session_days"])
        if today not in days:
            days.append(today)
        gs["active_session_days"] = sorted(set(days))[-_MAX_STORED_DAYS:]

        reason = str(gs["status"])
        if action == "star":
            gs["status"] = "starred"
            gs["starred_at"] = ts
            gs["snoozed_until"] = 0
            reason = "starred"
        elif action == "dismiss":
            if gs["status"] != "starred":
                gs["status"] = "dismissed"
                gs["dismissed_at"] = ts
                gs["snoozed_until"] = 0
                reason = "dismissed"
            else:
                reason = "starred"
        elif action == "later":
            if gs["status"] in {"starred", "dismissed"}:
                reason = str(gs["status"])
            else:
                next_snooze = int(gs["snooze_count"]) + 1
                gs["snooze_count"] = next_snooze
                if next_snooze >= MAX_SNOOZE_COUNT:
                    gs["status"] = "dismissed"
                    gs["dismissed_at"] = ts
                    gs["snoozed_until"] = 0
                    reason = "max_snoozes_reached"
                else:
                    gs["status"] = "snoozed"
                    gs["snoozed_until"] = ts + SNOOZE_COOLDOWN_SECONDS
                    reason = "snoozed"

        gs["updated_at"] = ts
        doc["github_star"] = gs
        atomic_write_json(path, doc, mode=0o600)

        return {
            "ok": True,
            "action": action,
            "show": False,
            "reason": reason,
            "repo_url": GITHUB_REPO_URL,
            "state": _public_state(gs),
        }


def _collect_local_value_signals(
    data_dir: Path,
    store: HubStore,
    *,
    home_dir: Path | None = None,
    now_ms_val: int | None = None,
) -> dict[str, Any]:
    """Read local-only onboarding & product value signals directly from HubStore and data_dir."""
    root = Path(data_dir).expanduser()
    cur_ms = now_ms() if now_ms_val is None else int(now_ms_val)

    md_active = is_markdown_memory_active(root)
    active_memories = 0
    active_decisions = 0
    memory_recall_hits = 0
    succeeded_dream_runs = 0
    curation_runs_count = 0

    if md_active:
        with contextlib.suppress(ValueError, OSError):
            md_cards = MarkdownMemoryStore(memory_root_dir(root)).list_cards(
                include_archived=False, include_expired=False
            )
            active_decisions = sum(1 for c in md_cards if c.kind == "decision")
            active_memories = sum(1 for c in md_cards if c.kind != "decision")

    with store._tx(write=False) as conn:
        m_cols = store._memory_columns(conn)
        if not md_active:
            mem_where = ["deleted = 0", "needs_review = 0"]
            mem_params: list[Any] = []
            if "decayed" in m_cols:
                mem_where.append("COALESCE(decayed, 0) = 0")
            if "expires_at" in m_cols:
                mem_where.append("(expires_at IS NULL OR expires_at > ?)")
                mem_params.append(cur_ms)
            row_m = conn.execute(
                f"SELECT COUNT(*) FROM memories WHERE {' AND '.join(mem_where)}",
                mem_params,
            ).fetchone()
            active_memories = int(row_m[0]) if row_m else 0

        if "usage_count" in m_cols:
            row_u = conn.execute(
                "SELECT COALESCE(SUM(usage_count), 0) FROM memories WHERE deleted = 0"
            ).fetchone()
            memory_recall_hits = int(row_u[0] or 0) if row_u else 0

        if not md_active:
            with contextlib.suppress(sqlite3.Error):
                row_d = conn.execute(
                    "SELECT COUNT(*) FROM decisions WHERE status = 'active'"
                ).fetchone()
                active_decisions = int(row_d[0]) if row_d else 0

        with contextlib.suppress(sqlite3.Error):
            row_dr = conn.execute(
                "SELECT COUNT(*) FROM dream_runs WHERE status = 'succeeded'"
            ).fetchone()
            succeeded_dream_runs = int(row_dr[0]) if row_dr else 0

        with contextlib.suppress(sqlite3.Error):
            row_cr = conn.execute("SELECT COUNT(*) FROM curation_runs").fetchone()
            curation_runs_count = int(row_cr[0]) if row_cr else 0

    last_consolidated_at_ms = 0
    with contextlib.suppress(Exception):
        c_state = store._load_consolidation_state()
        raw_last = c_state.get("last_consolidated_at_ms") if isinstance(c_state, dict) else 0
        if isinstance(raw_last, (int, float)) and raw_last > 0:
            last_consolidated_at_ms = int(raw_last)

    mcp_recalls_today = 0
    with contextlib.suppress(Exception):
        counters = read_mcp_daily_counters(root, day=_utc_day_str(cur_ms // 1000))
        mcp_recalls_today = int(counters.get("mcp_recalls") or 0)

    total_recall_hits = memory_recall_hits + mcp_recalls_today
    has_consolidation_run = (
        succeeded_dream_runs >= 1
        or curation_runs_count >= 1
        or last_consolidated_at_ms > 0
    )

    ob_path = root / ONBOARDING_STATE_FILENAME
    ob_raw, ob_corrupt = read_json_dict_safe(ob_path)
    ob_explicit = ob_path.is_file()

    # Probe connected agents only when needed for recall signal or implicit pre-onboarding upgrade detection.
    need_agent_probe = (total_recall_hits > 0) or (
        not ob_explicit and not ob_corrupt and active_memories == 0 and active_decisions == 0 and has_consolidation_run
    )
    connected_agents = 0
    if need_agent_probe:
        with contextlib.suppress(Exception):
            ag_st = get_agents_connect_status(root, home_dir=home_dir, store=store)
            connected_agents = int(ag_st.get("connected_count") or 0)

    if ob_corrupt:
        onboarding_done = False
    elif ob_explicit and isinstance(ob_raw, dict):
        onboarding_done = bool(ob_raw.get("completed") is True or ob_raw.get("dismissed") is True)
    else:
        # Mirror `workbench_skills_onboarding.py`: pre-existing users with active data never see onboarding.
        is_existing_user = active_memories > 0 or active_decisions > 0 or connected_agents > 0
        onboarding_done = bool(is_existing_user)

    has_connected_agent_recall = connected_agents > 0 and total_recall_hits > 0
    has_value_signal = (
        active_memories >= MIN_ACTIVE_MEMORIES
        or has_connected_agent_recall
        or has_consolidation_run
    )

    return {
        "onboarding_done": onboarding_done,
        "active_memories": active_memories,
        "connected_agents": connected_agents,
        "recall_activity_count": total_recall_hits,
        "has_connected_agent_recall": has_connected_agent_recall,
        "has_consolidation_run": has_consolidation_run,
        "has_value_signal": has_value_signal,
    }


def evaluate_github_star_nudge(
    data_dir: Path,
    store: HubStore,
    *,
    session_id: str | None = None,
    record_ping: bool = True,
    now_ts: int | None = None,
    allow_in_pytest: bool = False,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate whether the floating GitHub Star card should be shown right now."""
    ts = int(time.time()) if now_ts is None else int(now_ts)

    if record_ping:
        gs, is_corrupt = record_github_star_session_ping(
            data_dir,
            session_id=session_id,
            now_ts=ts,
        )
    else:
        gs, is_corrupt = load_github_star_state(data_dir)

    if is_corrupt or gs is None:
        return {
            "ok": True,
            "show": False,
            "reason": "corrupt_state",
            "repo_url": GITHUB_REPO_URL,
            "state": _public_state(_default_github_star_state()),
        }

    pub_state = _public_state(gs)

    if not allow_in_pytest and bool(os.environ.get("PYTEST_CURRENT_TEST")):
        return {
            "ok": True,
            "show": False,
            "reason": "pytest_suppressed",
            "repo_url": GITHUB_REPO_URL,
            "state": pub_state,
        }

    status = str(gs.get("status") or "eligible")
    snooze_count = int(gs.get("snooze_count") or 0)
    snoozed_until = int(gs.get("snoozed_until") or 0)

    if status == "starred":
        return {
            "ok": True,
            "show": False,
            "reason": "starred",
            "repo_url": GITHUB_REPO_URL,
            "state": pub_state,
        }
    if status == "dismissed":
        return {
            "ok": True,
            "show": False,
            "reason": "dismissed",
            "repo_url": GITHUB_REPO_URL,
            "state": pub_state,
        }
    if snooze_count >= MAX_SNOOZE_COUNT:
        return {
            "ok": True,
            "show": False,
            "reason": "max_snoozes_reached",
            "repo_url": GITHUB_REPO_URL,
            "state": pub_state,
        }
    if status == "snoozed" and ts < snoozed_until:
        return {
            "ok": True,
            "show": False,
            "reason": "snoozed",
            "repo_url": GITHUB_REPO_URL,
            "state": pub_state,
        }

    signals = _collect_local_value_signals(
        data_dir,
        store,
        home_dir=home_dir,
        now_ms_val=now_ms() if now_ts is None else ts * 1000,
    )

    first_seen_at = int(gs.get("first_seen_at") or 0)
    elapsed_seconds = max(0, ts - first_seen_at) if first_seen_at > 0 else 0
    session_count = int(gs.get("session_count") or 0)
    active_days_count = len(gs.get("active_session_days") or [])
    meets_tenure = (
        elapsed_seconds >= MIN_DAYS_SINCE_FIRST_SEEN * 86400
        or session_count >= MIN_ACTIVE_SESSIONS
        or active_days_count >= MIN_ACTIVE_SESSIONS
    )
    signals["meets_tenure"] = meets_tenure

    if not signals["onboarding_done"]:
        reason = "onboarding_incomplete"
        show = False
    elif not meets_tenure:
        reason = "insufficient_tenure"
        show = False
    elif not signals["has_value_signal"]:
        reason = "insufficient_value_signal"
        show = False
    else:
        reason = "eligible"
        show = True

    return {
        "ok": True,
        "show": show,
        "reason": reason,
        "repo_url": GITHUB_REPO_URL,
        "state": pub_state,
        "signals": signals,
    }


def build_ui_nudges_router(
    *,
    root: Path,
    store: HubStore,
    allow_in_pytest: bool = False,
    home_dir: Path | None = None,
) -> APIRouter:
    """Build FastAPI router exposing `/api/v1/ui/nudges/github-star`."""
    router = APIRouter()

    @router.get("/api/v1/ui/nudges/github-star")
    def get_github_star_nudge(
        session_id: str | None = Query(default=None, max_length=64),
    ) -> dict[str, Any]:
        return evaluate_github_star_nudge(
            root,
            store,
            session_id=session_id,
            record_ping=True,
            allow_in_pytest=allow_in_pytest,
            home_dir=home_dir,
        )

    @router.post("/api/v1/ui/nudges/github-star")
    def post_github_star_nudge(body: GitHubStarActionIn) -> dict[str, Any]:
        return apply_github_star_action(root, body.action)

    return router
