"""Check installer byte identity across a release without fetching or executing it."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/install-beta.sh"
GUIDE = ROOT / "docs/AGENT_INSTALL.md"
PIN = re.compile(r'^  expected_sha256="([a-f0-9]{64})"$', re.MULTILINE)
TAG = re.compile(rb'^DEFAULT_RELEASE_TAG="([a-zA-Z0-9.+_-]+)"$', re.MULTILINE)


def check_release(
    manifest: Path,
    *,
    tag: str,
    digest: str,
    size: int,
) -> None:
    data = json.loads(manifest.read_text())
    if re.search(r"\|\s*(?:ba)?sh\b", str(data.get("one_line_install", ""))):
        raise ValueError("Release still advertises an unchecked shell pipeline")
    entries = [
        item
        for item in data["assets"]
        if item.get("kind") == "installer_script" or item.get("filename") == "install-beta.sh"
    ]
    if len(entries) != 1:
        raise ValueError("Expected exactly one installer in the release manifest")
    entry = entries[0]
    if (
        data["release_tag"] != tag
        or entry.get("filename") != "install-beta.sh"
        or entry.get("kind") != "installer_script"
        or entry.get("sha256") != digest
        or entry.get("bytes") != size
        or entry.get("release_download_url")
        != (f"https://github.com/rawmemory/raw-memory/releases/download/{tag}/install-beta.sh")
    ):
        raise ValueError("Release metadata does not match the reviewed installer")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write-guide-pin", action="store_true", help="Use only the local reviewed installer"
    )
    parser.add_argument("--manifest", type=Path, help="Staged or downloaded RELEASE_MANIFEST.json")
    parser.add_argument(
        "--installer-copy",
        type=Path,
        action="append",
        default=[],
        help="Compare a mirror or saved /install response",
    )
    parser.add_argument(
        "--guide-copy",
        type=Path,
        action="append",
        default=[],
        help="Compare a mirror or saved /agent-install.md response",
    )
    parser.add_argument("--beta-template", type=Path, help="Website scripts/beta-page.html.in")
    args = parser.parse_args()

    content = SCRIPT.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    (tag,) = TAG.findall(content)
    tag = tag.decode()
    guide = GUIDE.read_text()
    (pin,) = PIN.findall(guide)
    if args.write_guide_pin:
        guide = PIN.sub(f'  expected_sha256="{digest}"', guide)
    elif pin != digest:
        raise SystemExit(
            "Installer SHA mismatch. Review the changes before using --write-guide-pin."
        )
    if args.manifest:
        check_release(args.manifest, tag=tag, digest=digest, size=len(content))
    for path in args.installer_copy:
        if path.read_bytes() != content:
            raise SystemExit(f"Installer copy differs: {path}")
    for path in args.guide_copy:
        if path.read_bytes() != guide.encode():
            raise SystemExit(f"Guide copy differs: {path}")
    if args.beta_template:
        pins = re.findall(
            r'id="installer-sha">SHA-256: ([0-9a-f]{64})<', args.beta_template.read_text()
        )
        if pins != [digest]:
            raise SystemExit("Beta page installer pin differs")
    if args.write_guide_pin:
        GUIDE.write_text(guide)
    print(f"{tag}  {len(content)} bytes  SHA-256 {digest}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SystemExit(f"Installer integrity check failed: {exc}") from exc
