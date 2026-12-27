"""Revoking L0 evidence must survive an offline Markdown volume and process restarts."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub import cli, evidence_withdrawal
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.memory_layout import mark_withdrawal_pending, markdown_withdrawal_pending
from context_hub.store import HubStore

BASE = "/api/v2/md-memory"
TITLE = "PomegranateClock"
BODY = "ApricotYarrow"
QUOTE = "MulberryScroll"
CONTROL = "StainedGlassElm"


class OfflineLibrary(NamedTuple):
    root: Path
    client: TestClient
    raw_id: str
    card_id: str
    rel_path: str
    original_sha: str

    def restore(self) -> None:
        assert not (self.root / "memory").exists()
        (self.root / "disconnected").rename(self.root / "memory")

    def pending(self) -> bool:
        uri = (self.root / "hub.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM withdrawal_jobs WHERE kind='md_memory' AND item=?",
                    (self.raw_id,),
                ).fetchone()
            )


def _open(root: Path) -> TestClient:
    app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _hook(root: Path, project=None) -> str:
    return cli._render_hook_context_output(root, include_dream_hint=False, project=project)


def _assert_hidden(text: str) -> None:
    assert not any(marker in text for marker in (TITLE, BODY, QUOTE))


@pytest.fixture
def offline(tmp_path, monkeypatch):
    for variable in ("HOME", "USERPROFILE", "CFFIXED_USER_HOME"):
        monkeypatch.setenv(variable, str(tmp_path))
    root = tmp_path / "library"
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(root))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with closing(HubStore(root)) as legacy:
        retired = legacy.remember_from_agent(
            title=f"Synthetic review {TITLE}",
            body=f"Store receipts in {BODY}.",
            source_quote=f"The original instruction mentioned {QUOTE}.",
        )["memory"]["id"]
        legacy.remember_from_agent(
            title=f"Independent decision {CONTROL}",
            body="Retain the other checklist.",
            source_quote="The independent checklist should be retained.",
        )
    with _open(root) as client:
        preview = client.post(BASE + "/migration/preview").json()
        confirmed = client.post(
            BASE + "/migration/confirm",
            json={"confirm": True, "preview_id": preview["preview_id"]},
        )
        assert confirmed.status_code == 200 and confirmed.json()["enabled"]
        before = client.get(BASE + "/card", params={"id": retired}).json()
        card = before["card"]
        (raw_id,) = card["evidence_ids"]
        assert card["agent_visible"] and BODY in card["body"]
        assert TITLE in _hook(root) and CONTROL in _hook(root)
        assert TITLE in _hook(root, project="orchard")

        (root / "memory").rename(root / "disconnected")
        removed = client.delete("/api/v2/events/" + raw_id)
        assert removed.status_code == 200 and removed.json()["deleted"]
        assert not (root / "memory").exists()
        _assert_hidden(_hook(root))
        yield OfflineLibrary(root, client, raw_id, retired, card["rel_path"], card["sha256"])


def test_offline_delete_commits_l0_but_retains_the_markdown_job(offline):
    assert offline.pending()
    # Opening a writable store offline will retry the queue. A failed retry
    # must not acknowledge the outstanding Markdown work or create a folder.
    with closing(HubStore(offline.root, initialize_memory=True)) as store:
        assert offline.raw_id in store.raw_log.deleted_ids()
        assert not store.list_raw(q=QUOTE, agent=True)
    assert offline.pending()
    assert not (offline.root / "memory").exists()


@pytest.mark.parametrize("project", [None, "orchard"])
def test_session_start_cannot_emit_the_stale_index_before_retry(offline, project):
    offline.restore()
    # No writable store or API request between reconnecting and SessionStart.
    _assert_hidden(_hook(offline.root, project))


def test_existing_workbench_cannot_return_stale_cards_on_reconnect(offline):
    offline.restore()
    # The original path and digest can still be in the open editor.
    for endpoint, params in (
        ("/card", {"id": offline.card_id}),
        ("/card", {"path": offline.rel_path}),
        (
            "/card",
            {
                "id": offline.card_id,
                "expand_evidence": offline.raw_id,
                "expected_sha256": offline.original_sha,
            },
        ),
        ("/index", {}),
        ("/cards", {"include_archived": "true"}),
    ):
        response = offline.client.get(BASE + endpoint, params=params)
        assert response.status_code in (200, 404, 409, 503)
        _assert_hidden(response.text)
        if response.status_code == 200 and endpoint == "/card":
            assert not response.json()["card"]["agent_visible"]


def _assert_reconciled(offline):
    assert not offline.pending()
    ms = MarkdownMemoryStore(offline.root / "memory")
    card = ms.get_card(offline.card_id)
    assert card and card.status == "retracted" and offline.raw_id not in card.evidence_ids
    _assert_hidden((ms.root / card.rel_path).read_text())
    _assert_hidden(ms.toc_path.read_text())
    _assert_hidden(_hook(offline.root))
    assert CONTROL in _hook(offline.root)
    assert not (ms.root / offline.rel_path).exists()


def test_background_retry_scrubs_original_and_is_idempotent(offline):
    with closing(HubStore(offline.root)) as store:
        offline.restore()
        evidence_withdrawal.flush_updates(store)
        _assert_reconciled(offline)
        evidence_withdrawal.flush_updates(store)
        _assert_reconciled(offline)
        assert store.raw_log.tombstones_path.read_text().count(offline.raw_id) == 1


def test_restart_reconciles_before_serving_the_reconnected_library(offline):
    offline.restore()
    with _open(offline.root) as restarted:
        index = restarted.get(BASE + "/index")
        assert index.status_code == 200 and CONTROL in index.text
        _assert_hidden(index.text)
        _assert_reconciled(offline)


def test_individual_card_still_on_cloud_keeps_original_binding(offline):
    offline.restore()
    root = offline.root
    path = root / "memory" / offline.rel_path
    parked = root / "missing-card"
    path.rename(parked)
    with closing(HubStore(root)) as store:
        assert offline.pending()
        assert markdown_withdrawal_pending(root)
        assert offline.raw_id in (root / "memory/.raw-memory-manifest.json").read_text()
        _assert_hidden(_hook(root))
        _assert_hidden(offline.client.get(BASE + "/index").text)
        parked.rename(path)
        evidence_withdrawal.flush_updates(store)
        _assert_reconciled(offline)


def test_pending_hook_is_read_only_and_never_opens_sqlite(offline, monkeypatch):
    offline.restore()
    before = (offline.root / "memory/MEMORY.md").read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened a DB from SessionStart"))
        _assert_hidden(_hook(offline.root))
        _assert_hidden(_hook(offline.root, project="orchard"))
    assert markdown_withdrawal_pending(offline.root)
    assert before == (offline.root / "memory/MEMORY.md").read_bytes()
    assert offline.pending()


def test_window_focus_check_does_not_scan_cards_or_run_lint(offline, monkeypatch):
    def health():
        response = offline.client.get(BASE + "/status", params={"health_only": "true"})
        assert response.status_code == 200
        return response.json()

    expected = {"enabled": True, "root": str(offline.root / "memory")}
    assert health() == {**expected, "unavailable": True, "reason": "memory_unavailable"}
    offline.restore()
    with closing(HubStore(offline.root)):
        _assert_reconciled(offline)
    for name in ("lint", "list_cards", "_scan_all_cards"):
        monkeypatch.setattr(MarkdownMemoryStore, name, lambda *a, **kw: pytest.fail("full scan"))
    assert health() == {**expected, "unavailable": False}


def test_orphan_fence_after_rollback_recovered_only_by_writable_startup(tmp_path):
    with closing(HubStore(tmp_path, initialize_memory=True)):
        pass
    mark_withdrawal_pending(tmp_path)
    with closing(HubStore(tmp_path, read_only=True)):
        assert markdown_withdrawal_pending(tmp_path)
    with closing(HubStore(tmp_path, initialize_memory=True)):
        assert not markdown_withdrawal_pending(tmp_path)


def test_new_ticket_survives_acknowledgement_of_old_one(offline, monkeypatch):
    with closing(HubStore(offline.root)) as store:
        offline.restore()
        original = MarkdownMemoryStore.withdraw_evidence

        def replace_ticket(ms, raw_ids):
            result = original(ms, raw_ids)
            with store._tx(True) as conn:
                conn.execute("UPDATE withdrawal_jobs SET ticket='new-ticket' WHERE kind='md_memory'")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(MarkdownMemoryStore, "withdraw_evidence", replace_ticket)
            evidence_withdrawal.flush_updates(store)
        assert offline.pending() and markdown_withdrawal_pending(offline.root)
        evidence_withdrawal.flush_updates(store)
        _assert_reconciled(offline)
