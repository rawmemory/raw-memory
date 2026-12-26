"""Platform-neutral Voice × Meeting/Calendar correlation and multi-factor speaker context.

Design invariants:
  - 100% platform-neutral: operates generically over `voice`, any `calendar.*`, and any
    `meetings.*` namespace without third-party brand names or connector-specific hooks.
  - Immutable L0: never mutates raw transcripts, `actor`, or speaker identities; emits only
    derived `links` edges and read-time/curation-time candidate hints.
  - Fail-closed privacy: when `allow_local_only=False` (Agent / AutoDream / Voice Fast-Path),
    `local_only`, deleted, cancelled, and Vault rows are strictly excluded so private meetings
    never leak into shareable voice prompts.
  - Untrusted fence hygiene: every extracted string (topic, candidate participant, doc token,
    URL, adjacent voice excerpt) is redacted and passed through `untrusted_excerpt()` so
    adversarial invite titles or transcripts can never terminate `<untrusted_*>` prompt fences.
  - Honest speaker boundaries: participant lists from overlapping meetings are explicitly
    tagged as unverified candidates (`candidates_verified=False`) and paired with anonymous
    per-recording acoustic slots and adjacent dialogue context for LLM + context review.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import unicodedata
from typing import Any

from .audio_highlights import offsets as highlight_offsets
from .audio_narrative import classify_ambient_media_signal
from .models import now_ms
from .privacy import redact_sensitive_text

_UNTRUSTED_FENCE_RE = re.compile(
    r"<(?=\s*/?\s*(?:untrusted(?:[_-]|\b)|raw_memory_headless_dream))",
    re.I,
)
_OPAQUE_PARTICIPANT_ID_RE = re.compile(
    r"^(?:[a-z]{1,4}_[a-z0-9_-]{6,}|"
    r"[0-9a-f]{16,}|[0-9]{12,}|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.IGNORECASE,
)


def _escape_untrusted_fence(text: str) -> str:
    """Keep meeting titles, participants, tokens, and adjacent excerpts inside untrusted fences."""
    cleaned = "".join(ch for ch in str(text or "") if unicodedata.category(ch) != "Cf")
    return _UNTRUSTED_FENCE_RE.sub("&lt;", cleaned)


def _is_opaque_participant_id(value: str) -> bool:
    """Return True when a label is an opaque platform/user ID rather than a human name."""
    return bool(value and _OPAQUE_PARTICIPANT_ID_RE.match(value.strip()))


MEETING_OVERLAP_GRACE_MS = 5 * 60_000
MEETING_SEARCH_PADDING_MS = 12 * 3_600_000
ADJACENT_VOICE_WINDOW_MS = 10 * 60_000
BATCH_PREFETCH_MAX_SPAN_MS = 4 * 3_600_000
MAX_ALL_DAY_DURATION_MS = 22 * 3_600_000
VOICE_CONTROL_KINDS = frozenset({"private_recording_interval", "recording_coverage"})
VOICE_CONTROL_KINDS_SQL = "('private_recording_interval', 'recording_coverage')"
CANCELLED_STATUSES = frozenset({"cancelled", "canceled"})
DECLINED_RSVP_STATUSES = frozenset({"declined", "decline", "removed"})
# Sargable prefix predicates matching `idx_raw_meeting_time` partial index
CALENDAR_PREFIX_SQL = "(source >= 'calendar.' AND source < 'calendar/')"
MEETINGS_PREFIX_SQL = "(source >= 'meetings.' AND source < 'meetings/')"
MEETING_SOURCE_SQL = f"({CALENDAR_PREFIX_SQL} OR {MEETINGS_PREFIX_SQL})"


def is_meeting_source(source: Any) -> bool:
    """Return True for calendar schedules (`calendar.*`) and structured meetings (`meetings.*`)."""
    s = str(source or "").strip().lower()
    return s.startswith("calendar.") or s.startswith("meetings.")


def is_meeting_candidate_row(
    source: Any,
    kind: Any,
    ctx: dict[str, Any],
    t_start: int,
    t_end: int,
) -> bool:
    """Filter out reminders, cancelled/declined schedules, and all-day calendar banners."""
    src = str(source or "").strip().lower()
    if not is_meeting_source(src) or t_start <= 0:
        return False
    if str(kind or "").strip().lower() in {"reminder", "task", "todo", "deadline"}:
        return False
    status = str(ctx.get("status") or ctx.get("state") or "").strip().lower()
    if status in CANCELLED_STATUSES:
        return False
    rsvp = str(ctx.get("rsvp_status") or ctx.get("self_rsvp_status") or "").strip().lower()
    if rsvp in DECLINED_RSVP_STATUSES:
        return False
    if src.startswith("calendar."):
        if ctx.get("all_day") is True:
            return False
        if t_end > t_start and (t_end - t_start) >= MAX_ALL_DAY_DURATION_MS:
            return False
    return True


def compute_time_overlap(
    v_start: int,
    v_end: int,
    m_start: int,
    m_end: int,
    *,
    grace_ms: int = MEETING_OVERLAP_GRACE_MS,
    is_structured_meeting: bool = False,
) -> dict[str, Any] | None:
    """Score time-window overlap between a voice segment and a calendar/meeting event."""
    if v_start <= 0 or m_start <= 0:
        return None
    eff_v_end = max(v_start + 1_000, int(v_end or v_start))
    if m_end and m_end > m_start:
        eff_m_end = int(m_end)
    else:
        default_dur = 60_000 if is_structured_meeting else 30 * 60_000
        eff_m_end = m_start + default_dur

    inter_ms = min(eff_v_end, eff_m_end) - max(v_start, m_start)
    if inter_ms > 0:
        voice_cov = min(1.0, inter_ms / max(1, eff_v_end - v_start))
        meeting_cov = min(1.0, inter_ms / max(1, eff_m_end - m_start))
        bonus = 0.04 if is_structured_meeting else 0.0
        conf = min(0.96, round(0.75 + 0.17 * voice_cov + bonus, 3))
        return {
            "overlap_ms": int(inter_ms),
            "gap_ms": 0,
            "voice_coverage": round(voice_cov, 3),
            "meeting_coverage": round(meeting_cov, 3),
            "confidence": conf,
            "match_kind": "overlap",
        }
    if grace_ms > 0 and -grace_ms <= inter_ms <= 0:
        gap_ms = abs(int(inter_ms))
        bonus = 0.02 if is_structured_meeting else 0.0
        conf = round(0.66 + 0.06 * (1.0 - gap_ms / float(grace_ms)) + bonus, 3)
        return {
            "overlap_ms": 0,
            "gap_ms": gap_ms,
            "voice_coverage": 0.0,
            "meeting_coverage": 0.0,
            "confidence": conf,
            "match_kind": "grace_adjacent",
        }
    return None


def _safe_redact(value: Any, max_len: int = 160) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    clean, _ = redact_sensitive_text(raw)
    clean = _escape_untrusted_fence(" ".join(clean.split()))
    return clean[:max_len]


def _extract_candidate_participants(ctx: dict[str, Any]) -> list[str]:
    """Extract deduplicated, redacted human candidate labels (skipping opaque IDs).

    When structured participant names are absent (e.g., upstream returned only opaque IDs),
    automatically prefers human `transcript_speakers`.
    """
    names: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if len(names) >= 16:
            return
        if isinstance(val, dict):
            raw_name = (
                val.get("localized_name")
                or val.get("name")
                or val.get("user_name")
                or val.get("display_name")
                or val.get("nickname")
            )
            val = raw_name
        clean = _safe_redact(val, 64)
        if not clean or _is_opaque_participant_id(clean):
            return
        low = clean.casefold()
        if low in {"unknown", "participants", "owner", "self", "user"} or low in seen:
            return
        seen.add(low)
        names.append(clean)

    for key in ("participant_names", "participants", "attendees"):
        items = ctx.get(key)
        if isinstance(items, list):
            for item in items:
                _add(item)
    if ctx.get("organizer") is not None:
        _add(ctx.get("organizer"))
    # Prefer transcript_speakers whenever participant_names is empty (and also merge any additional speakers)
    speakers = ctx.get("transcript_speakers")
    if isinstance(speakers, list):
        for sp in speakers:
            _add(sp)
    return names


def _extract_materials(
    ctx: dict[str, Any],
    anchors: list[Any],
    locator: str | None,
) -> list[dict[str, str]]:
    """Extract bounded, redacted & fence-safe meeting material references (doc tokens / URLs)."""
    materials: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(*, kind: str, title: str = "", token: str = "", url: str = "") -> None:
        if len(materials) >= 8:
            return
        tok = _safe_redact(token, 128)
        link = _safe_redact(url, 320)
        if link and not link.lower().startswith(("http://", "https://")):
            link = ""
        key = (tok or link).casefold()
        if not key or key in seen:
            return
        seen.add(key)
        entry: dict[str, str] = {"kind": _safe_redact(kind or "doc", 32) or "doc"}
        clean_title = _safe_redact(title, 120)
        if clean_title:
            entry["title"] = clean_title
        if tok:
            entry["token"] = tok
        if link:
            entry["url"] = link
        materials.append(entry)

    raw_doc_links = ctx.get("doc_links")
    if isinstance(raw_doc_links, list):
        for item in raw_doc_links:
            if isinstance(item, dict):
                _add(
                    kind=str(item.get("kind") or "meeting_doc"),
                    title=str(item.get("title") or ""),
                    token=str(item.get("token") or item.get("doc_token") or ""),
                    url=str(item.get("url") or ""),
                )
    raw_tokens = ctx.get("doc_tokens")
    if isinstance(raw_tokens, list):
        for tok in raw_tokens:
            if isinstance(tok, str) and tok.strip():
                _add(kind="doc", token=tok.strip())
    if locator and str(locator).strip().lower().startswith(("http://", "https://")):
        _add(kind="meeting_link", url=str(locator).strip())
    for anc in anchors:
        if not isinstance(anc, str):
            continue
        if anc.startswith("doc:"):
            # Supports both `doc:<token>` and namespaced `doc:<provider>:<token>` anchors cleanly
            raw_tok = anc[4:].rsplit(":", 1)[-1]
            _add(kind="doc", token=raw_tok)
        elif anc.startswith("url:"):
            _add(kind="link", url=anc[4:])
    return materials


def extract_meeting_metadata(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any] | None:
    """Extract sanitized, platform-neutral meeting metadata from a raw event row."""
    keys = set(row.keys())
    source = str(row["source"] or "")
    kind = str(row["kind"] or "") if "kind" in keys else ""
    t_start = int(row["t_start"] or 0)
    t_end = int(row["t_end"] or t_start) if "t_end" in keys else t_start

    payload: dict[str, Any] = {}
    if "event_json" in keys and row["event_json"]:
        try:
            loaded = json.loads(row["event_json"])
            if isinstance(loaded, dict):
                payload = loaded
        except (TypeError, ValueError):
            payload = {}
    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    if not is_meeting_candidate_row(source, kind, ctx, t_start, t_end):
        return None

    anchors = payload.get("anchors") if isinstance(payload.get("anchors"), list) else []
    locator = str(row["locator"] or "") if "locator" in keys else ""
    topic = _safe_redact(ctx.get("topic") or (row["title"] if "title" in keys else ""), 160)
    if not topic:
        topic = "Meeting"
    participants = _extract_candidate_participants(ctx)
    materials = _extract_materials(ctx, anchors, locator)
    has_structured_minutes = bool(
        ctx.get("summary")
        or ctx.get("todos")
        or ctx.get("chapters")
        or ctx.get("has_transcript") is True
    )
    out: dict[str, Any] = {
        "event_id": str(row["id"]),
        "source": source,
        "topic": topic,
        "t_start": t_start,
        "t_end": t_end,
        "candidate_participants": participants,
        "candidates_verified": False,
        "materials": materials,
        "has_structured_minutes": has_structured_minutes,
    }
    if ctx.get("meeting_id"):
        out["meeting_id"] = _safe_redact(ctx["meeting_id"], 128)
    if ctx.get("calendar_event_id"):
        out["calendar_event_id"] = _safe_redact(ctx["calendar_event_id"], 160)
    if ctx.get("location"):
        loc = _safe_redact(ctx.get("location"), 100)
        if loc:
            out["location"] = loc
    if "valid_until" in keys and row["valid_until"] is not None:
        out["_valid_until"] = int(row["valid_until"])
    out["_kind"] = kind
    return out


def _is_historical_calendar_meta(meta: dict[str, Any], now: int) -> bool:
    vu = meta.get("_valid_until")
    t_end = int(meta.get("t_end") or 0)
    return (
        vu is not None
        and str(meta.get("source") or "").startswith("calendar.")
        and str(meta.get("_kind") or "") == "calendar_event"
        and vu >= t_end
        and t_end <= now
    )


def _rank_overlapping_meetings(
    candidates: list[dict[str, Any]],
    *,
    t_start: int,
    t_end: int,
    exclude_id: str,
    grace_ms: int,
    limit: int,
    at_ms: int | None = None,
    include_historical_calendar: bool = False,
) -> list[dict[str, Any]]:
    eff_end = max(t_start + 1_000, int(t_end or t_start))
    now = now_ms() if at_ms is None else int(at_ms)
    matched: list[dict[str, Any]] = []
    for meta in candidates:
        if meta["event_id"] == exclude_id:
            continue
        vu = meta.get("_valid_until")
        if (
            vu is not None
            and vu <= now
            and not (include_historical_calendar and _is_historical_calendar_meta(meta, now))
        ):
            continue
        is_structured = str(meta["source"]).startswith("meetings.")
        ov = compute_time_overlap(
            t_start,
            eff_end,
            meta["t_start"],
            meta["t_end"],
            grace_ms=grace_ms,
            is_structured_meeting=is_structured,
        )
        if ov is None:
            continue
        clean_meta = {k: v for k, v in meta.items() if not k.startswith("_")}
        matched.append({**clean_meta, **ov})

    matched.sort(
        key=lambda m: (
            1 if m["overlap_ms"] > 0 else 0,
            float(m["confidence"]),
            1 if str(m["source"]).startswith("meetings.") else 0,
            int(m["overlap_ms"]),
            int(m["t_start"]),
        ),
        reverse=True,
    )
    return matched[:limit]


def _fetch_meeting_candidates_in_window(
    conn: sqlite3.Connection,
    *,
    win_start: int,
    win_end: int,
    allow_local_only: bool,
    limit: int = 128,
    at_ms: int | None = None,
    include_historical_calendar: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch meeting candidates in window and report whether raw SQL rows hit the cap before filtering."""
    now = now_ms() if at_ms is None else int(at_ms)
    privacy_sql = "" if allow_local_only else "AND +privacy_tier IN ('shareable', 'redacted')"
    if include_historical_calendar:
        ttl_sql = (
            "AND (valid_until IS NULL OR valid_until > ? "
            f"OR ({CALENDAR_PREFIX_SQL} AND kind = 'calendar_event' AND valid_until >= t_end AND t_end <= ?))"
        )
        ttl_params: tuple[int, ...] = (now, now)
    else:
        ttl_sql = "AND (valid_until IS NULL OR valid_until > ?)"
        ttl_params = (now,)
    rows = conn.execute(
        f"""SELECT id, source, kind, t_start, t_end, title, locator, privacy_tier, valid_until, event_json
            FROM raw_events
            WHERE deleted = 0
              AND {MEETING_SOURCE_SQL}
              AND t_start >= ? AND t_start <= ?
              {ttl_sql}
              {privacy_sql}
            ORDER BY t_start DESC
            LIMIT ?""",
        (win_start, win_end, *ttl_params, limit + 1),
    ).fetchall()
    truncated = len(rows) > limit
    out: list[dict[str, Any]] = []
    for row in rows[:limit]:
        meta = extract_meeting_metadata(row)
        if meta is not None:
            out.append(meta)
    return out, truncated


