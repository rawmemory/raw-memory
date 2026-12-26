"""Local, permission-restricted AI webpage observations and archive reconciliation."""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from context_hub.browser_ingest import host_matches_rule, load_domain_policy
from context_hub.dream_runner import is_capture_privacy_paused
from context_hub.local_turns import manual_retry_key
from context_hub.models import Privacy, RawEventIn, now_ms
from context_hub.privacy import redact_sensitive_text
from context_hub.store import HubStore, HubStoreError

from .parsers import make_chat_event, sanitize_turn_text
from .web_previews import WebImage, collect_images, persist_images

# These are AI transcript producers, not general browser origins. Do not
# accept caller-specified connector names, roles, links, projects or tiers.
WEB_HOSTS = {
    "chatgpt": {"chatgpt.com", "chat.openai.com"},
    "claude-web": {"claude.ai"},
    "gemini-web": {"gemini.google.com"},
    "deepseek-web": {"chat.deepseek.com"},
    "doubao": {"www.doubao.com", "doubao.com"},
    "kimi": {"www.kimi.com", "kimi.com", "kimi.moonshot.cn"},
    "qwen": {"www.qianwen.com", "qianwen.com", "tongyi.aliyun.com", "chat.qwen.ai"},
    "yuanbao": {"yuanbao.tencent.com"},
}

# Rendered DOM keys are stable within a chat, not native message IDs.
_RENDERED_KEYS = {
    "kimi": (
        WEB_HOSTS["kimi"],
        re.compile(r"(?:[A-Za-z0-9]{20}|[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12})"),
    ),
    "qwen": (
        {"qianwen.com", "www.qianwen.com"},
        re.compile(r"[a-fA-F0-9]{32}-[a-zA-Z0-9]{8}"),
    ),
}
_RENDERED = {"rendered_position", "rendered_key"}
_STABLE = _RENDERED | {"native", "rendered_pair"}
_RECEIPTS = "ai_web_receipt"
PRIVATE_SESSIONS = frozenset(("temp", "temporary", "incognito", "anonymous", "private", "guest"))

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,179}$")]
Millis = Annotated[int, Field(ge=1, le=253402300799999)]


class WebTurn(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: Identifier | None = None
    pair: str | None = Field(default=None, pattern="^[a-fA-F0-9]{16}$")
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=60_000)
    at: Millis | None = None
    time_source: Literal["dom", "rendered"] | None = None
    time_conflict: bool = False
    index: int = Field(ge=0, le=10_000_000)
    rendered_key: str | None = Field(default=None, min_length=20, max_length=41)
    rendered_index: int | None = Field(default=None, ge=0, le=10_000_000)
    occurrence: int = Field(default=0, ge=0, le=10_000_000)
    attachments: int = Field(default=0, ge=0, le=100_000)
    truncated: bool = False
    images: list[WebImage] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def validate_time(self) -> WebTurn:
        if self.at is None:
            if self.time_source is not None:
                raise ValueError("Time source requires a timestamp")
        elif self.time_conflict or self.at < 100_000_000_000:
            # A seconds value sent as milliseconds would date the turn to 1970.
            raise ValueError("Expected an unambiguous millisecond timestamp")
        return self


class WebObservation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    provider: Identifier
    host: str = Field(max_length=255)
    session: Identifier
    title: str = Field(default="", max_length=300)
    observed_at: Millis
    incomplete: bool
    history: bool = False
    turns: list[WebTurn] = Field(min_length=1, max_length=24)


def check_site(store: HubStore, web: WebObservation) -> None:
    _check_session(web.session)
    _check_source(store, web.host, web.provider, web.observed_at)


def _check_session(sid: str) -> None:
    if sid.casefold() in PRIVATE_SESSIONS:
        raise HubStoreError("Private session", 403)


def _check_source(store: HubStore, host: str, provider: str, observed_at: int) -> None:
    if host not in WEB_HOSTS.get(provider, set()):
        raise HubStoreError("Unsupported AI site", 403)
    policy = load_domain_policy(store.data_dir / "browser_config.json")
    if policy.get("config_error"):
        raise HubStoreError("Browser policy unavailable", 503)
    if any(host_matches_rule(host, s) for s in policy.get("blocked_domains", ())):
        raise HubStoreError("Blocked domain", 403)
    if observed_at > now_ms() + 300_000:
        raise HubStoreError("Future observation", 400)


def _fingerprint(role: str, text: str) -> str:
    return hashlib.sha256((role + "\n" + text.strip()).encode()).hexdigest()


