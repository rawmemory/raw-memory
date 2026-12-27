"""A project name and last activity are themselves disclosures."""

import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from context_hub import semantic
from context_hub import store as store_module
from context_hub.delivery import external_delivery
from context_hub.md_memory import migrate_sqlite_to_markdown_memory
from context_hub.models import now_ms
from context_hub.store import HubStore


def _add(hub, slug, at, *, bound=False, voice=False):
    result = hub.ingest_event({
        "source": "voice" if voice else "notes.manual",
        "kind": "transcript_segment" if voice else "note",
        "actor": "owner", "project": slug, "t_start": at,
        "content": {"text": "Review the garden design drawings on Friday with the project team."},
        "context": {"capture_mode": "manual"} if voice else {},
        "provenance": {"connector": "fixture", "source_id": f"{slug}-{at}"},
        "privacy": {"tier": "shareable", "device_bound": bound},
    }, sync_md=False)
    return result["event"]["id"]


def _inventory(hub):
    items = hub.list_projects(agent=True)
    assert hub.list_project_headings() == [
        {"project": p["project"], "active_decisions": p["active_decisions"]} for p in items
    ]
    return {p["project"]: (p["event_count"], p["last_activity_ms"]) for p in items}


@pytest.mark.parametrize("legacy", [False, True])
def test_read_only_inventory_never_shares_counts_between_audiences(tmp_path, legacy):
    when = now_ms() - 6000
    with closing(HubStore(tmp_path, initialize_memory=True)) as writer:
        public = _add(writer, "garden-plans", when)
        _add(writer, "garden-plans", when + 1, bound=True)
        _add(writer, "interior-plans", when + 2, bound=True)
        invalid = _add(writer, "unknown-audience", when + 3)
        with writer._tx(True) as conn:
            conn.execute("UPDATE raw_events SET privacy_tier='unknown' WHERE id=?", (invalid,))
            if legacy:
                conn.execute("DROP INDEX idx_raw_project_active_agent_stats")
                conn.execute("DROP TRIGGER context_track_update")
        with closing(HubStore(tmp_path, read_only=True)) as reader:
            with external_delivery():
                assert _inventory(reader) == {"garden-plans": (1, when)}
            local = {"garden-plans": (2, when + 1), "interior-plans": (1, when + 2)}
            assert _inventory(reader) == _inventory(reader) == local
            with external_delivery():
                assert _inventory(reader) == {"garden-plans": (1, when)}
            writer.update_raw_privacy(public, "local_only")
            assert _inventory(reader) == {**local, "garden-plans": (1, when + 1)}
            with external_delivery():
                assert not _inventory(reader)


def test_recheck_expiry_without_a_write(tmp_path, monkeypatch):
    when = now_ms() - 9000
    with closing(HubStore(tmp_path)) as hub:
        _add(hub, "garden-plans", when)
        recent = _add(hub, "garden-plans", when + 1)
        with hub._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (when + 5, recent))
        for tick, count in ((4, 2), (5, 1), (6, 1), (3, 2)):
            monkeypatch.setattr(store_module, "now_ms", lambda offset=tick: when + offset)
            assert _inventory(hub) == {"garden-plans": (count, when + count - 1)}


def test_lost_voice_blob_cannot_leave_a_cached_project(tmp_path):
    when = now_ms() - 9000
    with closing(HubStore(tmp_path)) as hub:
        rid = _add(hub, "voice-project", when, voice=True)
        digest, _ = hub.blobs.put_text("I will confirm the project review for Friday and send the drawings.")
        with hub._tx(True) as conn:
            conn.execute("UPDATE raw_events SET body_blob_sha256=? WHERE id=?", (digest, rid))
        assert _inventory(hub) == {"voice-project": (1, when)}
        hub.blobs._path_for(digest).unlink()
        assert not _inventory(hub)


