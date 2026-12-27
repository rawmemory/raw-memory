"""Wave 4G-3 regression suite (`#884` P1-2): eliminate 26.7 s full-heap scan in
`dream_backfill.py:triage_chat_conversations`.

Proves:
  1. Zero schema/migration changes (`HubStore.is_schema_current() == True`).
  2. `EXPLAIN QUERY PLAN` (both pre- and post-`ANALYZE`):
     - `_ACTIVE_SOURCES_SKIP_SCAN_SQL` executes via `SEARCH raw_events USING COVERING INDEX
       idx_raw_active_source_*` (both SETUP and RECURSIVE STEP `(source>?)`), with zero
       full-table/index `SCAN raw_events` and zero `TEMP B-TREE`.
     - `_SOURCE_HAS_CHAT_EVENT_SQL` executes via `SEARCH raw_events USING INDEX
       idx_raw_source_time (source=?)`, hitting newest events first (`ORDER BY t_start DESC
       LIMIT 1`) with zero `TEMP B-TREE`.
  3. Live SQL tracing during `triage_chat_conversations(store)` confirms:
     - Legacy `SELECT DISTINCT source FROM raw_events` is never issued.
     - Non-IM channels (`ai_chat`, `browser`, `window`, `clipboard`, `voice`, `dev.*`,
       `notes.*`, `calendar.*`, `vault`, `location`) are pruned before touching the heap.
     - Explicit `source=...` bypasses discovery completely.
  4. 100% behavioral parity with the legacy full-scan reference across:
     - Empty DB, deleted-only chat rows, and IM sources with active non-message rows plus
       deleted message rows.
     - Mixed IM/non-IM channels and multiple IM sources with mixed `kind` values
       (`visible_message`, `notification_message`, `DM_MESSAGE`, `chat`, uppercase `CHAT`,
       non-message kinds).
     - `NULL`, empty string `""`, whitespace-only `"   "`, padded `" im.padded "`, and
       case-distinct (`"IM.Case"` vs `"im.case"`) source edge cases.
     - Newest-message fast-hit over thousands of historical non-message rows.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from context_hub.dream_backfill import (
    _ACTIVE_SOURCES_SKIP_SCAN_SQL,
    _SOURCE_HAS_CHAT_EVENT_SQL,
    _discover_im_chat_sources,
    _is_im_chat_source,
    triage_chat_conversations,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _reference_legacy_discover(conn: sqlite3.Connection) -> list[str]:
    """Exact pre-Wave-4G reference implementation for parity verification."""
    cand_rows = conn.execute(
        """SELECT DISTINCT source FROM raw_events
           WHERE deleted = 0 AND (kind LIKE '%message%' OR kind = 'chat')"""
    ).fetchall()
    return sorted(
        str(row[0])
        for row in cand_rows
        if _is_im_chat_source(str(row[0] or ""))
    )


def _eqp_details(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[str]:
    return [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def _bulk_insert_raw_rows(
    conn: sqlite3.Connection,
    rows: list[tuple[str, str, str, str, int, int, str, str, str]],
) -> None:
    """Fast bulk-insert into `raw_events` for scale & EQP tests.

    Each tuple is `(id, source, connector, kind, t_start, deleted, actor, title, body)`.
    """
    now_t = now_ms()
    payload = []
    for ev_id, src, connector, kind, ts, deleted, actor, title, body in rows:
        ev_json = json.dumps({"context": {"chat_name": title}}, ensure_ascii=False)
        payload.append(
            (
                ev_id,
                src,
                connector,
                f"sid-{ev_id}",
                kind,
                ts,
                ts + 100,
                ts,
                "mac-test",
                actor,
                title,
                body,
                len(body),
                "local_only",
                deleted,
                ev_json,
                now_t,
                now_t,
            )
        )
    conn.executemany(
        """INSERT INTO raw_events(
               id, source, connector, source_id, kind, t_start, t_end, t_observed,
               device_id, actor, title, body_text, body_char_len, privacy_tier,
               deleted, event_json, created_at, updated_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        payload,
    )


