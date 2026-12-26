"""Exercise the real installer on an isolated tree with deterministic offline tools."""

import hashlib
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-beta.sh"
WHEEL = "context_instrumentality-1.2.3b4-py3-none-any.whl"
EXT = "read-for-agent-mv3-v0.5.0.zip"
DMG = "RawMemory-v1.2.3-beta.4-darwin-arm64.dmg"
TOOLS = ("raw-memory", "raw-memory-eval", "raw-collectors", "raw-vault")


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


def _run(root, failure="", online=False, extra_args=()):
    args = [
        "bash",
        str(SCRIPT),
        "--tag",
        "v1.2.3-beta.4",
        "--no-launch",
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
    result = subprocess.run([*args, *extra_args], env=env, text=True, capture_output=True, timeout=45)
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
    skill = root / "artifacts/record-for-agent-skill-v0.2.1-beta.1.zip"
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


def test_upgrade_keeps_edits_to_local_audio_skill(tmp_path):
    root = _fixture(tmp_path)
    skill = root / "artifacts/record-for-agent-skill-v0.2.1-beta.1.zip"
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
