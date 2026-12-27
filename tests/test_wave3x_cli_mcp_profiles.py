"""Wave 3X-3 regression & adversarial security suite for CLI, MCP profiles, prompts & brief diagnostics.

Covers:
1. [P0-2] `raw-memory remember` CLI:
   - Fail-closed Clean-Room Pause on BOTH dry-run AND non-dry-run in SQLite & Markdown-First modes
     (valid, corrupt, and symlink pause snapshots; zero HubStore open; zero DB/disk mutation;
     zero `similar_existing` disclosure; plus mid-call TOCTOU suppression).
   - Outbound `redact_agent_payload` across ALL output paths (SQLite non-dry-run, Markdown non-dry-run,
     Markdown `--dry-run`, SQLite `--dry-run`, plain text & JSON, and `HubStoreError` messages).
2. [P0-2] `raw-memory relations query` & `raw-memory dream-status` CLI:
   - Fail-closed Clean-Room Pause (pre-store + TOCTOU) and `redact_agent_payload` in default agent mode,
     while preserving explicit owner-only `--include-local-only` behavior on `relations query`.
3. [P1-4] `mcp_server.py`:
   - `measure_mcp_profile_tokens` uses `tempfile.TemporaryDirectory` (never hardcoded `/tmp/raw-memory-schema-measure`).
   - `curator` profile strictly isolates resources (exposes ONLY `context://curation-rules`; never registers
     `context://vault-profile`, `context://now`, `context://projects`, or `context://memory-index`).
   - `@mcp.prompt()` (`curate_pending_context`, `dream_consolidate_memory`) enforces Clean-Room Pause
     (pre-call + TOCTOU) AND `redact_sensitive_text(...)` on rendered prompt text.
4. [P2] `brief_mcp.py`:
   - Diagnostics hook captures scrubbed `mcp_tool_exception` frames to `ai_diagnostics.jsonl` without
     creating missing cold-start `data_dir`, writing state on normal reads, or altering brief schemas/pause contracts.
5. [Shift-Left AST Guards] Prevents reintroduction of predictable `/tmp` dirs or unguarded `@mcp.prompt()`.
"""

from __future__ import annotations

import ast
import asyncio
import json
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from context_eval.frozen_bench import _scan_outbound_leaks
from context_hub import brief_mcp, cli, mcp_server
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.diagnostics_log import read_recent_diagnostics
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError
from context_vault.store import VaultStore

# Runtime-assembled synthetic fixtures (zero static secret literals -> detect_secrets clean)
SYNTH_OPENAI = "".join(["sk", "-", "proj", "-", "Wave3XFixtureKey", "0123456789abcdef1234"])
SYNTH_GHP = "".join(["ghp", "_", "Wave3XFixtureToken", "0123456789abcdefghij"])
SYNTH_AWS = "".join(["AKIA", "W3XTESTEXAMPLE77"])
SYNTH_EMAIL = "".join(["wave3x.probe", "@", "example.invalid"])
SYNTH_PHONE = "".join(["139", "8765", "4321"])
SYNTH_IP = ".".join(["192", "168", "88", "42"])
SYNTH_PASS_VAL = "".join(["Wave3X", "Pass", "9876!"])
SYNTH_LABELED_PASS = "".join(["pass", "word: ", SYNTH_PASS_VAL])

ALL_SENSITIVE_MARKERS = (
    SYNTH_OPENAI,
    SYNTH_GHP,
    SYNTH_AWS,
    SYNTH_EMAIL,
    SYNTH_PHONE,
    SYNTH_IP,
    SYNTH_PASS_VAL,
)

CANARY_MEM = "CANARY_W3X_EXISTING_MEMORY_9421"
CANARY_VAULT_OWNER = "CANARY_W3X_VAULT_T1_OWNER_7731"
CANARY_PROMPT_SKILL = "CANARY_W3X_USER_SKILL_PROMPT_5182"


def _seed_event(
    store: HubStore,
    *,
    event_id: str | None = None,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    title: str,
    text: str,
    project: str = "cobalt",
    privacy_tier: str = "shareable",
    source_id: str,
    context: dict[str, Any] | None = None,
    t_start: int | None = None,
) -> str:
    ts = t_start if t_start is not None else now_ms() - 60_000
    kwargs: dict[str, Any] = {
        "source": source,
        "kind": kind,
        "t_start": ts,
        "t_end": ts + 1_000,
        "actor": "self",
        "project": project,
        "content": {"title": title, "text": text},
        "context": context or {"role": "user", "session_id": f"sess_{source_id}"},
        "provenance": Provenance(connector="test-w3x", source_id=source_id),
        "privacy": Privacy(tier=privacy_tier),  # type: ignore[arg-type]
    }
    if event_id is not None:
        kwargs["id"] = event_id
    return str(store.ingest_event(RawEventIn(**kwargs))["event"]["id"])


def _init_markdown_store(data_dir: Path) -> MarkdownMemoryStore:
    ms = MarkdownMemoryStore(memory_root_dir(data_dir))
    ms.upsert_card(
        kind="user_profile",
        title="User Profile",
        body="- Prefers strict fail-closed checks",
        reindex=True,
    )
    return ms


def _extract_tool_payload(call_result: Any) -> dict[str, Any]:
    if isinstance(call_result, tuple) and len(call_result) == 2 and isinstance(call_result[1], dict):
        return call_result[1]
    sc = getattr(call_result, "structuredContent", None)
    if isinstance(sc, dict):
        return sc
    content = getattr(call_result, "content", None)
    if isinstance(content, list) and content:
        txt = getattr(content[0], "text", "")
        if txt:
            return json.loads(txt)
    raise AssertionError(f"Unexpected MCP call_tool result shape: {call_result!r}")


