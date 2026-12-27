"""Markdown-First Consumer Bridge (Phase 2 · REC-306).

Connects all Raw Memory consumers (`hook-context`, CLI `recall`/`remember`/`expand`, MCP
`recall_memory`/`remember`/`expand_evidence`/`consolidate_memory`, and atomic L0 withdrawal
queue) directly to `<data_dir>/memory/` (`plan-d-shallow`) as the single source of truth.

Design guarantees:
- File-only hook reads for uncited notes. Cited cards require current, read-only source checks.
- Strict outbound redaction (`redact_sensitive_text` / `redact_agent_payload`) on every
  agent-facing read and write response, even for externally edited plain-Markdown files.
- Strict L0 provenance, privacy, and voice-review enforcement on `remember`: pre-validates
  all Markdown invariants before ingesting `source_quote`, rejects `local_only`/secret quotes,
  and validates `replace_memory_id` targets atomically.
- Bounded token budgets on `recall_markdown_memory` and `render_markdown_hook_context`.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import logging
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .evidence_visibility import (
    _visible_evidence_ids,
    citation_reason_sql,
    evidence_sql,
    has_private_evidence,
    lookup_only_ids,
    ordinary_source,
    register_evidence_policy,
)
from .md_memory import (
    ARCHIVE_DIR,
    INACTIVE_STATUSES,
    MEMORY_TOC_MAX_LINES,
    VALID_KINDS,
    MarkdownCard,
    MarkdownMemoryStore,
    _assert_no_raw_ev_ids,
    _assert_no_secrets,
    _dedupe_norm,
    _extract_markdown_section_bullets,
    _format_bullet_body,
    _is_local_only_card,
    _load_user_profile_from_conn,
    _manifest_entry_for_card,
    _migrate_project_slug,
    _ms_to_date,
    _norm_project_key,
    _now_iso,
    _one_line,
    _render_card_markdown,
    _render_project_readme_body,
    _render_user_profile_body,
    _safe_project_slug,
    _sanitize_migrated_text,
    _sha256_text,
    _today_iso,
    manifest_evidence_matches,
    toc_rows_digest,
)
from .memory_layout import (
    is_markdown_memory_active,
    markdown_memory_unavailable,
    markdown_withdrawal_pending,
    memory_root_dir,
)
from .models import RawEventIn, now_ms
from .overview_query import Overview, parse_overview, project_heading
from .privacy import detect_outbound_sensitive, redact_agent_payload, redact_sensitive_text
from .project_resolver import normalize_project_slug
from .speaker_review import spoken_notes, unconfirmed_words
from .tokenizer import _WORD_RUN, _en_stem, extract_salient_query_units, normalize_text
from .voice_calendar import MemoryDateClaim, date_conflicts

logger = logging.getLogger(__name__)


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


def _generated_index_stale(ms: MarkdownMemoryStore, text: str) -> bool:
    """Check linked files and current evidence without walking the whole library."""
    if not ms.toc_path.is_file() or f'as_of: "{_today_iso()}"' not in text[:200]:
        return True
    stamp = ms.toc_path.stat().st_mtime_ns
    if ms.manifest_path.is_file() and ms.manifest_path.stat().st_mtime_ns > stamp:
        return True
    manifest = ms.load_manifest()
    if manifest.get("toc_rows_sha256") != toc_rows_digest(text):
        return True
    entries = manifest["entries"]
    cited_ids: set[str] = set()
    for rel in re.findall(r"^- \[[^\]]*\]\((.+?\.md)\) — ", text, flags=re.M):
        rel = unquote(rel)
        _, path = ms._resolve_safe_rel(rel)
        if not path.is_file() or path.stat().st_mtime_ns > stamp:
            return True
        info = entries.get(rel)
        if not isinstance(info, dict) or info.get("privacy_tier", "shareable") not in ("shareable", "redacted"):
            return True
        # The generated index is a navigation aid, never a receipt for source
        # access. A cited summary can outlive its source or travel without it.
        if not manifest_evidence_matches(info):
            return True
        if info.get("status") != "active" or not info.get("preload_in_toc", True):
            return True
        # A restored file can have an older mtime than a different local
        # manifest at the same path. Do not reuse a receipt for other bytes.
        if info.get("sha256") != hashlib.sha256(path.read_bytes()).hexdigest():
            return True
        cited_ids.update(info["evidence_ids"])
        if "next_expiry_ms" not in info:
            # Older generated indexes did not track in-day deadlines for native cards.
            # Re-render in memory until the owner's next normal reindex updates the receipt.
            return True
        for field in ("next_expiry_ms", "sqlite_expires_at_ms"):
            expires = info.get(field)
            if expires is not None and (type(expires) is not int or expires <= now_ms()):
                return True
    return bool(cited_ids and cited_ids != _current_citations(ms.root.parent, cited_ids, timeout=0.25))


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
    """Serve an index with currently visible references, checking only cited sources."""
    mem_dir = memory_root_dir(data_dir)
    if (not is_markdown_memory_active(data_dir) or markdown_memory_unavailable(data_dir)
            or markdown_withdrawal_pending(data_dir)):
        return ""
    try:
        ms = MarkdownMemoryStore(mem_dir)
        toc_path = ms.toc_path
        if toc_path.is_symlink():
            return ""
        toc_text = toc_path.read_text(encoding="utf-8", errors="replace") if toc_path.is_file() else None
    except (ValueError, OSError):
        return ""

    eff_project = (project or "").strip() or None
    if eff_project is None and (cwd is not None or auto_project):
        target_cwd = Path(cwd) if cwd is not None else Path.cwd()
        eff_project = _infer_md_project_from_cwd(ms, target_cwd)

    # Use the same visible set for the index and project block. Never rewrite
    # the owner's files on SessionStart. Plain owner-authored indexes still work.
    visible: list[MarkdownCard] = []
    try:
        rebuild = toc_text is None or (
            "type: memory_index" in toc_text[:200] and (bool(eff_project) or _generated_index_stale(ms, toc_text))
        )
        if rebuild or eff_project:
            visible = _filter_l0_visible_cards(data_dir, ms.list_cards(), timeout=0.25)
        if rebuild:
            toc_text = ms.render_memory_toc(project=eff_project, max_lines=max_lines, cards=visible)
    except (ValueError, OSError):
        return ""

    proj_block_lines: list[str] = []
    if eff_project:
        proj_cards = [c for c in visible if c.kind == "project" and c.project and c.for_project(eff_project)]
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
    toc_lines = (toc_text or "").rstrip().splitlines()
    if proj_block_lines:
        reserve = len(proj_block_lines)
        base_cap = max(6, eff_lines - reserve)
        combined = "\n".join([*toc_lines[:base_cap], *proj_block_lines])
    else:
        combined = "\n".join(toc_lines)

    # Always redact outbound text so accidental external secret edits never enter agent prompts.
    safe_text, _ = redact_sensitive_text(combined)
    if markdown_withdrawal_pending(data_dir) or markdown_memory_unavailable(data_dir):
        return ""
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


def _current_citations(
    data_dir: Path | str,
    cited_ids: set[str],
    *,
    conn: sqlite3.Connection | None = None,
    timeout: float = 5,
) -> set[str]:
    """Check only the requested references. Never create or migrate a missing library."""
    if not cited_ids:
        return set()
    if conn is not None:
        try:
            return _visible_evidence_ids(conn, cited_ids)
        except sqlite3.Error:
            return set()
    db_path = Path(data_dir).expanduser() / "hub.sqlite3"
    if db_path.is_symlink() or not db_path.is_file():
        # A restore containing only Markdown cannot establish cited evidence.
        # Independent owner notes remain portable with no database at all.
        return set()
    try:
        with closing(
            sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
        ) as ro_conn:
            ro_conn.row_factory = sqlite3.Row
            ro_conn.execute("PRAGMA query_only=ON")
            register_evidence_policy(ro_conn)
            return _visible_evidence_ids(ro_conn, cited_ids)
    except (sqlite3.Error, OSError, ValueError):
        return set()


def _filter_l0_visible_cards(
    data_dir: Path | str,
    cards: list[MarkdownCard],
    *,
    conn: sqlite3.Connection | None = None,
    timeout: float = 5,
) -> list[MarkdownCard]:
    """Every citation must still be eligible. Independent Markdown requires no database."""
    bound = [c for c in cards if not c.binding_missing]
    cited_ids = {eid for c in bound for eid in c.evidence_ids}
    visible = _current_citations(data_dir, cited_ids, conn=conn, timeout=timeout)
    return [c for c in bound if not c.evidence_ids or visible.issuperset(c.evidence_ids)]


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
            allow_local_only=allow_local_only,
        )
    except (ValueError, OSError):
        return []
    kind_set = kind if isinstance(kind, set) else None
    active: list[MarkdownCard] = []
    for c in cards:
        if c.rel_path.startswith(f"{ARCHIVE_DIR}/") or c.status != "active":
            continue
        if c.expired():
            continue
        if kind_set is not None and c.kind not in kind_set:
            continue
        if not allow_local_only and _is_local_only_card(c):
            continue
        active.append(c)
    if not allow_local_only:
        active = _filter_l0_visible_cards(data_dir, active, conn=conn)
    return active


def _markdown_inventory_items(
    cards: list[MarkdownCard], entries: dict[str, Any], *, for_agent: bool = True,
) -> list[dict[str, Any]]:
    """Project visible cards into the Hub inventory shape, preserving the caller's order."""
    from .md_curation import protected

    valid_ids = {c.id for c in cards}
    items = []
    for c in cards:
        entry = entries.get(c.rel_path, {})
        updated = _parse_iso_to_ms(c.updated_at) or _parse_iso_to_ms(c.as_of) or 0
        created = c.valid_at_ms if c.valid_at_ms is not None else _parse_iso_to_ms(c.as_of) or updated
        manual = protected(c, entry)
        item = {
            **c.to_dict(), "updated_at": updated, "created_at": created,
            "revision": entry.get("revision") or entry.get("sqlite_revision") or 1,
            "curated_by": c.author, "needs_review": c.status == "needs_review",
            "manual_edited": manual, "origin": "manual" if manual else "curated",
            "expires_at": (
                c.expires_at_ms if c.expires_at_ms is not None
                else _parse_iso_to_ms(c.expires_at, inclusive_date=True)
            ),
            "trust_level": "user_direct" if manual else "curated_verified",
        }
        if for_agent:
            for key in ("supersedes", "superseded_by"):
                if item[key] not in valid_ids:
                    item[key] = None
        if c.kind == "decision":
            authority = next((t for t in c.tags if t in {
                "assistant_suggested", "user_confirmed", "observed",
            }), "observed")
            item.update(
                topic=c.title, statement=c.body, valid_at=created, invalid_at=None, authority=authority,
                superseded_by=c.superseded_by if c.superseded_by in valid_ids else None,
            )
        else:
            item.update(
                usage_count=0, last_used_at=None, decayed=False, decay_reason="", decayed_at=None,
                procedural=c.kind == "workflow", procedural_promoted_at=None,
            )
        items.append(item)
    return items


