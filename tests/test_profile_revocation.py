"""Permission changes on a single citation must block derived profile text everywhere."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.mcp_server import build_mcp_server, execute_recall
from context_hub.models import RawEventIn, now_ms
from context_hub.remote_mcp import _execute_cloud_tool, build_portable_context_brief
from context_hub.store import HubStore, HubStoreError

SECRET = "ALPINE_CONFIDENTIAL_DERIVATIVE"
PROJECT = "river-study"


def _raw(store, key, project=PROJECT, tier="shareable", source="notes.manual"):
    return store.ingest_event(
        RawEventIn(
            id=key,
            source=source,
            kind="note",
            project=project,
            t_start=now_ms(),
            actor="self",
            content={"text": "Synthetic stream reading for " + key},
            provenance={"connector": "fixture", "source_id": key},
            privacy={"tier": tier},
        ),
        write_l0=False,
        sync_md=False,
    )["event"]["id"]


@pytest.fixture
def mixed(tmp_path):
    store = HubStore(tmp_path)
    ids = [_raw(store, "ev_coarse"), _raw(store, "ev_detailed")]
    store.upsert_user_profile({"static_traits": [SECRET], "evidence_ids": ids})
    store.upsert_project_profile({"project": PROJECT, "summary": SECRET, "evidence_ids": ids})
    store.upsert_project_profile(
        {"project": "public-lab", "display_name": "Open lab", "evidence_ids": ids[:1]}
    )
    try:
        assert SECRET in str(execute_recall(store, project=PROJECT))
        store.update_raw_privacy(ids[1], "local_only")
        yield store
    finally:
        store.close()


@pytest.mark.parametrize("scope", ["recent", "project", "auto"])
def test_local_and_remote_recall_drop_mixed_profiles(mixed, scope):
    args = {"scope": scope}
    if scope != "recent":
        args["project"] = PROJECT
    local = execute_recall(mixed, **args)
    remote, error, _, _ = _execute_cloud_tool(
        mixed.data_dir, {"scopes": ["memories:read"]}, "recall_memory", args
    )
    assert not error
    assert SECRET not in json.dumps(local)
    assert SECRET not in json.dumps(remote)
    assert "ev_detailed" not in str([local, remote])
    assert SECRET in mixed.get_user_profile()["static_traits"]
    assert mixed.get_project_profile(PROJECT)["summary"] == SECRET


def test_hooks_and_portable_brief_do_not_render_hidden_profiles(mixed):
    assert SECRET not in mixed.render_hot_memory_index()
    assert SECRET not in str(build_portable_context_brief(mixed.data_dir, store=mixed))
    paths = mixed.sync_markdown_memory_layer(refresh_projects=True)
    assert paths and all(SECRET not in (mixed.markdown.root / p).read_text() for p in paths)


def test_full_mcp_and_curation_status_do_not_reveal_citations(mixed):
    async def check():
        mcp = build_mcp_server(mixed, profile="full")
        for method in ("get_user_profile", "list_project_profiles", "get_context_pack"):
            _, out = await mcp.call_tool(method, {})
            assert SECRET not in str(out) and "ev_detailed" not in str(out)
            if method == "list_project_profiles":
                assert "Open lab" in str(out)
        curator = build_mcp_server(mixed, profile="curator")
        _, status = await curator.call_tool("consolidate_memory", {"action": "status"})
        assert SECRET not in str(status)

    asyncio.run(check())


def test_workbench_agent_preview_hides_derivative_not_only_its_reference(mixed):
    client = TestClient(create_workbench_app(mixed.data_dir))
    for params in ({"privacy": "shareable"}, {"redact_preview": True}):
        page = client.get("/api/memory/atlas", params=params)
        assert page.status_code == 200
        assert SECRET not in page.text and "ev_detailed" not in page.text
        assert page.json()["user_profile"] is None
        assert "Open lab" in page.text
    assert SECRET in client.get("/api/memory/atlas").text


@pytest.mark.parametrize("change", ["delete", "expire", "bad_refs", "vault"])
def test_existing_agent_session_revalidates_profile_on_each_read(mixed, change):
    mixed.update_raw_privacy("ev_detailed", "shareable")
    assert SECRET in str(execute_recall(mixed, project=PROJECT))
    if change == "delete":
        mixed.delete_raw("ev_detailed")
    else:
        with mixed._tx(True) as conn:
            if change == "expire":
                conn.execute("UPDATE raw_events SET valid_until=1 WHERE id='ev_detailed'")
            elif change == "vault":
                conn.execute("UPDATE raw_events SET source='vault.record' WHERE id='ev_detailed'")
            else:
                for table in ("user_profiles", "project_profiles"):
                    conn.execute(f"UPDATE {table} SET evidence_ids_json='{{}}'")
    assert SECRET not in str(execute_recall(mixed, project=PROJECT))
    assert SECRET not in str(build_portable_context_brief(mixed.data_dir, store=mixed))
    out_dir = mixed.data_dir.parent / ("test-bundle-" + mixed.data_dir.name)
    mixed.export_static_memory_bundle(out_dir)
    assert all(SECRET not in p.read_text() for p in out_dir.rglob("*.md"))


def test_private_focus_and_hidden_child_cannot_travel_via_public_profile(mixed):
    private = _raw(mixed, "ev_side", "hidden-lab", "local_only")
    mixed.upsert_project_profile(
        {
            "project": "hidden-lab",
            "parent_project": "public-lab",
            "summary": SECRET,
            "evidence_ids": [private],
        }
    )
    mixed.upsert_user_profile(
        {
            "static_traits": ["Manual public preference"],
            "dynamic_focus": [
                {"project": "hidden-lab", "text": SECRET},
                {"project": "public-lab", "text": "Visible milestone"},
            ],
        }
    )
    result = execute_recall(mixed, project="public-lab", scope="project")
    assert "hidden-lab" not in str(result)
    recent = execute_recall(mixed, scope="recent")
    assert "Visible milestone" in str(recent) and "Manual public preference" in str(recent)
    assert SECRET not in str(recent) and "hidden-lab" not in str(recent)


def test_agent_cannot_replace_hidden_profile_by_omitting_old_citations(mixed):
    for write, profile in (
        (mixed.upsert_user_profile, {"static_traits": ["changed"]}),
        (mixed.upsert_project_profile, {"project": PROJECT, "summary": "changed"}),
    ):
        with pytest.raises(HubStoreError) as raised:
            write({**profile, "evidence_ids": ["ev_coarse"]}, agent=True)
        assert raised.value.status == 403
    assert SECRET in str(mixed.get_user_profile())
    assert SECRET in str(mixed.get_project_profile(PROJECT))


@pytest.mark.parametrize(
    "invalid", ["[]", "[null]", '["ev_coarse", ""]', "not-json", '{"ev_coarse":1}']
)
def test_corrupt_profile_does_not_gain_owner_exception(mixed, invalid):
    with mixed._tx(True) as conn:
        conn.execute("UPDATE user_profiles SET evidence_ids_json=?, updated_by='agent'", (invalid,))
        conn.execute(
            "UPDATE project_profiles SET evidence_ids_json=?, updated_by='agent' WHERE project=?",
            (invalid, PROJECT),
        )
    assert mixed.get_user_profile(agent=True) is None
    assert mixed.get_project_profile(PROJECT, agent=True) is None
    assert mixed.get_project_profile("public-lab", agent=True)["display_name"] == "Open lab"


def test_new_citations_checked_even_if_previous_profile_is_public(mixed):
    for ids in ([], ["ev_detailed"], ["ev_nonexistent"]):
        with pytest.raises(HubStoreError) as rejected:
            mixed.upsert_project_profile(
                {"project": "public-lab", "summary": SECRET, "evidence_ids": ids}, agent=True
            )
        assert rejected.value.status == 403
    mixed.upsert_project_profile(
        {"project": "public-lab", "summary": "Verified correction", "evidence_ids": ["ev_coarse"]},
        agent=True,
    )
    assert mixed.get_project_profile("public-lab", agent=True)["summary"] == "Verified correction"
    mixed.update_raw_privacy("ev_coarse", "local_only")
    assert mixed.get_project_profile("public-lab", agent=True) is None


def test_batch_privacy_lookups_scale_with_references_and_honor_revocation():
    """Bound SQLite work, independent of scheduler delays and the size of the live archive."""
    import sqlite3
    from contextlib import closing

    from context_hub.evidence_visibility import has_private_evidence

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE raw_events (
                id TEXT PRIMARY KEY, source TEXT, privacy_tier TEXT, deleted INTEGER, valid_until INTEGER,
                event_json TEXT, body_text TEXT, t_start INTEGER
            );
            CREATE INDEX by_privacy ON raw_events(privacy_tier, deleted, t_start DESC);
            WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x < 20000)
            INSERT INTO raw_events SELECT 'evt-' || x, 'notes.manual','shareable', 0, NULL, '{}', '', x FROM n;
        """)
        ticks = 0

        def step():
            nonlocal ticks
            ticks += 1
            return 0

        refs = [f"evt-{j}" for j in range(1, 263)]
        conn.set_progress_handler(step, 100)
        assert not has_private_evidence(conn, refs)
        conn.set_progress_handler(None, 0)
        assert ticks < 300, "Small evidence checks must not rescan every allowed row"
        for clause in ("deleted=1", "privacy_tier='local_only'", "source='vault.fields'", "valid_until=1"):
            conn.execute(f"UPDATE raw_events SET {clause} WHERE id='evt-133'")
            assert has_private_evidence(conn, refs)
            conn.rollback()
            assert not has_private_evidence(conn, refs)
        assert has_private_evidence(conn, [*refs, "missing"])


