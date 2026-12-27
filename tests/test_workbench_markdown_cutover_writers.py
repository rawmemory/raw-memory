"""Race the owner-approved upgrade against already prepared SQLite L3 writes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from threading import Event

import pytest
from test_file_historical_backfill import Caller, cards, ingest, run
from test_workbench_markdown_upgrade import (
    CONFIRM,
    _confirm,
    _event,
    _legacy,
    _open,
    _preview,
    _snapshot,
)
from test_workbench_owner_markdown import CHAT, NOTE, SOURCE, TIMELINE

from context_eval import workbench_owner_memory
from context_hub.curation_safety import StaleCurationError
from context_hub.dream_runner import _apply_structured_dream_payload
from context_hub.md_memory import MarkdownMemoryStore, migrate_sqlite_to_markdown_memory
from context_hub.store import HubStore, HubStoreError


def _daily(store):
    brief = {
        "evidence_revisions": {}, "valid_evidence_ids": [], "memory_revisions": {},
        "episode_revisions": {}, "decision_revisions": {}, "markdown_authority": False,
    }
    return _apply_structured_dream_payload(
        store, parsed={}, brief=brief, curator_agent="fixture", allow_local_only=False,
    )


@pytest.mark.parametrize("writer", ["owner", "daily", "history"])
def test_waiting_writer_rechecks_after_real_upgrade_fence(tmp_path, monkeypatch, writer):
    ids, _ = _legacy(tmp_path)
    with closing(HubStore(tmp_path)) as store, _open(tmp_path) as client:
        if writer == "history":
            caller = Caller(*ingest(store, 1))
            operation = partial(run, store, caller)
        elif writer == "daily":
            operation = partial(_daily, store)
        else:
            operation = partial(store.save_manual_memory, {**NOTE, "evidence_ids": [ids[0]]})
        preview = _preview(client)
        before = _snapshot(tmp_path)
        original = store._begin_with_retry
        rename = Path.rename
        prepared, fenced, waiting, release = (Event() for _ in range(4))

        def pause_before_reservation(conn, **kwargs):
            if not prepared.is_set():
                prepared.set()
                assert fenced.wait(10)
                conn.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
            return original(conn, **kwargs)

        def hold_publication(path, target):
            if Path(target) == tmp_path / "memory":
                fenced.set()
                assert release.wait(10)
            return rename(path, target)

        monkeypatch.setattr(store, "_begin_with_retry", pause_before_reservation)
        monkeypatch.setattr(Path, "rename", hold_publication)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(operation)
            try:
                if not prepared.wait(10):
                    pytest.fail(f"writer never requested SQLite lock: {pending.result(timeout=1)}")
                migration = pool.submit(client.post, CONFIRM, json=_confirm(preview))
                assert fenced.wait(10) and waiting.wait(10) and not pending.done()
            finally:
                release.set()
            assert migration.result(timeout=10).status_code == 200
            error = HubStoreError if writer == "owner" else StaleCurationError
            with pytest.raises(error, match="[Mm]emory stor(age|e) changed") as exc:
                pending.result(timeout=10)
            if writer == "owner":
                assert exc.value.status == 409
            if writer == "history":
                assert caller.prompts
        assert _snapshot(tmp_path) == before
        active = MarkdownMemoryStore(tmp_path / "memory")
        assert active.get_card("mem_owner").body == "第一条人工修改"
        assert len(cards(active)) == preview["counts"]["cards"]


@pytest.mark.parametrize("case", [
    "save", "remember", "delete", "correct", "retract", "project", "self", "annotate", "revert",
])
def test_upgrade_between_store_dispatch_and_transaction(tmp_path, monkeypatch, case):
    ids, _ = _legacy(tmp_path)
    with closing(HubStore(tmp_path)) as store:
        operations = {
            "save": lambda: store.save_manual_memory({**NOTE, "evidence_ids": [ids[0]]}),
            "remember": lambda: store.remember_from_agent(**NOTE, source_quote=NOTE["body"]),
            "delete": lambda: store.delete_memory("mem_owner"),
            "correct": lambda: store.correct_decision("dec_active", statement="Changed", evidence_ids=ids),
            "retract": lambda: store.retract_decision("dec_active"),
            "project": lambda: store.upsert_project_profile({"project": "alpha", "summary": "Changed"}),
            "self": lambda: store.upsert_user_profile({"static_traits": ["Changed"]}),
            "annotate": lambda: store.annotate_dream_diff("diff", "Changed"),
            "revert": lambda: store.revert_dream_diff("diff"),
        }
        original = store._transaction
        before = _snapshot(tmp_path)
        with store._tx(False) as db:
            raw_count = db.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]

        @contextmanager
        def switch(write, **kwargs):
            if write and not store.markdown_authority:
                migrate_sqlite_to_markdown_memory(store, preserve_card_ids=True)
            with original(write, **kwargs) as conn:
                yield conn

        monkeypatch.setattr(store, "_transaction", switch)
        with pytest.raises(HubStoreError, match="memory store changed") as exc:
            operations[case]()
        assert exc.value.status == 409 and store.markdown_authority
        assert _snapshot(tmp_path) == before
        with store._tx(False) as db:
            assert db.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == raw_count


def test_stale_workbench_actions_report_refresh_without_writing_either_library(tmp_path, monkeypatch):
    ids, _ = _legacy(tmp_path)
    before = _snapshot(tmp_path)
    with _open(tmp_path) as client:
        assert client.post(CONFIRM, json=_confirm(_preview(client))).status_code == 200
        ms = MarkdownMemoryStore(tmp_path / "memory")
        initial = cards(ms)
        # Simulate a route that made its legacy dispatch decision immediately before publication.
        monkeypatch.setattr(workbench_owner_memory, "active", lambda store: False)
        base = {"artifact_type": "memory", "target_id": "mem_owner"}
        review = {"fingerprint": "0" * 64, "confirmed": True, "values": ["Edited"]}
        for path, payload in (
            (TIMELINE + "/create", NOTE),
            (TIMELINE + "/feedback", {**base, "verdict": "accurate"}),
            (TIMELINE + "/annotate", {**base, "body": "Edited"}),
            (TIMELINE + "/annotate", {"artifact_type": "decision", "target_id": "dec_active", "body": "Edited"}),
            (TIMELINE + "/restore", base),
            (SOURCE, {**NOTE, "event_id": ids[0]}),
            (CHAT, {"items": [{**NOTE, "evidence_ids": [ids[0]]}]}),
            ("/api/memory/mem_owner/wake", {}),
            ("/api/memory/profile-review", {**review, "kind": "self", "key": "self"}),
            ("/api/memory/proposal-review", {**review, "key": "mem_review"}),
        ):
            response = client.post(path, json=payload)
            assert response.status_code == 409 and "刷新" in response.text, (path, response.text)
        assert cards(ms) == initial
        assert _snapshot(tmp_path) == before


def test_in_memory_nested_batch_works_without_markdown_and_raw_writes_need_no_authority_probe(
    tmp_path, monkeypatch,
):
    with closing(HubStore(tmp_path, in_memory=True)) as store:
        with store.batch_write(), store.batch_write():
            evidence = _event(store, "manual")
            saved = store.save_manual_memory({**NOTE, "evidence_ids": [evidence]}, sync_md=False)
        with store._tx(False) as db:
            assert db.execute("SELECT id FROM memories").fetchone()[0] == saved["id"]

    with closing(HubStore(tmp_path / "disk")) as store:
        def unexpected(_):
            pytest.fail("ordinary raw transactions must not probe the memory tree")

        monkeypatch.setattr(HubStore, "markdown_authority", property(unexpected))
        with store.batch_write():
            assert _event(store, "capture")
