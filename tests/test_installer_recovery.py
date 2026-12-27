"""Exercise the real installer on an isolated tree with deterministic offline tools."""

import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-beta.sh"
WHEEL = "context_instrumentality-1.2.3b4-py3-none-any.whl"
EXT = "read-for-agent-mv3-v0.5.0.zip"
DMG = "RawMemory-v1.2.3-beta.4-darwin-arm64.dmg"
TOOLS = ("raw-memory", "raw-memory-eval", "raw-collectors", "raw-vault")


@pytest.mark.parametrize("name", ["install-beta.sh", "diagnostics.sh"])
def test_distributed_scripts_do_not_recommend_unverified_shell_pipelines(name):
    script = SCRIPT.with_name(name).read_text().replace("\\\n", " ")
    assert not re.search(
        r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:/bin/)?(?:bash|sh|zsh)\b", script
    )


def _make_tool(dst, body):
    dst.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
    dst.chmod(0o755)


def _fixture(tmp_path, *, old=True):
    root = tmp_path / "Trial Folder"
    data, home, assets = root / "data", root / "home", root / "artifacts"
    for name in (home, assets, root / "tools", root / "apps", root / "bin", data / "raw"):
        name.mkdir(parents=True)
    (data / "raw/sample").write_text("untouched")
    if old:
        for path in (
            data / "runtime/bin",
            data / "extensions/browser/dist",
            root / "apps/Raw Memory.app",
            data / "skills/record-for-agent",
        ):
            path.mkdir(parents=True)
            (path / "sentinel").write_text("previous")
        _make_tool(data / "runtime/bin/python", "exit 0")
        for command in TOOLS:
            _make_tool(data / "runtime/bin" / command, "exit 0")
            (root / "bin" / command).symlink_to(data / "runtime/bin" / command)
    (assets / WHEEL).write_bytes(b"synthetic wheel")
    (assets / DMG).write_bytes(b"synthetic image")
    with zipfile.ZipFile(assets / EXT, "w") as z:
        z.writestr("manifest.json", json.dumps({"manifest_version": 3}))
    for asset in list(assets.iterdir()):
        _checksum(asset)
    tools = root / "tools"
    _make_tool(tools / "uname", 'if [ "$1" = "-s" ]; then echo Darwin; else echo arm64; fi')
    _make_tool(
        tools / "uv",
        r"""
case "$1" in
    --version) echo "uv 0.10.0" ;;
    venv)
        out="§{!#}/bin"
        mkdir -p "$out"
        printf '#!/bin/bash\nexit 0\n' >"$out/python"
        chmod 755 "$out/python" ;;
    pip)
        invocation="$*"
        echo "$invocation" >>"$FIXTURE/calls"
        while [ "$1" != "--python" ]; do shift; done
        bin="$(dirname "$2")"
        echo 'changed' > "$bin/sentinel"
        if [ "$FAULT" = pip ]; then exit 7; fi
        case "$invocation" in
            *"--default-index"*) if [ "$FAULT" = mirror ]; then exit 8; fi ;;
        esac
        for cli in raw-memory raw-memory-eval raw-collectors raw-vault; do
            printf '#!/bin/bash\nexit 0\n' > "$bin/$cli"
            chmod 755 "$bin/$cli"
        done
        if [ "$FAULT" = smoke ]; then echo 'exit 10' > "$bin/raw-memory"; fi ;;
    *) exit 9 ;;
esac""".replace("§", "$"),
    )
    _make_tool(
        tools / "hdiutil",
        r"""
if [ "$1" = "attach" ]; then
    dir="§{!#}/Raw Memory.app"
    mkdir -p "$dir"
    echo next > "$dir/version"
fi""".replace("§", "$"),
    )
    _make_tool(
        tools / "ditto",
        r'''
if [ "$FAULT" = copy ]; then exit 8; fi
cp -R "$3" "$4"''',
    )
    _make_tool(
        tools / "codesign",
        """
if [ "$FAULT" = signature ]; then exit 11; fi
if [ "$FAULT" = finalcheck ] && [ "$4" = "$FIXTURE/apps/Raw Memory.app" ]; then exit 12; fi
if [ "$FAULT" = companion ] && [[ "$4" = *"Clip for Agent.app" ]]; then exit 13; fi
""",
    )
    _make_tool(tools / "xattr", "exit 0")
    _make_tool(
        tools / "curl",
        r"""
case "$*" in
    *aliyun.com*) echo 0.1 ;;
    *tuna.tsinghua*) echo 0.9 ;;
    *pypi.org*) echo 1.5 ;;
    *)
        url="§{!#}"
        while [ "$1" != "-o" ]; do shift; done
        file="§{url##*/}"
        if [ "$FAULT" = nohash ] && [ "$file" = "$WHEEL.sha256" ]; then exit 22; fi
        cp "$FIXTURE/artifacts/$file" "$2" 2>/dev/null || exit 22 ;;
esac""".replace("§", "$"),
    )
    for forbidden in ("launchctl", "osascript", "killall", "open", "brew"):
        _make_tool(tools / forbidden, 'touch "$FIXTURE/system-side-effect"; exit 1')
    return root