def test_project_preview_uses_one_profile_check_and_no_implicit_usage(tmp_path, monkeypatch):
    from context_hub.models import MemoryCurationIn

    store = HubStore(tmp_path)
    try:
        ev = _raw(store, "ev_reference")
        store.upsert_project_profile({"project": PROJECT, "summary": "River delta", "evidence_ids": [ev]})
        mem = store.save_manual_memory(
            MemoryCurationIn(
                title="Site access", body="Wear a blue badge near the water",
                project=PROJECT, kind="fact", evidence_ids=[ev],
            )
        )
        calls = []
        underlying = store.list_project_profiles

        def counted(*args, **kwargs):
            calls.append(kwargs["agent"])
            return underlying(*args, **kwargs)

        def count():
            with store._tx(False) as conn:
                return conn.execute("SELECT usage_count FROM memories WHERE id=?", (mem["id"],)).fetchone()[0]

        monkeypatch.setattr(store, "list_project_profiles", counted)
        initial = count()
        preview = store.get_context_pack(project=PROJECT, agent=True, record_usage=False)
        assert mem["id"] in {i["id"] for i in preview["memories"]}
        assert count() == initial
        assert calls == [True]
        assert "River delta" in preview["rendered_markdown"]
        store.get_context_pack(project=PROJECT, agent=True)
        assert count() == initial + 1
        store.get_project_state(PROJECT)
        assert count() == initial + 2
        store.update_raw_privacy(ev, "local_only")
        revoked = store.get_context_pack(project=PROJECT, agent=True)
        assert "River delta" not in str(revoked)
        assert count() == initial + 2
    finally:
        store.close()


