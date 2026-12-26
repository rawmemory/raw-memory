"""Wave 3W-3 comprehensive regression & adversarial security/performance suite (`#657` / `#660`).

All secret-shaped fixtures are constructed dynamically at runtime (zero raw secret literals).

Covers:
  1. [P0-3] Knowledge Vault security & privacy (`knowledge_vault.py`):
     - `_parse_markdown_overview`: `O_NOFOLLOW` symlink fail-closed, 2 MiB bounded read cap,
       and YAML frontmatter `privacy_tier` parsing (`local_only` / `private` / `restricted` /
       `local_only: true` / nested `privacy.tier` / malformed YAML fail-closed).
     - `recall_for_mcp`: complete exclusion of non-shareable vault pages (from `hits`,
       `top_topics`, `total_pages`, local MCP `execute_recall`, and cloud `_cloud_recall_knowledge_vault`)
       plus `redact_sensitive_text()` / `detect_outbound_sensitive()` scrubbing across `title`,
       `summary`, `bullets`, and truncation boundaries.
     - `open_vault_file`: strict regular-file `O_NOFOLLOW` + `{.md, .markdown, .txt}` extension
       allowlist blocking `.command`, `.app` bundles, `.scpt`, `.sh`, `.plist`, `.dmg`, hidden
       files, directories, and symlinks across both primary vault and `@ext/*` mounts.
     - `_resolve_vault_root`, `update_config`, `init_vault_skeleton`, `_resolve_mounted_extra_vaults`:
       symlink-root rejection and sensitive directory blocklist (`/`, `/System`, `/etc`, `/var`,
       `/private`, `$HOME`, `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.config`, `~/.kube`, `data_dir`,
       `.app` bundles) while preserving valid subdirs under `$HOME` and `/tmp` / pytest `tmp_path`.
     - `stage_context_to_vault`: title secret/PII redaction before frontmatter, filename slug,
       H1 heading, staged registry, and return payload.
     - `trigger_vault_agent`: fail-closed on pre-existing symlinked control files and symlinked
       staging/target files + full bounded 64 KiB `O_NOFOLLOW` privacy scan beyond 1,200 chars.
  2. [P1-1] SQL index alignment & `_inspect_storage` TTL cache (`knowledge_cards.py`, `knowledge_vault.py`):
     - `_load_hub_events_for_session`: `idx_raw_source_session` EQP with ZERO `TEMP B-TREE`,
       multi-source indexed lookup, bounded legacy `$.meta.session_id` / `$.session_id` fallback,
       and strict privacy/expiry filtering.
     - `list_candidate_contexts`: `idx_raw_source_time` EQP with ZERO `TEMP B-TREE` for browser
       candidates (including 720h lookback and 24h long-lived tab buffer).
     - `_inspect_storage`: TTL cache avoids spawning synchronous `git` subprocesses on polls,
       hardens git calls with `-c core.hooksPath=/dev/null -c core.fsmonitor=false --no-optional-locks`,
       and invalidates on git mtime changes or vault writes.
  3. [P2-2] Archive path traversal & Git hooks guard (`knowledge_cards.py`):
     - `_write_markdown_archive`: rejects `..` escape, absolute paths, hidden/non-md targets,
       symlinked subdirs/targets, and poisoned `archive_subdir`.
     - `_git_commit_archive`: passes `-c core.hooksPath=/dev/null -c core.fsmonitor=false --no-verify`
       so poisoned `.git/hooks/*` and `.git/config` `core.hooksPath` NEVER execute.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import context_hub.knowledge_vault as kv_mod
from context_eval.workbench import create_workbench_app
from context_hub import mcp_server, remote_mcp
from context_hub.knowledge_cards import (
    KnowledgeCardStore,
    _resolve_safe_archive_dir,
    save_knowledge_config,
)
from context_hub.knowledge_vault import (
    KnowledgeVaultManager,
    _inspect_storage,
    _parse_markdown_overview,
    _resolve_vault_root,
    invalidate_storage_inspect_cache,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

# ---------------------------------------------------------------------------
# Dynamic synthetic credential builders (ZERO static secret literals in source)
# ---------------------------------------------------------------------------


def _synth_openai_key(tag: str = "W3WVaultTest") -> str:
    return "-".join(["sk", "proj", tag + "X" * 24])


def _synth_anthropic_key(tag: str = "W3WAnthropic") -> str:
    return "-".join(["sk", "ant", "api03", tag + "Y" * 22])


def _synth_github_token(tag: str = "W3WGithubTok") -> str:
    return "_".join(["ghp", tag + "Z" * 24])


def _synth_pem_key() -> str:
    dashes = "-" * 5
    hdr = f"{dashes}BEGIN RSA PRIVATE KEY{dashes}"
    ftr = f"{dashes}END RSA PRIVATE KEY{dashes}"
    b64 = base64.b64encode(b"synthetic-w3w-rsa-private-key-material-0123456789" * 4).decode("ascii")
    return f"{hdr}\n{b64[:64]}\n{b64[64:128]}\n{ftr}"


def _synth_email() -> str:
    return "@".join(["founder.w3w", "private-corp.example"])


def _synth_phone() -> str:
    return "".join(["138", "0013", "9988"])


def _ev(
    *,
    source: str,
    connector: str,
    source_id: str,
    kind: str,
    t_start: int,
    t_end: int | None = None,
    actor: str = "self",
    title: str = "",
    body_text: str = "",
    project: str | None = None,
    context: dict[str, Any] | None = None,
    tier: str = "shareable",
) -> RawEventIn:
    ctx = dict(context or {})
    if project:
        ctx["project"] = project
    return RawEventIn(
        source=source,
        kind=kind,
        t_start=t_start,
        t_end=t_end if t_end is not None else t_start,
        actor=actor,
        content={"title": title, "text": body_text},
        context=ctx,
        provenance=Provenance(connector=connector, source_id=source_id),
        privacy=Privacy(tier=tier),
    )


# ===========================================================================
# 1. [P0-3A] `_parse_markdown_overview` & `recall_for_mcp` Privacy & Redaction
# ===========================================================================


def test_p0_3_parse_markdown_overview_nofollow_size_cap_and_frontmatter_tiers(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    concepts = vault / "wiki" / "concepts"
    concepts.mkdir(parents=True)

    # 1. Frontmatter privacy_tier variants (all non-shareable variants + default shareable)
    cases = [
        ("default.md", "# Default Note\n\n> Public summary.\n", "shareable"),
        ("explicit-share.md", "---\nprivacy_tier: shareable\n---\n# Explicit\n", "shareable"),
        ("lo-direct.md", "---\nprivacy_tier: local_only\n---\n# Local Only\n", "local_only"),
        ("lo-hyphen.md", "---\nprivacy_tier: 'Local-Only'\n---\n# Hyphen\n", "local_only"),
        ("private-tier.md", "---\nprivacy_tier: private\n---\n# Private\n", "private"),
        ("restricted-tier.md", "---\nprivacy_tier: restricted\n---\n# Restricted\n", "restricted"),
        ("bool-flag.md", "---\nlocal_only: true\n---\n# Bool Flag\n", "local_only"),
        ("nested-priv.md", "---\nprivacy:\n  tier: private\n---\n# Nested\n", "private"),
        (
            "malformed-yaml-lo.md",
            "---\ntitle: Broken: Colon: Here\nprivacy_tier: local_only\n---\n# Malformed\n",
            "local_only",
        ),
    ]
    for fname, body, expected_tier in cases:
        fp = concepts / fname
        fp.write_text(body, encoding="utf-8")
        ov = _parse_markdown_overview(fp, vault, "concept")
        assert ov["privacy_tier"] == expected_tier, f"{fname} got {ov['privacy_tier']!r}"

    # 2. Symlink MUST fail closed via O_NOFOLLOW (zero external content leaked, marked local_only)
    outside = tmp_path / "outside_secret.md"
    outside.write_text("# OUTSIDE_LEAK_TITLE\n\n> OUTSIDE_LEAK_SUMMARY\n", encoding="utf-8")
    sym = concepts / "sym-leak.md"
    sym.symlink_to(outside)
    ov_sym = _parse_markdown_overview(sym, vault, "concept")
    assert ov_sym["privacy_tier"] == "local_only"
    assert "OUTSIDE_LEAK_TITLE" not in ov_sym["title"]
    assert "OUTSIDE_LEAK_SUMMARY" not in ov_sym["summary"]

    # 3. Oversized (> 2 MiB) markdown file MUST be read bounded to <= 2 MiB
    oversized = concepts / "huge-3mb.md"
    tail_sentinel = "TAIL_BEYOND_2MB_MUST_NOT_BE_READ_999"
    oversized.write_text("# Huge Doc\n\n> Summary line.\n\n" + ("A" * (2_600_000)) + tail_sentinel, encoding="utf-8")
    ov_huge = _parse_markdown_overview(oversized, vault, "concept")
    assert ov_huge["title"] == "Huge Doc"
    assert ov_huge["char_count"] <= kv_mod._MAX_VAULT_MARKDOWN_READ_BYTES
    assert tail_sentinel not in ov_huge["summary"]


def test_p0_3_recall_for_mcp_skips_non_shareable_and_redacts_secrets_everywhere(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    vault_dir = tmp_path / "vault"
    store = HubStore(hub_dir)
    try:
        vm = KnowledgeVaultManager(hub_dir, hub_store=store)
        vm.init_vault_skeleton(str(vault_dir))

        openai_k = _synth_openai_key()
        anth_k = _synth_anthropic_key()
        gh_tok = _synth_github_token()
        pem_k = _synth_pem_key()
        email = _synth_email()
        phone = _synth_phone()

        # Non-shareable pages (local_only / private / restricted) MUST NEVER surface
        (vault_dir / "wiki" / "maps" / "secret-roadmap.md").write_text(
            "---\nprivacy_tier: local_only\n---\n"
            "# Cobalt Secret Roadmap\n\n> Contains CONFIDENTIAL_LOCAL_ONLY_TOKEN_ALPHA.\n",
            encoding="utf-8",
        )
        (vault_dir / "wiki" / "concepts" / "private-tax.md").write_text(
            "---\nprivacy_tier: private\n---\n"
            "# Cobalt Private Tax Ledger\n\n> CONFIDENTIAL_PRIVATE_TAX_LEDGER.\n",
            encoding="utf-8",
        )
        (vault_dir / "wiki" / "concepts" / "restricted-hr.md").write_text(
            "---\nprivacy_tier: restricted\n---\n"
            "# Cobalt Restricted HR\n\n> CONFIDENTIAL_RESTRICTED_HR_RECORD.\n",
            encoding="utf-8",
        )

        # Shareable page whose title, summary (including >210-char boundary!), and bullets contain secrets/PII
        padding = "Cobalt production deployment notes for distributed cache orchestration and edge routing. " * 2
        (vault_dir / "wiki" / "concepts" / "cobalt-deploy.md").write_text(
            f"# Cobalt Deploy Guide {openai_k}\n\n"
            f"> {padding}token={anth_k} contact {email} mobile {phone} ip 192.168.10.42\n\n"
            "## 核心要点\n"
            f"- Rotate GitHub token {gh_tok} via vault\n"
            f"- Never commit key {pem_k.splitlines()[0]} {pem_k.splitlines()[1]}\n",
            encoding="utf-8",
        )

        # 1. Empty query (`top_topics` mode): excludes all 3 non-shareable pages AND redacts title secret
        res_empty = vm.recall_for_mcp(None)
        assert res_empty is not None
        assert res_empty["total_pages"] == 1
        dumped_empty = json.dumps(res_empty, ensure_ascii=False)
        for forbidden in (
            "Cobalt Secret Roadmap",
            "Cobalt Private Tax",
            "Cobalt Restricted HR",
            openai_k,
            openai_k[:16],
        ):
            assert forbidden not in dumped_empty

        # 2. Query matching non-shareable pages MUST NOT return them
        res_lo = vm.recall_for_mcp("CONFIDENTIAL_LOCAL_ONLY_TOKEN_ALPHA")
        assert res_lo is None
        res_priv = vm.recall_for_mcp("Private Tax Ledger")
        assert res_priv is None

        # 3. Query matching shareable page returns hit with EVERY secret/PII redacted (zero raw leakage)
        res_hit = vm.recall_for_mcp("Cobalt Deploy")
        assert res_hit is not None
        assert res_hit["total_pages"] == 1
        assert len(res_hit["hits"]) == 1
        hit = res_hit["hits"][0]
        assert hit["rel_path"] == "wiki/concepts/cobalt-deploy.md"
        dumped_hit = json.dumps(hit, ensure_ascii=False)
        for secret in (openai_k, openai_k[:18], anth_k, anth_k[:18], gh_tok, gh_tok[:18], email, phone, "192.168.10.42", "BEGIN RSA PRIVATE KEY"):
            assert secret not in dumped_hit, f"Leaked sensitive fragment {secret!r} in {dumped_hit}"
        assert "[REDACTED:" in hit["title"]

        # 4. Querying directly for a raw secret MUST NOT oracle-match or leak it
        assert vm.recall_for_mcp(openai_k) is None
        assert vm.recall_for_mcp(gh_tok) is None

        # 5. End-to-end local MCP `execute_recall` AND Cloud Remote MCP `_cloud_recall_knowledge_vault`
        local_mcp_res = mcp_server.execute_recall(store, query="Cobalt Deploy", scope="auto", max_tokens=1200)
        dumped_local = json.dumps(local_mcp_res.get("knowledge_vault") or {}, ensure_ascii=False)
        for secret in (openai_k, anth_k, gh_tok, email, phone, "Cobalt Secret Roadmap", "CONFIDENTIAL_LOCAL_ONLY"):
            assert secret not in dumped_local

        cloud_res = remote_mcp._cloud_recall_knowledge_vault(hub_dir, store, query="Cobalt Deploy", limit=4)
        assert cloud_res is not None
        dumped_cloud = json.dumps(cloud_res, ensure_ascii=False)
        for secret in (openai_k, anth_k, gh_tok, email, phone, "Cobalt Secret Roadmap", "CONFIDENTIAL_LOCAL_ONLY"):
            assert secret not in dumped_cloud
    finally:
        store.close()


# ===========================================================================
# 2. [P0-3B] `open_vault_file` Arbitrary File Launch & Symlink Blocking
# ===========================================================================


def test_p0_3_open_vault_file_blocks_executables_bundles_hidden_and_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_open"
    vault_dir = tmp_path / "vault_open"
    ext_dir = tmp_path / "ext_open"
    HubStore(hub_dir)
    vm = KnowledgeVaultManager(hub_dir)
    vm.init_vault_skeleton(str(vault_dir))
    ext_dir.mkdir()
    vm.update_config({"vault_path": str(vault_dir), "extra_note_paths": [str(ext_dir)]})

    # Legitimate openable text files
    (vault_dir / "note.md").write_text("# Safe MD\n", encoding="utf-8")
    (vault_dir / "doc.markdown").write_text("# Safe Markdown\n", encoding="utf-8")
    (vault_dir / "readme.txt").write_text("Plain text\n", encoding="utf-8")
    (ext_dir / "ext-note.md").write_text("# External Note\n", encoding="utf-8")

    # Dangerous files & directories inside primary and attached vaults
    for bad_name in ("pwn.command", "evil.scpt", "run.sh", "agent.plist", "installer.dmg", "script.py", ".env", ".secret.md"):
        (vault_dir / bad_name).write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
    (vault_dir / "Malicious.app").mkdir()
    (vault_dir / "Malicious.app" / "Contents").mkdir()
    (vault_dir / "dir_as_md.md").mkdir()
    (ext_dir / "ext_pwn.command").write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")

    # Symlink attacks: outside target, internal executable, internal markdown, and symlinked subdir
    outside_md = tmp_path / "outside.md"
    outside_md.write_text("# Outside\n", encoding="utf-8")
    (vault_dir / "sym-outside.md").symlink_to(outside_md)
    (vault_dir / "sym-cmd.md").symlink_to(vault_dir / "pwn.command")
    (vault_dir / "sym-internal.md").symlink_to(vault_dir / "note.md")
    real_sub = tmp_path / "outside_dir"
    real_sub.mkdir()
    (real_sub / "sneaky.md").write_text("# Sneaky\n", encoding="utf-8")
    (vault_dir / "symdir").symlink_to(real_sub)
    (ext_dir / "ext-sym.md").symlink_to(ext_dir / "ext-note.md")

    popen_calls: list[list[str]] = []
    monkeypatch.setattr(kv_mod.sys, "platform", "darwin")
    monkeypatch.setattr(kv_mod.subprocess, "Popen", lambda cmd, **kw: popen_calls.append(list(cmd)))

    # 1. Valid `.md`, `.markdown`, `.txt`, attached `.md`, and vault root (`""`) succeed
    for ok_rel in ("", "note.md", "doc.markdown", "readme.txt", "@ext/ext-0/ext-note.md"):
        res = vm.open_vault_file(rel_path=ok_rel, mode="default")
        assert res["ok"] is True
    assert len(popen_calls) == 5
    popen_calls.clear()

    # 2. ALL dangerous extensions, bundles, directories, hidden files, and symlinks MUST raise ValueError (HTTP 400)
    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))
    blocked_paths = [
        "pwn.command",
        "Malicious.app",
        "evil.scpt",
        "run.sh",
        "agent.plist",
        "installer.dmg",
        "script.py",
        ".env",
        ".secret.md",
        "wiki",
        "dir_as_md.md",
        "sym-outside.md",
        "sym-cmd.md",
        "sym-internal.md",
        "symdir/sneaky.md",
        "../outside.md",
        "@ext/ext-0/ext_pwn.command",
        "@ext/ext-0/ext-sym.md",
    ]
    for bad_rel in blocked_paths:
        for mode in ("default", "reveal"):
            with pytest.raises(ValueError, match=r".+"):
                vm.open_vault_file(rel_path=bad_rel, mode=mode)
        r = client.post("/api/v1/knowledge/vault/open", json={"rel_path": bad_rel, "mode": "default"})
        assert r.status_code == 400, f"Expected HTTP 400 for {bad_rel}, got {r.status_code}"

    # ZERO subprocess launches occurred for any blocked path
    assert popen_calls == []

    # 3. Missing allowlisted `.md` file returns FileNotFoundError (HTTP 404)
    with pytest.raises(FileNotFoundError):
        vm.open_vault_file(rel_path="does-not-exist.md", mode="default")
    assert client.post("/api/v1/knowledge/vault/open", json={"rel_path": "does-not-exist.md"}).status_code == 404


# ===========================================================================
# 3. [P0-3C] `_resolve_vault_root` Sensitive Directory Blocklist & Symlinks
# ===========================================================================


def test_p0_3_resolve_vault_root_blocks_symlinks_and_sensitive_dirs_while_preserving_valid_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_root_guard"
    HubStore(hub_dir)
    vm = KnowledgeVaultManager(hub_dir)

    # Create a fake HOME inside tmp_path so we can test sensitive ~/.ssh etc. cleanly without touching real $HOME
    fake_home = tmp_path / "fake_home"
    for sub in (
        ".ssh",
        ".gnupg",
        ".aws",
        ".config",
        ".kube",
        "Documents/MyVault",
        "Library/Keychains",
        "Library/Mobile Documents/iCloud~md~obsidian/Documents/ObsVault",
    ):
        (fake_home / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # 1. Blocked system, sensitive user, data_dir, bundle, and symlink roots
    real_vault = tmp_path / "real_vault"
    real_vault.mkdir()
    sym_vault = tmp_path / "sym_vault"
    sym_vault.symlink_to(real_vault)
    sym_parent_child = sym_vault / "nested"
    sym_parent_child.mkdir()
    app_bundle = tmp_path / "Sneaky.app"
    app_bundle.mkdir()
    secret_vault_dir = tmp_path / "encrypted_secret_vault"
    secret_vault_dir.mkdir()
    (secret_vault_dir / "vault.sqlite3").write_text("", encoding="utf-8")

    blocked_roots = [
        Path("/"),
        Path("/System"),
        Path("/etc"),
        Path("/var"),
        Path("/private"),
        fake_home,
        fake_home / ".ssh",
        fake_home / ".gnupg",
        fake_home / ".aws",
        fake_home / ".config",
        fake_home / ".kube",
        fake_home / "Library",
        fake_home / "Library" / "Keychains",
        hub_dir,
        hub_dir.parent,  # ancestor containing data_dir
        secret_vault_dir,
        app_bundle,
        sym_vault,
        sym_parent_child,
    ]
    for bad_root in blocked_roots:
        if not bad_root.exists():
            continue
        assert _resolve_vault_root(str(bad_root), data_dir=hub_dir) is None, f"Should block {bad_root}"
        with pytest.raises(ValueError):
            vm.update_config({"vault_path": str(bad_root)})
        with pytest.raises(ValueError):
            vm.init_vault_skeleton(str(bad_root))

    # Symlink pointing to sensitive ~/.ssh in extra_note_paths MUST also be blocked
    sym_to_ssh = tmp_path / "sym_to_ssh"
    sym_to_ssh.symlink_to(fake_home / ".ssh")
    with pytest.raises(ValueError):
        vm.update_config({"vault_path": str(real_vault), "extra_note_paths": [str(sym_to_ssh)]})

    # 2. Valid subdirectories under fake $HOME (Documents, iCloud Obsidian) and tmp_path MUST remain allowed
    for good_root in (
        real_vault,
        fake_home / "Documents" / "MyVault",
        fake_home / "Library" / "Mobile Documents" / "iCloud~md~obsidian" / "Documents" / "ObsVault",
    ):
        resolved = _resolve_vault_root(str(good_root), data_dir=hub_dir)
        assert resolved == good_root.resolve(), f"Should allow valid subdir {good_root}"
        cfg = vm.update_config({"vault_path": str(good_root)})
        assert cfg["vault_path"] == str(good_root.resolve())


# ===========================================================================
# 4. [P0-3D & P0-3E] `stage_context_to_vault` Title Redaction & `trigger_vault_agent` Hardening
# ===========================================================================


def test_p0_3_stage_context_to_vault_redacts_title_before_frontmatter_slug_and_h1(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_stage"
    vault_dir = tmp_path / "vault_stage"
    store = HubStore(hub_dir)
    try:
        secret_key = _synth_openai_key("StageTitleKey")
        email = _synth_email()
        base = now_ms() - 45 * 60_000
        ev = store.ingest_event(
            _ev(
                source="browser",
                connector="browser_ext",
                source_id="stage_title_1",
                kind="page_visit",
                t_start=base,
                t_end=base + 30_000,
                title=f"Rotate {secret_key} for {email} architecture",
                body_text="Detailed architectural notes on secret rotation and zero-trust vault isolation. " * 12,
            )
        )
        # Note: RawEventIn with a raw API key in title auto-escalates to local_only via privacy firewall;
        # simulate a shareable record whose title still carries an email / labeled key or post-escalation bypass
        # by verifying a shareable row whose title directly holds a sensitive token in hub DB.
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET privacy_tier = 'shareable' WHERE id = ?", (ev["event"]["id"],))

        vm = KnowledgeVaultManager(hub_dir, hub_store=store)
        vm.init_vault_skeleton(str(vault_dir))
        staged = vm.stage_context_to_vault(raw_id=str(ev["event"]["id"]))
        assert staged["ok"] is True
        assert secret_key not in staged["title"]
        assert secret_key[:18] not in staged["rel_path"]
        assert email not in staged["title"]
        assert email not in staged["rel_path"]

        staged_fp = vault_dir / staged["rel_path"]
        content = staged_fp.read_text(encoding="utf-8")
        assert secret_key not in content
        assert secret_key[:18] not in content
        assert email not in content
        assert "[REDACTED:" in content

        staged_registry = (hub_dir / "vault_staged_sources.json").read_text(encoding="utf-8")
        assert secret_key not in staged_registry
        assert email not in staged_registry
    finally:
        store.close()


def test_p0_3_trigger_vault_agent_fails_closed_on_symlinks_and_scans_beyond_1200_chars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_trig"
    vault_dir = tmp_path / "vault_trig"
    vm = KnowledgeVaultManager(hub_dir)
    vm.init_vault_skeleton(str(vault_dir))
    vm.update_config({"runner_mode": "agy", "daily_llm_budget": 10})

    cli_invocations: list[list[str]] = []
    monkeypatch.setattr(
        kv_mod,
        "detect_dream_runners",
        lambda _root, config=None: {
            "runners": [{"kind": "agy", "tier": "cli", "ready": True, "executable": "/usr/local/bin/agy"}],
        },
    )
    monkeypatch.setattr(
        kv_mod,
        "_run_subprocess_with_pgkill",
        lambda argv, **_kw: (cli_invocations.append(list(argv)) or (0, '{"ok": true}', "", False)),
    )

    # 1. `privacy_tier: local_only` placed at offset ~4,000 chars (well beyond legacy 1,200-char slice!)
    long_fm_padding = "\n".join(f"  - ev_01PADDING{i:018d}" for i in range(90))
    assert len(long_fm_padding) > 2500
    deep_lo = vault_dir / "raw" / "rawmemory" / "deep-local-only.md"
    deep_lo.write_text(
        f"---\ntitle: Deep Frontmatter\nevidence_ids:\n{long_fm_padding}\nprivacy_tier: local_only\n---\n# Secret\n",
        encoding="utf-8",
    )
    res_deep_auto = vm.trigger_vault_agent(action="ingest", trigger_source="manual")
    assert res_deep_auto["ok"] is False and res_deep_auto["error"] == "privacy_blocked"
    res_deep_target = vm.trigger_vault_agent(
        action="ingest",
        target_paths=["raw/rawmemory/deep-local-only.md"],
        trigger_source="manual",
    )
    assert res_deep_target["ok"] is False and res_deep_target["error"] == "privacy_blocked"
    deep_lo.unlink()

    # 2. Symlinked staging file in `raw/rawmemory/` MUST fail CLOSED (previously returned False!)
    outside_benign = tmp_path / "outside_benign.md"
    outside_benign.write_text("# Benign Outside\n", encoding="utf-8")
    sym_staged = vault_dir / "raw" / "rawmemory" / "sym-staged.md"
    sym_staged.symlink_to(outside_benign)
    res_sym_auto = vm.trigger_vault_agent(action="ingest", trigger_source="manual")
    assert res_sym_auto["ok"] is False and res_sym_auto["error"] == "privacy_blocked"
    assert res_sym_auto.get("reason") == "symlink_blocked"
    res_sym_target = vm.trigger_vault_agent(
        action="ingest",
        target_paths=["raw/rawmemory/sym-staged.md"],
        trigger_source="manual",
    )
    assert res_sym_target["ok"] is False and res_sym_target["error"] == "privacy_blocked"
    sym_staged.unlink()

    # 3. Symlinked target_path pointing to an internal vault file MUST also fail CLOSED
    (vault_dir / "Clippings").mkdir(exist_ok=True)
    real_clip = vault_dir / "Clippings" / "real.md"
    real_clip.write_text("# Real Clipping\n", encoding="utf-8")
    sym_clip = vault_dir / "Clippings" / "alias.md"
    sym_clip.symlink_to(real_clip)
    res_sym_clip = vm.trigger_vault_agent(
        action="ingest",
        target_paths=["Clippings/alias.md"],
        trigger_source="manual",
    )
    assert res_sym_clip["ok"] is False and res_sym_clip["error"] == "privacy_blocked"
    sym_clip.unlink()

    # 4. Pre-existing symlinked control file (`AGENTS.md`) MUST fail CLOSED before CLI runs
    agents_md = vault_dir / "AGENTS.md"
    orig_agents = agents_md.read_text(encoding="utf-8")
    agents_md.unlink()
    agents_md.symlink_to(outside_benign)
    res_sym_ctrl = vm.trigger_vault_agent(action="ingest", trigger_source="manual")
    assert res_sym_ctrl["ok"] is False and res_sym_ctrl["error"] == "control_file_tampered"
    assert "AGENTS.md" in (res_sym_ctrl.get("control_files_tampered") or [])

    # Restore clean AGENTS.md -> verify ZERO CLI invocations happened during all adversarial blocks
    assert cli_invocations == []
    agents_md.unlink()
    agents_md.write_text(orig_agents, encoding="utf-8")


# ===========================================================================
# 5. [P1-1] Indexed Session & Browser Queries + `_inspect_storage` TTL Cache
# ===========================================================================


def test_p1_1_load_hub_events_for_session_uses_session_index_and_handles_all_paths(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        base = now_ms() - 60 * 60_000
        # Seed ai_chat session via standard $.context.session_id
        for idx in range(3):
            store.ingest_event(
                _ev(
                    source="ai_chat",
                    connector="claude_code",
                    source_id=f"s_ai_{idx}",
                    kind="turn",
                    t_start=base + idx * 10_000,
                    t_end=base + idx * 10_000 + 5_000,
                    title="Indexed Session Architecture",
                    body_text=f"Turn {idx + 1}: verify idx_raw_source_session hits with zero temp b-tree.",
                    context={"session_id": "sess_w3w_idx_1", "provider": "claude", "turn_index": idx + 1, "role": "user"},
                )
            )
        # Seed a local_only event and an expired event in the same session (must be excluded when allow_local_only=False)
        store.ingest_event(
            _ev(
                source="ai_chat",
                connector="claude_code",
                source_id="s_ai_lo",
                kind="turn",
                t_start=base + 40_000,
                t_end=base + 45_000,
                body_text="LOCAL_ONLY_TURN_MUST_NOT_LOAD",
                context={"session_id": "sess_w3w_idx_1", "provider": "claude", "role": "user"},
                tier="local_only",
            )
        )
        exp_res = store.ingest_event(
            _ev(
                source="ai_chat",
                connector="claude_code",
                source_id="s_ai_exp",
                kind="turn",
                t_start=base + 50_000,
                t_end=base + 55_000,
                body_text="EXPIRED_TURN_MUST_NOT_LOAD",
                context={"session_id": "sess_w3w_idx_1", "provider": "claude", "role": "user"},
            )
        )
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET valid_until = ? WHERE id = ?",
                (base, exp_res["event"]["id"]),
            )

        # Seed non-ai_chat session via $.context.session_id
        store.ingest_event(
            _ev(
                source="im.local",
                connector="local_im",
                source_id="s_im_1",
                kind="message",
                t_start=base + 60_000,
                t_end=base + 65_000,
                title="Design Sync",
                body_text="Non-ai_chat indexed session message body for cross-source verification.",
                context={"session_id": "sess_im_indexed_2"},
            )
        )

        # Seed legacy $.meta.session_id event (no $.context.session_id)
        legacy = store.ingest_event(
            _ev(
                source="ai_chat",
                connector="claude_code",
                source_id="s_legacy_1",
                kind="turn",
                t_start=base + 70_000,
                t_end=base + 75_000,
                title="Legacy Meta Session",
                body_text="Legacy session layout stored under meta.session_id.",
                context={"provider": "claude", "role": "user"},
            )
        )
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET event_json = json_set(event_json, '$.meta.session_id', ?) WHERE id = ?",
                ("sess_legacy_meta_3", legacy["event"]["id"]),
            )

        kstore = KnowledgeCardStore(tmp_path, hub_store=store)
        conn = kstore._connect_hub_ro()
        assert conn is not None
        try:
            # 1. Verify SQLite EQP uses idx_raw_source_session with ZERO TEMP B-TREE
            eqp = [
                str(r["detail"])
                for r in conn.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT id, source, kind, actor, project, privacy_tier,
                              t_start, t_end, valid_until, title, body_text,
                              body_blob_sha256, body_char_len, event_json, episode_id
                       FROM raw_events
                       WHERE source = 'ai_chat'
                         AND json_extract(event_json, '$.context.session_id') = ?
                         AND deleted = 0
                         AND (valid_until IS NULL OR valid_until > ?)
                         AND +privacy_tier != 'local_only'
                       ORDER BY t_end ASC
                       LIMIT 260""",
                    ("sess_w3w_idx_1", now_ms()),
                ).fetchall()
            ]
            assert any("idx_raw_source_session" in d for d in eqp), eqp
            assert not any("TEMP B-TREE" in d.upper() for d in eqp), eqp

            # 2. Primary ai_chat path loads only shareable non-expired rows in chronological order
            meta1, evs1 = kstore._load_hub_events_for_session(conn, "sess_w3w_idx_1", allow_local_only=False)
            assert meta1 is not None
            assert len(evs1) == 3
            assert [e["t_start"] for e in evs1] == sorted(e["t_start"] for e in evs1)
            assert all("LOCAL_ONLY" not in e["body_text"] and "EXPIRED" not in e["body_text"] for e in evs1)

            # 3. Non-ai_chat source path via skip-scan + idx_raw_source_session
            meta2, evs2 = kstore._load_hub_events_for_session(conn, "sess_im_indexed_2", allow_local_only=False)
            assert meta2 is not None and meta2["primary_source"] == "im.local"
            assert len(evs2) == 1

            # 4. Legacy $.meta.session_id bounded fallback still resolves cleanly
            meta3, evs3 = kstore._load_hub_events_for_session(conn, "sess_legacy_meta_3", allow_local_only=False)
            assert meta3 is not None and len(evs3) == 1
        finally:
            conn.close()
    finally:
        store.close()


