"""Cold and warm replay of synthetic channel events. No external services or accounts."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from contextlib import closing
from copy import deepcopy

import pytest

from context_hub.context_stream import RawContext, Scope
from context_hub.raw_log import RawLog
from context_hub.store import INLINE_BODY_LIMIT, HubStore, HubStoreError


def turn():
    return {
        "id": "ev_one", "source": "ai_chat", "kind": "chat_turn", "actor": "self",
        "t_start": 1_710_000_000_000, "t_observed": 1_710_000_030_000, "device_id": "device",
        "project": "orchard", "content": {"text": "One fictional task."},
        "context": {
            "capture_method": "local_store", "provider": "fixture", "session_id": "first",
            "role": "user", "origin": "user", "cwd": "/workspace/A", "turn_index": 1,
        },
        "privacy": {"tier": "shareable"},
        "provenance": {"connector": "chat-history/fixture", "source_id": "first:t1"},
    }


@pytest.mark.parametrize("cause", ["conflict", "blank", "whitespace", "deleted"])
def test_invalid_id_never_reaches_archive(tmp_path, cause):
    with closing(HubStore(tmp_path)) as hub:
        event = turn()
        hub.ingest_event(event)
        if cause == "deleted":
            hub.delete_raw(event["id"])
        prior = {q: q.read_bytes() for q in hub.raw_log.root.rglob("*.jsonl")}
        event["id"] = {"blank": "", "whitespace": " ev_two"}.get(cause, event["id"])
        event["provenance"]["source_id"] = "second:t1"
        with pytest.raises(HubStoreError) as exc:
            hub.ingest_event(event)
        assert exc.value.status == {"deleted": 410, "conflict": 409}.get(cause, 400)
        assert prior == {q: q.read_bytes() for q in hub.raw_log.root.rglob("*.jsonl")}
        hub.rebuild_from_l0()
        assert len(RawContext(hub).page()["items"]) == int(cause != "deleted")


@pytest.mark.parametrize("capture", ["local_store", "web_dom", "archive"])
@pytest.mark.parametrize("field", ["role", "project", "clock", "turn", "session", "zone"])
def test_same_message_gets_a_new_citation_stamp_when_reattributed(tmp_path, capture, field):
    with closing(HubStore(tmp_path / "before")) as hub, closing(HubStore(tmp_path / "after")) as dst:
        event = turn()
        event["context"]["capture_method"] = capture
        event["provenance"]["content_hash"] = "fixed-source-hash"
        assert hub.ingest_event(event)["status"] == "created"
        raw = RawContext(hub)
        scope = Scope(session_id="first", project="orchard")
        prior = raw.page(scope)
        pin = prior["items"][0]
        edit = deepcopy(event)
        if field == "role":
            edit["context"].update(is_subagent=True, parent_session_id="other", origin="subagent")
        elif field == "project":
            edit["project"] = "garden"
        elif field == "clock":
            edit["t_start"] -= 2 * 86400000
        elif field == "zone":
            edit.update(tz="Asia/Shanghai", tz_source="recorded")
        elif field == "turn":
            edit["context"]["turn_index"] = 7
        elif field == "session":
            edit["context"]["session_id"] = "second"
        assert hub.ingest_event(edit)["status"] == "updated"
        assert hub.ingest_event(edit)["status"] == "existing"
        assert len(list(hub.raw_log.iter_events())) == 2
        with pytest.raises(HubStoreError, match="changed"):
            raw.expand(pin["id"], stamp=pin["stamp"])
        now = raw.expand(pin["id"])
        assert now["revision"] == 2 and now["ref"] == pin["ref"]
        new = raw.page(scope, cursor=prior["cursor"])
        if field in ("project", "session"):
            assert new["withdrawn_refs"] == [pin["ref"]] and not new["items"]
        else:
            assert new["items"][0]["stamp"] == now["stamp"]
        if field == "role":
            assert now["role"] == "automation" and now["parent_session_id"] == "other"
        shutil.copytree(hub.raw_log.root, dst.raw_log.root, dirs_exist_ok=True)
        assert dst.rebuild_from_l0()["restored_raw_events"] == 1
        assert dst.rebuild_from_l0()["restored_raw_events"] == 0
        restored = RawContext(dst).expand(pin["id"])
        for key in ("ref", "role", "project", "t_start", "tz", "tz_source", "revision", "text"):
            assert restored[key] == now[key]


@pytest.mark.parametrize("size", [25, INLINE_BODY_LIMIT - 28, INLINE_BODY_LIMIT + 400])
def test_legacy_secret_never_reaches_new_indexes_or_derivatives(tmp_path, size):
    key = "sk-proj-" + "Z" * 40
    notices = []
    with closing(HubStore(tmp_path, on_secret_detected=lambda *args: notices.append(True))) as hub:
        event = turn()
        body = "x" * size + " " + key
        raw_hash = hashlib.sha256(body.encode()).hexdigest()
        event["content"]["text"] = body
        if len(body) > INLINE_BODY_LIMIT:
            event["content"].update(body_blob_sha256=raw_hash, body_char_len=len(body))
        path = hub.raw_log.append(event)
        before = path.read_bytes()
        for _ in range(2):
            hub.rebuild_from_l0()
            assert path.read_bytes() == before and key.encode() in before
            assert not notices and not RawContext(hub).page()["items"]
            saved = hub.get_raw("ev_one")
            assert saved["privacy"]["locked"] and saved["privacy"]["tier"] == "local_only"
            assert key not in str(saved)
            assert not hub.blobs.has_blob(raw_hash)
            with hub._tx() as db:
                assert not db.execute("SELECT 1 FROM raw_fts WHERE instr(tokens, ?)", (key,)).fetchone()
                assert not db.execute(
                    "SELECT 1 FROM raw_events WHERE instr(event_json, ?)", (key,),
                ).fetchone()
            if size > INLINE_BODY_LIMIT:
                sha = saved["content"]["body_blob_sha256"]
                assert hub.blobs.get_text(sha)["text"].endswith("[REDACTED:openai_key]")
                hub.blobs._path_for(sha).unlink()


@pytest.mark.parametrize("native", [True, False])
def test_legacy_identity_never_silently_rebinds_a_citation(tmp_path, native):
    key = "sk-proj-" + "Z" * 40
    with closing(HubStore(tmp_path)) as hub:
        event = turn()
        if native:
            event["provenance"]["source_id"] = key
        else:
            event["id"] = key
        path = hub.raw_log.append(event)
        assert hub.rebuild_from_l0()["skipped_sensitive_identities"] == 1
        assert not hub.list_raw() and key in path.read_text()


@pytest.mark.parametrize("missing_blob", [False, True])
def test_existing_pre_firewall_data_cannot_republish_credentials(tmp_path, monkeypatch, missing_blob):
    key = "sk-proj-" + "T" * 40
    event = turn()
    text = "legacy " + ("a " * INLINE_BODY_LIMIT if missing_blob else "") + key
    event["content"]["text"] = text
    with closing(HubStore(tmp_path)) as hub:
        with monkeypatch.context() as patch:
            patch.setattr("context_hub.store.protect_capture", lambda *_: None)
            patch.setattr("context_hub.store.resolve_privacy_tier", lambda *_: ("shareable", []))
            hub.ingest_event(event)
        if missing_blob:
            sha = hashlib.sha256(text.encode()).hexdigest()
            hub.blobs._path_for(sha).unlink()
        assert RawContext(hub).page()["items"]
        for _ in range(2):
            assert hub.rebuild_from_l0()["withheld_sensitive_indexes"] == 1
            assert not RawContext(hub).page()["items"]
            if missing_blob:
                assert not hub.blobs.has_blob(sha)
            with hub._tx() as db:
                assert not db.execute("SELECT 1 FROM raw_fts").fetchone()
                assert not db.execute("SELECT 1 FROM raw_chunks_fts").fetchone()
                assert db.execute("SELECT revision FROM raw_events").fetchone()[0] == 2


@pytest.mark.parametrize("warm", [False, True])
def test_clock_skew_cannot_undo_owner_restriction(tmp_path, warm):
    with closing(HubStore(tmp_path)) as hub:
        event = turn()
        if warm:
            hub.ingest_event(event)
        else:
            hub.raw_log.append(event)
        hub.raw_log.record_privacy_override("ev_one", "local_only", event["t_observed"] - 1)
        for _ in range(2):
            hub.rebuild_from_l0()
            assert not RawContext(hub).page()["items"]
            assert hub.get_raw("ev_one")["privacy"]["locked"]


@pytest.mark.parametrize("failure", ["bucket", "symlink", "hardlink", "partial"])
def test_l0_archives_reject_redirects_and_incomplete_tails(tmp_path, failure):
    log = RawLog(tmp_path / "raw")
    event = turn()
    path = log.append(event)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    if failure == "bucket":
        bucket = path.parents[1]
        target = tmp_path / "elsewhere"
        bucket.rename(target)
        bucket.symlink_to(target, target_is_directory=True)
    elif failure == "symlink":
        target = tmp_path / "elsewhere"
        path.rename(target)
        path.symlink_to(target)
    elif failure == "hardlink":
        os.link(path, tmp_path / "elsewhere")
    else:
        with path.open("ab") as stream:
            stream.write(b'{"partial":')
    before = path.read_bytes()
    with pytest.raises(ValueError):
        log.append(event)
    assert path.read_bytes() == before
