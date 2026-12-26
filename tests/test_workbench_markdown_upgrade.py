"""An owner must choose the SQLite -> Markdown cutover. All fixtures are synthetic."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import context_eval.workbench_md_migration as migration
from context_eval.workbench import create_workbench_app
from context_hub.md_memory import MarkdownMemoryStore, migrate_sqlite_to_markdown_memory
from context_hub.models import CurationBatchIn, MemoryCurationIn, now_ms
from context_hub.store import HubStore

BASE = "/api/v2/md-memory"
PREVIEW = BASE + "/migration/preview"
CONFIRM = BASE + "/migration/confirm"
CANCEL = BASE + "/migration/cancel"
TABLES = ("memories", "decisions", "project_profiles", "user_profiles", "memory_evidence", "decision_evidence")


def _open(root: Path):
    app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _snapshot(root: Path):
    with closing(sqlite3.connect(f"{(root / 'hub.sqlite3').as_uri()}?mode=ro", uri=True)) as conn:
        return {name: conn.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in TABLES}


def _event(store, key, tier="shareable"):
    return store.ingest_event({
        "source": "notes.manual", "kind": "note", "actor": "self", "t_start": now_ms() - 10000,
        "content": {"title": f"Fixture {key}", "text": f"SYNTHETIC-EVIDENCE-{key}"},
        "privacy": {"tier": tier, "locked": True, "device_bound": True},
        "provenance": {"connector": "test", "source_id": f"fixture-{key}"},
    }, write_l0=False, sync_md=False)["event"]["id"]


def _legacy(root: Path, only_restricted=False):
    store = HubStore(root)
    now = now_ms()
    ids = [_event(store, i) for i in range(4)]
    private = _event(store, 10, "local_only")
    expiry = now + 86400_000 + 12345
    try:
        with store._tx(True) as db:
            def memory(key, body, source, *, project=None, edited=0, tier="shareable", expires=None, review=0):
                db.execute(
                    """INSERT INTO memories
                       (id,title,body,kind,project,scope,origin,privacy_tier,manual_edited,needs_review,
                        expires_at,revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (key, "合成笔记", body, "workflow", project, "project" if project else "global",
                     "curated", tier, edited, review, expires, 3, now, now),
                )
                db.execute("INSERT INTO memory_evidence VALUES(?,?)", (key, source))

            memory("mem_private", "SYNTHETIC-PRIVATE", private, tier="local_only")
            if only_restricted:
                return ids, expiry
            memory("mem_owner", "第一条人工修改", ids[0], project="alpha", edited=1, expires=expiry)
            memory("mem_second", "同名卡片的不同内容", ids[1], project="alpha")
            memory("mem_review", "待核实", ids[2], review=1)
            memory("mem_withheld", "SYNTHETIC-MIXED", ids[1])
            db.execute("INSERT INTO memory_evidence VALUES(?,?)", ("mem_withheld", private))
            memory("mem_expired", "SYNTHETIC-EXPIRED", ids[1], expires=now-1)
            for key, status in [("active", "active"), ("old", "superseded"), ("gone", "retracted")]:
                db.execute(
                    """INSERT INTO decisions
                    (id,project,topic,statement,status,authority,confidence,valid_at,invalid_at,superseded_by,
                     privacy_tier,curated_by,revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("dec_" + key, "alpha", "合成决策", "SYNTHETIC-" + key, status, "user_confirmed", 1.0,
                     now-5, expiry if key == "active" else now, "dec_active" if key == "old" else None,
                     "redacted", "owner", 2, now, now),
                )
                db.execute("INSERT INTO decision_evidence VALUES(?,?)", ("dec_" + key, ids[3]))
            db.execute(
                "INSERT INTO project_profiles(project,summary,updated_by,updated_at) VALUES('alpha','合成项目','owner',?)",
                (now,),
            )
            db.execute(
                """INSERT INTO user_profiles(profile_key,static_traits_json,updated_by,updated_at)
                   VALUES('self',?,'owner',?)""", (json.dumps(["偏好明确反馈"]), now),
            )
    finally:
        store.close()
    return ids, expiry


def _preview(client):
    response = client.post(PREVIEW)
    assert response.status_code == 200, response.text
    assert all(s not in response.text for s in ("SYNTHETIC", "合成", "mem_owner", "ev_", "plan_sha256"))
    return response.json()


def _confirm(preview, **overrides):
    return {"preview_id": preview["preview_id"], "confirm": True, **overrides}


def test_decline_then_restart_never_initializes_markdown_or_mutates_old_library(tmp_path):
    _legacy(tmp_path)
    before = _snapshot(tmp_path)
    with _open(tmp_path) as client:
        index = client.get(BASE + "/index").json()
        assert index["migration_available"] and not index["enabled"]
        for origin in ("https://example.invalid", "chrome-extension://" + "a" * 32):
            assert client.post(PREVIEW, headers={"Origin": origin}).status_code == 403
        preview = _preview(client)
        assert preview["counts"]["cards"] == 7 and preview["counts"]["left_in_place"] == 4
        for value in (False, "true", 1):
            assert client.post(CONFIRM, json=_confirm(preview, confirm=value)).status_code in (400, 422)
        assert client.post(CONFIRM, json=_confirm(preview, force=True)).status_code == 422
        assert client.post(CANCEL, json={"preview_id": preview["preview_id"]}).json()["ok"]
        assert client.post(CONFIRM, json=_confirm(preview)).status_code == 409
        pending = _preview(client)
    with _open(tmp_path) as client:
        assert client.post(CONFIRM, json=_confirm(pending)).status_code == 409
        assert not client.get(BASE + "/index").json()["enabled"]
        assert client.get("/api/memory/atlas").status_code == 200
    assert not (tmp_path / "memory").exists()
    assert before == _snapshot(tmp_path)


def test_cutover_keeps_identity_owner_scope_expiry_and_restarts_file_first(tmp_path):
    ids, expiry = _legacy(tmp_path)
    before = _snapshot(tmp_path)
    with _open(tmp_path) as client:
        preview = _preview(client)
        for origin in ("https://example.invalid", "chrome-extension://" + "a" * 32):
            result = client.post(CONFIRM, json=_confirm(preview), headers={"Origin": origin})
            assert result.status_code == 403
        result = client.post(CONFIRM, json=_confirm(preview))
        assert result.status_code == 200, result.text
        assert result.json()["enabled"] and result.json()["counts"] == preview["counts"]
        assert client.get(BASE + "/index").json()["enabled"]
        assert client.post(CONFIRM, json=_confirm(preview)).status_code == 409
        assert client.post(PREVIEW).status_code == 409

    root = tmp_path / "memory"
    ms = MarkdownMemoryStore(root)
    assert ms.lint(l0_db_path=tmp_path / "hub.sqlite3")["ok"]
    manual = ms.get_card("mem_owner")
    assert manual.author == "owner" and manual.body == "第一条人工修改"
    assert manual.expires_at_ms == expiry and manual.project == "alpha" and manual.evidence_ids == ids[:1]
    assert ms.get_card("mem_second").body == "同名卡片的不同内容"
    assert ms.get_card("mem_review").status == "needs_review"
    assert ms.get_card("dec_old").rel_path.startswith("archive/") and ms.get_card("dec_old").superseded_by == "dec_active"
    active = ms.get_card("dec_active")
    assert active.privacy_tier == "redacted" and active.author == "owner" and active.expires_at_ms == expiry
    manifest = ms.load_manifest()
    entry = manifest["entries"][manual.rel_path]
    assert entry["file_native"] and entry["manual_edited"] and entry["revision"] == 3
    content = "\n".join(p.read_text() for p in root.rglob("*") if p.is_file())
    for word in ("PRIVATE", "EXPIRED", "MIXED", "gone", "mem_private"):
        assert word not in content
    assert "待核实" not in ms.toc_path.read_text()
    assert not list(tmp_path.glob(".memory-upgrade-*"))
    # External Markdown edits remain authoritative after restart and a fresh curation.
    path = root / manual.rel_path
    path.write_text(path.read_text().replace("第一条人工修改", "迁移后编辑"))
    with _open(tmp_path) as client:
        assert client.get(BASE + "/index").json()["enabled"]
        assert client.post(PREVIEW).status_code == 409
    store = HubStore(tmp_path, initialize_memory=True)
    try:
        ref = _event(store, 50)
        result = store.commit_curation_batch(CurationBatchIn(
            curator_agent="test",
            memories=[MemoryCurationIn(
                title="新的整理", body="本次整理只写 Markdown", kind="workflow", evidence_ids=[ref],
            )],
        ), sync_md=False)
        cid = result["committed"]["memories"][0]
        assert ms.get_card(cid).body == "本次整理只写 Markdown"
        assert ms.get_card("mem_owner").body == "迁移后编辑"
        assert _snapshot(tmp_path) == before
    finally:
        store.close()


def test_unpublishable_only_requires_separate_empty_acknowledgement(tmp_path):
    _legacy(tmp_path, only_restricted=True)
    before = _snapshot(tmp_path)
    with _open(tmp_path) as client:
        preview = _preview(client)
        assert preview["counts"]["cards"] == 0
        assert client.post(CONFIRM, json=_confirm(preview)).status_code == 400
        assert not (tmp_path / "memory").exists()
        result = client.post(CONFIRM, json=_confirm(_preview(client), allow_empty=True))
        assert result.status_code == 200 and result.json()["enabled"]
        assert client.get(BASE + "/index").json()["counts"]["active"] == 0
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("when", ["preview", "staging"])
def test_source_changes_at_equal_counts_reject_stale_preview_and_retry(tmp_path, when, monkeypatch):
    _legacy(tmp_path)
    original = migration.migrate_sqlite_to_markdown_memory

    def owner_edit():
        with closing(sqlite3.connect(tmp_path / "hub.sqlite3")) as db:
            db.execute("UPDATE memories SET body='最新的手改内容' WHERE id='mem_owner'")
            db.commit()

    def edit_while_staging(*args, **kwargs):
        result = original(*args, **kwargs)
        if not result["dry_run"]:
            owner_edit()
        return result

    with _open(tmp_path) as client:
        preview = _preview(client)
        if when == "preview":
            owner_edit()
        else:
            monkeypatch.setattr(migration, "migrate_sqlite_to_markdown_memory", edit_while_staging)
        response = client.post(CONFIRM, json=_confirm(preview))
        assert response.status_code == 409 and response.json()["detail"]["code"] == "preview_changed"
        assert not (tmp_path / "memory").exists() and not list(tmp_path.glob(".memory-upgrade-*"))
        assert client.post(CONFIRM, json=_confirm(preview)).status_code == 409
        next_preview = _preview(client)
        assert next_preview["counts"] == preview["counts"]
        assert client.post(CONFIRM, json=_confirm(next_preview)).status_code == 200
    assert MarkdownMemoryStore(tmp_path / "memory").get_card("mem_owner").body == "最新的手改内容"


@pytest.mark.parametrize("issue", ["file", "symlink", "initialized", "late_edit", "write_error"])
def test_existing_or_late_files_and_storage_errors_never_overwrite_owner_content(tmp_path, monkeypatch, issue):
    _legacy(tmp_path)
    before = _snapshot(tmp_path)
    target = tmp_path / "memory"
    with _open(tmp_path) as client:
        preview = _preview(client)
        owner = target / "untracked.txt"
        if issue == "symlink":
            other = tmp_path / "outside"
            other.mkdir()
            target.symlink_to(other, target_is_directory=True)
        elif issue == "initialized":
            target.mkdir()
            owner = target / "MEMORY.md"
        elif issue == "file":
            owner = target
        else:
            original = Path.rename

            def race(path, destination):
                if destination == target:
                    if issue == "write_error":
                        raise OSError("SYNTHETIC-PATH-CONTAINING-PRIVATE-DATA")
                    target.mkdir()
                    owner.write_text("do not replace")
                return original(path, destination)
            monkeypatch.setattr(Path, "rename", race)
        if issue in {"file", "symlink", "initialized"}:
            owner.write_text("do not replace")
            assert client.post(PREVIEW).status_code == 409
        response = client.post(CONFIRM, json=_confirm(preview))
        assert response.status_code == 409
        assert "SYNTHETIC" not in response.text and str(tmp_path) not in response.text
        assert not list(tmp_path.glob(".memory-upgrade-*"))
        if issue == "write_error":
            assert not target.exists()
            monkeypatch.setattr(Path, "rename", original)
            assert client.post(CONFIRM, json=_confirm(_preview(client))).status_code == 200
        else:
            assert owner.read_text() == "do not replace"
            assert not (tmp_path / "backups").exists()
    assert _snapshot(tmp_path) == before


def test_reserved_legacy_writer_blocks_publication_and_requires_fresh_preview(tmp_path):
    _legacy(tmp_path)
    with _open(tmp_path) as client:
        preview = _preview(client)
        with closing(sqlite3.connect(tmp_path / "hub.sqlite3")) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE memories SET privacy_tier='local_only' WHERE id='mem_second'")
            blocked = client.post(CONFIRM, json=_confirm(preview))
            assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "busy"
            assert not (tmp_path / "memory").exists()
            writer.commit()
        preview = _preview(client)
        assert preview["counts"]["cards"] == 6
        assert client.post(CONFIRM, json=_confirm(preview)).status_code == 200
        assert not MarkdownMemoryStore(tmp_path / "memory").get_card("mem_second")


def test_cli_no_force_refuses_a_late_external_file(tmp_path, monkeypatch):
    _legacy(tmp_path)
    store = HubStore(tmp_path, read_only=True)
    original = MarkdownMemoryStore.lint
    target = tmp_path / "memory"
    owner = target / "external.txt"

    def create_after_verification(ms, **kwargs):
        report = original(ms, **kwargs)
        target.mkdir()
        owner.write_text("keep me")
        return report

    monkeypatch.setattr(MarkdownMemoryStore, "lint", create_after_verification)
    try:
        with pytest.raises(OSError):
            migrate_sqlite_to_markdown_memory(store)
    finally:
        store.close()
    assert owner.read_text() == "keep me" and not (tmp_path / "backups").exists()


def test_migration_keeps_shorter_source_deadline_and_hook_expires_inside_one_day(tmp_path, monkeypatch):
    import context_hub.md_memory as engine
    import context_hub.md_memory_bridge as bridge

    ids, _ = _legacy(tmp_path)
    now = now_ms()
    deadline = now + 120_000
    with closing(sqlite3.connect(tmp_path / "hub.sqlite3")) as db:
        db.execute("UPDATE raw_events SET valid_until=?,privacy_tier='redacted' WHERE id=?", (deadline, ids[0]))
        db.execute("UPDATE user_profiles SET static_traits_json='[]',dynamic_focus_json=?",
                   (json.dumps([{"text": "短时关注", "expires_at": deadline+1000}]),))
        db.commit()
    with _open(tmp_path) as client:
        result = client.post(CONFIRM, json=_confirm(_preview(client)))
        assert result.status_code == 200
    ms = MarkdownMemoryStore(tmp_path / "memory")
    memory = ms.get_card("mem_owner")
    assert memory.expires_at_ms == deadline and memory.privacy_tier == "redacted"
    assert ms.load_manifest()["entries"][memory.rel_path]["next_expiry_ms"] == deadline
    index = bridge.render_markdown_hook_context(tmp_path)
    assert "第一条人工修改" in index and "短时关注" in index
    cached = ms.toc_path.read_bytes()
    monkeypatch.setattr(engine, "now_ms", lambda: deadline+1)
    monkeypatch.setattr(bridge, "now_ms", lambda: deadline+1)
    after = bridge.render_markdown_hook_context(tmp_path)
    assert "第一条人工修改" not in after and "同名卡片的不同内容" in after and "短时关注" in after
    monkeypatch.setattr(engine, "now_ms", lambda: deadline+1001)
    monkeypatch.setattr(bridge, "now_ms", lambda: deadline+1001)
    assert "短时关注" not in bridge.render_markdown_hook_context(tmp_path)
    assert ms.toc_path.read_bytes() == cached


def test_failed_verification_does_not_expose_source_or_leave_an_active_folder(tmp_path, monkeypatch):
    _legacy(tmp_path)
    before = _snapshot(tmp_path)
    with _open(tmp_path) as client:
        preview = _preview(client)
        with monkeypatch.context() as context:
            context.setattr(MarkdownMemoryStore, "lint", lambda *a, **kw: {"ok": False, "errors": ["SYNTHETIC"]})
            result = client.post(CONFIRM, json=_confirm(preview))
            assert result.status_code == 409 and result.json()["detail"]["code"] == "verification_failed"
            assert "SYNTHETIC" not in result.text
        assert not (tmp_path / "memory").exists() and not list(tmp_path.glob(".memory-upgrade-*"))
        assert before == _snapshot(tmp_path)
        assert client.post(CONFIRM, json=_confirm(_preview(client))).status_code == 200


def test_owner_indentation_survives_and_old_deadlines_never_become_permanent(tmp_path):
    _legacy(tmp_path)
    deadline = now_ms() + 7200000
    block = "清单\n    A  B\n    C"
    with closing(sqlite3.connect(tmp_path / "hub.sqlite3")) as db:
        db.execute("UPDATE memories SET body=? WHERE id='mem_owner'", (block,))
        db.execute("UPDATE user_profiles SET dynamic_focus_json=?", (json.dumps([
            {"text": "有明确期限", "expires_at": str(deadline)},
            {"text": "来源期限无效", "expires_at": "not a date"},
        ]),))
        db.commit()
    with _open(tmp_path) as client:
        result = client.post(CONFIRM, json=_confirm(_preview(client)))
        assert result.status_code == 200
    ms = MarkdownMemoryStore(tmp_path / "memory")
    assert ms.get_card("mem_owner").body == block
    profile = ms.get_card("user_profile")
    assert f"<!-- until-ms={deadline} -->" in profile.body and "来源期限无效" not in profile.body
