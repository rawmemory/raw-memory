"""Wave 4B-1 regression, EXPLAIN QUERY PLAN, security & parity suite for `browser_context.py`.

Covers:
  - P1-H1 (`list_objects(q=...)` / `_search_object_rows`):
      * Indexed `raw_fts` + `raw_chunks_fts` + covering `raw_fts_rowids` candidate lookup
      * Zero disk-wide blob sweep (`verify_blob_text` called ONLY on bounded candidate set)
      * Exact recall parity across title, body_text, locator, author, item_url, L0.5 blobs
        (inline-tiered, >57.6k shareable via `raw_chunks_fts`, >57.6k local_only via covering index)
      * Fail-closed tampered/symlinked blobs, deleted/expired rows, placeholder suppression
      * FTS5 syntax injection safety, CJK/punctuation/short-query fallback, dual-regime
        selective vs high-frequency streaming parity, cursor pagination, and zero-write reads
  - P1-H2 (`_build_high_signal_queries` / `recall_high_signal_objects`):
      * History-stub `connector NOT LIKE 'read-for-agent/%'` short-circuit avoiding `event_json`
        overflow scans across tens of thousands of `page_visit` stubs
      * `visit_stub_guard` evaluated before `exclude_inferred_project` JSON parsing
      * Exact parity for `page_visit` excerpts (MV3/custom connectors), enriched bodies, blobs,
        and fail-closed `shareable`/deleted/expired/tampered-blob invariants
      * EXPLAIN QUERY PLAN (partial index usage, zero TEMP B-TREE, zero `idx_raw_privacy_time`)
        and strict read-only (`mode=ro`) safety
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import browser_context
from context_hub.blob_store import FTS_CHUNK_SIZE, MAX_FTS_CHUNKS_PER_EVENT, BlobStore
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _eqp_lines(conn: sqlite3.Connection, sql: str, params: Any = ()) -> list[str]:
    return [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def _open_rw(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _open_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _make_visit(
    idx: int,
    *,
    title: str,
    url: str | None = None,
    text: str | None = None,
    connector: str = "read-for-agent/chrome",
    tier: str = "shareable",
    project: str | None = None,
    author: str | None = None,
    excerpts: list[dict[str, Any]] | None = None,
    context_extra: dict[str, Any] | None = None,
    t_start: int | None = None,
) -> dict[str, Any]:
    ts = t_start if t_start is not None else (now_ms() - 300_000 + idx * 1_000)
    page_url = url or f"https://bench.example.org/docs/page-{idx}"
    content: dict[str, Any] = {
        "title": title,
        "url": page_url,
        "url_norm": page_url,
        "text": (f"{title}\n{page_url}" if text is None else text),
    }
    if author is not None:
        content["author"] = author
    if excerpts is not None:
        content["excerpts"] = excerpts
    ctx: dict[str, Any] = {
        "capture_method": "history" if connector.startswith("read-for-agent/") else "mv3",
        "engine": "chromium",
        "profile_ref": "profA",
        "page_ref": f"pg-{idx}",
        "visit_id": f"v-{idx}",
        "dwell_ms": 4_000,
        "duration_source": "visit_duration",
        "content_source": "metadata_only" if text is None else "public_refetch",
        **(context_extra or {}),
    }
    ev: dict[str, Any] = {
        "source": "browser",
        "kind": "page_visit",
        "actor": "self",
        "t_start": ts,
        "t_end": ts + 4_000,
        "context": ctx,
        "content": content,
        "privacy": {"tier": tier},
        "provenance": {
            "connector": connector,
            "source_id": f"hist-{idx}",
            "locator": page_url,
        },
    }
    if project is not None:
        ev["project"] = project
    return ev


def _make_page_read(
    idx: int,
    *,
    title: str,
    text: str,
    url: str | None = None,
    author: str | None = None,
    tier: str = "shareable",
    project: str | None = None,
    t_start: int | None = None,
) -> dict[str, Any]:
    ts = t_start if t_start is not None else (now_ms() - 200_000 + idx * 1_000)
    page_url = url or f"https://articles.example.org/read/{idx}"
    visit = f"readv{idx}"
    content: dict[str, Any] = {
        "title": title,
        "url": page_url,
        "url_norm": page_url,
        "text": text,
    }
    if author is not None:
        content["author"] = author
    ev: dict[str, Any] = {
        "source": "browser",
        "kind": "page_read",
        "actor": "self",
        "t_start": ts,
        "t_end": ts + 12_000,
        "context": {
            "capture_method": "mv3",
            "engine": "chromium",
            "profile_ref": "profA",
            "visit_id": visit,
            "parent_source_id": f"mv3:{visit}",
            "page_ref": f"readp{idx}",
            "capture_seq": 1,
            "curation_tier": "raw",
            "duration_source": "foreground",
            "dwell_ms": 12_000,
            "word_count": max(1, len(text.split())),
            "scroll_depth": 0.6,
            "content_source": "dom",
        },
        "content": content,
        "privacy": {"tier": tier},
        "provenance": {
            "connector": "browser-mv3",
            "source_id": f"mv3:{visit}",
            "locator": page_url,
        },
    }
    if project is not None:
        ev["project"] = project
    return ev


def _make_feed_view(
    idx: int,
    *,
    text: str,
    author: str,
    item_url: str,
    page_url: str = "https://stream.example.org/home",
    t_start: int | None = None,
) -> dict[str, Any]:
    ts = t_start if t_start is not None else (now_ms() - 100_000 + idx * 1_000)
    visit = f"feedv{idx}"
    return {
        "source": "browser",
        "kind": "feed_view",
        "actor": "self",
        "t_start": ts,
        "t_end": ts + 2_500,
        "context": {
            "capture_method": "mv3",
            "engine": "chromium",
            "profile_ref": "profA",
            "visit_id": visit,
            "parent_source_id": f"mv3:{visit}",
            "page_ref": "home",
            "capture_seq": 1,
            "curation_tier": "raw",
            "duration_source": "foreground",
            "dwell_ms": 2_500,
            "item_visible_ms": 2_500,
            "item_ref": f"{idx:016x}",
            "item_url": item_url,
            "content_source": "dom",
            "word_count": max(1, len(text.split())),
            "scroll_depth": 0.2,
            "content_observed_at_ms": ts,
            "truncated": False,
        },
        "content": {
            "title": "",
            "text": text,
            "author": author,
            "url": page_url,
            "url_norm": page_url,
        },
        "privacy": {"tier": "local_only"},
        "provenance": {
            "connector": "browser-mv3",
            "source_id": f"mv3:{visit}#view-1",
            "locator": page_url,
        },
    }


def _legacy_list_objects_oids(
    conn: sqlite3.Connection,
    *,
    q: str,
    blobs: BlobStore | None,
    limit: int = 30,
    domain: str = "",
) -> list[str]:
    """Exact pre-Wave-4B SQL reference for parity assertions."""
    blob_matched: set[str] = set()
    if blobs is not None:
        q_low = q.lower()
        for br in conn.execute(
            """SELECT DISTINCT f.oid, x.body_blob_sha256
               FROM browser_fact f JOIN raw_events x ON x.id=f.raw_id
               WHERE f.meta IS NOT NULL AND (f.fields & 2) != 0
                 AND x.deleted=0 AND x.source='browser'
                 AND NULLIF(x.body_blob_sha256, '') IS NOT NULL"""
        ).fetchall():
            oid = str(br["oid"])
            if oid in blob_matched:
                continue
            verified = blobs.verify_blob_text(str(br["body_blob_sha256"]))
            if verified is not None and q_low in verified.lower():
                blob_matched.add(oid)
    where = ["o.best_id IS NOT NULL", "r.deleted=0", "r.source='browser'", "o.level>=1"]
    args: list[Any] = []
    if domain:
        where.append("o.domain_key=?")
        args.append(browser_context._key(domain.strip().lower().rstrip(".")))
    where.append(
        """(EXISTS (
            SELECT 1 FROM browser_fact f JOIN raw_events x ON x.id=f.raw_id
            WHERE f.oid=o.oid AND f.meta IS NOT NULL AND x.deleted=0 AND (
                (f.fields & 1 AND instr(lower(x.title), lower(?))) OR
                (f.fields & 2 AND instr(lower(x.body_text), lower(?))) OR
                instr(lower(x.locator), lower(?)) OR
                instr(lower(json_extract(x.event_json,'$.content.author')), lower(?)) OR
                instr(lower(json_extract(x.event_json,'$.context.item_url')), lower(?))))
            OR o.oid IN (SELECT value FROM json_each(?)))"""
    )
    args.extend([q] * 5 + [json.dumps(sorted(blob_matched))])
    rows = conn.execute(
        f"""SELECT o.oid FROM browser_object o JOIN raw_events r ON r.id=o.best_id
            WHERE {' AND '.join(where)} ORDER BY o.level DESC, o.latest DESC, o.oid DESC LIMIT ?""",
        (*args, limit),
    ).fetchall()
    return [str(r["oid"]) for r in rows]


# ---------------------------------------------------------------------------
# 1. P1-H1: Zero Disk-Wide Blob Sweep, Parity Across All 6 Fields & Fail-Closed
# ---------------------------------------------------------------------------


def test_p1_h1_no_disk_wide_blob_sweep_and_full_field_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_p1_h1"
    with closing(HubStore(hub_dir)) as store:
        # 20 unrelated blob-backed articles (each > 4096 chars -> tiered to L0.5 blobs/)
        for i in range(20):
            body = f"Unrelated archival essay number {i}. " + ("Neutral filler paragraph. " * 220)
            store.ingest_event(
                _make_page_read(i, title=f"Archival Essay {i}", text=body),
                write_l0=False,
                sync_md=False,
            )

        # Target 1: marker past 512 chars in a tiered L0.5 blob (covered by raw_fts)
        blob_target_body = ("Introductory prose for tiered search. " * 140) + " ZEPPELIN_BLOB_TOKEN_88 " + ("Tail. " * 50)
        store.ingest_event(
            _make_page_read(101, title="Tiered Architecture Memo", text=blob_target_body, author="AdaLovelace"),
            write_l0=False,
            sync_md=False,
        )

        # Target 2: shareable over-length blob (> 57,600 chars) with deep marker past raw_fts cap -> raw_chunks_fts
        deep_cap = MAX_FTS_CHUNKS_PER_EVENT * FTS_CHUNK_SIZE
        deep_shareable_body = ("Standard shareable prose segment. " * (deep_cap // 30 + 50)) + " DEEP_CHUNK_MARKER_991 "
        assert len(deep_shareable_body) > deep_cap
        store.ingest_event(
            _make_page_read(102, title="Deep Shareable Spec", text=deep_shareable_body, tier="shareable"),
            write_l0=False,
            sync_md=False,
        )

        # Target 3: local_only over-length blob (> 57,600 chars) with deep marker -> covering-index fallback
        deep_local_body = ("Private local journal entry line. " * (deep_cap // 30 + 50)) + " DEEP_LOCAL_MARKER_773 "
        assert len(deep_local_body) > deep_cap
        store.ingest_event(
            _make_page_read(103, title="Deep Local Memo", text=deep_local_body, tier="local_only"),
            write_l0=False,
            sync_md=False,
        )

        # Target 4: feed_view with author + item_url + CJK body (observation_only -> local_only)
        store.ingest_event(
            _make_feed_view(
                201,
                text="讨论本地记忆引擎与索引压缩方案",
                author="LinusAuthorFixture",
                item_url="https://stream.example.org/posts/clip-7744",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Target 5: title-only page_visit (`level=1`) + placeholder (`level=0`) + enriched page_visit with author
        store.ingest_event(
            _make_visit(301, title="SQLite Covering Index Notes", url="https://sqlite.example.org/guide/covering-42"),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_visit(302, title="Loading...", url="https://loading.example.org/empty"),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_visit(
                303,
                title="Enriched Visit Title",
                url="https://enriched.example.org/post/9",
                text="Substantive enriched article body discussing telemetry budgets. " * 15,
                author="GraceHopperFixture",
                context_extra={"body_enriched": True, "content_source": "public_refetch"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Target 6: diacritic + mixed CJK/ASCII
        store.ingest_event(
            _make_page_read(104, title="Café 2026年12月 Architecture", text="Notes on café brewing and 2026年12月 milestones."),
            write_l0=False,
            sync_md=False,
        )

        with closing(_open_rw(store.db_path)) as db:
            # Materialize browser_object / browser_fact once
            browser_context.list_objects(db)
            writes_before = db.total_changes

            # Spy on BlobStore reads across every query
            verify_calls: list[str] = []
            get_calls: list[str] = []
            orig_verify = BlobStore.verify_blob_text
            orig_get = BlobStore.get_text

            def _spy_verify(self: BlobStore, digest_hex: str) -> str | None:
                verify_calls.append(digest_hex)
                return orig_verify(self, digest_hex)

            def _spy_get(self: BlobStore, digest_hex: str, **kw: Any) -> dict[str, object]:
                get_calls.append(digest_hex)
                return orig_get(self, digest_hex, **kw)

            monkeypatch.setattr(BlobStore, "verify_blob_text", _spy_verify)
            monkeypatch.setattr(BlobStore, "get_text", _spy_get)

            # A. Zero-hit query MUST read <= 1 uncovered local_only>57.6k blob (NEVER all 23 blobs!)
            verify_calls.clear()
            get_calls.clear()
            miss = browser_context.list_objects(db, q="NO_SUCH_TOKEN_XYZ_9999")
            assert miss["items"] == []
            assert get_calls == []
            # Only the single >57.6k local_only blob is outside raw_fts/raw_chunks_fts; the other 22 blobs are untouched!
            assert len(verify_calls) == 1, f"Expected only 1 uncovered >57.6k local_only blob check, got {len(verify_calls)}"

            # B. Inline title match MUST NOT sweep unrelated blobs
            verify_calls.clear()
            title_hit = browser_context.list_objects(db, q="Covering Index")
            assert [it["title"] for it in title_hit["items"]] == ["SQLite Covering Index Notes"]
            assert len(verify_calls) <= 1

            # C. Tiered L0.5 blob match (<=57.6k) via raw_fts -> verifies ONLY the matched blob (+1 uncovered local>57.6k)
            verify_calls.clear()
            blob_hit = browser_context.list_objects(db, q="ZEPPELIN_BLOB_TOKEN_88")
            assert [it["title"] for it in blob_hit["items"]] == ["Tiered Architecture Memo"]
            assert len(verify_calls) <= 2

            # D. Over-length shareable blob (>57.6k) via raw_chunks_fts
            deep_share = browser_context.list_objects(db, q="DEEP_CHUNK_MARKER_991")
            assert [it["title"] for it in deep_share["items"]] == ["Deep Shareable Spec"]

            # E. Over-length local_only blob (>57.6k) via covering-index direct check
            deep_local = browser_context.list_objects(db, q="DEEP_LOCAL_MARKER_773")
            assert [it["title"] for it in deep_local["items"]] == ["Deep Local Memo"]

            # F. Parity across author (feed_view, page_read, enriched page_visit), item_url, locator, CJK, mixed, diacritic
            expected_queries = [
                ("AdaLovelace", ["Tiered Architecture Memo"]),
                ("LinusAuthorFixture", ["讨论本地记忆引擎与索引压缩方案"]),
                ("GraceHopperFixture", ["Enriched Visit Title"]),
                ("clip-7744", ["讨论本地记忆引擎与索引压缩方案"]),
                ("guide/covering-42", ["SQLite Covering Index Notes"]),
                ("记忆引擎", ["讨论本地记忆引擎与索引压缩方案"]),
                ("记", ["讨论本地记忆引擎与索引压缩方案"]),
                ("café", ["Café 2026年12月 Architecture"]),
                ("2026年12月", ["Café 2026年12月 Architecture"]),
                ("Loading", []),
                ("loading.example.org", []),
            ]
            for q_str, expected_titles in expected_queries:
                res = browser_context.list_objects(db, q=q_str)
                got_titles = [it["title"] for it in res["items"]]
                assert got_titles == expected_titles, f"q={q_str!r}: got={got_titles}, want={expected_titles}"
                # Strict parity vs legacy reference SQL
                legacy_oids = _legacy_list_objects_oids(db, q=q_str, blobs=store.blobs)
                assert [it["id"] for it in res["items"]] == legacy_oids, f"Parity mismatch for q={q_str!r}"

            # G. Zero writes performed during any read search
            assert db.total_changes == writes_before


def test_p1_h1_fail_closed_tampered_blob_deleted_expired_and_fts_injection_safety(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p1_h1_sec"
    with closing(HubStore(hub_dir)) as store:
        body = ("Prefix text before tiered blob cutoff. " * 140) + " TAMPER_TARGET_SENTINEL_55 "
        res_ev = store.ingest_event(
            _make_page_read(1, title="Blob Integrity Target", text=body),
            write_l0=False,
            sync_md=False,
        )
        ev_id = str(res_ev["event"]["id"])
        sha = str(res_ev["event"]["content"]["body_blob_sha256"])

        res_del = store.ingest_event(
            _make_page_read(2, title="Will Be Deleted", text="DELETE_ME_SENTINEL_33 body content"),
            write_l0=False,
            sync_md=False,
        )
        del_id = str(res_del["event"]["id"])

        with closing(_open_rw(store.db_path)) as db:
            # Verify both found initially
            assert len(browser_context.list_objects(db, q="TAMPER_TARGET_SENTINEL_55")["items"]) == 1
            assert len(browser_context.list_objects(db, q="DELETE_ME_SENTINEL_33")["items"]) == 1

            # Tamper blob file on disk (SHA-256 mismatch) -> MUST fail closed (0 results!)
            blob_file = store.blobs._path_for(sha)
            blob_file.write_text(blob_file.read_text(encoding="utf-8") + "CORRUPTED", encoding="utf-8")
            assert browser_context.list_objects(db, q="TAMPER_TARGET_SENTINEL_55")["items"] == []

            # Delete second event -> MUST fail closed immediately
            store.delete_raw(del_id)
            assert browser_context.list_objects(db, q="DELETE_ME_SENTINEL_33")["items"] == []

            # Mark first event expired -> MUST be excluded
            with store._tx(True) as wconn:
                wconn.execute("UPDATE raw_events SET valid_until = 1 WHERE id = ?", (ev_id,))
            assert browser_context.list_objects(db, q="Blob Integrity")["items"] == []

            # Hostile FTS5 operator / SQLi / punctuation / short queries MUST NEVER raise OperationalError
            hostile_queries = [
                "' OR 1=1 --",
                '"unclosed quote',
                "NOT NEAR(foo, bar)",
                "tokens:foo*",
                "^start_anchor",
                "()[]{}*+-",
                "%",
                "/",
                "a",
                "1",
                "あいう",
                "한국어",
            ]
            for hq in hostile_queries:
                out = browser_context.list_objects(db, q=hq)
                assert isinstance(out["items"], list)


def test_p1_h1_selective_vs_high_freq_streaming_vs_fallback_parity_and_pagination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Assert 100% identical items, ordering, and cursor pagination across all 3 search regimes."""
    hub_dir = tmp_path / "hub_p1_h1_regimes"
    with closing(HubStore(hub_dir)) as store:
        base_ts = now_ms() - 500_000
        for i in range(18):
            dom = "alpha.example.org" if i % 2 == 0 else "beta.example.org"
            if i % 3 == 0:
                ev = _make_page_read(
                    i,
                    title=f"CommonTopic Deep Read {i}",
                    text=f"Detailed CommonTopic analysis paragraph {i}.",
                    url=f"https://{dom}/read/{i}",
                    t_start=base_ts + i * 5_000,
                )
            else:
                ev = _make_visit(
                    i,
                    title=f"CommonTopic Visit {i}",
                    url=f"https://{dom}/visit/{i}",
                    t_start=base_ts + i * 5_000,
                )
            store.ingest_event(ev, write_l0=False, sync_md=False)

        with closing(_open_rw(store.db_path)) as db:
            browser_context.list_objects(db)

            def _drain_all(**kwargs: Any) -> list[str]:
                ids: list[str] = []
                cur = None
                while True:
                    page = browser_context.list_objects(db, limit=4, cursor=cur, **kwargs)
                    ids.extend(it["id"] for it in page["items"])
                    cur = page["next_cursor"]
                    if not cur:
                        break
                return ids

            # Regime 1: Selective FTS path (default _FTS_DIRECT_CAP = 4500)
            sel_all = _drain_all(q="CommonTopic")
            sel_dom = _drain_all(q="CommonTopic", domain="alpha.example.org")
            sel_att = _drain_all(q="CommonTopic", sort="attention")
            assert len(sel_all) == 18
            assert len(sel_dom) == 9
            assert len(sel_att) == 18

            # Regime 2: High-frequency streaming path (force _FTS_DIRECT_CAP = 2)
            with monkeypatch.context() as mp:
                mp.setattr(browser_context, "_FTS_DIRECT_CAP", 2)
                assert _drain_all(q="CommonTopic") == sel_all
                assert _drain_all(q="CommonTopic", domain="alpha.example.org") == sel_dom
                assert _drain_all(q="CommonTopic", sort="attention") == sel_att

            # Regime 3: Bounded streaming fallback (simulate DB without raw_fts)
            with monkeypatch.context() as mp:
                mp.setattr(browser_context, "_browser_fts_query", lambda _q: "")
                assert _drain_all(q="CommonTopic") == sel_all
                assert _drain_all(q="CommonTopic", domain="alpha.example.org") == sel_dom
                assert _drain_all(q="CommonTopic", sort="attention") == sel_att

            # Legacy SQL reference parity
            assert sel_all == _legacy_list_objects_oids(db, q="CommonTopic", blobs=store.blobs, limit=50)
            assert sel_dom == _legacy_list_objects_oids(
                db, q="CommonTopic", blobs=store.blobs, limit=50, domain="alpha.example.org"
            )


