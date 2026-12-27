"""Explicit owner review of pre-file-store manual notes. No real data or services."""

import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import now_ms
from context_hub.store import HubStore

BASE = "/api/v2/md-memory"
PREVIEW = BASE + "/legacy-notes/preview"
CONFIRM = BASE + "/legacy-notes/confirm"


def _open(root):
    app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _snapshot(root):
    with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
        return {name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
                for name in ("memories", "decisions", "memory_evidence", "decision_evidence", "raw_events")}


def _seed(root, n=2):
    store = HubStore(root)
    refs = []
    now = now_ms() - 3 * 86_400_000
    try:
        for i in range(n):
            value = f"{i:026d}"
            title, text = f"Synthetic note {i}", f"Owlet journal text {i}"
            ref = store.ingest_event({
                "source": "notes.manual", "actor": "owner", "kind": "manual_memory_note",
                "content": {"title": title, "text": text, "tags": ["example"]},
                "provenance": {"connector": "workbench.timeline", "source_id": "man_" + value},
                "t_start": now, "privacy": {"tier": "shareable"},
            }, sync_md=False)["event"]["id"]
            with store._tx(True) as db:
                if i == 1:
                    key = "dec_" + value
                    db.execute("""INSERT INTO decisions
                        (id,project,topic,statement,status,authority,confidence,valid_at,
                         privacy_tier,curated_by,created_at,updated_at)
                        VALUES(?,'unassigned',?,?,'active','user_confirmed',1,?,'shareable','owner',?,?)""",
                               (key, title, text, now + 5, now + 5, now))
                    db.execute("INSERT INTO decision_evidence VALUES(?,?)", (key, ref))
                else:
                    key = "mem_" + value
                    db.execute("""INSERT INTO memories
                        (id,title,body,kind,origin,tags_json,privacy_tier,curated_by,expires_at,created_at,updated_at)
                        VALUES(?,?,?,'preference','manual','["example"]','shareable','owner',?,?,?)""",
                               (key, title, text, now + 7 * 86400000, now + 5, now))
                    db.execute("INSERT INTO memory_evidence VALUES(?,?)", (key, ref))
            refs.append((key, ref))
    finally:
        store.close()
    ms = MarkdownMemoryStore(root / "memory")
    ms.upsert_card(title="Intact", body="Retain this edit", author="owner", kind="fact")
    return ms, refs


def _confirm(item, action="save"):
    return {"preview_id": item["preview_id"], "action": action, "confirm": True}


def _review(client):
    response = client.post(PREVIEW)
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    assert "ev_" not in response.text and "mem_" not in response.text
    return {item["title"]: item for item in response.json()["items"]}


