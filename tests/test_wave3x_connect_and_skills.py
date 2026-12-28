"""Wave 3X-2 regression & adversarial suite: Codex TOML integrity, config patcher hardening,
pause/error gates on Skills Sync & Connect Install-All, and bounded SKILL.md reads.

Covers:
1. [P0-1] Codex TOML `[[array_of_tables]]` & multiline string (`\"\"\"`/`'''`) preservation
   plus fail-closed validation on invalid/non-table/inline TOML.
2. [P1-1] Symlink refusal (file, dangling, parent dir), strict `0o600` `.rawmemory.bak`,
   fail-closed non-dict/non-list JSON containers, JSONC hook install/uninstall/inspect,
   bounded `O_NOFOLLOW | O_NONBLOCK` file reads (size cap + FIFO non-blocking),
   `test_mcp_stdio_handshake` child reaping (zero zombies) + bounded stderr drain,
   and `MCP_TOOL_CATALOG_FULL` / audit doc sync.
3. [P1-2] Pause & `ValueError` gates on `POST /api/v1/skills/sync-agents`,
   `POST /api/v1/connect/local/install-all`, `slim_down_all_agents`, and per-client
   corrupt error isolation + rollback invariants in `pause_all_agent_injections`.
4. [P1-3] Bounded `O_NOFOLLOW | O_NONBLOCK` `S_ISREG` `SKILL.md` reads in `curation_rules.py`
   preventing hangs on FIFOs and OOMs on huge external files.
"""

from __future__ import annotations

import json
import os
import sys
import time
import tomllib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_eval import agent_connect as ac
from context_eval.workbench import create_workbench_app
from context_eval.workbench_connect import build_connect_router
from context_hub import curation_rules as rules
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.mcp_server import build_mcp_server
from context_hub.store import HubStore


def _make_hub(tmp_path: Path, name: str = "hub") -> Path:
    hub_dir = tmp_path / name
    HubStore(hub_dir).close()
    return hub_dir


# ===========================================================================
# 1. [P0-1] Codex TOML `[[array_of_tables]]` & Multiline String Integrity
# ===========================================================================


def test_codex_toml_preserves_array_of_tables_after_raw_memory(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_toml_aot")
    home = tmp_path / "home_toml_aot"
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)

    # Includes BOTH bare `[mcp_servers.raw-memory]` AND marker-wrapped sections,
    # quoted keys, sibling `raw-memory-2`, and multiple `[[array_of_tables]]` AFTER raw-memory!
    original_toml = """model = "o3"

[mcp_servers."raw-memory"]
command = "/old/raw-memory"
args = ["mcp", "--profile", "legacy"]

[mcp_servers.'raw-memory'.env]
CONTEXT_HUB_DATA_DIR = "/old/dir"

[[projects]]
path = "/workspace/alpha"
trust_level = "trusted"

[[projects]]
path = "/workspace/beta"
trust_level = "untrusted"

[[skills.custom]]
name = "deploy-helper"
enabled = true

[mcp_servers.raw-memory-2]
command = "keep-sibling"
args = ["--flag"]

[mcp_servers.other_server]
command = "node"
args = ["server.js"]

[[mcp_servers.other_server.items]]
label = "nested-aot"
"""
    cfg.write_text(original_toml, encoding="utf-8")

    # 1. Install/upgrade Codex MCP (lite, then compact) -> must preserve EVERY [[...]] section!
    for prof in ("lite", "compact"):
        res = ac.install_agent_mcp("codex", data_dir=hub_dir, home_dir=home, profile=prof)
        assert res["ok"] is True
        parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
        assert parsed["model"] == "o3"
        assert parsed["projects"] == [
            {"path": "/workspace/alpha", "trust_level": "trusted"},
            {"path": "/workspace/beta", "trust_level": "untrusted"},
        ]
        assert parsed["skills"]["custom"] == [{"name": "deploy-helper", "enabled": True}]
        assert parsed["mcp_servers"]["raw-memory-2"] == {"command": "keep-sibling", "args": ["--flag"]}
        assert parsed["mcp_servers"]["other_server"]["command"] == "node"
        assert parsed["mcp_servers"]["other_server"]["items"] == [{"label": "nested-aot"}]
        assert parsed["mcp_servers"]["raw-memory"]["args"][-2:] == ["--profile", prof]

    # 2. Place a user comment + [[extra]] directly after the managed `# <<< raw-memory MCP <<<` block
    cfg.write_text(
        cfg.read_text(encoding="utf-8")
        + "\n# User comment immediately after managed block\n[[extra_items]]\nid = 99\n",
        encoding="utf-8",
    )

    # 3. Uninstall cleanly -> preserves comment, [[projects]], [[skills.custom]], and [[extra_items]]!
    u_res = ac.uninstall_agent_mcp("codex", data_dir=hub_dir, home_dir=home)
    assert u_res["ok"] is True
    assert "mcp" in u_res["removed_layers"]
    after_text = cfg.read_text(encoding="utf-8")
    assert "# User comment immediately after managed block" in after_text
    after_parsed = tomllib.loads(after_text)
    assert "raw-memory" not in after_parsed["mcp_servers"]
    assert after_parsed["projects"] == [
        {"path": "/workspace/alpha", "trust_level": "trusted"},
        {"path": "/workspace/beta", "trust_level": "untrusted"},
    ]
    assert after_parsed["extra_items"] == [{"id": 99}]
    assert after_parsed["mcp_servers"]["raw-memory-2"] == {"command": "keep-sibling", "args": ["--flag"]}


