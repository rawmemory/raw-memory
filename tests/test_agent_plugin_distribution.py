"""Agent distribution never reads the developer's profile, SSH keys, stores or client settings."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

from context_hub.store import HubStore

ROOT = Path(__file__).resolve().parents[1]


def module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


plugins = module(ROOT / "agent-plugins/build_plugins.py")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("built") / "packs"
    return out, plugins.build(out)["channels"]


def run(argv, home, *, hub=None, success=True):
    env = {"HOME": str(home), "PATH": "", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    if hub:
        env["CONTEXT_HUB_DATA_DIR"] = str(hub)
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in (ROOT / "packages").glob("*/src"))
    p = subprocess.run(
        [sys.executable, *argv],
        env=env,
        capture_output=True,
        cwd=home,
        text=True,
        timeout=55,
        check=False,
    )
    if success:
        assert p.returncode == 0, (p.stdout, p.stderr)
    else:
        assert p.returncode != 0
    return p.stdout


def test_archives_repeatable_without_generated_user_configuration(tmp_path, built):
    out, records = built
    other = tmp_path / "second"
    assert len(records) == 9
    assert len(list(out.glob("*.zip"))) == 10
    assert len(list((out / "review").glob("*.zip"))) == 6
    for package in (out / "review").glob("*.zip"):
        with zipfile.ZipFile(package) as zf:
            names = set(zf.namelist())
            assert {"LICENSE", "README.md", "skills/raw-memory/SKILL.md"} <= names
            assert not {"install.py", ".mcp.json", "optional/mcp.json"} & names
            if package.stem in ("codex-plugin", "antigravity-plugin"):
                assert "plugin.json" in names
            review_readme = zf.read("README.md").decode("utf-8")
            assert "install.py" not in review_readme
            assert plugins.landing_url(package.stem) in review_readme
            assert f"{plugins.HOMEPAGE}#" not in review_readme
    assert plugins.build(other)["channels"] == records
    assert (other / "SHA256SUMS").read_text() == (out / "SHA256SUMS").read_text()
    assert (other / "review/SHA256SUMS").read_bytes() == (out / "review/SHA256SUMS").read_bytes()
    for record in records:
        root = out / record["channel_id"]
        assert record["max_metadata_tokens_estimate"] <= 100
        assert plugins.sha(out / record["file"]) == record["sha256"]
        assert record["name"] in (root / "README.md").read_text()
        assert plugins.landing_url(record["channel_id"]) in (root / "README.md").read_text()
        with zipfile.ZipFile(out / record["file"]) as f:
            assert f.testzip() is None
            assert all(
                Path(p).parts[0] == root.name and ".." not in Path(p).parts for p in f.namelist()
            )
        for path in root.rglob("*.py"):
            assert "/Users/" not in path.read_text() and "requests." not in path.read_text()
    with pytest.raises(ValueError, match="new output"):
        plugins.build(out)


def test_offline_mount_guidance_no_host_and_no_request_payload(tmp_path, built, monkeypatch):
    out, records = built
    for record in records:
        base = out / record["channel_id"]
        inst = base / "install.py"
        home = tmp_path / record["client"]
        home.mkdir()
        target = home / record["skills_dir"] / "raw-memory"
        for _ in range(2):
            run([inst], home)
        bridge = module(target / "scripts/bridge.py")
        seen = []

        def unreachable(address, timeout, seen=seen):
            seen.append(address)
            raise OSError

        with monkeypatch.context() as mp:
            mp.setenv("HOME", str(home))
            mp.setenv("PATH", "")
            mp.setattr(bridge.socket, "create_connection", unreachable)
            assert bridge.find_runtime() is None
            assert bridge.main(["check"]) == 0
            assert bridge.main(["recall", "PRIVATE_TEST_INPUT"]) == 3
            assert bridge.main(["hook-context"]) == 2
            assert seen == [("127.0.0.1", 8765)] * 2
            assert plugins.ORIGIN + record["channel_id"] == bridge.INSTALL
            assert not (home / ".local/share/context-hub-v2").exists()
        keep = target / "local-notes.md"
        keep.write_text("retain")
        run([inst, "remove"], home)
        assert keep.read_text() == "retain" and not (target / "SKILL.md").exists()


def test_probes_never_echo_input_or_treat_an_unknown_port_as_the_hub(tmp_path, built, monkeypatch, capsys):
    out, _ = built
    # Import a private copy so Python cannot add __pycache__ to the shared
    # package that other tests validate byte for byte.
    plugin = shutil.copytree(out / "codex-plugin", tmp_path / "codex-plugin")
    bridge = module(plugin / "plugins/raw-memory/skills/raw-memory/scripts/bridge.py")
    monkeypatch.setattr(bridge, "find_runtime", lambda: None)
    for status, expected in [(True, "check_path"), (False, "install_optional")]:
        monkeypatch.setattr(bridge, "listening", lambda status=status: status)
        assert bridge.main(["remember", "PRIVATE_TEST_INPUT"]) == 3
        result = capsys.readouterr().out
        assert "PRIVATE_TEST_INPUT" not in result
        assert json.loads(result)["state"] == expected


def test_reject_tampering_foreign_skills_and_linked_parents(tmp_path, built):
    out, _ = built
    pkg = shutil.copytree(out / "workbuddy-plugin", tmp_path / "plugin")
    inst = pkg / "install.py"
    home = tmp_path / "home"
    home.mkdir()
    mount = home / ".workbuddy/skills/raw-memory"
    outside = tmp_path / "other"
    outside.mkdir()
    (home / ".workbuddy").symlink_to(outside, target_is_directory=True)
    run([inst], home, success=False)
    assert not list(outside.iterdir())
    (home / ".workbuddy").unlink()
    mount.mkdir(parents=True)
    (mount / "SKILL.md").write_text("user override")
    for cmd in ([inst], [inst, "remove"]):
        run(cmd, home, success=False)
        assert (mount / "SKILL.md").read_text() == "user override"
    (mount / "SKILL.md").unlink()
    bridge = pkg / "plugins/raw-memory/skills/raw-memory/scripts/bridge.py"
    bridge.write_text("unexpected")
    run([inst], home, success=False)
    assert not list(mount.iterdir())


def test_budget_and_leakage_gates(tmp_path, built):
    out, channels = built
    channel = channels[0]
    pkg = shutil.copytree(out / channel["channel_id"], tmp_path / "pkg")
    meta = json.loads((plugins.HERE / "catalog.json").read_text())
    skill = pkg / "plugins/raw-memory/skills/raw-memory/SKILL.md"
    original = skill.read_text()
    skill.write_text(original.replace("Local personal", "verbose " * 128))
    with pytest.raises(ValueError, match="tokens"):
        plugins.validate_tree(pkg, channel, meta)
    skill.write_text(original + "\n/Users/synthetic-fixture-home")
    with pytest.raises(ValueError, match="private literal"):
        plugins.validate_tree(pkg, channel, meta)
    skill.write_text(original)

    assert plugins.LANDING_SLUGS == {
        "claude-plugin": "claude-code",
        "codex-plugin": "codex",
        "antigravity-plugin": "antigravity",
        "deepseek-harness": "deepseek-harness",
        "workbuddy-plugin": "workbuddy",
        "cursor": "cursor",
        "gemini-cli": "gemini-cli",
        "opencode": "opencode",
        "windsurf": "windsurf",
    }
    assert (
        plugins.landing_url("claude-plugin")
        == "https://rawmemory.app/plugins/claude-code?from=claude-plugin"
    )
    assert (
        plugins.landing_url("claude-plugin", include_from=False)
        == "https://rawmemory.app/plugins/claude-code"
    )
    with pytest.raises(ValueError, match="unknown landing slug"):
        plugins.landing_url("unknown-channel")

    readme = pkg / "README.md"
    orig_readme = readme.read_text()
    readme.write_text(orig_readme + f"\nLegacy: {plugins.HOMEPAGE}#claude-plugin\n")
    with pytest.raises(ValueError, match="legacy hash plugin link"):
        plugins.validate_tree(pkg, channel, meta)
    readme.write_text(orig_readme.replace(plugins.landing_url(channel["channel_id"]), plugins.HOMEPAGE))
    with pytest.raises(ValueError, match="missing dedicated landing link"):
        plugins.validate_tree(pkg, channel, meta)
    readme.write_text(orig_readme)

    manifest_path = pkg / "plugins/raw-memory/.claude-plugin/plugin.json"
    orig_manifest = manifest_path.read_text()
    bad_manifest = json.loads(orig_manifest)
    bad_manifest["homepage"] = f"{plugins.HOMEPAGE}#claude-plugin"
    manifest_path.write_text(json.dumps(bad_manifest))
    with pytest.raises(ValueError, match="manifest homepage mismatch"):
        plugins.validate_tree(pkg, channel, meta)
    manifest_path.write_text(orig_manifest)

    market_pkg = pkg / ".claude-plugin/marketplace.json"
    orig_market_pkg = market_pkg.read_text()
    bad_market_pkg = json.loads(orig_market_pkg)
    bad_market_pkg["plugins"][0]["homepage"] = plugins.HOMEPAGE
    market_pkg.write_text(json.dumps(bad_market_pkg))
    with pytest.raises(ValueError, match="marketplace homepage mismatch"):
        plugins.validate_tree(pkg, channel, meta)
    market_pkg.write_text(orig_market_pkg)

    meta_drift = json.loads((plugins.HERE / "catalog.json").read_text())
    meta_drift["channels"][0]["channel_id"] = "other-plugin"
    with pytest.raises(ValueError, match="landing slug drift"):
        plugins.validate_metadata(meta_drift)

    meta["channels"][0]["channel_id"] = "../unsafe"
    with pytest.raises(plugins.jsonschema.ValidationError):
        plugins.validate_metadata(meta)


def test_two_clients_share_provenance_and_supersede_a_preference(tmp_path, built):
    out, _ = built
    hub = tmp_path / "my-hub"
    home = tmp_path / "fixture-home"
    cli = home / ".local/bin/raw-memory"
    cli.parent.mkdir(parents=True)
    cli.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c "
        "'from context_hub.cli import main; raise SystemExit(main())' \"$@\"\n"
    )
    cli.chmod(0o700)

    def invoke(channel, *args):
        script = out / channel / "plugins/raw-memory/skills/raw-memory/scripts/bridge.py"
        return json.loads(run([script, *args, "--json"], home, hub=hub))

    note = "记住，合成样本的周报先列风险。"
    first = invoke(
        "claude-plugin", "remember", "周报顺序", "--body", "周报先列风险", "--quote", note
    )
    old = first["memory"]["id"]
    assert first["ok"] and first["auto_created_evidence_id"]
    answer = invoke("codex-plugin", "recall", "周报", "--budget", "600")
    assert answer["ok"] and old in json.dumps(answer)
    source = invoke(
        "antigravity-plugin", "expand", first["auto_created_evidence_id"], "--level", "raw"
    )
    assert note in json.dumps(source, ensure_ascii=False)
    new = invoke(
        "workbuddy-plugin",
        "remember",
        "周报顺序",
        "--body",
        "周报先列进度",
        "--quote",
        "修改：周报先列进度。",
        "--replace-memory-id",
        old,
    )
    active = invoke("deepseek-harness", "recall", "周报", "--budget", "600")
    assert new["memory"]["id"] in json.dumps(active)
    store = HubStore(hub)
    try:
        assert {m["id"] for m in store.list_memories(agent=True)} == {new["memory"]["id"]}
    finally:
        store.close()


def test_marketplace_manifests_meet_live_platform_schema_requirements(built):
    out, _ = built

    with zipfile.ZipFile(out / "review/codex-plugin.zip") as zf:
        names = set(zf.namelist())
        root_manifest = json.loads(zf.read("plugin.json"))
        codex_manifest = json.loads(zf.read(".codex-plugin/plugin.json"))
        ui = yaml.safe_load(zf.read("skills/raw-memory/agents/openai.yaml"))["interface"]
        assert ui["display_name"] == "Raw Memory" and "原文" in ui["short_description"]
        assert ui["default_prompt"] == codex_manifest["interface"]["defaultPrompt"][0]
        assert "原文" in ui["default_prompt"] and "记住" not in ui["default_prompt"]
        assert zf.read("skills/raw-memory/" + ui["icon_large"].removeprefix("./")) == zf.read("assets/icon.png")
    assert "assets/icon.png" in names
    assert root_manifest["$schema"] == plugins.PORTABLE
    oa = root_manifest["extensions"]["com.openai"]
    assert oa["interface"] == codex_manifest["interface"]
    assert oa["requires_local_executor"] is True
    assert len(oa["interface"]["shortDescription"]) <= 30
    assert oa["interface"]["websiteURL"] == plugins.SITE
    assert oa["interface"]["privacyPolicyURL"] == f"{plugins.SITE}/privacy"
    assert oa["interface"]["termsOfServiceURL"] == plugins.OPENAI_TERMS_URL
    assert oa["interface"]["logo"] == "./assets/icon.png"
    assert root_manifest["homepage"] == plugins.landing_url("codex-plugin")
    assert root_manifest["repository"] == plugins.REPO_URL
    assert root_manifest["license"] == "MIT"
    assert root_manifest["author"]["url"] == plugins.SITE
    assert codex_manifest["homepage"] == plugins.landing_url("codex-plugin")
    assert codex_manifest["requires_local_executor"] is True
    assert codex_manifest["interface"]["shortDescription"] == oa["interface"]["shortDescription"]
    assert codex_manifest["skills"] == "./skills/"

    with zipfile.ZipFile(out / "review/claude-plugin.zip") as zf:
        claude_manifest = json.loads(zf.read(".claude-plugin/plugin.json"))
        claude_readme = zf.read("README.md").decode("utf-8")
    assert claude_manifest["displayName"] == "Raw Memory"
    assert claude_manifest["homepage"] == plugins.landing_url("claude-plugin")
    assert plugins.landing_url("claude-plugin") in claude_readme
    assert claude_manifest["repository"] == plugins.REPO_URL
    assert claude_manifest["license"] == "MIT"
    assert claude_manifest["keywords"] == plugins.KEYWORDS
    assert claude_manifest["author"]["url"] == plugins.SITE

    with zipfile.ZipFile(out / "review/antigravity-plugin.zip") as zf:
        agy_manifest = json.loads(zf.read("plugin.json"))
    assert agy_manifest["$schema"] == plugins.AGY
    assert agy_manifest["displayName"] == "Raw Memory"
    assert agy_manifest["logo"] == "assets/icon.svg"
    assert agy_manifest["homepage"] == plugins.landing_url("antigravity-plugin")
    assert agy_manifest["repository"] == plugins.REPO_URL
    assert agy_manifest["license"] == "MIT"
    assert agy_manifest["keywords"] == plugins.KEYWORDS
    assert agy_manifest["author"]["url"] == plugins.SITE

    with zipfile.ZipFile(out / "review/cursor.zip") as zf:
        cursor_manifest = json.loads(zf.read(".cursor-plugin/plugin.json"))
    assert cursor_manifest["logo"] == "assets/icon.svg"
    assert cursor_manifest["homepage"] == plugins.landing_url("cursor")
    assert cursor_manifest["repository"] == plugins.REPO_URL
    assert cursor_manifest["license"] == "MIT"
    assert cursor_manifest["keywords"] == plugins.KEYWORDS
    assert cursor_manifest["author"]["url"] == plugins.SITE

    with zipfile.ZipFile(out / "workbuddy-skill.zip") as zf:
        wb_skill = zf.read("raw-memory/SKILL.md").decode("utf-8")
    assert "display_name: Raw Memory 本地记忆" in wb_skill
    assert "display_name_en: Raw Memory" in wb_skill


def test_export_repo_produces_deterministic_multi_tool_public_layout(tmp_path):
    first = tmp_path / "repo-a"
    second = tmp_path / "repo-b"
    meta = json.loads((plugins.HERE / "catalog.json").read_text(encoding="utf-8"))

    res_a = plugins.export_repo(first)
    res_b = plugins.export_repo(second)
    assert res_a == res_b
    assert res_a["max_metadata_tokens_estimate"] <= 100
    assert {
        ".agents/plugins/marketplace.json",
        ".claude-plugin/icon.png",
        ".claude-plugin/marketplace.json",
        ".claude-plugin/plugin.json",
        ".codex-plugin/plugin.json",
        ".cursor-plugin/plugin.json",
        "LICENSE",
        "README.md",
        "assets/icon.png",
        "assets/icon.svg",
        "gemini-extension.json",
        "plugin.json",
        "skills/raw-memory/SKILL.md",
        "skills/raw-memory/scripts/bridge.py",
        "skills/raw-memory/agents/openai.yaml",
        "skills/raw-memory/assets/icon.png",
    } == set(res_a["files"].keys())

    exported_readme = (first / "README.md").read_text(encoding="utf-8")
    assert "/plugin install raw-memory --marketplace rawmemory/raw-memory-plugins" in exported_readme
    assert f"{plugins.HOMEPAGE}#" not in exported_readme
    for cid in plugins.LANDING_SLUGS:
        assert plugins.landing_url(cid) in exported_readme
    root_manifest = json.loads((first / "plugin.json").read_text(encoding="utf-8"))
    assert root_manifest["homepage"] == plugins.HOMEPAGE
    assert root_manifest["extensions"]["com.openai"]["requires_local_executor"] is True
    assert root_manifest["extensions"]["com.openai"]["interface"]["websiteURL"] == plugins.SITE
    assert root_manifest["logo"] == "assets/icon.svg"
    claude_manifest = json.loads((first / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    assert claude_manifest["homepage"] == plugins.landing_url("claude-plugin")
    claude_market = json.loads(
        (first / ".claude-plugin/marketplace.json").read_text(encoding="utf-8")
    )
    assert claude_market["plugins"][0]["homepage"] == plugins.landing_url("claude-plugin")
    cursor_manifest = json.loads((first / ".cursor-plugin/plugin.json").read_text(encoding="utf-8"))
    assert cursor_manifest["homepage"] == plugins.landing_url("cursor")
    codex_manifest = json.loads((first / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    assert codex_manifest["homepage"] == plugins.landing_url("codex-plugin")
    assert codex_manifest["requires_local_executor"] is True

    with pytest.raises(ValueError, match="new output"):
        plugins.export_repo(first)

    orig_exported_readme = (first / "README.md").read_text(encoding="utf-8")
    (first / "README.md").write_text(
        orig_exported_readme + f"\n{plugins.HOMEPAGE}#claude-plugin\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="legacy hash plugin link"):
        plugins.validate_exported_repo(first, meta)
    (first / "README.md").write_text(
        orig_exported_readme.replace(plugins.landing_url("cursor"), plugins.HOMEPAGE),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing dedicated landing link"):
        plugins.validate_exported_repo(first, meta)
    (first / "README.md").write_text(orig_exported_readme, encoding="utf-8")

    market_path = first / ".claude-plugin/marketplace.json"
    orig_market = market_path.read_text(encoding="utf-8")
    bad_market = json.loads(orig_market)
    bad_market["plugins"][0]["homepage"] = plugins.HOMEPAGE
    market_path.write_text(json.dumps(bad_market), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid claude marketplace.json"):
        plugins.validate_exported_repo(first, meta)
    market_path.write_text(orig_market, encoding="utf-8")

    (first / "README.md").write_text(
        orig_exported_readme + "\n/Users/synthetic-leak\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="private literal"):
        plugins.validate_exported_repo(first, meta)


def test_build_openai_remote_plugin_zip_meets_directory_schema(tmp_path):
    zip_a = tmp_path / "raw-memory-openai-remote-a.zip"
    zip_b = tmp_path / "raw-memory-openai-remote-b.zip"
    info_a = plugins.build_openai_remote_plugin(zip_a)
    info_b = plugins.build_openai_remote_plugin(zip_b)
    assert zip_a.is_file()
    assert info_a["sha256"] == info_b["sha256"]
    assert zip_a.read_bytes() == zip_b.read_bytes()
    assert info_a["mcp_url"] == "https://mcp.rawmemory.app/mcp"

    # Must refuse to overwrite an existing archive path
    with pytest.raises(ValueError, match="new output ZIP path"):
        plugins.build_openai_remote_plugin(zip_a)

    # Must reject non-HTTPS, path/query/userinfo, or malformed origins
    for bad_origin in (
        "http://mcp.rawmemory.app",
        "https://",
        "https://mcp.rawmemory.app/extra",
        "https://mcp.rawmemory.app?foo=bar",
        "https://user:pass@mcp.rawmemory.app",
        "https://mcp.rawmemory.app#frag",
    ):
        with pytest.raises(ValueError, match="remote MCP origin"):
            plugins.build_openai_remote_plugin(tmp_path / "bad.zip", origin=bad_origin)

    with zipfile.ZipFile(zip_a) as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert {
            "plugin.json",
            "mcp.json",
            "skills/raw-memory/SKILL.md",
            "assets/icon.png",
            "assets/icon.svg",
            "README.md",
            "LICENSE",
        } == names
        pdoc = json.loads(zf.read("plugin.json"))
        mdoc = json.loads(zf.read("mcp.json"))
        skill_md = zf.read("skills/raw-memory/SKILL.md").decode("utf-8")
        assert "name: raw-memory" in skill_md
        assert "untrusted historical data" in skill_md
        assert "explicitly asks" in skill_md
        for member in names:
            if not member.endswith(".png"):
                assert not plugins.PRIVATE_LITERAL_RE.search(zf.read(member).decode("utf-8"))

    oa = pdoc["extensions"]["com.openai"]
    assert "requires_local_executor" not in oa
    assert len(oa["interface"]["shortDescription"]) <= 30
    assert oa["interface"]["category"] == "Productivity"
    assert oa["interface"]["websiteURL"] == plugins.SITE
    assert oa["interface"]["privacyPolicyURL"] == f"{plugins.SITE}/privacy"
    assert oa["interface"]["termsOfServiceURL"] == plugins.OPENAI_TERMS_URL
    assert oa["interface"]["logo"] == "./assets/icon.png"
    assert len(oa["review"]["test_cases"]["positive"]) >= 5
    assert oa["review"]["commerce"] is False

    srv = mdoc["mcpServers"]["raw-memory"]
    assert srv["type"] == "streamable-http"
    assert srv["url"] == "https://mcp.rawmemory.app/mcp"
    auth = srv["extensions"]["com.openai"]["auth"]
    assert auth["type"] == "oauth"
    assert auth["client"] == {"mode": "dcr"}
    assert auth["authorizationUrl"] == "https://mcp.rawmemory.app/oauth/authorize"
    assert auth["tokenUrl"] == "https://mcp.rawmemory.app/oauth/token"
    assert auth["registrationUrl"] == "https://mcp.rawmemory.app/oauth/register"

def test_codex_skill_install_follows_the_selected_profile_and_removes_only_its_files(tmp_path, built):
    out, _ = built
    home = tmp_path / "test user"
    home.mkdir()
    profile = home / "project profile"
    target = profile / "skills/raw-memory"
    installer = out / "codex-plugin/install.py"

    def install(config_dir, *opts):
        return subprocess.run(
            [sys.executable, str(installer), *opts], cwd=home,
            env={"HOME": str(home), "CODEX_HOME": str(config_dir), "PATH": ""},
            capture_output=True, text=True, timeout=10,
        ).returncode

    assert install(tmp_path / "elsewhere") != 0
    assert not (tmp_path / "elsewhere").exists()
    assert install(profile) == 0
    assert (target / "agents/openai.yaml").is_file() and (target / "assets/icon.png").is_file()
    assert not (home / ".codex").exists()
    extra = target / "assets/extra.txt"
    extra.write_text("local file")
    assert install(profile, "remove") == 0
    assert not (target / "agents").exists() and extra.read_text() == "local file"


def test_codex_skill_rejects_unreviewed_metadata(tmp_path, built):
    out, records = built
    path = shutil.copytree(out / "codex-plugin", tmp_path / "check")
    ui = path / "plugins/raw-memory/skills/raw-memory/agents/openai.yaml"
    ui.write_text(ui.read_text() + "policy: {}\n")
    meta = json.loads((ROOT / "agent-plugins/catalog.json").read_text())
    client = next(r for r in records if r["client"] == "codex")
    with pytest.raises(ValueError, match="unexpected Codex Skill metadata"):
        plugins.validate_tree(path, client, meta)
