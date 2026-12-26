"""Markdown-First Consumer Bridge (Phase 2 · REC-306).

Connects all Raw Memory consumers (`hook-context`, CLI `recall`/`remember`/`expand`, MCP
`recall_memory`/`remember`/`expand_evidence`/`consolidate_memory`, and atomic L0 withdrawal
queue) directly to `<data_dir>/memory/` (`plan-d-shallow`) as the single source of truth.

Design guarantees:
- Zero SQLite open on `hook-context` when `<data_dir>/memory/MEMORY.md` is present (< 1ms).
- Strict outbound redaction (`redact_sensitive_text` / `redact_agent_payload`) on every
  agent-facing read and write response, even for externally edited plain-Markdown files.
- Strict L0 provenance, privacy, and voice-review enforcement on `remember`: pre-validates
  all Markdown invariants before ingesting `source_quote`, rejects `local_only`/secret quotes,
  and validates `replace_memory_id` targets atomically.
- Bounded token budgets on `recall_markdown_memory` and `render_markdown_hook_context`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from .curation_safety import review_bound_sources
from .evidence_visibility import (
    _visible_evidence_ids,
    evidence_sql,
    has_private_evidence,
    lookup_only_ids,
    ordinary_source,
    register_evidence_policy,
)
from .md_memory import (
    ACTIVE_DIRS,
    ARCHIVE_DIR,
    INACTIVE_STATUSES,
    MEMORY_TOC_MAX_LINES,
    VALID_KINDS,
    MarkdownCard,
    MarkdownMemoryStore,
    _assert_no_raw_ev_ids,
    _assert_no_secrets,
    _format_bullet_body,
    _is_expired_date,
    _load_user_profile_from_conn,
    _manifest_entry_for_card,
    _migrate_project_slug,
    _ms_to_date,
    _now_iso,
    _one_line,
    _render_card_markdown,
    _safe_project_slug,
    _sanitize_migrated_text,
    _sha256_text,
    _today_iso,
)
from .models import RawEventIn, now_ms
from .privacy import detect_outbound_sensitive, redact_agent_payload, redact_sensitive_text
from .project_resolver import normalize_project_slug
from .speaker_review import spoken_notes, unconfirmed_words
from .tokenizer import _WORD_RUN, _en_stem, extract_salient_query_units, normalize_text
from .voice_calendar import date_conflicts

logger = logging.getLogger(__name__)


def memory_root_dir(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / "memory"


def is_markdown_memory_active(data_dir: Path | str) -> bool:
    """Return True iff `<data_dir>/memory/` is a real (non-symlink) initialized plan-d-shallow store."""
    mem_dir = memory_root_dir(data_dir)
    if mem_dir.is_symlink() or not mem_dir.is_dir():
        return False
    toc = mem_dir / "MEMORY.md"
    if toc.is_file() and not toc.is_symlink():
        return True
    manifest = mem_dir / ".raw-memory-manifest.json"
    if manifest.is_file() and not manifest.is_symlink():
        return True
    for sub in ACTIVE_DIRS:
        sub_dir = mem_dir / sub
        if (
            sub_dir.is_dir()
            and not sub_dir.is_symlink()
            and any(p.is_file() and not p.is_symlink() for p in sub_dir.rglob("*.md"))
        ):
            return True
    return False


def _infer_md_project_from_cwd(ms: MarkdownMemoryStore, cwd: Path | str | None) -> str | None:
    if cwd is None:
        return None
    try:
        cur = Path(cwd).expanduser().resolve()
    except OSError:
        return None
    proj_dir = ms.root / "projects"
    if not proj_dir.is_dir() or proj_dir.is_symlink():
        return None
    known = {
        p.name.casefold(): p.name
        for p in proj_dir.iterdir()
        if p.is_dir() and not p.is_symlink()
    }
    if not known:
        return None
    for cand_path in (cur, *cur.parents[:4]):
        name = cand_path.name.strip()
        if not name:
            continue
        for key in (name.casefold(), (normalize_project_slug(name) or "").casefold()):
            if key and key in known:
                return known[key]
    return None


def _truncate_utf8_line(line: str, max_bytes: int) -> str:
    raw = line.encode("utf-8")
    if len(raw) <= max_bytes:
        return line
    if max_bytes <= 1:
        return ""
    clipped = raw[: max_bytes - 1].decode("utf-8", errors="ignore").rstrip()
    return clipped + "…" if clipped else ""


def _truncate_hook_markdown(
    text: str,
    *,
    max_lines: int = MEMORY_TOC_MAX_LINES,
    max_bytes: int = 12_000,
    max_tokens: int | None = None,
) -> str:
    """Enforce deterministic line, byte, and rough token caps on SessionStart hook output."""
    eff_lines = max(10, int(max_lines))
    eff_bytes = max(256, int(max_bytes))
    if max_tokens is not None and int(max_tokens) > 0:
        eff_bytes = min(eff_bytes, max(256, int(max_tokens) * 3))

    lines = text.splitlines()[:eff_lines]
    kept: list[str] = []
    byte_total = 0
    for line in lines:
        add = len((line + "\n").encode("utf-8"))
        if byte_total + add > eff_bytes:
            if not kept:
                clipped = _truncate_utf8_line(line, eff_bytes - 1)
                if clipped:
                    kept.append(clipped)
            break
        kept.append(line)
        byte_total += add
    if not kept:
        return ""
    return "\n".join(kept).rstrip() + "\n"


def render_markdown_hook_context(
    data_dir: Path | str,
    *,
    max_lines: int = MEMORY_TOC_MAX_LINES,
    max_bytes: int = 12_000,
    project: str | None = None,
    cwd: Path | str | None = None,
    auto_project: bool = False,
    max_tokens: int | None = None,
) -> str:
    """Zero-SQLite SessionStart hook renderer reading `<data_dir>/memory/MEMORY.md` directly."""
    mem_dir = memory_root_dir(data_dir)
    if not is_markdown_memory_active(data_dir):
        return ""
    try:
        ms = MarkdownMemoryStore(mem_dir)
        toc_path = ms.toc_path
        if toc_path.is_symlink():
            return ""
        if toc_path.is_file():
            toc_text = toc_path.read_text(encoding="utf-8", errors="replace")
        else:
            toc_text = ms.render_memory_toc(max_lines=min(MEMORY_TOC_MAX_LINES, max_lines))
    except (ValueError, OSError):
        return ""

    eff_project = (project or "").strip() or None
    if eff_project is None and (cwd is not None or auto_project):
        target_cwd = Path(cwd) if cwd is not None else Path.cwd()
        eff_project = _infer_md_project_from_cwd(ms, target_cwd)

    proj_block_lines: list[str] = []
    if eff_project:
        try:
            proj_cards = ms.list_cards(project=eff_project, kind="project")
        except (ValueError, OSError):
            proj_cards = []
        if proj_cards:
            readme = proj_cards[0]
            rel_hint = f"memory/{readme.rel_path}"
            proj_block_lines = [
                "",
                f"## Active Project Context (`{readme.project or eff_project}`)",
                f"- Source: `{rel_hint}`",
            ]
            if readme.summary:
                proj_block_lines.append(f"- Summary: {readme.summary}")

    eff_lines = max(10, int(max_lines))
    toc_lines = toc_text.rstrip().splitlines()
    if proj_block_lines:
        reserve = len(proj_block_lines)
        base_cap = max(6, eff_lines - reserve)
        combined = "\n".join([*toc_lines[:base_cap], *proj_block_lines])
    else:
        combined = "\n".join(toc_lines)

    # Always redact outbound text so accidental external secret edits never enter agent prompts.
    safe_text, _ = redact_sensitive_text(combined)
    return _truncate_hook_markdown(
        safe_text,
        max_lines=eff_lines,
        max_bytes=max_bytes,
        max_tokens=max_tokens,
    )


_MD_TRACKER_RE = re.compile(r"\b([A-Za-z]{2,10}-\d{1,6})\b")
_MD_PR_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+)\b")
_MD_ZH_GLUE_PHRASES: tuple[str, ...] = (
    "是不是", "有没有", "为什么", "怎么样", "的时候", "里面有", "告诉我",
    "关于", "有关", "针对", "之前", "上次", "刚才", "刚刚", "最近", "请问", "帮我",
    "记得", "说过", "说了", "说说", "提到", "提过", "写过", "看过", "读过", "聊过",
    "问过", "做过", "里面", "什么", "怎么", "如何", "哪些", "哪个",
)
_MD_GENERIC_ZH = frozenset(
    {
        "语音", "录音", "笔记", "文档", "记录", "聊天", "对话", "消息", "网页", "页面",
        "链接", "文章", "邮件", "会议", "日程", "日历", "记忆", "卡片", "摘要", "内容",
        "信息", "资料", "文件", "代码", "项目", "问题", "方案", "思路", "计划", "建议",
        "结论", "结果", "原因", "细节", "情况", "方式", "方法", "流程", "步骤", "规则",
        "原则", "标准", "规范", "策略", "机制", "模式", "架构", "设计", "开发", "实现",
        "功能", "系统", "产品", "工具", "平台", "服务", "接口", "版本", "更新", "进度",
        "状态", "任务", "目标", "需求", "阶段", "结构", "配置", "设置", "测试", "评测",
        "数据", "用户", "界面", "性能", "优化", "模型", "讨论", "反思", "思考", "总结",
        "复盘", "整理", "分析", "研究", "调研", "对比", "选择", "决策", "决定", "看法",
        "观点", "想法", "经验", "重点", "核心", "关键", "主要", "工作", "日常", "通用",
        "默认", "基础", "历史", "当前", "最新", "最终", "时间", "今天", "昨天", "事情",
        "东西", "进展",
    }
)
# Keep EN generic framing words narrow so genuine technical EN queries (e.g. bench-v2)
# preserve exact single-term content matches like "file", "services", "architecture", "middleware".
_MD_GENERIC_EN_FRAME = frozenset(
    {
        "review", "check", "draft", "sign", "list", "continue", "help", "show", "find",
        "tell", "give", "summarize", "summary", "audit", "add", "update", "status",
        "state", "latest", "recent", "current", "today", "tomorrow", "yesterday",
        "whether", "apply", "new", "using", "based", "should", "would", "could",
        "ai", "ui", "pr", "ci", "os", "db", "io", "id", "ok", "vs",
    }
)
_MD_PLATFORM_EN = frozenset(
    {
        "obsidian", "github", "gitlab", "chrome", "safari", "firefox", "browser", "vscode",
        "cursor", "xcode", "slack", "discord", "notion",
        "linear", "jira", "figma", "twitter", "youtube", "reddit", "google", "apple",
        "macos", "ios", "android", "iphone", "mac", "linux", "python", "swift",
        "typescript", "javascript", "rust", "claude", "codex", "chatgpt", "openai",
        "gemini", "llm", "mcp", "cli",
    }
)


def _md_clean_query(q_raw: str) -> str:
    cleaned = q_raw
    for phrase in _MD_ZH_GLUE_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned if cleaned else q_raw


def _md_en_tokens(norm_text: str) -> set[str]:
    tokens: set[str] = set()
    for match in _WORD_RUN.finditer(norm_text):
        word = match.group(0).strip(".-_")
        if not word:
            continue
        tokens.add(word)
        stem = _en_stem(word)
        if len(stem) >= 3:
            tokens.add(stem)
        if any(sep in word for sep in (".", "-", "_")):
            for sub in re.split(r"[._-]+", word):
                if sub:
                    tokens.add(sub)
                    sub_stem = _en_stem(sub)
                    if len(sub_stem) >= 3:
                        tokens.add(sub_stem)
    return tokens


def _md_ascii_bounded_in(needle: str, haystack: str) -> bool:
    if not needle or not haystack:
        return False
    if all(ord(ch) < 128 for ch in needle):
        return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack) is not None
    return needle in haystack


def _md_zh_generic_mask(val: str) -> list[bool]:
    mask = [False] * len(val)
    for idx in range(len(val)):
        for span in (2, 3):
            if idx + span <= len(val) and val[idx : idx + span] in _MD_GENERIC_ZH:
                for pos in range(idx, idx + span):
                    mask[pos] = True
    return mask


def _md_score_zh(val: str, bgs: tuple[str, ...], norm_text: str) -> float:
    """Score one CJK unit while strictly rejecting 1-bigram partial overlap across cards."""
    if not norm_text:
        return 0.0
    if val in norm_text:
        return 1.0
    if len(bgs) < 2:
        return 0.0
    hits = [bg in norm_text for bg in bgs]
    bg_hits = sum(1 for h in hits if h)
    # 1-bigram overlap out of a >=3-char CJK chunk is noise across 51+ cards — reject.
    if bg_hits < 2:
        return 0.0
    mask = _md_zh_generic_mask(val)
    spec_bg_hits = sum(1 for i, h in enumerate(hits) if h and not (mask[i] and mask[i + 1]))
    if spec_bg_hits < 1:
        return 0.0
    max_contig = 0
    cur_contig = 0
    for h in hits:
        if h:
            cur_contig += 1
            if cur_contig > max_contig:
                max_contig = cur_contig
        else:
            cur_contig = 0
    ratio = bg_hits / len(bgs)
    if ratio >= 0.40 or (max_contig >= 2 and spec_bg_hits >= 2):
        return min(1.0, ratio)
    return 0.0


def _md_score_en(val: str, stem: str, doc_en: set[str]) -> bool:
    if val in doc_en or stem in doc_en:
        return True
    if len(stem) >= 4:
        for tok in doc_en:
            if (tok.startswith(stem) and len(tok) - len(stem) <= 4) or (
                stem.startswith(tok) and len(tok) >= 4 and len(stem) - len(tok) <= 4
            ):
                return True
    if "-" in val or "_" in val:
        parts = [p for p in re.split(r"[-_]", val) if len(p) >= 2]
        if parts and all(p in doc_en or _en_stem(p) in doc_en for p in parts):
            return True
    return False


def _prepare_md_query_profile(q_raw: str, project: str | None) -> dict[str, Any]:
    q_norm = normalize_text(q_raw).strip()
    cleaned = _md_clean_query(q_raw)
    raw_units = extract_salient_query_units(cleaned, project=project)
    non_zh1 = [u for u in raw_units if u[0] != "zh1"]
    active_units = non_zh1 if non_zh1 else raw_units
    has_cjk = any(u[0] == "zh" for u in active_units)
    proj_norm = normalize_text(project or "").strip()

    cues: list[str] = []
    for m in _MD_TRACKER_RE.findall(q_raw):
        cues.append(normalize_text(m).strip())
    for m in _MD_PR_RE.findall(q_raw):
        cues.append(normalize_text(m).strip())
    cues = list(dict.fromkeys(c for c in cues if c))

    unit_specs: list[tuple[str, str, str | tuple[str, ...], bool, bool]] = []
    for kind, val, aux in active_units:
        if kind == "zh1":
            unit_specs.append((kind, val, aux, False, False))
        elif kind == "en":
            assert isinstance(aux, str)
            has_id_shape = any(ch.isdigit() for ch in val) or ("-" in val) or ("_" in val) or ("." in val)
            # On CJK queries with an explicit project filter, don't let the already-filtered
            # project slug alone substitute for CJK topic matching.
            is_proj_echo = bool(has_cjk and proj_norm and val == proj_norm)
            is_spec = (not is_proj_echo) and (
                has_id_shape or (len(val) >= 2 and val not in _MD_GENERIC_EN_FRAME and aux not in _MD_GENERIC_EN_FRAME)
            )
            is_platform = (not has_id_shape) and (val in _MD_PLATFORM_EN or aux in _MD_PLATFORM_EN)
            unit_specs.append((kind, val, aux, is_spec, is_platform))
        else:
            if len(val) == 2:
                is_spec = val not in _MD_GENERIC_ZH
            else:
                mask = _md_zh_generic_mask(val)
                is_spec = (val not in _MD_GENERIC_ZH) and (not all(mask))
            unit_specs.append((kind, val, aux, is_spec, False))

    return {
        "q_norm": q_norm,
        "has_cjk": has_cjk,
        "cues": cues,
        "units": unit_specs,
        "spec_total": sum(1 for _, _, _, sp, _ in unit_specs if sp),
        "non_platform_spec_total": sum(1 for _, _, _, sp, plat in unit_specs if sp and not plat),
        "all_total": len(unit_specs),
    }


def _evaluate_md_card_salience(
    profile: dict[str, Any],
    card: MarkdownCard,
    *,
    raw_score: float | None = None,
) -> tuple[bool, float, bool]:
    """Return `(admitted, normalized_relevance_score, strong_match)` for a Markdown card."""
    q_norm: str = profile["q_norm"]
    has_cjk: bool = profile["has_cjk"]
    cues: list[str] = profile["cues"]
    units = profile["units"]
    spec_total: int = profile["spec_total"]
    non_platform_spec_total: int = profile["non_platform_spec_total"]
    all_total: int = profile["all_total"]

    prim_text = f"{card.title}\n{card.project or ''}\n{' '.join(card.tags)}"
    sec_text = f"{card.summary}\n{card.body}"
    prim_norm = normalize_text(prim_text)
    sec_norm = normalize_text(sec_text)
    all_norm = f"{prim_norm}\n{sec_norm}"
    prim_en = _md_en_tokens(prim_norm)
    all_en = prim_en | _md_en_tokens(sec_norm)

    has_cue_any = any(_md_ascii_bounded_in(c, all_norm) for c in cues)
    has_phrase_prim = len(q_norm) >= 2 and _md_ascii_bounded_in(q_norm, prim_norm)
    has_phrase_any = has_phrase_prim or (len(q_norm) >= 2 and _md_ascii_bounded_in(q_norm, sec_norm))

    spec_matched = 0.0
    spec_prim_matched = 0.0
    spec_non_platform_matched = 0.0
    exact_en_hits = 0
    all_matched = 0.0
    prim_matched = 0.0

    for kind, val, aux, is_spec, is_platform in units:
        p_val = 0.0
        a_val = 0.0
        if kind == "en":
            assert isinstance(aux, str)
            if _md_score_en(val, aux, prim_en):
                p_val = 1.0
                a_val = 1.0
                exact_en_hits += 1
            elif _md_score_en(val, aux, all_en):
                a_val = 1.0
                exact_en_hits += 1
        elif kind == "zh":
            assert isinstance(aux, tuple)
            p_r = _md_score_zh(val, aux, prim_norm)
            a_r = _md_score_zh(val, aux, all_norm)
            p_val = p_r
            a_val = max(p_r, a_r)
        else:
            if val in prim_norm:
                p_val = 1.0
                a_val = 1.0
            elif val in sec_norm:
                a_val = 0.7

        all_matched += a_val
        prim_matched += p_val
        if is_spec:
            spec_matched += a_val
            spec_prim_matched += p_val
            if not is_platform:
                spec_non_platform_matched += a_val

    spec_cov = (spec_matched / spec_total) if spec_total > 0 else (all_matched / max(1, all_total))
    all_cov = all_matched / max(1, all_total)
    rs = float(raw_score or 0.0)

    if has_cue_any or has_phrase_any:
        admitted = True
    elif has_cjk:
        if spec_total == 1:
            admitted = spec_matched >= 0.70
        elif spec_total >= 2:
            admitted = (
                (
                    spec_matched >= 1.25
                    and (non_platform_spec_total == 0 or spec_non_platform_matched >= 0.70)
                )
                or (
                    non_platform_spec_total == 1
                    and spec_non_platform_matched >= 0.80
                )
            )
        else:
            admitted = all_matched >= 1.0 and all_cov >= 0.50 and prim_matched >= 0.50
    else:
        # Pure English query: require >=1 exact EN content unit match and reject tiny tail noise.
        if spec_total > 0:
            admitted = (exact_en_hits >= 1 and spec_matched >= 1.0) and (
                rs >= 2.5 or spec_cov >= 0.20 or prim_matched >= 0.5
            )
        else:
            admitted = all_matched >= 1.0 and all_cov >= 0.50

    if not admitted:
        return False, 0.0, False

    raw_rel = (
        0.45 * min(1.0, spec_cov)
        + 0.25 * min(1.0, all_cov)
        + 0.20 * min(1.0, prim_matched / max(1.0, min(2.0, float(spec_total or all_total or 1))))
        + (0.35 if has_cue_any else 0.0)
        + (0.30 if has_phrase_any else 0.0)
    )
    rel_score = round(min(1.0, max(0.0, raw_rel)), 3)

    if has_cue_any or has_phrase_any:
        strong_match = True
    elif spec_total == 1:
        strong_match = bool(spec_matched >= 0.75 and (spec_prim_matched >= 0.50 or spec_matched >= 1.0))
    elif non_platform_spec_total == 1:
        strong_match = bool(
            spec_non_platform_matched >= 0.80
            and (spec_prim_matched >= 0.50 or spec_matched >= 1.25)
        )
    elif spec_total >= 2:
        strong_match = bool(
            spec_matched >= 1.50
            and (non_platform_spec_total == 0 or spec_non_platform_matched >= 0.75)
            and (spec_cov >= 0.35 or spec_prim_matched >= 1.0)
        )
    else:
        strong_match = bool(all_cov >= 0.75 and prim_matched >= 1.0)

    return True, rel_score, strong_match


def _card_to_recall_dict(
    card: MarkdownCard,
    *,
    score: float | None = None,
    relevance_score: float | None = None,
    strong_match: bool | None = None,
    max_body_chars: int = 600,
) -> dict[str, Any]:
    body_text = card.body or ""
    truncated = len(body_text) > max_body_chars
    clipped_body = (
        body_text[: max(40, max_body_chars - 1)].rstrip() + "…" if truncated else body_text
    )
    item: dict[str, Any] = {
        "id": card.id,
        "rel_path": card.rel_path,
        "title": card.title,
        "summary": card.summary,
        "body": clipped_body,
        "body_truncated": truncated,
        "kind": card.kind,
        "scope": card.scope,
        "project": card.project,
        "status": card.status,
        "as_of": card.as_of,
        "updated_at": card.updated_at,
        "tags": list(card.tags),
        "author": card.author,
        "evidence_ids": list(card.evidence_ids),
        "storage": "markdown-first",
    }
    if score is not None:
        item["score"] = round(float(score), 4)
    if relevance_score is not None:
        item["relevance_score"] = round(float(relevance_score), 3)
    if strong_match is not None:
        item["strong_match"] = bool(strong_match)
    return item


def _filter_l0_visible_cards(
    data_dir: Path | str,
    cards: list[MarkdownCard],
    *,
    conn: sqlite3.Connection | None = None,
) -> list[MarkdownCard]:
    """Drop cards whose cited L0 `evidence_ids` are passively expired, restricted, deleted, or ineligible."""
    if not cards:
        return cards
    cited_ids = {eid for c in cards for eid in (c.evidence_ids or ()) if eid}
    if not cited_ids:
        return cards
    if conn is not None:
        try:
            visible_ids = _visible_evidence_ids(conn, cited_ids)
        except sqlite3.Error:
            return [c for c in cards if not c.evidence_ids]
        return [
            c
            for c in cards
            if not c.evidence_ids or set(c.evidence_ids).issubset(visible_ids)
        ]
    db_path = Path(data_dir).expanduser() / "hub.sqlite3"
    if db_path.is_symlink():
        # Fail closed: symlinked DB cannot validate citations.
        return [c for c in cards if not c.evidence_ids]
    if not db_path.is_file():
        return cards
    try:
        with closing(
            sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        ) as ro_conn:
            ro_conn.row_factory = sqlite3.Row
            ro_conn.execute("PRAGMA query_only=ON")
            register_evidence_policy(ro_conn)
            visible_ids = _visible_evidence_ids(ro_conn, cited_ids)
    except (sqlite3.Error, OSError, ValueError):
        # Fail closed on cited cards when L0 DB exists but cannot be read.
        return [c for c in cards if not c.evidence_ids]
    return [
        c
        for c in cards
        if not c.evidence_ids or set(c.evidence_ids).issubset(visible_ids)
    ]


def load_active_markdown_cards(
    data_dir: Path | str,
    *,
    kind: str | set[str] | None = None,
    project: str | None = None,
    allow_local_only: bool = False,
    conn: sqlite3.Connection | None = None,
) -> list[MarkdownCard]:
    """Load canonical active, non-expired, visibility-checked Markdown cards from `<data_dir>/memory/`."""
    if not is_markdown_memory_active(data_dir):
        return []
    try:
        ms = MarkdownMemoryStore(memory_root_dir(data_dir))
        cards = ms.list_cards(
            project=project,
            kind=kind if isinstance(kind, str) else None,
            include_archived=False,
        )
    except (ValueError, OSError):
        return []
    kind_set = kind if isinstance(kind, set) else None
    active: list[MarkdownCard] = []
    for c in cards:
        if c.rel_path.startswith(f"{ARCHIVE_DIR}/") or c.status != "active":
            continue
        if _is_expired_date(c.expires_at):
            continue
        if kind_set is not None and c.kind not in kind_set:
            continue
        if not allow_local_only and str(c.privacy_tier or "").strip().lower() == "local_only":
            continue
        active.append(c)
    if not allow_local_only:
        active = _filter_l0_visible_cards(data_dir, active, conn=conn)
    return active


def recall_markdown_memory(
    data_dir: Path | str,
    *,
    query: str | None = None,
    project: str | None = None,
    scope: str = "auto",
    limit: int = 8,
    max_tokens: int = 1000,
) -> dict[str, Any]:
    """Read bounded durable memories, decisions, user profile, and project READMEs directly from `memory/`."""
    from .markdown_sync import estimate_text_tokens

    mem_dir = memory_root_dir(data_dir)
    if not is_markdown_memory_active(data_dir):
        return {}
    try:
        ms = MarkdownMemoryStore(mem_dir)
    except ValueError:
        return {}

    q_str = (query or "").strip()
    p_str = (project or "").strip() or None
    cap = max(1, min(int(limit), 20))
    fetch_cap = min(60, cap * 3)
    token_cap = max(32, int(max_tokens or 1000))
    char_budget = max(120, min(token_cap * 3, 12_000))
    per_card_cap = max(80, min(600, char_budget // max(2, min(cap, 6))))

    user_prof_card = ms.get_card("user/profile.md")
    if user_prof_card is not None and (
        user_prof_card.status != "active" or _is_expired_date(user_prof_card.expires_at)
    ):
        user_prof_card = None

    proj_readme_card: MarkdownCard | None = None
    if p_str:
        p_cards = ms.list_cards(project=p_str, kind="project")
        proj_readme_card = p_cards[0] if p_cards else None

    raw_cards: list[tuple[MarkdownCard, float | None, float | None, bool | None]] = []
    if q_str:
        md_q_profile = _prepare_md_query_profile(q_str, p_str)
        hits = ms.search(q_str, project=p_str, limit=fetch_cap, include_archived=False)
        cand_hits = list(hits)
        if p_str and len(cand_hits) < fetch_cap:
            seen_ids = {h.card.id for h in cand_hits}
            for h in ms.search(q_str, project=None, limit=fetch_cap, include_archived=False):
                if h.card.project is None and h.card.id not in seen_ids:
                    cand_hits.append(h)
                    seen_ids.add(h.card.id)
                    if len(cand_hits) >= fetch_cap:
                        break
        for h in cand_hits:
            admitted, rel_sc, is_strong = _evaluate_md_card_salience(
                md_q_profile,
                h.card,
                raw_score=h.score,
            )
            if admitted:
                raw_cards.append((h.card, h.score, rel_sc, is_strong))
        raw_cards.sort(
            key=lambda row: (
                -(1 if row[3] else 0),
                -float(row[2] or 0.0),
                -float(row[1] or 0.0),
                row[0].rel_path,
            )
        )
    elif p_str or scope == "project":
        raw_cards = [(c, None, None, None) for c in ms.list_cards(project=p_str)[:fetch_cap]]
    else:
        raw_cards = [(c, None, None, None) for c in ms.list_cards()[:fetch_cap]]

    all_project_cards = ms.list_cards(kind="project")

    # Single batched read-only L0 visibility/valid_until verification across all candidate cards.
    check_pool: list[MarkdownCard] = [c for c, _, _, _ in raw_cards]
    if user_prof_card is not None:
        check_pool.append(user_prof_card)
    if proj_readme_card is not None:
        check_pool.append(proj_readme_card)
    check_pool.extend(all_project_cards)
    allowed_keys = {
        (c.id, c.rel_path) for c in _filter_l0_visible_cards(data_dir, check_pool)
    }

    if user_prof_card is not None and (user_prof_card.id, user_prof_card.rel_path) not in allowed_keys:
        user_prof_card = None
    if proj_readme_card is not None and (proj_readme_card.id, proj_readme_card.rel_path) not in allowed_keys:
        proj_readme_card = None
    raw_cards = [
        (c, sc, rel_sc, is_strong)
        for c, sc, rel_sc, is_strong in raw_cards
        if (c.id, c.rel_path) in allowed_keys
    ][:cap]
    visible_project_cards = [
        c for c in all_project_cards if (c.id, c.rel_path) in allowed_keys
    ]

    used_chars = 0
    matched_cards: list[dict[str, Any]] = []
    for card, sc_val, rel_sc, is_strong in raw_cards:
        d = _card_to_recall_dict(
            card,
            score=sc_val,
            relevance_score=rel_sc,
            strong_match=is_strong,
            max_body_chars=per_card_cap,
        )
        cost = len(d["title"]) + len(d["body"]) + len(d["summary"]) + 80
        if matched_cards and used_chars + cost > char_budget:
            break
        matched_cards.append(d)
        used_chars += cost

    active_projects = [
        {
            "project": c.project,
            "title": c.title,
            "summary": c.summary,
            "rel_path": c.rel_path,
        }
        for c in visible_project_cards
    ][:20]

    profile_cap = max(80, min(800, char_budget // 3))
    payload: dict[str, Any] = {
        "layout": "plan-d-shallow",
        "root": str(ms.root),
        "memory_index_path": str(ms.toc_path),
        "cards": matched_cards,
        "projects": active_projects,
        "user_profile": (
            _card_to_recall_dict(user_prof_card, max_body_chars=profile_cap)
            if user_prof_card
            else None
        ),
        "project_readme": (
            _card_to_recall_dict(proj_readme_card, max_body_chars=profile_cap)
            if proj_readme_card
            else None
        ),
    }

    if q_str:
        payload["strong_match"] = any(bool(c.get("strong_match")) for c in payload["cards"])
        payload["relevance_score"] = round(
            max((float(c.get("relevance_score") or 0.0) for c in payload["cards"]), default=0.0),
            3,
        )

    def _payload_tokens() -> int:
        return estimate_text_tokens(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    # Enforce `max_tokens` strictly across the combined markdown payload.
    # Preserve `project_readme` ahead of tail cards when a specific project is requested.
    while _payload_tokens() > token_cap and payload["projects"]:
        payload["projects"].pop()
    if _payload_tokens() > token_cap and payload["user_profile"] is not None:
        payload["user_profile"] = None
    while _payload_tokens() > token_cap and len(payload["cards"]) > 1:
        payload["cards"].pop()
    if _payload_tokens() > token_cap and isinstance(payload.get("project_readme"), dict):
        pr = payload["project_readme"]
        if len(str(pr.get("body") or "")) > 80:
            pr["body"] = str(pr["body"])[:80].rstrip() + "…"
            pr["body_truncated"] = True
    if _payload_tokens() > token_cap and len(payload["cards"]) == 1:
        card0 = payload["cards"][0]
        if len(str(card0.get("body") or "")) > 60:
            card0["body"] = str(card0["body"])[:60].rstrip() + "…"
            card0["body_truncated"] = True
        if _payload_tokens() > token_cap:
            payload["cards"].pop()
    if _payload_tokens() > token_cap and payload["project_readme"] is not None:
        payload["project_readme"] = None
    if q_str:
        payload["strong_match"] = any(bool(c.get("strong_match")) for c in payload["cards"])
        payload["relevance_score"] = round(
            max((float(c.get("relevance_score") or 0.0) for c in payload["cards"]), default=0.0),
            3,
        )

    return redact_agent_payload(payload)


def remember_to_markdown(
    store: Any,
    *,
    title: str,
    body: str,
    kind: str = "preference",
    project: str | None = None,
    tags: list[str] | None = None,
    evidence_ids: list[str] | None = None,
    source_quote: str | None = None,
    replace_memory_id: str | None = None,
    author: str = "agent",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Write a durable memory directly into `<data_dir>/memory/` with L0 provenance & full safety checks."""
    from .store import HubStoreError

    clean_title = (title or "").strip()
    clean_body = (body or "").strip()
    if not clean_title or not clean_body:
        raise HubStoreError("Both `title` and `body` are required", 400)

    clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
    quote = (source_quote or "").strip() or None
    ev_ids = [str(e).strip() for e in (evidence_ids or []) if str(e).strip()]

    # Pre-validate ALL Markdown invariants BEFORE writing anything to L0 or disk (also runs in dry_run).
    try:
        _assert_no_secrets(clean_title, clean_body, *clean_tags)
        _assert_no_raw_ev_ids(clean_title, clean_body, *clean_tags)
    except ValueError as exc:
        raise HubStoreError(str(exc), 400) from exc

    if not ev_ids:
        if not quote:
            raise HubStoreError(
                "Provide either existing `evidence_ids` or the user's verbatim `source_quote` "
                "so Raw Memory can record an immutable L0 evidence entry.",
                400,
            )
        if detect_outbound_sensitive(quote):
            raise HubStoreError(
                "Blocked outbound sensitive/secret content in `source_quote`; store secrets in Vault instead.",
                403,
            )

    mem_dir = memory_root_dir(store.data_dir)
    try:
        ms = MarkdownMemoryStore(mem_dir)
    except ValueError as exc:
        raise HubStoreError(str(exc), 400) from exc

    replace_id = (replace_memory_id or "").strip() or None
    prev_card: MarkdownCard | None = None
    if replace_id:
        try:
            prev_card = ms.get_card(replace_id)
        except ValueError as exc:
            raise HubStoreError(f"Invalid replace_memory_id: {exc}", 400) from exc
        if prev_card is None:
            raise HubStoreError(f"Target memory card not found for replace_memory_id={replace_id!r}", 404)
        if prev_card.rel_path.startswith(f"{ARCHIVE_DIR}/") or prev_card.status != "active":
            raise HubStoreError(
                f"Cannot replace inactive or unreviewed card ({prev_card.status}): {replace_id}",
                409,
            )
        if prev_card.evidence_ids:
            with store._tx(False) as conn:
                if has_private_evidence(conn, prev_card.evidence_ids):
                    raise HubStoreError(
                        "Cannot replace a memory card whose underlying evidence is restricted or expired",
                        403,
                    )

    raw_proj = (project or "").strip() or None
    norm_proj: str | None = None
    if raw_proj:
        resolved = store.project_resolver.resolve_scope(raw_proj)
        cand_proj = resolved or raw_proj
        try:
            norm_proj = _safe_project_slug(cand_proj)
        except ValueError as exc:
            raise HubStoreError(str(exc), 400) from exc
    elif prev_card is not None and prev_card.project:
        try:
            norm_proj = _safe_project_slug(prev_card.project)
        except ValueError:
            norm_proj = None

    if ev_ids:
        with store._tx(False) as conn:
            if has_private_evidence(conn, ev_ids):
                raise HubStoreError(
                    "One or more evidence_ids are missing, restricted (local_only), expired, or vault-reserved",
                    403,
                )
            refs = set(ev_ids)
            if review_bound_sources(conn, refs):
                raise HubStoreError("Use fresh evidence to revise a reviewed source", 409)
            notes = spoken_notes(conn, refs)
            if replace_id and notes:
                raise HubStoreError(
                    "Replacing a memory from automatic voice requires owner confirmation",
                    409,
                )
            if notes and unconfirmed_words(notes, ev_ids, clean_body):
                raise HubStoreError("Voice memory must match the reviewed utterance", 409)
            if date_conflicts(conn, [(ev_ids, clean_title, clean_body)]):
                raise HubStoreError("Memory date is not supported by the recording", 409)

    # Pre-write similarity search across active Markdown cards
    hits = ms.search(f"{clean_title} {clean_body}", project=norm_proj, limit=5)
    similar_existing = [
        {
            "id": h.card.id,
            "rel_path": h.card.rel_path,
            "title": h.card.title,
            "summary": h.card.summary,
            "kind": h.card.kind,
            "project": h.card.project,
            "score": h.score,
        }
        for h in hits
        if h.card.id != replace_id and h.score >= 3.0
    ][:4]

    kind_map = {
        "procedure": "workflow",
        "entity": "fact",
        "episode_note": "fact",
    }
    norm_kind = kind_map.get((kind or "preference").strip().lower(), (kind or "preference").strip().lower())
    if norm_kind not in VALID_KINDS:
        norm_kind = "manual"

    conflict_hint = (
        "Found potentially overlapping existing Markdown cards in `similar_existing`. "
        "Pass `replace_memory_id=<id>` to supersede and archive the outdated card."
        if similar_existing
        else ""
    )

    if dry_run:
        would_save: dict[str, Any] = {
            "title": clean_title,
            "body": clean_body,
            "kind": norm_kind,
            "project": norm_proj,
            "scope": "project" if norm_proj else "global",
            "tags": clean_tags,
            "evidence_ids": ev_ids,
            "source_quote": quote,
            "replace_memory_id": replace_id,
        }
        if prev_card is not None and prev_card.expires_at:
            would_save["expires_at"] = prev_card.expires_at
        return redact_agent_payload(
            {
                "dry_run": True,
                "storage": "markdown-first",
                "would_save": would_save,
                "similar_existing": similar_existing,
                "conflict_hint": conflict_hint,
            }
        )

    auto_ev_id: str | None = None
    with store._memory_change():
        if not ev_ids:
            assert quote is not None
            quote_hash = hashlib.sha256(
                f"{norm_proj or 'global'}|{clean_title}|{quote}".encode("utf-8", errors="ignore")
            ).hexdigest()[:20]
            ingested = store.ingest_event(
                RawEventIn(
                    source="notes.manual",
                    kind="agent_memory_quote",
                    t_start=now_ms(),
                    actor="self",
                    project=norm_proj,
                    content={"title": clean_title[:160], "text": quote},
                    provenance={"connector": "mcp-remember", "source_id": f"quote-{quote_hash}"},
                    privacy={"tier": "shareable"},
                )
            )
            auto_ev_id = str(ingested["event"]["id"])
            with store._tx(False) as conn:
                if has_private_evidence(conn, [auto_ev_id]):
                    # Privacy policy locked the quote to local_only — roll back & reject.
                    with contextlib.suppress(Exception):
                        store.delete_raw(auto_ev_id)
                    raise HubStoreError(
                        "Source quote was restricted to local_only by privacy rules and cannot be saved to shared memory.",
                        403,
                    )
            ev_ids = [auto_ev_id]

        try:
            upsert_kwargs: dict[str, Any] = {
                "title": clean_title,
                "body": clean_body,
                "kind": norm_kind,
                "scope": "project" if norm_proj else "global",
                "project": norm_proj,
                "tags": clean_tags,
                "author": author or "agent",
                "evidence_ids": ev_ids,
                "supersedes": replace_id,
                "reindex": True,
            }
            if prev_card is not None and prev_card.expires_at:
                upsert_kwargs["expires_at"] = prev_card.expires_at
            saved = ms.upsert_card(**upsert_kwargs)
        except ValueError as exc:
            if auto_ev_id:
                with contextlib.suppress(Exception):
                    store.delete_raw(auto_ev_id)
            raise HubStoreError(str(exc), 400) from exc

    replaced_id: str | None = None
    if replace_id:
        old_card = ms.get_card(replace_id)
        if old_card is not None and old_card.rel_path.startswith(f"{ARCHIVE_DIR}/"):
            replaced_id = old_card.id

    similar_other = [m for m in similar_existing if m["id"] != saved.id]
    return redact_agent_payload(
        {
            "memory": saved.to_dict(),
            "rel_path": saved.rel_path,
            "memory_file": str(ms.root / saved.rel_path),
            "auto_created_evidence_id": auto_ev_id,
            "replaced_memory_id": replaced_id,
            "similar_existing": similar_other,
            "conflict_hint": conflict_hint if similar_other else "",
            "storage": "markdown-first",
        }
    )