def test_codex_toml_preserves_multiline_strings_with_brackets_and_escapes(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_toml_ml")
    home = tmp_path / "home_toml_ml"
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)

    original_toml = (
        'system_prompt = """\n'
        "Example snippet:\n"
        "# >>> raw-memory MCP >>>\n"
        "[mcp_servers.raw-memory]\n"
        'command = "example-not-real"\n'
        "# <<< raw-memory MCP <<<\n"
        'Escaped triple: \\"\\"\\"\n'
        "[mcp_servers.raw-memory.env]\n"
        'Trailing escaped slash \\\\"""\n\n'
        "literal_doc = '''\n"
        "[mcp_servers.raw-memory]\n"
        "raw_backslash = \\\n"
        "[[projects]]\n"
        "'''\n\n"
        'four_quote_end = """hello "world""""\n\n'
        "array_items = [\n"
        '  "[mcp_servers.raw-memory]",\n'
        '  "keep-me",\n'
        "]\n\n"
        "[mcp_servers.raw-memory]\n"
        'command = "/old/cmd"\n'
        'internal_doc = """\n'
        "[not_a_real_header_inside_skipped_section]\n"
        '"""\n\n'
        "[[projects]]\n"
        'name = "must-survive"\n'
    )
    orig_parsed = tomllib.loads(original_toml)
    cfg.write_text(original_toml, encoding="utf-8")

    # Install + uninstall must keep every multiline string & array intact while replacing ONLY real section
    ac.install_agent_mcp("codex", data_dir=hub_dir, home_dir=home, profile="lite")
    mid_parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert mid_parsed["system_prompt"] == orig_parsed["system_prompt"]
    assert mid_parsed["literal_doc"] == orig_parsed["literal_doc"]
    assert mid_parsed["four_quote_end"] == orig_parsed["four_quote_end"]
    assert mid_parsed["array_items"] == orig_parsed["array_items"]
    assert mid_parsed["projects"] == [{"name": "must-survive"}]
    assert mid_parsed["mcp_servers"]["raw-memory"]["args"][-2:] == ["--profile", "lite"]
    assert "internal_doc" not in mid_parsed["mcp_servers"]["raw-memory"]

    ac.uninstall_agent_mcp("codex", data_dir=hub_dir, home_dir=home)
    final_parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert final_parsed["system_prompt"] == orig_parsed["system_prompt"]
    assert final_parsed["literal_doc"] == orig_parsed["literal_doc"]
    assert final_parsed["four_quote_end"] == orig_parsed["four_quote_end"]
    assert final_parsed["array_items"] == orig_parsed["array_items"]
    assert final_parsed["projects"] == [{"name": "must-survive"}]
    assert "mcp_servers" not in final_parsed


@pytest.mark.parametrize(
    "bad_toml",
    [
        'model = "unterminated\n[mcp_servers.raw-memory]\ncommand = "x"\n',
        'mcp_servers = "not-a-table"\n',
        '[mcp_servers]\nraw-memory = { command = "inline-entry" }\n',
    ],
    ids=["invalid_syntax", "non_table_mcp_servers", "inline_table_entry"],
)
def test_codex_toml_fails_closed_preserving_original_file(tmp_path: Path, bad_toml: str) -> None:
    hub_dir = _make_hub(tmp_path, "hub_toml_bad")
    home = tmp_path / "home_toml_bad"
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(bad_toml, encoding="utf-8")

    with pytest.raises(ValueError):
        ac.install_agent_mcp("codex", data_dir=hub_dir, home_dir=home, profile="lite")
    assert cfg.read_text(encoding="utf-8") == bad_toml
    assert not cfg.with_name("config.toml.rawmemory.bak").exists()

    if "not-a-table" not in bad_toml:
        with pytest.raises(ValueError):
            ac.uninstall_agent_mcp("codex", data_dir=hub_dir, home_dir=home)
        assert cfg.read_text(encoding="utf-8") == bad_toml


# ===========================================================================
# 2. [P1-1] Symlinks, `0o600` Backups, Non-Dict Containers, JSONC, Handshake
# ===========================================================================


