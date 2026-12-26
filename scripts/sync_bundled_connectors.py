"""Import reviewed community Python sources from a local release checkout. No network access."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "packages/eval/src/context_eval"
DEST = EVAL / "connector_assets"
sys.path.insert(0, str(EVAL))
import bundled_scope as scope  # noqa: E402

from context_eval.bundled_connectors import assemble_bundle  # noqa: E402

VERSION = "0.3.2"


def _trim(text: str, start: str, end: str, replacement: str = "") -> str:
    """Fail whenever a reviewed patch no longer matches the upstream script."""
    if text.count(start) != 1:
        raise ValueError(f"Review upstream block starting with {start!r}")
    i = text.index(start)
    return text[:i] + replacement + text[text.index(end, i + len(start)) :]


def _replace(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"Review upstream line containing {old!r}")
    return text.replace(old, new)


def _driver(slug: str, data: bytes) -> bytes:
    text = data.decode()
    # The integrated version may never add an implicit inbox or read an application's database.
    if slug == "apple-calendar":
        text = _replace(text, 'ics_roots = [rt.data_dir / "inbox" / "calendar"]', "ics_roots = []")
        text = _replace(text, "if i and (root.is_symlink()", "if (root.is_symlink()")
    if slug == "lark-calendar":
        # A user-selected list replaces the implicit primary calendar.
        text = _trim(
            text,
            '        cal_ids = ["primary"]',
            "        completed_cals:",
            '        cal_ids = parse_csv_list(cfg.get("calendar_ids")) or ["primary"]\n\n',
        )
    if slug == "mail":
        text = _trim(text, "  - Optional read-only Apple Mail", "\n")
        text = _replace(text, '            "read_apple_mail_emlx": False,\n', "")
        text = _replace(text, 'roots = [rt.data_dir / "inbox" / "mail"]', "roots = []")
        text = _trim(text, "def _collect_apple_mail_records(", "def _collect_remote_page(")
        text = _trim(
            text, '    if cfg.get("read_apple_mail_emlx")', '    if cfg.get("enable_gmail_cli")'
        )
        text = _trim(text, '        if prov == "apple_mail":', '        if prov == "gmail":')
        text = _replace(text, "    emlx_files_cache: Optional[List[Path]] = None\n", "")
        text = _replace(
            text, "nonlocal local_files_cache, emlx_files_cache", "nonlocal local_files_cache"
        )
    if slug == "things":
        text = _trim(text, "across JXA, read-only SQLite", "  - Emits", "via JXA.\n")
        text = _replace(text, '            "sqlite_db_path": "",\n', "")
        text = _trim(text, "def _snapshot_files(", "def build_task_event(")
        text = _trim(text, "        # 1. JSON inbox drop folder", "        known_list = ")
        text = _trim(text, "        if explicit_db:", 'cfg.get("use_jxa", True)', "        if ")
        text = _replace(text, "import sqlite3\n", "")
        # The bundled version has one reader. An absent system tool cannot be
        # interpreted as an empty task list or advance its successful checkpoint.
        text = _replace(
            text, "        known_list = sorted(open_tasks)[:200]",
            '''        if not shutil.which("osascript"):
            rt.emit_summary(
                status="cli_missing",
                ingest={"submitted": 0, "created": 0, "updated": 0, "existing": 0},
                notes=["未找到 macOS 系统工具 osascript。请检查运行环境后重试。"],
            )
            return 0
        known_list = sorted(open_tasks)[:200]''',
        )
        text = _replace(
            text, "打开 Things 3 或在插件设置中指定 sqlite_db_path 后重试", "打开 Things 3 后重试"
        )
    if slug == "git-local":
        text = _trim(text, "  - Optionally enriches worktrees", '"""')
        text = _trim(text, "def query_orca_worktrees(", "def _detect_default_branch(")
        text = _trim(
            text, '    if cfg.get("sync_orca_worktrees")', "    checkpoint = rt.load_checkpoint()"
        )
        text = _replace(text, '            "sync_orca_worktrees": True,\n', "")
        text = _trim(text, "    orca_by_path: Optional", "\n")
        text = _trim(text, "    orca_map = orca_by_path", "\n")
        text = _trim(
            text, "            try:\n                wt_resolved", "            worktrees.append("
        )
        text = _trim(
            text, '                    "workspace_status": str(orca_info', "                }\n"
        )
        text = _trim(text, "    orca_by_path: Dict", "\n")
        text = _trim(text, "            orca_by_path=orca_by_path,", "\n")
    if slug in {"linear", "releases"}:
        text = _trim(text, "    default_inbox = rt.data_dir", "\n\n")
    if slug == "linear":
        text = _trim(
            text,
            "  - Zero hardcoded tokens",
            "  - Preserves",
            "  - Uses an authenticated Linear CLI or local JSON exports.\n",
        )
        text = _trim(text, "def _query_orca_linear(", "def _load_export_dirs(")
        text = _trim(
            text, "        # In auto mode, if linear CLI", '    elif auth_mode == "export_only":'
        )
        text = _replace(text, '    has_orca_cli = bool(shutil.which("orca"))\n', "")
        text = _replace(text, "linear / orca CLI", "linear CLI")
        text = _replace(
            text, '            "auth_mode": "auto",', '            "auth_mode": "linear_cli",'
        )
    if "raise SystemExit(main())" in text:
        text = _replace(
            text, "raise SystemExit(main())", "raise SystemExit(PluginRuntime.run(main))"
        )
    # Keep the source SDK intact. Substitute only the runtime constructor in the entry point.
    text = _replace(
        text,
        "\ndef main() -> int:",
        """
from bundled_scope import guarded_runtime
from rm_plugin_sdk import ConnectorPolicyError, _read_regular

PluginRuntime = guarded_runtime(PluginRuntime, _read_regular, ConnectorPolicyError)


def main() -> int:""",
    )
    compile(text, slug, "exec")
    return text.encode()