def _mk_event(
    *,
    source: str,
    kind: str,
    source_id: str,
    t_start: int,
    actor: str = "self",
    title: str = "Chat Room",
    text: str = "Substantive discussion message about project plan",
    connector: str = "test/connector",
) -> RawEventIn:
    return RawEventIn(
        source=source,
        kind=kind,
        t_start=t_start,
        t_end=t_start + 100,
        actor=actor,
        privacy=Privacy(tier="local_only"),
        context={"chat_name": title},
        content={"title": title, "text": text},
        provenance=Provenance(connector=connector, source_id=source_id),
    )


def test_schema_unchanged_is_current(tmp_path: Path) -> None:
    """Wave 4G-3 adds zero schema changes or new indexes."""
    store = HubStore(tmp_path / "schema_check")
    try:
        assert store.is_schema_current() is True
    finally:
        store.close()


@pytest.mark.parametrize("run_analyze", [False, True])
def test_eqp_covering_skip_scan_and_idx_raw_source_time(tmp_path: Path, run_analyze: bool) -> None:
    """EQP proves covering-index skip-scan + `idx_raw_source_time` probe before & after ANALYZE."""
    store = HubStore(tmp_path / f"eqp_hub_{int(run_analyze)}")
    try:
        base_t = 1_775_100_000_000
        bulk: list[tuple[str, str, str, str, int, int, str, str, str]] = []
        idx = 0
        # Heavy non-IM channels (many rows with kind='message'/'chat' that must never be heap-probed)
        for src in ("ai_chat", "browser", "window", "clipboard", "voice", "dev.git", "notes.obsidian", "calendar.local"):
            for i in range(80):
                idx += 1
                bulk.append(
                    (f"ev_{idx}", src, f"c/{src}", "message", base_t + i * 1000, 0, "self", "Noise", "body text here")
                )
        # Active IM chat source
        for i in range(40):
            idx += 1
            bulk.append(
                (f"ev_{idx}", "im.wechat", "c/im", "visible_message", base_t + i * 1000, 0, "self", "Team", "hello team")
            )

        with store._tx(True) as conn:
            _bulk_insert_raw_rows(conn, bulk)
            if run_analyze:
                conn.execute("ANALYZE")

        with store._tx(False) as conn:
            skip_plan = _eqp_details(conn, _ACTIVE_SOURCES_SKIP_SCAN_SQL)
            skip_joined = "\n".join(skip_plan)
            # Both SETUP and RECURSIVE STEP must use a covering partial index on active `source`
            covering_searches = [
                line for line in skip_plan
                if "SEARCH raw_events USING COVERING INDEX" in line and "idx_raw_active_source_" in line
            ]
            assert len(covering_searches) >= 2, f"Expected >=2 covering skip-scan searches, got:\n{skip_joined}"
            assert any("(source>?)" in line for line in covering_searches), (
                f"Expected recursive (source>?) covering search, got:\n{skip_joined}"
            )
            assert "SCAN raw_events" not in skip_joined, f"Unexpected full scan:\n{skip_joined}"
            assert "TEMP B-TREE" not in skip_joined, f"Unexpected temp B-tree:\n{skip_joined}"

            probe_plan = _eqp_details(conn, _SOURCE_HAS_CHAT_EVENT_SQL, ("im.wechat",))
            probe_joined = "\n".join(probe_plan)
            assert any(
                "SEARCH raw_events USING INDEX idx_raw_source_time (source=?)" in line
                for line in probe_plan
            ), f"Expected idx_raw_source_time probe, got:\n{probe_joined}"
            assert "SCAN raw_events" not in probe_joined, f"Unexpected full scan:\n{probe_joined}"
            assert "TEMP B-TREE" not in probe_joined, f"Unexpected temp B-tree:\n{probe_joined}"

            assert _discover_im_chat_sources(conn) == _reference_legacy_discover(conn) == ["im.wechat"]
    finally:
        store.close()


