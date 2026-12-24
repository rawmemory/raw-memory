"""Adversarial regression tests for compact briefing and cursor read paths."""

from __future__ import annotations

import sqlite3

import pytest

from context_hub import context_brief, context_stream
from context_hub.context_brief import build_brief
from context_hub.context_stream import RawContext, Scope, public_id
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

HOUR = 3_600_000


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path)
    yield store
    store.close()


def put(
    hub,
    raw_id,
    at,
    *,
    source="calendar.local",
    kind="calendar_event",
    project="paper-kites",
    tier="shareable",
    actor="owner",
    title=None,
    text=None,
    ctx=None,
    until=None,
):
    return hub.ingest_event({
        "id": raw_id,
        "source": source,
        "kind": kind,
        "project": project,
        "actor": actor,
        "privacy": {"tier": tier},
        "t_start": at,
        "t_end": None,
        "content": {"title": raw_id if title is None else title, "text": raw_id if text is None else text},
        "context": dict(ctx or {}),
        "valid_until": until if until is not None else now_ms() + 8 * 24 * HOUR,
        "provenance": {"source_id": raw_id, "connector": "provider-test"},
    })


def test_decision_citing_denied_voice_evidence_is_withheld(hub):
    now = now_ms()
    put(hub, "ev_voice_denied", now - 5000, source="voice", kind="transcript", actor="other",
        text="Synthetic voice")
    hub.commit_curation_batch({
        "curator_agent": "owner",
        "decisions": [{
            "project": "paper-kites",
            "topic": "voice",
            "statement": "Use denied voice quote",
            "authority": "user_confirmed",
            "valid_at": now - 100,
            "evidence_ids": ["ev_voice_denied"],
        }],
    }, sync_md=False)
    # A legacy decision may predate knowledge that a recording was ambient.
    with sqlite3.connect(hub.data_dir / "hub.sqlite3") as conn:
        conn.execute("""UPDATE raw_events SET event_json=json_set(event_json,'$.context.capture_mode','always_on')
                        WHERE id='ev_voice_denied'""")
    with pytest.raises(HubStoreError) as exc:
        RawContext(hub).expand("ev_voice_denied")
    assert exc.value.status == 404
    stream = RawContext(hub)
    assert stream.coverage()["channels"] == []
    assert stream.coverage(owner=True)["channels"][0]["withheld"] == 1
    assert stream.snapshot()["items"] == []
    assert build_brief(hub)["items"] == []


def test_page_pins_eligibility_clock_across_backward_clock_step(hub, monkeypatch):
    t1 = now_ms()
    put(hub, "ev_live", t1 - 2000, source="notes.manual", kind="note", actor="self", until=t1 + HOUR)
    put(hub, "ev_expired", t1 - 1000, source="notes.manual", kind="note", actor="self", until=t1 - 50)
    clock = [t1]
    monkeypatch.setattr(context_stream, "now_ms", lambda: clock[0])
    stream = RawContext(hub)

    p1 = stream.page(Scope(source="notes.manual"), limit=1)
    assert [i["id"] for i in p1["items"]] == ["ev_live"]
    assert not p1["has_more"]

    # Step clock backwards into (t1 - 100, t1 - 50) and mutate the already-expired event.
    clock[0] = t1 - 100
    put(hub, "ev_expired", t1 - 1000, source="notes.manual", kind="note", actor="self", title="edited", until=t1 - 50)
    delta = stream.page(Scope(source="notes.manual"), cursor=p1["cursor"], limit=10)
    assert delta["items"] == []


def test_page_delta_and_expiries_never_leak_vault_or_denied_voice_refs(hub, monkeypatch):
    t1 = now_ms()
    clock = [t1]
    monkeypatch.setattr(context_stream, "now_ms", lambda: clock[0])
    stream = RawContext(hub)
    init = stream.page(Scope(), limit=10)
    assert not init["has_more"]

    put(hub, "ev_vault_secret", t1 + 10, source="vault", kind="secret", actor="self", until=t1 + 500)
    put(hub, "ev_voice_denied", t1 + 20, source="voice", kind="transcript", actor="other", ctx={"capture_mode":"always_on"}, until=t1 + 500)

    clock[0] = t1 + 100
    delta = stream.page(Scope(), cursor=init["cursor"], limit=10)
    assert delta["items"] == []
    assert delta["withdrawn_refs"] == []

    clock[0] = t1 + 1000
    expired = stream.page(Scope(), cursor=delta["cursor"], limit=10)
    assert expired["items"] == []
    assert expired["withdrawn_refs"] == []