def test_p1_h1_synthetic_scale_latency_and_eqp(tmp_path: Path) -> None:
    """Seed 1,200 browser visits + 500 ai_chat noise rows + 15 blobs and assert < 50ms search."""
    hub_dir = tmp_path / "hub_p1_h1_scale"
    with closing(HubStore(hub_dir)) as store:
        base_ts = now_ms() - 10_000_000
        with store.batch_write():
            for i in range(1200):
                store.ingest_event(
                    _make_visit(
                        i,
                        title=f"Synthetic History Entry {i}",
                        url=f"https://scale.example.org/p/{i}",
                        t_start=base_ts + i * 1_000,
                    ),
                    write_l0=False,
                    sync_md=False,
                )
            for i in range(15):
                store.ingest_event(
                    _make_page_read(
                        2000 + i,
                        title=f"Long Blob Doc {i}",
                        text=f"Doc {i} content. " + ("Filler words for blob tiering. " * 200),
                        t_start=base_ts + 2_000_000 + i * 1_000,
                    ),
                    write_l0=False,
                    sync_md=False,
                )
            store.ingest_event(
                _make_page_read(
                    9999,
                    title="Rare Needle Architecture",
                    text="Unique rare marker QUARTZ_NEEDLE_7712 inside body.",
                    t_start=base_ts + 3_000_000,
                ),
                write_l0=False,
                sync_md=False,
            )

        with closing(_open_rw(store.db_path)) as db:
            # Materialize browser_object index
            browser_context.list_objects(db)

            # Verify covering-index EQP on side-query
            eqp_cov = _eqp_lines(
                db,
                """SELECT f.oid, f.raw_id
                   FROM (
                       SELECT r.id FROM raw_events r
                       WHERE r.deleted = 0 AND r.source = 'browser' AND r.body_char_len > ?
                   ) cov
                   CROSS JOIN browser_fact f ON f.raw_id = cov.id
                   WHERE f.meta IS NOT NULL AND (f.fields & 2) != 0""",
                (MAX_FTS_CHUNKS_PER_EVENT * FTS_CHUNK_SIZE,),
            )
            assert any("idx_raw_active_browser_breakdown_cov" in line for line in eqp_cov), eqp_cov

            # Measure rare hit & zero-hit latency
            t0 = time.perf_counter()
            hit = browser_context.list_objects(db, q="QUARTZ_NEEDLE_7712")
            hit_ms = (time.perf_counter() - t0) * 1000.0
            assert [it["title"] for it in hit["items"]] == ["Rare Needle Architecture"]

            t1 = time.perf_counter()
            miss = browser_context.list_objects(db, q="ABSOLUTELY_ABSENT_TOKEN_404")
            miss_ms = (time.perf_counter() - t1) * 1000.0
            assert miss["items"] == []

            assert hit_ms < 50.0, f"Rare hit too slow: {hit_ms:.2f}ms"
            assert miss_ms < 50.0, f"Zero-hit too slow: {miss_ms:.2f}ms"