def test_sql_trace_skips_non_im_sources_and_avoids_distinct_scan(tmp_path: Path) -> None:
    """Tracing SQL executed by `triage_chat_conversations` proves zero DISTINCT full scan
    and zero per-source probes against non-IM channels."""
    store = HubStore(tmp_path / "trace_hub")
    try:
        base_t = 1_775_100_000_000
        bulk: list[tuple[str, str, str, str, int, int, str, str, str]] = [
            ("ev_ai", "ai_chat", "c/ai", "message", base_t + 1, 0, "self", "AI", "assistant prompt"),
            ("ev_br", "browser", "c/br", "chat", base_t + 2, 0, "self", "Web", "browser tab chat"),
            ("ev_win", "window", "c/w", "visible_message", base_t + 3, 0, "self", "App", "window title"),
            ("ev_dev", "dev.github", "c/g", "message", base_t + 4, 0, "self", "PR", "review comment"),
            ("ev_im1", "im.chat_ok", "c/im", "visible_message", base_t + 5, 0, "self", "Core Group", "let us ship"),
            ("ev_im2", "im.non_msg", "c/im2", "moment_post", base_t + 6, 0, "peer", "Feed", "weekend photo"),
        ]
        with store._tx(True) as conn:
            _bulk_insert_raw_rows(conn, bulk)

        traced_sql: list[str] = []
        with store._tx(False) as conn:
            conn.set_trace_callback(traced_sql.append)
            try:
                discovered = _discover_im_chat_sources(conn)
            finally:
                conn.set_trace_callback(None)

        assert discovered == ["im.chat_ok"]
        normalized = [re.sub(r"\s+", " ", s).strip().lower() for s in traced_sql]
        assert not any("select distinct source from raw_events" in s for s in normalized)
        assert any("with recursive active_sources" in s for s in normalized)
        probe_sqls = [s for s in normalized if "order by t_start desc limit 1" in s]
        # Only the 2 IM candidates (`im.chat_ok`, `im.non_msg`) should be probed; none of the 4 non-IM channels!
        assert len(probe_sqls) == 2

        # End-to-end triage also returns exact source & conversation
        res = triage_chat_conversations(store)
        assert res["ok"] is True
        assert res["sources"] == ["im.chat_ok"]
        assert res["summary"]["total_messages"] == 1
        assert res["conversations"][0]["conversation"] == "Core Group"
    finally:
        store.close()


def test_parity_empty_db_and_deleted_only_chat_rows(tmp_path: Path) -> None:
    """Empty DB, deleted-only chat rows, and active-non-msg + deleted-msg IM sources all return []."""
    store = HubStore(tmp_path / "empty_deleted_hub")
    try:
        # 1. Completely empty DB
        with store._tx(False) as conn:
            assert _discover_im_chat_sources(conn) == []
            assert _reference_legacy_discover(conn) == []
        res_empty = triage_chat_conversations(store)
        assert res_empty["ok"] is True
        assert res_empty["sources"] == []
        assert res_empty["conversations"] == []
        assert res_empty["summary"]["conversations_total"] == 0

        # 2. Deleted-only chat rows + IM source with active non-message & deleted message
        base_t = 1_775_100_000_000
        with store._tx(True) as conn:
            _bulk_insert_raw_rows(
                conn,
                [
                    ("d1", "im.only_deleted", "c/1", "visible_message", base_t + 1, 1, "self", "G1", "deleted msg"),
                    ("d2", "im.only_deleted", "c/1", "chat", base_t + 2, 1, "peer", "G1", "deleted chat"),
                    ("m1", "im.mixed_deleted", "c/2", "moment_post", base_t + 3, 0, "peer", "Feed", "active post"),
                    ("m2", "im.mixed_deleted", "c/2", "visible_message", base_t + 4, 1, "self", "G2", "deleted msg"),
                    ("n1", "ai_chat", "c/ai", "message", base_t + 5, 0, "self", "AI", "non-IM active msg"),
                ],
            )
        with store._tx(False) as conn:
            assert _discover_im_chat_sources(conn) == _reference_legacy_discover(conn) == []
        res_del = triage_chat_conversations(store)
        assert res_del["ok"] is True
        assert res_del["sources"] == []
        assert res_del["conversations"] == []
    finally:
        store.close()