def _checksum(path):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_name(path.name + ".sha256").write_text(f"{digest}  {path.name}\n")


def _run(
    root,
    failure="",
    online=False,
    extra_args=(),
    *,
    script=SCRIPT,
    launch=False,
    env_overrides=None,
):
    args = [
        "bash",
        str(script),
        "--tag",
        "v1.2.3-beta.4",
        *([] if launch else ["--no-launch"]),
        *(["--skip-clip"] if failure not in ("companion", "optional") else []),
        "--data-dir",
        str(root / "data"),
        "--bin-dir",
        str(root / "bin"),
        "--apps-dir",
        str(root / "apps"),
    ]
    if not online:
        args.extend(("--local-dir", str(root / "artifacts")))
    env = dict(
        PATH=f"{root}/tools:/usr/bin:/bin:/usr/sbin:/sbin",
        HOME=str(root / "home"),
        WHEEL=WHEEL,
        FAULT=failure,
        FIXTURE=str(root),
        LC_ALL="C",
    )
    env.update(env_overrides or {})
    result = subprocess.run(
        [*args, *extra_args], env=env, text=True, capture_output=True, timeout=45
    )
    assert not (root / "system-side-effect").exists()
    assert (root / "data/raw/sample").read_text() == "untouched"
    return result


def _assert_unchanged(root):
    for path in (
        "data/runtime/bin",
        "data/extensions/browser/dist",
        "apps/Raw Memory.app",
        "data/skills/record-for-agent",
    ):
        assert (root / path / "sentinel").read_text() == "previous"
    for cli in TOOLS:
        assert (root / "bin" / cli).resolve() == (root / "data/runtime/bin" / cli).resolve()
    assert not list(root.rglob(".rawmemory-stage.*"))


@pytest.mark.parametrize(
    "failure", ["pip", "signature", "copy", "smoke", "nohash", "mismatch", "unzip", "finalcheck"]
)
def test_bad_component_never_removes_previous_working_install(tmp_path, failure):
    root = _fixture(tmp_path)
    if failure in ("mismatch", "unzip"):
        file = root / "artifacts" / EXT
        file.write_bytes(b"not a zip")
        if failure == "unzip":
            _checksum(file)
    result = _run(root, failure, online=(failure == "nohash"))
    assert result.returncode != 0, result.stdout
    _assert_unchanged(root)


def test_partial_first_install_is_recoverable_and_does_not_publish_broken_links(tmp_path):
    root = _fixture(tmp_path, old=False)
    assert _run(root, "smoke").returncode != 0
    assert not (root / "data/runtime").exists()
    assert not (root / "apps/Raw Memory.app").exists()
    assert not any((root / "bin").iterdir())
    result = _run(root)
    assert not result.returncode, result.stderr
    assert (root / "data/extensions/browser/dist/manifest.json").exists()
    assert (root / "apps/Raw Memory.app/version").is_file()
    assert all((root / "bin" / cli).is_file() for cli in TOOLS)


