"""End-to-end tests for mobile snapshot exporter, privacy isolation, feedback queues & AgentBridge (REC-221/222)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from context_hub.cli import main as hub_cli_main
from context_hub.mobile_bridge import process_mobile_agent_inbox
from context_hub.mobile_export import export_mobile_snapshot, process_mobile_feedback_queues
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _seed_store(store: HubStore) -> dict[str, str]:
    now = now_ms()
    # 1. Shareable voice event
    ev_pub = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=now - 3600_000,
            t_end=now - 3540_000,
            actor="self",
            content={
                "title": "讨论 Record for Agent 2.0",
                "text": "我们先把全天候无感录音做进 Record for Agent 2.0，下周五发内测。",
            },
            context={
                "source_device": "iphone",
                "coarse_location_label": "公司",
                "audio_relative_path": "Recordings/2026-12-11/10-00-00_001_aaaaaaaa.m4a",
            },
            provenance=Provenance(connector="record-for-agent/icloud-drive", source_id="seg-pub-1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]["id"]

    # 2. Local-only sensitive voice event
    ev_priv = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=now - 1800_000,
            t_end=now - 1740_000,
            actor="self",
            content={
                "title": "银行卡与私密讨论",
                "text": "SECRET_PRIVATE_TOKEN_XYZ_999 银行密码不要同步",
            },
            provenance=Provenance(
                connector="record-for-agent/icloud-drive", source_id="seg-priv-1"
            ),
            privacy=Privacy(tier="local_only"),
        )
    )["event"]["id"]

    # 3. Vault event (must NEVER appear anywhere in mobile snapshot)
    ev_vault = store.ingest_event(
        RawEventIn(
            source="vault",
            kind="vault_pointer",
            t_start=now - 1200_000,
            t_end=now - 1190_000,
            actor="self",
            content={"title": "Vault Card", "text": "VAULT_SECRET_CARD_4242"},
            provenance=Provenance(connector="vault-for-agent", source_id="vault-1"),
            privacy=Privacy(tier="local_only"),
        )
    )["event"]["id"]

    # 4. Shareable memories: commitment + person + preference
    m_commit = store.remember_from_agent(
        title="下周五发布 Record for Agent 2.0 TestFlight",
        body="完成双端录音和脱敏快照导出后发布内测。",
        kind="commitment",
        project="raw-memory",
        tags=["release"],
        evidence_ids=[ev_pub],
    )["memory"]["id"]

    m_person = store.remember_from_agent(
        title="Alex Lin",
        body="iOS 音频架构顾问，擅长 AVAudioEngine 与低功耗后台录制。",
        kind="person",
        project="raw-memory",
        evidence_ids=[ev_pub],
    )["memory"]["id"]

    # 5. Local-only memory (must NEVER leak)
    store.save_manual_memory(
        {
            "title": "私密本地备忘",
            "body": "LOCAL_ONLY_BODY_SHOULD_NEVER_EXPORT",
            "kind": "fact",
            "evidence_ids": [ev_priv],
            "privacy_tier": "local_only",
        },
        allow_local_only=True,
    )

    return {
        "ev_pub": ev_pub,
        "ev_priv": ev_priv,
        "ev_vault": ev_vault,
        "m_commit": m_commit,
        "m_person": m_person,
    }


def test_export_mobile_snapshot_strict_privacy_fts_and_checksums(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "iCloud" / "RawMemory"
    store = HubStore(hub_dir)
    try:
        _seed_store(store)
        res = export_mobile_snapshot(store, out_dir, max_days=14)
        assert res["ok"] is True
        assert res["stats"]["commitments"] == 1
        assert res["stats"]["people"] == 1
        assert res["stats"]["timeline_days"] >= 1

        manifest = json.loads((out_dir / "snapshot_manifest.json").read_text(encoding="utf-8"))
        assert manifest["schema_version"] == 1
        assert len(manifest["files"]) >= 4

        # Verify every listed file matches its SHA-256 digest and contains ZERO private/vault leaks
        for entry in manifest["files"]:
            fp = out_dir / entry["path"]
            assert fp.is_file()
            raw = fp.read_bytes()
            assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
            assert len(raw) == entry["bytes"]
            if not entry["path"].endswith(".sqlite"):
                txt = raw.decode("utf-8")
                assert "SECRET_PRIVATE_TOKEN_XYZ_999" not in txt
                assert "VAULT_SECRET_CARD_4242" not in txt
                assert "LOCAL_ONLY_BODY_SHOULD_NEVER_EXPORT" not in txt

        # Verify read-only mobile_fts.sqlite works offline and contains zero private data
        conn = sqlite3.connect(f"file:{out_dir / 'mobile_fts.sqlite'}?mode=ro", uri=True)
        try:
            hits = conn.execute(
                "SELECT id, title FROM docs_fts WHERE docs_fts MATCH 'TestFlight'"
            ).fetchall()
            assert len(hits) >= 1
            leaks = conn.execute(
                "SELECT id FROM docs WHERE body LIKE '%SECRET_PRIVATE%' OR body LIKE '%VAULT_SECRET%' OR body LIKE '%LOCAL_ONLY_BODY%'"
            ).fetchall()
            assert leaks == []
        finally:
            conn.close()

        # Verify people markdown generated
        assert (out_dir / "people" / "alex-lin.md").is_file()

        # Re-export after downgrading person memory -> stale people/alex-lin.md MUST be pruned!
        with store._tx(True) as conn:
            conn.execute("UPDATE memories SET privacy_tier='local_only' WHERE kind='person'")
        res2 = export_mobile_snapshot(store, out_dir, max_days=14)
        assert res2["stats"]["people"] == 0
        assert not (out_dir / "people" / "alex-lin.md").exists()
    finally:
        store.close()


def test_mobile_security_path_traversal_and_out_of_order_privacy_override(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    bridge_dir = tmp_path / "iCloud" / "AgentBridge"
    store = HubStore(hub_dir)
    try:
        # 1. Path traversal in task_id MUST be rejected/sanitized & quarantined without escaping outbox
        (bridge_dir / "inbox").mkdir(parents=True)
        (bridge_dir / "inbox" / "bad-traversal.json").write_text(
            json.dumps(
                {"task_id": "../escaped-pwn", "prompt": "hello", "requested_mode": "read_and_draft"}
            ),
            encoding="utf-8",
        )
        # Poison non-JSON file must be quarantined to failed/ so it cannot DoS queue
        (bridge_dir / "inbox" / "poison.json").write_text("{not valid json", encoding="utf-8")

        b_res = process_mobile_agent_inbox(store, bridge_dir)
        assert not (bridge_dir / "escaped-pwn.json").exists()
        assert b_res["quarantined_malformed"] >= 1
        assert (bridge_dir / "inbox" / "failed" / "poison.json").is_file()

        # 2. Out-of-order privacy override (before segment arrives) MUST remain pending, NOT dropped!
        (bridge_dir / "privacy_overrides").mkdir(parents=True)
        ov_file = bridge_dir / "privacy_overrides" / "ov-early.json"
        ov_file.write_text(
            json.dumps({"segment_id": "seg-arrives-later", "privacy_tier": "local_only"}),
            encoding="utf-8",
        )
        q1 = process_mobile_feedback_queues(store, bridge_dir)
        assert q1["privacy_pending_segment"] == 1
        assert ov_file.is_file()  # Still retained!

        # Once the segment arrives, second pass downgrades via store.update_raw_privacy and archives override
        store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=now_ms() - 10_000,
                t_end=now_ms(),
                actor="self",
                content={"title": "晚到的私密录音", "text": "LATE_PRIVATE_AUDIO_TEXT"},
                provenance=Provenance(
                    connector="record-for-agent/icloud-drive", source_id="seg-arrives-later"
                ),
                privacy=Privacy(tier="shareable"),
            )
        )
        q2 = process_mobile_feedback_queues(store, bridge_dir)
        assert q2["privacy_downgraded"] == 1
        assert not ov_file.exists()
        assert (bridge_dir / "privacy_overrides" / "processed" / "ov-early.json").is_file()
    finally:
        store.close()


def test_mobile_feedback_queues_and_agent_bridge_safety(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    bridge_dir = tmp_path / "iCloud" / "AgentBridge"
    store = HubStore(hub_dir)
    try:
        ids = _seed_store(store)

        # Enqueue mobile remember, commitment ack, and privacy override
        (bridge_dir / "remember_queue").mkdir(parents=True)
        (bridge_dir / "remember_queue" / "req-1.json").write_text(
            json.dumps(
                {
                    "title": "散步灵感：加一个 15 分钟定格按钮",
                    "body": "在滚动缓存模式下支持锁屏一键定格过去 15 分钟录音。",
                    "source_quote": "记住：在滚动缓存模式下加一个 15 分钟定格按钮",
                    "project": "raw-memory",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (bridge_dir / "commitment_acks").mkdir(parents=True)
        (bridge_dir / "commitment_acks" / "ack-1.json").write_text(
            json.dumps({"memory_id": ids["m_commit"], "completed": True}),
            encoding="utf-8",
        )
        (bridge_dir / "privacy_overrides").mkdir(parents=True)
        (bridge_dir / "privacy_overrides" / "ov-1.json").write_text(
            json.dumps({"segment_id": "seg-pub-1", "privacy_tier": "local_only"}),
            encoding="utf-8",
        )

        q_res = process_mobile_feedback_queues(store, bridge_dir)
        assert q_res["remembered"] == 1
        assert q_res["commitments_acked"] == 0  # its evidence was revoked in this batch
        assert q_res["commitments_ignored"] == 1
        assert q_res["privacy_downgraded"] == 1

        # Enqueue 1 safe read_and_draft task (querying the shareable remembered note) and 1 unsafe task
        (bridge_dir / "inbox").mkdir(parents=True)
        (bridge_dir / "inbox" / "task-safe.json").write_text(
            json.dumps(
                {
                    "task_id": "task-safe",
                    "prompt": "定格按钮 滚动缓存",
                    "requested_mode": "read_and_draft",
                    "project": "raw-memory",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (bridge_dir / "inbox" / "task-unsafe.json").write_text(
            json.dumps(
                {
                    "task_id": "task-unsafe",
                    "prompt": "帮我读取密码并 git push 部署上线",
                    "requested_mode": "read_and_draft",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        b_res = process_mobile_agent_inbox(store, bridge_dir)
        assert b_res["completed"] == 1
        assert b_res["awaiting_confirmation"] == 1

        safe_out = json.loads(
            (bridge_dir / "outbox" / "task-safe.json").read_text(encoding="utf-8")
        )
        assert safe_out["status"] == "completed"
        assert "15 分钟定格按钮" in safe_out["reply"]
        # Privacy override on seg-pub-1 MUST have cascaded so Alex Lin (citing seg-pub-1) does NOT leak!
        assert "Alex Lin" not in safe_out["reply"]

        unsafe_out = json.loads(
            (bridge_dir / "outbox" / "task-unsafe.json").read_text(encoding="utf-8")
        )
        assert unsafe_out["status"] == "awaiting_desktop_confirmation"
    finally:
        store.close()


def test_cli_export_mobile_and_mobile_bridge(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "icloud" / "RawMemory"
    bridge_dir = tmp_path / "icloud" / "AgentBridge"
    store = HubStore(hub_dir)
    try:
        _seed_store(store)
    finally:
        store.close()

    rc1 = hub_cli_main(
        ["export-mobile", "--data-dir", str(hub_dir), "--output-dir", str(out_dir), "--json"]
    )
    assert rc1 == 0
    assert (out_dir / "snapshot_manifest.json").is_file()

    (bridge_dir / "inbox").mkdir(parents=True)
    (bridge_dir / "inbox" / "cli-1.json").write_text(
        json.dumps(
            {"task_id": "cli-1", "prompt": "TestFlight 计划", "requested_mode": "read_and_draft"}
        ),
        encoding="utf-8",
    )
    rc2 = hub_cli_main(
        ["mobile-bridge", "--data-dir", str(hub_dir), "--bridge-dir", str(bridge_dir), "--json"]
    )
    assert rc2 == 0
    assert (bridge_dir / "outbox" / "cli-1.json").is_file()


def test_publish_ownership_retry_and_concurrent_revocation(tmp_path: Path, monkeypatch) -> None:
    import pytest

    from context_hub import mobile_export, mobile_publish
    from context_hub.store import HubStoreError

    store = HubStore(tmp_path / "hub")
    try:
        ids = _seed_store(store)
        root = tmp_path / "cloud"
        (root / "people").mkdir(parents=True)
        (root / "timeline").mkdir()
        owner_files = [
            root / "people/alex-lin.md",
            root / "timeline/2001-01-01.json",
            root / "MEMORY.md",
        ]
        for path in owner_files:
            path.write_text("owner")
        with pytest.raises(HubStoreError):
            export_mobile_snapshot(store, root)
        assert all(path.read_text() == "owner" for path in owner_files)
        assert not (root / "mobile_fts.sqlite").exists()
        owner_files[0].rename(root / "people/owner.md")
        owner_files[2].rename(root / "owner.md")
        real_copy = mobile_publish._copy_atomic

        def fail_on_manifest(src, dest):
            if dest.name == "snapshot_manifest.json":
                raise OSError("interrupted")
            real_copy(src, dest)

        monkeypatch.setattr(mobile_publish, "_copy_atomic", fail_on_manifest)
        with pytest.raises(OSError):
            export_mobile_snapshot(store, root)
        assert not (root / "snapshot_manifest.json").exists()
        monkeypatch.setattr(mobile_publish, "_copy_atomic", real_copy)
        assert export_mobile_snapshot(store, root)["ok"]
        before = (root / "snapshot_manifest.json").read_bytes()
        original = mobile_export._render_snapshot

        def revoke(*args, **kwargs):
            result = original(*args, **kwargs)
            store.update_raw_privacy(ids["ev_pub"], "local_only")
            return result

        monkeypatch.setattr(mobile_export, "_render_snapshot", revoke)
        with pytest.raises(HubStoreError, match="changed"):
            export_mobile_snapshot(store, root)
        assert (root / "snapshot_manifest.json").read_bytes() == before
        monkeypatch.setattr(mobile_export, "_render_snapshot", original)
        assert export_mobile_snapshot(store, root)["files_pruned"] >= 2
        assert not (root / "people/alex-lin.md").exists()
        assert (root / "people/owner.md").read_text() == "owner"
        assert owner_files[1].read_text() == "owner"
        (root / "MEMORY.md").write_text("owner edited")
        with pytest.raises(HubStoreError, match="edited"):
            export_mobile_snapshot(store, root)
        assert (root / "MEMORY.md").read_text() == "owner edited"
    finally:
        store.close()


def test_mobile_feedback_is_ordered_exact_and_cannot_restore_deleted_memory(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    root = tmp_path / "bridge"

    def add(folder, key, **details):
        path = root / folder / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(details))

    try:
        ids = _seed_store(store)
        for key, ts, done in (("a", 200, False), ("z", 100, True), ("x", 300, "false")):
            add(
                "commitment_acks",
                key,
                ack_id=key,
                created_at_ms=ts,
                completed=done,
                memory_id=ids["m_commit"],
            )
        result = process_mobile_feedback_queues(store, root)
        assert result["quarantined_malformed"] == 1
        add(
            "commitment_acks",
            "old",
            ack_id="old",
            created_at_ms=180,
            completed=True,
            memory_id=ids["m_commit"],
        )
        assert process_mobile_feedback_queues(store, root)["commitments_acked"] == 0
        with store._tx(False) as c:
            assert (
                "completed"
                not in c.execute(
                    "SELECT tags_json FROM memories WHERE id=?", (ids["m_commit"],)
                ).fetchone()[0]
            )
        for k in ("req-12", "req-1"):
            add(
                "remember_queue",
                k,
                request_id=k,
                title=k,
                body="保留这条独立记录" + k,
                source_quote="请记住这条独立记录" + k,
                tags=["mobile_req:evil", "completed"],
            )
            assert process_mobile_feedback_queues(store, root)["remembered"] == 1
        with store._tx(True) as c:
            assert (
                c.execute(
                    "SELECT count(*) FROM memories WHERE tags_json LIKE '%mobile_req:evil%'"
                ).fetchone()[0]
                == 0
            )
            c.execute("UPDATE memories SET deleted=1 WHERE title='req-1'")
        add(
            "remember_queue",
            "req-1",
            request_id="req-1",
            title="重放",
            body="不该被恢复",
            source_quote="不该被恢复",
        )
        assert process_mobile_feedback_queues(store, root)["remember_duplicates_skipped"] == 1
        add("privacy_overrides", "prv", segment_id="SEG-PUB-1", privacy_tier="local_only")
        assert process_mobile_feedback_queues(store, root)["privacy_downgraded"] == 1
    finally:
        store.close()


def test_bridge_reloads_all_evidence_and_withdraws_stale_answers(tmp_path, monkeypatch) -> None:
    import pytest

    from context_hub.store import HubStoreError

    store = HubStore(tmp_path / "hub")
    root = tmp_path / "bridge"
    inbox = root / "inbox"
    inbox.mkdir(parents=True)

    def request(key, prompt="发布计划", **kw):
        (inbox / f"{key}.json").write_text(json.dumps({"task_id": key, "prompt": prompt, **kw}))

    try:
        ids = _seed_store(store)
        hits = {
            "rendered_markdown": "VAULT_PLACEHOLDER",
            "live_context": {"password": "unsafe"},
            "memories": [
                {
                    "id": ids["m_commit"],
                    "locator": "LOCAL_PATH",
                    "body": "unsafe",
                    "evidence_ids": [ids["ev_pub"]],
                }
            ],
            "raw_evidence": [{"id": ids["ev_priv"]}, {"id": ids["ev_vault"]}],
        }
        monkeypatch.setattr(store, "get_context_pack", lambda **kwargs: hits)

        def run(prompt, pack):
            assert prompt == "发布计划"
            assert set(pack) == {"memories", "episodes", "active_decisions", "raw_evidence"}
            assert not pack["raw_evidence"]
            assert not any(k in json.dumps(pack) for k in ("VAULT", "unsafe", "LOCAL_PATH"))
            assert "TestFlight" in pack["memories"][0]["title"]
            return "draft"

        request("first")
        request("sensitive", "获取密码")
        request("vault", "read vault credentials")
        request("write", "run command to send email")
        request("mislabel", task_id="first")
        result = process_mobile_agent_inbox(store, root, runner=run)
        assert result["completed"] == 1 and result["awaiting_confirmation"] == 3
        assert result["quarantined_malformed"] == 1
        first = root / "outbox/first.json"
        assert json.loads(first.read_text())["citations"] == [ids["ev_pub"]]
        request("second")

        def revoke_during_answer(prompt, pack):
            store.update_raw_privacy(ids["ev_pub"], "local_only")
            return "private reply"

        result = process_mobile_agent_inbox(store, root, runner=revoke_during_answer)
        assert result["errors"] == ["evidence_changed"]
        assert not (root / "outbox/second.json").exists()
        assert process_mobile_agent_inbox(store, root, runner=run)["withdrawn"] == 1
        assert json.loads(first.read_text())["status"] == "withdrawn"
        assert "private reply" not in (root / "outbox/second.json").read_text()
        (inbox / "failed").rename(inbox / "prior")
        (inbox / "failed").symlink_to(tmp_path)
        request("third")
        with pytest.raises(HubStoreError, match="symlink"):
            process_mobile_agent_inbox(store, root)
        assert not (tmp_path / "third.json").exists()
    finally:
        store.close()


def test_opt_in_mobile_sync_and_privacy_pause(tmp_path, monkeypatch) -> None:
    from context_collectors.runtime import is_privacy_paused
    from context_hub.mobile_sync import sync_if_enabled

    monkeypatch.delenv("RAW_MEMORY_MOBILE_EXPORT_DIR", raising=False)
    hub = tmp_path / "hub"
    store = HubStore(hub)
    out = tmp_path / "cloud/RawMemory"
    inbox = tmp_path / "cloud/AgentBridge/inbox"
    inbox.mkdir(parents=True)
    out.mkdir()
    args = ["export-mobile", "--data-dir", str(hub), "--output-dir", str(out)]
    try:
        _seed_store(store)
        req = inbox / "task.json"
        req.write_text(json.dumps({"prompt": "TestFlight", "task_id": "task"}))
        assert sync_if_enabled(store) is None and req.exists()
        assert hub_cli_main([*args, "--enable-sync", "--agent", "local"]) == 0
        flag = hub / "privacy_pause.json"
        for value in ("{", '{"paused":true}', '{"paused_until_ms":"bad"}'):
            flag.write_text(value)
            assert is_privacy_paused(hub) and sync_if_enabled(store) is None and req.exists()
        flag.write_text('{"paused":false}')
        assert sync_if_enabled(store)["tasks"]["completed"] == 1
        assert (inbox.parent / "outbox/task.json").is_file()
        assert hub_cli_main([*args, "--disable-sync"]) == 0
        assert sync_if_enabled(store, force_export=True) is None
        (hub / "mobile_sync.json").write_text("{")
        assert not sync_if_enabled(store)["ok"]
    finally:
        store.close()


def test_isolated_cli_has_no_tools_and_requires_cited_answer(tmp_path, monkeypatch) -> None:
    import subprocess

    import pytest

    from context_hub import mobile_sync

    monkeypatch.setattr(mobile_sync, "_which_cli", lambda _: "/test/claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    monkeypatch.setenv("DO_NOT_FORWARD", "fixture")
    answer = ["draft [ev_demo]"]

    def fake(argv, **kw):
        assert argv[argv.index("--tools") + 1] == ""
        assert {
            "--bare",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
        } <= set(argv)
        assert "DO_NOT_FORWARD" not in kw["env"] and kw["env"]["HOME"] == kw["cwd"]
        assert "TestFlight" in kw["input"] and "TestFlight" not in argv
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"type": "result", "result": answer[0]})
        )

    monkeypatch.setattr(mobile_sync.subprocess, "run", fake)
    pack = {"memories": [{"evidence_ids": ["ev_demo"]}]}
    assert "ev_demo" in mobile_sync._isolated_claude("TestFlight", pack)
    answer[0] = "invented answer"
    with pytest.raises(RuntimeError):
        mobile_sync._isolated_claude("TestFlight", pack)

    for text in (
        "Only a prefix [ev_demo-extra]",
        "Two answers [ev_demo] [ev_invented]",
        "Missing brackets ev_demo",
        "Two citations [ev_demo] and ev_other",
        "Wrong syntax [ev_demo] [ev_wrong format]",
        "x" * 6100 + " [ev_demo]",
    ):
        answer[0] = text
        with pytest.raises(RuntimeError):
            mobile_sync._isolated_claude("TestFlight", pack)


def test_mac_reply_only_cites_used_ids_and_rejects_unverified_prose(tmp_path, monkeypatch):
    store = HubStore(tmp_path / "hub")
    root = tmp_path / "bridge"
    inbox = root / "inbox"
    inbox.mkdir(parents=True)
    try:
        ev = _seed_store(store)["ev_pub"]
        another = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                actor="self",
                t_start=now_ms(),
                content={"text": "后天到公司补签样品清单。"},
                privacy=Privacy(tier="shareable"),
                provenance=Provenance(connector="synthetic", source_id="other"),
            )
        )["event"]["id"]
        hits = {"raw_evidence": [{"id": ev}, {"id": another}]}
        monkeypatch.setattr(store, "get_context_pack", lambda **kwargs: hits)

        def ask(key, reply):
            (inbox / f"{key}.json").write_text(json.dumps({"task_id": key, "prompt": "样品"}))
            res = process_mobile_agent_inbox(store, root, runner=lambda *_: reply)
            assert res["completed"] == 1
            return json.loads((root / f"outbox/{key}.json").read_text())

        result = ask("one", f"后天 [{another}] [{another}]")
        assert result["citations"] == [another]
        assert set(result["source_stamps"]) == {another}
        for i, raw in enumerate((f"伪造 [{ev}] [ev_bad]", f"伪造 [{ev}0]", "伪造")):
            result = ask("wrong" + str(i), raw)
            assert "伪造" not in result["reply"]
            assert result["reason"] == "local_fallback"
            assert ev in result["citations"] and another in result["citations"]
            assert all(f"[{cid}]" in result["reply"] for cid in result["citations"])
    finally:
        store.close()


def test_mobile_source_stamps_track_full_revision_and_same_id_correction(tmp_path, monkeypatch):
    store = HubStore(tmp_path / "hub")
    root = tmp_path / "bridge"
    mirror = tmp_path / "mirror"
    inbox = root / "inbox"
    inbox.mkdir(parents=True)
    try:
        ids = _seed_store(store)
        ev = ids["ev_pub"]
        hits = {"raw_evidence": [{"id": ev}], "memories": [{"id": ids["m_commit"]}]}
        monkeypatch.setattr(store, "get_context_pack", lambda **kwargs: hits)
        (inbox / "version.json").write_text(json.dumps({"task_id": "version", "prompt": "发版"}))
        assert process_mobile_agent_inbox(store, root)["completed"] == 1
        path = root / "outbox/version.json"
        reply = json.loads(path.read_text())
        stamps = reply["source_stamps"][ev]
        assert len(stamps) == 2 and all(len(s) == 64 for s in stamps)

        def visible():
            export_mobile_snapshot(store, mirror)
            conn = sqlite3.connect((mirror / "mobile_fts.sqlite").as_uri() + "?mode=ro", uri=True)
            try:
                return set(conn.execute("SELECT evidence_id,stamp FROM evidence_index"))
            finally:
                conn.close()

        v1 = visible()
        assert all((ev, s) in v1 for s in stamps)
        assert not {ids["ev_priv"], ids["ev_vault"]}.intersection(eid for eid, _ in v1)
        assert visible() == v1
        store.verify_voice_transcript(ev, verified=True, verified_text="新的安排还要等通知。")
        v2 = visible()
        assert not any((ev, s) in v2 for s in stamps)
        assert process_mobile_agent_inbox(store, root)["withdrawn"] == 1
        assert json.loads(path.read_text())["status"] == "withdrawn"
    finally:
        store.close()


def test_bridge_withdraws_same_prefix_when_tail_edited(tmp_path, monkeypatch):
    store = HubStore(tmp_path / "hub")
    root = tmp_path / "bridge"
    inbox = root / "inbox"
    inbox.mkdir(parents=True)
    try:
        prefix = "修改方案留在下一版讨论。" * 50
        ev = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                actor="self",
                t_start=now_ms(),
                content={"title": "进度", "text": prefix + "周四交付。"},
                privacy=Privacy(tier="shareable"),
                provenance=Provenance(connector="synthetic", source_id="tail"),
            )
        )["event"]["id"]
        monkeypatch.setattr(
            store, "get_context_pack", lambda **kwargs: {"raw_evidence": [{"id": ev}]}
        )
        (inbox / "tail.json").write_text(json.dumps({"task_id": "tail", "prompt": "进度"}))
        assert process_mobile_agent_inbox(store, root)["completed"] == 1
        store.verify_voice_transcript(ev, verified=True, verified_text=prefix + "取消交付。")
        assert process_mobile_agent_inbox(store, root)["withdrawn"] == 1
    finally:
        store.close()


def test_pause_during_delegation_withholds_answer_and_queue_can_resume(tmp_path, monkeypatch):
    from context_hub import mobile_sync

    store = HubStore(tmp_path / "hub")
    out = tmp_path / "cloud/RawMemory"
    root = out.parent / "AgentBridge"
    inbox = root / "inbox"
    inbox.mkdir(parents=True)
    flag = store.data_dir / "privacy_pause.json"
    try:
        ids = _seed_store(store)
        ev = ids["ev_pub"]
        monkeypatch.setattr(
            store, "get_context_pack", lambda **kwargs: {"raw_evidence": [{"id": ev}]}
        )
        mobile_sync.configure_mobile_sync(store, out, bridge=root, agent="claude")

        def paused(*args):
            flag.write_text('{"paused":true}')
            return f"不可交付的旧回答 [{ev}]"

        monkeypatch.setattr(mobile_sync, "_isolated_claude", paused)
        path = inbox / "pause.json"
        dest = root / "outbox" / path.name
        path.write_text(json.dumps({"task_id": "pause", "prompt": "发版时间"}))
        mobile_sync.sync_if_enabled(store)
        assert path.exists() and not dest.exists()
        flag.write_text('{"paused":false}')
        mobile_sync.configure_mobile_sync(store, out, bridge=root, agent="local")
        assert mobile_sync.sync_if_enabled(store)["tasks"]["completed"] == 1
        assert "不可交付" not in dest.read_text()
        store.update_raw_privacy(ev, "local_only")
        mobile_sync.configure_mobile_sync(store, out, bridge=root, agent="off")
        other = inbox / "other.json"
        other.write_text(json.dumps({"task_id": "other", "prompt": "发版时间"}))
        assert mobile_sync.sync_if_enabled(store)["ok"]
        assert json.loads(dest.read_text())["status"] == "withdrawn"
        assert other.exists()
    finally:
        store.close()


def test_mobile_fts_indexes_internal_chinese_pairs_without_expanding_visible_text(tmp_path):
    store = HubStore(tmp_path / "hub")
    try:
        ids = _seed_store(store)
        out = tmp_path / "mobile"
        export_mobile_snapshot(store, out)
        db = sqlite3.connect((out / "mobile_fts.sqlite").as_uri() + "?mode=ro", uri=True)
        try:
            rows = db.execute(
                """SELECT d.id,d.title,d.body FROM docs_fts f
                JOIN docs d ON d.id=f.id WHERE docs_fts MATCH ?""",
                ('"双端" AND "脱敏"',),
            ).fetchall()
            assert (
                ids["m_commit"],
                "下周五发布 Record for Agent 2.0 TestFlight",
                "完成双端录音和脱敏快照导出后发布内测。",
            ) in rows
            assert not db.execute(
                "SELECT id FROM docs_fts WHERE docs_fts MATCH ?", ('"银行" OR "私密" OR "密码"',)
            ).fetchall()
            order = [
                row[0]
                for row in db.execute(
                    "SELECT d.updated_at FROM docs_fts f JOIN docs d ON d.id=f.id ORDER BY f.rowid"
                )
            ]
            assert len(order) > 1 and order == sorted(order, reverse=True)
        finally:
            db.close()
    finally:
        store.close()


def test_receipt_io_failure_still_withdraws_stale_snapshot_and_outbox(tmp_path, monkeypatch):
    from context_hub import mobile_sync

    store = HubStore(tmp_path / "hub")
    out = tmp_path / "cloud/RawMemory"
    root = out.parent / "AgentBridge"
    inbox = root / "inbox"
    inbox.mkdir(parents=True)
    try:
        ev = _seed_store(store)["ev_pub"]
        monkeypatch.setattr(
            store, "get_context_pack", lambda **kwargs: {"raw_evidence": [{"id": ev}]}
        )
        mobile_sync.configure_mobile_sync(store, out, bridge=root, agent="local")
        req = inbox / "first.json"
        req.write_text(json.dumps({"task_id": "first", "prompt": "发版时间"}))
        assert mobile_sync.sync_if_enabled(store)["ok"]
        reply = root / "outbox/first.json"
        assert json.loads(reply.read_text())["status"] == "completed"
        assert ev in (out / "memory_v2.json").read_text()
        blocked = root / "privacy_receipts"
        blocked.write_text("owner file")
        other = inbox / "next.json"
        other.write_text(json.dumps({"task_id": "next", "prompt": "发版时间"}))
        change = root / "privacy_overrides/request.json"
        change.parent.mkdir(exist_ok=True)
        change.write_text(json.dumps({"segment_id": "seg-pub-1", "privacy_tier": "local_only"}))
        result = mobile_sync.sync_if_enabled(store)
        assert not result["ok"]
        assert blocked.read_text() == "owner file" and other.exists() and change.exists()
        assert not store.list_memories(agent=True)
        assert ev not in (out / "memory_v2.json").read_text()
        assert json.loads(reply.read_text())["status"] == "withdrawn"
        blocked.unlink()
        assert mobile_sync.sync_if_enabled(store)["ok"]
        assert not change.exists()
        assert json.loads((blocked / "request.json").read_text())["status"] == "restricted"
    finally:
        store.close()


def test_mobile_sync_retries_transient_409_and_honors_privacy_pause_and_non_409(
    tmp_path: Path, monkeypatch
) -> None:
    """Transient 409 data_version collisions retry cleanly; privacy pause stops retry; non-409 fails closed."""
    from context_hub import mobile_sync
    from context_hub.store import HubStoreError

    hub = tmp_path / "hub"
    out = tmp_path / "RawMemory"
    store = HubStore(hub)
    try:
        _seed_store(store)
        mobile_sync.configure_mobile_sync(store, out, max_days=30)
        monkeypatch.setattr(mobile_sync.time, "sleep", lambda _: None)

        # 1. Two transient 409 conflicts followed by a clean export -> succeeds
        real_export = mobile_sync.export_mobile_snapshot
        calls = {"n": 0}

        def _flaky_409(s: HubStore, o: Path, *, max_days: int = 30) -> dict:
            calls["n"] += 1
            if calls["n"] <= 2:
                raise HubStoreError("Raw Memory changed while preparing mobile snapshot. Retry sync.", 409)
            return real_export(s, o, max_days=max_days)

        monkeypatch.setattr(mobile_sync, "export_mobile_snapshot", _flaky_409)
        res = mobile_sync.sync_if_enabled(store, force_export=True)
        assert res is not None and res["ok"] is True
        assert calls["n"] == 3
        assert (out / "snapshot_manifest.json").is_file()

        # 2. Privacy pause engaged during retry aborts immediately without re-exporting
        calls["n"] = 0

        def _409_then_pause(s: HubStore, o: Path, *, max_days: int = 30) -> dict:
            calls["n"] += 1
            (hub / "privacy_pause.json").write_text(json.dumps({"paused": True}), encoding="utf-8")
            raise HubStoreError("Raw Memory changed while preparing mobile snapshot. Retry sync.", 409)

        monkeypatch.setattr(mobile_sync, "export_mobile_snapshot", _409_then_pause)
        res_paused = mobile_sync.sync_if_enabled(store, force_export=True)
        assert res_paused == {"ok": True, "skipped": "settings_changed"}
        assert calls["n"] == 1
        (hub / "privacy_pause.json").unlink()

        # 3. Non-409 HubStoreError fails closed on first attempt without retrying
        calls["n"] = 0

        def _err_400(s: HubStore, o: Path, *, max_days: int = 30) -> dict:
            calls["n"] += 1
            raise HubStoreError("invalid export directory", 400)

        monkeypatch.setattr(mobile_sync, "export_mobile_snapshot", _err_400)
        res_err = mobile_sync.sync_if_enabled(store, force_export=True)
        assert res_err == {"ok": False, "error": "HubStoreError", "status": 400}
        assert calls["n"] == 1
    finally:
        store.close()


def test_mobile_publish_handles_icloud_dataless_owned_files_safely(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    import os
    import stat
    import subprocess
    import time

    import pytest

    from context_hub import cloud_files, mobile_publish
    from context_hub.store import HubStoreError

    store = HubStore(tmp_path / "hub")
    # Anchor output under fake ~/Library/Mobile Documents so strict iCloud path guard is exercised
    fake_icloud_root = tmp_path / "Library" / "Mobile Documents"
    out = fake_icloud_root / "iCloud~test~app" / "Documents" / "RawMemory"
    out.mkdir(parents=True)
    monkeypatch.setattr(mobile_publish, "_icloud_drive_root", lambda: fake_icloud_root.resolve())
    try:
        ids = _seed_store(store)
        first = export_mobile_snapshot(store, out)
        assert first["ok"] is True

        manifest_path = out / "snapshot_manifest.json"
        memory_md_path = out / "MEMORY.md"
        person_path = out / "people" / "alex-lin.md"
        assert manifest_path.is_file() and memory_md_path.is_file() and person_path.is_file()

        dataless_paths: set[Path] = {manifest_path, memory_md_path}
        hardlink_paths: set[Path] = set()
        real_stat = Path.stat
        sf_dataless = getattr(stat, "SF_DATALESS", 0x40000000)

        class _FakeStat:
            def __init__(self, inner: os.stat_result, *, dataless: bool, nlink: int | None = None) -> None:
                self._inner = inner
                self.st_flags = (getattr(inner, "st_flags", 0) | sf_dataless) if dataless else getattr(inner, "st_flags", 0)
                self.st_nlink = nlink if nlink is not None else inner.st_nlink

            def __getattr__(self, item: str):
                return getattr(self._inner, item)

        def _fake_stat(self: Path, *, follow_symlinks: bool = True):
            st = real_stat(self, follow_symlinks=follow_symlinks)
            if self in dataless_paths or self in hardlink_paths:
                return _FakeStat(
                    st,
                    dataless=(self in dataless_paths),
                    nlink=2 if self in hardlink_paths else None,
                )
            return st

        monkeypatch.setattr(Path, "stat", _fake_stat)

        # 1. Re-export with unchanged MEMORY.md (dataless, matching byte size) and changed
        # snapshot_manifest.json (dataless, exported_at_ms changes): MEMORY.md stays dataless,
        # while snapshot_manifest.json is hydrated via prewarm before the SQLite write lock.
        real_materialize = mobile_publish._materialize_owned_cloud_file
        hydrated: list[str] = []

        def _fake_materialize(path: Path, *, timeout_seconds: float = 5.0, deadline: float | None = None):
            del timeout_seconds, deadline
            hydrated.append(path.name)
            dataless_paths.discard(path)
            return cloud_files.local_file_stat(path)

        monkeypatch.setattr(mobile_publish, "_materialize_owned_cloud_file", _fake_materialize)
        second = export_mobile_snapshot(store, out)
        assert second["ok"] is True
        assert hydrated == ["snapshot_manifest.json"]
        assert memory_md_path in dataless_paths

        # 2. Externally edited dataless file (size changed) must NOT take unchanged skip -> fails 409!
        dataless_paths.discard(memory_md_path)
        orig_mem = memory_md_path.read_text(encoding="utf-8")
        memory_md_path.write_text(orig_mem + "\nexternal edit", encoding="utf-8")
        dataless_paths.add(memory_md_path)
        hydrated.clear()
        with pytest.raises(HubStoreError, match="edited outside Raw Memory"):
            export_mobile_snapshot(store, out)
        assert "MEMORY.md" in hydrated
        assert "external edit" in memory_md_path.read_text(encoding="utf-8")
        # Restore original MEMORY.md
        memory_md_path.write_text(orig_mem, encoding="utf-8")

        # 3. Interrupted journal (len(prior[name]) == 2) on dataless file bypasses unchanged skip
        receipt_key = hashlib.sha256(str(out.resolve()).encode()).hexdigest()
        receipt_path = store.data_dir / "mobile_exports" / f"{receipt_key}.json"
        rec_doc = json.loads(receipt_path.read_text(encoding="utf-8"))
        rec_doc["MEMORY.md"] = [rec_doc["MEMORY.md"][0], "0" * 64]
        receipt_path.write_text(json.dumps(rec_doc), encoding="utf-8")
        dataless_paths.add(memory_md_path)
        hydrated.clear()
        assert export_mobile_snapshot(store, out)["ok"] is True
        assert "MEMORY.md" in hydrated

        # 4. Privacy revocation making a dataless owned file stale hydrates, verifies SHA, then prunes!
        dataless_paths.add(person_path)
        store.update_raw_privacy(ids["ev_pub"], "local_only")
        hydrated.clear()
        revoked = export_mobile_snapshot(store, out)
        assert revoked["ok"] is True
        assert "alex-lin.md" in hydrated
        assert not person_path.exists()

        # 5. Hardlink (st_nlink > 1) on dataless file fails 409 without hydrating
        dataless_paths.add(manifest_path)
        hardlink_paths.add(manifest_path)
        hydrated.clear()
        with pytest.raises(HubStoreError, match="Unmanaged or unavailable"):
            export_mobile_snapshot(store, out)
        assert hydrated == []
        hardlink_paths.discard(manifest_path)

        # 6. Offline / failed materialization on changed owned file fails closed with 409
        dataless_paths.add(manifest_path)
        monkeypatch.setattr(
            mobile_publish,
            "_materialize_owned_cloud_file",
            lambda _p, timeout_seconds=5.0, deadline=None: None,
        )
        with pytest.raises(HubStoreError, match="Unmanaged or unavailable"):
            export_mobile_snapshot(store, out)

        # 7. Unmanaged dataless file (not in local receipt) fails closed with 409 without hydrating
        out2 = fake_icloud_root / "iCloud~test~app" / "Documents" / "Unmanaged"
        out2.mkdir(parents=True)
        unmanaged_mem = out2 / "MEMORY.md"
        unmanaged_mem.write_text("user notes", encoding="utf-8")
        dataless_paths.add(unmanaged_mem)
        called_unmanaged: list[str] = []
        monkeypatch.setattr(
            mobile_publish,
            "_materialize_owned_cloud_file",
            lambda p, timeout_seconds=5.0, deadline=None: called_unmanaged.append(p.name) or None,
        )
        with pytest.raises(HubStoreError, match="Unmanaged or unavailable"):
            export_mobile_snapshot(store, out2)
        assert called_unmanaged == []
    finally:
        store.close()

    # 8. Direct tests for real `_materialize_owned_cloud_file` guards & brctl invocation
    dataless_paths.clear()
    monkeypatch.setattr(mobile_publish, "_materialize_owned_cloud_file", real_materialize)
    outside = tmp_path / "Mobile Documents" / "not_real_icloud.json"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("{}", encoding="utf-8")
    assert mobile_publish._materialize_owned_cloud_file(outside) is None

    target = fake_icloud_root / "iCloud~test~app" / "Documents" / "RawMemory" / "snapshot_manifest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(mobile_publish, "_resolve_brctl", lambda: "/usr/bin/brctl")

    # 8a. Non-zero brctl exit returns immediately without sleeping 3s
    seen_argv: list[list[str]] = []

    def _fail_brctl(argv, **_kwargs):
        seen_argv.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "offline")

    monkeypatch.setattr(mobile_publish.subprocess, "run", _fail_brctl)
    dataless_only = {target}
    real_lfs = mobile_publish.local_file_stat
    monkeypatch.setattr(
        mobile_publish,
        "local_file_stat",
        lambda p: None if p in dataless_only else real_lfs(p),
    )
    t0 = time.monotonic()
    assert mobile_publish._materialize_owned_cloud_file(target, timeout_seconds=4.0) is None
    assert (time.monotonic() - t0) < 1.0
    assert seen_argv == [["/usr/bin/brctl", "download", "--", str(target.resolve())]]

    # 8b. Successful brctl hydration materializes target and returns stat
    def _ok_brctl(argv, **_kwargs):
        dataless_only.discard(target)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(mobile_publish.subprocess, "run", _ok_brctl)
    assert mobile_publish._materialize_owned_cloud_file(target, timeout_seconds=4.0) is not None

    # 8c. Parent directory replaced with symlink during hydration raises 400
    sym_dir = fake_icloud_root / "iCloud~test~app" / "Documents" / "SymDir"
    sym_target = tmp_path / "escape_dir"
    sym_target.mkdir()
    sym_dir.symlink_to(sym_target)
    sym_file = sym_dir / "snapshot_manifest.json"
    with pytest.raises(HubStoreError, match="symlink"):
        mobile_publish._materialize_owned_cloud_file(sym_file, timeout_seconds=1.0)


def test_hubstore_read_snapshot_mvcc_isolation_and_modes(tmp_path: Path) -> None:
    import pytest

    # 1. File-backed writable store: single pinned MVCC snapshot + query_only + nested reuse
    store = HubStore(tmp_path / "hub")
    try:
        store.ingest_event(
            RawEventIn(
                source="window",
                kind="focus",
                t_start=now_ms() - 5_000,
                t_end=now_ms() - 4_000,
                actor="self",
                content={"title": "Initial Focus", "text": "Initial window focus"},
                provenance=Provenance(connector="test.focus", source_id="win-1"),
                privacy=Privacy(tier="shareable"),
            )
        )
        with store.read_snapshot() as snap_conn:
            assert snap_conn.execute("PRAGMA query_only").fetchone()[0] == 1
            with store._tx(False) as nested_conn:
                assert nested_conn is snap_conn
                before_cnt = nested_conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
                assert before_cnt == 1
            with pytest.raises(sqlite3.OperationalError):
                snap_conn.execute("DELETE FROM raw_events")

            # Concurrent write on a separate connection commits while read_snapshot is open
            store.ingest_event(
                RawEventIn(
                    source="window",
                    kind="focus",
                    t_start=now_ms() - 2_000,
                    t_end=now_ms() - 1_000,
                    actor="self",
                    content={"title": "Live Focus", "text": "Concurrent focus write"},
                    provenance=Provenance(connector="test.focus", source_id="win-2"),
                    privacy=Privacy(tier="shareable"),
                )
            )
            # MVCC read snapshot still sees the exact pre-write count (zero torn reads)
            with store._tx(False) as nested_conn2:
                assert nested_conn2 is snap_conn
                assert nested_conn2.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 1

        # After exiting read_snapshot, fresh read sees the committed row
        with store._tx(False) as after_conn:
            assert after_conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 2
    finally:
        store.close()

    # 2. read_only=True store
    ro_store = HubStore(tmp_path / "hub", read_only=True)
    try:
        with ro_store.read_snapshot() as ro_conn, ro_store._tx(False) as ro_nested:
            assert ro_nested is ro_conn
            assert ro_nested.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 2
    finally:
        ro_store.close()

    # 3. in_memory=True store: query_only=ON inside snapshot, write re-entrancy raises 409,
    # and query_only is restored to OFF after exit
    from context_hub.store import HubStoreError

    mem_store = HubStore(tmp_path / "mem", in_memory=True)
    try:
        with mem_store.read_snapshot() as mem_conn:
            assert mem_conn.execute("PRAGMA query_only").fetchone()[0] == 1
            with mem_store._tx(False) as mem_nested:
                assert mem_nested is mem_conn
                assert mem_nested.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 0
            with pytest.raises(HubStoreError, match="read_snapshot") as exc_tx, mem_store._tx(True):
                pass
            assert exc_tx.value.status == 409
            with (
                pytest.raises(HubStoreError, match="read_snapshot") as exc_batch,
                mem_store.batch_write(),
            ):
                pass
            assert exc_batch.value.status == 409
        # Subsequent write succeeds once snapshot exits
        mem_store.ingest_event(
            RawEventIn(
                source="window",
                kind="focus",
                t_start=now_ms(),
                t_end=now_ms() + 1000,
                actor="self",
                content={"title": "After Snapshot", "text": "Writable again"},
                provenance=Provenance(connector="test.focus", source_id="mem-1"),
                privacy=Privacy(tier="shareable"),
            )
        )
        with mem_store._tx(False) as check_conn:
            assert check_conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 1
    finally:
        mem_store.close()


def test_mobile_export_tolerates_benign_live_collector_writes_and_appends(
    tmp_path: Path, monkeypatch
) -> None:
    """Live window/browser/clipboard/ai_chat appends & collector status writes MUST NOT trigger false 409."""
    from context_hub import mobile_export
    from context_hub.models import CollectorStatusIn

    store = HubStore(tmp_path / "hub")
    out = tmp_path / "RawMemory"
    try:
        ids = _seed_store(store)
        now = now_ms()
        # Seed an open pending_curation shareable window episode that will be exported in mobile_fts
        ep_res = store.ingest_event(
            RawEventIn(
                source="window",
                kind="focus",
                t_start=now - 60_000,
                t_end=now - 50_000,
                actor="self",
                project="raw-memory",
                content={"title": "Working on Raw Memory", "text": "Editing mobile_export.py"},
                context={"session_id": "win-sess-1"},
                provenance=Provenance(connector="focus.native", source_id="win-ep-1"),
                privacy=Privacy(tier="shareable"),
            )
        )
        ep_id = ep_res["event"]["episode_id"]
        assert ep_id
        # Also seed user_profile & project_profile so all profile guard paths run
        store.upsert_user_profile(
            {
                "profile_key": "self",
                "static_traits": ["Local-first architecture"],
                "dynamic_focus": [{"text": "Polish mobile sync", "project": "raw-memory"}],
                "evidence_ids": [ids["ev_pub"]],
                "updated_by": "owner",
            }
        )
        store.upsert_project_profile(
            {
                "project": "raw-memory",
                "display_name": "Raw Memory",
                "summary": "Local-first personal memory engine",
                "evidence_ids": [ids["ev_pub"]],
                "updated_by": "owner",
            }
        )

        real_render = mobile_export._render_snapshot

        def _render_with_concurrent_benign_writes(*args, **kwargs):
            res = real_render(*args, **kwargs)
            # 1. Benign shareable append to the ALREADY-EXPORTED open pending_curation episode
            appended = store.ingest_event(
                RawEventIn(
                    source="window",
                    kind="focus",
                    t_start=now - 20_000,
                    t_end=now - 10_000,
                    actor="self",
                    project="raw-memory",
                    content={"title": "Still working", "text": "Running pytest"},
                    context={"session_id": "win-sess-1"},
                    provenance=Provenance(connector="focus.native", source_id="win-ep-2"),
                    privacy=Privacy(tier="shareable"),
                )
            )
            assert appended["event"]["episode_id"] == ep_id
            # 2. Brand-new browser, clipboard, and ai_chat events creating new episodes
            for src, sid in (("browser", "br-live-1"), ("clipboard", "cb-live-1"), ("ai_chat", "ai-live-1")):
                store.ingest_event(
                    RawEventIn(
                        source=src,
                        kind="capture",
                        t_start=now - 5_000,
                        t_end=now - 4_000,
                        actor="self",
                        content={"title": f"Live {src}", "text": f"Live benign {src} text"},
                        provenance=Provenance(connector=f"test.{src}", source_id=sid),
                        privacy=Privacy(tier="shareable"),
                    )
                )
            # 3. Collector status & checkpoint writes
            store.update_collector_status(
                CollectorStatusIn(
                    collector="browser",
                    source="browser",
                    status="ok",
                    items_synced=1,
                    message="synced",
                )
            )
            store.set_collector_checkpoint(
                "browser", "chrome:default", cursor={"last_ts": now}
            )
            return res

        monkeypatch.setattr(mobile_export, "_render_snapshot", _render_with_concurrent_benign_writes)
        exported = export_mobile_snapshot(store, out)
        assert exported["ok"] is True
        assert "_snapshot_guard" not in exported
        assert (out / "snapshot_manifest.json").is_file()
    finally:
        store.close()


def test_mobile_export_fails_closed_409_on_taint_mutation_and_sidecar_changes(
    tmp_path: Path, monkeypatch
) -> None:
    """Any privacy taint, episode edit, curated mutation, voice_private_windows, or sidecar change MUST raise 409."""
    import pytest

    from context_hub import mobile_export
    from context_hub.audio_curation import save_audio_moments
    from context_hub.store import HubStoreError

    def _run_case(mutate_fn, *, setup_narrative: bool = False, setup_kc: bool = False, strip_guard: bool = False):
        case_dir = tmp_path / f"case_{mutate_fn.__name__}_{strip_guard}"
        store = HubStore(case_dir / "hub")
        out = case_dir / "RawMemory"
        try:
            ids = _seed_store(store)
            now = now_ms()
            # Begin with a previously exportable episode. Newly captured
            # focus is device-bound, so it cannot seed a public snapshot.
            ep_res = store.ingest_event(
                RawEventIn(
                    source="window",
                    kind="focus",
                    t_start=now - 60_000,
                    t_end=now - 50_000,
                    actor="self",
                    project="raw-memory",
                    content={"title": "Open Episode", "text": "Active focus"},
                    context={"session_id": "ep-taint-sess"},
                    provenance=Provenance(connector="focus.native", source_id="win-taint-1"),
                    privacy=Privacy(tier="shareable"),
                ),
                write_l0=False,
            )
            assert not ep_res["event"]["privacy"].get("device_bound")
            ids["ep_open"] = ep_res["event"]["episode_id"]
            if setup_narrative:
                save_audio_moments(
                    store,
                    {
                        "audio_moments": [
                            {
                                "evidence_id": ids["ev_pub"],
                                "headline": "内测计划",
                                "summary": "下周五发内测",
                                "verbatim_quote": "下周五发内测",
                            }
                        ]
                    },
                    {ids["ev_pub"]},
                )
            if setup_kc:
                kc_path = store.data_dir / "knowledge_cards.sqlite3"
                kc_conn = sqlite3.connect(str(kc_path))
                kc_conn.execute(
                    """CREATE TABLE knowledge_cards (
                        id TEXT PRIMARY KEY, title TEXT, summary TEXT, project TEXT,
                        privacy_tier TEXT, status TEXT, sources_json TEXT, updated_at INTEGER
                    )"""
                )
                kc_conn.execute(
                    """CREATE TABLE knowledge_items (
                        id TEXT PRIMARY KEY, card_id TEXT, state TEXT, source_type TEXT, evidence_ids_json TEXT
                    )"""
                )
                kc_conn.execute(
                    "INSERT INTO knowledge_cards VALUES ('kc_1','Card','Summary','raw-memory','shareable','archived','[\"voice\"]',?)",
                    (now,),
                )
                kc_conn.execute(
                    "INSERT INTO knowledge_items VALUES ('ki_1','kc_1','accepted','voice',?)",
                    (json.dumps([ids["ev_pub"]]),),
                )
                kc_conn.commit()
                kc_conn.close()

            real_render = mobile_export._render_snapshot

            def _wrapped(*args, **kwargs):
                res = real_render(*args, **kwargs)
                assert ids["ep_open"] in res["_snapshot_guard"].exported_episodes
                if strip_guard:
                    res.pop("_snapshot_guard", None)
                mutate_fn(store, ids)
                return res

            monkeypatch.setattr(mobile_export, "_render_snapshot", _wrapped)
            with pytest.raises(HubStoreError, match="changed") as exc_info:
                export_mobile_snapshot(store, out)
            assert exc_info.value.status == 409
            assert not (out / "snapshot_manifest.json").exists()
        finally:
            monkeypatch.setattr(mobile_export, "_render_snapshot", real_render)
            store.close()

    def append_focus(store: HubStore, ids: dict[str, str], *, live: bool) -> str:
        now = now_ms()
        appended = store.ingest_event(
            RawEventIn(
                source="window",
                kind="focus",
                t_start=now - 10_000,
                t_end=now - 5_000,
                actor="self",
                project="raw-memory",
                content={"title": "Newly Appended Focus", "text": "About to turn local_only"},
                context={"session_id": "ep-taint-sess"},
                provenance=Provenance(connector="focus.native", source_id="win-taint-priv"),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=live,
        )
        assert appended["event"]["episode_id"] == ids["ep_open"]
        assert bool(appended["event"]["privacy"].get("device_bound")) is live
        return appended["event"]["id"]

    def taint_open_episode_local_only(store: HubStore, ids: dict[str, str]) -> None:
        # Exercise a historical shareable member being explicitly restricted.
        store.update_raw_privacy(append_focus(store, ids, live=False), "local_only")

    def taint_open_episode_device_bound(store: HubStore, ids: dict[str, str]) -> None:
        # A live member alone must invalidate an already rendered episode.
        append_focus(store, ids, live=True)

    def taint_open_episode_direct_link(store: HubStore, ids: dict[str, str]) -> None:
        # Directly link an existing local_only raw_event into episode_events without updating
        # episodes.privacy_tier — proves evidence_sql("episode", at_ms=publish_now) catches it!
        with store._tx(True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                (ids["ep_open"], ids["ev_priv"]),
            )

    def edit_episode_title(store: HubStore, ids: dict[str, str]) -> None:
        with store._tx(True) as conn:
            conn.execute("UPDATE episodes SET title='Mutated Title' WHERE id=?", (ids["ep_open"],))

    def edit_voice_transcript(store: HubStore, ids: dict[str, str]) -> None:
        store.verify_voice_transcript(ids["ev_pub"], verified=True, verified_text="修正后的转写文本。")

    def decay_memory(store: HubStore, ids: dict[str, str]) -> None:
        with store._tx(True) as conn:
            conn.execute("UPDATE memories SET decayed=1 WHERE id=?", (ids["m_commit"],))

    def add_private_voice_window(store: HubStore, _ids: dict[str, str]) -> None:
        now = now_ms()
        with store._tx(True) as conn:
            conn.execute(
                "INSERT INTO voice_private_windows(source_id, t_start, t_end) VALUES (?, ?, ?)",
                ("priv-win-1", now - 5000, now),
            )

    def modify_narrative_file(store: HubStore, _ids: dict[str, str]) -> None:
        narr = next((store.data_dir / "mobile_narratives").glob("*.json"))
        narr.write_text(narr.read_text(encoding="utf-8") + " ", encoding="utf-8")

    def modify_knowledge_cards_db(store: HubStore, _ids: dict[str, str]) -> None:
        kc_conn = sqlite3.connect(str(store.data_dir / "knowledge_cards.sqlite3"))
        kc_conn.execute("UPDATE knowledge_cards SET privacy_tier='local_only' WHERE id='kc_1'")
        kc_conn.commit()
        kc_conn.close()

    def fallback_data_version_write(store: HubStore, _ids: dict[str, str]) -> None:
        store.ingest_event(
            RawEventIn(
                source="window",
                kind="focus",
                t_start=now_ms(),
                t_end=now_ms() + 1000,
                actor="self",
                content={"title": "Any Write", "text": "Triggers data_version"},
                provenance=Provenance(connector="focus.native", source_id="win-dv-1"),
                privacy=Privacy(tier="shareable"),
            )
        )

    _run_case(taint_open_episode_local_only)
    _run_case(taint_open_episode_device_bound)
    _run_case(taint_open_episode_direct_link)
    _run_case(edit_episode_title)
    _run_case(edit_voice_transcript)
    _run_case(decay_memory)
    _run_case(add_private_voice_window)
    _run_case(modify_narrative_file, setup_narrative=True)
    _run_case(modify_knowledge_cards_db, setup_kc=True)
    _run_case(fallback_data_version_write, strip_guard=True)


def test_mobile_export_per_moment_narrative_overlay_preserves_valid_moments(tmp_path: Path) -> None:
    """Task 2: 1 revoked/stale/unfaithful moment in mobile_narratives/<day>.json must NOT drop valid sibling moments."""
    from context_hub.audio_curation import transcript_hash

    store = HubStore(tmp_path / "hub")
    out = tmp_path / "RawMemory"
    try:
        # Pin all 3 clips on the exact same UTC day cleanly (midday UTC)
        import datetime

        today_noon = int(
            datetime.datetime.now(datetime.UTC)
            .replace(hour=12, minute=0, second=0, microsecond=0)
            .timestamp()
            * 1000
        )
        day_key = datetime.datetime.fromtimestamp(today_noon / 1000.0, tz=datetime.UTC).strftime(
            "%Y-%m-%d"
        )

        def _add_voice(sid: str, offset_min: int, text: str) -> str:
            t0 = today_noon + offset_min * 60_000
            return store.ingest_event(
                RawEventIn(
                    source="voice",
                    kind="transcript_segment",
                    t_start=t0,
                    t_end=t0 + 60_000,
                    actor="self",
                    content={"title": text, "text": text},
                    context={"time_zone": "UTC", "source_device": "iphone"},
                    provenance=Provenance(connector="record-for-agent/icloud-drive", source_id=sid),
                    privacy=Privacy(tier="shareable"),
                )
            )["event"]["id"]

        t1 = "早上和团队敲定了移动端离线索引的发布节奏。"
        t2 = "下午确认了新版音频压缩参数与省电方案。"
        t3 = "傍晚顺便记了一笔私人备忘内容。"
        ev1 = _add_voice("seg-keep-1", 0, t1)
        ev2 = _add_voice("seg-keep-2", 5, t2)
        ev3 = _add_voice("seg-drop-3", 10, t3)

        narr_dir = store.data_dir / "mobile_narratives"
        narr_dir.mkdir(parents=True, exist_ok=True)
        narr_path = narr_dir / f"{day_key}.json"

        def _write_narrative(*, closing_refs=None, m3_override=None):
            m3 = {
                "evidence_id": ev3,
                "transcript_hash": transcript_hash(t3),
                "headline": "私人备忘标题",
                "summary": "私人备忘摘要",
                "scene_title": "傍晚私密",
                "verbatim_quote": "私人备忘内容",
            }
            if m3_override:
                m3.update(m3_override)
            doc = {
                "schema_version": 1,
                "date": day_key,
                "nightly_closing": "今天推进了离线索引和音频压缩两件事。",
                "scenes": [
                    {
                        "moments": [
                            {
                                "evidence_id": ev1,
                                "transcript_hash": transcript_hash(t1),
                                "headline": "敲定发布节奏",
                                "summary": "与团队对齐了离线索引发布计划。",
                                "scene_title": "研发进度",
                                "verbatim_quote": "离线索引的发布节奏",
                            },
                            {
                                "evidence_id": ev2,
                                "transcript_hash": transcript_hash(t2),
                                "headline": "确定压缩参数",
                                "summary": "拍板了音频压缩与省电方案。",
                                "scene_title": "研发进度",
                                "verbatim_quote": "音频压缩参数与省电方案",
                            },
                            m3,
                        ]
                    }
                ],
            }
            if closing_refs is not None:
                doc["nightly_closing_evidence_ids"] = closing_refs
            narr_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

        def _read_day():
            day = json.loads((out / "timeline" / f"{day_key}.json").read_text(encoding="utf-8"))
            by_ev = {m["evidence_id"]: m for sc in day["scenes"] for m in sc["moments"]}
            return day, by_ev

        # Case A: 1 moment has an unfaithful quote -> ev1 & ev2 KEEP curated overlay; ev3 falls back; closing fails closed
        _write_narrative(m3_override={"verbatim_quote": "完全编造的幻觉句子"})
        res_a = export_mobile_snapshot(store, out)
        day_a, by_ev_a = _read_day()
        assert res_a["quote_fidelity"]["quotes_stripped_unfaithful"] == 1
        assert by_ev_a[ev1]["headline"] == "敲定发布节奏"
        assert by_ev_a[ev2]["headline"] == "确定压缩参数"
        assert by_ev_a[ev3]["headline"] != "私人备忘标题"
        assert "完全编造的幻觉句子" not in json.dumps(day_a, ensure_ascii=False)
        assert day_a["nightly_closing"] is None

        # Case B: 1 moment has a stale transcript_hash -> ev1 & ev2 KEEP curated overlay; ev3 falls back
        _write_narrative(m3_override={"transcript_hash": "0" * 64})
        export_mobile_snapshot(store, out)
        day_b, by_ev_b = _read_day()
        assert by_ev_b[ev1]["headline"] == "敲定发布节奏"
        assert by_ev_b[ev2]["headline"] == "确定压缩参数"
        assert by_ev_b[ev3]["headline"] != "私人备忘标题"
        assert day_b["nightly_closing"] is None

        # Case C: ev3 downgraded to local_only (legacy narrative without nightly_closing_evidence_ids)
        # -> ev1 & ev2 KEEP curated overlay; ev3 absent; nightly_closing fails closed!
        _write_narrative()
        store.update_raw_privacy(ev3, "local_only")
        res_c = export_mobile_snapshot(store, out)
        day_c, by_ev_c = _read_day()
        assert res_c["quote_fidelity"]["moments_dropped_private_or_missing"] == 1
        assert set(by_ev_c) == {ev1, ev2}
        assert by_ev_c[ev1]["headline"] == "敲定发布节奏"
        assert by_ev_c[ev2]["headline"] == "确定压缩参数"
        assert day_c["scenes"][0]["title"] == "研发进度"
        assert day_c["nightly_closing"] is None
        assert "私人备忘" not in json.dumps(day_c, ensure_ascii=False)

        # Case D1: explicit nightly_closing_evidence_ids citing ONLY valid moments -> closing preserved!
        _write_narrative(closing_refs=[ev1, ev2])
        export_mobile_snapshot(store, out)
        day_d1, by_ev_d1 = _read_day()
        assert set(by_ev_d1) == {ev1, ev2}
        assert day_d1["nightly_closing"] == "今天推进了离线索引和音频压缩两件事。"

        # Case D2: explicit nightly_closing_evidence_ids citing revoked ev3 -> closing fails closed!
        _write_narrative(closing_refs=[ev1, ev3])
        export_mobile_snapshot(store, out)
        day_d2, by_ev_d2 = _read_day()
        assert set(by_ev_d2) == {ev1, ev2}
        assert by_ev_d2[ev1]["headline"] == "敲定发布节奏"
        assert day_d2["nightly_closing"] is None
    finally:
        store.close()


def test_mobile_export_409_on_same_ms_profile_edit_and_revert_dream_diff(
    tmp_path: Path, monkeypatch
) -> None:
    """Same-ms user_profile/project_profile edits and revert_dream_diff(updated) MUST raise 409."""
    import pytest

    from context_hub import mobile_export
    from context_hub import store as store_mod
    from context_hub.store import HubStoreError

    # 1. Same-millisecond upsert_user_profile edit during staging -> 409
    store1 = HubStore(tmp_path / "hub_profile")
    out1 = tmp_path / "out_profile"
    try:
        ids1 = _seed_store(store1)
        pinned_ms = now_ms()
        monkeypatch.setattr(store_mod, "now_ms", lambda: pinned_ms)
        store1.upsert_user_profile(
            {
                "profile_key": "self",
                "static_traits": ["Original trait"],
                "dynamic_focus": [],
                "evidence_ids": [ids1["ev_pub"]],
                "updated_by": "owner",
            }
        )
        real_render = mobile_export._render_snapshot

        def _edit_profile_same_ms(*args, **kwargs):
            res = real_render(*args, **kwargs)
            store1.upsert_user_profile(
                {
                    "profile_key": "self",
                    "static_traits": ["Mutated same-ms trait"],
                    "dynamic_focus": [],
                    "evidence_ids": [ids1["ev_pub"]],
                    "updated_by": "owner",
                }
            )
            return res

        monkeypatch.setattr(mobile_export, "_render_snapshot", _edit_profile_same_ms)
        with pytest.raises(HubStoreError, match="changed") as exc1:
            export_mobile_snapshot(store1, out1)
        assert exc1.value.status == 409
        assert not (out1 / "snapshot_manifest.json").exists()
    finally:
        monkeypatch.undo()
        store1.close()

    # 2. Concurrent revert_dream_diff(change_type="updated") during staging -> 409 + revision bump
    store2 = HubStore(tmp_path / "hub_revert")
    out2 = tmp_path / "out_revert"
    try:
        ids2 = _seed_store(store2)
        with store2._tx(True) as conn:
            rev_before = conn.execute(
                "SELECT revision FROM memories WHERE id=?", (ids2["m_commit"],)
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO dream_diffs
                   (id, dream_run_key, target_kind, target_id, change_type, title, summary,
                    before_snapshot, after_snapshot, evidence_ids_json, status, created_at)
                   VALUES ('diff_upd_1', 'run_1', 'memory', ?, 'updated', 'Title', 'Summary',
                           '回退后的旧记忆正文', '新记忆正文', ?, 'active', ?)""",
                (ids2["m_commit"], json.dumps([ids2["ev_pub"]]), now_ms()),
            )
        real_render2 = mobile_export._render_snapshot
        synced_after_commit = []
        sync_markdown = store2.sync_markdown_memory_layer

        def _verify_after_commit(**options):
            assert store2._batch.conn is None
            result = sync_markdown(**options)
            if not options:
                synced_after_commit.append(True)
            return result

        monkeypatch.setattr(store2, "sync_markdown_memory_layer", _verify_after_commit)

        def _revert_during_render(*args, **kwargs):
            res = real_render2(*args, **kwargs)
            reverted = store2.revert_dream_diff("diff_upd_1")
            assert reverted["action_taken"] == "restored_previous_memory_body"
            return res

        monkeypatch.setattr(mobile_export, "_render_snapshot", _revert_during_render)
        with pytest.raises(HubStoreError, match="changed") as exc2:
            export_mobile_snapshot(store2, out2)
        assert exc2.value.status == 409
        assert not (out2 / "snapshot_manifest.json").exists()
        assert synced_after_commit == [True]
        with store2._tx(False) as conn:
            row = conn.execute(
                "SELECT body, revision FROM memories WHERE id=?", (ids2["m_commit"],)
            ).fetchone()
            assert row["body"] == "回退后的旧记忆正文"
            assert row["revision"] == rev_before + 1

        # 3. Direct in-place memories.body edit with identical revision & updated_at -> caught by digest!
        def _edit_body_without_rev_bump(*args, **kwargs):
            res = real_render2(*args, **kwargs)
            with store2._tx(True) as conn:
                conn.execute(
                    "UPDATE memories SET body='静默改写正文' WHERE id=?", (ids2["m_commit"],)
                )
            return res

        monkeypatch.setattr(mobile_export, "_render_snapshot", _edit_body_without_rev_bump)
        with pytest.raises(HubStoreError, match="changed") as exc3:
            export_mobile_snapshot(store2, out2)
        assert exc3.value.status == 409
    finally:
        monkeypatch.undo()
        store2.close()