def _position_key(index: int, digest: str) -> str:
    # The same slot may show a different answer after a branch switch.
    # Reserve a separator outside the native Identifier alphabet.
    return f"pos~{index}~{digest}"


def web_events(
    web: WebObservation,
    *,
    previews: dict[str, bytes] | None = None,
    last_observed: int | None = None,
) -> list[RawEventIn]:
    """Only materialize displayed turns. Unknown send time is explicitly marked."""
    _check_session(web.session)
    if last_observed is not None and (
        web.history or not web.observed_at <= last_observed <= now_ms() + 300_000
    ):
        raise HubStoreError("Invalid observation interval", 400)
    events = []
    ids = set()
    indices = set()
    # A backfill uses the same page keys as live capture. Preserve gaps in
    # rendered positions even when the reader splits a thread across batches.
    for turn in web.turns:
        if turn.rendered_index is not None and (
            web.provider != "yuanbao"
            or turn.id is not None
            or turn.pair is not None
            or turn.rendered_index != turn.index
        ):
            raise HubStoreError("Invalid rendered position", 400)
        if turn.rendered_key is not None:
            rule = _RENDERED_KEYS.get(web.provider)
            if (
                not rule
                or web.host not in rule[0]
                or not rule[1].fullmatch(turn.rendered_key)
                or turn.id is not None
                or turn.pair is not None
                or turn.rendered_index is not None
            ):
                raise HubStoreError("Invalid rendered key", 400)
        cleaned, filtered = sanitize_turn_text(turn.role, turn.text)
        text = redact_sensitive_text(cleaned)[0].strip()
        if not text:
            continue
        if turn.at and turn.at > web.observed_at + 300_000:
            raise HubStoreError("Invalid turn time", 400)
        if turn.pair is not None:
            if web.provider != "gemini-web" or turn.id:
                raise ValueError("Invalid rendered pair")
            key, identity = f"row-{turn.pair}-{turn.role}", "rendered_pair"
        elif turn.id:
            key, identity = turn.id, "native"
        elif turn.rendered_key is not None:
            # Preserve branches sharing a group ID. Only the digest of the
            # cleaned role and body enters the identity and withdrawal keys.
            digest = _fingerprint(turn.role, text)
            key = f"key~{turn.rendered_key}~{digest}"
            identity = "rendered_key"
        elif turn.rendered_index is not None:
            key = _position_key(turn.index, _fingerprint(turn.role, text))
            identity = "rendered_position"
        else:
            key, identity = (
                f"dom-{_fingerprint(turn.role, text)}-{turn.occurrence}",
                "content_occurrence",
            )
        if key in ids or turn.index in indices:
            raise HubStoreError("Conflicting AI turn keys", 409)
        ids.add(key)
        indices.add(turn.index)
        event = make_chat_event(
            provider=web.provider,
            session_id=web.session,
            message_id=key,
            role=turn.role,
            text=text,
            timestamp_ms=turn.at or web.observed_at,
            turn_index=turn.index,
            order=turn.index,
            reflexive_filtered=filtered,
            origin="web",
            device_id="web-" + web.provider,
        )
        event.context.update(
            capture_method="web_dom",
            history=web.history,
            message_id=key,
            identity_source=identity,
            session_title=redact_sensitive_text(web.title)[0],
            observed_at_ms=last_observed or web.observed_at,
            first_observed_ms=web.observed_at,
            timestamp_status="recorded"
            if turn.at
            else ("conflict" if turn.time_conflict else "observed_only"),
            timestamp_source=f"web_{turn.time_source or 'legacy'}"
            if turn.at
            else ("conflict" if turn.time_conflict else "observed"),
            incomplete=web.incomplete or bool(turn.attachments) or turn.truncated,
            attachment_count=turn.attachments,
            truncated=turn.truncated,
            source_host=web.host,
        )
        if identity in _RENDERED:
            # Only used to check previous-version withdrawals before ingest.
            event.context["web_occurrence"] = turn.occurrence
        if turn.images:
            if previews is None:
                raise ValueError("Missing local preview destination")
            refs = collect_images(turn.images, turn.attachments, previews)
            event.context["web_previews"] = refs
            event.context["incomplete"] = (
                web.incomplete or turn.truncated or len(refs) < turn.attachments
            )
        event.t_observed = last_observed or web.observed_at
        event.privacy = Privacy(tier="shareable", device_bound=True)
        events.append(event)
    return events