def test_faster_mirror_retries_default_without_replacing_extra_packages(tmp_path):
    root = _fixture(tmp_path)
    (root / "data/runtime/local-extra").write_text("keep")
    result = _run(root, "mirror", online=True)
    assert not result.returncode, result.stderr
    calls = (root / "calls").read_text().splitlines()
    assert len(calls) == 2
    assert "--default-index https://mirrors.aliyun.com/pypi/simple" in calls[0]
    assert "--default-index" not in calls[1]
    for call in calls:
        assert "--only-binary :all: --require-hashes -r " in call
    assert (root / "data/runtime/local-extra").read_text() == "keep"
    assert not list(root.rglob(".rawmemory-stage.*"))


@pytest.mark.parametrize("fail", ["companion", "optional"])
def test_invalid_optional_components_do_not_damage_previous_installation(tmp_path, fail):
    root = _fixture(tmp_path)
    clip = root / "apps/Clip for Agent.app"
    clip.mkdir()
    (clip / "old").touch()
    appzip = root / "artifacts/Clip-for-Agent-v0.1.5-darwin-arm64.zip"
    with zipfile.ZipFile(appzip, "w") as z:
        z.writestr("Clip for Agent.app/new", "new")
    _checksum(appzip)
    if fail == "optional":
        (root / "data/skills/record-for-agent/sentinel").unlink()
        (root / "data/skills/record-for-agent").rmdir()
    skill = root / "artifacts/record-for-agent-skill-v0.2.1-beta.2.zip"
    with zipfile.ZipFile(skill, "w") as z:
        directory = "missing" if fail == "companion" else "record-for-agent"
        z.writestr(f"{directory}/SKILL.md", "Synthetic skill")
    _checksum(skill)
    helper = root / "artifacts/diagnostics.sh"
    _make_tool(helper, "exit 0")
    _checksum(helper)
    old = root / "bin/untouched"
    old.write_text("keep")
    (root / "bin/rawmemory-diagnostics").symlink_to(old)
    result = _run(root, fail)
    assert not result.returncode, result.stderr
    assert (root / "apps/Raw Memory.app/version").exists()
    assert old.read_text() == "keep"
    assert not (root / "bin/rawmemory-diagnostics").is_symlink()
    assert (root / "bin/rawmemory-diagnostics").read_bytes() == helper.read_bytes()
    if fail == "companion":
        assert (clip / "old").exists() and not (clip / "new").exists()
        assert (root / "data/skills/record-for-agent/sentinel").exists()
    else:
        assert (clip / "new").exists() and not (clip / "old").exists()
        assert (root / "data/skills/record-for-agent/SKILL.md").read_text() == "Synthetic skill"
    assert not list(root.rglob(".rawmemory-stage.*"))


@pytest.mark.parametrize("boundary", ["skills", "extensions", "extensions/browser", "runtime"])
def test_installer_respects_other_directories(tmp_path, boundary):
    root = _fixture(tmp_path)
    path = root / "data" / boundary
    outside = root / "user project"
    path.rename(outside)
    path.symlink_to(outside, target_is_directory=True)
    result = _run(root)
    assert result.returncode
    assert path.is_symlink()
    _assert_unchanged(root)


def test_parallel_install_fails_before_moving_current_runtime(tmp_path):
    root = _fixture(tmp_path)
    lock = root / "data/.rawmemory-install.lock"
    lock.mkdir()
    live_pid = str(os.getpid())
    (lock / "pid").write_text(live_pid)
    result = _run(root)
    assert result.returncode
    assert (lock / "pid").read_text() == live_pid
    assert not (root / "calls").exists()
    _assert_unchanged(root)