@pytest.mark.parametrize("previous", [None, "0"])
def test_overlapping_offline_indexers_restore_environment(monkeypatch, previous):
    if previous is None:
        monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    else:
        monkeypatch.setenv("HF_HUB_OFFLINE", previous)
    inside = threading.Event()
    resume = threading.Event()

    def second_call():
        with store_module._offline_hf_env():
            inside.set()
            assert resume.wait(5)
            assert os.environ["HF_HUB_OFFLINE"] == "1"
            raise RuntimeError("synthetic indexing failure")

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            with store_module._offline_hf_env():
                pending = worker.submit(second_call)
                assert inside.wait(5)
        finally:
            resume.set()
        with pytest.raises(RuntimeError, match="synthetic indexing failure"):
            pending.result(timeout=5)
    assert os.environ.get("HF_HUB_OFFLINE") == previous


def _sql_memory(hub, seq):
    ref = _add(hub, "garden-plans", now_ms() - 6000 + seq)
    return hub.commit_curation_batch({
        "curator_agent": "fixture",
        "memories": [{
            "kind": "preference", "title": f"Cabinet {seq}",
            "body": f"Superseded prototype {seq}", "evidence_ids": [ref],
        }],
    })["committed"]["memories"][0]


class _Vectors(list):
    """A deterministic single-float batch without an optional model or NumPy."""

    ndim = 2

    def __init__(self, texts):
        super().__init__([bytes(4)] * len(texts))
        self.shape = (len(texts), 1)


@pytest.mark.parametrize("preindexed", [False, True])
def test_markdown_backfill_never_reads_or_reembeds_retired_cards(tmp_path, monkeypatch, preindexed):
    inputs = []

    def embed(texts, **kwargs):
        inputs.extend(texts)
        return _Vectors(texts)

    monkeypatch.setattr(semantic, "semantic_available", lambda: True)
    monkeypatch.setattr(semantic, "embed_texts_direct", embed)
    monkeypatch.setattr(store_module, "is_local_semantic_model_ready", lambda model: True)
    with closing(HubStore(tmp_path)) as hub:
        old = _sql_memory(hub, 1)
        if preindexed:
            assert hub.index_semantic(kinds=("memory",))["indexed"] == {"memory": 1}
            assert any("Superseded prototype" in text for text in inputs)
            inputs.clear()
        migrate_sqlite_to_markdown_memory(hub, preserve_card_ids=True)
        hub.delete_memory(old)
        assert not hub.list_memories(agent=True)

        def guard(action, table, col, db, trigger):
            if table in {"memories", "memory_evidence"} or (
                action == sqlite3.SQLITE_PRAGMA and col == "memories"
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with hub.batch_write():
            with hub._tx(False) as conn:
                conn.set_authorizer(guard)
            stats = hub.index_semantic_incremental(offline_only=True, limit=5)
            assert stats["indexed"] == {"memory": 0, "raw": 1, "episode": 1}
            assert not any("Superseded prototype" in text for text in inputs)
            with hub._tx(False) as conn:
                assert not hub._semantic_candidates(
                    conn, query_vec=None, model=semantic.DEFAULT_EMBED_MODEL,
                    item_kind="memory", top_k=3,
                )


@pytest.mark.parametrize("agent", [True, False])
def test_migration_during_embedding_cancels_pending_sql_batches(tmp_path, monkeypatch, agent):
    with closing(HubStore(tmp_path)) as hub:
        for seq in range(2):
            _sql_memory(hub, seq)
        calls = []

        def migrate_while_indexing(texts, **kwargs):
            calls.append(texts)
            assert len(calls) == 1
            migrate_sqlite_to_markdown_memory(hub, preserve_card_ids=True)
            return _Vectors(texts)

        monkeypatch.setattr(semantic, "semantic_available", lambda: True)
        monkeypatch.setattr(semantic, "embed_texts_direct", migrate_while_indexing)
        stats = hub.index_semantic(kinds=("memory",), agent=agent, batch_size=1)
        assert calls and hub.markdown_authority
        assert stats["indexed"] == {"memory": 0}
        with hub._tx(False) as conn:
            assert not conn.execute("SELECT 1 FROM semantic_vectors WHERE item_kind='memory'").fetchone()
