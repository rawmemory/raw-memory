"""Synthetic message history with reply and withdrawal evidence."""

from __future__ import annotations

import json
import os
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from context_collectors.chat import ChatInboxCollector, parse_chat_export_file
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, SyncReport
from context_hub.store import HubStore, HubStoreError

_START = 1_791_111_111_111
_NOTICE = '<sysmsg><revokemsg><messageId>12345</messageId></revokemsg></sysmsg>'
_QUOTE = ('<msg><appmsg><title>Standalone answer</title><refermsg><messageId>12345</messageId>'
          '<content>WithdrawnMarker</content></refermsg></appmsg></msg>')


def _message(number: int, text: str, room="red") -> dict:
    return {"id": str(number), "timestamp": _START + number, "sender": "Participant",
            "session_id": room, "session_name": room, "text": text, "isSelf": "false"}


@pytest.mark.parametrize("kind", ["jsonl", "zip", "csv", "json", "invalid-time.jsonl", "delta.jsonl"])
def test_incomplete_inbox_never_advances_archive_checkpoint(tmp_path, kind):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / ("private-filename." + kind)
    good = json.dumps(_message(12345, "synthetic confidential detail")) + "\n"

    def write(complete):
        if kind == "zip":
            with zipfile.ZipFile(path, "w") as bundle:
                bundle.writestr("manifest.json", '{"format":"test"}')
                bundle.writestr("ready.jsonl", good)
                bundle.writestr("pending.jsonl", "" if complete else "{")
        elif kind == "csv":
            path.write_text("id,timestamp,sender,text\n12345,1791111111111,Person,\"example" + ('"\n' if complete else ""))
        elif kind == "json":
            path.write_text(json.dumps([json.loads(good)] + ([] if complete else [None])))
        elif kind == "invalid-time.jsonl":
            path.write_text(good + ("" if complete else json.dumps({**json.loads(good), "timestamp": "bad"})))
        elif kind == "delta.jsonl":
            path.write_text(good + ("" if complete else '{"schema":"chat-archive-delta/v1","op":"upsert"}'))
        else:
            path.write_text(good + ("" if complete else "[]\n"))

    with closing(HubStore(tmp_path / "hub")) as hub:
        collector = ChatInboxCollector(inbox_dir=inbox)
        sink, checkpoints = DirectHubSink(hub), HubCheckpointStore(hub)
        write(False)
        if kind == "zip":
            assert len(parse_chat_export_file(path)) == 1  # interactive preview remains compatible
        report = collector.sync(sink, checkpoints)
        assert report.status == "degraded" and report.skipped_errors == 1
        assert not checkpoints.get_all("chat") and not hub.list_raw()
        assert path.name not in str(report) and "confidential detail" not in str(report)
        write(True)
        assert collector.sync(sink, checkpoints).created == 1
        assert collector.sync(sink, checkpoints).sources_unchanged == 1
        saved = checkpoints.get_all("chat")
        write(False)
        assert collector.sync(sink, checkpoints).status == "degraded"
        assert checkpoints.get_all("chat") == saved
        assert len(hub.list_raw()) == len(hub.list_raw(agent=True)) == 1
        assert hub.list_raw()[0]["privacy"]["device_bound"] is True


def test_replaced_archive_never_pins_old_bytes_and_retries_same_size_edits(tmp_path, monkeypatch):
    from context_collectors import chat

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "data.jsonl"
    path.write_text(json.dumps(_message(12345, "sample one")))
    original = path.stat()

    def replace(*args, **kw):
        events = parse_chat_export_file(*args, **kw)
        path.write_text(json.dumps(_message(12346, "sample two")))
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        return events

    with closing(HubStore(tmp_path / "hub")) as hub:
        collector = ChatInboxCollector(inbox_dir=inbox)
        sink, checkpoints = DirectHubSink(hub), HubCheckpointStore(hub)
        with monkeypatch.context() as patch:
            patch.setattr(chat, "parse_chat_export_file", replace)
            assert collector.sync(sink, checkpoints).status == "degraded"
        assert not checkpoints.get_all("chat") and not hub.list_raw()
        assert collector.sync(sink, checkpoints).created == 1
        path.write_text(json.dumps(_message(12347, "sample tri")))
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        assert collector.sync(sink, checkpoints).created == 1
        assert {e["content"]["text"] for e in hub.list_raw()} == {"sample two", "sample tri"}


