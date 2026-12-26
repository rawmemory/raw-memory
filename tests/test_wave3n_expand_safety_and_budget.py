"""Wave 3N-1 regression tests: `get_episode()` SQL chunking, `expand_evidence` pagination & wire-token cap.

Covers every root cause diagnosed in `#398` §1:
  1. `store.get_episode()` chunks `links` queries into <=400-ID batches (<=800 SQL bind params),
     preventing `sqlite3.OperationalError: too many SQL variables` on large episodes (>17,000 / 20,000 events)
     while returning deterministic deduplicated global top-50 links and preserving `link_scope_sql` isolation.
  2. `store.expand(kind="episode")` + `execute_expand` / MCP `expand_evidence` honor `offset` and `limit`,
     return gap-free pagination (`offset`, `returned_events`, `total_events`, `has_more`, `next_offset`),
     and strictly cap serialized wire tokens `<= limit` (using unified Wave 3C CJK `1.0` `estimate_text_tokens`)
     after `redact_agent_payload()` on `raw`, `overview`, and `summary` levels (clamped `<= 16,000` max).
  3. `decision`, `memory`, `markdown_card`, and `raw` expansions with large fanout (50 verbose raw sources)
     stay strictly `<= limit` tokens, paginate cleanly, and preserve `ev_...` IDs.
  4. `get_evidence_context_window()` safely clamps extreme `before`/`after` (e.g. `9999` -> `20`).
  5. `local_only`, `vault`, `vault.*` privacy blocking, outbound PII/secret redaction, and read-only DB
     byte-identity remain 100% intact.
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import mcp_server
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import CurationBatchIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError


def _wire_tokens(obj: Any) -> int:
    return estimate_text_tokens(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _bulk_seed_episode(
    store: HubStore,
    episode_id: str,
    *,
    count: int,
    title: str = "大型会话情景",
    project: str = "cobalt-engine",
    source: str = "ai_chat",
    body_factory: Any | None = None,
    t0: int | None = None,
) -> list[str]:
    """Fast deterministic SQL seed for large synthetic episodes (hundreds to 20,000+ events)."""
    base = t0 if t0 is not None else now_ms() - max(count, 100) * 1000 - 60_000
    raw_rows: list[tuple[Any, ...]] = []
    ep_ev_rows: list[tuple[str, str]] = []
    ev_ids: list[str] = []

    for i in range(count):
        ev_id = f"ev_{episode_id}_{i:05d}"
        ev_ids.append(ev_id)
        ts = base + i * 1000
        ev_title = f"轮次 {i:05d} · CJK+EN Turn #{i}"
        body = (
            body_factory(i)
            if body_factory is not None
            else f"第 {i:05d} 条记录：Compact synthetic event {i} for {project}."
        )
        ev_json = json.dumps(
            {
                "id": ev_id,
                "source": source,
                "kind": "chat_turn",
                "t_start": ts,
                "t_end": ts,
                "t_observed": ts,
                "actor": "self" if i % 2 == 0 else "assistant",
                "project": project,
                "content": {"title": ev_title, "text": body},
                "context": {"session_id": f"sess-{episode_id}", "turn_index": i},
                "provenance": {"connector": f"test/{source}", "source_id": f"{episode_id}:{i}"},
                "privacy": {"tier": "shareable"},
            },
            ensure_ascii=False,
        )
        raw_rows.append(
            (
                ev_id,
                source,
                f"test/{source}",
                f"{episode_id}:{i}",
                "chat_turn",
                ts,
                ts,
                ts,
                "test-mac",
                "self" if i % 2 == 0 else "assistant",
                project,
                episode_id,
                "shareable",
                ev_title,
                body,
                None,
                len(body),
                f"https://example.test/{episode_id}/{i}",
                ev_json,
                0,
                1,
                ts,
                ts,
            )
        )
        ep_ev_rows.append((episode_id, ev_id))

    with store._tx(True) as conn:
        conn.execute(
            """INSERT INTO episodes (
                   id, title, summary, overview, project, primary_source,
                   t_start, t_end, status, boundary_reason, entities_json,
                   privacy_tier, revision, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                episode_id,
                title,
                f"{title} 摘要：覆盖 {count} 条跨轮次记录。",
                f"{title} 概览：验证 SQL 分块与令牌硬预算分页。",
                project,
                source,
                base,
                base + max(0, count - 1) * 1000,
                "pending_curation",
                "synthetic_bulk",
                json.dumps([project, "sqlite-chunk", "wire-budget"]),
                "shareable",
                1,
                base,
                base,
            ),
        )
        conn.executemany(
            """INSERT INTO raw_events (
                   id, source, connector, source_id, kind, t_start, t_end, t_observed,
                   device_id, actor, project, episode_id, privacy_tier, title, body_text,
                   body_blob_sha256, body_char_len, locator, event_json, deleted,
                   revision, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            raw_rows,
        )
        conn.executemany(
            "INSERT INTO episode_events (episode_id, raw_id) VALUES (?, ?)",
            ep_ev_rows,
        )
    return ev_ids


def _ingest(
    store: HubStore,
    ev_id: str,
    *,
    source: str = "notes.obsidian",
    kind: str = "note",
    t_start: int | None = None,
    actor: str = "self",
    project: str = "cobalt-engine",
    title: str = "笔记",
    text: str = "测试正文",
    tier: str = "shareable",
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return store.ingest_event(
        RawEventIn(
            id=ev_id,
            source=source,
            kind=kind,
            t_start=t_start if t_start is not None else now_ms() - 10_000,
            actor=actor,
            project=project,
            content={"title": title, "text": text},
            context=context or {},
            provenance=Provenance(
                connector=f"test/{source}",
                source_id=f"src:{ev_id}",
                locator=f"obsidian://vault/{ev_id}",
            ),
            privacy=Privacy(tier=tier),
        ),
        write_l0=False,
        sync_md=False,
    )


# ---------------------------------------------------------------------------
# 1. `get_episode()` SQLite `too many SQL variables` Crash Fix & Chunking Guard
# ---------------------------------------------------------------------------


def test_get_episode_chunks_links_query_le_400_ids_dedups_and_enforces_scope(tmp_path: Path) -> None:
    """1,250-event episode MUST query `links` in <=400-ID batches (<=800 vars), dedup cleanly, and block private links."""
    with closing(HubStore(tmp_path / "hub_chunk_trace")) as store:
        ev_ids = _bulk_seed_episode(store, "ep_chunk_1250", count=1250)
        now = now_ms()

        # Also seed one local_only event & one vault event outside the episode to verify link_scope_sql filtering
        _ingest(store, "ev_priv_other", source="im.chat", kind="message", title="私密", text="LOCAL_LINK_SECRET", tier="local_only")
        _ingest(store, "ev_vault_other", source="vault", kind="vault_receipt", title="Vault", text="VAULT_LINK_SECRET", tier="redacted")

        # Insert 65 shareable links across chunks 0..3 (highest confidence in chunk 3 + cross-chunk duplicate hit)
        link_rows: list[tuple[Any, ...]] = []
        for idx in range(60):
            src = ev_ids[idx]
            dst = ev_ids[min(idx + 1, len(ev_ids) - 1)]
            link_rows.append((f"lnk_low_{idx:03d}", src, dst, "follow_up", 0.50 + idx * 0.001, "low", "test", now))
        # High-confidence links in chunk 3 (>1200) and spanning chunk 0 <-> chunk 3
        link_rows.append(("lnk_top_cross", ev_ids[10], ev_ids[1235], "same_topic", 0.99, "cross-chunk", "test", now))
        link_rows.append(("lnk_top_tail", ev_ids[1240], ev_ids[1245], "same_topic", 0.98, "tail-chunk", "test", now))
        link_rows.append(("lnk_mid_chunk", ev_ids[600], ev_ids[950], "same_topic", 0.97, "mid-chunk", "test", now))
        # Private & vault links that MUST NOT leak in agent=True mode
        link_rows.append(("lnk_leak_priv", ev_ids[5], "ev_priv_other", "secret_ref", 1.0, "LOCAL_LINK_SECRET", "test", now))
        link_rows.append(("lnk_leak_vault", ev_ids[1220], "ev_vault_other", "vault_ref", 1.0, "VAULT_LINK_SECRET", "test", now))

        with store._tx(True) as conn:
            conn.executemany(
                "INSERT INTO links (id, src_id, dst_id, relation, confidence, evidence, method, created_at) VALUES (?,?,?,?,?,?,?,?)",
                link_rows,
            )

        traced_link_sql: list[str] = []
        orig_tx = store._tx

        from contextlib import contextmanager

        @contextmanager
        def _traced_tx(write: bool = False):
            with orig_tx(write) as conn:
                conn.set_trace_callback(
                    lambda sql: traced_link_sql.append(sql) if "FROM links" in sql else None
                )
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        store._tx = _traced_tx  # type: ignore[method-assign]
        try:
            ep_agent = store.get_episode("ep_chunk_1250", agent=True)
        finally:
            store._tx = orig_tx  # type: ignore[method-assign]

        # 1250 IDs / 400 per chunk == 4 chunked queries, every IN(...) clause strictly <= 400 items!
        assert len(traced_link_sql) == 4, f"Expected 4 chunked link queries, got {len(traced_link_sql)}"
        for sql in traced_link_sql:
            in_clauses = re.findall(r"(?:src_id|dst_id)\s+IN\s*\(([^)]+)\)", sql)
            assert len(in_clauses) == 2
            for clause in in_clauses:
                n_items = len([x for x in clause.split(",") if x.strip()])
                assert n_items <= 400, f"SQL IN clause exceeded 400 IDs: {n_items}"

        links = ep_agent["links"]
        assert len(links) == 50
        # Deduplicated & globally top-ranked (even though highest-confidence links lived in chunk 3!)
        link_ids = [ln["id"] for ln in links]
        assert len(link_ids) == len(set(link_ids)), "Duplicate link ID returned across chunks!"
        assert link_ids[:3] == ["lnk_top_cross", "lnk_top_tail", "lnk_mid_chunk"]
        assert "lnk_leak_priv" not in link_ids
        assert "lnk_leak_vault" not in link_ids
        assert "LOCAL_LINK_SECRET" not in json.dumps(ep_agent, ensure_ascii=False)
        assert "VAULT_LINK_SECRET" not in json.dumps(ep_agent, ensure_ascii=False)

        # Deterministic ordering verified across repeat calls
        assert [ln["id"] for ln in store.get_episode("ep_chunk_1250", agent=True)["links"]] == link_ids


def test_get_episode_and_expand_handle_20000_event_episode_without_sqlite_var_crash(tmp_path: Path) -> None:
    """Reproduces live 21,651-event crash (`2 * 20,000 = 40,000 > 32,766` SQLite max vars): ZERO OperationalError!"""
    with closing(HubStore(tmp_path / "hub_20k")) as store:
        ev_ids = _bulk_seed_episode(store, "ep_giant_20k", count=20_000, title="超大规模两万轮情景")
        now = now_ms()
        with store._tx(True) as conn:
            conn.execute(
                "INSERT INTO links (id, src_id, dst_id, relation, confidence, evidence, method, created_at) VALUES (?,?,?,?,?,?,?,?)",
                ("lnk_20k_top", ev_ids[0], ev_ids[-1], "same_session", 0.95, "span", "test", now),
            )

        # 1. Direct `get_episode` on 20,000 events MUST NOT raise `too many SQL variables`
        ep_full = store.get_episode("ep_giant_20k", agent=True)
        assert ep_full["event_count"] == 20_000
        assert len(ep_full["events"]) == 20_000
        assert [ln["id"] for ln in ep_full["links"]] == ["lnk_20k_top"]

        # 2. `execute_expand` on 20,000-event episode stays strictly <= 4,000 tokens on all 3 levels!
        for lvl in ("overview", "raw", "summary"):
            res = mcp_server.execute_expand(store, item_id="ep_giant_20k", level=lvl, offset=0, limit=4000)
            toks = _wire_tokens(res)
            assert toks <= 4000, f"20k episode level={lvl} blew 4000 budget: {toks}"
            assert res["total_events"] == 20_000
            if lvl == "summary":
                assert res["returned_events"] == 0
                assert res["has_more"] is False
                assert res["next_offset"] is None
                assert res["events_omitted"] is True
                assert res["next_level"] == "overview"
                assert "links" not in res["record"]
            else:
                assert res["has_more"] is True
                assert res["returned_events"] >= 1
                assert res["next_offset"] == res["returned_events"]
                # Page 2 advances cleanly without overlap
                p2 = mcp_server.execute_expand(
                    store, item_id="ep_giant_20k", level=lvl, offset=res["next_offset"], limit=4000
                )
                assert _wire_tokens(p2) <= 4000
                assert p2["offset"] == res["next_offset"]
                ids1 = {e["id"] for e in res["record"]["events"]}
                ids2 = {e["id"] for e in p2["record"]["events"]}
                assert ids1.isdisjoint(ids2)


def test_expand_episode_summary_fast_path_skips_links_and_prevents_paginator_loop(tmp_path: Path) -> None:
    """Wave 3P-1: `level="summary"` skips `FROM links` chunk scans and never traps naive `while has_more` callers."""
    from contextlib import contextmanager

    with closing(HubStore(tmp_path / "hub_summary_fast")) as store:
        ev_ids = _bulk_seed_episode(store, "ep_summary_1250", count=1250, title="千条摘要快路径验证")
        _bulk_seed_episode(store, "ep_summary_empty", count=0, title="空情景摘要验证")
        now = now_ms()
        with store._tx(True) as conn:
            conn.executemany(
                "INSERT INTO links (id, src_id, dst_id, relation, confidence, evidence, method, created_at) VALUES (?,?,?,?,?,?,?,?)",
                [
                    (f"lnk_sum_{i:03d}", ev_ids[i], ev_ids[i + 1], "follow_up", 0.9 - i * 0.001, "ev", "test", now)
                    for i in range(60)
                ],
            )

        traced_link_sql: list[str] = []
        orig_tx = store._tx

        @contextmanager
        def _traced_tx(write: bool = False):
            with orig_tx(write) as conn:
                conn.set_trace_callback(
                    lambda sql: traced_link_sql.append(sql) if "FROM links" in sql else None
                )
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        store._tx = _traced_tx  # type: ignore[method-assign]
        try:
            # 1. `expand(level="summary")` via both `execute_expand` and `store.expand` runs ZERO `FROM links` queries
            traced_link_sql.clear()
            summ_mcp = mcp_server.execute_expand(
                store, item_id="ep_summary_1250", kind="episode", level="summary", offset=0, limit=4000
            )
            assert traced_link_sql == [], f"level='summary' must skip link fetches, ran {len(traced_link_sql)} queries"
            assert _wire_tokens(summ_mcp) <= 4000
            assert summ_mcp["total_events"] == 1250
            assert summ_mcp["returned_events"] == 0
            assert summ_mcp["has_more"] is False
            assert summ_mcp["next_offset"] is None
            assert summ_mcp["events_omitted"] is True
            assert summ_mcp["next_level"] == "overview"
            assert "events" not in summ_mcp["record"]
            assert "overview" not in summ_mcp["record"]
            assert "links" not in summ_mcp["record"]

            traced_link_sql.clear()
            summ_owner = store.expand("ep_summary_1250", kind="episode", level="summary", agent=False)
            assert traced_link_sql == []
            assert summ_owner["has_more"] is False
            assert summ_owner["next_offset"] is None
            assert summ_owner["events_omitted"] is True
            assert summ_owner["next_level"] == "overview"
            assert "links" not in summ_owner["record"]

            # 2. Direct `get_episode(..., include_links=False)` skips links; default `include_links=True` is preserved!
            traced_link_sql.clear()
            ep_no_links = store.get_episode(
                "ep_summary_1250", agent=True, include_events=False, include_links=False
            )
            assert traced_link_sql == []
            assert ep_no_links["links"] == []
            assert ep_no_links["events"] == []

            traced_link_sql.clear()
            ep_compat = store.get_episode("ep_summary_1250", agent=True, include_events=False)
            assert len(traced_link_sql) == 4
            assert len(ep_compat["links"]) == 50
        finally:
            store._tx = orig_tx  # type: ignore[method-assign]

        # 3. Naive `while res.get("has_more"): offset = res["next_offset"]` loop MUST terminate in 1 step!
        for start_offset in (0, 50):
            iterations = 0
            offset = start_offset
            while True:
                page = mcp_server.execute_expand(
                    store, item_id="ep_summary_1250", level="summary", offset=offset, limit=4000
                )
                iterations += 1
                assert iterations <= 2, "Naive paginator infinite-looped on level='summary'!"
                if not page.get("has_more"):
                    assert page["next_offset"] is None
                    break
                offset = page["next_offset"]
            assert iterations == 1

        # Following the `next_level` hint smoothly enters gap-free paginated `overview`
        first_ov = mcp_server.execute_expand(
            store, item_id="ep_summary_1250", level=summ_mcp["next_level"], offset=0, limit=4000
        )
        assert first_ov["has_more"] is True
        assert isinstance(first_ov["next_offset"], int) and first_ov["next_offset"] > 0
        assert first_ov["returned_events"] == first_ov["next_offset"] >= 1

        # 4. Empty episode (0 events): owner expand sets events_omitted=False & next_level=None;
        #    agent mode remains blocked by episode_scope_sql (0 visible members).
        empty_summ = store.expand("ep_summary_empty", kind="episode", level="summary", agent=False)
        assert empty_summ["total_events"] == 0
        assert empty_summ["returned_events"] == 0
        assert empty_summ["has_more"] is False
        assert empty_summ["next_offset"] is None
        assert empty_summ["events_omitted"] is False
        assert empty_summ["next_level"] is None
        assert "links" not in empty_summ["record"]
        with pytest.raises(HubStoreError):
            mcp_server.execute_expand(store, item_id="ep_summary_empty", level="summary", offset=0, limit=4000)

        # 5. Privacy guard still blocks mixed local_only episode on level="summary"
        _bulk_seed_episode(store, "ep_summary_priv", count=5)
        _ingest(store, "ev_summary_local", source="im.chat", kind="message", title="私密", text="SUMM_SECRET", tier="local_only")
        with store._tx(True) as conn:
            conn.execute("INSERT INTO episode_events (episode_id, raw_id) VALUES (?, ?)", ("ep_summary_priv", "ev_summary_local"))
        with pytest.raises(HubStoreError):
            mcp_server.execute_expand(store, item_id="ep_summary_priv", level="summary", offset=0, limit=4000)


# ---------------------------------------------------------------------------
# 2. 300-Event CJK+EN Episode Wire Budget & Gap-Free Pagination
# ---------------------------------------------------------------------------


def _seed_300_cjk_en_episode(store: HubStore) -> tuple[str, list[str]]:
    ep_id = "ep_cjk_300"

    secret_key = "sk-" + "proj-" + "99887766554433221100aabbccdd"

    def _body(i: int) -> str:
        pii = (
            f" 联系电话 13800138000 邮箱 ops.secret@example.com 密钥 {secret_key} "
            if i % 15 == 0
            else ""
        )
        return (
            f"第 {i:03d} 轮中文与英文混合架构复盘：Cobalt Engine Wave 3N expand_evidence wire budget verification. "
            + ("详细记录跨通道上下文检索、分词计数、分页游标推进与隐私脱敏校验细节。" * 4)
            + pii
        )

    ev_ids = _bulk_seed_episode(store, ep_id, count=300, title="300 轮中英混合长情景", body_factory=_body)
    return ep_id, ev_ids


@pytest.mark.parametrize("level", ["raw", "overview"])
@pytest.mark.parametrize("budget", [4000, 1500, 500])
def test_expand_episode_300_cjk_en_strict_budget_and_pagination(
    tmp_path: Path, level: str, budget: int
) -> None:
    """300-event CJK+EN episode stays strictly <= limit on both `raw` and `overview` and paginates without gaps."""
    with closing(HubStore(tmp_path / f"hub_ep300_{level}_{budget}")) as store:
        ep_id, all_ids = _seed_300_cjk_en_episode(store)

        # Prove uncompacted owner expand genuinely exceeds 40,000 tokens (reproducing the live blowup)
        if level == "raw" and budget == 4000:
            unbounded = store.expand(ep_id, kind="episode", level="raw", agent=False)
            assert _wire_tokens(unbounded) > 40_000

        # Call via MCP compact `expand_evidence` tool
        mcp_compact = mcp_server.build_mcp_server(store, profile="compact")

        async def _page(off: int) -> dict[str, Any]:
            _, out = await mcp_compact.call_tool(
                "expand_evidence",
                {"id": ep_id, "level": level, "offset": off, "limit": budget},
            )
            return out

        p1 = asyncio.run(_page(0))
        assert _wire_tokens(p1) <= budget, f"level={level} budget={budget} got {_wire_tokens(p1)}"
        assert p1["total_events"] == 300
        assert p1["offset"] == 0
        assert p1["has_more"] is True
        assert p1["returned_events"] == len(p1["record"]["events"]) >= 1
        assert p1["next_offset"] == p1["returned_events"]

        p2 = asyncio.run(_page(p1["next_offset"]))
        assert _wire_tokens(p2) <= budget
        assert p2["offset"] == p1["next_offset"]
        assert p2["returned_events"] == len(p2["record"]["events"]) >= 1
        ids1 = [e["id"] for e in p1["record"]["events"]]
        ids2 = [e["id"] for e in p2["record"]["events"]]
        assert all(eid.startswith("ev_") for eid in ids1 + ids2)
        assert ids1 == all_ids[: len(ids1)]
        assert ids2 == all_ids[len(ids1) : len(ids1) + len(ids2)]

        # Zero unredacted PII/secrets leaked on any page
        secret_key = "sk-" + "proj-" + "99887766554433221100aabbccdd"
        for page in (p1, p2):
            dumped = json.dumps(page, ensure_ascii=False)
            for secret in ("13800138000", "ops.secret@example.com", secret_key):
                assert secret not in dumped

        # Full end-to-end pagination walk on `overview` @ 4000 proves zero gaps & zero duplicates across all 300 events
        if level == "overview" and budget == 4000:
            collected: list[str] = []
            cur_off: int | None = 0
            pages = 0
            while cur_off is not None:
                pg = mcp_server.execute_expand(store, item_id=ep_id, level="overview", offset=cur_off, limit=4000)
                assert _wire_tokens(pg) <= 4000
                pages += 1
                assert pages <= 60, "Pagination did not converge!"
                batch_ids = [e["id"] for e in pg["record"]["events"]]
                collected.extend(batch_ids)
                if pg["has_more"]:
                    assert isinstance(pg["next_offset"], int) and pg["next_offset"] > cur_off
                    cur_off = pg["next_offset"]
                else:
                    assert pg["next_offset"] is None
                    cur_off = None
            assert collected == all_ids

        # Out-of-bounds offset & negative offset safety
        past_end = mcp_server.execute_expand(store, item_id=ep_id, level=level, offset=999, limit=budget)
        assert _wire_tokens(past_end) <= budget
        assert past_end["record"]["events"] == []
        assert past_end["returned_events"] == 0
        assert past_end["has_more"] is False
        assert past_end["next_offset"] is None

        neg_off = mcp_server.execute_expand(store, item_id=ep_id, level=level, offset=-10, limit=budget)
        assert neg_off["offset"] == 0
        assert _wire_tokens(neg_off) <= budget


def test_expand_episode_clamps_max_limit_and_handles_single_giant_event_without_stalling(
    tmp_path: Path,
) -> None:
    """Extreme `limit=999999` clamps <= 16,000 tokens; single huge event still advances `next_offset`."""
    with closing(HubStore(tmp_path / "hub_ep_edge")) as store:
        ep_id = "ep_giant_single"
        all_ids = _bulk_seed_episode(
            store,
            ep_id,
            count=20,
            body_factory=lambda i: f"第 {i} 条巨型正文：" + ("中文令牌压测内容细节与结构校验。" * 260),
        )

        # 1. Oversized limit=999999 MUST clamp to <= 16,000 tokens
        huge_lim = mcp_server.execute_expand(store, item_id=ep_id, level="raw", offset=0, limit=999_999)
        assert _wire_tokens(huge_lim) <= 16_000
        assert huge_lim["has_more"] is True

        # 2. Single event (~4,700 CJK tokens) under tight 1,000-token budget still returns 1 event and advances offset!
        tight = mcp_server.execute_expand(store, item_id=ep_id, level="raw", offset=0, limit=1000)
        assert _wire_tokens(tight) <= 1000
        assert tight["returned_events"] == 1
        assert tight["record"]["events"][0]["id"] == all_ids[0]
        assert tight["has_more"] is True
        assert tight["next_offset"] == 1

        # 3. `level="summary"` stays <= 500 even on large episode & never traps naive paginators
        summ = mcp_server.execute_expand(store, item_id=ep_id, level="summary", offset=0, limit=500)
        assert _wire_tokens(summ) <= 500
        assert summ["record"]["event_count"] == 20
        assert summ["has_more"] is False
        assert summ["next_offset"] is None
        assert summ["events_omitted"] is True
        assert summ["next_level"] == "overview"


# ---------------------------------------------------------------------------
# 3. `decision`, `memory`, & `markdown_card` Raw Fanout Cap (50 Verbose Sources)
# ---------------------------------------------------------------------------


def test_decision_and_memory_raw_fanout_50_verbose_sources_capped_and_paginated(tmp_path: Path) -> None:
    """50 verbose raw sources attached to a decision & memory stay strictly <= limit, paginate cleanly, preserve ev_ IDs."""
    with closing(HubStore(tmp_path / "hub_fanout_50")) as store:
        now = now_ms()
        ev_ids: list[str] = []
        for i in range(50):
            ev_id = f"ev_fan_{i:03d}"
            pii = " 联系 13900139000 secret.fan@example.com " if i % 10 == 0 else ""
            _ingest(
                store,
                ev_id,
                source="notes.obsidian",
                kind="note",
                t_start=now - (60 - i) * 60_000,
                title=f"来源文档 #{i:03d} · 架构决策支撑材料",
                text=(
                    f"证据 {i:03d} 详细正文：关于钴核引擎统一中文令牌预算与决策证据扇出裁剪的完整讨论记录。" * 12
                )
                + pii,
            )
            ev_ids.append(ev_id)

        batch = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "cobalt-engine",
                        "topic": "统一展开硬预算",
                        "statement": "所有 decision/memory 展开在 level=raw 模式下都必须受限在 wire token 预算内并支持分页。",
                        "evidence_ids": ev_ids,
                    }
                ],
                memories=[
                    {
                        "title": "记忆展开预算护栏",
                        "body": "支持 50+ 证据源的记忆卡片展开时必须保留 ev_ 标识并严格不超过预算。",
                        "kind": "preference",
                        "project": "cobalt-engine",
                        "evidence_ids": ev_ids,
                    }
                ],
            )
        )
        dec_id = batch["committed"]["decisions"][0]
        mem_id = batch["committed"]["memories"][0]

        # Confirm unbounded owner expand genuinely explodes > 25,000 tokens
        unbounded_dec = store.expand(dec_id, kind="decision", level="raw", agent=False)
        assert _wire_tokens(unbounded_dec) > 25_000

        mcp_compact = mcp_server.build_mcp_server(store, profile="compact")

        for item_id, kind in ((dec_id, "decision"), (mem_id, "memory")):
            for budget in (4000, 1200):
                async def _call(off: int, iid: str = item_id, b: int = budget) -> dict[str, Any]:
                    _, out = await mcp_compact.call_tool(
                        "expand_evidence",
                        {"id": iid, "level": "raw", "offset": off, "limit": b},
                    )
                    return out

                p1 = asyncio.run(_call(0))
                assert p1["kind"] == kind
                assert _wire_tokens(p1) <= budget, f"{kind} @ {budget} blew budget: {_wire_tokens(p1)}"
                assert p1["total_evidence"] == 50
                assert p1["has_more"] is True
                assert p1["returned_evidence"] == len(p1["record"]["evidence"]) >= 1
                assert p1["next_offset"] == p1["returned_evidence"]
                assert all(e["id"].startswith("ev_") for e in p1["record"]["evidence"])
                assert all(eid.startswith("ev_") for eid in p1["record"]["evidence_ids"])

                # Page 2 paginates cleanly with zero overlap
                p2 = asyncio.run(_call(p1["next_offset"]))
                assert _wire_tokens(p2) <= budget
                assert p2["offset"] == p1["next_offset"]
                ids1 = {e["id"] for e in p1["record"]["evidence"]}
                ids2 = {e["id"] for e in p2["record"]["evidence"]}
                assert ids1.isdisjoint(ids2)

                # Zero PII leaked
                for pg in (p1, p2):
                    dumped = json.dumps(pg, ensure_ascii=False)
                    assert "13900139000" not in dumped
                    assert "secret.fan@example.com" not in dumped

        # Also verify Markdown-first card with verbose evidence + extreme context_before=9999 stays <= budget
        ms = MarkdownMemoryStore(Path(store.data_dir) / "memory")
        card = ms.upsert_card(
            title="Markdown 卡片扇出压测",
            body="验证 Markdown 卡片展开附带多条长证据与超大上下文窗口时仍然严格遵守令牌上限。",
            kind="preference",
            project="cobalt-engine",
            evidence_ids=ev_ids[:10],
        )
        md_exp = mcp_server.execute_expand(
            store,
            item_id=card.id,
            limit=1200,
            context_before=9999,
            context_after=9999,
        )
        assert md_exp["kind"] == "markdown_card"
        assert _wire_tokens(md_exp) <= 1200
        assert "13900139000" not in json.dumps(md_exp, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 4. `get_evidence_context_window()` Clamping & Raw Expansion Budget
# ---------------------------------------------------------------------------


def test_context_window_extreme_bounds_clamped_and_raw_expand_budgeted(tmp_path: Path) -> None:
    """`context_before=9999`/`context_after=9999` MUST clamp to <=20 each side and stay <= limit tokens."""
    with closing(HubStore(tmp_path / "hub_ctx_clamp")) as store:
        ev_ids = _bulk_seed_episode(
            store,
            "ep_ctx_60",
            count=60,
            body_factory=lambda i: f"对话第 {i:02d} 轮：" + ("这是用于验证上下文窗口截断上限的真实中文对话语句。" * 10),
        )
        mid_id = ev_ids[30]

        win = store.get_evidence_context_window(mid_id, before=9999, after=9999, agent=True)
        # 20 prev + 1 cited + 20 next = 41 turns max!
        assert len(win["turns"]) == 41
        assert sum(1 for t in win["turns"] if t["role"] == "prev_context") == 20
        assert sum(1 for t in win["turns"] if t["role"] == "cited") == 1
        assert sum(1 for t in win["turns"] if t["role"] == "next_context") == 20

        # Zero-window fast path
        win_zero = store.get_evidence_context_window(mid_id, before=0, after=0, agent=True)
        assert len(win_zero["turns"]) == 1 and win_zero["turns"][0]["raw_id"] == mid_id

        # MCP `execute_expand` with extreme context_before/after stays strictly <= budget
        exp = mcp_server.execute_expand(
            store,
            item_id=mid_id,
            level="raw",
            limit=1000,
            context_before=9999,
            context_after=9999,
        )
        assert _wire_tokens(exp) <= 1000
        assert exp["record"]["id"] == mid_id

        # Huge CJK blob raw event: `full_content` preserves exact offset arithmetic while staying <= budget!
        huge_cjk = "".join(f"段落{k:04d}：中文长文档精确偏移分页验证内容。\n" for k in range(450))
        _ingest(store, "ev_huge_cjk_blob", title="巨型中文长文档", text=huge_cjk)
        b1 = mcp_server.execute_expand(store, item_id="ev_huge_cjk_blob", level="raw", offset=0, limit=1500)
        assert _wire_tokens(b1) <= 1500
        fc1 = b1["record"]["full_content"]
        assert fc1["has_more"] is True
        assert fc1["next_offset"] == fc1["offset"] + fc1["returned_chars"]
        assert fc1["returned_chars"] == len(fc1["text"]) > 0

        b2 = mcp_server.execute_expand(
            store, item_id="ev_huge_cjk_blob", level="raw", offset=fc1["next_offset"], limit=1500
        )
        assert _wire_tokens(b2) <= 1500
        fc2 = b2["record"]["full_content"]
        assert fc2["offset"] == fc1["next_offset"]
        assert huge_cjk.startswith(fc1["text"] + fc2["text"])


# ---------------------------------------------------------------------------
# 5. Privacy Blocking (`local_only` / `vault`), Determinism & Read-Only Safety
# ---------------------------------------------------------------------------


def test_privacy_blocking_determinism_and_readonly_byte_identity(tmp_path: Path) -> None:
    """`local_only`, `vault`, `vault.*` blocks remain 100% intact across all expand kinds & read-only DB is untouched."""
    hub_dir = tmp_path / "hub_priv_ro"
    with closing(HubStore(hub_dir)) as store:
        now = now_ms()
        # 1. Mixed episode: 20 shareable + 1 local_only -> whole episode MUST stay blocked!
        _bulk_seed_episode(store, "ep_mixed_priv", count=20)
        _ingest(store, "ev_mixed_local", source="im.chat", kind="message", title="私密", text="MIXED_EP_SECRET", tier="local_only")
        with store._tx(True) as conn:
            conn.execute("INSERT INTO episode_events (episode_id, raw_id) VALUES (?, ?)", ("ep_mixed_priv", "ev_mixed_local"))

        # 2. Vault & vault.fields records
        v1 = _ingest(store, "ev_vault_1", source="vault", kind="vault_receipt", title="Vault1", text="VAULT_SECRET_1", tier="redacted")
        v2 = _ingest(store, "ev_vault_2", source="vault.fields", kind="field", title="Vault2", text="VAULT_SECRET_2", tier="shareable")

        # 3. Decision & Memory where the 45th (tail, past page 1!) evidence ID is later revoked to local_only -> MUST STILL BLOCK!
        pub_ids = [
            _ingest(store, f"ev_pub_privchk_{i:02d}", t_start=now - (50 - i) * 1000, title=f"P{i}", text=f"Public {i}")["event"]["id"]
            for i in range(44)
        ]
        priv_tail = _ingest(store, "ev_priv_tail_45", t_start=now - 500, title="TailSecret", text="TAIL_SECRET_45", tier="shareable")["event"]["id"]
        batch = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "cobalt-engine",
                        "topic": "含尾部私密证据决策",
                        "statement": "不应被展开",
                        "evidence_ids": [*pub_ids, priv_tail],
                    }
                ],
                memories=[
                    {
                        "title": "含尾部私密证据记忆",
                        "body": "不应被展开",
                        "kind": "fact",
                        "project": "cobalt-engine",
                        "evidence_ids": [*pub_ids, priv_tail],
                    }
                ],
            )
        )
        priv_dec_id = batch["committed"]["decisions"][0]
        priv_mem_id = batch["committed"]["memories"][0]
        store.update_raw_privacy(priv_tail, "local_only")

        # 4. Clean shareable episode & decision for read-only & determinism checks
        _bulk_seed_episode(store, "ep_clean_ro", count=40)
        clean_batch = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "cobalt-engine",
                        "topic": "公开可读决策",
                        "statement": "可读且确定性",
                        "evidence_ids": pub_ids[:12],
                    }
                ],
            )
        )
        clean_dec_id = clean_batch["committed"]["decisions"][0]

        # All blocked targets raise HubStoreError in agent mode
        for blocked_id in (
            "ep_mixed_priv",
            "ev_mixed_local",
            "ev_vault_1",
            v1["episode_id"],
            "ev_vault_2",
            v2["episode_id"],
            priv_dec_id,
            priv_mem_id,
        ):
            with pytest.raises(HubStoreError):
                mcp_server.execute_expand(store, item_id=blocked_id, level="raw", offset=0, limit=4000)

    # Strict read-only DB byte-identity + determinism
    db_file = hub_dir / "hub.sqlite3"
    before_bytes = db_file.read_bytes()
    with closing(HubStore(hub_dir, read_only=True)) as ro_store:
        ep_a = mcp_server.execute_expand(ro_store, item_id="ep_clean_ro", level="overview", offset=0, limit=1500)
        ep_b = mcp_server.execute_expand(ro_store, item_id="ep_clean_ro", level="overview", offset=0, limit=1500)
        assert ep_a == ep_b
        assert _wire_tokens(ep_a) <= 1500

        dec_a = mcp_server.execute_expand(ro_store, item_id=clean_dec_id, level="raw", offset=0, limit=1500)
        dec_b = mcp_server.execute_expand(ro_store, item_id=clean_dec_id, level="raw", offset=0, limit=1500)
        assert dec_a == dec_b
        assert _wire_tokens(dec_a) <= 1500
    assert db_file.read_bytes() == before_bytes