def _rank_markdown_query(
    ms: MarkdownMemoryStore, q_str: str, p_str: str | None, fetch_cap: int, *, include_global: bool,
    candidates: list[MarkdownCard] | None = None, allow_local_only: bool = False,
) -> list[tuple[MarkdownCard, float | None, float | None, bool | None]]:
    """Share lexical admission, issue scoping and bilingual ranking across search and recall."""
    raw_cards: list[tuple[MarkdownCard, float | None, float | None, bool | None]] = []
    md_q_profile = _prepare_md_query_profile(q_str, p_str)
    # An explicit issue/PR reference must match by its own identifier.
    translate = not md_q_profile["cues"]
    hits = ms.search(
        q_str, project=p_str, limit=fetch_cap, cross_language=translate,
        _candidates=candidates, allow_local_only=allow_local_only,
    )
    cand_hits = list(hits)
    if include_global and p_str and len(cand_hits) < fetch_cap:
        seen_ids = {h.card.id for h in cand_hits}
        for h in ms.search(
            q_str, project=None, limit=fetch_cap, cross_language=translate,
            _candidates=candidates, allow_local_only=allow_local_only,
        ):
            if (
                h.card.project is None and h.card.scope == "global"
                and h.card.kind != "user_profile" and h.card.id not in seen_ids
            ):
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
        elif h.cross_language_match:
            # Secondary candidates never reserve space ahead of lexical matches.
            raw_cards.append((h.card, h.score, 0.0, False))
    raw_cards.sort(
        key=lambda row: (
            -(1 if row[3] else 0),
            -float(row[2] or 0.0),
            -float(row[1] or 0.0),
            row[0].rel_path,
        )
    )
    return raw_cards


