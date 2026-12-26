"""Local transcript retrieval for explicit questions about past recordings."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter

from .audio_narrative import classify_ambient_media_signal
from .blob_store import BlobStore
from .evidence_visibility import (
    blob_store_for_conn,
    has_raw_blob_col,
    resolve_raw_body,
)
from .models import now_ms
from .speaker_review import supported_assessment
from .tokenizer import extract_salient_query_units, normalize_text

_AUDIO = r"(?:语音(?:备忘录?)?|录音(?:笔|转写|内容)?|音频(?:记录|转写)?|转写|原声|口述|语记|闪念胶囊)"
_ZH_GAP_WIDE = r"[^，。？！?!,.;；\n]{0,16}"
_ZH_GAP_TIGHT = r"[^，。？！?!,.;；\n]{0,4}"
_ZH_GAP_POST = r"[^，。？！?!,.;；\n]{0,8}"
_EN_AUDIO = (
    r"(?:(?:voice|audio)\s+(?:memo|note|recording|transcript)s?"
    r"|recorded\s+(?:call|meeting|note|memo|session)s?"
    r"|recordings?|transcripts?)"
)
_RECALL = re.compile(
    rf"(?:之前|以前|上次|当时|昨天|前天|上周|上个月|刚才|刚刚|曾经|我的|那段|那天|那次|最近|一段|那条|回忆|回顾){_ZH_GAP_WIDE}{_AUDIO}"
    rf"|(?:查|找|从|听){_ZH_GAP_TIGHT}{_AUDIO}"
    rf"|{_AUDIO}{_ZH_GAP_POST}(?:中|里|提到|谈到|说过|讲过|聊过|说了|讲了|聊了|讨论过|说到|讲到|聊到|记录|要点|内容)"
    rf"|\b(?:my|our|the|that|this|last|previous|earlier|recent)\s+(?:[a-z]+\s+){{0,2}}{_EN_AUDIO}\b"
    rf"|\b(?:in|from)\s+(?:a|an|the|my|our|that|this)\s+(?:[a-z]+\s+){{0,2}}{_EN_AUDIO}\b",
    re.IGNORECASE,
)
_NON_RECALL_AUDIO_TOOL = re.compile(
    r"(?:录音软件|语音软件|录音工具|转写工具|转写软件|语音识别|音频格式|降噪工具|怎么录|如何录|怎么转写|如何转写)"
    r"|\b(?:how\s+to\s+(?:record|transcribe)|best\s+(?:recording|transcription)\s+(?:app|tool|software))\b",
    re.IGNORECASE,
)
_PERSONAL_PAST_ANCHOR = re.compile(
    r"(?:之前|以前|上次|当时|昨天|前天|上周|上个月|刚才|刚刚|曾经|我的|那段|那天|那次|回忆|回顾)"
    r"|\b(?:my|our|that|last|previous|earlier)\b",
    re.IGNORECASE,
)
_CHANNEL_TERMS = frozenset(
    [
        "语音",
        "录音",
        "音频",
        "转写",
        "原声",
        "口述",
        "语记",
        "闪念",
        "胶囊",
        "备忘",
        "忘录",
        "备忘录",
        "之前",
        "以前",
        "最近",
        "昨天",
        "前天",
        "上周",
        "刚才",
        "刚刚",
        "曾经",
        "查找",
        "里面",
        "上次",
        "当时",
        "记录",
        "内容",
        "回顾",
        "回忆",
        "提到",
        "谈到",
        "说过",
        "讲过",
        "聊过",
        "说了",
        "讲了",
        "聊了",
        "关于",
        "voice",
        "audio",
        "memo",
        "memos",
        "note",
        "notes",
        "recording",
        "recordings",
        "recorded",
        "transcript",
        "transcripts",
        "recent",
        "previous",
        "earlier",
        "last",
    ]
)


def is_voice_recall_query(query: str) -> bool:
    """Return True when `query` explicitly asks to recall content from past recordings."""
    if not query or not _RECALL.search(query):
        return False
    return not (_NON_RECALL_AUDIO_TOOL.search(query) and not _PERSONAL_PAST_ANCHOR.search(query))


def rank_voice_windows(
    conn: sqlite3.Connection,
    query: str,
    *,
    project: str | None = None,
    since_ms: int | None = None,
    until_ms: int | None = None,
    blobs: BlobStore | None = None,
) -> list[str]:
    """Rank adjacent evidence without combining speakers, claims or citations.

    Only visible transcript bodies contribute term frequencies. Common auto-generated
    recording titles are deliberately excluded. This supplements full-history FTS,
    which still covers older recordings outside the bounded window.
    """
    if not is_voice_recall_query(query):
        return []
    units = extract_salient_query_units(query, project=project)
    terms = list(
        dict.fromkeys(
            term
            for kind, surface, grams in units
            for term in (grams if kind == "zh" else (surface,))
            if len(term) >= 2 and term not in _CHANNEL_TERMS
        )
    )[:48]
    if len(terms) < 2:
        return []

    eff_blobs = blobs if blobs is not None else blob_store_for_conn(conn)
    has_blob = has_raw_blob_col(conn)
    blob_col_sql = ", body_blob_sha256" if has_blob else ""

    # Prefer the selective (source, time) index over scanning every shareable
    # channel. Unary + disables the privacy index, not the visibility condition.
    filters = [
        "source='voice'",
        "deleted=0",
        "+privacy_tier IN ('shareable','redacted')",
        "(valid_until IS NULL OR valid_until > ?)",
    ]
    args: list[object] = [now_ms()]
    for clause, value in (
        ("project=?", project),
        ("t_start>=?", since_ms),
        ("t_start<=?", until_ms),
    ):
        if value is not None:
            filters.append(clause)
            args.append(value)
    raw_rows = conn.execute(
        f"""SELECT id, t_start, body_text{blob_col_sql}, privacy_tier, event_json,
                   project, connector, device_id, episode_id
            FROM raw_events WHERE {" AND ".join(filters)}
            ORDER BY t_start DESC, id LIMIT 4096""",
        args,
    ).fetchall()
    # Parse event_json and resolve/verify any tiered L0.5 voice blob at most once per row.
    eligible_rows: list[tuple[sqlite3.Row, str, object]] = []
    for row in raw_rows:
        if row["privacy_tier"] not in {"shareable", "redacted"}:
            continue
        try:
            payload = json.loads(row["event_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        ctx = payload.get("context", {})
        if not isinstance(ctx, dict):
            continue
        blob_sha = str(row["body_blob_sha256"] or "").strip() if has_blob else ""
        if not blob_sha:
            content_obj = payload.get("content")
            if isinstance(content_obj, dict):
                blob_sha = str(content_obj.get("body_blob_sha256") or "").strip()
        if blob_sha and eff_blobs is not None:
            full_body = resolve_raw_body(
                row["body_text"], blob_sha, eff_blobs, event_json=payload, strict=True
            )
            if full_body is None:
                continue
        else:
            full_body = str(row["body_text"] or "")
        if not (
            supported_assessment(payload, full_body, purpose="memory")
            or (
                ctx.get("speaker_assessment") == "dialogue"
                and supported_assessment(payload, full_body, purpose="moment")
            )
        ):
            continue
        if classify_ambient_media_signal({"body_text": full_body, "context": ctx})["is_low_signal"]:
            continue
        raw_session = ctx.get("session_id")
        session = raw_session if isinstance(raw_session, (str, int, float)) else None
        eligible_rows.append((row, full_body, session))
    if not eligible_rows:
        return []
    matches: list[set[str]] = []
    groups: list[tuple[object, ...]] = []
    counts: Counter[str] = Counter()
    for row, full_body, session in eligible_rows:
        text = normalize_text(full_body)
        found = {term for term in terms if term in text}
        matches.append(found)
        counts.update(found)
        groups.append(
            (row["project"], row["connector"], row["device_id"], row["episode_id"], session)
        )

    weights = {
        term: math.log((len(eligible_rows) + 1) / (count + 1)) for term, count in counts.items()
    }
    scores = [sum(weights[t] for t in sorted(found)) for found in matches]
    ranked: list[tuple[float, str]] = []
    for i, (row, _, session) in enumerate(eligible_rows):
        if not matches[i]:
            continue
        joint = matches[i].copy()
        support = scores[i]
        if row["episode_id"] or session:
            for j in range(max(0, i - 5), min(len(eligible_rows), i + 6)):
                if i == j or groups[i] != groups[j]:
                    continue
                if abs(row["t_start"] - eligible_rows[j][0]["t_start"]) <= 10 * 60_000:
                    joint.update(matches[j])
                    support += scores[j]
        if len(joint) < 2:
            continue
        # A repeated word alone cannot qualify an unrelated segment. Keep a direct
        # hit on each cited segment and weight broader contextual support less.
        score = scores[i] + 0.6 * sum(weights[t] for t in sorted(joint)) + 0.15 * support
        ranked.append((score, row["id"]))
    ranked.sort(key=lambda item: -item[0])
    return [raw_id for _, raw_id in ranked[:3]]
