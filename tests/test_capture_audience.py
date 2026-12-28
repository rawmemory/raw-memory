"""The act of connecting a device agent never widens a remote grant."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from context_hub.delivery import external_delivery
from context_hub.evidence_visibility import has_private_evidence
from context_hub.mobile_export import export_mobile_snapshot
from context_hub.models import PrivacyRuleIn, RawEventIn, now_ms
from context_hub.privacy import LEGACY_CAPTURE_DEFAULTS
from context_hub.remote_mcp import _execute_cloud_tool, build_portable_context_brief
from context_hub.store import HubStore

DEVICE = "GinkgoStudioLark"
PUBLIC = "SkyGalleryBirch"
PROJECT = "season-plan"


def _ingest(store, source, key, text=DEVICE, **privacy):
    return store.ingest_event(RawEventIn(
        source=source, kind="message", actor="user", project=PROJECT, t_start=now_ms() - 9000,
        content={"text": f"{text} meeting preferences for Friday", "title": text},
        provenance={"connector": "capture", "source_id": key}, privacy=privacy,
    ))["event"]


def _cloud(store, tool="recall_memory", **args):
    return _execute_cloud_tool(
        store.data_dir,
        {"label": "test", "scopes": ["memories:read", "memories:write"]},
        tool, args,
    )


def test_rules_upgrade_is_exact_and_preserves_history(tmp_path):
    with closing(HubStore(tmp_path)) as store:
        with store._tx(True) as conn:
            for key, old in LEGACY_CAPTURE_DEFAULTS.items():
                conn.execute(
                    "UPDATE privacy_rules SET default_tier='local_only', description=? WHERE id=?",
                    (old, key),
                )
        store.upsert_privacy_rule(PrivacyRuleIn(
            scope="source", match_value="location", default_tier="local_only",
            description="owner exception", priority=10,
        ))
        old = _ingest(store, "im.chat", "old")
        assert old["privacy"]["tier"] == "local_only"
    with closing(HubStore(tmp_path)) as store:
        assert store.is_schema_current()
        assert _ingest(store, "location", "geo")["privacy"]["tier"] == "local_only"
        for src in ("im.chat", "email", "calendar.local"):
            event = _ingest(store, src, src)
            assert event["privacy"]["tier"] == "shareable"
            assert event["privacy"]["device_bound"] is True
        retry = _ingest(store, "im.chat", "old", "edited", tier="shareable")
        assert retry["id"] == old["id"]
        assert retry["privacy"]["tier"] == "local_only"


@pytest.mark.parametrize("markdown", [True, False])
def test_raw_derived_and_cross_device_boundaries(tmp_path: Path, markdown):
    with closing(HubStore(tmp_path / "data", initialize_memory=markdown)) as store:
        bound = _ingest(store, "im.chat", "private")
        custom = _ingest(store, "notes", "extension", device_bound=True)
        shared = _ingest(store, "ai_chat", "visible", PUBLIC, tier="shareable")
        local = store.get_context_pack(query=DEVICE, agent=True, max_tokens=3000)
        assert DEVICE in str(local)
        saved = store.remember_from_agent(
            title="Friday delivery " + DEVICE, body=DEVICE + " wants a weekly agenda",
            project=PROJECT, evidence_ids=[shared["id"], bound["id"]],
        )
        card_id = saved["memory"]["id"]
        assert DEVICE in str(store.get_context_pack(query=DEVICE, agent=True, max_tokens=3000))
        for target in (bound["id"], custom["id"], bound["episode_id"], card_id):
            payload, err, reason, _ = _cloud(store, "expand_evidence", id=target)
            assert err and DEVICE not in str(payload), (target, reason, payload)
        payload, err, _, _ = _cloud(store, "expand_evidence", id=shared["id"])
        assert not err and PUBLIC in str(payload) and DEVICE not in str(payload), payload
        for args in ({"scope": "recent"}, {"scope": "project", "project": PROJECT},
                     {"scope": "brief"}, {"query": "meeting"}, {"query": "Friday"}, {}):
            payload, err, reason, _ = _cloud(store, **args)
            assert not err and DEVICE not in str(payload), (args, reason, payload)
        assert DEVICE not in str(build_portable_context_brief(store.data_dir, store=store))
        for target in ("mobile", "bundle"):
            out = tmp_path / target
            if target == "mobile":
                export_mobile_snapshot(store, out)
            else:
                store.export_static_memory_bundle(out)
            for f in out.rglob("*"):
                if f.is_file():
                    assert DEVICE.encode() not in f.read_bytes(), f.name
        payload, err, _, _ = _cloud(
            store, "remember", title="Rewrite receipt", body="Unrelated follow up",
            evidence_ids=[bound["id"]],
        )
        assert err and DEVICE not in str(payload)
        assert DEVICE in str(store.get_context_pack(query=DEVICE, agent=True, max_tokens=3000))


@pytest.mark.parametrize("in_memory", [False, True])
def test_delivery_does_not_change_device_or_leave_a_view(tmp_path, in_memory):
    with closing(HubStore(tmp_path, in_memory=in_memory)) as store:
        rid = _ingest(store, "notes", "bound", device_bound=True)["id"]
        def is_restricted(external):
            if external:
                with external_delivery(), store.read_snapshot() as conn:
                    assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
                    return has_private_evidence(conn, [rid])
            with store._tx(False) as conn:
                assert not conn.execute("SELECT 1 FROM sqlite_temp_master WHERE type='view'").fetchone()
                return has_private_evidence(conn, [rid])
        assert is_restricted(True)
        assert not is_restricted(False)
        with (
            store.read_snapshot(), external_delivery(),
            pytest.raises(sqlite3.OperationalError), store._tx(False)
        ):
            pytest.fail("must not reuse a device-only snapshot")
        if not in_memory:
            scopes = [True, False] * 4
            with ThreadPoolExecutor(max_workers=4) as pool:
                assert list(pool.map(is_restricted, scopes)) == scopes


def test_only_intact_privacy_objects_can_use_the_legacy_delivery_default(tmp_path):
    """An absent device flag in a valid old record differs from a damaged envelope."""
    with closing(HubStore(tmp_path)) as store:
        old = _ingest(store, "notes", "legacy", text=PUBLIC, tier="shareable")["id"]
        bound = _ingest(store, "im.chat", "bound")["id"]
        for payload in (
            "[]", "null", "{}", '{"privacy":null}', '{"privacy":"shareable"}',
            '{"privacy":{}}', '{"privacy":{"tier":"unknown"}}',
            '{"privacy":{"tier":"shareable","device_bound":"false"}}',
            '{"privacy":{"tier":"shareable","device_bound":null}}',
        ):
            with store._tx(True) as conn:
                conn.execute("UPDATE raw_events SET event_json=? WHERE id=?", (payload, bound))
            with external_delivery(), store.read_snapshot() as conn:
                assert not has_private_evidence(conn, [old])
                assert has_private_evidence(conn, [bound]), payload


@pytest.mark.parametrize("read_only", [False, True])
def test_wal_pool_keeps_external_reads_out_of_device_workers(tmp_path, read_only):
    """A warmed device connection must never serve an external FTS query or vice versa."""
    with closing(HubStore(tmp_path)) as owner:
        bound = _ingest(owner, "notes", "bound", tier="shareable", device_bound=True)["id"]
        public = _ingest(owner, "notes", "portable", PUBLIC, tier="shareable")["id"]
        with closing(HubStore(tmp_path, read_only=read_only)) as reader:
            def search(conn):
                rows, _, _ = reader._query_raw_fts_with_chunks(
                    conn, q="meeting preferences Friday", agent=True, project=PROJECT
                )
                return {row["id"] for row in rows}

            with reader.read_snapshot() as local:
                assert reader._can_parallel_ro(local)
                assert search(local) == {bound, public}

            with external_delivery():
                with reader.read_snapshot() as portable:
                    assert portable is not local
                    assert not reader._can_parallel_ro(portable)
                    assert search(portable) == {public}
                with reader._tx(False) as direct:
                    assert not reader._can_parallel_ro(direct)
                    assert search(direct) == {public}

            with reader.read_snapshot() as restored:
                assert search(restored) == {bound, public}

            owner.update_raw_privacy(public, "local_only")
            with external_delivery(), reader.read_snapshot() as restricted:
                assert not search(restricted)
            with reader.read_snapshot() as fresh:
                assert search(fresh) == {bound}


def _poll_event(source="notes.fixture", *, tier="local_only", bound=True):
    return RawEventIn(
        source=source, kind="message", actor="user", t_start=now_ms() - 9000,
        content={"text": "Synthetic reminder"}, privacy={"tier": tier, "device_bound": bound},
        provenance={"connector": "capture", "source_id": "entry"},
    )


@pytest.mark.parametrize("source", ["email", "notes.fixture"])
def test_local_only_device_capture_is_idempotent_from_first_delivery(tmp_path, source):
    """REC-339: both a source default and an explicit audience must survive retries."""
    event = _poll_event(source, bound=True if source == "notes.fixture" else None)
    with closing(HubStore(tmp_path)) as store:
        assert store.ingest_batch([event])["created"] == 1
        first, = store.list_raw(agent=False)
        key = first["id"]
        for _ in range(2):
            poll = store.ingest_batch([event])
            assert (poll["created"], poll["updated"], poll["existing"]) == (0, 0, 1)
        assert first["privacy"]["locked"] and first["privacy"]["device_bound"]
        archived, = store.raw_log.iter_events()
        assert archived["privacy"] == first["privacy"]
        assert not store.raw_log.privacy_overrides()
        assert store.get_raw(key)["revision"] == first["revision"]
        event.content["text"] = "Revised reminder"
        event.privacy.tier = "shareable"
        assert store.ingest_batch([event])["updated"] == 1
        assert store.ingest_batch([event])["existing"] == 1
        assert store.get_raw(key)["revision"] == first["revision"] + 1
        assert store.get_raw(key)["privacy"]["tier"] == "local_only"
        assert not store.list_raw(agent=True)
        store.delete_raw(key)
        assert store.ingest_batch([event])["deleted_skipped"] == 1


def test_restriction_is_applied_once_even_if_retry_omits_device_flag(tmp_path):
    event = _poll_event(tier="shareable")
    with closing(HubStore(tmp_path)) as store:
        original = store.ingest_event(event)["event"]
        assert not original["privacy"].get("locked")
        assert store.list_raw(agent=True)
        event.privacy.device_bound = None
        event.privacy.tier = "local_only"
        assert store.ingest_event(event)["status"] == "updated"
        assert store.ingest_event(event)["status"] == "existing"
        current = store.get_raw(original["id"])
        assert current["privacy"]["locked"] and current["privacy"]["device_bound"]
        assert not store.list_raw(agent=True)


@pytest.mark.parametrize("explicit_grant", [False, True])
def test_rebuild_preserves_legacy_device_limit_unless_owner_granted_access(tmp_path, explicit_grant):
    event = _poll_event()
    event.id = "ev_01K00000000000000000000000"
    event.t_observed = now_ms() - 1000
    with closing(HubStore(tmp_path)) as store:
        store.raw_log.append(event.model_dump(mode="json", exclude_none=True))
        if explicit_grant:
            store.raw_log.record_privacy_override(event.id, "shareable", now_ms(), lock=False)
        store.upsert_privacy_rule(PrivacyRuleIn(
            scope="source", match_value=event.source, default_tier="shareable", priority=10,
        ))
        assert store.rebuild_from_l0()["restored_raw_events"] == 1
        archived, = store.raw_log.iter_events()
        assert not archived["privacy"].get("locked")
        assert bool(store.list_raw(agent=True)) is explicit_grant
        assert store.ingest_event(event)["status"] == "existing"
        assert bool(store.list_raw(agent=True)) is explicit_grant
