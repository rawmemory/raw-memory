"""Compression Fidelity, Exchange-Pair Provenance & Anti-Noise Durability Inspector for Raw Memory.

Measures THREE complementary axes of curated Memory quality:
1. **Claim-to-Evidence Precision (`claim_support_rate`)**:
   Extracts every concrete factual token (versions/numbers/sizes, domains, technical/product
   identifiers) from a compressed Decision or Memory and verifies whether each token is
   actually present inside its cited verbatim Raw Evidence (`evidence_ids`).
2. **Anti-Noise & Durability Hygiene (`durability_hygiene_rate`)** — Meta Benchmark Pillar #4:
   Flags three proven real-world memory pollution failure modes calibrated from human adjudication:
   - `volatile_status_snapshot`: transient external status (Build NNN, App Store 提审进度, PR #N)
     that should live as a `Project Profile` live lookup pointer instead of L3 memory.
   - `duplicate_of:<id>`: Decision <-> Memory near-duplicate restating the same fact.
   - `isolated_short_reply`: short elliptical `ai_chat` user reply (< 28 chars) cited without
     its preceding conversational Q&A turn.
3. **Episode Omission Recall (`high_signal_coverage_rate`)**:
   Scans every curated Episode's raw events for `actor='self'` high-signal turns and surfaces
   potentially omitted user constraints/nuances.

When `include_quotes=True`, each cited `ai_chat` evidence entry also includes its
conversational exchange window (`±1` adjacent turns within the same session/episode) so
humans and auditing agents always see full Q&A context rather than isolated sentences.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from context_hub.models import now_ms

_DOMAIN_RE = re.compile(
    r"\b[a-z0-9](?:[a-z0-9-]{0,40}[a-z0-9])?\.(?:app|ai|dev|com|org|io|net|md|py|swift|json|sqlite3?)\b",
    re.I,
)
_VERSION_OR_NUM_RE = re.compile(r"\bv?\d+(?:\.\d+)*(?:\s*(?:GB|MB|KB|MiB|GiB|ms|mm|%))?\b", re.I)
_IDENT_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_.-]{2,}\b")
_COMPACT_RE = re.compile(r"[\s_-]+")
_NONWORD_RE = re.compile(r"[\s\W_]+")
_UPPER_OR_PUNCT_RE = re.compile(r"[A-Z._-]")

# Transient external operational snapshots that belong in L1/L2 logs or Project Profile pointers, not L3 Memory
_VOLATILE_SNAPSHOT_RE = re.compile(
    r"(?:\bbuild\s*\d+\b|提审|重新提审|挂载\s*build|内测推进|\bpr\s*#\d+\b|testflight\s*build\s*\d+|ci\s*(?:通过|失败))",
    re.I,
)

_GENERIC_CLAIM_WORDS = {
    "app",
    "build",
    "phase",
    "meta",
    "raw",
    "memory",
    "agent",
    "for",
    "and",
    "the",
    "with",
    "from",
    "macos",
    "ios",
    "watch",
    "store",
    "benchmark",
    "memory.md",
    "v1",
    "v2",
    "why",
    "how",
    "apply",
}


class ClaimCheckItem(BaseModel):
    item_id: str
    item_kind: str  # "decision" | "memory"
    status: str
    authority: str
    project: str | None
    topic_or_title: str
    statement: str
    evidence_ids: list[str]
    evidence_actors: list[str]
    evidence_quotes: list[dict[str, Any]] = Field(default_factory=list)
    extracted_claims: list[str] = Field(default_factory=list)
    supported_claims: list[str] = Field(default_factory=list)
    unsupported_claims: list[str] = Field(default_factory=list)
    claim_support_rate: float = 1.0
    noise_flags: list[str] = Field(default_factory=list)


class EpisodeOmissionItem(BaseModel):
    episode_id: str
    project: str | None
    title: str
    total_events: int
    human_turns: int
    high_signal_human_turns: int
    covered_high_signal_turns: int
    coverage_rate: float
    omitted_turns: list[dict[str, Any]] = Field(default_factory=list)


class FidelityReport(BaseModel):
    data_dir: str
    audited_at_ms: int
    avg_claim_support_rate: float
    total_claims_checked: int
    total_unsupported_claims: int
    durability_hygiene_rate: float = 1.0
    total_noise_flags: int = 0
    project_profiles_count: int = 0
    avg_episode_signal_coverage: float
    items: list[ClaimCheckItem] = Field(default_factory=list)
    episode_omissions: list[EpisodeOmissionItem] = Field(default_factory=list)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _char_bigrams(text: str) -> set[str]:
    compact = _NONWORD_RE.sub("", _norm(text))
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


def _bigram_jaccard(a: str, b: str) -> float:
    sa = _char_bigrams(a)
    sb = _char_bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def extract_verifiable_claims(text: str) -> list[str]:
    """Extract concrete numbers/versions/domains/technical identifiers from a compressed statement."""
    claims: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        cleaned = tok.strip(".,;:()[]{}\"'`")
        if not cleaned:
            return
        low = cleaned.lower() if cleaned.isascii() else _norm(cleaned)
        if not low or low in _GENERIC_CLAIM_WORDS or low in seen:
            return
        if len(low) == 1 and low.isdigit():
            return
        seen.add(low)
        claims.append(cleaned)

    for m in _DOMAIN_RE.finditer(text):
        _add(m.group(0))
    for m in _VERSION_OR_NUM_RE.finditer(text):
        _add(m.group(0))
    for m in _IDENT_RE.finditer(text):
        tok = m.group(0)
        if _UPPER_OR_PUNCT_RE.search(tok):
            _add(tok)

    return claims


def _claim_supported_in_text(
    claim: str,
    evidence_norm: str,
    evidence_compact: str | None = None,
) -> bool:
    low = claim.lower() if claim.isascii() else _norm(claim)
    if low in evidence_norm:
        return True
    compact_claim = _COMPACT_RE.sub("", low)
    if len(compact_claim) >= 3:
        compact_ev = (
            evidence_compact if evidence_compact is not None else _COMPACT_RE.sub("", evidence_norm)
        )
        if compact_claim in compact_ev:
            return True
    return bool(low.startswith("v") and len(low) > 2 and low[1:] in evidence_norm)


def _parse_signal_hints(raw_val: Any) -> list[str]:
    if not raw_val:
        return []
    if isinstance(raw_val, list):
        return [str(x) for x in raw_val]
    if isinstance(raw_val, str):
        try:
            parsed = json.loads(raw_val)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except ValueError:
            return []
    return []


def inspect_compression_fidelity(
    data_dir: Path,
    *,
    include_quotes: bool = False,
    project: str | None = None,
    max_episodes: int = 30,
    max_events_per_episode: int = 200,
    max_omitted_per_episode: int = 25,
) -> FidelityReport:
    """Inspect Claim-to-Evidence precision, Anti-Noise durability hygiene, and Episode omissions."""
    root = Path(data_dir).expanduser()
    db_path = root / "hub.sqlite3"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cur = conn.cursor()

    try:
        if project:
            dec_rows = cur.execute(
                "SELECT id, status, authority, project, topic, statement "
                "FROM decisions WHERE status != 'retracted' AND project = ? ORDER BY valid_at ASC",
                (project,),
            ).fetchall()
            mem_rows = cur.execute(
                "SELECT id, kind, origin, project, title, body "
                "FROM memories WHERE deleted = 0 AND project = ? ORDER BY created_at ASC",
                (project,),
            ).fetchall()
            if max_episodes > 0:
                ep_rows = cur.execute(
                    "SELECT id, project, title, summary, overview "
                    "FROM episodes WHERE status IN ('curated', 'manual') AND project = ? "
                    "ORDER BY t_end DESC, t_start DESC LIMIT ?",
                    (project, max_episodes),
                ).fetchall()
            else:
                ep_rows = cur.execute(
                    "SELECT id, project, title, summary, overview "
                    "FROM episodes WHERE status IN ('curated', 'manual') AND project = ? "
                    "ORDER BY t_start ASC",
                    (project,),
                ).fetchall()
        else:
            dec_rows = cur.execute(
                "SELECT id, status, authority, project, topic, statement "
                "FROM decisions WHERE status != 'retracted' ORDER BY valid_at ASC"
            ).fetchall()
            mem_rows = cur.execute(
                "SELECT id, kind, origin, project, title, body "
                "FROM memories WHERE deleted = 0 ORDER BY created_at ASC"
            ).fetchall()
            if max_episodes > 0:
                ep_rows = cur.execute(
                    "SELECT id, project, title, summary, overview "
                    "FROM episodes WHERE status IN ('curated', 'manual') "
                    "ORDER BY t_end DESC, t_start DESC LIMIT ?",
                    (max_episodes,),
                ).fetchall()
            else:
                ep_rows = cur.execute(
                    "SELECT id, project, title, summary, overview "
                    "FROM episodes WHERE status IN ('curated', 'manual') ORDER BY t_start ASC"
                ).fetchall()

        dec_ev: dict[str, list[str]] = defaultdict(list)
        dec_ids = [str(d[0]) for d in dec_rows]
        for start in range(0, len(dec_ids), 400):
            chunk = dec_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for did, rid in cur.execute(
                f"SELECT decision_id, raw_id FROM decision_evidence WHERE decision_id IN ({ph})",
                chunk,
            ):
                dec_ev[did].append(rid)

        mem_ev: dict[str, list[str]] = defaultdict(list)
        mem_ids = [str(m[0]) for m in mem_rows]
        for start in range(0, len(mem_ids), 400):
            chunk = mem_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for mid, rid in cur.execute(
                f"SELECT memory_id, raw_id FROM memory_evidence WHERE memory_id IN ({ph})",
                chunk,
            ):
                mem_ev[mid].append(rid)

        ep_ev_all: dict[str, list[str]] = defaultdict(list)
        ep_ids = [str(ep[0]) for ep in ep_rows]
        for start in range(0, len(ep_ids), 400):
            chunk = ep_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for epid, rid in cur.execute(
                f"SELECT episode_id, raw_id FROM episode_events WHERE episode_id IN ({ph})",
                chunk,
            ):
                ep_ev_all[epid].append(rid)

        ep_ev_sampled: dict[str, list[str]] = {}
        for epid in ep_ids:
            eids = ep_ev_all.get(epid, [])
            if max_events_per_episode > 0 and len(eids) > max_events_per_episode:
                ep_ev_sampled[epid] = eids[:max_events_per_episode]
            else:
                ep_ev_sampled[epid] = eids

        # Fetch cited raw_events (all actors/tiers for claim checks), plus ONLY self &
        # non-local_only raw_events for episode omission scans (avoiding unnecessary hydration
        # of assistant/local_only turns and full $.context JSON blobs).
        cited_raw_ids = sorted(
            {rid for rids in dec_ev.values() for rid in rids}
            | {rid for rids in mem_ev.values() for rid in rids}
        )
        cited_raw_set = set(cited_raw_ids)
        ep_only_raw_ids = sorted(
            {rid for rids in ep_ev_sampled.values() for rid in rids} - cited_raw_set
        )

        raw_map: dict[str, dict[str, Any]] = {}
        for start in range(0, len(cited_raw_ids), 400):
            chunk = cited_raw_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for r in cur.execute(
                f"SELECT id, source, actor, episode_id, t_start, title, body_text, privacy_tier, "
                f"json_extract(event_json, '$.context.session_id'), "
                f"json_extract(event_json, '$.context.signal_hints') "
                f"FROM raw_events WHERE +deleted = 0 AND id IN ({ph})",
                chunk,
            ):
                raw_map[r[0]] = {
                    "id": r[0],
                    "source": r[1],
                    "actor": r[2],
                    "episode_id": r[3],
                    "t_start": r[4],
                    "title": r[5],
                    "body_text": r[6],
                    "privacy_tier": r[7],
                    "_session_id": r[8],
                    "_signal_hints": _parse_signal_hints(r[9]),
                }

        for start in range(0, len(ep_only_raw_ids), 400):
            chunk = ep_only_raw_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for r in cur.execute(
                f"SELECT id, source, actor, episode_id, t_start, body_text, privacy_tier, "
                f"json_extract(event_json, '$.context.session_id'), "
                f"json_extract(event_json, '$.context.signal_hints') "
                f"FROM raw_events "
                f"WHERE +deleted = 0 AND +privacy_tier != 'local_only' AND actor = 'self' "
                f"AND id IN ({ph})",
                chunk,
            ):
                raw_map[r[0]] = {
                    "id": r[0],
                    "source": r[1],
                    "actor": r[2],
                    "episode_id": r[3],
                    "t_start": r[4],
                    "title": "",
                    "body_text": r[5],
                    "privacy_tier": r[6],
                    "_session_id": r[7],
                    "_signal_hints": _parse_signal_hints(r[8]),
                }

        # Count project profiles if table exists (backward compatible with older DBs)
        has_profiles = (
            cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_profiles'"
            ).fetchone()
            is not None
        )
        profiles_count = (
            int(cur.execute("SELECT COUNT(*) FROM project_profiles").fetchone()[0])
            if has_profiles
            else 0
        )

        # Targeted B-tree-seekable ±1 neighbor lookup on idx_raw_episode_time(episode_id, t_start ASC)
        # using unary `+deleted` and `+privacy_tier` so SQLite never regresses to idx_raw_privacy_time
        # or builds a temp B-tree, and never pulls full body_text or full $.context across huge episodes.
        _prev_win_sql = (
            "SELECT id, source, actor, t_start, substr(body_text, 1, 360), "
            "json_extract(event_json, '$.context.session_id') "
            "FROM raw_events "
            "WHERE episode_id = ? AND t_start <= ? AND +deleted = 0 AND +privacy_tier != 'local_only' "
            "ORDER BY t_start DESC LIMIT 16"
        )
        _next_win_sql = (
            "SELECT id, source, actor, t_start, substr(body_text, 1, 360), "
            "json_extract(event_json, '$.context.session_id') "
            "FROM raw_events "
            "WHERE episode_id = ? AND t_start >= ? AND +deleted = 0 AND +privacy_tier != 'local_only' "
            "ORDER BY t_start ASC LIMIT 16"
        )
        _sess_fallback_sql = (
            "SELECT id, source, actor, t_start, substr(body_text, 1, 360) "
            "FROM raw_events "
            "WHERE source = 'ai_chat' AND json_extract(event_json, '$.context.session_id') = ? "
            "AND +episode_id = ? AND +deleted = 0 AND +privacy_tier != 'local_only' "
            "ORDER BY t_end DESC LIMIT 128"
        )
        window_cache: dict[str, list[dict[str, str]]] = {}

        def _exchange_window(raw_row: dict[str, Any]) -> list[dict[str, str]]:
            ep_id = raw_row.get("episode_id")
            if not ep_id or raw_row["source"] != "ai_chat" or raw_row["privacy_tier"] == "local_only":
                return []
            row_id = str(raw_row["id"])
            cached = window_cache.get(row_id)
            if cached is not None:
                return cached

            row_ts = int(raw_row["t_start"])
            sess_id = raw_row.get("_session_id")
            key_self = (row_ts, row_id)

            prev_rows = cur.execute(_prev_win_sql, (ep_id, row_ts)).fetchall()
            next_rows = cur.execute(_next_win_sql, (ep_id, row_ts)).fetchall()

            prev_turn: tuple[Any, ...] | None = None
            for r in prev_rows:
                if sess_id and r[5] != sess_id:
                    continue
                rk = (int(r[3]), str(r[0]))
                if rk < key_self and (prev_turn is None or rk > (int(prev_turn[3]), str(prev_turn[0]))):
                    prev_turn = r

            next_turn: tuple[Any, ...] | None = None
            for r in next_rows:
                if sess_id and r[5] != sess_id:
                    continue
                rk = (int(r[3]), str(r[0]))
                if rk > key_self and (next_turn is None or rk < (int(next_turn[3]), str(next_turn[0]))):
                    next_turn = r

            # Fallback for heavily interleaved multi-session episodes using idx_raw_source_session
            if sess_id and (
                (prev_turn is None and len(prev_rows) >= 16)
                or (next_turn is None and len(next_rows) >= 16)
            ):
                for r in cur.execute(_sess_fallback_sql, (sess_id, ep_id)):
                    rk = (int(r[3]), str(r[0]))
                    if rk < key_self and (
                        prev_turn is None or rk > (int(prev_turn[3]), str(prev_turn[0]))
                    ):
                        prev_turn = r
                    if rk > key_self and (
                        next_turn is None or rk < (int(next_turn[3]), str(next_turn[0]))
                    ):
                        next_turn = r

            turns: list[dict[str, str]] = []
            if prev_turn is not None:
                turns.append(
                    {
                        "role": "prev_context",
                        "raw_id": str(prev_turn[0]),
                        "actor": str(prev_turn[2]),
                        "source": str(prev_turn[1]),
                        "quote": str(prev_turn[4] or "").replace("\n", " ").strip()[:280],
                    }
                )
            turns.append(
                {
                    "role": "cited",
                    "raw_id": row_id,
                    "actor": str(raw_row["actor"]),
                    "source": str(raw_row["source"]),
                    "quote": str(raw_row["body_text"] or "").replace("\n", " ").strip()[:280],
                }
            )
            if next_turn is not None:
                turns.append(
                    {
                        "role": "next_context",
                        "raw_id": str(next_turn[0]),
                        "actor": str(next_turn[2]),
                        "source": str(next_turn[1]),
                        "quote": str(next_turn[4] or "").replace("\n", " ").strip()[:280],
                    }
                )
            window_cache[row_id] = turns
            return turns

        items: list[ClaimCheckItem] = []

        def _audit_entry(
            *,
            item_id: str,
            item_kind: str,
            status: str,
            authority: str,
            proj: str | None,
            topic_or_title: str,
            statement: str,
            ev_ids: list[str],
        ) -> None:
            if project and proj != project:
                return
            ev_texts: list[str] = []
            ev_actors: list[str] = []
            ev_quotes: list[dict[str, Any]] = []
            cited_rows: list[dict[str, Any]] = []
            for eid in ev_ids:
                row = raw_map.get(eid)
                if not row:
                    continue
                cited_rows.append(row)
                ev_texts.append(f"{row['title']}\n{row['body_text']}")
                ev_actors.append(f"{row['actor']}({row['source']})")
                if include_quotes and row["privacy_tier"] != "local_only":
                    ev_quotes.append(
                        {
                            "raw_id": eid,
                            "actor": str(row["actor"]),
                            "source": str(row["source"]),
                            "quote": str(row["body_text"]).replace("\n", " ").strip()[:280],
                            "exchange_window": _exchange_window(row),
                        }
                    )
            combined_norm = _norm("\n".join(ev_texts))
            combined_compact = _COMPACT_RE.sub("", combined_norm)
            claim_source = statement if item_kind == "decision" else f"{topic_or_title} {statement}"
            claims = extract_verifiable_claims(claim_source)
            supported = [
                c for c in claims if _claim_supported_in_text(c, combined_norm, combined_compact)
            ]
            unsupported = [c for c in claims if c not in supported]
            rate = round(len(supported) / len(claims), 4) if claims else 1.0

            # Anti-Noise / Durability checks
            noise_flags: list[str] = []
            if _VOLATILE_SNAPSHOT_RE.search(f"{topic_or_title} {statement}"):
                noise_flags.append("volatile_status_snapshot")

            # Flag isolated elliptical ai_chat confirmations lacking their Q&A pair
            if (
                len(cited_rows) == 1
                and cited_rows[0]["source"] == "ai_chat"
                and cited_rows[0]["actor"] == "self"
                and len(str(cited_rows[0]["body_text"]).strip()) < 28
            ):
                noise_flags.append("isolated_short_reply")

            items.append(
                ClaimCheckItem(
                    item_id=item_id,
                    item_kind=item_kind,
                    status=status,
                    authority=authority,
                    project=proj,
                    topic_or_title=topic_or_title,
                    statement=statement,
                    evidence_ids=ev_ids,
                    evidence_actors=ev_actors,
                    evidence_quotes=ev_quotes,
                    extracted_claims=claims,
                    supported_claims=supported,
                    unsupported_claims=unsupported,
                    claim_support_rate=rate,
                    noise_flags=noise_flags,
                )
            )

        for d in dec_rows:
            _audit_entry(
                item_id=d[0],
                item_kind="decision",
                status=d[1],
                authority=d[2],
                proj=d[3],
                topic_or_title=d[4],
                statement=d[5],
                ev_ids=dec_ev.get(d[0], []),
            )

        for m in mem_rows:
            _audit_entry(
                item_id=m[0],
                item_kind="memory",
                status=m[1],
                authority=m[2],
                proj=m[3],
                topic_or_title=m[4],
                statement=m[5],
                ev_ids=mem_ev.get(m[0], []),
            )

        # Cross-item near-duplicate detection (Decision <-> Memory restating the same fact)
        active_dec_bigrams = [
            (it.item_id, _char_bigrams(it.statement))
            for it in items
            if it.item_kind == "decision" and it.status == "active"
        ]
        for mem in items:
            if mem.item_kind != "memory":
                continue
            mem_bg = _char_bigrams(mem.statement)
            if not mem_bg:
                continue
            for dec_id, dec_bg in active_dec_bigrams:
                if not dec_bg:
                    continue
                if (len(mem_bg & dec_bg) / len(mem_bg | dec_bg)) >= 0.42:
                    flag = f"duplicate_of:{dec_id}"
                    if flag not in mem.noise_flags:
                        mem.noise_flags.append(flag)
                    break

        cited_in_l3 = {eid for it in items for eid in it.evidence_ids}
        curated_l3_text_by_proj: dict[str, str] = defaultdict(str)
        for it in items:
            curated_l3_text_by_proj[it.project or ""] += f"\n{it.topic_or_title} {it.statement}"

        omissions: list[EpisodeOmissionItem] = []
        for ep in ep_rows:
            ep_id, ep_proj, ep_title, ep_summary, ep_overview = ep
            if project and ep_proj != project:
                continue
            total_eids = len(ep_ev_all.get(ep_id, []))
            eids = ep_ev_sampled.get(ep_id, [])
            ep_bundle_norm = _norm(
                f"{ep_title}\n{ep_summary}\n{ep_overview}\n"
                + curated_l3_text_by_proj.get(ep_proj or "", "")
            )
            ep_bundle_compact = _COMPACT_RE.sub("", ep_bundle_norm)
            human_turns = 0
            high_sig = 0
            covered = 0
            omitted_list: list[dict[str, Any]] = []
            for eid in eids:
                r = raw_map.get(eid)
                if not r or r["privacy_tier"] == "local_only":
                    continue
                if r["actor"] != "self":
                    continue
                human_turns += 1
                hints = r.get("_signal_hints") or []
                body_str = str(r["body_text"] or "")
                is_high_sig = bool(
                    set(hints) & {"user_correction", "user_decision"}
                ) or len(body_str.strip()) >= 35
                if not is_high_sig:
                    continue
                high_sig += 1
                if eid in cited_in_l3:
                    covered += 1
                    continue
                turn_claims = extract_verifiable_claims(body_str)
                if turn_claims and any(
                    _claim_supported_in_text(c, ep_bundle_norm, ep_bundle_compact)
                    for c in turn_claims
                ):
                    covered += 1
                    continue
                if max_omitted_per_episode > 0 and len(omitted_list) >= max_omitted_per_episode:
                    continue
                omitted_item: dict[str, Any] = {
                    "raw_id": eid,
                    "source": r["source"],
                    "hints": hints,
                    "char_len": len(body_str),
                }
                if include_quotes:
                    omitted_item["quote"] = body_str.replace("\n", " ")[:220]
                    omitted_item["exchange_window"] = _exchange_window(r)
                omitted_list.append(omitted_item)

            cov_rate = round(covered / high_sig, 4) if high_sig else 1.0
            omissions.append(
                EpisodeOmissionItem(
                    episode_id=ep_id,
                    project=ep_proj,
                    title=ep_title,
                    total_events=total_eids,
                    human_turns=human_turns,
                    high_signal_human_turns=high_sig,
                    covered_high_signal_turns=covered,
                    coverage_rate=cov_rate,
                    omitted_turns=omitted_list,
                )
            )
    finally:
        conn.close()

    total_claims = sum(len(it.extracted_claims) for it in items)
    total_unsupported = sum(len(it.unsupported_claims) for it in items)
    avg_support = (
        round((total_claims - total_unsupported) / total_claims, 4) if total_claims else 1.0
    )
    total_noise = sum(len(it.noise_flags) for it in items)
    clean_items = sum(1 for it in items if not it.noise_flags)
    durability_rate = round(clean_items / len(items), 4) if items else 1.0
    avg_cov = (
        round(sum(o.coverage_rate for o in omissions) / len(omissions), 4) if omissions else 1.0
    )

    return FidelityReport(
        data_dir=str(root),
        audited_at_ms=now_ms(),
        avg_claim_support_rate=avg_support,
        total_claims_checked=total_claims,
        total_unsupported_claims=total_unsupported,
        durability_hygiene_rate=durability_rate,
        total_noise_flags=total_noise,
        project_profiles_count=profiles_count,
        avg_episode_signal_coverage=avg_cov,
        items=items,
        episode_omissions=omissions,
    )


def render_fidelity_markdown(report: FidelityReport) -> str:
    lines = [
        "# Raw Memory — Compression Fidelity, Exchange Provenance & Anti-Noise Audit",
        "",
        f"- **Claim-to-Evidence Support Rate**: **`{report.avg_claim_support_rate * 100:.1f}%`** (`{report.total_claims_checked - report.total_unsupported_claims}/{report.total_claims_checked}` concrete claims verified verbatim; unsupported=`{report.total_unsupported_claims}`)",
        f"- **Anti-Noise Durability Hygiene**: **`{report.durability_hygiene_rate * 100:.1f}%`** (`{report.total_noise_flags}` noise/duplicate/isolated-reply flags; `{report.project_profiles_count}` structured Project Profiles)",
        f"- **Curated Episode High-Signal Human Turn Coverage**: **`{report.avg_episode_signal_coverage * 100:.1f}%`** across `{len(report.episode_omissions)}` episodes",
        "",
        "## 1. Decision & Memory Verification",
        "",
        "| Kind / Status | Topic / Title | Support | Unsupported Claims | Anti-Noise Flags | Cited Actors |",
        "| :--- | :--- | ---: | :--- | :--- | :--- |",
    ]
    for it in report.items:
        unsup = ", ".join(it.unsupported_claims) or "✅ none"
        nflags = ", ".join(it.noise_flags) or "✅ clean"
        actors = ", ".join(it.evidence_actors)
        lines.append(
            f"| `{it.item_kind}:{it.status}` | {it.topic_or_title} | {it.claim_support_rate * 100:.0f}% | {unsup} | {nflags} | {actors} |"
        )

    lines.extend(
        [
            "",
            "## 2. Episode High-Signal Human Turn Coverage (Omission Check)",
            "",
            "| Episode | Events | High-Signal Human Turns | Covered | Coverage | Potentially Omitted Raw IDs |",
            "| :--- | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for om in report.episode_omissions:
        om_ids = ", ".join(t["raw_id"] for t in om.omitted_turns[:5]) or "✅ none"
        lines.append(
            f"| {om.title} (`{om.episode_id}`) | {om.total_events} | {om.high_signal_human_turns} | {om.covered_high_signal_turns} | {om.coverage_rate * 100:.0f}% | {om_ids} |"
        )

    return "\n".join(lines) + "\n"