def _json(value: object) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def import_sources(source: Path) -> dict[str, bytes]:
    release = json.loads((source / "release-set.json").read_bytes())
    ids = {scope.PREFIX + slug for slug in scope.FIELDS}
    if release["version"] != VERSION or set(release["plugins"]) != ids:
        raise ValueError("Review the exact release set before importing")
    files = {
        "LICENSE": (source / "LICENSE").read_bytes(),
        "rm_plugin_sdk.py.txt": (source / "sdk/rm_plugin_sdk.py").read_bytes(),
    }
    if not files["LICENSE"].startswith(b"MIT License"):
        raise ValueError("The reviewed distribution requires an MIT source license")
    original = {}
    for plugin_id in sorted(ids):
        slug = plugin_id.removeprefix(scope.PREFIX)
        directory = source / "plugins" / plugin_id
        for item in ("manifest.json", "scripts/sync.py", "scripts/rm_plugin_sdk.py"):
            path = directory / item
            if path.resolve() != path or not path.is_file():
                raise ValueError("Unexpected source path")
            original[str(path.relative_to(source))] = _sha(path.read_bytes())
        m = json.loads((directory / "manifest.json").read_bytes())
        if m["id"] != plugin_id or m["version"] != VERSION or m["schema_version"] != 2:
            raise ValueError("Unexpected manifest")
        if files["rm_plugin_sdk.py.txt"] != (directory / "scripts/rm_plugin_sdk.py").read_bytes():
            raise ValueError("Each driver must use the reviewed SDK")
        files[f"{slug}.py.txt"] = _driver(slug, (directory / "scripts/sync.py").read_bytes())
        # Do not import arbitrary actions, executables, capabilities, environment or paths.
        files[f"{slug}.json"] = _json(
            {
                key: m[key]
                for key in (
                    "id",
                    "source_namespace",
                    "version",
                    "icon",
                    "schema_version",
                    "license",
                    "author",
                    "default_privacy",
                    "default_device_bound",
                    "max_body_chars",
                    "rate_cap_per_sync",
                    "consumption_mode",
                    "default_ttl_hours",
                    "ui_views",
                    "platforms",
                )
                if key in m
            }
        )
    scope_source = (EVAL / "bundled_scope.py").read_bytes()
    lock = {
        "source": "https://github.com/BENZEMA216/rawmemory-connectors",
        "version": VERSION,
        "upstream_sha256": original,
        "files": {k: _sha(v) for k, v in files.items()},
        "scope_sha256": _sha(scope_source),
        "packages": {k: _sha(assemble_bundle(k, files, scope_source)) for k in scope.FIELDS},
    }
    files["lock.json"] = _json(lock)
    return files


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", type=Path, required=True, help="Local rawmemory-connectors checkout"
    )
    parser.add_argument(
        "--check", action="store_true", help="Check reproducibility without writing"
    )
    opts = parser.parse_args()
    files = import_sources(opts.source.resolve(strict=True))
    if not opts.check:
        DEST.mkdir(exist_ok=True)
        for name, value in files.items():
            (DEST / name).write_bytes(value)
    actual = {f.name: f.read_bytes() for f in DEST.iterdir() if f.is_file() and not f.is_symlink()}
    if actual != files:
        raise SystemExit("Bundled sources differ from the reviewed checkout")
    print(f"Verified {len(scope.FIELDS)} bundled connectors from v{VERSION}")


if __name__ == "__main__":
    main()
