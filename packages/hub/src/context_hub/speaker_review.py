"""Bind the curator's reading of an automatic recording to anonymous, local speech turns.

Acoustic slots reset for each file. They cannot prove a name or who owns the
recorder. No enrollment, vector or free-form model justification is stored.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict
from itertools import pairwise
from typing import Any

from .audio_highlights import (
    MAX_INTERVENING_GAP_ALNUM,
    MAX_INTERVENING_GAP_SECONDS,
    MAX_INTERVENING_UNSLOTTED_SPANS,
    dialogue_pair_lengths_ok,
    marked_turns,
    offsets,
    pair_gap_ok,
    reviewed_words,
)
from .audio_narrative import classify_ambient_media_signal
from .meeting_context import format_meeting_context_line, format_surrounding_context_line
from .models import now_ms
from .spoken_intent import personal_evidence, supports_use


def automatic(ctx: dict[str, Any]) -> bool:
    mode = str(ctx.get("capture_mode") or "").replace("_", "").replace("-", "").casefold()
    return mode in {"alwayson", "scheduled", "rollingbuffer"}


def permitted(ctx: dict[str, Any], *, purpose: str = "memory") -> bool:
    if not automatic(ctx):
        return True
    verdict = ctx.get("speaker_assessment")
    if verdict == "personal_note":
        return _intentional(ctx)
    if purpose == "review":
        return verdict is None
    return purpose == "moment" and verdict == "dialogue"


def _verified(ctx: dict[str, Any]) -> bool:
    return ctx.get("transcript_status") == "human_verified" and bool(ctx.get("verified_at_ms"))


def _intentional(ctx: dict[str, Any]) -> bool:
    return _verified(ctx) or bool(offsets(ctx))


def _supports_note(payload: dict[str, Any], original: str, quote: str = "") -> bool:
    ctx = payload.get("context") or {}
    if _verified(ctx):
        return True
    content = payload.get("content")
    spans = content.get("spans") if isinstance(content, dict) else None
    return any(quote in s["text"] for s in marked_turns(ctx, spans, original))


# Audience addresses, directions to the control room and public sales
# pitches can be spoken in the first person. These patterns only restrict
# automatic promotion. They never remove the underlying observation.
_PUBLIC_ADDRESS = re.compile(
    r"(?:各位|各位亲爱的|亲爱的|屏幕前的|直播间的|感谢这位|感谢各位|收音机前的)"
    r"(?:听众|听友|观众|网友|粉丝|朋友)|"
    r"(?:听众|观众|听友)(?:们|朋友|参与|来电|提问|举手)|"
    r"(?:台下|场内|现场|全场|屏幕前|电视机前|直播间里)的?(?:听众|观众|听友|来宾)|"
    r"(?:(?:本|这次|今天的)访谈|收听.{0,8}栏目|通过电波|评论区.{0,8}(?:留言|都说|点赞|告诉)|镜头一转)|"
    r"(?:全体|所有|各位|每一位)(?:学员|买家|观众|听众|粉丝|听友|来宾)|"
    r"(?:前[一二三四五六七八九十百\d]{1,5}名|第[一二三\d]批).{0,5}(?:下单|付款|抢购)|"
    r"(?:本场|慢镜头|大屏幕|精彩|比赛).{0,8}(?:回放|判罚|比分|解说)|"
    r"\b(?:(?:our|the) (?:listeners|viewers|subscribers)|(?:watch|see|have|roll) (?:a |the )?(?:slow[- ]motion )?replay)\b|"
    r"(?:朋友们|家人们|宝贝们|宝宝们|粉丝们|老铁们|小伙伴们)[，,、\s]*(?:你们|大家|我给|我把|请看|下单|点开)|"
    r"(?:直播间|公屏|店播|弹幕|下期节目|本期节目|本集节目|场外观众|现场观众)|"
    r"(?:嘉宾|主持人)(?:席|朋友|刚才|刚开始|做客|发言|最喜欢|请|您)|"
    r"(?:欢迎|有请|采访|提问|这位|各位|做客|现场的|问问).{0,8}(?:嘉宾|选手|主持人)|"
    r"(?:本场|本轮|今天|本期|直播|节目).{0,12}(?:采访|最佳球员|嘉宾|热线|听众来信)|"
    r"(?:给|跟|带|教|为)大家.{0,10}(?:试穿|开箱|种草|拔草|上链接)|"
    r"(?:视频|屏幕|画面)(?:下方|右侧|左侧|上方|中的箭头)|"
    r"\b(?:from (?:a |our |the )?(?:listeners?|viewers?|audience)|on (?:the |our )?show|"
    r"(?:my|our|today's) (?:special )?guests?|studio audience|before we take a break)\b|"
    r"(?:导播|镜头|连线).{0,15}(?:记者|回放|演播室|给到|切到|解说|慢动作)|"
    r"(?:欢迎来到(?:本期|今天|这一期)?播客|欢迎收看(?:本期|今天|这一期)?视频|"
    r"关注不迷路|记得点个?赞|下方评论区|(?:本期|这期)播客由.{0,16}赞助)|"
    r"\b(?:dear (?:listeners|viewers)|(?:listeners|viewers|subscribers)(?=[,!])|to our audience|"
    r"back after (?:the|this) break|in this episode|leave (?:a |your )?comment|"
    r"thanks for tuning in|welcome to another episode|don't forget to subscribe|"
    r"hit the (?:like|subscribe) button)\b",
    re.IGNORECASE,
)


# At 10 minutes per file a ten-hour day has 60 segments. This cap is shared
# across episodes, independently of the text sampler or paid model tier.
DAILY_REVIEW_LIMIT = 64
MAX_VOICE_REVIEW_RETRIES = 3

_MAX_INTERVENING_UNSLOTTED_SPANS = MAX_INTERVENING_UNSLOTTED_SPANS
_MAX_INTERVENING_GAP_ALNUM = MAX_INTERVENING_GAP_ALNUM
_MAX_INTERVENING_GAP_SECONDS = MAX_INTERVENING_GAP_SECONDS


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _pair_gap_ok(
    spans: list[Any],
    left_idx: int,
    right_idx: int,
    original: str,
    left_end: int,
    right_start: int,
) -> bool:
    return pair_gap_ok(
        spans,
        left_idx,
        right_idx,
        original,
        left_end,
        right_start,
        max_unslotted=_MAX_INTERVENING_UNSLOTTED_SPANS,
        max_gap_alnum=_MAX_INTERVENING_GAP_ALNUM,
        max_gap_seconds=_MAX_INTERVENING_GAP_SECONDS,
    )


def daily_audio_batch(
    rows: list[sqlite3.Row],
    available: int,
    retry_order: dict[str, int],
    *,
    exhausted: set[str] | None = None,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row], int]:
    """Separate unreviewed automatic voice from the regular text sampler.

    Show unseen clips first, preferring intentional notes. Fill remaining
    slots with the oldest unanswered clips. Render in original time order.
    Completed reviews remain available to historical curation.
    """
    pending: list[tuple[int, bool, int]] = []
    other = []
    exhausted_ids = exhausted or set()
    for index, row in enumerate(rows):
        if row["source"] == "voice":
            ctx = json.loads(row["event_json"]).get("context") or {}
            if automatic(ctx):
                if not ctx.get("speaker_assessment"):
                    if str(row["id"]) not in exhausted_ids:
                        pending.append((retry_order.get(row["id"], 0), not _intentional(ctx), index))
                    continue
                if not (
                    (
                        ctx.get("speaker_assessment") == "personal_note"
                        and ctx.get("voice_fast_path_l3_pending") is True
                    )
                    or (
                        ctx.get("speaker_assessment") == "dialogue"
                        and ctx.get("voice_dialogue_l3_pending") is True
                    )
                ):
                    continue
        other.append(index)
    chosen = sorted(index for _, _, index in sorted(pending)[: max(0, available)])
    return [rows[i] for i in other], [rows[i] for i in chosen], len(pending) - len(chosen)


def review_episodes(brief: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """The digest and text planner cannot judge individual unreviewed speakers."""
    pending = {}
    for ep in brief.get("episodes_packed") or []:
        samples = [s for s in ep.get("samples") or [] if s.get("review_hint")]
        if samples:
            pending[ep["id"]] = samples
    return pending


def finish_voice_episodes(
    conn: sqlite3.Connection,
    episode_ids: list[str] | set[str],
    curator: str,
    *,
    deferred: dict[str, Any] | set[str] | None = None,
) -> None:
    """Finish purely automatic voice episodes once every eligible clip has a verdict."""
    from .evidence_visibility import blob_store_for_conn, has_raw_blob_col, resolve_row_body

    now = now_ms()
    skip_ids = set(deferred or ())
    eff_blobs = blob_store_for_conn(conn)
    blob_col = ", r.body_blob_sha256" if has_raw_blob_col(conn) else ""
    for ep in episode_ids:
        if ep in skip_ids:
            continue
        verdicts: set[str] = set()
        rows = conn.execute(
            f"""SELECT r.source, r.privacy_tier, r.event_json, r.body_text{blob_col}
               FROM episode_events ee CROSS JOIN raw_events r ON r.id=ee.raw_id
               WHERE ee.episode_id=? AND r.deleted=0
                 AND (r.valid_until IS NULL OR r.valid_until>?)""",
            (ep, now),
        )
        for row in rows:
            if row["source"] != "voice" or row["privacy_tier"] not in {"shareable", "redacted"}:
                break
            ctx = json.loads(row["event_json"]).get("context") or {}
            if not isinstance(ctx, dict) or not automatic(ctx):
                break
            if ctx.get("voice_fast_path_l3_pending") is True:
                break
            value = ctx.get("speaker_assessment")
            full_body = resolve_row_body(row, eff_blobs) or ""
            if value in ("personal_note", "dialogue", "ambient_media", "uncertain"):
                verdicts.add(value)
            elif not classify_ambient_media_signal({"body_text": full_body, "context": ctx})[
                "is_low_signal"
            ]:
                break
        else:
            if not verdicts:
                continue
            status = "curated" if verdicts & {"personal_note", "dialogue"} else "skipped_low_signal"
            conn.execute(
                """UPDATE episodes SET status=?,curated_by=?,revision=revision+1,updated_at=?
                   WHERE id=? AND primary_source='voice' AND status='pending_curation'
                     AND privacy_tier IN ('shareable','redacted')""",
                (status, curator, now, ep),
            )


def finish_voice_reviews(conn: sqlite3.Connection, brief: dict[str, Any], curator: str) -> None:
    """Finish purely automatic episodes when every eligible clip has a verdict.

    A mixed media episode cannot safely carry a free-form episode summary.
    Record the completed per-clip review without inventing such a summary or
    changing the episode's search index. Corrections and new clips reopen it.
    """
    finish_voice_episodes(
        conn,
        list(review_episodes(brief)),
        curator,
        deferred=brief.get("audio_review_deferred") or {},
    )


def _single_voice(payload: dict[str, Any]) -> bool:
    # A brief may contain just the first few seconds of a longer recording.
    content = payload.get("content")
    spans = content.get("spans") if isinstance(content, dict) else None
    slots = set()
    for span in spans if isinstance(spans, list) else []:
        if not isinstance(span, dict) or span.get("speaker_slot") is None:
            continue
        slot = span["speaker_slot"]
        if type(slot) is not int or not 1 <= slot <= 16:
            return False
        slots.add(slot)
        if len(slots) > 1:
            return False
    return True


def supported_assessment(payload: dict[str, Any], original: str, *, purpose: str) -> bool:
    """Recheck older reviews without trusting a verdict persisted by an older engine."""
    ctx = payload.get("context") or {}
    if not permitted(ctx, purpose=purpose):
        return False
    if not automatic(ctx) or not ctx.get("speaker_assessment"):
        return True
    if _PUBLIC_ADDRESS.search(original):
        return False
    selected = reviewed_words(ctx, original)
    if selected is not None:
        if not selected:
            return False
        if ctx["speaker_assessment"] == "dialogue":
            return _valid_pair(payload, original, selected)
        return (
            _single_voice(payload)
            and supports_use(selected[0], original, purpose=purpose)
            and _supports_note(payload, original, selected[0])
        )
    if ctx["speaker_assessment"] == "dialogue":
        return _has_exchange(payload, original)
    if ctx["speaker_assessment"] != "personal_note":
        return False
    if not _single_voice(payload):
        return False
    if purpose == "index":
        # Legacy assessments without bound words cannot authorize a startup prompt.
        return False
    if _verified(ctx):
        return supports_use(original, original, purpose=purpose)
    content = payload.get("content") or {}
    spans = content.get("spans") if isinstance(content, dict) else None
    return any(
        supports_use(t["text"], original, purpose=purpose)
        for t in marked_turns(ctx, spans, original)
    )


def _valid_pair(payload: dict[str, Any], original: str, selected: tuple[str, ...]) -> bool:
    """Confirm that the two saved utterances still belong to adjacent, different speakers.

    Allows bounded intervening unattributed (`speaker_slot is None`) spans via `_pair_gap_ok`.
    """
    if len(selected) != 2:
        return False
    first, reply = selected
    a, b = original.find(first), original.find(reply)
    if a < 0 or b < 0:
        return False
    content = payload.get("content")
    spans = content.get("spans") if isinstance(content, dict) else None
    if not isinstance(spans, list):
        return False
    n = len(spans)
    max_step = _MAX_INTERVENING_UNSLOTTED_SPANS + 2
    for left_idx in range(n):
        left = spans[left_idx]
        if not isinstance(left, dict):
            continue
        one = left.get("speaker_slot")
        before = left.get("text")
        if (
            type(one) is not int
            or not 1 <= one <= 16
            or not isinstance(before, str)
            or first not in before
        ):
            continue
        for right_idx in range(left_idx + 1, min(n, left_idx + max_step)):
            right = spans[right_idx]
            if not isinstance(right, dict):
                continue
            two = right.get("speaker_slot")
            after = right.get("text")
            if (
                type(two) is not int
                or not 1 <= two <= 16
                or one == two
                or not isinstance(after, str)
                or reply not in after
            ):
                continue
            start_search = max(0, a - len(before) + len(first))
            start = original.find(before, start_search)
            while start != -1 and start <= a:
                left_end = start + len(before)
                if a + len(first) <= left_end:
                    end_search = max(left_end, b - len(after) + len(reply))
                    end = original.find(after, end_search)
                    while end != -1 and end <= b:
                        if (
                            left_end <= end
                            and b + len(reply) <= end + len(after)
                            and _pair_gap_ok(spans, left_idx, right_idx, original, left_end, end)
                        ):
                            return True
                        end = original.find(after, end + 1)
                start = original.find(before, start + 1)
    return False


def _has_exchange(payload: dict[str, Any], original: str) -> bool:
    """Validate a saved dialogue even when its reviewed excerpt was late in the clip."""
    content = payload.get("content")
    spans = content.get("spans") if isinstance(content, dict) else None
    if not isinstance(spans, list):
        return False
    last_idx: int | None = None
    last_slot: int | None = None
    last_end = 0
    cursor = 0
    for idx, span in enumerate(spans):
        if not isinstance(span, dict):
            last_idx = None
            last_slot = None
            continue
        slot = span.get("speaker_slot")
        text = span.get("text")
        if slot is None:
            if not isinstance(text, str):
                last_idx = None
                last_slot = None
                continue
            clean = text.strip()
            if clean:
                pos = original.find(clean, cursor)
                if pos < 0 or any(ch.isalnum() for ch in original[cursor:pos]):
                    last_idx = None
                    last_slot = None
                    continue
                cursor = pos + len(clean)
            continue
        if (
            type(slot) is not int
            or not 1 <= slot <= 16
            or not isinstance(text, str)
            or not text.strip()
        ):
            last_idx = None
            last_slot = None
            continue
        start = original.find(text, cursor)
        if start < 0:
            last_idx = None
            last_slot = None
            continue
        if (
            last_idx is not None
            and last_slot is not None
            and slot != last_slot
            and _pair_gap_ok(spans, last_idx, idx, original, last_end, start)
        ):
            return True
        last_idx = idx
        last_slot = slot
        last_end = start + len(text)
        cursor = last_end
    return False


def _turns(payload: dict[str, Any], excerpt: str) -> list[tuple[int, int, int]]:
    """Use only unique, ordered spans in the very text shown to the curator."""
    content = payload.get("content")
    spans = content.get("spans") if isinstance(content, dict) else None
    turns = []
    cursor = 0
    for span in spans if isinstance(spans, list) else []:
        if len(turns) >= 100:
            break
        if not isinstance(span, dict):
            continue
        slot = span.get("speaker_slot")
        text = span.get("text")
        if (
            type(slot) is not int
            or not 1 <= slot <= 16
            or not isinstance(text, str)
            or not text.strip()
        ):
            continue
        start = excerpt.find(text)
        if start < cursor or excerpt.find(text, start + 1) != -1:
            continue
        cursor = start + len(text)
        turns.append((start, cursor, slot))
    return turns


def _valid_dialogue_turn_pairs(
    payload: dict[str, Any], excerpt: str, original: str
) -> list[tuple[int, int]]:
    """Return 1-based `(i, i+1)` turn pairs from `_turns` accepted by `_valid_pair` and `_locate`."""
    turns = _turns(payload, excerpt)
    pairs: list[tuple[int, int]] = []
    for idx, ((a, b, one), (c, d, two)) in enumerate(pairwise(turns), start=1):
        if one == two:
            continue
        first = _locate(excerpt[a:b], excerpt, original, allow_two_char_cjk=True)
        reply = _locate(excerpt[c:d], excerpt, original, allow_two_char_cjk=True)
        if not first or not reply or reply[0] < first[1]:
            continue
        first_text = excerpt[first[0] : first[1]]
        reply_text = excerpt[reply[0] : reply[1]]
        if not dialogue_pair_lengths_ok(first_text, reply_text):
            continue
        if _valid_pair(payload, original, (first_text, reply_text)):
            pairs.append((idx, idx + 1))
    return pairs


def review_hint(row: Any, excerpt: str, *, blobs: Any = None) -> str:
    """Return only system-generated slot numbers and code point offsets, never a second transcript."""
    keys = set(row.keys())
    if "event_json" not in keys:
        return ""
    try:
        payload = json.loads(row["event_json"])
        ctx = payload.get("context") or {}
    except (TypeError, ValueError, AttributeError):
        return ""
    if not isinstance(ctx, dict) or not automatic(ctx) or ctx.get("speaker_assessment"):
        return ""
    spans = _turns(payload, excerpt)
    turns = " ".join(
        f"S{speaker}[{start}:{end}]#{i}" for i, (start, end, speaker) in enumerate(spans, start=1)
    )
    valid = ["uncertain", "ambient_media"]
    exchange = ""
    if "body_text" in keys:
        if blobs is not None:
            from .evidence_visibility import resolve_row_body

            original = resolve_row_body(row, blobs) or ""
        else:
            original = row["body_text"] or ""
    else:
        original = excerpt
    marked = _supports_note(payload, original)
    valid_pairs = _valid_dialogue_turn_pairs(payload, excerpt, original)
    if _PUBLIC_ADDRESS.search(original):
        valid.reverse()
    elif valid_pairs:
        valid = ["dialogue", "uncertain", "ambient_media"]
        exchange = "; exchange: audience=participants, verdict=dialogue, quote_turn < reply_turn"
        if len(spans) == 2:
            exchange += "; reply_turn must be 2 if present"
        else:
            pair_list = ",".join(f"#{i}->#{j}" for i, j in valid_pairs[:8])
            exchange += f"; valid_pairs={pair_list}"
    elif marked and _single_voice(payload) and personal_evidence(excerpt):
        valid.insert(0, "personal_note")
    telemetry: list[str] = []
    snr = ctx.get("snr_db")
    if _is_finite_number(snr):
        telemetry.append(f"snr={float(snr):.1f}dB")
    speech_s = ctx.get("speech_seconds")
    dur_s = ctx.get("duration_seconds")
    if (
        _is_finite_number(speech_s)
        and _is_finite_number(dur_s)
        and float(speech_s) >= 0.0
        and float(dur_s) > 0.0
    ):
        vad = max(0.0, min(1.0, float(speech_s) / float(dur_s)))
        telemetry.append(f"vad={vad:.2f}")
    telemetry_suffix = f"; {', '.join(telemetry)}" if telemetry else ""
    return (
        f"auto audio, marked={int(marked)}, turns={turns or 'unavailable'}, "
        f"verdict ∈ {' / '.join(valid)}{exchange}{telemetry_suffix}"
    )


def render_sample(sample: dict[str, Any], snippet: str | None = None) -> str:
    from .curation_safety import untrusted_excerpt

    raw_text = sample.get("snippet", "") if snippet is None else snippet
    text = untrusted_excerpt(raw_text)
    lines: list[str]
    if questions := sample.get("agent_questions"):
        cleaned_questions = [
            cleaned for q in questions if q and (cleaned := untrusted_excerpt(q))
        ]
        if cleaned_questions:
            prompts = " | ".join(cleaned_questions)
            lines = [f"[User answers] {text}", f"  [Agent questions, context only] {prompts}"]
        else:
            lines = [text]
    else:
        lines = [text]
    if hint := sample.get("review_hint"):
        lines.append(f"  ({untrusted_excerpt(hint)})")
    if mtg_line := format_meeting_context_line(sample.get("meeting_context") or {}):
        lines.append(f"  {mtg_line}")
    if surr_line := format_surrounding_context_line(sample.get("surrounding_context") or {}):
        lines.append(f"  {surr_line}")
    return "\n".join(lines)


def _locate(
    quote: Any,
    excerpt: str,
    original: str,
    *,
    allow_two_char_cjk: bool = False,
) -> tuple[int, int] | None:
    if not isinstance(quote, str) or len(quote) > 420:
        return None
    quote = quote.strip()
    alnum = sum(ch.isalnum() for ch in quote)
    enough_len = alnum >= 3 or (
        allow_two_char_cjk and sum(1 for ch in quote if "\u4e00" <= ch <= "\u9fff") >= 2
    )
    if not enough_len or excerpt.count(quote) != 1 or original.count(quote) != 1:
        return None
    start = excerpt.index(quote)
    return start, start + len(quote)


def _resolve_quote(
    j: dict[str, Any],
    turns: list[tuple[int, int, int]],
    excerpt: str,
    original: str,
    *,
    reply: bool = False,
    allow_two_char_cjk: bool = False,
) -> tuple[int, int] | None:
    """Accept an exact quote or an unambiguous turn number in this excerpt only.

    A numbered selection never repairs contradictory text. The same uniqueness
    and ordering checks apply to both representations.
    """
    field = "reply_turn" if reply else "quote_turn"
    text = j.get("reply_quote" if reply else "quote")
    if field not in j:
        return _locate(text, excerpt, original, allow_two_char_cjk=allow_two_char_cjk)
    index = j[field]
    if type(index) is not int or not 1 <= index <= len(turns):
        return None
    start, end, _ = turns[index - 1]
    if text in (None, ""):
        text = excerpt[start:end]
    located = _locate(text, excerpt, original, allow_two_char_cjk=allow_two_char_cjk)
    if located and start <= located[0] < located[1] <= end:
        return located
    return None


def _judge(
    j: dict[str, Any],
    payload: dict[str, Any],
    excerpt: str,
    original: str,
    *,
    ranges: list[list[int]] | None = None,
) -> str | None:
    def bind(bounds: tuple[int, int]) -> None:
        if ranges is not None:
            quote = excerpt[bounds[0] : bounds[1]]
            offset = original.index(quote)
            ranges.append([offset, offset + len(quote)])

    verdict = j.get("verdict")
    if verdict == "uncertain":
        return verdict
    turns = _turns(payload, excerpt)
    first = _resolve_quote(
        j, turns, excerpt, original, allow_two_char_cjk=(verdict == "dialogue")
    )
    public = bool(_PUBLIC_ADDRESS.search(original))
    if verdict == "ambient_media":
        return "ambient_media" if first else "uncertain"
    if public:
        return "uncertain"
    # Older custom skills only provide a verdict. When a scene or audience
    # is supplied it must agree. Neither field can override the source checks.
    if "scene" in j:
        if verdict == "personal_note" and j["scene"] != "private_task":
            return "uncertain"
        if verdict == "dialogue" and j["scene"] not in ("exchange", "dialogue"):
            return "uncertain"
    if "audience" in j:
        if verdict == "personal_note" and j["audience"] != "self":
            return "uncertain"
        if verdict == "dialogue" and j["audience"] != "participants":
            return "uncertain"
    if first is None:
        return None
    if verdict == "personal_note":
        if (
            _supports_note(payload, original, excerpt[first[0] : first[1]])
            and _single_voice(payload)
            and j.get("reply_quote") in (None, "")
            and j.get("reply_turn") is None
        ):
            if not personal_evidence(excerpt[first[0] : first[1]], original):
                return "uncertain"
            bind(first)
            return verdict
        return None
    if verdict != "dialogue":
        return None
    reply = _resolve_quote(
        j, turns, excerpt, original, reply=True, allow_two_char_cjk=True
    )
    if not reply or reply[0] < first[1]:
        return None
    first_text = excerpt[first[0] : first[1]]
    reply_text = excerpt[reply[0] : reply[1]]
    if not dialogue_pair_lengths_ok(first_text, reply_text):
        return None
    for (a, b, one), (c, d, two) in pairwise(turns):
        if (
            one != two
            and a <= first[0] < first[1] <= b
            and c <= reply[0] < reply[1] <= d
        ):
            if not _valid_pair(payload, original, (first_text, reply_text)):
                return None
            bind(first)
            bind(reply)
            return "dialogue"
    return None


def apply_reviews(
    conn: sqlite3.Connection,
    brief: dict[str, Any],
    parsed: dict[str, Any],
) -> tuple[set[str], set[str], dict[str, int]]:
    """Run under the same transaction and revision check as the daily commit.

    Anonymous dialogue can become a moment. Only a grounded, intentional
    personal note may also support a lasting claim about the recorder owner.
    """
    ids = set(brief.get("valid_evidence_ids") or [])
    moments, durable = set(ids), set(ids)
    revisions = dict(brief["evidence_revisions"])
    samples = {
        s["id"]: s.get("snippet", "")
        for ep in brief.get("episodes_packed") or []
        for s in ep.get("samples") or []
        if s.get("source") == "voice"
    }
    presented = {
        sample["id"]: ep for ep, items in review_episodes(brief).items() for sample in items
    }
    claims: dict[str, list[dict[str, Any]]] = defaultdict(list)
    judgments = parsed.get("audio_attributions")
    for j in judgments if isinstance(judgments, list) else []:
        if (
            isinstance(j, dict)
            and isinstance(j.get("evidence_id"), str)
            and j["evidence_id"] in samples
        ):
            claims[j["evidence_id"]].append(j)
    from .evidence_visibility import blob_store_for_conn, has_raw_blob_col, resolve_row_body

    now = now_ms()
    eff_blobs = blob_store_for_conn(conn)
    has_blob = has_raw_blob_col(conn)
    blob_col = ",r.body_blob_sha256" if has_blob else ""
    rows = conn.execute(
        f"""SELECT r.id,r.body_text{blob_col},r.event_json,r.privacy_tier,r.revision
           FROM json_each(?) ids CROSS JOIN raw_events r
           WHERE r.id=ids.value AND r.source='voice'
             AND r.deleted=0 AND (r.valid_until IS NULL OR r.valid_until > ?)""",
        (json.dumps(sorted(ids)), now),
    ).fetchall()
    has_retry_attempts: bool | None = None
    seen_voice_ids: set[str] = set()
    for row in rows:
        key = row["id"]
        seen_voice_ids.add(key)
        if row["privacy_tier"] not in ("shareable", "redacted"):
            moments.discard(key)
            durable.discard(key)
            continue
        expected_rev = revisions.get(key, row["revision"])
        if row["revision"] != expected_rev:
            moments.discard(key)
            durable.discard(key)
            continue
        try:
            payload = json.loads(row["event_json"] or "")
        except (TypeError, ValueError):
            moments.discard(key)
            durable.discard(key)
            continue
        if not isinstance(payload, dict):
            moments.discard(key)
            durable.discard(key)
            continue
        ctx = payload.get("context") or {}
        if not isinstance(ctx, dict):
            moments.discard(key)
            durable.discard(key)
            continue
        if not automatic(ctx):
            continue
        blob_sha = str(row["body_blob_sha256"] or "").strip() if has_blob else ""
        if not blob_sha:
            content_obj = payload.get("content")
            if isinstance(content_obj, dict):
                blob_sha = str(content_obj.get("body_blob_sha256") or "").strip()
        full_body = resolve_row_body(row, eff_blobs, strict=True)
        if full_body is None or (blob_sha and eff_blobs is None):
            moments.discard(key)
            durable.discard(key)
            continue
        if not ctx.get("speaker_assessment") and len(claims[key]) == 1:
            ranges: list[list[int]] = []
            verdict = _judge(
                claims[key][0], payload, samples[key], full_body, ranges=ranges
            )
            if verdict:
                updated_ctx = dict(ctx)
                updated_ctx["speaker_assessment"] = verdict
                if ranges:
                    updated_ctx["speaker_evidence"] = ranges
                cur = conn.execute(
                    """UPDATE raw_events SET event_json=json_set(event_json,'$.context',json(?)),
                           revision=revision+1,updated_at=?
                       WHERE id=? AND revision=? AND deleted=0
                         AND (valid_until IS NULL OR valid_until > ?)""",
                    (json.dumps(updated_ctx, ensure_ascii=False), now, key, expected_rev, now),
                )
                if cur.rowcount != 1:
                    moments.discard(key)
                    durable.discard(key)
                    continue
                ctx["speaker_assessment"] = verdict
                if ranges:
                    ctx["speaker_evidence"] = ranges
                revisions[key] = expected_rev + 1
        if key in presented and not ctx.get("speaker_assessment"):
            # Only an applied brief advances the queue. Never manufacture a
            # verdict for malformed, conflicting or missing model responses.
            if has_retry_attempts is None:
                has_retry_attempts = any(
                    col[1] == "attempts"
                    for col in conn.execute("PRAGMA table_info(voice_review_retries)").fetchall()
                )
            if has_retry_attempts:
                conn.execute(
                    """INSERT INTO voice_review_retries(raw_id, episode_id, attempts) VALUES(?, ?, 1)
                       ON CONFLICT(raw_id) DO UPDATE SET
                           seq = COALESCE((SELECT MAX(seq) FROM voice_review_retries), 0) + 1,
                           episode_id = excluded.episode_id,
                           attempts = voice_review_retries.attempts + 1""",
                    (key, presented[key]),
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO voice_review_retries(raw_id, episode_id) VALUES(?,?)",
                    (key, presented[key]),
                )
        if not supported_assessment(payload, full_body, purpose="moment"):
            moments.discard(key)
        if not supported_assessment(payload, full_body, purpose="memory"):
            durable.discard(key)
    for stale_voice_id in (set(samples) & ids) - seen_voice_ids:
        moments.discard(stale_voice_id)
        durable.discard(stale_voice_id)
    return durable, moments, revisions


def spoken_notes(conn: sqlite3.Connection, refs: set[str]) -> dict[str, str]:
    """Return each automatic personal note's single reviewed utterance.

    A recording identifier may cover ten minutes and many bookmarks. Legacy
    records with ambiguous positions require owner review for new paraphrases.
    """
    if not refs:
        return {}
    from .evidence_visibility import blob_store_for_conn, has_raw_blob_col, resolve_row_body

    eff_blobs = blob_store_for_conn(conn)
    blob_col = ", r.body_blob_sha256" if has_raw_blob_col(conn) else ""
    rows = conn.execute(
        f"""SELECT r.id, r.event_json, r.body_text{blob_col} FROM json_each(?) x
           CROSS JOIN raw_events r ON r.id=x.value
           WHERE r.source='voice' AND r.deleted=0""",
        (json.dumps(sorted(refs)),),
    )
    notes = {}
    for row in rows:
        payload = json.loads(row["event_json"])
        ctx = payload.get("context") or {}
        if not automatic(ctx) or ctx.get("speaker_assessment") != "personal_note":
            continue
        original = resolve_row_body(row, eff_blobs) or ""
        reviewed = reviewed_words(ctx, original)
        if reviewed is None:
            turns = marked_turns(ctx, (payload.get("content") or {}).get("spans"), original)
            reviewed = tuple(t["text"] for t in turns)
        notes[row["id"]] = reviewed[0].strip() if len(reviewed) == 1 else ""
    return notes


def unconfirmed_words(notes: dict[str, str], refs: list[str], body: str) -> set[str]:
    """A matching ID alone cannot establish a date, polarity or completion."""
    return {key for key in refs if key in notes and (not notes[key] or notes[key] != body.strip())}
