"""Deterministic Audio Narrative Fidelity Gates, Ambient-Media Pre-Screener & Timeline Builder.

Enforces three non-negotiable quality contracts for Record for Agent 2.0 always-on voice streams:
1. **100% L0 Verbatim Quote Fidelity**: Every `verbatim_quote` in a timeline moment must match
   an actual substring of the cited `evidence_id`'s L0 transcript with literal punctuation, signs and whitespace preserved. Hallucinated quotes are deterministically stripped or flagged.
2. **Ambient-Media & Silence Pre-Screening**: Low speech-ratio segments and suspected background
   media playback (broadcasts/podcasts/short videos without user participation) are quarantined
   from long-term memory promotion.
3. **Deterministic Baseline Timeline Builder**: Even before an LLM Curator pass produces enriched
   narratives via `audio-narrative/SKILL.md`, shareable voice events cluster into clean scenes and
   verifiable micro-moments with exact audio playback anchors.
"""

from __future__ import annotations

import datetime
import json
import math
import re
import unicodedata
from typing import Any

from .audio_highlights import find_benign_substring, marked_turns, offsets, reviewed_words
from .privacy import redact_sensitive_text
from .recording_calendar import recording_zone
from .scene_location import scene_label

_PUNCT_SPACE_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")
_AMBIENT_MEDIA_CUES_RE = re.compile(
    r"(?:欢迎收听|本期节目|点赞关注|一键三连|订阅本频道|点击下方链接|广告时间|接下来请听|"
    r"subscribe to (?:our|the) channel|like and subscribe|brought to you by|welcome back to the podcast)",
    re.I,
)


def normalize_for_quote_match(text: str) -> str:
    """Normalize unicode width, case, punctuation, and whitespace for strict substring checks."""
    if not text:
        return ""
    nfkc = unicodedata.normalize("NFKC", text).lower()
    return _PUNCT_SPACE_RE.sub("", nfkc)


def verify_moment_quote_in_l0(quote: str, l0_transcript: str) -> tuple[bool, str]:
    """Verify whether `quote` appears verbatim inside `l0_transcript`.

    Returns ``(ok, reason)``. Empty quotes are treated as valid (optional field).
    Preserves strict fidelity (zero hallucinated words, exact numeric signs, decimal
    points, punctuation kind, and case) while allowing benign whitespace collapsing,
    trailing ellipsis, and full/half-width `, . ? ! :` equivalents.
    """
    clean_q = (quote or "").strip().strip("“”\"'「」『』")
    if not clean_q:
        return True, "empty_optional"
    norm_q = normalize_for_quote_match(clean_q)
    if len(norm_q) < 2:
        return False, "quote_too_short"
    norm_l0 = normalize_for_quote_match(l0_transcript or "")
    if not norm_l0:
        return False, "missing_l0_transcript"
    if find_benign_substring(clean_q, l0_transcript) is not None:
        return True, "exact_normalized_substring"
    return False, "quote_not_found_in_l0"


def classify_ambient_media_signal(event: dict[str, Any]) -> dict[str, Any]:
    """Deterministic pre-screen for silence and background media playback.

    Never relies on speaker embeddings alone: combines capture telemetry (`speech_ratio`),
    speaker/context cues (`ambient_media` tags or broadcast phrasing), and user-interaction hints.
    """
    ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
    text = str(event.get("body_text") or event.get("text") or "").strip()
    speech_ratio = ctx.get("speech_ratio")
    has_markers = bool(offsets(ctx))

    if not text:
        return {"is_low_signal": True, "reason": "empty_transcript", "category": "silence"}
    if (
        isinstance(speech_ratio, (int, float))
        and not isinstance(speech_ratio, bool)
        and float(speech_ratio) < 0.05
        and not has_markers
    ):
        return {"is_low_signal": True, "reason": "low_speech_ratio", "category": "silence"}
    speech_seconds = ctx.get("speech_seconds")
    duration_seconds = ctx.get("duration_seconds")
    if (
        isinstance(speech_seconds, (int, float))
        and not isinstance(speech_seconds, bool)
        and isinstance(duration_seconds, (int, float))
        and not isinstance(duration_seconds, bool)
        and math.isfinite(float(speech_seconds))
        and math.isfinite(float(duration_seconds))
        and float(speech_seconds) >= 0
        and float(duration_seconds) > 0
        and float(speech_seconds) / float(duration_seconds) < 0.05
        and not has_markers
        and len(normalize_for_quote_match(text)) < 30
    ):
        return {"is_low_signal": True, "reason": "low_vad_speech_ratio", "category": "silence"}
    if (
        ctx.get("ambient_media") is True
        or str(ctx.get("speaker_classification") or "") == "ambient_media"
        or ctx.get("speaker_assessment") == "ambient_media"
    ):
        return {
            "is_low_signal": True,
            "reason": "tagged_ambient_media",
            "category": "ambient_media",
        }
    if (
        _AMBIENT_MEDIA_CUES_RE.search(text)
        and ctx.get("self_speaker_present") is not True
    ):
        return {"is_low_signal": True, "reason": "broadcast_media_cue", "category": "ambient_media"}
    if len(normalize_for_quote_match(text)) < 4 and not has_markers:
        return {"is_low_signal": True, "reason": "too_short_utterance", "category": "noise"}
    return {"is_low_signal": False, "reason": "active_speech", "category": "conversation"}


