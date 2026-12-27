"""Fast, indexed, privacy-safe Memory Atlas, Bounded Provenance Graph & Deep Provenance API router (REC-149 / REC-150).

Exposes three read-only localhost endpoints under `/api/memory/*`:
  1. `GET /api/memory/atlas` — Unified L3 inventory (`user_profile`, `project_profiles`,
     `memories` across all kinds including `procedure`, `decisions` with `superseded_by`,
     `facets`, and `summary`) with batched SQL evidence/episode joins (zero N+1).
  2. `GET /api/memory/graph` — Deterministic bounded provenance graph (`mode=flow|ego`)
     with strong provenance edges ON by default (`in_episode`, `grounded_by`, `supersedes`,
     `shared_evidence`) and opt-in weak semantic edges OFF by default (`shared_entity`
     strictly scoped to `item_kind IN ('memory', 'decision')`, `l1_link` capped at 10).
  3. `GET /api/memory/provenance/{target_id}` — Bidirectional deep provenance:
     - Forward (`target_kind=memory|decision`): full target item, backing raw evidence
       grouped by Episode with bounded `±context_window` Q&A exchange turns, sibling
       `shared_artifacts` sharing any backing `raw_id` or `episode_id`, and decision
       `supersession_chain`.
     - Reverse (`target_kind=raw`): parent episode, `±context_window` turns, all derived
       memories & decisions via `idx_mem_ev_raw`/`idx_dec_ev_raw`, and bounded top L1 `links`.

Performance & Security Red Lines:
  - Static `/api/memory/atlas` and `/api/memory/graph` are strictly registered BEFORE
    `/api/memory/provenance/{target_id}` (`LESSONS.md` L3).
  - ZERO scans on `entity_edges WHERE item_kind='raw'` (`shared_entity` is strictly
    opt-in via `include_entities=true` and filtered to `item_kind IN ('memory', 'decision')`).
  - ZERO L0.5 blob decompression (`body_blob_sha256` is never read from disk).
  - ZERO collector, plugin, or daemon subprocess probes.
  - Strict `privacy=agent|shareable|local_only` & `redact_preview=true` enforcement across
    all endpoints (zero `local_only` or `needs_review` leaks across items, evidence,
    exchange windows, shared artifacts, supersession chains, graph nodes/edges, and L1 links;
    outbound redaction via `redact_sensitive_text`).
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sqlite3
import stat
import time
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from context_hub.curation_safety import PROPOSAL_SQL
from context_hub.evidence_visibility import (
    episode_scope_sql,
    evidence_sql,
    has_raw_blob_col,
    hide_withheld_successors,
    raw_scope_sql,
    visible_profiles,
    withheld_project_refs,
)
from context_hub.models import classify_transcript_verification, now_ms
from context_hub.privacy import redact_sensitive_text
from context_hub.store import HubStore
from context_hub.tokenizer import index_tokens

from .workbench_decision_versions import restore_version
from .workbench_flow import select_flow_page
from .workbench_owner_memory import active as markdown_active
from .workbench_owner_memory import legacy_write
from .workbench_profile_review import register_profile_review
from .workbench_proposal_review import register_proposal_review

_VOICE_VERIFY_COLS_SQL = (
    "json_extract(r.event_json, '$.context.asr_engine') AS asr_engine, "
    "json_extract(r.event_json, '$.context.transcript_status') AS transcript_status_raw, "
    "json_extract(r.event_json, '$.context.verification_status') AS verification_status_raw, "
    "json_extract(r.event_json, '$.context.human_verified') AS human_verified_raw, "
    "json_extract(r.event_json, '$.context.verified_at_ms') AS verified_at_ms, "
    "CASE WHEN COALESCE(TRIM(json_extract(r.event_json, '$.context.raw_asr_transcript')), '') != '' THEN 1 ELSE 0 END AS has_raw_asr_backup"
)


def _classify_row_transcript(row: sqlite3.Row) -> dict[str, Any] | None:
    keys = set(row.keys())
    src = str(row["source"] or "") if "source" in keys else ""
    kind = str(row["kind"] or "") if "kind" in keys else ""
    if src != "voice" and kind != "transcript_segment":
        return None
    ctx: dict[str, Any] = {}
    if "asr_engine" in keys and row["asr_engine"] is not None:
        ctx["asr_engine"] = row["asr_engine"]
    if "transcript_status_raw" in keys and row["transcript_status_raw"] is not None:
        ctx["transcript_status"] = row["transcript_status_raw"]
    if "verification_status_raw" in keys and row["verification_status_raw"] is not None:
        ctx["verification_status"] = row["verification_status_raw"]
    if "human_verified_raw" in keys and row["human_verified_raw"] in (1, True, "true", "True"):
        ctx["human_verified"] = True
    if "verified_at_ms" in keys and row["verified_at_ms"] is not None:
        ctx["verified_at_ms"] = row["verified_at_ms"]
    if "has_raw_asr_backup" in keys and row["has_raw_asr_backup"]:
        ctx["raw_asr_transcript"] = "1"
    prov = {"connector": str(row["connector"] or "")} if "connector" in keys else None
    return classify_transcript_verification(src, ctx, prov, kind=kind)

_BATCH_CHUNK = 400
_DORMANT_THRESHOLD_DAYS = 30
_MS_PER_DAY = 86_400_000
_MAX_L1_LINKS = 12
_MAX_CHAIN_HOPS = 20
_GRAPH_MAX_NODES_HARD_CAP = 120
_GRAPH_FLOW_MAX_ARTIFACTS = 60
_GRAPH_MAX_L1_LINKS = 10
_GRAPH_MAX_SHARED_EVIDENCE_EDGES = 60
_GRAPH_MAX_SHARED_ENTITY_EDGES = 36
_MAX_ADJUDICATIONS_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap on human_adjudications.jsonl


def _normalize_privacy(privacy: str) -> Literal["all", "agent", "local_only"]:
    if privacy in {"agent", "shareable"}:
        return "agent"
    if privacy == "local_only":
        return "local_only"
    return "all"


def _agent_raw_scope_sql(
    conn: sqlite3.Connection,
    alias: str = "",
    *,
    at_ms: int,
    has_blob_col: bool | None = None,
) -> str:
    """Agent-visible raw_events scope: shareable/redacted, non-vault, non-expired, voice-approved."""
    if alias and not alias.isidentifier():
        raise ValueError("Invalid SQL alias")
    p = f"{alias}." if alias else ""
    use_blob = has_raw_blob_col(conn) if has_blob_col is None else has_blob_col
    voice_pred = (
        f"rm_voice_allowed({p}event_json,{p}body_text,{p}privacy_tier,{p}body_blob_sha256)"
        if use_blob
        else f"rm_voice_allowed({p}event_json,{p}body_text,{p}privacy_tier)"
    )
    return (
        f"({raw_scope_sql(alias, at_ms=at_ms)} "
        f"AND ({p}source != 'voice' OR {voice_pred} >= 1))"
    )

# Pure static built-in source labels — zero plugin/collector/process probes inside `/api/memory/*`.
_SOURCE_LABELS: dict[str, str] = {
    "browser": "浏览器",
    "ai_chat": "AI 对话",
    "clipboard": "剪贴板",
    "window": "窗口焦点",
    "voice": "语音记录",
    "vault": "加密资料库",
    "notes.obsidian": "Obsidian",
    "notes.manual": "手动记录",
    "agent.memory": "外部 Agent 记忆",
    "calendar.local": "日历",
    "email.local": "邮件",
    "location": "位置",
    "dev.github": "GitHub",
    "dev.git": "Git",
}

_MEM_KIND_META: dict[str, dict[str, str]] = {
    "decision": {"label": "决策", "desc": "带取代链与明确结论的拍板"},
    "preference": {"label": "偏好", "desc": "个人习惯、审美与长期规则"},
    "fact": {"label": "事实", "desc": "项目、环境与稳定背景知识"},
    "commitment": {"label": "承诺", "desc": "约定、待办与带时效的事项"},
    "workflow": {"label": "工作流", "desc": "常用操作步骤与 SOP 惯例"},
    "procedure": {"label": "常驻原则", "desc": "长期遵循的核心原则与常驻规范"},
    "person": {"label": "人物", "desc": "联系人、角色与协作关系"},
    "episode_note": {"label": "情景要点", "desc": "单次讨论或调研的浓缩要点"},
    "manual": {"label": "手动备忘", "desc": "人工写下的硬规则或备忘"},
}

_PRIVACY_LABELS: dict[str, str] = {
    "shareable": "已对 Agent 生效",
    "redacted": "脱敏引用",
    "local_only": "仅本机私密",
}

_STATUS_LABELS: dict[str, str] = {
    "active": "生效中",
    "curated": "已沉淀",
    "pending_curation": "待沉淀",
    "manual": "手动创建",
    "superseded": "已被取代",
    "retracted": "已撤回",
    "deleted": "已移除",
    "decayed": "已降权",
    "expired": "已到期",
    "needs_review": "待核验",
    "orphan": "独立片段",
}

_VERDICT_LABELS: dict[str, str] = {
    "accurate": "已确认准确",
    "over_extrapolated": "不准确 / 过度推断",
    "incomplete_citation": "证据不全",
    "wrong_supersession": "取代关系有误",
    "stale": "已过时",
    "wrong_scope": "归类 / 范围有误",
    "noise": "无用噪点",
    "must_capture": "重点必留",
    "safe_to_skip": "已跳过",
    "annotated": "已添加批注",
}

_DISMISS_VERDICTS: frozenset[str] = frozenset({"noise", "stale", "safe_to_skip"})


def _label_for_source(source: str | None) -> str:
    src = str(source or "").strip()
    if not src:
        return "未知来源"
    return _SOURCE_LABELS.get(src, src)


def _label_for_actor(actor: str | None) -> str:
    raw = str(actor or "").strip()
    low = raw.lower()
    if not low or low in {"unknown", "none", "null"}:
        return ""
    if low in {"self", "owner", "me", "user"}:
        return "我"
    if low in {"assistant", "ai", "bot", "model"}:
        return "AI"
    return raw


def _norm_project(raw: Any) -> str | None:
    proj = str(raw or "").strip()
    if not proj or proj == "unassigned":
        return None
    return proj


def _parse_json_list(raw: Any) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _parse_tags_json(raw: Any) -> list[str]:
    return [str(t).strip() for t in _parse_json_list(raw) if str(t).strip()]


def _row_val(row: sqlite3.Row | dict[str, Any], keys: set[str], col: str, default: Any = None) -> Any:
    if col not in keys:
        return default
    val = row[col]
    return default if val is None else val


def _maybe_redact(text: str, *, redact_preview: bool) -> tuple[str, bool]:
    if not redact_preview or not text:
        return text, False
    out, matched = redact_sensitive_text(text)
    return out, bool(matched)


def _maybe_redact_opt(raw: Any, *, redact_preview: bool) -> tuple[str | None, bool]:
    if raw is None:
        return None, False
    text = str(raw)
    if not text:
        return None, False
    return _maybe_redact(text, redact_preview=redact_preview)


def _scope_display(
    *,
    scope: str,
    project: str | None,
    expires_at: int | None,
    now: int,
) -> tuple[str, str]:
    expiry_label = ""
    if expires_at:
        rem_days = (int(expires_at) - now) / (86_400 * 1000)
        if rem_days <= 0:
            expiry_label = "已到期"
        elif rem_days < 1:
            expiry_label = "24h 内到期"
        else:
            expiry_label = f"剩 {int(rem_days + 0.99)} 天"

    sr = (scope or "").strip().lower()
    if sr == "ephemeral" or expires_at:
        base = f"短期 · {project}" if project else "短期生效"
        return (f"{base}（{expiry_label}）" if expiry_label else base), expiry_label
    if sr == "global" or not project:
        return (f"全局生效（{project}）" if project else "全局生效"), expiry_label
    return f"项目 · {project}", expiry_label


def read_adjudication_records_safe(
    root: Path,
    *,
    max_bytes: int = _MAX_ADJUDICATIONS_BYTES,
) -> list[dict[str, Any]]:
    """Read `eval/human_adjudications.jsonl` safely (`O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, `S_ISREG`, bounded).

    Returns an empty list if the file is absent, symlinked (including a symlinked `eval/` dir),
    non-regular (e.g. FIFO/directory/socket), exceeds `max_bytes`, or is unreadable.
    """
    eval_dir = Path(root).expanduser() / "eval"
    cap = max(1, int(max_bytes))
    read_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    dir_fd = -1
    fd = -1
    try:
        if hasattr(os, "O_DIRECTORY") and os.open in getattr(os, "supports_dir_fd", set()):
            dir_flags = (
                os.O_RDONLY
                | os.O_DIRECTORY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            dir_fd = os.open(eval_dir, dir_flags)
            fd = os.open("human_adjudications.jsonl", read_flags, dir_fd=dir_fd)
        else:
            if eval_dir.is_symlink():
                return []
            fd = os.open(eval_dir / "human_adjudications.jsonl", read_flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        if st.st_size > cap:
            return []
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(cap + 1)
    except OSError:
        return []
    finally:
        if fd >= 0:
            os.close(fd)
        if dir_fd >= 0:
            os.close(dir_fd)

    if len(raw) > cap:
        return []

    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def append_adjudication_record_safe(root: Path, record: dict[str, Any]) -> None:
    """Append one JSONL record to `eval/human_adjudications.jsonl` (`O_NOFOLLOW`, `0o600`, `S_ISREG`, `flock`).

    Refuses symlinked `eval/` dirs, symlinked targets, and non-regular files (e.g. FIFOs/dirs).
    Creates `eval/` as `0o700` and `human_adjudications.jsonl` as `0o600` (atomically tightening
    existing legacy regular files to `0o600` via `os.fchmod` before writing).
    """
    root_dir = Path(root).expanduser()
    eval_dir = root_dir / "eval"
    if eval_dir.is_symlink():
        raise OSError(errno.ELOOP, f"Refusing symlinked eval directory: {eval_dir}")
    root_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(eval_dir, 0o700)
    if eval_dir.is_symlink():
        raise OSError(errno.ELOOP, f"Refusing symlinked eval directory: {eval_dir}")

    encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    append_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    dir_fd = -1
    fd = -1
    locked = False
    try:
        if hasattr(os, "O_DIRECTORY") and os.open in getattr(os, "supports_dir_fd", set()):
            dir_flags = (
                os.O_RDONLY
                | os.O_DIRECTORY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            dir_fd = os.open(eval_dir, dir_flags)
            if hasattr(os, "fchmod"):
                dir_st = os.fstat(dir_fd)
                if stat.S_IMODE(dir_st.st_mode) != 0o700:
                    with contextlib.suppress(OSError):
                        os.fchmod(dir_fd, 0o700)
            # Serialize concurrent `openat(..., O_CREAT | O_NOFOLLOW)` on macOS APFS, which
            # can otherwise emit spurious ENOENT when two callers create the file simultaneously.
            dir_locked = False
            if fcntl is not None:
                fcntl.flock(dir_fd, fcntl.LOCK_EX)
                dir_locked = True
            try:
                for attempt in range(3):
                    try:
                        fd = os.open(
                            "human_adjudications.jsonl", append_flags, 0o600, dir_fd=dir_fd
                        )
                        break
                    except FileNotFoundError:
                        if attempt == 2:
                            raise
            finally:
                if dir_locked and fcntl is not None:
                    with contextlib.suppress(OSError):
                        fcntl.flock(dir_fd, fcntl.LOCK_UN)
        else:
            target = eval_dir / "human_adjudications.jsonl"
            if target.is_symlink():
                raise OSError(errno.ELOOP, f"Refusing symlinked adjudication file: {target}")
            fd = os.open(target, append_flags, 0o600)

        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Adjudication target is not a regular file")
        if hasattr(os, "fchmod") and stat.S_IMODE(st.st_mode) != 0o600:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(errno.EIO, "Short write appending adjudication record")
            written += n
    finally:
        if locked and fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        if fd >= 0:
            os.close(fd)
        if dir_fd >= 0:
            os.close(dir_fd)


def _load_adjudications(
    root: Path, *, max_bytes: int = _MAX_ADJUDICATIONS_BYTES
) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for obj in read_adjudication_records_safe(root, max_bytes=max_bytes):
        key = f"{obj.get('target_kind')}:{obj.get('target_id')}"
        v = str(obj.get("verdict") or "")
        latest[key] = {
            "verdict": v,
            "verdict_label": _VERDICT_LABELS.get(v, v),
            "note": str(obj.get("note") or ""),
            "recorded_at_ms": int(obj.get("recorded_at_ms") or 0),
        }
    return latest


def _redact_feedback(
    fb: dict[str, Any] | None, *, redact_preview: bool
) -> tuple[dict[str, Any] | None, bool]:
    if fb is None:
        return None, False
    if not redact_preview:
        return dict(fb), False
    note, changed = _maybe_redact(str(fb.get("note") or ""), redact_preview=True)
    return {**fb, "note": note}, changed


def _batched_fetch(
    conn: sqlite3.Connection,
    sql_template: str,
    ids: list[str],
    *,
    prefix_params: list[Any] | None = None,
    suffix_params: list[Any] | None = None,
) -> list[sqlite3.Row]:
    """Execute a batched `IN ({placeholders})` query across chunks of `_BATCH_CHUNK`."""
    if not ids:
        return []
    out: list[sqlite3.Row] = []
    pre = prefix_params or []
    suf = suffix_params or []
    for start in range(0, len(ids), _BATCH_CHUNK):
        chunk = ids[start : start + _BATCH_CHUNK]
        ph = ",".join("?" for _ in chunk)
        sql = sql_template.format(ph=ph)
        out.extend(conn.execute(sql, [*pre, *chunk, *suf]).fetchall())
    return out


def fetch_derived_artifact_counts(
    conn: sqlite3.Connection,
    raw_ids: list[str],
    *,
    store: HubStore | None = None,
) -> dict[str, dict[str, int]]:
    """Batch-count active derived memories & non-retracted decisions per `raw_id`.

    Uses `idx_mem_ev_raw(raw_id)` and `idx_dec_ev_raw(raw_id)` in batched `IN (...)`
    `GROUP BY` queries (< 1ms for typical page sizes), excluding soft-deleted memories
    (`m.deleted = 0`) and retracted decisions (`d.status != 'retracted'`).
    """
    uniq_ids = list(dict.fromkeys(str(rid) for rid in raw_ids if rid))
    if not uniq_ids:
        return {}

    from .workbench_md_atlas import counts_owner, markdown_counts

    try:
        root = counts_owner(store, conn)
        if root is not None:
            return markdown_counts(root, conn, uniq_ids)
        counts = _legacy_counts(conn, uniq_ids)
        return counts if counts_owner(store, conn) is None else {}
    except (HTTPException, OSError, ValueError):
        # Keep raw channel pages usable while the memory library is offline.
        return {}


def _legacy_counts(conn: sqlite3.Connection, uniq_ids: list[str]) -> dict[str, dict[str, int]]:
    mem_counts: dict[str, int] = {}
    dec_counts: dict[str, int] = {}

    for r in _batched_fetch(
        conn,
        """SELECT me.raw_id, COUNT(DISTINCT me.memory_id) AS cnt
           FROM memory_evidence me
           JOIN memories m ON m.id = me.memory_id
           WHERE m.deleted = 0 AND me.raw_id IN ({ph})
           GROUP BY me.raw_id""",
        uniq_ids,
    ):
        mem_counts[str(r["raw_id"])] = int(r["cnt"] or 0)

    for r in _batched_fetch(
        conn,
        """SELECT de.raw_id, COUNT(DISTINCT de.decision_id) AS cnt
           FROM decision_evidence de
           JOIN decisions d ON d.id = de.decision_id
           WHERE d.status != 'retracted' AND de.raw_id IN ({ph})
           GROUP BY de.raw_id""",
        uniq_ids,
    ):
        dec_counts[str(r["raw_id"])] = int(r["cnt"] or 0)

    out: dict[str, dict[str, int]] = {}
    for rid in set(mem_counts.keys()) | set(dec_counts.keys()):
        mc = mem_counts.get(rid, 0)
        dc = dec_counts.get(rid, 0)
        if mc or dc:
            out[rid] = {
                "derived_count": mc + dc,
                "derived_memory_count": mc,
                "derived_decision_count": dc,
            }
    return out


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('user_profiles', 'project_profiles')"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _load_profiles(
    conn: sqlite3.Connection,
    *,
    now: int,
    include_inactive: bool,
    enforce_agent_privacy: bool,
    redact_preview: bool,
    project_filter: str | None,
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    tables = _existing_tables(conn)
    user_row = (
        conn.execute("SELECT * FROM user_profiles WHERE profile_key = 'self'").fetchone()
        if "user_profiles" in tables
        else None
    )
    proj_rows = (
        conn.execute(
            "SELECT * FROM project_profiles ORDER BY updated_at DESC, project ASC"
        ).fetchall()
        if "project_profiles" in tables
        else []
    )

    hidden: set[str] = set()
    if enforce_agent_privacy:
        initial = {r["project"] for r in proj_rows}
        proj_rows = visible_profiles(conn, proj_rows)
        hidden = initial - {r["project"] for r in proj_rows}
        if user_row is not None and not visible_profiles(conn, [user_row]):
            user_row = None
        refs = {
            r["parent_project"] for r in proj_rows if "parent_project" in set(r.keys()) and r["parent_project"]
        }
        if user_row is not None:
            refs.update(
                str(f["project"]) for f in _parse_json_list(user_row["dynamic_focus_json"])
                if isinstance(f, dict) and f.get("project")
            )
        hidden.update(withheld_project_refs(conn, refs, check_profiles=False))

    user_profile: dict[str, Any] | None = None
    if user_row is not None:
        raw_traits = [str(t) for t in _parse_json_list(user_row["static_traits_json"]) if str(t).strip()]
        raw_focus = _parse_json_list(user_row["dynamic_focus_json"])
        traits: list[str] = []
        redacted_any = False
        for t in raw_traits:
            rt, ch = _maybe_redact(t, redact_preview=redact_preview)
            redacted_any = redacted_any or ch
            traits.append(rt)

        focus: list[dict[str, Any]] = []
        for item in raw_focus:
            if not isinstance(item, dict) or _norm_project(item.get("project")) in hidden:
                continue
            exp = item.get("expires_at")
            is_exp = exp is not None and int(exp) <= now
            if not include_inactive and is_exp:
                continue
            txt, ch = _maybe_redact(str(item.get("text") or ""), redact_preview=redact_preview)
            redacted_any = redacted_any or ch
            focus.append(
                {
                    "text": txt,
                    "project": _norm_project(item.get("project")),
                    "expires_at": int(exp) if exp is not None else None,
                    "expired": is_exp,
                    "updated_at": int(item["updated_at"]) if item.get("updated_at") is not None else None,
                }
            )
        ev_ids = [str(e) for e in _parse_json_list(user_row["evidence_ids_json"]) if e]
        user_profile = {
            "profile_key": str(user_row["profile_key"]),
            "needs_review": bool(dict(user_row).get("needs_review")),
            "static_traits": traits,
            "dynamic_focus": focus,
            "evidence_ids": ev_ids,
            "updated_by": str(user_row["updated_by"] or "owner"),
            "updated_at": int(user_row["updated_at"] or 0),
            "redacted": redacted_any,
        }

    project_profiles: dict[str, dict[str, Any]] = {}
    for pr in proj_rows:
        slug = str(pr["project"])
        if project_filter and project_filter not in {"global", "__global__"} and slug != project_filter:
            continue
        dname, ch1 = _maybe_redact(str(pr["display_name"] or slug), redact_preview=redact_preview)
        summary, ch2 = _maybe_redact(str(pr["summary"] or ""), redact_preview=redact_preview)
        redacted_p = ch1 or ch2
        tech_notes: list[str] = []
        for note in _parse_json_list(pr["tech_notes_json"]):
            rn, ch = _maybe_redact(str(note), redact_preview=redact_preview)
            redacted_p = redacted_p or ch
            tech_notes.append(rn)
        status_pointers: list[dict[str, str]] = []
        for sp in _parse_json_list(pr["status_pointers_json"]):
            if not isinstance(sp, dict):
                continue
            lbl, c1 = _maybe_redact(str(sp.get("label") or ""), redact_preview=redact_preview)
            how, c2 = _maybe_redact(str(sp.get("how_to_check") or ""), redact_preview=redact_preview)
            redacted_p = redacted_p or c1 or c2
            status_pointers.append({"label": lbl, "how_to_check": how})
        ev_ids = [str(e) for e in _parse_json_list(pr["evidence_ids_json"]) if e]
        parent_proj = (
            str(pr["parent_project"]).strip() or None
            if "parent_project" in set(pr.keys()) and pr["parent_project"]
            else None
        )
        project_profiles[slug] = {
            "project": slug,
            "display_name": dname,
            "parent_project": None if parent_proj in hidden else parent_proj,
            "summary": summary,
            "repos": [_maybe_redact(str(r), redact_preview=redact_preview)[0]
                      for r in _parse_json_list(pr["repos_json"]) if str(r).strip()],
            "domains": [_maybe_redact(str(d), redact_preview=redact_preview)[0]
                        for d in _parse_json_list(pr["domains_json"]) if str(d).strip()],
            "status_pointers": status_pointers,
            "tech_notes": tech_notes,
            "evidence_ids": ev_ids,
            "updated_by": str(pr["updated_by"] or "owner"),
            "needs_review": bool(dict(pr).get("needs_review")),
            "updated_at": int(pr["updated_at"] or 0),
            "redacted": redacted_p,
        }

    children_by_parent: dict[str, list[str]] = {}
    for slug, pdict in project_profiles.items():
        par = pdict.get("parent_project")
        if par and par != slug:
            children_by_parent.setdefault(str(par), []).append(slug)
    for slug, pdict in project_profiles.items():
        pdict["children"] = sorted(children_by_parent.get(slug, []))

    return user_profile, project_profiles


def _summarize_evidence_sources(
    ev_rows: list[sqlite3.Row],
) -> tuple[list[str], dict[str, int], list[dict[str, Any]]]:
    counts: dict[str, int] = {}
    for r in ev_rows:
        src = str(r["source"] or "unknown")
        counts[src] = counts.get(src, 0) + 1
    ordered = sorted(counts.keys(), key=lambda s: (-counts[s], s))
    sources = [
        {"source": src, "label": _label_for_source(src), "count": counts[src]}
        for src in ordered
    ]
    return ordered, counts, sources


def _build_exchange_window(
    target_row: sqlite3.Row,
    ep_siblings: list[sqlite3.Row],
    *,
    context_window: int,
    redact_preview: bool,
) -> list[dict[str, Any]]:
    if context_window <= 0:
        return []

    raw_id = str(target_row["id"])
    target_keys = set(target_row.keys())
    target_sess = str(target_row["session_id"] or "").strip() if "session_id" in target_keys else ""

    siblings = ep_siblings
    if target_sess:
        same_sess = [
            s for s in siblings if str(s["session_id"] or "").strip() == target_sess
        ]
        if any(str(s["id"]) == raw_id for s in same_sess):
            siblings = same_sess

    idx = next((i for i, s in enumerate(siblings) if str(s["id"]) == raw_id), -1)

    def _format_turn(row: sqlite3.Row, role: str) -> dict[str, Any]:
        row_keys = set(row.keys())
        src = str(row["source"] or "unknown")
        title_raw = str(row["title"] or "")
        quote_raw = str(row["body_preview"] or "").replace("\n", " ").strip()[:360]
        title, _ = _maybe_redact(title_raw, redact_preview=redact_preview)
        quote, _ = _maybe_redact(quote_raw, redact_preview=redact_preview)
        return {
            "role": role,
            "raw_id": str(row["id"]),
            "actor": str(row["actor"] or "unknown"),
            "turn_role": str(row["turn_role"] or "") if "turn_role" in row_keys else "",
            "source": src,
            "source_label": _label_for_source(src),
            "t_start": int(row["t_start"] or 0),
            "title": title,
            "quote": quote,
            "privacy_tier": str(row["privacy_tier"] or "local_only"),
        }

    if idx < 0:
        return [_format_turn(target_row, "cited")]

    start = max(0, idx - context_window)
    end = min(len(siblings), idx + context_window + 1)
    turns: list[dict[str, Any]] = []
    for pos in range(start, end):
        role = "cited" if pos == idx else ("prev_context" if pos < idx else "next_context")
        turns.append(_format_turn(siblings[pos], role))
    return turns


_SIBLING_COLS_SQL = (
    "r.id, r.source, r.connector, r.actor, r.t_start, "
    "r.privacy_tier, r.title, "
    "substr(r.body_text, 1, 360) AS body_preview, "
    "json_extract(r.event_json, '$.context.session_id') AS session_id, "
    "json_extract(r.event_json, '$.context.role') AS turn_role"
)
_SIBLING_EQ_TIE_CAP = 64
_SIBLING_UNANCHORED_EP_CAP = 160


def _fetch_episode_siblings_batched(
    conn: sqlite3.Connection,
    episode_ids: list[str],
    *,
    enforce_agent_privacy: bool,
    now: int | None = None,
    anchors: list[tuple[str, str, int, str]] | None = None,
    context_window: int = 3,
) -> dict[str, list[sqlite3.Row]]:
    """Fetch bounded `±k` episode neighbors via `idx_raw_episode_time` (zero full-episode scans)."""
    if not episode_ids and not anchors:
        return {}
    eff_now = now_ms() if now is None else int(now)
    priv_sql = (
        "AND " + _agent_raw_scope_sql(conn, "r", at_ms=eff_now)
        if enforce_agent_privacy
        else ""
    )
    grouped_by_id: dict[str, dict[str, sqlite3.Row]] = defaultdict(dict)

    if anchors:
        k = max(1, int(context_window))
        fetch_k = k + 4
        seen_anchors: set[tuple[str, str, int, str]] = set()
        for ep_id, raw_id, t_anchor, sess_id in anchors:
            if not ep_id:
                continue
            key = (ep_id, raw_id, int(t_anchor), sess_id)
            if key in seen_anchors:
                continue
            seen_anchors.add(key)

            sess_sql = (
                "AND json_extract(r.event_json, '$.context.session_id') = ?"
                if sess_id
                else ""
            )
            sess_params: list[Any] = [sess_id] if sess_id else []

            prev_rows = conn.execute(
                f"""SELECT ? AS ep_id, {_SIBLING_COLS_SQL}
                    FROM raw_events r
                    WHERE r.episode_id = ? AND r.t_start < ? AND r.deleted = 0 {priv_sql} {sess_sql}
                    ORDER BY r.t_start DESC
                    LIMIT ?""",
                [ep_id, ep_id, int(t_anchor), *sess_params, fetch_k],
            ).fetchall()
            eq_rows = conn.execute(
                f"""SELECT ? AS ep_id, {_SIBLING_COLS_SQL}
                    FROM raw_events r
                    WHERE r.episode_id = ? AND r.t_start = ? AND r.deleted = 0 {priv_sql} {sess_sql}
                    LIMIT ?""",
                [ep_id, ep_id, int(t_anchor), *sess_params, _SIBLING_EQ_TIE_CAP],
            ).fetchall()
            next_rows = conn.execute(
                f"""SELECT ? AS ep_id, {_SIBLING_COLS_SQL}
                    FROM raw_events r
                    WHERE r.episode_id = ? AND r.t_start > ? AND r.deleted = 0 {priv_sql} {sess_sql}
                    ORDER BY r.t_start ASC
                    LIMIT ?""",
                [ep_id, ep_id, int(t_anchor), *sess_params, fetch_k],
            ).fetchall()

            anchor_found = any(str(r["id"]) == raw_id for r in eq_rows)
            if not anchor_found:
                # Fallback for curated cross-references stored in episode_events with differing r.episode_id.
                prev_rows = conn.execute(
                    f"""SELECT ee.episode_id AS ep_id, {_SIBLING_COLS_SQL}
                        FROM episode_events ee
                        CROSS JOIN raw_events r ON r.id = ee.raw_id
                        WHERE ee.episode_id = ? AND r.t_start < ? AND r.deleted = 0 {priv_sql} {sess_sql}
                        ORDER BY r.t_start DESC, r.id DESC
                        LIMIT ?""",
                    [ep_id, int(t_anchor), *sess_params, fetch_k],
                ).fetchall()
                eq_rows = conn.execute(
                    f"""SELECT ee.episode_id AS ep_id, {_SIBLING_COLS_SQL}
                        FROM episode_events ee
                        CROSS JOIN raw_events r ON r.id = ee.raw_id
                        WHERE ee.episode_id = ? AND r.t_start = ? AND r.deleted = 0 {priv_sql} {sess_sql}
                        ORDER BY r.id ASC
                        LIMIT ?""",
                    [ep_id, int(t_anchor), *sess_params, _SIBLING_EQ_TIE_CAP],
                ).fetchall()
                next_rows = conn.execute(
                    f"""SELECT ee.episode_id AS ep_id, {_SIBLING_COLS_SQL}
                        FROM episode_events ee
                        CROSS JOIN raw_events r ON r.id = ee.raw_id
                        WHERE ee.episode_id = ? AND r.t_start > ? AND r.deleted = 0 {priv_sql} {sess_sql}
                        ORDER BY r.t_start ASC, r.id ASC
                        LIMIT ?""",
                    [ep_id, int(t_anchor), *sess_params, fetch_k],
                ).fetchall()

            bucket = grouped_by_id[ep_id]
            for r in (*prev_rows, *eq_rows, *next_rows):
                bucket[str(r["id"])] = r
    else:
        row_cap = max(_SIBLING_UNANCHORED_EP_CAP, max(1, int(context_window)) * 20)
        for ep_id in dict.fromkeys(ep for ep in episode_ids if ep):
            rows = conn.execute(
                f"""SELECT ? AS ep_id, {_SIBLING_COLS_SQL}
                    FROM raw_events r
                    WHERE r.episode_id = ? AND r.deleted = 0 {priv_sql}
                    ORDER BY r.t_start ASC
                    LIMIT ?""",
                (ep_id, ep_id, row_cap),
            ).fetchall()
            if not rows:
                rows = conn.execute(
                    f"""SELECT ee.episode_id AS ep_id, {_SIBLING_COLS_SQL}
                        FROM episode_events ee
                        CROSS JOIN raw_events r ON r.id = ee.raw_id
                        WHERE ee.episode_id = ? AND r.deleted = 0 {priv_sql}
                        ORDER BY r.t_start ASC, r.id ASC
                        LIMIT ?""",
                    (ep_id, row_cap),
                ).fetchall()
            bucket = grouped_by_id[ep_id]
            for r in rows:
                bucket[str(r["id"])] = r

    grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for ep_id, by_id in grouped_by_id.items():
        grouped[ep_id] = sorted(
            by_id.values(), key=lambda r: (int(r["t_start"] or 0), str(r["id"]))
        )
    return grouped


def _compute_dormancy_fields(
    *,
    active: bool,
    procedural: bool,
    created_at: int,
    updated_at: int,
    last_used_at: int | None,
    has_last_used_col: bool,
    now: int,
) -> tuple[int, bool]:
    """Compute `(days_unused, is_dormant)` for a serialized memory or decision item."""
    last_activity = max(int(last_used_at or 0), int(updated_at or 0), int(created_at or 0))
    if last_activity > 0 and now > last_activity:
        days_unused = int((now - last_activity) // _MS_PER_DAY)
    else:
        days_unused = 0

    threshold_ms = _DORMANT_THRESHOLD_DAYS * _MS_PER_DAY
    created_old_enough = created_at > 0 and (now - created_at) >= threshold_ms
    if has_last_used_col:
        effective_last_used = last_used_at
    else:
        effective_last_used = (
            updated_at
            if (updated_at > 0 and created_at > 0 and (updated_at - created_at) > 1000)
            else None
        )
    last_used_stale = effective_last_used is None or (now - effective_last_used) >= threshold_ms
    is_dormant = bool(active and not procedural and created_old_enough and last_used_stale)
    return days_unused, is_dormant


def _atlas_projection(cols: set[str], *, decision: bool, metadata_only: bool) -> str:
    """Columns for sorting, active totals and facets. Keep payloads out of the sort.

    Match _compute_dormancy_fields, including its fallback for pre-usage schemas.
    Manual dismissals are overlaid after this query in the same request.
    """
    # Both metadata cursors feed the same positional scan. Keep the original
    # truthy timestamp fallback (including updated_at=0) for paged ranking.
    fallback = "valid_at, 0" if decision else "0"
    recency = f"COALESCE(NULLIF(updated_at, 0), NULLIF(created_at, 0), {fallback})"
    detail = "superseded_by" if decision else "kind"
    projection = f"id, project, privacy_tier, {recency}, {detail}"
    dormant = ["created_at > 0", "created_at <= :cutoff"]
    if "last_used_at" in cols:
        dormant.append("(last_used_at IS NULL OR last_used_at <= :cutoff)")
    else:
        dormant.append("(updated_at IS NULL OR updated_at <= created_at + 1000 OR updated_at <= :cutoff)")
    if decision:
        inactive = "COALESCE(NULLIF(status, ''), 'active') != 'active'"
    else:
        inactive = "COALESCE(deleted, 0) != 0"
        if "expires_at" in cols:
            inactive += " OR (expires_at IS NOT NULL AND expires_at <= :now)"
        if "decayed" in cols:
            inactive += " OR COALESCE(decayed, 0) != 0"
        dormant.append("COALESCE(kind, '') != 'procedure'")
        if "procedural" in cols:
            dormant.append("COALESCE(procedural, 0) = 0")
    payload = projection if metadata_only else "*"
    return f"{payload}, ({inactive}) AS _inactive, ({' AND '.join(dormant)}) AS _dormant"


def _atlas_source_facets(
    conn: sqlite3.Connection,
    memory_ids: list[str],
    decision_ids: list[str],
    *,
    agent: bool,
    now: int | None = None,
) -> dict[str, int]:
    """Count each matching artifact once per source, independent of the requested page."""
    eff_now = now_ms() if now is None else int(now)
    visibility = "AND " + _agent_raw_scope_sql(conn, "r", at_ms=eff_now) if agent else ""
    counts: dict[str, int] = {}
    for family, ids in (("memory", memory_ids), ("decision", decision_ids)):
        if not ids:
            continue
        # Drive the two indexed lookups from the exact post-filter IDs. A single
        # JSON parameter avoids materializing and sorting a large IN list per batch.
        for source, count in conn.execute(
            f"""SELECT r.source, COUNT(DISTINCT matched.key)
                  FROM json_each(?) AS matched
                  CROSS JOIN {family}_evidence e ON e.{family}_id = matched.value
                  CROSS JOIN raw_events r ON r.id = e.raw_id
                 WHERE r.deleted = 0 {visibility}
                 GROUP BY r.source""",
            (json.dumps(ids),),
        ):
            key = source or "unknown"
            counts[key] = counts.get(key, 0) + count
    return counts


def _atlas_page_rows(
    conn: sqlite3.Connection,
    table: Literal["memories", "decisions"],
    ids: list[str],
    *,
    order_by: str = "",
) -> list[sqlite3.Row]:
    """Hydrate only the visible page, retaining explicit sort order in one read transaction."""
    if ids and order_by:
        return conn.execute(
            f"SELECT * FROM {table} WHERE id IN (SELECT value FROM json_each(?)) {order_by}",
            (json.dumps(ids),),
        ).fetchall()
    rows = _batched_fetch(conn, f"SELECT * FROM {table} WHERE id IN ({{ph}})", ids)
    by_id = {str(r["id"]): r for r in rows}
    return [by_id[item_id] for item_id in ids]


def _clear_dismiss_adjudication_if_needed(
    root: Path,
    *,
    target_kind: str,
    target_id: str,
    project: str | None,
    ts: int,
) -> bool:
    """Append a non-dismiss adjudication when waking an item previously archived via feedback."""
    adjs = _load_adjudications(root)
    fb = adjs.get(f"{target_kind}:{target_id}")
    if not fb or fb["verdict"] not in _DISMISS_VERDICTS:
        return False
    record = {
        "target_kind": target_kind,
        "target_id": target_id,
        "verdict": "accurate",
        "note": "restored",
        "project": project,
        "snapshot_summary": "",
        "recorded_at_ms": ts,
    }
    append_adjudication_record_safe(root, record)
    return True


def _serialize_memory_item(
    row: sqlite3.Row | dict[str, Any],
    m_keys: set[str],
    *,
    now: int,
    ev_rows: list[sqlite3.Row],
    episode_ids: list[str],
    shared_evidence_count: int,
    shared_artifact_count: int,
    feedback: dict[str, Any] | None,
    redact_preview: bool,
    search_text: bool = False,
) -> tuple[dict[str, Any], str]:
    mem_id = str(row["id"])
    kind = str(row["kind"] or "fact")
    kind_meta = _MEM_KIND_META.get(kind, {"label": kind, "desc": ""})
    proj = _norm_project(row["project"])
    expires_at_raw = _row_val(row, m_keys, "expires_at")
    expires_at = int(expires_at_raw) if expires_at_raw is not None else None
    scope = str(_row_val(row, m_keys, "scope") or ("ephemeral" if expires_at else ("project" if proj else "global")))
    scope_label, expiry_label = _scope_display(scope=scope, project=proj, expires_at=expires_at, now=now)

    is_deleted = bool(row["deleted"])
    is_expired = bool(expires_at is not None and expires_at <= now)
    is_decayed = bool(_row_val(row, m_keys, "decayed", 0))
    needs_review = bool(row["needs_review"])
    is_dismissed = bool(feedback and feedback["verdict"] in _DISMISS_VERDICTS)
    is_active = not (is_deleted or is_expired or is_decayed or is_dismissed)

    if is_deleted:
        status = "deleted"
    elif is_expired:
        status = "expired"
    elif is_decayed:
        status = "decayed"
    elif needs_review:
        status = "needs_review"
    else:
        status = "active"

    title, ch_t = _maybe_redact(str(row["title"] or "记忆条目"), redact_preview=redact_preview)
    body, ch_b = _maybe_redact(str(row["body"] or ""), redact_preview=redact_preview)
    decay_reason, ch_d = _maybe_redact(
        str(_row_val(row, m_keys, "decay_reason", "") or ""), redact_preview=redact_preview
    )
    fb_out, ch_fb = _redact_feedback(feedback, redact_preview=redact_preview)
    redacted_any = ch_t or ch_b or ch_d or ch_fb

    ev_sources, ev_source_counts, sources_list = _summarize_evidence_sources(ev_rows)
    raw_tags = _parse_tags_json(row["tags_json"])
    tags: list[str] = []
    for tag in raw_tags:
        r_tag, ch_tag = _maybe_redact(tag, redact_preview=redact_preview)
        redacted_any = redacted_any or ch_tag
        tags.append(r_tag)
    privacy_tier = str(row["privacy_tier"] or "local_only")
    trust_level = str(_row_val(row, m_keys, "trust_level", "user_direct") or "user_direct")
    procedural = bool(_row_val(row, m_keys, "procedural", 0)) or kind == "procedure"
    last_used_raw = _row_val(row, m_keys, "last_used_at")
    decayed_at_raw = _row_val(row, m_keys, "decayed_at")
    proc_at_raw = _row_val(row, m_keys, "procedural_promoted_at")

    # Build post-redaction search haystack so `q` cannot act as an oracle on redacted PII.
    haystack = ""
    if search_text:
        ev_snippets: list[str] = []
        for r in ev_rows:
            et, _ = _maybe_redact(str(r["title"] or ""), redact_preview=redact_preview)
            es, _ = _maybe_redact(str(r["snippet"] or ""), redact_preview=redact_preview)
            ev_snippets.append(f"{et} {es}")
        haystack = " ".join(
            [title, body, proj or "global", kind, kind_meta["label"], " ".join(tags), " ".join(ev_sources), *ev_snippets]
        ).casefold()

    created_at_val = int(row["created_at"] or 0)
    updated_at_val = int(row["updated_at"] or row["created_at"] or 0)
    last_used_val = int(last_used_raw) if last_used_raw is not None else None
    days_unused, is_dormant = _compute_dormancy_fields(
        active=is_active,
        procedural=procedural,
        created_at=created_at_val,
        updated_at=updated_at_val,
        last_used_at=last_used_val,
        has_last_used_col="last_used_at" in m_keys,
        now=now,
    )

    item = {
        "id": mem_id,
        "artifact_type": "memory",
        "kind": kind,
        "kind_label": kind_meta["label"],
        "title": title,
        "body": body,
        "project": proj,
        "scope": scope,
        "scope_label": scope_label,
        "expiry_label": expiry_label,
        "privacy_tier": privacy_tier,
        "privacy_label": _PRIVACY_LABELS.get(privacy_tier, privacy_tier),
        "trust_level": trust_level,
        "origin": str(row["origin"] or "curated"),
        "tags": tags,
        "curated_by": str(row["curated_by"] or ""),
        "revision": int(row["revision"] or 1),
        "created_at": created_at_val,
        "updated_at": updated_at_val,
        "usage_count": int(_row_val(row, m_keys, "usage_count", 0) or 0),
        "last_used_at": last_used_val,
        "days_unused": days_unused,
        "is_dormant": is_dormant,
        "expires_at": expires_at,
        "expired": is_expired,
        "decayed": is_decayed,
        "decay_reason": decay_reason,
        "decayed_at": int(decayed_at_raw) if decayed_at_raw is not None else None,
        "procedural": procedural,
        "procedural_promoted_at": int(proc_at_raw) if proc_at_raw is not None else None,
        "needs_review": needs_review,
        "manual_edited": bool(_row_val(row, m_keys, "manual_edited", 0)),
        "deleted": is_deleted,
        "active": is_active,
        "status": status,
        "status_label": _STATUS_LABELS.get(status, status),
        "evidence_count": len(ev_rows),
        "evidence_ids": [str(r["raw_id"]) for r in ev_rows],
        "evidence_sources": ev_sources,
        "evidence_source_counts": ev_source_counts,
        "sources": sources_list,
        "shared_evidence_count": shared_evidence_count,
        "shared_artifact_count": shared_artifact_count,
        "episode_ids": episode_ids,
        "feedback": fb_out,
        "redacted": redacted_any,
    }
    return item, haystack


def _serialize_decision_item(
    row: sqlite3.Row | dict[str, Any],
    d_keys: set[str],
    *,
    now: int,
    ev_rows: list[sqlite3.Row],
    episode_ids: list[str],
    shared_evidence_count: int,
    shared_artifact_count: int,
    supersedes: list[str],
    feedback: dict[str, Any] | None,
    redact_preview: bool,
    search_text: bool = False,
) -> tuple[dict[str, Any], str]:
    dec_id = str(row["id"])
    proj = _norm_project(row["project"])
    scope = "project" if proj else "global"
    scope_label, _ = _scope_display(scope=scope, project=proj, expires_at=None, now=now)
    status = str(row["status"] or "active")
    is_dismissed = bool(feedback and feedback["verdict"] in _DISMISS_VERDICTS)
    is_active = status == "active" and not is_dismissed

    topic, ch_t = _maybe_redact(str(row["topic"] or "决策记录"), redact_preview=redact_preview)
    statement, ch_s = _maybe_redact(str(row["statement"] or ""), redact_preview=redact_preview)
    fb_out, ch_fb = _redact_feedback(feedback, redact_preview=redact_preview)
    redacted_any = ch_t or ch_s or ch_fb

    ev_sources, ev_source_counts, sources_list = _summarize_evidence_sources(ev_rows)
    privacy_tier = str(row["privacy_tier"] or "local_only")
    trust_level = str(_row_val(row, d_keys, "trust_level", "user_direct") or "user_direct")
    invalid_raw = row["invalid_at"]

    haystack = ""
    if search_text:
        ev_snippets: list[str] = []
        for r in ev_rows:
            et, _ = _maybe_redact(str(r["title"] or ""), redact_preview=redact_preview)
            es, _ = _maybe_redact(str(r["snippet"] or ""), redact_preview=redact_preview)
            ev_snippets.append(f"{et} {es}")
        haystack = " ".join(
            [topic, statement, proj or "global", "decision", "决策", " ".join(ev_sources), *ev_snippets]
        ).casefold()

    created_at_val = int(row["created_at"] or 0)
    updated_at_val = int(row["updated_at"] or row["created_at"] or row["valid_at"] or 0)
    dec_usage_count = int(_row_val(row, d_keys, "usage_count", 0) or 0)
    dec_last_used_raw = _row_val(row, d_keys, "last_used_at")
    dec_last_used_val = int(dec_last_used_raw) if dec_last_used_raw is not None else None
    dec_days_unused, dec_is_dormant = _compute_dormancy_fields(
        active=is_active,
        procedural=False,
        created_at=created_at_val,
        updated_at=updated_at_val,
        last_used_at=dec_last_used_val,
        has_last_used_col="last_used_at" in d_keys,
        now=now,
    )

    item = {
        "id": dec_id,
        "artifact_type": "decision",
        "kind": "decision",
        "kind_label": _MEM_KIND_META["decision"]["label"],
        "topic": topic,
        "title": topic,
        "statement": statement,
        "body": statement,
        "project": proj,
        "scope": scope,
        "scope_label": scope_label,
        "status": status,
        "status_label": _STATUS_LABELS.get(status, status),
        "active": is_active,
        "authority": str(row["authority"] or "observed"),
        "confidence": float(row["confidence"] or 0.0),
        "valid_at": int(row["valid_at"] or 0),
        "invalid_at": int(invalid_raw) if invalid_raw is not None else None,
        "superseded_by": str(row["superseded_by"]) if row["superseded_by"] else None,
        "supersedes": supersedes,
        "privacy_tier": privacy_tier,
        "privacy_label": _PRIVACY_LABELS.get(privacy_tier, privacy_tier),
        "trust_level": trust_level,
        "curated_by": str(row["curated_by"] or ""),
        "revision": int(row["revision"] or 1),
        "created_at": created_at_val,
        "updated_at": updated_at_val,
        "usage_count": dec_usage_count,
        "last_used_at": dec_last_used_val,
        "days_unused": dec_days_unused,
        "is_dormant": dec_is_dormant,
        "procedural": False,
        "evidence_count": len(ev_rows),
        "evidence_ids": [str(r["raw_id"]) for r in ev_rows],
        "evidence_sources": ev_sources,
        "evidence_source_counts": ev_source_counts,
        "sources": sources_list,
        "shared_evidence_count": shared_evidence_count,
        "shared_artifact_count": shared_artifact_count,
        "episode_ids": episode_ids,
        "feedback": fb_out,
        "redacted": redacted_any,
    }
    return item, haystack


def _build_supersession_chain(
    conn: sqlite3.Connection,
    target_row: sqlite3.Row,
    *,
    enforce_agent_privacy: bool,
    redact_preview: bool,
    now: int | None = None,
) -> list[dict[str, Any]]:
    eff_now = now_ms() if now is None else int(now)
    priv_sql = (
        f"AND privacy_tier != 'local_only' AND {evidence_sql('decision', at_ms=eff_now)}"
        if enforce_agent_privacy
        else ""
    )
    target_id = str(target_row["id"])
    visited: set[str] = {target_id}

    # Walk backwards (predecessors pointing to current via superseded_by)
    predecessors: list[sqlite3.Row] = []
    cur_id = target_id
    for _ in range(_MAX_CHAIN_HOPS):
        prev = conn.execute(
            f"SELECT * FROM decisions WHERE superseded_by = ? {priv_sql} ORDER BY valid_at ASC, id ASC LIMIT 1",
            (cur_id,),
        ).fetchone()
        if prev is None or str(prev["id"]) in visited:
            break
        visited.add(str(prev["id"]))
        predecessors.append(prev)
        cur_id = str(prev["id"])
    predecessors.reverse()

    # Walk forwards (successors via superseded_by)
    successors: list[sqlite3.Row] = []
    next_id = str(target_row["superseded_by"] or "").strip()
    for _ in range(_MAX_CHAIN_HOPS):
        if not next_id or next_id in visited:
            break
        nxt = conn.execute(
            f"SELECT * FROM decisions WHERE id = ? {priv_sql}",
            (next_id,),
        ).fetchone()
        if nxt is None:
            break
        visited.add(str(nxt["id"]))
        successors.append(nxt)
        next_id = str(nxt["superseded_by"] or "").strip()

    if not predecessors and not successors:
        return []

    def _fmt(row: sqlite3.Row, relation: str) -> dict[str, Any]:
        topic, _ = _maybe_redact(str(row["topic"] or ""), redact_preview=redact_preview)
        stmt, _ = _maybe_redact(str(row["statement"] or ""), redact_preview=redact_preview)
        status = str(row["status"] or "active")
        return {
            "id": str(row["id"]),
            "topic": topic,
            "title": topic,
            "statement": stmt,
            "status": status,
            "status_label": _STATUS_LABELS.get(status, status),
            "authority": str(row["authority"] or "observed"),
            "valid_at": int(row["valid_at"] or 0),
            "invalid_at": int(row["invalid_at"]) if row["invalid_at"] is not None else None,
            "superseded_by": str(row["superseded_by"]) if row["superseded_by"] else None,
            "privacy_tier": str(row["privacy_tier"] or "local_only"),
            "relation": relation,
            "is_current": relation == "current",
        }

    chain = [_fmt(r, "predecessor") for r in predecessors]
    chain.append(_fmt(target_row, "current"))
    chain.extend(_fmt(r, "successor") for r in successors)
    return chain


def _require_legacy(store: HubStore) -> None:
    if markdown_active(store):
        raise HTTPException(409, "记忆库已切换，请刷新后重新核对。")


@contextlib.contextmanager
def _legacy_read(store: HubStore):
    with store._tx(False) as conn:
        _require_legacy(store)
        yield conn
        _require_legacy(store)


def build_memory_atlas_router(*, store: HubStore, root: Path) -> APIRouter:
    """Create the Memory Atlas & Deep Provenance APIRouter."""
    from .workbench_md_atlas import markdown_view

    class OwnerRoute(APIRoute):
        legacy_only = False

        def get_route_handler(self):
            handle = super().get_route_handler()

            async def checked(request: Request):
                # The SQL review snapshots and confirmation tokens expire at cutover.
                started = markdown_active(store)
                if self.legacy_only and started:
                    raise HTTPException(409, "记忆库已切换，请刷新后重新核对。")
                response = await handle(request)
                if started != markdown_active(store):
                    raise HTTPException(409, "记忆库已切换，请刷新后重新核对。")
                response.headers["Cache-Control"] = "no-store"
                return response

            return checked

    class LegacyReviewRoute(OwnerRoute):
        legacy_only = True

    router = APIRouter(tags=["memory-atlas"], route_class=OwnerRoute)
    reviews = APIRouter(route_class=LegacyReviewRoute)
    register_profile_review(reviews, store)
    register_proposal_review(reviews, store)
    router.include_router(reviews)
    root_path = Path(root).expanduser()

    # IMPORTANT (LESSONS.md L3): Static `/api/memory/atlas` and `/api/memory/graph` MUST be registered BEFORE `/api/memory/provenance/{target_id}`.
    @router.get("/api/memory/atlas")
    def get_memory_atlas(
        privacy: Literal["all", "agent", "shareable", "local_only"] = Query(default="all"),
        redact_preview: bool = Query(default=False),
        include_inactive: bool = Query(default=False),
        project: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        source: str | None = Query(default=None),
        q: str = Query(default=""),
        limit: int = Query(default=500, ge=1, le=2000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        now = now_ms()
        norm_privacy = _normalize_privacy(privacy)
        enforce_agent_privacy = norm_privacy == "agent" or bool(redact_preview)
        proj_filter = (project or "").strip() or None
        kind_filter = (kind or "").strip().lower() or None
        source_filter = (source or "").strip() or None
        query_tokens = [tok for tok in q.strip().casefold().split() if tok]
        if markdown_active(store):
            with markdown_view(
                store, norm_privacy, redact_preview, t0,
                project=proj_filter, kind=kind_filter, source=source_filter, q=q,
            ) as view:
                return view.atlas(limit, offset)
        adjs = _load_adjudications(root_path)

        with _legacy_read(store) as conn:
            user_profile, project_profiles = _load_profiles(
                conn,
                now=now,
                include_inactive=include_inactive,
                enforce_agent_privacy=enforce_agent_privacy,
                redact_preview=redact_preview,
                project_filter=proj_filter,
            )

            m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            d_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(decisions)").fetchall()}

            fast_page_path = not source_filter and not query_tokens
            timing = {"now": now, "cutoff": now - _DORMANT_THRESHOLD_DAYS * _MS_PER_DAY}
            memory_order = ""

            # Impossible intersection: asking specifically for `local_only` while forcing Agent redaction.
            if norm_privacy == "local_only" and redact_preview:
                mem_rows_all: Iterable[sqlite3.Row | tuple] = ()
                dec_rows_all: Iterable[sqlite3.Row | tuple] = ()
            else:
                mem_where: list[str] = [f"NOT {PROPOSAL_SQL}"]
                if enforce_agent_privacy:
                    mem_where.append("privacy_tier != 'local_only'")
                    mem_where.append("needs_review = 0")
                    mem_where.append(evidence_sql("memory", at_ms=now))
                elif norm_privacy == "local_only":
                    mem_where.append("privacy_tier = 'local_only'")

                order_parts: list[str] = []
                if "procedural" in m_cols:
                    order_parts.append(
                        "(CASE WHEN COALESCE(procedural, 0) != 0 OR COALESCE(kind, '') = 'procedure' THEN 1 ELSE 0 END) DESC"
                    )
                else:
                    order_parts.append("(CASE WHEN COALESCE(kind, '') = 'procedure' THEN 1 ELSE 0 END) DESC")
                if "usage_count" in m_cols:
                    order_parts.append("COALESCE(usage_count, 0) DESC")
                order_parts.append("COALESCE(updated_at, created_at, 0) DESC")
                order_parts.append("id ASC")
                memory_order = "ORDER BY " + ", ".join(order_parts)

                mem_projection = _atlas_projection(m_cols, decision=False, metadata_only=fast_page_path)
                mem_cursor, dec_cursor = conn.cursor(), conn.cursor()
                if fast_page_path:
                    mem_cursor.row_factory = dec_cursor.row_factory = None
                # Only unpaged results use procedural/usage ordering. Apply it
                # at hydration, once we know the page covers all the matches.
                mem_rows_all = mem_cursor.execute(
                    f"SELECT {mem_projection} FROM memories WHERE {' AND '.join(mem_where)} "
                    f"{'' if fast_page_path else memory_order}",
                    timing,
                )

                dec_where: list[str] = ["1=1"]
                if enforce_agent_privacy:
                    dec_where.append("privacy_tier != 'local_only'")
                    dec_where.append(evidence_sql("decision", at_ms=now))
                elif norm_privacy == "local_only":
                    dec_where.append("privacy_tier = 'local_only'")

                dec_projection = _atlas_projection(d_cols, decision=True, metadata_only=fast_page_path)
                # This order also controls the supersedes list, including its off-page entries.
                dec_rows_all = dec_cursor.execute(
                    f"SELECT {dec_projection} FROM decisions WHERE {' AND '.join(dec_where)} "
                    "ORDER BY COALESCE(updated_at, created_at, valid_at, 0) DESC, id ASC",
                    timing,
                )

            proposals: list[str] = []
            if not enforce_agent_privacy:
                # Independent of the page or search query. Only return opaque IDs.
                for candidate in conn.execute(
                    f"""SELECT id, project, privacy_tier FROM memories
                          WHERE deleted=0 AND needs_review=1 AND {PROPOSAL_SQL}
                          ORDER BY created_at, id"""
                ):
                    if norm_privacy == "local_only" and candidate["privacy_tier"] != "local_only":
                        continue
                    project_key = _norm_project(candidate["project"]) or "__global__"
                    if not proj_filter or project_key == proj_filter:
                        proposals.append(candidate["id"])

            # Stream visible metadata once. Keeping every Row and its Python sort
            # key alive until the response is serialized made large pages GC-heavy.
            by_project: dict[str, int] = {}
            by_kind: dict[str, int] = {}
            by_privacy: dict[str, int] = {}
            combined_meta: list[tuple[bool, int, str, bool]] = []
            supersedes_map: dict[str, list[str]] = defaultdict(list)
            all_cm_ids: list[str] = []
            all_cd_ids: list[str] = []
            kept_mem_id_set: set[str] = set()
            kept_dec_id_set: set[str] = set()
            cand_mems: list[sqlite3.Row] = []
            cand_decs: list[sqlite3.Row] = []

            def _scan(
                rows: Iterable[sqlite3.Row | tuple],
                *,
                decision: bool,
                kept: set[str],
                matching: list[str],
                payloads: list[sqlite3.Row],
            ) -> tuple[int, int, int]:
                active = inactive = dormant = 0
                art = "decision" if decision else "memory"
                for row in rows:
                    if isinstance(row, tuple):
                        key, project, tier, ts, detail, hidden, is_dormant = row
                    else:
                        key, project, tier = row["id"], row["project"], row["privacy_tier"]
                        detail = row["superseded_by" if decision else "kind"]
                        hidden, is_dormant = row["_inactive"], row["_dormant"]
                    if decision:
                        successor = str(detail or "").strip()
                        if successor:
                            supersedes_map[successor].append(key)
                    fb = adjs.get(f"{art}:{key}") if adjs else None
                    hidden = bool(hidden or (fb and fb["verdict"] in _DISMISS_VERDICTS))
                    if hidden:
                        inactive += 1
                        if not include_inactive:
                            continue
                    else:
                        active += 1
                        dormant += is_dormant
                    # A sibling can share evidence across projects or kinds.
                    # Count it only if allowed by the same privacy and status gates.
                    if fast_page_path:
                        kept.add(key)
                    proj = _norm_project(project)
                    if proj_filter in {"global", "__global__"}:
                        if proj is not None:
                            continue
                    elif proj_filter and proj_filter != proj:
                        continue
                    rk = "decision" if decision else detail or "fact"
                    if kind_filter in {"decision", "memory"}:
                        if kind_filter != art:
                            continue
                    elif kind_filter and kind_filter != "all" and kind_filter != rk:
                        continue
                    if isinstance(row, sqlite3.Row):
                        payloads.append(row)
                        continue
                    matching.append(key)
                    pk = proj or "global"
                    by_project[pk] = by_project.get(pk, 0) + 1
                    by_kind[rk] = by_kind.get(rk, 0) + 1
                    pt = tier or "local_only"
                    by_privacy[pt] = by_privacy.get(pt, 0) + 1
                    combined_meta.append((hidden, -ts, key, decision))
                return active, inactive, dormant

            active_mem_count, inactive_mem_count, dormant_mem_count = _scan(
                mem_rows_all, decision=False, kept=kept_mem_id_set, matching=all_cm_ids, payloads=cand_mems
            )
            active_dec_count, inactive_dec_count, dormant_dec_count = _scan(
                dec_rows_all, decision=True, kept=kept_dec_id_set, matching=all_cd_ids, payloads=cand_decs
            )

            ev_priv_sql = (
                "AND " + _agent_raw_scope_sql(conn, "r", at_ms=now)
                if enforce_agent_privacy
                else ""
            )
            ep_priv_sql = (
                "AND " + episode_scope_sql(at_ms=now) if enforce_agent_privacy else ""
            )

            def _fetch_page_evidence_and_episodes(
                page_m_ids: list[str], page_d_ids: list[str]
            ) -> tuple[
                dict[str, list[sqlite3.Row]],
                dict[str, list[sqlite3.Row]],
                dict[str, sqlite3.Row],
                dict[str, list[str]],
                dict[str, sqlite3.Row],
            ]:
                m_ev_rows = _batched_fetch(
                    conn,
                    f"""SELECT me.memory_id AS owner_id,
                               r.id AS raw_id, r.source, r.connector, r.kind, r.t_start,
                               r.privacy_tier, r.episode_id, r.title,
                               substr(r.body_text, 1, 180) AS snippet,
                               {_VOICE_VERIFY_COLS_SQL}
                        FROM memory_evidence me
                        JOIN raw_events r ON r.id = me.raw_id
                        WHERE me.memory_id IN ({{ph}}) AND r.deleted = 0 {ev_priv_sql}
                        ORDER BY me.memory_id, r.t_start DESC, r.id ASC""",
                    page_m_ids,
                )
                d_ev_rows = _batched_fetch(
                    conn,
                    f"""SELECT de.decision_id AS owner_id,
                               r.id AS raw_id, r.source, r.connector, r.kind, r.t_start,
                               r.privacy_tier, r.episode_id, r.title,
                               substr(r.body_text, 1, 180) AS snippet,
                               {_VOICE_VERIFY_COLS_SQL}
                        FROM decision_evidence de
                        JOIN raw_events r ON r.id = de.raw_id
                        WHERE de.decision_id IN ({{ph}}) AND r.deleted = 0 {ev_priv_sql}
                        ORDER BY de.decision_id, r.t_start DESC, r.id ASC""",
                    page_d_ids,
                )
                m_map: dict[str, list[sqlite3.Row]] = defaultdict(list)
                d_map: dict[str, list[sqlite3.Row]] = defaultdict(list)
                raw_rows: dict[str, sqlite3.Row] = {}
                raw_direct_ep: dict[str, str] = {}
                for r in m_ev_rows:
                    rid = str(r["raw_id"])
                    m_map[str(r["owner_id"])].append(r)
                    raw_rows[rid] = r
                    if r["episode_id"]:
                        raw_direct_ep[rid] = str(r["episode_id"])
                for r in d_ev_rows:
                    rid = str(r["raw_id"])
                    d_map[str(r["owner_id"])].append(r)
                    raw_rows[rid] = r
                    if r["episode_id"]:
                        raw_direct_ep[rid] = str(r["episode_id"])

                ep_ev_rows = _batched_fetch(
                    conn,
                    "SELECT raw_id, episode_id FROM episode_events WHERE raw_id IN ({ph}) ORDER BY raw_id, episode_id",
                    sorted(raw_rows.keys()),
                )
                r2ep: dict[str, list[str]] = defaultdict(list)
                for rid, dep in raw_direct_ep.items():
                    r2ep[rid].append(dep)
                for r in ep_ev_rows:
                    rid = str(r["raw_id"])
                    ep_id = str(r["episode_id"])
                    if ep_id not in r2ep[rid]:
                        r2ep[rid].append(ep_id)

                cand_ep_ids = sorted({ep_id for eps in r2ep.values() for ep_id in eps})
                ep_rows = _batched_fetch(
                    conn,
                    f"""SELECT id, title, summary, project, primary_source,
                               t_start, t_end, status, privacy_tier
                        FROM episodes WHERE id IN ({{ph}}) {ep_priv_sql}""",
                    cand_ep_ids,
                )
                ep_meta: dict[str, sqlite3.Row] = {str(e["id"]): e for e in ep_rows}
                if enforce_agent_privacy:
                    allowed_ep_set = set(ep_meta.keys())
                    for rid in list(r2ep.keys()):
                        r2ep[rid] = [ep_id for ep_id in r2ep[rid] if ep_id in allowed_ep_set]
                return m_map, d_map, raw_rows, r2ep, ep_meta

            by_source: dict[str, int] = {}
            seen_sources: set[str] = set()

            if fast_page_path:
                total_matched = len(combined_meta)
                is_paginated_subset = offset > 0 or total_matched > limit
                if is_paginated_subset:
                    # An exact tie belongs to the memory first, as in the
                    # unpaginated SQL order. Tuple sorting needs no extra keys.
                    combined_meta.sort()
                    page_entries = combined_meta[offset : offset + limit]
                    page_mem_ids = [pk for _, _, pk, decision in page_entries if not decision]
                    page_dec_ids = [pk for _, _, pk, decision in page_entries if decision]
                else:
                    page_mem_ids, page_dec_ids = all_cm_ids, all_cd_ids
                combined_meta.clear()
                page_mem_rows = _atlas_page_rows(
                    conn, "memories", page_mem_ids, order_by="" if is_paginated_subset else memory_order
                )
                page_dec_rows = _atlas_page_rows(conn, "decisions", page_dec_ids)
                mem_ev_map, dec_ev_map, page_raw_rows, raw_to_episodes, ep_meta_map = (
                    _fetch_page_evidence_and_episodes(page_mem_ids, page_dec_ids)
                )

                # Build shared-evidence owner map (in-memory for unpaginated small sets; indexed SQL for paginated slices)
                raw_to_owners: dict[str, set[tuple[str, str]]] = defaultdict(set)
                ep_to_owners: dict[str, set[tuple[str, str]]] = defaultdict(set)
                page_mem_ep_ids: dict[str, list[str]] = {}
                page_dec_ep_ids: dict[str, list[str]] = {}

                for m in page_mem_rows:
                    mid = str(m["id"])
                    owner = ("memory", mid)
                    ep_list: list[str] = []
                    seen_ep: set[str] = set()
                    for r in mem_ev_map.get(mid, []):
                        rid = str(r["raw_id"])
                        raw_to_owners[rid].add(owner)
                        for ep_id in raw_to_episodes.get(rid, []):
                            ep_to_owners[ep_id].add(owner)
                            if ep_id not in seen_ep:
                                seen_ep.add(ep_id)
                                ep_list.append(ep_id)
                    page_mem_ep_ids[mid] = ep_list

                for d in page_dec_rows:
                    did = str(d["id"])
                    owner = ("decision", did)
                    ep_list = []
                    seen_ep = set()
                    for r in dec_ev_map.get(did, []):
                        rid = str(r["raw_id"])
                        raw_to_owners[rid].add(owner)
                        for ep_id in raw_to_episodes.get(rid, []):
                            ep_to_owners[ep_id].add(owner)
                            if ep_id not in seen_ep:
                                seen_ep.add(ep_id)
                                ep_list.append(ep_id)
                    page_dec_ep_ids[did] = ep_list

                if is_paginated_subset:
                    # Enrich shared-evidence counts across ALL kept visible items via idx_mem_ev_raw / idx_dec_ev_raw
                    p_raw_list = sorted(page_raw_rows.keys())
                    if p_raw_list:
                        for sr in _batched_fetch(
                            conn,
                            "SELECT raw_id, memory_id FROM memory_evidence WHERE raw_id IN ({ph})",
                            p_raw_list,
                        ):
                            mid = str(sr["memory_id"])
                            if mid in kept_mem_id_set:
                                raw_to_owners[str(sr["raw_id"])].add(("memory", mid))
                        for sr in _batched_fetch(
                            conn,
                            "SELECT raw_id, decision_id FROM decision_evidence WHERE raw_id IN ({ph})",
                            p_raw_list,
                        ):
                            did = str(sr["decision_id"])
                            if did in kept_dec_id_set:
                                raw_to_owners[str(sr["raw_id"])].add(("decision", did))
                    by_source = _atlas_source_facets(
                        conn, all_cm_ids, all_cd_ids, agent=enforce_agent_privacy, now=now
                    )
                    seen_sources.update(by_source)

                def _page_shared_counts(
                    owner: tuple[str, str], ev_rows: list[sqlite3.Row], ep_ids: list[str]
                ) -> tuple[int, int]:
                    shared_raw = 0
                    siblings: set[tuple[str, str]] = set()
                    for r in ev_rows:
                        owners = raw_to_owners.get(str(r["raw_id"]), set())
                        if len(owners) > 1:
                            shared_raw += 1
                            siblings.update(owners)
                    for ep_id in ep_ids:
                        owners = ep_to_owners.get(ep_id, set())
                        if len(owners) > 1:
                            siblings.update(owners)
                    siblings.discard(owner)
                    return shared_raw, len(siblings)

                memories_out: list[dict[str, Any]] = []
                for m in page_mem_rows:
                    mid = str(m["id"])
                    ev_rows = mem_ev_map.get(mid, [])
                    ep_ids = page_mem_ep_ids.get(mid, [])
                    shared_ev, shared_art = _page_shared_counts(("memory", mid), ev_rows, ep_ids)
                    item, _ = _serialize_memory_item(
                        m,
                        m_cols,
                        now=now,
                        ev_rows=ev_rows,
                        episode_ids=ep_ids,
                        shared_evidence_count=shared_ev,
                        shared_artifact_count=shared_art,
                        feedback=adjs.get(f"memory:{mid}"),
                        redact_preview=redact_preview,
                    )
                    memories_out.append(item)
                    if not is_paginated_subset:
                        for src in item["evidence_sources"]:
                            by_source[src] = by_source.get(src, 0) + 1
                            seen_sources.add(src)

                decisions_out: list[dict[str, Any]] = []
                for d in page_dec_rows:
                    did = str(d["id"])
                    ev_rows = dec_ev_map.get(did, [])
                    ep_ids = page_dec_ep_ids.get(did, [])
                    shared_ev, shared_art = _page_shared_counts(("decision", did), ev_rows, ep_ids)
                    item, _ = _serialize_decision_item(
                        d,
                        d_cols,
                        now=now,
                        ev_rows=ev_rows,
                        episode_ids=ep_ids,
                        shared_evidence_count=shared_ev,
                        shared_artifact_count=shared_art,
                        supersedes=supersedes_map.get(did, []),
                        feedback=adjs.get(f"decision:{did}"),
                        redact_preview=redact_preview,
                    )
                    decisions_out.append(item)
                    if not is_paginated_subset:
                        for src in item["evidence_sources"]:
                            by_source[src] = by_source.get(src, 0) + 1
                            seen_sources.add(src)
            else:
                # Filtered path (`source` or `q` set): pre-narrow by source in SQL, then filter post-redaction
                if source_filter:
                    m_src_rows = _batched_fetch(
                        conn,
                        f"""SELECT DISTINCT me.memory_id AS oid
                            FROM memory_evidence me
                            JOIN raw_events r ON r.id = me.raw_id
                            WHERE r.source = ? AND me.memory_id IN ({{ph}}) AND r.deleted = 0 {ev_priv_sql}""",
                        [str(m["id"]) for m in cand_mems],
                        prefix_params=[source_filter],
                    )
                    d_src_rows = _batched_fetch(
                        conn,
                        f"""SELECT DISTINCT de.decision_id AS oid
                            FROM decision_evidence de
                            JOIN raw_events r ON r.id = de.raw_id
                            WHERE r.source = ? AND de.decision_id IN ({{ph}}) AND r.deleted = 0 {ev_priv_sql}""",
                        [str(d["id"]) for d in cand_decs],
                        prefix_params=[source_filter],
                    )
                    m_src_ok = {str(r["oid"]) for r in m_src_rows}
                    d_src_ok = {str(r["oid"]) for r in d_src_rows}
                    cand_mems = [m for m in cand_mems if str(m["id"]) in m_src_ok]
                    cand_decs = [d for d in cand_decs if str(d["id"]) in d_src_ok]

                mem_ev_map, dec_ev_map, page_raw_rows, raw_to_episodes, ep_meta_map = (
                    _fetch_page_evidence_and_episodes(
                        [str(m["id"]) for m in cand_mems],
                        [str(d["id"]) for d in cand_decs],
                    )
                )

                raw_to_owners = defaultdict(set)
                ep_to_owners = defaultdict(set)
                mem_ep_ids: dict[str, list[str]] = {}
                dec_ep_ids: dict[str, list[str]] = {}

                for m in cand_mems:
                    mid = str(m["id"])
                    owner = ("memory", mid)
                    ep_list = []
                    seen_ep = set()
                    for r in mem_ev_map.get(mid, []):
                        rid = str(r["raw_id"])
                        raw_to_owners[rid].add(owner)
                        for ep_id in raw_to_episodes.get(rid, []):
                            ep_to_owners[ep_id].add(owner)
                            if ep_id not in seen_ep:
                                seen_ep.add(ep_id)
                                ep_list.append(ep_id)
                    mem_ep_ids[mid] = ep_list

                for d in cand_decs:
                    did = str(d["id"])
                    owner = ("decision", did)
                    ep_list = []
                    seen_ep = set()
                    for r in dec_ev_map.get(did, []):
                        rid = str(r["raw_id"])
                        raw_to_owners[rid].add(owner)
                        for ep_id in raw_to_episodes.get(rid, []):
                            ep_to_owners[ep_id].add(owner)
                            if ep_id not in seen_ep:
                                seen_ep.add(ep_id)
                                ep_list.append(ep_id)
                    dec_ep_ids[did] = ep_list

                def _filt_shared_counts(
                    owner: tuple[str, str], ev_rows: list[sqlite3.Row], ep_ids: list[str]
                ) -> tuple[int, int]:
                    shared_raw = 0
                    siblings: set[tuple[str, str]] = set()
                    for r in ev_rows:
                        owners = raw_to_owners.get(str(r["raw_id"]), set())
                        if len(owners) > 1:
                            shared_raw += 1
                            siblings.update(owners)
                    for ep_id in ep_ids:
                        owners = ep_to_owners.get(ep_id, set())
                        if len(owners) > 1:
                            siblings.update(owners)
                    siblings.discard(owner)
                    return shared_raw, len(siblings)

                matched_memories: list[dict[str, Any]] = []
                for m in cand_mems:
                    mid = str(m["id"])
                    ev_rows = mem_ev_map.get(mid, [])
                    ep_ids = mem_ep_ids.get(mid, [])
                    shared_ev, shared_art = _filt_shared_counts(("memory", mid), ev_rows, ep_ids)
                    item, haystack = _serialize_memory_item(
                        m,
                        m_cols,
                        now=now,
                        ev_rows=ev_rows,
                        episode_ids=ep_ids,
                        shared_evidence_count=shared_ev,
                        shared_artifact_count=shared_art,
                        feedback=adjs.get(f"memory:{mid}"),
                        search_text=bool(query_tokens),
                        redact_preview=redact_preview,
                    )
                    if not query_tokens or all(tok in haystack for tok in query_tokens):
                        matched_memories.append(item)

                matched_decisions: list[dict[str, Any]] = []
                for d in cand_decs:
                    did = str(d["id"])
                    ev_rows = dec_ev_map.get(did, [])
                    ep_ids = dec_ep_ids.get(did, [])
                    shared_ev, shared_art = _filt_shared_counts(("decision", did), ev_rows, ep_ids)
                    item, haystack = _serialize_decision_item(
                        d,
                        d_cols,
                        now=now,
                        ev_rows=ev_rows,
                        episode_ids=ep_ids,
                        shared_evidence_count=shared_ev,
                        shared_artifact_count=shared_art,
                        supersedes=supersedes_map.get(did, []),
                        feedback=adjs.get(f"decision:{did}"),
                        search_text=bool(query_tokens),
                        redact_preview=redact_preview,
                    )
                    if not query_tokens or all(tok in haystack for tok in query_tokens):
                        matched_decisions.append(item)

                for item in (*matched_memories, *matched_decisions):
                    pk = item["project"] or "global"
                    by_project[pk] = by_project.get(pk, 0) + 1
                    kk = str(item["kind"])
                    by_kind[kk] = by_kind.get(kk, 0) + 1
                    pt = str(item["privacy_tier"])
                    by_privacy[pt] = by_privacy.get(pt, 0) + 1
                    for src in item["evidence_sources"]:
                        by_source[src] = by_source.get(src, 0) + 1
                        seen_sources.add(src)

                total_matched = len(matched_memories) + len(matched_decisions)
                if offset > 0 or total_matched > limit:
                    combined = sorted(
                        (*matched_memories, *matched_decisions),
                        key=lambda x: (
                            0 if x["active"] else 1,
                            -int(x.get("updated_at") or x.get("created_at") or 0),
                            str(x["id"]),
                        ),
                    )[offset : offset + limit]
                    memories_out = [x for x in combined if x["artifact_type"] == "memory"]
                    decisions_out = [x for x in combined if x["artifact_type"] == "decision"]
                else:
                    memories_out = matched_memories
                    decisions_out = matched_decisions

            if enforce_agent_privacy:
                hide_withheld_successors(conn, decisions_out)

        # Build bounded evidence_index & episodes_index strictly for returned page items
        uniq_ev: set[str] = set()
        uniq_ep: set[str] = set()
        shared_art_total = 0
        for item in (*memories_out, *decisions_out):
            uniq_ev.update(item["evidence_ids"])
            uniq_ep.update(item["episode_ids"])
            if item["shared_evidence_count"] > 0:
                shared_art_total += 1

        evidence_index: dict[str, dict[str, Any]] = {}
        for rid in sorted(uniq_ev):
            r = page_raw_rows.get(rid)
            if r is None:
                continue
            src = str(r["source"] or "unknown")
            r_title, ch_t = _maybe_redact(str(r["title"] or ""), redact_preview=redact_preview)
            r_snip, ch_s = _maybe_redact(
                str(r["snippet"] or "").replace("\n", " ").strip()[:180],
                redact_preview=redact_preview,
            )
            eps = raw_to_episodes.get(rid, [])
            tv = _classify_row_transcript(r)
            ev_entry: dict[str, Any] = {
                "raw_id": rid,
                "source": src,
                "source_label": _label_for_source(src),
                "connector": str(r["connector"] or ""),
                "t_start": int(r["t_start"] or 0),
                "privacy_tier": str(r["privacy_tier"] or "local_only"),
                "episode_id": eps[0] if eps else None,
                "title": r_title,
                "snippet": r_snip,
                "redacted": ch_t or ch_s,
            }
            if tv is not None:
                ev_entry["transcript_status"] = tv["status"]
                ev_entry["transcript_status_label"] = tv["label"]
                ev_entry["asr_engine"] = tv["asr_engine"]
            evidence_index[rid] = ev_entry

        episodes_index: dict[str, dict[str, Any]] = {}
        for ep_id in sorted(uniq_ep):
            ep = ep_meta_map.get(ep_id)
            if ep is None:
                continue
            ep_src = str(ep["primary_source"] or "unknown")
            ep_title, ch_t = _maybe_redact(str(ep["title"] or ""), redact_preview=redact_preview)
            ep_summary, ch_s = _maybe_redact(str(ep["summary"] or ""), redact_preview=redact_preview)
            episodes_index[ep_id] = {
                "episode_id": ep_id,
                "title": ep_title,
                "summary": ep_summary,
                "project": _norm_project(ep["project"]),
                "primary_source": ep_src,
                "primary_source_label": _label_for_source(ep_src),
                "status": str(ep["status"] or "curated"),
                "privacy_tier": str(ep["privacy_tier"] or "local_only"),
                "t_start": int(ep["t_start"] or 0),
                "t_end": int(ep["t_end"] or 0),
                "redacted": ch_t or ch_s,
            }

        returned_count = len(memories_out) + len(decisions_out)
        has_more = (offset + returned_count) < total_matched
        truncated = has_more or (offset > 0 and total_matched > 0)

        source_labels = {**_SOURCE_LABELS}
        for src in seen_sources:
            source_labels.setdefault(src, _label_for_source(src))

        query_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "user_profile": user_profile,
            "project_profiles": project_profiles,
            **({"proposal_review": {"count": len(proposals), "ids": proposals}} if proposals else {}),
            "memories": memories_out,
            "decisions": decisions_out,
            "evidence_index": evidence_index,
            "episodes_index": episodes_index,
            "pagination": {
                "total": total_matched,
                "limit": limit,
                "offset": offset,
                "returned": returned_count,
                "has_more": has_more,
            },
            "facets": {
                "by_project": dict(sorted(by_project.items(), key=lambda kv: (-kv[1], kv[0]))),
                "by_kind": dict(sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0]))),
                "by_source": dict(sorted(by_source.items(), key=lambda kv: (-kv[1], kv[0]))),
                "by_privacy": dict(sorted(by_privacy.items(), key=lambda kv: (-kv[1], kv[0]))),
            },
            "summary": {
                "total_memories": len(memories_out),
                "total_decisions": len(decisions_out),
                "total_artifacts": returned_count,
                "total_matched": total_matched,
                "truncated": truncated,
                "active_memories": active_mem_count,
                "inactive_memories": inactive_mem_count,
                "dormant_memories": dormant_mem_count,
                "active_decisions": active_dec_count,
                "inactive_decisions": inactive_dec_count,
                "dormant_decisions": dormant_dec_count,
                "dormant_artifacts": dormant_mem_count + dormant_dec_count,
                "shared_evidence_artifacts": shared_art_total,
                "unique_evidence_count": len(uniq_ev),
                "unique_episode_count": len(uniq_ep),
                "project_profiles_count": len(project_profiles),
                "has_user_profile": user_profile is not None,
                "privacy": norm_privacy,
                "redact_preview": redact_preview,
                "include_inactive": include_inactive,
                "query_ms": query_ms,
            },
            "kind_meta": _MEM_KIND_META,
            "source_labels": source_labels,
        }

    @router.get("/api/memory/graph")
    def get_memory_graph(
        mode: Literal["flow", "ego"] = Query(default="flow"),
        focus_id: str | None = Query(default=None),
        project: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        privacy: Literal["all", "agent", "shareable", "local_only"] = Query(default="all"),
        include_superseded: bool = Query(default=True),
        include_dismissed: bool = Query(default=False),
        redact_preview: bool = Query(default=False),
        include_entities: bool = Query(default=False),
        include_l1_links: bool = Query(default=False),
        q: str = Query(default=""),
        max_nodes: int = Query(default=80, ge=1),
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        now = now_ms()
        norm_privacy = _normalize_privacy(privacy)
        enforce_agent_privacy = norm_privacy == "agent" or bool(redact_preview)
        node_budget = max(1, min(int(max_nodes), _GRAPH_MAX_NODES_HARD_CAP))
        clean_focus = (focus_id or "").strip() or None
        if markdown_active(store):
            if mode == "ego" and not clean_focus:
                raise HTTPException(400, "focus_id is required when mode='ego'")
            with markdown_view(
                store, norm_privacy, redact_preview, t0,
                project=(project or "").strip() or None, kind=(kind or "").strip().lower() or None, q=q,
            ) as view:
                return view.graph(mode, clean_focus, node_budget)
        adjs = _load_adjudications(root_path)

        if mode == "ego":
            if not clean_focus:
                raise HTTPException(status_code=400, detail="focus_id is required when mode='ego'")
            if norm_privacy == "local_only" and redact_preview:
                raise HTTPException(status_code=404, detail="Focus target not found")
            with _legacy_read(store) as conn:
                return _build_ego_graph(
                    conn,
                    focus_id=clean_focus,
                    privacy=norm_privacy,
                    enforce_agent_privacy=enforce_agent_privacy,
                    include_superseded=include_superseded,
                    include_dismissed=include_dismissed,
                    redact_preview=redact_preview,
                    include_entities=include_entities,
                    include_l1_links=include_l1_links,
                    node_budget=node_budget,
                    adjs=adjs,
                    t0=t0,
                    now=now,
                )

        with _legacy_read(store) as conn:
            return _build_flow_graph(
                conn,
                focus_id=clean_focus,
                project=(project or "").strip() or None,
                kind=(kind or "").strip().lower() or None,
                privacy=norm_privacy,
                enforce_agent_privacy=enforce_agent_privacy,
                include_superseded=include_superseded,
                include_dismissed=include_dismissed,
                redact_preview=redact_preview,
                include_entities=include_entities,
                include_l1_links=include_l1_links,
                q=q,
                node_budget=node_budget,
                adjs=adjs,
                t0=t0,
                now=now,
            )

    @router.get("/api/memory/provenance/{target_id}")
    def get_memory_provenance(
        target_id: str,
        target_kind: Literal["memory", "decision", "raw"] = Query(default="memory"),
        privacy: Literal["all", "agent", "shareable", "local_only"] = Query(default="all"),
        redact_preview: bool = Query(default=False),
        context_window: int = Query(default=1, ge=0, le=3),
        evidence_limit: int = Query(default=20, ge=1, le=50),
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        now = now_ms()
        norm_privacy = _normalize_privacy(privacy)
        if norm_privacy == "local_only" and redact_preview:
            detail = (
                "Raw event not found"
                if target_kind == "raw"
                else ("Decision not found" if target_kind == "decision" else "Memory not found")
            )
            raise HTTPException(status_code=404, detail=detail)
        enforce_agent_privacy = norm_privacy == "agent" or bool(redact_preview)
        if markdown_active(store):
            with markdown_view(
                store, norm_privacy, redact_preview, t0, raw_target=target_id if target_kind == "raw" else None,
            ) as view:
                return view.provenance(target_kind, target_id, evidence_limit)
        adjs = _load_adjudications(root_path)

        with _legacy_read(store) as conn:
            if target_kind == "raw":
                return _provenance_for_raw(
                    conn,
                    target_id=target_id,
                    privacy=norm_privacy,
                    enforce_agent_privacy=enforce_agent_privacy,
                    redact_preview=redact_preview,
                    context_window=context_window,
                    t0=t0,
                    now=now,
                )

            return _provenance_for_artifact(
                conn,
                target_id=target_id,
                target_kind=target_kind,
                privacy=norm_privacy,
                enforce_agent_privacy=enforce_agent_privacy,
                redact_preview=redact_preview,
                context_window=context_window,
                evidence_limit=evidence_limit,
                adjs=adjs,
                t0=t0,
                now=now,
            )

    @router.post("/api/memory/{item_id}/wake")
    def wake_memory_or_decision(
        item_id: str,
        rollback: bool = Query(default=False),
        payload: _WakeMemoryIn | None = None,
    ) -> Any:
        """Wake a dormant active item or restore a decayed/expired/deleted/archived item."""
        ts = now_ms()
        do_rollback = bool(rollback or (payload is not None and payload.rollback))
        artifact_type: str | None = None
        was_inactive = False
        project: str | None = None
        rolled_back_from: str | None = None

        with legacy_write(store) as conn:
            mem_row = conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (item_id,),
            ).fetchone()
            if mem_row is not None:
                if store.is_memory_proposal(mem_row):
                    raise HTTPException(409, "请先核对记忆和最新原文。")
                artifact_type = "memory"
                project = _norm_project(mem_row["project"])
                m_cols = {
                    str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()
                }
                was_deleted = bool(mem_row["deleted"])
                was_decayed = bool(_row_val(mem_row, m_cols, "decayed", 0))
                exp_val = _row_val(mem_row, m_cols, "expires_at")
                was_expired = bool(exp_val is not None and int(exp_val) <= ts)
                was_inactive = was_deleted or was_decayed or was_expired

                if was_inactive:
                    sets: list[str] = ["deleted = 0", "updated_at = ?"]
                    params: list[Any] = [ts]
                    if "decayed" in m_cols:
                        sets.append("decayed = 0")
                    if "decay_reason" in m_cols:
                        sets.append("decay_reason = ''")
                    if "decayed_at" in m_cols:
                        sets.append("decayed_at = NULL")
                    if "expires_at" in m_cols:
                        sets.append("expires_at = NULL")
                    if "scope" in m_cols and str(mem_row["scope"] or "") == "ephemeral":
                        sets.append("scope = ?")
                        params.append("project" if project else "global")
                    if "last_used_at" in m_cols:
                        sets.append("last_used_at = ?")
                        params.append(ts)
                    params.append(item_id)
                    conn.execute(
                        f"UPDATE memories SET {', '.join(sets)} WHERE id = ?",
                        params,
                    )
                    if was_deleted and not bool(mem_row["needs_review"]):
                        tags = _parse_tags_json(mem_row["tags_json"])
                        conn.execute(
                            "DELETE FROM memories_fts WHERE memory_id = ?",
                            (item_id,),
                        )
                        conn.execute(
                            "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                            (
                                item_id,
                                index_tokens(
                                    f"{mem_row['title']}\n{mem_row['body']}\n{project or ''}\n{' '.join(tags)}"
                                ),
                            ),
                        )
                    store.refresh_memory_access(conn, item_id, ts)
                else:
                    if "last_used_at" in m_cols:
                        conn.execute(
                            "UPDATE memories SET last_used_at = ?, updated_at = ? WHERE id = ?",
                            (ts, ts, item_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE memories SET updated_at = ? WHERE id = ?",
                            (ts, item_id),
                        )
            else:
                dec_row = conn.execute(
                    "SELECT * FROM decisions WHERE id = ?",
                    (item_id,),
                ).fetchone()
                if dec_row is None:
                    raise HTTPException(status_code=404, detail="Memory or decision not found")
                artifact_type = "decision"
                project = _norm_project(dec_row["project"])
                restored = restore_version(store, conn, dec_row, ts, action="wake", rollback=do_rollback)
                if isinstance(restored, JSONResponse):
                    return restored
                rolled_back_from = restored
                was_inactive = dec_row["status"] != "active"

        try:
            cleared_dismiss = _clear_dismiss_adjudication_if_needed(
                root_path,
                target_kind=artifact_type,
                target_id=item_id,
                project=project,
                ts=ts,
            )
        except OSError:
            raise HTTPException(
                status_code=400, detail="Unable to persist adjudication record"
            ) from None
        if was_inactive or cleared_dismiss:
            with contextlib.suppress(OSError):
                if project:
                    store.sync_markdown_for_project(project)
                store.sync_markdown_memory_layer()

        res: dict[str, Any] = {
            "ok": True,
            "id": item_id,
            "artifact_type": artifact_type,
            "restored": bool(was_inactive or cleared_dismiss),
            "last_used_at": ts,
        }
        if rolled_back_from is not None:
            res["rolled_back_from"] = rolled_back_from
        return res

    return router


class _WakeMemoryIn(BaseModel):
    rollback: bool = False


def _provenance_for_artifact(
    conn: sqlite3.Connection,
    *,
    target_id: str,
    target_kind: Literal["memory", "decision"],
    privacy: str,
    enforce_agent_privacy: bool,
    redact_preview: bool,
    context_window: int,
    evidence_limit: int,
    adjs: dict[str, dict[str, Any]],
    t0: float,
    now: int,
) -> dict[str, Any]:
    if target_kind == "memory":
        clause = " AND " + evidence_sql("memory", at_ms=now) if enforce_agent_privacy else ""
        row = conn.execute(f"SELECT * FROM memories WHERE id = ?{clause}", (target_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        if enforce_agent_privacy and (row["privacy_tier"] == "local_only" or bool(row["needs_review"])):
            raise HTTPException(status_code=404, detail="Memory not found")
        if privacy == "local_only" and row["privacy_tier"] != "local_only":
            raise HTTPException(status_code=404, detail="Memory not found")
        ev_table, owner_col = "memory_evidence", "memory_id"
        row_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    else:
        clause = " AND " + evidence_sql("decision", at_ms=now) if enforce_agent_privacy else ""
        row = conn.execute(f"SELECT * FROM decisions WHERE id = ?{clause}", (target_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Decision not found")
        if enforce_agent_privacy and row["privacy_tier"] == "local_only":
            raise HTTPException(status_code=404, detail="Decision not found")
        if privacy == "local_only" and row["privacy_tier"] != "local_only":
            raise HTTPException(status_code=404, detail="Decision not found")
        ev_table, owner_col = "decision_evidence", "decision_id"
        row_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(decisions)").fetchall()}

    priv_sql = (
        "AND " + _agent_raw_scope_sql(conn, "r", at_ms=now)
        if enforce_agent_privacy
        else ""
    )
    all_ev_rows = conn.execute(
        f"""SELECT r.id AS raw_id, r.id, r.source, r.connector, r.kind,
                   r.t_start, r.t_end, r.actor, r.project, r.episode_id,
                   r.privacy_tier, r.title,
                   substr(r.body_text, 1, 1200) AS body_preview,
                   substr(r.body_text, 1, 180) AS snippet,
                   r.body_char_len,
                   CASE WHEN r.body_blob_sha256 IS NOT NULL AND r.body_blob_sha256 != '' THEN 1 ELSE 0 END AS has_blob,
                   r.locator,
                   json_extract(r.event_json, '$.context.session_id') AS session_id,
                   json_extract(r.event_json, '$.context.session_name') AS session_name,
                   json_extract(r.event_json, '$.context.provider') AS provider,
                   json_extract(r.event_json, '$.context.role') AS turn_role,
                   json_extract(r.event_json, '$.content.url') AS url,
                   {_VOICE_VERIFY_COLS_SQL}
            FROM {ev_table} ev
            JOIN raw_events r ON r.id = ev.raw_id
            WHERE ev.{owner_col} = ? AND r.deleted = 0 {priv_sql}
            ORDER BY r.t_start ASC, r.id ASC""",
        (target_id,),
    ).fetchall()

    evidence_total = len(all_ev_rows)
    ev_rows = all_ev_rows[:evidence_limit]
    evidence_truncated = evidence_total > evidence_limit

    all_raw_ids = [str(r["raw_id"]) for r in all_ev_rows]
    # Resolve episode_id for every backing raw event (batched on idx_ep_events_raw)
    ep_link_rows = _batched_fetch(
        conn,
        "SELECT raw_id, episode_id FROM episode_events WHERE raw_id IN ({ph}) ORDER BY raw_id, episode_id",
        all_raw_ids,
    )
    raw_primary_ep: dict[str, str | None] = {}
    all_ep_ids_ordered: list[str] = []
    seen_ep_ids: set[str] = set()
    for r in all_ev_rows:
        rid = str(r["raw_id"])
        ep_id = str(r["episode_id"]) if r["episode_id"] else None
        raw_primary_ep[rid] = ep_id
        if ep_id and ep_id not in seen_ep_ids:
            seen_ep_ids.add(ep_id)
            all_ep_ids_ordered.append(ep_id)
    for lr in ep_link_rows:
        rid = str(lr["raw_id"])
        ep_id = str(lr["episode_id"])
        if not raw_primary_ep.get(rid):
            raw_primary_ep[rid] = ep_id
        if ep_id not in seen_ep_ids:
            seen_ep_ids.add(ep_id)
            all_ep_ids_ordered.append(ep_id)

    # Fetch episode metadata (guarding against local_only episodes under Agent privacy)
    ep_priv_sql = "AND " + episode_scope_sql(at_ms=now) if enforce_agent_privacy else ""
    ep_rows = _batched_fetch(
        conn,
        f"""SELECT id, title, summary, overview, project, primary_source,
                   t_start, t_end, status, privacy_tier, curated_by
            FROM episodes
            WHERE id IN ({{ph}}) {ep_priv_sql}""",
        all_ep_ids_ordered,
    )
    ep_meta_map: dict[str, sqlite3.Row] = {str(e["id"]): e for e in ep_rows}
    visible_ep_ids: list[str] = (
        [ep_id for ep_id in all_ep_ids_ordered if ep_id in ep_meta_map]
        if enforce_agent_privacy
        else all_ep_ids_ordered
    )

    # Fetch bounded sibling turns via idx_raw_episode_time for ±context_window
    displayed_ep_ids = list(
        dict.fromkeys(
            ep_id for r in ev_rows if (ep_id := raw_primary_ep.get(str(r["raw_id"])))
        )
    )
    ep_anchors = [
        (
            ep_id,
            str(r["raw_id"]),
            int(r["t_start"] or 0),
            str(r["session_id"] or "").strip(),
        )
        for r in ev_rows
        if (ep_id := raw_primary_ep.get(str(r["raw_id"])))
    ]
    ep_siblings_map = (
        _fetch_episode_siblings_batched(
            conn,
            displayed_ep_ids,
            enforce_agent_privacy=enforce_agent_privacy,
            now=now,
            anchors=ep_anchors,
            context_window=context_window,
        )
        if context_window > 0 and ep_anchors
        else {}
    )

    # Detect shared_artifacts (other memories & decisions sharing any raw_id or episode_id)
    shared_raw_by_sibling: dict[tuple[str, str], list[str]] = defaultdict(list)
    shared_ep_by_sibling: dict[tuple[str, str], list[str]] = defaultdict(list)
    raw_shared_siblings: dict[str, set[tuple[str, str]]] = defaultdict(set)

    if all_raw_ids:
        for r in _batched_fetch(
            conn,
            "SELECT memory_id, raw_id FROM memory_evidence WHERE raw_id IN ({ph})",
            all_raw_ids,
        ):
            sib = ("memory", str(r["memory_id"]))
            if sib == (target_kind, target_id):
                continue
            rid = str(r["raw_id"])
            if rid not in shared_raw_by_sibling[sib]:
                shared_raw_by_sibling[sib].append(rid)
            raw_shared_siblings[rid].add(sib)

        for r in _batched_fetch(
            conn,
            "SELECT decision_id, raw_id FROM decision_evidence WHERE raw_id IN ({ph})",
            all_raw_ids,
        ):
            sib = ("decision", str(r["decision_id"]))
            if sib == (target_kind, target_id):
                continue
            rid = str(r["raw_id"])
            if rid not in shared_raw_by_sibling[sib]:
                shared_raw_by_sibling[sib].append(rid)
            raw_shared_siblings[rid].add(sib)

    if visible_ep_ids:
        for r in _batched_fetch(
            conn,
            f"""SELECT DISTINCT me.memory_id AS sib_id, ee.episode_id
                FROM episode_events ee
                CROSS JOIN memory_evidence me ON me.raw_id = ee.raw_id
                CROSS JOIN raw_events r ON r.id = ee.raw_id
                WHERE ee.episode_id IN ({{ph}}) AND r.deleted = 0 {priv_sql}""",
            visible_ep_ids,
        ):
            sib = ("memory", str(r["sib_id"]))
            if sib == (target_kind, target_id):
                continue
            ep_id = str(r["episode_id"])
            if ep_id not in shared_ep_by_sibling[sib]:
                shared_ep_by_sibling[sib].append(ep_id)

        for r in _batched_fetch(
            conn,
            f"""SELECT DISTINCT de.decision_id AS sib_id, ee.episode_id
                FROM episode_events ee
                CROSS JOIN decision_evidence de ON de.raw_id = ee.raw_id
                CROSS JOIN raw_events r ON r.id = ee.raw_id
                WHERE ee.episode_id IN ({{ph}}) AND r.deleted = 0 {priv_sql}""",
            visible_ep_ids,
        ):
            sib = ("decision", str(r["sib_id"]))
            if sib == (target_kind, target_id):
                continue
            ep_id = str(r["episode_id"])
            if ep_id not in shared_ep_by_sibling[sib]:
                shared_ep_by_sibling[sib].append(ep_id)

    candidate_keys = set(shared_raw_by_sibling.keys()) | set(shared_ep_by_sibling.keys())
    cand_mem_ids = sorted(k[1] for k in candidate_keys if k[0] == "memory")
    cand_dec_ids = sorted(k[1] for k in candidate_keys if k[0] == "decision")

    visible_sibling_keys: set[tuple[str, str]] = set()
    shared_artifacts: list[dict[str, Any]] = []

    if cand_mem_ids:
        mem_priv_sql = (
            f"AND privacy_tier != 'local_only' AND needs_review = 0 AND {evidence_sql('memory', at_ms=now)}"
            if enforce_agent_privacy else ""
        )
        sib_mem_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        for mr in _batched_fetch(
            conn,
            f"SELECT * FROM memories WHERE id IN ({{ph}}) AND deleted = 0 {mem_priv_sql}",
            cand_mem_ids,
        ):
            mid = str(mr["id"])
            key = ("memory", mid)
            visible_sibling_keys.add(key)
            s_raws = shared_raw_by_sibling.get(key, [])
            s_eps = shared_ep_by_sibling.get(key, [])
            match_type = "both" if (s_raws and s_eps) else ("shared_raw" if s_raws else "shared_episode")
            title, _ = _maybe_redact(str(mr["title"] or ""), redact_preview=redact_preview)
            snip, _ = _maybe_redact(
                str(mr["body"] or "").replace("\n", " ").strip()[:200],
                redact_preview=redact_preview,
            )
            mk = str(mr["kind"] or "fact")
            exp_val = _row_val(mr, sib_mem_cols, "expires_at")
            sib_status = (
                "expired"
                if (exp_val is not None and int(exp_val) <= now)
                else (
                    "decayed"
                    if bool(_row_val(mr, sib_mem_cols, "decayed", 0))
                    else ("needs_review" if bool(mr["needs_review"]) else "active")
                )
            )
            shared_artifacts.append(
                {
                    "id": mid,
                    "artifact_type": "memory",
                    "kind": mk,
                    "kind_label": _MEM_KIND_META.get(mk, {"label": mk})["label"],
                    "title": title,
                    "snippet": snip,
                    "project": _norm_project(mr["project"]),
                    "privacy_tier": str(mr["privacy_tier"] or "local_only"),
                    "status": sib_status,
                    "match_type": match_type,
                    "shared_raw_ids": s_raws,
                    "shared_episode_ids": s_eps,
                    "updated_at": int(mr["updated_at"] or mr["created_at"] or 0),
                }
            )

    if cand_dec_ids:
        dec_priv_sql = (
            f"AND privacy_tier != 'local_only' AND {evidence_sql('decision', at_ms=now)}"
            if enforce_agent_privacy
            else ""
        )
        for dr in _batched_fetch(
            conn,
            f"SELECT * FROM decisions WHERE id IN ({{ph}}) AND status != 'retracted' {dec_priv_sql}",
            cand_dec_ids,
        ):
            did = str(dr["id"])
            key = ("decision", did)
            visible_sibling_keys.add(key)
            s_raws = shared_raw_by_sibling.get(key, [])
            s_eps = shared_ep_by_sibling.get(key, [])
            match_type = "both" if (s_raws and s_eps) else ("shared_raw" if s_raws else "shared_episode")
            topic, _ = _maybe_redact(str(dr["topic"] or ""), redact_preview=redact_preview)
            snip, _ = _maybe_redact(
                str(dr["statement"] or "").replace("\n", " ").strip()[:200],
                redact_preview=redact_preview,
            )
            shared_artifacts.append(
                {
                    "id": did,
                    "artifact_type": "decision",
                    "kind": "decision",
                    "kind_label": _MEM_KIND_META["decision"]["label"],
                    "title": topic,
                    "snippet": snip,
                    "project": _norm_project(dr["project"]),
                    "privacy_tier": str(dr["privacy_tier"] or "local_only"),
                    "status": str(dr["status"] or "active"),
                    "match_type": match_type,
                    "shared_raw_ids": s_raws,
                    "shared_episode_ids": s_eps,
                    "updated_at": int(dr["updated_at"] or dr["created_at"] or dr["valid_at"] or 0),
                }
            )

    shared_artifacts.sort(
        key=lambda x: (-len(x["shared_raw_ids"]), -len(x["shared_episode_ids"]), -x["updated_at"], x["id"])
    )

    # Group displayed backing raw events by episode
    grouped_events: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for r in ev_rows:
        rid = str(r["raw_id"])
        raw_ep_id = raw_primary_ep.get(rid)
        public_ep_id = (
            raw_ep_id if (not enforce_agent_privacy or raw_ep_id in ep_meta_map) else None
        )
        src = str(r["source"] or "unknown")
        body_prev_raw = str(r["body_preview"] or "")
        body_prev, ch_b = _maybe_redact(body_prev_raw, redact_preview=redact_preview)
        snip_raw = body_prev_raw.replace("\n", " ").strip()[:480]
        snip, ch_s = _maybe_redact(snip_raw, redact_preview=redact_preview)
        title, ch_t = _maybe_redact(str(r["title"] or ""), redact_preview=redact_preview)
        sess_name, ch_sn = _maybe_redact_opt(r["session_name"], redact_preview=redact_preview)
        locator, ch_loc = _maybe_redact_opt(r["locator"], redact_preview=redact_preview)
        url_val, ch_url = _maybe_redact_opt(r["url"], redact_preview=redact_preview)
        body_char_len = int(r["body_char_len"] or len(body_prev_raw))
        has_blob = bool(r["has_blob"])
        priv_tier = str(r["privacy_tier"] or "local_only")
        visible_other_owners = raw_shared_siblings.get(rid, set()) & visible_sibling_keys

        ex_win = _build_exchange_window(
            r,
            ep_siblings_map.get(raw_ep_id, []) if raw_ep_id else [],
            context_window=context_window,
            redact_preview=redact_preview,
        )

        tv = _classify_row_transcript(r)
        ev_payload: dict[str, Any] = {
            "raw_id": rid,
            "id": rid,
            "source": src,
            "source_label": _label_for_source(src),
            "connector": str(r["connector"] or ""),
            "kind": str(r["kind"] or ""),
            "actor": str(r["actor"] or "unknown"),
            "turn_role": str(r["turn_role"] or ""),
            "project": _norm_project(r["project"]),
            "episode_id": public_ep_id,
            "session_id": str(r["session_id"]) if r["session_id"] else None,
            "session_name": sess_name,
            "provider": str(r["provider"]) if r["provider"] else None,
            "t_start": int(r["t_start"] or 0),
            "t_end": int(r["t_end"] or r["t_start"] or 0),
            "privacy_tier": priv_tier,
            "privacy_label": _PRIVACY_LABELS.get(priv_tier, priv_tier),
            "title": title,
            "snippet": snip,
            "body_preview": body_prev,
            "body_char_len": body_char_len,
            "has_blob": has_blob,
            "truncated": has_blob or body_char_len > len(body_prev_raw),
            "locator": locator,
            "url": url_val,
            "shared_by_count": len(visible_other_owners),
            "exchange_window": ex_win,
            "redacted": ch_b or ch_s or ch_t or ch_sn or ch_loc or ch_url,
        }
        if tv is not None:
            ev_payload["transcript_status"] = tv["status"]
            ev_payload["transcript_status_label"] = tv["label"]
            ev_payload["asr_engine"] = tv["asr_engine"]
            ev_payload["verified_at_ms"] = tv["verified_at_ms"]
            ev_payload["has_raw_asr_backup"] = tv["has_raw_asr_backup"]
        grouped_events[public_ep_id].append(ev_payload)

    evidence_groups: list[dict[str, Any]] = []
    for ep_id, events in grouped_events.items():
        events.sort(key=lambda e: (e["t_start"], e["raw_id"]))
        ep_row = ep_meta_map.get(ep_id) if ep_id else None
        if ep_row is not None:
            ep_title, _ = _maybe_redact(str(ep_row["title"] or ""), redact_preview=redact_preview)
            ep_summary, _ = _maybe_redact(str(ep_row["summary"] or ""), redact_preview=redact_preview)
            ep_src = str(ep_row["primary_source"] or events[0]["source"])
            ep_status = str(ep_row["status"] or "curated")
            ep_priv = str(ep_row["privacy_tier"] or "shareable")
            ep_t_start = int(ep_row["t_start"] or events[0]["t_start"])
            ep_t_end = int(ep_row["t_end"] or events[-1]["t_end"])
            ep_proj = _norm_project(ep_row["project"])
        else:
            # Either orphan event (ep_id is None) or local_only episode suppressed in Agent view
            ep_title = "未归属情景的原文" if ep_id is None else "受保护情景"
            ep_summary = ""
            ep_src = events[0]["source"]
            ep_status = "orphan" if ep_id is None else "curated"
            ep_priv = events[0]["privacy_tier"]
            ep_t_start = min(e["t_start"] for e in events)
            ep_t_end = max(e["t_end"] for e in events)
            ep_proj = events[0]["project"]

        evidence_groups.append(
            {
                "episode_id": ep_id,
                "title": ep_title or f"{_label_for_source(ep_src)} 情景",
                "summary": ep_summary,
                "project": ep_proj,
                "primary_source": ep_src,
                "primary_source_label": _label_for_source(ep_src),
                "status": ep_status,
                "status_label": _STATUS_LABELS.get(ep_status, ep_status),
                "privacy_tier": ep_priv,
                "t_start": ep_t_start,
                "t_end": ep_t_end,
                "evidence_count": len(events),
                "events": events,
            }
        )

    evidence_groups.sort(key=lambda g: (1 if g["episode_id"] is None else 0, -g["t_end"], g["episode_id"] or ""))

    shared_ev_cnt = sum(
        1 for rid in all_raw_ids if bool(raw_shared_siblings.get(rid, set()) & visible_sibling_keys)
    )

    if target_kind == "memory":
        target_item, _ = _serialize_memory_item(
            row,
            row_cols,
            now=now,
            ev_rows=all_ev_rows,
            episode_ids=visible_ep_ids,
            shared_evidence_count=shared_ev_cnt,
            shared_artifact_count=len(shared_artifacts),
            feedback=adjs.get(f"memory:{target_id}"),
            redact_preview=redact_preview,
        )
        supersession_chain: list[dict[str, Any]] = []
    else:
        supersession_chain = _build_supersession_chain(
            conn,
            row,
            enforce_agent_privacy=enforce_agent_privacy,
            redact_preview=redact_preview,
            now=now,
        )
        supersedes_ids = [
            c["id"] for c in supersession_chain if c["superseded_by"] == target_id
        ]
        target_item, _ = _serialize_decision_item(
            row,
            row_cols,
            now=now,
            ev_rows=all_ev_rows,
            episode_ids=visible_ep_ids,
            shared_evidence_count=shared_ev_cnt,
            shared_artifact_count=len(shared_artifacts),
            supersedes=supersedes_ids,
            feedback=adjs.get(f"decision:{target_id}"),
            redact_preview=redact_preview,
        )

    if enforce_agent_privacy:
        hide_withheld_successors(conn, [target_item, *supersession_chain])
    return {
        "target_kind": target_kind,
        "target_id": target_id,
        "target": target_item,
        "privacy": privacy,
        "redact_preview": redact_preview,
        "context_window": context_window,
        "evidence_total": evidence_total,
        "evidence_returned": len(ev_rows),
        "evidence_truncated": evidence_truncated,
        "evidence_groups": evidence_groups,
        "shared_artifacts": shared_artifacts,
        "supersession_chain": supersession_chain,
        "query_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def _provenance_for_raw(
    conn: sqlite3.Connection,
    *,
    target_id: str,
    privacy: str,
    enforce_agent_privacy: bool,
    redact_preview: bool,
    context_window: int,
    t0: float,
    now: int,
) -> dict[str, Any]:
    raw_row = conn.execute(
        f"""SELECT r.id, r.source, r.connector, r.kind, r.t_start, r.t_end, r.actor, r.project,
                   r.episode_id, r.privacy_tier, r.title,
                   substr(r.body_text, 1, 1200) AS body_preview,
                   r.body_char_len,
                   CASE WHEN r.body_blob_sha256 IS NOT NULL AND r.body_blob_sha256 != '' THEN 1 ELSE 0 END AS has_blob,
                   r.locator,
                   json_extract(r.event_json, '$.context.session_id') AS session_id,
                   json_extract(r.event_json, '$.context.session_name') AS session_name,
                   json_extract(r.event_json, '$.context.provider') AS provider,
                   json_extract(r.event_json, '$.context.role') AS turn_role,
                   json_extract(r.event_json, '$.content.url') AS url,
                   {_VOICE_VERIFY_COLS_SQL}
            FROM raw_events r
            WHERE r.id = ? AND r.deleted = 0"""
        + (" AND " + _agent_raw_scope_sql(conn, "r", at_ms=now) if enforce_agent_privacy else ""),
        (target_id,),
    ).fetchone()
    if raw_row is None:
        raise HTTPException(status_code=404, detail="Raw event not found")
    if enforce_agent_privacy and raw_row["privacy_tier"] == "local_only":
        raise HTTPException(status_code=404, detail="Raw event not found")
    if privacy == "local_only" and raw_row["privacy_tier"] != "local_only":
        raise HTTPException(status_code=404, detail="Raw event not found")

    ep_id = str(raw_row["episode_id"]) if raw_row["episode_id"] else None
    if not ep_id:
        ee_row = conn.execute(
            "SELECT episode_id FROM episode_events WHERE raw_id = ? ORDER BY episode_id LIMIT 1",
            (target_id,),
        ).fetchone()
        ep_id = str(ee_row["episode_id"]) if ee_row else None

    episode_out: dict[str, Any] | None = None
    if ep_id:
        ep_priv_sql = "AND " + episode_scope_sql(at_ms=now) if enforce_agent_privacy else ""
        ep_row = conn.execute(
            f"""SELECT id, title, summary, overview, project, primary_source,
                       t_start, t_end, status, privacy_tier, curated_by
                FROM episodes WHERE id = ? {ep_priv_sql}""",
            (ep_id,),
        ).fetchone()
        if ep_row is not None:
            ep_title, _ = _maybe_redact(str(ep_row["title"] or ""), redact_preview=redact_preview)
            ep_summary, _ = _maybe_redact(str(ep_row["summary"] or ""), redact_preview=redact_preview)
            ep_src = str(ep_row["primary_source"] or raw_row["source"])
            ep_status = str(ep_row["status"] or "curated")
            episode_out = {
                "episode_id": str(ep_row["id"]),
                "title": ep_title,
                "summary": ep_summary,
                "project": _norm_project(ep_row["project"]),
                "primary_source": ep_src,
                "primary_source_label": _label_for_source(ep_src),
                "status": ep_status,
                "status_label": _STATUS_LABELS.get(ep_status, ep_status),
                "privacy_tier": str(ep_row["privacy_tier"] or "local_only"),
                "t_start": int(ep_row["t_start"] or 0),
                "t_end": int(ep_row["t_end"] or 0),
            }

    ep_siblings_map = (
        _fetch_episode_siblings_batched(
            conn,
            [ep_id],
            enforce_agent_privacy=enforce_agent_privacy,
            now=now,
            anchors=[
                (
                    ep_id,
                    target_id,
                    int(raw_row["t_start"] or 0),
                    str(raw_row["session_id"] or "").strip(),
                )
            ],
            context_window=context_window,
        )
        if context_window > 0 and ep_id
        else {}
    )
    exchange_window = _build_exchange_window(
        raw_row,
        ep_siblings_map.get(ep_id, []) if ep_id else [],
        context_window=context_window,
        redact_preview=redact_preview,
    )

    # Reverse provenance via idx_mem_ev_raw and idx_dec_ev_raw
    mem_priv_sql = (
        f"AND m.privacy_tier != 'local_only' AND m.needs_review = 0 AND {evidence_sql('memory', 'm', at_ms=now)}"
        if enforce_agent_privacy else ""
    )
    m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    derived_mem_rows = conn.execute(
        f"""SELECT m.*
            FROM memory_evidence me
            JOIN memories m ON m.id = me.memory_id
            WHERE me.raw_id = ? AND m.deleted = 0 {mem_priv_sql}
            ORDER BY COALESCE(m.updated_at, m.created_at, 0) DESC, m.id ASC""",
        (target_id,),
    ).fetchall()

    derived_memories: list[dict[str, Any]] = []
    for mr in derived_mem_rows:
        mk = str(mr["kind"] or "fact")
        title, ch_t = _maybe_redact(str(mr["title"] or ""), redact_preview=redact_preview)
        body, ch_b = _maybe_redact(str(mr["body"] or ""), redact_preview=redact_preview)
        exp_val = _row_val(mr, m_cols, "expires_at")
        is_expired = bool(exp_val is not None and int(exp_val) <= now)
        is_decayed = bool(_row_val(mr, m_cols, "decayed", 0))
        needs_rev = bool(mr["needs_review"])
        status = "expired" if is_expired else ("decayed" if is_decayed else ("needs_review" if needs_rev else "active"))
        derived_memories.append(
            {
                "id": str(mr["id"]),
                "artifact_type": "memory",
                "kind": mk,
                "kind_label": _MEM_KIND_META.get(mk, {"label": mk})["label"],
                "title": title,
                "body": body,
                "project": _norm_project(mr["project"]),
                "scope": str(_row_val(mr, m_cols, "scope") or ("project" if mr["project"] else "global")),
                "privacy_tier": str(mr["privacy_tier"] or "local_only"),
                "status": status,
                "active": status == "active",
                "usage_count": int(_row_val(mr, m_cols, "usage_count", 0) or 0),
                "procedural": bool(_row_val(mr, m_cols, "procedural", 0)) or mk == "procedure",
                "decayed": is_decayed,
                "needs_review": needs_rev,
                "updated_at": int(mr["updated_at"] or mr["created_at"] or 0),
                "redacted": ch_t or ch_b,
            }
        )

    dec_priv_sql = (
        f"AND d.privacy_tier != 'local_only' AND {evidence_sql('decision', 'd', at_ms=now)}"
        if enforce_agent_privacy
        else ""
    )
    derived_dec_rows = conn.execute(
        f"""SELECT d.*
            FROM decision_evidence de
            JOIN decisions d ON d.id = de.decision_id
            WHERE de.raw_id = ? {dec_priv_sql}
            ORDER BY COALESCE(d.updated_at, d.created_at, d.valid_at, 0) DESC, d.id ASC""",
        (target_id,),
    ).fetchall()

    derived_decisions: list[dict[str, Any]] = []
    for dr in derived_dec_rows:
        topic, ch_t = _maybe_redact(str(dr["topic"] or ""), redact_preview=redact_preview)
        stmt, ch_s = _maybe_redact(str(dr["statement"] or ""), redact_preview=redact_preview)
        st = str(dr["status"] or "active")
        derived_decisions.append(
            {
                "id": str(dr["id"]),
                "artifact_type": "decision",
                "kind": "decision",
                "kind_label": _MEM_KIND_META["decision"]["label"],
                "topic": topic,
                "title": topic,
                "statement": stmt,
                "body": stmt,
                "project": _norm_project(dr["project"]),
                "status": st,
                "active": st == "active",
                "authority": str(dr["authority"] or "observed"),
                "confidence": float(dr["confidence"] or 0.0),
                "superseded_by": str(dr["superseded_by"]) if dr["superseded_by"] else None,
                "privacy_tier": str(dr["privacy_tier"] or "local_only"),
                "updated_at": int(dr["updated_at"] or dr["created_at"] or dr["valid_at"] or 0),
                "redacted": ch_t or ch_s,
            }
        )

    if enforce_agent_privacy:
        hide_withheld_successors(conn, derived_decisions)

    # Bounded top L1 links via idx_links_src / idx_links_dst
    link_rows = conn.execute(
        """SELECT id, src_id, dst_id, relation, confidence, evidence, method, created_at
           FROM (
               SELECT id, src_id, dst_id, relation, confidence, evidence, method, created_at
               FROM links WHERE src_id = ?
               UNION ALL
               SELECT id, src_id, dst_id, relation, confidence, evidence, method, created_at
               FROM links WHERE dst_id = ? AND src_id != ?
           )
           ORDER BY confidence DESC, created_at DESC
           LIMIT ?""",
        (target_id, target_id, target_id, _MAX_L1_LINKS),
    ).fetchall()

    peer_ids = list(
        dict.fromkeys(
            str(lr["dst_id"]) if str(lr["src_id"]) == target_id else str(lr["src_id"])
            for lr in link_rows
        )
    )
    peer_priv_sql = (
        "AND " + _agent_raw_scope_sql(conn, "", at_ms=now)
        if enforce_agent_privacy
        else ""
    )
    peer_rows = _batched_fetch(
        conn,
        f"""SELECT id, source, title, substr(body_text, 1, 200) AS snippet, t_start, privacy_tier
            FROM raw_events
            WHERE id IN ({{ph}}) AND deleted = 0 {peer_priv_sql}""",
        peer_ids,
    )
    peer_map = {str(p["id"]): p for p in peer_rows}

    l1_links: list[dict[str, Any]] = []
    for lr in link_rows:
        outgoing = str(lr["src_id"]) == target_id
        peer_id = str(lr["dst_id"]) if outgoing else str(lr["src_id"])
        peer = peer_map.get(peer_id)
        if peer is None:
            continue
        p_src = str(peer["source"] or "unknown")
        p_title, _ = _maybe_redact(str(peer["title"] or ""), redact_preview=redact_preview)
        p_snip, _ = _maybe_redact(
            str(peer["snippet"] or "").replace("\n", " ").strip()[:200],
            redact_preview=redact_preview,
        )
        ev_note, _ = _maybe_redact(str(lr["evidence"] or ""), redact_preview=redact_preview)
        l1_links.append(
            {
                "link_id": str(lr["id"]),
                "direction": "outgoing" if outgoing else "incoming",
                "relation": str(lr["relation"] or "related"),
                "confidence": float(lr["confidence"] or 0.0),
                "method": str(lr["method"] or ""),
                "evidence": ev_note,
                "peer_raw_id": peer_id,
                "peer_source": p_src,
                "peer_source_label": _label_for_source(p_src),
                "peer_title": p_title,
                "peer_snippet": p_snip,
                "peer_t_start": int(peer["t_start"] or 0),
                "peer_privacy_tier": str(peer["privacy_tier"] or "local_only"),
            }
        )

    src = str(raw_row["source"] or "unknown")
    body_prev_raw = str(raw_row["body_preview"] or "")
    body_prev, ch_b = _maybe_redact(body_prev_raw, redact_preview=redact_preview)
    snip, ch_s = _maybe_redact(body_prev_raw.replace("\n", " ").strip()[:480], redact_preview=redact_preview)
    title, ch_t = _maybe_redact(str(raw_row["title"] or ""), redact_preview=redact_preview)
    sess_name, ch_sn = _maybe_redact_opt(raw_row["session_name"], redact_preview=redact_preview)
    locator, ch_loc = _maybe_redact_opt(raw_row["locator"], redact_preview=redact_preview)
    url_val, ch_url = _maybe_redact_opt(raw_row["url"], redact_preview=redact_preview)
    body_char_len = int(raw_row["body_char_len"] or len(body_prev_raw))
    has_blob = bool(raw_row["has_blob"])
    priv_tier = str(raw_row["privacy_tier"] or "local_only")
    public_ep_id = ep_id if (not enforce_agent_privacy or episode_out is not None) else None

    tv_raw = _classify_row_transcript(raw_row)
    target_raw: dict[str, Any] = {
        "raw_id": target_id,
        "id": target_id,
        "artifact_type": "raw",
        "source": src,
        "source_label": _label_for_source(src),
        "connector": str(raw_row["connector"] or ""),
        "kind": str(raw_row["kind"] or ""),
        "actor": str(raw_row["actor"] or "unknown"),
        "turn_role": str(raw_row["turn_role"] or ""),
        "project": _norm_project(raw_row["project"]),
        "episode_id": public_ep_id,
        "session_id": str(raw_row["session_id"]) if raw_row["session_id"] else None,
        "session_name": sess_name,
        "provider": str(raw_row["provider"]) if raw_row["provider"] else None,
        "t_start": int(raw_row["t_start"] or 0),
        "t_end": int(raw_row["t_end"] or raw_row["t_start"] or 0),
        "privacy_tier": priv_tier,
        "privacy_label": _PRIVACY_LABELS.get(priv_tier, priv_tier),
        "title": title,
        "snippet": snip,
        "body_preview": body_prev,
        "body_char_len": body_char_len,
        "has_blob": has_blob,
        "truncated": has_blob or body_char_len > len(body_prev_raw),
        "locator": locator,
        "url": url_val,
        "redacted": ch_b or ch_s or ch_t or ch_sn or ch_loc or ch_url,
    }
    if tv_raw is not None:
        target_raw["transcript_status"] = tv_raw["status"]
        target_raw["transcript_status_label"] = tv_raw["label"]
        target_raw["asr_engine"] = tv_raw["asr_engine"]
        target_raw["verified_at_ms"] = tv_raw["verified_at_ms"]
        target_raw["has_raw_asr_backup"] = tv_raw["has_raw_asr_backup"]

    return {
        "target_kind": "raw",
        "target_id": target_id,
        "target": target_raw,
        "privacy": privacy,
        "redact_preview": redact_preview,
        "context_window": context_window,
        "episode": episode_out,
        "exchange_window": exchange_window,
        "derived_memories": derived_memories,
        "derived_decisions": derived_decisions,
        "derived_count": len(derived_memories) + len(derived_decisions),
        "l1_links": l1_links,
        "evidence_groups": [],
        "shared_artifacts": [],
        "supersession_chain": [],
        "query_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


_RAW_GRAPH_COLS_SQL = (
    "r.id, r.id AS raw_id, r.source, r.connector, r.kind, "
    "r.t_start, r.t_end, r.actor, r.project, r.episode_id, "
    "r.privacy_tier, r.title, substr(r.body_text, 1, 200) AS snippet, "
    "CASE WHEN r.body_blob_sha256 IS NOT NULL AND r.body_blob_sha256 != '' THEN 1 ELSE 0 END AS has_blob, "
    "r.locator, "
    "json_extract(r.event_json, '$.context.session_id') AS session_id, "
    "json_extract(r.event_json, '$.context.session_name') AS session_name, "
    "json_extract(r.event_json, '$.context.role') AS turn_role, "
    "json_extract(r.event_json, '$.content.url') AS url, "
    + _VOICE_VERIFY_COLS_SQL
)


def _graph_node_memory(
    item: dict[str, Any], *, column: int, is_focus: bool = False
) -> dict[str, Any]:
    proj = item["project"]
    return {
        "id": item["id"],
        "node_kind": "memory",
        "column": column,
        "label": item["title"],
        "sublabel": f"{item['kind_label']} · {proj or '全局'}",
        "project": proj,
        "kind": item["kind"],
        "privacy_tier": item["privacy_tier"],
        "status": item["status"],
        "degree": 0,
        "is_focus": is_focus,
        "meta": {
            "artifact_type": "memory",
            "kind_label": item["kind_label"],
            "scope": item["scope"],
            "scope_label": item["scope_label"],
            "tags": item["tags"],
            "usage_count": item["usage_count"],
            "procedural": item["procedural"],
            "decayed": item["decayed"],
            "manual_edited": item["manual_edited"],
            "needs_review": item["needs_review"],
            "evidence_count": item["evidence_count"],
            "shared_evidence_count": item["shared_evidence_count"],
            "updated_at": item["updated_at"],
            "redacted": item["redacted"],
        },
    }


def _graph_node_decision(
    item: dict[str, Any], *, column: int, is_focus: bool = False
) -> dict[str, Any]:
    proj = item["project"]
    return {
        "id": item["id"],
        "node_kind": "decision",
        "column": column,
        "label": item["topic"],
        "sublabel": f"决策 · {proj or '全局'} · {item['status_label']}",
        "project": proj,
        "kind": "decision",
        "privacy_tier": item["privacy_tier"],
        "status": item["status"],
        "degree": 0,
        "is_focus": is_focus,
        "meta": {
            "artifact_type": "decision",
            "kind_label": item["kind_label"],
            "status_label": item["status_label"],
            "authority": item["authority"],
            "confidence": item["confidence"],
            "superseded_by": item["superseded_by"],
            "supersedes": item["supersedes"],
            "valid_at": item["valid_at"],
            "evidence_count": item["evidence_count"],
            "shared_evidence_count": item["shared_evidence_count"],
            "updated_at": item["updated_at"],
            "redacted": item["redacted"],
        },
    }


def _graph_node_raw(
    row: sqlite3.Row,
    *,
    public_ep_id: str | None,
    column: int,
    redact_preview: bool,
    is_focus: bool = False,
) -> dict[str, Any]:
    r_keys = set(row.keys())
    rid = str(row["id"])
    src = str(row["source"] or "unknown")
    src_label = _label_for_source(src)
    actor = str(row["actor"] or "unknown")
    actor_label_raw = _label_for_actor(actor)
    actor_label, ch_act = _maybe_redact(actor_label_raw, redact_preview=redact_preview)
    title, ch_t = _maybe_redact(str(row["title"] or ""), redact_preview=redact_preview)
    snippet_raw = str(row["snippet"] or "").replace("\n", " ").strip()[:200]
    snippet, ch_s = _maybe_redact(snippet_raw, redact_preview=redact_preview)
    sess_name, ch_sn = _maybe_redact_opt(
        row["session_name"] if "session_name" in r_keys else None, redact_preview=redact_preview
    )
    locator, ch_loc = _maybe_redact_opt(
        row["locator"] if "locator" in r_keys else None, redact_preview=redact_preview
    )
    url_val, ch_url = _maybe_redact_opt(
        row["url"] if "url" in r_keys else None, redact_preview=redact_preview
    )
    priv_tier = str(row["privacy_tier"] or "local_only")
    label = title or snippet[:48] or src_label
    tv = _classify_row_transcript(row)
    meta: dict[str, Any] = {
        "raw_id": rid,
        "source": src,
        "source_label": src_label,
        "connector": str(row["connector"] or "") if "connector" in r_keys else "",
        "actor": actor,
        "actor_label": actor_label,
        "turn_role": str(row["turn_role"] or "") if "turn_role" in r_keys else "",
        "episode_id": public_ep_id,
        "session_id": str(row["session_id"]) if "session_id" in r_keys and row["session_id"] else None,
        "session_name": sess_name,
        "locator": locator,
        "url": url_val,
        "snippet": snippet,
        "t_start": int(row["t_start"] or 0),
        "has_blob": bool(row["has_blob"]) if "has_blob" in r_keys else False,
        "derived_count": 0,
        "is_shared_hub": False,
        "redacted": ch_t or ch_s or ch_sn or ch_loc or ch_url or ch_act,
    }
    if tv is not None:
        meta["transcript_status"] = tv["status"]
        meta["transcript_status_label"] = tv["label"]
        meta["asr_engine"] = tv["asr_engine"]
    return {
        "id": rid,
        "node_kind": "raw",
        "column": column,
        "label": label,
        "sublabel": f"{src_label} · {actor_label}" if actor_label else src_label,
        "project": _norm_project(row["project"]) if "project" in r_keys else None,
        "kind": src,
        "privacy_tier": priv_tier,
        "status": "active",
        "degree": 0,
        "is_focus": is_focus,
        "meta": meta,
    }


def _graph_node_episode(
    ep_row: sqlite3.Row,
    *,
    column: int,
    ev_count: int,
    redact_preview: bool,
    is_focus: bool = False,
) -> dict[str, Any]:
    ep_id = str(ep_row["id"])
    ep_src = str(ep_row["primary_source"] or "unknown")
    src_label = _label_for_source(ep_src)
    ep_title, ch_t = _maybe_redact(str(ep_row["title"] or ""), redact_preview=redact_preview)
    ep_summary, ch_s = _maybe_redact(str(ep_row["summary"] or ""), redact_preview=redact_preview)
    ep_status = str(ep_row["status"] or "curated")
    return {
        "id": ep_id,
        "node_kind": "episode",
        "column": column,
        "label": ep_title or f"{src_label} 情景",
        "sublabel": f"{src_label} · {ev_count} 条原文",
        "project": _norm_project(ep_row["project"]),
        "kind": "episode",
        "privacy_tier": str(ep_row["privacy_tier"] or "local_only"),
        "status": ep_status,
        "degree": 0,
        "is_focus": is_focus,
        "meta": {
            "episode_id": ep_id,
            "summary": ep_summary,
            "primary_source": ep_src,
            "primary_source_label": src_label,
            "t_start": int(ep_row["t_start"] or 0),
            "t_end": int(ep_row["t_end"] or 0),
            "evidence_count": ev_count,
            "synthetic": False,
            "synthetic_source_cluster": False,
            "redacted": ch_t or ch_s,
        },
    }


def _graph_node_source_cluster(
    source: str, *, column: int, ev_count: int, privacy_tier: str
) -> dict[str, Any]:
    src = source or "unknown"
    src_label = _label_for_source(src)
    return {
        "id": f"src:{src}",
        "node_kind": "episode",
        "column": column,
        "label": src_label,
        "sublabel": f"{ev_count} 条独立原文",
        "project": None,
        "kind": "source_cluster",
        "privacy_tier": privacy_tier,
        "status": "orphan",
        "degree": 0,
        "is_focus": False,
        "meta": {
            "source": src,
            "source_label": src_label,
            "evidence_count": ev_count,
            "synthetic": True,
            "synthetic_source_cluster": True,
            "redacted": False,
        },
    }


def _fetch_episode_meta_for_raws(
    conn: sqlite3.Connection,
    raw_rows: dict[str, sqlite3.Row],
    *,
    enforce_agent_privacy: bool,
    now: int | None = None,
) -> tuple[dict[str, str | None], dict[str, sqlite3.Row]]:
    """Map each raw_id -> primary episode_id (masked if suppressed) and fetch allowed episode rows."""
    raw_ids = sorted(raw_rows.keys())
    if not raw_ids:
        return {}, {}
    raw_ep_map: dict[str, str | None] = {}
    cand_eps: list[str] = []
    seen_eps: set[str] = set()
    for rid in raw_ids:
        r = raw_rows[rid]
        ep = str(r["episode_id"]) if r["episode_id"] else None
        raw_ep_map[rid] = ep
        if ep and ep not in seen_eps:
            seen_eps.add(ep)
            cand_eps.append(ep)
    for lr in _batched_fetch(
        conn,
        "SELECT raw_id, episode_id FROM episode_events WHERE raw_id IN ({ph}) ORDER BY raw_id, episode_id",
        raw_ids,
    ):
        rid = str(lr["raw_id"])
        ep = str(lr["episode_id"])
        if not raw_ep_map.get(rid):
            raw_ep_map[rid] = ep
        if ep not in seen_eps:
            seen_eps.add(ep)
            cand_eps.append(ep)

    eff_now = now_ms() if now is None else int(now)
    ep_priv_sql = "AND " + episode_scope_sql(at_ms=eff_now) if enforce_agent_privacy else ""
    ep_rows = _batched_fetch(
        conn,
        f"""SELECT id, title, summary, project, primary_source, t_start, t_end, status, privacy_tier
            FROM episodes WHERE id IN ({{ph}}) {ep_priv_sql}""",
        cand_eps,
    )
    ep_meta_map: dict[str, sqlite3.Row] = {str(e["id"]): e for e in ep_rows}
    public_ep_map: dict[str, str | None] = {}
    for rid, ep in raw_ep_map.items():
        if ep and ep in ep_meta_map:
            public_ep_map[rid] = ep
        else:
            public_ep_map[rid] = None
    return public_ep_map, ep_meta_map


def _fetch_shared_entity_edges_for_artifacts(
    conn: sqlite3.Connection,
    *,
    mem_ids: list[str],
    dec_ids: list[str],
    redact_preview: bool,
) -> list[dict[str, Any]]:
    """Query `entity_edges` strictly on `item_kind IN ('memory', 'decision')` — NEVER `raw`."""
    ent_to_items: dict[str, list[tuple[str, float]]] = defaultdict(list)
    if mem_ids:
        for r in _batched_fetch(
            conn,
            "SELECT entity, item_id, weight FROM entity_edges WHERE item_kind = 'memory' AND item_id IN ({ph})",
            sorted(mem_ids),
        ):
            ent_to_items[str(r["entity"])].append((str(r["item_id"]), float(r["weight"] or 1.0)))
    if dec_ids:
        for r in _batched_fetch(
            conn,
            "SELECT entity, item_id, weight FROM entity_edges WHERE item_kind = 'decision' AND item_id IN ({ph})",
            sorted(dec_ids),
        ):
            ent_to_items[str(r["entity"])].append((str(r["item_id"]), float(r["weight"] or 1.0)))

    pair_entities: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
    for ent, members in ent_to_items.items():
        uniq = sorted({iid: w for iid, w in members}.items())
        if len(uniq) < 2 or len(uniq) > 25:
            continue
        for i in range(len(uniq)):
            id_a, wa = uniq[i]
            for j in range(i + 1, len(uniq)):
                id_b, wb = uniq[j]
                pair_entities[(id_a, id_b)].append((ent, min(wa, wb)))

    ranked = sorted(
        pair_entities.items(),
        key=lambda kv: (-len(kv[1]), -sum(w for _, w in kv[1]), kv[0][0], kv[0][1]),
    )[:_GRAPH_MAX_SHARED_ENTITY_EDGES]

    edges: list[dict[str, Any]] = []
    for (id_a, id_b), ent_list in ranked:
        top_ents = [e for e, _ in sorted(ent_list, key=lambda x: (-x[1], x[0]))[:3]]
        safe_ents = [_maybe_redact(e, redact_preview=redact_preview)[0] for e in top_ents]
        label = " · ".join(safe_ents)
        edges.append(
            {
                "id": f"e:shared_entity:{id_a}->{id_b}",
                "src": id_a,
                "dst": id_b,
                "edge_kind": "shared_entity",
                "weight": len(ent_list),
                "label": label,
            }
        )
    return edges


def _fetch_graph_l1_links(
    conn: sqlite3.Connection,
    *,
    raw_ids: list[str],
    enforce_agent_privacy: bool,
    redact_preview: bool,
    now: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, sqlite3.Row]]:
    """Fetch bounded top `_GRAPH_MAX_L1_LINKS` L1 links incident to `raw_ids` via indexed queries."""
    if not raw_ids:
        return [], {}
    uniq_ids = sorted(set(raw_ids))
    src_rows = _batched_fetch(
        conn,
        "SELECT id, src_id, dst_id, relation, confidence, evidence, method, created_at "
        "FROM links WHERE src_id IN ({ph})",
        uniq_ids,
    )
    dst_rows = _batched_fetch(
        conn,
        "SELECT id, src_id, dst_id, relation, confidence, evidence, method, created_at "
        "FROM links WHERE dst_id IN ({ph})",
        uniq_ids,
    )
    dedup: dict[str, sqlite3.Row] = {}
    for lr in (*src_rows, *dst_rows):
        dedup[str(lr["id"])] = lr
    if not dedup:
        return [], {}

    sorted_links = sorted(
        dedup.values(),
        key=lambda r: (-float(r["confidence"] or 0.0), -int(r["created_at"] or 0), str(r["id"])),
    )

    # Batch-validate endpoint raw_events so deleted, expired, suppressed voice, or local_only peers NEVER leak
    endpoint_ids = sorted(
        {str(lr["src_id"]) for lr in sorted_links[: _GRAPH_MAX_L1_LINKS * 4]}
        | {str(lr["dst_id"]) for lr in sorted_links[: _GRAPH_MAX_L1_LINKS * 4]}
    )
    eff_now = now_ms() if now is None else int(now)
    priv_sql = (
        "AND " + _agent_raw_scope_sql(conn, "r", at_ms=eff_now)
        if enforce_agent_privacy
        else ""
    )
    ep_raw_rows = _batched_fetch(
        conn,
        f"SELECT {_RAW_GRAPH_COLS_SQL} FROM raw_events r WHERE r.id IN ({{ph}}) AND r.deleted = 0 {priv_sql}",
        endpoint_ids,
    )
    valid_raw_map: dict[str, sqlite3.Row] = {str(r["id"]): r for r in ep_raw_rows}

    kept_links: list[dict[str, Any]] = []
    for lr in sorted_links:
        s_id, d_id = str(lr["src_id"]), str(lr["dst_id"])
        if s_id == d_id or s_id not in valid_raw_map or d_id not in valid_raw_map:
            continue
        rel = str(lr["relation"] or "related")
        ev_txt, _ = _maybe_redact(str(lr["evidence"] or ""), redact_preview=redact_preview)
        kept_links.append(
            {
                "id": f"e:l1_link:{lr['id']}",
                "src": s_id,
                "dst": d_id,
                "edge_kind": "l1_link",
                "weight": round(float(lr["confidence"] or 0.5), 3),
                "label": ev_txt[:60] if ev_txt else rel,
            }
        )
        if len(kept_links) >= _GRAPH_MAX_L1_LINKS:
            break
    return kept_links, valid_raw_map


def _finalize_graph_response(
    *,
    mode: str,
    focus_id: str | None,
    truncated: bool,
    nodes_by_id: dict[str, dict[str, Any]],
    raw_edges: list[dict[str, Any]],
    t0: float,
) -> dict[str, Any]:
    # Deduplicate edges and strictly drop any edge whose endpoint isn't in nodes_by_id
    dedup_edges: dict[tuple[str, str, str], dict[str, Any]] = {}
    for e in raw_edges:
        src, dst, kind = str(e["src"]), str(e["dst"]), str(e["edge_kind"])
        if src == dst or src not in nodes_by_id or dst not in nodes_by_id:
            continue
        key = (src, dst, kind)
        prev = dedup_edges.get(key)
        if prev is None or float(e.get("weight", 1)) > float(prev.get("weight", 1)):
            dedup_edges[key] = {
                "id": str(e["id"]),
                "src": src,
                "dst": dst,
                "edge_kind": kind,
                "weight": e.get("weight", 1),
                "label": str(e.get("label") or ""),
            }

    edges = sorted(dedup_edges.values(), key=lambda x: (x["edge_kind"], x["src"], x["dst"]))

    deg: dict[str, int] = defaultdict(int)
    raw_derived: dict[str, int] = defaultdict(int)
    edge_counts: dict[str, int] = defaultdict(int)
    for e in edges:
        deg[e["src"]] += 1
        deg[e["dst"]] += 1
        edge_counts[e["edge_kind"]] += 1
        if e["edge_kind"] == "grounded_by":
            raw_derived[e["src"]] += 1

    for nid, node in nodes_by_id.items():
        node["degree"] = deg.get(nid, 0)
        if node["node_kind"] == "raw":
            dc = raw_derived.get(nid, 0)
            node["meta"]["derived_count"] = dc
            node["meta"]["is_shared_hub"] = dc >= 2

    nodes = sorted(
        nodes_by_id.values(),
        key=lambda n: (int(n["column"]), 0 if n.get("is_focus") else 1, -int(n["degree"]), str(n["id"])),
    )

    mem_cnt = sum(1 for n in nodes if n["node_kind"] == "memory")
    dec_cnt = sum(1 for n in nodes if n["node_kind"] == "decision")
    raw_cnt = sum(1 for n in nodes if n["node_kind"] == "raw")
    ep_cnt = sum(1 for n in nodes if n["node_kind"] == "episode")
    shared_hubs = sum(
        1 for n in nodes if n["node_kind"] == "raw" and bool(n["meta"].get("is_shared_hub"))
    )

    return {
        "mode": mode,
        "focus_id": focus_id,
        "truncated": truncated,
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "total_nodes": len(nodes),
            "total_edges": len(edges),
            "artifacts": mem_cnt + dec_cnt,
            "memories": mem_cnt,
            "decisions": dec_cnt,
            "raw_events": raw_cnt,
            "episodes": ep_cnt,
            "shared_raw_hubs": shared_hubs,
            "edge_counts": dict(sorted(edge_counts.items())),
            "query_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        },
    }


def _build_flow_graph(
    conn: sqlite3.Connection,
    *,
    focus_id: str | None,
    project: str | None,
    kind: str | None,
    privacy: Literal["all", "agent", "local_only"],
    enforce_agent_privacy: bool,
    include_superseded: bool,
    include_dismissed: bool,
    redact_preview: bool,
    include_entities: bool,
    include_l1_links: bool,
    q: str,
    node_budget: int,
    adjs: dict[str, dict[str, Any]],
    t0: float,
    now: int,
) -> dict[str, Any]:
    if privacy == "local_only" and redact_preview:
        return _finalize_graph_response(
            mode="flow", focus_id=focus_id, truncated=False, nodes_by_id={}, raw_edges=[], t0=t0
        )

    m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    d_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(decisions)").fetchall()}

    query_tokens = [tok for tok in q.strip().casefold().split() if tok]
    ev_priv_sql = (
        "AND " + _agent_raw_scope_sql(conn, "r", at_ms=now)
        if enforce_agent_privacy
        else ""
    )
    max_flow_arts = min(_GRAPH_FLOW_MAX_ARTIFACTS, node_budget)
    page = select_flow_page(
        conn,
        memory_columns=m_cols,
        focus_id=focus_id,
        project=project,
        kind=kind,
        agent=enforce_agent_privacy,
        check_citations=True,
        private_only=privacy == "local_only",
        include_superseded=include_superseded,
        include_dismissed=include_dismissed,
        dismissed=[key for key, feedback in adjs.items() if feedback["verdict"] in _DISMISS_VERDICTS],
        now=now,
        limit=None if query_tokens else max_flow_arts,
    )
    truncated = page.truncated
    pre_shared_counts = page.shared
    supersedes_map = page.supersedes
    kept_mem_rows = _atlas_page_rows(conn, "memories", page.memory_ids)
    kept_dec_rows = _atlas_page_rows(conn, "decisions", page.decision_ids)

    # Batched evidence fetch with full raw graph columns (ZERO N+1, ZERO blobs)
    mem_ev_rows = _batched_fetch(
        conn,
        f"""SELECT me.memory_id AS owner_id, {_RAW_GRAPH_COLS_SQL}
            FROM memory_evidence me
            JOIN raw_events r ON r.id = me.raw_id
            WHERE me.memory_id IN ({{ph}}) AND r.deleted = 0 {ev_priv_sql}
            ORDER BY me.memory_id, r.t_start DESC, r.id ASC""",
        [str(m["id"]) for m in kept_mem_rows],
    )
    dec_ev_rows = _batched_fetch(
        conn,
        f"""SELECT de.decision_id AS owner_id, {_RAW_GRAPH_COLS_SQL}
            FROM decision_evidence de
            JOIN raw_events r ON r.id = de.raw_id
            WHERE de.decision_id IN ({{ph}}) AND r.deleted = 0 {ev_priv_sql}
            ORDER BY de.decision_id, r.t_start DESC, r.id ASC""",
        [str(d["id"]) for d in kept_dec_rows],
    )

    mem_ev_map: dict[str, list[sqlite3.Row]] = defaultdict(list)
    dec_ev_map: dict[str, list[sqlite3.Row]] = defaultdict(list)
    raw_row_map: dict[str, sqlite3.Row] = {}
    for r in mem_ev_rows:
        rid = str(r["raw_id"])
        mem_ev_map[str(r["owner_id"])].append(r)
        raw_row_map[rid] = r
    for r in dec_ev_rows:
        rid = str(r["raw_id"])
        dec_ev_map[str(r["owner_id"])].append(r)
        raw_row_map[rid] = r

    public_ep_map, ep_meta_map = _fetch_episode_meta_for_raws(
        conn, raw_row_map, enforce_agent_privacy=enforce_agent_privacy, now=now
    )

    # Shared-evidence degree map across kept artifacts
    raw_to_owners: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for mid, rlist in mem_ev_map.items():
        for r in rlist:
            raw_to_owners[str(r["raw_id"])].add(("memory", mid))
    for did, rlist in dec_ev_map.items():
        for r in rlist:
            raw_to_owners[str(r["raw_id"])].add(("decision", did))

    def _matches(haystack: str) -> bool:
        return not (query_tokens and not all(tok in haystack for tok in query_tokens))

    artifacts: list[dict[str, Any]] = []
    for m in kept_mem_rows:
        mid = str(m["id"])
        ev_rows = mem_ev_map.get(mid, [])
        ep_ids = list(dict.fromkeys(ep for r in ev_rows if (ep := public_ep_map.get(str(r["raw_id"])))))
        shared_ev = (
            pre_shared_counts.get(("memory", mid), 0)
            if pre_shared_counts is not None
            else sum(1 for r in ev_rows if len(raw_to_owners.get(str(r["raw_id"]), set())) > 1)
        )
        item, hay = _serialize_memory_item(
            m,
            m_cols,
            now=now,
            ev_rows=ev_rows,
            episode_ids=ep_ids,
            shared_evidence_count=shared_ev,
            shared_artifact_count=0,
            feedback=adjs.get(f"memory:{mid}"),
            search_text=bool(query_tokens),
            redact_preview=redact_preview,
        )
        if _matches(hay):
            artifacts.append(item)

    for d in kept_dec_rows:
        did = str(d["id"])
        ev_rows = dec_ev_map.get(did, [])
        ep_ids = list(dict.fromkeys(ep for r in ev_rows if (ep := public_ep_map.get(str(r["raw_id"])))))
        shared_ev = (
            pre_shared_counts.get(("decision", did), 0)
            if pre_shared_counts is not None
            else sum(1 for r in ev_rows if len(raw_to_owners.get(str(r["raw_id"]), set())) > 1)
        )
        item, hay = _serialize_decision_item(
            d,
            d_cols,
            now=now,
            ev_rows=ev_rows,
            episode_ids=ep_ids,
            shared_evidence_count=shared_ev,
            shared_artifact_count=0,
            supersedes=supersedes_map.get(did, []),
            feedback=adjs.get(f"decision:{did}"),
            search_text=bool(query_tokens),
            redact_preview=redact_preview,
        )
        if _matches(hay):
            artifacts.append(item)

    if not artifacts:
        return _finalize_graph_response(
            mode="flow", focus_id=focus_id, truncated=False, nodes_by_id={}, raw_edges=[], t0=t0
        )

    # Deterministic priority ranking: focus first, then active, shared-evidence hubs, usage, recency
    artifacts.sort(
        key=lambda a: (
            0 if (focus_id and a["id"] == focus_id) else 1,
            0 if a["active"] else 1,
            -int(a["shared_evidence_count"]),
            -int(a["evidence_count"]),
            -int(a.get("usage_count") or 0),
            -int(a["updated_at"]),
            str(a["id"]),
        )
    )

    if len(artifacts) > max_flow_arts:
        artifacts = artifacts[:max_flow_arts]
        truncated = True

    # Recompute raw degree strictly within the selected artifact slice
    sel_raw_deg: dict[str, int] = defaultdict(int)
    for a in artifacts:
        for rid in a["evidence_ids"]:
            sel_raw_deg[rid] += 1

    def _cluster_id_for_raw(rid: str) -> str:
        ep_id = public_ep_map.get(rid)
        if ep_id:
            return ep_id
        r = raw_row_map[rid]
        return f"src:{str(r['source'] or 'unknown')}"

    # Check if full slice fits inside `node_budget`; otherwise run deterministic connected greedy packing
    all_sel_raws = {rid for a in artifacts for rid in a["evidence_ids"] if rid in raw_row_map}
    all_sel_clusters = {_cluster_id_for_raw(rid) for rid in all_sel_raws}

    kept_artifact_ids: set[str] = set()
    kept_raw_ids: set[str] = set()
    kept_cluster_ids: set[str] = set()

    if len(artifacts) + len(all_sel_raws) + len(all_sel_clusters) <= node_budget:
        kept_artifact_ids = {a["id"] for a in artifacts}
        kept_raw_ids = set(all_sel_raws)
        kept_cluster_ids = set(all_sel_clusters)
    else:
        truncated = True
        art_ranked_raws: dict[str, list[str]] = {}
        for a in artifacts:
            rids = [rid for rid in a["evidence_ids"] if rid in raw_row_map]
            rids.sort(
                key=lambda rid: (
                    -sel_raw_deg[rid],
                    -int(raw_row_map[rid]["t_start"] or 0),
                    rid,
                )
            )
            art_ranked_raws[a["id"]] = rids

        # Pass 1: Coverage — add top prioritized artifacts with their highest-degree raw + episode cluster
        for a in artifacts:
            aid = a["id"]
            rids = art_ranked_raws[aid]
            add_nodes = {aid}
            if rids:
                top_rid = rids[0]
                add_nodes.add(top_rid)
                add_nodes.add(_cluster_id_for_raw(top_rid))
            current_total = len(kept_artifact_ids) + len(kept_raw_ids) + len(kept_cluster_ids)
            delta = sum(
                1
                for nid in add_nodes
                if nid not in kept_artifact_ids
                and nid not in kept_raw_ids
                and nid not in kept_cluster_ids
            )
            if current_total + delta > node_budget:
                # Always ensure at least the top artifact fits when node_budget >= 1
                if not kept_artifact_ids and current_total + 1 <= node_budget:
                    kept_artifact_ids.add(aid)
                continue
            kept_artifact_ids.add(aid)
            if rids:
                kept_raw_ids.add(rids[0])
                kept_cluster_ids.add(_cluster_id_for_raw(rids[0]))

        # Pass 2: Enrichment — fill remaining budget with additional shared/recent backing raws for kept artifacts
        candidate_extra_raws: list[str] = sorted(
            {
                rid
                for aid in kept_artifact_ids
                for rid in art_ranked_raws.get(aid, [])
                if rid not in kept_raw_ids
            },
            key=lambda rid: (-sel_raw_deg[rid], -int(raw_row_map[rid]["t_start"] or 0), rid),
        )
        for rid in candidate_extra_raws:
            cid = _cluster_id_for_raw(rid)
            delta = (0 if rid in kept_raw_ids else 1) + (0 if cid in kept_cluster_ids else 1)
            current_total = len(kept_artifact_ids) + len(kept_raw_ids) + len(kept_cluster_ids)
            if current_total + delta > node_budget:
                continue
            kept_raw_ids.add(rid)
            kept_cluster_ids.add(cid)

    # Assemble nodes and strong provenance edges
    nodes_by_id: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []

    kept_artifacts = [a for a in artifacts if a["id"] in kept_artifact_ids]
    for a in kept_artifacts:
        is_f = bool(focus_id and a["id"] == focus_id)
        if a["artifact_type"] == "memory":
            nodes_by_id[a["id"]] = _graph_node_memory(a, column=2, is_focus=is_f)
        else:
            nodes_by_id[a["id"]] = _graph_node_decision(a, column=2, is_focus=is_f)

    cluster_raw_counts: dict[str, int] = defaultdict(int)
    cluster_src_priv: dict[str, str] = {}
    for rid in sorted(kept_raw_ids):
        r = raw_row_map[rid]
        pub_ep = public_ep_map.get(rid)
        cid = _cluster_id_for_raw(rid)
        cluster_raw_counts[cid] += 1
        src = str(r["source"] or "unknown")
        if cid not in cluster_src_priv or str(r["privacy_tier"]) == "local_only":
            cluster_src_priv[cid] = str(r["privacy_tier"] or "shareable")
        nodes_by_id[rid] = _graph_node_raw(
            r,
            public_ep_id=pub_ep,
            column=1,
            redact_preview=redact_preview,
            is_focus=bool(focus_id and rid == focus_id),
        )
        edges.append(
            {
                "id": f"e:in_episode:{cid}->{rid}",
                "src": cid,
                "dst": rid,
                "edge_kind": "in_episode",
                "weight": 1,
                "label": "",
            }
        )
        _ = src

    for cid in sorted(kept_cluster_ids):
        cnt = cluster_raw_counts.get(cid, 0)
        if cid in ep_meta_map:
            nodes_by_id[cid] = _graph_node_episode(
                ep_meta_map[cid],
                column=0,
                ev_count=cnt,
                redact_preview=redact_preview,
                is_focus=bool(focus_id and cid == focus_id),
            )
        elif cid.startswith("src:"):
            nodes_by_id[cid] = _graph_node_source_cluster(
                cid.split(":", 1)[1],
                column=0,
                ev_count=cnt,
                privacy_tier=cluster_src_priv.get(cid, "shareable"),
            )

    # Strong edges: grounded_by (raw -> artifact), supersedes (old_dec -> new_dec), shared_evidence (art <-> art)
    raw_to_kept_arts: dict[str, list[str]] = defaultdict(list)
    for a in kept_artifacts:
        aid = a["id"]
        for rid in a["evidence_ids"]:
            if rid in kept_raw_ids:
                edges.append(
                    {
                        "id": f"e:grounded_by:{rid}->{aid}",
                        "src": rid,
                        "dst": aid,
                        "edge_kind": "grounded_by",
                        "weight": 1,
                        "label": "",
                    }
                )
                raw_to_kept_arts[rid].append(aid)
        if a["artifact_type"] == "decision" and a.get("superseded_by"):
            nxt = str(a["superseded_by"])
            if nxt in kept_artifact_ids:
                edges.append(
                    {
                        "id": f"e:supersedes:{aid}->{nxt}",
                        "src": aid,
                        "dst": nxt,
                        "edge_kind": "supersedes",
                        "weight": 1,
                        "label": "取代为",
                    }
                )

    shared_pair_counts: dict[tuple[str, str], int] = defaultdict(int)
    for _rid, aids in raw_to_kept_arts.items():
        uniq_aids = sorted(set(aids))
        for i in range(len(uniq_aids)):
            for j in range(i + 1, len(uniq_aids)):
                shared_pair_counts[(uniq_aids[i], uniq_aids[j])] += 1
    for (a1, a2), cnt in sorted(
        shared_pair_counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1])
    )[:_GRAPH_MAX_SHARED_EVIDENCE_EDGES]:
        edges.append(
            {
                "id": f"e:shared_evidence:{a1}->{a2}",
                "src": a1,
                "dst": a2,
                "edge_kind": "shared_evidence",
                "weight": cnt,
                "label": f"共享 {cnt} 条原文",
            }
        )

    # Opt-in weak semantic edges: shared_entity (strictly item_kind IN ('memory','decision'))
    if include_entities:
        kept_m_ids = [a["id"] for a in kept_artifacts if a["artifact_type"] == "memory"]
        kept_d_ids = [a["id"] for a in kept_artifacts if a["artifact_type"] == "decision"]
        edges.extend(
            _fetch_shared_entity_edges_for_artifacts(
                conn,
                mem_ids=kept_m_ids,
                dec_ids=kept_d_ids,
                redact_preview=redact_preview,
            )
        )

    # Opt-in weak semantic edges: l1_link (capped at top 10 incident links)
    if include_l1_links and kept_raw_ids:
        l1_edges, valid_peer_raws = _fetch_graph_l1_links(
            conn,
            raw_ids=sorted(kept_raw_ids),
            enforce_agent_privacy=enforce_agent_privacy,
            redact_preview=redact_preview,
            now=now,
        )
        # Include any new peer raw node if within node_budget; otherwise keep links between existing nodes
        new_peer_ids = sorted(
            {
                pid
                for e in l1_edges
                for pid in (e["src"], e["dst"])
                if pid not in nodes_by_id and pid in valid_peer_raws
            }
        )
        if new_peer_ids:
            peer_pub_ep, _ = _fetch_episode_meta_for_raws(
                conn,
                {pid: valid_peer_raws[pid] for pid in new_peer_ids},
                enforce_agent_privacy=enforce_agent_privacy,
                now=now,
            )
            for pid in new_peer_ids:
                if len(nodes_by_id) >= node_budget:
                    truncated = True
                    break
                nodes_by_id[pid] = _graph_node_raw(
                    valid_peer_raws[pid],
                    public_ep_id=peer_pub_ep.get(pid),
                    column=1,
                    redact_preview=redact_preview,
                )
        edges.extend(l1_edges)

    if enforce_agent_privacy:
        hide_withheld_successors(
            conn, [n["meta"] for n in nodes_by_id.values() if n["node_kind"] == "decision"]
        )
    return _finalize_graph_response(
        mode="flow",
        focus_id=focus_id,
        truncated=truncated,
        nodes_by_id=nodes_by_id,
        raw_edges=edges,
        t0=t0,
    )


def _resolve_ego_focus(
    conn: sqlite3.Connection,
    focus_id: str,
    *,
    privacy: Literal["all", "agent", "local_only"],
    enforce_agent_privacy: bool,
    now: int | None = None,
) -> tuple[Literal["memory", "decision", "raw", "episode"], sqlite3.Row]:
    """Locate `focus_id` across L3/L2/L0 via PK lookup and enforce privacy visibility."""
    eff_now = now_ms() if now is None else int(now)
    if focus_id.startswith("mem_"):
        order: tuple[Literal["memory", "decision", "raw", "episode"], ...] = (
            "memory",
            "decision",
            "raw",
            "episode",
        )
    elif focus_id.startswith("dec_"):
        order = ("decision", "memory", "raw", "episode")
    elif focus_id.startswith("ep_"):
        order = ("episode", "raw", "memory", "decision")
    elif focus_id.startswith("ev_"):
        order = ("raw", "episode", "memory", "decision")
    else:
        order = ("memory", "decision", "episode", "raw")

    for kind in order:
        if kind == "memory":
            clause = " AND " + evidence_sql("memory", at_ms=eff_now) if enforce_agent_privacy else ""
            row = conn.execute(f"SELECT * FROM memories WHERE id = ?{clause}", (focus_id,)).fetchone()
            if row is None:
                continue
            if enforce_agent_privacy and (row["privacy_tier"] == "local_only" or bool(row["needs_review"])):
                raise HTTPException(status_code=404, detail="Focus target not found")
            if privacy == "local_only" and row["privacy_tier"] != "local_only":
                raise HTTPException(status_code=404, detail="Focus target not found")
            return "memory", row
        if kind == "decision":
            clause = " AND " + evidence_sql("decision", at_ms=eff_now) if enforce_agent_privacy else ""
            row = conn.execute(f"SELECT * FROM decisions WHERE id = ?{clause}", (focus_id,)).fetchone()
            if row is None:
                continue
            if enforce_agent_privacy and row["privacy_tier"] == "local_only":
                raise HTTPException(status_code=404, detail="Focus target not found")
            if privacy == "local_only" and row["privacy_tier"] != "local_only":
                raise HTTPException(status_code=404, detail="Focus target not found")
            return "decision", row
        if kind == "episode":
            row = conn.execute(
                "SELECT id, title, summary, project, primary_source, t_start, t_end, status, privacy_tier "
                "FROM episodes WHERE id = ?"
                + (" AND " + episode_scope_sql(at_ms=eff_now) if enforce_agent_privacy else ""),
                (focus_id,),
            ).fetchone()
            if row is None:
                continue
            if enforce_agent_privacy and row["privacy_tier"] == "local_only":
                raise HTTPException(status_code=404, detail="Focus target not found")
            if privacy == "local_only" and row["privacy_tier"] != "local_only":
                raise HTTPException(status_code=404, detail="Focus target not found")
            return "episode", row
        row = conn.execute(
            f"SELECT {_RAW_GRAPH_COLS_SQL} FROM raw_events r WHERE r.id = ? AND r.deleted = 0"
            + (" AND " + _agent_raw_scope_sql(conn, "r", at_ms=eff_now) if enforce_agent_privacy else ""),
            (focus_id,),
        ).fetchone()
        if row is None:
            continue
        if enforce_agent_privacy and row["privacy_tier"] == "local_only":
            raise HTTPException(status_code=404, detail="Focus target not found")
        if privacy == "local_only" and row["privacy_tier"] != "local_only":
            raise HTTPException(status_code=404, detail="Focus target not found")
        return "raw", row

    raise HTTPException(status_code=404, detail="Focus target not found")


def _build_ego_graph(
    conn: sqlite3.Connection,
    *,
    focus_id: str,
    privacy: Literal["all", "agent", "local_only"],
    enforce_agent_privacy: bool,
    include_superseded: bool,
    include_dismissed: bool,
    redact_preview: bool,
    include_entities: bool,
    include_l1_links: bool,
    node_budget: int,
    adjs: dict[str, dict[str, Any]],
    t0: float,
    now: int,
) -> dict[str, Any]:
    focus_kind, focus_row = _resolve_ego_focus(
        conn,
        focus_id,
        privacy=privacy,
        enforce_agent_privacy=enforce_agent_privacy,
        now=now,
    )
    m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    d_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(decisions)").fetchall()}

    nodes_by_id: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    truncated = False

    def _try_add_node(node: dict[str, Any]) -> bool:
        nonlocal truncated
        nid = str(node["id"])
        if nid in nodes_by_id:
            return True
        if len(nodes_by_id) >= node_budget:
            truncated = True
            return False
        nodes_by_id[nid] = node
        return True

    raw_priv_sql = (
        "AND " + _agent_raw_scope_sql(conn, "r", at_ms=now)
        if enforce_agent_privacy
        else ""
    )
    mem_priv_sql = (
        f"AND privacy_tier != 'local_only' AND needs_review = 0 AND {evidence_sql('memory', at_ms=now)}"
        if enforce_agent_privacy
        else ("AND privacy_tier = 'local_only'" if privacy == "local_only" else "")
    )
    dec_priv_sql = (
        f"AND privacy_tier != 'local_only' AND {evidence_sql('decision', at_ms=now)}"
        if enforce_agent_privacy
        else ("AND privacy_tier = 'local_only'" if privacy == "local_only" else "")
    )

    if focus_kind in {"memory", "decision"}:
        ev_table, owner_col = (
            ("memory_evidence", "memory_id")
            if focus_kind == "memory"
            else ("decision_evidence", "decision_id")
        )
        ev_rows = conn.execute(
            f"""SELECT {_RAW_GRAPH_COLS_SQL}
                FROM {ev_table} ev
                JOIN raw_events r ON r.id = ev.raw_id
                WHERE ev.{owner_col} = ? AND r.deleted = 0 {raw_priv_sql}
                ORDER BY r.t_start ASC, r.id ASC""",
            (focus_id,),
        ).fetchall()
        raw_map = {str(r["id"]): r for r in ev_rows}
        public_ep_map, ep_meta_map = _fetch_episode_meta_for_raws(
            conn, raw_map, enforce_agent_privacy=enforce_agent_privacy, now=now
        )
        visible_ep_ids = list(dict.fromkeys(ep for ep in public_ep_map.values() if ep))

        # Focus node in column 2
        if focus_kind == "memory":
            f_item, _ = _serialize_memory_item(
                focus_row,
                m_cols,
                now=now,
                ev_rows=ev_rows,
                episode_ids=visible_ep_ids,
                shared_evidence_count=0,
                shared_artifact_count=0,
                feedback=adjs.get(f"memory:{focus_id}"),
                redact_preview=redact_preview,
            )
            _try_add_node(_graph_node_memory(f_item, column=2, is_focus=True))
            chain_nodes: list[dict[str, Any]] = []
        else:
            chain_nodes = _build_supersession_chain(
                conn,
                focus_row,
                enforce_agent_privacy=enforce_agent_privacy,
                redact_preview=redact_preview,
                now=now,
            )
            supersedes_ids = [c["id"] for c in chain_nodes if c["superseded_by"] == focus_id]
            f_item, _ = _serialize_decision_item(
                focus_row,
                d_cols,
                now=now,
                ev_rows=ev_rows,
                episode_ids=visible_ep_ids,
                shared_evidence_count=0,
                shared_artifact_count=0,
                supersedes=supersedes_ids,
                feedback=adjs.get(f"decision:{focus_id}"),
                redact_preview=redact_preview,
            )
            _try_add_node(_graph_node_decision(f_item, column=2, is_focus=True))

        # Column 1: backing raw events + Column 0: upstream episodes / synthetic source clusters
        ep_raw_counts: dict[str, int] = defaultdict(int)
        src_cluster_priv: dict[str, str] = {}
        kept_backing_raws: list[str] = []
        for r in ev_rows:
            rid = str(r["id"])
            pub_ep = public_ep_map.get(rid)
            if not _try_add_node(
                _graph_node_raw(r, public_ep_id=pub_ep, column=1, redact_preview=redact_preview)
            ):
                continue
            kept_backing_raws.append(rid)
            edges.append(
                {
                    "id": f"e:grounded_by:{rid}->{focus_id}",
                    "src": rid,
                    "dst": focus_id,
                    "edge_kind": "grounded_by",
                    "weight": 1,
                    "label": "",
                }
            )
            cid = pub_ep or f"src:{str(r['source'] or 'unknown')}"
            ep_raw_counts[cid] += 1
            if cid not in src_cluster_priv or str(r["privacy_tier"]) == "local_only":
                src_cluster_priv[cid] = str(r["privacy_tier"] or "shareable")

        for cid, cnt in sorted(ep_raw_counts.items()):
            if cid in ep_meta_map:
                added = _try_add_node(
                    _graph_node_episode(
                        ep_meta_map[cid], column=0, ev_count=cnt, redact_preview=redact_preview
                    )
                )
            elif cid.startswith("src:"):
                added = _try_add_node(
                    _graph_node_source_cluster(
                        cid.split(":", 1)[1],
                        column=0,
                        ev_count=cnt,
                        privacy_tier=src_cluster_priv.get(cid, "shareable"),
                    )
                )
            else:
                added = False
            if added:
                for rid in kept_backing_raws:
                    r_cid = public_ep_map.get(rid) or f"src:{str(raw_map[rid]['source'] or 'unknown')}"
                    if r_cid == cid:
                        edges.append(
                            {
                                "id": f"e:in_episode:{cid}->{rid}",
                                "src": cid,
                                "dst": rid,
                                "edge_kind": "in_episode",
                                "weight": 1,
                                "label": "",
                            }
                        )

        # Column 3 (Decision supersession chain neighbors)
        if focus_kind == "decision" and chain_nodes:
            chain_ids = [c["id"] for c in chain_nodes if c["id"] != focus_id]
            chain_rows = _batched_fetch(
                conn,
                f"SELECT * FROM decisions WHERE id IN ({{ph}}) {dec_priv_sql}",
                chain_ids,
            )
            chain_row_map = {str(dr["id"]): dr for dr in chain_rows}
            for c in chain_nodes:
                cid = c["id"]
                if cid == focus_id or cid not in chain_row_map:
                    continue
                dr = chain_row_map[cid]
                st = str(dr["status"] or "active")
                if st == "superseded" and not include_superseded:
                    continue
                if st == "retracted" and not include_dismissed:
                    continue
                d_item, _ = _serialize_decision_item(
                    dr,
                    d_cols,
                    now=now,
                    ev_rows=[],
                    episode_ids=[],
                    shared_evidence_count=0,
                    shared_artifact_count=0,
                    supersedes=[],
                    feedback=adjs.get(f"decision:{cid}"),
                    redact_preview=redact_preview,
                )
                _try_add_node(_graph_node_decision(d_item, column=3))
            # Wire directed supersedes arcs along chain
            for c in chain_nodes:
                nxt = c.get("superseded_by")
                if nxt and c["id"] in nodes_by_id and nxt in nodes_by_id:
                    edges.append(
                        {
                            "id": f"e:supersedes:{c['id']}->{nxt}",
                            "src": c["id"],
                            "dst": nxt,
                            "edge_kind": "supersedes",
                            "weight": 1,
                            "label": "取代为",
                        }
                    )

        # Column 3 (Shared-evidence sibling memories & decisions)
        backing_raw_ids = sorted(raw_map.keys())
        sib_raw_overlap: dict[tuple[str, str], set[str]] = defaultdict(set)
        sib_ep_overlap: dict[tuple[str, str], set[str]] = defaultdict(set)
        if backing_raw_ids:
            for r in _batched_fetch(
                conn,
                "SELECT memory_id, raw_id FROM memory_evidence WHERE raw_id IN ({ph})",
                backing_raw_ids,
            ):
                key = ("memory", str(r["memory_id"]))
                if key != (focus_kind, focus_id):
                    sib_raw_overlap[key].add(str(r["raw_id"]))
            for r in _batched_fetch(
                conn,
                "SELECT decision_id, raw_id FROM decision_evidence WHERE raw_id IN ({ph})",
                backing_raw_ids,
            ):
                key = ("decision", str(r["decision_id"]))
                if key != (focus_kind, focus_id):
                    sib_raw_overlap[key].add(str(r["raw_id"]))
        if visible_ep_ids:
            for r in _batched_fetch(
                conn,
                f"""SELECT DISTINCT me.memory_id AS sib_id, ee.episode_id
                    FROM episode_events ee
                    CROSS JOIN memory_evidence me ON me.raw_id = ee.raw_id
                    CROSS JOIN raw_events r ON r.id = ee.raw_id
                    WHERE ee.episode_id IN ({{ph}}) AND r.deleted = 0 {raw_priv_sql}""",
                visible_ep_ids,
            ):
                key = ("memory", str(r["sib_id"]))
                if key != (focus_kind, focus_id):
                    sib_ep_overlap[key].add(str(r["episode_id"]))
            for r in _batched_fetch(
                conn,
                f"""SELECT DISTINCT de.decision_id AS sib_id, ee.episode_id
                    FROM episode_events ee
                    CROSS JOIN decision_evidence de ON de.raw_id = ee.raw_id
                    CROSS JOIN raw_events r ON r.id = ee.raw_id
                    WHERE ee.episode_id IN ({{ph}}) AND r.deleted = 0 {raw_priv_sql}""",
                visible_ep_ids,
            ):
                key = ("decision", str(r["sib_id"]))
                if key != (focus_kind, focus_id):
                    sib_ep_overlap[key].add(str(r["episode_id"]))

        sib_keys = sorted(
            set(sib_raw_overlap.keys()) | set(sib_ep_overlap.keys()),
            key=lambda k: (-len(sib_raw_overlap.get(k, set())), -len(sib_ep_overlap.get(k, set())), k[0], k[1]),
        )
        sib_m_rows = {
            str(r["id"]): r
            for r in _batched_fetch(
                conn,
                f"SELECT * FROM memories WHERE id IN ({{ph}}) {mem_priv_sql}",
                [k[1] for k in sib_keys if k[0] == "memory"],
            )
        }
        sib_d_rows = {
            str(r["id"]): r
            for r in _batched_fetch(
                conn,
                f"SELECT * FROM decisions WHERE id IN ({{ph}}) {dec_priv_sql}",
                [k[1] for k in sib_keys if k[0] == "decision"],
            )
        }
        for skind, sid in sib_keys:
            if skind == "memory":
                mr = sib_m_rows.get(sid)
                if mr is None:
                    continue
                exp_val = _row_val(mr, m_cols, "expires_at")
                fb = adjs.get(f"memory:{sid}")
                is_dis = (
                    bool(mr["deleted"])
                    or bool(exp_val is not None and int(exp_val) <= now)
                    or bool(_row_val(mr, m_cols, "decayed", 0))
                    or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)
                )
                if is_dis and not include_dismissed:
                    continue
                m_item, _ = _serialize_memory_item(
                    mr,
                    m_cols,
                    now=now,
                    ev_rows=[],
                    episode_ids=[],
                    shared_evidence_count=len(sib_raw_overlap.get((skind, sid), set())),
                    shared_artifact_count=1,
                    feedback=fb,
                    redact_preview=redact_preview,
                )
                added = _try_add_node(_graph_node_memory(m_item, column=3))
            else:
                dr = sib_d_rows.get(sid)
                if dr is None:
                    continue
                st = str(dr["status"] or "active")
                fb = adjs.get(f"decision:{sid}")
                if (st == "retracted" or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)) and not include_dismissed:
                    continue
                if st == "superseded" and not include_superseded:
                    continue
                d_item, _ = _serialize_decision_item(
                    dr,
                    d_cols,
                    now=now,
                    ev_rows=[],
                    episode_ids=[],
                    shared_evidence_count=len(sib_raw_overlap.get((skind, sid), set())),
                    shared_artifact_count=1,
                    supersedes=[],
                    feedback=fb,
                    redact_preview=redact_preview,
                )
                added = _try_add_node(_graph_node_decision(d_item, column=3))
            if added:
                raw_cnt = len(sib_raw_overlap.get((skind, sid), set()))
                ep_cnt = len(sib_ep_overlap.get((skind, sid), set()))
                label = f"共享 {raw_cnt} 条原文" if raw_cnt else f"同情景 ({ep_cnt})"
                edges.append(
                    {
                        "id": f"e:shared_evidence:{focus_id}->{sid}",
                        "src": focus_id,
                        "dst": sid,
                        "edge_kind": "shared_evidence",
                        "weight": raw_cnt or ep_cnt or 1,
                        "label": label,
                    }
                )

        # Opt-in Column 3: shared_entity siblings strictly via item_kind IN ('memory','decision')
        if include_entities:
            focus_ents = [
                str(r["entity"])
                for r in conn.execute(
                    "SELECT entity FROM entity_edges WHERE item_kind = ? AND item_id = ? ORDER BY weight DESC, entity ASC LIMIT 40",
                    (focus_kind, focus_id),
                ).fetchall()
            ]
            if focus_ents:
                ent_sib_map: dict[tuple[str, str], list[str]] = defaultdict(list)
                for er in _batched_fetch(
                    conn,
                    "SELECT entity, item_kind, item_id FROM entity_edges "
                    "WHERE item_kind IN ('memory', 'decision') AND entity IN ({ph})",
                    focus_ents,
                ):
                    ekey = (str(er["item_kind"]), str(er["item_id"]))
                    if ekey != (focus_kind, focus_id):
                        ent = str(er["entity"])
                        if ent not in ent_sib_map[ekey]:
                            ent_sib_map[ekey].append(ent)

                ranked_esibs = sorted(
                    ent_sib_map.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1])
                )[:_GRAPH_MAX_SHARED_ENTITY_EDGES]
                em_rows = {
                    str(r["id"]): r
                    for r in _batched_fetch(
                        conn,
                        f"SELECT * FROM memories WHERE id IN ({{ph}}) {mem_priv_sql}",
                        [k[1] for k, _ in ranked_esibs if k[0] == "memory"],
                    )
                }
                ed_rows = {
                    str(r["id"]): r
                    for r in _batched_fetch(
                        conn,
                        f"SELECT * FROM decisions WHERE id IN ({{ph}}) {dec_priv_sql}",
                        [k[1] for k, _ in ranked_esibs if k[0] == "decision"],
                    )
                }
                for (ekind, eid), ents in ranked_esibs:
                    if eid not in nodes_by_id:
                        if ekind == "memory":
                            mr = em_rows.get(eid)
                            if mr is None:
                                continue
                            exp_val = _row_val(mr, m_cols, "expires_at")
                            fb = adjs.get(f"memory:{eid}")
                            is_dis = (
                                bool(mr["deleted"])
                                or bool(exp_val is not None and int(exp_val) <= now)
                                or bool(_row_val(mr, m_cols, "decayed", 0))
                                or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)
                            )
                            if is_dis and not include_dismissed:
                                continue
                            m_item, _ = _serialize_memory_item(
                                mr,
                                m_cols,
                                now=now,
                                ev_rows=[],
                                episode_ids=[],
                                shared_evidence_count=0,
                                shared_artifact_count=0,
                                feedback=fb,
                                redact_preview=redact_preview,
                            )
                            if not _try_add_node(_graph_node_memory(m_item, column=3)):
                                continue
                        else:
                            dr = ed_rows.get(eid)
                            if dr is None:
                                continue
                            st = str(dr["status"] or "active")
                            fb = adjs.get(f"decision:{eid}")
                            if (
                                st == "retracted" or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)
                            ) and not include_dismissed:
                                continue
                            if st == "superseded" and not include_superseded:
                                continue
                            d_item, _ = _serialize_decision_item(
                                dr,
                                d_cols,
                                now=now,
                                ev_rows=[],
                                episode_ids=[],
                                shared_evidence_count=0,
                                shared_artifact_count=0,
                                supersedes=[],
                                feedback=fb,
                                redact_preview=redact_preview,
                            )
                            if not _try_add_node(_graph_node_decision(d_item, column=3)):
                                continue
                    safe_ents = [_maybe_redact(e, redact_preview=redact_preview)[0] for e in ents[:3]]
                    edges.append(
                        {
                            "id": f"e:shared_entity:{focus_id}->{eid}",
                            "src": focus_id,
                            "dst": eid,
                            "edge_kind": "shared_entity",
                            "weight": len(ents),
                            "label": " · ".join(safe_ents),
                        }
                    )

        # Opt-in Column 1: L1 linked peer raw events (capped at top 10)
        if include_l1_links and kept_backing_raws:
            l1_edges, valid_peer_raws = _fetch_graph_l1_links(
                conn,
                raw_ids=kept_backing_raws,
                enforce_agent_privacy=enforce_agent_privacy,
                redact_preview=redact_preview,
                now=now,
            )
            new_peers = sorted(
                {
                    pid
                    for e in l1_edges
                    for pid in (e["src"], e["dst"])
                    if pid not in nodes_by_id and pid in valid_peer_raws
                }
            )
            if new_peers:
                p_ep_map, _ = _fetch_episode_meta_for_raws(
                    conn,
                    {pid: valid_peer_raws[pid] for pid in new_peers},
                    enforce_agent_privacy=enforce_agent_privacy,
                    now=now,
                )
                for pid in new_peers:
                    _try_add_node(
                        _graph_node_raw(
                            valid_peer_raws[pid],
                            public_ep_id=p_ep_map.get(pid),
                            column=1,
                            redact_preview=redact_preview,
                        )
                    )
            edges.extend(l1_edges)

    elif focus_kind == "raw":
        raw_map = {focus_id: focus_row}
        public_ep_map, ep_meta_map = _fetch_episode_meta_for_raws(
            conn, raw_map, enforce_agent_privacy=enforce_agent_privacy, now=now
        )
        pub_ep = public_ep_map.get(focus_id)
        # Focus raw node in column 2
        _try_add_node(
            _graph_node_raw(
                focus_row,
                public_ep_id=pub_ep,
                column=2,
                redact_preview=redact_preview,
                is_focus=True,
            )
        )
        # Column 0: upstream parent episode or synthetic source cluster
        cid = pub_ep or f"src:{str(focus_row['source'] or 'unknown')}"
        if pub_ep and pub_ep in ep_meta_map:
            added_ep = _try_add_node(
                _graph_node_episode(
                    ep_meta_map[pub_ep], column=0, ev_count=1, redact_preview=redact_preview
                )
            )
        else:
            added_ep = _try_add_node(
                _graph_node_source_cluster(
                    str(focus_row["source"] or "unknown"),
                    column=0,
                    ev_count=1,
                    privacy_tier=str(focus_row["privacy_tier"] or "shareable"),
                )
            )
        if added_ep:
            edges.append(
                {
                    "id": f"e:in_episode:{cid}->{focus_id}",
                    "src": cid,
                    "dst": focus_id,
                    "edge_kind": "in_episode",
                    "weight": 1,
                    "label": "",
                }
            )

        # Column 3: derived memories & decisions via idx_mem_ev_raw / idx_dec_ev_raw
        d_mems = conn.execute(
            f"""SELECT memories.* FROM memory_evidence me
                JOIN memories ON memories.id = me.memory_id
                WHERE me.raw_id = ? {mem_priv_sql}
                ORDER BY COALESCE(memories.updated_at, memories.created_at, 0) DESC, memories.id ASC""",
            (focus_id,),
        ).fetchall()
        for mr in d_mems:
            mid = str(mr["id"])
            exp_val = _row_val(mr, m_cols, "expires_at")
            fb = adjs.get(f"memory:{mid}")
            is_dis = (
                bool(mr["deleted"])
                or bool(exp_val is not None and int(exp_val) <= now)
                or bool(_row_val(mr, m_cols, "decayed", 0))
                or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)
            )
            if is_dis and not include_dismissed:
                continue
            m_item, _ = _serialize_memory_item(
                mr,
                m_cols,
                now=now,
                ev_rows=[focus_row],
                episode_ids=[pub_ep] if pub_ep else [],
                shared_evidence_count=0,
                shared_artifact_count=0,
                feedback=fb,
                redact_preview=redact_preview,
            )
            if _try_add_node(_graph_node_memory(m_item, column=3)):
                edges.append(
                    {
                        "id": f"e:grounded_by:{focus_id}->{mid}",
                        "src": focus_id,
                        "dst": mid,
                        "edge_kind": "grounded_by",
                        "weight": 1,
                        "label": "",
                    }
                )

        d_decs = conn.execute(
            f"""SELECT decisions.* FROM decision_evidence de
                JOIN decisions ON decisions.id = de.decision_id
                WHERE de.raw_id = ? {dec_priv_sql}
                ORDER BY COALESCE(decisions.updated_at, decisions.created_at, decisions.valid_at, 0) DESC, decisions.id ASC""",
            (focus_id,),
        ).fetchall()
        kept_dec_objs: list[sqlite3.Row] = []
        for dr in d_decs:
            did = str(dr["id"])
            st = str(dr["status"] or "active")
            fb = adjs.get(f"decision:{did}")
            if (st == "retracted" or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)) and not include_dismissed:
                continue
            if st == "superseded" and not include_superseded:
                continue
            d_item, _ = _serialize_decision_item(
                dr,
                d_cols,
                now=now,
                ev_rows=[focus_row],
                episode_ids=[pub_ep] if pub_ep else [],
                shared_evidence_count=0,
                shared_artifact_count=0,
                supersedes=[],
                feedback=fb,
                redact_preview=redact_preview,
            )
            if _try_add_node(_graph_node_decision(d_item, column=3)):
                kept_dec_objs.append(dr)
                edges.append(
                    {
                        "id": f"e:grounded_by:{focus_id}->{did}",
                        "src": focus_id,
                        "dst": did,
                        "edge_kind": "grounded_by",
                        "weight": 1,
                        "label": "",
                    }
                )
        for dr in kept_dec_objs:
            nxt = str(dr["superseded_by"] or "").strip()
            if nxt and nxt in nodes_by_id:
                edges.append(
                    {
                        "id": f"e:supersedes:{dr['id']}->{nxt}",
                        "src": str(dr["id"]),
                        "dst": nxt,
                        "edge_kind": "supersedes",
                        "weight": 1,
                        "label": "取代为",
                    }
                )

        # Opt-in Column 1: L1 linked peer raw events (capped at top 10)
        if include_l1_links:
            l1_edges, valid_peer_raws = _fetch_graph_l1_links(
                conn,
                raw_ids=[focus_id],
                enforce_agent_privacy=enforce_agent_privacy,
                redact_preview=redact_preview,
                now=now,
            )
            peer_ids = sorted(
                {
                    pid
                    for e in l1_edges
                    for pid in (e["src"], e["dst"])
                    if pid != focus_id and pid in valid_peer_raws
                }
            )
            if peer_ids:
                p_ep_map, _ = _fetch_episode_meta_for_raws(
                    conn,
                    {pid: valid_peer_raws[pid] for pid in peer_ids},
                    enforce_agent_privacy=enforce_agent_privacy,
                    now=now,
                )
                for pid in peer_ids:
                    _try_add_node(
                        _graph_node_raw(
                            valid_peer_raws[pid],
                            public_ep_id=p_ep_map.get(pid),
                            column=1,
                            redact_preview=redact_preview,
                        )
                    )
            edges.extend(l1_edges)

    else:
        # focus_kind == "episode": clean 3-column flow 0=focus episode -> 1=raw events -> 2=derived artifacts
        # Find cited raw events first via covering index joins (never hydrate 20k+ uncited rows).
        raw_to_mems: dict[str, list[str]] = defaultdict(list)
        raw_to_decs: dict[str, list[str]] = defaultdict(list)
        for r in conn.execute(
            f"""SELECT me.memory_id, me.raw_id
                FROM episode_events ee
                CROSS JOIN memory_evidence me ON me.raw_id = ee.raw_id
                CROSS JOIN raw_events r ON r.id = ee.raw_id
                WHERE ee.episode_id = ? AND r.deleted = 0 {raw_priv_sql}""",
            (focus_id,),
        ).fetchall():
            raw_to_mems[str(r["raw_id"])].append(str(r["memory_id"]))
        for r in conn.execute(
            f"""SELECT de.decision_id, de.raw_id
                FROM episode_events ee
                CROSS JOIN decision_evidence de ON de.raw_id = ee.raw_id
                CROSS JOIN raw_events r ON r.id = ee.raw_id
                WHERE ee.episode_id = ? AND r.deleted = 0 {raw_priv_sql}""",
            (focus_id,),
        ).fetchall():
            raw_to_decs[str(r["raw_id"])].append(str(r["decision_id"]))

        # Prioritize raw events that actually ground >=1 memory/decision
        cited_raw_ids = sorted(
            set(raw_to_mems.keys()) | set(raw_to_decs.keys()),
            key=lambda rid: (-(len(raw_to_mems.get(rid, [])) + len(raw_to_decs.get(rid, []))), rid),
        )
        all_m_ids = sorted({mid for mids in raw_to_mems.values() for mid in mids})
        all_d_ids = sorted({did for dids in raw_to_decs.values() for did in dids})
        raw_cap = (
            max(1, (node_budget - 1) // 2)
            if (all_m_ids or all_d_ids)
            else max(1, node_budget - 1)
        )

        ep_raw_map: dict[str, sqlite3.Row] = {}
        if cited_raw_ids:
            selected_raws = cited_raw_ids[:raw_cap]
            if len(cited_raw_ids) > raw_cap:
                truncated = True
            ep_raw_map = {
                str(r["id"]): r
                for r in _batched_fetch(
                    conn,
                    f"SELECT {_RAW_GRAPH_COLS_SQL} FROM raw_events r WHERE r.id IN ({{ph}}) AND r.deleted = 0 {raw_priv_sql}",
                    selected_raws,
                )
            }
            selected_raws = [rid for rid in selected_raws if rid in ep_raw_map]
            ep_ev_count = len(cited_raw_ids)
        else:
            # Bounded window via idx_raw_episode_time (zero full-episode load, zero TEMP B-TREE)
            uncited_limit = raw_cap + 1
            uncited_rows = conn.execute(
                f"""SELECT {_RAW_GRAPH_COLS_SQL}
                    FROM raw_events r
                    WHERE r.episode_id = ? AND r.deleted = 0 {raw_priv_sql}
                    ORDER BY r.t_start ASC
                    LIMIT ?""",
                (focus_id, uncited_limit),
            ).fetchall()
            if not uncited_rows:
                uncited_rows = conn.execute(
                    f"""SELECT {_RAW_GRAPH_COLS_SQL}
                        FROM episode_events ee
                        CROSS JOIN raw_events r ON r.id = ee.raw_id
                        WHERE ee.episode_id = ? AND r.deleted = 0 {raw_priv_sql}
                        ORDER BY r.t_start ASC, r.id ASC
                        LIMIT ?""",
                    (focus_id, uncited_limit),
                ).fetchall()
            has_more_uncited = len(uncited_rows) > raw_cap
            if has_more_uncited:
                truncated = True
            kept_uncited = sorted(
                uncited_rows[:raw_cap], key=lambda r: (int(r["t_start"] or 0), str(r["id"]))
            )
            ep_raw_map = {str(r["id"]): r for r in kept_uncited}
            selected_raws = [str(r["id"]) for r in kept_uncited]
            if has_more_uncited and not enforce_agent_privacy:
                ep_ev_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM episode_events WHERE episode_id = ?",
                        (focus_id,),
                    ).fetchone()[0]
                )
            else:
                ep_ev_count = len(selected_raws)

        _try_add_node(
            _graph_node_episode(
                focus_row,
                column=0,
                ev_count=ep_ev_count,
                redact_preview=redact_preview,
                is_focus=True,
            )
        )

        # Fetch derived artifacts first so we can keep both cited raws and derived artifacts balanced
        m_rows_map = {
            str(r["id"]): r
            for r in _batched_fetch(
                conn, f"SELECT * FROM memories WHERE id IN ({{ph}}) {mem_priv_sql}", all_m_ids
            )
        }
        d_rows_map = {
            str(r["id"]): r
            for r in _batched_fetch(
                conn, f"SELECT * FROM decisions WHERE id IN ({{ph}}) {dec_priv_sql}", all_d_ids
            )
        }

        # Add cited raws (or bounded uncited turns if episode has no derived artifacts yet)
        kept_ep_raws: set[str] = set()
        for rid in selected_raws:
            if len(kept_ep_raws) >= raw_cap:
                truncated = True
                break
            if _try_add_node(
                _graph_node_raw(
                    ep_raw_map[rid], public_ep_id=focus_id, column=1, redact_preview=redact_preview
                )
            ):
                kept_ep_raws.add(rid)
                edges.append(
                    {
                        "id": f"e:in_episode:{focus_id}->{rid}",
                        "src": focus_id,
                        "dst": rid,
                        "edge_kind": "in_episode",
                        "weight": 1,
                        "label": "",
                    }
                )

        # Column 2: derived memories & decisions
        for mid in all_m_ids:
            mr = m_rows_map.get(mid)
            if mr is None:
                continue
            exp_val = _row_val(mr, m_cols, "expires_at")
            fb = adjs.get(f"memory:{mid}")
            is_dis = (
                bool(mr["deleted"])
                or bool(exp_val is not None and int(exp_val) <= now)
                or bool(_row_val(mr, m_cols, "decayed", 0))
                or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)
            )
            if is_dis and not include_dismissed:
                continue
            m_item, _ = _serialize_memory_item(
                mr,
                m_cols,
                now=now,
                ev_rows=[],
                episode_ids=[focus_id],
                shared_evidence_count=0,
                shared_artifact_count=0,
                feedback=fb,
                redact_preview=redact_preview,
            )
            if _try_add_node(_graph_node_memory(m_item, column=2)):
                for rid in kept_ep_raws:
                    if mid in raw_to_mems.get(rid, []):
                        edges.append(
                            {
                                "id": f"e:grounded_by:{rid}->{mid}",
                                "src": rid,
                                "dst": mid,
                                "edge_kind": "grounded_by",
                                "weight": 1,
                                "label": "",
                            }
                        )

        kept_ep_decs: list[sqlite3.Row] = []
        for did in all_d_ids:
            dr = d_rows_map.get(did)
            if dr is None:
                continue
            st = str(dr["status"] or "active")
            fb = adjs.get(f"decision:{did}")
            if (st == "retracted" or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)) and not include_dismissed:
                continue
            if st == "superseded" and not include_superseded:
                continue
            d_item, _ = _serialize_decision_item(
                dr,
                d_cols,
                now=now,
                ev_rows=[],
                episode_ids=[focus_id],
                shared_evidence_count=0,
                shared_artifact_count=0,
                supersedes=[],
                feedback=fb,
                redact_preview=redact_preview,
            )
            if _try_add_node(_graph_node_decision(d_item, column=2)):
                kept_ep_decs.append(dr)
                for rid in kept_ep_raws:
                    if did in raw_to_decs.get(rid, []):
                        edges.append(
                            {
                                "id": f"e:grounded_by:{rid}->{did}",
                                "src": rid,
                                "dst": did,
                                "edge_kind": "grounded_by",
                                "weight": 1,
                                "label": "",
                            }
                        )
        for dr in kept_ep_decs:
            nxt = str(dr["superseded_by"] or "").strip()
            if nxt and nxt in nodes_by_id:
                edges.append(
                    {
                        "id": f"e:supersedes:{dr['id']}->{nxt}",
                        "src": str(dr["id"]),
                        "dst": nxt,
                        "edge_kind": "supersedes",
                        "weight": 1,
                        "label": "取代为",
                    }
                )

        if include_entities:
            ep_m_ids = [nid for nid, n in nodes_by_id.items() if n["node_kind"] == "memory"]
            ep_d_ids = [nid for nid, n in nodes_by_id.items() if n["node_kind"] == "decision"]
            edges.extend(
                _fetch_shared_entity_edges_for_artifacts(
                    conn, mem_ids=ep_m_ids, dec_ids=ep_d_ids, redact_preview=redact_preview
                )
            )
        if include_l1_links and kept_ep_raws:
            l1_edges, valid_peer_raws = _fetch_graph_l1_links(
                conn,
                raw_ids=sorted(kept_ep_raws),
                enforce_agent_privacy=enforce_agent_privacy,
                redact_preview=redact_preview,
                now=now,
            )
            new_peers = sorted(
                {
                    pid
                    for e in l1_edges
                    for pid in (e["src"], e["dst"])
                    if pid not in nodes_by_id and pid in valid_peer_raws
                }
            )
            if new_peers:
                p_ep_map, _ = _fetch_episode_meta_for_raws(
                    conn,
                    {pid: valid_peer_raws[pid] for pid in new_peers},
                    enforce_agent_privacy=enforce_agent_privacy,
                    now=now,
                )
                for pid in new_peers:
                    _try_add_node(
                        _graph_node_raw(
                            valid_peer_raws[pid],
                            public_ep_id=p_ep_map.get(pid),
                            column=1,
                            redact_preview=redact_preview,
                        )
                    )
            edges.extend(l1_edges)

    if enforce_agent_privacy:
        hide_withheld_successors(
            conn, [n["meta"] for n in nodes_by_id.values() if n["node_kind"] == "decision"]
        )
    return _finalize_graph_response(
        mode="ego",
        focus_id=focus_id,
        truncated=truncated,
        nodes_by_id=nodes_by_id,
        raw_edges=edges,
        t0=t0,
    )


def register_memory_atlas_routes(
    router_or_app: FastAPI | APIRouter,
    *,
    store: HubStore,
    root: Path,
) -> APIRouter:
    """Register `/api/memory/atlas`, `/api/memory/graph`, and `/api/memory/provenance/{target_id}` on `router_or_app`."""
    router = build_memory_atlas_router(store=store, root=root)
    router_or_app.include_router(router)
    return router