@pytest.mark.parametrize("extra", [None, "voice", "Vault"])
def test_expired_project_citations_cannot_keep_focus_or_parent_visible(tmp_path, monkeypatch, extra):
    from contextlib import closing

    from context_hub import evidence_visibility

    with closing(HubStore(tmp_path)) as store:
        ref = _raw(store, "ev_last")
        if extra == "Vault":
            # Modern intake rejects this casing. A legacy index can still contain it.
            _raw(store, "ev_extra", tier="redacted")
            with store._tx(True) as conn:
                conn.execute("UPDATE raw_events SET source='Vault' WHERE id='ev_extra'")
        elif extra == "voice":
            store.ingest_event({
                "id": "ev_extra", "source": extra, "project": PROJECT, "t_start": now_ms(),
                "kind": "transcript_segment", "context": {"capture_mode": "scheduled"},
                "privacy": {"tier": "shareable"},
                "content": {"text": "Synthetic sample"},
                "provenance": {"connector": "fixture", "source_id": "extra"},
            })
        expiry = now_ms() + 60_000
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (expiry, ref))
            assert conn.execute("SELECT 1 FROM episodes WHERE project=?", (PROJECT,)).fetchone()
        evidence = {"project": PROJECT, "evidence_ids": [ref]}
        store.commit_curation_batch({
            "curator_agent": "owner",
            "decisions": [dict(evidence, topic="Paper", statement="Use linen")],
            "memories": [dict(evidence, title="Print", body="Print a sample")],
        }, sync_md=False)
        store.upsert_project_profile({"project": "open-lab", "parent_project": PROJECT, "summary": "Public"})
        store.upsert_user_profile({"dynamic_focus": [
            {"project": PROJECT, "text": SECRET}, {"project": "manual-lab", "text": "Manual"},
        ]})

        def focus():
            return [item["project"] for item in store.get_user_profile(agent=True)["dynamic_focus"]]

        def parent():
            return store.get_project_profile("open-lab", agent=True)["parent_project"]

        monkeypatch.setattr(evidence_visibility, "now_ms", lambda: expiry - 1)
        assert focus() == [PROJECT, "manual-lab"] and parent() == PROJECT
        monkeypatch.setattr(evidence_visibility, "now_ms", lambda: expiry)
        assert focus() == ["manual-lab"] and not parent()
        assert SECRET not in str(store.get_user_profile(agent=True))
        assert SECRET in str(store.get_user_profile())
        _raw(store, "ev_fresh")
        assert focus() == [PROJECT, "manual-lab"] and parent() == PROJECT
