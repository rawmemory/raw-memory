"""Install or remove the reviewed Skill in the current user's local client, Python 3.9+."""

import hashlib
import os
import sys
from pathlib import Path

TARGET = "__TARGET__"
SOURCE = "__SOURCE__"
FILES = "__FILES__"


def check_path(root, relative):
    path = root
    for part in relative.parts:
        if part in ("..", "/") or (path / part).is_symlink():
            raise SystemExit("Unsafe path. No changes made.")
        path = path / part
    return path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(args):
    if args not in ([], ["remove"]):
        raise SystemExit("Usage: python3 install.py [remove]")
    if not TARGET.startswith(".") or not SOURCE.startswith(("skills/", "plugins/")):
        raise SystemExit("Use a built package.")
    root = Path(__file__).resolve().parent
    home = Path.home()
    target = Path(TARGET)
    if TARGET == ".codex/skills" and os.environ.get("CODEX_HOME"):
        profile = Path(os.environ["CODEX_HOME"])
        if (not profile.is_absolute() or ".." in profile.parts or profile == home
                or not profile.is_relative_to(home) or any(ch in str(profile) for ch in ("\n", "\r"))):
            raise SystemExit("Use a Codex profile inside the current home directory.")
        target = profile.relative_to(home) / "skills"
    folder = check_path(home, target / "raw-memory")
    source = check_path(root, Path(SOURCE))
    if args and not folder.exists():
        return
    # Compare every byte before touching any file, including on uninstall.
    pairs = []
    for item, sha in FILES.items():
        src = check_path(source, Path(item))
        dst = check_path(folder, Path(item))
        if not args and (not src.is_file() or digest(src) != sha):
            raise SystemExit("Package integrity check failed.")
        if dst.exists() and (not dst.is_file() or digest(dst) != sha):
            raise SystemExit("Local skill differs. Keep it or move it aside first.")
        pairs.append((src, dst))
    if args:
        for _, dst in pairs:
            dst.unlink(missing_ok=True)
        parents = {dst.parent for _, dst in pairs}
        for path in [*sorted(parents, key=lambda p: -len(p.parts)), folder]:
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
        print("已移除技能，保留本地记忆。 Skill removed. Memories retained.")
        return
    os.umask(0o077)
    created = []
    try:
        for src, dst in pairs:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists():
                with dst.open("xb") as out:
                    created.append(dst)
                    out.write(src.read_bytes())
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    print(
        "打开新对话，试着说「记住，我喜欢先看结论」。 Start a new chat and ask to save a preference."
    )


if __name__ == "__main__":
    main(sys.argv[1:])
