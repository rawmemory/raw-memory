"""Regression tests for REC-210 Agent copy-paste install runbook & README entrypoints."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from context_eval.agent_connect import DEFAULT_AGENT_CLIENTS, MCP_TOOL_CATALOG_COMPACT
from context_hub.curation_rules import build_always_on_rule_markdown

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_agent_install_runbook_matches_real_clients_and_compact_tools() -> None:
    runbook = (REPO_ROOT / "docs" / "AGENT_INSTALL.md").read_text(encoding="utf-8")

    # Canonical endpoints & non-destructive guardrails
    assert "https://rawmemory.app/agent-install.md" in runbook
    assert "https://rawmemory.app/install" in runbook
    # A byte-identical copy is served at the site root, outside this repository.
    # Relative doc and source paths break when the assistant follows that copy.
    links = re.findall(r"\]\(([^)]+)\)", runbook)
    repo_prefix = "https://github.com/rawmemory/raw-memory/blob/main/"
    assert repo_prefix + "docs/context-brief.md" in links
    for link in links:
        assert link.startswith("https://"), link
        if link.startswith(repo_prefix):
            assert (REPO_ROOT / link.removeprefix(repo_prefix)).is_file(), link
    assert "http://127.0.0.1:8765/api/v2/health" in runbook
    assert "http://127.0.0.1:8765/api/agents/install" in runbook
    assert "http://127.0.0.1:8765/api/agents/test" in runbook
    assert "raw-collectors" in runbook and "ai_chat" in runbook
    assert "Never delete or overwrite" in runbook

    # First-time memory generation, ongoing maintenance & friendly guided onboarding
    assert "dream --help" in runbook
    assert "dream detect" in runbook
    assert "dream run --force" in runbook
    assert "dream-prompt" in runbook
    assert "dream config --enable" in runbook
    assert "dream config --disable --runner manual" in runbook
    assert "dream-status" in runbook
    assert 'raw-memory remember "<title>" --body "<fact>" --quote "<user words>"' in runbook
    assert "$RM_DATA/memory/MEMORY.md" in runbook
    assert '"privacy_tier":"shareable"' not in runbook
    step3 = runbook.split("## Step 3 ·", 1)[1].split("## Step 4 ·", 1)[0]
    examples = re.findall(r"```bash\n(.*?)```", step3, re.S)
    assert [block.count("sync --collector") for block in examples] == [1, 1]
    assert step3.index("dream-status") < step3.index("sync --collector")
    assert "--since-days 180" in runbook
    assert "~/.gemini/settings.json" in runbook
    assert "Friendly Guided Onboarding Check-In" in runbook

    # Every documented client_id matches real agent_connect.DEFAULT_AGENT_CLIENTS
    real_client_ids = {spec.id for spec in DEFAULT_AGENT_CLIENTS}
    for cid in real_client_ids:
        assert f"`{cid}`" in runbook, f"Missing client_id {cid} in docs/AGENT_INSTALL.md"

    # Every documented compact MCP tool matches real MCP_TOOL_CATALOG_COMPACT
    for item in MCP_TOOL_CATALOG_COMPACT:
        tool_name = item["name"]
        assert f"`{tool_name}`" in runbook, (
            f"Missing compact tool {tool_name} in docs/AGENT_INSTALL.md"
        )

    # Platform-neutrality & zero personal PII check
    lowered = runbook.lower()
    for forbidden in ("wechat", "微信", "feishu", "飞书", "lark", "telegram"):
        assert forbidden not in lowered, (
            f"Forbidden third-party name {forbidden} in AGENT_INSTALL.md"
        )


def test_always_on_rule_includes_friendly_fresh_install_onboarding() -> None:
    rule = build_always_on_rule_markdown()
    assert "fresh install" in rule
    assert "consolidate_memory" in rule
    assert "remember" in rule


def test_readmes_include_copyable_agent_install_prompt() -> None:
    readme_en = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    readme_zh = (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")

    assert "https://rawmemory.app/agent-install.md" in readme_en
    assert "docs/AGENT_INSTALL.md" in readme_en
    assert "Paste 1 Prompt to Your AI Agent" in readme_en
    assert "generate my first memories" in readme_en

    assert "https://rawmemory.app/agent-install.md" in readme_zh
    assert "docs/AGENT_INSTALL.md" in readme_zh
    assert "复制一段话给你的 AI Agent" in readme_zh
    assert "生成首批记忆" in readme_zh


def _sample_code(marker: str) -> str:
    guide = (REPO_ROOT / "docs/AGENT_INSTALL.md").read_text()
    (block,) = [
        part for part in re.findall(r"```bash\n(.*?)\n```", guide, re.DOTALL) if marker in part
    ]
    return block


def test_setup_keeps_optional_chat_connector_out_of_default_install() -> None:
    for filename in ("scripts/install-beta.sh", "native/RawMemoryApp/Package.swift"):
        source = (REPO_ROOT / filename).read_text()
        assert not re.search(r"wechat|weixin|微信", source, flags=re.I), filename
    for filename in ("README.md", "README.zh-CN.md", "docs/PLUGIN_SDK.md"):
        guide = (REPO_ROOT / filename).read_text()
        assert "channels/chat/README.md" in guide
        assert "off by default" in guide or "默认关闭" in guide or "不会默认启用" in guide
    importer = (REPO_ROOT / "channels/chat/README.md").read_text()
    assert "import-im" in importer and "paste-chat" in importer


def test_current_setup_guides_keep_capture_and_agent_connections_separate() -> None:
    for filename, actions in {
        "README.md": ("manually connect", "exclude sites", "Withdraw a saved record", "separate authorization"),
        "README.zh-CN.md": ("手动连接", "排除网站", "撤回", "单独授权"),
        "scripts/install-beta.sh": ("手动连接", "排除网站", "撤回", "单独授权"),
        "docs/AGENT_INSTALL.md": ("manually connects", "withdraw stored records", "separate authorization"),
    }.items():
        content = (REPO_ROOT / filename).read_text()
        for action in actions:
            assert action in content, (filename, action)
        assert not re.search(r"local[_ -]only|仅本机可见|逐会话放行", content, flags=re.I), filename

    guide = (REPO_ROOT / "docs/PLUGIN_SDK.md").read_text()
    sample = next(
        json.loads(part)
        for part in re.findall(r"```json\n(.*?)\n```", guide, re.DOTALL)
        if '"events":' in part and '"device_bound":' in part
    )
    assert sample["events"][0]["privacy"] == {"tier": "shareable", "device_bound": True}
    assert "device_bound_supported: true" in guide


def _executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
    path.chmod(0o755)


@pytest.mark.parametrize("shell", ["bash", "zsh"])
@pytest.mark.parametrize("state", ["first", "existing", "broken", "changed", "network", "link"])
def test_agent_guide_executes_only_matching_installer_on_first_use(
    tmp_path: Path,
    state: str,
    shell: str,
) -> None:
    if not shutil.which(shell):
        pytest.skip(f"{shell} unavailable")
    home = tmp_path / "Test Home"
    home.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    runtime = home / "custom data/runtime"
    _executable(tools / "uname", 'if [ "$1" = "-s" ]; then echo Darwin; else echo arm64; fi')
    _executable(
        tools / "curl",
        r"""