def expand_markdown_card(
    store: Any | None,
    item_id: str,
    *,
    data_dir: Path | str | None = None,
    limit: int = 4000,
    context_before: int = 1,
    context_after: int = 1,
) -> dict[str, Any] | None:
    """Drill down from a Markdown card ID or rel_path into full Markdown + verified L0 evidence."""
    from .store import HubStoreError

    root = data_dir if data_dir is not None else (store.data_dir if store is not None else None)
    if root is None or not is_markdown_memory_active(root):
        return None
    ms = MarkdownMemoryStore(memory_root_dir(root))
    try:
        card = ms.get_card(item_id)
    except ValueError:
        return None
    if card is None:
        return None

    # Block unreviewed or expired cards in agent expand mode.
    if card.status == "needs_review" or _is_expired_date(card.expires_at):
        raise HubStoreError(
            "Markdown card is pending review or expired and cannot be expanded in agent mode",
            403,
        )

    # Verify all cited L0 evidence IDs are currently shareable, non-vault, non-deleted, and non-expired.
    if store is not None and card.evidence_ids:
        with store._tx(False) as conn:
            if has_private_evidence(conn, card.evidence_ids):
                raise HubStoreError(
                    "Record is privacy-protected or expired and cannot be expanded in agent mode",
                    403,
                )

    resolved_evidence: list[dict[str, Any]] = []
    if store is not None:
        for eid in card.evidence_ids[:8]:
            with contextlib.suppress(Exception):
                ev_res = store.expand(
                    eid,
                    kind="raw",
                    level="raw",
                    offset=0,
                    limit=min(limit, 2000),
                    agent=True,
                )
                rec = ev_res.get("record")
                if isinstance(rec, dict) and (
                    not ordinary_source(rec.get("source"))
                    or str(rec.get("privacy_tier") or "").strip().lower() == "local_only"
                ):
                    continue
                if context_before > 0 or context_after > 0:
                    with contextlib.suppress(Exception):
                        ev_res["exchange_window"] = store.get_evidence_context_window(
                            eid, before=context_before, after=context_after, agent=True
                        )
                resolved_evidence.append(ev_res)

    return redact_agent_payload(
        {
            "kind": "markdown_card",
            "storage": "markdown-first",
            "record": card.to_dict(),
            "rel_path": card.rel_path,
            "memory_file": str(ms.root / card.rel_path),
            "evidence_ids": list(card.evidence_ids),
            "evidence": resolved_evidence,
        }
    )