@pytest.mark.parametrize("link_mode", ["file_symlink", "dangling_symlink", "parent_dir_symlink"])
def test_config_patcher_refuses_symlinks_without_clobbering_or_dereferencing(
    tmp_path: Path, link_mode: str
) -> None:
    hub_dir = _make_hub(tmp_path, f"hub_sym_{link_mode}")
    home = tmp_path / f"home_sym_{link_mode}"
    home.mkdir()
    outside = tmp_path / f"outside_{link_mode}"
    outside.mkdir()

    # Test JSON (cursor), TOML (codex), rule + hook (claude_code)
    sentinel_json = outside / "mcp.json"
    sentinel_toml = outside / "config.toml"
    sentinel_rule = outside / "CLAUDE.md"
    sentinel_hook = outside / "settings.json"
    if link_mode != "dangling_symlink":
        sentinel_json.write_text('{"mcpServers": {"keep": {"command": "echo"}}}\n', encoding="utf-8")
        sentinel_toml.write_text('model = "o3"\n', encoding="utf-8")
        sentinel_rule.write_text("# Keep rule\n", encoding="utf-8")
        sentinel_hook.write_text('{"theme": "dark"}\n', encoding="utf-8")

    if link_mode == "parent_dir_symlink":
        (home / ".cursor").symlink_to(outside, target_is_directory=True)
        (home / ".codex").symlink_to(outside, target_is_directory=True)
        (home / ".claude").symlink_to(outside, target_is_directory=True)
    else:
        (home / ".cursor").mkdir()
        (home / ".codex").mkdir()
        (home / ".claude").mkdir()
        (home / ".cursor" / "mcp.json").symlink_to(sentinel_json)
        (home / ".codex" / "config.toml").symlink_to(sentinel_toml)
        (home / ".claude" / "CLAUDE.md").symlink_to(sentinel_rule)
        (home / ".claude" / "settings.json").symlink_to(sentinel_hook)

    with pytest.raises(ValueError, match="symlink"):
        ac.install_agent_mcp("cursor", data_dir=hub_dir, home_dir=home, profile="lite")
    with pytest.raises(ValueError, match="symlink"):
        ac.install_agent_mcp("codex", data_dir=hub_dir, home_dir=home, profile="lite")
    with pytest.raises(ValueError, match="symlink"):
        ac.set_agent_client_layers("claude_code", data_dir=hub_dir, home_dir=home, rule=True)
    with pytest.raises(ValueError, match="symlink"):
        ac.set_agent_client_layers("claude_code", data_dir=hub_dir, home_dir=home, hook=True)

    # Symlinks preserved intact, targets untouched, zero backups written into outside dir
    if link_mode == "parent_dir_symlink":
        assert (home / ".cursor").is_symlink()
        assert (home / ".codex").is_symlink()
        assert (home / ".claude").is_symlink()
    else:
        assert (home / ".cursor" / "mcp.json").is_symlink()
        assert (home / ".codex" / "config.toml").is_symlink()
        assert (home / ".claude" / "CLAUDE.md").is_symlink()
        assert (home / ".claude" / "settings.json").is_symlink()

    assert not list(outside.glob("*.rawmemory.bak"))
    if link_mode != "dangling_symlink":
        assert sentinel_json.read_text(encoding="utf-8") == '{"mcpServers": {"keep": {"command": "echo"}}}\n'
        assert sentinel_toml.read_text(encoding="utf-8") == 'model = "o3"\n'
        assert sentinel_rule.read_text(encoding="utf-8") == "# Keep rule\n"
        assert sentinel_hook.read_text(encoding="utf-8") == '{"theme": "dark"}\n'
    else:
        assert not sentinel_json.exists()
        assert not sentinel_toml.exists()