echo "$*" >> "$HOME/downloads"
while [ "$1" != -o ]; do shift; done
cp "$HOME/package" "$2"
if [ "$FAIL" = "network" ]; then exit 22; fi
""",
    )
    package = home / "package"
    _executable(
        package,
        r"""
echo "$*" >> "$HOME/executions"
mkdir -p "$CONTEXT_HUB_DATA_DIR/runtime/bin"
printf '#!/bin/bash\nexit 0\n' > "$CONTEXT_HUB_DATA_DIR/runtime/bin/raw-memory"
chmod 700 "$CONTEXT_HUB_DATA_DIR/runtime/bin/raw-memory"
""",
    )
    installer = (REPO_ROOT / "scripts/install-beta.sh").read_bytes()
    digest = hashlib.sha256(installer).hexdigest()
    script = _sample_code("expected_sha256=")
    assert script.count(digest) == 1
    script = script.replace(digest, hashlib.sha256(package.read_bytes()).hexdigest())
    if state == "changed":
        package.write_text(package.read_text() + "\n# Changed\n")
    elif state in ("existing", "broken"):
        (runtime / "bin").mkdir(parents=True)
        _executable(runtime / "bin/raw-memory", "exit 0" if state == "existing" else "exit 7")
    elif state == "link":
        runtime.parent.mkdir(parents=True)
        runtime.symlink_to(home / "missing")
    result = subprocess.run(
        [shell, "-f", "-c", script],
        env={
            "HOME": str(home),
            "TMPDIR": str(home),
            "PATH": f"{tools}:/usr/bin:/bin",
            "FAIL": state,
            "CONTEXT_HUB_DATA_DIR": str(runtime.parent),
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert (result.returncode == 0) == (state in ("first", "existing")), result.stderr
    assert (home / "downloads").exists() == (state in ("first", "changed", "network"))
    assert (home / "executions").exists() == (state == "first")
    if state == "first":
        args = (home / "executions").read_text()
        assert "--no-launch --skip-clip --skip-skill" in args
        assert f"--apps-dir {home}/Applications" in args
    assert not list(home.rglob("install-beta.sh"))


def test_agent_guide_sample_retrieves_and_expands_without_touching_target(tmp_path: Path) -> None:
    home = tmp_path / "sample user"
    home.mkdir()
    hub = home / "existing-hub"
    hub.mkdir()
    (hub / "keep").write_text("untouched")
    result = subprocess.run(
        ["bash", "-c", _sample_code("seed-demo")],
        env={
            "HOME": str(home),
            "TMPDIR": str(home),
            "CONTEXT_HUB_DATA_DIR": str(hub),
            "PATH": "/usr/bin:/bin",
            "RM_BIN": str(Path(sys.executable).parent),
        },
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr
    assert "Sample verified: Defuddle" in result.stdout
    assert (hub / "keep").read_text() == "untouched"
    assert list(hub.iterdir()) == [hub / "keep"]
    assert list(home.iterdir()) == [hub]


def test_agent_release_gate_checks_each_supplied_copy_and_the_tag(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts/install-beta.sh"
    guide = REPO_ROOT / "docs/AGENT_INSTALL.md"
    gate = REPO_ROOT / "scripts/check_installer_integrity.py"
    content = script.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    tag = re.search(r'DEFAULT_RELEASE_TAG="([^"]+)"', content.decode())[1]
    template = tmp_path / "template.html"
    template.write_text(f'<span id="installer-sha">SHA-256: {digest}</span>')
    docs = tmp_path / "guide-copy"
    docs.write_bytes(guide.read_bytes())
    saved = tmp_path / "installed-copy"
    saved.write_bytes(content)
    manifest = tmp_path / "manifest.json"
    item = {
        "kind": "installer_script",
        "filename": "install-beta.sh",
        "sha256": digest,
        "bytes": len(content),
        "release_download_url": f"https://github.com/rawmemory/raw-memory/releases/download/{tag}/install-beta.sh",
    }
    manifest.write_text(json.dumps({"release_tag": tag, "assets": [item]}))
    command = [
        sys.executable,
        str(gate),
        "--installer-copy",
        str(saved),
        "--guide-copy",
        str(docs),
        "--manifest",
        str(manifest),
        "--beta-template",
        str(template),
    ]

    def valid():
        return subprocess.run(command, capture_output=True, timeout=10).returncode == 0

    assert valid()
    for path in (docs, saved, template):
        original = path.read_text()
        path.write_text("changed")
        assert not valid()
        path.write_text(original)
    for bad_doc in (
        {"release_tag": tag, "assets": [item], "one_line_install": "curl url | bash"},
        {"release_tag": "wrong", "assets": [item]},
        {"release_tag": tag, "assets": [item, item]},
        {"release_tag": tag, "assets": [{**item, "sha256": "0" * 64}]},
        {"release_tag": tag, "assets": [{**item, "release_download_url": "https://example.com/a"}]},
    ):
        manifest.write_text(json.dumps(bad_doc))
        assert not valid()
    for path in (
        guide,
        script,
        REPO_ROOT / "README.md",
        REPO_ROOT / "README.zh-CN.md",
        REPO_ROOT / "scripts/build_deliverables.py",
    ):
        assert not re.search(r"curl[^\n]*\|\s*(ba)?sh\b", path.read_text())