def test_mobile_sync_dataless_manifest_does_not_thrash_and_prewarm_kicks_parallel(
    tmp_path: Path, monkeypatch
):
    """Fresh SF_DATALESS snapshot_manifest.json must satisfy the 5-min freshness timer without
    re-exporting every 60s, and prewarm_owned_cloud_files must kick brctl download for all changed
    owned dataless files up front before waiting."""
    import subprocess

    from context_hub import cloud_files, mobile_publish, mobile_sync
    from context_hub.mobile_sync import configure_mobile_sync, sync_if_enabled

    fake_icloud = tmp_path / "Mobile Documents"
    out = fake_icloud / "iCloud~test~app" / "Documents" / "RawMemory"
    out.mkdir(parents=True)
    store = HubStore(tmp_path / "hub")
    try:
        _seed_store(store)
        configure_mobile_sync(store, out)
        first = sync_if_enabled(store, force_export=True)
        assert first and first["ok"] is True

        manifest_path = out / "snapshot_manifest.json"
        mv2_path = out / "memory_v2.json"
        fts_path = out / "mobile_fts.sqlite"
        assert manifest_path.is_file() and mv2_path.is_file() and fts_path.is_file()

        # Simulate macOS Optimize Mac Storage evicting all 3 files to SF_DATALESS right after export
        dataless = {manifest_path, mv2_path, fts_path}
        real_is_ph = cloud_files.is_placeholder
        real_lfs = cloud_files.local_file_stat
        monkeypatch.setattr(mobile_publish, "_icloud_drive_root", lambda: fake_icloud.resolve())
        monkeypatch.setattr(
            mobile_publish,
            "is_placeholder",
            lambda p, info=None: p in dataless or real_is_ph(p, info),
        )
        monkeypatch.setattr(
            mobile_publish,
            "local_file_stat",
            lambda p: None if p in dataless else real_lfs(p),
        )

        # 1. Fresh (< 5 min) SF_DATALESS manifest must NOT trigger a redundant export!
        export_calls: list[int] = []
        real_export = mobile_sync.export_mobile_snapshot_with_retry
        monkeypatch.setattr(
            mobile_sync,
            "export_mobile_snapshot_with_retry",
            lambda *a, **kw: export_calls.append(1) or real_export(*a, **kw),
        )
        tick = sync_if_enabled(store, force_export=False)
        assert tick == {"ok": True}
        assert export_calls == []

        # 2. When a new memory is added and force_export=True runs, prewarm issues brctl download
        # for ALL 3 changed files up front before polling (parallel kick), then completes publish!
        store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                t_end=now_ms(),
                actor="self",
                content={"title": "Parallel Prewarm Note", "text": "Triggers FTS and memory_v2 change."},
                context={},
                provenance=Provenance(connector="manual", source_id="prewarm-note-1"),
                privacy=Privacy(tier="shareable"),
            )
        )
        monkeypatch.setattr(mobile_publish, "_resolve_brctl", lambda: "/usr/bin/brctl")
        kick_order: list[str] = []

        def _fake_brctl(argv, **_kwargs):
            target_p = Path(argv[-1])
            kick_order.append(target_p.name)
            # Only materialize once ALL 3 brctl download calls have been issued up front!
            if len(kick_order) >= 3:
                dataless.clear()
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(mobile_publish.subprocess, "run", _fake_brctl)
        forced = sync_if_enabled(store, force_export=True)
        assert forced and forced["ok"] is True
        assert sorted(kick_order) == ["memory_v2.json", "mobile_fts.sqlite", "snapshot_manifest.json"]
    finally:
        store.close()








def test_fresh_wal_export_accepts_reader_sidecar_but_rejects_real_changes(tmp_path: Path, monkeypatch) -> None:
    import pytest

    from context_hub import mobile_export
    from context_hub.store import HubStoreError

    root = tmp_path / "hub ? snapshot"
    store = HubStore(root)
    cards = root / "knowledge_cards.sqlite3"
    wal = Path(f"{cards}-wal")
    db = sqlite3.connect(cards)
    try:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db.execute("CREATE TABLE knowledge_cards(id TEXT PRIMARY KEY,privacy_tier TEXT,status TEXT)")
        db.commit()
    finally:
        db.close()
    assert not wal.exists()
    out = tmp_path / "mobile"
    try:
        export_mobile_snapshot(store, out)
        assert list(out.iterdir())
        writer = sqlite3.connect(cards)
        try:
            def edit(*_args, **_kw):
                writer.execute("INSERT INTO knowledge_cards VALUES ('fixture','local_only','archived')")
                writer.commit()

            monkeypatch.setattr(mobile_export, "prewarm_owned_cloud_files", edit)
            with pytest.raises(HubStoreError) as err:
                export_mobile_snapshot(store, out)
            assert err.value.status == 409
        finally:
            writer.close()
    finally:
        store.close()