def test_rawmemory_bak_uses_strict_0600_and_never_follows_symlink_bak(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_bak_perm")
    home = tmp_path / "home_bak_perm"
    home.mkdir()

    # Seed world-readable (0o644) configs for Claude Code, Cursor, and Codex
    targets = [
        ("claude_code", home / ".claude.json", '{"mcpServers": {"a": {"command": "echo"}}}\n'),
        ("cursor", home / ".cursor" / "mcp.json", '{"mcpServers": {"b": {"command": "echo"}}}\n'),
        ("codex", home / ".codex" / "config.toml", 'model = "o3"\n'),
    ]
    for cid, cfg_path, raw in targets:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(raw, encoding="utf-8")
        os.chmod(cfg_path, 0o644)

        ac.install_agent_mcp(cid, data_dir=hub_dir, home_dir=home, profile="lite")
        bak = cfg_path.with_name(cfg_path.name + ".rawmemory.bak")
        assert bak.is_file() and not bak.is_symlink()
        assert bak.read_text(encoding="utf-8") == raw
        assert (bak.lstat().st_mode & 0o777) == 0o600

        # Even if an old backup was loosened to 0o644, subsequent write tightens it back to 0o600
        os.chmod(bak, 0o644)
        ac.install_agent_mcp(cid, data_dir=hub_dir, home_dir=home, profile="compact")
        assert (bak.lstat().st_mode & 0o777) == 0o600

    # Pre-existing symlink at `.rawmemory.bak` must NEVER be overwritten or followed
    outside_sentinel = tmp_path / "do_not_clobber.txt"
    outside_sentinel.write_text("PROTECTED_SENTINEL", encoding="utf-8")
    zed_cfg = home / ".config" / "zed" / "settings.json"
    zed_cfg.parent.mkdir(parents=True, exist_ok=True)
    zed_cfg.write_text('{"theme": "One Dark"}\n', encoding="utf-8")
    zed_bak = zed_cfg.with_name("settings.json.rawmemory.bak")
    zed_bak.symlink_to(outside_sentinel)

    ac.install_agent_mcp("zed", data_dir=hub_dir, home_dir=home, profile="lite")
    assert zed_bak.is_symlink()
    assert outside_sentinel.read_text(encoding="utf-8") == "PROTECTED_SENTINEL"


@pytest.mark.parametrize(
    "cid,rel_path,payload",
    [
        ("claude_code", ".claude.json", '{"mcpServers": []}'),
        ("claude_code", ".claude.json", '{"mcpServers": "broken"}'),
        ("claude_code", ".claude.json", '{"mcpServers": null}'),
        ("opencode", ".config/opencode/opencode.json", '{"mcp": []}'),
        ("opencode", ".config/opencode/opencode.json", '{"mcp": "broken"}'),
        ("zed", ".config/zed/settings.json", '{"context_servers": []}'),
        ("zed", ".config/zed/settings.json", '{"context_servers": 42}'),
    ],
)
def test_install_mcp_fails_closed_on_non_dict_container(
    tmp_path: Path, cid: str, rel_path: str, payload: str
) -> None:
    hub_dir = _make_hub(tmp_path, "hub_nondict_mcp")
    home = tmp_path / "home_nondict_mcp"
    cfg = home / rel_path
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(payload, encoding="utf-8")

    with pytest.raises(ValueError, match="JSON object"):
        ac.install_agent_mcp(cid, data_dir=hub_dir, home_dir=home, profile="lite")
    assert cfg.read_text(encoding="utf-8") == payload


@pytest.mark.parametrize(
    "cid,rel_path,payload,match",
    [
        ("claude_code", ".claude/settings.json", '{"hooks": []}', "hooks"),
        ("claude_code", ".claude/settings.json", '{"hooks": "bad"}', "hooks"),
        ("claude_code", ".claude/settings.json", '{"hooks": {"SessionStart": {}}}', "SessionStart"),
        ("claude_code", ".claude/settings.json", '{"hooks": {"SessionStart": null}}', "SessionStart"),
        ("antigravity", ".gemini/config/hooks.json", '{"raw-memory-session-index": []}', "raw-memory-session-index"),
    ],
)
def test_install_hook_fails_closed_on_non_dict_or_non_list_container(
    tmp_path: Path, cid: str, rel_path: str, payload: str, match: str
) -> None:
    hub_dir = _make_hub(tmp_path, "hub_nondict_hook")
    home = tmp_path / "home_nondict_hook"
    hpath = home / rel_path
    hpath.parent.mkdir(parents=True, exist_ok=True)
    hpath.write_text(payload, encoding="utf-8")

    with pytest.raises(ValueError, match=match):
        ac.set_agent_client_layers(cid, data_dir=hub_dir, home_dir=home, hook=True)
    assert hpath.read_text(encoding="utf-8") == payload


def test_hooks_handle_jsonc_comments_and_trailing_commas(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_jsonc_hooks")
    home = tmp_path / "home_jsonc_hooks"

    # Claude Code settings.json with JSONC comments, URL string, and trailing commas
    cc_path = home / ".claude" / "settings.json"
    cc_path.parent.mkdir(parents=True, exist_ok=True)
    cc_path.write_text(
        """{
  // Claude Code user settings
  "theme": "dark",
  "docs": "https://docs.example.com//keep", /* inline comment */
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup",
        "hooks": [
          {"type": "command", "command": "echo keep-me",},
        ],
      },
    ],
  },
}
""",
        encoding="utf-8",
    )

    # Antigravity hooks.json with JSONC comments and trailing commas
    agy_path = home / ".gemini" / "config" / "hooks.json"
    agy_path.parent.mkdir(parents=True, exist_ok=True)
    agy_path.write_text(
        """{
  /* custom user hook */
  "custom-hook": {
    "enabled": true,
    "Stop": [{"type": "command", "command": "echo stop",},],
  },
}
""",
        encoding="utf-8",
    )

    for cid in ("claude_code", "antigravity"):
        res = ac.set_agent_client_layers(cid, data_dir=hub_dir, home_dir=home, hook=True)
        assert res["ok"] is True
        assert res["client"]["layers"]["hook"]["installed"] is True
        assert res["client"]["layers"]["hook"]["up_to_date"] is True

    cc_obj = json.loads(cc_path.read_text(encoding="utf-8"))
    assert cc_obj["docs"] == "https://docs.example.com//keep"
    assert len(cc_obj["hooks"]["SessionStart"]) == 2
    agy_obj = json.loads(agy_path.read_text(encoding="utf-8"))
    assert "custom-hook" in agy_obj and ac.AGY_HOOK_KEY in agy_obj

    # Re-inject JSONC comments around the installed hooks and verify inspect + uninstall work cleanly
    cc_path.write_text("// header comment\n" + cc_path.read_text(encoding="utf-8").rstrip()[:-1] + ",\n}\n", encoding="utf-8")
    agy_path.write_text("/* header */\n" + agy_path.read_text(encoding="utf-8").rstrip()[:-1] + ",\n}\n", encoding="utf-8")

    for cid in ("claude_code", "antigravity"):
        spec = ac._find_client_spec(cid)
        assert ac._inspect_hook(spec, home_dir=home, data_dir=hub_dir)["installed"] is True
        res_off = ac.set_agent_client_layers(cid, data_dir=hub_dir, home_dir=home, hook=False)
        assert res_off["client"]["layers"]["hook"]["installed"] is False

    cc_after = json.loads(cc_path.read_text(encoding="utf-8"))
    assert len(cc_after["hooks"]["SessionStart"]) == 1
    assert cc_after["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "echo keep-me"
    agy_after = json.loads(agy_path.read_text(encoding="utf-8"))
    assert "custom-hook" in agy_after and ac.AGY_HOOK_KEY not in agy_after

    # Unterminated block comment in JSONC fails closed
    agy_path.write_text('{"custom-hook": {} /* unclosed', encoding="utf-8")
    with pytest.raises(ValueError, match="Unterminated"):
        ac.set_agent_client_layers("antigravity", data_dir=hub_dir, home_dir=home, hook=True)


def test_config_rule_hook_reads_enforce_size_cap_and_reject_fifo(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_cap_fifo")
    home = tmp_path / "home_cap_fifo"
    (home / ".claude").mkdir(parents=True)

    # 1. Oversized (> 2 MiB) config, rule, and hook files fail closed without OOM
    oversized = "x" * (ac._MAX_CONFIG_FILE_BYTES + 128)
    cfg = home / ".claude.json"
    rule = home / ".claude" / "CLAUDE.md"
    hook = home / ".claude" / "settings.json"
    cfg.write_text(oversized, encoding="utf-8")
    rule.write_text(oversized, encoding="utf-8")
    hook.write_text(oversized, encoding="utf-8")

    with pytest.raises(ValueError, match="safety limit"):
        ac.install_agent_mcp("claude_code", data_dir=hub_dir, home_dir=home, profile="lite")
    with pytest.raises(ValueError, match="safety limit"):
        ac.set_agent_client_layers("claude_code", data_dir=hub_dir, home_dir=home, rule=True)
    with pytest.raises(ValueError, match="safety limit"):
        ac.set_agent_client_layers("claude_code", data_dir=hub_dir, home_dir=home, hook=True)

    st = {c["id"]: c for c in ac.get_agents_connect_status(hub_dir, home_dir=home)["clients"]}
    assert "safety limit" in st["claude_code"]["parse_error"]

    # 2. POSIX FIFOs must never hang inspect or install
    if hasattr(os, "mkfifo"):
        cfg.unlink()
        rule.unlink()
        hook.unlink()
        os.mkfifo(cfg)
        os.mkfifo(rule)
        os.mkfifo(hook)

        t0 = time.monotonic()
        st_fifo = ac.get_agents_connect_status(hub_dir, home_dir=home)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"Inspect stalled on FIFO for {elapsed:.2f}s"
        assert st_fifo["total_count"] == len(ac.DEFAULT_AGENT_CLIENTS)

        with pytest.raises(ValueError, match="non-regular"):
            ac.install_agent_mcp("claude_code", data_dir=hub_dir, home_dir=home, profile="lite")
        with pytest.raises(ValueError, match="non-regular"):
            ac.set_agent_client_layers("claude_code", data_dir=hub_dir, home_dir=home, rule=True)
        with pytest.raises(ValueError, match="non-regular"):
            ac.set_agent_client_layers("claude_code", data_dir=hub_dir, home_dir=home, hook=True)


def test_mcp_stdio_handshake_reaps_killed_child_and_bounds_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Stubborn child ignoring SIGTERM -> must be SIGKILLed AND reaped (zero zombie!)
    pid_file = tmp_path / "stubborn.pid"
    stubborn = tmp_path / "stubborn_mcp.py"
    stubborn.write_text(
        "\n".join(
            [
                "import os, signal, time",
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))",
                "time.sleep(60)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ac, "resolve_mcp_command", lambda data_dir, profile="lite": (sys.executable, [str(stubborn)], True)
    )
    t0 = time.monotonic()
    res_stubborn = ac.test_mcp_stdio_handshake(tmp_path, profile="lite", timeout_s=0.35)
    elapsed = time.monotonic() - t0
    assert res_stubborn["ok"] is False
    assert elapsed < 5.0
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Child must already be reaped by proc.wait() (no zombie lingering in process table)
    with pytest.raises(ChildProcessError):
        os.waitpid(child_pid, os.WNOHANG)

    # 2. Verbose stderr flood (> 256 KiB) MUST NOT pipe-deadlock and MUST bound stderr cleanly
    noisy = tmp_path / "noisy_stderr_mcp.py"
    noisy.write_text(
        "\n".join(
            [
                "import json, sys",
                "sys.stderr.write('E' * (256 * 1024))",
                "sys.stderr.flush()",
                "for _ in range(4):",
                "    sys.stdin.readline()",
                "for msg in [",
                "    {'jsonrpc': '2.0', 'id': 1, 'result': {'protocolVersion': '2024-11-05', 'serverInfo': {'name': 'raw-memory'}}},",
                "    {'jsonrpc': '2.0', 'id': 2, 'result': {'tools': [{'name': 'recall'}]}},",
                "    {'jsonrpc': '2.0', 'id': 3, 'result': {'resources': []}},",
                "]:",
                "    sys.stdout.write(json.dumps(msg) + '\\n')",
                "sys.stdout.flush()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ac, "resolve_mcp_command", lambda data_dir, profile="lite": (sys.executable, [str(noisy)], True)
    )
    t1 = time.monotonic()
    res_noisy = ac.test_mcp_stdio_handshake(tmp_path, profile="lite", timeout_s=4.0)
    assert res_noisy["ok"] is True, res_noisy
    assert (time.monotonic() - t1) < 3.0

    # 3. Failing child flooding stderr + spawning grandchild holding stderr open must not hang
    leaky = tmp_path / "leaky_stderr_mcp.py"
    leaky.write_text(
        "\n".join(
            [
                "import subprocess, sys",
                "sys.stderr.write('CRASH_LOG:' + ('Z' * (200 * 1024)))",
                "sys.stderr.flush()",
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1.5)'])",
                "sys.exit(1)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ac, "resolve_mcp_command", lambda data_dir, profile="lite": (sys.executable, [str(leaky)], True)
    )
    t2 = time.monotonic()
    res_leaky = ac.test_mcp_stdio_handshake(tmp_path, profile="lite", timeout_s=2.0)
    assert res_leaky["ok"] is False
    assert (time.monotonic() - t2) < 3.5
    assert len(res_leaky["error"]) <= 400
    assert res_leaky["error"].startswith("CRASH_LOG:")


def test_mcp_tool_catalog_full_and_audit_doc_are_in_sync(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_catalog")
    store = HubStore(hub_dir)
    try:
        server = build_mcp_server(store, profile="full")
        actual_names = {t.name for t in server._tool_manager.list_tools()}
    finally:
        store.close()
    catalog_names = {t["name"] for t in ac.MCP_TOOL_CATALOG_FULL}
    assert catalog_names == actual_names
    assert len(ac.MCP_TOOL_CATALOG_FULL) == len(actual_names) == 20
    assert "9 local AI clients" not in (ac.audit_all_agents.__doc__ or "")


# ===========================================================================
# 3. [P1-2] Pause Gate & Error Handling on Skills Sync, Install-All, Slim-Down, Pause
# ===========================================================================


def test_skills_sync_agents_enforces_pause_gate_and_handles_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = _make_hub(tmp_path, "hub_sync_gate")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    fake_home = tmp_path / "home_sync_gate"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Connect cursor & codex in default single CLI skill mode
    ac.install_agent_mcp("cursor", data_dir=hub_dir, home_dir=fake_home)
    ac.install_agent_mcp("codex", data_dir=hub_dir, home_dir=fake_home)

    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))

    # 1. Active Clean-Room Pause -> HTTP 423 (Locked), zero writes!
    pause_res = ac.pause_all_agent_injections(hub_dir, home_dir=fake_home)
    assert pause_res["paused"] is True
    r_paused = client.post("/api/v1/skills/sync-agents", json={})
    assert r_paused.status_code == 423
    assert "paused" in r_paused.json()["detail"].lower()

    # 2. Corrupt pause snapshot -> HTTP 409 (Conflict)
    snap_path = hub_dir / PAUSE_SNAPSHOT_FILENAME
    saved_snap = snap_path.read_bytes()
    snap_path.write_text("{corrupt", encoding="utf-8")
    r_corrupt = client.post("/api/v1/skills/sync-agents", json={})
    assert r_corrupt.status_code == 409
    assert "snapshot" in r_corrupt.json()["detail"].lower()

    # Restore & resume
    snap_path.write_bytes(saved_snap)
    ac.resume_all_agent_injections(hub_dir, home_dir=fake_home)

    # 3. User-modified / symlinked skill on codex -> HTTP 400 (NOT 500!), zero partial writes!
    codex_skill = fake_home / ".codex" / "skills" / "raw-memory" / "SKILL.md"
    codex_skill.write_text("# User custom skill override\n", encoding="utf-8")
    r_conflict = client.post("/api/v1/skills/sync-agents", json={"slug": "raw-memory"})
    assert r_conflict.status_code == 400
    assert "SKILL.md" in r_conflict.json()["detail"]
    assert codex_skill.read_text(encoding="utf-8") == "# User custom skill override\n"

    # 4. Restore valid receipt on codex -> sync succeeds with HTTP 200
    ac.invalidate_agents_connect_cache()
    codex_skill.unlink()
    (codex_skill.parent / ".raw-memory.sha256").unlink(missing_ok=True)
    ac.install_agent_mcp("codex", data_dir=hub_dir, home_dir=fake_home)
    r_ok = client.post("/api/v1/skills/sync-agents", json={"slug": "raw-memory"})
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    assert r_ok.json()["synced_count"] == 2


def test_connect_local_install_all_handles_pause_and_errors_without_500(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_install_all")
    fake_home = tmp_path / "home_install_all"
    (fake_home / ".cursor").mkdir(parents=True)
    (fake_home / ".codex").mkdir(parents=True)

    app = FastAPI()
    app.include_router(build_connect_router(hub_dir, home_dir=fake_home))
    client = TestClient(app)

    # 1. When paused -> HTTP 400 (matching sibling routes), NOT 500, and touches zero files
    ac.pause_all_agent_injections(hub_dir, home_dir=fake_home)
    r_paused = client.post("/api/v1/connect/local/install-all", json={"profile": "lite"})
    assert r_paused.status_code == 400
    assert "paused" in r_paused.json()["detail"].lower()
    with pytest.raises(ValueError, match="paused"):
        ac.install_all_detected_agents(hub_dir, home_dir=fake_home, profile="lite")

    # 2. When pause snapshot is corrupt -> HTTP 400, NOT 500
    snap = hub_dir / PAUSE_SNAPSHOT_FILENAME
    snap.write_text("{", encoding="utf-8")
    r_corrupt = client.post("/api/v1/connect/local/install-all", json={"profile": "lite"})
    assert r_corrupt.status_code == 400
    assert "snapshot" in r_corrupt.json()["detail"].lower()
    snap.unlink()

    # 3. Unpaused with one symlinked/corrupt client (codex) + one healthy client (cursor) -> no 500!
    outside = tmp_path / "outside_codex.toml"
    outside.write_text('model = "o3"\n', encoding="utf-8")
    (fake_home / ".codex" / "config.toml").symlink_to(outside)

    r_mixed = client.post("/api/v1/connect/local/install-all", json={"profile": "lite"})
    assert r_mixed.status_code == 200
    data = r_mixed.json()
    assert data["ok"] is False
    assert "cursor" in data["installed_ids"]
    assert any(e["client_id"] == "codex" for e in data["errors"])
    assert (fake_home / ".codex" / "config.toml").is_symlink()
    assert outside.read_text(encoding="utf-8") == 'model = "o3"\n'


def test_slim_down_all_agents_enforces_top_level_pause_gate(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_slim_pause")
    fake_home = tmp_path / "home_slim_pause"
    fake_home.mkdir()

    # Pause with zero legacy clients -> slim_down_all_agents MUST STILL fail closed!
    ac.pause_all_agent_injections(hub_dir, home_dir=fake_home)
    with pytest.raises(ValueError, match="paused"):
        ac.slim_down_all_agents(hub_dir, home_dir=fake_home)

    app = FastAPI()
    app.include_router(build_connect_router(hub_dir, home_dir=fake_home))
    client = TestClient(app)
    r_slim = client.post("/api/v1/connect/local/slim-down", json={"all": True})
    assert r_slim.status_code == 400
    assert "paused" in r_slim.json()["detail"].lower()

    # Corrupt pause snapshot -> also fails closed
    (hub_dir / PAUSE_SNAPSHOT_FILENAME).write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="snapshot"):
        ac.slim_down_all_agents(hub_dir, home_dir=fake_home)


def test_pause_all_agent_injections_isolates_corrupt_client_and_preserves_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Case A: 3 clients connected; client #2 (codex) fails mid-loop with corrupt TOML ->
    # clients #1 & #3 still pause cleanly, snapshot stays restorable without codex, resume succeeds!
    hub_a = _make_hub(tmp_path, "hub_pause_a")
    home_a = tmp_path / "home_pause_a"
    home_a.mkdir()
    for cid in ("claude_code", "codex", "cursor"):
        ac.install_agent_mcp(cid, data_dir=hub_a, home_dir=home_a, profile="lite")

    codex_cfg = home_a / ".codex" / "config.toml"
    orig_uninstall = ac._uninstall_mcp_config

    def _corrupt_codex_mid_pause(spec: ac.AgentClientSpec, *, home_dir: Path) -> bool:
        if spec.id == "codex":
            codex_cfg.write_text('model = "corrupt_mid_loop\n', encoding="utf-8")
        return orig_uninstall(spec, home_dir=home_dir)

    monkeypatch.setattr(ac, "_uninstall_mcp_config", _corrupt_codex_mid_pause)
    res_a = ac.pause_all_agent_injections(hub_a, home_dir=home_a)
    monkeypatch.setattr(ac, "_uninstall_mcp_config", orig_uninstall)

    assert res_a["paused"] is True
    assert res_a["ok"] is False
    assert set(res_a["paused_clients"]) == {"claude_code", "cursor"}
    assert any(e["client_id"] == "codex" and e["layer"] == "mcp" for e in res_a["errors"])
    assert codex_cfg.read_text(encoding="utf-8") == 'model = "corrupt_mid_loop\n'

    # Snapshot on disk must strictly match stripped clients & pass recovery checks
    snap_state = ac.get_agent_pause_state(hub_a)
    assert snap_state["paused"] is True
    assert snap_state["recovery_required"] is False
    assert set(snap_state["clients"].keys()) == {"claude_code", "cursor"}

    # Resume cleanly restores claude_code & cursor without crashing on codex's corrupt file!
    resumed = ac.resume_all_agent_injections(hub_a, home_dir=home_a)
    assert resumed["paused"] is False
    assert set(resumed["restored_clients"]) == {"claude_code", "cursor"}
    assert not (hub_a / PAUSE_SNAPSHOT_FILENAME).exists()

    # Case B: ONLY 1 client connected and it fails mid-loop -> rollback removes snapshot completely!
    hub_b = _make_hub(tmp_path, "hub_pause_b")
    home_b = tmp_path / "home_pause_b"
    home_b.mkdir()
    ac.install_agent_mcp("codex", data_dir=hub_b, home_dir=home_b, profile="lite")
    codex_cfg_b = home_b / ".codex" / "config.toml"

    def _corrupt_only_codex(spec: ac.AgentClientSpec, *, home_dir: Path) -> bool:
        if spec.id == "codex":
            codex_cfg_b.write_text('broken = "unclosed\n', encoding="utf-8")
        return orig_uninstall(spec, home_dir=home_dir)

    monkeypatch.setattr(ac, "_uninstall_mcp_config", _corrupt_only_codex)
    with pytest.raises(ValueError, match="rolled back"):
        ac.pause_all_agent_injections(hub_b, home_dir=home_b)
    monkeypatch.setattr(ac, "_uninstall_mcp_config", orig_uninstall)

    assert not (hub_b / PAUSE_SNAPSHOT_FILENAME).exists()
    assert ac.get_agent_pause_state(hub_b)["paused"] is False

    # Case C: Pre-existing corrupt config on codex alongside healthy claude_code ->
    # pause succeeds for claude_code, reports codex parse_error, leaves codex file untouched.
    hub_c = _make_hub(tmp_path, "hub_pause_c")
    home_c = tmp_path / "home_pause_c"
    home_c.mkdir()
    ac.install_agent_mcp("claude_code", data_dir=hub_c, home_dir=home_c, profile="lite")
    bad_codex = home_c / ".codex" / "config.toml"
    bad_codex.parent.mkdir(parents=True, exist_ok=True)
    bad_codex.write_text("[mcp_servers.raw-memory\nbroken", encoding="utf-8")

    res_c = ac.pause_all_agent_injections(hub_c, home_dir=home_c)
    assert res_c["paused"] is True
    assert res_c["paused_clients"] == ["claude_code"]
    assert any(e["client_id"] == "codex" for e in res_c["errors"])
    assert bad_codex.read_text(encoding="utf-8") == "[mcp_servers.raw-memory\nbroken"
    assert ac.resume_all_agent_injections(hub_c, home_dir=home_c)["restored_clients"] == ["claude_code"]


# ===========================================================================
# 4. [P1-3] Bounded `SKILL.md` Reads (`curation_rules.py`)
# ===========================================================================


def test_curation_rules_bounds_skill_reads_and_blocks_fifos(tmp_path: Path) -> None:
    hub_dir = _make_hub(tmp_path, "hub_skill_bounds")
    skills_root = hub_dir / "skills"

    # 1. Oversized (> 256 KiB) custom skill & oversized built-in override
    huge_custom = skills_root / "huge-custom" / "SKILL.md"
    huge_custom.parent.mkdir(parents=True, exist_ok=True)
    huge_custom.write_text("---\nname: huge-custom\n---\n\n" + ("A" * (rules._MAX_SKILL_READ_BYTES + 1024)), encoding="utf-8")

    huge_builtin = skills_root / "context-curator" / "SKILL.md"
    huge_builtin.parent.mkdir(parents=True, exist_ok=True)
    huge_builtin.write_text("---\nname: context-curator\n---\n\n" + ("B" * (rules._MAX_SKILL_READ_BYTES + 1024)), encoding="utf-8")

    # 2. Valid large UTF-8 skill within save limit (60,000 Chinese chars = ~180 KiB <= 256 KiB) still loads!
    cjk_ok = skills_root / "cjk-valid" / "SKILL.md"
    cjk_ok.parent.mkdir(parents=True, exist_ok=True)
    cjk_body = "---\nname: cjk-valid\ndescription: Valid large CJK skill\n---\n\n" + ("记" * 60_000) + "\n"
    cjk_ok.write_text(cjk_body, encoding="utf-8")

    # 3. POSIX FIFOs placed as custom skill & built-in override must NEVER hang!
    fifo_custom = skills_root / "fifo-custom" / "SKILL.md"
    fifo_builtin = skills_root / "raw-memory" / "SKILL.md"
    if hasattr(os, "mkfifo"):
        fifo_custom.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(fifo_custom)
        fifo_builtin.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(fifo_builtin)

    t0 = time.monotonic()
    assert rules.get_skill_entry("huge-custom", hub_dir) is None
    if hasattr(os, "mkfifo"):
        assert rules.get_skill_entry("fifo-custom", hub_dir) is None

    # Built-ins safely fall back to bundled defaults (never OOM, never hang)
    cur_entry = rules.get_skill_entry("context-curator", hub_dir)
    assert cur_entry is not None
    assert cur_entry["is_user_override"] is False
    assert len(cur_entry["raw_markdown"]) < rules._MAX_SKILL_READ_BYTES

    cur_skill = rules.load_curator_skill(hub_dir)
    assert cur_skill["is_user_override"] is False
    assert len(cur_skill["raw_markdown"]) < rules._MAX_SKILL_READ_BYTES

    rm_entry = rules.get_skill_entry("raw-memory", hub_dir)
    assert rm_entry is not None and rm_entry["is_user_override"] is False

    # Valid large CJK skill loads cleanly
    cjk_entry = rules.get_skill_entry("cjk-valid", hub_dir)
    assert cjk_entry is not None and cjk_entry["id"] == "cjk-valid"

    # list_all_skills & GET /api/v1/skills finish promptly and omit huge/fifo entries
    all_items = rules.list_all_skills(hub_dir)
    all_ids = [it["id"] for it in all_items]
    assert set(rules.BUILTIN_SKILL_IDS).issubset(all_ids)
    assert "cjk-valid" in all_ids
    assert "huge-custom" not in all_ids
    assert "fifo-custom" not in all_ids
    assert (time.monotonic() - t0) < 2.0

    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))
    t1 = time.monotonic()
    resp = client.get("/api/v1/skills")
    assert resp.status_code == 200
    assert (time.monotonic() - t1) < 3.0
    api_ids = [it["id"] for it in resp.json()["items"]]
    assert "cjk-valid" in api_ids
    assert "huge-custom" not in api_ids
    assert "fifo-custom" not in api_ids
