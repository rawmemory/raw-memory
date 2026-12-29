"""Import reviewed community Python sources from a local release checkout. No network access."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "packages/eval/src/context_eval"
DEST = EVAL / "connector_assets"
sys.path.insert(0, str(EVAL))
import bundled_scope as scope  # noqa: E402

from context_eval.bundled_connectors import assemble_bundle  # noqa: E402

VERSION = "0.3.2"
RECOVERY_VERSION = "0.3.4"
RECOVERY_DRIVERS = frozenset({"mail", "github", "lark-docs"})
# Pin complete input inventories, including both release sets. The 14th external
# package never enters the approved catalog, input driver set or wheel.
BASE_INVENTORY = "1fa2f76548c617d2e1869731a0f47093d87164289088efd2b982299d9229a6b8"
RECOVERY_INVENTORY = "f0c16781af527f6db7be68e081e1327a81dccb83a9516cc4b81dbd7ca4a6b832"


# REC-327. Keep the exact reviewed calendar backport local until the pinned
# upstream set includes it. Nothing under scripts/ is executed by the client.
CALENDAR_PATCH = "lark-calendar-floating-dates.patch"
CALENDAR_PATCH_SHA256 = "39e11a0c1a5a9417f403e1647f9a3b11ac7338e4e396cd566f580ed0c6bc5857"
SDK_PATCH = "sdk-capture-receipt.patch"
BACKPORTS = {
    SDK_PATCH: "9870aa929dc425e08ff40f3af7ca0d629a02426a166ad95f4f91dffd5eff50dc",
    "github-incremental.patch": "b47fbfb63edfe0d3c5ef81ba58c2f8e3c9bce42d474e7391a906306b64198455",
    "github-capture-receipt.patch": "7aad8ac32d7027603605f4a07dc11c0e266f9a66857cbb33dec6591633398b74",
    "obsidian-capture-receipt.patch": "b149cbeddfda8b39a9b42ed8fcb392fd85dde982615496f7aa68bd8df36d3b45",
    "obsidian-full-body.patch": "84104f458d955322b5a393cbb0426457d793c6d92a3f1918119096ed4b2fc9d9",
    CALENDAR_PATCH: CALENDAR_PATCH_SHA256,
    "github-coverage.patch": "21fb4eff1633209d7a2605482de22d4c29d1657f5c8a4721bacfe52bce7dea08",
    "obsidian-coverage.patch": "1d1ef50fcb6925c71776b007c721511d79f883bc97f228666107043025e3edf0",
}


def _apply_backport(data: bytes, name: str) -> str:
    patch = ROOT / "scripts" / "connector_backports" / name
    if patch.resolve() != patch or not patch.is_file() or patch.stat().st_size > 65536:
        raise ValueError("Unexpected connector backport")
    delta = patch.read_bytes()
    if _sha(delta) != BACKPORTS[name]:
        raise ValueError("Unreviewed connector backport")
    # Strip only the reviewed upstream directory prefix in an isolated directory.
    target, strip = ("rm_plugin_sdk.py", "-p2") if name == SDK_PATCH else ("sync.py", "-p4")
    with tempfile.TemporaryDirectory() as work:
        driver = Path(work) / target
        driver.write_bytes(data)
        subprocess.run(["git", "apply", "--no-index", strip, "-"], input=delta, cwd=work, check=True)
        return driver.read_text(encoding="utf-8")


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


def _section(text: str, start: str, end: str) -> str:
    if text.count(start) != 1 or text.count(end) != 1:
        raise ValueError("Review upstream section boundaries")
    i = text.index(start)
    return text[i : text.index(end, i + len(start))]


def _docs_driver(base: str, update: str) -> str:
    # Keep the device-bound event builder, redactor and inline-content filter.
    updated = _replace(base, "import json\n", "import json\nimport os\n")
    updated = _trim(
        updated,
        "def _parse_cli_json(",
        "def _time_field_ms(",
        _section(update, "def _user_response_ok(", "def _time_field_ms("),
    )
    updated = _trim(
        updated,
        "def _check_user_auth_status(",
        "def _parse_bool(",
        _section(update, "_SAFE_LARK_CLI_ID_RE =", "def _parse_bool("),
    )
    # The source-specific catalog rejects disabled feeds before a sync.
    updated = _trim(
        updated,
        "    auth_ok, auth_reason =",
        "    for rec in merged:\n        if not fetch_body_enabled:",
        _section(
            update, "    auth_ok, auth_reason =", "    for rec in merged:\n        source_id ="
        ),
    )
    tail = "        source_id = f\"lark_doc:{rec['canonical_key']}\""
    updated = _trim(
        updated,
        tail,
        'if __name__ == "__main__":',
        _section(update, tail, 'if __name__ == "__main__":'),
    )
    return updated


def _mail_driver(text: str, sdk: str) -> str:
    # Only borrow the bounded process and placeholder-file helpers. Never
    # replace the reviewed device-bound SDK with the community delivery runtime.
    helpers = (
        _section(sdk, "SF_DATALESS =", "MAX_CONFIG_BYTES =")
        + _section(sdk, "MAX_CMD_STDOUT_BYTES =", "REDACTED_SECRET_PLACEHOLDER =")
        + _section(sdk, "def is_cloud_dataless(", "def _paused(")
        + _section(sdk, "def _kill_process_group(", "def iter_files_limited(")
    )
    text = _replace(text, "import heapq\n", "import signal\nimport subprocess\nimport threading\n")
    text = _replace(text, "default `{data_dir}/inbox/mail` + configured", "explicitly configured")
    text = _replace(text, "本地邮件投放目录 {data_dir}/inbox/mail 暂无邮件", "所选目录暂无邮件")
    text = _replace(text, '    for prov in ("local", "apple_mail",', '    for prov in ("local",')
    text = _replace(text, "    is_cloud_dataless,\n", "")
    text = _replace(text, "    run_cmd_safe,\n", "")
    text = _replace(text, "class _VisibleHTML(", helpers + "class _VisibleHTML(")
    text = _trim(text, "def _emlx_mailbox_priority(", "def _extract_commitment_and_deadlines(")
    text = _trim(text, "    if include_emlx and ", "    return build_threaded_mail_events(")
    text = _trim(text, "  - Optional read-only Apple Mail", "\n")
    text = _replace(text, '            "read_apple_mail_emlx": False,\n', "")
    text = _replace(text, 'roots = [rt.data_dir / "inbox" / "mail"]', "roots = []")
    text = _trim(text, "def _collect_apple_mail_records(", "def _collect_remote_page(")
    text = _trim(text, '    apple_enabled = cfg.get("read_apple_mail_emlx")', "    use_api =")
    text = _trim(text, '    if apple_enabled and "apple_mail"', "    advisory_notes:")
    text = _trim(text, '        if prov == "apple_mail":', '        if prov == "gmail_api":')
    text = _replace(text, "    emlx_files_cache: Optional[List[Path]] = None\n", "")
    text = _replace(
        text, "nonlocal local_files_cache, emlx_files_cache", "nonlocal local_files_cache"
    )
    # Existing mail paths retain their device-only policy. The new API has
    # independent, explicit approval and keeps the stricter local-only tier.
    text = _replace(text, 'DEFAULT_PRIVACY = "local_only"', 'DEFAULT_PRIVACY = "shareable"')
    text = _replace(
        text,
        'privacy_tier="local_only",',
        'privacy_tier="local_only" if rec.get("origin") == "gmail_api" else None,',
    )
    # A policy failure or a short receipt must never write a checkpoint.
    return _trim(
        text,
        "    try:\n        ingest = rt.post_events(events)",
        "    full_ack =",
        "    ingest = rt.post_events(events)\n",
    )


def _driver(slug: str, data: bytes, recovery: dict[str, bytes]) -> bytes:
    text = data.decode()
    if slug in RECOVERY_DRIVERS:
        update = recovery[f"plugins/{scope.PREFIX}{slug}/scripts/sync.py"].decode()
        if slug == "mail":
            text = _mail_driver(update, recovery["sdk/rm_plugin_sdk.py"].decode())
        elif slug == "lark-docs":
            text = _docs_driver(text, update)
        else:
            text = update
    # The integrated version may never add an implicit inbox or read an application's database.
    if slug == "apple-calendar":
        text = _replace(text, 'ics_roots = [rt.data_dir / "inbox" / "calendar"]', "ics_roots = []")
        text = _replace(text, "if i and (root.is_symlink()", "if (root.is_symlink()")
    if slug == "lark-calendar":
        text = _apply_backport(data, CALENDAR_PATCH)
        # A user-selected list replaces the implicit primary calendar.
        text = _trim(
            text,
            '        cal_ids = ["primary"]',
            "        completed_cals:",
            '        cal_ids = parse_csv_list(cfg.get("calendar_ids")) or ["primary"]\n\n',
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
            text,
            "        known_list = sorted(open_tasks)[:200]",
            """        if not shutil.which("osascript"):
            rt.emit_summary(
                status="cli_missing",
                ingest={"submitted": 0, "created": 0, "updated": 0, "existing": 0},
                notes=["未找到 macOS 系统工具 osascript。请检查运行环境后重试。"],
            )
            return 0
        known_list = sorted(open_tasks)[:200]""",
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
    if slug in ("github", "obsidian"):
        text = _apply_backport(text.encode(), f"{slug}-coverage.patch")
        text = _apply_backport(text.encode(), f"{slug}-capture-receipt.patch")
    if slug == "obsidian":
        text = _apply_backport(text.encode(), "obsidian-full-body.patch")
    if slug == "github":
        text = _apply_backport(text.encode(), "github-incremental.patch")
    compile(text, slug, "exec")
    return text.encode()


def _json(value: object) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _inventory(root: Path, slugs: set[str] | frozenset[str], pin: str) -> dict[str, bytes]:
    paths = ["LICENSE", "release-set.json", "sdk/rm_plugin_sdk.py"]
    for slug in sorted(slugs):
        for item in ("manifest.json", "scripts/sync.py", "scripts/rm_plugin_sdk.py"):
            paths.append(f"plugins/{scope.PREFIX}{slug}/{item}")
    inputs = {}
    for name in paths:
        path = root / name
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 2**21:
            raise ValueError("Unexpected source path")
        inputs[name] = path.read_bytes()
    if _sha(_json({k: _sha(v) for k, v in inputs.items()})) != pin:
        raise ValueError("Unreviewed connector inputs")
    return inputs


def import_sources(source: Path, recovery_source: Path) -> dict[str, bytes]:
    base = _inventory(source, set(scope.FIELDS), BASE_INVENTORY)
    recovery = _inventory(recovery_source, RECOVERY_DRIVERS, RECOVERY_INVENTORY)
    release = json.loads(base["release-set.json"])
    candidate = json.loads(recovery["release-set.json"])
    ids = {scope.PREFIX + slug for slug in scope.FIELDS}
    if release["version"] != VERSION or set(release["plugins"]) != ids:
        raise ValueError("Review the exact release set before importing")
    if (
        candidate["version"] != RECOVERY_VERSION
        or len(candidate["plugins"]) != 14
        or not ids < set(candidate["plugins"])
        or recovery["LICENSE"] != base["LICENSE"]
    ):
        raise ValueError("Review the exact recovery set before importing")
    files = {
        "LICENSE": base["LICENSE"],
        "rm_plugin_sdk.py.txt": base["sdk/rm_plugin_sdk.py"],
    }
    if not files["LICENSE"].startswith(b"MIT License"):
        raise ValueError("The reviewed distribution requires an MIT source license")
    for plugin_id in sorted(ids):
        slug = plugin_id.removeprefix(scope.PREFIX)
        directory = f"plugins/{plugin_id}"
        m = json.loads(base[f"{directory}/manifest.json"])
        if m["id"] != plugin_id or m["version"] != VERSION or m["schema_version"] != 2:
            raise ValueError("Unexpected manifest")
        if files["rm_plugin_sdk.py.txt"] != base[f"{directory}/scripts/rm_plugin_sdk.py"]:
            raise ValueError("Each driver must use the reviewed SDK")
        if slug in RECOVERY_DRIVERS:
            updated = json.loads(recovery[f"{directory}/manifest.json"])
            if (
                updated["version"] != RECOVERY_VERSION
                or any(
                    updated[k] != m[k]
                    for k in ("id", "source_namespace", "schema_version", "license")
                )
                or recovery[f"{directory}/scripts/rm_plugin_sdk.py"]
                != recovery["sdk/rm_plugin_sdk.py"]
            ):
                raise ValueError("Incompatible recovery manifest or SDK")
            m["version"] = RECOVERY_VERSION
        if slug == "obsidian":
            # Existing resident Markdown eligibility is capped at 2 MiB of input.
            m["max_body_chars"] = 2 * 1024 * 1024
        files[f"{slug}.py.txt"] = _driver(slug, base[f"{directory}/scripts/sync.py"], recovery)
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
    # Preserve the base SDK parity checks above and its device-bound delivery runtime.
    sdk = _apply_backport(files["rm_plugin_sdk.py.txt"], SDK_PATCH)
    compile(sdk, SDK_PATCH, "exec")
    files["rm_plugin_sdk.py.txt"] = sdk.encode()
    scope_source = (EVAL / "bundled_scope.py").read_bytes()
    lock = {
        "source": "https://github.com/BENZEMA216/rawmemory-connectors",
        "version": VERSION,
        "upstream_sha256": {k: _sha(v) for k, v in base.items()},
        "backports": BACKPORTS,
        "recovery_version": RECOVERY_VERSION,
        "recovery_sha256": {k: _sha(v) for k, v in recovery.items()},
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
        "--recovery-source", type=Path, required=True, help="Reviewed local recovery checkout"
    )
    parser.add_argument(
        "--check", action="store_true", help="Check reproducibility without writing"
    )
    opts = parser.parse_args()
    files = import_sources(
        opts.source.resolve(strict=True), opts.recovery_source.resolve(strict=True)
    )
    if DEST.resolve() != DEST or (
        DEST.exists() and any(f.is_symlink() or not f.is_file() for f in DEST.iterdir())
    ):
        raise SystemExit("Unexpected path in bundled connector assets")
    if not opts.check:
        DEST.mkdir(exist_ok=True)
        for name, value in files.items():
            (DEST / name).write_bytes(value)
    actual = {f.name: f.read_bytes() for f in DEST.iterdir() if f.is_file() and not f.is_symlink()}
    if actual != files:
        raise SystemExit("Bundled sources differ from the reviewed checkout")
    print(
        f"Verified {len(scope.FIELDS)} bundled connectors, {len(RECOVERY_DRIVERS)} with reviewed updates"
    )


if __name__ == "__main__":
    main()
