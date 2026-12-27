"""Short-lived setup and isolated standalone runtime entry points for macOS. No private data on the wire."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sys
import tempfile
import tomllib
from contextlib import closing
from pathlib import Path

EXISTING = 10
PROTECTED = 11


def _app_runtime_bin() -> Path | None:
    """Only trust the marked runtime of this interpreter, never a bundle from PATH."""
    root = Path(sys.prefix)
    if (
        not root.is_absolute()
        or root.parts[-3:] != ("Contents", "Resources", "runtime")
        or root.parents[2].suffix != ".app"
        or not (root / ".raw-memory-bundled").is_file()
    ):
        return None
    cli = root / "bin" / "raw-memory"
    if (root.is_symlink() or (root / ".raw-memory-bundled").is_symlink() or cli.parent.is_symlink()
            or cli.is_symlink() or not cli.is_file() or not os.access(cli, os.X_OK)):
        raise ValueError("应用内的 Raw Memory 命令不可用，请重新安装完整的应用。")
    return cli.parent


def _cli_skill_for_client(source: str, data_dir: Path | None) -> str:
    """GUI clients need executable commands even when their shell has no CLI on PATH."""
    bundled = _app_runtime_bin()
    if bundled is None:
        return source
    args: list[str] = []
    if data_dir is not None:
        root = Path(data_dir).expanduser().absolute()
        if root != Path.home() / ".local/share/context-hub-v2":
            args = ["--data-dir", str(root)]
    if any("\n" in part or "\r" in part for part in (str(bundled), *args)):
        raise ValueError("应用或数据目录包含换行符，无法生成安全的 Skill 命令。")

    def render(match: re.Match[str]) -> str:
        command = shlex.join([str(bundled / (match["block"] or match["inline"])), *args])
        if match["block"]:
            return match["indent"] + command
        # A backtick in a quoted filename is safe for the shell but can end Markdown code.
        ticks = "`" * (1 + max(map(len, re.findall(r"`+", command)), default=0))
        return ticks + command + match["tail"] + ticks

    # Match commands in fenced examples and inline code, leaving YAML and prose intact.
    frontmatter, separator, body = source.partition("\n---\n")
    return frontmatter + separator + re.sub(
        r"(?m)^(?P<indent>[ \t]*)(?P<block>raw-memory|raw-vault)(?= )"
        r"|`(?P<inline>raw-memory|raw-vault)(?P<tail> [^`\n]*)`",
        render,
        body,
    )


def check_sample() -> bool:
    from context_hub.atomic_io import ensure_valid_tempdir

    ensure_valid_tempdir()
    # Even modules that look for the default Hub at import time see a disposable home.
    prev_home = os.environ.get("HOME")
    prev_data_dir = os.environ.get("CONTEXT_HUB_DATA_DIR")
    try:
        with tempfile.TemporaryDirectory(prefix="raw-memory-demo-") as sample:
            root = Path(sample) / "hub"
            os.environ.update(HOME=sample, CONTEXT_HUB_DATA_DIR=str(root))
            from context_hub.api import seed_demo_data
            from context_hub.mcp_server import execute_recall
            from context_hub.store import HubStore

            with closing(HubStore(root, initialize_memory=True)) as store:
                seed_demo_data(store)
                result = execute_recall(store, query="Defuddle", max_tokens=600)
                return any(row["id"] == "ev_demo_browser_01" for row in result["raw_evidence"])
    finally:
        if prev_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = prev_home
        if prev_data_dir is None:
            os.environ.pop("CONTEXT_HUB_DATA_DIR", None)
        else:
            os.environ["CONTEXT_HUB_DATA_DIR"] = prev_data_dir


def connect_codex(home: Path, data_dir: Path) -> int:
    """Add only a missing Skill. Leave configuration, hooks, pause and existing layers intact."""
    from . import agent_connect as ac

    spec = ac._find_client_spec("codex")
    assert spec.rel_skills_dir
    snapshot = data_dir / ac.PAUSE_SNAPSHOT_FILENAME
    if snapshot.exists() or snapshot.is_symlink():
        return PROTECTED
    config = home / spec.rel_config_path
    if config.parent.is_symlink() or config.is_symlink():
        return PROTECTED
    if config.exists():
        if not config.is_file():
            return PROTECTED
        try:
            parsed = tomllib.loads(config.read_text(encoding="utf-8"))
        except ValueError:
            return PROTECTED
        servers = parsed.get("mcp_servers", {})
        if not isinstance(servers, dict):
            return PROTECTED
        if ac.MCP_SERVER_NAME in servers:
            return EXISTING

    try:
        ac._check_skill_targets(spec, home, data_dir, installing=True)
    except ValueError:
        return PROTECTED
    directory = home / spec.rel_skills_dir
    if any((directory / name / "SKILL.md").exists() for name in ac.ALL_MANAGED_SKILL_NAMES):
        return EXISTING
    name = ac.SINGLE_CLI_SKILL_NAME
    ac._install_skills(spec, home_dir=home, data_dir=data_dir, skills_mode="single")
    ac._check_skill_targets(spec, home, data_dir, installing=True)
    body = ac._load_bundled_skills(data_dir)[name]
    return 0 if (directory / name / "SKILL.md").read_bytes() == body.encode() else 1


def run_manual_workbench(argv: list[str]) -> int:
    """Run Workbench with plugin/knowledge schedulers, warmup and update checks disabled."""
    parser = argparse.ArgumentParser(prog="desktop_setup workbench")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--enable-collector-probes", action="store_true")
    parser.add_argument("--results-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    import uvicorn

    from context_hub.atomic_io import ensure_valid_tempdir
    from context_hub.mcp_server import default_data_dir

    from .workbench import create_workbench_app

    ensure_valid_tempdir()
    os.environ["RAW_MEMORY_DISABLE_WARMUP"] = "1"
    os.environ["RAWMEMORY_UPDATE_CHECK_DISABLED"] = "1"
    data_dir = args.data_dir if args.data_dir is not None else default_data_dir()
    app = create_workbench_app(
        data_dir,
        results_dir=args.results_dir,
        enable_plugin_scheduler=False,
        allow_collector_probes=args.enable_collector_probes,
    )
    sys.stdout.write(
        f"Raw Memory Workbench running at http://{args.host}:{args.port} (data={data_dir})\n"
    )
    sys.stdout.flush()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def run_collect_only_watch(argv: list[str]) -> int:
    """Run background collectors without mobile sync or background curation."""
    parser = argparse.ArgumentParser(prog="desktop_setup watch-collect-only")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--collector", default="all")
    parser.add_argument(
        "--asr-mode",
        default="existing_only",
        choices=("auto", "sensevoice", "existing_only"),
    )
    parser.add_argument("--interval", type=float, default=60.0)
    parser.add_argument("--max-ticks", type=int, default=None)
    parser.add_argument("--workbench-url", type=str, default=None)
    args = parser.parse_args(argv)

    from context_collectors import cli as collectors_cli
    from context_hub.atomic_io import ensure_valid_tempdir
    from context_hub.mcp_server import default_data_dir

    ensure_valid_tempdir()
    resolved_data_dir = (args.data_dir if args.data_dir is not None else default_data_dir()).expanduser()
    wb_url = (
        args.workbench_url
        or os.environ.get("RAW_MEMORY_WORKBENCH_URL")
        or os.environ.get("CONTEXT_HUB_WORKBENCH_URL")
        or ""
    ).strip() or None
    sink_args = argparse.Namespace(
        data_dir=resolved_data_dir,
        hub_url=None,
        token=None,
        workbench_url=wb_url,
    )
    sink, checkpoints = collectors_cli._build_sink_and_checkpoints(sink_args)
    cols = collectors_cli._build_collectors(
        args.collector,
        background=True,
        asr_mode=args.asr_mode,
        data_dir=resolved_data_dir,
        workbench_url=wb_url,
    )
    log_tick = collectors_cli.make_watch_tick_logger(resolved_data_dir, stream=sys.stderr)
    collectors_cli.watch_collectors(
        cols,
        sink,
        checkpoints,
        interval_seconds=args.interval,
        max_ticks=args.max_ticks,
        on_tick=log_tick,
        pause_check=lambda: collectors_cli.is_privacy_paused(resolved_data_dir),
        data_dir=resolved_data_dir,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    os.environ.update(RAW_MEMORY_DISABLE_WARMUP="1", RAWMEMORY_UPDATE_CHECK_DISABLED="1")
    if args == ["sample"]:
        return 0 if check_sample() else 1
    if args == ["connect-codex"]:
        from context_hub.mcp_server import default_data_dir

        if not (Path(sys.prefix) / ".raw-memory-bundled").is_file():
            return 1
        return connect_codex(Path.home(), default_data_dir())
    if args and args[0] == "workbench":
        return run_manual_workbench(args[1:])
    if args and args[0] == "watch-collect-only":
        return run_collect_only_watch(args[1:])
    return 1


if __name__ == "__main__":
    sys.exit(main())