def _position_window(events: list[RawEventIn], known: dict) -> None:
    """Align overlapping partial views, preserving the original DOM index.

    Positions are relative to the first observed window and may be negative
    when the reader scrolls up. Never align keys from different schemes.
    """
    identity = events[0].context.get("identity_source")
    if identity not in {"native", "rendered_key"} or not all(
        (ev.context.get("capture_method") == "web_dom" or ev.context.get("manual_snapshot"))
        and not ev.context.get("history")
        and ev.context.get("incomplete")
        and ev.context.get("identity_source") == identity
        for ev in events
    ):
        return
    positions = {}
    for key, (ctx, _, deleted) in known.items():
        pos = ctx.get("web_position", ctx.get("turn_index"))
        if not deleted and ctx.get("identity_source") == identity and isinstance(pos, (int, float)):
            # Upgrades retain the old source_id, with the stronger identity
            # in message_id. Look up that identity before aligning windows.
            if ctx.get("native_session_id") and ctx.get("message_id"):
                key = f"{ctx['native_session_id']}:{ctx['message_id']}"
            positions[key] = pos
    ordered = sorted(events, key=lambda ev: ev.context["turn_index"])
    anchors = []
    for i, ev in enumerate(ordered):
        if ev.provenance.source_id in positions:
            ev.context["web_position"] = positions[ev.provenance.source_id]
            anchors.append(i)

    # Place each new run in a gap between stable IDs. A later view can
    # bridge two formerly disjoint windows with no free integer between them.
    # These ranks are for display only, never source indices or timestamps.
    occupied = sorted(positions.values())
    start = 0
    for end in [*anchors, len(ordered)]:
        if end > start:
            if start:
                left = ordered[start - 1].context["web_position"]
                next_index = bisect_left(occupied, left) + 1
            elif end < len(ordered):
                next_index = bisect_left(occupied, ordered[end].context["web_position"])
            else:
                # No common ID. Preserve observation order and the partial flag.
                next_index = len(occupied)
            size = end - start
            if next_index == len(occupied):
                left = occupied[-1] if occupied else -1
                step = 1
            elif next_index == 0:
                left = occupied[0] - size - 1
                step = 1
            else:
                left = occupied[next_index - 1]
                step = (occupied[next_index] - left) / (size + 1)
            for n, ev in enumerate(ordered[start:end], 1):
                ev.context["web_position"] = left + n * step
        start = end + 1


_WEB_TIMING = (
    "web_timestamp_status",
    "web_timestamp_ms",
    "web_timestamp_source",
    "web_first_observed_ms",
)
_WEB_VIEW = (
    "web_message_id",
    "web_source_hash",
    "web_turn_index",
    "web_truncated",
    "web_history",
)


def web_proof(ctx: dict, timestamp: int | None = None, *, source_hash: str | None = None) -> dict:
    """Keep independent webpage provenance when the archive wins reconciliation.

    A synthetic DOM identifier can establish that a session was opened but
    cannot prove an archive's native message ID, even if its text matches.
    """
    if ctx.get("capture_method") == "web_dom":
        native = ctx.get("identity_source") == "native"
        status = ctx.get("timestamp_status")
        absolute = "web_position" not in ctx and (ctx.get("history") or not ctx.get("incomplete"))
        first = ctx.get("first_observed_ms")
        if not first and status == "observed_only":
            first = ctx.get("sent_or_seen_ms")
        return {
            "web_observed": True,
            "web_message_id": ctx.get("message_id") if native else None,
            "web_source_hash": source_hash,
            "web_turn_index": ctx.get("turn_index") if absolute else None,
            "web_truncated": ctx.get("truncated"),
            "web_history": ctx.get("history"),
            "web_observed_at_ms": ctx.get("observed_at_ms"),
            "web_first_observed_ms": first or ctx.get("observed_at_ms"),
            "web_timestamp_status": status,
            "web_timestamp_source": ctx.get("timestamp_source")
            or ("web_legacy" if status == "recorded" else "observed"),
            "web_timestamp_ms": (timestamp or ctx.get("sent_or_seen_ms"))
            if status == "recorded"
            else None,
        }
    if ctx.get("web_observed") is True:
        proof = {
            k: ctx.get(k) for k in ("web_observed", "web_observed_at_ms", *_WEB_VIEW, *_WEB_TIMING)
        }
        # Pre-provenance archive joins kept just the ID and web time. Never
        # copy an archive's own body, order or message date into that proof.
        status = proof["web_timestamp_status"]
        if status != "recorded":
            proof["web_timestamp_ms"] = None
        if not proof["web_timestamp_source"]:
            proof["web_timestamp_source"] = {
                "recorded": "web_legacy",
                "observed_only": "observed",
                "conflict": "conflict",
            }.get(status)
        if not proof["web_first_observed_ms"] and ctx.get("timestamp_status") == "observed_only":
            proof["web_first_observed_ms"] = ctx.get("sent_or_seen_ms")
        return proof
    return {}


