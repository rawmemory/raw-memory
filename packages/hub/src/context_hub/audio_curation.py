"""Apply the optional audio-narrative payload. The model never selects files or timestamps."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .atomic_io import atomic_write_json
from .audio_highlights import (
    find_benign_substring,
    marked_turns,
    matches_reviewed_turn,
    reviewed_words,
)
from .audio_narrative import build_fallback_timeline_days, verify_moment_quote_in_l0
from .cloud_files import local_file_stat, safe_directory
from .evidence_visibility import safe_text, voice_event
from .models import now_ms
from .voice_calendar import closing_dates_match, moment_dates_match

if TYPE_CHECKING:
    from .store import HubStore

logger = logging.getLogger(__name__)


def _record_drop(drop_reasons: dict[str, int] | None, reason: str, count: int = 1) -> None:
    if drop_reasons is not None and count > 0:
        drop_reasons[reason] = drop_reasons.get(reason, 0) + count


def _canonical_moment_quote(event: dict[str, Any], quote: str, transcript: str) -> str | None:
    context = event["context"]
    reviewed = reviewed_words(context, transcript)
    if reviewed is not None:
        for words in reviewed:
            matched = find_benign_substring(quote, words)
            if matched is not None:
                return matched
        return None
    if context.get("speaker_assessment") == "personal_note" and not (
        context.get("transcript_status") == "human_verified" and context.get("verified_at_ms")
    ):
        for hit in marked_turns(context, event.get("spans"), transcript):
            matched = find_benign_substring(quote, hit["text"])
            if matched is not None:
                return matched
        return None
    return find_benign_substring(quote, transcript)


def transcript_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _prior_doc(
    path: Path,
) -> tuple[dict[str, dict[str, Any]], str | None, list[str] | None]:
    if local_file_stat(path):
        try:
            doc = json.loads(path.read_text("utf-8"))
            moments = {
                m["evidence_id"]: m
                for s in doc["scenes"]
                for m in s["moments"]
                if isinstance(m.get("evidence_id"), str) and m.get("transcript_hash")
            }
            raw_closing = doc.get("nightly_closing")
            closing = raw_closing if isinstance(raw_closing, str) and raw_closing.strip() else None
            raw_ids = doc.get("nightly_closing_evidence_ids")
            closing_ids = (
                list(dict.fromkeys(raw_ids))
                if closing is not None
                and isinstance(raw_ids, list)
                and raw_ids
                and all(isinstance(i, str) and i for i in raw_ids)
                else None
            )
            return moments, closing, closing_ids
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    return {}, None, None


def save_audio_moments(
    store: HubStore,
    result: dict[str, Any],
    allowed: set[str],
    *,
    expected_revisions: dict[str, int] | None = None,
    drop_reasons: dict[str, int] | None = None,
) -> int:
    proposals = result.get("audio_moments")
    if not isinstance(proposals, list):
        return 0
    candidates: dict[str, dict[str, Any]] = {}
    for m in proposals:
        if not isinstance(m, dict) or not isinstance(m.get("evidence_id"), str):
            _record_drop(drop_reasons, "invalid_proposal")
            continue
        eid = m["evidence_id"]
        if eid not in allowed:
            _record_drop(drop_reasons, "not_in_allowed")
            continue
        candidates[eid] = m
    if not candidates:
        return 0
    voices = []
    with store._tx(False) as conn:
        for eid in candidates:
            row = conn.execute(
                """SELECT * FROM raw_events WHERE id=? AND source='voice' AND deleted=0
                      AND (valid_until IS NULL OR valid_until>?)""",
                (eid, now_ms()),
            ).fetchone()
            if expected_revisions is not None and (
                not row or expected_revisions.get(eid) != row["revision"]
            ):
                _record_drop(drop_reasons, "not_eligible_or_stale")
                continue
            if row and (event := voice_event(row, blobs=store.blobs)):
                voices.append(event)
            else:
                _record_drop(drop_reasons, "not_eligible_or_stale")
    days = build_fallback_timeline_days(voices, max_days=len(voices))
    by_id = {e["id"]: e for e in voices}
    transcripts = {e["id"]: e["body_text"] for e in voices}
    timeline_ids = {
        anchor["evidence_id"]
        for day in days.values()
        for scene in day["scenes"]
        for anchor in scene["moments"]
    }
    filtered_out = len(by_id) - len(timeline_ids & by_id.keys())
    if filtered_out > 0:
        _record_drop(drop_reasons, "filtered_by_timeline", filtered_out)
    target = store.data_dir / "mobile_narratives"
    target.mkdir(mode=0o700, exist_ok=True)
    if not safe_directory(target):
        _record_drop(drop_reasons, "unsafe_target_dir", len(timeline_ids))
        return 0
    saved = 0
    for date, day in days.items():
        path = target / f"{date}.json"
        if path.is_symlink() or (path.exists() and not local_file_stat(path)):
            day_cnt = sum(len(sc["moments"]) for sc in day["scenes"])
            _record_drop(drop_reasons, "unsafe_day_path", day_cnt)
            continue
        moments, prior_closing, prior_closing_ids = _prior_doc(path)
        prior_hashes = {eid: m.get("transcript_hash") for eid, m in moments.items()}
        accepted: set[str] = set()
        for scene in day["scenes"]:
            for anchor in scene["moments"]:
                eid = anchor["evidence_id"]
                candidate = candidates[eid]
                quote = str(candidate.get("verbatim_quote") or "").strip().strip("“”\"'「」『』")
                ok, reason = verify_moment_quote_in_l0(quote, transcripts[eid])
                if reason == "empty_optional":
                    _record_drop(drop_reasons, "empty_quote")
                    continue
                if not ok:
                    _record_drop(drop_reasons, reason)
                    continue
                if safe_text(quote) != quote:
                    _record_drop(drop_reasons, "quote_redacted")
                    continue
                if not matches_reviewed_turn(by_id[eid], quote):
                    _record_drop(drop_reasons, "quote_not_in_reviewed_turn")
                    continue
                if not moment_dates_match(by_id[eid], candidate):
                    _record_drop(drop_reasons, "calendar_mismatch")
                    continue
                canonical_quote = _canonical_moment_quote(by_id[eid], quote, transcripts[eid]) or quote
                if safe_text(canonical_quote) != canonical_quote:
                    _record_drop(drop_reasons, "quote_redacted")
                    continue
                moments[eid] = {
                    "evidence_id": eid,
                    "transcript_hash": transcript_hash(transcripts[eid]),
                    "headline": safe_text(candidate.get("headline") or anchor["headline"])[:16],
                    "summary": safe_text(candidate.get("summary") or canonical_quote)[:320],
                    "scene_title": safe_text(candidate.get("scene_title"))[:36],
                    "verbatim_quote": canonical_quote,
                }
                accepted.add(eid)
        if not accepted:
            continue
        closing: str | None = None
        closing_ids: list[str] | None = None
        closings = result.get("nightly_closings")
        for c in closings if isinstance(closings, list) else []:
            ids = c.get("evidence_ids") if isinstance(c, dict) else None
            if (
                isinstance(ids, list)
                and ids
                and all(isinstance(i, str) and i in accepted for i in ids)
            ):
                dedup_ids = list(dict.fromkeys(ids))
                text = safe_text(c.get("text"))[:480]
                if text and closing_dates_match(text, (by_id[i] for i in dedup_ids)):
                    closing = text
                    closing_ids = dedup_ids
                    break
        edited_prior = any(
            eid in prior_hashes and prior_hashes[eid] != moments[eid]["transcript_hash"]
            for eid in accepted
        )
        if closing is None and prior_closing is not None and not edited_prior:
            closing = prior_closing
            closing_ids = prior_closing_ids
        # Only a description overlay. All audio anchors, dates, IDs and grouping are
        # rebuilt from the current eligible L0 events at export time.
        doc_out: dict[str, Any] = {
            "schema_version": 1,
            "date": date,
            "nightly_closing": closing,
            "scenes": [{"moments": list(moments.values())}],
        }
        if closing is not None and closing_ids:
            doc_out["nightly_closing_evidence_ids"] = list(closing_ids)
        atomic_write_json(path, doc_out)
        saved += len(accepted)
    if drop_reasons:
        logger.debug("save_audio_moments saved=%d drops=%s", saved, drop_reasons)
    return saved
