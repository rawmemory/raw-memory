"""Owner comparisons must distinguish withdrawn sources after a clean L0 replay."""
from __future__ import annotations

import json
import shutil
import time
from contextlib import closing

import pytest

from context_collectors import capture_audit, clipcontext
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.store import HubStore


def _write(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def _sync(hub, collector):
    return collector.sync(DirectHubSink(hub), HubCheckpointStore(hub))


@pytest.mark.parametrize("provider", ["codex", "antigravity", "clipboard"])
def test_reenrolled_source_after_cold_rebuild_counts_withdrawn_native_key(tmp_path, monkeypatch, provider):
    now = int(time.time() * 1000) - 3_600_000
    folder = tmp_path / "source"
    source = "clipboard" if provider == "clipboard" else "ai_chat"
    if source == "clipboard":
        chunk = folder / "chunks" / "samples.jsonl"
        _write(chunk, {"id": "sample", "title": "Synthetic sample", "firstCopiedAt": now, "contents": []})
        manifest = folder / "manifest.json"
        manifest.write_text(json.dumps({"chunks": [chunk.name], "deviceID": "unit", "revision": 1}))
        monkeypatch.setenv("CONTEXT_CLIPCONTEXT_MANIFEST", str(manifest))
        monkeypatch.setenv("CONTEXT_CLIPCONTEXT_SNAPSHOT", str(folder / "absent"))
        collector = clipcontext.ClipContextCollector(check_producer_health=False)
        options = {}
    else:
        if provider == "codex":
            _write(folder / "rollout-sample.jsonl",
                   {"type": "session_meta", "payload": {"id": "sample-session"}},
                   {"type": "event_msg", "timestamp": now, "payload": {
                       "type": "user_message", "message": "Synthetic sample", "id": "sample-key",
                   }})
        else:
            _write(folder / "sample-session/.system_generated/logs/transcript.jsonl",
                   {"type": "USER_INPUT", "step_index": 2, "created_at": now, "content": "Synthetic sample"})
        paths = AIChatPaths(codex_sessions=folder, antigravity_brain=folder, enabled_providers=(provider,))
        collector = AIChatCollector(paths=paths)
        monkeypatch.setattr(capture_audit, "AIChatCollector", lambda **kwargs: collector)
        options = {"provider": provider}

    with closing(HubStore(tmp_path / "first")) as original:
        assert _sync(original, collector).created == 1
        original.delete_raw(original.list_raw()[0]["id"])
        assert capture_audit.compare_capture(original.data_dir, source, **options)["counts"]["deleted"] == 1
        shutil.copytree(original.raw_log.root, tmp_path / "restored" / "raw")
    with closing(HubStore(tmp_path / "restored")) as hub:
        assert hub.rebuild_from_l0()["indexed_raw_events"] == 0
        assert _sync(hub, collector).deleted_skipped == 1
        before = hub.list_collector_checkpoints()
        result = capture_audit.compare_capture(hub.data_dir, source, **options)
        assert result["counts"] == dict(eligible=1, deleted=1, matched=0, time_only=0, unmatched=0)
        assert result["sources"].get("owner_unmatched", 0) == 0
        assert "sample" not in json.dumps(result)
        assert not hub.list_raw() and hub.list_collector_checkpoints() == before


def test_reused_user_step_matches_only_its_own_withdrawal(tmp_path, monkeypatch):
    now = int(time.time() * 1000) - 3_600_000
    folder = tmp_path / "source"
    log = folder / "unit/.system_generated/logs/transcript.jsonl"
    first = {"type": "USER_INPUT", "step_index": 2, "created_at": now, "content": "First example"}
    other = {**first, "created_at": now + 10, "content": "Different example"}
    missing = {**first, "created_at": now + 30, "content": "Unindexed example"}
    _write(log, first, other)
    collector = AIChatCollector(paths=AIChatPaths(antigravity_brain=folder, enabled_providers=("antigravity",)))
    monkeypatch.setattr(capture_audit, "AIChatCollector", lambda **kwargs: collector)
    with closing(HubStore(tmp_path / "original")) as original:
        assert _sync(original, collector).created == 2
        original.delete_raw(next(row["id"] for row in original.list_raw() if row["t_start"] == now + 10))
        shutil.copytree(original.raw_log.root, tmp_path / "restored" / "raw")
    with closing(HubStore(tmp_path / "restored")) as hub:
        hub.rebuild_from_l0()
        _write(log, other, missing, first)
        st = log.stat()
        hub.set_collector_checkpoint("ai_chat", f"antigravity:{log}", inode=st.st_ino,
                                     file_size=st.st_size, mtime_ns=st.st_mtime_ns, byte_offset=st.st_size)
        result = capture_audit.compare_capture(hub.data_dir, "ai_chat", provider="antigravity")
        assert result["counts"] == dict(eligible=3, matched=1, deleted=1, time_only=0, unmatched=1)
        assert result["sources"]["owner_unmatched"] == 1
        assert result["sources"]["reused_steps"] == 2