def test_parity_mixed_im_non_im_and_multiple_im_sources_with_mixed_kinds(tmp_path: Path) -> None:
    """100% parity across multiple IM sources with varied kinds and all excluded non-IM channels."""
    store = HubStore(tmp_path / "mixed_im_hub")
    try:
        base_t = 1_775_100_000_000
        rows: list[tuple[str, str, str, str, int, int, str, str, str]] = [
            # Non-IM sources that MUST be excluded even with `kind='message'` / `'chat'`
            ("ni1", "ai_chat", "c/1", "message", base_t + 10, 0, "self", "T", "hello world"),
            ("ni2", "browser", "c/2", "chat", base_t + 11, 0, "self", "T", "hello world"),
            ("ni3", "clipboard", "c/3", "visible_message", base_t + 12, 0, "self", "T", "hello world"),
            ("ni4", "window", "c/4", "message", base_t + 13, 0, "self", "T", "hello world"),
            ("ni5", "vault", "c/5", "chat", base_t + 14, 0, "self", "T", "hello world"),
            ("ni6", "voice", "c/6", "message", base_t + 15, 0, "self", "T", "hello world"),
            ("ni7", "location", "c/7", "chat", base_t + 16, 0, "self", "T", "hello world"),
            ("ni8", "notes.manual", "c/8", "message", base_t + 17, 0, "self", "T", "hello world"),
            ("ni9", "notes.obsidian", "c/9", "chat", base_t + 18, 0, "self", "T", "hello world"),
            ("ni10", "calendar.local", "c/10", "message", base_t + 19, 0, "self", "T", "hello world"),
            ("ni11", "calendar.google", "c/11", "chat", base_t + 20, 0, "self", "T", "hello world"),
            ("ni12", "dev.git", "c/12", "message", base_t + 21, 0, "self", "T", "hello world"),
            # IM source A: old non-message + newest visible_message -> INCLUDE
            ("a1", "im.wechat", "c/wc", "moment_post", base_t + 100, 0, "peer", "Moments", "photo post"),
            ("a2", "im.wechat", "c/wc", "article_read", base_t + 200, 0, "peer", "Article", "read article"),
            ("a3", "im.wechat", "c/wc", "visible_message", base_t + 300, 0, "self", "Alpha Room", "ship it today"),
            # IM source B: oldest `chat` + newer non-message rows -> INCLUDE (verifies fallback past non-msg head)
            ("b1", "im.slack", "c/sl", "chat", base_t + 50, 0, "self", "Eng Channel", "deploy green"),
            ("b2", "im.slack", "c/sl", "reaction", base_t + 400, 0, "peer", "Eng Channel", "thumbs up"),
            ("b3", "im.slack", "c/sl", "file_upload", base_t + 500, 0, "peer", "Eng Channel", "spec.pdf"),
            # IM source C: uppercase `DM_MESSAGE` (ASCII case-insensitive LIKE parity) -> INCLUDE
            ("c1", "im.telegram", "c/tg", "DM_MESSAGE", base_t + 600, 0, "self", "TG Direct", "pinging you now"),
            # IM source D: uppercase `CHAT` (exact `=` is case-sensitive in SQLite) -> EXCLUDE (exact parity)
            ("d1", "im.signal_upper_chat", "c/sg", "CHAT", base_t + 700, 0, "self", "Signal", "hello signal"),
            # IM source E: only non-message kinds -> EXCLUDE
            ("e1", "im.feishu_docs", "c/fs", "doc_edit", base_t + 800, 0, "self", "Doc", "edited doc"),
            # IM source F: `notification_message` -> INCLUDE
            ("f1", "lark.im", "c/lk", "notification_message", base_t + 900, 0, "peer", "Ops Room", "alert cleared"),
        ]
        with store._tx(True) as conn:
            _bulk_insert_raw_rows(conn, rows)

        with store._tx(False) as conn:
            got = _discover_im_chat_sources(conn)
            ref = _reference_legacy_discover(conn)
            assert got == ref == ["im.slack", "im.telegram", "im.wechat", "lark.im"]

        res = triage_chat_conversations(store)
        assert res["ok"] is True
        assert res["sources"] == ["im.slack", "im.telegram", "im.wechat", "lark.im"]
        conv_sources = {c["source"] for c in res["conversations"]}
        assert conv_sources == {"im.slack", "im.telegram", "im.wechat", "lark.im"}
    finally:
        store.close()


