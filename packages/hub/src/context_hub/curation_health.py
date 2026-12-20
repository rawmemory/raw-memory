"""Aggregate the evidence available for recall without exposing titles or excerpts."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

from .evidence_visibility import Withheld, citation_reason_sql
from .markdown_sync import MarkdownSync


@dataclass
class Funnel:
    by_source: Counter[str] = field(default_factory=Counter)
    recalls: Counter[str] = field(default_factory=Counter)
    withheld: Counter[int] = field(default_factory=Counter)
    protected: set[str] = field(default_factory=set)
    visible: int = 0
    recalled: int = 0
    total_recalls: int = 0


def curation_funnel(
    conn: sqlite3.Connection, kind: str, *, now: int, memory_columns: set[str]
) -> Funnel:
    """Count a parent only once and credit each contributing source at most once.

    Stream only metadata. LEFT JOIN also covers an artifact whose last link
    disappeared. Pending review and owner-private items aren't public errors.
    """
    table = {"memory": "memories", "decision": "decisions"}[kind]
    active = "parent.status='active'"
    usage = "0"
    if kind == "memory":
        active = "parent.deleted=0 AND parent.needs_review=0"
        if "decayed" in memory_columns:
            active += " AND COALESCE(parent.decayed,0)=0"
        if "expires_at" in memory_columns:
            active += f" AND (parent.expires_at IS NULL OR parent.expires_at>{int(now)})"
        if "usage_count" in memory_columns:
            usage = "COALESCE(parent.usage_count,0)"
    result = Funnel()
    result.protected.update(row[0] for row in conn.execute(
        f"SELECT id FROM {table} WHERE privacy_tier='local_only'"
    ))
    rows = conn.execute(
        f"""SELECT parent.id, {usage} AS uses, premise.source,
                   {citation_reason_sql(now, dialogue_fact_owner="parent" if kind == "memory" else None)} AS reason
            FROM {table} parent
            LEFT JOIN {kind}_evidence citation ON citation.{kind}_id=parent.id
            LEFT JOIN raw_events premise ON premise.id=citation.raw_id
            WHERE {active} AND parent.privacy_tier IN ('redacted','shareable')
            ORDER BY parent.id"""
    )

    for item_id, group in groupby(rows, key=lambda r: r["id"]):
        sources: set[str] = set()
        reason = 0
        uses = 0
        for row in group:
            reason = max(reason, row["reason"])
            uses = row["uses"]
            if row["source"]:
                sources.add(row["source"])
        if reason:
            result.withheld[reason] += 1
            if reason == Withheld.RESTRICTED:
                result.protected.add(item_id)
            continue
        result.by_source.update(sources)
        result.visible += 1
        result.recalled += int(uses > 0)
        result.total_recalls += uses
        for source in sources:
            result.recalls[source] += uses
    return result


def check_generated_index(markdown: MarkdownSync, protected: set[str]) -> tuple[int, int]:
    """Inspect managed memory views without following symlinks. Match entire identifiers."""
    paths = [Path("MEMORY.md")]
    mem_dir = markdown.managed_path(Path("memories"))
    if protected and mem_dir and mem_dir.is_dir():
        paths.extend(Path("memories") / file.name for file in mem_dir.glob("*.md"))
    lines = 0
    found: set[str] = set()
    for rel in paths:
        path = markdown.managed_path(rel)
        if not path or not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8", errors="ignore") as stream:
                for line in stream:
                    if rel.name == "MEMORY.md" and len(rel.parts) == 1:
                        lines += 1
                    if protected:
                        found.update(protected.intersection(re.findall(r"[a-zA-Z0-9_-]+", line)))
        except OSError:
            continue
    return lines, len(found)
