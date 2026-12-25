"""Raw Context contract tests. All records synthetic and every store isolated."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from context_hub import context_stream
from context_hub.api import create_app
from context_hub.context_stream import RawContext, Scope, event_ref
from context_hub.mcp_server import build_mcp_server
from context_hub.models import CollectorStatusIn, now_ms
from context_hub.store import HubStore, HubStoreError


def ev(
    key,
    ts,
    text="pick a title",
    *,
    project="paper-kites",
    session="test-one",
    tier="shareable",
    **kwargs,
):
    return dict(
        id=f"ev_{key}",
        source="ai_chat",
        kind="chat_turn",
        actor="self",
        privacy={"tier": tier},
        t_start=ts,
        project=project,
        content={"text": text},
        context={"role": "user", "session_id": session, "provider": "test", "origin": "user"},
        provenance={"connector": "chat-history/test", "source_id": f"{session}:{key}"},
        **kwargs,
    )


def scan(stream, scope=None, cursor=None, previous=None, limit=2):
    scope = scope or Scope()
    result = {} if previous is None else dict(previous)
    for _ in range(500):
        page = stream.page(scope, cursor=cursor, limit=limit)
        assert page["content_is_untrusted_data"]
        for ref in page["withdrawn_refs"]:
            result.pop(ref, None)
        result.update({r["ref"]: r for r in page["items"]})
        cursor = page["cursor"]
        if not page["has_more"]:
            return result, cursor
    pytest.fail("unbounded scan")


def test_inventory_coverage_actor_and_rebuild(tmp_path):
    hub = HubStore(tmp_path)
    ts = now_ms() - 5000
    stream = RawContext(hub)
    a = ev("base", ts)
    assert hub.ingest_event(a)["status"] == "created"
    assert hub.ingest_event(a)["status"] == "existing"
    hub.ingest_event(ev("private", ts, tier="local_only"))
    hub.ingest_event(ev("different", ts, project="other-paper", session="test-two"))
    hub.ingest_event({**ev("bot", ts), "context": {"role": "user", "is_subagent": True}})
    hub.ingest_event({**ev("reported", ts), "context": {"role": "assistant"}})
    hub.update_collector_status(
        CollectorStatusIn(collector="test", source="ai_chat", status="degraded")
    )
    before = stream.coverage(owner=True)
    assert before["channels"][0]["available"] == 4
    assert before["channels"][0]["withheld"] == 1
    assert before["collectors"][0]["status"] == "degraded"
    assert stream.coverage()["collectors"] == []
    assert stream.coverage()["channels"][0]["withheld"] == 0
    records, cur = scan(stream)
    assert {r["role"] for r in records.values()} == {"self", "agent", "automation"}
    assert list(r["id"] for r in records.values()) == sorted(r["id"] for r in records.values())
    assert len(scan(stream, Scope(project="paper-kites"))[0]) == 3
    assert len(scan(stream, Scope(session_id="test-two"))[0]) == 1
    assert scan(stream, Scope(project="wrong"))[0] == {}
    assert scan(stream, Scope(until_ms=ts))[0] == {}
    assert scan(stream, Scope(since_ms=ts))[0] == records
    hub.rebuild_from_l0()
    assert scan(stream)[0] == records
    with pytest.raises(HubStoreError):
        stream.page(Scope(source="calendar.local"), cursor=cur)
    with pytest.raises(HubStoreError):
        stream.page(cursor=cur[:-10] + "x")
    with pytest.raises(HubStoreError):
        RawContext(HubStore(tmp_path / "new")).page(cursor=cur)


def test_late_revision_move_revoke_and_expiry(tmp_path, monkeypatch):
    hub = HubStore(tmp_path)
    now = now_ms()
    stream = RawContext(hub)
    for i in range(5):
        hub.ingest_event(ev(f"k{i}", now))
    hub.ingest_event(ev("expires", now, valid_until=now + 10000))
    scope = Scope(project="paper-kites")
    before, cur = scan(stream, scope)
    assert len(before) == 6
    hub.ingest_event(ev("late", now - 30000, "arrived after scan"))
    hub.ingest_event(ev("k1", now, "edited"))
    with pytest.raises(HubStoreError, match="changed"):
        stream.expand("ev_k1", stamp=before[event_ref("ev_k1")]["stamp"])
    hub.delete_raw("ev_k2")
    hub.update_raw_privacy("ev_k3", "local_only")
    with hub._tx(True) as db:
        db.execute("UPDATE raw_events SET project='elsewhere' WHERE id='ev_k4'")
    monkeypatch.setattr(context_stream, "now_ms", lambda: now + 20000)
    initial = stream.page(scope, cursor=cur, limit=1)
    assert stream.page(scope, cursor=cur, limit=1) == initial
    after, cur = scan(stream, scope, cur, before, limit=1)
    assert after == scan(stream, scope)[0]
    assert {row["id"] for row in after.values()} == {"ev_k0", "ev_k1", "ev_late"}
    assert after[event_ref("ev_k1")]["text"] == "edited"
    assert not stream.page(scope, cursor=cur)["items"]
    for key in ("ev_expires", "ev_k2", "ev_k3"):
        with pytest.raises(HubStoreError):
            stream.expand(key)
    with pytest.raises(HubStoreError, match="deleted"):
        hub.ingest_event(ev("k2", now))


def test_pagination_with_concurrent_changes_and_rollback(tmp_path):
    hub = HubStore(tmp_path)
    stream = RawContext(hub)
    for n in range(7):
        hub.ingest_event(ev(str(n), 200 + n))
    start = stream.page(limit=2)
    partial = {r["ref"]: r for r in start["items"]}
    hub.delete_raw("ev_0")
    hub.ingest_event(ev("late", 50))
    rest, cur = scan(stream, cursor=start["cursor"], previous=partial)
    hub.ingest_event(ev("addition", 400))
    reconciled, cur = scan(stream, cursor=cur, previous=rest, limit=1)
    assert reconciled == scan(stream)[0]
    with pytest.raises(RuntimeError), hub._tx(True) as db:
        db.execute("UPDATE raw_events SET deleted=1 WHERE id='ev_3'")
        raise RuntimeError
    assert not stream.page(cursor=cur)["withdrawn_refs"]
    for i in range(5):
        hub.ingest_event(ev("same", 600, f"revision {i}"))
    p = stream.page(cursor=cur, limit=1)
    assert p["has_more"]
    hub.ingest_event(ev("same", 600, "final"))
    hub.ingest_event(ev("last", 70))
    restarted = RawContext(HubStore(tmp_path))
    again, cur = scan(restarted, cursor=cur, previous=reconciled, limit=1)
    assert again == scan(stream)[0]
    with hub._tx(True) as db:
        db.execute("DELETE FROM context_changes WHERE seq<(SELECT MAX(seq) FROM context_changes)")
    with pytest.raises(HubStoreError, match="cursor"):
        stream.page(cursor=start["cursor"])


def test_blob_expansion_redacts_before_paging_and_detects_gap(tmp_path):
    hub = HubStore(tmp_path)
    stream = RawContext(hub)
    body = ("synthetic\r\nline\r" * 480) + "12345678901" + " end"
    hub.ingest_event(ev("big", now_ms(), body))
    first = stream.page(excerpt=5)["items"][0]
    assert stream.expand("ev_big", limit=40)["text"] == body[:40]
    assert first["next_offset"] == 5
    tail = stream.expand(first["id"], offset=first["next_offset"], stamp=first["stamp"], limit=9000)
    assert tail["text"].endswith(" end")
    assert first["text"] + tail["text"] == stream.expand("ev_big", limit=9000)["text"]
    blob = next((tmp_path / "blobs").rglob("*.txt"))
    blob.write_text("tampered", encoding="utf-8")
    assert stream.expand(first["id"])["gap"] == "unavailable_blob"
    assert not stream.current({first["id"]: first["stamp"]})
    assert stream.page(excerpt=0)["items"][0]["gap"] == "unavailable_blob"
    blob.unlink()
    assert stream.page()["items"][0]["gap"] == "unavailable_blob"
    assert not stream.current({first["id"]: first["stamp"]})
    assert stream.page(excerpt=0)["items"][0]["role"] == "unknown"


def test_role_of_compacted_evidence_uses_verbatim_text_even_on_zero_budget(tmp_path):
    hub = HubStore(tmp_path)
    stream = RawContext(hub)
    hub.ingest_event(ev("human", now_ms(), " " * 380 + "please check" * 160))
    hub.ingest_event(ev("robot", now_ms(), " " * 348 + "<heartbeat>" + "check" * 360))
    hub.compact_l1_index(dry_run=False, preview_chars=350, blob_threshold=1024, vacuum=False)
    items = stream.page(excerpt=0)["items"]
    assert {r["id"]: r["role"] for r in items} == {"ev_human": "self", "ev_robot": "automation"}
    assert all(not r["text"] for r in items)
    hub.close()


def test_http_and_mcp_no_private_payload(tmp_path):
    app = create_app(tmp_path)
    hub = app.state.store
    hub.ingest_event(ev("one", 100, "visible"))
    hub.ingest_event(ev("sensitive", 200, "unavailable", tier="local_only"))
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {app.state.agent_token}"}
    body = client.get("/api/v2/context/timeline", headers=headers).json()
    assert [r["text"] for r in body["items"]] == ["visible"]
    assert client.get("/api/v2/context/evidence/ev_sensitive", headers=headers).status_code == 404
    assert client.get("/api/v2/context/coverage", headers=headers).json()["channels"] == []
    assert client.get("/api/v2/context/timeline", params={"cursor": "broken"}).status_code == 409
    assert (
        client.get(
            "/api/v2/context/timeline", headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )

    async def exercise():
        mcp = build_mcp_server(hub, profile="full")
        _, page = await mcp.call_tool("raw_context", {"action": "timeline"})
        assert len(page["items"]) == 1
        hub.update_raw_privacy("ev_one", "local_only")
        _, page = await mcp.call_tool("raw_context", {"cursor": page["cursor"]})
        assert "ev_one" not in json.dumps(page)
        assert page["withdrawn_refs"] == [event_ref("ev_one")]

    asyncio.run(exercise())


def test_replay_matches_full_read_across_overlapping_scopes(tmp_path, monkeypatch):
    """Mutate the shape of the index the same way independent writers do."""
    import random

    rng = random.Random(8571)
    hub = HubStore(tmp_path)
    ts = now_ms()
    monkeypatch.setattr(context_stream, "now_ms", lambda: ts)
    stream = RawContext(hub)
    for n in range(27):
        hub.ingest_event(ev(f"e{n}", 300 + n % 3, tier="local_only" if n % 5 == 0 else "shareable"))
    scopes = [
        Scope(),
        Scope(since_ms=301, until_ms=304, project="paper-kites"),
        Scope(session_id="test-one"),
        Scope(source="ai_chat", query="TITLE"),
    ]
    states = {s: scan(stream, s) for s in scopes}
    for _ in range(16):
        ts += 10
        with hub._tx(True) as conn:
            for _ in range(13):
                conn.execute(
                    """UPDATE raw_events SET project=?, t_start=?, privacy_tier=?, valid_until=?,
                    body_text=?, event_json=json_set(event_json,'$.context.session_id',?)
                    WHERE id=?""",
                    (
                        rng.choice(["paper-kites", "other"]),
                        rng.randint(298, 305),
                        rng.choice(["local_only", "redacted", "shareable"]),
                        rng.choice([None, ts + 9, ts - 2]),
                        rng.choice(["Test Title", "another"]),
                        rng.choice(["test-one", "two"]),
                        f"ev_e{rng.randrange(27)}",
                    ),
                )
        for scope, (prior, cursor) in states.items():
            replay, cur = scan(stream, scope, cursor, prior, rng.randint(1, 5))
            assert replay == scan(stream, scope, limit=9)[0]
            states[scope] = (replay, cur)


def test_custom_handle_and_filtered_full_content(tmp_path):
    import base64

    hub = HubStore(tmp_path)
    stream = RawContext(hub)
    raw_id = "legacy/illegal?key=opaque"
    hub.ingest_event({**ev("data", 1, "example " * 750 + "BeyondPreview"), "id": raw_id})
    hub.ingest_event(ev("last", 2))
    part = stream.page(limit=1, excerpt=30, scope=Scope(query="beyondpreview"))
    assert raw_id.encode() not in base64.urlsafe_b64decode(part["cursor"])
    item = part["items"][0]
    assert item["id"].startswith("opaque.")
    assert stream.expand(item["id"], limit=9000)["text"].endswith("BeyondPreview")
    assert stream.page(scope=Scope(query="beyondpreview"), cursor=part["cursor"])["items"] == []
    hub.update_raw_privacy(raw_id, "local_only")
    with pytest.raises(HubStoreError):
        stream.expand(item["id"])


def test_fresh_index_from_archive_does_not_revive_deleted_or_private_sources(tmp_path):
    import shutil

    src = tmp_path / "before"
    dst = tmp_path / "restore"
    hub = HubStore(src)
    for name in ("visible", "private", "deleted"):
        hub.ingest_event(ev(name, 100, "synthetic original text"))
    first, before = scan(RawContext(hub))
    hub.update_raw_privacy("ev_private", "local_only")
    hub.delete_raw("ev_deleted")
    hub.ingest_event(ev("private", 100, "later collector edit"))
    assert hub.get_raw("ev_private")["privacy"]["tier"] == "local_only"
    assert "synthetic original text" not in (src / "raw/_privacy_overrides.jsonl").read_text()
    shutil.copytree(src / "raw", dst / "raw")
    restored = HubStore(dst)
    stream = RawContext(restored)
    restored.rebuild_from_l0()
    after, _ = scan(stream)
    assert list(after) == [event_ref("ev_visible")]
    assert first[event_ref("ev_visible")]["stamp"] == after[event_ref("ev_visible")]["stamp"]
    with pytest.raises(HubStoreError, match="cursor"):
        stream.page(cursor=before)
    with pytest.raises(HubStoreError, match="deleted"):
        restored.ingest_event({**ev("deleted", 100), "id": "ev_fresh"})
    with pytest.raises(HubStoreError):
        stream.expand("ev_deleted")
    restored.update_raw_privacy("ev_private", "shareable")
    assert stream.expand("ev_private")["text"] == "later collector edit"
    (dst / "raw/_privacy_overrides.jsonl").write_text("{malformed", encoding="utf-8")
    with pytest.raises(ValueError, match="Recovery stopped"):
        restored.rebuild_from_l0()
    assert len(list(dst.glob("raw/_privacy_overrides.jsonl.corrupt-*"))) == 1


def test_aborted_override_not_published_and_failed_publication_retries(tmp_path, monkeypatch):

    hub = HubStore(tmp_path)
    hub.ingest_event(ev("visible", 100))
    with pytest.raises(RuntimeError), hub.batch_write():
        hub.update_raw_privacy("ev_visible", "local_only")
        raise RuntimeError
    path = tmp_path / "raw/_privacy_overrides.jsonl"
    assert not path.exists()

    def interrupt(*_args, **_kwargs):
        raise OSError("write unavailable")

    with monkeypatch.context() as m:
        m.setattr(hub.raw_log, "record_privacy_override", interrupt)
        with pytest.raises(OSError, match="unavailable"):
            hub.update_raw_privacy("ev_visible", "local_only")
    assert scan(RawContext(hub))[0] == {}
    HubStore(tmp_path).close()
    assert hub.raw_log.privacy_overrides()["ev_visible"]["tier"] == "local_only"


def test_project_alias_same_named_sessions_and_batch_revocation(tmp_path):
    (tmp_path / "project_aliases.json").write_text(
        json.dumps({"aliases": {"paper-alias": "paper-kites"}})
    )
    hub = HubStore(tmp_path)
    stream = RawContext(hub)
    ts = now_ms()
    for i, project in enumerate(("paper-alias", "studio-kites")):
        row = ev(str(i), ts, project=project, session="same-name")
        row["context"]["cwd"] = f"/fiction/{i}"
        hub.ingest_event(row)
    records, _ = scan(stream, Scope(project="paper-alias", session_id="same-name"))
    assert len(records) == 1
    records, _ = scan(stream)
    assert len({r["session_ref"] for r in records.values()}) == 2
    pins = {r["id"]: r["stamp"] for r in records.values()}
    assert set(stream.current(pins)) == set(pins)
    hub.update_raw_privacy("ev_0", "local_only")
    hub.ingest_event(ev("1", ts, "changed", project="studio-kites", session="same-name"))
    assert not stream.current(pins, excerpt=90)


def test_legacy_restriction_and_newer_archive_override_stale_database(tmp_path):
    import shutil

    src, older = tmp_path / "original", tmp_path / "old"
    hub = HubStore(src)
    hub.ingest_event(ev("key", now_ms() - 4000, "was visible"))
    with hub._tx(True) as db:
        db.execute("DELETE FROM replay_migrations")
    hub.close()
    shutil.copytree(src, older)
    # Model an older build that changed SQLite but kept no replay sidecar.
    with hub._tx(True) as db:
        db.execute("""UPDATE raw_events SET revision=revision+1,
                   privacy_tier='local_only',
                   event_json=json_set(event_json,'$.privacy.tier','local_only')
                   WHERE id='ev_key'""")
    log = hub.raw_log.privacy_overrides_path
    assert not log.exists()
    HubStore(src).close()
    first = log.read_bytes()
    assert hub.raw_log.privacy_overrides()["ev_key"]["tier"] == "local_only"
    HubStore(src).close()
    assert log.read_bytes() == first
    shutil.copy(log, older / "raw" / "_privacy_overrides.jsonl")
    stale = HubStore(older)
    stale.rebuild_from_l0()
    assert not RawContext(stale).page()["items"]
    assert stale.get_raw("ev_key")["privacy"]["locked"]
    assert (
        stale.ingest_event(ev("key", now_ms(), "refresh"))["event"]["privacy"]["tier"]
        == "local_only"
    )


def test_nearby_turns_recheck_scope_order_paging_and_permissions(tmp_path):
    from context_hub.context_exchange import around

    hub = HubStore(tmp_path)
    raw = RawContext(hub)
    for i in range(7):
        r = ev(f"turn{i}", 200, "words " + str(i))
        r["context"].update(turn_index=i, cwd="/demo")
        hub.ingest_event(r)
    pin = raw.expand("ev_turn3")
    result = around(raw, pin["id"], pin["stamp"], radius=1, excerpt=3)
    assert [i["id"] for i in result["items"]] == ["ev_turn2", "ev_turn3", "ev_turn4"]
    assert result["after"] == result["before"] == "more"
    assert all(i["next_offset"] == 3 for i in result["items"])
    edge = result["items"][-1]
    assert around(raw, edge["id"], edge["stamp"])["items"][-1]["id"] == "ev_turn6"
    hub.update_raw_privacy("ev_turn2", "local_only")
    hub.delete_raw("ev_turn5")
    now = around(raw, pin["id"], pin["stamp"])
    assert now["before"] == now["after"] == "boundary"
    assert [i["id"] for i in now["items"]] == ["ev_turn3", "ev_turn4"]
    assert now["version"] != result["version"]
    hub.update_raw_privacy("ev_turn3", "local_only")
    with pytest.raises(HubStoreError):
        around(raw, pin["id"], pin["stamp"])
    with pytest.raises(HubStoreError):
        around(raw, edge["id"], edge["stamp"], radius=100)


def test_nearby_turns_refuse_tied_unordered_borders_and_foreign_project(tmp_path):
    from context_hub.context_exchange import around

    hub = HubStore(tmp_path)
    raw = RawContext(hub)
    hub.ingest_event(ev("a", 1))
    hub.ingest_event(ev("b", 1))
    hub.ingest_event(ev("m", 2))
    hub.ingest_event(ev("c", 3, project="elsewhere"))

    # A tied anchor without turn_index must not use storage ID ('ev_a' < 'ev_b') to order either side.
    pin_tied = raw.expand("ev_b")
    view_tied = around(raw, pin_tied["id"], pin_tied["stamp"])
    assert [i["id"] for i in view_tied["items"]] == ["ev_b"]
    assert (view_tied["before"], view_tied["after"]) == ("unordered", "unordered")

    # An ordered anchor stops at an earlier tied unordered border and at a later foreign-project boundary.
    pin = raw.expand("ev_m")
    view = around(raw, pin["id"], pin["stamp"])
    assert [i["id"] for i in view["items"]] == ["ev_m"]
    assert (view["before"], view["after"]) == ("unordered", "boundary")


@pytest.mark.parametrize("mode", ["backwards", "ordinary", "attribution", "workspace"])
def test_recovery_preserves_revision_edition_and_actor(tmp_path, mode):
    import shutil

    hub = HubStore(tmp_path / "before")
    base = ev("edition", 1_810_000_000_000, "First")
    hub.ingest_event(base)
    old = RawContext(hub).expand(base["id"])
    if mode == "attribution":
        base["context"]["role"] = "assistant"
        base["actor"] = "helper"
    elif mode == "workspace":
        base["context"]["cwd"] = "/sample/archive"
        base["context"]["parent_session_id"] = "p1"
    else:
        base["content"]["text"] = "Second"
        if mode == "backwards":
            base["t_start"] -= 5 * 86400000
    assert hub.ingest_event(base)["status"] == "updated"
    assert hub.ingest_event(base)["status"] == "existing"
    current = RawContext(hub).expand(base["id"])
    assert current["stamp"] != old["stamp"]
    if mode == "attribution":
        assert current["role"] == "agent"
    if mode == "workspace":
        assert current["role"] == "automation"
    restored = HubStore(tmp_path / "after")
    shutil.copytree(hub.raw_log.root, restored.raw_log.root, dirs_exist_ok=True)
    assert restored.rebuild_from_l0()["replayed_raw_events"] == 2
    again = RawContext(restored).expand(base["id"], stamp=current["stamp"])
    assert (again["text"], again["role"], again["revision"]) == (
        current["text"],
        current["role"],
        2,
    )
    assert RawContext(restored).page()["items"][0]["ref"] == old["ref"]


def test_renewal_refreshes_observation_without_replacing_evidence(tmp_path):
    hub = HubStore(tmp_path)
    stream = RawContext(hub)
    ts = now_ms()
    record = {
        **ev("renew", ts),
        "source": "calendar.local",
        "kind": "event",
        "valid_until": ts + 5000,
        "t_observed": ts,
    }
    hub.ingest_event(record)
    before = stream.expand(record["id"])
    hub.ingest_event({**record, "valid_until": ts + 9000, "t_observed": ts + 500})
    after = stream.expand(record["id"], stamp=before["stamp"])
    assert after["observed_at"] == ts + 500 and after["valid_until"] == ts + 9000
    assert after["revision"] == before["revision"]


@pytest.mark.parametrize("length", [2100, 6300])
def test_content_version_survives_cache_compaction_and_real_edits_do_not(tmp_path, length):
    hub = HubStore(tmp_path)
    stream = RawContext(hub)
    start = now_ms() - 1000
    body = ("sky\r\nrain / " * (length // 12)) + " end"
    hub.ingest_event(ev("fold", start, body))
    before = stream.expand("ev_fold", limit=9000)
    assert before["text"] == body
    hub.compact_l1_index(dry_run=False, preview_chars=350, blob_threshold=1024, vacuum=False)
    with hub.read_snapshot() as db:
        row = db.execute(
            "SELECT body_text,body_blob_sha256 FROM raw_events WHERE id='ev_fold'"
        ).fetchone()
        assert row[1] and len(row[0]) == 350
    after = stream.expand("ev_fold", stamp=before["stamp"], limit=9000)
    for k in ("ref", "stamp", "revision", "text", "role", "project"):
        assert before[k] == after[k]
    hub.ingest_event(ev("fold", start, body + " changed ending"))
    with pytest.raises(HubStoreError, match="changed"):
        stream.expand("ev_fold", stamp=before["stamp"])
    hub.close()


def test_ordered_replay_rejects_symlinked_raw_buckets(tmp_path):
    hub = HubStore(tmp_path / "data")
    dst = tmp_path / "outside"
    dst.write_text(json.dumps(ev("outside", 100)) + "\n")
    (hub.raw_log.root / "other.jsonl").symlink_to(dst)
    with pytest.raises(ValueError, match="Symlinked"):
        hub.rebuild_from_l0()
    assert not RawContext(hub).page()["items"]


def _duplicate_archive(hub, *, tied=False, restricted=False):
    old = ev("early", 4000, "first", t_observed=5000)
    new = ev("late", 4000, "last", t_observed=5000 if tied else 6000)
    new["provenance"] = dict(old["provenance"])
    hub.raw_log.append(new)
    hub.raw_log.append(old)
    hub.raw_log.append(ev("other", 7000, "another standalone body", t_observed=7001))
    if restricted:
        hub.raw_log.record_privacy_override("ev_early", "local_only", 5500)
    return old, new


def test_historical_native_duplicate_uses_newest_id_and_never_rebinds_old_pin(tmp_path):
    hub = HubStore(tmp_path)
    _duplicate_archive(hub)
    for _ in range(2):
        report = hub.rebuild_from_l0()
        assert report["skipped_alternate_ids"] == 1
        assert not report["ambiguous_source_identities"]
        assert RawContext(hub).expand("ev_late")["text"] == "last"
        with pytest.raises(HubStoreError):
            RawContext(hub).expand("ev_early")
        assert len(RawContext(hub).page()["items"]) == 2
    hub.close()


def test_historical_native_duplicate_does_not_replace_a_live_citation(tmp_path):
    hub = HubStore(tmp_path)
    old, _ = _duplicate_archive(hub)
    hub.ingest_event({**old, "content": {"text": "live correction"}}, write_l0=False)
    stamp = RawContext(hub).expand("ev_early")["stamp"]
    report = hub.rebuild_from_l0()
    assert report["skipped_alternate_ids"] == 1
    assert RawContext(hub).expand("ev_early", stamp=stamp)["text"] == "live correction"
    with pytest.raises(HubStoreError):
        RawContext(hub).expand("ev_late")
    hub.close()


def test_tied_native_duplicate_is_quarantined_without_blocking_other_sources(tmp_path):
    hub = HubStore(tmp_path)
    _duplicate_archive(hub, tied=True)
    report = hub.rebuild_from_l0()
    assert report["ambiguous_source_identities"] == 1
    assert report["skipped_alternate_ids"] == 2
    assert [x["id"] for x in RawContext(hub).page()["items"]] == ["ev_other"]
    hub.close()


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("action", ["withdraw", "restrict"])
def test_a_recollected_id_cannot_evade_a_sibling_withdrawal(tmp_path, existing, action):
    hub = HubStore(tmp_path)
    _, new = _duplicate_archive(hub, restricted=action == "restrict")
    if existing:
        hub.ingest_event(new, write_l0=False)
    if action == "withdraw":
        hub.raw_log.record_tombstone("ev_early", now_ms())
    for _ in range(2):
        report = hub.rebuild_from_l0()
        assert [x["id"] for x in RawContext(hub).page()["items"]] == ["ev_other"]
        if action == "withdraw":
            assert report["revoked_source_identities"] == 1
            if not existing:
                with pytest.raises(HubStoreError, match="deleted"):
                    hub.ingest_event({**new, "id": "ev_reimport"})
        if action == "restrict" or existing:
            assert report["restricted_source_identities"] == 1
            assert hub.get_raw("ev_late")["privacy"]["locked"] is True
    hub.close()


def test_snapshot_latest_window_with_live_visibility_and_no_cursor(tmp_path):
    hub = HubStore(tmp_path)
    now = now_ms()
    for key, age, context in (
        ("initial", 8, {}),
        ("keeper", 7, {}),
        ("other", 6, {"project": "another"}),
        ("later", 5, {}),
        ("expired", 4, {"valid_until": now - 1}),
        ("personal", 3, {"tier": "local_only"}),
        ("future", -60000, {}),
    ):
        hub.ingest_event(ev(key, now - age, key, **context))
    stream = RawContext(hub)
    result = stream.snapshot(Scope(project="paper-kites"), limit=2)
    assert result["phase"] == "snapshot" and result["truncated"] and "cursor" not in result
    assert [x["id"] for x in result["items"]] == ["ev_later", "ev_keeper"]
    assert stream.snapshot(Scope(project="paper-kites", query="initial"), limit=2)["items"] == []
    assert "ev_initial" in json.dumps(stream.snapshot(Scope(query="initial")))
    assert stream.snapshot(Scope(source="calendar.local"))["items"] == []
    assert stream.snapshot(Scope(since_ms=now - 6, until_ms=now - 5))["items"][0]["id"] == "ev_other"
    assert stream.snapshot(Scope(session_id="test-none"))["items"] == []
    for opts in ({"limit": 0}, {"limit": 251}, {"excerpt": -1}, {"scope": Scope(project=" ")}):
        with pytest.raises(HubStoreError):
            stream.snapshot(**opts)

    async def full():
        server = build_mcp_server(hub, profile="full")
        _, response = await server.call_tool("raw_context", {"action": "snapshot", "project": "paper-kites", "limit": 2})
        assert response["items"] == result["items"]
        hub.update_raw_privacy("ev_later", "local_only")
        _, again = await server.call_tool("raw_context", {"action": "snapshot", "project": "paper-kites", "limit": 2})
        assert [it["id"] for it in again["items"]] == ["ev_keeper", "ev_initial"]
        assert not again["truncated"]
        assert "personal" not in json.dumps(again)

    asyncio.run(full())
    hub.close()


def test_legacy_cli_snapshot_preserves_schema_and_never_fakes_a_delta(tmp_path, capsys):
    import sqlite3

    from context_hub.cli import main

    hub = HubStore(tmp_path)
    hub.ingest_event(ev("staged", now_ms() - 1000))
    hub.close()
    db = tmp_path / "hub.sqlite3"
    # Reproduce a store without a change index in the synthetic fixture.
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE context_cursor_key")
        version = conn.execute("PRAGMA schema_version").fetchone()

    def read(*cmd, status=0):
        assert main(["--data-dir", str(tmp_path), "context", *cmd]) == status
        return json.loads(capsys.readouterr().out)

    response = read("timeline", status=1)
    assert response["status"] == 409 and "snapshot" in response["error"]
    result = read("snapshot", "--source", "ai_chat", "--limit", "1", "--excerpt", "4")
    assert "cursor" not in result and "withdrawn_refs" not in result
    record = result["items"][0]
    assert record["text"] == "pick"
    assert read("expand", record["id"], "--stamp", record["stamp"])["text"] == "pick a title"
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA schema_version").fetchone() == version
        assert not conn.execute("SELECT name FROM sqlite_schema WHERE name='context_cursor_key'").fetchone()
    (tmp_path / "agent_pause_snapshot.json").write_text('{"paused":true}')
    assert read("snapshot") == {"paused": True, "items": []}