def test_p1_1_browser_candidate_query_uses_source_time_index_and_handles_long_tabs(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        now = now_ms()
        since_48 = now - 48 * 3_600_000
        long_text = "Deep distributed systems reading article covering storage engines and WAL recovery. " * 15

        # Long-lived browser tab that started 2 hours BEFORE lookback cutoff but ended inside window!
        tab_long = store.ingest_event(
            _ev(
                source="browser",
                connector="browser_ext",
                source_id="br_long_tab",
                kind="page_visit",
                t_start=since_48 - 2 * 3_600_000,
                t_end=since_48 + 30 * 60_000,
                title="Long-Lived Tab Spec Analysis",
                body_text=long_text,
            )
        )
        # Recent browser read inside window
        tab_recent = store.ingest_event(
            _ev(
                source="browser",
                connector="browser_ext",
                source_id="br_recent_tab",
                kind="page_visit",
                t_start=now - 30 * 60_000,
                t_end=now - 25 * 60_000,
                title="Recent SQLite Index Tuning Guide",
                body_text=long_text,
            )
        )

        kstore = KnowledgeCardStore(tmp_path, hub_store=store)
        conn = kstore._connect_hub_ro()
        assert conn is not None
        try:
            since_720 = now - 720 * 3_600_000
            eqp = [
                str(r["detail"])
                for r in conn.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT id, episode_id, t_start, t_end, project, privacy_tier, title,
                              COALESCE(body_char_len, length(body_text)) AS blen
                       FROM raw_events
                       WHERE source = 'browser'
                         AND deleted = 0
                         AND t_start >= ?
                         AND (valid_until IS NULL OR valid_until > ?)
                         AND t_end >= ?
                         AND COALESCE(body_char_len, length(body_text)) >= 500
                         AND +privacy_tier != 'local_only'
                       ORDER BY t_start DESC
                       LIMIT 40""",
                    (since_720 - 86_400_000, now, since_720),
                ).fetchall()
            ]
            assert any("idx_raw_source_time" in d and "t_start>?" in d for d in eqp), eqp
            assert not any("TEMP B-TREE" in d.upper() for d in eqp), eqp
        finally:
            conn.close()

        cands = kstore.list_candidate_contexts(limit=20, lookback_hours=48, for_auto_scan=False)
        keys = [c["source_key"] for c in cands]
        assert f"web:{tab_recent['event']['id']}" in keys
        assert f"web:{tab_long['event']['id']}" in keys
    finally:
        store.close()


def test_p1_1_inspect_storage_ttl_cache_hardens_git_and_invalidates_on_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_bin = shutil.which("git")
    assert git_bin, "git binary required for storage inspect test"

    vault = tmp_path / "git_vault"
    vault.mkdir()
    subprocess.run([git_bin, "init", "-q"], cwd=str(vault), check=True)
    subprocess.run([git_bin, "config", "user.email", "test@local.invalid"], cwd=str(vault), check=True)
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=str(vault), check=True)
    (vault / "note.md").write_text("# Init\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "note.md"], cwd=str(vault), check=True)
    subprocess.run([git_bin, "commit", "-q", "-m", "init"], cwd=str(vault), check=True)

    invalidate_storage_inspect_cache()
    orig_run = kv_mod.subprocess.run
    seen_cmds: list[list[str]] = []

    def _spy_run(cmd: list[str], *args: Any, **kwargs: Any):
        seen_cmds.append(list(cmd))
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(kv_mod.subprocess, "run", _spy_run)

    # 1. First call spawns 3 hardened git commands (`core.hooksPath=/dev/null`, `core.fsmonitor=false`, `--no-optional-locks`)
    st1 = _inspect_storage(vault)
    assert st1["storage_type"] == "git"
    assert len(seen_cmds) == 3
    for cmd in seen_cmds:
        assert "-c" in cmd and "core.hooksPath=/dev/null" in cmd
        assert "core.fsmonitor=false" in cmd
    assert any("--no-optional-locks" in cmd for cmd in seen_cmds)

    # 2. Second immediate call hits TTL cache -> ZERO git subprocesses spawned!
    seen_cmds.clear()
    st2 = _inspect_storage(vault)
    assert st2 == st1
    assert seen_cmds == []

    # 3. Explicit invalidation refreshes cleanly
    invalidate_storage_inspect_cache(vault)
    _inspect_storage(vault)
    assert len(seen_cmds) == 3

    # 4. Mutating `.git/index` mtime invalidates key even before TTL expiry
    seen_cmds.clear()
    idx_file = vault / ".git" / "index"
    cur_st = idx_file.stat()
    os.utime(idx_file, ns=(cur_st.st_atime_ns, cur_st.st_mtime_ns + 5_000_000_000))
    _inspect_storage(vault)
    assert len(seen_cmds) == 3


# ===========================================================================
# 6. [P2-2] `_write_markdown_archive` Traversal Guard & `_git_commit_archive` Hooks Guard
# ===========================================================================


def test_p2_2_write_markdown_archive_blocks_traversal_and_symlinks(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_arch"
    store = HubStore(hub_dir)
    try:
        base = now_ms() - 40 * 60_000
        ev = store.ingest_event(
            _ev(
                source="voice",
                connector="watch_audio",
                source_id="arch_v1",
                kind="transcript",
                t_start=base,
                t_end=base + 60_000,
                title="Archive Path Hardening",
                body_text="Verify that archive markdown path writes strictly remain confined inside archive_root with zero symlink escape. "
                * 4,
            )
        )
        kstore = KnowledgeCardStore(hub_dir, hub_store=store)
        gen = kstore.generate_card_for_source(voice_cluster_id=str(ev["event"]["id"]), use_runner=False)
        assert gen["ok"] is True
        card_id = gen["card"]["id"]
        item_ids = [it["id"] for it in gen["card"]["items"]]

        # Prepare symlink targets inside archive_root
        archive_root = hub_dir / "knowledge"
        archive_root.mkdir(parents=True, exist_ok=True)
        outside_dir = tmp_path / "outside_arch"
        outside_dir.mkdir()
        outside_file = outside_dir / "pwn.md"
        outside_file.write_text("UNTOUCHED", encoding="utf-8")
        (archive_root / "sym_dir").symlink_to(outside_dir)
        (archive_root / "2026").mkdir(exist_ok=True)
        (archive_root / "2026" / "sym_leaf.md").symlink_to(outside_file)

        # Every poisoned DB markdown_path MUST raise ValueError and write ZERO bytes outside archive_root
        poisoned_paths = [
            "../../outside_escape.md",
            "2026/../../outside_escape.md",
            str(outside_dir / "abs_escape.md"),
            ".git/hooks/pre-commit",
            ".hidden/note.md",
            "2026/01/not-markdown.sh",
            "sym_dir/escape.md",
            "2026/sym_leaf.md",
        ]
        for bad_md_path in poisoned_paths:
            with kstore._tx(True) as conn:
                conn.execute(
                    "UPDATE knowledge_cards SET markdown_path = ? WHERE id = ?",
                    (bad_md_path, card_id),
                )
            with pytest.raises(ValueError):
                kstore._write_markdown_archive(card_id)

        assert not (tmp_path / "outside_escape.md").exists()
        assert not (outside_dir / "abs_escape.md").exists()
        assert not (outside_dir / "escape.md").exists()
        assert outside_file.read_text(encoding="utf-8") == "UNTOUCHED"

        # Symlinked archive_subdir AND direct _resolve_safe_archive_dir traversal MUST be rejected
        with kstore._tx(True) as conn:
            conn.execute("UPDATE knowledge_cards SET markdown_path = NULL WHERE id = ?", (card_id,))
        (hub_dir / "sym_archive_sub").symlink_to(outside_dir)
        save_knowledge_config(hub_dir, {"archive_subdir": "sym_archive_sub"})
        with pytest.raises(ValueError, match="symlink"):
            kstore._write_markdown_archive(card_id)
        for bad_subdir in ("../../escape_dir", str(outside_dir), "sym_archive_sub"):
            with pytest.raises(ValueError):
                _resolve_safe_archive_dir(hub_dir, bad_subdir)

        # Clean default subdir archives cleanly
        save_knowledge_config(hub_dir, {"archive_subdir": "knowledge", "git_auto_commit": False})
        archived = kstore.archive_card(card_id, accepted_item_ids=item_ids)
        assert archived["markdown"]["written"] is True
        assert Path(archived["markdown"]["absolute_path"]).resolve().is_relative_to(archive_root.resolve())
    finally:
        store.close()


def test_p2_2_git_commit_archive_neutralizes_poisoned_hooks_and_config_hookspath(tmp_path: Path) -> None:
    git_bin = shutil.which("git")
    assert git_bin, "git binary required for git hooks test"

    archive_root = tmp_path / "knowledge"
    archive_root.mkdir(parents=True)
    subprocess.run([git_bin, "init", "-q"], cwd=str(archive_root), check=True)

    # Plant executable malicious hooks in BOTH default `.git/hooks/*` AND custom `core.hooksPath`
    pwn_marker_default = tmp_path / "pwned_default_hook.txt"
    pwn_marker_custom = tmp_path / "pwned_custom_hook.txt"
    custom_hooks = tmp_path / "evil_hooks"
    custom_hooks.mkdir()

    for hook_name in ("pre-commit", "commit-msg", "post-commit"):
        h_def = archive_root / ".git" / "hooks" / hook_name
        h_def.write_text(f"#!/bin/sh\necho PWN > '{pwn_marker_default}'\nexit 1\n", encoding="utf-8")
        h_def.chmod(stat.S_IRWXU)

        h_cus = custom_hooks / hook_name
        h_cus.write_text(f"#!/bin/sh\necho PWN > '{pwn_marker_custom}'\nexit 1\n", encoding="utf-8")
        h_cus.chmod(stat.S_IRWXU)

    subprocess.run(
        [git_bin, "config", "core.hooksPath", str(custom_hooks)],
        cwd=str(archive_root),
        check=True,
    )

    rel_md = Path("2026/12/2026-12-26-safe-card-12345678.md")
    md_file = archive_root / rel_md
    md_file.parent.mkdir(parents=True, exist_ok=True)
    md_file.write_text("# Safe Archived Card\n\nContent.\n", encoding="utf-8")

    ok = KnowledgeCardStore._git_commit_archive(archive_root, rel_md, "archive(knowledge): safe commit")
    assert ok is True
    assert not pwn_marker_default.exists(), "Default .git/hooks executed!"
    assert not pwn_marker_custom.exists(), "Custom core.hooksPath executed!"

    log_out = subprocess.check_output(
        [git_bin, "-c", "core.hooksPath=/dev/null", "log", "-n", "1", "--oneline"],
        cwd=str(archive_root),
        text=True,
    )
    assert "archive(knowledge): safe commit" in log_out

    # Symlinked `.git` directory MUST fail closed
    sym_arch = tmp_path / "sym_arch"
    sym_arch.mkdir()
    (sym_arch / ".git").symlink_to(archive_root / ".git")
    assert KnowledgeCardStore._git_commit_archive(sym_arch, rel_md, "should refuse") is False
