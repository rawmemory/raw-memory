"""Refresh the installer's embedded macOS wheel allowlist from uv.lock, offline."""

from __future__ import annotations

import argparse
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

from packaging.requirements import Requirement
from packaging.tags import compatible_tags, cpython_tags, mac_platforms
from packaging.utils import parse_wheel_filename

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "install-beta.sh"
START = """cat > "$WORK_DIR/runtime.txt" <<'RAW_MEMORY_WHEELS'\n"""
END = "RAW_MEMORY_WHEELS\n"


def _locked_runtime() -> list[Requirement]:
    # Let uv resolve transitive dependencies and extras. Do not reimplement its resolver.
    output = subprocess.check_output(
        [
            "uv",
            "export",
            "--offline",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-header",
            "--no-hashes",
            "--no-annotate",
        ],
        cwd=ROOT,
        text=True,
    )
    return [Requirement(line) for line in output.splitlines() if line.strip()]


def _wheel_hashes(arch: str, requirements: list[Requirement]) -> dict[str, set[str]]:
    env = {
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "os_name": "posix",
        "platform_machine": arch,
        "platform_system": "Darwin",
        "python_version": "3.12",
        "python_full_version": "3.12.0",
        "sys_platform": "darwin",
    }
    platforms = list(mac_platforms(version=(14, 0), arch=arch))
    tags = set(cpython_tags((3, 12), ["cp312"], platforms))
    tags.update(compatible_tags((3, 12), "cp312", platforms))
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    result: dict[str, set[str]] = {}
    for requirement in requirements:
        if requirement.marker and not requirement.marker.evaluate(env):
            continue
        pin = f"{requirement.name}{requirement.specifier}"
        (package,) = [p for p in packages if f"{p['name']}=={p['version']}" == pin]
        hashes = set()
        for wheel in package.get("wheels", []):
            name = unquote(urlsplit(wheel["url"]).path.split("/")[-1])
            if tags.intersection(parse_wheel_filename(name)[-1]):
                hashes.add(wheel["hash"])
        if not hashes or not all(h.startswith("sha256:") for h in hashes):
            raise ValueError(f"Missing hashed macOS CPython 3.12 wheels for {pin} on {arch}")
        result[pin] = hashes
    return result


def render() -> str:
    requirements = _locked_runtime()
    arm = _wheel_hashes("arm64", requirements)
    intel = _wheel_hashes("x86_64", requirements)
    if not arm or arm.keys() != intel.keys():
        raise ValueError("Check platform-specific dependency markers before updating the installer")
    return "".join(
        pin + "".join(f" --hash={digest}" for digest in sorted(arm[pin] | intel[pin])) + "\n"
        for pin in sorted(arm)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Refresh the installer in place")
    args = parser.parse_args()
    before, rest = INSTALLER.read_text().split(START)
    locked, after = rest.split(END)
    expected = render()
    if locked == expected:
        print("macOS runtime wheels match uv.lock")
    elif args.write:
        INSTALLER.write_text(before + START + expected + END + after)
    else:
        raise SystemExit("Run uv run python scripts/sync_installer_requirements.py --write")


if __name__ == "__main__":
    main()