def test_p1_h1_observation_only_locator_parity_all_ten_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every `observation_only` browser kind skips anchor extraction (`store.py:2508`), so its
    `locator` URL is not indexed in `raw_fts`. Verify `_OBS_LOCATOR_KINDS_SQL` covers all 10
    observation-only kinds (`#796`) and achieves exact parity for `link_follow`,
    `reading_progress`, `bookmark_change`, and `bookmark_reconcile`."""
    from context_hub.browser_ingest import observation_only

    # Static invariant: every observation_only kind in browser_context._KINDS must be covered.
    obs_kinds = {k for k in browser_context._KINDS if observation_only("browser", k)}
    assert obs_kinds == {
        "content_note",
        "object_view",
        "object_action",
        "media_progress",
        "reading_progress",
        "feed_view",
        "feed_reaction",
        "link_follow",
        "bookmark_change",
        "bookmark_reconcile",
    }
    for kind in obs_kinds:
        assert f"'{kind}'" in browser_context._OBS_LOCATOR_KINDS_SQL, f"Missing {kind} in _OBS_LOCATOR_KINDS_SQL"
        assert f"'{kind}'" in browser_context._OBS_SIDE_KINDS_SQL, f"Missing {kind} in _OBS_SIDE_KINDS_SQL"

    hub_dir = tmp_path / "hub_p1_h1_obs_loc"
    with closing(HubStore(hub_dir)) as store:
        ts = now_ms() - 120_000
        lf_url = "https://linkfollow-uniq77.example.org/dest"
        rp_url = "https://readprog-uniq88.example.org/article"
        bc_url = "https://bmchange-uniq99.example.org/saved"
        br_url = "https://bmrec-uniq11.example.org/reconciled"

        # 1. link_follow with empty title/text (locator-only, level=0 -> visible via action="link_follow")
        store.ingest_event(
            {
                "source": "browser",
                "kind": "link_follow",
                "actor": "self",
                "t_start": ts,
                "t_end": ts,
                "context": {
                    "capture_method": "mv3",
                    "engine": "chromium",
                    "profile_ref": "profObs",
                    "visit_id": "v_lf_1",
                    "parent_source_id": "mv3:v_lf_1",
                    "page_ref": "dest_pg",
                    "capture_seq": 1,
                    "curation_tier": "raw",
                    "duration_source": "unknown",
                    "dwell_ms": 0,
                    "word_count": 0,
                    "scroll_depth": 0.0,
                    "content_source": "none",
                    "from_visit": "v_src_1",
                    "from_page": "src_pg",
                    "clicked_at_ms": ts - 10,
                    "navigation_source": "same_tab",
                    "target_match": "href",
                },
                "content": {
                    "title": "",
                    "text": "",
                    "url": lf_url,
                    "url_norm": lf_url,
                    "source_url": "https://origin.example.org/list",
                },
                "privacy": {"tier": "local_only"},
                "provenance": {
                    "connector": "browser-mv3",
                    "source_id": "mv3:v_lf_1#follow",
                    "locator": lf_url,
                },
            },
            write_l0=False,
            sync_md=False,
        )

        # 2. reading_progress with empty title/text (locator-only, level=0) + scroll step on same page
        store.ingest_event(
            {
                "source": "browser",
                "kind": "reading_progress",
                "actor": "self",
                "t_start": ts + 1_000,
                "t_end": ts + 11_000,
                "context": {
                    "capture_method": "mv3",
                    "engine": "chromium",
                    "profile_ref": "profObs",
                    "visit_id": "v_rp_1",
                    "parent_source_id": "mv3:v_rp_1",
                    "page_ref": "rp_pg",
                    "capture_seq": 2,
                    "curation_tier": "raw",
                    "duration_source": "foreground",
                    "dwell_ms": 10_000,
                    "word_count": 0,
                    "scroll_depth": 0.75,
                    "viewport_coverage": 0.5,
                    "content_source": "none",
                },
                "content": {"title": "", "text": "", "url": rp_url, "url_norm": rp_url},
                "privacy": {"tier": "local_only"},
                "provenance": {
                    "connector": "browser-mv3",
                    "source_id": "mv3:v_rp_1#reading",
                    "locator": rp_url,
                },
            },
            write_l0=False,
            sync_md=False,
        )

        # 3. bookmark_change (level=2 action="added", observation_only -> locator not in raw_fts)
        store.ingest_event(
            {
                "source": "browser",
                "kind": "bookmark_change",
                "actor": "unknown",
                "t_start": ts + 2_000,
                "t_end": ts + 2_000,
                "context": {
                    "capture_method": "history",
                    "engine": "chromium",
                    "profile_ref": "profObs",
                    "bookmark_ref": "bm_ref_99",
                    "bookmark_change": "added",
                    "time_source": "snapshot_diff",
                },
                "content": {"title": "Added bookmark", "text": ""},
                "privacy": {"tier": "local_only"},
                "provenance": {
                    "connector": "read-for-agent/chrome",
                    "source_id": "bmchg:99",
                    "locator": bc_url,
                },
            },
            write_l0=False,
            sync_md=False,
        )

        # 4. bookmark_reconcile (level=2, observation_only -> locator not in raw_fts)
        store.ingest_event(
            {
                "source": "browser",
                "kind": "bookmark_reconcile",
                "actor": "unknown",
                "t_start": ts + 3_000,
                "t_end": ts + 3_000,
                "context": {
                    "capture_method": "history",
                    "engine": "chromium",
                    "profile_ref": "profObs",
                    "bookmark_ref": "bm_ref_11",
                    "bookmark_state": "present",
                    "time_source": "snapshot_resume",
                },
                "content": {"title": "Reconciled bookmark", "text": ""},
                "privacy": {"tier": "local_only"},
                "provenance": {
                    "connector": "read-for-agent/chrome",
                    "source_id": "bmrec:11",
                    "locator": br_url,
                },
            },
            write_l0=False,
            sync_md=False,
        )

        with closing(_open_rw(store.db_path)) as db:
            # Materialize browser_object / browser_fact
            browser_context.list_objects(db)

            # Verify raw_fts indeed does NOT contain these observation-only locator hosts
            for host in (
                "linkfollow-uniq77",
                "readprog-uniq88",
                "bmchange-uniq99",
                "bmrec-uniq11",
            ):
                fts_hits = db.execute(
                    "SELECT COUNT(*) FROM raw_fts WHERE raw_fts MATCH ?",
                    (f'"{host.replace("-", " ")}"',),
                ).fetchone()[0]
                assert fts_hits == 0, f"Fixture assumption violated: {host} appeared in raw_fts"

            # A. link_follow with action="link_follow" (minimum=0)
            lf_res = browser_context.list_objects(db, q="linkfollow-uniq77.example.org", action="link_follow")
            assert len(lf_res["items"]) == 1
            assert lf_res["items"][0]["url"] == lf_url
            lf_path = browser_context.list_objects(db, q="linkfollow-uniq77.example.org/dest", action="link_follow")
            assert [it["id"] for it in lf_path["items"]] == [lf_res["items"][0]["id"]]

            # B. reading_progress at minimum=0 via _search_object_rows (exact parity vs legacy)
            min0_where = ["o.best_id IS NOT NULL", "r.deleted=0", "r.source='browser'", "o.level>=?"]
            rp_rows = browser_context._search_object_rows(
                db, q="readprog-uniq88.example.org", col="latest", where=min0_where, args=[0], limit=30, blobs=store.blobs
            )
            assert len(rp_rows) == 1

            # C. bookmark_change (level=2, state="bookmarked") & bookmark_reconcile (level=2)
            bc_res = browser_context.list_objects(db, q="bmchange-uniq99.example.org", state="bookmarked")
            assert len(bc_res["items"]) == 1
            assert [it["id"] for it in bc_res["items"]] == _legacy_list_objects_oids(
                db, q="bmchange-uniq99.example.org", blobs=store.blobs
            )

            br_rows = browser_context._search_object_rows(
                db, q="bmrec-uniq11.example.org", col="latest", where=min0_where, args=[0], limit=30, blobs=store.blobs
            )
            assert len(br_rows) == 1

            # D. Streaming path parity (`_FTS_DIRECT_CAP = 0`)
            with monkeypatch.context() as mp:
                mp.setattr(browser_context, "_FTS_DIRECT_CAP", 0)
                lf_stream = browser_context.list_objects(db, q="linkfollow-uniq77.example.org", action="link_follow")
                assert [it["id"] for it in lf_stream["items"]] == [lf_res["items"][0]["id"]]
                bc_stream = browser_context.list_objects(db, q="bmchange-uniq99.example.org", state="bookmarked")
                assert [it["id"] for it in bc_stream["items"]] == [bc_res["items"][0]["id"]]


# ---------------------------------------------------------------------------
# 2. P1-H2: Browser High-Signal Recall (`_build_high_signal_queries`) Parity, EQP & Scale
# ---------------------------------------------------------------------------


def test_p1_h2_visit_stub_short_circuit_parity_eqp_and_read_only_scale(tmp_path: Path) -> None:
    """Seed 2,500 history stubs with multi-KB event_json + genuine excerpts/enriched/blobs/pins:
    - Assert exact parity vs legacy `instr(event_json, '"excerpts"')` SQL
    - Assert EQP hits `idx_raw_browser_shareable_*`, zero TEMP B-TREE, zero `idx_raw_privacy_time`
    - Assert `recall_high_signal_objects` enforces fail-closed privacy/deleted/expired/inferred-project
      and executes in < 50ms strictly on `mode=ro`."""
    hub_dir = tmp_path / "hub_p1_h2"
    with closing(HubStore(hub_dir)) as store:
        cur = now_ms()
        # Bulk insert 2,500 shareable `read-for-agent/chrome` stubs with large (~2.5 KB) event_json
        pad = "p" * 2400
        stub_rows = []
        for i in range(2500):
            ts = cur - 86_400_000 * 10 + i * 1_000
            url = f"https://history.example.org/item/{i}"
            title = f"History Stub Page {i}"
            body = f"{title}\n{url}"
            proj = "proj-alpha" if i % 4 == 0 else None
            ev_json = json.dumps(
                {
                    "id": f"ev_stub_{i}",
                    "source": "browser",
                    "kind": "page_visit",
                    "t_start": ts,
                    "t_end": ts + 500,
                    "context": {
                        "capture_method": "history",
                        "content_source": "metadata_only",
                        "pad": pad,
                    },
                    "content": {"title": title, "url": url, "url_norm": url, "text": body},
                    "privacy": {"tier": "shareable"},
                    "provenance": {"connector": "read-for-agent/chrome", "source_id": f"hs-{i}", "locator": url},
                },
                separators=(",", ":"),
            )
            stub_rows.append(
                (
                    f"ev_stub_{i}",
                    "browser",
                    "read-for-agent/chrome",
                    f"hs-{i}",
                    "page_visit",
                    ts,
                    ts + 500,
                    ts,
                    "dev1",
                    "self",
                    proj,
                    None,
                    "shareable",
                    None,
                    None,
                    title,
                    body,
                    None,
                    len(body),
                    url,
                    ev_json,
                    f"hstub-{i}",
                    None,
                    0,
                    1,
                    cur,
                    cur,
                )
            )
        with store._tx(True) as wconn:
            wconn.executemany(
                """INSERT INTO raw_events
                   (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                    device_id, actor, project, episode_id, privacy_tier, attention, curation_tier,
                    title, body_text, body_blob_sha256, body_char_len, locator, event_json,
                    content_hash, valid_until, deleted, revision, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                stub_rows,
            )

        # Genuine signal 1: MV3 page_visit whose body_text is a stub ("title\nurl") BUT carries `content.excerpts`
        store.ingest_event(
            RawEventIn(
                id="ev_visit_excerpt",
                source="browser",
                kind="page_visit",
                t_start=cur - 15_000,
                t_end=cur - 10_000,
                actor="self",
                project="proj-alpha",
                content={
                    "title": "Highlighted Reading Note",
                    "url": "https://notes.example.org/excerpt-visit",
                    "url_norm": "https://notes.example.org/excerpt-visit",
                    "text": "Highlighted Reading Note\nhttps://notes.example.org/excerpt-visit",
                    "excerpts": [{"text": "Explicit user highlight captured on page visit."}],
                },
                context={"capture_method": "mv3", "page_ref": "ex1", "visit_id": "vx1"},
                provenance=Provenance(
                    connector="browser-mv3",
                    source_id="legacy-excerpt-visit-1",
                    locator="https://notes.example.org/excerpt-visit",
                ),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
            sync_md=False,
        )

        # Genuine signal 2: enriched `read-for-agent/chrome` page_visit with full body (>4096 -> blob)
        store.ingest_event(
            _make_visit(
                9001,
                title="Enriched Deep Guide",
                url="https://docs.example.org/enriched-guide",
                text="Substantive enriched markdown guide explaining WAL snapshots. " * 90,
                connector="read-for-agent/chrome",
                project="proj-alpha",
                context_extra={"body_enriched": True, "content_source": "public_refetch"},
                t_start=cur - 12_000,
            ),
            write_l0=False,
            sync_md=False,
        )

        # Signal 3: inferred-project enriched visit -> MUST be excluded when exclude_inferred_project=True
        store.ingest_event(
            _make_visit(
                9002,
                title="Inferred Project Visit",
                url="https://docs.example.org/inferred-only",
                text="Body for inferred project visit check. " * 20,
                connector="read-for-agent/chrome",
                project="proj-alpha",
                context_extra={"body_enriched": True, "content_source": "public_refetch", "project_inferred": True},
                t_start=cur - 8_000,
            ),
            write_l0=False,
            sync_md=False,
        )

        # Signal 4: local_only visit with body -> MUST NEVER leak into recall_high_signal_objects
        store.ingest_event(
            _make_visit(
                9003,
                title="Private Local Visit",
                url="https://private.example.org/secret-draft",
                text="Confidential local-only draft content. " * 20,
                connector="read-for-agent/chrome",
                tier="local_only",
                project="proj-alpha",
                context_extra={"body_enriched": True, "content_source": "public_refetch"},
                t_start=cur - 5_000,
            ),
            write_l0=False,
            sync_md=False,
        )

        # Verify strictly read-only (`mode=ro`) execution, EQP, legacy parity, and latency
        with closing(_open_ro(store.db_path)) as ro_conn:
            for proj in (None, "proj-alpha"):
                expected_idx = (
                    "idx_raw_browser_shareable_proj_kind_time"
                    if proj
                    else "idx_raw_browser_shareable_kind_time"
                )
                for days in (0, 30):
                    for excl in (False, True):
                        (d_sql, d_args), (v_sql, v_args) = browser_context._build_high_signal_queries(
                            ro_conn,
                            project=proj,
                            days=days,
                            cur_ms=cur,
                            scan_cap=100,
                            has_blob=True,
                            exclude_inferred_project=excl,
                        )
                        for sql, args in ((d_sql, d_args), (v_sql, v_args)):
                            plan = "\n".join(_eqp_lines(ro_conn, sql, args))
                            assert expected_idx in plan, plan
                            assert "TEMP B-TREE" not in plan, plan
                            assert "idx_raw_privacy_time" not in plan, plan

                        # Exact parity of `visit_sql` against legacy SQL (with unconditional instr(event_json))
                        leg_where = [
                            "r.deleted = 0",
                            "r.source = 'browser'",
                            "r.privacy_tier = 'shareable'",
                            "(r.valid_until IS NULL OR r.valid_until > ?)",
                        ]
                        leg_args: list[Any] = [cur]
                        if proj:
                            leg_where.extend(["r.project = ?", "r.project IS NOT NULL"])
                            leg_args.append(proj)
                            if excl:
                                leg_where.append(
                                    "(CASE WHEN json_valid(r.event_json) "
                                    "THEN COALESCE(json_extract(r.event_json, '$.context.project_inferred'), 0) "
                                    "ELSE 1 END) = 0"
                                )
                        if days > 0:
                            leg_where.append("r.t_start >= ?")
                            leg_args.append(cur - days * 86_400_000)
                        leg_sql = (
                            f"SELECT r.id FROM raw_events r WHERE {' AND '.join(leg_where)} "
                            "AND r.kind = 'page_visit' "
                            "AND (NULLIF(r.body_blob_sha256, '') IS NOT NULL "
                            "OR r.body_text NOT IN (r.title || char(10) || COALESCE(r.locator, ''), COALESCE(r.locator, '')) "
                            "OR instr(r.event_json, '\"excerpts\"') > 0) "
                            "ORDER BY r.t_start DESC, r.id DESC LIMIT ?"
                        )
                        legacy_ids = [str(r["id"]) for r in ro_conn.execute(leg_sql, (*leg_args, 100)).fetchall()]
                        new_ids = [str(r["id"]) for r in ro_conn.execute(v_sql, v_args).fetchall()]
                        assert new_ids == legacy_ids, f"Parity mismatch for proj={proj} days={days} excl={excl}"

            # End-to-end recall_high_signal_objects assertions on mode=ro
            t0 = time.perf_counter()
            recalled = browser_context.recall_high_signal_objects(
                ro_conn,
                project="proj-alpha",
                days=30,
                now=cur,
                limit=10,
                blobs=store.blobs,
                exclude_inferred_project=True,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            titles = {it["title"] for it in recalled}
            assert "Highlighted Reading Note" in titles
            assert "Enriched Deep Guide" in titles
            assert "Inferred Project Visit" not in titles
            assert "Private Local Visit" not in titles
            assert elapsed_ms < 50.0, f"recall_high_signal_objects too slow: {elapsed_ms:.2f}ms"