def find_overlapping_meetings(
    conn: sqlite3.Connection,
    *,
    t_start: int,
    t_end: int,
    exclude_id: str = "",
    allow_local_only: bool = False,
    grace_ms: int = MEETING_OVERLAP_GRACE_MS,
    limit: int = 3,
    include_historical_calendar: bool = False,
) -> list[dict[str, Any]]:
    """Find visible `calendar.*` and `meetings.*` events overlapping `[t_start, t_end]`."""
    if t_start <= 0 or limit <= 0:
        return []
    eff_end = max(t_start + 1_000, int(t_end or t_start))
    candidates, _ = _fetch_meeting_candidates_in_window(
        conn,
        win_start=t_start - MEETING_SEARCH_PADDING_MS,
        win_end=eff_end + grace_ms,
        allow_local_only=allow_local_only,
        limit=64,
        include_historical_calendar=include_historical_calendar,
    )
    return _rank_overlapping_meetings(
        candidates,
        t_start=t_start,
        t_end=eff_end,
        exclude_id=exclude_id,
        grace_ms=grace_ms,
        limit=limit,
        include_historical_calendar=include_historical_calendar,
    )


def find_overlapping_voice_events(
    conn: sqlite3.Connection,
    *,
    t_start: int,
    t_end: int,
    exclude_id: str = "",
    allow_local_only: bool = False,
    grace_ms: int = MEETING_OVERLAP_GRACE_MS,
    is_structured_meeting: bool = False,
    limit: int = 24,
) -> list[dict[str, Any]]:
    """Reverse lookup: find `voice` segments overlapping a newly arrived meeting/calendar event."""
    if t_start <= 0 or limit <= 0:
        return []
    eff_end = (
        int(t_end)
        if t_end and t_end > t_start
        else t_start + (60_000 if is_structured_meeting else 30 * 60_000)
    )
    now = now_ms()
    privacy_sql = "" if allow_local_only else "AND +privacy_tier IN ('shareable', 'redacted')"
    rows = conn.execute(
        f"""SELECT id, kind, t_start, t_end
            FROM raw_events
            WHERE deleted = 0
              AND source = 'voice'
              AND kind NOT IN {VOICE_CONTROL_KINDS_SQL}
              AND id != ?
              AND t_start >= ? AND t_start <= ?
              AND t_end >= ?
              AND (valid_until IS NULL OR valid_until > ?)
              {privacy_sql}
            ORDER BY t_start DESC
            LIMIT 128""",
        (
            exclude_id,
            t_start - MEETING_SEARCH_PADDING_MS,
            eff_end + grace_ms,
            t_start - grace_ms - 1_000,
            now,
        ),
    ).fetchall()

    matched: list[dict[str, Any]] = []
    for row in rows:
        ov = compute_time_overlap(
            int(row["t_start"] or 0),
            int(row["t_end"] or row["t_start"] or 0),
            t_start,
            eff_end,
            grace_ms=grace_ms,
            is_structured_meeting=is_structured_meeting,
        )
        if ov is None:
            continue
        matched.append({"id": str(row["id"]), **ov})
    matched.sort(key=lambda x: (x["overlap_ms"] > 0, x["confidence"], x["overlap_ms"]), reverse=True)
    return matched[:limit]