def _web_timing(old: dict, new: dict) -> dict:
    """Join evidence independently of body priority or observation order.

    Whole-second timestamps can be rounded. Once a disagreement exceeds
    that precision, a replay of either claim cannot resolve it.
    """
    a, b = old.get("web_timestamp_ms"), new["web_timestamp_ms"]
    # A delayed batch must not move the first accepted observation.
    first = old.get("web_first_observed_ms") or new["web_first_observed_ms"]
    if (
        old.get("web_timestamp_status") == "conflict"
        or new["web_timestamp_status"] == "conflict"
        or (a and b and abs(a - b) > 1000)
    ):
        return dict(
            web_timestamp_status="conflict",
            web_timestamp_ms=None,
            web_timestamp_source="conflict",
            web_first_observed_ms=first,
        )
    # A delayed observation can backfill a time or establish its provenance.
    # Match the history reader's preference when both claims agree.
    priority = {"web_rendered": 1, "web_dom": 2}
    prefer_new = priority.get(new["web_timestamp_source"], 0) > priority.get(
        old.get("web_timestamp_source"), 0
    )
    chosen = old if a and not (b and prefer_new) else new
    return {**{k: chosen[k] for k in _WEB_TIMING}, "web_first_observed_ms": first}


def _apply_web_time(event: RawEventIn, timing: dict) -> None:
    """An observed date can sort an undated turn, never prove a creation time."""
    first = timing["web_first_observed_ms"]
    event.t_start = event.t_end = timing["web_timestamp_ms"] or first or 0
    event.context.update(
        timestamp_status=timing["web_timestamp_status"],
        timestamp_source=timing["web_timestamp_source"],
    )
    if event.context["capture_method"] == "web_dom":
        event.context["first_observed_ms"] = first


def _archive_web_proof(old: dict, new: dict, timing: dict) -> dict:
    """Keep a separate webpage snapshot for later archive comparison."""
    if not old:
        return new
    if old["web_message_id"] and old["web_message_id"] != new["web_message_id"]:
        return old
    # A weak retry or a partial window must not replace a full transcript.
    newer = (new["web_observed_at_ms"] or 0) >= (old["web_observed_at_ms"] or 0)
    if (
        not newer
        and new["web_history"]
        and not old["web_history"]
        and new["web_source_hash"] == old["web_source_hash"]
        and new["web_message_id"] == old["web_message_id"]
    ):
        # An older matching history can supply order. Retain the later
        # observation to prevent an intervening stale edit winning on retry.
        new = dict(new, web_observed_at_ms=old["web_observed_at_ms"])
        newer = True
    replace = (
        not old["web_source_hash"]
        or (not old["web_message_id"] and new["web_message_id"])
        or (
            newer
            and (new["web_history"] or not old["web_history"])
            and (old["web_truncated"] or not new["web_truncated"])
            and (old["web_turn_index"] is None or new["web_turn_index"] is not None)
            and any(old[k] != new[k] for k in _WEB_VIEW)
        )
    )
    return {**(new if replace else old), **timing}


def _conflicting_snapshot(before: dict, old_hash: str | None, ctx: dict, digest: str) -> bool:
    """Two different bodies with equal authority and no ordering cannot confirm delivery."""
    if ctx.get("identity_source") != "native":
        return False
    prior = web_proof(before, source_hash=old_hash)
    return (
        prior.get("web_message_id") == ctx["message_id"]
        and prior.get("web_observed_at_ms") == ctx["observed_at_ms"]
        and prior.get("web_source_hash") not in (None, digest)
        and prior.get("web_history") == ctx["history"]
        and prior.get("web_truncated") == ctx["truncated"]
    )