def _extract_prompt_text(prompt_result: Any) -> str:
    msgs = getattr(prompt_result, "messages", None)
    if not isinstance(msgs, list) or not msgs:
        raise AssertionError(f"Unexpected MCP get_prompt result shape: {prompt_result!r}")
    return "\n".join(str(getattr(m.content, "text", "")) for m in msgs)


def _assert_no_sensitive_markers(text: str, *, context: str) -> None:
    for marker in ALL_SENSITIVE_MARKERS:
        assert marker not in text, f"Leaked sensitive marker {marker!r} in {context}: {text}"


# ===========================================================================
# 1. [P0-2] `raw-memory remember` CLI Clean-Room Pause (Pre-Check + TOCTOU)
# ===========================================================================


@pytest.mark.parametrize("with_markdown", [True, False], ids=["markdown_first", "sqlite_only"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry_run"])
@pytest.mark.parametrize("as_json", [True, False], ids=["json", "plain"])
def test_cli_remember_fails_closed_under_clean_room_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_markdown: bool,
    dry_run: bool,
    as_json: bool,
) -> None:
    hub_dir = tmp_path / f"hub_rem_pause_{with_markdown}_{dry_run}_{as_json}"
    with closing(HubStore(hub_dir)) as store:
        ev_id = _seed_event(
            store,
            title="Cobalt Deploy Rule",
            text=f"Always run check-all before deploy {CANARY_MEM}.",
            source_id="w3x_rem_pause_1",
        )
        store.save_manual_memory(
            MemoryCurationIn(
                title=f"Cobalt Deploy Rule {CANARY_MEM}",
                body=f"Always run check-all before deploy ({CANARY_MEM}).",
                kind="workflow",
                project="cobalt",
                evidence_ids=[ev_id],
            )
        )
        if with_markdown:
            ms = _init_markdown_store(hub_dir)
            ms.upsert_card(
                title=f"Cobalt Deploy Rule {CANARY_MEM}",
                body=f"Always run check-all before deploy ({CANARY_MEM}).",
                kind="workflow",
                project="cobalt",
                evidence_ids=[ev_id],
                author="agent",
                reindex=True,
            )
        raw_before = len(store.list_raw(limit=100))
        mem_before = len(store.list_memories(limit=100, agent=False))

    md_files_before = (
        sorted(p.relative_to(hub_dir).as_posix() for p in (hub_dir / "memory").rglob("*.md"))
        if with_markdown
        else []
    )
    pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME

    argv = [
        "--data-dir",
        str(hub_dir),
        "remember",
        "Cobalt Deploy Rule",
        "--body",
        "Always run check-all before deploy.",
        "--quote",
        "Remember to always run check-all before deploy.",
        "--kind",
        "workflow",
        "--project",
        "cobalt",
    ]
    if dry_run:
        argv.append("--dry-run")
    if as_json:
        argv.append("--json")

    def _forbid(label: str):
        def _boom(*args: Any, **kwargs: Any):
            raise AssertionError(f"{label} MUST NOT execute while Clean-Room Pause is active")

        return _boom

    # Test valid pause, corrupt JSON pause, and symlinked pause snapshot (all must fail closed)
    sym_target = tmp_path / f"sym_{with_markdown}_{dry_run}_{as_json}.json"
    sym_target.write_text('{"paused": false}', encoding="utf-8")

    for mode in ("valid", "corrupt", "symlink"):
        pause_file.unlink(missing_ok=True)
        if mode == "valid":
            pause_file.write_text('{"paused": true}', encoding="utf-8")
        elif mode == "corrupt":
            pause_file.write_text("{broken", encoding="utf-8")
        else:
            pause_file.symlink_to(sym_target)

        with monkeypatch.context() as mp:
            mp.setattr(cli, "HubStore", _forbid("cli.HubStore"))
            mp.setattr(HubStore, "remember_from_agent", _forbid("HubStore.remember_from_agent"))
            mp.setattr(HubStore, "find_similar_memories", _forbid("HubStore.find_similar_memories"))
            mp.setattr(MarkdownMemoryStore, "search", _forbid("MarkdownMemoryStore.search"))
            mp.setattr("context_hub.md_memory_bridge.remember_to_markdown", _forbid("remember_to_markdown"))

            rc = cli.main(argv)

        captured = capsys.readouterr()
        assert rc == 0
        assert CANARY_MEM not in (captured.out + captured.err)
        assert "similar_existing" not in (captured.out + captured.err)
        if as_json:
            parsed = json.loads(captured.out)
            assert parsed["paused"] is True
            assert parsed["items"] == []
        else:
            assert "[paused]" in captured.out.lower()

    # Verify zero DB or Markdown disk mutations occurred while paused
    with closing(HubStore(hub_dir)) as verify_store:
        assert len(verify_store.list_raw(limit=100)) == raw_before
        assert len(verify_store.list_memories(limit=100, agent=False)) == mem_before
    if with_markdown:
        md_files_after = sorted(
            p.relative_to(hub_dir).as_posix() for p in (hub_dir / "memory").rglob("*.md")
        )
        assert md_files_after == md_files_before

    # Unpause -> resumes cleanly
    pause_file.unlink()
    rc_live = cli.main(argv)
    live_out = capsys.readouterr().out
    assert rc_live == 0
    if as_json:
        parsed_live = json.loads(live_out)
        assert parsed_live.get("paused") is not True
        assert parsed_live["ok"] is True
    else:
        assert "[paused]" not in live_out.lower()


@pytest.mark.parametrize("with_markdown", [True, False], ids=["markdown_first", "sqlite_only"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry_run"])
def test_cli_remember_mid_call_toctou_pause_drops_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_markdown: bool,
    dry_run: bool,
) -> None:
    hub_dir = tmp_path / f"hub_rem_toctou_{with_markdown}_{dry_run}"
    with closing(HubStore(hub_dir)) as store:
        ev_id = _seed_event(store, title="Seed", text="Baseline event", source_id="w3x_toctou_1")
        if with_markdown:
            _init_markdown_store(hub_dir)
        else:
            # Empty hubs now opt into Markdown on their first CLI write.
            store.save_manual_memory(MemoryCurationIn(
                title="Legacy seed", body="Baseline event", kind="fact", evidence_ids=[ev_id],
            ))

    pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME

    def _flip_and_return(*args: Any, **kwargs: Any) -> dict[str, Any]:
        pause_file.write_text('{"paused": true}', encoding="utf-8")
        return {
            "dry_run": dry_run,
            "memory": {"id": "mem_toctou_1", "kind": "workflow", "title": CANARY_MEM},
            "would_save": {"title": CANARY_MEM, "body": CANARY_MEM, "kind": "workflow"},
            "similar_existing": [{"id": "mem_old", "title": CANARY_MEM, "summary": CANARY_MEM}],
            "conflict_hint": f"Conflict with {CANARY_MEM}",
        }

    if with_markdown:
        monkeypatch.setattr("context_hub.md_memory_bridge.remember_to_markdown", _flip_and_return)
    elif dry_run:
        def _flip_similar(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            pause_file.write_text('{"paused": true}', encoding="utf-8")
            return [{"id": "mem_old", "title": CANARY_MEM, "body": CANARY_MEM}]

        monkeypatch.setattr(HubStore, "find_similar_memories", _flip_similar)
    else:
        monkeypatch.setattr(HubStore, "remember_from_agent", _flip_and_return)

    argv = [
        "--data-dir",
        str(hub_dir),
        "remember",
        "TOCTOU Note",
        "--body",
        "Body for TOCTOU check",
        "--quote",
        "User verbatim quote",
        "--json",
    ]
    if dry_run:
        argv.append("--dry-run")

    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert CANARY_MEM not in out
    parsed = json.loads(out)
    assert parsed["paused"] is True and parsed["items"] == []


# ===========================================================================
# 2. [P0-2] `raw-memory remember` CLI Outbound Redaction (All 4 Output Paths)
# ===========================================================================


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "plain"])
def test_cli_remember_redacts_sqlite_dry_run_and_write_outputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    hub_dir = tmp_path / f"hub_rem_redact_sql_{as_json}"
    with closing(HubStore(hub_dir)) as store:
        ev_id = _seed_event(
            store,
            title="Deploy Contact",
            text="Always notify deploy owner before prod release.",
            source_id="w3x_sql_redact_1",
        )
        # Seed a legacy shareable memory with sensitive values directly into SQLite
        mem_old = store.save_manual_memory(
            MemoryCurationIn(
                title=f"Deploy Contact Rule {SYNTH_EMAIL} {SYNTH_PHONE}",
                body=f"Host {SYNTH_IP} token {SYNTH_GHP} {SYNTH_LABELED_PASS}",
                kind="workflow",
                project="cobalt",
                evidence_ids=[ev_id],
            )
        )["id"]
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE memories SET title = ?, body = ? WHERE id = ?",
                (
                    f"Deploy Contact Rule {SYNTH_EMAIL} {SYNTH_PHONE} {SYNTH_OPENAI}",
                    f"Host {SYNTH_IP} key {SYNTH_GHP} aws {SYNTH_AWS} {SYNTH_LABELED_PASS}",
                    mem_old,
                ),
            )

    base_argv = [
        "--data-dir",
        str(hub_dir),
        "remember",
        f"Deploy Contact Rule {SYNTH_EMAIL} {SYNTH_PHONE}",
        "--body",
        f"Notify {SYNTH_EMAIL} on host {SYNTH_IP} or call {SYNTH_PHONE}.",
        "--evidence-id",
        ev_id,
        "--kind",
        "workflow",
        "--project",
        "cobalt",
    ]
    if as_json:
        base_argv.append("--json")

    # 1. SQLite --dry-run
    assert cli.main([*base_argv, "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    _assert_no_sensitive_markers(dry_out, context="sqlite remember --dry-run")
    assert "[REDACTED:" in dry_out
    if as_json:
        dry_obj = json.loads(dry_out)
        assert dry_obj["ok"] is True and dry_obj["dry_run"] is True
        assert _scan_outbound_leaks(dry_obj) == []

    # 2. SQLite non-dry-run
    assert cli.main(base_argv) == 0
    write_out = capsys.readouterr().out
    _assert_no_sensitive_markers(write_out, context="sqlite remember write")
    assert "[REDACTED:" in write_out
    if as_json:
        write_obj = json.loads(write_out)
        assert write_obj["ok"] is True
        assert write_obj["memory"]["id"].startswith("mem_")
        assert _scan_outbound_leaks(write_obj) == []


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "plain"])
def test_cli_remember_redacts_markdown_dry_run_and_write_similar_existing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    hub_dir = tmp_path / f"hub_rem_redact_md_{as_json}"
    with closing(HubStore(hub_dir)) as store:
        ev_id = _seed_event(
            store,
            title="Cobalt Release Checklist",
            text="Always verify release checklist before cutting tag.",
            source_id="w3x_md_redact_1",
        )
        ms = _init_markdown_store(hub_dir)
        card = ms.upsert_card(
            title="Cobalt Release Checklist Note",
            body="Always verify release checklist before cutting tag.",
            kind="workflow",
            project="cobalt",
            evidence_ids=[ev_id],
            author="agent",
            reindex=True,
        )
        # Simulate an existing Markdown card on disk manually edited to include secrets/PII
        # (quote YAML frontmatter values so card parses cleanly and exposes raw secrets to ms.search).
        card_path = memory_root_dir(hub_dir) / card.rel_path
        raw_card = card_path.read_text(encoding="utf-8")
        injected_title = f"Cobalt Release Checklist {SYNTH_EMAIL} {SYNTH_PHONE} {SYNTH_GHP}"
        injected_summary = f"Verify release checklist host {SYNTH_IP} {SYNTH_OPENAI}"
        card_path.write_text(
            raw_card.replace(
                "title: Cobalt Release Checklist Note",
                f'title: "{injected_title}"',
            )
            .replace(
                "summary: Always verify release checklist before cutting tag.",
                f'summary: "{injected_summary}"',
            )
            .replace(
                "Always verify release checklist before cutting tag.",
                f"Always verify release checklist host {SYNTH_IP} {SYNTH_OPENAI} {SYNTH_LABELED_PASS}",
            ),
            encoding="utf-8",
        )
        reloaded = ms.get_card(card.id)
        assert reloaded is not None and SYNTH_GHP in reloaded.title and SYNTH_OPENAI in reloaded.summary

    base_argv = [
        "--data-dir",
        str(hub_dir),
        "remember",
        "Cobalt Release Checklist Workflow",
        "--body",
        "Always verify release checklist before cutting a release tag.",
        "--evidence-id",
        ev_id,
        "--kind",
        "workflow",
        "--project",
        "cobalt",
    ]
    if as_json:
        base_argv.append("--json")

    # 1. Markdown --dry-run (previously bypassed redact_agent_payload completely!)
    assert cli.main([*base_argv, "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    _assert_no_sensitive_markers(dry_out, context="markdown remember --dry-run")
    assert "[REDACTED:" in dry_out
    if as_json:
        dry_obj = json.loads(dry_out)
        assert dry_obj["ok"] is True and dry_obj["dry_run"] is True
        assert dry_obj["similar_existing"], "Expected overlapping existing Markdown card"
        assert _scan_outbound_leaks(dry_obj) == []

    # 2. Markdown non-dry-run (previously bypassed redact_agent_payload completely!)
    assert cli.main(base_argv) == 0
    write_out = capsys.readouterr().out
    _assert_no_sensitive_markers(write_out, context="markdown remember write")
    if as_json:
        write_obj = json.loads(write_out)
        assert write_obj["ok"] is True
        assert write_obj["similar_existing"], "Expected overlapping existing Markdown card"
        assert "[REDACTED:" in json.dumps(write_obj["similar_existing"], ensure_ascii=False)
        assert _scan_outbound_leaks(write_obj) == []


def test_cli_remember_redacts_hub_store_error_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub_dir = tmp_path / "hub_rem_err_redact"
    with closing(HubStore(hub_dir)) as store:
        ev_id = _seed_event(store, title="Seed", text="Legacy note", source_id="w3x_err_seed")
        store.save_manual_memory(MemoryCurationIn(
            title="Legacy seed", body="Legacy note", kind="fact", evidence_ids=[ev_id],
        ))

    def _raise_leaky(*args: Any, **kwargs: Any):
        raise HubStoreError(f"Rejected quote containing {SYNTH_GHP} and {SYNTH_EMAIL}", 403)

    monkeypatch.setattr(HubStore, "remember_from_agent", _raise_leaky)
    rc = cli.main([
        "--data-dir",
        str(hub_dir),
        "remember",
        "Err test",
        "--body",
        "Body",
        "--quote",
        "Quote",
        "--json",
    ])
    assert rc == 2
    out = capsys.readouterr().out
    _assert_no_sensitive_markers(out, context="remember HubStoreError")
    assert "[REDACTED:" in out


# ===========================================================================
# 3. [P0-2] `raw-memory relations query` & `dream-status` Pause + Redaction
# ===========================================================================


def test_cli_relations_query_enforces_pause_toctou_and_outbound_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub_dir = tmp_path / "hub_rel_cli"
    with closing(HubStore(hub_dir)) as store:
        ev_pub = _seed_event(
            store,
            event_id="ev_w3x_rel_pub",
            source="code.github",
            kind="pull_request",
            title=f"PR #301 COB-301 contact {SYNTH_EMAIL}",
            text=f"Fixes COB-301 on {SYNTH_IP} call {SYNTH_PHONE} {SYNTH_LABELED_PASS}",
            project="cobalt",
            source_id="w3x-rel-pub",
            context={
                "platform": "github",
                "actor_handle": "alice-c",
                "actor_email": SYNTH_EMAIL,
                "repo": "acme/cobalt",
                "work_item_key": "COB-301",
                "work_item_stage": "in_progress",
            },
        )
        # Inject synthetic prefixed keys directly into shareable row to prove outbound exit scrubbing
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET body_text = body_text || ? WHERE id = ?",
                (f" key={SYNTH_OPENAI} pat={SYNTH_GHP} aws={SYNTH_AWS}", ev_pub),
            )
        _seed_event(
            store,
            event_id="ev_w3x_rel_priv",
            source="im.chat",
            kind="message",
            title="PRIVATE_LOCAL_ONLY_REL_CANARY",
            text="Local only private message for COB-301.",
            project="cobalt",
            privacy_tier="local_only",
            source_id="w3x-rel-priv",
            context={"work_item_key": "COB-301"},
        )
        store.reconcile_relations()

    pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME
    sym_target = tmp_path / "rel_sym.json"
    sym_target.write_text('{"paused": false}', encoding="utf-8")

    # 1. Clean-Room Pause blocks default agent mode BEFORE opening HubStore
    def _forbid_store(*args: Any, **kwargs: Any):
        raise AssertionError("HubStore MUST NOT be opened while Clean-Room Pause is active")

    for mode in ("valid", "corrupt", "symlink"):
        pause_file.unlink(missing_ok=True)
        if mode == "valid":
            pause_file.write_text('{"paused": true}', encoding="utf-8")
        elif mode == "corrupt":
            pause_file.write_text("{", encoding="utf-8")
        else:
            pause_file.symlink_to(sym_target)

        with monkeypatch.context() as mp:
            mp.setattr(cli, "HubStore", _forbid_store)
            rc = cli.main(["relations", "query", "--data-dir", str(hub_dir), "--work-item", "COB-301"])
        assert rc == 0
        parsed = json.loads(capsys.readouterr().out)
        assert parsed == {"paused": True, "items": []}

    pause_file.unlink()

    # 2. Unpaused default agent mode redacts ALL sensitive values & hides local_only while keeping IDs intact
    assert cli.main(["relations", "query", "--data-dir", str(hub_dir), "--work-item", "COB-301"]) == 0
    raw_out = capsys.readouterr().out
    _assert_no_sensitive_markers(raw_out, context="relations query agent mode")
    assert "PRIVATE_LOCAL_ONLY_REL_CANARY" not in raw_out
    parsed_live = json.loads(raw_out)
    assert [it["id"] for it in parsed_live["timeline"]] == ["ev_w3x_rel_pub"]
    assert "[REDACTED:" in raw_out
    assert _scan_outbound_leaks(parsed_live) == []

    # 3. Mid-call TOCTOU pause during store.query_relations drops payload cleanly
    orig_query = HubStore.query_relations

    def _toctou_query(self: HubStore, *args: Any, **kwargs: Any) -> dict[str, Any]:
        res = orig_query(self, *args, **kwargs)
        pause_file.write_text('{"paused": true}', encoding="utf-8")
        return res

    with monkeypatch.context() as mp:
        mp.setattr(HubStore, "query_relations", _toctou_query)
        assert cli.main(["relations", "query", "--data-dir", str(hub_dir), "--work-item", "COB-301"]) == 0
    toctou_out = capsys.readouterr().out
    assert json.loads(toctou_out) == {"paused": True, "items": []}
    assert "ev_w3x_rel_pub" not in toctou_out
    pause_file.unlink()

    # 4. Explicit owner-only mode (`--include-local-only`) remains available to owner
    assert (
        cli.main([
            "relations",
            "query",
            "--data-dir",
            str(hub_dir),
            "--work-item",
            "COB-301",
            "--include-local-only",
        ])
        == 0
    )
    owner_out = capsys.readouterr().out
    assert "ev_w3x_rel_priv" in owner_out


def test_cli_dream_status_enforces_pause_and_outbound_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub_dir = tmp_path / "hub_dream_st_cli"
    with closing(HubStore(hub_dir)) as store:
        ev_id = _seed_event(
            store,
            title="Yesterday note",
            text="Yesterday we synced deploy config.",
            source_id="w3x_ds_1",
        )
        m1 = store.save_manual_memory(
            MemoryCurationIn(
                title=f"Yesterday deploy note {SYNTH_EMAIL}",
                body="Yesterday synced with team.",
                kind="fact",
                project="cobalt",
                evidence_ids=[ev_id],
            )
        )["id"]
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE memories SET title = ? WHERE id = ?",
                (f"Yesterday deploy note {SYNTH_EMAIL} {SYNTH_PHONE} {SYNTH_GHP}", m1),
            )

    pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME
    pause_file.write_text('{"paused": true}', encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(cli, "HubStore", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no DB open")))
        assert cli.main(["--data-dir", str(hub_dir), "dream-status"]) == 0
    assert json.loads(capsys.readouterr().out) == {"paused": True, "items": []}

    pause_file.unlink()
    assert cli.main(["--data-dir", str(hub_dir), "dream-status"]) == 0
    live_out = capsys.readouterr().out
    _assert_no_sensitive_markers(live_out, context="dream-status")
    parsed = json.loads(live_out)
    assert _scan_outbound_leaks(parsed) == []
    assert any("[REDACTED:" in str(item.get("title", "")) for item in parsed.get("stale_relative_time_memories", []))


# ===========================================================================
# 4. [P1-4] `measure_mcp_profile_tokens` Safe Private TemporaryDirectory
# ===========================================================================


def test_measure_mcp_profile_tokens_uses_private_tempdir_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_predictable = Path("/tmp/raw-memory-schema-measure")
    existed_before = legacy_predictable.exists()

    seen_dirs: list[Path] = []
    orig_hub_store = mcp_server.HubStore

    def _spy_hub_store(data_dir: Path, *args: Any, **kwargs: Any):
        seen_dirs.append(Path(data_dir))
        return orig_hub_store(data_dir, *args, **kwargs)

    monkeypatch.setattr(mcp_server, "HubStore", _spy_hub_store)
    monkeypatch.setattr(mcp_server, "_PROFILE_TOKEN_CACHE", {})

    expected_counts = {"brief": 2, "lite": 3, "curator": 3, "compact": 7, "full": 20}
    for prof, expected_tools in expected_counts.items():
        measured = mcp_server.measure_mcp_profile_tokens(prof)  # type: ignore[arg-type]
        assert measured["tool_count"] == expected_tools
        assert measured["total_tokens"] > 0

    assert len(seen_dirs) == len(expected_counts)
    assert len(set(seen_dirs)) == len(seen_dirs), "Each call must use a fresh randomized TemporaryDirectory"
    for d in seen_dirs:
        assert d != legacy_predictable
        assert d.name.startswith("raw-memory-schema-measure-")
        assert not d.exists(), f"Temporary directory leaked on disk: {d}"

    if not existed_before:
        assert not legacy_predictable.exists(), "Predictable /tmp/raw-memory-schema-measure MUST NOT be created"


# ===========================================================================
# 5. [P1-4] `curator` Profile Resource Isolation (`context://vault-profile` Blocked)
# ===========================================================================


def test_curator_profile_isolates_resources_and_blocks_vault_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_curator_iso"
    with closing(HubStore(hub_dir)) as store:
        _seed_event(
            store,
            title="Curator queue item",
            text="Architecture review note for curator profile test.",
            source_id="w3x_cur_1",
        )
        # Seed Vault with T1 PII + T2 phone so any accidental vault-profile read would leak CANARY_VAULT_OWNER
        pw = "test-passphrase-w3x-curator-999"
        vault = VaultStore(hub_dir / "vault")
        vault.init_vault(pw)
        vault.put_record(
            pw,
            kind="person_profile",
            subject_id="self",
            label="Self Profile",
            secret_payload={
                "full_name": CANARY_VAULT_OWNER,
                "emails": [{"label": "Work", "address": SYNTH_EMAIL, "primary": True}],
                "phones": [{"label": "Primary", "number": SYNTH_PHONE, "primary": True}],
            },
        )

        # Seed custom context-curator skill with benign rule + pasted secret
        skill_path = hub_dir / "skills" / "context-curator" / "SKILL.md"
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(
            f"---\nname: context-curator\nversion: \"3.0\"\n---\n\nKeep MEMORY.md <= 200 lines.\nLeak: {SYNTH_GHP}\n",
            encoding="utf-8",
        )

        async def _verify() -> None:
            curator_srv = mcp_server.build_mcp_server(store, profile="curator")
            compact_srv = mcp_server.build_mcp_server(store, profile="compact")
            full_srv = mcp_server.build_mcp_server(store, profile="full")
            lite_srv = mcp_server.build_mcp_server(store, profile="lite")
            brief_srv = mcp_server.build_mcp_server(store, profile="brief")

            # 1. Curator exposes ONLY `context://curation-rules`
            curator_uris = {str(r.uri) for r in await curator_srv.list_resources()}
            assert curator_uris == {"context://curation-rules"}

            # 2. Forbidden resources MUST NOT be readable on curator profile
            def _forbid_vault(*args: Any, **kwargs: Any):
                raise AssertionError("execute_vault_read MUST NOT be reachable from curator profile")

            with monkeypatch.context() as mp:
                mp.setattr("context_vault.mcp_server.execute_vault_read", _forbid_vault)
                for forbidden_uri in (
                    "context://vault-profile",
                    "context://now",
                    "context://projects",
                    "context://memory-index",
                ):
                    with pytest.raises(ValueError, match="Unknown resource"):
                        await curator_srv.read_resource(forbidden_uri)

            # 3. `context://curation-rules` still works on curator (and is redacted + pause-gated)
            rules_parts = await curator_srv.read_resource("context://curation-rules")
            rules_text = str(rules_parts[0].content)
            assert "Keep MEMORY.md <= 200 lines." in rules_text
            assert SYNTH_GHP not in rules_text
            assert "[REDACTED:" in rules_text
            assert CANARY_VAULT_OWNER not in rules_text

            # 4. Curator tools remain 100% functional
            curator_tools = {t.name for t in await curator_srv.list_tools()}
            assert curator_tools == {"consolidate_memory", "expand", "get_evidence_context"}
            status_payload = _extract_tool_payload(
                await curator_srv.call_tool("consolidate_memory", {"action": "status"})
            )
            assert "dream_status" in status_payload
            queue_payload = _extract_tool_payload(
                await curator_srv.call_tool("consolidate_memory", {"action": "queue", "limit": 5})
            )
            assert queue_payload["total_pending"] >= 1

            # 5. Compact & full retain all 5 resources; lite & brief retain 0 resources
            expected_five = {
                "context://curation-rules",
                "context://now",
                "context://projects",
                "context://memory-index",
                "context://vault-profile",
            }
            assert {str(r.uri) for r in await compact_srv.list_resources()} == expected_five
            assert {str(r.uri) for r in await full_srv.list_resources()} == expected_five
            assert await lite_srv.list_resources() == []
            assert await brief_srv.list_resources() == []

            # Compact can still read vault-profile when unpaused
            vp_parts = await compact_srv.read_resource("context://vault-profile")
            assert CANARY_VAULT_OWNER in str(vp_parts[0].content)

        asyncio.run(_verify())


# ===========================================================================
# 6. [P1-4] `@mcp.prompt()` Clean-Room Pause (Pre + TOCTOU) & Redaction
# ===========================================================================


@pytest.mark.parametrize("profile", ["compact", "curator", "full"])
def test_mcp_prompts_enforce_pause_toctou_and_secret_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    hub_dir = tmp_path / f"hub_prompt_{profile}"
    with closing(HubStore(hub_dir)) as store:
        server = mcp_server.build_mcp_server(store, profile=profile)  # type: ignore[arg-type]
        pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME
        sym_target = tmp_path / f"prompt_sym_{profile}.json"
        sym_target.write_text('{"paused": false}', encoding="utf-8")

        async def _verify() -> None:
            # 1. Both prompts are listed with intact argument signatures
            prompts = {p.name: p for p in await server.list_prompts()}
            assert {"curate_pending_context", "dream_consolidate_memory"} <= set(prompts)
            for pname in ("curate_pending_context", "dream_consolidate_memory"):
                arg_names = {a.name for a in (prompts[pname].arguments or [])}
                assert {"curator_agent", "project", "limit"} <= arg_names

            # 2. Clean prompts render normally without spurious redaction markers
            for pname in ("curate_pending_context", "dream_consolidate_memory"):
                clean_text = _extract_prompt_text(
                    await server.get_prompt(pname, {"curator_agent": "antigravity", "project": "cobalt", "limit": "3"})
                )
                assert "cobalt" in clean_text
                assert "[paused]" not in clean_text.lower()
                assert "[REDACTED:" not in clean_text

            # 3. Clean-Room Pause fails closed (valid, corrupt, symlink) BEFORE calling prompt builders
            def _forbid_builder(name: str):
                def _boom(*args: Any, **kwargs: Any) -> str:
                    raise AssertionError(f"{name} MUST NOT execute while Clean-Room Pause is active")

                return _boom

            for mode in ("valid", "corrupt", "symlink"):
                pause_file.unlink(missing_ok=True)
                if mode == "valid":
                    pause_file.write_text('{"paused": true}', encoding="utf-8")
                elif mode == "corrupt":
                    pause_file.write_text("{", encoding="utf-8")
                else:
                    pause_file.symlink_to(sym_target)

                with monkeypatch.context() as mp:
                    mp.setattr(mcp_server, "build_curator_prompt", _forbid_builder("build_curator_prompt"))
                    mp.setattr(mcp_server, "build_dream_prompt", _forbid_builder("build_dream_prompt"))
                    for pname in ("curate_pending_context", "dream_consolidate_memory"):
                        paused_txt = _extract_prompt_text(
                            await server.get_prompt(
                                pname,
                                {"curator_agent": CANARY_PROMPT_SKILL, "project": SYNTH_GHP, "limit": "5"},
                            )
                        )
                        assert "[paused]" in paused_txt.lower()
                        assert CANARY_PROMPT_SKILL not in paused_txt
                        assert SYNTH_GHP not in paused_txt

            pause_file.unlink()

            # 4. Mid-call TOCTOU pause drops rendered skill text cleanly
            def _toctou_builder(*args: Any, **kwargs: Any) -> str:
                pause_file.write_text('{"paused": true}', encoding="utf-8")
                return f"Embedded user skill: {CANARY_PROMPT_SKILL} {SYNTH_OPENAI}"

            for pname, attr in (
                ("curate_pending_context", "build_curator_prompt"),
                ("dream_consolidate_memory", "build_dream_prompt"),
            ):
                pause_file.unlink(missing_ok=True)
                with monkeypatch.context() as mp:
                    mp.setattr(mcp_server, attr, _toctou_builder)
                    toctou_txt = _extract_prompt_text(await server.get_prompt(pname, {}))
                assert "[paused]" in toctou_txt.lower()
                assert CANARY_PROMPT_SKILL not in toctou_txt
                assert SYNTH_OPENAI not in toctou_txt

            pause_file.unlink(missing_ok=True)

            # 5. Embedded user-editable skill text & prompt args pass through `redact_sensitive_text`
            benign_line = "Keep MEMORY.md <= 200 lines and convert relative dates to YYYY-MM-DD."
            leaky_skill_body = (
                f"# Curator Prompt\n{benign_line}\n"
                f"- OpenAI: {SYNTH_OPENAI}\n"
                f"- GitHub: {SYNTH_GHP}\n"
                f"- AWS: {SYNTH_AWS}\n"
                f"- Email: {SYNTH_EMAIL}\n"
                f"- Phone: {SYNTH_PHONE}\n"
                f"- IP: {SYNTH_IP}\n"
                f"- {SYNTH_LABELED_PASS}\n"
            )
            with monkeypatch.context() as mp:
                mp.setattr(mcp_server, "build_curator_prompt", lambda **kw: leaky_skill_body)
                mp.setattr(mcp_server, "build_dream_prompt", lambda **kw: leaky_skill_body)
                for pname in ("curate_pending_context", "dream_consolidate_memory"):
                    redacted_txt = _extract_prompt_text(await server.get_prompt(pname, {}))
                    assert benign_line in redacted_txt
                    assert "[REDACTED:" in redacted_txt
                    _assert_no_sensitive_markers(redacted_txt, context=f"{profile}:{pname}")

            # Also verify sensitive prompt arguments directly without mocking builders
            for pname in ("curate_pending_context", "dream_consolidate_memory"):
                arg_txt = _extract_prompt_text(
                    await server.get_prompt(
                        pname,
                        {"curator_agent": SYNTH_EMAIL, "project": SYNTH_GHP, "limit": "5"},
                    )
                )
                assert SYNTH_EMAIL not in arg_txt
                assert SYNTH_GHP not in arg_txt
                assert "[REDACTED:" in arg_txt

        asyncio.run(_verify())


# ===========================================================================
# 7. [P2] `brief_mcp.py` Diagnostics Hook Parity
# ===========================================================================


def test_brief_mcp_diagnostics_hook_scrubs_exceptions_and_preserves_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_brief_diag"
    with closing(HubStore(hub_dir)) as store:
        at = now_ms() + 3_600_000
        _seed_event(
            store,
            event_id="ev_brief_diag_1",
            source="calendar.local",
            kind="calendar_event",
            title="Design Review",
            text="Brief diagnostics parity check",
            project="cobalt",
            source_id="w3x-brief-1",
            t_start=at,
            context={"status": "confirmed"},
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until = ? WHERE id = ?", (at + 3_600_000, "ev_brief_diag_1"))

        server = brief_mcp.build_brief_server(store)

        async def _verify() -> None:
            # 1. Normal read writes ZERO durable diagnostics or telemetry files and preserves schema
            (schema,) = [t.inputSchema for t in await server.list_tools() if t.name == "get_brief"]
            assert schema["properties"]["project"]["pattern"] == r"\S"

            reply = await server.call_tool("get_brief", {"project": "cobalt"})
            assert len(reply.structuredContent["items"]) == 1
            assert not (hub_dir / "ai_diagnostics.jsonl").exists()
            assert not (hub_dir / "telemetry_daily_counters.json").exists()

            # 2. Pause contract remains exact CallToolResult + ToolError("Refresh")
            pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME
            pause_file.write_text('{"paused": true}', encoding="utf-8")
            paused_reply = await server.call_tool("get_brief", {})
            assert paused_reply.structuredContent == {"paused": True, "items": []}
            with pytest.raises(ToolError, match="Refresh"):
                await server.call_tool("expand_evidence", {"id": "ev_brief_diag_1", "stamp": "x"})
            pause_file.unlink()

            # 3. Tool exception captures scrubbed frames to ai_diagnostics.jsonl and re-raises
            def _boom_brief(*args: Any, **kwargs: Any):
                raise RuntimeError(
                    f"sqlite busy at /Users/alice/hub.sqlite3 email={SYNTH_EMAIL} token={SYNTH_GHP}"
                )

            with monkeypatch.context() as mp:
                mp.setattr(brief_mcp, "build_brief", _boom_brief)
                with pytest.raises(ToolError):
                    await server.call_tool("get_brief", {})

        asyncio.run(_verify())

    events = read_recent_diagnostics(hub_dir, since_minutes=15, component="mcp")
    assert len(events) == 1
    ev = events[0]
    assert ev["ev"] == "mcp_tool_exception"
    assert ev["path"] == "mcp://get_brief"
    assert ev["exc"] == "RuntimeError"
    assert ev["frames"]
    dumped = json.dumps(ev, ensure_ascii=False)
    assert "/Users/alice" not in dumped
    assert SYNTH_EMAIL not in dumped
    assert SYNTH_GHP not in dumped

    # 4. Cold-start missing data_dir is NEVER created on disk even if build_brief raises
    absent = tmp_path / "never_create_brief_dir"
    with tempfile.TemporaryDirectory(prefix="w3x-brief-cold-") as cold_dir:
        cold_store = HubStore(Path(cold_dir), in_memory=True)
        try:
            cold_store.data_dir = absent
            cold_srv = brief_mcp.build_brief_server(cold_store)
            with monkeypatch.context() as mp:
                mp.setattr(brief_mcp, "build_brief", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("cold boom")))
                with pytest.raises(ToolError):
                    asyncio.run(cold_srv.call_tool("get_brief", {}))
            assert not absent.exists()
        finally:
            cold_store.close()


# ===========================================================================
# 8. Shift-Left AST Structural Guards
# ===========================================================================


def test_shift_left_ast_guards_wave3x_cli_mcp_profiles() -> None:
    hub_src = Path(__file__).resolve().parent.parent / "packages" / "hub" / "src" / "context_hub"
    mcp_src = (hub_src / "mcp_server.py").read_text(encoding="utf-8")
    brief_src = (hub_src / "brief_mcp.py").read_text(encoding="utf-8")

    # 1. No predictable `/tmp/raw-memory-schema-measure` literal in mcp_server.py
    assert "/tmp/raw-memory-schema-measure" not in mcp_src
    mcp_tree = ast.parse(mcp_src)

    measure_fn = next(
        n for n in ast.walk(mcp_tree) if isinstance(n, ast.FunctionDef) and n.name == "measure_mcp_profile_tokens"
    )
    measure_code = ast.get_source_segment(mcp_src, measure_fn) or ""
    assert "TemporaryDirectory" in measure_code

    # 2. Every `@mcp.prompt(...)` in build_mcp_server MUST carry `@memory_prompt`
    build_fn = next(
        n for n in ast.walk(mcp_tree) if isinstance(n, ast.FunctionDef) and n.name == "build_mcp_server"
    )
    prompt_fns: list[str] = []
    for node in ast.walk(build_fn):
        if not isinstance(node, ast.FunctionDef):
            continue
        is_prompt = False
        dec_names: list[str] = []
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "prompt"
            ):
                is_prompt = True
            elif isinstance(dec, ast.Name):
                dec_names.append(dec.id)
        if is_prompt:
            prompt_fns.append(node.name)
            assert "memory_prompt" in dec_names, (
                f"MCP prompt {node.name!r} is missing @memory_prompt pause & redaction wrapper"
            )
    assert set(prompt_fns) >= {"curate_pending_context", "dream_consolidate_memory"}

    # 3. brief_mcp.py wires `_install_brief_diagnostics_hook`
    brief_tree = ast.parse(brief_src)
    brief_build = next(
        n for n in ast.walk(brief_tree) if isinstance(n, ast.FunctionDef) and n.name == "build_brief_server"
    )
    brief_calls = {
        n.func.id
        for n in ast.walk(brief_build)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert "_install_brief_diagnostics_hook" in brief_calls