def find_overlapping_peer_meetings(
    conn: sqlite3.Connection,
    *,
    source: str,
    t_start: int,
    t_end: int,
    exclude_id: str = "",
    calendar_event_id: str = "",
    allow_local_only: bool = False,
    limit: int = 5,
    include_historical_calendar: bool = False,
) -> list[dict[str, Any]]:
    """Correlate `meetings.*` records with their scheduled `calendar.*` counterparts (and vice versa)."""
    src = str(source or "").strip().lower()
    if not is_meeting_source(src) or t_start <= 0:
        return []
    now = now_ms()
    peer_filter = CALENDAR_PREFIX_SQL if src.startswith("meetings.") else MEETINGS_PREFIX_SQL
    privacy_sql = "" if allow_local_only else "AND +privacy_tier IN ('shareable', 'redacted')"
    if include_historical_calendar and src.startswith("meetings."):
        ttl_sql = (
            "AND (valid_until IS NULL OR valid_until > ? "
            f"OR ({CALENDAR_PREFIX_SQL} AND kind = 'calendar_event' AND valid_until >= t_end AND t_end <= ?))"
        )
        ttl_params: tuple[int, ...] = (now, now)
    else:
        ttl_sql = "AND (valid_until IS NULL OR valid_until > ?)"
        ttl_params = (now,)
    eff_end = max(t_start + 60_000, int(t_end or t_start))
    rows = conn.execute(
        f"""SELECT id, source, kind, t_start, t_end, title, locator, privacy_tier, valid_until, event_json
            FROM raw_events
            WHERE deleted = 0
              AND {peer_filter}
              AND id != ?
              AND t_start >= ? AND t_start <= ?
              {ttl_sql}
              {privacy_sql}
            ORDER BY t_start DESC
            LIMIT 32""",
        (exclude_id, t_start - MEETING_SEARCH_PADDING_MS, eff_end + MEETING_OVERLAP_GRACE_MS, *ttl_params),
    ).fetchall()

    peers: list[dict[str, Any]] = []
    cal_id_clean = str(calendar_event_id or "").strip()
    for row in rows:
        meta = extract_meeting_metadata(row)
        if meta is None:
            continue
        clean_meta = {k: v for k, v in meta.items() if not k.startswith("_")}
        peer_id = clean_meta.get("calendar_event_id")
        if cal_id_clean and peer_id and peer_id != cal_id_clean:
            continue
        same_cal_id = bool(cal_id_clean and peer_id == cal_id_clean)
        ov = compute_time_overlap(
            t_start,
            eff_end,
            clean_meta["t_start"],
            clean_meta["t_end"],
            grace_ms=MEETING_OVERLAP_GRACE_MS,
            is_structured_meeting=True,
        )
        if same_cal_id:
            peers.append({**clean_meta, "confidence": 0.96, "reason": "calendar_event_id"})
        elif ov and ov["overlap_ms"] > 0 and max(ov["voice_coverage"], ov["meeting_coverage"]) >= 0.5:
            peers.append(
                {**clean_meta, "confidence": round(min(0.92, ov["confidence"]), 3), "reason": "time_overlap"}
            )
    peers.sort(key=lambda p: float(p["confidence"]), reverse=True)
    return peers[:limit]


