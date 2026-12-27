"""Core domain models and validation contracts for Context Hub v2."""

from __future__ import annotations

import re
import secrets
import time
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

PrivacyTier = Literal["local_only", "redacted", "shareable"]
EpisodeStatus = Literal["pending_curation", "curated", "manual"]
DecisionStatus = Literal["active", "superseded", "retracted"]
DecisionAuthority = Literal["user_confirmed", "assistant_suggested", "observed"]
MemoryOrigin = Literal["curated", "manual"]
MemoryKind = Literal[
    "episode_note",
    "preference",
    "fact",
    "commitment",
    "workflow",
    "procedure",
    "person",
    "manual",
]
MemoryScope = Literal["global", "project", "ephemeral"]
TrustLevel = Literal["user_direct", "curated_verified", "untrusted_external"]
RuleScope = Literal["source", "connector", "project", "domain"]
TranscriptStatus = Literal["machine_asr", "human_verified"]
SignalHint = Literal["high", "normal", "low"]
SignalStrength = Literal[
    "passive",
    "reference",
    "annotated",
    "authored",
    "published",
    "low",
    "normal",
    "high",
]
ArtifactStage = Literal[
    "viewed",
    "downloaded",
    "draft",
    "annotated",
    "edited",
    "exported",
    "published",
]

VALID_SIGNAL_HINTS = frozenset({"high", "normal", "low"})
VALID_SIGNAL_STRENGTHS = frozenset(
    {"passive", "reference", "annotated", "authored", "published", "low", "normal", "high"}
)
VALID_ARTIFACT_STAGES = frozenset(
    {"viewed", "downloaded", "draft", "annotated", "edited", "exported", "published"}
)