def test_install_only_uses_the_record_skill_with_withdrawal_support(tmp_path):
    root = _fixture(tmp_path, old=False)
    for release in ("1", "2"):
        skill = root / f"artifacts/record-for-agent-skill-v0.2.1-beta.{release}.zip"
        with zipfile.ZipFile(skill, "w") as archive:
            archive.writestr("record-for-agent/SKILL.md", f"revision {release}")
        _checksum(skill)
    result = _run(root)
    assert not result.returncode, result.stderr
    installed = root / "data/skills/record-for-agent"
    assert (installed / "SKILL.md").read_text() == "revision 2"
    assert (installed / ".rawmemory-package.sha256").is_file()


def test_upgrade_keeps_edits_to_local_audio_skill(tmp_path):
    root = _fixture(tmp_path)
    skill = root / "artifacts/record-for-agent-skill-v0.2.1-beta.2.zip"
    with zipfile.ZipFile(skill, "w") as archive:
        archive.writestr("record-for-agent/SKILL.md", "Updated skill")
    _checksum(skill)
    custom = root / "data/skills/record-for-agent/SKILL.md"
    custom.write_text("My private override")
    result = _run(root)
    assert not result.returncode
    assert custom.read_text() == "My private override"
    assert not (root / "data/.rawmemory-install.lock").exists()
    assert "retained" in result.stderr.lower()


def test_local_wheelhouse_never_consults_cached_index_or_installs_uv(tmp_path):
    root = _fixture(tmp_path)
    wheels = root / "offline packages"
    wheels.mkdir()
    args = ("--wheelhouse", str(wheels))
    assert _run(root, online=True, extra_args=args).returncode
    assert not (root / "calls").exists()
    assert _run(root, extra_args=args).returncode == 0
    calls = (root / "calls").read_text().splitlines()
    assert len(calls) == 1
    assert f"--offline --no-index --find-links {wheels}" in calls[0]
    assert "--default-index" not in calls[0]


@pytest.mark.parametrize("tag", ["../../invalid", "/oops", "v1?q=2", "v1;touch", ""])
def test_non_filename_tag_rejected_before_fetch(tmp_path, tag):
    root = _fixture(tmp_path)
    assert _run(root, online=True, extra_args=("--tag", tag)).returncode
    assert not (root / "calls").exists()
    _assert_unchanged(root)


