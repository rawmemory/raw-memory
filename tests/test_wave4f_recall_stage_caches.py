"""Wave 4F-2 regression, security, invalidation & concurrency suite for non-store recall caches.

Covers:
  1. `browser_context.recall_high_signal_objects` bounded LRU cache:
     - Exact cold/warm parity across query modes, `project`, `days`, `limit`/`scan_cap`,
       `exclude_inferred_project`, `match_projected_only`, and `include_stamp`.
     - Zero redundant SQL/redaction/tokenization on warm hits; defensive clone isolation.
     - Immediate invalidation on in-process writes, cross-process WAL commits, `valid_until`
       expiry crossing, `days` window aging, and on-disk L0.5 blob tampering/symlink swap.
     - Redacted-before-scoring secret-oracle safety & uncommitted write-tx isolation.
  2. `knowledge_vault.recall_for_mcp` bounded LRU cache + `O_NOFOLLOW` / `0o600` hardening:
     - Exact cold/warm parity with zero redundant `_parse_markdown_overview` / `_sanitize_mcp_text`.
     - Immediate invalidation on external edit, same-size `os.utime()`-pinned edit (`st_ctime_ns`),
       atomic replace (`st_ino`), symlink swap, and `privacy_tier: local_only` flip.
     - Defensive clone isolation and redacted-before-scoring secret-oracle safety.
     - `O_NOFOLLOW | O_NONBLOCK` + `S_ISREG` + `0o600` hardening on `_append_trigger_run`,
       `list_trigger_runs`, `_parse_wiki_log`, `_scan_pending_vault_files`,
       `_control_entry_fingerprint`, `run_fast_lint`, `get_lightweight_counts`, `get_overview`.
  3. `voice_recall.rank_voice_windows` bounded LRU cache:
     - Exact cold/warm parity (including 10-min adjacency window boosting and `max_rows`).
     - Zero redundant `json.loads` / blob verification / speaker / ambient-media reassessment warm.
     - Immediate invalidation on in-process & cross-process WAL writes, `local_only`, `deleted=1`,
       ambient-media reassessment, `valid_until` expiry crossing, and on-disk blob tampering.
  4. `semantic.embed_texts_direct` bounded short-query RAM LRU (`max_entries=256`):
     - Warm hit skips `embedder.embed`, partial batch hits, defensive array copy isolation,
       model isolation, embedder identity isolation, bulk-batch bypass, LRU cap, concurrency.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import browser_context, knowledge_vault, semantic, voice_recall
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _open_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _make_fifo(path: Path) -> Path:
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo unavailable on this platform")
    os.mkfifo(path)
    return path


def _synth_openai_key() -> str:
    return "sk-proj-" + ("A1b2C3d4E5f6G7h8I9j0" * 2)


def _synth_gh_token() -> str:
    return "ghp_" + ("9z8Y7x6W5v4U3t2S1r0Q" * 2)


def _ingest_browser_page(
    store: HubStore,
    ev_id: str,
    *,
    kind: str = "page_read",
    title: str,
    text: str,
    url: str,
    project: str | None = "proj-w4f",
    t_start: int | None = None,
    valid_until: int | None = None,
    privacy: str = "shareable",
    context_extra: dict[str, Any] | None = None,
) -> str:
    ts = int(t_start) if t_start is not None else now_ms() - 60_000
    visit = f"v{ev_id}"
    ctx: dict[str, Any] = {
        "capture_method": "mv3",
        "engine": "chromium",
        "profile_ref": "prof1",
        "page_ref": f"pg{ev_id}",
        "visit_id": visit,
        "parent_source_id": f"mv3:{visit}",
        "capture_seq": 1,
        "curation_tier": "raw",
        "duration_source": "foreground",
        "dwell_ms": 12_000,
        "word_count": max(1, len(text.split())),
        "scroll_depth": 0.6,
        "content_source": "dom",
        **(context_extra or {}),
    }
    if kind == "bookmark":
        ctx = {
            "capture_method": "native_bookmark",
            "engine": "chromium",
            "profile_ref": "prof1",
            "bookmark_ref": f"bm{ev_id}",
            **(context_extra or {}),
        }
    ev = RawEventIn(
        id=ev_id,
        source="browser",
        kind=kind,
        t_start=ts,
        t_end=ts + 12_000,
        valid_until=valid_until,
        device_id="mac-w4f",
        actor="self",
        project=project,
        content={
            "title": title,
            "text": text,
            "url": url,
            "url_norm": url,
            "author": "Alice",
        },
        context=ctx,
        provenance=Provenance(
            connector="browser-mv3" if kind != "bookmark" else "read-for-agent/bookmarks",
            source_id=f"mv3:{visit}",
            locator=url,
        ),
        privacy=Privacy(tier=privacy),
    )
    store.ingest_event(ev)
    return ev_id


def _ingest_voice(
    store: HubStore,
    ev_id: str,
    *,
    t_start: int,
    text: str,
    project: str | None = "proj-w4f",
    session_id: str = "vs-1",
    valid_until: int | None = None,
    privacy: str = "shareable",
    context_extra: dict[str, Any] | None = None,
) -> str:
    ev = RawEventIn(
        id=ev_id,
        source="voice",
        kind="transcript_segment",
        t_start=t_start,
        t_end=t_start + 5_000,
        valid_until=valid_until,
        device_id="mac-w4f",
        actor="self",
        project=project,
        content={"title": "Voice Note", "text": text},
        context={"session_id": session_id, **(context_extra or {})},
        provenance=Provenance(
            connector="voice-mic",
            source_id=f"src-{ev_id}",
            locator=f"voice://{ev_id}",
        ),
        privacy=Privacy(tier=privacy),
    )
    store.ingest_event(ev)
    return ev_id


# ===========================================================================
# 1. browser_context.recall_high_signal_objects Cache, Invalidation & Security
# ===========================================================================


def test_browser_recall_cache_parity_warm_hit_defensive_copy_and_secret_oracle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser_context.clear_high_signal_recall_cache()
    hub_dir = tmp_path / "hub_bc_parity"
    store = HubStore(hub_dir)
    try:
        base_now = now_ms()
        secret_key = _synth_openai_key()
        _ingest_browser_page(
            store,
            "bc_1",
            kind="page_read",
            title="Quartz Routing Architecture",
            text="Detailed Quartz scheduler notes for edge nodes.",
            url="https://docs.example.org/quartz-routing",
            project="proj-alpha",
            t_start=base_now - 100_000,
        )
        # Simulate a legacy shareable row containing a raw secret to verify defense-in-depth
        # redaction-before-scoring on both cold and warm cache hits (no secret oracle).
        with store._tx(True) as wconn:
            wconn.execute(
                """UPDATE raw_events
                   SET title = ?,
                       body_text = ?,
                       event_json = json_set(
                           event_json,
                           '$.content.title', ?,
                           '$.content.text', ?
                       )
                   WHERE id = 'bc_1'""",
                (
                    f"Quartz Routing Architecture {secret_key}",
                    f"Detailed Quartz scheduler notes and secret={secret_key} for edge nodes.",
                    f"Quartz Routing Architecture {secret_key}",
                    f"Detailed Quartz scheduler notes and secret={secret_key} for edge nodes.",
                ),
            )
        _ingest_browser_page(
            store,
            "bc_2",
            kind="bookmark",
            title="Obsidian Sync Protocol",
            text="Local-first sync conflict resolution and snapshot hashing.",
            url="https://docs.example.org/obsidian-sync",
            project="proj-alpha",
            t_start=base_now - 80_000,
            context_extra={"project_inferred": True},
        )
        _ingest_browser_page(
            store,
            "bc_3",
            kind="page_read",
            title="Private Bank Portal",
            text="Confidential local-only page that must never surface.",
            url="https://bank.example.org/private",
            project="proj-alpha",
            t_start=base_now - 60_000,
            privacy="local_only",
        )

        with closing(_open_ro(store.db_path)) as conn:
            # Cold populates cache
            cold_q = browser_context.recall_high_signal_objects(
                conn, query="Quartz Routing", project="proj-alpha", days=0, now=base_now, limit=4
            )
            cold_proj_only = browser_context.recall_high_signal_objects(
                conn,
                query="quartz",
                project="proj-alpha",
                days=0,
                now=base_now,
                limit=4,
                match_projected_only=True,
            )
            cold_stamped = browser_context.recall_high_signal_objects(
                conn,
                query="Quartz Routing",
                project="proj-alpha",
                days=0,
                now=base_now,
                limit=4,
                include_stamp=True,
            )
            cold_excl_inf = browser_context.recall_high_signal_objects(
                conn,
                query=None,
                project="proj-alpha",
                days=0,
                now=base_now,
                limit=4,
                exclude_inferred_project=True,
            )

            assert len(cold_q) == 1
            assert cold_q[0]["evidence_id"] == "bc_1"
            assert secret_key not in json.dumps(cold_q, ensure_ascii=False)
            assert "[REDACTED:" in cold_q[0]["title"]
            assert len(cold_stamped) == 1 and "stamp" in cold_stamped[0]
            assert [it["evidence_id"] for it in cold_excl_inf] == ["bc_1"]

            # Spy redaction & tokenization: warm hits MUST execute ZERO re-redaction/re-tokenization!
            clean_calls = [0]
            tok_calls = [0]
            orig_clean = browser_context._clean_agent_text
            orig_tok = browser_context._extract_en_token_set

            def spy_clean(v: Any, max_len: int) -> str:
                clean_calls[0] += 1
                return orig_clean(v, max_len)

            def spy_tok(s: str) -> set[str]:
                tok_calls[0] += 1
                return orig_tok(s)

            monkeypatch.setattr(browser_context, "_clean_agent_text", spy_clean)
            monkeypatch.setattr(browser_context, "_extract_en_token_set", spy_tok)

            warm_q = browser_context.recall_high_signal_objects(
                conn, query="Quartz Routing", project="proj-alpha", days=0, now=base_now, limit=4
            )
            warm_other = browser_context.recall_high_signal_objects(
                conn, query="Obsidian Sync", project="proj-alpha", days=0, now=base_now, limit=4
            )
            warm_proj_only = browser_context.recall_high_signal_objects(
                conn,
                query="quartz",
                project="proj-alpha",
                days=0,
                now=base_now,
                limit=4,
                match_projected_only=True,
            )
            warm_stamped = browser_context.recall_high_signal_objects(
                conn,
                query="Quartz Routing",
                project="proj-alpha",
                days=0,
                now=base_now,
                limit=4,
                include_stamp=True,
            )
            warm_secret = browser_context.recall_high_signal_objects(
                conn, query=secret_key, project="proj-alpha", days=0, now=base_now, limit=4
            )

            assert clean_calls[0] == 0
            assert tok_calls[0] == 0
            assert warm_q == cold_q
            assert warm_proj_only == cold_proj_only
            assert warm_stamped == cold_stamped
            assert len(warm_other) == 1 and warm_other[0]["evidence_id"] == "bc_2"
            # Secret-oracle safety: querying the raw secret MUST return zero hits!
            assert warm_secret == []

            # Defensive copy isolation: mutating returned dict/list must NOT pollute cache
            warm_q[0]["title"] = "MUTATED_TITLE"
            warm_q[0]["evidence_ids"].append("EVIL_ID")
            warm_q_again = browser_context.recall_high_signal_objects(
                conn, query="Quartz Routing", project="proj-alpha", days=0, now=base_now, limit=4
            )
            assert warm_q_again == cold_q
            assert "EVIL_ID" not in warm_q_again[0]["evidence_ids"]
            assert warm_q_again[0]["title"] != "MUTATED_TITLE"
    finally:
        store.close()


def test_browser_recall_cache_invalidation_wal_cross_process_expiry_days_and_blob(
    tmp_path: Path,
) -> None:
    browser_context.clear_high_signal_recall_cache()
    hub_dir = tmp_path / "hub_bc_inv"
    store = HubStore(hub_dir)
    try:
        base_now = now_ms()
        exp_ts = base_now + 60_000
        _ingest_browser_page(
            store,
            "bc_exp",
            title="Ephemeral Zephyr Spec",
            text="Temporary Zephyr rollout checklist expiring soon.",
            url="https://docs.example.org/zephyr-exp",
            t_start=base_now - 20_000,
            valid_until=exp_ts,
        )
        _ingest_browser_page(
            store,
            "bc_old",
            title="Aged Cobalt Guide",
            text="Cobalt architecture manual near thirty-day edge.",
            url="https://docs.example.org/cobalt-old",
            t_start=base_now - 29 * 86_400_000,
        )
        long_blob_text = "NEBULA_BLOB_MARKER " + ("Nebula protocol deep dive details. " * 600)
        _ingest_browser_page(
            store,
            "bc_blob",
            title="Nebula Protocol Specification",
            text=long_blob_text,
            url="https://docs.example.org/nebula-blob",
            t_start=base_now - 10_000,
        )
        store.compact_l1_index(dry_run=False, vacuum=False)
        with closing(_open_ro(store.db_path)) as chk_conn:
            assert chk_conn.execute(
                "SELECT body_blob_sha256 FROM raw_events WHERE id='bc_blob'"
            ).fetchone()["body_blob_sha256"]

        # 1. valid_until expiry crossing invalidates immediately
        with closing(_open_ro(store.db_path)) as conn:
            before_exp = browser_context.recall_high_signal_objects(
                conn, query="Zephyr", days=0, now=exp_ts - 1, blobs=store.blobs
            )
            assert [it["evidence_id"] for it in before_exp] == ["bc_exp"]

            at_exp = browser_context.recall_high_signal_objects(
                conn, query="Zephyr", days=0, now=exp_ts, blobs=store.blobs
            )
            assert at_exp == []

            # Backward now < built_cur_ms also invalidates cleanly
            rewind = browser_context.recall_high_signal_objects(
                conn, query="Zephyr", days=0, now=exp_ts - 5_000, blobs=store.blobs
            )
            assert [it["evidence_id"] for it in rewind] == ["bc_exp"]

            # 2. days > 0 aging invalidates when cutoff crosses min_t_start_ms
            in_window = browser_context.recall_high_signal_objects(
                conn, query="Cobalt", days=30, now=base_now, blobs=store.blobs
            )
            assert [it["evidence_id"] for it in in_window] == ["bc_old"]
            aged_out = browser_context.recall_high_signal_objects(
                conn, query="Cobalt", days=30, now=base_now + 2 * 86_400_000, blobs=store.blobs
            )
            assert aged_out == []

            # 3. Warm cache hit for tiered blob, then tamper blob on disk without touching SQLite
            blob_hit = browser_context.recall_high_signal_objects(
                conn, query="NEBULA_BLOB_MARKER", days=0, now=base_now, blobs=store.blobs
            )
            assert [it["evidence_id"] for it in blob_hit] == ["bc_blob"]

            sha = conn.execute(
                "SELECT body_blob_sha256 FROM raw_events WHERE id='bc_blob'"
            ).fetchone()["body_blob_sha256"]
            assert sha
            blob_path = store.blobs._path_for(sha)
            blob_path.write_text("CORRUPTED_BLOB_BYTES", encoding="utf-8")

            after_tamper = browser_context.recall_high_signal_objects(
                conn, query="NEBULA_BLOB_MARKER", days=0, now=base_now, blobs=store.blobs
            )
            assert after_tamper == []

        # 4. In-process write invalidation (local_only & deleted=1)
        _ingest_browser_page(
            store,
            "bc_live",
            title="Helios Pipeline Design",
            text="Helios distributed indexing architecture overview.",
            url="https://docs.example.org/helios",
            t_start=base_now - 5_000,
        )
        with closing(_open_ro(store.db_path)) as conn:
            assert [
                it["evidence_id"]
                for it in browser_context.recall_high_signal_objects(
                    conn, query="Helios", days=0, now=base_now, blobs=store.blobs
                )
            ] == ["bc_live"]

        with store._tx(True) as wconn:
            wconn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id='bc_live'")
        with closing(_open_ro(store.db_path)) as conn:
            assert (
                browser_context.recall_high_signal_objects(
                    conn, query="Helios", days=0, now=base_now, blobs=store.blobs
                )
                == []
            )

        # 5. Cross-process WAL write without checkpoint invalidates immediately on fresh RO conn
        subprocess.check_call(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3; "
                    f"c = sqlite3.connect({str(store.db_path)!r}, isolation_level=None); "
                    "c.execute('PRAGMA wal_autocheckpoint=0'); "
                    "c.execute(\"UPDATE raw_events SET privacy_tier='shareable' WHERE id='bc_live'\"); "
                    "c.close()"
                ),
            ]
        )
        with closing(_open_ro(store.db_path)) as conn:
            restored = browser_context.recall_high_signal_objects(
                conn, query="Helios", days=0, now=base_now, blobs=store.blobs
            )
            assert [it["evidence_id"] for it in restored] == ["bc_live"]

        # 6. Cross-process WAL delete invalidates immediately
        subprocess.check_call(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3; "
                    f"c = sqlite3.connect({str(store.db_path)!r}, isolation_level=None); "
                    "c.execute('PRAGMA wal_autocheckpoint=0'); "
                    "c.execute(\"UPDATE raw_events SET deleted=1 WHERE id='bc_live'\"); "
                    "c.close()"
                ),
            ]
        )
        with closing(_open_ro(store.db_path)) as conn:
            assert (
                browser_context.recall_high_signal_objects(
                    conn, query="Helios", days=0, now=base_now, blobs=store.blobs
                )
                == []
            )

        # 7. Uncommitted write transaction neither pollutes shared cache nor sees stale data
        rw = sqlite3.connect(str(store.db_path), isolation_level=None)
        rw.row_factory = sqlite3.Row
        try:
            rw.execute("BEGIN IMMEDIATE")
            rw.execute("UPDATE raw_events SET deleted=0 WHERE id='bc_live'")
            in_tx = browser_context.recall_high_signal_objects(
                rw, query="Helios", days=0, now=base_now, blobs=store.blobs
            )
            assert [it["evidence_id"] for it in in_tx] == ["bc_live"]
            rw.execute("ROLLBACK")
        finally:
            rw.close()

        with closing(_open_ro(store.db_path)) as conn:
            assert (
                browser_context.recall_high_signal_objects(
                    conn, query="Helios", days=0, now=base_now, blobs=store.blobs
                )
                == []
            )
    finally:
        store.close()


def test_browser_recall_cache_multithreaded_safety(tmp_path: Path) -> None:
    browser_context.clear_high_signal_recall_cache()
    hub_dir = tmp_path / "hub_bc_mt"
    store = HubStore(hub_dir)
    try:
        base_now = now_ms()
        for i in range(6):
            _ingest_browser_page(
                store,
                f"bc_mt_{i}",
                title=f"Orion Module {i}",
                text=f"Orion distributed worker notes number {i}.",
                url=f"https://docs.example.org/orion-{i}",
                t_start=base_now - (i + 1) * 10_000,
            )

        def _worker(idx: int) -> int:
            with closing(_open_ro(store.db_path)) as conn:
                hits = browser_context.recall_high_signal_objects(
                    conn,
                    query=f"Orion Module {idx % 6}",
                    days=0,
                    now=base_now,
                    limit=4,
                    blobs=store.blobs,
                )
                assert hits
                hits[0]["title"] = "LOCAL_MUTATION"
                return len(hits)

        with ThreadPoolExecutor(max_workers=8) as pool:
            counts = list(pool.map(_worker, range(32)))
        assert all(c >= 1 for c in counts)
    finally:
        store.close()


# ===========================================================================
# 2. knowledge_vault.recall_for_mcp Cache + O_NOFOLLOW / 0o600 Hardening
# ===========================================================================


def test_knowledge_vault_recall_cache_utime_pin_symlink_swap_defensive_clone_and_mt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    knowledge_vault.invalidate_vault_recall_cache()
    hub_dir = tmp_path / "hub_kv_cache"
    vault_dir = tmp_path / "vault_kv_cache"
    store = HubStore(hub_dir)
    try:
        vm = knowledge_vault.KnowledgeVaultManager(hub_dir, hub_store=store)
        vm.init_vault_skeleton(str(vault_dir))
        gh_tok = _synth_gh_token()

        p_arch = vault_dir / "wiki" / "concepts" / "aurora-engine.md"
        p_arch.write_text(
            f"# Aurora Engine {gh_tok}\n\n> Alpha summary token_marker_AAA111.\n\n"
            f"## 核心要点\n- Bullet token {gh_tok} alpha point\n",
            encoding="utf-8",
        )
        p_map = vault_dir / "wiki" / "maps" / "systems-map.md"
        p_map.write_text(
            "# Systems Map\n\n> Top-level map linking [[wiki/concepts/aurora-engine]].\n",
            encoding="utf-8",
        )

        # 1. Cold call populates redacted MCP cache
        cold_hit = vm.recall_for_mcp("Aurora Engine")
        assert cold_hit is not None
        assert len(cold_hit["hits"]) >= 1
        assert cold_hit["hits"][0]["rel_path"] == "wiki/concepts/aurora-engine.md"
        assert "AAA111" in cold_hit["hits"][0]["summary"]
        assert gh_tok not in json.dumps(cold_hit, ensure_ascii=False)
        assert vm.recall_for_mcp(gh_tok) is None

        # 2. Warm hit skips BOTH `_parse_markdown_overview` AND `_sanitize_mcp_text`!
        parse_calls = [0]
        sanitize_calls = [0]
        orig_parse = knowledge_vault._parse_markdown_overview
        orig_san = knowledge_vault._sanitize_mcp_text

        def spy_parse(path: Path, vr: Path, cat: str) -> dict[str, Any]:
            parse_calls[0] += 1
            return orig_parse(path, vr, cat)

        def spy_san(text: str, max_len: int) -> tuple[str, list[str]]:
            sanitize_calls[0] += 1
            return orig_san(text, max_len)

        monkeypatch.setattr(knowledge_vault, "_parse_markdown_overview", spy_parse)
        monkeypatch.setattr(knowledge_vault, "_sanitize_mcp_text", spy_san)

        warm_hit = vm.recall_for_mcp("Aurora Engine")
        warm_empty = vm.recall_for_mcp(None)
        warm_secret = vm.recall_for_mcp(gh_tok)
        assert parse_calls[0] == 0
        assert sanitize_calls[0] == 0
        assert warm_hit == cold_hit
        assert warm_secret is None
        assert warm_empty is not None and warm_empty["top_topics"] == ["Systems Map"]

        # 3. Defensive clone isolation
        warm_hit["hits"][0]["title"] = "MUTATED"
        warm_hit["hits"][0]["bullets"].append("EVIL_BULLET")
        warm_empty["top_topics"].append("EVIL_TOPIC")
        warm_hit_2 = vm.recall_for_mcp("Aurora Engine")
        warm_empty_2 = vm.recall_for_mcp(None)
        assert warm_hit_2 == cold_hit
        assert warm_empty_2 is not None and warm_empty_2["top_topics"] == ["Systems Map"]

        # 4. Same-size edit with `os.utime()` pinned back to exact original mtime MUST invalidate via `st_ctime_ns`!
        orig_st = p_arch.stat()
        orig_text = p_arch.read_text(encoding="utf-8")
        edited_text = orig_text.replace("AAA111", "BBB222")
        assert len(edited_text.encode("utf-8")) == len(orig_text.encode("utf-8"))
        p_arch.write_text(edited_text, encoding="utf-8")
        os.utime(p_arch, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        new_st = p_arch.stat()
        assert new_st.st_size == orig_st.st_size
        assert new_st.st_mtime_ns == orig_st.st_mtime_ns

        after_utime_edit = vm.recall_for_mcp("Aurora Engine")
        assert after_utime_edit is not None
        assert "BBB222" in after_utime_edit["hits"][0]["summary"]
        assert "AAA111" not in after_utime_edit["hits"][0]["summary"]
        assert parse_calls[0] == 1  # ONLY the single modified file was re-parsed!

        # 5. Swapping file to a symlink MUST exclude it immediately (zero symlink follow!)
        outside_secret = tmp_path / "outside_leak.md"
        outside_secret.write_text("# Aurora Engine\n\n> OUTSIDE_SYMLINK_SECRET_999\n", encoding="utf-8")
        p_arch.unlink()
        p_arch.symlink_to(outside_secret)
        after_sym = vm.recall_for_mcp("Aurora Engine")
        assert after_sym is None or "OUTSIDE_SYMLINK_SECRET_999" not in json.dumps(after_sym)

        # 6. Multi-threaded concurrent recall safety
        def _kv_worker(_i: int) -> bool:
            res = vm.recall_for_mcp("Systems Map")
            return res is not None and len(res["hits"]) == 1

        with ThreadPoolExecutor(max_workers=8) as pool:
            assert all(pool.map(_kv_worker, range(24)))
    finally:
        store.close()


def test_knowledge_vault_nofollow_fifo_oversized_and_0600_hardening(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_kv_io"
    vault_dir = tmp_path / "vault_kv_io"
    store = HubStore(hub_dir)
    try:
        vm = knowledge_vault.KnowledgeVaultManager(hub_dir, hub_store=store)
        vm.init_vault_skeleton(str(vault_dir))
        outside_file = tmp_path / "outside_target.txt"
        outside_file.write_text("OUTSIDE_DO_NOT_READ_OR_APPEND\n", encoding="utf-8")

        # 1. `_append_trigger_run`: enforces 0o600 via fchmod, refuses symlink & FIFO
        vm._append_trigger_run({"id": "run_1", "action": "lint", "llm_called": False})
        assert stat.S_IMODE(vm.runs_path.stat().st_mode) == 0o600
        os.chmod(vm.runs_path, 0o644)
        vm._append_trigger_run({"id": "run_2", "action": "compile", "llm_called": True})
        assert stat.S_IMODE(vm.runs_path.stat().st_mode) == 0o600
        runs = vm.list_trigger_runs(limit=10)
        assert [r["id"] for r in runs] == ["run_2", "run_1"]

        # Replace runs_path with symlink -> append MUST NOT touch outside_file & list MUST return []
        vm.runs_path.unlink()
        vm.runs_path.symlink_to(outside_file)
        vm._append_trigger_run({"id": "run_sym_evil", "action": "lint"})
        assert outside_file.read_text(encoding="utf-8") == "OUTSIDE_DO_NOT_READ_OR_APPEND\n"
        assert vm.list_trigger_runs(limit=10) == []

        # Replace runs_path with FIFO -> neither append nor list may hang!
        vm.runs_path.unlink()
        _make_fifo(vm.runs_path)
        t0 = time.monotonic()
        vm._append_trigger_run({"id": "run_fifo_evil"})
        assert vm.list_trigger_runs(limit=10) == []
        assert (time.monotonic() - t0) < 1.0

        # Oversized runs_path (> 4 MiB) -> list_trigger_runs rejects cleanly
        vm.runs_path.unlink()
        vm.runs_path.write_bytes(b'{"id":"big"}\n' * 400_000)
        assert vm.runs_path.stat().st_size > knowledge_vault._MAX_TRIGGER_RUNS_READ_BYTES
        assert vm.list_trigger_runs(limit=10) == []

        # 2. `_parse_wiki_log` (`L1068`): rejects symlink, FIFO, oversized
        log_path = vault_dir / "wiki" / "log.md"
        log_path.unlink()
        log_path.symlink_to(outside_file)
        assert knowledge_vault._parse_wiki_log(vault_dir) == []
        log_path.unlink()
        _make_fifo(log_path)
        t0 = time.monotonic()
        assert knowledge_vault._parse_wiki_log(vault_dir) == []
        assert (time.monotonic() - t0) < 1.0
        log_path.unlink()
        log_path.write_bytes(b"## [2026-12-27] ingest | x\n" + (b"A" * (knowledge_vault._MAX_VAULT_MARKDOWN_READ_BYTES + 128)))
        assert knowledge_vault._parse_wiki_log(vault_dir) == []

        # 3. `_scan_pending_vault_files` (`L1337`): rejects symlink, FIFO, oversized
        inbox_dir = vault_dir / "raw" / "Inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        (inbox_dir / "good-note.md").write_text("# Valid Pending Note\n\n" + ("Substantive body. " * 10), encoding="utf-8")
        (inbox_dir / "sym-note.md").symlink_to(outside_file)
        _make_fifo(inbox_dir / "fifo-note.md")
        (inbox_dir / "huge-note.md").write_bytes(b"# Huge\n\n" + (b"B" * (knowledge_vault._MAX_VAULT_MARKDOWN_READ_BYTES + 64)))
        t0 = time.monotonic()
        p_cnt, p_files = knowledge_vault._scan_pending_vault_files(
            vault_dir, index_blob="", concepts=[], limit=10
        )
        assert (time.monotonic() - t0) < 1.0
        assert p_cnt == 1
        assert [f["rel_path"] for f in p_files] == ["raw/Inbox/good-note.md"]

        # 4. `_control_entry_fingerprint` (`L1398`): symlink, FIFO (no block), oversized
        fifo_ctrl = _make_fifo(vault_dir / "fifo-ctrl.md")
        t0 = time.monotonic()
        fp_fifo = knowledge_vault._control_entry_fingerprint(fifo_ctrl)
        assert (time.monotonic() - t0) < 1.0
        assert fp_fifo[0] == "other"
        huge_ctrl = vault_dir / "huge-ctrl.md"
        huge_ctrl.write_bytes(b"C" * (knowledge_vault._MAX_VAULT_MARKDOWN_READ_BYTES + 64))
        assert knowledge_vault._control_entry_fingerprint(huge_ctrl)[0] == "oversized"

        # 5. `run_fast_lint` (`L1799`), `get_lightweight_counts` (`L2132`), `get_overview` (`L2239`):
        # symlink & FIFO on `wiki/_index.md` and `wiki/_summaries.md` MUST not hang or leak!
        idx_path = vault_dir / "wiki" / "_index.md"
        sum_path = vault_dir / "wiki" / "_summaries.md"
        idx_path.unlink()
        idx_path.symlink_to(outside_file)
        sum_path.unlink()
        _make_fifo(sum_path)
        t0 = time.monotonic()
        lint_res = vm.run_fast_lint(vault_dir)
        counts_res = vm.get_lightweight_counts(vault_dir)
        ov_res = vm.get_overview()
        assert (time.monotonic() - t0) < 2.0
        assert lint_res["status"] in {"healthy", "needs_attention"}
        assert counts_res["pending_vault_total"] == 1
        assert ov_res["configured"] is True
        assert "OUTSIDE_DO_NOT_READ_OR_APPEND" not in json.dumps(ov_res, ensure_ascii=False)
    finally:
        store.close()


# ===========================================================================
# 3. voice_recall.rank_voice_windows Cache, Invalidation & Concurrency
# ===========================================================================


def test_voice_recall_cache_parity_warm_hit_invalidation_and_mt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    voice_recall.clear_voice_recall_cache()
    hub_dir = tmp_path / "hub_vr_cache"
    store = HubStore(hub_dir)
    try:
        base_now = now_ms()
        exp_ts = base_now + 60_000
        pad = "背景铺垫与讨论常规内容。" * 85
        _ingest_voice(
            store,
            "vr_1",
            t_start=base_now - 120_000,
            text=f"{pad} 昨天讨论的量子引擎和星河计划部署细节。",
            session_id="sess-a",
        )
        _ingest_voice(
            store,
            "vr_2",
            t_start=base_now - 110_000,
            text="补充星河计划的灰度验收方案和监控指标。",
            session_id="sess-a",
            valid_until=exp_ts,
        )
        _ingest_voice(
            store,
            "vr_3",
            t_start=base_now - 100_000,
            text="关于钛合金支架与散热模组的结构评估。",
            session_id="sess-b",
        )
        comp = store.compact_l1_index(dry_run=False, vacuum=False)
        assert comp["tiered_events"] >= 1

        q_quantum = "之前录音里提到的量子引擎和星河计划"
        q_titanium = "上次语音提到的钛合金支架和散热模组"

        with closing(_open_ro(store.db_path)) as conn:
            # Cold populates cache
            cold_1 = voice_recall.rank_voice_windows(
                conn, q_quantum, project="proj-w4f", blobs=store.blobs
            )
            assert set(cold_1) == {"vr_1", "vr_2"}

            # Warm hit MUST execute ZERO json.loads / verify_blob_text / ambient classification!
            json_calls = [0]
            blob_calls = [0]
            amb_calls = [0]
            orig_loads = voice_recall.json.loads
            orig_verify = store.blobs.verify_blob_text
            orig_amb = voice_recall.classify_ambient_media_signal

            def spy_loads(s: Any, *a: Any, **kw: Any) -> Any:
                json_calls[0] += 1
                return orig_loads(s, *a, **kw)

            def spy_verify(sha: str) -> str | None:
                blob_calls[0] += 1
                return orig_verify(sha)

            def spy_amb(ev: Any) -> dict[str, Any]:
                amb_calls[0] += 1
                return orig_amb(ev)

            monkeypatch.setattr(voice_recall.json, "loads", spy_loads)
            monkeypatch.setattr(store.blobs, "verify_blob_text", spy_verify)
            monkeypatch.setattr(voice_recall, "classify_ambient_media_signal", spy_amb)

            warm_1 = voice_recall.rank_voice_windows(
                conn, q_quantum, project="proj-w4f", blobs=store.blobs
            )
            warm_2 = voice_recall.rank_voice_windows(
                conn, q_titanium, project="proj-w4f", blobs=store.blobs
            )
            assert json_calls[0] == 0
            assert blob_calls[0] == 0
            assert amb_calls[0] == 0
            assert warm_1 == cold_1
            assert warm_2 == ["vr_3"]

            # Defensive copy isolation
            warm_1.append("EVIL_VOICE_ID")
            warm_1_again = voice_recall.rank_voice_windows(
                conn, q_quantum, project="proj-w4f", blobs=store.blobs
            )
            assert "EVIL_VOICE_ID" not in warm_1_again
            assert warm_1_again == cold_1

            # Separate `max_rows` key works independently
            limited = voice_recall.rank_voice_windows(
                conn, q_titanium, project="proj-w4f", blobs=store.blobs, max_rows=1
            )
            assert limited == ["vr_3"]

        # valid_until expiry crossing invalidates immediately
        monkeypatch.setattr(voice_recall, "now_ms", lambda: exp_ts + 1)
        with closing(_open_ro(store.db_path)) as conn:
            after_exp = voice_recall.rank_voice_windows(
                conn, q_quantum, project="proj-w4f", blobs=store.blobs
            )
            assert after_exp == ["vr_1"]
        monkeypatch.setattr(voice_recall, "now_ms", now_ms)

        # In-process `local_only` & `deleted=1` invalidation
        with store._tx(True) as wconn:
            wconn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id='vr_3'")
        with closing(_open_ro(store.db_path)) as conn:
            assert (
                voice_recall.rank_voice_windows(
                    conn, q_titanium, project="proj-w4f", blobs=store.blobs
                )
                == []
            )

        # Cross-process WAL write restores `vr_3` -> detected immediately on fresh RO conn
        subprocess.check_call(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3; "
                    f"c = sqlite3.connect({str(store.db_path)!r}, isolation_level=None); "
                    "c.execute('PRAGMA wal_autocheckpoint=0'); "
                    "c.execute(\"UPDATE raw_events SET privacy_tier='shareable' WHERE id='vr_3'\"); "
                    "c.close()"
                ),
            ]
        )
        with closing(_open_ro(store.db_path)) as conn:
            assert voice_recall.rank_voice_windows(
                conn, q_titanium, project="proj-w4f", blobs=store.blobs
            ) == ["vr_3"]

        # Ambient media / low-signal reassessment via cross-process WAL update excludes `vr_3`
        subprocess.check_call(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3; "
                    f"c = sqlite3.connect({str(store.db_path)!r}, isolation_level=None); "
                    "c.execute('PRAGMA wal_autocheckpoint=0'); "
                    "c.execute(\"UPDATE raw_events SET event_json=json_set(event_json, '$.context.speech_ratio', 0.01) WHERE id='vr_3'\"); "
                    "c.close()"
                ),
            ]
        )
        with closing(_open_ro(store.db_path)) as conn:
            assert (
                voice_recall.rank_voice_windows(
                    conn, q_titanium, project="proj-w4f", blobs=store.blobs
                )
                == []
            )

        # On-disk L0.5 blob corruption without SQLite change invalidates & fails closed
        with closing(_open_ro(store.db_path)) as conn:
            sha = conn.execute(
                "SELECT body_blob_sha256 FROM raw_events WHERE id='vr_1'"
            ).fetchone()["body_blob_sha256"]
            assert sha
            store.blobs._path_for(sha).write_text("CORRUPTED_VOICE_BLOB", encoding="utf-8")
            after_corrupt = voice_recall.rank_voice_windows(
                conn, q_quantum, project="proj-w4f", blobs=store.blobs
            )
            assert "vr_1" not in after_corrupt

        # Multi-threaded safety
        def _vr_worker(_i: int) -> list[str]:
            with closing(_open_ro(store.db_path)) as conn:
                return voice_recall.rank_voice_windows(
                    conn, q_quantum, project="proj-w4f", blobs=store.blobs
                )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_vr_worker, range(24)))
        assert all("vr_1" not in r for r in results)
    finally:
        store.close()


# ===========================================================================
# 4. semantic.embed_texts_direct Bounded Short-Query LRU Cache
# ===========================================================================


class _CountingFakeEmbedder:
    def __init__(self, salt: float = 1.0) -> None:
        self.salt = salt
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str], batch_size: int = 64) -> list[list[float]]:
        self.calls.append(list(texts))
        out: list[list[float]] = []
        for t in texts:
            seed = float((sum(ord(c) for c in t) % 89) + 1) * self.salt
            out.append([seed, 2.0, 0.5, 0.25])
        return out


def test_semantic_embed_texts_direct_lru_isolation_defensive_copy_and_mt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    np = pytest.importorskip("numpy")
    semantic.clear_direct_embed_cache()
    fake_a = _CountingFakeEmbedder(salt=1.0)
    monkeypatch.setattr(semantic, "get_embedder", lambda _model: fake_a)

    # 1. Cold miss + warm hit + defensive writable copy isolation
    v1 = semantic.embed_texts_direct(["recall latency budget"], model_name="model-a")
    assert len(fake_a.calls) == 1
    assert v1.shape == (1, 4)
    v1_snap = v1.copy()
    v1[0, 0] = 999.0  # Mutate caller's returned array!

    v2 = semantic.embed_texts_direct(["recall latency budget"], model_name="model-a")
    assert len(fake_a.calls) == 1  # Warm hit!
    assert np.array_equal(v2, v1_snap)

    # 2. Partial batch hit embeds ONLY the missing text
    v_pair = semantic.embed_texts_direct(
        ["recall latency budget", "vault nofollow hardening"], model_name="model-a"
    )
    assert len(fake_a.calls) == 2
    assert fake_a.calls[-1] == ["vault nofollow hardening"]
    assert np.array_equal(v_pair[0], v1_snap[0])

    # 3. Different model_name does NOT collide
    _ = semantic.embed_texts_direct(["recall latency budget"], model_name="model-b")
    assert len(fake_a.calls) == 3

    # 4. Swapping embedder instance invalidates cleanly (zero stale fake vectors!)
    fake_b = _CountingFakeEmbedder(salt=3.0)
    monkeypatch.setattr(semantic, "get_embedder", lambda _model: fake_b)
    v_new_emb = semantic.embed_texts_direct(["recall latency budget"], model_name="model-a")
    assert len(fake_b.calls) == 1
    assert not np.array_equal(v_new_emb, v1_snap)

    # 5. Bulk batch (> _DIRECT_EMBED_CACHE_MAX_BATCH) bypasses & does NOT evict hot query cache
    bulk_texts = [f"bulk doc chunk {i}" for i in range(semantic._DIRECT_EMBED_CACHE_MAX_BATCH + 4)]
    _ = semantic.embed_texts_direct(bulk_texts, model_name="model-a")
    assert len(fake_b.calls) == 2
    _ = semantic.embed_texts_direct(["recall latency budget"], model_name="model-a")
    assert len(fake_b.calls) == 2  # Still cached!

    # 6. Bounded LRU eviction (`max_entries=256`)
    semantic.clear_direct_embed_cache()
    fake_lru = _CountingFakeEmbedder(salt=1.0)
    monkeypatch.setattr(semantic, "get_embedder", lambda _model: fake_lru)
    cap = semantic._DIRECT_EMBED_CACHE_MAX_ENTRIES
    assert cap == 256
    for i in range(cap):
        semantic.embed_texts_direct([f"q_{i}"], model_name="m-lru")
    assert len(semantic._DIRECT_EMBED_CACHE) == cap
    # Touch q_0 to make it MRU; next insert MUST evict q_1 while retaining q_0
    semantic.embed_texts_direct(["q_0"], model_name="m-lru")
    calls_before = len(fake_lru.calls)
    semantic.embed_texts_direct(["q_overflow"], model_name="m-lru")
    assert len(semantic._DIRECT_EMBED_CACHE) == cap
    assert len(fake_lru.calls) == calls_before + 1
    # q_0 still warm hit; q_1 evicted -> miss!
    semantic.embed_texts_direct(["q_0"], model_name="m-lru")
    assert len(fake_lru.calls) == calls_before + 1
    semantic.embed_texts_direct(["q_1"], model_name="m-lru")
    assert len(fake_lru.calls) == calls_before + 2

    # 7. Multi-threaded concurrency
    def _emb_worker(i: int) -> tuple[int, int]:
        arr = semantic.embed_texts_direct([f"mt_query_{i % 8}"], model_name="m-mt")
        arr[0, 0] = -123.0
        return tuple(arr.shape)

    with ThreadPoolExecutor(max_workers=8) as pool:
        shapes = list(pool.map(_emb_worker, range(64)))
    assert all(s == (1, 4) for s in shapes)


# ===========================================================================
# 5. P1 MVCC `read_snapshot()` Cache-Poisoning Prevention (Browser & Voice)
# ===========================================================================


def test_read_snapshot_concurrent_revocation_never_poisons_v2_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduces the pinned-WAL-read-mark exploit (`#885`) and proves zero `V2` cache poisoning.

    When `HubStore(..., read_only=True).read_snapshot()` pins a WAL read-mark at `V1` and a
    concurrent writer commits `V2` revoking `local_only` / `deleted=1` rows:
      1. In-flight `snap_conn` MUST NOT cache pre-revocation `V1` rows under `db_token = V2`.
      2. Both concurrent `V2` readers AND post-close sequential `ro_store.read_snapshot()` calls
         MUST return 0 revoked events for BOTH `browser_context` and `voice_recall`.
      3. Warm `read_snapshot()` calls on steady-state `V2` MUST still hit the cache (0 re-scans).
      4. Non-`query_only` transactions (`in_transaction and not query_only`) MUST bypass cache.
    """
    browser_context.clear_high_signal_recall_cache()
    voice_recall.clear_voice_recall_cache()

    hub_dir = tmp_path / "hub_mvcc_poison"
    rw_store = HubStore(hub_dir)
    ro_store = HubStore(hub_dir, read_only=True)
    try:
        base_now = now_ms()
        _ingest_browser_page(
            rw_store,
            "ev_b1",
            kind="page_read",
            title="Valkyrie Secret Launch Plan",
            text="Confidential Valkyrie rollout schedule before revocation.",
            url="https://docs.example.org/valkyrie-plan",
            project="proj-mvcc",
            t_start=base_now - 60_000,
        )
        _ingest_browser_page(
            rw_store,
            "ev_b_keep",
            kind="page_read",
            title="Atlas Public Architecture",
            text="Atlas open reference documentation for steady-state warm hits.",
            url="https://docs.example.org/atlas-arch",
            project="proj-mvcc",
            t_start=base_now - 50_000,
        )
        _ingest_voice(
            rw_store,
            "ev_v1",
            t_start=base_now - 40_000,
            text="刚才讨论的瓦尔基里机密发布方案与时间表。",
            project="proj-mvcc",
            session_id="mvcc-v1",
        )
        _ingest_voice(
            rw_store,
            "ev_v_keep",
            t_start=base_now - 30_000,
            text="补充阿特拉斯公共架构和基准评测结论。",
            project="proj-mvcc",
            session_id="mvcc-v2",
        )

        # Keep a persistent writer connection open (normal Hub server WAL state)
        wconn = sqlite3.connect(str(rw_store.db_path), isolation_level=None)
        try:
            q_voice_revoked = "之前录音里提到的瓦尔基里机密发布方案"
            q_voice_keep = "上次语音提到的阿特拉斯公共架构和基准评测"

            # Phase A: `privacy_tier='local_only'` revocation while `read_snapshot()` is open
            with ro_store.read_snapshot() as snap_conn:
                assert snap_conn.in_transaction
                assert int(snap_conn.execute("PRAGMA query_only").fetchone()[0]) == 1

                # Concurrent writer commits V2 revoking both `ev_b1` and `ev_v1` to `local_only`
                wconn.execute(
                    "UPDATE raw_events SET privacy_tier='local_only' WHERE id IN ('ev_b1', 'ev_v1')"
                )

                # In-flight `snap_conn` misses V2 cache -> queries fresh autocommit RO -> sees V2!
                in_flight_bc = browser_context.recall_high_signal_objects(
                    snap_conn,
                    query="Valkyrie",
                    project="proj-mvcc",
                    days=0,
                    now=base_now,
                    blobs=ro_store.blobs,
                )
                in_flight_vr = voice_recall.rank_voice_windows(
                    snap_conn,
                    q_voice_revoked,
                    project="proj-mvcc",
                    blobs=ro_store.blobs,
                )
                assert in_flight_bc == []
                assert in_flight_vr == []

                # Concurrent fresh V2 reader MUST also observe 0 revoked events
                with closing(_open_ro(rw_store.db_path)) as v2_conn:
                    assert (
                        browser_context.recall_high_signal_objects(
                            v2_conn,
                            query="Valkyrie",
                            project="proj-mvcc",
                            days=0,
                            now=base_now,
                            blobs=ro_store.blobs,
                        )
                        == []
                    )
                    assert (
                        voice_recall.rank_voice_windows(
                            v2_conn,
                            q_voice_revoked,
                            project="proj-mvcc",
                            blobs=ro_store.blobs,
                        )
                        == []
                    )

            # Post-close sequential `ro_store.read_snapshot()` MUST STILL return 0 revoked events
            with ro_store.read_snapshot() as post_conn:
                assert (
                    browser_context.recall_high_signal_objects(
                        post_conn,
                        query="Valkyrie",
                        project="proj-mvcc",
                        days=0,
                        now=base_now,
                        blobs=ro_store.blobs,
                    )
                    == []
                )
                assert (
                    voice_recall.rank_voice_windows(
                        post_conn,
                        q_voice_revoked,
                        project="proj-mvcc",
                        blobs=ro_store.blobs,
                    )
                    == []
                )

                # Warm `read_snapshot()` hit check: steady-state queries MUST hit cache with 0 re-scans!
                bc_clean_calls = [0]
                vr_json_calls = [0]
                orig_bc_clean = browser_context._clean_agent_text
                orig_vr_loads = voice_recall.json.loads

                def _spy_bc_clean(v: Any, max_len: int) -> str:
                    bc_clean_calls[0] += 1
                    return orig_bc_clean(v, max_len)

                def _spy_vr_loads(s: Any, *a: Any, **kw: Any) -> Any:
                    vr_json_calls[0] += 1
                    return orig_vr_loads(s, *a, **kw)

                monkeypatch.setattr(browser_context, "_clean_agent_text", _spy_bc_clean)
                monkeypatch.setattr(voice_recall.json, "loads", _spy_vr_loads)

                keep_bc = browser_context.recall_high_signal_objects(
                    post_conn,
                    query="Atlas Public Architecture",
                    project="proj-mvcc",
                    days=0,
                    now=base_now,
                    blobs=ro_store.blobs,
                )
                keep_vr = voice_recall.rank_voice_windows(
                    post_conn,
                    q_voice_keep,
                    project="proj-mvcc",
                    blobs=ro_store.blobs,
                )
                assert [it["evidence_id"] for it in keep_bc] == ["ev_b_keep"]
                assert keep_vr == ["ev_v_keep"]
                assert bc_clean_calls[0] == 0
                assert vr_json_calls[0] == 0

            monkeypatch.undo()

            # Phase B: `deleted=1` revocation while `read_snapshot()` is open
            with ro_store.read_snapshot() as snap_conn2:
                wconn.execute(
                    "UPDATE raw_events SET deleted=1 WHERE id IN ('ev_b_keep', 'ev_v_keep')"
                )
                assert (
                    browser_context.recall_high_signal_objects(
                        snap_conn2,
                        query="Atlas Public Architecture",
                        project="proj-mvcc",
                        days=0,
                        now=base_now,
                        blobs=ro_store.blobs,
                    )
                    == []
                )
                assert (
                    voice_recall.rank_voice_windows(
                        snap_conn2,
                        q_voice_keep,
                        project="proj-mvcc",
                        blobs=ro_store.blobs,
                    )
                    == []
                )

            with ro_store.read_snapshot() as post_conn2:
                assert (
                    browser_context.recall_high_signal_objects(
                        post_conn2,
                        query="Atlas Public Architecture",
                        project="proj-mvcc",
                        days=0,
                        now=base_now,
                        blobs=ro_store.blobs,
                    )
                    == []
                )
                assert (
                    voice_recall.rank_voice_windows(
                        post_conn2,
                        q_voice_keep,
                        project="proj-mvcc",
                        blobs=ro_store.blobs,
                    )
                    == []
                )

            # Phase C: Fallback to uncached `conn` when `_open_fresh_ro_conn` returns None
            # (MUST NEVER populate shared cache from `snap_conn`'s rows!)
            wconn.execute(
                "UPDATE raw_events SET deleted=0 WHERE id IN ('ev_b_keep', 'ev_v_keep')"
            )
            browser_context.clear_high_signal_recall_cache()
            voice_recall.clear_voice_recall_cache()
            monkeypatch.setattr(browser_context, "_open_fresh_ro_conn", lambda _p: None)
            monkeypatch.setattr(voice_recall, "_open_fresh_ro_conn", lambda _p: None)
            with ro_store.read_snapshot() as snap_fallback:
                wconn.execute(
                    "UPDATE raw_events SET deleted=1 WHERE id IN ('ev_b_keep', 'ev_v_keep')"
                )
                _ = browser_context.recall_high_signal_objects(
                    snap_fallback,
                    query="Atlas Public Architecture",
                    project="proj-mvcc",
                    days=0,
                    now=base_now,
                    blobs=ro_store.blobs,
                )
                _ = voice_recall.rank_voice_windows(
                    snap_fallback,
                    q_voice_keep,
                    project="proj-mvcc",
                    blobs=ro_store.blobs,
                )
                assert len(browser_context._HIGH_SIGNAL_RECALL_CACHE) == 0
                assert len(voice_recall._VOICE_RECALL_CACHE) == 0

            # Phase D: `in_transaction and not query_only` bypasses cache completely
            monkeypatch.undo()
            wconn.execute("BEGIN")
            wconn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            assert wconn.in_transaction
            assert browser_context._conn_db_identity_and_token(wconn) == (None, None, False)
            assert voice_recall._conn_db_identity_and_token(wconn) == (None, None, False)
            wconn.execute("ROLLBACK")
        finally:
            wconn.close()
    finally:
        ro_store.close()
        rw_store.close()