@pytest.mark.parametrize("reverse", [False, True])
def test_scoped_withdrawal_survives_retries_and_replay(tmp_path: Path, reverse: bool) -> None:
    source = tmp_path / "sample.jsonl"
    rows = [_message(12345, "WithdrawnMarker"), _message(12346, _QUOTE), _message(12347, _NOTICE),
            _message(12345, "OtherMarker", "blue")]
    source.write_text("".join(json.dumps(row) + "\n" for row in rows))
    events = parse_chat_export_file(
        source, platform_hint="example", allowlist={"allow_sessions": ["red", "blue"]},
    )
    original, reply, recall, other = events
    assert original.actor != "self"
    assert reply.context["reply_to_id"] == "12345"
    assert reply.content["text"] == "Standalone answer"
    assert recall.context["recalled_source_id"] == "12345"
    assert recall.kind == "message_recall" and recall.privacy.tier == "local_only"
    assert "WithdrawnMarker" not in recall.model_dump_json() + reply.model_dump_json()

    hub = HubStore(tmp_path / "hub")
    for event in reversed(events) if reverse else events:
        hub.ingest_event(event)
    hub.ingest_event(original)
    hub.ingest_event(recall)
    for _ in range(2):
        assert not hub.list_raw(agent=True, q="WithdrawnMarker")
        assert len(hub.list_raw(agent=False, q="WithdrawnMarker")) == 1
        assert len(hub.list_raw(agent=True, q="OtherMarker")) == 1
        assert len(hub.list_raw(agent=True)) == 2
        for row in hub.list_raw(agent=False):
            if row["privacy"]["tier"] == "local_only":
                with pytest.raises(HubStoreError, match="Withdrawn"):
                    hub.update_raw_privacy(row["id"], "shareable")
        hub.rebuild_from_l0()
    hub.close()


@pytest.mark.parametrize("bad", [{"status": "error"}, {"status": ["ok"]}, {"submitted": True},
                                 {"accepted": 0}, {"failed": 1}, {"errors": ["failed"]}])
def test_partial_batch_is_retried_even_with_consistent_totals(bad):
    report = SyncReport("chat", "chat")
    with pytest.raises(OSError):
        report.record_batch({"created": 1, **bad}, 1)
    assert report.events_emitted == report.created == 0


def test_partial_archive_receipt_is_retried_and_ambiguous_ids_do_not_hide_text(tmp_path: Path) -> None:
    hub = HubStore(tmp_path / "hub")
    cp = HubCheckpointStore(hub)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    rows = [_message(12345, "FirstMarker"), _message(12346, "OtherMarker"),
            _message(12347, _NOTICE.replace("</revokemsg>", "<otherId>12346</otherId></revokemsg>"))]
    (inbox / "export.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    collector = ChatInboxCollector(inbox_dir=inbox)

    class Incomplete(DirectHubSink):
        def emit_batch(self, collector, events, **kwargs):
            return {"created": 1}

    assert collector.sync(Incomplete(hub), cp).status == "degraded"
    report = collector.sync(DirectHubSink(hub), cp)
    assert report.created == 2 and not report.skipped_errors
    assert collector.sync(DirectHubSink(hub), cp).sources_unchanged == 1
    assert len(hub.list_raw(agent=False)) == len(hub.list_raw(agent=True)) == 2
    assert all(row["privacy"]["device_bound"] for row in hub.list_raw())
    hub.close()


@pytest.mark.parametrize("bad_notice", [
    _NOTICE.replace("messageId", "actorId"),
    _NOTICE.replace("</revokemsg>", "<messageId>malformed/path</messageId></revokemsg>"),
    _NOTICE.replace("</sysmsg>", "<revokemsg><messageId>1</messageId></revokemsg></sysmsg>"),
    _NOTICE.replace("</revokemsg>", "<otherId>0</otherId></revokemsg>"),
])
def test_unrelated_ids_cannot_withdraw_an_archive_message(tmp_path: Path, bad_notice: str) -> None:
    path = tmp_path / "mixed.jsonl"
    rows = [_message(12345, "RetainedMarker"), _message(12346, bad_notice)]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    events = parse_chat_export_file(path, platform_hint="example")
    assert [event.kind for event in events] == ["message"]


@pytest.mark.parametrize(("fields", "expected"), [
    ({"replyToMessageId": "12345", "quotedContent": "WithdrawnMarker"}, "12345"),
    ({"referMsg": {"serverId": 12345, "content": "WithdrawnMarker"}}, "12345"),
    ({"replyToMessageId": "12345", "quoteId": "12346", "quotedContent": "WithdrawnMarker"}, None),
    ({"replyToMessageId": "12345", "text": _QUOTE.replace("12345", "12346")}, None),
    ({"text": _QUOTE.replace("</refermsg>", "<svrid>12346</svrid></refermsg>")}, None),
    ({"text": _QUOTE.replace("</appmsg>", "<refermsg><svrid>12346</svrid></refermsg></appmsg>")}, None),
])
def test_structured_quotes_never_republish_linked_or_conflicting_bodies(tmp_path, fields, expected):
    path = tmp_path / "source.jsonl"
    rows = [_message(12345, "WithdrawnMarker"), {**_message(12346, "Standalone answer"), **fields},
            _message(12347, _NOTICE)]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    orig, reply, notice = parse_chat_export_file(
        path, platform_hint="example", allowlist={"allow_sessions": ["red"]},
    )
    assert reply.context.get("reply_to_id") == expected
    assert reply.content["text"] == "Standalone answer"
    assert "WithdrawnMarker" not in reply.model_dump_json()
    store = HubStore(tmp_path / "hub")
    for event in (orig, reply, notice):
        store.ingest_event(event)
    assert len(store.list_raw(agent=True)) == 1
    assert "WithdrawnMarker" not in json.dumps(store.list_raw(agent=True))
    store.close()