def _without_local_uv(root, arch="arm64"):
    """Substitute synthetic artifacts and hide the developer machine's Homebrew."""
    tools = root / "tools"
    script = root / "test-installer"
    code = SCRIPT.read_text()
    version = re.search(r'UV_BOOTSTRAP_VERSION="([^"]+)"', code)[1]
    _make_tool(tools / "uname", f'if [ "$1" = "-s" ]; then echo Darwin; else echo {arch}; fi')
    binary = (
        (tools / "uv")
        .read_bytes()
        .replace(b"case", b'echo "$*" >> "$FIXTURE/executed"\ncase', 1)
        .replace(b"0.10.0", version.encode())
    )
    (tools / "uv").unlink()
    package = root / "fixture.whl"
    with zipfile.ZipFile(package, "w") as z:
        z.writestr(f"uv-{version}.data/scripts/uv", binary)
    (tools / "curl").rename(tools / "fake-network")
    _make_tool(
        tools / "curl",
        r"""
if [[ "$*" = *"files.pythonhosted.org"* ]]; then
    echo "$*" >> "$FIXTURE/requests"
    if [ "$FAULT" = network ]; then exit 22; fi
    while [ "$1" != "-o" ]; do shift; done
    cp "$FIXTURE/fixture.whl" "$2"
else
    exec "$FIXTURE/tools/fake-network" "$@"
fi""",
    )
    _make_tool(
        tools / "unzip",
        """if [ "$1" = "-p" ]; then touch "$FIXTURE/extracted"; fi
exec /usr/bin/unzip "$@"
""",
    )
    # Remove only the two absolute machine-specific lookup paths, retaining PATH
    # and the test HOME. The actual installer has no environment override for pins.
    code = code.replace('"/opt/homebrew/bin/uv" "/usr/local/bin/uv"', "")
    sha = hashlib.sha256(package.read_bytes()).hexdigest()
    binary_sha = hashlib.sha256(binary).hexdigest()
    code = re.sub(r'wheel_sha="[0-9a-f]{64}"', f'wheel_sha="{sha}"', code)
    code = re.sub(r'UV_EXEC_SHA="[0-9a-f]{64}"', f'UV_EXEC_SHA="{binary_sha}"', code)
    script.write_text(code)
    return script, root / "data/runtime" / f".rawmemory-uv-{version}" / "uv"


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
def test_private_uv_bootstrap_first_install_and_verified_offline_reuse(tmp_path, arch):
    root = _fixture(tmp_path, old=False)
    script, managed = _without_local_uv(root, arch)
    result = _run(root, script=script)
    assert result.returncode == 0, result.stderr
    invocation = (root / "requests").read_text().splitlines()
    assert len(invocation) == 1
    assert invocation[0].endswith(f"_{arch}.whl")
    assert invocation[0].startswith("-q --proto =https --proto-redir =https --tlsv1.2 ")
    assert (root / "executed").read_text().startswith("--version\nvenv ")
    assert not (root / "bin/uv").exists() and not (root / "home/.local/bin/uv").exists()
    assert managed.is_file() and not managed.is_symlink()
    package = managed.read_bytes()
    assert (root / "bin/raw-memory").is_file()
    assert (root / "apps/Raw Memory.app").exists() == (arch == "arm64")
    wheelhouse = root / "trusted wheels"
    wheelhouse.mkdir()
    result = _run(
        root, failure="network", script=script, extra_args=("--wheelhouse", str(wheelhouse))
    )
    assert result.returncode == 0, result.stderr
    assert (root / "requests").read_text().splitlines() == invocation
    assert managed.read_bytes() == package


@pytest.mark.parametrize(
    "fault", ["network", "corrupt", "member", "cached", "symlink", "offline", "unsupported"]
)
def test_private_uv_invalid_inputs_never_execute_or_replace(tmp_path, fault):
    root = _fixture(tmp_path)
    script, managed = _without_local_uv(root, "ppc64" if fault == "unsupported" else "arm64")
    args = ()
    if fault == "corrupt":
        with (root / "fixture.whl").open("ab") as stream:
            stream.write(b"unexpected trailing data")
    if fault == "member":
        script.write_text(
            re.sub(
                r'UV_EXEC_SHA="[0-9a-f]{64}"', 'UV_EXEC_SHA="' + "a" * 64 + '"', script.read_text()
            )
        )
    if fault in ("cached", "symlink"):
        managed.parent.mkdir()
        _make_tool(managed, 'touch "$FIXTURE/executed"')
        if fault == "symlink":
            moved = managed.rename(root / "elsewhere")
            managed.symlink_to(moved)
    if fault == "offline":
        wheelhouse = root / "wheels"
        wheelhouse.mkdir()
        args = ("--wheelhouse", str(wheelhouse))
    result = _run(root, failure=fault, script=script, extra_args=args)
    assert result.returncode != 0
    assert not (root / "executed").exists()
    assert not (root / "calls").exists()
    assert not (root / "data/.rawmemory-install.lock").exists()
    assert (root / "extracted").exists() == (fault == "member")
    assert (root / "requests").exists() == (fault in ("network", "corrupt", "member"))
    _assert_unchanged(root)


def test_broken_local_uv_preserves_the_previous_runtime_and_does_not_download(tmp_path):
    root = _fixture(tmp_path)
    _make_tool(root / "tools/uv", 'echo "uv 1.0.0"; exit 8')
    _make_tool(root / "tools/curl", 'touch "$FIXTURE/system-side-effect"; exit 1')
    assert _run(root).returncode
    _assert_unchanged(root)


