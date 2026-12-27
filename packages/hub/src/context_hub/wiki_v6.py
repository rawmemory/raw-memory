"""Wiki-First v6 Two-Stage Compiler Support: Stage-1 Multi-Channel Pre-Screener,
Claude-Style Minimalist MEMORY.md Projector, Strict Backstage Linter & Obsidian Conflict Guard.

Design principles (zero personal literals, platform-neutral core):
1. Front-stage readability: flat semantic `.md` cards across 5 types
   (`user`, `insight`, `feedback`, `project`, `reference`), zero bureaucratic serial IDs
   (`UP-01`, `WF-01`, `WM-01`, `PD-01`) and zero raw `ev_...` clutter in human prose.
2. Back-stage rigor: every card carries verified L0 `sources:` in YAML frontmatter,
   covering all `shareable` channels PLUS safe `source='vault' AND privacy_tier='redacted'`
   catalog pointers (never `local_only`).
3. Safety & concurrency: generic structural secret/PII checks on both Wiki prose and cited L0
   payloads, deterministic `MEMORY.md` projection (<=200 lines / <=24KB), and `base_sha256`
   conflict preservation for human Obsidian edits.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import sqlite3
import stat
import statistics
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from .audio_narrative import classify_ambient_media_signal
from .blob_store import BlobStore
from .conversation_signals import OCRWindow, project_reply
from .conversation_signals import is_garbled_or_duplicate_ocr as is_garbled_or_duplicate_ocr
from .conversation_signals import is_pseudo_self_turn as is_pseudo_self_turn
from .evidence_visibility import (
    _voice_allowed,
    evidence_sql,
    has_raw_blob_col,
    register_evidence_policy,
    resolve_raw_body,
)
from .markdown_ownership import file_version
from .markdown_sync import (
    MEMORY_INDEX_MAX_BYTES,
    MEMORY_INDEX_MAX_LINES,
    _atomic_write,
    cap_markdown_index,
)
from .md_memory import MarkdownFileReadError, read_regular_bytes_bounded
from .models import now_ms
from .privacy import detect_outbound_sensitive
from .project_resolver import _GENERIC_DIRS, normalize_project_slug

TYPE_ORDER_V6: tuple[tuple[str, str], ...] = (
    ("user", "关于你（User）"),
    ("insight", "思考与洞察（Insight）"),
    ("feedback", "协作与工程规则（Feedback）"),
    ("project", "项目与当前进展（Project）"),
    ("reference", "环境、Vault 目录与知识地图（Reference）"),
)

ALLOWED_TYPES_V6 = {t for t, _ in TYPE_ORDER_V6}
MAX_WIKI_FILE_BYTES = 2 * 1024 * 1024

EV_VALID_RE = re.compile(r"^ev_[0-9A-Z]{26}$")
DEC_VALID_RE = re.compile(r"^dec_[0-9A-Z]{26}$")
EV_IN_BODY_RE = re.compile(r"\bev_[0-9A-Za-z]+\b")
BUREAUCRATIC_ID_RE = re.compile(r"\b(?:UP|WF|WM|PD|PI|ENV|VI)-[0-9A-Z-]+\b")
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]+)?\)")
RELATIVE_DATE_RE = re.compile(
    r"(昨天|上周|下周|明天|前天|后天|今天|最近|目前|\byesterday\b|\blast week\b|\bnext week\b|\btoday\b)",
    re.I,
)
PLATITUDE_RE = re.compile(
    r"(强实证|反水分|重验证的评估风格|追求卓越|注重代码质量|注重可维护性|善于思考|结果导向|精益求精)",
    re.I,
)

def _default_as_of_date(tz_offset_hours: int = 8) -> str:
    return (
        datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=tz_offset_hours)))
        .date()
        .isoformat()
    )


def _to_tz_dt(val: int | float | str | None, tz_offset_hours: int = 8) -> datetime.datetime | None:
    if val is None:
        return None
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    if isinstance(val, (int, float)):
        ts = val / 1000.0 if val > 10_000_000_000 else float(val)
        return datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).astimezone(tz)
    s = str(val).strip()
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return dt.astimezone(tz)
    except ValueError:
        return None


def parse_card_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse minimal YAML frontmatter (scalars + string lists) and return `(meta, body)`."""
    fm: dict[str, Any] = {}
    if not text.startswith("---\n"):
        return fm, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return fm, text
    raw = text[4:end]
    body = text[end + 5:]
    cur_list_key: str | None = None
    for ln in raw.splitlines():
        if not ln.strip():
            continue
        if ln.startswith("  - ") and cur_list_key:
            fm.setdefault(cur_list_key, []).append(ln[4:].strip().strip('"').strip("'"))
            continue
        cur_list_key = None
        if ":" in ln and not ln.startswith(" "):
            k, v = ln.split(":", 1)
            k = k.strip()
            v = v.strip()
            if not v:
                fm[k] = []
                cur_list_key = k
            else:
                fm[k] = v.strip('"').strip("'")
    return fm, body