def _merge_web(
    store: HubStore, ev: RawEventIn, before: dict, old_hash: str | None
) -> RawEventIn | None:
    """Never replace a richer capture with a partial view or delayed retry."""
    ctx = ev.context
    if before.get("capture_method") not in {"archive", "web_dom"}:
        return None
    old = web_proof(before, source_hash=old_hash)
    incoming = web_proof(ctx, ev.t_start, source_hash=ev.content["source_hash"])
    timing = _web_timing(old, incoming)
    time_changed = any(old.get(k) != timing[k] for k in _WEB_TIMING)
    from_history = bool(ctx["history"])
    was_history = bool(before.get("history"))
    same_body = old_hash == ev.content["source_hash"]
    observed = int(before.get("observed_at_ms") or 0)
    keep_previous = (
        before.get("capture_method") != "web_dom"
        or (
            before.get("identity_source") in _STABLE
            and ctx.get("identity_source") == "content_occurrence"
        )
        or (
            # A virtual window supplies a relative index. It cannot erase
            # a previously verified absolute position for the same body.
            ctx.get("identity_source") in ("native", "rendered_key")
            and same_body
            and not before.get("incomplete")
            and ctx["incomplete"]
            and ctx["attachment_count"] <= (before.get("attachment_count") or 0)
        )
        or (was_history and not from_history)
        or (was_history and not before.get("incomplete") and ctx["incomplete"])
        or (ctx["truncated"] and not before.get("truncated"))
        or (
            observed > ctx["observed_at_ms"]
            and not (from_history and not was_history and same_body)
        )
        or (
            observed == ctx["observed_at_ms"]
            and not (from_history and not was_history)
            and not (before.get("truncated") and not ctx["truncated"])
        )
    )
    # A text-only retry must not erase a previously observed thumbnail.
    # Never carry media to an edited message with different content.
    old_images = before.get("web_previews") or []
    new_images = ctx.get("web_previews") or []
    same_layout = same_body and before.get("attachment_count") == ctx.get("attachment_count")
    if same_layout and old_images:
        ordered = (
            (old_images, new_images)
            if observed < ctx["observed_at_ms"]
            else (new_images, old_images)
        )
        by_position = {item["position"]: item for group in ordered for item in group}
        ctx["web_previews"] = [by_position[k] for k in sorted(by_position)]
    if keep_previous:
        proof = {}
        if before.get("capture_method") == "archive":
            merged = _archive_web_proof(old, incoming, timing)
            if merged != old:
                proof = merged
            # An archive's own date is independent of the webpage evidence.
            time_changed = bool(proof) and before.get("timestamp_source") not in {
                "message",
                "activity",
            }
        elif (
            same_body
            and before.get("identity_source") == "content_occurrence"
            and ctx.get("identity_source") in _STABLE
            and before.get("turn_index") == ctx["turn_index"]
        ):
            # Persist the alias in L0 even if a delayed observation cannot
            # replace the prior body or metadata.
            proof.update(identity_source=ctx["identity_source"], message_id=ctx["message_id"])
            if before.get("incomplete") and "web_position" in ctx:
                proof["web_position"] = ctx["web_position"]
        if same_layout and new_images and ctx.get("web_previews") != old_images:
            proof["web_previews"] = ctx["web_previews"]
        if not time_changed and not proof:
            return None
        # Recording new evidence must not replace the original body or branch.
        with store._tx(False) as db:
            row = db.execute(
                """SELECT event_json, body_blob_sha256 FROM raw_events
                   WHERE source='ai_chat' AND connector=? AND source_id=? AND deleted=0""",
                (ev.provenance.connector, ev.provenance.source_id),
            ).fetchone()
        previous = RawEventIn.model_validate_json(row["event_json"])
        if digest := row["body_blob_sha256"]:
            try:
                body = str(store.blobs.get_text(digest)["text"])
            except (OSError, ValueError) as exc:
                raise HubStoreError("Stored turn unavailable", 503) from exc
            if hashlib.sha256(body.encode()).hexdigest() != digest:
                raise HubStoreError("Stored turn unavailable", 503)
            previous.content["text"] = body
        previous.context.update(proof)
        if time_changed:
            _apply_web_time(previous, timing)
        previous.t_observed = max(ev.t_observed or 0, previous.t_observed or 0)
        previous.provenance.content_hash = None
        return previous
    if not time_changed and (
        same_body
        and all(
            before.get(k) == ctx.get(k)
            for k in (
                "session_title",
                "identity_source",
                "message_id",
                "attachment_count",
                "web_previews",
                "truncated",
                "incomplete",
                "web_position" if "web_position" in ctx else "turn_index",
            )
        )
        and from_history == was_history
    ):
        return None
    _apply_web_time(ev, timing)
    ctx["observed_at_ms"] = max(observed, ctx["observed_at_ms"])
    return ev


