"""Build the internal Apple silicon preview from a clean, relocatable Python and locked wheels."""

import platform
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[3]


def run(*args, **options):
    subprocess.run(args, cwd=ROOT, check=True, **options)


def copy_python(runtime: Path) -> None:
    src = Path(sys.base_prefix).resolve()
    if platform.machine() != "arm64" or sys.version_info[:2] != (3, 12) or sys.platform != "darwin":
        raise RuntimeError("Use uv-managed CPython 3.12 on Apple silicon")
    (runtime / "bin").mkdir(parents=True)
    shutil.copyfile(src / "bin/python3.12", runtime / "bin/python3.12")
    # Never copy a developer's site-packages or linker/build artifacts. Retain the license.
    stdlib = runtime / "lib/python3.12"
    shutil.copytree(
        src / "lib/python3.12",
        stdlib,
        symlinks=True,
        ignore=shutil.ignore_patterns(
            "site-packages",
            "__pycache__",
            "*.pyc",
            "config-3.12-darwin",
            "ensurepip",
            "_tkinter.*",
            "tkinter",
            "idlelib",
            "turtledemo",
            "turtle.py",
        ),
    )
    config = stdlib / "_sysconfigdata__darwin_darwin.py"
    data = config.read_text().replace(str(src), "@RM_PREFIX@")
    config.write_text(
        data
        + """
import sys
build_time_vars = {k: v.replace('@RM_PREFIX@', sys.base_prefix) if isinstance(v, str) else v
                   for k, v in build_time_vars.items()}
"""
    )
    library = runtime / "lib/libpython3.12.dylib"
    shutil.copyfile(src / "lib/libpython3.12.dylib", library)
    run("/usr/bin/install_name_tool", "-id", "@rpath/libpython3.12.dylib", library)


def install_packages(runtime: Path) -> None:
    site = runtime / "lib/python3.12/site-packages"
    with tempfile.TemporaryDirectory() as scratch:
        requirements = Path(scratch) / "requirements.txt"
        with requirements.open("wb") as output:
            run(
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--extra",
                "audio",
                "--no-emit-project",
                "--no-header",
                "--no-annotate",
                stdout=output,
            )
        run("uv", "build", "--wheel", "--out-dir", scratch)
        (wheel,) = Path(scratch).glob("*.whl")
        install = (
            "uv",
            "pip",
            "install",
            "--python",
            sys.executable,
            "--target",
            site,
            "--no-build",
            "--link-mode",
            "copy",
            "--no-compile-bytecode",
        )
        run(*install, "--require-hashes", "-r", requirements)
        run(*install, "--no-deps", wheel)

    # uv generates absolute entry points and install provenance. Use app-relative launchers.
    if (site / "bin").is_dir():
        shutil.rmtree(site / "bin")
    for metadata in ("direct_url.json", "uv_cache.json", "uv_build.json"):
        for item in site.glob(f"*.dist-info/{metadata}"):
            item.unlink()
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    for name, entry in scripts.items():
        module, func = entry.split(":")
        if func != "main" or not all(part.isidentifier() for part in module.split(".")):
            raise ValueError(f"Unrecognized console entry point {name}")
        script = runtime / "bin" / name
        script.write_text('#!/bin/sh\nexec "${0%/*}/python3.12" -IBu -m ' + module + ' "$@"\n')
        script.chmod(0o755)
    (runtime / ".raw-memory-bundled").write_text("1\n")


MACHO_MAGICS = frozenset(
    {
        b"\xcf\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xce",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
        b"\xbf\xba\xfe\xca",
    }
)


def is_macho_binary(path: Path) -> bool:
    """Return True if regular file begins with a 4-byte Mach-O or universal binary magic."""
    if not path.is_file() or path.is_symlink():
        return False
    with path.open("rb") as fh:
        return fh.read(4) in MACHO_MAGICS


def sign_nested(runtime: Path) -> None:
    runtime_resolved = runtime.resolve()
    targets: list[Path] = []
    for item in sorted(runtime.rglob("*")):
        if item.is_symlink():
            if (
                not item.resolve(strict=True).is_relative_to(runtime_resolved)
                or item.readlink().is_absolute()
            ):
                raise RuntimeError(f"Non-portable symlink {item.relative_to(runtime)}")
            continue
        if not item.is_file() or not is_macho_binary(item):
            continue
        targets.append(item)
    for item in targets:
        item.chmod(0o755)
        run("/usr/bin/codesign", "--force", "--sign", "-", item)
        run("/usr/bin/codesign", "--verify", "--strict", item)


def audit_paths(app: Path) -> None:
    paths = {Path.home(), ROOT, Path(sys.base_prefix), app, Path(tempfile.gettempdir())}
    forbidden = {s.encode() for p in paths for s in (str(p), quote(str(p))) if len(str(p)) > 6}
    for item in app.rglob("*"):
        if item.is_file() and not item.is_symlink():
            contents = item.read_bytes()
            if any(pattern in contents for pattern in forbidden):
                raise RuntimeError(f"Build machine path in {item.relative_to(app)}")


def main() -> None:
    app = Path(sys.argv[1]).resolve(strict=True)
    runtime = app / "Contents/Resources/runtime"
    copy_python(runtime)
    install_packages(runtime)
    sign_nested(runtime)
    audit_paths(app)
    with tempfile.TemporaryDirectory() as test_home:
        env = {"HOME": test_home, "PATH": "/nonexistent", "TMPDIR": test_home}
        run(runtime / "bin/python3.12", "-IB", "-c", "import numpy, sherpa_onnx", env=env)
        run(runtime / "bin/raw-memory", "--version", env=env)
        run(runtime / "bin/raw-memory-eval", "--help", env=env, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