def test_expand_hides_existence_of_denied_opaque_handles(hub):
    now = now_ms()
    raw_id = "opaque-record@example.invalid"
    put(hub, raw_id, now - 1000, source="notes.manual", kind="note", actor="self", tier="local_only")
    denied_handle = public_id(raw_id)
    missing_handle = "opaque." + "0" * 64
    assert denied_handle.startswith("opaque.")
    stream = RawContext(hub)
    with pytest.raises(HubStoreError) as denied_exc:
        stream.expand(denied_handle)
    with pytest.raises(HubStoreError) as missing_exc:
        stream.expand(missing_handle)
    assert denied_exc.value.status == missing_exc.value.status == 404
    assert str(denied_exc.value) == str(missing_exc.value) == "Evidence unavailable"


def test_ai_chat_tool_results_and_tool_origin_are_not_attributed_to_self(hub):
    now = now_ms()
    promise = "我来提交纸鸢的最终稿。"
    put(
        hub,
        "ev_tool_result",
        now - 2000,
        source="ai_chat",
        kind="tool_result",
        actor="self",
        title=promise,
        text=promise,
        ctx={"role": "user", "session_id": "s_tool", "origin": "user"},
    )
    put(
        hub,
        "ev_tool_origin",
        now - 1000,
        source="ai_chat",
        kind="chat_turn",
        actor="self",
        title=promise,
        text=promise,
        ctx={"role": "user", "session_id": "s_origin", "origin": "tool"},
    )
    stream = RawContext(hub)
    assert stream.expand("ev_tool_result")["role"] == "agent"
    assert stream.expand("ev_tool_origin")["role"] == "automation"
    assert build_brief(hub)["items"] == []


def test_clock_skewed_successor_still_supersedes_ci_failure_and_chat_turn(hub, monkeypatch):
    now = now_ms()
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    ci_ctx = {"repo": "demo", "workflow_name": "build", "head_branch": "main", "status": "completed"}
    put(
        hub,
        "ev_ci_fail",
        now - 3000,
        source="dev.test",
        kind="workflow_run",
        actor="other",
        ctx={**ci_ctx, "work_lifecycle": "blocked", "conclusion": "failure"},
    )
    put(
        hub,
        "ev_ci_pass_skew",
        now + 5000,
        source="dev.test",
        kind="workflow_run",
        actor="other",
        ctx={**ci_ctx, "work_lifecycle": "tested", "conclusion": "success"},
    )
    put(
        hub,
        "ev_chat_promise",
        now - 4000,
        source="ai_chat",
        kind="chat_turn",
        actor="self",
        title="我来提交纸鸢的最终稿。",
        text="我来提交纸鸢的最终稿。",
        ctx={"role": "user", "session_id": "skew", "origin": "user"},
    )
    put(
        hub,
        "ev_chat_reply_skew",
        now + 5000,
        source="ai_chat",
        kind="chat_turn",
        actor="assistant",
        title="好的，已收到。",
        text="好的，已收到。",
        ctx={"role": "assistant", "session_id": "skew", "origin": "user"},
    )
    assert build_brief(hub)["items"] == []


def test_malformed_event_json_does_not_crash_session_scope_or_signal_supersession(hub):
    now = now_ms()
    put(
        hub,
        "ev_clean_chat",
        now - 2000,
        source="ai_chat",
        kind="chat_turn",
        actor="self",
        title="我来提交纸鸢的最终稿。",
        text="我来提交纸鸢的最终稿。",
        ctx={"role": "user", "session_id": "clean", "origin": "user"},
    )
    put(
        hub,
        "ev_bad_json",
        now - 1000,
        source="ai_chat",
        kind="chat_turn",
        actor="self",
        title="corrupt",
        text="corrupt",
        ctx={"role": "user", "session_id": "other", "origin": "user"},
    )
    with sqlite3.connect(hub.data_dir / "hub.sqlite3") as conn:
        # Simulate an old or partially restored archive without its expression index.
        conn.execute("DROP INDEX IF EXISTS idx_raw_source_session")
        conn.execute("DROP INDEX IF EXISTS idx_raw_active_secret_leaks")
        conn.execute("UPDATE raw_events SET event_json='{bad' WHERE id='ev_bad_json'")
        conn.commit()
    page = RawContext(hub).page(Scope(session_id="clean"))
    assert [i["id"] for i in page["items"]] == ["ev_clean_chat"]
    assert [i["id"] for i in build_brief(hub)["items"]] == ["ev_clean_chat"]