def validate_and_filter_timeline_day(
    doc: dict[str, Any],
    l0_texts_by_evidence_id: dict[str, str],
    *,
    drop_unverified_moments: bool = False,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Validate an enriched `timeline/YYYY-MM-DD.json` document against shareable L0 transcripts.

    - Moments referencing missing or private (`local_only` / `vault`) `evidence_id` are dropped.
    - Quotes failing `verify_moment_quote_in_l0` are stripped (or the moment dropped if strict).
    - Redacts sensitive patterns defense-in-depth before mobile export.
    """
    stats = {
        "moments_in": 0,
        "moments_kept": 0,
        "moments_dropped_private_or_missing": 0,
        "quotes_verified": 0,
        "quotes_stripped_unfaithful": 0,
    }
    clean_scenes: list[dict[str, Any]] = []
    for scene in list(doc.get("scenes") or []):
        if not isinstance(scene, dict):
            continue
        clean_moments: list[dict[str, Any]] = []
        for moment in list(scene.get("moments") or []):
            if not isinstance(moment, dict):
                continue
            stats["moments_in"] += 1
            ev_id = str(moment.get("evidence_id") or "").strip()
            if not ev_id or ev_id not in l0_texts_by_evidence_id:
                stats["moments_dropped_private_or_missing"] += 1
                continue

            l0_text = l0_texts_by_evidence_id[ev_id]
            raw_quote = str(moment.get("verbatim_quote") or "").strip().strip("“”\"'「」『』")
            verified_quote: str | None = None
            if raw_quote:
                ok, reason = verify_moment_quote_in_l0(raw_quote, l0_text)
                matched = (
                    find_benign_substring(raw_quote, l0_text)
                    if ok and reason != "empty_optional"
                    else None
                )
                redacted_q, _ = redact_sensitive_text(raw_quote)
                redacted_matched, _ = (
                    redact_sensitive_text(matched) if matched is not None else ("", [])
                )
                if (
                    ok
                    and reason != "empty_optional"
                    and matched is not None
                    and redacted_q == raw_quote
                    and redacted_matched == matched
                ):
                    verified_quote = matched
                    stats["quotes_verified"] += 1
                else:
                    stats["quotes_stripped_unfaithful"] += 1
                    if drop_unverified_moments:
                        continue

            headline, _ = redact_sensitive_text(str(moment.get("headline") or "").strip())
            summary, _ = redact_sensitive_text(str(moment.get("summary") or "").strip())
            raw_anchor = moment.get("audio_anchor")
            clean_anchor = None
            if isinstance(raw_anchor, dict):
                seg_id = str(raw_anchor.get("segment_id") or "").strip()
                rel_p = str(raw_anchor.get("relative_path") or "").strip() or None
                if rel_p and (".." in rel_p or rel_p.startswith("/")):
                    rel_p = None
                if seg_id:
                    clean_anchor = {
                        "segment_id": seg_id[:128],
                        "relative_path": rel_p,
                        "offset_seconds": max(0.0, float(raw_anchor.get("offset_seconds") or 0.0)),
                        "duration_seconds": max(
                            0.0, float(raw_anchor.get("duration_seconds") or 0.0)
                        ),
                    }
            clean_moment: dict[str, Any] = {
                "moment_id": str(moment.get("moment_id") or f"mom_{ev_id}"),
                "time_label": str(moment.get("time_label") or ""),
                "icon": str(moment.get("icon") or "waveform"),
                "headline": headline[:16] or "语音片段",
                "summary": summary[:320],
                "verbatim_quote": verified_quote,
                "evidence_id": ev_id,
                "audio_anchor": clean_anchor,
            }
            clean_moments.append(clean_moment)
            stats["moments_kept"] += 1

        if clean_moments:
            scene_title, _ = redact_sensitive_text(str(scene.get("title") or "语音记录").strip())
            loc_redacted = scene_label(scene.get("location_hint"))
            if scene.get("location_hint") and loc_redacted is None:
                # Old generated scene titles may include the original hint.
                scene_title = "语音记录"
            try:
                started_ms = int(scene.get("started_at_ms") or 0)
            except (TypeError, ValueError):
                started_ms = 0
            try:
                ended_ms = int(scene.get("ended_at_ms") or 0)
            except (TypeError, ValueError):
                ended_ms = 0
            clean_scenes.append(
                {
                    "scene_id": str(scene.get("scene_id") or f"scn_{len(clean_scenes) + 1}"),
                    "title": scene_title[:80],
                    "location_hint": loc_redacted,
                    "started_at_ms": started_ms,
                    "ended_at_ms": ended_ms,
                    "moments": clean_moments,
                }
            )

    closing_raw = str(doc.get("nightly_closing") or "").strip()
    closing, _ = redact_sensitive_text(closing_raw) if closing_raw else ("", [])
    raw_badge = doc.get("daily_badge") if isinstance(doc.get("daily_badge"), dict) else {}
    badge_theme, _ = redact_sensitive_text(str(raw_badge.get("theme") or "日常记录").strip())
    result = {
        "schema_version": 1,
        "date": str(doc.get("date") or ""),
        "daily_badge": {
            "symbol": str(raw_badge.get("symbol") or "waveform")[:40],
            "theme": badge_theme[:60] or "日常记录",
        },
        "nightly_closing": closing[:480] or None,
        "scenes": clean_scenes,
    }
    return result, stats


def _extract_natural_quote(text: str, max_len: int = 44) -> str | None:
    for seg in _SENTENCE_SPLIT_RE.split(text.strip()):
        cleaned = seg.strip()
        if len(normalize_for_quote_match(cleaned)) >= 4:
            return cleaned[:max_len]
    return None


def build_fallback_timeline_days(
    voice_events: list[dict[str, Any]],
    *,
    max_days: int = 30,
    scene_gap_minutes: int = 25,
) -> dict[str, dict[str, Any]]:
    """Deterministically cluster shareable voice events into baseline `timeline/YYYY-MM-DD.json` docs.

    Used automatically when no LLM-curated narrative exists for a given day yet, so mobile users
    immediately see scene-grouped moments with verifiable L0 quotes and exact playback anchors.
    """
    from .speaker_review import supported_assessment

    by_day: dict[str, list[dict[str, Any]]] = {}
    for ev in sorted(voice_events, key=lambda e: int(e.get("t_start") or 0)):
        if str(ev.get("privacy_tier") or "local_only") not in {"shareable", "redacted"}:
            continue
        ctx = ev.get("context") if isinstance(ev.get("context"), dict) else {}
        raw_text = str(ev.get("body_text") or ev.get("text") or "")
        spans = ev.get("spans")
        if not isinstance(spans, list):
            ev_content = ev.get("content") if isinstance(ev.get("content"), dict) else {}
            spans = ev_content.get("spans")
            if not isinstance(spans, list) and isinstance(ev.get("event_json"), str):
                try:
                    ev_payload = json.loads(ev["event_json"])
                    if isinstance(ev_payload, dict):
                        c = ev_payload.get("content")
                        if isinstance(c, dict):
                            spans = c.get("spans")
                        if not ctx and isinstance(ev_payload.get("context"), dict):
                            ctx = ev_payload["context"]
                except (TypeError, ValueError):
                    pass
        payload = {"context": ctx, "content": {"spans": spans if isinstance(spans, list) else []}}
        if not supported_assessment(payload, raw_text, purpose="moment"):
            continue
        screen = classify_ambient_media_signal(ev)
        if screen["is_low_signal"]:
            continue
        t_start = int(ev.get("t_start") or 0)
        if t_start <= 0:
            continue
        tz = recording_zone(ctx) or datetime.UTC
        day_str = datetime.datetime.fromtimestamp(t_start / 1000.0, tz=tz).strftime("%Y-%m-%d")
        by_day.setdefault(day_str, []).append(ev)

    selected_days = sorted(by_day.keys(), reverse=True)[: max(1, max_days)]
    docs: dict[str, dict[str, Any]] = {}
    gap_ms = scene_gap_minutes * 60 * 1000

    for day_str in selected_days:
        day_events = by_day[day_str]
        scenes: list[dict[str, Any]] = []
        current_scene_events: list[dict[str, Any]] = []
        prev_end = -1
        prev_loc: str | None = None
        prev_zone = None

        for ev in day_events:
            t_start = int(ev.get("t_start") or 0)
            t_end = max(t_start, int(ev.get("t_end") or t_start))
            ctx = ev.get("context") if isinstance(ev.get("context"), dict) else {}
            loc_label = scene_label(ctx.get("coarse_location_label"))
            zone = recording_zone(ctx)
            if current_scene_events and (
                (prev_end > 0 and (t_start - prev_end) > gap_ms)
                # An empty label is also a boundary. A nearby recording cannot
                # supply a place after opt-out, in the background or before consent.
                or loc_label != prev_loc
                or zone != prev_zone
            ):
                scenes.append(_render_scene(day_str, len(scenes) + 1, current_scene_events))
                current_scene_events = []
            current_scene_events.append(ev)
            prev_end = t_end
            prev_zone = zone
            prev_loc = loc_label

        if current_scene_events:
            scenes.append(_render_scene(day_str, len(scenes) + 1, current_scene_events))

        total_moments = sum(len(s["moments"]) for s in scenes)
        docs[day_str] = {
            "schema_version": 1,
            "date": day_str,
            "daily_badge": {
                "symbol": "waveform" if total_moments < 4 else "sparkles",
                "theme": f"记录了 {total_moments} 段对话",
            },
            "nightly_closing": None,
            "scenes": scenes,
        }
    return docs


def _render_scene(day_str: str, index: int, events: list[dict[str, Any]]) -> dict[str, Any]:
    first = events[0]
    first_ctx = first.get("context") if isinstance(first.get("context"), dict) else {}
    tz = recording_zone(first_ctx) or datetime.UTC
    t_start = int(first.get("t_start") or 0)
    t_end = max(int(e.get("t_end") or e.get("t_start") or 0) for e in events)
    hour = datetime.datetime.fromtimestamp(t_start / 1000.0, tz=tz).hour
    period = "凌晨" if hour < 6 else ("上午" if hour < 12 else ("下午" if hour < 18 else "晚间"))
    loc_label = scene_label(first_ctx.get("coarse_location_label"))
    scene_title = f"{period} · {loc_label}" if loc_label else f"{period}语音片段"

    moments: list[dict[str, Any]] = []
    for ev in events:
        ev_id = str(ev.get("id") or "")
        ctx = ev.get("context") if isinstance(ev.get("context"), dict) else {}
        ev_t = int(ev.get("t_start") or 0)
        ev_end = max(ev_t, int(ev.get("t_end") or ev_t))
        time_label = datetime.datetime.fromtimestamp(ev_t / 1000.0, tz=tz).strftime("%H:%M")
        if recording_zone(ctx) is None:
            time_label += " UTC"
        raw_text = str(ev.get("body_text") or ev.get("text") or "").strip()
        reviewed = reviewed_words(ctx, raw_text)
        if reviewed is not None:
            if not reviewed:
                continue
            focus = reviewed[0]
        else:
            highlights = marked_turns(ctx, ev.get("spans"), raw_text)
            focus = highlights[0]["text"] if highlights else raw_text
        redacted_text, _ = redact_sensitive_text(focus)
        quote = _extract_natural_quote(focus)
        if quote and (redact_sensitive_text(quote)[0] != quote or quote not in raw_text):
            quote = None
        headline_src = quote or redacted_text
        headline = headline_src if len(headline_src) <= 16 else headline_src[:15] + "…"
        summary = redacted_text[:140] + ("…" if len(redacted_text) > 140 else "")

        rel_path = str(ctx.get("audio_relative_path") or "").strip() or None
        if rel_path and not re.fullmatch(
            r"Recordings/\d{4}-\d{2}-\d{2}/[\w-]+\.(?:caf|m4a)", rel_path
        ):
            rel_path = None
        seg_id = str(ev.get("source_id") or "")
        anchor = (
            {
                "segment_id": seg_id,
                "relative_path": rel_path,
                "offset_seconds": 0.0,
                "duration_seconds": round(max(1.0, (ev_end - ev_t) / 1000.0), 1),
            }
            if seg_id
            else None
        )
        moments.append(
            {
                "moment_id": f"mom_{ev_id}",
                "time_label": time_label,
                "icon": "waveform",
                "headline": headline or "语音记录",
                "summary": summary,
                "verbatim_quote": quote,
                "evidence_id": ev_id,
                "audio_anchor": anchor,
            }
        )

    return {
        "scene_id": f"scn_{day_str}_{index:02d}",
        "title": scene_title,
        "location_hint": loc_label,
        "started_at_ms": t_start,
        "ended_at_ms": t_end,
        "moments": moments,
    }