def test_installer_embedded_runtime_allowlist_is_generated_from_current_lock():
    subprocess.run(
        [sys.executable, str(SCRIPT.with_name("sync_installer_requirements.py"))],
        check=True,
        timeout=20,
    )
    code = SCRIPT.read_text()
    assert "uv-installer.sh" not in code and "brew install uv" not in code
    assert not re.search(r"curl[^\n]*\|\s*(ba)?sh\b", code)


@pytest.mark.parametrize("oversize", [False, True])
def test_stock_mac_never_executes_developer_tools_stub(tmp_path, oversize):
    root = _fixture(tmp_path, old=False)
    tools = root / "tools"
    # Isolate PATH so the CI host cannot supply its own python3.12.
    commands = (
        "awk",
        "basename",
        "bash",
        "cat",
        "chmod",
        "cp",
        "cut",
        "dirname",
        "find",
        "grep",
        "head",
        "ln",
        "mkdir",
        "mktemp",
        "mv",
        "ps",
        "readlink",
        "rm",
        "rmdir",
        "sed",
        "sh",
        "shasum",
        "sort",
        "tail",
        "touch",
        "tr",
        "unzip",
        "wc",
    )
    for tool in commands:
        source = Path("/usr/bin") / tool
        (tools / tool).symlink_to(source if source.exists() else Path("/bin") / tool)
    _make_tool(tools / "xcode-select", "exit 1")
    _make_tool(tools / "python3", 'touch "$FIXTURE/stub-invoked"; exit 1')
    (tools / "managed").symlink_to(sys.executable)
    (tools / "uv").rename(tools / "fake-uv")
    _make_tool(
        tools / "uv",
        r"""
if [ "$1" = "venv" ]; then
    [ "$2 $3 $4" = "--managed-python --python 3.12" ] || exit 2
    echo checked >>"$FIXTURE/managed-calls"
    mkdir -p "$5/bin"
    ln -s "$FIXTURE/tools/managed" "$5/bin/python"
    exit 0
fi
exec "$FIXTURE/tools/fake-uv" "$@" """,
    )
    mv3 = "read-for-agent-mv3-v0.9.8.zip"
    archive = root / "artifacts" / mv3
    (root / "artifacts" / EXT).rename(archive)
    (root / "MANIFEST.json").write_text(
        json.dumps({"artifacts": [{"kind": "browser_mv3_zip", "path": f"assets/{mv3}"}]})
    )
    if oversize:
        with zipfile.ZipFile(archive, "a") as z:
            for i in range(4096):
                z.writestr(f"file-{i}", b"")
    _checksum(archive)
    env = {"PATH": str(tools)}
    preview = _run(root, extra_args=("--dry-run",), env_overrides=env)
    assert preview.returncode == 0 and mv3 in preview.stdout, preview.stderr
    assert not (root / "managed-calls").exists()
    result = _run(root, env_overrides=env)
    assert not (root / "stub-invoked").exists()
    if oversize:
        assert result.returncode and "unsafe or invalid MV3" in result.stderr, result.stderr
        assert not (root / "data/runtime").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert (root / "managed-calls").read_text().splitlines() == ["checked", "checked"]
        assert (root / "data/extensions/browser/dist/manifest.json").is_file()


def test_intel_preview_and_no_launch_describe_actual_scope(tmp_path):
    root = _fixture(tmp_path, old=False)
    _make_tool(root / "tools/uname", 'if [ "$1" = "-s" ]; then echo Darwin; else echo x86_64; fi')
    preview = _run(root, extra_args=("--dry-run",))
    assert preview.returncode == 0
    assert "SKIP Raw Memory.app" in preview.stdout
    assert "LaunchAgents: SKIP" in preview.stdout
    result = _run(root)
    assert result.returncode == 0, result.stderr
    assert "will configure persistent" not in result.stderr + result.stdout
    assert "--data-dir" in result.stdout
    assert not (root / "apps/Raw Memory.app").exists()