def test_parity_null_empty_whitespace_padded_and_case_distinct_sources() -> None:
    """Standalone SQLite schema allowing NULL/empty/whitespace/case-distinct `source` values
    proves exact parity and skip-scan termination without prematurely halting on empty/NULL."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            """CREATE TABLE raw_events (
                   id TEXT PRIMARY KEY,
                   source TEXT,
                   kind TEXT NOT NULL,
                   t_start INTEGER NOT NULL,
                   deleted INTEGER NOT NULL DEFAULT 0
               )"""
        )
        conn.execute(
            "CREATE INDEX idx_raw_active_source_health ON raw_events(source, t_start) WHERE deleted = 0"
        )
        conn.execute("CREATE INDEX idx_raw_source_time ON raw_events(source, t_start DESC)")

        # Case 1: Only NULL source rows -> []
        conn.executemany(
            "INSERT INTO raw_events(id, source, kind, t_start, deleted) VALUES (?, ?, ?, ?, ?)",
            [
                ("null_1", None, "chat", 100, 0),
                ("null_2", None, "visible_message", 200, 0),
            ],
        )
        assert _discover_im_chat_sources(conn) == _reference_legacy_discover(conn) == []

        # Case 2: Mix NULL, empty string "", whitespace "   ", padded " im.padded ", and case-distinct
        conn.executemany(
            "INSERT INTO raw_events(id, source, kind, t_start, deleted) VALUES (?, ?, ?, ?, ?)",
            [
                ("empty_1", "", "visible_message", 300, 0),
                ("ws_1", "   ", "chat", 400, 0),
                ("pad_1", " im.padded ", "chat", 500, 0),
                ("case_u", "IM.MixedCase", "visible_message", 600, 0),
                ("case_l", "im.mixedcase", "chat", 700, 0),
                ("after_empty", "im.zeta", "notification_message", 800, 0),
                ("non_im_ws", " ai_chat ", "message", 900, 0),
                ("del_only", "im.gone", "chat", 1000, 1),
            ],
        )
        got = _discover_im_chat_sources(conn)
        ref = _reference_legacy_discover(conn)
        assert got == ref == [" im.padded ", "IM.MixedCase", "im.mixedcase", "im.zeta"]
    finally:
        conn.close()


def test_newest_message_fast_hit_and_explicit_source_bypass(tmp_path: Path) -> None:
    """`ORDER BY t_start DESC LIMIT 1` hits newest chat row immediately over 5,000 old non-message
    rows, and explicit `source=...` bypasses discovery altogether."""
    store = HubStore(tmp_path / "fast_hit_hub")
    try:
        base_t = 1_775_100_000_000
        bulk: list[tuple[str, str, str, str, int, int, str, str, str]] = []
        # 5,000 old non-message rows in `im.heavy_history`
        for i in range(5_000):
            bulk.append(
                (f"old_{i}", "im.heavy_history", "c/h", "moment_post", base_t + i, 0, "peer", "Moments", "old feed item")
            )
        # 1 newest message row at top of `idx_raw_source_time`
        bulk.append(
            ("new_msg", "im.heavy_history", "c/h", "visible_message", base_t + 10_000_000, 0, "self", "Core", "latest msg")
        )
        # 5,000 non-IM rows that must be skipped entirely without heap probes
        for i in range(5_000):
            bulk.append(
                (f"ai_{i}", "ai_chat", "c/ai", "message", base_t + i, 0, "self", "AI", "agent response payload")
            )

        with store._tx(True) as conn:
            _bulk_insert_raw_rows(conn, bulk)
            conn.execute("ANALYZE")

        with store._tx(False) as conn:
            t0 = time.perf_counter()
            discovered = _discover_im_chat_sources(conn)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert discovered == ["im.heavy_history"]
            assert elapsed_ms < 250.0, f"Discovery took {elapsed_ms:.2f} ms (expected <250 ms)"

        # Explicit `source` parameter skips `_ACTIVE_SOURCES_SKIP_SCAN_SQL` completely
        store.ingest_event(
            _mk_event(
                source="im.explicit",
                kind="visible_message",
                source_id="exp-1",
                t_start=base_t + 20_000_000,
                title="Direct Room",
                text="Explicit source triage check message",
            ),
            write_l0=False,
            sync_md=False,
        )
        traced: list[str] = []
        with store._tx(False) as conn:
            conn.set_trace_callback(traced.append)
            try:
                res = triage_chat_conversations(store, source="  im.explicit  ")
            finally:
                conn.set_trace_callback(None)
        assert res["ok"] is True
        assert res["sources"] == ["im.explicit"]
        assert res["summary"]["total_messages"] == 1
        assert not any("active_sources" in s.lower() for s in traced)
    finally:
        store.close()
