"""New captures leave only placeholders in archives, indexes and offline custody."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_collectors.runtime import HttpHubSink
from context_hub.intake_boundary import masked_identity, protect_capture
from context_hub.models import RawEventIn, now_ms
from context_hub.store import INLINE_BODY_LIMIT, HubStore, HubStoreError


def sample(key: str, *, source_id: str = "memo") -> RawEventIn:
    return RawEventIn.model_validate({
        "source": "notes.local",
        "kind": "note",
        "t_start": now_ms(),
        "actor": "self",
        "content": {"text": f"Before {key} after."},
        "provenance": {"connector": "notes", "source_id": source_id},
        "privacy": {"tier": "shareable"},
    })


def synthetic(letter: str) -> str:
    return "sk-proj-" + letter * 36


def absent(root: Path, values: list[str]) -> None:
    for file in root.rglob("*"):
        if file.is_file():
            payload = file.read_bytes()
            assert not any(value.encode() in payload for value in values), file.name


def test_new_editions_scrub_archive_blobs_metadata_and_replay(tmp_path: Path) -> None:
    keys = [synthetic(c) for c in "ABCDEFGH"]
    calls, borrowed = [], []

    def observe(items, meta):
        borrowed.append(items)
        assert all(key not in json.dumps(meta) for key in keys)
        calls.append([i["value"] for i in items])

    store = HubStore(tmp_path, on_secret_detected=observe)
    event = sample(keys[0], source_id=f"source:{keys[-1]}")
    event.content.update({
        "text": "before " + " ".join(keys) + " " + "z" * (INLINE_BODY_LIMIT + 50) + " " + keys[-1],
        "source_url": f"https://example.org/?token={keys[3]}",
        "extra": [{keys[0]: [keys[7]]}],
    })
    event.context = {"nested": {"title": keys[2]}, "session_id": keys[3]}
    event.provenance.locator = f"https://example.org/#{keys[5]}"
    event.id = "id:" + keys[4]
    first = store.ingest_event(event, sync_md=True)
    assert first["status"] == "created"
    assert keys[0] in event.content["text"]
    assert calls == [keys[:5]]
    assert borrowed == [[]]
    assert not any(k in json.dumps(first) for k in keys)
    saved = first["event"]
    assert saved["privacy"]["locked"] and saved["privacy"]["tier"] == "local_only"
    assert saved["id"] == masked_identity(event.id)
    assert saved["provenance"]["source_id"] == masked_identity(event.provenance.source_id)
    blob = store.blobs.get_text(saved["content"]["body_blob_sha256"])["text"]
    assert blob.count("[REDACTED:openai_key]") == 9
    assert all(k not in blob for k in keys)
    assert store.ingest_event(event)["status"] == "existing"
    assert store.list_raw(sources=["notes.local"], agent=True) == []
    absent(tmp_path, keys)
    store.rebuild_from_l0()
    assert len(calls) == 1
    assert store.ingest_event(event)["status"] == "existing"
    assert store.delete_raw_by_source(event.source, "notes", event.provenance.source_id)["deleted"]
    with pytest.raises(HubStoreError, match="deleted"):
        store.ingest_event(event)
    store.close()
    absent(tmp_path, keys)


def test_same_placeholder_key_rotation_and_lost_receipt(tmp_path: Path) -> None:
    calls = []
    keys = [synthetic(c) for c in "AB"]
    store = HubStore(tmp_path, on_secret_detected=lambda cs, _: calls.append(cs[0]["value"]))
    event = sample(keys[0])
    first = store.ingest_event(event)
    event.content["text"] = f"Before {keys[1]} after."
    second = store.ingest_event(event)
    assert second["status"] == "updated"
    assert second["event"]["content"]["text"] == first["event"]["content"]["text"]
    assert calls == keys
    assert store.ingest_event(event)["status"] == "existing"
    assert calls == keys
    store.close()
    absent(tmp_path, keys)


@pytest.mark.parametrize("context", [
    {"vault_blind_copy": True}, {"concealed": True}, {"source_app": "1Password"},
    {"app_name": "Editor", "source_url": "https://vault.bitwarden.com/account"},
])
def test_suppressed_and_metadata_only_never_propose(tmp_path: Path, context: dict) -> None:
    key = synthetic("K")
    calls = []
    store = HubStore(tmp_path, on_secret_detected=lambda *_: calls.append(True))
    event = sample(key)
    event.context = context
    store.ingest_event(event)
    meta = sample("ordinary words", source_id="different")
    meta.content["url"] = f"https://example.org/path?token={key}"
    meta.context = {"nested": [key, {"token": key}]}
    row = store.ingest_event(meta)["event"]
    assert row["privacy"]["locked"]
    assert not calls
    store.close()
    absent(tmp_path, [key])


def test_existing_blob_is_not_reindexed_in_plaintext(tmp_path: Path) -> None:
    key = synthetic("X")
    store = HubStore(tmp_path)
    incoming = sample("excerpt")
    raw = "long " * INLINE_BODY_LIMIT + key
    ref, _ = store.blobs.put_text(raw)
    incoming.content["body_blob_sha256"] = ref
    row = store.ingest_event(incoming)["event"]
    assert row["privacy"]["locked"]
    safe_ref = row["content"]["body_blob_sha256"]
    assert ref != safe_ref
    assert store.blobs.get_text(safe_ref)["text"].endswith("[REDACTED:openai_key]")
    assert store.blobs.get_text(ref)["text"] == raw
    store.close()


def test_offline_queue_drains_redacted_and_withdrawal_uses_original_id(tmp_path: Path, monkeypatch) -> None:
    key, other = synthetic("J"), synthetic("Q")
    sink = HttpHubSink("http://127.0.0.1:1", spool_dir=tmp_path / "queue")

    def offline(*_):
        raise OSError("offline")

    monkeypatch.setattr(sink, "_post_events", offline)
    a = sample(key, source_id=f"memo:{key}")
    b = sample(other, source_id=f"memo:{other}")
    assert sink.emit_batch("notes", [a, b])["spooled"] == 2
    absent(tmp_path, [key, other])
    monkeypatch.setattr(sink, "_post_withdrawal", lambda *_: True)
    assert sink.revoke(a.source, "notes", a.provenance.source_id)
    sent = []
    monkeypatch.setattr(sink, "_post_events", lambda batch: sent.extend(batch))
    assert sink.drain_spool("notes") == 1
    assert sink.drain_spool("notes") == 0
    assert sent[0]["provenance"]["source_id"] == masked_identity(b.provenance.source_id)
    assert sent[0]["privacy"]["locked"]
    assert not any(v in json.dumps(sent) for v in (key, other))
    calls = []
    store = HubStore(tmp_path / "hub", on_secret_detected=lambda *_: calls.append(True))
    assert store.ingest_event(sent[0])["status"] == "created"
    assert store.ingest_event(b)["status"] == "existing"
    assert not calls
    store.close()
    absent(tmp_path, [key, other])


def test_private_key_blocks_and_jwt_scrubbed_without_vault_candidate() -> None:
    token = ".".join(["eyJ" + "A" * 21, "Z" * 15, "X" * 22])
    pem = "-----BEGIN " + "PRIVATE KEY-----\n" + "X" * 60 + "\n-----END PRIVATE KEY-----"
    data = sample(f"{pem} {token}").model_dump(mode="json", exclude_none=True)
    offers = []
    protect_capture(data, offers)
    assert not offers
    assert data["content"]["text"] == "Before [REDACTED:private_key] [REDACTED:bearer_jwt] after."