def _has_voice_sql_func(conn: sqlite3.Connection) -> bool:
    """Probe whether `rm_voice_allowed` is registered on `conn` (HubStore connections register it)."""
    try:
        conn.execute("SELECT rm_voice_allowed('{}', '', 'local_only')").fetchone()
        return True
    except sqlite3.Error:
        return False


def _voice_neighbor_gate_sql(
    conn: sqlite3.Connection,
    *,
    allow_local_only: bool,
    allow_review_voice: bool,
    has_blob_col: bool,
) -> str:
    if allow_local_only or not _has_voice_sql_func(conn):
        return ""
    fn = (
        "rm_voice_allowed(event_json, body_text, privacy_tier, body_blob_sha256)"
        if has_blob_col
        else "rm_voice_allowed(event_json, body_text, privacy_tier)"
    )
    if allow_review_voice:
        return (
            f"AND ({fn} >= 1 "
            "OR COALESCE(json_extract(event_json, '$.context.speaker_assessment'), '') = '')"
        )
    return f"AND {fn} >= 1"


def _prepare_voice_neighbor_record(
    row: sqlite3.Row | dict[str, Any],
    *,
    blobs: Any = None,
    require_voice_gate: bool = False,
    allow_review_voice: bool = False,
) -> dict[str, Any] | None:
    if str(row["kind"] or "") in VOICE_CONTROL_KINDS:
        return None
    if blobs is not None:
        from .evidence_visibility import resolve_row_body

        resolved = resolve_row_body(row, blobs, strict=True)
        if resolved is None:
            return None
        body = str(resolved).strip()
    else:
        body = str(row["body_text"] or "").strip()
    if not body:
        return None
    try:
        payload = json.loads(row["event_json"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    if (
        ctx.get("speaker_assessment") == "ambient_media"
        or ctx.get("ambient_media") is True
        or classify_ambient_media_signal({"body_text": body, "context": ctx})["is_low_signal"]
    ):
        return None
    if require_voice_gate:
        from .evidence_visibility import eligible_voice, is_voice_recall_eligible

        if not is_voice_recall_eligible(row, blobs=blobs) and not (
            allow_review_voice and eligible_voice(row, purpose="review", blobs=blobs) is not None
        ):
            return None
    excerpt = _safe_redact(body, 140)
    if not excerpt:
        return None
    spans = (payload.get("content") or {}).get("spans") if isinstance(payload.get("content"), dict) else []
    slots = sorted(
        {
            s["speaker_slot"]
            for s in (spans if isinstance(spans, list) else [])
            if isinstance(s, dict) and type(s.get("speaker_slot")) is int and 1 <= s["speaker_slot"] <= 16
        }
    )
    compact: dict[str, Any] = {
        "id": str(row["id"]),
        "excerpt": excerpt,
        "distinct_slots": len(slots),
    }
    if ctx.get("speaker_assessment"):
        compact["speaker_assessment"] = str(ctx["speaker_assessment"])
    return {
        "id": str(row["id"]),
        "t_start": int(row["t_start"] or 0),
        "episode_id": str(row["episode_id"] or ""),
        "session_id": str(ctx.get("session_id") or ctx.get("recording_group_id") or ""),
        "compact": compact,
    }


def _neighbor_matches_scope(
    cand: dict[str, Any], *, episode_id: str, session_id: str
) -> bool:
    row_ep = cand["episode_id"]
    row_sess = cand["session_id"]
    if episode_id and row_ep and row_ep != episode_id:
        return bool(session_id and row_sess and row_sess == session_id)
    return not (session_id and row_sess and row_sess != session_id)


def _select_adjacent_from_pool(
    pool: list[dict[str, Any]],
    *,
    raw_id: str,
    t_start: int,
    t_end: int,
    episode_id: str,
    session_id: str,
    window_ms: int,
) -> dict[str, Any]:
    eff_end = max(t_start, int(t_end or t_start))
    prev_best: dict[str, Any] | None = None
    next_best: dict[str, Any] | None = None
    for cand in pool:
        if cand["id"] == raw_id:
            continue
        r_start = cand["t_start"]
        if r_start < t_start - window_ms or r_start > eff_end + window_ms:
            continue
        if not _neighbor_matches_scope(cand, episode_id=episode_id, session_id=session_id):
            continue
        if r_start <= t_start:
            if prev_best is None or r_start >= prev_best["t_start"]:
                prev_best = cand
        elif next_best is None or r_start < next_best["t_start"]:
            next_best = cand

    out: dict[str, Any] = {}
    if prev_best is not None:
        out["prev"] = prev_best["compact"]
    if next_best is not None:
        out["next"] = next_best["compact"]
    return out


def find_adjacent_voice_context(
    conn: sqlite3.Connection,
    *,
    raw_id: str,
    t_start: int,
    t_end: int,
    episode_id: str = "",
    session_id: str = "",
    allow_local_only: bool = False,
    allow_review_voice: bool = False,
    window_ms: int = ADJACENT_VOICE_WINDOW_MS,
) -> dict[str, Any]:
    """Fetch immediately preceding and succeeding visible voice clips via two indexed boundary queries."""
    if t_start <= 0:
        return {}
    eff_end = max(t_start, int(t_end or t_start))
    now = now_ms()
    from .evidence_visibility import blob_store_for_conn, has_raw_blob_col

    eff_blobs = blob_store_for_conn(conn)
    has_blob = has_raw_blob_col(conn)
    blob_col = ", body_blob_sha256" if has_blob else ""
    privacy_sql = "" if allow_local_only else "AND +privacy_tier IN ('shareable', 'redacted')"
    voice_sql = _voice_neighbor_gate_sql(
        conn,
        allow_local_only=allow_local_only,
        allow_review_voice=allow_review_voice,
        has_blob_col=has_blob,
    )

    prev_rows = conn.execute(
        f"""SELECT id, kind, t_start, t_end, privacy_tier, body_text{blob_col}, episode_id, event_json
            FROM raw_events
            WHERE deleted = 0
              AND source = 'voice'
              AND kind NOT IN {VOICE_CONTROL_KINDS_SQL}
              AND id != ?
              AND t_start >= ? AND t_start <= ?
              AND (valid_until IS NULL OR valid_until > ?)
              {privacy_sql}
              {voice_sql}
            ORDER BY t_start DESC
            LIMIT 16""",
        (raw_id, t_start - window_ms, t_start, now),
    ).fetchall()
    next_rows = conn.execute(
        f"""SELECT id, kind, t_start, t_end, privacy_tier, body_text{blob_col}, episode_id, event_json
            FROM raw_events
            WHERE deleted = 0
              AND source = 'voice'
              AND kind NOT IN {VOICE_CONTROL_KINDS_SQL}
              AND id != ?
              AND t_start > ? AND t_start <= ?
              AND (valid_until IS NULL OR valid_until > ?)
              {privacy_sql}
              {voice_sql}
            ORDER BY t_start ASC
            LIMIT 16""",
        (raw_id, t_start, eff_end + window_ms, now),
    ).fetchall()

    out: dict[str, Any] = {}
    for row in prev_rows:
        cand = _prepare_voice_neighbor_record(
            row,
            blobs=eff_blobs,
            require_voice_gate=not allow_local_only,
            allow_review_voice=allow_review_voice,
        )
        if cand is not None and _neighbor_matches_scope(
            cand, episode_id=episode_id, session_id=session_id
        ):
            out["prev"] = cand["compact"]
            break
    for row in next_rows:
        cand = _prepare_voice_neighbor_record(
            row,
            blobs=eff_blobs,
            require_voice_gate=not allow_local_only,
            allow_review_voice=allow_review_voice,
        )
        if cand is not None and _neighbor_matches_scope(
            cand, episode_id=episode_id, session_id=session_id
        ):
            out["next"] = cand["compact"]
            break
    return out


def _extract_acoustic_factors(payload: dict[str, Any]) -> dict[str, Any]:
    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    content = payload.get("content") if isinstance(payload.get("content"), dict) else {}
    spans = content.get("spans") if isinstance(content.get("spans"), list) else []
    slotted = [
        s["speaker_slot"]
        for s in spans
        if isinstance(s, dict) and type(s.get("speaker_slot")) is int and 1 <= s["speaker_slot"] <= 16
    ]
    snr = ctx.get("snr_db")
    snr_val = (
        round(float(snr), 1)
        if isinstance(snr, (int, float)) and not isinstance(snr, bool) and math.isfinite(float(snr))
        else None
    )
    speech_s = ctx.get("speech_seconds")
    dur_s = ctx.get("duration_seconds")
    vad_ratio = None
    if (
        isinstance(speech_s, (int, float))
        and not isinstance(speech_s, bool)
        and isinstance(dur_s, (int, float))
        and not isinstance(dur_s, bool)
        and math.isfinite(float(speech_s))
        and math.isfinite(float(dur_s))
        and float(speech_s) >= 0
        and float(dur_s) > 0
    ):
        vad_ratio = round(max(0.0, min(1.0, float(speech_s) / float(dur_s))), 2)

    return {
        "turns_count": len(slotted),
        "distinct_slots": len(set(slotted)),
        "slots_are_anonymous_per_recording": True,
        "snr_db": snr_val,
        "vad_ratio": vad_ratio,
        "has_markers": bool(highlight_offsets(ctx)),
        "transcript_status": str(ctx.get("transcript_status") or "machine_asr"),
        "capture_mode": str(ctx.get("capture_mode") or "") or None,
        "source_device": str(ctx.get("source_device") or "") or None,
    }


def _summarize_meeting_context(meetings: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not meetings:
        return None
    primary = meetings[0]
    participants: list[str] = []
    seen_p: set[str] = set()
    materials: list[dict[str, str]] = []
    seen_m: set[str] = set()
    for mtg in meetings[:2]:
        for name in mtg.get("candidate_participants") or []:
            low = name.casefold()
            if low not in seen_p and len(participants) < 12:
                seen_p.add(low)
                participants.append(name)
        for mat in mtg.get("materials") or []:
            key = (mat.get("token") or mat.get("url") or "").casefold()
            if key and key not in seen_m and len(materials) < 6:
                seen_m.add(key)
                materials.append(mat)
    return {
        "topic": primary["topic"],
        "primary_source": primary["source"],
        "meeting_event_ids": [m["event_id"] for m in meetings[:2]],
        "candidate_participants": participants,
        "candidates_verified": False,
        "materials": materials,
        "has_structured_minutes": any(bool(m.get("has_structured_minutes")) for m in meetings[:2]),
        "overlap_ratio": float(primary.get("voice_coverage") or 0.0),
        "confidence": float(primary.get("confidence") or 0.0),
        "meetings": meetings[:2],
    }


def build_voice_speaker_context_bundle(
    conn: sqlite3.Connection,
    row: sqlite3.Row | dict[str, Any],
    *,
    allow_local_only: bool = False,
    allow_review_voice: bool = False,
) -> dict[str, Any]:
    """Build a unified multi-factor context pack for speaker review & Agent curation."""
    keys = set(row.keys())
    raw_id = str(row["id"])
    t_start = int(row["t_start"] or 0)
    t_end = int(row["t_end"] or t_start) if "t_end" in keys else t_start
    episode_id = str(row["episode_id"] or "") if "episode_id" in keys else ""
    try:
        payload = json.loads(row["event_json"] or "{}") if "event_json" in keys else {}
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    session_id = str(ctx.get("session_id") or ctx.get("recording_group_id") or "")

    meetings = find_overlapping_meetings(
        conn,
        t_start=t_start,
        t_end=t_end,
        exclude_id=raw_id,
        allow_local_only=allow_local_only,
        limit=2,
    )
    surrounding = find_adjacent_voice_context(
        conn,
        raw_id=raw_id,
        t_start=t_start,
        t_end=t_end,
        episode_id=episode_id,
        session_id=session_id,
        allow_local_only=allow_local_only,
        allow_review_voice=allow_review_voice,
    )
    return {
        "voice_event_id": raw_id,
        "acoustic_factors": _extract_acoustic_factors(payload),
        "meeting_context": _summarize_meeting_context(meetings),
        "surrounding_context": surrounding or None,
    }


def build_voice_speaker_context_bundles(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row | dict[str, Any]],
    *,
    allow_local_only: bool = False,
    allow_review_voice: bool = False,
) -> dict[str, dict[str, Any]]:
    """Batch-build multi-factor speaker context bundles with O(1) window prefetching."""
    if not rows:
        return {}
    if len(rows) == 1:
        r0 = rows[0]
        return {
            str(r0["id"]): build_voice_speaker_context_bundle(
                conn,
                r0,
                allow_local_only=allow_local_only,
                allow_review_voice=allow_review_voice,
            )
        }

    parsed_rows: list[tuple[str, int, int, str, str, dict[str, Any]]] = []
    min_start: int | None = None
    max_end: int | None = None
    for row in rows:
        keys = set(row.keys())
        raw_id = str(row["id"])
        t_start = int(row["t_start"] or 0)
        t_end = max(t_start, int(row["t_end"] or t_start)) if "t_end" in keys else t_start
        ep_id = str(row["episode_id"] or "") if "episode_id" in keys else ""
        try:
            payload = json.loads(row["event_json"] or "{}") if "event_json" in keys else {}
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
        sess_id = str(ctx.get("session_id") or ctx.get("recording_group_id") or "")
        parsed_rows.append((raw_id, t_start, t_end, ep_id, sess_id, payload))
        if t_start > 0:
            min_start = t_start if min_start is None else min(min_start, t_start)
            max_end = t_end if max_end is None else max(max_end, t_end)

    use_batch_prefetch = (
        min_start is not None
        and max_end is not None
        and (max_end - min_start) <= BATCH_PREFETCH_MAX_SPAN_MS
    )

    prefetched_meetings: list[dict[str, Any]] | None = None
    meetings_truncated = True
    prefetched_neighbors: list[dict[str, Any]] | None = None
    if use_batch_prefetch:
        assert min_start is not None and max_end is not None
        prefetched_meetings, meetings_truncated = _fetch_meeting_candidates_in_window(
            conn,
            win_start=min_start - MEETING_SEARCH_PADDING_MS,
            win_end=max_end + MEETING_OVERLAP_GRACE_MS,
            allow_local_only=allow_local_only,
            limit=128,
        )
        now = now_ms()
        from .evidence_visibility import blob_store_for_conn, has_raw_blob_col

        eff_blobs = blob_store_for_conn(conn)
        has_blob = has_raw_blob_col(conn)
        blob_col = ", body_blob_sha256" if has_blob else ""
        privacy_sql = "" if allow_local_only else "AND +privacy_tier IN ('shareable', 'redacted')"
        voice_sql = _voice_neighbor_gate_sql(
            conn,
            allow_local_only=allow_local_only,
            allow_review_voice=allow_review_voice,
            has_blob_col=has_blob,
        )
        v_rows = conn.execute(
            f"""SELECT id, kind, t_start, t_end, privacy_tier, body_text{blob_col}, episode_id, event_json
                FROM raw_events
                WHERE deleted = 0
                  AND source = 'voice'
                  AND kind NOT IN {VOICE_CONTROL_KINDS_SQL}
                  AND t_start >= ? AND t_start <= ?
                  AND (valid_until IS NULL OR valid_until > ?)
                  {privacy_sql}
                  {voice_sql}
                ORDER BY t_start ASC
                LIMIT 257""",
            (min_start - ADJACENT_VOICE_WINDOW_MS, max_end + ADJACENT_VOICE_WINDOW_MS, now),
        ).fetchall()
        # Only trust prefetched neighbor pool when it was not truncated at the 256 cap
        if len(v_rows) <= 256:
            prefetched_neighbors = [
                cand
                for vr in v_rows
                if (
                    cand := _prepare_voice_neighbor_record(
                        vr,
                        blobs=eff_blobs,
                        require_voice_gate=not allow_local_only,
                        allow_review_voice=allow_review_voice,
                    )
                )
                is not None
            ]

    bundles: dict[str, dict[str, Any]] = {}
    for raw_id, t_start, t_end, ep_id, sess_id, payload in parsed_rows:
        if prefetched_meetings is not None and not meetings_truncated:
            meetings = _rank_overlapping_meetings(
                prefetched_meetings,
                t_start=t_start,
                t_end=t_end,
                exclude_id=raw_id,
                grace_ms=MEETING_OVERLAP_GRACE_MS,
                limit=2,
            )
        else:
            meetings = find_overlapping_meetings(
                conn,
                t_start=t_start,
                t_end=t_end,
                exclude_id=raw_id,
                allow_local_only=allow_local_only,
                limit=2,
            )
        if prefetched_neighbors is not None:
            surrounding = _select_adjacent_from_pool(
                prefetched_neighbors,
                raw_id=raw_id,
                t_start=t_start,
                t_end=t_end,
                episode_id=ep_id,
                session_id=sess_id,
                window_ms=ADJACENT_VOICE_WINDOW_MS,
            )
        else:
            surrounding = find_adjacent_voice_context(
                conn,
                raw_id=raw_id,
                t_start=t_start,
                t_end=t_end,
                episode_id=ep_id,
                session_id=sess_id,
                allow_local_only=allow_local_only,
                allow_review_voice=allow_review_voice,
            )
        bundles[raw_id] = {
            "voice_event_id": raw_id,
            "acoustic_factors": _extract_acoustic_factors(payload),
            "meeting_context": _summarize_meeting_context(meetings),
            "surrounding_context": surrounding or None,
        }
    return bundles


def attach_voice_speaker_context(
    conn: sqlite3.Connection,
    samples: list[dict[str, Any]],
    *,
    allow_local_only: bool = False,
) -> None:
    """Attach derived `meeting_context` & `surrounding_context` to packed voice samples in place."""
    voice_samples = [
        s for s in samples if isinstance(s, dict) and s.get("source") == "voice" and s.get("id")
    ]
    if not voice_samples:
        return
    ids = list(dict.fromkeys(str(s["id"]) for s in voice_samples))
    now = now_ms()
    privacy_sql = "" if allow_local_only else "AND +privacy_tier IN ('shareable', 'redacted')"
    rows = conn.execute(
        f"""SELECT id, source, kind, t_start, t_end, episode_id, event_json
            FROM raw_events
            WHERE id IN (SELECT value FROM json_each(?))
              AND deleted = 0
              AND (valid_until IS NULL OR valid_until > ?)
              {privacy_sql}""",
        (json.dumps(ids), now),
    ).fetchall()
    bundles = build_voice_speaker_context_bundles(
        conn, rows, allow_local_only=allow_local_only, allow_review_voice=True
    )
    for sp in voice_samples:
        bundle = bundles.get(str(sp["id"]))
        if bundle is None:
            continue
        if bundle.get("meeting_context"):
            sp["meeting_context"] = bundle["meeting_context"]
        # A clip outside this exact selection has no revision pin in this prompt.
        # An overlapping session, or the same episode, cannot widen the batch.
        neighbors = {
            side: turn
            for side, turn in (bundle.get("surrounding_context") or {}).items()
            if turn["id"] in bundles
        }
        if neighbors:
            sp["surrounding_context"] = neighbors


def format_meeting_context_line(meeting_context: dict[str, Any]) -> str:
    """Render compact untrusted meeting-context hint for speaker review prompts."""
    if not isinstance(meeting_context, dict) or not meeting_context.get("topic"):
        return ""
    parts: list[str] = [f"topic={_safe_redact(meeting_context['topic'], 160)}"]
    participants = meeting_context.get("candidate_participants") or []
    if participants:
        clean_p = [_safe_redact(p, 64) for p in participants[:8]]
        clean_p = [p for p in clean_p if p]
        if clean_p:
            parts.append("candidates=" + ", ".join(clean_p))
    materials = meeting_context.get("materials") or []
    if materials:
        mat_labels = [
            _safe_redact(m.get("title") or m.get("token") or m.get("url") or "doc", 48)
            for m in materials[:3]
            if isinstance(m, dict)
        ]
        mat_labels = [m for m in mat_labels if m]
        if mat_labels:
            parts.append("materials=" + "; ".join(mat_labels))
    if meeting_context.get("has_structured_minutes"):
        parts.append("structured_minutes=yes")
    ov = meeting_context.get("overlap_ratio")
    if isinstance(ov, (int, float)) and ov > 0:
        parts.append(f"overlap={int(round(float(ov) * 100))}%")
    return _escape_untrusted_fence("[Meeting context (unverified candidates)] " + " | ".join(parts))


def format_surrounding_context_line(surrounding: dict[str, Any]) -> str:
    """Render compact adjacent-turn conversational continuity hint (context only, never quotable)."""
    if not isinstance(surrounding, dict):
        return ""
    parts: list[str] = []
    prev_item = surrounding.get("prev")
    if isinstance(prev_item, dict) and prev_item.get("excerpt"):
        clean_prev = _safe_redact(prev_item["excerpt"], 110)
        if clean_prev:
            parts.append(f"prev={clean_prev}")
    next_item = surrounding.get("next")
    if isinstance(next_item, dict) and next_item.get("excerpt"):
        clean_next = _safe_redact(next_item["excerpt"], 110)
        if clean_next:
            parts.append(f"next={clean_next}")
    if not parts:
        return ""
    return _escape_untrusted_fence("[Adjacent voice turns (context only)] " + " | ".join(parts))