@pytest.mark.parametrize("i", [0, 1])
def test_owner_reviews_one_l0_note_without_republishing_the_ledger(tmp_path, i):
    ms, refs = _seed(tmp_path)
    before = _snapshot(tmp_path)
    original = ms.list_cards()[0]
    key, ref = refs[i]
    with _open(tmp_path) as client:
        idx = client.get(BASE + "/index")
        assert idx.json()["legacy_notes_available"] and "Owlet" not in idx.text
        assert not ms.get_card(key)
        notes = _review(client)
        assert len(notes) == 2
        item = notes[f"Synthetic note {i}"]
        assert item["body"] == f"Owlet journal text {i}"
        assert not ms.get_card(key)
        assert client.post(CONFIRM, json={**_confirm(item), "confirm": False}).status_code == 400
        assert client.post(CONFIRM, json={**_confirm(item), "title": "stale"}).status_code == 422
        result = client.post(CONFIRM, json=_confirm(item))
        assert result.status_code == 200, result.text
        assert client.post(CONFIRM, json=_confirm(item)).status_code == 409
        card = ms.get_card(key)
        assert card and card.id == key and card.evidence_ids == [ref]
        assert card.kind == ("preference" if i == 0 else "decision")
        assert card.body == item["body"] and card.tags == ["example"]
        assert card.expires_at_ms == item["expires_at"]
        from context_hub.md_memory import _ms_to_date
        assert card.as_of == _ms_to_date(item["created_at"])
        assert card.valid_at_ms == (item["created_at"] if i == 1 else None)
        assert ms.get_card(original.id).sha256 == original.sha256
        assert len(_review(client)) == 1
        other = next(iter(_review(client).values()))
        assert client.post(CONFIRM, json=_confirm(other, "dismiss")).status_code == 200
        assert not ms.get_card(refs[1-i][0])
        assert _review(client) == {}
    with _open(tmp_path) as client:
        assert not client.get(BASE + "/index").json()["legacy_notes_available"]
        assert _review(client) == {}
        assert ms.get_card(key)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("mutation", [
    "UPDATE memories SET needs_review=1", "UPDATE memories SET deleted=1", "UPDATE memories SET decayed=1",
    "UPDATE memories SET privacy_tier='local_only'", "UPDATE memories SET expires_at=1",
    "UPDATE memories SET body='edited since'", "UPDATE memories SET revision=revision+1",
    "UPDATE memories SET kind='user_profile'", "UPDATE memories SET kind='project'",
    "UPDATE memories SET kind='decision'",
    "UPDATE raw_events SET event_json=json_set(event_json,'$.provenance.connector','other')",
    "UPDATE raw_events SET privacy_tier='local_only'", "UPDATE raw_events SET deleted=1",
    "UPDATE raw_events SET valid_until=1", "UPDATE raw_events SET title='changed'",
    "UPDATE raw_events SET event_json=json_set(event_json,'$.privacy.locked',json('true'))",
    "UPDATE raw_events SET event_json=json_set(event_json,'$.privacy.device_bound',json('true'))",
])
def test_recheck_does_not_leak_or_restore_changed_note(tmp_path, mutation):
    ms, [(key, _)] = _seed(tmp_path, 1)
    with _open(tmp_path) as client:
        item, = _review(client).values()
        with closing(sqlite3.connect(tmp_path / "hub.sqlite3")) as db, db:
            db.execute(mutation)
        result = client.post(CONFIRM, json=_confirm(item))
        assert result.status_code == 409 and "Owlet" not in result.text
        assert _review(client) == {}
        assert not ms.get_card(key)


def test_files_win_even_for_archived_and_deleted_entries(tmp_path):
    ms, refs = _seed(tmp_path, 3)
    with _open(tmp_path) as client:
        item = _review(client)["Synthetic note 0"]
        key, ref = refs[0]
        ms.upsert_card(card_id=key, title="Kept", body="Do not overwrite", kind="fact")
        ms.upsert_card(title="Old record", body="Already reviewed", kind="decision",
                       evidence_ids=[refs[1][1]], status="archived")
        ms.upsert_card(card_id=refs[2][0], title="Deleted", body="Do not revive", kind="fact")
        ms.delete_card(refs[2][0])
        assert client.post(CONFIRM, json=_confirm(item)).status_code == 409
        assert _review(client) == {}
        assert ms.get_card(key).body == "Do not overwrite"
        assert not ms.get_card(refs[2][0])


def test_offline_and_migrated_libraries_cannot_offer_ledger_content(tmp_path):
    ms, _ = _seed(tmp_path)
    with _open(tmp_path) as client:
        item, *_ = _review(client).values()
        ms.root.rename(tmp_path / "elsewhere")
        assert client.post(CONFIRM, json=_confirm(item)).status_code == 409
        assert client.post(PREVIEW).status_code == 409
        assert not ms.root.exists()
        (tmp_path / "elsewhere").rename(ms.root)
        ms._save_manifest({**ms.load_manifest(), "migrated_at_ms": now_ms()})
        assert not client.get(BASE + "/index").json()["legacy_notes_available"]
        assert client.post(PREVIEW).status_code == 409


def test_restrict_ambiguous_legacy_links(tmp_path):
    ms, refs = _seed(tmp_path, 3)
    with closing(sqlite3.connect(tmp_path / "hub.sqlite3")) as db, db:
        db.execute("INSERT INTO memory_evidence VALUES(?, ?)", (refs[2][0], refs[0][1]))
        db.execute("UPDATE decisions SET status='retracted'")
    with _open(tmp_path) as client:
        assert _review(client) == {}
        assert len(ms.list_cards()) == 1
