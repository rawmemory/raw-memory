"""Exercise the packaging step with synthetic load commands, without signing a file."""

import os
import subprocess
from pathlib import Path


def test_strip_and_remove_only_toolchain_search_paths_before_signing(tmp_path):
    script = (Path(__file__).parents[1] / "native/RawMemoryApp/scripts/build_app.sh").read_text()
    start = script.index('PACKAGED_BIN="')
    end = script.index("# Generate macOS AppIcon", start)
    assert script.index('cp "${BIN_PATH}"') < start < end < script.index("codesign --force")
    procedure = (
        script[start:end]
        .replace("/usr/bin/strip", "record_strip")
        .replace("/usr/bin/otool", "list_commands")
        .replace("/usr/bin/install_name_tool", "record_remove")
    )
    bin_dir = tmp_path / "Mock Mac.app" / "Contents" / "MacOS"
    bin_dir.mkdir(parents=True)
    target = bin_dir / "Mock Binary"
    target.write_bytes(b"\0mock")
    source = tmp_path / "Private Checkout"
    toolchain = (
        "/Volumes/Build Disk/Xcode.app/Toolchains/XcodeDefault.xctoolchain/usr/lib/swift-6.2/macosx"
    )
    commands = [
        ("LC_RPATH", "/usr/lib/swift"),
        ("LC_RPATH", "@executable_path/../Frameworks"),
        ("LC_LOAD_DYLIB", toolchain),
        ("LC_RPATH", toolchain),
    ]
    listing = "\n".join(
        f" cmd {kind}\n cmdsize 88\n path {path} (offset 12)" for kind, path in commands
    )
    harness = """set -euo pipefail
record_strip() { printf 'strip:%s:%s\\n' "$1" "$2"; }
list_commands() { printf '%s\\n' "$LISTING"; }
record_remove() { printf 'remove:%s:%s:%s\\n' "$1" "$2" "$3"; }
"""
    env = {
        "MACOS_DIR": str(bin_dir),
        "EXECUTABLE_NAME": target.name,
        "REPO_ROOT": str(source),
        "LISTING": listing,
        "PATH": "/usr/bin:/bin",
    }
    args = ["/bin/bash", "-c", harness + procedure]
    ok = subprocess.run(args, env=env, check=True, text=True, capture_output=True)
    assert ok.stdout.splitlines() == [
        f"strip:-S:{target}",
        f"remove:-delete_rpath:{toolchain}:{target}",
    ]
    target.write_bytes(b"\0" + os.fsencode(source / "File.swift"))
    leak = subprocess.run(args, env=env, text=True, capture_output=True)
    assert leak.returncode != 0
    assert "checkout path" in leak.stderr
    assert str(source) not in leak.stderr