def inactive_decision_evidence(
    ms: MarkdownMemoryStore, data_dir: Path, conn: sqlite3.Connection, candidates: set[str],
) -> set[str]:
    """Hide citations used only by superseded, withheld or not-yet-active decisions."""
    cited: set[str] = set()
    active = []
    for rel, entry in ms.load_manifest()["entries"].items():
        if entry.get("kind") != "decision":
            continue
        refs = candidates.intersection(entry.get("evidence_ids") or ())
        if not refs:
            continue
        cited.update(refs)
        if rel.startswith("archive/") or entry.get("status", "active") != "active":
            continue
        card = ms.get_card(rel)
        if card and card.status == "active" and card.available() and not card.superseded_by:
            active.append(card)
    for card in _filter_l0_visible_cards(data_dir, active, conn=conn):
        cited.difference_update(card.evidence_ids)
    return cited


def search_markdown_inventory(
    ms: MarkdownMemoryStore,
    data_dir: Path,
    *,
    conn: sqlite3.Connection,
    query: str,
    project: str | None,
    limit: int,
    since_ms: int | None,
    until_ms: int | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Search active files with the Hub's read transaction enforcing evidence visibility."""
    ranked = _rank_markdown_query(ms, query.strip(), project, limit * 4, include_global=False)
    candidates = [card for card, *_ in ranked if card.kind not in {"project", "user_profile"}]
    cards = _filter_l0_visible_cards(data_dir, candidates, conn=conn)
    items = _markdown_inventory_items(cards, ms.load_manifest()["entries"])
    decisions = [
        item for item in items
        if item["kind"] == "decision"
        and (since_ms is None or item["valid_at"] >= since_ms)
        and (until_ms is None or item["valid_at"] <= until_ms)
    ]
    memories = [item for item in items if item["kind"] != "decision"]
    return decisions[:limit], memories[:limit]


def names_other_project(overview: Overview, row: dict[str, Any]) -> bool:
    """A longer project key corroborates an otherwise ambiguous leading phrase."""
    project = normalize_text(str(row.get("project") or "")).replace("-", " ")
    name = overview.name.replace("-", " ")
    if overview.topic or project == name or not project.startswith(name):
        return False
    title = normalize_text(str(row.get("title") or row.get("topic") or ""))
    return title == project or title.startswith(project + (" " if project.isascii() else ""))


def conflicts_with_overview(overview: Overview | None, row: dict[str, Any]) -> bool:
    """Reject explicit neighbour labels without requiring a heading for every hit."""
    if not overview or overview.topic:
        return False
    title = str(row.get("title") or row.get("topic") or row.get("display_name") or "")
    name = overview.name
    normalized = normalize_text(title)
    label = project_heading(title, name)
    if label == name:
        return False
    if row.get("kind") == "project" or "display_name" in row:
        # Without a heading, use the full display name and project key.
        project = normalize_text(str(row.get("project") or "")).replace("-", " ")
        names = {normalized, project} - {""}
        return name not in names and any(n.startswith(name) or name.startswith(n) for n in names)

    different = overview.different_heading(title)
    if (different and label.startswith(name)) or names_other_project(overview, row):
        return True
    if overview.mentions(title) or not (different or (label and name.startswith(label)) or name in normalized):
        return False
    # A generic title can introduce an exact mention in the actual note.
    return not any(
        overview.mentions(str(row[key]))
        for key in ("body", "summary", "snippet", "statement", "bullets") if row.get(key)
    )


def recall_markdown_memory(
    data_dir: Path | str,
    *,
    query: str | None = None,
    project: str | None = None,
    scope: str = "auto",
    limit: int = 8,
    max_tokens: int = 1000,
    allow_local_only: bool = False,
    _active_checked: bool = False,
) -> dict[str, Any]:
    """Read bounded durable memories, decisions, user profile, and project READMEs directly from `memory/`."""
    from .markdown_sync import estimate_text_tokens

    mem_dir = memory_root_dir(data_dir)
    if not _active_checked and not is_markdown_memory_active(data_dir):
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

    # Single active-card listing per recall: reused across profile, project README, search, and project index.
    all_active_cards = ms.list_cards(allow_local_only=allow_local_only)
    proj_filter = _norm_project_key(p_str)

    user_prof_card = next(
        (c for c in all_active_cards if c.rel_path == "user/profile.md"),
        None,
    )
    if user_prof_card is not None:
        user_prof_card = user_prof_card.for_project(p_str)
    if user_prof_card is not None and (
        user_prof_card.status != "active" or not user_prof_card.available()
    ):
        user_prof_card = None

    proj_readme_card: MarkdownCard | None = None
    if p_str:
        p_cards = [
            c
            for c in all_active_cards
            if c.kind == "project" and _norm_project_key(c.project) == proj_filter
        ]
        proj_readme_card = p_cards[0] if p_cards else None

    raw_cards: list[tuple[MarkdownCard, float | None, float | None, bool | None]] = []
    if q_str:
        raw_cards = _rank_markdown_query(
            ms, q_str, p_str, fetch_cap, include_global=True,
            candidates=all_active_cards, allow_local_only=allow_local_only,
        )
    elif p_str or scope == "project":
        proj_cards = (
            [c for c in all_active_cards if _norm_project_key(c.project) == proj_filter]
            if proj_filter is not None
            else all_active_cards
        )
        raw_cards = [(c, None, None, None) for c in proj_cards[:fetch_cap]]
    else:
        raw_cards = [(c, None, None, None) for c in all_active_cards[:fetch_cap]]

    all_project_cards = [
        c for c in all_active_cards if c.kind == "project"
        and (proj_filter is None or _norm_project_key(c.project) == proj_filter)
    ]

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

    # The file-only CLI has no context pack. Use only the existing, visible
    # candidates, after citation checks and before any item gets a budget.
    if q_str and scope == "auto" and not p_str:
        overview = parse_overview(q_str, (card.title for card, *_ in raw_cards))
        if overview:
            raw_cards = [row for row in raw_cards if not conflicts_with_overview(overview, row[0].to_dict())]
            visible_project_cards = [
                card for card in visible_project_cards[:20] if not conflicts_with_overview(overview, card.to_dict())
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
    check_agent_pause: bool = False,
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
        except ValueError:
            raise HubStoreError("Invalid replace_memory_id", 400) from None
        if prev_card is None:
            raise HubStoreError("Target memory card not found for replace_memory_id", 404)
        if not prev_card.available():
            raise HubStoreError("Cannot replace a restricted or out-of-date memory card", 403)
        if prev_card.rel_path.startswith(f"{ARCHIVE_DIR}/") or prev_card.status != "active":
            raise HubStoreError(
                "Cannot replace inactive or unreviewed card",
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
            if store.review_sources(conn, refs):
                raise HubStoreError("Use fresh evidence to revise a reviewed source", 409)
            notes = spoken_notes(conn, refs)
            if replace_id and notes:
                raise HubStoreError(
                    "Replacing a memory from automatic voice requires owner confirmation",
                    409,
                )
            if notes and unconfirmed_words(notes, ev_ids, clean_body):
                raise HubStoreError("Voice memory must match the reviewed utterance", 409)
            if date_conflicts(conn, [MemoryDateClaim(ev_ids, clean_title, clean_body, kind, norm_proj)]):
                raise HubStoreError("Memory date is not supported by the recording", 409)

    # Pre-write similarity search across active Markdown cards
    hits = ms.search(f"{clean_title} {clean_body}", project=norm_proj, limit=5)
    with store._tx(False) as conn:
        visible = {c.id for c in _filter_l0_visible_cards(store.data_dir, [h.card for h in hits], conn=conn)}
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
        if h.card.id in visible and h.card.id != replace_id and h.score >= 3.0
    ][:4]

    kind_map = {
        "procedure": "workflow",
        "entity": "fact",
        "episode_note": "fact",
    }
    norm_kind = kind_map.get((kind or "preference").strip().lower(), (kind or "preference").strip().lower())
    if norm_kind not in VALID_KINDS or norm_kind in {"project", "user_profile"}:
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
    if not store.markdown_authority:
        store._initialize_memory()
    if not store.markdown_authority:
        raise HubStoreError("Import the existing library before using Markdown", 409)
    with store._memory_change(), store._curation_write() as (conn, draft):
        # Recheck after acquiring the writer and draft, before the quote or card changes.
        if check_agent_pause:
            from .agent_pause import paused, paused_result

            if paused(store.data_dir):
                return paused_result()
        if prev_card:
            current = draft.target(prev_card.id, decision=prev_card.kind == "decision", sha=prev_card.sha256)
            if current.project != norm_proj or (current.kind == "decision") != (norm_kind == "decision"):
                raise HubStoreError("A replacement must preserve its project and card type", 409)
            if current.evidence_ids and has_private_evidence(conn, current.evidence_ids):
                raise HubStoreError("Previous evidence changed during replacement", 403)
        if ev_ids and (has_private_evidence(conn, ev_ids) or store.review_sources(conn, set(ev_ids))):
            raise HubStoreError("Evidence changed during replacement", 409)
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

        _, injected = store._evaluate_evidence_trust(conn, ev_ids, f"{clean_title}\n{clean_body}")
        pending = injected or any(t.strip().casefold() == "tentative" for t in clean_tags)
        if pending and prev_card:
            raise HubStoreError("Unreviewed changes cannot replace a memory", 409)
        saved = draft.ms.upsert_card(
            title=clean_title, body=clean_body, kind=norm_kind,
            scope="project" if norm_proj else "global", project=norm_proj,
            tags=clean_tags, author=author or "agent", evidence_ids=ev_ids,
            supersedes=replace_id, status="needs_review" if pending else "active",
            expires_at=prev_card.expires_at if prev_card else None,
            expires_at_ms=prev_card.expires_at_ms if prev_card else None,
            reindex=False,
        )
        draft.changed.append(saved.rel_path)
    replaced_id = prev_card.id if prev_card else None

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


def _expandable_markdown_card(
    ms: MarkdownMemoryStore,
    data_dir: Path | str,
    item_id: str,
    *,
    conn: sqlite3.Connection | None,
) -> MarkdownCard | None:
    """Check the requested card and each exposed history pointer against the same L0 snapshot."""
    from .store import HubStoreError

    try:
        card = ms.get_card(item_id)
    except ValueError:
        return None
    if card is None:
        return None

    # Historical supersessions are available by ID. A withdrawal or archival
    # must also stop a direct ID lookup, even if the source is still visible.
    def available(target: MarkdownCard) -> bool:
        return (
            target.status in {"active", "superseded"}
            and not (target.status == "active" and target.rel_path.startswith(f"{ARCHIVE_DIR}/"))
            and target.available()
        )

    card = card.current_focus()
    if card is None or not available(card):
        raise HubStoreError(
            "Markdown card is inactive, pending review, restricted or outside its validity dates",
            403,
        )

    links = {}
    for key in (card.supersedes, card.superseded_by):
        if key:
            with contextlib.suppress(ValueError, OSError):
                linked = ms.get_card(key)
                if linked is not None:
                    linked = linked.current_focus()
                if linked and linked.project == card.project and linked.kind == card.kind and available(linked):
                    links[key] = linked
    allowed = _filter_l0_visible_cards(data_dir, [card, *links.values()], conn=conn)
    if card not in allowed:
        raise HubStoreError("Record is privacy-protected or expired and cannot be expanded in agent mode", 403)
    return replace(
        card,
        supersedes=card.supersedes if links.get(card.supersedes) in allowed else None,
        superseded_by=card.superseded_by if links.get(card.superseded_by) in allowed else None,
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
    root = data_dir if data_dir is not None else (store.data_dir if store is not None else None)
    if root is None or not is_markdown_memory_active(root):
        return None
    ms = MarkdownMemoryStore(memory_root_dir(root))
    if store is not None:
        with store._tx(False) as conn:
            card = _expandable_markdown_card(ms, root, item_id, conn=conn)
    else:
        card = _expandable_markdown_card(ms, root, item_id, conn=None)
    if card is None:
        return None

    resolved_evidence: list[dict[str, Any]] = []
    if store is not None:
        from .store import HubStoreError

        # A source can expire or be withdrawn after the card was checked.
        # A failed recheck invalidates the derivative and any fragments already read.
        for eid in card.evidence_ids[:8]:
            try:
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
                    raise HubStoreError("Evidence unavailable", 403)
                if context_before > 0 or context_after > 0:
                    ev_res["exchange_window"] = store.get_evidence_context_window(
                        eid, before=context_before, after=context_after, agent=True
                    )
                resolved_evidence.append(ev_res)
            except HubStoreError:
                raise
            except (OSError, sqlite3.Error, ValueError) as exc:
                raise HubStoreError("Evidence unavailable", 404) from exc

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


_BOLD_SPAN_RE = re.compile(r"\*\*(.+?)\*\*")


def _parse_iso_to_ms(raw: str | None, *, inclusive_date: bool = False) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(s)
        if len(s) == 10:
            # Owner dates include the whole local day. Advance the calendar
            # before converting to an instant, including on 23/25-hour days.
            if inclusive_date:
                dt += datetime.timedelta(days=1)
        elif dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return int(dt.timestamp() * 1000)
    except (ValueError, OverflowError, OSError):
        return None


def sync_sqlite_to_markdown_memory(store: Any) -> list[str]:
    """Mirror active SQLite L3 memories/decisions/profiles & retractions into `<data_dir>/memory/`.

    Guarantees:
    - Idempotent by source ID (`mem_*`, `dec_*`, `user/profile.md`, `projects/<slug>/README.md`).
    - Preserves external on-disk user edits (manifest `sha256` / `manual_edited` check) and user archives/deletes.
    - Never mirrors `local_only`, `needs_review`, expired, decayed, retracted, or withdrawn items.
    - Propagates SQLite deletions, expiries, decays, retractions, supersessions, and privacy
      downgrades for both `active` and `needs_review` cards into `<data_dir>/memory/archive/`
      (scrubbing body on privacy restriction).
    - Preserves pre-migration project memories/decisions folded into `projects/<slug>/README.md`
      without re-materializing duplicate standalone `.md` files, and renders project READMEs
      losslessly with all rich sections (`Metadata`, `Active Decisions`, `Standing Rules & Workflows`,
      `Technical Notes`, `Live Verification Pointers`).
    - Fails closed on corrupt/symlinked manifest without mutating disk.
    """
    if store.read_only or store.in_memory or not is_markdown_memory_active(store.data_dir):
        return []

    ms = MarkdownMemoryStore(memory_root_dir(store.data_dir))
    # Fail-closed manifest probe BEFORE querying SQLite so corrupt manifests never get touched.
    pre_manifest = ms.load_manifest()
    pre_tracked_cards = [
        c
        for c in ms._scan_all_cards(include_archived=False, manifest=pre_manifest)
        if c.status in {"active", "needs_review"} and not c.rel_path.startswith(f"{ARCHIVE_DIR}/")
    ]
    tracked_mem_ids = [c.id for c in pre_tracked_cards if c.id.startswith("mem_")]
    tracked_dec_ids = [c.id for c in pre_tracked_cards if c.id.startswith("dec_")]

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
            mem_reason_sql = citation_reason_sql(now, dialogue_fact_owner="memories")
            mem_ev_visible_sql = (
                "(EXISTS (SELECT 1 FROM memory_evidence citation WHERE citation.memory_id=memories.id) "
                "AND NOT EXISTS ("
                "SELECT 1 FROM memory_evidence citation "
                "LEFT JOIN raw_events premise ON premise.id=citation.raw_id AND premise.deleted=0 "
                f"WHERE citation.memory_id=memories.id AND ({mem_reason_sql})!=0))"
            )
            for r in conn.execute(
                f"""SELECT id, deleted, needs_review, privacy_tier, revision,
                           {decayed_sel}, {decay_reason_sel}, {exp_sel},
                           CASE WHEN {mem_ev_visible_sql} THEN 1 ELSE 0 END AS visible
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
            dec_reason_sql = citation_reason_sql(now)
            dec_ev_visible_sql = (
                "(EXISTS (SELECT 1 FROM decision_evidence citation WHERE citation.decision_id=decisions.id) "
                "AND NOT EXISTS ("
                "SELECT 1 FROM decision_evidence citation "
                "LEFT JOIN raw_events premise ON premise.id=citation.raw_id AND premise.deleted=0 "
                f"WHERE citation.decision_id=decisions.id AND ({dec_reason_sql})!=0))"
            )
            for r in conn.execute(
                f"""SELECT id, status, superseded_by, privacy_tier, revision,
                           CASE WHEN {dec_ev_visible_sql} THEN 1 ELSE 0 END AS visible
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
        migrated_deduped_ids: set[str] = set(manifest.get("migrated_deduped_ids") or [])

        # 1. Propagate SQLite deletions, retractions, supersessions, expiries & privacy downgrades
        #    for BOTH active AND needs_review cards.
        for card in list(all_cards):
            if card.rel_path.startswith(f"{ARCHIVE_DIR}/") or card.status not in {"active", "needs_review"}:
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
                    new_status = "archived"
                    reason = "TTL expired" if is_ttl else "Decayed by lifecycle sweep"
                elif st["needs_review"] and card.status != "needs_review":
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

        # Index existing project README hubs (active & archived) to identify pre-migration folded
        # project memories/decisions without re-materializing duplicate standalone `.md` files.
        proj_cards_by_slug: dict[str, MarkdownCard] = {}
        for c in cards_by_id.values():
            if c.kind != "project":
                continue
            slug = _migrate_project_slug(c.project)
            if not slug and c.id.startswith("proj_"):
                slug = _migrate_project_slug(c.id[len("proj_") :])
            if not slug:
                continue
            prev_c = proj_cards_by_slug.get(slug)
            if prev_c is None or (
                prev_c.rel_path.startswith(f"{ARCHIVE_DIR}/") and not c.rel_path.startswith(f"{ARCHIVE_DIR}/")
            ):
                proj_cards_by_slug[slug] = c

        explicit_folded_mem_ids: set[str] = set()
        explicit_folded_dec_ids: set[str] = set()
        proj_has_explicit_mem_fold: set[str] = set()
        proj_has_explicit_dec_fold: set[str] = set()
        proj_bold_norms: dict[str, set[str]] = {}
        proj_body_norms: dict[str, str] = {}
        for slug, pcard in proj_cards_by_slug.items():
            pent = (manifest.get("entries") or {}).get(pcard.rel_path) or {}
            if isinstance(pent.get("folded_memory_ids"), list):
                proj_has_explicit_mem_fold.add(slug)
                explicit_folded_mem_ids.update(
                    str(x).strip() for x in pent["folded_memory_ids"] if isinstance(x, str) and x.strip()
                )
            if isinstance(pent.get("folded_decision_ids"), list):
                proj_has_explicit_dec_fold.add(slug)
                explicit_folded_dec_ids.update(
                    str(x).strip() for x in pent["folded_decision_ids"] if isinstance(x, str) and x.strip()
                )
            if not pcard.rel_path.startswith(f"{ARCHIVE_DIR}/") and pcard.status == "active":
                proj_bold_norms[slug] = {
                    _dedupe_norm(m.group(1))
                    for m in _BOLD_SPAN_RE.finditer(pcard.body or "")
                    if _dedupe_norm(m.group(1))
                }
                proj_body_norms[slug] = _dedupe_norm(pcard.body or "")

        migration_cutoff_ms: int | None = None
        raw_mig_ms = manifest.get("migrated_at_ms")
        if isinstance(raw_mig_ms, (int, float)) and not isinstance(raw_mig_ms, bool) and int(raw_mig_ms) > 0:
            migration_cutoff_ms = int(raw_mig_ms)
        else:
            mig_ts_candidates = [
                ts
                for c in all_cards
                if c.author == "migrated"
                for ts in (_parse_iso_to_ms(c.updated_at),)
                if ts is not None
            ]
            if mig_ts_candidates:
                migration_cutoff_ms = min(mig_ts_candidates)

        folded_mems_by_proj: dict[str, list[dict[str, Any]]] = defaultdict(list)
        folded_decs_by_proj: dict[str, list[dict[str, Any]]] = defaultdict(list)
        discovered_folded_mems: dict[str, list[str]] = defaultdict(list)
        discovered_folded_decs: dict[str, list[str]] = defaultdict(list)

        def _is_folded_project_memory(
            mem: dict[str, Any],
            pslug: str | None,
            clean_title: str,
            clean_body: str,
            evs: list[str],
        ) -> bool:
            mid = str(mem["id"])
            if mid in cards_by_id:
                return False
            if mid in migrated_deduped_ids:
                return True
            if mid in explicit_folded_mem_ids:
                if pslug:
                    folded_mems_by_proj[pslug].append(mem)
                return True
            if not pslug or pslug not in proj_cards_by_slug:
                return False
            pcard = proj_cards_by_slug[pslug]
            proj_evs = set(pcard.evidence_ids or [])
            is_active_proj = not pcard.rel_path.startswith(f"{ARCHIVE_DIR}/") and pcard.status == "active"
            if is_active_proj:
                t_norm = _dedupe_norm(clean_title)
                b_norm = _dedupe_norm(clean_body)[:60]
                title_hit = bool(
                    (clean_title and f"**{clean_title}**" in (pcard.body or ""))
                    or (t_norm and t_norm in proj_bold_norms.get(pslug, set()))
                )
                if title_hit and (
                    not evs
                    or set(evs).issubset(proj_evs)
                    or (b_norm and b_norm in proj_body_norms.get(pslug, ""))
                ):
                    folded_mems_by_proj[pslug].append(mem)
                    discovered_folded_mems[pslug].append(mid)
                    return True
                return False
            if pslug not in proj_has_explicit_mem_fold and migration_cutoff_ms is not None:
                created_ms = int(mem.get("created_at") or mem.get("updated_at") or 0)
                if evs and set(evs).issubset(proj_evs) and 0 < created_ms <= migration_cutoff_ms + 5_000:
                    discovered_folded_mems[pslug].append(mid)
                    return True
            return False

        def _is_folded_project_decision(
            dec: dict[str, Any],
            pslug: str | None,
            clean_topic: str,
            clean_stmt: str,
            evs: list[str],
        ) -> bool:
            did = str(dec["id"])
            if did in cards_by_id:
                return False
            if did in migrated_deduped_ids:
                return True
            if did in explicit_folded_dec_ids:
                if pslug:
                    folded_decs_by_proj[pslug].append(dec)
                return True
            if not pslug or pslug not in proj_cards_by_slug:
                return False
            pcard = proj_cards_by_slug[pslug]
            proj_evs = set(pcard.evidence_ids or [])
            is_active_proj = not pcard.rel_path.startswith(f"{ARCHIVE_DIR}/") and pcard.status == "active"
            if is_active_proj:
                t_norm = _dedupe_norm(clean_topic)
                s_norm = _dedupe_norm(clean_stmt)
                body_norm = proj_body_norms.get(pslug, "")
                topic_hit = bool(
                    (clean_topic and f"**{clean_topic}**" in (pcard.body or ""))
                    or (t_norm and t_norm in proj_bold_norms.get(pslug, set()))
                )
                stmt_hit = bool(len(s_norm) >= 20 and s_norm[:80] in body_norm)
                if stmt_hit or (
                    topic_hit
                    and (not evs or set(evs).issubset(proj_evs) or (s_norm[:40] and s_norm[:40] in body_norm))
                ):
                    folded_decs_by_proj[pslug].append(dec)
                    discovered_folded_decs[pslug].append(did)
                    return True
                return False
            if pslug not in proj_has_explicit_dec_fold and migration_cutoff_ms is not None:
                created_ms = int(dec.get("created_at") or dec.get("valid_at") or 0)
                if evs and set(evs).issubset(proj_evs) and 0 < created_ms <= migration_cutoff_ms + 5_000:
                    discovered_folded_decs[pslug].append(did)
                    return True
            return False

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
            summary_override: str | None = None,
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
                if entry.get("file_native"):
                    return
                if existing.rel_path.startswith(f"{ARCHIVE_DIR}/") or existing.status in INACTIVE_STATUSES:
                    # Never resurrect cards archived directly by the owner; only restore when
                    # SQLite mirror previously archived it and SQLite explicitly bumped revision.
                    if not (
                        entry.get("sqlite_mirror") is True
                        and sqlite_rev > int(entry.get("sqlite_revision") or 0)
                    ):
                        return
                else:
                    is_mirror = entry.get("sqlite_mirror") is True
                    is_manual = entry.get("manual_edited") is True
                    recorded_sha = entry.get("sqlite_mirror_sha256") or entry.get("sha256")
                    if is_manual or (recorded_sha and existing.sha256 != recorded_sha):
                        return
                    if explicit_rel_path is not None and not is_mirror:
                        # Safely unlock unmodified pre-fix migrated `user/profile.md` &
                        # `projects/<slug>/README.md` while strictly protecting external/manual edits.
                        migrated_profile_ok = (
                            existing.has_frontmatter
                            and existing.id == card_id
                            and bool(entry.get("sha256"))
                            and existing.sha256 == entry.get("sha256")
                            and (
                                (kind == "project" and existing.author == "migrated")
                                or (
                                    kind == "user_profile"
                                    and card_id == "user_profile"
                                    and (
                                        existing.author in {"migrated", "autodream"}
                                        or existing.body.startswith("# User Profile\n")
                                    )
                                )
                            )
                        )
                        if not migrated_profile_ok:
                            return
                    if (
                        is_mirror
                        and existing.status == "active"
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
            eff_summary = (
                _one_line(_sanitize_migrated_text(summary_override), 110)
                if summary_override
                else _one_line(clean_body.splitlines()[0], 110)
            )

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

            # Avoid unnecessary disk churn when existing active card already matches rendered content.
            if (
                existing is not None
                and existing.rel_path == target_rel
                and existing.status == "active"
                and existing.id == card_id
                and existing.title == clean_title[:200]
                and existing.body == clean_body
                and existing.summary == eff_summary
                and set(existing.evidence_ids) == set(eff_evs)
                and existing.privacy_tier == eff_tier
                and existing.tags == clean_tags
                and bool(existing.preload_in_toc) == bool(preload_in_toc)
            ):
                entry = (manifest.get("entries") or {}).get(target_rel)
                if isinstance(entry, dict):
                    desired = {
                        "sqlite_mirror": True,
                        "sqlite_revision": int(sqlite_rev),
                        "sqlite_mirror_sha256": existing.sha256,
                        **(extra_meta or {}),
                    }
                    if any(entry.get(k) != v for k, v in desired.items()):
                        entry.update(desired)
                        manifest_dirty = True
                return

            card = MarkdownCard(
                id=card_id,
                rel_path=target_rel,
                title=clean_title[:200],
                body=clean_body,
                kind=kind,
                scope=norm_scope,
                project=norm_proj,
                status="needs_review" if kind == "decision" and {"assistant_suggested", "observed"}.intersection(tags) else "active",
                as_of=(as_of or _today_iso())[:10],
                updated_at=_now_iso(),
                expires_at=expires_at[:10] if expires_at else None,
                summary=eff_summary,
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
            m_entry["manual_edited"] = False
            if extra_meta:
                m_entry.update(extra_meta)
            manifest["entries"][target_rel] = m_entry
            cards_by_id[card.id] = card
            cards_by_rel[target_rel] = card
            touched.append(target_rel)
            manifest_dirty = True

        # 2. Mirror active visible SQLite memories & decisions (skipping pre-migration folded project items).
        for mem in active_memories:
            mid = str(mem["id"])
            pslug = _migrate_project_slug(mem.get("project")) if mem.get("project") else None
            clean_t = _sanitize_migrated_text(str(mem.get("title") or ""))
            clean_b = _sanitize_migrated_text(str(mem.get("body") or ""))
            evs = list(dict.fromkeys(str(e).strip() for e in (mem.get("evidence_ids") or []) if str(e).strip()))
            if _is_folded_project_memory(mem, pslug, clean_t, clean_b, evs):
                continue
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
                evidence_ids=evs,
                privacy_tier=str(mem.get("privacy_tier") or "shareable"),
                preload_in_toc=mid not in lookup_only,
                sqlite_rev=int(mem.get("revision") or 1),
                extra_meta={"sqlite_expires_at_ms": mem.get("expires_at")},
            )

        for dec in active_decisions:
            did = str(dec["id"])
            pslug = _migrate_project_slug(dec.get("project")) if dec.get("project") else None
            clean_t = _sanitize_migrated_text(str(dec.get("topic") or ""))
            clean_s = _sanitize_migrated_text(str(dec.get("statement") or ""))
            evs = list(dict.fromkeys(str(e).strip() for e in (dec.get("evidence_ids") or []) if str(e).strip()))
            if dec["valid_at"] <= now and _is_folded_project_decision(dec, pslug, clean_t, clean_s, evs):
                continue
            _write_mirrored_card(
                card_id=did,
                raw_title=str(dec.get("topic") or ""),
                raw_body=str(dec.get("statement") or ""),
                kind="decision",
                project=dec.get("project"),
                as_of=_ms_to_date(dec.get("valid_at") or dec.get("created_at")),
                expires_at=None,
                tags=[str(dec.get("authority") or "observed")],
                author=str(dec.get("curated_by") or "autodream"),
                evidence_ids=evs,
                privacy_tier=str(dec.get("privacy_tier") or "shareable"),
                preload_in_toc=did not in lookup_only,
                sqlite_rev=int(dec.get("revision") or 1),
                extra_meta={"sqlite_valid_at_ms": dec["valid_at"]},
            )

        # Persist newly discovered legacy folded project item IDs onto their project manifest entries.
        for slug, new_ids in discovered_folded_mems.items():
            pcard = proj_cards_by_slug.get(slug)
            if pcard is None:
                continue
            pent = (manifest.get("entries") or {}).get(pcard.rel_path)
            if isinstance(pent, dict):
                merged = list(dict.fromkeys([*(pent.get("folded_memory_ids") or []), *new_ids]))
                if pent.get("folded_memory_ids") != merged:
                    pent["folded_memory_ids"] = merged
                    manifest_dirty = True
        for slug, new_ids in discovered_folded_decs.items():
            pcard = proj_cards_by_slug.get(slug)
            if pcard is None:
                continue
            pent = (manifest.get("entries") or {}).get(pcard.rel_path)
            if isinstance(pent, dict):
                merged = list(dict.fromkeys([*(pent.get("folded_decision_ids") or []), *new_ids]))
                if pent.get("folded_decision_ids") != merged:
                    pent["folded_decision_ids"] = merged
                    manifest_dirty = True

        # 3. Mirror visible SQLite user_profile & project_profiles without clobbering user edits.
        if user_profile is not None:
            up_body, up_summary = _render_user_profile_body(user_profile, at_ms=now)
            if up_body:
                up_evs = list(
                    dict.fromkeys(
                        str(e).strip() for e in (user_profile.get("evidence_ids") or []) if str(e).strip()
                    )
                )
                up_rev = int(
                    hashlib.sha256(f"{up_body}\0{up_summary}\0{','.join(up_evs)}".encode()).hexdigest()[:8],
                    16,
                )
                up_as_of = (
                    _ms_to_date(user_profile.get("updated_at"))
                    if user_profile.get("updated_at")
                    else _today_iso()
                )
                _write_mirrored_card(
                    card_id="user_profile",
                    raw_title="User Profile",
                    raw_body=up_body,
                    kind="user_profile",
                    project=None,
                    as_of=up_as_of,
                    expires_at=None,
                    tags=[],
                    author=str(user_profile.get("updated_by") or "autodream").strip() or "autodream",
                    evidence_ids=up_evs,
                    privacy_tier="shareable",
                    preload_in_toc=True,
                    sqlite_rev=up_rev,
                    explicit_rel_path="user/profile.md",
                    summary_override=up_summary,
                )

        for pp in project_profiles:
            pslug = _migrate_project_slug(pp.get("project"))
            if not pslug:
                continue
            existing_proj = cards_by_id.get(f"proj_{pslug}") or cards_by_rel.get(f"projects/{pslug}/README.md")
            existing_proj_entry = (
                (manifest.get("entries") or {}).get(existing_proj.rel_path) or {}
                if existing_proj is not None
                else {}
            )
            is_existing_active_proj = (
                existing_proj is not None
                and not existing_proj.rel_path.startswith(f"{ARCHIVE_DIR}/")
                and existing_proj.status == "active"
            )

            pdecs = folded_decs_by_proj.get(pslug) or []
            pmems = folded_mems_by_proj.get(pslug) or []

            dec_lines = [
                f"**{_sanitize_migrated_text(str(d.get('topic') or 'decision'))}** "
                f"({_ms_to_date(d.get('valid_at') or d.get('created_at'))}): "
                f"{_format_bullet_body(_sanitize_migrated_text(str(d.get('statement') or '')))}"
                for d in pdecs
                if _sanitize_migrated_text(str(d.get("statement") or ""))
            ]
            if not dec_lines and is_existing_active_proj and not existing_proj_entry.get("folded_decision_ids"):
                dec_lines = _extract_markdown_section_bullets(existing_proj.body, "Active Decisions")

            rule_lines = [
                f"**{_sanitize_migrated_text(str(m.get('title') or ''))}** "
                f"({str(m.get('kind') or 'fact').strip().lower()}): "
                f"{_format_bullet_body(_sanitize_migrated_text(str(m.get('body') or '')))}"
                for m in pmems
                if _sanitize_migrated_text(str(m.get("title") or ""))
                and _sanitize_migrated_text(str(m.get("body") or ""))
            ]
            if not rule_lines and is_existing_active_proj and not existing_proj_entry.get("folded_memory_ids"):
                rule_lines = _extract_markdown_section_bullets(existing_proj.body, "Standing Rules & Workflows")

            disp = _sanitize_migrated_text(str(pp.get("display_name") or pslug)) or pslug
            fallback_summary = (
                _sanitize_migrated_text(str(pdecs[0].get("statement") or ""))
                if pdecs
                else (
                    _sanitize_migrated_text(str(pmems[0].get("title") or ""))
                    if pmems
                    else f"Project workspace for {disp}."
                )
            )
            summary = _sanitize_migrated_text(str(pp.get("summary") or "")) or fallback_summary
            parent_proj = _migrate_project_slug(pp.get("parent_project")) if pp.get("parent_project") else None
            repos = [
                _sanitize_migrated_text(str(r))
                for r in (pp.get("repos") or [])
                if _sanitize_migrated_text(str(r))
            ]
            domains = [
                _sanitize_migrated_text(str(d))
                for d in (pp.get("domains") or [])
                if _sanitize_migrated_text(str(d))
            ]
            sanitized_ptrs = [
                {
                    "label": _sanitize_migrated_text(str(sp.get("label") or "")),
                    "how_to_check": _sanitize_migrated_text(str(sp.get("how_to_check") or "")),
                }
                for sp in (pp.get("status_pointers") or [])
                if isinstance(sp, dict) and _sanitize_migrated_text(str(sp.get("label") or ""))
            ]
            tech = [
                _sanitize_migrated_text(str(n))
                for n in (pp.get("tech_notes") or [])
                if _sanitize_migrated_text(str(n))
            ]

            p_body, p_summary = _render_project_readme_body(
                project=pslug,
                display_name=disp,
                summary=summary,
                parent_project=parent_proj,
                repos=repos,
                domains=domains,
                status_pointers=sanitized_ptrs,
                decisions=dec_lines,
                rules=rule_lines,
                tech_notes=tech,
            )
            ev_union = list(
                dict.fromkeys(
                    [
                        *(str(e).strip() for e in (pp.get("evidence_ids") or []) if str(e).strip()),
                        *(
                            str(e).strip()
                            for d in pdecs
                            for e in (d.get("evidence_ids") or [])
                            if str(e).strip()
                        ),
                        *(
                            str(e).strip()
                            for m in pmems
                            for e in (m.get("evidence_ids") or [])
                            if str(e).strip()
                        ),
                    ]
                )
            )
            proj_tier = (
                "redacted"
                if any(str(x.get("privacy_tier") or "") == "redacted" for x in (*pdecs, *pmems))
                else "shareable"
            )
            pp_rev = int(
                hashlib.sha256(f"{disp}\0{p_body}\0{','.join(ev_union)}".encode()).hexdigest()[:8],
                16,
            )
            proj_extra: dict[str, Any] = {}
            if existing_proj_entry.get("folded_memory_ids") is not None or pmems:
                proj_extra["folded_memory_ids"] = list(
                    dict.fromkeys(
                        [*(existing_proj_entry.get("folded_memory_ids") or []), *(str(m["id"]) for m in pmems)]
                    )
                )
            if existing_proj_entry.get("folded_decision_ids") is not None or pdecs:
                proj_extra["folded_decision_ids"] = list(
                    dict.fromkeys(
                        [*(existing_proj_entry.get("folded_decision_ids") or []), *(str(d["id"]) for d in pdecs)]
                    )
                )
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
                evidence_ids=ev_union,
                privacy_tier=proj_tier,
                preload_in_toc=True,
                sqlite_rev=pp_rev,
                explicit_rel_path=f"projects/{pslug}/README.md",
                summary_override=p_summary,
                extra_meta=proj_extra or None,
            )

        if manifest_dirty:
            ms._save_manifest(manifest)
        ms._reindex_toc_locked(manifest)

    return ["MEMORY.md", *touched]
