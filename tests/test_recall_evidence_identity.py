"""Separate the visible answer, a pinned turn, and verifiable alternative turns."""

import json

import pytest

from context_hub.mcp_server import execute_expand, execute_recall
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError

PROJECT = "orchard-lab"
QUERY = "telescope orchard coating shipment"
FACT = "amberfoil"
DENIED = ("miragefoil", "retiredfoil", "sealedfoil", "oldfoil")


def _seed(store):
    now = now_ms()

    def add(tag, body, *, project=PROJECT, private=False, expired=False):
        ts = now - 800_000_000 + len(created) * 30_000_000
        row = RawEventIn.model_validate(
            {
                "id": f"ev_identity_{tag}",
                "source": "ai_chat",
                "kind": "chat_turn",
                "actor": "self",
                "project": project,
                "t_start": ts,
                "t_end": ts,
                "valid_until": ts + 1000 if expired else None,
                "content": {"title": f"Optics {tag}", "text": body},
                "provenance": {
                    "connector": "test",
                    "source_id": tag,
                    "locator": f"test://optics/{tag}",
                },
                "context": {"session_id": f"lab-{project}"},
                "privacy": {"tier": "local_only" if private else "shareable"},
            }
        )
        result = store.ingest_event(row, write_l0=False, sync_md=False)
        created.add(result["event"]["id"])
        return result["event"]["id"]

    created = set()
    pinned = add("original", f"telescope coating approved {FACT}.")
    alternatives = {
        add(f"review{i}", f"{QUERY} checkpoint {i} confirmed {FACT} for crate {i}.")
        for i in range(18)
    }
    add("other", f"{QUERY} {DENIED[0]}", project=f"{PROJECT}-v2")
    store.delete_raw(add("revoked", f"{QUERY} {DENIED[1]}"))
    add("private", f"{QUERY} {DENIED[2]}", private=True)
    add("expired", f"{QUERY} {DENIED[3]}", expired=True)
    return pinned, alternatives


def _probe(store, surface, budget, pinned, alternatives):
    kwargs = dict(query=QUERY, project=PROJECT, max_tokens=budget)
    if surface == "pack":
        payload = store.get_context_pack(agent=True, **kwargs)
    else:
        payload = execute_recall(store, **kwargs)
    assert all(token not in json.dumps(payload) for token in DENIED)
    ids = {item["id"] for item in payload.get("raw_evidence", []) if item.get("id")}
    verified = set()
    for eid in ids:
        detail = execute_expand(store, item_id=eid, context_before=0, context_after=0)
        wire = json.dumps(detail)
        assert all(token not in wire for token in DENIED)
        if FACT in wire:
            verified.add(eid)
    return {
        "answer": FACT in payload.get("rendered_markdown", ""),
        "pinned": pinned in ids,
        "alternate": bool(alternatives & ids),
        "expanded": bool(verified & (alternatives | {pinned})),
    }


@pytest.mark.parametrize("surface", ["pack", "mcp"])
@pytest.mark.parametrize("budget", [1000, 1200, 2400])
def test_original_and_same_session_evidence_are_scored_separately(tmp_path, surface, budget):
    store = HubStore(tmp_path)
    try:
        pinned, alternatives = _seed(store)
        before = _probe(store, surface, budget, pinned, alternatives)
        assert before["answer"] and before["expanded"]
        assert before["alternate"]
        # A future ranker may also retain the original. Its identity must not
        # be inferred from shared wording in the other turns.
        assert FACT in json.dumps(
            execute_expand(store, item_id=pinned, context_after=0, context_before=0)
        )
        for eid in alternatives:
            store.delete_raw(eid)
        single = _probe(store, surface, budget, pinned, alternatives)
        assert single == {"answer": True, "pinned": True, "alternate": False, "expanded": True}
        store.delete_raw(pinned)
        with pytest.raises(HubStoreError):
            execute_expand(store, item_id=pinned)
        empty = _probe(store, surface, budget, pinned, alternatives)
        assert not any(empty.values())
    finally:
        store.close()
