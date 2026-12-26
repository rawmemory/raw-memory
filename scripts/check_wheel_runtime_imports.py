#!/usr/bin/env python3
"""Shift-Left Guard #1: Static AST gate for clean-wheel runtime top-level imports.

Ensures every non-optional module-level import across workspace runtime packages
(`packages/{hub,collectors,eval,vault}/src/`) resolves to one of:
  1. Python standard library (`sys.stdlib_module_names` + `sys.builtin_module_names`)
  2. Workspace internal packages (from `pyproject.toml` wheel config & `src/` roots)
  3. Declared runtime dependencies in `pyproject.toml` `[project].dependencies`
     (including explicit PyPI dist->import aliases and guaranteed framework sub-packages).

Prevents dev/optional-only packages (e.g. `pytest`, `httpx`, `numpy`, or undeclared
`packaging`) from crashing clean wheel installations at import time.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_REEXEC_ENV = "_RAW_MEMORY_WHEEL_IMPORT_GATE_REEXEC"

# Default workspace runtime source directories scanned relative to repo root.
DEFAULT_SRC_REL_DIRS: tuple[str, ...] = (
    "packages/hub/src",
    "packages/collectors/src",
    "packages/eval/src",
    "packages/vault/src",
)

# Explicit PyPI distribution-name -> top-level import module aliases (only enabled
# when the distribution itself is declared in `[project].dependencies`).
DIST_TO_IMPORT_ALIASES: dict[str, tuple[str, ...]] = {
    "attrs": ("attrs", "attr"),
    "beautifulsoup4": ("bs4",),
    "opencv-python": ("cv2",),
    "pillow": ("PIL",),
    "pycryptodome": ("Crypto",),
    "pyjwt": ("jwt",),
    "python-dateutil": ("dateutil",),
    "python-multipart": ("multipart", "python_multipart"),
    "pyyaml": ("yaml",),
    "scikit-learn": ("sklearn",),
}

# Narrow, explicitly documented framework sub-packages guaranteed by declared
# direct runtime dependencies (only enabled when the parent distribution is
# declared in `[project].dependencies`). Never includes dev/indirect tooling
# like `packaging`, `pytest`, or `httpx`.
FRAMEWORK_GUARANTEED_MODULES: dict[str, tuple[str, ...]] = {
    "fastapi": ("starlette", "anyio"),
    "mcp": ("anyio", "starlette"),
    "starlette": ("anyio",),
}

_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_OPTIONAL_EXCEPT_NAMES = frozenset(
    {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
)


def _python_version_at_least(exe: str, major: int, minor: int) -> bool:
    try:
        res = subprocess.run(
            [exe, "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return False
        parts = res.stdout.strip().split()
        return len(parts) == 2 and (int(parts[0]), int(parts[1])) >= (major, minor)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _git_common_repo_root(repo_root: Path) -> Path | None:
    """Resolve the primary checkout root when invoked from a linked git worktree."""
    dot_git = repo_root / ".git"
    if not dot_git.is_file():
        return None
    try:
        raw = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.startswith("gitdir:"):
        return None
    gitdir_text = raw.split(":", 1)[1].strip()
    if not gitdir_text:
        return None
    gitdir = Path(gitdir_text)
    gitdir = gitdir.resolve() if gitdir.is_absolute() else (repo_root / gitdir).resolve()
    if gitdir.parent.name == "worktrees" and len(gitdir.parents) >= 3 and gitdir.parents[1].name == ".git":
        return gitdir.parents[2]
    return None


def _discover_reexec_python_candidates(repo_root: Path) -> list[str]:
    """Build ordered Python >= 3.11 re-exec candidates without hardcoding folder names."""
    candidates: list[str] = []
    active_venv = os.environ.get("VIRTUAL_ENV")
    if active_venv:
        candidates.append(str(Path(active_venv) / "bin" / "python3"))
    candidates.append(str(repo_root / ".venv" / "bin" / "python3"))
    common_root = _git_common_repo_root(repo_root)
    if common_root is not None and common_root != repo_root:
        candidates.append(str(common_root / ".venv" / "bin" / "python3"))
    for name in ("python3.14", "python3.13", "python3.12", "python3.11"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    return candidates


def _maybe_reexec_python311() -> None:
    """Re-exec with Python >= 3.11 if invoked via macOS system `/usr/bin/python3` (3.9)."""
    if sys.version_info >= (3, 11) or os.environ.get(_REEXEC_ENV) == "1":
        return

    repo_root = Path(__file__).resolve().parents[1]
    candidates = _discover_reexec_python_candidates(repo_root)

    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen or not os.path.isfile(cand) or not os.access(cand, os.X_OK):
            continue
        seen.add(cand)
        if _python_version_at_least(cand, 3, 11):
            env = dict(os.environ)
            env[_REEXEC_ENV] = "1"
            os.execve(cand, [cand, *sys.argv], env)

    sys.stderr.write(
        "ERROR: scripts/check_wheel_runtime_imports.py requires Python >= 3.11 "
        "(for stdlib `tomllib`, `sys.stdlib_module_names`, and Python 3.12 AST parsing).\n"
    )
    sys.exit(2)


@dataclass(frozen=True)
class ImportViolation:
    path: Path
    rel_path: str
    lineno: int
    top_module: str
    full_module: str

    def format(self) -> str:
        detail = (
            f" (from '{self.full_module}')"
            if self.full_module != self.top_module
            else ""
        )
        return (
            f"{self.rel_path}:{self.lineno}: undeclared top-level runtime import "
            f"'{self.top_module}'{detail} — declare in pyproject.toml [project].dependencies "
            f"or guard behind try/except ImportError / if TYPE_CHECKING"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.rel_path,
            "lineno": self.lineno,
            "top_module": self.top_module,
            "full_module": self.full_module,
        }


def normalize_dist_name(spec: str) -> str:
    """Extract and PEP-503-normalize the distribution name from a PEP 508 dependency string."""
    match = _PEP508_NAME_RE.match(spec or "")
    if not match:
        return ""
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


def load_declared_runtime_modules(pyproject_path: Path) -> tuple[set[str], set[str]]:
    """Parse `pyproject.toml` and return `(allowed_third_party_modules, internal_packages)`."""
    import tomllib

    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project") or {}
    deps = project.get("dependencies") or []
    if not isinstance(deps, list):
        raise ValueError(f"[project].dependencies in {pyproject_path} must be a list")

    allowed_third_party: set[str] = set()
    for raw_spec in deps:
        if not isinstance(raw_spec, str):
            continue
        dist = normalize_dist_name(raw_spec)
        if not dist:
            continue
        allowed_third_party.add(dist.replace("-", "_"))
        for alias in DIST_TO_IMPORT_ALIASES.get(dist, ()):
            allowed_third_party.add(alias)
        for sub_mod in FRAMEWORK_GUARANTEED_MODULES.get(dist, ()):
            allowed_third_party.add(sub_mod)

    internal_packages: set[str] = set()
    hatch_pkgs = (
        (((data.get("tool") or {}).get("hatch") or {}).get("build") or {})
        .get("targets", {})
        .get("wheel", {})
        .get("packages", [])
    )
    if isinstance(hatch_pkgs, list):
        for entry in hatch_pkgs:
            if isinstance(entry, str) and entry.strip():
                internal_packages.add(Path(entry.strip()).name)

    return allowed_third_party, internal_packages


def discover_src_internal_modules(src_dirs: list[Path]) -> set[str]:
    """Discover top-level packages and modules directly under workspace `src/` roots."""
    found: set[str] = set()
    for src_dir in src_dirs:
        if not src_dir.is_dir():
            continue
        for child in src_dir.iterdir():
            if child.name.startswith(".") or child.name == "__pycache__":
                continue
            if child.is_dir() and (child / "__init__.py").is_file():
                found.add(child.name)
            elif child.is_file() and child.suffix == ".py" and child.stem != "__init__":
                found.add(child.stem)
    return found


def _is_type_checking_guard(test: ast.expr) -> bool:
    """Return True if an `if` condition guards a `TYPE_CHECKING`-only block."""
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_is_type_checking_guard(v) for v in test.values)
    return False


def _except_handler_catches_import_error(handler: ast.ExceptHandler) -> bool:
    """Return True if an `except` handler catches `ImportError`/`ModuleNotFoundError`/bare."""
    if handler.type is None:
        return True
    elts = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    for elt in elts:
        if isinstance(elt, ast.Name) and elt.id in _OPTIONAL_EXCEPT_NAMES:
            return True
        if isinstance(elt, ast.Attribute) and elt.attr in _OPTIONAL_EXCEPT_NAMES:
            return True
    return False


def extract_non_optional_top_level_imports(
    source: str, filename: str = "<string>"
) -> list[tuple[int, str, str]]:
    """Return `(lineno, top_module, full_module)` for every non-optional module-level import.

    Recurses into module-level control flow (`if`, `try`, `with`, `for`, `while`, `match`,
    and `class` bodies which execute at import time), while skipping:
      - Function bodies (`def` / `async def`, which execute lazily at call time)
      - `if TYPE_CHECKING:` branches
      - `try:` / `else:` bodies guarded by `except ImportError` / `ModuleNotFoundError`
    """
    tree = ast.parse(source, filename=filename)
    found: list[tuple[int, str, str]] = []
    try_star_cls = getattr(ast, "TryStar", None)
    match_cls = getattr(ast, "Match", None)

    def _visit_stmts(stmts: list[ast.stmt], *, in_optional_try: bool = False) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(stmt, ast.Import):
                if not in_optional_try:
                    for alias in stmt.names:
                        top = alias.name.split(".", 1)[0]
                        found.append((stmt.lineno, top, alias.name))
            elif isinstance(stmt, ast.ImportFrom):
                if not in_optional_try and stmt.level == 0 and stmt.module:
                    top = stmt.module.split(".", 1)[0]
                    found.append((stmt.lineno, top, stmt.module))
            elif isinstance(stmt, ast.If):
                if not _is_type_checking_guard(stmt.test):
                    _visit_stmts(stmt.body, in_optional_try=in_optional_try)
                _visit_stmts(stmt.orelse, in_optional_try=in_optional_try)
            elif isinstance(stmt, ast.Try) or (
                try_star_cls is not None and isinstance(stmt, try_star_cls)
            ):
                catches_import = any(
                    _except_handler_catches_import_error(h) for h in stmt.handlers
                )
                _visit_stmts(stmt.body, in_optional_try=in_optional_try or catches_import)
                for handler in stmt.handlers:
                    _visit_stmts(handler.body, in_optional_try=in_optional_try)
                _visit_stmts(stmt.orelse, in_optional_try=in_optional_try or catches_import)
                _visit_stmts(stmt.finalbody, in_optional_try=in_optional_try)
            elif isinstance(stmt, (ast.With, ast.AsyncWith, ast.ClassDef)):
                _visit_stmts(stmt.body, in_optional_try=in_optional_try)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                _visit_stmts(stmt.body, in_optional_try=in_optional_try)
                _visit_stmts(stmt.orelse, in_optional_try=in_optional_try)
            elif match_cls is not None and isinstance(stmt, match_cls):
                for case in stmt.cases:
                    _visit_stmts(case.body, in_optional_try=in_optional_try)

    _visit_stmts(tree.body)
    return found


def find_undeclared_runtime_imports(
    repo_root: Path,
    *,
    pyproject_path: Path | None = None,
    src_dirs: list[Path] | None = None,
) -> tuple[int, list[ImportViolation]]:
    """Scan workspace runtime packages and return `(files_scanned, violations)`."""
    root = repo_root.resolve()
    pyproj = (pyproject_path or (root / "pyproject.toml")).resolve()
    if not pyproj.is_file():
        raise FileNotFoundError(f"pyproject.toml not found at {pyproj}")

    resolved_src_dirs = (
        [d.resolve() for d in src_dirs]
        if src_dirs is not None
        else [(root / rel).resolve() for rel in DEFAULT_SRC_REL_DIRS]
    )

    declared_third_party, hatch_internal = load_declared_runtime_modules(pyproj)
    src_internal = discover_src_internal_modules(resolved_src_dirs)
    stdlib_modules = (
        set(sys.stdlib_module_names) | set(sys.builtin_module_names) | {"__future__"}
    )
    allowed_modules = stdlib_modules | hatch_internal | src_internal | declared_third_party

    violations: list[ImportViolation] = []
    files_scanned = 0

    for src_dir in resolved_src_dirs:
        if not src_dir.is_dir():
            continue
        for py_file in sorted(src_dir.rglob("*.py")):
            files_scanned += 1
            source = py_file.read_text(encoding="utf-8")
            try:
                rel_path = str(py_file.relative_to(root))
            except ValueError:
                rel_path = str(py_file)
            for lineno, top_module, full_module in extract_non_optional_top_level_imports(
                source, filename=rel_path
            ):
                if top_module not in allowed_modules:
                    violations.append(
                        ImportViolation(
                            path=py_file,
                            rel_path=rel_path,
                            lineno=lineno,
                            top_module=top_module,
                            full_module=full_module,
                        )
                    )

    violations.sort(key=lambda v: (v.rel_path, v.lineno, v.top_module))
    return files_scanned, violations


def main(argv: list[str] | None = None) -> int:
    _maybe_reexec_python311()
    parser = argparse.ArgumentParser(
        description=(
            "Static AST gate ensuring all non-optional top-level imports across "
            "packages/{hub,collectors,eval,vault}/src/ are stdlib, internal, or "
            "declared in pyproject.toml [project].dependencies."
        )
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root containing pyproject.toml and packages/*/src/.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    files_scanned, violations = find_undeclared_runtime_imports(args.root)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": len(violations) == 0,
                    "files_scanned": files_scanned,
                    "violations": [v.to_dict() for v in violations],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif violations:
        sys.stderr.write(
            f"[FAIL] check_wheel_runtime_imports: {len(violations)} undeclared top-level "
            f"runtime import(s) across {files_scanned} files:\n"
        )
        for v in violations:
            sys.stderr.write(f"  - {v.format()}\n")
    else:
        print(
            f"[OK] check_wheel_runtime_imports: scanned {files_scanned} files, "
            "0 undeclared top-level runtime imports."
        )
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