def _alternate_dom_keys(events: list[RawEventIn]) -> dict[str, str]:
    """Check withdrawals across upgrades and delayed old-extension retries.

    A legacy tombstone has no remaining event_json or position. The old
    occurrence key is the strongest available check in that direction.
    """
    result = {}
    for event in events:
        ctx = event.context
        provider = ctx.get("provider")
        if ctx.get("capture_method") != "web_dom" and not ctx.get("manual_snapshot"):
            continue
        identity = ctx.get("identity_source")
        if identity in _RENDERED:
            digest = _fingerprint(ctx["role"], event.content["text"])
            other = f"dom-{digest}-{ctx.pop('web_occurrence')}"
        elif identity == "content_occurrence" and provider == "yuanbao":
            other = _position_key(
                ctx["turn_index"], _fingerprint(ctx["role"], event.content["text"])
            )
        elif identity == "content_occurrence" and provider in _RENDERED_KEYS:
            # Legacy retries may use another occurrence after scrolling.
            # Only these weak observations consult this withdrawal guard.
            other = f"weak~{ctx['role']}~{event.content['source_hash']}"
        else:
            continue
        result[event.provenance.source_id] = f"{ctx['session_id']}:{other}"
    return result


def preview_manual_file(store: HubStore, events: list[RawEventIn]) -> dict[str, int]:
    """Reconcile one untrusted file using the importer's read-only decision path."""
    counts = Counter(new=0, existing=0, deleted_skipped=0, conflicts=0)
    _remember(store, [ev.model_copy(deep=True) for ev in events], counts, {}, compare_manual=True)
    return dict(counts)


