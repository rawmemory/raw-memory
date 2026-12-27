"""A portable note must not silently lose its original evidence requirement."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.md_memory import (
    MarkdownConflictError,
    MarkdownMemoryStore,
    manifest_evidence_matches,
)
from context_hub.md_memory_bridge import load_active_markdown_cards

API = "/api/v2/md-memory"
TIMELINE = "/api/timeline/memory"
TITLE = "海雾仓库"
BODY = "用柳杉档案袋装样品。\n\n> “第二行保持原样”"


def _legacy_body(body):
    return "".join(line for line in body.splitlines(keepends=True)
                   if not line.startswith(("requires_evidence:", "evidence_digest:")))


def _client(root: Path):
    app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _create(client):
    saved = client.post(f"{TIMELINE}/create", json={
        "title": TITLE, "body": BODY, "scope": "global", "target_type": "fact",
        "privacy_tier": "shareable",
    })
    assert saved.status_code == 200 and len(saved.json()["evidence_ids"]) == 1
    return saved.json()


@pytest.mark.parametrize("initialized", [True, False])
def test_import_without_manifest_preserves_owner_access_without_certifying_cards(tmp_path, initialized):
    source, dest = tmp_path / "original", tmp_path / "copy"
    with _client(source) as app:
        item = _create(app)
        standalone = app.post(f"{API}/cards", json={"title": "独立笔记", "body": "桃花开在渡口。"}).json()["card"]
    if initialized:
        with _client(dest) as app:
            assert app.get(f"{API}/index").json()["enabled"]
    src = MarkdownMemoryStore(source / "memory")
    dst = MarkdownMemoryStore(dest / "memory")
    for path in src.root.rglob("*.md"):
        if not initialized and path.name == "MEMORY.md":
            continue
        target = dst.root / path.relative_to(src.root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    rel = item["md_rel_path"]
    original = (src.root / rel).read_bytes()
    assert item["evidence_ids"][0].encode() not in original
    assert b"requires_evidence: true" in original
    assert b"requires_evidence: false" in (dst.root / standalone["rel_path"]).read_bytes()
    for _ in range(2):
        with _client(dest) as app:
            detail = app.get(f"{API}/card", params={"path": rel}).json()
            card = detail["card"]
            assert card["body"] == BODY and card["binding_missing"] and card["evidence_withheld"]
            assert not card["agent_visible"] and not card["can_activate"] and not detail["evidence"]
            index = app.get(f"{API}/index").json()
            assert index["counts"]["active"] == 1
            visible = {c["title"]: c["agent_visible"] for c in index["groups"]["user"]}
            assert visible == {TITLE: False, "独立笔记": True}
            assert [c["title"] for c in index["groups"]["user"] if c["binding_missing"]] == [TITLE]
            assert app.put(f"{API}/card", json={
                "card_id": card["id"], "title": TITLE, "body": "清空历史", "expected_sha256": card["sha256"],
            }).status_code == 409
            assert app.post(f"{API}/card/archive", json={
                "card_id_or_path": rel, "expected_sha256": card["sha256"],
            }).status_code == 409
            assert app.post(f"{TIMELINE}/feedback", json={
                "artifact_type": item["artifact_type"], "target_id": item["id"],
                "expected_sha256": item["sha256"], "verdict": "accurate",
            }).status_code in {403, 404, 409}
            result = app.post(f"{API}/reindex").json()
            assert not result["lint"]["ok"] and TITLE not in result["memory_md"]
            assert "独立笔记" in result["memory_md"]
        assert rel not in dst.load_manifest()["entries"]
        assert (dst.root / rel).read_bytes() == original
        assert [c.id for c in load_active_markdown_cards(dest)] == [standalone["id"]]


@pytest.mark.parametrize("issue", ["missing", "missing_legacy", "other_card", "empty", "malformed_flag"])
def test_matching_receipt_recovery_does_not_rewrite_edited_text(tmp_path, issue):
    with _client(tmp_path) as app:
        item = _create(app)
        ms = MarkdownMemoryStore(tmp_path / "memory")
        rel = item["md_rel_path"]
        path = ms.root / rel
        body = path.read_text(encoding="utf-8") + "\n访客从东门进入。\n"
        if issue == "missing_legacy":
            body = _legacy_body(body)
        path.write_text(body, encoding="utf-8")
        if issue == "missing_legacy":
            old = ms.load_manifest()
            old["entries"][rel].pop("evidence_digest")
            ms.manifest_path.write_text(json.dumps(old), encoding="utf-8")
        assert ms.get_card(rel).available()
        saved = ms.manifest_path.read_bytes()
        manifest = ms.load_manifest()
        if issue.startswith("missing"):
            del manifest["entries"][rel]
        elif issue == "other_card":
            manifest["entries"][rel]["id"] = "different"
        elif issue == "empty":
            manifest["entries"][rel]["evidence_ids"] = []
        else:
            path.write_text(body.replace("requires_evidence: true", 'requires_evidence: "false"'), encoding="utf-8")
        ms.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        edited = path.read_bytes()
        for _ in range(2):
            assert TITLE not in ms.reindex_toc()
            assert not ms.search(TITLE) and not ms.list_cards()
            assert ms.get_card(rel).binding_missing
            assert app.get(f"{API}/card", params={"path": rel}).json()["evidence"] == []
            assert path.read_bytes() == edited
            with pytest.raises(MarkdownConflictError):
                ms.upsert_card(card_id=item["id"], title="Rewrite", body="Overwrite.", evidence_ids=[])
        ms.manifest_path.write_bytes(saved)
        if issue == "malformed_flag":
            path.write_text(body, encoding="utf-8")
        assert TITLE in ms.reindex_toc()
        assert path.read_text(encoding="utf-8") == body
        recovered = app.get(f"{API}/card", params={"path": rel}).json()
        assert recovered["card"]["agent_visible"] and not recovered["card"].get("binding_missing")
        assert recovered["evidence"][0]["id"] == item["evidence_ids"][0]
        assert "访客从东门进入" in load_active_markdown_cards(tmp_path)[0].body


def test_real_handwritten_notes_keep_working_and_checked_empty_snapshot_is_final(tmp_path):
    ms = MarkdownMemoryStore(tmp_path / "memory")
    ms.reindex_toc()
    plain = ms.root / "user/plain.md"
    yaml = ms.root / "user/study.md"
    # No managed envelope. An ordinary personal ID and date need no receipt.
    plain.write_text("# 红枫栈道\n\n> “经东门入园”\n", encoding="utf-8")
    yaml.write_text("---\nid: map-2\ntitle: 南桥天井\nkind: fact\nscope: global\nstatus: active\n"
                    "as_of: 2024-01-05\nupdated_at: 2024-01-06\nsummary: 采光\n---\n\n檐下可避雨。\n", encoding="utf-8")
    before = [p.read_bytes() for p in (plain, yaml)]
    for _ in range(2):
        assert len(ms.list_cards()) == 2
        assert "红枫栈道" in ms.reindex_toc()
        assert ms.search("南桥天井")
    assert [p.read_bytes() for p in (plain, yaml)] == before
    assert "红枫栈道" not in ms.render_memory_toc(cards=[])
    selected = ms.render_memory_toc(cards=[ms.get_card("map-2")])
    assert "南桥天井" in selected and "红枫栈道" not in selected


@pytest.mark.parametrize("legacy", [True, False])
def test_same_path_standalone_receipt_does_not_authorize_another_card(tmp_path, legacy):
    original = MarkdownMemoryStore(tmp_path / "source" / "memory")
    copied = original.upsert_card(title=TITLE, body=BODY, evidence_ids=["ev_source"])
    dest = MarkdownMemoryStore(tmp_path / "destination" / "memory")
    unrelated = dest.upsert_card(title=TITLE, body="Another owner note.")
    assert unrelated.rel_path == copied.rel_path and unrelated.id != copied.id
    entry = dest.load_manifest()["entries"][unrelated.rel_path]
    assert entry["evidence_ids"] == []
    raw = (original.root / copied.rel_path).read_bytes()
    if legacy:
        raw = _legacy_body(raw.decode("utf-8")).encode("utf-8")
    path = dest.root / unrelated.rel_path
    path.write_bytes(raw)
    for _ in range(2):
        assert TITLE not in dest.reindex_toc()
        assert not dest.list_cards()
        assert dest.get_card(copied.id).binding_missing
        assert dest.load_manifest()["entries"][copied.rel_path] == entry
        assert path.read_bytes() == raw


@pytest.mark.parametrize("replacement", ["different", "additional", "cleared"])
def test_same_card_id_with_an_older_nonempty_receipt_cannot_publish_false_evidence(tmp_path, replacement):
    with _client(tmp_path) as app:
        a = _create(app)["evidence_ids"][0]
        b = app.post(f"{TIMELINE}/create", json={
            "title": "其他依据", "body": "独立登记的蓝色拱门。", "scope": "global",
            "target_type": "fact", "privacy_tier": "shareable",
        }).json()["evidence_ids"][0]
        ms = MarkdownMemoryStore(tmp_path / "memory")
        old = ms.upsert_card(title="翠竹日程", body="旧方案。", evidence_ids=[a])
        first = ms.manifest_path.read_bytes()
        refs = {"different": [b], "additional": [a, b], "cleared": []}[replacement]
        new = ms.upsert_card(card_id=old.id, title=old.title, body="圆桌改为翠绿色。", evidence_ids=refs)
        second = ms.manifest_path.read_bytes()
        contents = (ms.root / new.rel_path).read_text(encoding="utf-8")
        assert all(k not in contents for k in (a, b, str(tmp_path), "独立登记", "柳杉"))
        assert new.rel_path == old.rel_path and ms.get_card(old.id).available()
        ms.manifest_path.write_bytes(first)
        for _ in range(2):
            detail = app.get(f"{API}/card", params={"id": old.id}).json()
            assert detail["card"]["binding_missing"] and not detail["card"]["agent_visible"]
            assert not detail["card"]["evidence_ids"] and not detail["evidence"]
            assert old.title not in ms.reindex_toc()
            assert old.id not in {c.id for c in load_active_markdown_cards(tmp_path)}
        ms.manifest_path.write_bytes(second)
        assert old.title in ms.reindex_toc()
        detail = app.get(f"{API}/card", params={"id": old.id}).json()
        assert detail["card"]["agent_visible"]
        assert {row["id"] for row in detail["evidence"]} == set(refs)
        assert (ms.root / new.rel_path).read_text(encoding="utf-8") == contents


def test_receipt_digest_is_order_independent_and_detects_partial_withdrawals(tmp_path):
    ms = MarkdownMemoryStore(tmp_path / "memory")
    card = ms.upsert_card(title=TITLE, body=BODY, evidence_ids=["ev_1", "ev_2"])
    manifest = ms.load_manifest()
    entry = manifest["entries"][card.rel_path]
    assert manifest_evidence_matches(entry)
    assert [len(part) for part in entry["evidence_digest"].split("-")] == [8] * 8
    assert not manifest_evidence_matches({"id": card.id, "evidence_ids": ["ev_1", "ev_2"]})
    assert not manifest_evidence_matches({**entry, "id": "other"})
    assert not manifest_evidence_matches({**entry, "evidence_ids": ["ev_1"]})
    assert not manifest_evidence_matches({**entry, "evidence_ids": ["ev_1", None]})
    entry["evidence_ids"] = ["ev_2", "ev_1", "ev_2"]
    assert manifest_evidence_matches(entry)
    ms.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert ms.get_card(card.id).available()
    ms.withdraw_evidence({"ev_2"})
    after = ms.get_card(card.id)
    assert after.status == "retracted" and after.evidence_ids == ["ev_1"]
    assert BODY not in after.body and not after.binding_missing
    assert manifest_evidence_matches(ms.load_manifest()["entries"][after.rel_path])
    assert not ms.search(TITLE)


def test_unbound_review_never_appears_actionable(tmp_path):
    with _client(tmp_path) as app:
        ms = MarkdownMemoryStore(tmp_path / "memory")
        card = ms.upsert_card(title=TITLE, body=BODY, evidence_ids=["ev_absent"], status="needs_review")
        manifest = ms.load_manifest()
        del manifest["entries"][card.rel_path]
        ms.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        assert "pending review" not in ms.reindex_toc()
        index = app.get(f"{API}/index").json()
        assert index["counts"]["pending_review"] == 0
        assert index["groups"]["user"][0]["binding_missing"]
        assert not app.get(f"{API}/card", params={"path": card.rel_path}).json()["card"]["can_activate"]


@pytest.mark.parametrize("damage", ["invalid_yaml", "unterminated_header"])
def test_damaged_managed_header_does_not_become_a_plain_note(tmp_path, damage):
    src = MarkdownMemoryStore(tmp_path / "source" / "memory")
    saved = src.upsert_card(title=TITLE, body=BODY, evidence_ids=["ev_source"])
    dst = MarkdownMemoryStore(tmp_path / "copy" / "memory")
    dst.reindex_toc()
    path = dst.root / saved.rel_path
    original = (src.root / saved.rel_path).read_text(encoding="utf-8")
    if damage == "invalid_yaml":
        broken = original.replace(TITLE, "海雾: 仓库", 1)
    else:
        broken = original.replace("\n---\n\n", "\n--\n\n", 1)
    path.write_text(broken, encoding="utf-8")
    for _ in range(2):
        assert not dst.list_cards()
        assert dst.get_card(saved.rel_path).binding_missing
        assert "柳杉" not in dst.reindex_toc()
        assert saved.rel_path not in dst.load_manifest()["entries"]
        assert path.read_text(encoding="utf-8") == broken

    # Handwritten prose and a fenced example are not a managed header.
    guide = dst.root / "user/notes.md"
    text = f"# 编辑说明\n\n例如下方 YAML。\n\n```yaml\n{broken}\n```\n"
    guide.write_text(text, encoding="utf-8")
    dst.reindex_toc()
    assert [c.title for c in dst.list_cards()] == ["编辑说明"]
    assert guide.read_text(encoding="utf-8") == text
