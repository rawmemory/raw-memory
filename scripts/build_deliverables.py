#!/usr/bin/env python3
"""Build reproducible, 100% platform-neutral core deliverable artifacts for Raw Memory.

Outputs strictly into gitignored `dist/deliverables/` with a SHA-256 `MANIFEST.json`:
  1. `python/`: `context_instrumentality-*.whl` + `.tar.gz` + `.sha256`
  2. `browser-mv3/`: `read-for-agent-mv3-v*.zip` + `.sha256` (after running `vitest` + `tsc` + `esbuild`)
  3. `macos-app/`: clean, platform-neutral `Raw Memory.app` + `RawMemory-v*.dmg` (on macOS)

Third-party IM / social connectors are distributed separately as community `.rmplugin` packages.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_ROOT = REPO_ROOT / "dist" / "deliverables"
RELEASE_VERSION = "0.5.0-beta.9"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    print(f"[deliverables] $ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=str(cwd or REPO_ROOT), env=env, check=True)


def _verify_clean_adhoc_signature(app_bundle: Path) -> None:
    """Enforce LESSONS.md L8: public release `.app` bundles must use clean ad-hoc signing."""
    if not app_bundle.exists():
        raise RuntimeError(f"Expected macOS app bundle missing: {app_bundle}")
    res = subprocess.run(
        ["/usr/bin/codesign", "-dvv", str(app_bundle)],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [line.strip() for line in (res.stderr or "").splitlines()]
    has_team_not_set = "TeamIdentifier=not set" in lines
    has_adhoc_sig = "Signature=adhoc" in lines
    has_authority = any(line.startswith("Authority=") for line in lines)
    if not has_team_not_set or not has_adhoc_sig or has_authority:
        raise RuntimeError(
            "L8 clean ad-hoc signing check failed for public macOS app bundle: "
            "expected TeamIdentifier=not set and Signature=adhoc with no personal Authority"
        )


def _check_packaged_skills(wheel: Path) -> None:
    """Validate installed skill bytes, including the single-source recall plugin."""
    expected = {
        f"context_hub/bundled_skills/{path.parent.name}/SKILL.md": path
        for path in (REPO_ROOT / "skills").glob("*/SKILL.md")
    }
    if not expected:
        raise RuntimeError("Missing source SKILL.md files")
    expected["context_hub/agent_assets/context-recall/SKILL.md"] = (
        REPO_ROOT / "plugins/context-hub/skills/context-recall/SKILL.md"
    )
    with zipfile.ZipFile(wheel) as archive:
        entries = archive.namelist()
        for member, source in expected.items():
            if entries.count(member) != 1 or archive.read(member) != source.read_bytes():
                raise RuntimeError(f"{wheel.name} differs from source or is missing {member}")


def _check_packaged_benchmarks(wheel: Path) -> None:
    """Validate frozen benchmark suite and manifest bytes inside the release wheel."""
    expected = {
        "context_eval/bundled_benchmarks/rawmemory_bench_v1.json": (
            REPO_ROOT / "benchmarks/suites/rawmemory_bench_v1.json"
        ),
        "context_eval/bundled_benchmarks/manifest.json": (
            REPO_ROOT / "benchmarks/manifest.json"
        ),
    }
    with zipfile.ZipFile(wheel) as archive:
        entries = archive.namelist()
        for member, source in expected.items():
            if entries.count(member) != 1 or archive.read(member) != source.read_bytes():
                raise RuntimeError(f"{wheel.name} differs from source or is missing {member}")


def build_python_packages() -> list[dict[str, Any]]:
    py_dir = OUT_ROOT / "python"
    if py_dir.exists():
        shutil.rmtree(py_dir)
    py_dir.mkdir(parents=True, exist_ok=True)
    _run(["uv", "build", "--out-dir", str(py_dir)])

    wheels = sorted(py_dir.glob("*.whl"))
    if not wheels:
        raise RuntimeError("No Python wheel produced by `uv build`")

    pep440 = re.sub(r"-beta\.(\d+)$", r"b\1", RELEASE_VERSION)
    for wheel in wheels:
        if not wheel.name.startswith(f"context_instrumentality-{pep440}-"):
            raise RuntimeError(f"Wheel {wheel.name} does not match release {RELEASE_VERSION}")
        _check_packaged_skills(wheel)
        _check_packaged_benchmarks(wheel)

    artifacts: list[dict[str, Any]] = []
    for f in sorted(py_dir.iterdir()):
        if f.is_file() and (f.suffix == ".whl" or f.name.endswith(".tar.gz")):
            digest = _sha256(f)
            (py_dir / f"{f.name}.sha256").write_text(f"{digest}  {f.name}\n", encoding="utf-8")
            artifacts.append(
                {
                    "kind": "python_wheel" if f.suffix == ".whl" else "python_sdist",
                    "path": str(f.relative_to(OUT_ROOT)),
                    "bytes": f.stat().st_size,
                    "sha256": digest,
                }
            )
    return artifacts


def build_browser_mv3() -> list[dict[str, Any]]:
    ext_root = REPO_ROOT / "extensions" / "browser"
    _run(["npm", "--prefix", str(ext_root), "test"])
    _run(["npm", "--prefix", str(ext_root), "run", "package"])

    mv3_dir = OUT_ROOT / "browser-mv3"
    if mv3_dir.exists():
        shutil.rmtree(mv3_dir)
    mv3_dir.mkdir(parents=True, exist_ok=True)

    rel_dir = ext_root / "dist-release"
    artifacts: list[dict[str, Any]] = []
    source_manifest = json.loads((ext_root / "manifest.json").read_text(encoding="utf-8"))
    if source_manifest.get("version_name") != RELEASE_VERSION:
        raise RuntimeError("Browser version_name does not match release")
    version = source_manifest["version"]
    current = rel_dir / f"read-for-agent-mv3-v{version}.zip"
    with zipfile.ZipFile(current) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        for key in ("version", "version_name", "manifest_version"):
            if manifest.get(key) != source_manifest.get(key):
                raise RuntimeError(f"Browser extension version mismatch for {key}")
    dst = mv3_dir / current.name
    shutil.copy2(current, dst)
    digest = _sha256(dst)
    (mv3_dir / f"{dst.name}.sha256").write_text(f"{digest}  {dst.name}\n", encoding="utf-8")
    artifacts.append(
        {
            "kind": "browser_mv3_zip",
            "path": str(dst.relative_to(OUT_ROOT)),
            "unpacked_dir": str((ext_root / "dist").relative_to(REPO_ROOT)),
            "bytes": dst.stat().st_size,
            "sha256": digest,
        }
    )
    return artifacts


def build_macos_desktop_app() -> list[dict[str, Any]]:
    if platform.system() != "Darwin":
        return []
    script = REPO_ROOT / "native" / "RawMemoryApp" / "scripts" / "build_app.sh"
    if not script.is_file():
        return []
    app_out = OUT_ROOT / "macos-app"
    # L8: Force clean ad-hoc signing and never inherit a personal SIGN_IDENTITY from the caller shell.
    build_env = dict(os.environ)
    build_env["SIGN_IDENTITY"] = "-"
    build_env.pop("CODESIGN_IDENTITY", None)
    _run(["bash", str(script), "--dmg", f"--out-dir={app_out}"], env=build_env)
    app_bundle = app_out / "Raw Memory.app"
    _verify_clean_adhoc_signature(app_bundle)
    artifacts: list[dict[str, Any]] = []
    version = os.environ.get("RAW_MEMORY_DMG_VERSION") or RELEASE_VERSION
    if version != RELEASE_VERSION:
        raise RuntimeError("Desktop version does not match release")
    dmg = app_out / f"RawMemory-v{version}-darwin-{platform.machine()}.dmg"
    artifacts.append(
        {
            "kind": "macos_desktop_dmg",
            "path": str(dmg.relative_to(OUT_ROOT)),
            "app_bundle": str(app_bundle.relative_to(OUT_ROOT)),
            "arch": platform.machine(),
            "bytes": dmg.stat().st_size,
            "sha256": _sha256(dmg),
        }
    )
    return artifacts


def main() -> int:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    # Remove any legacy platform-specific artifact folders
    legacy_ocr = OUT_ROOT / "macos-wechat-ocr"
    if legacy_ocr.exists():
        shutil.rmtree(legacy_ocr)

    py_artifacts = build_python_packages()
    mv3_artifacts = build_browser_mv3()
    macos_artifacts = build_macos_desktop_app()
    dmg_rel = (
        macos_artifacts[0]["path"]
        if macos_artifacts
        else f"macos-app/RawMemory-v{RELEASE_VERSION}-darwin-arm64.dmg"
    )

    manifest: dict[str, Any] = {
        "release_version": RELEASE_VERSION,
        "platform": platform.system(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "artifacts": [
            *py_artifacts,
            *mv3_artifacts,
            *macos_artifacts,
        ],
        "quickstart": {
            "one_line_install": "curl -fsSL https://rawmemory.app/install-beta.sh | bash",
            "install_macos_app": f"Open dist/deliverables/{dmg_rel} and drag Raw Memory.app to /Applications",
            "install_services": "uv run raw-collectors service install",
            "check_readiness": "uv run raw-collectors readiness",
            "load_mv3_extension": "Open chrome://extensions -> Developer mode -> Load unpacked -> ~/.local/share/context-hub-v2/extensions/browser/dist",
            "install_plugins": "Open Raw Memory -> Connectors -> Install .rmplugin or community registry URL",
        },
    }
    manifest_path = OUT_ROOT / "MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[deliverables] Wrote {manifest_path}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
