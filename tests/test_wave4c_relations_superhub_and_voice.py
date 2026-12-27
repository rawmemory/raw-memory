"""Wave 4C-2 regression, perf & voice cross-channel relation suite (`#797` / `#800` P1-1).

100% synthetic data only (zero PII, zero static secret literals, zero live DB writes).
Covers:
  - P1-1a: Cardinality-aware bounded super-hub hydration in `query_cross_channel_relations()`
           across `person="self"`, non-self super-person, super-session, super-anchor,
           super-work-item, and super-episode (`ep_...`) without false-empty compound
           intersections or `executed_by` super-hub edge hydration.
  - P1-1b: Deterministic, privacy-respecting `voice` cross-channel `relation_edges`
           (`belongs_to_project`, `in_session`, `during_meeting`, `participated_in`,
           `updates_work_item`, `mentions_doc`, `co_occurred_with`) honoring Wave 3N
           (zero fake `execution` edges, bare voice == `[]`), Wave 3T (tech-acronym &
           generic-actor stop-lists), and strict `rm_voice_allowed >= 1` / `local_only` /
           `ambient_media` / downgrade-restore-delete cascades.
  - Startup Lock Guard: Zero changes to `RELATIONS_SCHEMA_SQL` (`is_schema_current()` stays True).
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import mcp_server, relations
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _ingest(
    store: HubStore,
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    t_start: int | None = None,
    t_end: int | None = None,
    actor: str | None = "self",
    project: str | None = "cobalt-engine",
    title: str = "Synthetic Event",
    text: str = "Synthetic body content.",
    context: dict[str, Any] | None = None,
    anchors: list[str] | None = None,
    links: list[dict[str, Any]] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    curation_tier: str | None = None,
) -> dict[str, Any]:
    ts = t_start if t_start is not None else now_ms() - 10_000
    payload = RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=t_end if t_end is not None else ts + 5_000,
        actor=actor,
        device_id="test-mac",
        project=project,
        valid_until=valid_until,
        content={"title": title, "text": text},
        context=context or {},
        anchors=anchors or [],
        links=links or [],
        provenance=Provenance(connector=f"test/{source}", source_id=f"src:{ev_id}"),
        privacy=Privacy(tier=tier),  # type: ignore[arg-type]
    )
    res = store.ingest_event(payload, write_l0=False, sync_md=False)
    if curation_tier is not None:
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET curation_tier=? WHERE id=?", (curation_tier, ev_id))
    return res


def _explain(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[str]:
    return [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def _bulk_seed_superhub_rows(
    hub: HubStore,
    *,
    count: int,
    base_ts: int,
    prefix: str,
    source: str,
    kind: str,
    project: str,
    person_key: str,
    session_key: str | None = None,
    anchor_key: str | None = None,
    episode_id: str | None = None,
    add_executed_by: bool = False,
) -> list[str]:
    """Fast bulk-insert synthetic rows + derived relation rows to exercise super-hub thresholds."""
    ids: list[str] = []
    raw_rows: list[tuple[Any, ...]] = []
    rel_ent_rows: list[tuple[Any, ...]] = []
    rel_edge_rows: list[tuple[Any, ...]] = []
    anc_rows: list[tuple[str, str]] = []
    ep_ev_rows: list[tuple[str, str]] = []
    now = now_ms()
    for i in range(count):
        ev_id = f"{prefix}_{i:05d}"
        ids.append(ev_id)
        ts = base_ts + i * 1_000
        ev_json = json.dumps(
            {
                "id": ev_id,
                "source": source,
                "kind": kind,
                "t_start": ts,
                "t_end": ts + 500,
                "actor": "self" if person_key == "person:self" else "partner",
                "project": project,
                "content": {"title": f"{prefix} #{i}", "text": f"Synthetic bulk item {i}."},
                "context": {"session_id": session_key} if session_key else {},
            }
        )
        raw_rows.append(
            (
                ev_id,
                source,
                kind,
                ts,
                ts + 500,
                ts,
                "self" if person_key == "person:self" else "partner",
                "test-mac",
                project,
                episode_id,
                f"{prefix} #{i}",
                f"Synthetic bulk item {i}.",
                "shareable",
                f"test/{source}",
                f"src:{ev_id}",
                "",
                ev_json,
                now,
                now,
                0,
                1,
            )
        )
        rel_ent_rows.append((ev_id, "person", person_key, "actor", 1.0, "resolved", "{}"))
        rel_ent_rows.append((ev_id, "project", f"project:{project}", "primary", 1.0, "resolved", "{}"))
        if session_key:
            rel_ent_rows.append((ev_id, "session", session_key, "executor", 1.0, "resolved", "{}"))
        if add_executed_by:
            rel_edge_rows.append(
                (
                    f"rel_eb_{ev_id}",
                    "execution",
                    "raw",
                    ev_id,
                    "executed_by",
                    "person",
                    person_key,
                    ev_id,
                    project,
                    ts,
                    0.95,
                    '{"role":"actor"}',
                )
            )
            rel_edge_rows.append(
                (
                    f"rel_ap_{ev_id}",
                    "person",
                    "person",
                    person_key,
                    "active_in_project",
                    "project",
                    f"project:{project}",
                    ev_id,
                    project,
                    ts,
                    1.0,
                    '{"role":"actor"}',
                )
            )
        if anchor_key:
            anc_rows.append((ev_id, anchor_key))
        if episode_id:
            ep_ev_rows.append((episode_id, ev_id))

    with hub._tx(True) as conn:
        if episode_id:
            conn.execute(
                """INSERT OR IGNORE INTO episodes
                   (id, title, summary, project, primary_source, t_start, t_end,
                    status, privacy_tier, created_at, updated_at)
                   VALUES (?, 'Super Episode', 'Bulk episode', ?, ?, ?, ?, 'active', 'shareable', ?, ?)""",
                (episode_id, project, source, base_ts, base_ts + count * 1_000, now, now),
            )
        conn.executemany(
            """INSERT INTO raw_events
               (id, source, kind, t_start, t_end, t_observed, actor, device_id, project, episode_id,
                title, body_text, privacy_tier, connector, source_id, locator, event_json,
                created_at, updated_at, deleted, revision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            raw_rows,
        )
        conn.executemany(
            """INSERT OR REPLACE INTO relation_entities
               (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            rel_ent_rows,
        )
        if rel_edge_rows:
            conn.executemany(
                """INSERT OR REPLACE INTO relation_edges
                   (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                    evidence_raw_id, project, t_event, confidence, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rel_edge_rows,
            )
        if anc_rows:
            conn.executemany("INSERT OR IGNORE INTO event_anchors(event_id, anchor) VALUES (?, ?)", anc_rows)
        if ep_ev_rows:
            conn.executemany("INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)", ep_ev_rows)
    return ids


# ===========================================================================
# 1. [P1-1a] Bounded Super-Hub Hydration & Compound Filter Exactness
# ===========================================================================


def test_p1_1a_superhub_hydration_is_bounded_fast_and_preserves_diversity_and_compound_exactness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_superhub"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        # 1. Seed a historical rare project + work item (older than 1,700 newer self events!)
        _ingest(
            hub,
            "ev_rare_hist_1",
            source="dev.github",
            kind="issue",
            t_start=now - 86_400_000 * 30,
            actor="self",
            project="rare-archive-proj",
            title="COB-777 Historical issue",
            text="Implements COB-777 cleanly.",
            context={"work_item_key": "COB-777", "work_item_stage": "in_progress"},
        )
        _ingest(
            hub,
            "ev_rare_hist_2",
            source="notes.obsidian",
            kind="note",
            t_start=now - 86_400_000 * 29,
            actor="self",
            project="rare-archive-proj",
            title="COB-777 Design note",
            text="Follow-up note on COB-777.",
            context={"work_item_key": "COB-777", "supersedes": "ev_rare_hist_1"},
        )

        # 2. Seed 1,650 `person:self` super-hub events with `executed_by` + `active_in_project` edges,
        #    a 1,650-row super-session, super-anchor, and super-episode!
        base_ts = now - 5_000_000
        _bulk_seed_superhub_rows(
            hub,
            count=1_650,
            base_ts=base_ts,
            prefix="ev_sh_br",
            source="browser",
            kind="page_visit",
            project="cobalt-engine",
            person_key="person:self",
            session_key="session:codex:super-sess-1",
            anchor_key="repo:acme/super-repo",
            episode_id="ep_super_hub_01",
            add_executed_by=True,
        )
        # Seed 8 slightly older non-browser self events (ai_chat, dev.github, notes.obsidian, calendar.local)
        # just below a 60-event browser flood so multi-source diversity is exercised!
        flood_start = base_ts + 1_650 * 1_000 + 10_000
        for idx, (src, kind) in enumerate(
            [
                ("ai_chat", "chat_turn"),
                ("dev.github", "pull_request"),
                ("notes.obsidian", "note"),
                ("calendar.local", "calendar_event"),
            ]
        ):
            _ingest(
                hub,
                f"ev_div_{idx}",
                source=src,
                kind=kind,
                t_start=flood_start + idx * 1_000,
                actor="self",
                project="cobalt-engine",
                title=f"Diverse {src} event",
                text=f"Multi-channel self event from {src}.",
            )
        # Flood 60 newest browser events on top of the 4 diverse events
        _bulk_seed_superhub_rows(
            hub,
            count=60,
            base_ts=flood_start + 10_000,
            prefix="ev_flood_br",
            source="browser",
            kind="page_visit",
            project="cobalt-engine",
            person_key="person:self",
            add_executed_by=True,
        )

        # Spy on `_fetch_visible_raw_map` to prove bounded hydration (NEVER sends 1,700+ IDs!)
        hydration_sizes: list[int] = []
        orig_fetch = relations._fetch_visible_raw_map

        def _spy_fetch(conn: sqlite3.Connection, raw_ids: set[str], **kwargs: Any) -> dict[str, sqlite3.Row]:
            hydration_sizes.append(len(raw_ids))
            return orig_fetch(conn, raw_ids, **kwargs)

        monkeypatch.setattr(relations, "_fetch_visible_raw_map", _spy_fetch)

        # A. `person="self", limit=50` MUST hydrate <= 50 rows AND preserve multi-source diversity!
        hydration_sizes.clear()
        t0 = time.perf_counter()
        res_self = hub.query_relations(person="self", limit=50, agent=True)
        elapsed_self_ms = (time.perf_counter() - t0) * 1000.0
        assert res_self["status"] == "ok"
        assert len(res_self["timeline"]) == 50
        assert max(hydration_sizes or [0]) <= 50, f"Unbounded hydration detected: {hydration_sizes}"
        assert elapsed_self_ms < 500.0
        self_sources = {it["source"] for it in res_self["timeline"]}
        assert len(self_sources) >= 3, f"Expected multi-source diversity during flood, got {self_sources}"
        assert "browser" in self_sources
        assert any(s in self_sources for s in ("ai_chat", "dev.github", "notes.obsidian", "calendar.local"))

        # B. When top-limit ALREADY contains multiple sources, exact newest top-N ranking is preserved!
        top_newest_ts = flood_start + 10_000 + 80_000
        _ingest(
            hub,
            "ev_top_exact_gh",
            source="dev.github",
            kind="commit",
            t_start=top_newest_ts,
            actor="self",
            project="cobalt-engine",
            title="Newest exact commit",
            text="Top commit.",
        )
        _ingest(
            hub,
            "ev_top_exact_chat",
            source="ai_chat",
            kind="chat_turn",
            t_start=top_newest_ts + 1_000,
            actor="self",
            project="cobalt-engine",
            title="Newest exact chat",
            text="Top chat.",
        )
        hydration_sizes.clear()
        res_exact = hub.query_relations(person="self", limit=10, agent=True)
        assert max(hydration_sizes or [0]) <= 10
        assert len(res_exact["timeline"]) == 10
        # Timeline is chronological ascending; last 2 MUST be the exact 2 newest events!
        assert [it["id"] for it in res_exact["timeline"][-2:]] == ["ev_top_exact_gh", "ev_top_exact_chat"]

        # C. Compound filters: `person="self"` + rare historical `project` or `work_item` MUST NEVER miss!
        hydration_sizes.clear()
        res_proj_self = hub.query_relations(project="rare-archive-proj", person="self", limit=20, agent=True)
        assert {it["id"] for it in res_proj_self["timeline"]} == {"ev_rare_hist_1", "ev_rare_hist_2"}
        assert max(hydration_sizes or [0]) <= 20

        hydration_sizes.clear()
        res_wk_self = hub.query_relations(work_item="COB-777", person="self", limit=20, agent=True)
        tl_wk = {it["id"]: it for it in res_wk_self["timeline"]}
        assert set(tl_wk.keys()) == {"ev_rare_hist_1", "ev_rare_hist_2"}
        # Temporal supersession & causal provenance STILL intact after cand_edges UNION rewrite!
        assert tl_wk["ev_rare_hist_1"]["superseded_by"] == "ev_rare_hist_2"
        assert res_wk_self["causal_provenance"]["edges"]
        assert max(hydration_sizes or [0]) <= 20

        # D. Super-session, super-anchor, and super-episode MUST ALL stay strictly bounded!
        for label, kw in (
            ("super-session", dict(session="session:codex:super-sess-1", limit=25, agent=True)),
            ("super-anchor", dict(anchor="repo:acme/super-repo", limit=25, agent=True)),
            ("super-episode", dict(item_id="ep_super_hub_01", limit=25, agent=True)),
        ):
            hydration_sizes.clear()
            res_hub = hub.query_relations(**kw)
            assert len(res_hub["timeline"]) == 25, label
            assert max(hydration_sizes or [0]) <= 25, f"{label} over-hydrated: {hydration_sizes}"

        # E. Verify SQLite query plans use covering/time indexes (zero TEMP B-TREE / zero idx_raw_privacy_time)
        with hub.read_snapshot() as conn:
            vis_sql = relations._visible_raw_sql("r", now, agent=True, has_blob_col=True)

            plan_self = _explain(
                conn,
                f"""SELECT r.id, r.t_start, r.source FROM raw_events r
                    WHERE {vis_sql}
                      AND EXISTS (SELECT 1 FROM relation_entities re
                                  WHERE re.entity_type = 'person' AND re.entity_key = 'person:self'
                                    AND re.event_id = r.id)
                    ORDER BY r.t_start DESC LIMIT 250""",
            )
            assert any("idx_raw_active_time_source" in line for line in plan_self), plan_self
            assert any("idx_rel_entities_lookup" in line for line in plan_self), plan_self
            assert not any("idx_raw_privacy_time" in line for line in plan_self), plan_self
            assert not any("TEMP B-TREE" in line for line in plan_self), plan_self

            plan_super_sess = _explain(
                conn,
                f"""SELECT re.event_id, r.t_start, r.source
                    FROM relation_entities re
                    CROSS JOIN raw_events r ON r.id = re.event_id
                    WHERE re.entity_type = 'session' AND re.entity_key = ? AND {vis_sql}
                    ORDER BY re.event_id DESC LIMIT 400""",
                ("session:codex:super-sess-1",),
            )
            assert any("idx_rel_entities_lookup" in line for line in plan_super_sess), plan_super_sess
            assert not any("TEMP B-TREE" in line for line in plan_super_sess), plan_super_sess

            plan_super_ep = _explain(
                conn,
                f"""SELECT ee.raw_id
                    FROM episode_events ee
                    CROSS JOIN raw_events r ON r.id = ee.raw_id
                    WHERE ee.episode_id = ? AND {vis_sql}
                    ORDER BY ee.raw_id DESC LIMIT 400""",
                ("ep_super_hub_01",),
            )
            assert any("sqlite_autoindex_episode_events_1" in line for line in plan_super_ep), plan_super_ep
            assert not any("TEMP B-TREE" in line for line in plan_super_ep), plan_super_ep

        # F. Zero startup migration lock regression: read-only reopen satisfies `is_schema_current()`!
        with closing(HubStore(hub_dir, read_only=True)) as ro:
            assert ro.is_schema_current() is True


# ===========================================================================
# 2. [P1-1b] Deterministic `voice` Cross-Channel Relation Edges & Privacy
# ===========================================================================


def test_p1_1b_voice_emits_deterministic_cross_channel_edges_honoring_stoplists_and_wave3n(
    tmp_path: Path,
) -> None:
    with closing(HubStore(tmp_path / "hub_voice_edges")) as hub:
        hub.entity_registry.upsert_person(
            "person:alice-chen",
            display_name="Alice Chen",
            emails=["alice@example.com"],
            confirmed=True,
        )
        t0 = now_ms() - 120_000

        # 1. Rich voice event with project, recording_group_id, meeting_id, named speaker,
        #    genuine tracker keys + PR ref, tech-acronym noise, generic speaker noise, and non-generic doc
        ev_rich = {
            "id": "ev_v_rich_4c",
            "source": "voice",
            "kind": "transcript_segment",
            "t_start": t0,
            "t_end": t0 + 15_000,
            "actor": "unknown",
            "project": "cobalt-engine",
            "content": {
                "title": "Architecture voice review REC-319",
                "text": (
                    "Alice Chen reviewed REC-319 and acme/cobalt-engine#108. "
                    "Ignore tech terms SHA-256, UTF-8, GPT-4, AES-256, P0-1, V2-01, HTTP-2, Q1-2026."
                ),
            },
            "context": {
                "recording_group_id": "grp-arch-4c",
                "session_id": "sess-raw-4c",
                "meeting_id": "mtg-arch-4c",
                "speaker": "Alice Chen",
                "speakers": ["speaker_0", "unknown", "self", "subagent", "worker", "说话人1"],
                "doc_path": "docs/Token-Refresh-Spec.md",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
        }
        ent_rows, edge_rows = relations.extract_event_relations(ev_rich, hub.entity_registry)
        ent_keys = {(r[1], r[2]) for r in ent_rows}
        edge_sigs = {(r[1], r[2], r[3], r[4], r[5], r[6]) for r in edge_rows}

        # Zero fake `execution` or `temporal` edges!
        assert not any(r[1] == "execution" for r in edge_rows), edge_rows
        assert not any(r[1] == "temporal" for r in edge_rows), edge_rows

        # Expected deterministic cross-channel edges
        assert ("project", "raw", "ev_v_rich_4c", "belongs_to_project", "project", "project:cobalt-engine") in edge_sigs
        assert ("project", "session", "session:voice:grp-arch-4c", "belongs_to_project", "project", "project:cobalt-engine") in edge_sigs
        assert ("project", "raw", "ev_v_rich_4c", "in_session", "session", "session:voice:grp-arch-4c") in edge_sigs
        assert ("project", "raw", "ev_v_rich_4c", "during_meeting", "meeting", "meeting:mtg-arch-4c") in edge_sigs
        assert ("project", "session", "session:voice:grp-arch-4c", "during_meeting", "meeting", "meeting:mtg-arch-4c") in edge_sigs
        assert ("project", "meeting", "meeting:mtg-arch-4c", "belongs_to_project", "project", "project:cobalt-engine") in edge_sigs
        assert ("person", "person", "person:alice-chen", "participated_in", "session", "session:voice:grp-arch-4c") in edge_sigs
        assert ("person", "person", "person:alice-chen", "participated_in", "meeting", "meeting:mtg-arch-4c") in edge_sigs
        assert ("person", "person", "person:alice-chen", "active_in_project", "project", "project:cobalt-engine") in edge_sigs
        assert ("work_item", "raw", "ev_v_rich_4c", "updates_work_item", "work_item", "work_item:REC-319") in edge_sigs
        assert ("work_item", "raw", "ev_v_rich_4c", "updates_work_item", "work_item", "work_item:pr:acme/cobalt-engine#108") in edge_sigs
        assert ("project", "raw", "ev_v_rich_4c", "mentions_doc", "doc", "doc:docs/token-refresh-spec.md") in edge_sigs

        # Wave 3T stop-list enforcement: ZERO tech-acronym work_items & ZERO generic speakers!
        wk_entities = {ek for et, ek in ent_keys if et == "work_item"}
        assert wk_entities == {"work_item:REC-319", "work_item:pr:acme/cobalt-engine#108"}
        person_entities = {ek for et, ek in ent_keys if et == "person"}
        assert person_entities == {"person:alice-chen"}

        # 2. Bare voice event (project=None, generic doc README.md, generic speakers) -> Wave 3N invariant: 0 edges!
        ev_bare = {
            "id": "ev_v_bare_4c",
            "source": "voice",
            "kind": "transcript_segment",
            "t_start": t0 + 20_000,
            "actor": "self",
            "project": None,
            "content": {"title": "Quick memo", "text": "Discussed SHA-256 and UTF-8 checksums."},
            "context": {
                "session_id": "sess-bare-4c",
                "speaker": "speaker_0",
                "speakers": ["unknown", "self", "subagent"],
                "doc_path": "README.md",
            },
        }
        bare_ents, bare_edges = relations.extract_event_relations(ev_bare, hub.entity_registry)
        assert [(r[1], r[2], r[3]) for r in bare_ents] == [("session", "session:voice:sess-bare-4c", "recording")]
        assert bare_edges == []


def test_p1_1b_voice_db_cross_channel_links_find_related_and_privacy_cascades(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path / "hub_voice_xchan")) as hub:
        t0 = now_ms() - 600_000

        # Seed contemporaneous cross-channel neighbors around t0:
        # 1. Overlapping calendar meeting
        _ingest(
            hub,
            "ev_cal_sync",
            source="calendar.local",
            kind="calendar_event",
            t_start=t0 - 60_000,
            t_end=t0 + 1_800_000,
            project="cobalt-engine",
            title="Cobalt Engine Architecture Sync",
            text="Weekly sync covering REC-319.",
            context={"calendar_event_id": "cal-sync-4c"},
        )
        # 1b. Non-meeting calendar noise (all-day holiday, reminder, cancelled, declined) -> MUST NOT link!
        _ingest(
            hub,
            "ev_cal_declined_trap",
            source="calendar.local",
            kind="calendar_event",
            t_start=t0 - 60_000,
            t_end=t0 + 1_800_000,
            project="cobalt-engine",
            title="Declined Sync",
            text="Declined invite.",
            context={"rsvp_status": "declined"},
        )
        _ingest(
            hub,
            "ev_cal_reminder_trap",
            source="calendar.local",
            kind="reminder",
            t_start=t0,
            t_end=t0 + 30_000,
            project="cobalt-engine",
            title="Buy Coffee",
            text="Reminder item.",
        )
        # 2. Active browser page read within ±2 min
        _ingest(
            hub,
            "ev_br_doc",
            source="browser",
            kind="page_read",
            t_start=t0 + 15_000,
            project="cobalt-engine",
            title="Cobalt Engine Spec Page",
            text="Reading architecture notes.",
        )
        # 3. Active prose AI chat turn within ±2 min
        _ingest(
            hub,
            "ev_chat_prose",
            source="ai_chat",
            kind="chat_turn",
            t_start=t0 + 30_000,
            project="cobalt-engine",
            title="Architecture discussion",
            text="Let us confirm REC-319 rollout plan.",
            context={"provider": "codex", "session_id": "sess-prose-4c", "role": "user"},
        )
        # 4. Traps that MUST NEVER be linked by voice:
        #    (a) mechanical tool_trace
        _ingest(
            hub,
            "ev_chat_tool_trap",
            source="ai_chat",
            kind="chat_turn",
            t_start=t0 + 5_000,
            actor="codex",
            project="cobalt-engine",
            title="[codex] [tool_call: shell]",
            text="[tool_call: shell] pytest -q",
            context={"provider": "codex", "session_id": "sess-prose-4c", "role": "tool", "origin": "tool"},
            curation_tier="tool_trace",
        )
        #    (b) local_only private note
        _ingest(
            hub,
            "ev_priv_trap",
            source="notes.manual",
            kind="note",
            t_start=t0 + 2_000,
            project="cobalt-engine",
            title="Private personal secret",
            text="Must never link to voice.",
            tier="local_only",
        )
        #    (c) vault event
        _ingest(
            hub,
            "ev_vault_trap",
            source="vault.audit",
            kind="receipt",
            t_start=t0 + 3_000,
            project="cobalt-engine",
            title="Vault receipt",
            text="Vault secret.",
        )
        #    (d) conflicting explicit project event
        _ingest(
            hub,
            "ev_other_proj_trap",
            source="notes.obsidian",
            kind="note",
            t_start=t0 + 4_000,
            project="unrelated-other-proj",
            title="Unrelated project note",
            text="Different explicit project.",
        )

        # Ingest ELIGIBLE voice event WITH project=None (like live always-on/dialogue voice clips!)
        _ingest(
            hub,
            "ev_voice_noproj_ok",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 10_000,
            t_end=t0 + 25_000,
            actor="unknown",
            project=None,
            title="Voice meeting clip",
            text="I personally reviewed REC-319 during the architecture sync.",
            context={
                "recording_group_id": "grp-live-4c",
                "session_id": "sess-live-4c",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
            tier="shareable",
        )
        # Ingest ELIGIBLE voice event WITH explicit project="cobalt-engine"
        _ingest(
            hub,
            "ev_voice_proj_ok",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 12_000,
            t_end=t0 + 22_000,
            actor="unknown",
            project="cobalt-engine",
            title="Project voice clip",
            text="I personally confirmed cobalt-engine milestones.",
            context={
                "recording_group_id": "grp-proj-4c",
                "session_id": "sess-proj-4c",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
            tier="shareable",
        )
        # Ingest INELIGIBLE voice traps (ambient_media, unattributed always_on, local_only) -> ZERO derived rows!
        _ingest(
            hub,
            "ev_voice_ambient_trap",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 11_000,
            actor="unknown",
            project="cobalt-engine",
            title="Podcast TV background",
            text="Welcome back to the podcast.",
            context={
                "recording_group_id": "grp-trap-4c",
                "ambient_media": True,
                "speaker_classification": "ambient_media",
            },
            tier="shareable",
        )
        _ingest(
            hub,
            "ev_voice_unattr_trap",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 13_000,
            actor="unknown",
            project="cobalt-engine",
            title="Unattributed always-on clip",
            text="Background room speech.",
            context={
                "recording_group_id": "grp-trap-4c",
                "capture_mode": "always_on",
                "source_device": "iphone",
            },
            tier="shareable",
        )
        _ingest(
            hub,
            "ev_voice_local_trap",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 14_000,
            actor="unknown",
            project="cobalt-engine",
            title="Local only voice memo",
            text="Private local voice memo.",
            context={
                "recording_group_id": "grp-trap-4c",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
            tier="local_only",
        )

        # Verify derived relation tables immediately after ingest!
        with hub.read_snapshot() as conn:
            for trap_v in ("ev_voice_ambient_trap", "ev_voice_unattr_trap", "ev_voice_local_trap"):
                assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id=?", (trap_v,)).fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id=?", (trap_v,)).fetchone()[0] == 0

            v_noproj_edges = conn.execute(
                "SELECT dimension, relation, dst_kind, dst_id FROM relation_edges WHERE evidence_raw_id=?",
                ("ev_voice_noproj_ok",),
            ).fetchall()
            v_noproj_set = {(r[0], r[1], r[2], r[3]) for r in v_noproj_edges}
            assert ("project", "during_meeting", "raw", "ev_cal_sync") in v_noproj_set
            # Foreign `calendar_event_id` MUST NOT be copied onto the voice event's own entities/edges
            # so calendar downgrade/delete/expiry cascades cleanly with zero leaked meeting keys!
            assert ("project", "during_meeting", "meeting", "calendar_event:cal-sync-4c") not in v_noproj_set
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities "
                    "WHERE event_id='ev_voice_noproj_ok' AND entity_key='calendar_event:cal-sync-4c'"
                ).fetchone()[0]
                == 0
            )
            assert ("project", "co_occurred_with", "raw", "ev_br_doc") in v_noproj_set
            assert ("project", "co_occurred_with", "raw", "ev_chat_prose") in v_noproj_set
            assert ("work_item", "updates_work_item", "work_item", "work_item:REC-319") in v_noproj_set
            assert not any(r[0] == "execution" for r in v_noproj_edges)
            for forbidden in (
                "ev_chat_tool_trap",
                "ev_priv_trap",
                "ev_vault_trap",
                "ev_cal_declined_trap",
                "ev_cal_reminder_trap",
            ):
                assert not any(r[3] == forbidden for r in v_noproj_edges), (forbidden, v_noproj_edges)

            # Project-attributed voice MUST NOT link conflicting explicit project `ev_other_proj_trap`!
            v_proj_edges = conn.execute(
                "SELECT dimension, relation, dst_kind, dst_id FROM relation_edges WHERE evidence_raw_id=?",
                ("ev_voice_proj_ok",),
            ).fetchall()
            assert ("project", "belongs_to_project", "project", "project:cobalt-engine") in {
                (r[0], r[1], r[2], r[3]) for r in v_proj_edges
            }
            assert not any(r[3] == "ev_other_proj_trap" for r in v_proj_edges)

        # Verify `execute_find_related` on BOTH voice events yields cross-channel neighbors & zero traps!
        for vid in ("ev_voice_noproj_ok", "ev_voice_proj_ok"):
            fr = mcp_server.execute_find_related(hub, item_id=vid, limit=10)
            rel_sources = {it["source"] for it in fr.get("items", [])}
            assert rel_sources - {"voice"}, f"Expected cross-channel find_related hits for {vid}, got {rel_sources}"
            dump = json.dumps(fr, ensure_ascii=False)
            for forbidden in (
                "ev_priv_trap",
                "ev_vault_trap",
                "ev_cal_declined_trap",
                "ev_cal_reminder_trap",
                "ev_voice_ambient_trap",
                "ev_voice_unattr_trap",
                "ev_voice_local_trap",
            ):
                assert forbidden not in dump
            # Verify `ev_chat_tool_trap` never came from derived voice relation_edges!
            assert not any(
                it["id"] == "ev_chat_tool_trap"
                and (it.get("relation") or {}).get("reason") in {"co_occurred_with", "during_meeting"}
                for it in fr.get("items", [])
            )

        # Privacy cascade: downgrade `ev_br_doc` -> `local_only` purges voice edge immediately;
        # restore -> `shareable` restores it via `relation_raw_refs`; delete removes it permanently!
        hub.update_raw_privacy("ev_br_doc", "local_only")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_voice_noproj_ok' AND dst_id='ev_br_doc'"
                ).fetchone()[0]
                == 0
            )
        fr_down = mcp_server.execute_find_related(hub, item_id="ev_voice_noproj_ok", limit=10)
        assert "ev_br_doc" not in json.dumps(fr_down, ensure_ascii=False)

        hub.update_raw_privacy("ev_br_doc", "shareable")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_voice_noproj_ok' AND dst_id='ev_br_doc'"
                ).fetchone()[0]
                == 1
            )

        hub.delete_raw("ev_br_doc")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_voice_noproj_ok' AND dst_id='ev_br_doc'"
                ).fetchone()[0]
                == 0
            )

        # Full `rebuild_all_relations` reproduces voice edges cleanly and still drops all 3 voice traps!
        with hub._tx(True) as conn:
            relations.rebuild_all_relations(conn, hub.entity_registry, blobs=hub.blobs)
        with hub.read_snapshot() as conn:
            for trap_v in ("ev_voice_ambient_trap", "ev_voice_unattr_trap", "ev_voice_local_trap"):
                assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id=?", (trap_v,)).fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id=?", (trap_v,)).fetchone()[0] == 0
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_voice_noproj_ok' AND dst_id='ev_cal_sync'"
                ).fetchone()[0]
                == 1
            )

        # Calendar-event privacy cascade (`#817` P1): downgrade -> restore -> delete MUST leave
        # ZERO surviving relation_edges, relation_entities, or anchor hits for `ev_cal_sync` or `cal-sync-4c`!
        hub.update_raw_privacy("ev_cal_sync", "local_only")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges "
                    "WHERE dst_id IN ('ev_cal_sync', 'calendar_event:cal-sync-4c') "
                    "   OR evidence_raw_id = 'ev_cal_sync'"
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities "
                    "WHERE event_id = 'ev_cal_sync' OR entity_key = 'calendar_event:cal-sync-4c'"
                ).fetchone()[0]
                == 0
            )
        assert hub.query_relations(anchor="calendar_event:cal-sync-4c", agent=True)["timeline"] == []
        assert "ev_cal_sync" not in json.dumps(
            mcp_server.execute_find_related(hub, item_id="ev_voice_noproj_ok", limit=10), ensure_ascii=False
        )

        # Restore calendar event -> `during_meeting` raw->raw edge restored cleanly via `relation_raw_refs`!
        hub.update_raw_privacy("ev_cal_sync", "shareable")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges "
                    "WHERE evidence_raw_id='ev_voice_noproj_ok' AND relation='during_meeting' "
                    "  AND dst_kind='raw' AND dst_id='ev_cal_sync'"
                ).fetchone()[0]
                == 1
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities "
                    "WHERE event_id='ev_voice_noproj_ok' AND entity_key='calendar_event:cal-sync-4c'"
                ).fetchone()[0]
                == 0
            )

        # Delete calendar event -> permanently 0 surviving edges/entities/anchor hits!
        hub.delete_raw("ev_cal_sync")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges "
                    "WHERE dst_id IN ('ev_cal_sync', 'calendar_event:cal-sync-4c') "
                    "   OR evidence_raw_id = 'ev_cal_sync'"
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities "
                    "WHERE event_id = 'ev_cal_sync' OR entity_key = 'calendar_event:cal-sync-4c'"
                ).fetchone()[0]
                == 0
            )
        assert hub.query_relations(anchor="calendar_event:cal-sync-4c", agent=True)["timeline"] == []

        # TTL expiry cascade on overlapping structured meeting (`meetings.demo`):
        # `prune_expired_relations` purges both the meeting's own rows AND the voice's `during_meeting` edge!
        _ingest(
            hub,
            "ev_mtg_ttl",
            source="meetings.demo",
            kind="meeting_record",
            t_start=t0 - 30_000,
            t_end=t0 + 1_200_000,
            project="cobalt-engine",
            title="Expiring Meeting Record",
            text="Temporary meeting transcript.",
            context={"meeting_id": "mtg-ttl-4c"},
            valid_until=now_ms() + 60_000,
        )
        _ingest(
            hub,
            "ev_voice_ttl_check",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 15_000,
            t_end=t0 + 25_000,
            actor="unknown",
            project=None,
            title="Voice during expiring meeting",
            text="I personally took notes during this meeting.",
            context={
                "recording_group_id": "grp-ttl-4c",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
            tier="shareable",
        )
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges "
                    "WHERE evidence_raw_id='ev_voice_ttl_check' AND dst_kind='raw' AND dst_id='ev_mtg_ttl'"
                ).fetchone()[0]
                == 1
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities "
                    "WHERE event_id='ev_voice_ttl_check' AND entity_key='meeting:mtg-ttl-4c'"
                ).fetchone()[0]
                == 0
            )
        with hub._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until = ? WHERE id = 'ev_mtg_ttl'", (now_ms() - 1_000,))
            pruned = relations.prune_expired_relations(conn, at_ms=now_ms(), limit=50)
            assert pruned["raw_events_pruned"] >= 1
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges "
                    "WHERE dst_id IN ('ev_mtg_ttl', 'meeting:mtg-ttl-4c') OR evidence_raw_id = 'ev_mtg_ttl'"
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities "
                    "WHERE event_id = 'ev_mtg_ttl' OR entity_key = 'meeting:mtg-ttl-4c'"
                ).fetchone()[0]
                == 0
            )
        assert hub.query_relations(anchor="meeting:mtg-ttl-4c", agent=True)["timeline"] == []


