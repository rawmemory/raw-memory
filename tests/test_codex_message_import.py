"""Additive chat message import (`HubStore.import_new_chat_messages`) regression suite.

Ported from `.worktrees/rm-install-guard@8d1d1c1` onto `origin/main`, verifying:
- Additive Codex rollout import via `parse_codex_file` is idempotent and indexes FTS + L0.
- Intra-batch duplicates keep the first record without overwriting.
- Existing edits, privacy tiers, privacy locks, and privacy rules are strictly preserved.
- Soft-deleted rows, `replay_tombstones` after L0 rebuild, and `55db5ed` cloud-chat
  manual withdrawal keys (`ai_withdrawn_keys`) are strictly preserved and never resurrected.
- Non-chat payloads fail atomically with `ValueError` and read-only stores fail with 403.
"""

from __future__ import annotations

import json
import shutil
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_collectors.ai_chat.archive import parse_archive_data
from context_collectors.ai_chat.parsers import parse_codex_file
from context_collectors.ai_chat.web_capture import save_turns
from context_hub.models import Privacy, PrivacyRuleIn, RawEventIn
from context_hub.store import HubStore, HubStoreError

DAY = 86_400_000


def _codex_message(text: str, ts: int, role: str = "user", msg_id: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "message", "role": role, "content": text}
    if msg_id is not None:
        payload["id"] = msg_id
    return {
        "type": "response_item",
        "timestamp": ts,
        "payload": payload,
    }