def _remember(
    store: HubStore, events: list[RawEventIn], counts: Counter, previews: dict[str, bytes],
    *, compare_manual: bool = False,
) -> None:
    if compare_manual and (
        not events or not all(e.context.get("manual_snapshot") for e in events)
        or len({(e.provenance.connector, e.context["session_id"]) for e in events}) != 1
    ):
        raise ValueError("Expected one manual conversation")
    # Bound candidate lookup to the provenance index. No body reads or global
    # scan. Never collapse identical successive prompts with distinct IDs.
    connector = events[0].provenance.connector
    sid = events[0].context["session_id"]
    alternate = _alternate_dom_keys(events)
    with store._tx(False) as db:
        withdrawn = set()
        hashes = [_fingerprint(connector, key) for key in alternate.values()]
        manual = bool(events[0].context.get("manual_snapshot"))
        manual_guards = {}
        for event in events:
            guard = manual_retry_key(
                sid, event.context["role"], event.content["source_hash"],
                missing_id=event.context["identity_source"] == "content_occurrence",
                manual_origin=not manual,
            )
            manual_guards[event.provenance.source_id] = _fingerprint(connector, guard)
        hashes.extend(manual_guards.values())
        # After a rebuild only the withdrawal ledger may remain. Keep
        # each query below the older SQLite bound on host parameters.
        hashes.extend(_fingerprint(connector, e.provenance.source_id) for e in events)
        for start in range(0, len(hashes), 500):
            group = hashes[start:start + 500]
            marks = ",".join("?" for _ in group)
            withdrawn.update(
                row[0]
                for row in db.execute(
                    f"SELECT source_hash FROM ai_withdrawn_keys WHERE source_hash IN ({marks})",
                    group,
                )
            )
        rows = db.execute(
            """SELECT source_id, deleted, valid_until, json_extract(event_json,'$.context') ctx,
               json_extract(event_json,'$.content.source_hash') fingerprint
               FROM raw_events WHERE source='ai_chat' AND connector=? AND source_id>=? AND source_id<?""",
            (connector, sid + ":", sid + ";"),
        )
        known = {}
        aliases = dict(
            db.execute(
                """SELECT a.alias_hash, r.source_id FROM raw_events AS r
               JOIN ai_turn_aliases AS a ON a.raw_id=r.id
               WHERE r.source='ai_chat' AND r.connector=? AND r.source_id>=? AND r.source_id<?""",
                (connector, sid + ":", sid + ";"),
            )
        )
        same = defaultdict(list)
        by_position = defaultdict(list)
        now = now_ms()
        for row in rows:
            ctx = json.loads(row["ctx"] or "{}")
            key = row["source_id"]
            expired = (manual or ctx.get("manual_snapshot")) and (
                row["valid_until"] is not None and row["valid_until"] <= now
            )
            known[key] = (ctx, row["fingerprint"], row["deleted"] or expired)
            if ctx.get("message_id"):
                aliases[_fingerprint(connector, f"{sid}:{ctx['message_id']}")] = key
            if ctx.get("manual_snapshot") and ctx.get("web_message_id"):
                aliases[_fingerprint(connector, f"{sid}:{ctx['web_message_id']}")] = key
            pair = (ctx.get("role"), row["fingerprint"])
            same[pair].append(key)
            if alternate or manual or ctx.get("manual_snapshot"):
                by_position[pair, ctx.get("turn_index")].append(key)
    _position_window(events, known)
    incoming = Counter((ev.context["role"], ev.content["source_hash"]) for ev in events)
    for ev in events:
        ctx = ev.context
        key = ev.provenance.source_id
        alias_hash = _fingerprint(connector, key)
        if alias_hash in withdrawn:
            counts["deleted_skipped"] += 1
            continue
        if key not in known and alias_hash in aliases:
            key = aliases[alias_hash]
            ev.provenance.source_id = key
        fingerprint = ev.content["source_hash"]
        pair = (ctx["role"], fingerprint)
        web = ctx.get("capture_method") == "web_dom"
        # Exact content can align one synthetic turn to a native archive
        # message only when the role and position also agree.
        candidates = same[pair]
        matches = by_position.get((pair, ctx["turn_index"]), ())
        if key not in known:
            # Repeated prompts can still have a unique counterpart in each
            # slot. Never bind two stable IDs or overwrite a surviving copy
            # when a different occurrence of this text has been withdrawn.
            guarded = manual_guards[key] in withdrawn
            if len(matches) == 1:
                prior, _, deleted = known[matches[0]]
                weak = ctx["identity_source"] == "content_occurrence"
                prior_weak = prior.get("identity_source") == "content_occurrence" and not prior.get("web_message_id")
                if (manual or prior.get("manual_snapshot")) and weak != prior_weak:
                    if manual or guarded or deleted:
                        counts["deleted_skipped" if deleted else "existing"] += 1
                        continue
                    key = matches[0]
            if guarded:
                counts["deleted_skipped"] += 1
                continue
        if key not in known and key in alternate:
            other = alternate[key]
            if (other in known and known[other][2]) or _fingerprint(connector, other) in withdrawn:
                counts["deleted_skipped"] += 1
                continue
            # An identical message at another position is a separate turn,
            # including when both positions arrive in the same window.
            if len(matches) == 1:
                prior = known[matches[0]][0].get("identity_source")
                if prior == "content_occurrence" and ctx["identity_source"] in _RENDERED:
                    key = matches[0]
                elif prior in _RENDERED and ctx["identity_source"] == "content_occurrence":
                    # Do not bind a weak occurrence to this position permanently.
                    counts["deleted_skipped" if known[matches[0]][2] else "existing"] += 1
                    continue
        # Older ChatGPT imports used the mapping node, not message.id.
        legacy = f"{sid}:{ctx.get('archive_node_id')}"
        if (
            key not in known
            and ctx.get("provider") == "chatgpt"
            and ctx.get("archive_node_id")
            and legacy in known
            and not known[legacy][0].get("capture_method")
        ):
            key = legacy
        elif not manual and key not in known and len(candidates) == incoming[pair] == 1:
            prior = known[candidates[0]][0]
            if (
                not prior.get("manual_snapshot")
                and prior.get("turn_index") == ctx.get("turn_index")
                and (
                    prior.get("capture_method") != ctx.get("capture_method")
                    or (
                        prior.get("identity_source") == "content_occurrence"
                        and ctx.get("identity_source") in ("native", "rendered_pair")
                        and ctx.get("provider") in ("doubao", "gemini-web")
                    )
                    or (
                        bool(prior.get("history")) != bool(ctx.get("history"))
                        and "native" in (prior.get("identity_source"), ctx.get("identity_source"))
                    )
                )
                and "content_occurrence"
                in (prior.get("identity_source"), ctx.get("identity_source"))
            ):
                key = candidates[0]
        # Manual files can neither assert a new alias nor revise an existing
        # event. Stop here for previews before entering any write path.
        if manual:
            if key in known:
                before, old_hash, deleted = known[key]
                same_turn = before.get("role") == ctx["role"] and old_hash == fingerprint
                counts["deleted_skipped" if deleted else "existing" if same_turn else "conflicts"] += 1
                continue
            if compare_manual:
                counts["new"] += 1
                continue
        if key != ev.provenance.source_id:
            ev.provenance.source_id = key
            with store._tx(True) as db:
                db.execute(
                    """INSERT OR IGNORE INTO ai_turn_aliases(alias_hash, raw_id)
                       SELECT ?, id FROM raw_events WHERE source='ai_chat' AND connector=? AND source_id=?""",
                    (alias_hash, connector, key),
                )
            counts["aligned"] += 1
        if key in known:
            before, old_hash, deleted = known[key]
            if deleted:
                counts["deleted_skipped"] += 1
                continue
            # Seeing A twice does not create a second raw event. Keep the
            # latest delivery time separately so A@1, A@3, B@2 cannot leave
            # B as the final body after an offline retry. Scope the cursor to
            # the same native identity and evidence type, never a weak match.
            native_retry = (
                web
                and before.get("capture_method") == "web_dom"
                and before.get("identity_source") == ctx["identity_source"] == "native"
                and before.get("message_id") == ctx["message_id"]
                and before.get("history") == ctx["history"]
                and before.get("truncated") == ctx["truncated"]
            )
            if native_retry:
                receipt_key = _fingerprint(
                    alias_hash, f"{int(ctx['history'])}:{int(ctx['truncated'])}"
                )
                checkpoint = store.get_collector_checkpoint(_RECEIPTS, receipt_key)
                seen = (checkpoint or {}).get("cursor", {}).get("seen", 0)
                if type(seen) is not int or not 0 <= seen <= 253402300799999:
                    raise HubStoreError("Invalid AI delivery cursor", 503)
                if seen > (before.get("observed_at_ms") or 0):
                    before = {**before, "observed_at_ms": seen}
            if before.get("role") != ctx["role"] or (
                web and _conflicting_snapshot(before, old_hash, ctx, fingerprint)
            ):
                counts["conflicts"] += 1
                continue
            if web:
                merged = _merge_web(store, ev, before, old_hash)
                if merged is None:
                    persist_images(store.data_dir, before.get("web_previews", []), previews)
                    if (
                        native_retry
                        and old_hash == fingerprint
                        and ctx["observed_at_ms"] > (before.get("observed_at_ms") or 0)
                    ):
                        store.set_collector_checkpoint(
                            _RECEIPTS, receipt_key, cursor={"seen": ctx["observed_at_ms"]}
                        )
                    counts["existing"] += 1
                    continue
                ev = merged
                ctx = ev.context
            else:
                proof = web_proof(before, source_hash=old_hash)
                ctx.update(proof)
                if (
                    before.get("web_previews")
                    and old_hash == fingerprint
                    and before.get("attachment_count") == ctx.get("attachment_count")
                ):
                    ctx["web_previews"] = before["web_previews"]
                if ctx.get("timestamp_status") == "missing":
                    if before.get("timestamp_source") in {"message", "activity"}:
                        ev.t_start = ev.t_end = before["sent_or_seen_ms"]
                        ctx["timestamp_status"] = before["timestamp_status"]
                        ctx["timestamp_source"] = before["timestamp_source"]
                    elif proof:
                        _apply_web_time(ev, proof)
        ctx["sent_or_seen_ms"] = ev.t_start
        # Never use a browser observation as proof of a local workspace.
        # Keep the native key in provenance for matching exports and replay.
        ctx["native_session_id"] = sid
        ctx["session_id"] = f"web~{ctx['provider']}~{sid}"
        # Reconciliation can retain an older edition. Keep its explicit
        # restrictions and never remove the device ceiling on new writes.
        ev.privacy.tier = ev.privacy.tier or "shareable"
        ev.privacy.device_bound = True
        try:
            # As with body blobs, flush bytes before appending the L0 reference.
            # Never materialize pixels for a withdrawn key (including aliases).
            if ctx.get("web_previews") and previews:
                with store._tx(False) as db:
                    if db.execute(
                        "SELECT 1 FROM ai_withdrawn_keys WHERE source_hash IN (?,?)",
                        (alias_hash, _fingerprint(connector, key)),
                    ).fetchone():
                        counts["deleted_skipped"] += 1
                        continue
                persist_images(store.data_dir, ctx["web_previews"], previews)
            res = store.ingest_event(ev, write_l0=True, sync_md=False)
        except HubStoreError as exc:
            if exc.status != 410:
                raise
            counts["deleted_skipped"] += 1
        else:
            counts[res["status"]] += 1


def save_turns(
    store: HubStore, events: list[RawEventIn], *, previews: dict[str, bytes] | None = None
) -> dict[str, int]:
    """Serialize revisions with existing Hub transactions, without holding a lock while parsing."""
    groups = defaultdict(list)
    for original in events:
        groups[(original.provenance.connector, original.context["session_id"])].append(original)
    counts = Counter()
    for group in groups.values():
        # A pause can begin during archive parsing or between two sessions.
        if is_capture_privacy_paused(store.data_dir):
            raise HubStoreError("Capture is paused", status=423)
        for host, provider, at in {
            (e.context["source_host"], e.context["provider"], e.context["observed_at_ms"])
            for e in group if e.context.get("manual_snapshot") or e.context.get("capture_method") == "web_dom"
        }:
            _check_source(store, host, provider, at)
        with store.batch_write():
            _remember(store, [ev.model_copy(deep=True) for ev in group], counts, previews or {})
    return dict(counts)