def _is_regular_non_symlink(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def compute_file_sha256(path: Path, *, max_bytes: int = MAX_WIKI_FILE_BYTES) -> str | None:
    """Compute SHA-256 of a regular non-symlink file via bounded O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC read."""
    cap = max(0, int(max_bytes))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            return None
        hasher = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            while True:
                remaining = (cap + 1) - total
                if remaining <= 0:
                    return None
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    return None
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def safe_write_wiki_card(
    path: Path,
    content: str,
    *,
    expected_base_sha256: str | None = None,
    force_overwrite: bool = False,
) -> dict[str, Any]:
    """Create a card or replace a known generated version, unless explicitly overridden."""
    prior = file_version(path)
    current_sha = compute_file_sha256(path)
    owned = current_sha is not None and current_sha == expected_base_sha256
    allowed = prior is None or (current_sha is not None and (force_overwrite or owned))
    if not allowed or not _atomic_write(path, content, still_current=lambda: file_version(path) == prior):
        return {
            "written": False,
            "conflict_preserved": True,
            "path": str(path),
            "expected_base_sha256": expected_base_sha256,
            "actual_sha256": current_sha,
        }
    return {
        "written": True,
        "conflict_preserved": False,
        "path": str(path),
        # An editor can save again immediately after publication. Only trust our bytes.
        "new_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
    }


def run_stage1_prescreen(
    db_path: Path,
    *,
    as_of_date: str | None = None,
    tz_offset_hours: int = 8,
    recent_days: int = 14,
    min_project_work_days: int = 2,
    min_project_ai_turns: int = 3,
    min_project_gh_work: int = 1,
    allow_cold_start_single_day: bool = True,
) -> dict[str, Any]:
    """Stage-1 deterministic full-corpus quantitative pre-screener across all 9 channels.

    Includes all `privacy_tier='shareable'` channels PLUS safe `source='vault' AND
    privacy_tier='redacted' AND kind='vault_receipt'` pointers. Strictly excludes `local_only`.
    """
    blobs = BlobStore(db_path.resolve().parent / "blobs", create=False)
    now_ts = now_ms()

    def iter_rows():
        # Stream one row at a time via index-aligned queries (zero MULTI-INDEX OR / TEMP B-TREE).
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            fields = {r[1] for r in db.execute("PRAGMA table_info(raw_events)")}
            expiry = "AND (valid_until IS NULL OR valid_until>?)" if "valid_until" in fields else ""
            episode = "episode_id" if "episode_id" in fields else "NULL"
            has_blob = "body_blob_sha256" in fields
            blob_col = "body_blob_sha256" if has_blob else "NULL"
            receipt_origin = "AND connector='vault-for-agent'" if "connector" in fields else ""
            ai_chat_json_cond = (
                "(body_text GLOB '[QA]: *' OR body_blob_sha256 IS NOT NULL)"
                if has_blob
                else "body_text GLOB '[QA]: *'"
            )
            exp_params = (now_ts,) if expiry else ()
            # Branch 1: all shareable non-vault rows streamed off idx_raw_privacy_time(privacy_tier, deleted, t_start DESC)
            yield from db.execute(
                f"""SELECT id, source, actor, project, kind, privacy_tier, t_start, title, body_text,
                           {blob_col}, {episode}, CASE WHEN source IN ('voice','dev.github')
                             OR kind IN ('ocr','chat_ocr','screen_ocr','visible_message')
                             OR (source='ai_chat' AND {ai_chat_json_cond}) THEN event_json END
                    FROM raw_events
                    WHERE privacy_tier='shareable' AND deleted=0 {expiry}
                      AND source!='vault' COLLATE NOCASE AND source NOT LIKE 'vault.%'
                    ORDER BY t_start ASC""",
                exp_params,
            )
            # Branch 2: redacted vault_receipt pointers streamed off idx_raw_active_source_time_privacy / idx_raw_source_time
            yield from db.execute(
                f"""SELECT id, source, actor, project, kind, privacy_tier, t_start, title, body_text,
                           {blob_col}, {episode}, NULL
                    FROM raw_events
                    WHERE source='vault' AND deleted=0 AND +privacy_tier='redacted'
                      AND kind='vault_receipt' {receipt_origin} {expiry}
                    ORDER BY t_start ASC""",
                exp_params,
            )

    if as_of_date:
        as_of_dt = datetime.date.fromisoformat(as_of_date)
    else:
        as_of_dt = datetime.date.fromisoformat(_default_as_of_date(tz_offset_hours))
    recent_cutoff = (as_of_dt - datetime.timedelta(days=recent_days)).isoformat()

    source_totals: Counter[str] = Counter()
    source_dates: dict[str, list[str]] = defaultdict(list)
    trunc_4k: Counter[str] = Counter()
    sensitive_hits: Counter[str] = Counter()
    pseudo_counts: Counter[str] = Counter()
    ocr_noise_counts: Counter[str] = Counter()
    voice_noise_counts: Counter[str] = Counter()
    corrupt_blob_counts: Counter[str] = Counter()
    frames = OCRWindow()
    human_ai_turns: list[tuple[str, int | None, int, bool]] = []
    vault_catalog: list[dict[str, str]] = []

    proj_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "work_days": set(),
            "pure_self_ai": 0,
            "total_ai_events": 0,
            "gh_work": 0,
            "gh_star": 0,
            "notes_count": 0,
            "recent_days": set(),
            "recent_self_ai": 0,
            "recent_gh_work": 0,
            "recent_window_browser": 0,
            "last_work_day": "",
        }
    )

    for (
        eid,
        src,
        actor,
        proj,
        kind,
        tier,
        t_start,
        title,
        body,
        blob_sha,
        episode_id,
        ev_json,
    ) in iter_rows():
        resolved_body = resolve_raw_body(
            body, blob_sha, blobs, event_json=ev_json, strict=True
        )
        if resolved_body is None:
            corrupt_blob_counts[src] += 1
            if src == "voice":
                voice_noise_counts["missing_or_corrupt_blob"] += 1
            continue
        body = resolved_body
        title = title or ""
        dt = _to_tz_dt(t_start, tz_offset_hours)
        day = dt.strftime("%Y-%m-%d") if dt else "unknown"
        hour = dt.hour if dt else None

        source_totals[src] += 1
        if day != "unknown":
            source_dates[src].append(day)
        if len(body) >= 4096:
            trunc_4k[src] += 1
        if detect_outbound_sensitive(body) or detect_outbound_sensitive(title):
            sensitive_hits[src] += 1

        if src == "voice":
            try:
                payload = json.loads(ev_json)
                ctx = payload.get("context", {}) if isinstance(payload, dict) else None
            except (TypeError, ValueError, AttributeError):
                voice_noise_counts["malformed_metadata"] += 1
                continue
            if not isinstance(ctx, dict):
                voice_noise_counts["malformed_metadata"] += 1
                continue
            signal = classify_ambient_media_signal({"body_text": body, "context": ctx})
            if signal["is_low_signal"]:
                voice_noise_counts[signal["reason"]] += 1
                continue
            va = _voice_allowed(ev_json, body, tier, None, blobs=None)
            if va < 2:
                voice_noise_counts["dialogue_only" if va == 1 else "unverified_or_suppressed"] += 1
                continue

        if src == "vault" and tier == "redacted" and kind == "vault_receipt":
            vault_catalog.append({"id": eid, "kind": kind, "title": "Vault catalog reference"})
            continue

        proj_norm = (proj or "unassigned").strip().lower()
        is_generic = proj_norm in _GENERIC_DIRS or proj_norm in {"unassigned", "readme"}

        if src == "ai_chat" and actor == "self":
            view = project_reply(body, ev_json)
            if view is not None:
                body = view.authored
            is_pseudo, reason = is_pseudo_self_turn(body)
            if is_pseudo:
                pseudo_counts[reason] += 1
                continue
            human_ai_turns.append((day, hour, len(body.strip()), bool(re.search(r"[\u4e00-\u9fff]", body))))
            if not is_generic:
                st = proj_stats[proj_norm]
                st["pure_self_ai"] += 1
                st["total_ai_events"] += 1
                st["work_days"].add(day)
                if day > st["last_work_day"]:
                    st["last_work_day"] = day
                if day >= recent_cutoff:
                    st["recent_days"].add(day)
                    st["recent_self_ai"] += 1
        elif src == "ai_chat":
            if not is_generic:
                proj_stats[proj_norm]["total_ai_events"] += 1
        elif src == "dev.github":
            is_star = (
                title.lower().startswith("star")
                or "starred" in title.lower()
                or '"kind": "github_star"' in (ev_json or "").lower()
            )
            if not is_generic:
                st = proj_stats[proj_norm]
                if is_star:
                    st["gh_star"] += 1
                else:
                    st["gh_work"] += 1
                    st["work_days"].add(day)
                    if day > st["last_work_day"]:
                        st["last_work_day"] = day
                    if day >= recent_cutoff:
                        st["recent_days"].add(day)
                        st["recent_gh_work"] += 1
        elif src.startswith("notes"):
            if not is_generic:
                proj_stats[proj_norm]["notes_count"] += 1
        elif src in ("window", "browser") and day >= recent_cutoff and not is_generic:
            proj_stats[proj_norm]["recent_window_browser"] += 1
        else:
            is_noise, ocr_reason = frames.screen(
                body, source=src, kind=kind, actor=actor, timestamp=t_start,
                event=ev_json, episode_id=episode_id,
            )
            if is_noise:
                ocr_noise_counts[ocr_reason] += 1

    # Objective communication & 24h rhythm fingerprint
    lengths = [n for _, _, n, _ in human_ai_turns]
    cn_turns = sum(zh for _, _, _, zh in human_ai_turns)
    hours: Counter[int] = Counter(h for _, h, _, _ in human_ai_turns if h is not None)
    late_night = sum(hours[h] for h in (22, 23, 0, 1, 2, 3))
    short_le_60 = sum(1 for x in lengths if x <= 60)

    comm_fingerprint = {
        "pure_human_ai_turns": len(human_ai_turns),
        "excluded_pseudo_self": dict(pseudo_counts),
        "distinct_active_days": len({d for d, _, _, _ in human_ai_turns}),
        "chinese_ratio": round(cn_turns / max(1, len(human_ai_turns)), 4),
        "median_chars": int(statistics.median(lengths)) if lengths else 0,
        "short_le_60_ratio": round(short_le_60 / max(1, len(human_ai_turns)), 4),
        "late_night_22_03_ratio": round(late_night / max(1, sum(hours.values())), 4),
        "hourly_24": [hours.get(h, 0) for h in range(24)],
    }

    # Zero-blacklist Project Membership Gate with Cold-Start / Small-Corpus Protection (REC-184)
    min_wd_req = max(1, int(min_project_work_days))
    min_ai_req = max(1, int(min_project_ai_turns))
    min_gh_req = max(1, int(min_project_gh_work))
    all_active_days = len(
        {d for d, _, _, _ in human_ai_turns if d != "unknown"}
        | {d for st in proj_stats.values() for d in st["work_days"] if d != "unknown"}
    )

    def _evaluate_project_gate(
        min_wd: int, *, cold_start: bool = False
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        qual: list[dict[str, Any]] = []
        notes: list[dict[str, Any]] = []
        rejected = 0
        for proj_norm, st in proj_stats.items():
            wd = len(st["work_days"])
            valid_slug = normalize_project_slug(proj_norm, allow_home_username=True) is not None
            has_work_signal = (
                st["pure_self_ai"] >= min_ai_req
                or st["gh_work"] >= min_gh_req
                or (cold_start and st["pure_self_ai"] >= 2 and st["total_ai_events"] >= 6)
            )
            if valid_slug and wd >= min_wd and has_work_signal:
                qual.append(
                    {
                        "project": proj_norm,
                        "work_days": wd,
                        "pure_self_ai": st["pure_self_ai"],
                        "gh_work": st["gh_work"],
                        "last_work_day": st["last_work_day"],
                        "recent_days": len(st["recent_days"]),
                        "recent_self_ai": st["recent_self_ai"],
                        "recent_gh_work": st["recent_gh_work"],
                        "recent_window_browser": st["recent_window_browser"],
                    }
                )
            elif st["notes_count"] >= 2 and st["pure_self_ai"] == 0 and st["gh_work"] == 0:
                notes.append({"topic": proj_norm, "notes_count": st["notes_count"]})
            else:
                rejected += 1
        return qual, notes, rejected

    cold_start_applied = False
    effective_min_work_days = min_wd_req
    if allow_cold_start_single_day and min_wd_req > 1 and all_active_days < min_wd_req:
        effective_min_work_days = 1
        cold_start_applied = True

    qualified_projects, notes_topics, rejected_noise = _evaluate_project_gate(
        effective_min_work_days, cold_start=cold_start_applied
    )
    # Small-corpus fallback: if a fresh multi-day DB (< 40 human AI turns) had zero projects
    # reaching `min_wd_req` (e.g. Day 1 worked on proj-a, Day 2 worked on proj-b), relax to 1 day
    # while preserving strict turn/commit minimums and valid-slug filtering.
    if (
        allow_cold_start_single_day
        and not qualified_projects
        and effective_min_work_days > 1
        and len(human_ai_turns) < 40
    ):
        cand_qual, cand_notes, cand_rej = _evaluate_project_gate(1, cold_start=True)
        if cand_qual:
            qualified_projects, notes_topics, rejected_noise = cand_qual, cand_notes, cand_rej
            effective_min_work_days = 1
            cold_start_applied = True

    qualified_projects.sort(key=lambda x: (-x["work_days"], -(x["pure_self_ai"] + x["gh_work"] * 5)))
    notes_topics.sort(key=lambda x: -x["notes_count"])

    return {
        "as_of": as_of_dt.isoformat(),
        "total_events_scanned": sum(source_totals.values()),
        "channels": {
            src: {
                "total": source_totals[src],
                "span": f"{min(source_dates[src])} ~ {max(source_dates[src])}" if source_dates[src] else "",
                "ge_4096_chars": trunc_4k[src],
                "sensitive_hits": sensitive_hits[src],
            }
            for src in sorted(source_totals, key=lambda k: -source_totals[k])
        },
        "total_sensitive_in_corpus": sum(sensitive_hits.values()),
        "excluded_ocr_noise": dict(ocr_noise_counts),
        "excluded_voice_noise": dict(voice_noise_counts),
        "excluded_corrupt_blobs": dict(corrupt_blob_counts),
        "vault_redacted_pointers": vault_catalog,
        "communication_fingerprint": comm_fingerprint,
        "project_membership_gate": {
            "qualified_projects": qualified_projects,
            "notes_research_topics_separated": len(notes_topics),
            "auto_rejected_noise_slugs": rejected_noise,
            "cold_start_mode": cold_start_applied,
            "effective_min_work_days": effective_min_work_days,
        },
    }


def render_memory_md_v6(
    wiki_dir: Path,
    *,
    include_only: set[str] | None = None,
    as_of_date: str | None = None,
    max_lines: int = MEMORY_INDEX_MAX_LINES,
    max_bytes: int = MEMORY_INDEX_MAX_BYTES,
) -> str:
    """Deterministically project a Claude-style minimalist `MEMORY.md` TOC from v6 cards."""
    buckets: dict[str, list[tuple[int, str, str]]] = {t: [] for t, _ in TYPE_ORDER_V6}
    card_as_of: str | None = None
    recipe = "wiki-first-v6-multichannel"

    rank_map = {
        "confirmed": 0,
        "active": 0,
        "candidate": 1,
        "prototype": 2,
        "stale": 3,
        "needs_reconfirm": 4,
    }
    tag_map = {
        "candidate": "（待确认）",
        "needs_reconfirm": "（待复核）",
        "prototype": "（原型/探索）",
        "stale": "（近 14 天静默）",
    }

    for md in sorted(wiki_dir.glob("*.md")):
        if md.is_symlink() or (include_only is not None and md.name not in include_only):
            continue
        if md.name in ("MEMORY.md", "_dream_audit.md"):
            continue
        try:
            raw_card = read_regular_bytes_bounded(
                md, max_bytes=MAX_WIKI_FILE_BYTES, root=wiki_dir
            )
            card_text = raw_card.decode("utf-8")
        except (FileNotFoundError, MarkdownFileReadError, OSError, UnicodeDecodeError):
            continue
        fm, _ = parse_card_frontmatter(card_text)
        t = str(fm.get("type") or "")
        if t not in buckets:
            continue
        fm_as_of = str(fm.get("as_of") or "").strip()
        if fm_as_of:
            card_as_of = fm_as_of
        desc = str(fm.get("description") or fm.get("name") or md.stem)
        status = str(fm.get("status") or "confirmed")
        tag = tag_map.get(status, "")
        buckets[t].append((rank_map.get(status, 2), md.name, f"{desc}{tag}"))

    as_of = (as_of_date or "").strip() or card_as_of or _default_as_of_date()
    eff_max_lines = max(1, int(max_lines))
    eff_max_bytes = max(1, int(max_bytes))

    header_lines: list[str] = [
        "---",
        "type: memory_index",
        f"recipe: {recipe}",
        f'as_of: "{as_of}"',
        'timezone: "Asia/Shanghai"',
        "generated_by: context_hub.wiki_v6",
        "---",
        "",
        "# Memory",
        "",
        "> 全 9 通道极简索引目录（由幕后脚本自动生成，无需手改）。需要细节按文件名读取对应卡片；需追查原始记录按 frontmatter 的 `sources` 调 `expand_evidence`。",
    ]

    ordered_sections: list[tuple[str, list[tuple[int, str, str]]]] = []
    for t_key, heading in TYPE_ORDER_V6:
        items = sorted(buckets[t_key], key=lambda x: (x[0], x[1]))
        if items:
            ordered_sections.append((heading, items))

    audit_footer = (
        [
            "",
            "---",
            "_全通道覆盖率遥测、噪音拦截与底层隐患见 [_dream_audit.md](_dream_audit.md)（常规会话无需加载）。_",
        ]
        if _is_regular_non_symlink(wiki_dir / "_dream_audit.md")
        else []
    )

    lines = list(header_lines)
    for heading, items in ordered_sections:
        lines += ["", f"## {heading}"]
        for _, fname, desc in items:
            lines.append(f"- [{fname}]({fname}) — {desc}")
    lines += audit_footer
    rendered = "\n".join(lines).rstrip() + "\n"
    if (
        len(rendered.splitlines()) <= eff_max_lines
        and len(rendered.encode("utf-8")) <= eff_max_bytes
    ):
        return rendered

    # Fair round-robin section allocation matching md_memory.py when exceeding line or byte cap.
    use_audit_footer = bool(
        audit_footer and eff_max_lines >= len(header_lines) + len(audit_footer) + 5
    )
    footer_reserve = 2 + (len(audit_footer) if use_audit_footer else 0)
    budget_total = max(0, eff_max_lines - len(header_lines) - footer_reserve)
    header_bytes = sum(len(ln.encode("utf-8")) + 1 for ln in header_lines)
    audit_bytes = (
        sum(len(ln.encode("utf-8")) + 1 for ln in audit_footer) if use_audit_footer else 0
    )
    overflow_reserve_bytes = 128
    byte_budget = max(0, eff_max_bytes - header_bytes - audit_bytes - overflow_reserve_bytes)

    rendered_entries: dict[str, list[tuple[str, int]]] = {}
    heading_bytes: dict[str, int] = {}
    for heading, items in ordered_sections:
        heading_line = f"## {heading}"
        heading_bytes[heading] = 1 + len(heading_line.encode("utf-8")) + 1
        rendered_entries[heading] = [
            (line, len(line.encode("utf-8")) + 1)
            for _, fname, desc in items
            for line in (f"- [{fname}]({fname}) — {desc}",)
        ]

    quotas: dict[str, int] = {h: 0 for h, _ in ordered_sections}
    used = 0
    used_bytes = 0
    for heading, _ in ordered_sections:
        entries = rendered_entries[heading]
        if not entries:
            continue
        first_bytes = heading_bytes[heading] + entries[0][1]
        if used + 3 <= budget_total and used_bytes + first_bytes <= byte_budget:
            quotas[heading] = 1
            used += 3
            used_bytes += first_bytes
    progressed = True
    while progressed and used < budget_total and used_bytes < byte_budget:
        progressed = False
        for heading, _ in ordered_sections:
            q = quotas[heading]
            entries = rendered_entries[heading]
            if q > 0 and q < len(entries):
                nxt_bytes = entries[q][1]
                if used + 1 <= budget_total and used_bytes + nxt_bytes <= byte_budget:
                    quotas[heading] = q + 1
                    used += 1
                    used_bytes += nxt_bytes
                    progressed = True

    body_lines: list[str] = []
    overflow = 0
    for heading, _ in ordered_sections:
        entries = rendered_entries[heading]
        take = quotas.get(heading, 0)
        if take <= 0:
            overflow += len(entries)
            continue
        body_lines += ["", f"## {heading}"]
        for line, _ in entries[:take]:
            body_lines.append(line)
        overflow += max(0, len(entries) - take)

    capped_lines = [*header_lines, *body_lines]
    if overflow > 0 and len(capped_lines) + 2 <= eff_max_lines:
        capped_lines += [
            "",
            f"> +{overflow} more active cards omitted by index cap; open card files directly or use `recall_memory`.",
        ]
    if use_audit_footer and len(capped_lines) + len(audit_footer) <= eff_max_lines:
        capped_lines += audit_footer

    candidate = "\n".join(capped_lines[:eff_max_lines]).rstrip() + "\n"
    if (
        len(candidate.splitlines()) <= eff_max_lines
        and len(candidate.encode("utf-8")) <= eff_max_bytes
    ):
        return candidate
    final_md, _ = cap_markdown_index(
        candidate, max_lines=eff_max_lines, max_bytes=eff_max_bytes
    )
    return final_md


def lint_wiki_v6(
    wiki_dir: Path,
    db_path: Path,
    *,
    check_projection: bool = True,
) -> dict[str, Any]:
    """Strict Wiki-First v6 linter enforcing front-stage cleanliness and back-stage L0 rigor."""
    errors: list[str] = []
    warnings: list[str] = []

    if wiki_dir.is_symlink() or not wiki_dir.is_dir():
        return {"ok": False, "errors": [f"MISSING_WIKI_DIR: {wiki_dir}"], "warnings": []}
    if db_path.is_symlink() or not db_path.is_file():
        return {"ok": False, "errors": [f"MISSING_DATABASE: {db_path}"], "warnings": []}

    wiki_root = wiki_dir.resolve()
    md_files = sorted(wiki_dir.glob("*.md"))
    mem_path = wiki_dir / "MEMORY.md"
    mem_pre_error: str | None = None
    try:
        mem_st = mem_path.lstat()
    except OSError:
        mem_pre_error = "MISSING_MEMORY_MD"
    else:
        if stat.S_ISLNK(mem_st.st_mode):
            mem_pre_error = "SYMLINK_FORBIDDEN: MEMORY.md"
        elif not stat.S_ISREG(mem_st.st_mode):
            mem_pre_error = "NON_REGULAR_FILE_FORBIDDEN: MEMORY.md"
        elif mem_st.st_size == 0:
            mem_pre_error = "MISSING_MEMORY_MD"
    if mem_pre_error is not None:
        errors.append(mem_pre_error)

    cards = [f for f in md_files if f.name not in ("MEMORY.md", "_dream_audit.md")]
    if not cards:
        errors.append("NO_MEMORY_CARDS")

    all_evs: set[str] = set()
    all_decs: set[str] = set()
    by_type: Counter[str] = Counter()

    for f in md_files:
        try:
            raw_bytes = read_regular_bytes_bounded(
                f, max_bytes=MAX_WIKI_FILE_BYTES, root=wiki_dir
            )
            text = raw_bytes.decode("utf-8")
        except MarkdownFileReadError as exc:
            if exc.reason in {"symlink", "path_escape"}:
                err_msg = f"SYMLINK_FORBIDDEN: {f.name}"
            elif exc.reason == "non_regular":
                err_msg = f"NON_REGULAR_FILE_FORBIDDEN: {f.name}"
            elif exc.reason == "oversized":
                err_msg = f"FILE_TOO_LARGE: {f.name}"
            else:
                err_msg = f"UNREADABLE_FILE: {f.name}"
            if err_msg not in errors:
                errors.append(err_msg)
            continue
        except (FileNotFoundError, OSError, UnicodeDecodeError):
            err_msg = f"UNREADABLE_FILE: {f.name}"
            if err_msg not in errors:
                errors.append(err_msg)
            continue
        fm, body = parse_card_frontmatter(text)
        sens_tags = detect_outbound_sensitive(text)
        if sens_tags:
            errors.append(f"SECRET_OR_PII_IN_FILE: {f.name} ({','.join(sens_tags)})")

        for target in MD_LINK_RE.findall(body):
            if target.startswith(("http://", "https://", "mailto:", "file://")):
                continue
            clean_target = target.split("#", 1)[0].split("?", 1)[0]
            if not clean_target:
                continue
            raw_target = f.parent / clean_target
            try:
                resolved_target = raw_target.resolve()
            except OSError:
                errors.append(f"BROKEN_LINK: {f.name} -> {target}")
                continue
            if not resolved_target.is_relative_to(wiki_root):
                errors.append(f"LINK_ESCAPES_WIKI_DIR: {f.name} -> {target}")
                continue
            if raw_target.is_symlink():
                errors.append(f"SYMLINK_LINK_FORBIDDEN: {f.name} -> {target}")
                continue
            if not resolved_target.exists():
                errors.append(f"BROKEN_LINK: {f.name} -> {target}")

        if f.name in ("MEMORY.md", "_dream_audit.md"):
            continue

        t = str(fm.get("type") or "")
        if t not in ALLOWED_TYPES_V6:
            errors.append(f"INVALID_TYPE: {f.name} ({t})")
        else:
            by_type[t] += 1
        if not fm.get("name") or not fm.get("description"):
            errors.append(f"MISSING_NAME_OR_DESC: {f.name}")

        sources = fm.get("sources")
        if not isinstance(sources, list) or not sources:
            errors.append(f"UNGROUNDED_CARD_NO_SOURCES: {f.name}")
        else:
            for eid in sources:
                if EV_VALID_RE.match(eid):
                    all_evs.add(eid)
                else:
                    errors.append(f"MALFORMED_SOURCE_ID: {f.name}:{eid}")

        dec_refs = fm.get("decision_refs")
        if isinstance(dec_refs, list):
            for did in dec_refs:
                if DEC_VALID_RE.match(did):
                    all_decs.add(did)
                else:
                    errors.append(f"MALFORMED_DECISION_ID: {f.name}:{did}")

        m_id = BUREAUCRATIC_ID_RE.search(body)
        if m_id:
            errors.append(f"BUREAUCRATIC_ID_IN_BODY: {f.name} ({m_id.group(0)})")
        if f.name != "reference_research_reports.md":
            m_ev = EV_IN_BODY_RE.search(body)
            if m_ev:
                errors.append(f"RAW_EVIDENCE_ID_IN_BODY: {f.name} ({m_ev.group(0)})")

        if t == "user" and PLATITUDE_RE.search(body):
            errors.append(f"PLATITUDE_IN_USER_CARD: {f.name}")

        if fm.get("expires_at"):
            exp = datetime.date.fromisoformat(str(fm["expires_at"]))
            as_of = datetime.date.fromisoformat(str(fm.get("as_of") or _default_as_of_date()))
            if fm.get("status") == "active" and exp < as_of:
                errors.append(f"EXPIRED_ACTIVE_CARD: {f.name} ({fm['expires_at']})")

        for idx, ln in enumerate(body.splitlines(), 1):
            cleaned = re.sub(r"`[^`]+`", "", ln)
            m_rel = RELATIVE_DATE_RE.search(cleaned)
            if m_rel:
                warnings.append(f"RELATIVE_DATE `{m_rel.group(0)}` in {f.name}:{idx}")

    blobs = BlobStore(db_path.resolve().parent / "blobs", create=False)
    now_ts = now_ms()
    verified_clean = 0
    sources_by_channel: Counter[str] = Counter()
    verified_decs = 0
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        register_evidence_policy(conn, blobs=blobs)
        raw_fields = {r[1] for r in conn.execute("PRAGMA table_info(raw_events)")}
        has_blob = has_raw_blob_col(conn)
        has_valid_until = "valid_until" in raw_fields
        has_connector = "connector" in raw_fields
        blob_col = ", body_blob_sha256" if has_blob else ", NULL AS body_blob_sha256"
        valid_until_col = ", valid_until" if has_valid_until else ", NULL AS valid_until"
        connector_col = ", connector" if has_connector else ", NULL AS connector"

        for eid in sorted(all_evs):
            row = conn.execute(
                f"SELECT source, privacy_tier, deleted, kind, body_text{blob_col}, event_json"
                f"{valid_until_col}{connector_col} "
                "FROM raw_events WHERE id=?",
                (eid,),
            ).fetchone()
            if row is None:
                errors.append(f"PHANTOM_SOURCE: {eid}")
            elif int(row[2] or 0) != 0:
                errors.append(f"DELETED_SOURCE: {eid}")
            else:
                src, tier, _, kind, body_text, blob_sha, ev_json, valid_until, connector = row
                if valid_until is not None and int(valid_until) <= now_ts:
                    errors.append(f"EXPIRED_SOURCE: {eid}")
                    continue
                src_str = str(src or "")
                is_vault_src = src_str.strip().partition(".")[0].casefold() == "vault"
                allowed_vault = (
                    src_str.casefold() == "vault"
                    and tier == "redacted"
                    and kind == "vault_receipt"
                    and (not has_connector or connector == "vault-for-agent")
                )
                if (is_vault_src and not allowed_vault) or (not is_vault_src and tier != "shareable"):
                    errors.append(f"DISALLOWED_PRIVACY_TIER: {eid} ({src}/{tier})")
                else:
                    full_body = resolve_raw_body(
                        body_text, blob_sha, blobs, event_json=ev_json, strict=True
                    )
                    if full_body is None:
                        errors.append(f"MISSING_OR_CORRUPT_BLOB: {eid}")
                    elif src_str == "voice" and _voice_allowed(
                        ev_json, full_body, tier, None, blobs=None
                    ) < 2:
                        errors.append(f"INELIGIBLE_VOICE_SOURCE: {eid}")
                    elif detect_outbound_sensitive(full_body):
                        errors.append(f"SENSITIVE_L0_SOURCE: {eid}")
                    else:
                        verified_clean += 1
                        sources_by_channel[src] += 1

        dec_fields = {r[1] for r in conn.execute("PRAGMA table_info(decisions)")}
        has_dec_privacy = "privacy_tier" in dec_fields
        has_dec_ev = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_evidence'"
            ).fetchone()
            is not None
        )
        dec_ev_sql = evidence_sql("decision", "d", at_ms=now_ts) if has_dec_ev else ""
        for did in sorted(all_decs):
            if has_dec_privacy:
                row = conn.execute(
                    "SELECT status, privacy_tier FROM decisions WHERE id=?", (did,)
                ).fetchone()
                if row is None or row[0] != "active":
                    errors.append(f"INACTIVE_OR_MISSING_DECISION: {did}")
                    continue
                if row[1] not in ("shareable", "redacted"):
                    errors.append(f"DISALLOWED_DECISION_PRIVACY_TIER: {did} ({row[1]})")
                    continue
            else:
                row = conn.execute("SELECT status FROM decisions WHERE id=?", (did,)).fetchone()
                if row is None or row[0] != "active":
                    errors.append(f"INACTIVE_OR_MISSING_DECISION: {did}")
                    continue
            if has_dec_ev:
                ev_ok = conn.execute(
                    f"SELECT 1 FROM decisions d WHERE d.id=? AND {dec_ev_sql}",
                    (did,),
                ).fetchone()
                if ev_ok is None:
                    errors.append(f"INELIGIBLE_DECISION_EVIDENCE: {did}")
                    continue
            verified_decs += 1

    mem_text: str | None = None
    mem_oversized = False
    try:
        mem_raw = read_regular_bytes_bounded(
            mem_path, max_bytes=MAX_WIKI_FILE_BYTES, root=wiki_dir
        )
        mem_text = mem_raw.decode("utf-8")
    except MarkdownFileReadError as exc:
        if exc.reason == "oversized":
            mem_oversized = True
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        pass

    mem_lines = len(mem_text.splitlines()) if mem_text is not None else 0
    mem_bytes = len(mem_text.encode("utf-8")) if mem_text is not None else 0
    if mem_oversized:
        errors.append(f"MEMORY_MD_TOO_LARGE: >{MAX_WIKI_FILE_BYTES} bytes")
    elif mem_lines > MEMORY_INDEX_MAX_LINES or mem_bytes > MEMORY_INDEX_MAX_BYTES:
        errors.append(f"MEMORY_MD_TOO_LARGE: {mem_lines} lines / {mem_bytes} bytes")
    if check_projection and mem_text is not None and mem_text != render_memory_md_v6(wiki_dir):
        errors.append("MEMORY_MD_PROJECTION_DRIFT")

    return {
        "ok": len(errors) == 0,
        "linter_version": "6.0.0",
        "total_cards": len(cards),
        "by_type": dict(by_type),
        "channels_covered": len(sources_by_channel),
        "sources_by_channel": dict(sources_by_channel.most_common()),
        "memory_md_lines": mem_lines,
        "memory_md_bytes": mem_bytes,
        "total_unique_sources": len(all_evs),
        "verified_clean_sources": verified_clean,
        "verified_active_decisions": verified_decs,
        "errors": errors,
        "warnings": warnings,
    }
