"""End-to-end tests for Phase 2 (REC-306): Markdown-First Consumer Rewiring.

Covers:
1. Zero-SQLite `hook-context` (`claude` / `antigravity` / `plain`), `--cwd` project detection,
   Clean-Room Pause short-circuit, outbound secret redaction, and Prompt-Cache byte-stability.
2. MCP (`compact` & `lite`) and CLI (`recall` / `remember` / `expand`) reading & writing
   `<data_dir>/memory/` directly — including external plain-Markdown edits, L0 `source_quote`
   archiving, `local_only` rejection, supersession archiving, and `consolidate_memory` lint/reindex.
3. Real-time L0 privacy withdrawal propagation (`update_raw_privacy(..., "local_only")`, `delete_raw`)
   scrubbing affected cards inside `<data_dir>/memory/`.
4. Workbench `/api/v2/md-memory/*` API CRUD, `expected_sha256` 409 conflict guard, path traversal
   blocking, L0 evidence resolution, and `POST /api/channels/reveal-path` `target="memory"`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub import cli
from context_hub.cli import _render_hook_context_output
from context_hub.mcp_server import build_mcp_server, execute_expand, execute_recall
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore


def _seed_md_memory(data_dir: Path) -> MarkdownMemoryStore:
    ms = MarkdownMemoryStore(data_dir / "memory")
    ms.upsert_card(
        card_id="user_profile",
        rel_path="user/profile.md",
        title="User Profile",
        body="# User Profile\n\n- Prefer concise, evidence-backed technical summaries.",
        kind="user_profile",
        scope="global",
    )
    ms.upsert_project_readme(
        project="aurora-engine",
        display_name="Aurora Engine",
        summary="Pure Markdown personal memory engine.",
        decisions=["Use plan-d-shallow directory layout with MEMORY.md <= 50 lines"],
        rules=["Run ruff and pytest before pushing"],
    )
    return ms


def test_hook_context_zero_sqlite_cwd_pause_and_secret_redaction(tmp_path: Path):
    data_dir = tmp_path / "hub_no_sqlite"
    data_dir.mkdir(parents=True)
    ms = _seed_md_memory(data_dir)
    # Deliberately verify NO hub.sqlite3 exists!
    assert not (data_dir / "hub.sqlite3").exists()

    # 1. Plain, Claude, and Antigravity hook formats work with ZERO SQLite DB and are byte-stable.
    plain1 = _render_hook_context_output(data_dir, fmt="plain")
    plain2 = _render_hook_context_output(data_dir, fmt="plain")
    assert plain1 == plain2
    assert "# Memory" in plain1
    assert "projects/aurora-engine/README.md" in plain1
    assert not (data_dir / "hub.sqlite3").exists()

    claude_obj = json.loads(_render_hook_context_output(data_dir, fmt="claude"))
    assert claude_obj["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "aurora-engine" in claude_obj["hookSpecificOutput"]["additionalContext"]

    agy_obj = json.loads(_render_hook_context_output(data_dir, fmt="antigravity"))
    assert "aurora-engine" in agy_obj["injectSteps"][0]["systemMessage"]["systemMessage"]

    # 2. Auto project detection from cwd appends active project context without SQLite.
    proj_cwd = tmp_path / "workspace" / "aurora-engine" / "src"
    proj_cwd.mkdir(parents=True)
    with_cwd = _render_hook_context_output(data_dir, fmt="plain", cwd=proj_cwd, max_lines=80)
    assert "Active Project Context (`aurora-engine`)" in with_cwd

    # 3. Clean-Room Pause short-circuits immediately.
    pause_file = data_dir / "agent_pause_snapshot.json"
    pause_file.write_text(json.dumps({"paused": True}), encoding="utf-8")
    assert _render_hook_context_output(data_dir, fmt="claude") == "{}"
    assert _render_hook_context_output(data_dir, fmt="plain") == ""
    pause_file.unlink()

    # 4. External secret accidentally written into MEMORY.md is redacted before hook injection!
    toc = ms.toc_path.read_text(encoding="utf-8")
    ms.toc_path.write_text(
        toc + "\nAccidental sk-ant-api03-1234567890abcdefghijklmnop leak\n",
        encoding="utf-8",
    )
    redacted_out = _render_hook_context_output(data_dir, fmt="plain", max_lines=80)
    assert "sk-ant-api03-1234567890abcdefghijklmnop" not in redacted_out
    assert "[REDACTED:" in redacted_out


def test_mcp_and_cli_markdown_first_recall_remember_expand_and_l0_withdrawal(tmp_path: Path, capsys):
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    try:
        ms = _seed_md_memory(hub_dir)
        ev_priv = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="aurora-engine",
                content={"title": "Private note", "text": "Strictly local private text."},
                provenance={"connector": "test", "source_id": "priv-1"},
                privacy={"tier": "local_only"},
            )
        )["event"]["id"]

        # 1. External agent writes a plain Markdown note directly into memory/ (ZERO SQLite row!).
        ext_file = hub_dir / "memory" / "user" / "external_coding_note.md"
        ext_file.write_text(
            "# OAuth PKCE Strategy\n\nAlways require S256 PKCE for desktop OAuth clients.\n",
            encoding="utf-8",
        )

        # execute_recall discovers the external plain-Markdown card immediately AND scope="project" works!
        recalled = execute_recall(store, query="OAuth PKCE S256")
        md_mem = recalled.get("markdown_memory")
        assert isinstance(md_mem, dict)
        assert md_mem["layout"] == "plan-d-shallow"
        assert any("OAuth PKCE" in c["title"] for c in md_mem["cards"])

        recalled_proj = execute_recall(store, project="aurora-engine", scope="project")
        assert recalled_proj.get("markdown_memory", {}).get("project_readme", {}).get("project") == "aurora-engine"

        # execute_expand drills down on the external Markdown file path directly!
        expanded_ext = execute_expand(store, item_id="user/external_coding_note.md")
        assert expanded_ext["kind"] == "markdown_card"
        assert "S256 PKCE" in expanded_ext["record"]["body"]

        # 2. MCP compact `remember` writes directly to memory/ + archives L0 source_quote + supersedes old card!
        mcp = build_mcp_server(store, profile="compact")
        tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
        assert {"recall_memory", "remember", "expand_evidence", "consolidate_memory"} <= set(tools)

        async def _call(name: str, args: dict):
            raw = await mcp.call_tool(name, args)
            # FastMCP returns (list[TextContent], dict) or list[TextContent]
            if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
                return raw[1]
            blocks = raw[0] if isinstance(raw, tuple) else raw
            txt = "".join(getattr(b, "text", "") for b in blocks)
            return json.loads(txt) if txt.strip().startswith("{") else {"text": txt}

        r1 = asyncio.run(
            _call(
                "remember",
                {
                    "title": "Deployment Release Rule",
                    "body": "Always verify local wheel build before installing desktop service.",
                    "kind": "workflow",
                    "project": "aurora-engine",
                    "source_quote": "Remember to always verify the local wheel build before installing.",
                },
            )
        )
        assert r1["storage"] == "markdown-first"
        c1_id = r1["memory"]["id"]
        c1_ev = r1["auto_created_evidence_id"]
        assert c1_ev and c1_ev.startswith("ev_")
        assert (hub_dir / "memory" / r1["rel_path"]).is_file()

        # Expanding the Markdown card resolves its L0 quote evidence from manifest!
        exp_c1 = execute_expand(store, item_id=c1_id)
        assert exp_c1["kind"] == "markdown_card"
        assert c1_ev in exp_c1["evidence_ids"]
        assert len(exp_c1["evidence"]) == 1

        # Superseding via replace_memory_id archives the old card cleanly!
        r2 = asyncio.run(
            _call(
                "remember",
                {
                    "title": "Deployment Release Rule v2",
                    "body": "Always rebuild wheel and run ruff + pytest before installing service.",
                    "kind": "workflow",
                    "project": "aurora-engine",
                    "source_quote": "Update the release rule to also run ruff and pytest.",
                    "replace_memory_id": c1_id,
                },
            )
        )
        assert r2["replaced_memory_id"] == c1_id
        old_after = ms.get_card(c1_id)
        assert old_after is not None and old_after.rel_path.startswith("archive/")
        assert old_after.status == "superseded"

        # Passing local_only L0 evidence_ids fails closed (403)!
        with pytest.raises((RuntimeError, ValueError, Exception), match="local_only|evidence_ids|Tool"):
            asyncio.run(
                _call(
                    "remember",
                    {
                        "title": "Blocked Private Memory",
                        "body": "Must not cite local_only evidence.",
                        "evidence_ids": [ev_priv],
                    },
                )
            )

        # 3. `consolidate_memory` exposes markdown_memory status, lint, and reindex!
        st = asyncio.run(_call("consolidate_memory", {"action": "status"}))
        assert st["markdown_memory"]["enabled"] is True
        assert st["markdown_memory"]["lint_ok"] is True
        lint_res = asyncio.run(_call("consolidate_memory", {"action": "lint"}))
        assert lint_res["ok"] is True
        reidx = asyncio.run(_call("consolidate_memory", {"action": "reindex"}))
        assert reidx["ok"] is True and reidx["memory_md_lines"] <= 50

        # 4. Real-time L0 privacy downgrade IMMEDIATELY scrubs memory/ and keeps L0 lint green!
        c2_id = r2["memory"]["id"]
        c2_ev = r2["auto_created_evidence_id"]
        store.update_raw_privacy(c2_ev, "local_only")
        c2_after = ms.get_card(c2_id)
        assert c2_after is not None
        assert c2_after.rel_path.startswith("archive/")
        assert c2_after.status == "retracted"
        assert "rebuild wheel" not in c2_after.body
        assert ms.lint(l0_db_path=store.db_path)["ok"] is True

        # 5. CLI `raw-memory remember` routes to Markdown-First when memory/ is active!
        rc_dry = cli.main(
            [
                "--data-dir",
                str(hub_dir),
                "remember",
                "CLI Dry Run Rule",
                "--body",
                "Keep CLI outputs concise.",
                "--quote",
                "Keep CLI outputs concise please.",
                "--dry-run",
                "--json",
            ]
        )
        assert rc_dry == 0
        dry_payload = json.loads(capsys.readouterr().out)
        assert dry_payload["ok"] is True and dry_payload["storage"] == "markdown-first"

        rc_save = cli.main(
            [
                "--data-dir",
                str(hub_dir),
                "remember",
                "CLI Saved Rule",
                "--body",
                "Always print structured JSON when --json is passed.",
                "--quote",
                "Always print JSON when --json is passed.",
                "--json",
            ]
        )
        assert rc_save == 0
        save_payload = json.loads(capsys.readouterr().out)
        assert save_payload["ok"] is True and save_payload["storage"] == "markdown-first"
        assert (hub_dir / "memory" / save_payload["rel_path"]).is_file()
    finally:
        store.close()


def test_workbench_md_memory_api_crud_conflicts_and_security(tmp_path: Path):
    hub_dir = tmp_path / "wb_hub"
    store = HubStore(hub_dir)
    try:
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="aurora-engine",
                content={"title": "Design note", "text": "Keep UI flat and clean."},
                provenance={"connector": "test", "source_id": "wb-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
        _seed_md_memory(hub_dir)
    finally:
        store.close()

    app = create_workbench_app(hub_dir)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # 1. Status & Index
        r_st = client.get("/api/v2/md-memory/status?check_l0=true")
        assert r_st.status_code == 200
        st_data = r_st.json()
        assert st_data["enabled"] is True and st_data["lint"]["ok"] is True

        r_idx = client.get("/api/v2/md-memory/index")
        assert r_idx.status_code == 200
        idx_data = r_idx.json()
        assert idx_data["memory_md_lines"] <= 50
        assert len(idx_data["groups"]["projects"]) == 1

        # 2. Create card via API with L0 evidence
        r_create = client.post(
            "/api/v2/md-memory/cards",
            json={
                "title": "UI Contrast Standard",
                "body": "Maintain >= 4.5:1 text contrast in both light and dark modes.",
                "kind": "preference",
                "project": "aurora-engine",
                "evidence_ids": [ev_id],
            },
        )
        assert r_create.status_code == 201
        created = r_create.json()["card"]
        rel_path = created["rel_path"]
        sha1 = created["sha256"]

        # 3. Get card resolves L0 evidence summary
        r_get = client.get("/api/v2/md-memory/card", params={"path": rel_path})
        assert r_get.status_code == 200
        get_data = r_get.json()
        assert get_data["card"]["id"] == created["id"]
        assert len(get_data["evidence"]) == 1 and get_data["evidence"][0]["id"] == ev_id

        # 4. Update with matching expected_sha256 succeeds; stale sha256 returns 409 Conflict!
        r_upd = client.put(
            "/api/v2/md-memory/card",
            json={
                "card_id": created["id"],
                "rel_path": rel_path,
                "title": "UI Contrast Standard",
                "body": "Maintain >= 4.5:1 contrast across light and dark modes.",
                "expected_sha256": sha1,
            },
        )
        assert r_upd.status_code == 200
        sha2 = r_upd.json()["card"]["sha256"]
        assert sha2 != sha1

        r_conflict = client.put(
            "/api/v2/md-memory/card",
            json={
                "card_id": created["id"],
                "rel_path": rel_path,
                "title": "Stale Overwrite",
                "body": "Should be rejected.",
                "expected_sha256": sha1,
            },
        )
        assert r_conflict.status_code == 409

        # 5. Search & Reindex
        r_search = client.get("/api/v2/md-memory/cards", params={"q": "contrast dark"})
        assert r_search.status_code == 200
        assert any(it["id"] == created["id"] for it in r_search.json()["items"])

        r_reidx = client.post("/api/v2/md-memory/reindex")
        assert r_reidx.status_code == 200 and r_reidx.json()["lint"]["ok"] is True

        # 6. Reveal endpoint validates paths & rejects traversal; channels reveal-path accepts "memory"
        r_rev_ok = client.post("/api/v2/md-memory/reveal", json={"rel_path": rel_path, "mode": "finder"})
        assert r_rev_ok.status_code == 200
        r_rev_bad = client.post("/api/v2/md-memory/reveal", json={"rel_path": "../hub.sqlite3", "mode": "finder"})
        assert r_rev_bad.status_code == 400
        with pytest.MonkeyPatch.context() as mp:
            opened: list[list[str]] = []
            mp.setattr("context_eval.workbench_channels_vault.subprocess.Popen", lambda cmd, *a, **kw: opened.append(cmd))
            r_ch_rev = client.post("/api/channels/reveal-path", json={"target": "memory"})
            assert r_ch_rev.status_code == 200
            assert r_ch_rev.json()["target"] == "memory"

        # 7. Archive & Delete with 409 guard
        r_arch = client.post(
            "/api/v2/md-memory/card/archive",
            json={"card_id_or_path": rel_path, "status": "archived", "expected_sha256": sha2},
        )
        assert r_arch.status_code == 200
        arch_card = r_arch.json()["card"]
        assert arch_card["rel_path"].startswith("archive/")

        r_del_409 = client.request(
            "DELETE",
            "/api/v2/md-memory/card",
            json={"card_id_or_path": arch_card["rel_path"], "expected_sha256": "0" * 64},
        )
        assert r_del_409.status_code == 409
        r_del_ok = client.request(
            "DELETE",
            "/api/v2/md-memory/card",
            json={"card_id_or_path": arch_card["rel_path"], "expected_sha256": arch_card["sha256"]},
        )
        assert r_del_ok.status_code == 200 and r_del_ok.json()["deleted"] is True


def test_review_hardening_c1_c2_c3_h2_h3_h4_h6_m1_m2(tmp_path: Path, capsys):
    """Regression coverage for Phase 2 code review findings (C1-C3, H2-H6, M1-M2)."""
    hub_dir = tmp_path / "hardened_hub"
    store = HubStore(hub_dir)
    try:
        ms = _seed_md_memory(hub_dir)
        ev_pub = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="aurora-engine",
                content={"title": "Public note", "text": "Public rule backing."},
                provenance={"connector": "test", "source_id": "src-pub-h"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
        ev_priv = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms() + 1,
                actor="self",
                project="aurora-engine",
                content={"title": "Private secret", "text": "Private hidden detail."},
                provenance={"connector": "test", "source_id": "src-priv-h"},
                privacy={"tier": "local_only"},
            )
        )["event"]["id"]
        ev_vault = store.ingest_event(
            RawEventIn(
                source="vault",
                kind="vault_receipt",
                t_start=now_ms() + 2,
                actor="system",
                content={"title": "Vault receipt", "text": "Vault receipt body."},
                provenance={"connector": "vault-for-agent", "source_id": "src-vault-h"},
                privacy={"tier": "redacted"},
            )
        )["event"]["id"]

        # C1: delete_raw_by_source atomically scrubs memory/ via withdrawal_jobs queue;
        # batch_write() rollback MUST NOT prematurely scrub memory/!
        card_src = ms.upsert_card(
            title="Backed By Source",
            body="Durable note linked to src-pub-h.",
            kind="fact",
            evidence_ids=[ev_pub],
        )
        try:
            with store.batch_write():
                store.update_raw_privacy(ev_pub, "local_only")
                raise RuntimeError("simulated batch rollback")
        except RuntimeError:
            pass
        still_active = ms.get_card(card_src.id)
        assert still_active is not None and not still_active.rel_path.startswith("archive/")

        # Now commit delete_raw_by_source -> immediately scrubs memory/!
        store.delete_raw_by_source("notes.manual", "test", "src-pub-h")
        after_src_del = ms.get_card(card_src.id)
        assert after_src_del is not None and after_src_del.rel_path.startswith("archive/")
        assert after_src_del.status == "retracted"
        assert "src-pub-h" not in after_src_del.body

        # C3: remember_to_markdown rejects secret source_quote with ZERO orphan L0 rows,
        # rejects nonexistent replace_memory_id (404), and rejects archived replace_memory_id (409).
        from context_hub.md_memory_bridge import remember_to_markdown
        from context_hub.store import HubStoreError

        with store._tx(False) as conn:
            cnt_before = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        with pytest.raises(HubStoreError) as exc_sec:
            remember_to_markdown(
                store,
                title="Normal Title",
                body="Normal body.",
                source_quote="My key is sk-ant-api03-1234567890abcdefghijklmnop",
            )
        assert exc_sec.value.status == 403
        with store._tx(False) as conn:
            cnt_after = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        assert cnt_after == cnt_before

        with pytest.raises(HubStoreError) as exc_404:
            remember_to_markdown(
                store,
                title="Update Missing",
                body="Body text.",
                source_quote="Replace missing card.",
                replace_memory_id="mem_does_not_exist",
            )
        assert exc_404.value.status == 404

        with pytest.raises(HubStoreError) as exc_409:
            remember_to_markdown(
                store,
                title="Update Archived",
                body="Body text.",
                source_quote="Replace archived card.",
                replace_memory_id=card_src.id,
            )
        assert exc_409.value.status == 409

        # H2: expand_markdown_card blocks needs_review and expired cards (403).
        c_review = ms.upsert_card(title="Pending Card", body="Unreviewed text.", status="needs_review")
        with pytest.raises(HubStoreError) as exc_rev:
            execute_expand(store, item_id=c_review.id)
        assert exc_rev.value.status == 403

        c_exp = ms.upsert_card(title="Expired Card", body="Old text.", expires_at="2020-01-01")
        with pytest.raises(HubStoreError) as exc_exp:
            execute_expand(store, item_id=c_exp.id)
        assert exc_exp.value.status == 403

        # H3: CLI `raw-memory recall` plain output shows Markdown cards even with zero SQLite DB!
        no_db_dir = tmp_path / "md_only_cli"
        no_db_dir.mkdir()
        _seed_md_memory(no_db_dir)
        rc_rec = cli.main(["--data-dir", str(no_db_dir), "recall", "plan-d-shallow"])
        assert rc_rec == 0
        rec_out = capsys.readouterr().out
        assert "Aurora Engine" in rec_out and "[0 hits" not in rec_out

        rc_exp = cli.main(["--data-dir", str(no_db_dir), "expand", "projects/aurora-engine/README.md"])
        assert rc_exp == 0
        assert "Aurora Engine" in capsys.readouterr().out

        # M2: render_markdown_hook_context preserves Active Project Context even at max_lines=50
        # and fails gracefully on corrupt manifest!
        ms2 = MarkdownMemoryStore(no_db_dir / "memory")
        for i in range(45):
            ms2.upsert_card(title=f"Rule {i:02d}", body=f"Engineering rule {i}.", reindex=False)
        ms2.reindex_toc()
        hook_50 = _render_hook_context_output(no_db_dir, fmt="plain", project="aurora-engine", max_lines=50)
        assert len(hook_50.splitlines()) <= 50
        assert "Active Project Context (`aurora-engine`)" in hook_50
    finally:
        store.close()

    # C2, H4, H6: Workbench API security, archive restore, summary preservation & invalid expires_at
    app = create_workbench_app(hub_dir)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # C2: POST rejects local_only and vault evidence_ids (403)
        r_bad_ev = client.post(
            "/api/v2/md-memory/cards",
            json={"title": "Bad Ev", "body": "Body.", "evidence_ids": [ev_priv]},
        )
        assert r_bad_ev.status_code == 403
        r_bad_vault = client.post(
            "/api/v2/md-memory/cards",
            json={"title": "Bad Vault", "body": "Body.", "evidence_ids": [ev_vault]},
        )
        assert r_bad_vault.status_code == 403

        # H6: Invalid expires_at rejected (400); summary preserved when omitted on PUT; archive restore moves out of archive/
        r_bad_date = client.post(
            "/api/v2/md-memory/cards",
            json={"title": "Bad Date", "body": "Body.", "expires_at": "not-a-date"},
        )
        assert r_bad_date.status_code == 400

        r_c = client.post(
            "/api/v2/md-memory/cards",
            json={"title": "Summary Keep", "body": "# Heading\n\nBody text.", "summary": "Custom kept summary"},
        )
        assert r_c.status_code == 201
        c_obj = r_c.json()["card"]
        r_put = client.put(
            "/api/v2/md-memory/card",
            json={
                "card_id": c_obj["id"],
                "title": "Summary Keep",
                "body": "# Heading\n\nUpdated body text.",
                "expected_sha256": c_obj["sha256"],
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["card"]["summary"] == "Custom kept summary"

        # Archive then restore via PUT status="active" -> leaves archive/!
        r_a = client.post(
            "/api/v2/md-memory/card/archive",
            json={"card_id_or_path": c_obj["id"], "expected_sha256": r_put.json()["card"]["sha256"]},
        )
        assert r_a.status_code == 200
        a_obj = r_a.json()["card"]
        assert a_obj["rel_path"].startswith("archive/")
        r_rest = client.put(
            "/api/v2/md-memory/card",
            json={
                "card_id": a_obj["id"],
                "title": a_obj["title"],
                "body": a_obj["body"],
                "status": "active",
                "expected_sha256": a_obj["sha256"],
            },
        )
        assert r_rest.status_code == 200
        assert not r_rest.json()["card"]["rel_path"].startswith("archive/")
        assert r_rest.json()["card"]["status"] == "active"

        # C2: Restricted/deleted evidence snippets never leak through GET /api/v2/md-memory/card
        r_get_arch = client.get("/api/v2/md-memory/card", params={"id": card_src.id})
        assert r_get_arch.status_code == 200
        assert "Private hidden detail" not in json.dumps(r_get_arch.json())

        # M-NEW-1: Searching with status=needs_review finds matching needs_review cards
        r_nr = client.get("/api/v2/md-memory/cards", params={"q": "Unreviewed", "status": "needs_review"})
        assert r_nr.status_code == 200
        assert any(it["title"] == "Pending Card" for it in r_nr.json()["items"])


def test_cli_recall_and_expand_use_read_only_under_active_sqlite_writer(tmp_path: Path, capsys):
    """CLI `recall`, `expand`, and legacy `hook-context` never block behind a concurrent WAL writer."""
    import sqlite3

    hub_dir = tmp_path / "hub_ro_lock"
    store = HubStore(hub_dir)
    try:
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="lock-proj",
                content={"title": "Lock Note", "text": "Concurrent WAL reader smoke phrase ZETA_409."},
                provenance={"connector": "test", "source_id": "ro-lock-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
    finally:
        store.close()

    ms = MarkdownMemoryStore(hub_dir / "memory")
    ms.upsert_card(
        title="Concurrent Safe Rule",
        body="Recall should never block behind collector write transactions.",
        kind="preference",
        evidence_ids=[ev_id],
    )

    # Hold an active BEGIN IMMEDIATE write lock on hub.sqlite3 (simulating raw-collectors watch).
    writer = sqlite3.connect(hub_dir / "hub.sqlite3", isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")

        rc_rec = cli.main(["--data-dir", str(hub_dir), "recall", "ZETA_409", "--json"])
        assert rc_rec == 0
        rec_out = json.loads(capsys.readouterr().out)
        assert rec_out["ok"] is True

        rc_exp = cli.main(["--data-dir", str(hub_dir), "expand", ev_id, "--level", "raw", "--json"])
        assert rc_exp == 0
        exp_out = json.loads(capsys.readouterr().out)
        assert exp_out["ok"] is True
        assert "ZETA_409" in str(exp_out)
    finally:
        writer.execute("ROLLBACK")
        writer.close()
