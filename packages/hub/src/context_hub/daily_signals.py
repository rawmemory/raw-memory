"""Screened review candidates for daily synthesis. Selection never grants authority."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from .curation_safety import citations
from .dream_backfill import _TRIVIAL_ACK_RE, _is_im_chat_source, pack_episode_samples
from .evidence_visibility import has_raw_blob_col, raw_scope_sql
from .models import now_ms
from .speaker_review import render_sample

_OWNER_ACTORS = frozenset({"self", "user", "owner", "me"})
_ROUTINE = re.compile(
    r"我(?:们)?(?:一般|通常|习惯|平时|每次|总是|一直|默认)|我的(?:工作|流程|习惯|偏好)|"
    r"\b(?:I|we) (?:usually|always|routinely|prefer|typically)\b|\bmy (?:routine|workflow)\b", re.I,
)
_VIEWPOINT = re.compile(r"我(?:们)?(?:觉得|认为|希望|建议|要求|倾向)|\bI (?:think|want|suggest)\b", re.I)
_CRITERION = re.compile(
    r"应该|需要|必须|不应|重点|原则|关键|标准|统一|默认|保持|不要再|"
    r"\b(?:should|must|consistent|criteria|by default)\b", re.I,
)
_RELAY = re.compile(r"^[─━-]{3,}\s*(?:From|发件人)[:：].{1,180}?[─━-]{3,}", re.I)
_QUOTED = re.compile(
    r"转述|(?:^|以下|下列|这是|[\s，。])引用|引文|译文|原文|转发|范例|反例|反驳|翻译|摘录|别人|不同意|不认同|"
    r"\b(?:quote[ds]?|forwarded|example|translate|disagree|refute|critique)\b", re.I,
)
_ADOPTION = re.compile(
    r"^(?:(?:我|我们)?(?:已(?:经)?)?(?:(?:决定|确定|同意|正式|明确)(?:采用|使用|按|执行|选用)|"
    r"就按|以后默认|定下来了)|(?:I (?:choose|approve|decided)|we decided|adopt this|go ahead with)\b)", re.I,
)
_UNCERTAIN = re.compile(
    r"[?？]|是否|如果|假如|要是|尚未|还未|没有|待定|暂不|取消|撤回|再议|[吗么呢吧]\s*[。！!]*$|"
    r"\b(?:if|unless|whether|not|never|maybe|provided|pending)\b", re.I,
)
_MECHANISM = re.compile(
    r"负责|各自|分别|分工|各(?:做|管|承担|完成|处理)|交给|分为|拆成|分开|取代|替代|从而|以便|"
    r"\b(?:instead of|responsible for|split into|each handles|so that|delegat\w+)\b", re.I,
)


def _daily_clip_ids(samples: list[dict[str, Any]]) -> set[str]:
    """Make self-descriptions visible for inspection. Copying never confers authority."""
    chosen: dict[str, str] = {}
    for s in reversed(samples):
        if s["source"] != "clipboard" or s["actor"] not in _OWNER_ACTORS:
            continue
        text = s["snippet"]
        if len(text) < 24 or _RELAY.match(text) or _QUOTED.search(text):
            continue
        if text.startswith(("```", "http://", "https://", "{", "<", "@", ">", "“", '"')):
            continue
        # A question followed by an unrelated sentence about defaults is not a standard.
        standard = any(
            _VIEWPOINT.search(sentence) and _CRITERION.search(sentence)
            for sentence in re.split(r"[。！？!?.]", text)
        )
        if _ROUTINE.search(text) or standard:
            chosen.setdefault(text.casefold(), s["id"])
            if len(chosen) == 3:
                break
    return set(chosen.values())


def _review_ids(samples: list[dict[str, Any]]) -> set[str]:
    """Reserve at most one local exchange in addition to the bounded clipboard selection."""
    clips = _daily_clip_ids(samples)
    for i in reversed(range(len(samples))):
        turn = samples[i]
        source, text = turn["source"], turn["snippet"]
        if turn["actor"] not in _OWNER_ACTORS or not (source == "ai_chat" or _is_im_chat_source(source)):
            continue
        if len(text) < 4 or _TRIVIAL_ACK_RE.fullmatch(text) or _RELAY.match(text):
            continue
        if _MECHANISM.search(text) and _VIEWPOINT.search(text):
            return clips | {turn["id"]}
        # A short completion can supply the missing part of a design. Require a
        # local, same-channel exchange, a mechanism and a distinct contribution.
        if not i or source == "ai_chat":
            continue
        start = i - 1
        if start and samples[start - 1]["actor"] == samples[start]["actor"]:
            start -= 1
        context = samples[start:i]
        if (context[-1]["actor"] in _OWNER_ACTORS or not context[-1]["actor"]
                or any(s["source"] != source for s in context)
                or turn["t_start"] - context[0]["t_start"] > 120_000):
            continue
        prior = " ".join(s["snippet"] for s in context)
        if not _MECHANISM.search(prior) or text.casefold() in prior.casefold():
            continue
        # Parallel labels often share a noun. Avoid granting weight to a bare
        # acknowledgement, backchannel or a re-quoted label.
        terms = re.findall(r"[a-zA-Z]{3,}", text) + re.findall(r"(?=([\u4e00-\u9fff]{2}))", text)
        related = any(term.casefold() in prior.casefold() for term in terms)
        if _MECHANISM.search(text) or related or _VIEWPOINT.search(text):
            return clips | {s["id"] for s in samples[start:i + 1]}
    return clips


def daily_samples(rows: list[Any], *, extended: bool) -> tuple[list[dict[str, Any]], str]:
    samples, outcome = pack_episode_samples(
        rows, max_samples=16 if extended else 10, max_snippet_len=420 if extended else 340,
        reserve_for_review=_review_ids,
    )
    exchange = [s for s in samples if s.get("review_candidate") and _is_im_chat_source(s["source"])]
    if len(exchange) > 1:
        for sample in exchange:
            sample["exchange_ids"] = [s["id"] for s in exchange]
    for s in samples:
        if s["source"] == "ai_chat" and s["actor"] in _OWNER_ACTORS and _RELAY.match(s["snippet"]):
            s["actor"] = "forwarded"
    return samples, outcome


def review_candidates(brief: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    candidates = {}
    for ep in brief.get("episodes_packed") or []:
        selected = [s for s in ep.get("samples") or [] if s.get("review_candidate")]
        if selected:
            candidates[ep["id"]] = selected
    return candidates


def link_submitted_turns(
    conn: sqlite3.Connection, episodes: list[dict[str, Any]], start_ms: int, end_ms: int,
) -> set[str]:
    """Find a unique nearby self turn containing the complete copy, before redaction.

    The original remains in its own episode. Only the matching turn can be
    cited alongside the copy. Never use a truncated snippet as a join key.
    """
    clips = {
        s["id"]: s for ep in episodes for s in ep["samples"]
        if s.get("review_candidate") and s["source"] == "clipboard"
    }
    if not clips:
        return set()
    now = now_ms()
    has_blob = has_raw_blob_col(conn)
    inline_only_sql = (
        " AND c.body_blob_sha256 IS NULL AND r.body_blob_sha256 IS NULL"
        " AND COALESCE(c.body_char_len, length(c.body_text)) BETWEEN 24 AND 600"
        " AND COALESCE(r.body_char_len, length(r.body_text)) <= 600"
        if has_blob
        else ""
    )
    rows = conn.execute(
        f"""SELECT c.id AS clip_id, r.id, r.t_start, r.source, r.actor, r.kind, r.body_text,
                   '' AS title, r.episode_id, length(c.body_text) AS copy_length
            FROM json_each(?) ids CROSS JOIN raw_events c CROSS JOIN raw_events r
            WHERE c.id=ids.value AND c.deleted=0 AND {raw_scope_sql('c', at_ms=now)}
              AND r.source='ai_chat' AND r.kind='chat_turn' AND r.deleted=0
              AND r.t_start BETWEEN c.t_start-60000 AND c.t_start+60000
              AND r.t_start BETWEEN ? AND ? AND {raw_scope_sql('r', at_ms=now)}
              {inline_only_sql}
              AND length(c.body_text) BETWEEN 24 AND 600
              AND length(r.body_text) <= 600 AND substr(r.body_text,-length(c.body_text))=c.body_text
              AND (COALESCE(c.project,'')='' OR c.project=r.project)""",
        (json.dumps(list(clips)), start_ms, end_ms),
    )
    matches: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        if row["actor"] in _OWNER_ACTORS:
            matches.setdefault(row["clip_id"], []).append(row)
    linked = set()
    for key, turns in matches.items():
        if len(turns) != 1:
            continue
        row = turns[0]
        body = row["body_text"].strip()
        if body.startswith(("Q: ", "A: ", ">", "<", "“", '"')) or _RELAY.match(body) or _QUOTED.search(body):
            continue
        # When a copy was appended to a longer message, require an attributable
        # lead-in and preserve it for inspection. A quotation is not a self-report.
        prefix = row["body_text"][:-row["copy_length"]].strip()
        if prefix and not (_VIEWPOINT.search(prefix) or _ROUTINE.search(prefix)):
            continue
        screened, _ = pack_episode_samples(turns, max_snippet_len=600)
        if not screened or screened[0].get("agent_questions"):
            continue
        turn = screened[0]
        turn["episode_id"] = row["episode_id"]
        turn["same_text"] = row["copy_length"] == len(row["body_text"])
        clips[key]["submitted_turn"] = turn
        linked.add(turn["id"])
    return linked


def render_candidate(sample: dict[str, Any]) -> str:
    """Keep speaker roles and paired provenance in every extraction path."""
    if sample["source"] != "clipboard":
        role = "self" if sample["actor"] in _OWNER_ACTORS else "other"
        return f"- `{sample['id']}` [discussion, {role}] {render_sample(sample)}"
    line = f"- `{sample['id']}` [clipboard, verify authorship] {sample['snippet']}"
    if turn := sample.get("submitted_turn"):
        context = "same text" if turn["same_text"] and not sample["snippet"].endswith("…") else turn["snippet"]
        line += f"\n  Matching submission `{turn['id']}` [self, same occurrence]: {context}"
    return line


_SITUATIONAL = re.compile(r"目前|暂时|这次|这一次|本次|此刻|\b(?:currently|this time|for now)\b", re.I)
_STANDING = re.compile(
    r"一直|长期|以后|今后|每次|默认|记住|习惯|偏好|原则|"
    r"\b(?:always|prefer|by default|going forward|remember)\b", re.I,
)


def _confirms_adoption(text: str) -> bool:
    """Require a direct assertion. Ambiguous or retracted choices stay tentative."""
    if _QUOTED.search(text) or _UNCERTAIN.search(text):
        return False
    return any(_ADOPTION.match(part.strip()) for part in re.split(r"[。！!\n.]", text))


def unverified_claim_sources(
    parsed: dict[str, Any], brief: dict[str, Any], valid_ev: set[str],
) -> set[str]:
    """Extend the daily tentative-evidence boundary, never infer a new claim from a cue."""
    samples = {
        s["id"]: s for ep in brief.get("episodes_packed") or [] for s in ep["samples"]
        if s["id"] in valid_ev
    }
    linked_only: dict[str, set[str]] = {}
    packed_ids = set(samples)
    for sample in list(samples.values()):
        turn = sample.get("submitted_turn")
        if not turn or turn["id"] not in valid_ev:
            continue
        if turn["id"] not in packed_ids:
            linked_only.setdefault(turn["id"], set()).add(sample["id"])
            samples[turn["id"]] = turn
    available = set(samples)
    held: set[str] = set()
    for group in ("decisions", "memories", "project_profiles", "user_profile"):
        proposals = parsed.get(group) or []
        if group == "user_profile":
            proposals = [proposals]
        if not isinstance(proposals, list):
            continue
        for item in proposals:
            refs = citations(item, available) if isinstance(item, dict) else []
            if not refs:
                continue
            cited = [samples[r] for r in refs]
            kind = str(item.get("kind") or "").strip().lower()
            scope = str(item.get("scope") or ("project" if item.get("project") else "global")).strip().lower()
            # This filter only addresses authorship ambiguity. Do not change
            # unrelated pipelines (e.g. a project pointer from repository metadata).
            if not any(s["source"] in {"ai_chat", "clipboard"} or s.get("review_candidate")
                       or s["source"].startswith("notes.") for s in cited):
                continue
            direct = [
                s for s in cited
                if s["source"] == "voice"  # separate speaker and calendar checks
                or (s.get("actor") in _OWNER_ACTORS and s["source"] not in {"clipboard", "browser", "window"}
                    and (not s["source"].startswith("notes.") or s["source"] == "notes.manual"))
            ]
            # Research can support attributed facts. It does not establish a
            # personal rule, a profile change or a confirmed product decision.
            personal = group != "memories" or kind in {"preference", "workflow", "commitment"}
            unmatched = {
                s["id"] for s in cited if s["source"] == "clipboard"
                and (s.get("submitted_turn") or {}).get("id") not in refs
            }
            held.update(unmatched)
            held.update(r for r in refs if r in linked_only and linked_only[r].isdisjoint(refs))
            if group == "decisions":
                # A second source cannot validate a relayed status.
                held.update(s["id"] for s in cited if s.get("actor") == "forwarded")
                # Matching a submission authenticates the utterance, not an
                # inferred choice. A request for another draft is still open.
                for sample in cited:
                    if (turn := sample.get("submitted_turn")) and not _confirms_adoption(turn["snippet"]):
                        held.add(sample["id"])
            if any(s.get("exchange_ids") for s in cited):
                # A fragment of a joint proposal cannot establish the mechanism.
                # A distinct, direct confirmation can establish adoption.
                exchange = {eid for s in cited for eid in s.get("exchange_ids", [])}
                adopted = any(s["id"] not in exchange and _confirms_adoption(s["snippet"]) for s in direct)
                if not exchange.issubset(refs) or (personal and not adopted):
                    held.update(exchange.intersection(refs))
            elif not direct and personal:
                held.update(refs)
            elif (group == "memories" and kind == "preference"
                  and scope not in {"project", "ephemeral"}
                  and direct and all(s["source"] == "ai_chat" for s in direct)):
                words = " ".join(s["snippet"] for s in direct)
                if _SITUATIONAL.search(words) and not (_STANDING.search(words) or _ROUTINE.search(words)):
                    held.update(refs)
    return held
