"""Wave 3T-5 regressions: P0 SQL/write-lock fixes, entity SNR & cross-channel doc normalization.

100% synthetic data only (zero PII or live user DB writes).
Covers:
  - P0-1: `context_stream.py` & `context_mentions.py` index-backed time/session scans
          (zero `idx_raw_privacy_time` full temp-sort regressions pre- & post-ANALYZE)
  - P0-2: `relations.py` `resync_incoming_relations_for_raw()` indexed lookup via
          `links`, `relation_raw_refs`, and `relation_edges` (zero `INSTR(event_json, ?)` scan)
  - P0-3: `todo_routing.py` `options()` streaming K-way merge over
          `idx_raw_project_active_agent_stats` (zero unbounded window-function scan)
  - P1-4: Shared non-issue tracker prefix blocklist across `anchors.py`, `relations.py`,
          and `todo_signals.py` (blocks SHA-256/UTF-8/GPT-4/etc., preserves REC-319/ENG-42/etc.)
  - P1-5: Indexed `(entity_type, entity_key)` lookup in `relations.py` + generic agent-role
          actor filtering (`subagent`, `automation`, `worker`, `coordinator`, ...) in `entity_registry.py`
  - P1-6: Cross-channel case-insensitive `doc:` basename normalization & unambiguous Obsidian
          bridging without breaking generic `README.md` project-scoping guards
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import anchors, context_stream, relations, todo_routing, todo_signals
from context_hub.context_mentions import mentions
from context_hub.context_stream import RawContext, Scope, _eligible
from context_hub.entity_registry import EntityRegistry
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.session_host import Anchor, Target
from context_hub.store import HubStore


def _ingest(
    store: HubStore,
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    t_start: int | None = None,
    actor: str | None = "self",
    project: str | None = "cobalt-engine",
    title: str = "Event",
    text: str = "Synthetic content",
    context: dict[str, Any] | None = None,
    anchors_in: list[str] | None = None,
    links: list[dict[str, Any]] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    device_id: str | None = "local",
    connector: str | None = None,
    source_id: str | None = None,
) -> dict[str, Any]:
    payload = RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=t_start if t_start is not None else now_ms() - 10_000,
        actor=actor,
        device_id=device_id,
        project=project,
        valid_until=valid_until,
        content={"title": title, "text": text},
        context=context or {},
        anchors=anchors_in or [],
        links=links or [],
        provenance=Provenance(
            connector=connector or f"test/{source}",
            source_id=source_id or f"src:{ev_id}",
        ),
        privacy=Privacy(tier=tier),
    )
    return store.ingest_event(payload, write_l0=False, sync_md=False)


def _explain(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[str]:
    return [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


# ---------------------------------------------------------------------------
# P0-1: context_stream.py & context_mentions.py index steering & privacy
# ---------------------------------------------------------------------------


def test_p0_1_context_stream_and_mentions_query_plans_and_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(HubStore(tmp_path / "hub_p0_1")) as hub:
        now = now_ms()
        # Seed mixed sources + privacy tiers + expired rows
        for i in range(40):
            src = "ai_chat" if i % 2 == 0 else "browser"
            kind = "chat_turn" if src == "ai_chat" else "page_visit"
            tier = "local_only" if i % 10 == 0 else ("redacted" if i % 7 == 0 else "shareable")
            _ingest(
                hub,
                f"ev_p01_{i:02d}",
                source=src,
                kind=kind,
                t_start=now - (60 - i) * 1000,
                actor="self",
                project="cobalt-engine" if i % 3 else "amber-lab",
                title=f"Title {i} NeedleToken" if i == 15 else f"Title {i}",
                text=f"User statement NeedleToken {i}" if i in (14, 15, 20) else f"Routine line {i}",
                context={
                    "role": "user",
                    "session_id": f"sess-{i % 4}",
                    "provider": "codex",
                    "cwd": "/work/cobalt-engine",
                },
                connector="chat-history/codex" if src == "ai_chat" else "browser/chrome",
                source_id=f"sess-{i % 4}:{i}",
                tier=tier,
                valid_until=(now - 5_000) if i == 14 else None,
            )
        # Vault event MUST never appear
        _ingest(
            hub,
            "ev_p01_vault",
            source="vault.audit",
            kind="receipt",
            t_start=now - 500,
            text="NeedleToken vault secret",
        )

        # Verify plans both before and after ANALYZE
        for do_analyze in (False, True):
            if do_analyze:
                with hub._tx(True) as wconn:
                    wconn.execute("ANALYZE")
            with hub.read_snapshot() as conn:
                elig = _eligible(now)
                assert "+r.privacy_tier IN ('shareable','redacted')" in elig

                plan_page = _explain(
                    conn,
                    f"SELECT r.* FROM raw_events r WHERE r.t_start>=? AND {elig} ORDER BY r.t_start,r.id LIMIT 251",
                    (now - 86_400_000,),
                )
                assert any("idx_raw_active_time_source" in line for line in plan_page), plan_page
                assert not any("idx_raw_privacy_time" in line for line in plan_page), plan_page
                assert not any(line == "USE TEMP B-TREE FOR ORDER BY" for line in plan_page), plan_page

                plan_snap = _explain(
                    conn,
                    f"SELECT r.* FROM raw_events r WHERE r.t_start>=? AND r.t_start<=? AND {elig} "
                    "ORDER BY r.t_start DESC, r.id DESC LIMIT 21",
                    (now - 86_400_000, now),
                )
                assert any("idx_raw_active_time_source" in line for line in plan_snap), plan_snap
                assert not any("idx_raw_privacy_time" in line for line in plan_snap), plan_snap

                plan_mentions = _explain(
                    conn,
                    f"SELECT r.* FROM raw_events r WHERE r.t_start>=? AND {elig} "
                    "AND (r.actor='self' OR (r.source='calendar.local' AND r.actor='owner')) "
                    "ORDER BY r.t_start DESC, r.id DESC LIMIT 2501",
                    (now - 86_400_000,),
                )
                assert any("idx_raw_active_time_source" in line for line in plan_mentions), plan_mentions
                assert not any("idx_raw_privacy_time" in line for line in plan_mentions), plan_mentions

                # Source + session_id scope steers cleanly onto idx_raw_source_session
                sess_q, sess_p = Scope(source="ai_chat", session_id="sess-2").predicate(steer_session=True)
                plan_sess = _explain(
                    conn,
                    f"SELECT r.* FROM raw_events r WHERE {sess_q} AND {elig} ORDER BY +r.t_start,r.id LIMIT 251",
                    tuple(sess_p),
                )
                assert any("idx_raw_source_session" in line for line in plan_sess), plan_sess

        # Defensive guard: even if raw_scope_sql returned bare privacy_tier without '+', _eligible restores '+'
        monkeypatch.setattr(
            context_stream,
            "raw_scope_sql",
            lambda alias="", at_ms=None: f"{alias}.privacy_tier IN ('shareable','redacted')",
        )
        assert "+r.privacy_tier IN ('shareable','redacted')" in _eligible(now)
        monkeypatch.undo()

        # Functional + privacy verification across page(), snapshot(), and mentions()
        stream = RawContext(hub)
        sess_page = stream.page(Scope(source="ai_chat", session_id="sess-2"), limit=20)
        sess_ids = {it["id"] for it in sess_page["items"]}
        assert "ev_p01_14" not in sess_ids  # expired
        assert "ev_p01_10" not in sess_ids  # local_only
        assert "ev_p01_02" in sess_ids and "ev_p01_06" in sess_ids

        # mentions(mine=True) excludes browser observations (i=15), expired (i=14), local_only (i=20), and vault!
        m_mine = mentions(stream, "NeedleToken", since_ms=0, mine=True, budget=100)
        assert m_mine["items"] == []
        # Add a real eligible self ai_chat turn with NeedleToken -> found cleanly!
        _ingest(
            hub,
            "ev_p01_self_hit",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 200,
            actor="self",
            text="I wrote NeedleToken here.",
            context={"role": "user", "session_id": "sess-hit", "provider": "codex", "cwd": "/work/cobalt-engine"},
            connector="chat-history/codex",
            source_id="sess-hit:1",
        )
        m_hit = mentions(stream, "NeedleToken", since_ms=0, mine=True, budget=100)
        assert [it["id"] for it in m_hit["items"]] == ["ev_p01_self_hit"]
        # mine=False still finds browser observation (i=15) while excluding local_only, expired, and vault
        m_all = mentions(stream, "NeedleToken", since_ms=0, mine=False, budget=100)
        assert {it["id"] for it in m_all["items"]} == {"ev_p01_self_hit", "ev_p01_15"}


# ---------------------------------------------------------------------------
# P0-2: Indexed resync_incoming_relations_for_raw (zero INSTR full scan)
# ---------------------------------------------------------------------------


def test_p0_2_resync_incoming_relations_uses_indexes_not_instr_and_restores_edges(
    tmp_path: Path,
) -> None:
    with closing(HubStore(tmp_path / "hub_p0_2")) as hub:
        now = now_ms()
        # Out-of-order ingestion: successor referencing target before target exists must not fail FK!
        _ingest(
            hub,
            "ev_ooo_src",
            source="mail.local",
            kind="email",
            t_start=now - 5_000,
            project="cobalt-engine",
            context={"work_item_key": "COB-610", "supersedes": "ev_ooo_dst"},
            text="Out-of-order supersession",
        )
        _ingest(
            hub,
            "ev_ooo_dst",
            source="mail.local",
            kind="email",
            t_start=now - 10_000,
            project="cobalt-engine",
            context={"work_item_key": "COB-610"},
            text="Original item",
        )

        # Verify relation_raw_refs tracked the context-only supersession edge
        with hub.read_snapshot() as conn:
            refs = conn.execute(
                "SELECT dst_raw_id, src_raw_id FROM relation_raw_refs WHERE dst_raw_id='ev_ooo_dst'"
            ).fetchall()
            assert [(r[0], r[1]) for r in refs] == [("ev_ooo_dst", "ev_ooo_src")]

            # Verify EXPLAIN QUERY PLAN for resync query: 100% indexed, ZERO full table scan!
            plan = _explain(
                conn,
                """SELECT id, source, kind, project, privacy_tier, curation_tier,
                          body_text, body_blob_sha256, event_json
                   FROM raw_events
                   WHERE id != ?
                     AND deleted = 0
                     AND +privacy_tier IN ('shareable', 'redacted')
                     AND source != 'vault' COLLATE NOCASE
                     AND source NOT LIKE 'vault.%'
                     AND id IN (
                         SELECT src_id FROM links WHERE dst_id = ?
                         UNION
                         SELECT src_raw_id FROM relation_raw_refs WHERE dst_raw_id = ?
                         UNION
                         SELECT evidence_raw_id FROM relation_edges WHERE dst_kind = 'raw' AND dst_id = ?
                     )""",
                ("ev_ooo_dst", "ev_ooo_dst", "ev_ooo_dst", "ev_ooo_dst"),
            )
            assert any("idx_links_dst" in line for line in plan), plan
            assert any("relation_raw_refs" in line and "SEARCH" in line for line in plan), plan
            assert any("idx_rel_edges_dst" in line for line in plan), plan
            assert not any("SCAN raw_events" in line for line in plan), plan
            assert not any("idx_raw_privacy_time" in line for line in plan), plan

        # Downgrade target -> local_only purges relation_edges, then restore -> shareable restores incoming edge!
        hub.update_raw_privacy("ev_ooo_dst", "local_only")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges WHERE dst_kind='raw' AND dst_id='ev_ooo_dst'"
                ).fetchone()[0]
                == 0
            )
        hub.update_raw_privacy("ev_ooo_dst", "shareable")
        q = hub.query_relations(work_item="COB-610", agent=True)
        tl = {it["id"]: it for it in q["timeline"]}
        assert tl["ev_ooo_dst"]["superseded_by"] == "ev_ooo_src"

        # Downgrading source -> local_only MUST purge its relation_raw_refs row immediately
        hub.update_raw_privacy("ev_ooo_src", "local_only")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_raw_refs WHERE src_raw_id='ev_ooo_src'"
                ).fetchone()[0]
                == 0
            )

        # Restore source, then delete target -> relation_raw_refs cleaned up for deleted target too
        hub.update_raw_privacy("ev_ooo_src", "shareable")
        hub.delete_raw("ev_ooo_dst")
        with hub.read_snapshot() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM relation_raw_refs WHERE dst_raw_id='ev_ooo_dst'"
                ).fetchone()[0]
                == 0
            )

        # Startup schema signature stays current both before and after lazy relation_raw_refs creation!
        ro_after = HubStore(tmp_path / "hub_p0_2", read_only=True)
        try:
            assert ro_after.is_schema_current() is True
        finally:
            ro_after.close()

        # Legacy DB without relation_raw_refs table degrades cleanly without crashing or INSTR scan,
        # AND lazily creates relation_raw_refs when a legacy target with incoming edges is downgraded!
        _ingest(
            hub,
            "ev_leg_dst",
            source="mail.local",
            kind="email",
            t_start=now - 3_000,
            project="cobalt-engine",
            context={"work_item_key": "COB-611"},
            text="Legacy target",
        )
        _ingest(
            hub,
            "ev_leg_src",
            source="mail.local",
            kind="email",
            t_start=now - 2_000,
            project="cobalt-engine",
            context={"work_item_key": "COB-611", "supersedes": "ev_leg_dst"},
            text="Legacy successor",
        )
        with hub._tx(True) as conn:
            conn.execute("DROP TRIGGER IF EXISTS trg_rel_raw_refs_soft_delete")
            conn.execute("DROP TRIGGER IF EXISTS trg_rel_raw_refs_hard_delete")
            conn.execute("DROP TABLE relation_raw_refs")
            count = relations.resync_incoming_relations_for_raw(
                conn, "ev_ooo_dst", hub.entity_registry, blobs=hub.blobs
            )
            assert count == 0
        ro_legacy = HubStore(tmp_path / "hub_p0_2", read_only=True)
        try:
            assert ro_legacy.is_schema_current() is True
        finally:
            ro_legacy.close()
        hub.update_raw_privacy("ev_leg_dst", "local_only")
        hub.update_raw_privacy("ev_leg_dst", "shareable")
        q_leg = hub.query_relations(work_item="COB-611", agent=True)
        tl_leg = {it["id"]: it for it in q_leg["timeline"]}
        assert tl_leg["ev_leg_dst"]["superseded_by"] == "ev_leg_src"


# ---------------------------------------------------------------------------
# P0-3: todo_routing.py options() streaming indexed thread lookup
# ---------------------------------------------------------------------------


class _FakeHost:
    provider = "fixture"
    connector = "chat-history/fixture"

    def new_anchor(self, project: str) -> Anchor:
        return Anchor(self.provider, self.connector, "", "/sample/new", "local", project, "isolated")

    def prepare(self, anchor: Anchor, *, fresh: bool = False) -> Target:
        return Target(anchor, fresh, "gen", "Fixture")


def test_p0_3_todo_routing_options_streaming_parity_and_query_plan(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path / "hub_p0_3")) as hub:
        now = now_ms()

        def put_turn(
            ev_id: str,
            sid: str,
            ts: int,
            *,
            project: str = "poster",
            device_id: str = "dev-a",
            connector: str = "chat-history/fixture",
            role: str = "user",
            tier: str = "shareable",
            valid_until: int | None = None,
            extra_ctx: dict[str, Any] | None = None,
        ) -> None:
            _ingest(
                hub,
                ev_id,
                source="ai_chat",
                kind="chat_turn",
                t_start=ts,
                actor="self" if role == "user" else "writer",
                device_id=device_id,
                project=project,
                text=f"Turn {ev_id}",
                context={
                    "session_id": sid,
                    "provider": "fixture",
                    "cwd": "/sample/poster",
                    "role": role,
                    "origin": "user",
                    **(extra_ctx or {}),
                },
                connector=connector,
                source_id=f"{sid}:{ev_id}",
                tier=tier,
                valid_until=valid_until,
            )

        # Thread 1: multiple turns, tie on newest t_start -> lowest id ("ev_t1_a") must win!
        put_turn("ev_t1_old", "sess-1", now - 50_000)
        put_turn("ev_t1_b", "sess-1", now - 10_000)
        put_turn("ev_t1_a", "sess-1", now - 10_000)
        # Thread 2: redacted tier + future valid_until -> MUST be included!
        put_turn("ev_t2_red", "sess-2", now - 20_000, tier="redacted", valid_until=now + 60_000)
        # Thread 3: same session_id on a different device -> MUST remain distinct!
        put_turn("ev_t3_devb", "sess-1", now - 30_000, device_id="dev-b")
        # Thread 4: older shareable thread -> tests pagination offset/limit/more
        put_turn("ev_t4_older", "sess-4", now - 40_000)

        # Traps that MUST be excluded:
        put_turn("ev_trap_priv", "sess-priv", now - 1_000, tier="local_only")
        put_turn("ev_trap_exp", "sess-exp", now - 1_000, valid_until=now - 500)
        put_turn("ev_trap_sub", "sess-sub", now - 1_000, extra_ctx={"is_subagent": True})
        put_turn("ev_trap_parent", "sess-child", now - 1_000, extra_ctx={"parent_session_id": "sess-1"})
        put_turn("ev_trap_tool", "sess-tool", now - 1_000, role="tool")
        put_turn("ev_trap_conn", "sess-other-conn", now - 1_000, connector="chat-history/other")
        put_turn("ev_trap_proj", "sess-other-proj", now - 1_000, project="other-proj")

        with hub.read_snapshot() as conn:
            # Verify EXPLAIN QUERY PLAN uses idx_raw_project_active_agent_stats
            plan = _explain(
                conn,
                """SELECT r.id, r.t_start, r.connector, r.device_id, r.source_id
                   FROM raw_events r
                   WHERE r.deleted=0 AND r.project IS NOT NULL AND r.project=?
                     AND r.privacy_tier=? AND r.source='ai_chat' AND r.valid_until IS NULL
                   ORDER BY r.t_start DESC, r.id ASC""",
                ("poster", "shareable"),
            )
            assert any("idx_raw_project_active_agent_stats" in line for line in plan), plan
            assert not any("sqlite_autoindex_raw_events_2" in line for line in plan), plan

            detail = {"unavailable": False, "project": "poster", "anchor_id": "", "evidence": []}
            host = _FakeHost()

            # Full page
            res_all = todo_routing.options(conn, host, detail, offset=0, limit=10)
            handles_all = [it["handle"] for it in res_all["items"] if it["mode"] == "other"]
            assert handles_all == ["ev_t1_a", "ev_t2_red", "ev_t3_devb", "ev_t4_older"]
            assert res_all["more"] is False

            # Paginated page 1 (limit=2, offset=0) -> more=True
            res_p1 = todo_routing.options(conn, host, detail, offset=0, limit=2)
            assert [it["handle"] for it in res_p1["items"] if it["mode"] == "other"] == [
                "ev_t1_a",
                "ev_t2_red",
            ]
            assert res_p1["more"] is True
            assert res_p1["next_offset"] == 2

            # Paginated page 2 (limit=2, offset=2) -> more=False
            res_p2 = todo_routing.options(conn, host, detail, offset=2, limit=2)
            assert [it["handle"] for it in res_p2["items"] if it["mode"] == "other"] == [
                "ev_t3_devb",
                "ev_t4_older",
            ]
            assert res_p2["more"] is False


# ---------------------------------------------------------------------------
# P1-4: Tech-acronym work_item pollution blocked uniformly across all 3 modules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "noise_key",
    [
        "SHA-256",
        "UTF-8",
        "GPT-4",
        "GPT-5",
        "GLM-5",
        "AES-256",
        "RSA-2048",
        "CVE-2025",
        "CWE-79",
        "OCR-2",
        "LLM-1",
        "HOST-1",
        "BASE-64",
        "RFC-2822",
        "ISO-8601",
        "HTTP-2",
        "TLS-1",
        "SSL-3",
        "TCP-80",
        "UDP-53",
        "DNS-1",
        "JWT-1",
        "SDK-2",
        "CLI-1",
        "API-2",
        "SQL-92",
        "CSS-3",
        "HTML-5",
        "JSON-2",
        "YAML-1",
        "XML-1",
        "UUID-4",
        "PID-123",
        "TID-1",
        "CPU-0",
        "GPU-1",
        "RAM-16",
        "SSD-1",
        "USB-3",
        "V2-01",
        "P0-1",
        "Q1-2026",
        "ERR-500",
        "WIN-11",
        "MAC-1",
        "IOS-18",
        "ARM-64",
        "X86-64",
        "AMD-64",
        "AGPL-3",
    ],
)
def test_p1_4_tech_acronyms_blocked_across_anchors_relations_and_todos(noise_key: str) -> None:
    assert not anchors.is_valid_issue_tracker_key(noise_key)
    ev = {
        "content": {"title": f"Investigate {noise_key}", "text": f"Fixes {noise_key} in pipeline"},
        "context": {
            "branch": f"feat/{noise_key.lower()}-test",
            "issue_key": noise_key,
            "work_item_key": noise_key,
        },
    }
    ext_anc = anchors.extract_anchors(ev)
    assert f"issue:{noise_key}" not in ext_anc
    assert f"work_item:{noise_key}" not in ext_anc
    assert relations.normalize_work_item_key(noise_key) is None
    assert relations.normalize_work_item_key(f"work_item:{noise_key}") is None
    assert relations.normalize_work_item_key(f"issue:{noise_key}") is None
    assert todo_signals.ticket_refs(f"Please check {noise_key} encoding") == set()


@pytest.mark.parametrize("real_key", ["REC-319", "ENG-42", "LIN-108", "JIRA-99", "BUG-12", "PROJ-7", "COB-42"])
def test_p1_4_real_issue_keys_preserved_across_all_modules(real_key: str) -> None:
    assert anchors.is_valid_issue_tracker_key(real_key)
    ev = {"content": {"title": f"Track {real_key}", "text": f"Fixes {real_key}"}}
    assert f"issue:{real_key}" in anchors.extract_anchors(ev)
    assert relations.normalize_work_item_key(real_key) == f"work_item:{real_key}"
    assert todo_signals.ticket_refs(f"请修复 {real_key}") == {real_key}


def test_p1_4_relations_and_todo_signals_prevent_false_merges_and_legacy_noise(
    tmp_path: Path,
) -> None:
    with closing(HubStore(tmp_path / "hub_p1_4")) as hub:
        now = now_ms()
        _ingest(
            hub,
            "ev_sha_1",
            t_start=now - 5_000,
            project="proj-a",
            title="Verify SHA-256 checksum",
            text="Fixes SHA-256 and UTF-8 handling with GPT-4 benchmark.",
        )
        with hub.read_snapshot() as conn:
            wks = [
                r[0]
                for r in conn.execute(
                    "SELECT entity_key FROM relation_entities WHERE entity_type='work_item'"
                ).fetchall()
            ]
            assert wks == []

        # Even if legacy polluted work_item:SHA-256 exists in DB, recall_compact_relations ignores it!
        with hub._tx(True) as conn:
            conn.execute(
                "INSERT INTO relation_entities(event_id, entity_type, entity_key, role, confidence) "
                "VALUES ('ev_sha_1', 'work_item', 'work_item:SHA-256', 'linked', 1.0)"
            )
        compact = relations.recall_compact_relations(hub, query="SHA-256", agent=True)
        assert not compact.get("work_items")
        q_sha = hub.query_relations(work_item="SHA-256", agent=True)
        assert q_sha["timeline"] == []

    # Assistant turn mentioning SHA-256/UTF-8/GPT-4 MUST stay assistant_only (not bypass triage!)
    base_item = {
        "id": "ev_asst_sha",
        "ref": "0" * 64,
        "stamp": "1" * 64,
        "source": "ai_chat",
        "kind": "chat_turn",
        "role": "agent",
        "wire_role": "assistant",
        "project": "cobalt-engine",
        "project_inferred": False,
        "session_id": "s1",
        "session_ref": "sr1",
        "actor_ref": "ar1",
        "t_start": now_ms(),
        "title": "Done",
        "text": "SHA-256 和 UTF-8 已完成处理，GPT-4 校验通过。",
        "reflexive_filtered": False,
        "state": "",
    }
    sigs, reason = todo_signals.extract(base_item)
    assert sigs == []
    assert reason == "assistant_only"

    # Two unrelated self requests mentioning SHA-256 MUST NOT share the same anchor identity key!
    ask_a = {
        **base_item,
        "id": "ev_ask_a",
        "ref": "a" * 64,
        "stamp": "c" * 64,
        "role": "self",
        "wire_role": "user",
        "text": "请你帮我给登录接口加上 SHA-256 哈希校验。",
    }
    ask_b = {
        **base_item,
        "id": "ev_ask_b",
        "ref": "b" * 64,
        "stamp": "d" * 64,
        "role": "self",
        "wire_role": "user",
        "text": "请你帮我给导出包生成 SHA-256 清单文件。",
    }
    sigs_a, _ = todo_signals.extract(ask_a)
    sigs_b, _ = todo_signals.extract(ask_b)
    assert len(sigs_a) == 1 and len(sigs_b) == 1
    assert sigs_a[0].key != sigs_b[0].key


# ---------------------------------------------------------------------------
# P1-5: Indexed relation_entities anchor lookup & generic actor noise suppression
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "generic_actor",
    [
        "subagent",
        "Subagent",
        "@subagent",
        "automation",
        "worker",
        "coordinator",
        "verifier",
        "reviewer",
        "planner",
        "orchestrator",
    ],
)
def test_p1_5_generic_agent_actors_ignored_in_registry_and_relations(
    tmp_path: Path, generic_actor: str
) -> None:
    reg = EntityRegistry(tmp_path / "reg_p1_5")
    res_disp = reg.resolve_person(display_name=generic_actor, source="ai_chat")
    assert res_disp.status == "ignored" and res_disp.scoped_key is None
    res_handle = reg.resolve_person(platform="ai_chat", handle=generic_actor, source="ai_chat")
    assert res_handle.status == "ignored" and res_handle.scoped_key is None

    ent_rows, _ = relations.extract_event_relations(
        {
            "id": "ev_sub_1",
            "source": "ai_chat",
            "kind": "chat_turn",
            "t_start": now_ms(),
            "actor": generic_actor,
            "project": "cobalt-engine",
            "content": {"title": "Run", "text": "Synthetic"},
            "context": {"participants": [generic_actor]},
        },
        reg,
    )
    assert [r for r in ent_rows if r[1] == "person"] == []


def test_p1_5_relation_entities_anchor_lookup_uses_composite_index(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path / "hub_p1_5")) as hub:
        _ingest(
            hub,
            "ev_idx_1",
            source="dev.issues",
            kind="issue",
            project="cobalt-engine",
            context={"work_item_key": "REC-319", "meeting_id": "mtg-idx-1"},
            text="Testing indexed relation_entities anchor query",
        )
        with hub.read_snapshot() as conn:
            for anchor_key in (
                "work_item:REC-319",
                "meeting:mtg-idx-1",
                "doc:token-refresh-spec.md",
                "thread:im.chat:room-1",
                "session:codex:s-1",
            ):
                etypes = relations._infer_relation_entity_types_for_anchor(anchor_key)
                assert etypes
                ph = ",".join("?" for _ in etypes)
                plan = _explain(
                    conn,
                    f"SELECT DISTINCT re.event_id FROM relation_entities re "
                    f"JOIN raw_events r ON r.id = re.event_id "
                    f"WHERE re.entity_type IN ({ph}) AND re.entity_key = ?",
                    (*etypes, anchor_key),
                )
                assert any("idx_rel_entities_lookup" in line for line in plan), (anchor_key, plan)
                assert not any("SCAN re" in line for line in plan), (anchor_key, plan)

        q = hub.query_relations(anchor="meeting:mtg-idx-1", agent=True)
        assert [it["id"] for it in q["timeline"]] == ["ev_idx_1"]


# ---------------------------------------------------------------------------
# P1-6: Cross-channel doc: normalization & unambiguous Obsidian bridging
# ---------------------------------------------------------------------------


def test_p1_6_doc_normalization_bridges_obsidian_without_project_and_protects_generics(
    tmp_path: Path,
) -> None:
    with closing(HubStore(tmp_path / "hub_p1_6")) as hub:
        now = now_ms()
        # 1. Obsidian note with project=None and mixed-case nested doc_path
        obs = _ingest(
            hub,
            "ev_doc_obs",
            source="notes.obsidian",
            kind="note",
            t_start=now - 30_000,
            project=None,
            title="Token Refresh Architecture",
            text="Obsidian design note",
            context={"doc_path": "Projects/Cobalt/Token-Refresh-Spec.md"},
        )
        assert "doc:projects/cobalt/token-refresh-spec.md" in obs["event"]["anchors"]
        assert "doc:token-refresh-spec.md" in obs["event"]["anchors"]

        # 2. Window focus with absolute file_path (different case, explicit project)
        win = _ingest(
            hub,
            "ev_doc_win",
            source="window",
            kind="window_focus",
            t_start=now - 20_000,
            project="cobalt-engine",
            title="Editing spec",
            text="Window focus on spec",
            context={"file_path": "/work/cobalt-engine/docs/Token-Refresh-Spec.md"},
        )
        assert "path:/work/cobalt-engine/docs/Token-Refresh-Spec.md" in win["event"]["anchors"]
        assert "doc:token-refresh-spec.md" in win["event"]["anchors"]

        # 3. Clipboard event referencing source_document with mixed case
        clip = _ingest(
            hub,
            "ev_doc_clip",
            source="clipboard",
            kind="copy",
            t_start=now - 10_000,
            project="cobalt-engine",
            title="Copied spec",
            text="Copied paragraph from spec",
            context={"source_document": "Token-Refresh-Spec.md"},
        )
        assert "doc:token-refresh-spec.md" in clip["event"]["anchors"]

        # Query with mixed-case doc: anchor bridges all 3 channels!
        q_doc = hub.query_relations(anchor="doc:Token-Refresh-Spec.md", agent=True)
        assert {it["id"] for it in q_doc["timeline"]} == {"ev_doc_obs", "ev_doc_win", "ev_doc_clip"}

        # 4. Generic basenames MUST remain project-scoped and NEVER bridge across projects or project=None!
        assert relations.needs_document_scope("doc:readme.md") is True
        assert relations.needs_document_scope("doc:index.md") is True
        assert relations.needs_document_scope("doc:design.md") is True
        assert relations.needs_document_scope("doc:projects/cobalt/readme.md") is True
        assert relations.needs_document_scope("path:README.md") is True
        assert relations.needs_document_scope("doc:token-refresh-spec.md") is False
        assert relations.needs_document_scope("doc:notion:AbC123") is False

        _ingest(
            hub,
            "ev_gen_none",
            source="notes.obsidian",
            kind="note",
            t_start=now - 5_000,
            project=None,
            context={"doc_path": "README.md"},
            text="Generic unscoped readme",
        )
        with hub.read_snapshot() as conn:
            gen_rows = conn.execute(
                "SELECT entity_key FROM relation_entities WHERE event_id='ev_gen_none' AND entity_type='doc'"
            ).fetchall()
            assert gen_rows == []

        # 5. Provider-qualified doc_id preserves provider ID case
        prov_ev = _ingest(
            hub,
            "ev_doc_prov",
            source="notes.external",
            kind="note",
            t_start=now - 4_000,
            project=None,
            context={"doc_id": "Notion:PageAbC99"},
            text="External provider doc",
        )
        assert "doc:notion:PageAbC99" in prov_ev["event"]["anchors"]
        q_prov = hub.query_relations(anchor="doc:Notion:PageAbC99", agent=True)
        assert [it["id"] for it in q_prov["timeline"]] == ["ev_doc_prov"]