def sync_l0_withdrawal_to_markdown(
    data_dir: Path | str,
    raw_ids: set[str] | list[str],
) -> dict[str, Any] | None:
    """Explicitly propagate L0 withdrawals into `<data_dir>/memory/` (never silently suppresses errors)."""
    if not raw_ids or not is_markdown_memory_active(data_dir):
        return None
    return MarkdownMemoryStore(memory_root_dir(data_dir)).withdraw_evidence(raw_ids)


def _map_sqlite_memory_kind(raw_kind: str | None) -> str:
    k = (raw_kind or "fact").strip().lower()
    kind_map = {
        "procedure": "workflow",
        "entity": "fact",
        "episode_note": "fact",
    }
    mapped = kind_map.get(k, k)
    return mapped if mapped in VALID_KINDS else "fact"


def sync_sqlite_to_markdown_memory(store: Any) -> list[str]:
    """Mirror active SQLite L3 memories/decisions/profiles & retractions into `<data_dir>/memory/`.

    Guarantees:
    - Idempotent by source ID (`mem_*`, `dec_*`, `user/profile.md`, `projects/<slug>/README.md`).
    - Preserves external on-disk user edits (manifest `sha256` check) and user archives/deletes.
    - Never mirrors `local_only`, `needs_review`, expired, decayed, retracted, or withdrawn items.
    - Propagates SQLite deletions, expiries, decays, retractions, supersessions, and privacy
      downgrades into `<data_dir>/memory/archive/` (scrubbing body on privacy restriction).
    - Fails closed on corrupt/symlinked manifest without mutating disk.
    """
    if store.read_only or store.in_memory or not is_markdown_memory_active(store.data_dir):
        return []

    ms = MarkdownMemoryStore(memory_root_dir(store.data_dir))
    # Fail-closed manifest probe BEFORE querying SQLite so corrupt manifests never get touched.
    pre_manifest = ms.load_manifest()
    pre_active_cards = [
        c
        for c in ms._scan_all_cards(include_archived=False, manifest=pre_manifest)
        if c.status == "active" and not c.rel_path.startswith(f"{ARCHIVE_DIR}/")
    ]
    tracked_mem_ids = [c.id for c in pre_active_cards if c.id.startswith("mem_")]
    tracked_dec_ids = [c.id for c in pre_active_cards if c.id.startswith("dec_")]

    now = now_ms()
    active_memories: list[dict[str, Any]] = []
    active_decisions: list[dict[str, Any]] = []
    lookup_only: set[str] = set()
    sql_mem_states: dict[str, dict[str, Any]] = {}
    sql_dec_states: dict[str, dict[str, Any]] = {}
    user_profile: dict[str, Any] | None = None
    project_profiles: list[dict[str, Any]] = []

    with store._tx(False) as conn:
        m_cols = store._memory_columns(conn)
        mem_where = [
            "deleted=0",
            "needs_review=0",
            "privacy_tier != 'local_only'",
            evidence_sql("memory", at_ms=now),
        ]
        mem_params: list[Any] = []
        if "decayed" in m_cols:
            mem_where.append("COALESCE(decayed, 0) = 0")
        if "expires_at" in m_cols:
            mem_where.append("(expires_at IS NULL OR expires_at > ?)")
            mem_params.append(now)
        proc_order = "COALESCE(procedural, 0) DESC, " if "procedural" in m_cols else ""
        active_memories = [
            store._memory_dict(conn, r)
            for r in conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(mem_where)} ORDER BY {proc_order}updated_at DESC LIMIT 500",
                mem_params,
            ).fetchall()
        ]
        active_decisions = [
            store._decision_dict(conn, r)
            for r in conn.execute(
                f"""SELECT * FROM decisions
                    WHERE status='active' AND privacy_tier != 'local_only'
                      AND {evidence_sql('decision', at_ms=now)}
                    ORDER BY valid_at DESC LIMIT 300"""
            ).fetchall()
        ]
        lookup_only = lookup_only_ids(conn, active_memories + active_decisions)

        if tracked_mem_ids:
            decayed_sel = "COALESCE(decayed, 0) AS decayed" if "decayed" in m_cols else "0 AS decayed"
            decay_reason_sel = (
                "COALESCE(decay_reason, '') AS decay_reason"
                if "decay_reason" in m_cols
                else "'' AS decay_reason"
            )
            exp_sel = "expires_at" if "expires_at" in m_cols else "NULL AS expires_at"
            for r in conn.execute(
                f"""SELECT id, deleted, needs_review, privacy_tier, revision,
                           {decayed_sel}, {decay_reason_sel}, {exp_sel},
                           CASE WHEN {evidence_sql('memory', at_ms=now)} THEN 1 ELSE 0 END AS visible
                    FROM memories
                    WHERE id IN (SELECT value FROM json_each(?))""",
                (json.dumps(sorted(set(tracked_mem_ids))),),
            ).fetchall():
                sql_mem_states[str(r["id"])] = {
                    "deleted": bool(r["deleted"]),
                    "needs_review": bool(r["needs_review"]),
                    "privacy_tier": str(r["privacy_tier"] or "local_only"),
                    "revision": int(r["revision"] or 1),
                    "decayed": bool(r["decayed"]),
                    "decay_reason": str(r["decay_reason"] or ""),
                    "expires_at": r["expires_at"],
                    "visible": bool(r["visible"]),
                }

        if tracked_dec_ids:
            for r in conn.execute(
                f"""SELECT id, status, superseded_by, privacy_tier, revision,
                           CASE WHEN {evidence_sql('decision', at_ms=now)} THEN 1 ELSE 0 END AS visible
                    FROM decisions
                    WHERE id IN (SELECT value FROM json_each(?))""",
                (json.dumps(sorted(set(tracked_dec_ids))),),
            ).fetchall():
                sql_dec_states[str(r["id"])] = {
                    "status": str(r["status"] or ""),
                    "superseded_by": str(r["superseded_by"] or "") or None,
                    "privacy_tier": str(r["privacy_tier"] or "local_only"),
                    "revision": int(r["revision"] or 1),
                    "visible": bool(r["visible"]),
                }

        user_profile = _load_user_profile_from_conn(conn)

    project_profiles = store.list_project_profiles(agent=True)

    touched: list[str] = []
    manifest_dirty = False

    with ms._writer_lock():
        manifest = ms.load_manifest()
        all_cards = ms._scan_all_cards(include_archived=True, manifest=manifest)
        cards_by_id: dict[str, MarkdownCard] = {c.id: c for c in all_cards}
        cards_by_rel: dict[str, MarkdownCard] = {c.rel_path: c for c in all_cards}
        deleted_ids: set[str] = set(manifest.get("deleted_ids") or [])

        # 1. Propagate SQLite deletions, retractions, supersessions, expiries & privacy downgrades.
        for card in list(all_cards):
            if card.rel_path.startswith(f"{ARCHIVE_DIR}/") or card.status != "active":
                continue
            if card.id in sql_mem_states:
                st = sql_mem_states[card.id]
                new_status: str | None = None
                reason = ""
                scrub = False
                if st["privacy_tier"] == "local_only" or not st["visible"]:
                    new_status = "retracted"
                    reason = "Privacy restricted or evidence withdrawn"
                    scrub = True
                elif st["deleted"]:
                    new_status = "archived"
                    reason = "Deleted in Hub"
                elif st["decayed"] or (st["expires_at"] is not None and int(st["expires_at"]) <= now):
                    is_ttl = st["decay_reason"] == "ttl_expired" or (
                        st["expires_at"] is not None and int(st["expires_at"]) <= now
                    )
                    new_status = "expired" if is_ttl else "archived"
                    reason = "TTL expired" if is_ttl else "Decayed by lifecycle sweep"
                elif st["needs_review"]:
                    new_status = "archived"
                    reason = "Returned to review"
                if new_status is not None:
                    moved = ms._move_to_archive_locked(
                        manifest,
                        card,
                        new_status=new_status,
                        reason=reason,
                        scrub_body=scrub,
                    )
                    entry = manifest["entries"].get(moved.rel_path)
                    if isinstance(entry, dict):
                        entry["sqlite_mirror"] = True
                        entry["sqlite_revision"] = st["revision"]
                    cards_by_id[moved.id] = moved
                    cards_by_rel.pop(card.rel_path, None)
                    cards_by_rel[moved.rel_path] = moved
                    touched.append(moved.rel_path)
                    manifest_dirty = True
            elif card.id in sql_dec_states:
                st = sql_dec_states[card.id]
                new_status = None
                reason = ""
                sup_by: str | None = None
                scrub = False
                if st["privacy_tier"] == "local_only" or not st["visible"]:
                    new_status = "retracted"
                    reason = "Privacy restricted or evidence withdrawn"
                    scrub = True
                elif st["status"] == "retracted":
                    new_status = "retracted"
                    reason = "Decision retracted"
                elif st["status"] == "superseded":
                    new_status = "superseded"
                    sup_by = st["superseded_by"]
                if new_status is not None:
                    moved = ms._move_to_archive_locked(
                        manifest,
                        card,
                        new_status=new_status,
                        superseded_by=sup_by,
                        reason=reason,
                        scrub_body=scrub,
                    )
                    entry = manifest["entries"].get(moved.rel_path)
                    if isinstance(entry, dict):
                        entry["sqlite_mirror"] = True
                        entry["sqlite_revision"] = st["revision"]
                    cards_by_id[moved.id] = moved
                    cards_by_rel.pop(card.rel_path, None)
                    cards_by_rel[moved.rel_path] = moved
                    touched.append(moved.rel_path)
                    manifest_dirty = True

        def _write_mirrored_card(
            *,
            card_id: str,
            raw_title: str,
            raw_body: str,
            kind: str,
            project: str | None,
            as_of: str,
            expires_at: str | None,
            tags: list[str],
            author: str,
            evidence_ids: list[str],
            privacy_tier: str,
            preload_in_toc: bool,
            sqlite_rev: int,
            explicit_rel_path: str | None = None,
            extra_meta: dict[str, Any] | None = None,
        ) -> None:
            nonlocal manifest_dirty
            if card_id in deleted_ids:
                return
            existing = cards_by_id.get(card_id)
            if existing is None and explicit_rel_path is not None:
                existing = cards_by_rel.get(explicit_rel_path)
            if existing is not None:
                entry = (manifest.get("entries") or {}).get(existing.rel_path) or {}
                if existing.rel_path.startswith(f"{ARCHIVE_DIR}/") or existing.status in INACTIVE_STATUSES:
                    # Never resurrect cards archived directly by the owner; only restore when
                    # SQLite mirror previously archived it and SQLite explicitly bumped revision.
                    if not (
                        entry.get("sqlite_mirror") is True
                        and sqlite_rev > int(entry.get("sqlite_revision") or 0)
                    ):
                        return
                else:
                    # Preserve non-mirrored user files and externally edited mirrored files.
                    if explicit_rel_path is not None and entry.get("sqlite_mirror") is not True:
                        return
                    recorded_sha = entry.get("sqlite_mirror_sha256") or entry.get("sha256")
                    if recorded_sha and existing.sha256 != recorded_sha:
                        return
                    if (
                        entry.get("sqlite_mirror") is True
                        and int(entry.get("sqlite_revision") or 0) == sqlite_rev
                        and bool(entry.get("preload_in_toc", True)) == bool(preload_in_toc)
                    ):
                        return

            clean_title = _sanitize_migrated_text(raw_title)
            clean_body = _sanitize_migrated_text(raw_body)
            if not clean_title or not clean_body:
                return
            clean_tags = [
                _sanitize_migrated_text(str(t))
                for t in tags
                if _sanitize_migrated_text(str(t))
            ][:12]
            norm_proj = _migrate_project_slug(project) if project else None
            norm_scope = "project" if norm_proj else "global"
            eff_tier = "redacted" if privacy_tier == "redacted" else "shareable"
            eff_evs = list(dict.fromkeys(str(e).strip() for e in evidence_ids if str(e).strip()))

            if (
                existing is not None
                and explicit_rel_path is None
                and not existing.rel_path.startswith(f"{ARCHIVE_DIR}/")
            ):
                target_rel = existing.rel_path
            else:
                target_rel = ms._allocate_rel_path(
                    kind=kind,
                    scope=norm_scope,
                    project=norm_proj,
                    title=clean_title,
                    explicit_rel_path=explicit_rel_path,
                    existing_id=card_id,
                )
            try:
                target_rel, target_file = ms._resolve_safe_rel(target_rel)
            except ValueError:
                return

            card = MarkdownCard(
                id=card_id,
                rel_path=target_rel,
                title=clean_title[:200],
                body=clean_body,
                kind=kind,
                scope=norm_scope,
                project=norm_proj,
                status="active",
                as_of=(as_of or _today_iso())[:10],
                updated_at=_now_iso(),
                expires_at=expires_at[:10] if expires_at else None,
                summary=_one_line(clean_body.splitlines()[0], 110),
                tags=clean_tags,
                author=(author or "autodream").strip(),
                evidence_ids=eff_evs,
                privacy_tier=eff_tier,
                preload_in_toc=bool(preload_in_toc),
            )
            rendered = _render_card_markdown(card)
            try:
                _assert_no_secrets(rendered)
                _assert_no_raw_ev_ids(rendered)
            except ValueError:
                return
            card.sha256 = _sha256_text(rendered)

            from .atomic_io import atomic_write_text

            atomic_write_text(target_file, rendered, mode=0o600)
            if existing is not None and existing.rel_path != target_rel:
                old_p = ms.root / existing.rel_path
                if old_p.is_file() and not old_p.is_symlink():
                    old_p.unlink()
                manifest["entries"].pop(existing.rel_path, None)
                cards_by_rel.pop(existing.rel_path, None)

            m_entry = _manifest_entry_for_card(card)
            m_entry["sqlite_mirror"] = True
            m_entry["sqlite_revision"] = int(sqlite_rev)
            m_entry["sqlite_mirror_sha256"] = card.sha256
            if extra_meta:
                m_entry.update(extra_meta)
            manifest["entries"][target_rel] = m_entry
            cards_by_id[card.id] = card
            cards_by_rel[target_rel] = card
            touched.append(target_rel)
            manifest_dirty = True

        # 2. Mirror active visible SQLite memories & decisions.
        for mem in active_memories:
            mid = str(mem["id"])
            exp_iso = _ms_to_date(mem["expires_at"]) if mem.get("expires_at") else None
            _write_mirrored_card(
                card_id=mid,
                raw_title=str(mem.get("title") or ""),
                raw_body=str(mem.get("body") or ""),
                kind=_map_sqlite_memory_kind(mem.get("kind")),
                project=mem.get("project"),
                as_of=_ms_to_date(mem.get("created_at") or mem.get("updated_at")),
                expires_at=exp_iso,
                tags=list(mem.get("tags") or []),
                author=str(mem.get("curated_by") or mem.get("origin") or "autodream"),
                evidence_ids=list(mem.get("evidence_ids") or []),
                privacy_tier=str(mem.get("privacy_tier") or "shareable"),
                preload_in_toc=mid not in lookup_only,
                sqlite_rev=int(mem.get("revision") or 1),
            )

        for dec in active_decisions:
            did = str(dec["id"])
            _write_mirrored_card(
                card_id=did,
                raw_title=str(dec.get("topic") or ""),
                raw_body=str(dec.get("statement") or ""),
                kind="decision",
                project=dec.get("project"),
                as_of=_ms_to_date(dec.get("valid_at") or dec.get("created_at")),
                expires_at=None,
                tags=[],
                author=str(dec.get("curated_by") or "autodream"),
                evidence_ids=list(dec.get("evidence_ids") or []),
                privacy_tier=str(dec.get("privacy_tier") or "shareable"),
                preload_in_toc=did not in lookup_only,
                sqlite_rev=int(dec.get("revision") or 1),
            )

        # 3. Mirror visible SQLite user_profile & project_profiles without clobbering user edits.
        if user_profile is not None:
            traits = [
                _sanitize_migrated_text(str(t))
                for t in (user_profile.get("static_traits") or [])
                if _sanitize_migrated_text(str(t))
            ]
            focus_lines: list[str] = []
            for f in user_profile.get("dynamic_focus") or []:
                if not isinstance(f, dict):
                    continue
                ftopic = _sanitize_migrated_text(str(f.get("topic") or f.get("summary") or ""))
                fproj = _migrate_project_slug(f.get("project")) if f.get("project") else None
                if ftopic:
                    prefix = f"[{fproj}] " if fproj else ""
                    focus_lines.append(f"- {prefix}{ftopic}")
            body_parts: list[str] = []
            if traits:
                body_parts.extend(["## Standing Traits & Preferences", "", *[f"- {_format_bullet_body(t)}" for t in traits]])
            if focus_lines:
                if body_parts:
                    body_parts.append("")
                body_parts.extend(["## Current Focus", "", *focus_lines])
            if body_parts:
                up_body = "\n".join(body_parts).strip()
                up_rev = int(hashlib.sha256(up_body.encode("utf-8")).hexdigest()[:8], 16)
                _write_mirrored_card(
                    card_id="user_profile_self",
                    raw_title="User Profile",
                    raw_body=up_body,
                    kind="user_profile",
                    project=None,
                    as_of=_today_iso(),
                    expires_at=None,
                    tags=[],
                    author="autodream",
                    evidence_ids=list(user_profile.get("evidence_ids") or []),
                    privacy_tier="shareable",
                    preload_in_toc=True,
                    sqlite_rev=up_rev,
                    explicit_rel_path="user/profile.md",
                )

        for pp in project_profiles:
            pslug = _migrate_project_slug(pp.get("project"))
            if not pslug:
                continue
            disp = _sanitize_migrated_text(str(pp.get("display_name") or pslug)) or pslug
            summary = _sanitize_migrated_text(str(pp.get("summary") or "")) or f"Project workspace for {disp}."
            p_parts = [f"# {disp}", "", summary]
            tech = [
                _sanitize_migrated_text(str(n))
                for n in (pp.get("tech_notes") or [])
                if _sanitize_migrated_text(str(n))
            ]
            if tech:
                p_parts.extend(["", "## Technical Notes", "", *[f"- {_format_bullet_body(n)}" for n in tech]])
            p_body = "\n".join(p_parts).strip()
            pp_rev = int(pp.get("updated_at") or 1)
            _write_mirrored_card(
                card_id=f"proj_{pslug}",
                raw_title=disp,
                raw_body=p_body,
                kind="project",
                project=pslug,
                as_of=_ms_to_date(pp.get("updated_at")),
                expires_at=None,
                tags=[],
                author=str(pp.get("updated_by") or "autodream"),
                evidence_ids=list(pp.get("evidence_ids") or []),
                privacy_tier="shareable",
                preload_in_toc=True,
                sqlite_rev=pp_rev,
                explicit_rel_path=f"projects/{pslug}/README.md",
            )

        if manifest_dirty:
            ms._save_manifest(manifest)
        ms._reindex_toc_locked(manifest)

    return ["MEMORY.md", *touched]