def test_explicit_release_mirror_survives_tag_without_default_fallback(tmp_path):
    root = _fixture(tmp_path)
    _make_tool(root / "tools/curl", 'echo "${!#}" >> "$FIXTURE/urls"; exit 22')
    result = _run(
        root,
        online=True,
        env_overrides={
            "RAWMEMORY_BASE_URL": "https://mirror.example/downloads/",
            "RAWMEMORY_FALLBACK_BASE_URL": "",
        },
    )
    assert result.returncode
    assert (root / "urls").read_text().splitlines() == [f"https://mirror.example/downloads/{WHEEL}"]
    _assert_unchanged(root)


def test_first_launch_stops_before_install_when_another_workbench_is_running(tmp_path):
    root = _fixture(tmp_path, old=False)
    _make_tool(root / "tools/curl", '[[ "${!#}" = "http://127.0.0.1:8765/api/v2/health" ]]')
    result = _run(root, launch=True)
    assert result.returncode and "Raw Memory Standalone" in result.stderr
    assert not (root / "calls").exists()
    assert not (root / "data/runtime").exists()


def test_launch_probe_accepts_only_expected_workbench(tmp_path):
    root = _fixture(tmp_path)
    _make_tool(root / "tools/curl", 'cat "$FIXTURE/health.json"')
    script = SCRIPT.read_text().split("workbench_ready() {", 1)[1].split("\n}", 1)[0]
    probe = "workbench_ready() {" + script + "\n}\nworkbench_ready app-owned"
    data = root / "data"
    expected = dict(
        service="raw-memory-workbench",
        status="ok",
        engine_host_mode="app-owned",
        version="1.2.3b4",
        data_dir=str(data),
    )
    env = dict(
        PATH=f"{root}/tools:/usr/bin:/bin",
        DATA_DIR=str(data),
        ARCHIVE_PY=sys.executable,
        WHEEL_FILE=WHEEL,
        FIXTURE=str(root),
    )
    for wrong in (
        {},
        {"version": "0.4"},
        {"engine_host_mode": "standalone"},
        {"data_dir": str(root)},
        {"service": "different"},
        {"status": "error"},
    ):
        (root / "health.json").write_text(json.dumps({**expected, **wrong}))
        result = subprocess.run(["bash", "-c", probe], env=env, capture_output=True, timeout=8)
        assert (result.returncode == 0) == (not wrong), wrong


def test_app_launch_targets_selected_library_and_checks_that_endpoint(tmp_path):
    root = _fixture(tmp_path, old=False)
    tools = root / "tools"
    _make_tool(tools / "open", 'printf "%s\\n" "$@" > "$FIXTURE/open-args"')
    _make_tool(tools / "sleep", "exit 0")
    (tools / "curl").rename(tools / "fake-curl")
    _make_tool(
        tools / "curl",
        r"""
if [ "${!#}" = "http://127.0.0.1:8765/api/v2/health" ]; then
    [ -f "$FIXTURE/open-args" ] || exit 7
    cat "$FIXTURE/health.json"
    exit 0
fi
exec "$FIXTURE/tools/fake-curl" "$@" """,
    )
    data = root / "data"
    (root / "health.json").write_text(
        json.dumps(
            {
                "service": "raw-memory-workbench",
                "status": "ok",
                "engine_host_mode": "app-owned",
                "version": "1.2.3b4",
                "data_dir": str(data),
            }
        )
    )
    result = _run(root, launch=True)
    assert result.returncode == 0, result.stderr
    assert "Workbench is LIVE" in result.stderr + result.stdout
    args = (root / "open-args").read_text().splitlines()
    assert args[args.index("--env") + 1] == f"CONTEXT_HUB_DATA_DIR={data.resolve()}"