# ===========================================================================
# 3. Read-Only WAL Zero-Write & Live RO DB Smoke Guards (zero PII)
# ===========================================================================


def test_isolated_wal_ro_db_query_relations_leaves_wal_and_data_version_unchanged(tmp_path: Path) -> None:
    """Deterministic CI-safe proof that `read_only=True` `query_relations` performs zero WAL writes."""
    hub_dir = tmp_path / "hub_ro_wal"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        for i in range(12):
            _ingest(
                hub,
                f"ev_ro_{i:02d}",
                source="browser" if i % 2 == 0 else "ai_chat",
                kind="page_visit" if i % 2 == 0 else "chat_turn",
                t_start=now - (20 - i) * 1_000,
                actor="self",
                project="cobalt-engine",
                title=f"RO Event {i}",
                text=f"Synthetic RO payload {i}",
            )

    db_path = hub_dir / "hub.sqlite3"
    wal_path = hub_dir / "hub.sqlite3-wal"
    observer = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
    try:
        assert str(observer.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        dv_before = observer.execute("PRAGMA data_version").fetchone()[0]
        wal_before = (wal_path.stat().st_size, wal_path.stat().st_mtime_ns) if wal_path.exists() else None

        with closing(HubStore(hub_dir, read_only=True)) as ro:
            assert ro.read_only is True
            assert ro.is_schema_current() is True
            with ro._tx(False) as conn:
                assert int(conn.execute("PRAGMA query_only").fetchone()[0]) == 1
            res = ro.query_relations(person="self", limit=10, agent=True)
            assert res["status"] == "ok"
            assert len(res["timeline"]) == 10

        dv_after = observer.execute("PRAGMA data_version").fetchone()[0]
        wal_after = (wal_path.stat().st_size, wal_path.stat().st_mtime_ns) if wal_path.exists() else None
        assert dv_after == dv_before
        assert wal_after == wal_before
    finally:
        observer.close()


def test_live_ro_db_superhub_person_self_bounded_query_only() -> None:
    """Live 9.2 GB RO DB smoke guard (uses PRAGMA query_only=1; avoids racing live daemons on external WAL)."""
    live_dir = Path.home() / ".local/share/context-hub-v2"
    live_db = live_dir / "hub.sqlite3"
    if not live_db.is_file():
        pytest.skip("Live local hub.sqlite3 not present in this environment")

    with closing(HubStore(live_dir, read_only=True)) as ro:
        assert ro.read_only is True
        assert ro.is_schema_current() is True
        with ro._tx(False) as conn:
            assert int(conn.execute("PRAGMA query_only").fetchone()[0]) == 1
        # Warm once, then measure
        _ = ro.query_relations(person="self", limit=50, agent=True)
        t0 = time.perf_counter()
        res = ro.query_relations(person="self", limit=50, agent=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res["status"] == "ok"
        assert len(res["timeline"]) == 50
        assert len({it["source"] for it in res["timeline"]}) >= 2
        assert elapsed_ms < 250.0, f"Warm person='self' query unexpectedly slow: {elapsed_ms:.1f} ms"
