"""Read the active Markdown cards and their direct, currently eligible raw citations.

This compatibility view intentionally omits archived cards, historical feedback, inferred
links, and surrounding conversation turns. It never materializes an SQL copy of a card.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from context_hub import memory_layout
from context_hub.atomic_io import read_json_dict_safe
from context_hub.cloud_files import local_file_stat
from context_hub.evidence_visibility import _visible_evidence_ids
from context_hub.md_memory import MarkdownCard, MarkdownMemoryStore, _parse_markdown_document
from context_hub.md_memory_bridge import _markdown_inventory_items
from context_hub.md_profiles import profile_view
from context_hub.models import now_ms
from context_hub.store import HubStore

from . import workbench_memory_atlas as api
from .workbench_owner_memory import active

_PROFILES = {"project", "user_profile"}
_META = {"markdown_authority": True, "active_only": True, "direct_evidence_only": True}
_UNAVAILABLE = "记忆库暂不可用，请检查目录后刷新。"


def _unavailable(root: Path) -> bool:
    return (
        memory_layout.markdown_memory_unavailable(root)
        or memory_layout.markdown_withdrawal_pending(root)
        or memory_layout.memory_root_dir(root).is_symlink()
    )


def _visible(conn: sqlite3.Connection, ids: set[str]) -> set[str]:
    """A blob-backed transcript needs full-text verification. Atlas never opens blobs."""
    if not ids:
        return set()
    deferred = api._batched_fetch(
        conn,
        """SELECT id FROM raw_events WHERE id IN ({ph}) AND +source='voice'
           AND (coalesce(body_blob_sha256,'')!=''
                OR CASE WHEN json_valid(event_json)
                   THEN coalesce(json_extract(event_json,'$.content.body_blob_sha256'),'')!=''
                   ELSE 1 END)""",
        sorted(ids),
    )
    return _visible_evidence_ids(conn, ids.difference(row[0] for row in deferred))


def _cited_cards(
    ms: MarkdownMemoryStore, entries: dict[str, Any], cited: set[str], owners: dict[str, str | None],
) -> list[MarkdownCard]:
    # Evidence IDs live exclusively in the manifest. Narrow by them first, then check
    # each live file (including edits outside Workbench) without opening unrelated notes.
    cards = []
    for rel in owners.values():
        if rel is None:
            continue
        entry = entries[rel]
        if not any(ref.strip() in cited for ref in entry.get("evidence_ids", ())):
            continue
        canonical, path = ms._resolve_safe_rel(rel)
        if canonical != rel or local_file_stat(path) is None:
            continue
        card = _parse_markdown_document(path.read_text(), rel_path=rel, manifest_entry=entry)
        if card.kind not in _PROFILES:
            cards.append(card)
    return cards


def _card_owners(entries: dict[str, Any]) -> dict[str, str | None]:
    # Check the whole index even when only one citation's files were opened. A
    # duplicate ID has no unique owner. A hand-edited ID cannot claim another path.
    owners: dict[str, str | None] = {}
    for rel, entry in entries.items():
        if not isinstance(entry, dict):
            raise HTTPException(409, _UNAVAILABLE)
        # Dropping a malformed source would treat a restricted card as uncited.
        refs = entry.get("evidence_ids", [])
        if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref.strip() for ref in refs):
            raise HTTPException(409, _UNAVAILABLE)
        mid = entry.get("id")
        if (
            not isinstance(mid, str) or not mid.strip()
            or rel.partition("/")[0] not in memory_layout.ACTIVE_DIRS
            or entry.get("status", "active") != "active" or entry.get("superseded_by")
            or entry.get("privacy_tier", "shareable") not in ("shareable", "redacted")
        ):
            continue
        mid = mid.strip()
        owners[mid] = rel if mid not in owners else None
    return owners


@contextmanager
def _cards(
    root: Path, conn: sqlite3.Connection, *, cited: set[str] | None = None,
) -> Iterator[tuple[list[MarkdownCard], dict[str, Any]]]:
    if _unavailable(root) or not memory_layout.is_markdown_memory_active(root):
        raise HTTPException(409, _UNAVAILABLE)
    try:
        ms = MarkdownMemoryStore(memory_layout.memory_root_dir(root))
        # Do not trigger automatic backup or initialize a missing directory on a GET.
        manifest, corrupt = read_json_dict_safe(ms.manifest_path, backup_invalid=False)
        if corrupt:
            raise HTTPException(409, _UNAVAILABLE)
        entries = (manifest or {}).get("entries", {})
        tombstones = (manifest or {}).get("deleted_ids", [])
        if not isinstance(entries, dict) or not isinstance(tombstones, list) or not all(
            isinstance(key, str) and key.strip() for key in tombstones
        ):
            raise HTTPException(409, _UNAVAILABLE)
        deleted = {key.strip() for key in tombstones}
        owners = _card_owners(entries)
        cards = ms.list_cards() if cited is None else _cited_cards(ms, entries, cited, owners)
        cards = [
            c for c in cards
            if owners.get(c.id) == c.rel_path or (c.rel_path not in entries and c.id not in owners)
        ]
        counts = Counter(c.id for c in cards)
        candidates = [
            c for c in cards
            if c.status == "active" and c.available() and not c.superseded_by
            and c.id not in deleted and counts[c.id] == 1
        ]
        allowed = _visible(conn, {eid for c in candidates for eid in c.evidence_ids})
        yield [c for c in candidates if allowed.issuperset(c.evidence_ids)], entries
        # An overlapping archive, deletion, or migration invalidates the entire response.
        if _unavailable(root) or not memory_layout.is_markdown_memory_active(root):
            raise HTTPException(409, _UNAVAILABLE)
        if read_json_dict_safe(ms.manifest_path, backup_invalid=False) != (manifest, False):
            raise HTTPException(409, _UNAVAILABLE)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(409, _UNAVAILABLE) from exc


def counts_owner(store: HubStore | None, conn: sqlite3.Connection) -> Path | None:
    """Only None permits legacy SQL counts, both before the query and before delivery."""
    if store is not None:
        return store.data_dir if active(store) else None
    # Older callers pass a bare SQLite connection. Do not let that bypass cutover.
    path = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    if not path:
        return None
    root = Path(path).parent
    return root if _unavailable(root) or memory_layout.is_markdown_memory_active(root) else None


def markdown_counts(root: Path, conn: sqlite3.Connection, ids: list[str]) -> dict[str, dict[str, int]]:
    wanted = set(ids)
    result: dict[str, dict[str, int]] = {}
    with _cards(root, conn, cited=wanted) as (cards, _):
        for card in cards:
            key = "derived_decision_count" if card.kind == "decision" else "derived_memory_count"
            for rid in wanted.intersection(card.evidence_ids):
                counts = result.setdefault(
                    rid, {"derived_count": 0, "derived_memory_count": 0, "derived_decision_count": 0},
                )
                counts[key] += 1
                counts["derived_count"] += 1
    return result


def _raw_rows(conn: sqlite3.Connection, ids: set[str]) -> dict[str, sqlite3.Row]:
    rows = api._batched_fetch(
        conn,
        f"""SELECT r.id, r.id AS raw_id, r.source, r.connector, r.kind, r.actor, r.project,
                   r.privacy_tier, r.t_start, r.t_end, r.title, substr(r.body_text, 1, 480) AS snippet,
                   r.body_char_len, coalesce(r.body_blob_sha256, '')!='' AS has_blob,
                   json_extract(r.event_json, '$.context.role') AS turn_role,
                   {api._VOICE_VERIFY_COLS_SQL}
            FROM raw_events AS r WHERE r.id IN ({{ph}}) AND r.deleted=0""",
        sorted(ids),
    )
    return {row["id"]: row for row in rows}


@contextmanager
def markdown_view(
    store: HubStore, privacy: str, redact: bool, t0: float, *, project: str | None = None,
    kind: str | None = None, source: str | None = None, q: str = "", raw_target: str | None = None,
) -> Iterator[MarkdownAtlas]:
    cited = {raw_target} if raw_target else None
    with store._tx(False) as conn, _cards(store.data_dir, conn, cited=cited) as (cards, entries):
        if privacy == "local_only":
            cards = []
        view = MarkdownAtlas(privacy, redact, t0)
        scoped = []
        for card in cards:
            if card.kind in _PROFILES:
                view.profile(card, project)
                continue
            if project and (card.project or "global") != ("global" if project == "__global__" else project):
                continue
            category = "decision" if card.kind == "decision" else "memory"
            if kind and kind not in {"all", card.kind, category}:
                continue
            scoped.append(card)
        refs = {rid for c in scoped for rid in c.evidence_ids}
        if raw_target and privacy != "local_only":
            refs.update(_visible(conn, {raw_target}))
        view.rows = _raw_rows(conn, refs)
        view.populate(_markdown_inventory_items(scoped, entries), source, q)
        yield view
        if not active(store):
            raise HTTPException(409, _UNAVAILABLE)


class MarkdownAtlas:
    def __init__(self, privacy: str, redact: bool, t0: float) -> None:
        self.privacy = privacy
        self.redact = redact
        self.t0 = t0
        self.user: dict[str, Any] | None = None
        self.projects: dict[str, dict[str, Any]] = {}
        self.rows: dict[str, sqlite3.Row] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.owners: dict[str, set[str]] = defaultdict(set)

    def profile(self, card: MarkdownCard, project: str | None) -> None:
        scoped = card.for_project(project) if project else card
        if not scoped:
            return
        if self.redact:
            # Project metadata, nested pointers and focus text are free-form owner input.
            return
        data = {**profile_view(scoped), "redacted": False}
        if card.kind == "user_profile":
            self.user = data
        elif card.project:
            self.projects[card.project] = data

    def populate(self, items: list[dict[str, Any]], source: str | None, q: str) -> None:
        terms = q.strip().casefold().split()
        now = now_ms()
        for data in sorted(items, key=lambda x: (-x["updated_at"], x["id"])):
            if not set(data["evidence_ids"]).issubset(self.rows):
                continue
            refs = [self.rows[rid] for rid in dict.fromkeys(data["evidence_ids"])]
            if source and not any(row["source"] == source for row in refs):
                continue
            args = dict(
                now=now, ev_rows=refs, episode_ids=[], shared_evidence_count=0, shared_artifact_count=0,
                feedback=None, redact_preview=self.redact, search_text=bool(terms),
            )
            # Reuse the public serializers and search only their post-redaction output.
            if data["kind"] == "decision":
                data["confidence"] = 0.0
                item, haystack = api._serialize_decision_item(data, set(data), supersedes=[], **args)
            else:
                data.update(tags_json=json.dumps(data["tags"]), deleted=False)
                item, haystack = api._serialize_memory_item(data, set(data), **args)
            if not item["active"] or not all(t in haystack for t in terms):
                continue
            # No SQL usage or sleep state exists for a Markdown card.
            item.update(is_dormant=False, days_unused=None)
            self.items[item["id"]] = item
            for rid in item["evidence_ids"]:
                self.owners[rid].add(item["id"])
        for item in self.items.values():
            refs = item["evidence_ids"]
            item["shared_evidence_count"] = sum(len(self.owners[rid]) > 1 for rid in refs)
            item["shared_artifact_count"] = len(self.siblings(item))
        for key, profile in self.projects.items():
            parent = profile["parent_project"]
            if parent in self.projects and parent != key:
                self.projects[parent]["children"].append(key)
            else:
                profile["parent_project"] = None

    def siblings(self, item: dict[str, Any]) -> set[str]:
        return {mid for rid in item["evidence_ids"] for mid in self.owners[rid] if mid != item["id"]}

    def elapsed(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000.0, 2)

    def event(self, rid: str) -> dict[str, Any]:
        row = self.rows[rid]
        title, changed = api._maybe_redact(str(row["title"] or ""), redact_preview=self.redact)
        body, masked = api._maybe_redact(str(row["snippet"] or ""), redact_preview=self.redact)
        result = {
            "id": rid, "raw_id": rid, "artifact_type": "raw", "source_label": api._label_for_source(row["source"]),
            "title": title, "snippet": body.replace("\n", " ")[:180], "body_preview": body,
            "redacted": masked or changed, "truncated": bool(row["has_blob"] or (row["body_char_len"] or 0) > 480),
            "episode_id": None, "exchange_window": [], "shared_artifact_count": max(0, len(self.owners[rid]) - 1),
            **{k: row[k] for k in (
                "source", "connector", "kind", "actor", "project", "privacy_tier", "turn_role",
                "t_start", "t_end", "body_char_len", "has_blob",
            )},
        }
        if tv := api._classify_row_transcript(row):
            result.update(transcript_status=tv["status"], transcript_status_label=tv["label"], asr_engine=tv["asr_engine"])
        return result

    def atlas(self, limit: int, offset: int) -> dict[str, Any]:
        items = list(self.items.values())
        page = items[offset:offset + limit]
        memories = [i for i in page if i["artifact_type"] == "memory"]
        decisions = [i for i in page if i["artifact_type"] == "decision"]
        refs = {rid for i in page for rid in i["evidence_ids"]}
        more = offset + len(page) < len(items)
        sources = Counter(src for item in items for src in item["evidence_sources"])
        return {
            **_META, "user_profile": self.user, "project_profiles": self.projects,
            "memories": memories, "decisions": decisions, "episodes_index": {},
            "evidence_index": {rid: self.event(rid) for rid in sorted(refs)},
            "pagination": {
                "total": len(items), "limit": limit, "offset": offset, "returned": len(page), "has_more": more,
            },
            "facets": {
                "by_project": Counter(i["project"] or "global" for i in items),
                "by_kind": Counter(i["kind"] for i in items), "by_source": sources,
                "by_privacy": Counter(i["privacy_tier"] for i in items),
            },
            "summary": {
                "total_memories": len(memories), "total_decisions": len(decisions), "total_artifacts": len(page),
                "total_matched": len(items), "truncated": more or (offset > 0 and bool(items)),
                "active_memories": len(memories), "active_decisions": len(decisions),
                "inactive_memories": 0, "inactive_decisions": 0, "dormant_memories": 0,
                "dormant_decisions": 0, "dormant_artifacts": 0,
                "shared_evidence_artifacts": sum(bool(i["shared_evidence_count"]) for i in page),
                "unique_evidence_count": len(refs), "unique_episode_count": 0,
                "project_profiles_count": len(self.projects), "has_user_profile": self.user is not None,
                "privacy": self.privacy, "redact_preview": self.redact, "include_inactive": False,
                "query_ms": self.elapsed(),
            },
            "kind_meta": api._MEM_KIND_META,
            "source_labels": {**api._SOURCE_LABELS, **{s: api._label_for_source(s) for s in sources}},
        }

    def graph(self, mode: str, focus: str | None, budget: int) -> dict[str, Any]:
        if focus and focus not in self.items and focus not in self.owners:
            if mode == "ego":
                raise HTTPException(404, "Focus target not found")
            focus = None
        selected = self.items.keys()
        if mode == "ego" and focus:
            selected = ({focus} | self.siblings(self.items[focus])) if focus in self.items else self.owners[focus]
        nodes: dict[str, dict[str, Any]] = {}
        edges = []

        def put_raw(rid: str) -> None:
            if rid not in nodes and len(nodes) < budget:
                nodes[rid] = api._graph_node_raw(
                    self.rows[rid], public_ep_id=None, column=1, redact_preview=self.redact, is_focus=rid == focus,
                )

        if focus and focus in self.owners:
            put_raw(focus)
        order = [mid for mid in self.items if mid in selected]
        order.sort(key=lambda mid: (mid != focus, mid not in self.owners.get(focus or "", set())))
        for mid in order:
            if len(nodes) >= budget:
                break
            item = self.items[mid]
            make_node = api._graph_node_decision if item["kind"] == "decision" else api._graph_node_memory
            nodes[mid] = make_node(item, column=2, is_focus=mid == focus)
            for rid in item["evidence_ids"]:
                put_raw(rid)
                if rid in nodes:
                    edges.append({
                        "id": f"grounded_by:{rid}:{mid}", "src": rid, "dst": mid,
                        "edge_kind": "grounded_by", "weight": 1, "label": "",
                    })
        refs = {rid for mid in selected for rid in self.items[mid]["evidence_ids"]}
        return {
            **_META, **api._finalize_graph_response(
                mode=mode, focus_id=focus, truncated=len(selected) + len(refs) > len(nodes),
                nodes_by_id=nodes, raw_edges=edges, t0=self.t0,
            ),
        }

    def brief(self, mid: str) -> dict[str, Any]:
        item = self.items[mid]
        return {
            **{k: item[k] for k in (
                "id", "artifact_type", "kind", "kind_label", "title", "project", "privacy_tier", "status", "updated_at",
            )},
            "snippet": item["body"].replace("\n", " ")[:200],
        }

    def provenance(self, kind: str, target: str, limit: int) -> dict[str, Any]:
        base = {
            **_META, "target_kind": kind, "target_id": target, "context_window": 0,
            "privacy": self.privacy, "redact_preview": self.redact, "supersession_chain": [],
        }
        if kind == "raw":
            if target not in self.rows:
                raise HTTPException(404, "Raw event not found")
            derived = [self.brief(mid) for mid in self.items if mid in self.owners[target]]
            return {
                **base, "target": self.event(target), "episode": None, "exchange_window": [], "l1_links": [],
                "derived_memories": [i for i in derived if i["artifact_type"] == "memory"],
                "derived_decisions": [i for i in derived if i["artifact_type"] == "decision"],
                "derived_count": len(derived), "evidence_groups": [], "shared_artifacts": [], "query_ms": self.elapsed(),
            }
        item = self.items.get(target)
        if not item or item["artifact_type"] != kind:
            raise HTTPException(404, "Memory or decision not found")
        refs = item["evidence_ids"]
        events = [self.event(rid) for rid in refs[:limit]]
        groups = []
        if events:
            groups.append({
                "episode_id": None, "title": "直接引用的原文", "summary": "", "project": item["project"],
                "primary_source": events[0]["source"], "primary_source_label": events[0]["source_label"],
                "status": "orphan", "status_label": "原文", "privacy_tier": item["privacy_tier"],
                "t_start": min(e["t_start"] for e in events), "t_end": max(e["t_end"] for e in events),
                "evidence_count": len(events), "events": events,
            })
        shared = [
            {
                **self.brief(mid), "match_type": "shared_raw", "shared_episode_ids": [],
                "shared_raw_ids": sorted(set(refs).intersection(self.items[mid]["evidence_ids"])),
            }
            for mid in sorted(self.siblings(item))
        ]
        return {
            **base, "target": item, "evidence_total": len(refs), "evidence_returned": len(events),
            "evidence_truncated": len(refs) > limit, "evidence_groups": groups,
            "shared_artifacts": shared, "query_ms": self.elapsed(),
        }
