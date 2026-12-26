"""Wave 3K-3 Shift-Left Release Repo-Slug & Packaging Lockstep Guards.

Prevents the canonical public GitHub release repository slug (`rawmemory/raw-memory`)
from drifting back to the retired `rawmemory/context-instrumentality-project` slug
across package metadata, installer scripts, release scripts, and install docs.

Also enforces shell syntax (`bash -n scripts/install-beta.sh`) and version-agnostic
release version lockstep across `pyproject.toml`, `scripts/install-beta.sh`,
`scripts/build_deliverables.py`, and `native/RawMemoryApp/scripts/build_app.sh`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_REPO_SLUG = "rawmemory/raw-memory"
RETIRED_REPO_SLUG = "rawmemory/context-instrumentality-project"

PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
UV_LOCK_PATH = REPO_ROOT / "uv.lock"
INSTALL_BETA_PATH = REPO_ROOT / "scripts" / "install-beta.sh"
BUILD_DELIVERABLES_PATH = REPO_ROOT / "scripts" / "build_deliverables.py"
RELEASE_STANDALONE_PATH = REPO_ROOT / "native" / "RawMemoryApp" / "scripts" / "release_standalone.py"
BUILD_APP_PATH = REPO_ROOT / "native" / "RawMemoryApp" / "scripts" / "build_app.sh"
AGENT_INSTALL_DOC_PATH = REPO_ROOT / "docs" / "AGENT_INSTALL.md"
APP_UPDATE_PATH = REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "app_update.py"
EXT_MANIFEST_PATH = REPO_ROOT / "extensions" / "browser" / "manifest.json"
EXT_PACKAGE_PATH = REPO_ROOT / "extensions" / "browser" / "package.json"
EXT_PACKAGE_LOCK_PATH = REPO_ROOT / "extensions" / "browser" / "package-lock.json"
PLUGIN_JSON_PATH = REPO_ROOT / "plugins" / "context-hub" / "plugin.json"


def _pep440_to_release_version(pep440: str) -> str:
    """Convert PEP 440 version (e.g. `0.5.0b9`, `0.5.0rc1`, `0.5.0`) to tag semver (`0.5.0-beta.9`)."""
    match = re.fullmatch(r"(\d+\.\d+\.\d+)(?:(a|b|rc)([1-9]\d*))?", pep440)
    assert match is not None, f"Unsupported [project].version format in pyproject.toml: {pep440!r}"
    core, stage, num = match.groups()
    if stage is None:
        return core
    stage_name = {"a": "alpha", "b": "beta", "rc": "rc"}[stage]
    return f"{core}-{stage_name}.{num}"


def _clean_installer_env(**extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("RAWMEMORY_")
    }
    env["LC_ALL"] = "C"
    env.update(extra)
    return env


def test_pyproject_urls_use_canonical_rawmemory_repo_slug() -> None:
    data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    urls = data.get("project", {}).get("urls", {})
    assert urls.get("Homepage") == "https://rawmemory.app"
    assert urls.get("Repository") == f"https://github.com/{CANONICAL_REPO_SLUG}"
    assert urls.get("Issues") == f"https://github.com/{CANONICAL_REPO_SLUG}/issues"
    assert urls.get("Documentation") == f"https://github.com/{CANONICAL_REPO_SLUG}#readme"
    for key, val in urls.items():
        assert RETIRED_REPO_SLUG not in str(val), (
            f"pyproject.toml [project.urls].{key} references retired slug: {val!r}"
        )


def test_install_beta_shell_syntax_and_canonical_release_slug() -> None:
    syntax = subprocess.run(
        ["bash", "-n", str(INSTALL_BETA_PATH)],
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert syntax.returncode == 0, f"bash -n failed: {syntax.stderr or syntax.stdout}"

    script_text = INSTALL_BETA_PATH.read_text(encoding="utf-8")
    assert f'RELEASE_REPO="${{RAWMEMORY_RELEASE_REPO:-{CANONICAL_REPO_SLUG}}}"' in script_text
    assert RETIRED_REPO_SLUG not in script_text

    # Default dry-run must target canonical GitHub Releases URL for current release tag.
    pep440 = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))["project"]["version"]
    release_ver = _pep440_to_release_version(pep440)
    expected_tag = f"v{release_ver}"

    res_default = subprocess.run(
        ["bash", str(INSTALL_BETA_PATH), "--dry-run"],
        env=_clean_installer_env(),
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert (
        f"https://github.com/{CANONICAL_REPO_SLUG}/releases/download/{expected_tag}"
        in res_default.stdout
    )
    assert RETIRED_REPO_SLUG not in res_default.stdout
    assert f"context_instrumentality-{pep440}-py3-none-any.whl" in res_default.stdout
    assert f"RawMemory-{expected_tag}-darwin-arm64.dmg" in res_default.stdout

    # --tag override must keep using canonical slug while deriving matching asset names.
    res_tag = subprocess.run(
        ["bash", str(INSTALL_BETA_PATH), "--tag", "v0.9.0-beta.2", "--dry-run"],
        env=_clean_installer_env(),
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert (
        f"https://github.com/{CANONICAL_REPO_SLUG}/releases/download/v0.9.0-beta.2"
        in res_tag.stdout
    )
    assert RETIRED_REPO_SLUG not in res_tag.stdout
    assert "context_instrumentality-0.9.0b2-py3-none-any.whl" in res_tag.stdout
    assert "RawMemory-v0.9.0-beta.2-darwin-arm64.dmg" in res_tag.stdout
    assert "read-for-agent-mv3-v0.9.0.zip" in res_tag.stdout

    # RAWMEMORY_RELEASE_REPO env override must remain honored for forks / staging.
    res_override = subprocess.run(
        ["bash", str(INSTALL_BETA_PATH), "--dry-run"],
        env=_clean_installer_env(RAWMEMORY_RELEASE_REPO="example-fork/raw-memory"),
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert (
        f"https://github.com/example-fork/raw-memory/releases/download/{expected_tag}"
        in res_override.stdout
    )


def test_release_scripts_and_agent_install_doc_slug_and_version_parity() -> None:
    pep440 = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))["project"]["version"]
    release_ver = _pep440_to_release_version(pep440)
    expected_tag = f"v{release_ver}"

    # 1. release_standalone.py must download published DMGs from canonical rawmemory/raw-memory.
    standalone_text = RELEASE_STANDALONE_PATH.read_text(encoding="utf-8")
    assert f"https://github.com/{CANONICAL_REPO_SLUG}/releases/download/{{tag}}/{{dmg.name}}" in standalone_text
    assert RETIRED_REPO_SLUG not in standalone_text

    # 2. build_deliverables.py must keep RELEASE_VERSION in lockstep with pyproject.toml
    #    and never reference the retired GitHub slug.
    deliverables_text = BUILD_DELIVERABLES_PATH.read_text(encoding="utf-8")
    assert f'RELEASE_VERSION = "{release_ver}"' in deliverables_text
    assert RETIRED_REPO_SLUG not in deliverables_text

    # 3. install-beta.sh & build_app.sh version strings stay in lockstep with pyproject.toml.
    semver_core = release_ver.split("-", 1)[0]
    installer_text = INSTALL_BETA_PATH.read_text(encoding="utf-8")
    assert f'DEFAULT_RELEASE_TAG="{expected_tag}"' in installer_text
    assert f'WHEEL_FILE="context_instrumentality-{pep440}-py3-none-any.whl"' in installer_text
    assert f'DMG_FILE="RawMemory-{expected_tag}-darwin-arm64.dmg"' in installer_text
    assert f"Raw Memory Core Beta Installer ({expected_tag})" in installer_text
    assert f"(default: {expected_tag})" in installer_text

    build_app_text = BUILD_APP_PATH.read_text(encoding="utf-8")
    assert f'VERSION="${{RAW_MEMORY_APP_VERSION:-{semver_core}}}"' in build_app_text
    assert f'DMG_VERSION="${{RAW_MEMORY_DMG_VERSION:-{release_ver}}}"' in build_app_text
    build_num_match = re.search(r'BUILD_NUM="\$\{RAW_MEMORY_BUILD_NUM:-(\d+)\}"', build_app_text)
    assert build_num_match is not None, "Missing RAW_MEMORY_BUILD_NUM default in build_app.sh"
    beta_050_match = re.fullmatch(r"0\.5\.0-beta\.([1-9]\d*)", release_ver)
    if beta_050_match is not None:
        expected_build_num = 5000 + int(beta_050_match.group(1))
        assert int(build_num_match.group(1)) == expected_build_num, (
            f"build_app.sh RAW_MEMORY_BUILD_NUM default ({build_num_match.group(1)}) "
            f"must equal {expected_build_num} for {release_ver}"
        )

    # 3b. Browser MV3 metadata, plugin manifest, and uv.lock stay in lockstep with pyproject.toml.
    ext_manifest = json.loads(EXT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert ext_manifest.get("version") == semver_core
    assert ext_manifest.get("version_name") == release_ver

    ext_pkg = json.loads(EXT_PACKAGE_PATH.read_text(encoding="utf-8"))
    assert ext_pkg.get("version") == release_ver

    ext_lock = json.loads(EXT_PACKAGE_LOCK_PATH.read_text(encoding="utf-8"))
    assert ext_lock.get("version") == release_ver
    assert ext_lock.get("packages", {}).get("", {}).get("version") == release_ver

    plugin_meta = json.loads(PLUGIN_JSON_PATH.read_text(encoding="utf-8"))
    assert plugin_meta.get("version") == release_ver

    uv_lock = tomllib.loads(UV_LOCK_PATH.read_text(encoding="utf-8"))
    root_pkgs = [
        pkg
        for pkg in uv_lock.get("package", [])
        if isinstance(pkg, dict) and pkg.get("name") == "context-instrumentality"
    ]
    assert len(root_pkgs) == 1, f"Expected 1 context-instrumentality entry in uv.lock, got {len(root_pkgs)}"
    assert root_pkgs[0].get("version") == pep440

    # 4. docs/AGENT_INSTALL.md must point exclusively to canonical rawmemory/raw-memory.
    agent_doc_text = AGENT_INSTALL_DOC_PATH.read_text(encoding="utf-8")
    assert f"> Repository: `https://github.com/{CANONICAL_REPO_SLUG}`" in agent_doc_text
    assert f"git clone https://github.com/{CANONICAL_REPO_SLUG}.git" in agent_doc_text
    assert RETIRED_REPO_SLUG not in agent_doc_text

    # 5. app_update.py GitHub Releases fallback must point to canonical rawmemory/raw-memory.
    from context_eval import app_update

    actual_github_api = app_update.DEFAULT_GITHUB_LATEST_URL
    assert actual_github_api == f"https://api.github.com/repos/{CANONICAL_REPO_SLUG}/releases/latest"
    assert RETIRED_REPO_SLUG not in APP_UPDATE_PATH.read_text(encoding="utf-8")


def test_no_retired_github_slug_in_release_scripts_or_packaging_metadata() -> None:
    """Scan release scripts, app_update.py, pyproject.toml, and docs/AGENT_INSTALL.md.

    Guards strictly against the retired GitHub org/repo slug (`rawmemory/context-instrumentality-project`)
    so legitimate local workspace folder references (e.g. `../context-instrumentality-project/.venv`)
    are never broken.
    """
    retired_pattern = re.compile(
        r"(?:github\.com/|api\.github\.com/repos/)?"
        r"rawmemory/context-instrumentality-project\b",
        re.IGNORECASE,
    )
    targets: list[Path] = [
        PYPROJECT_PATH,
        AGENT_INSTALL_DOC_PATH,
        APP_UPDATE_PATH,
        *sorted((REPO_ROOT / "scripts").glob("*.py")),
        *sorted((REPO_ROOT / "scripts").glob("*.sh")),
        *sorted((REPO_ROOT / "native" / "RawMemoryApp" / "scripts").glob("*.py")),
        *sorted((REPO_ROOT / "native" / "RawMemoryApp" / "scripts").glob("*.sh")),
    ]
    offenders: list[str] = []
    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if retired_pattern.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}")
    assert offenders == [], (
        f"Retired GitHub slug '{RETIRED_REPO_SLUG}' found (must use '{CANONICAL_REPO_SLUG}'):\n"
        + "\n".join(offenders)
    )