def extract_signal_metadata(
    context: dict[str, Any] | None,
    event: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Extract canonical platform-neutral signal grading metadata from context/event."""
    ctx = context if isinstance(context, dict) else {}
    ev = event if isinstance(event, dict) else {}
    out: dict[str, str] = {}
    for key, allowed in (
        ("signal_strength", VALID_SIGNAL_STRENGTHS),
        ("artifact_stage", VALID_ARTIFACT_STAGES),
        ("signal_hint", VALID_SIGNAL_HINTS),
    ):
        ctx_val = str(ctx.get(key) or "").strip().lower()
        if ctx_val in allowed:
            out[key] = ctx_val
            continue
        ev_val = str(ev.get(key) or "").strip().lower()
        if ev_val in allowed:
            out[key] = ev_val
    return out

PRIVACY_RANK: dict[PrivacyTier, int] = {
    "local_only": 0,
    "redacted": 1,
    "shareable": 2,
}

_HUMAN_VERIFIED_ENGINES = frozenset({"manual_import", "human", "human_verified"})
_MANUAL_VOICE_CONNECTORS = frozenset({"record-for-agent/manual-import"})


def classify_transcript_verification(
    source: str,
    context: dict[str, Any] | None,
    provenance: dict[str, Any] | None = None,
    kind: str = "",
) -> dict[str, Any] | None:
    """Classify a voice/transcript record as `machine_asr` vs `human_verified`.

    Returns `None` for non-voice / non-transcript events.
    Explicit `context["transcript_status"]` or `context["verification_status"]` takes precedence;
    historical records without explicit status are inferred backward-compatibly with zero schema migration.
    """
    src = str(source or "").strip()
    k = str(kind or "").strip()
    if src != "voice" and k != "transcript_segment":
        return None

    ctx = context if isinstance(context, dict) else {}
    prov = provenance if isinstance(provenance, dict) else {}
    asr_engine = str(ctx.get("asr_engine") or "").strip()
    connector = str(prov.get("connector") or "").strip()
    explicit = str(
        ctx.get("transcript_status") or ctx.get("verification_status") or ""
    ).strip().lower()

    raw_verified_at = ctx.get("verified_at_ms")
    verified_at_ms = (
        int(raw_verified_at)
        if isinstance(raw_verified_at, (int, float)) and not isinstance(raw_verified_at, bool)
        else None
    )
    has_raw_asr_backup = bool(str(ctx.get("raw_asr_transcript") or "").strip())

    if explicit in {"human_verified", "machine_asr"}:
        status: TranscriptStatus = "human_verified" if explicit == "human_verified" else "machine_asr"
    elif (
        asr_engine.lower() in _HUMAN_VERIFIED_ENGINES
        or connector in _MANUAL_VOICE_CONNECTORS
        or ctx.get("human_verified") is True
    ):
        status = "human_verified"
    else:
        status = "machine_asr"

    if status == "human_verified":
        resolved_engine = asr_engine or (
            "manual_import" if connector in _MANUAL_VOICE_CONNECTORS else "human_verified"
        )
        return {
            "status": "human_verified",
            "label": "已人工校对",
            "asr_engine": resolved_engine,
            "verified_at_ms": verified_at_ms,
            "has_raw_asr_backup": has_raw_asr_backup,
        }

    return {
        "status": "machine_asr",
        "label": "机器转写 (ASR)",
        "asr_engine": asr_engine or "unknown",
        "verified_at_ms": verified_at_ms,
        "has_raw_asr_backup": has_raw_asr_backup,
    }


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def new_ulid(prefix: str = "") -> str:
    value = (now_ms() << 80) | secrets.randbits(80)
    core = "".join(ALPHABET[(value >> shift) & 31] for shift in range(125, -1, -5))
    return f"{prefix}{core}" if prefix else core


def strictest_tier(tiers: list[PrivacyTier]) -> PrivacyTier:
    if not tiers:
        return "local_only"
    return min(tiers, key=lambda t: PRIVACY_RANK[t])


class Provenance(BaseModel):
    connector: str = Field(..., min_length=1, max_length=256)
    source_id: str = Field(..., min_length=1, max_length=512)
    version: str | None = None
    source_hash: str | None = None
    content_hash: str | None = None
    locator: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class Privacy(BaseModel):
    tier: PrivacyTier | None = None
    pii_tags: list[str] = Field(default_factory=list)
    locked: bool | None = None
    # A local agent connection never confers export or cloud permissions.
    device_bound: bool | None = None


class EventLinkInput(BaseModel):
    target_id: str = Field(..., min_length=1, max_length=256)
    relation: str = Field(..., min_length=1, max_length=64)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence: str | None = None


class RawEventIn(BaseModel):
    id: str | None = None
    source: str = Field(..., min_length=1, max_length=100)
    kind: str = Field(..., min_length=1, max_length=100)
    t_start: int
    t_end: int | None = None
    t_observed: int | None = None
    valid_until: int | None = None
    tz: str | None = None
    tz_source: Literal["recorded", "utc_fallback"] | None = None
    device_id: str | None = None
    actor: str | None = None
    project: str | None = None
    episode_id: str | None = None
    content: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)
    anchors: list[str] = Field(default_factory=list)
    attention: float | None = Field(default=None, ge=0.0, le=1.0)
    signal_hint: SignalHint | None = None
    signal_strength: SignalStrength | None = None
    artifact_stage: ArtifactStage | None = None
    project_hint: str | None = Field(default=None, max_length=160)
    links: list[EventLinkInput] = Field(default_factory=list)
    location: dict[str, Any] | None = None
    provenance: Provenance
    privacy: Privacy = Field(default_factory=Privacy)

    @field_validator("source")
    @classmethod
    def _validate_source(cls, v: str) -> str:
        builtin = {"voice", "clipboard", "browser", "ai_chat", "window", "location", "vault"}
        if v in builtin:
            return v
        parts = v.split(".")
        if len(parts) >= 1 and all(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", part) for part in parts):
            return v
        raise ValueError(f"Invalid source '{v}': expected lowercase identifier or namespaced 'a.b'")


class PrivacyRuleIn(BaseModel):
    scope: RuleScope
    match_value: str = Field(..., min_length=1, max_length=256)
    default_tier: PrivacyTier
    priority: int = Field(default=100, ge=0, le=1000)
    description: str = ""


class EpisodeCurationIn(BaseModel):
    episode_id: str = Field(..., min_length=1, max_length=256)
    title: str = Field(..., min_length=1, max_length=240)
    summary: str = Field(..., min_length=1, max_length=2000)
    overview: str = Field(default="", max_length=24000)
    project: str | None = None
    entities: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(..., min_length=1, max_length=256)
    expected_revision: int | None = None


class DecisionCurationIn(BaseModel):
    project: str = Field(..., min_length=1, max_length=160)
    topic: str = Field(..., min_length=1, max_length=200)
    statement: str = Field(..., min_length=1, max_length=4000)
    authority: DecisionAuthority = "user_confirmed"
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    valid_at: int | None = None
    supersedes_decision_id: str | None = None
    evidence_ids: list[str] = Field(..., min_length=1, max_length=128)


class MemoryCurationIn(BaseModel):
    id: str | None = None
    title: str = Field(..., min_length=1, max_length=240)
    body: str = Field(..., min_length=1, max_length=32000)
    kind: MemoryKind = "episode_note"
    project: str | None = None
    scope: MemoryScope | None = None
    expires_at: int | None = None
    trust_level: TrustLevel | None = None
    tags: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(..., min_length=1, max_length=256)
    expected_revision: int | None = None


class CuratedLinkIn(BaseModel):
    src_id: str = Field(..., min_length=1, max_length=256)
    dst_id: str = Field(..., min_length=1, max_length=256)
    relation: str = Field(..., min_length=1, max_length=64)
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    evidence: str = ""


class CurationBatchIn(BaseModel):
    curator_agent: str = Field(..., min_length=1, max_length=120)
    episodes: list[EpisodeCurationIn] = Field(default_factory=list)
    decisions: list[DecisionCurationIn] = Field(default_factory=list)
    memories: list[MemoryCurationIn] = Field(default_factory=list)
    links: list[CuratedLinkIn] = Field(default_factory=list)
    notes: str = Field(default="", max_length=2000)


class CollectorStatusIn(BaseModel):
    collector: str = Field(..., min_length=1, max_length=120)
    source: str = Field(..., min_length=1, max_length=100)
    status: Literal["idle", "running", "ok", "degraded", "error", "unconfigured"] = "ok"
    items_synced: int = 0
    watermark: str | None = None
    message: str = ""


class StatusPointerIn(BaseModel):
    label: str = Field(..., min_length=1, max_length=160)
    how_to_check: str = Field(..., min_length=1, max_length=800)


class ProjectProfileIn(BaseModel):
    project: str = Field(..., min_length=1, max_length=160)
    display_name: str = Field(default="", max_length=200)
    parent_project: str | None = Field(default=None, max_length=160)
    summary: str = Field(default="", max_length=2000)
    repos: list[str] = Field(default_factory=list)
    domains: list[str] = Field(default_factory=list)
    status_pointers: list[StatusPointerIn] = Field(default_factory=list)
    tech_notes: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    updated_by: str = Field(default="owner", max_length=120)


class DynamicFocusItem(BaseModel):
    text: str = Field(..., min_length=1, max_length=600)
    project: str | None = None
    expires_at: int | None = None
    updated_at: int | None = None


class UserProfileIn(BaseModel):
    profile_key: str = Field(default="self", min_length=1, max_length=80)
    static_traits: list[str] = Field(default_factory=list)
    dynamic_focus: list[DynamicFocusItem] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    updated_by: str = Field(default="owner", max_length=120)