def _write_codex_rollout(path: Path, records: list[dict[str, Any]], *, session_id: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": session_id or path.stem,
        "cwd": "/tmp/demo-workspace",
        "model": "gpt-5-codex",
    }
    rows = [{"type": "session_meta", "payload": meta}, *records]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _chat_turn(
    source_id: str,
    *,
    text: str,
    ts: int,
    connector: str = "chat-history/codex",
    role: str = "user",
    privacy: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> RawEventIn:
    return RawEventIn(
        source="ai_chat",
        kind="chat_turn",
        t_start=ts,
        t_end=ts + 500,
        actor="self" if role == "user" else "assistant",
        content={"title": "Codex Session", "text": text},
        context={"provider": "codex", "role": role, **(context or {})},
        provenance={"connector": connector, "source_id": source_id},
        privacy=privacy or {"tier": "shareable"},
    )


def test_import_new_chat_messages_codex_rollout_is_additive_and_idempotent(tmp_path: Path) -> None:
    now = time.time_ns() // 1_000_000
    rollout = tmp_path / "codex_session_01.jsonl"
    _write_codex_rollout(
        rollout,
        [
            _codex_message("recentuser prompt about sqlite index", now - DAY, role="user", msg_id="m1"),
            _codex_message("recentassistant reply with partial index plan", now - DAY + 1000, role="assistant", msg_id="m2"),
        ],
    )
    parsed = parse_codex_file(rollout)
    assert len(parsed) == 2

    with closing(HubStore(tmp_path / "hub")) as hub:
        first_res = hub.import_new_chat_messages(parsed)
        assert first_res["created"] == 2
        assert first_res["updated"] == 0
        assert first_res["existing"] == 0
        assert first_res["deleted_skipped"] == 0

        archived = list(hub.raw_log.iter_events())
        assert len(archived) == 2
        assert {ev["content"]["text"] for ev in archived} == {
            "recentuser prompt about sqlite index",
            "recentassistant reply with partial index plan",
        }
        with hub._tx(False) as db:
            assert db.execute("SELECT count(*) FROM raw_events").fetchone()[0] == 2
            assert (
                db.execute(
                    "SELECT count(*) FROM raw_fts WHERE raw_fts MATCH 'recentuser'"
                ).fetchone()[0]
                == 1
            )

        # Re-importing the exact same messages is strictly idempotent.
        second_res = hub.import_new_chat_messages(parsed)
        assert second_res["created"] == 0
        assert second_res["updated"] == 0
        assert second_res["existing"] == 2
        assert second_res["deleted_skipped"] == 0
        assert len(list(hub.raw_log.iter_events())) == 2

        # Intra-batch duplicates keep the first payload without creating or updating.
        dup_ts = now - 10_000
        dup_a = _chat_turn("batch-dup-1", text="first copy wins", ts=dup_ts)
        dup_b = _chat_turn("batch-dup-1", text="second copy must not overwrite", ts=dup_ts + 100)
        dup_res = hub.import_new_chat_messages([dup_a, dup_b])
        assert dup_res["created"] == 1
        assert dup_res["existing"] == 1
        assert dup_res["updated"] == 0
        rows = [r for r in hub.list_raw(limit=10) if r["provenance"]["source_id"] == "batch-dup-1"]
        assert len(rows) == 1
        assert rows[0]["content"]["text"] == "first copy wins"


def test_import_new_chat_messages_preserves_prior_edits_privacy_and_soft_tombstones(
    tmp_path: Path,
) -> None:
    now = time.time_ns() // 1_000_000
    rollout = tmp_path / "codex_preserve.jsonl"
    _write_codex_rollout(
        rollout,
        [
            _codex_message("original prompt", now - DAY, role="user", msg_id="turn-1"),
            _codex_message("removed prompt", now - DAY + 1000, role="user", msg_id="turn-2"),
            _codex_message("brand new prompt", now - DAY + 2000, role="user", msg_id="turn-3"),
        ],
    )
    first, second, third = parse_codex_file(rollout)

    with closing(HubStore(tmp_path / "hub")) as hub:
        # 1. Seed `first` with a prior user edit + locked local_only privacy override.
        edited_first = first.model_copy(deep=True)
        edited_first.content["text"] = "existing manual edit must survive"
        kept = hub.ingest_event(edited_first)["event"]
        hub.update_raw_privacy(kept["id"], "local_only", lock=True)
        kept_after_priv = hub.get_raw(kept["id"])
        assert kept_after_priv["privacy"]["tier"] == "local_only"
        assert kept_after_priv["privacy"]["locked"] is True

        # 2. Seed `second` and soft-delete it (creating a tombstone).
        removed = hub.ingest_event(second)["event"]
        hub.delete_raw(removed["id"])

        # 3. Attempt to import all three messages with shareable tier + original text.
        reimport = [
            first.model_copy(update={"privacy": Privacy(tier="shareable")}),
            second.model_copy(update={"privacy": Privacy(tier="shareable")}),
            third.model_copy(update={"privacy": Privacy(tier="shareable")}),
        ]
        counts = hub.import_new_chat_messages(reimport)
        assert counts["existing"] == 1
        assert counts["deleted_skipped"] == 1
        assert counts["created"] == 1
        assert counts["updated"] == 0

        # Existing record's edited content, revision, and locked local_only privacy are untouched.
        current = hub.get_raw(kept["id"])
        assert current == kept_after_priv
        assert current["content"]["text"] == "existing manual edit must survive"
        assert current["privacy"]["tier"] == "local_only"
        assert current["privacy"]["locked"] is True

        # Deleted record stays deleted and new record was imported cleanly.
        with pytest.raises(HubStoreError) as exc_info:
            hub.get_raw(removed["id"])
        assert exc_info.value.status == 404
        active_texts = {r["content"]["text"] for r in hub.list_raw(limit=10)}
        assert active_texts == {"existing manual edit must survive", "brand new prompt"}


def test_import_new_chat_messages_honors_privacy_rules_and_locked_input_privacy(
    tmp_path: Path,
) -> None:
    now = time.time_ns() // 1_000_000
    with closing(HubStore(tmp_path / "hub")) as hub:
        hub.upsert_privacy_rule(
            PrivacyRuleIn(
                scope="source",
                match_value="ai_chat",
                default_tier="shareable",
                priority=1,
            )
        )
        locked_turn = _chat_turn(
            "locked-turn-1",
            text="strict local only chat turn",
            ts=now - DAY,
            privacy={"tier": "local_only", "locked": True},
        )
        res = hub.import_new_chat_messages([locked_turn])
        assert res["created"] == 1
        [row] = hub.list_raw(limit=10)
        assert row["privacy"]["tier"] == "local_only"
        assert row["privacy"]["locked"] is True
        assert hub.list_raw(agent=True, limit=10) == []

        # Re-importing with shareable tier never downgrades or overwrites the locked row.
        retry = _chat_turn(
            "locked-turn-1",
            text="attempted overwrite",
            ts=now - DAY,
            privacy={"tier": "shareable"},
        )
        res2 = hub.import_new_chat_messages([retry])
        assert res2["existing"] == 1
        assert res2["updated"] == 0
        row_after = hub.get_raw(row["id"])
        assert row_after["content"]["text"] == "strict local only chat turn"
        assert row_after["privacy"]["tier"] == "local_only"
        assert row_after["privacy"]["locked"] is True


def test_import_new_chat_messages_preserves_55db5ed_cloud_withdrawals_and_replay_tombstones(
    tmp_path: Path,
) -> None:
    """Verify `import_new_chat_messages` strictly respects both `replay_tombstones` after
    cold L0 rebuild AND `55db5ed` cross-channel `ai_withdrawn_keys` manual chat withdrawals."""
    ts = 1_740_000_000_000
    manual_doc = {
        "schema": "visible-chat-v1",
        "provider": "chatgpt",
        "host": "chatgpt.com",
        "session": "conv-55db5ed",
        "title": "Architecture Review",
        "observed_at": ts,
        "turns": [
            {"role": "user", "id": "u1", "text": "Withdrawn secret design note"},
            {"role": "assistant", "id": "a1", "text": "Surviving reply", "at": ts - 1000},
        ],
    }
    first = parse_archive_data(manual_doc)

    # Alternate capture path (official archive export with native message ID + `native_session_id`)
    # for the exact same withdrawn turn (`55db5ed` cross-channel `ai_withdrawn_keys` tombstone).
    official_retry = parse_archive_data(
        [
            {
                "conversation_id": "conv-55db5ed",
                "title": "Architecture Review",
                "current_node": "a1",
                "mapping": {
                    "u1": {
                        "parent": None,
                        "message": {
                            "author": {"role": "user"},
                            "id": "u1",
                            "create_time": ts // 1000 - 100,
                            "content": {"content_type": "text", "parts": ["Withdrawn secret design note"]},
                        },
                    },
                    "a1": {
                        "parent": "u1",
                        "message": {
                            "author": {"role": "assistant"},
                            "id": "a1",
                            "create_time": ts // 1000 - 99,
                            "content": {"content_type": "text", "parts": ["Surviving reply"]},
                        },
                    },
                },
            }
        ]
    ).events
    withdrawn_retry = [ev for ev in official_retry if ev.context["role"] == "user"]
    assert len(withdrawn_retry) == 1
    # Normalize session identity the same way `web_capture.save_turns` prepares cloud turns for HubStore.
    withdrawn_retry[0].context["native_session_id"] = "conv-55db5ed"
    withdrawn_retry[0].context["session_id"] = "web~chatgpt~conv-55db5ed"

    with closing(HubStore(tmp_path / "live")) as hub:
        save_turns(hub, first.events)
        user_row = next(r for r in hub.list_raw(limit=10) if r["context"]["role"] == "user")
        hub.delete_raw(user_row["id"])

        # Same-DB import through `import_new_chat_messages` skips cross-path retry via `ai_withdrawn_keys`!
        res_same = hub.import_new_chat_messages(withdrawn_retry)
        assert res_same["deleted_skipped"] == 1
        assert res_same["created"] == 0

        # Cold L0 rebuild: `raw_events` no longer contains the deleted row, only `replay_tombstones`
        # + `ai_withdrawn_keys` hold the tombstones.
        shutil.copytree(tmp_path / "live" / "raw", tmp_path / "cold" / "raw")

    with closing(HubStore(tmp_path / "cold")) as cold_hub:
        cold_hub.rebuild_from_l0()
        # Both the original manual event AND the alternate official-archive capture MUST be skipped (410 -> deleted_skipped).
        res_orig = cold_hub.import_new_chat_messages([first.events[0]])
        assert res_orig["deleted_skipped"] == 1
        assert res_orig["created"] == 0

        res_alt = cold_hub.import_new_chat_messages(withdrawn_retry)
        assert res_alt["deleted_skipped"] == 1
        assert res_alt["created"] == 0
        assert all(r["context"]["role"] == "assistant" for r in cold_hub.list_raw(limit=10))


def test_import_new_chat_messages_rejects_non_chat_atomically_and_blocks_read_only(
    tmp_path: Path,
) -> None:
    now = time.time_ns() // 1_000_000
    valid_chat = _chat_turn("valid-before-bad", text="should roll back", ts=now - 5_000)
    non_chat = RawEventIn(
        source="browser",
        kind="page_visit",
        t_start=now - 4_000,
        t_end=now - 3_000,
        actor="self",
        content={"title": "Browser Page", "text": "Not an ai_chat turn"},
        provenance={"connector": "browser", "source_id": "b-1"},
    )
    with closing(HubStore(tmp_path / "hub")) as hub:
        with pytest.raises(ValueError, match="Expected AI chat messages"):
            hub.import_new_chat_messages([valid_chat, non_chat])
        # Atomic rollback: earlier valid item was NOT written.
        assert hub.list_raw(limit=10) == []

    with closing(HubStore(tmp_path / "hub", read_only=True)) as ro_hub:
        with pytest.raises(HubStoreError) as exc_info:
            ro_hub.import_new_chat_messages([valid_chat])
        assert exc_info.value.status == 403
