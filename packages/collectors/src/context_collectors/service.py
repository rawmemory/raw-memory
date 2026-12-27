"""macOS LaunchAgent service management, isolated runtime deployment & channel readiness."""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import json
import os
import platform
import plistlib
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from context_hub.atomic_io import atomic_write_text
from context_hub.dream_runner import dream_config_path, load_dream_config, save_dream_config
from context_hub.mcp_server import default_data_dir

from .runtime import open_loopback_aware, read_bounded_response

WORKBENCH_LABEL = "app.rawmemory.workbench"
COLLECTORS_LABEL = "app.rawmemory.collectors"
DREAM_LABEL = "app.rawmemory.dream"
DEFAULT_WATCH_COLLECTORS = "ai_chat,browser,clipcontext,audio"
DREAM_LOG_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB (matches dream.catchup.log / voice_fast_path.log)
DREAM_LOG_FILENAMES: tuple[str, ...] = ("dream.out.log", "dream.err.log")
_MACOS_TCC_DIRS = ("Downloads", "Desktop", "Documents")
_MAX_HEALTH_RESPONSE_BYTES: int = 256 * 1024  # 256 KiB cap for /api/v2/health
_MAX_LOCK_FILE_BYTES: int = 64 * 1024  # 64 KiB cap for dream.lock
_MAX_MANIFEST_BYTES: int = 256 * 1024  # 256 KiB cap for local extension/plugin manifest.json
_HUB_INVENTORY_FULL_KIND_MAX_ROWS: int = 5_000


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects on local Workbench health probes."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url, code, "Refusing HTTP redirect on health probe", headers, fp
        )


_HEALTH_PROBE_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)
_DEFAULT_OPEN_LOOPBACK_AWARE = open_loopback_aware


def _is_regular_file(path: Path) -> bool:
    """Return True only when `path` is a regular file (never following a final symlink)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _read_regular_json_file(
    path: Path,
    *,
    max_bytes: int,
) -> tuple[Any, os.stat_result]:
    """Read and parse a local JSON file with O_NOFOLLOW | O_NONBLOCK, S_ISREG, and a byte cap."""
    limit = max(1, int(max_bytes))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular file: {path.name}")
        if st.st_size > limit:
            raise ValueError(f"JSON file exceeds maximum size ({limit} bytes): {path.name}")
        fh = os.fdopen(fd, "rb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    with fh:
        raw = fh.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"JSON file exceeds maximum size ({limit} bytes): {path.name}")
    return json.loads(raw.decode("utf-8")), st


def _is_dream_run_active(data_dir: Path) -> bool:
    """Return True when `<data_dir>/dream.lock` exists and is held by a live process."""
    lock_path = data_dir / "dream.lock"
    try:
        st = os.lstat(lock_path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        payload, st = _read_regular_json_file(lock_path, max_bytes=_MAX_LOCK_FILE_BYTES)
        if not isinstance(payload, dict):
            raise ValueError("dream.lock payload must be a JSON object")
        pid = int(payload.get("pid") or 0)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EINVAL, errno.ENOENT, errno.ENOTDIR}:
            return False
        return (time.time() - st.st_mtime) < 900.0
    except (ValueError, TypeError, AttributeError):
        return (time.time() - st.st_mtime) < 900.0
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def rotate_log_file_if_oversized(
    log_path: Path,
    *,
    max_bytes: int = DREAM_LOG_MAX_BYTES,
) -> bool:
    """Atomically rotate `log_path` to `<log_path>.1` when size > `max_bytes`.

    Refuses symlinks for the logs directory, target log file, and `.1` backup file.
    """
    logs_dir = log_path.parent
    if logs_dir.is_symlink() or not logs_dir.is_dir():
        return False
    try:
        st = os.lstat(log_path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size <= max_bytes:
        return False
    prev = log_path.with_name(f"{log_path.name}.1")
    try:
        prev_st = os.lstat(prev)
        if stat.S_ISLNK(prev_st.st_mode):
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        os.replace(log_path, prev)
    except OSError:
        return False
    with contextlib.suppress(OSError):
        os.chmod(prev, 0o600)
    return True


def rotate_dream_logs(
    data_dir: Path,
    *,
    max_bytes: int = DREAM_LOG_MAX_BYTES,
    skip_if_active: bool = True,
) -> list[str]:
    """Rotate oversized LaunchAgent `dream.out.log` / `dream.err.log` safely when idle.

    `app.rawmemory.dream` is a calendar-scheduled oneshot LaunchAgent (`RunAtLoad=False`),
    so rotating between runs (while `dream.lock` is inactive) keeps log sizes bounded at
    `4 MiB + .1` without disrupting any active LaunchAgent file descriptor.
    """
    resolved = Path(data_dir).expanduser()
    if skip_if_active and _is_dream_run_active(resolved):
        return []
    logs_dir = resolved / "logs"
    if logs_dir.is_symlink() or not logs_dir.is_dir():
        return []
    rotated: list[str] = []
    for name in DREAM_LOG_FILENAMES:
        if rotate_log_file_if_oversized(logs_dir / name, max_bytes=max_bytes):
            rotated.append(name)
    return rotated


def default_launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def _is_under_macos_tcc_dir(path: Path) -> bool:
    if platform.system() != "Darwin":
        return False
    home = Path.home().resolve()
    expanded = path.expanduser()
    # Check both lexical path (preserves .venv symlink inside ~/Downloads!) and resolved parent dir
    for cand in (expanded, expanded.parent.resolve()):
        try:
            rel = cand.relative_to(home)
        except ValueError:
            continue
        if rel.parts and rel.parts[0] in _MACOS_TCC_DIRS:
            return True
    return False


def _find_repo_root() -> Path | None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "packages").is_dir():
            return parent
    return None


def _resolve_script_argv(
    script_name: str,
    fallback_module: str,
    extra_args: list[str],
    *,
    runtime_bin_dir: Path | None = None,
) -> list[str]:
    """Resolve the absolute console-script executable inside the target runtime (or active venv)."""
    bin_dir = runtime_bin_dir or (Path(sys.prefix) / "bin")
    candidate = bin_dir / script_name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return [str(candidate), *extra_args]
    if runtime_bin_dir is None:
        found = shutil.which(script_name)
        if found:
            return [found, *extra_args]
    py_exe = (bin_dir / "python3") if (bin_dir / "python3").is_file() else Path(sys.executable)
    return [str(py_exe), "-m", fallback_module, *extra_args]


def _service_path_env(runtime_bin_dir: Path | None = None) -> str:
    entries = [
        str(runtime_bin_dir) if runtime_bin_dir else str(Path(sys.prefix) / "bin"),
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    seen: list[str] = []
    for item in entries:
        if item and item not in seen:
            seen.append(item)
    return ":".join(seen)


def _should_install_audio_asr(data_dir: Path) -> bool:
    """Return True when offline ASR (`[audio]` extra: `sherpa-onnx` + `numpy`) should be provisioned."""
    models_dir = data_dir / "models"
    if models_dir.is_dir():
        with contextlib.suppress(OSError):
            if any(models_dir.rglob("*.onnx")):
                return True
    if importlib.util.find_spec("sherpa_onnx") is not None:
        return True
    return platform.system() == "Darwin"


def _should_install_semantic(data_dir: Path) -> bool:
    """Return True when local ONNX semantic search (`[semantic]` extra: `fastembed` + `numpy` + `socksio`) should be provisioned."""
    del data_dir
    return True


def _wheel_version_key(wheel_path: Path) -> tuple[int, Version, int, str]:
    """Sort wheels by PEP 440 version (so 0.5.0b10 > 0.5.0b9) instead of lexicographically."""
    parts = wheel_path.name.split("-")
    ver_str = parts[1] if len(parts) >= 2 else ""
    try:
        parsed = Version(ver_str)
        valid = 1
    except InvalidVersion:
        parsed = Version("0")
        valid = 0
    try:
        mtime_ns = wheel_path.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    return (valid, parsed, mtime_ns, wheel_path.name)


def _atomic_write_plist(plist_path: Path, plist_obj: dict[str, Any], *, create_only: bool = False) -> None:
    """Atomically write a LaunchAgent plist, rejecting symlinked targets (L6)."""
    if plist_path.is_symlink():
        raise OSError(f"Refusing to overwrite symlinked LaunchAgent plist: {plist_path}")
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    payload = plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML)
    with tempfile.NamedTemporaryFile(
        dir=plist_path.parent,
        prefix=f".{plist_path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    try:
        os.chmod(tmp_path, 0o644)
        if create_only:
            # Publish the complete file only if another installation hasn't claimed this label.
            os.link(tmp_path, plist_path)
            tmp_path.unlink()
        else:
            os.replace(tmp_path, plist_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def install_isolated_runtime(
    *,
    data_dir: Path,
    repo_root: Path | None = None,
    install_audio_asr: bool | None = None,
    install_semantic: bool | None = None,
) -> dict[str, Any]:
    """Deploy a TCC-safe self-contained runtime venv under `<data_dir>/runtime`.

    macOS LaunchAgents cannot execute scripts located inside `~/Downloads`, `~/Desktop`, or
    `~/Documents` (TCC returns `Operation not permitted`, exit 126). Installing the built wheel
    into `~/.local/share/context-hub-v2/runtime` gives LaunchAgents a fast, clean, space-free,
    TCC-exempt executable path.
    """
    runtime_dir = data_dir / "runtime"
    runtime_py = runtime_dir / "bin" / "python"
    uv_bin = shutil.which("uv")
    root = repo_root or _find_repo_root()

    if not uv_bin:
        raise RuntimeError("`uv` is required to provision the isolated LaunchAgent runtime")
    if root is None:
        raise RuntimeError("Could not locate project pyproject.toml to install isolated runtime")

    # Prefer freshly built wheel if available; otherwise install from repo root cleanly
    wheel_dir = root / "dist" / "deliverables" / "python"
    wheels = (
        sorted(wheel_dir.glob("context_instrumentality-*.whl"), key=_wheel_version_key)
        if wheel_dir.is_dir()
        else []
    )
    install_target = str(wheels[-1]) if wheels else str(root)

    if not runtime_py.is_file():
        subprocess.run(
            [uv_bin, "venv", "--python", sys.executable, str(runtime_dir)],
            check=True,
            capture_output=True,
            text=True,
            timeout=60.0,
        )

    subprocess.run(
        [
            uv_bin,
            "pip",
            "install",
            "--python",
            str(runtime_py),
            "--reinstall-package",
            "context-instrumentality",
            install_target,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=120.0,
    )

    # Best-effort non-fatal offline ASR provisioning (`[audio]` extra: sherpa-onnx + numpy)
    want_asr = _should_install_audio_asr(data_dir) if install_audio_asr is None else bool(install_audio_asr)
    asr_installed = False
    asr_install_error: str | None = None
    if want_asr:
        asr_target = f"{install_target}[audio]"
        try:
            subprocess.run(
                [
                    uv_bin,
                    "pip",
                    "install",
                    "--python",
                    str(runtime_py),
                    asr_target,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=180.0,
            )
            asr_installed = True
        except (OSError, subprocess.SubprocessError) as exc:
            err_detail = ""
            if isinstance(exc, subprocess.CalledProcessError):
                err_detail = (exc.stderr or exc.stdout or "").strip()
            asr_install_error = err_detail or str(exc)
            print(
                f"[raw-memory] warning: optional audio ASR extra ([audio]) install failed "
                f"(continuing without offline ASR): {asr_install_error[:240]}",
                file=sys.stderr,
            )

    # Best-effort non-fatal local semantic search provisioning (`[semantic]` extra: fastembed + numpy + socksio)
    want_semantic = (
        _should_install_semantic(data_dir)
        if install_semantic is None
        else bool(install_semantic)
    )
    semantic_installed = False
    semantic_error: str | None = None
    if want_semantic:
        semantic_target = f"{install_target}[semantic]"
        try:
            subprocess.run(
                [
                    uv_bin,
                    "pip",
                    "install",
                    "--python",
                    str(runtime_py),
                    semantic_target,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=240.0,
            )
            semantic_installed = True
        except (OSError, subprocess.SubprocessError) as exc:
            err_detail = ""
            if isinstance(exc, subprocess.CalledProcessError):
                err_detail = (exc.stderr or exc.stdout or "").strip()
            semantic_error = err_detail or str(exc)
            print(
                f"[raw-memory] warning: optional semantic extra ([semantic]) install failed "
                f"(continuing with lexical BM25 recall): {semantic_error[:240]}",
                file=sys.stderr,
            )

    # Also stage built MV3 browser extension dist/ outside TCC folders so Workbench can serve its path
    staged_ext_dist: str | None = None
    src_ext_dist = root / "extensions" / "browser" / "dist"
    if src_ext_dist.is_dir():
        dst_ext_dist = data_dir / "extensions" / "browser" / "dist"
        if dst_ext_dist.exists():
            shutil.rmtree(dst_ext_dist)
        dst_ext_dist.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_ext_dist, dst_ext_dist)
        staged_ext_dist = str(dst_ext_dist)

    return {
        "runtime_dir": str(runtime_dir),
        "bin_dir": str(runtime_dir / "bin"),
        "install_target": install_target,
        "staged_ext_dist": staged_ext_dist,
        "asr_requested": want_asr,
        "asr_installed": asr_installed,
        "asr_install_error": asr_install_error,
        "semantic_requested": want_semantic,
        "semantic_installed": semantic_installed,
        "semantic_error": semantic_error,
    }


def build_launchagent_plist(
    *,
    label: str,
    program_arguments: list[str],
    log_dir: Path,
    log_stem: str,
    data_dir: Path,
    working_directory: Path | None = None,
    runtime_bin_dir: Path | None = None,
    ext_dist_dir: str | None = None,
    workbench_url: str | None = None,
) -> dict[str, Any]:
    """Construct a macOS LaunchAgent plist dictionary."""
    env: dict[str, str] = {
        "PATH": _service_path_env(runtime_bin_dir),
        "PYTHONUNBUFFERED": "1",
        "CONTEXT_HUB_DATA_DIR": str(data_dir),
    }
    if ext_dist_dir:
        env["CONTEXT_BROWSER_EXT_DIST"] = ext_dist_dir
    if workbench_url and workbench_url.strip():
        env["RAW_MEMORY_WORKBENCH_URL"] = workbench_url.strip().rstrip("/")
    return {
        "Label": label,
        "ProgramArguments": program_arguments,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 15,
        "ProcessType": "Background",
        "WorkingDirectory": str(working_directory or data_dir),
        "StandardOutPath": str(log_dir / f"{log_stem}.out.log"),
        "StandardErrorPath": str(log_dir / f"{log_stem}.err.log"),
        "EnvironmentVariables": env,
    }


def build_dream_launchagent_plist(
    *,
    program_arguments: list[str],
    log_dir: Path,
    data_dir: Path,
    schedule_hour: int = 23,
    schedule_minute: int = 30,
    runtime_bin_dir: Path | None = None,
) -> dict[str, Any]:
    """Construct a macOS calendar-scheduled LaunchAgent plist for nightly AutoDream.

    Uses `StartCalendarInterval` with `RunAtLoad=False` so macOS `launchd` fires daily
    at the configured local time and automatically catches up missed runs on next wake.
    """
    hour = max(0, min(23, int(schedule_hour)))
    minute = max(0, min(59, int(schedule_minute)))
    env: dict[str, str] = {
        "PATH": _service_path_env(runtime_bin_dir),
        "PYTHONUNBUFFERED": "1",
        "CONTEXT_HUB_DATA_DIR": str(data_dir),
        "RAW_MEMORY_HEADLESS_DREAM": "1",
    }
    return {
        "Label": DREAM_LABEL,
        "ProgramArguments": program_arguments,
        "RunAtLoad": False,
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "ProcessType": "Background",
        "LowPriorityBackgroundIO": True,
        "WorkingDirectory": str(data_dir),
        "StandardOutPath": str(log_dir / "dream.out.log"),
        "StandardErrorPath": str(log_dir / "dream.err.log"),
        "EnvironmentVariables": env,
    }


def sync_dream_launchagent(
    *,
    data_dir: Path | None = None,
    agents_dir: Path | None = None,
    config: dict[str, Any] | None = None,
    runtime_bin_dir: Path | None = None,
    load: bool = True,
) -> dict[str, Any]:
    """Write and (on macOS) reload or unload `app.rawmemory.dream.plist` from `dream_config.json`."""
    resolved_data = Path(data_dir).expanduser() if data_dir else default_data_dir()
    resolved_agents = Path(agents_dir).expanduser() if agents_dir else default_launch_agents_dir()
    log_dir = resolved_data / "logs"
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        rotate_dream_logs(resolved_data)
    resolved_agents.mkdir(parents=True, exist_ok=True)

    cfg = config or load_dream_config(resolved_data)
    enabled = bool(cfg.get("enabled", True))
    iso_bin = resolved_data / "runtime" / "bin"
    effective_bin = runtime_bin_dir or (iso_bin if (iso_bin / "raw-memory").is_file() else None)
    dream_argv = _resolve_script_argv(
        "raw-memory",
        "context_hub.cli",
        [
            "--data-dir",
            str(resolved_data),
            "dream",
            "run",
            "--trigger",
            "scheduled",
            "--if-due",
        ],
        runtime_bin_dir=effective_bin,
    )
    plist_obj = build_dream_launchagent_plist(
        program_arguments=dream_argv,
        log_dir=log_dir,
        data_dir=resolved_data,
        schedule_hour=int(cfg.get("schedule_hour", 23)),
        schedule_minute=int(cfg.get("schedule_minute", 30)),
        runtime_bin_dir=effective_bin,
    )
    plist_path = resolved_agents / f"{DREAM_LABEL}.plist"
    _atomic_write_plist(plist_path, plist_obj)

    entry: dict[str, Any] = {
        "label": DREAM_LABEL,
        "plist": str(plist_path),
        "enabled": enabled,
        "schedule": {
            "hour": plist_obj["StartCalendarInterval"]["Hour"],
            "minute": plist_obj["StartCalendarInterval"]["Minute"],
        },
        "program_arguments": plist_obj["ProgramArguments"],
        "logs": {
            "stdout": str(log_dir / "dream.out.log"),
            "stderr": str(log_dir / "dream.err.log"),
        },
        "loaded": False,
    }
    if load and platform.system() == "Darwin":
        domain = _launchctl_domain()
        _run_launchctl(["bootout", f"{domain}/{DREAM_LABEL}"])
        if enabled:
            for _ in range(10):
                prc, _, _ = _run_launchctl(["print", f"{domain}/{DREAM_LABEL}"])
                if prc != 0:
                    break
                time.sleep(0.2)
            rc, _out, err = _run_launchctl(["bootstrap", domain, str(plist_path)])
            if rc != 0:
                time.sleep(0.5)
                rc, _out, err = _run_launchctl(["bootstrap", domain, str(plist_path)])
            if rc == 0:
                entry["loaded"] = True
            else:
                entry["load_error"] = err
    return entry


def _app_dream_plist(data_dir: Path, runtime_bin: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    # Unlike CLI service installation, a desktop opt-in must never discover a
    # command from the old data directory, PATH, or another Python environment.
    obj = build_dream_launchagent_plist(
        program_arguments=[
            str(runtime_bin / "raw-memory"), "--data-dir", str(data_dir),
            "dream", "run", "--trigger", "scheduled", "--if-due",
        ],
        log_dir=data_dir / "logs",
        data_dir=data_dir,
        schedule_hour=cfg["schedule_hour"],
        schedule_minute=cfg["schedule_minute"],
        runtime_bin_dir=runtime_bin,
    )
    obj["EnvironmentVariables"]["RAW_MEMORY_STANDALONE_DREAM"] = "1"
    return obj


def app_dream_state(data_dir: Path, runtime_bin: Path, cfg: dict[str, Any]) -> str:
    """Inspect only the local registration. An installed file is not proof of a loaded job."""
    path = default_launch_agents_dir() / f"{DREAM_LABEL}.plist"
    try:
        if (
            platform.system() != "Darwin" or data_dir != default_data_dir().resolve()
            or any(p.is_symlink() for p in (path.parent, path.parent.parent, dream_config_path(data_dir)))
            or runtime_bin != Path(sys.prefix) / "bin" or not runtime_bin.is_absolute()
            or not (runtime_bin.parent / ".raw-memory-bundled").is_file()
            or (runtime_bin.parent / ".raw-memory-bundled").is_symlink()
            or any(p.is_symlink() for p in (runtime_bin, runtime_bin.parent, runtime_bin.parents[1], runtime_bin.parents[2]))
            or not (runtime_bin / "raw-memory").is_file() or not os.access(runtime_bin / "raw-memory", os.X_OK)
            or (runtime_bin / "raw-memory").is_symlink()
        ):
            return "unavailable"
        try:
            st = path.lstat()
        except FileNotFoundError:
            return "off"
        if (
            stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1
            and st.st_size <= 65536 and cfg["enabled"]
            and path.read_bytes() == plistlib.dumps(_app_dream_plist(data_dir, runtime_bin, cfg))
        ):
            return "configured"
        return "conflict"
    except (OSError, ValueError, RuntimeError):
        return "unavailable"


class DreamScheduleError(RuntimeError):
    """A safe message for the person editing the desktop schedule."""


def update_app_dream_schedule(
    data_dir: Path, runtime_bin: Path, current: dict[str, Any], patch: dict[str, Any], action: str,
) -> dict[str, Any]:
    """Synchronize an explicit desktop schedule edit without taking over another installation."""
    path = default_launch_agents_dir() / f"{DREAM_LABEL}.plist"
    domain = _launchctl_domain()
    before = "off" if action == "enable" else "configured"
    config_path = dream_config_path(data_dir)
    conflict = "无法确认原定时任务属于当前应用。请在创建任务的安装版本中管理。"
    logs = data_dir / "logs"
    if action != "pause" and (logs.is_symlink() or any((logs / name).is_symlink() for name in DREAM_LOG_FILENAMES)):
        raise DreamScheduleError("请先检查定时整理日志的保存位置。")

    def ctl(*args: str) -> tuple[int, str, str]:
        return _run_launchctl(list(args), system_binary=True)

    def check_owner() -> None:
        if app_dream_state(data_dir, runtime_bin, current) != before or load_dream_config(data_dir) != current:
            raise DreamScheduleError("整理设置已改变，请刷新后再试。")

    def loaded() -> bool:
        rc, output, _ = ctl("print", f"{domain}/{DREAM_LABEL}")
        if rc == 113:  # Service not found. A failed or ambiguous probe is not an empty slot.
            return False
        fields = {line.strip() for line in output.splitlines()}
        if rc or before != "configured" or not {
            f"path = {path}", f"program = {runtime_bin / 'raw-memory'}",
            "RAW_MEMORY_STANDALONE_DREAM => 1", f"CONTEXT_HUB_DATA_DIR => {data_dir}",
        } <= fields:
            raise DreamScheduleError(conflict)
        return True

    check_owner()
    was_loaded = loaded()
    check_owner()
    previous = config_path.read_text(encoding="utf-8") if config_path.exists() else None
    old = _app_dream_plist(data_dir, runtime_bin, current) if before == "configured" else None
    if was_loaded:
        if ctl("bootout", domain, str(path))[0]:
            raise DreamScheduleError("无法停止原定时任务，设置未保存。请检查 macOS 后台项目。")
        # launchd tears down a service asynchronously. Don't replace a file
        # still used by a running service or assume another job is ours.
        for _ in range(10):
            if not loaded():
                break
            time.sleep(0.2)
        else:
            raise DreamScheduleError("macOS 仍在停止原任务，设置未保存。请稍后重试。")
    removed = written = saved = False
    try:
        check_owner()
        if old:
            path.unlink()
            removed = True
        cfg = save_dream_config(data_dir, patch)
        saved = True
        if action != "pause":
            logs.mkdir(exist_ok=True, mode=0o700)
            if app_dream_state(data_dir, runtime_bin, cfg) != "off":
                raise OSError("schedule changed before publication")
            obj = _app_dream_plist(data_dir, runtime_bin, cfg)
            _atomic_write_plist(path, obj, create_only=True)
            written = True
            if app_dream_state(data_dir, runtime_bin, cfg) != "configured" or load_dream_config(data_dir) != cfg:
                raise OSError("schedule changed before bootstrap")
            if ctl("bootstrap", domain, str(path))[0]:
                raise OSError("bootstrap failed")
        return cfg
    except Exception as exc:
        try:
            if saved:
                if config_path.is_symlink() or load_dream_config(data_dir) != cfg:
                    raise OSError("configuration changed during update")
                if previous is None:
                    config_path.unlink()
                else:
                    atomic_write_text(config_path, previous, mode=0o600)
            if written and not path.is_symlink() and path.read_bytes() == plistlib.dumps(obj):
                path.unlink()
            if removed and old:
                _atomic_write_plist(path, old, create_only=True)
            if was_loaded:
                check_owner()
                if ctl("bootstrap", domain, str(path))[0]:
                    raise OSError("rollback failed")
        except Exception as rollback:
            raise DreamScheduleError("定时更新失败，无法确认原任务已恢复。请检查 macOS 后台项目。") from rollback
        raise DreamScheduleError("定时更新失败，已保留原设置。请检查 macOS 后台项目。") from exc


def _launchctl_domain() -> str:
    return f"gui/{os.getuid()}"


def _run_launchctl(args: list[str], *, system_binary: bool = False) -> tuple[int, str, str]:
    clean_env = {k: v for k, v in os.environ.items() if k not in {"TMPDIR", "TEMP", "TMP"}}
    try:
        proc = subprocess.run(
            ["/bin/launchctl" if system_binary else "launchctl", *args],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            env=clean_env,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _probe_workbench_health(port: int) -> dict[str, Any]:
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        return {"reachable": False, "url": "", "error": f"Invalid workbench port: {port!r}"}
    if not (1 <= port_num <= 65535):
        return {"reachable": False, "url": "", "error": f"Invalid workbench port: {port_num}"}
    url = f"http://127.0.0.1:{port_num}/api/v2/health"
    try:
        opener_cm = (
            _HEALTH_PROBE_OPENER.open(url, timeout=1.5)
            if open_loopback_aware is _DEFAULT_OPEN_LOOPBACK_AWARE
            else open_loopback_aware(url, timeout=1.5)
        )
        with opener_cm as resp:
            raw = read_bounded_response(resp, max_bytes=_MAX_HEALTH_RESPONSE_BYTES)
            payload = json.loads(raw.decode("utf-8"))
            return {"reachable": True, "url": url, "status": resp.status, "payload": payload}
    except (OSError, urllib.error.URLError, HTTPException, ValueError) as exc:
        return {"reachable": False, "url": url, "error": str(exc)}


def install_macos_services(
    *,
    data_dir: Path | None = None,
    agents_dir: Path | None = None,
    collectors: str = DEFAULT_WATCH_COLLECTORS,
    interval: float = 60.0,
    workbench_port: int = 8765,
    load: bool = True,
    use_isolated_runtime: bool | None = None,
) -> dict[str, Any]:
    """Install (and optionally launchctl-bootstrap) Raw Memory Workbench & Collector LaunchAgents."""
    resolved_data = Path(data_dir).expanduser() if data_dir else default_data_dir()
    resolved_agents = Path(agents_dir).expanduser() if agents_dir else default_launch_agents_dir()
    log_dir = resolved_data / "logs"
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        rotate_dream_logs(resolved_data)
    resolved_agents.mkdir(parents=True, exist_ok=True)

    # Auto-provision TCC-safe isolated runtime when installing live from ~/Downloads, ~/Desktop, or ~/Documents
    should_isolate = (
        use_isolated_runtime
        if use_isolated_runtime is not None
        else (load and (_is_under_macos_tcc_dir(Path(sys.prefix)) or _is_under_macos_tcc_dir(Path(sys.executable))))
    )
    runtime_info: dict[str, Any] | None = None
    runtime_bin_dir: Path | None = None
    ext_dist_dir: str | None = None
    existing_iso_bin = resolved_data / "runtime" / "bin"
    if should_isolate:
        if _find_repo_root() is None and (existing_iso_bin / "raw-memory-eval").is_file():
            runtime_bin_dir = existing_iso_bin
            staged_ext = resolved_data / "extensions" / "browser" / "dist"
            ext_dist_dir = str(staged_ext) if staged_ext.is_dir() else None
            runtime_info = {
                "runtime_dir": str(resolved_data / "runtime"),
                "bin_dir": str(existing_iso_bin),
                "install_target": "existing_runtime",
                "staged_ext_dist": ext_dist_dir,
                "asr_requested": False,
                "asr_installed": importlib.util.find_spec("sherpa_onnx") is not None,
                "asr_install_error": None,
                "semantic_requested": False,
                "semantic_installed": (
                    importlib.util.find_spec("fastembed") is not None
                    and importlib.util.find_spec("numpy") is not None
                ),
                "semantic_error": None,
            }
        else:
            runtime_info = install_isolated_runtime(data_dir=resolved_data)
            runtime_bin_dir = Path(runtime_info["bin_dir"])
            ext_dist_dir = runtime_info.get("staged_ext_dist")
    elif (existing_iso_bin / "raw-memory-eval").is_file() and Path(sys.prefix).resolve() == (resolved_data / "runtime").resolve():
        runtime_bin_dir = existing_iso_bin
        staged_ext = resolved_data / "extensions" / "browser" / "dist"
        ext_dist_dir = str(staged_ext) if staged_ext.is_dir() else None

    wb_argv = _resolve_script_argv(
        "raw-memory-eval",
        "context_eval.cli",
        ["workbench", "--data-dir", str(resolved_data), "--host", "127.0.0.1", "--port", str(workbench_port)],
        runtime_bin_dir=runtime_bin_dir,
    )
    col_argv = _resolve_script_argv(
        "raw-collectors",
        "context_collectors.cli",
        [
            "--data-dir",
            str(resolved_data),
            "watch",
            "--collector",
            collectors,
            "--interval",
            str(int(max(10, interval))),
        ],
        runtime_bin_dir=runtime_bin_dir,
    )

    specs = [
        (
            WORKBENCH_LABEL,
            "workbench",
            build_launchagent_plist(
                label=WORKBENCH_LABEL,
                program_arguments=wb_argv,
                log_dir=log_dir,
                log_stem="workbench",
                data_dir=resolved_data,
                runtime_bin_dir=runtime_bin_dir,
                ext_dist_dir=ext_dist_dir,
            ),
        ),
        (
            COLLECTORS_LABEL,
            "collectors",
            build_launchagent_plist(
                label=COLLECTORS_LABEL,
                program_arguments=col_argv,
                log_dir=log_dir,
                log_stem="collectors",
                data_dir=resolved_data,
                runtime_bin_dir=runtime_bin_dir,
                ext_dist_dir=ext_dist_dir,
                workbench_url=f"http://127.0.0.1:{workbench_port}",
            ),
        ),
    ]

    installed: list[dict[str, Any]] = []
    domain = _launchctl_domain()
    is_macos = platform.system() == "Darwin"
    app_owned_live = False
    if load and is_macos:
        live_health = _probe_workbench_health(workbench_port)
        live_payload = live_health.get("payload") if isinstance(live_health.get("payload"), dict) else {}
        app_owned_live = bool(live_health.get("reachable") and live_payload.get("engine_host_mode") == "app-owned")

    for label, stem, plist_obj in specs:
        plist_path = resolved_agents / f"{label}.plist"
        if app_owned_live:
            # launchd.plist(5): KeepAlive (including SuccessfulExit) implicitly implies RunAtLoad=true.
            # Disable both so macOS login never races Raw Memory.app on :8765 while keeping the plist refreshed.
            plist_obj = {**plist_obj, "RunAtLoad": False, "KeepAlive": False}
        _atomic_write_plist(plist_path, plist_obj)
        entry: dict[str, Any] = {
            "label": label,
            "plist": str(plist_path),
            "program_arguments": plist_obj["ProgramArguments"],
            "logs": {
                "stdout": str(log_dir / f"{stem}.out.log"),
                "stderr": str(log_dir / f"{stem}.err.log"),
            },
            "loaded": False,
        }
        if load and is_macos:
            _run_launchctl(["bootout", f"{domain}/{label}"])
            if app_owned_live:
                # Raw Memory.app currently owns Workbench & Collectors as direct children for macOS TCC attribution.
                # Keep plist non-auto-loading for headless fallback, and do not bootstrap a conflicting LaunchAgent.
                entry["managed_by"] = "RawMemoryApp"
                entry["conflict_avoided"] = True
                installed.append(entry)
                continue
            # `launchctl bootout` tears down running jobs asynchronously; wait briefly before bootstrap
            for _ in range(15):
                prc, _, _ = _run_launchctl(["print", f"{domain}/{label}"])
                if prc != 0:
                    break
                time.sleep(0.25)
            rc, _out, err = _run_launchctl(["bootstrap", domain, str(plist_path)])
            if rc != 0:
                time.sleep(0.6)
                rc, _out, err = _run_launchctl(["bootstrap", domain, str(plist_path)])
            if rc == 0:
                _run_launchctl(["kickstart", "-k", f"{domain}/{label}"])
                entry["loaded"] = True
            else:
                entry["load_error"] = err
        installed.append(entry)

    dream_entry = sync_dream_launchagent(
        data_dir=resolved_data,
        agents_dir=resolved_agents,
        runtime_bin_dir=runtime_bin_dir,
        load=load,
    )
    installed.append(dream_entry)

    return {
        "platform": platform.system(),
        "data_dir": str(resolved_data),
        "agents_dir": str(resolved_agents),
        "isolated_runtime": runtime_info,
        "services": installed,
    }


def uninstall_macos_services(
    *,
    agents_dir: Path | None = None,
    unload: bool = True,
) -> dict[str, Any]:
    """Unload and remove Raw Memory LaunchAgent plist files."""
    resolved_agents = Path(agents_dir).expanduser() if agents_dir else default_launch_agents_dir()
    domain = _launchctl_domain()
    is_macos = platform.system() == "Darwin"
    removed: list[dict[str, Any]] = []
    for label in (WORKBENCH_LABEL, COLLECTORS_LABEL, DREAM_LABEL):
        plist_path = resolved_agents / f"{label}.plist"
        unloaded = False
        if unload and is_macos:
            rc, _, _ = _run_launchctl(["bootout", f"{domain}/{label}"])
            unloaded = rc == 0
        existed = plist_path.is_file()
        plist_path.unlink(missing_ok=True)
        removed.append({"label": label, "plist": str(plist_path), "existed": existed, "unloaded": unloaded})
    return {"agents_dir": str(resolved_agents), "removed": removed}


def macos_services_status(
    *,
    agents_dir: Path | None = None,
    workbench_port: int = 8765,
) -> dict[str, Any]:
    """Inspect installed LaunchAgents, live launchd state, and Workbench HTTP health."""
    resolved_agents = Path(agents_dir).expanduser() if agents_dir else default_launch_agents_dir()
    domain = _launchctl_domain()
    is_macos = platform.system() == "Darwin"
    services: list[dict[str, Any]] = []
    for label in (WORKBENCH_LABEL, COLLECTORS_LABEL, DREAM_LABEL):
        plist_path = resolved_agents / f"{label}.plist"
        info: dict[str, Any] = {
            "label": label,
            "installed": plist_path.is_file(),
            "plist": str(plist_path),
            "running": False,
            "pid": None,
        }
        if is_macos:
            rc, out, _ = _run_launchctl(["print", f"{domain}/{label}"])
            if rc == 0:
                info["loaded"] = True
                for line in out.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("pid = ") and info["pid"] is None:
                        with contextlib.suppress(ValueError):
                            info["pid"] = int(stripped.split("=", 1)[1].strip())
                            info["running"] = info["pid"] > 0
                    elif stripped.startswith("state = ") and "state" not in info:
                        info["state"] = stripped.split("=", 1)[1].strip()
                    elif stripped.startswith("last exit code = ") and "last_exit_code" not in info:
                        info["last_exit_code"] = stripped.split("=", 1)[1].strip()
            else:
                info["loaded"] = False
        services.append(info)
    return {
        "platform": platform.system(),
        "services": services,
        "workbench_health": _probe_workbench_health(workbench_port),
    }


def _hub_inventory(data_dir: Path) -> dict[str, Any]:
    db_path = data_dir / "hub.sqlite3"
    if not _is_regular_file(db_path):
        return {"db_exists": False, "by_source": {}, "episodes": 0}
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    by_source: dict[str, dict[str, Any]] = {}
    episodes = 0
    kinds_omitted_sources: list[str] = []
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 2000")
        # Covering-index aggregation (`idx_raw_active_source_health`) — avoids reading `kind`
        # from the multi-GB `raw_events` heap across all rows.
        for row in conn.execute(
            """SELECT source, privacy_tier, COUNT(*) AS cnt
               FROM raw_events WHERE deleted = 0
               GROUP BY source, privacy_tier
               ORDER BY source, privacy_tier"""
        ).fetchall():
            src = str(row["source"])
            entry = by_source.setdefault(
                src, {"total": 0, "shareable": 0, "local_only": 0, "redacted": 0, "kinds": {}}
            )
            cnt = int(row["cnt"])
            entry["total"] += cnt
            tier = str(row["privacy_tier"])
            if tier in ("shareable", "local_only", "redacted"):
                entry[tier] += cnt

        total_active = sum(entry["total"] for entry in by_source.values())
        if total_active > 0:
            if total_active <= _HUB_INVENTORY_FULL_KIND_MAX_ROWS:
                for row in conn.execute(
                    """SELECT source, kind, COUNT(*) AS cnt
                       FROM raw_events WHERE deleted = 0
                       GROUP BY source, kind
                       ORDER BY source, kind"""
                ).fetchall():
                    src = str(row["source"])
                    entry = by_source.get(src)
                    if entry is not None:
                        entry["kinds"][str(row["kind"])] = int(row["cnt"])
            else:
                idx_names = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'raw_events'"
                    ).fetchall()
                }
                has_browser_cov = "idx_raw_active_browser_breakdown_cov" in idx_names
                if "browser" in by_source and has_browser_cov:
                    for row in conn.execute(
                        """SELECT kind, COUNT(*) AS cnt
                           FROM raw_events
                           WHERE deleted = 0 AND source = 'browser'
                           GROUP BY kind
                           ORDER BY kind"""
                    ).fetchall():
                        by_source["browser"]["kinds"][str(row["kind"])] = int(row["cnt"])
                for src in sorted(by_source):
                    if src == "browser" and has_browser_cov:
                        continue
                    kinds_omitted_sources.append(src)

        ep_row = conn.execute("SELECT COUNT(*) AS cnt FROM episodes").fetchone()
        episodes = int(ep_row["cnt"]) if ep_row else 0
    finally:
        conn.close()
    result: dict[str, Any] = {
        "db_exists": True,
        "db_path": str(db_path),
        "by_source": by_source,
        "episodes": episodes,
    }
    if kinds_omitted_sources:
        result["kinds_omitted_sources"] = kinds_omitted_sources
    return result


def _discover_extension_artifacts(data_dir: Path | None = None) -> dict[str, Any]:
    here = Path(__file__).resolve()
    ext_root: Path | None = None
    for parent in here.parents:
        cand = parent / "extensions" / "browser"
        if not cand.is_symlink() and cand.is_dir():
            ext_root = cand
            break
    if ext_root is None and data_dir is not None:
        staged = data_dir / "extensions" / "browser"
        if not staged.is_symlink() and staged.is_dir():
            ext_root = staged
    if ext_root is None:
        return {"found": False}
    dist_dir = ext_root / "dist"
    if dist_dir.is_symlink():
        return {"found": False}
    manifest_path = dist_dir / "manifest.json"
    version = None
    manifest_is_reg = _is_regular_file(manifest_path)
    if manifest_is_reg:
        with contextlib.suppress(OSError, ValueError):
            parsed, _ = _read_regular_json_file(manifest_path, max_bytes=_MAX_MANIFEST_BYTES)
            if isinstance(parsed, dict):
                version = parsed.get("version")
    rel_dir = ext_root / "dist-release"
    zips = (
        sorted(str(p) for p in rel_dir.glob("*.zip") if _is_regular_file(p))
        if (not rel_dir.is_symlink() and rel_dir.is_dir())
        else []
    )
    return {
        "found": True,
        "dist_dir": str(dist_dir),
        "built": manifest_is_reg and _is_regular_file(dist_dir / "background.js"),
        "version": version,
        "release_zips": zips,
    }


def _discover_installed_plugins(data_dir: Path) -> list[dict[str, Any]]:
    plugins_dir = data_dir / "plugins"
    if plugins_dir.is_symlink() or not plugins_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(plugins_dir.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        manifest = child / "manifest.json"
        if not _is_regular_file(manifest):
            continue
        with contextlib.suppress(OSError, ValueError):
            raw, _ = _read_regular_json_file(manifest, max_bytes=_MAX_MANIFEST_BYTES)
            if isinstance(raw, dict):
                out.append(
                    {
                        "id": str(raw.get("id") or child.name),
                        "name": str(raw.get("name") or child.name),
                        "version": str(raw.get("version") or "0.0.0"),
                        "source_namespace": str(raw.get("source_namespace") or ""),
                    }
                )
    return out


def build_readiness_report(
    *,
    data_dir: Path | None = None,
    workbench_port: int = 8765,
) -> dict[str, Any]:
    """Build a complete engineering readiness snapshot across core channels, community plugins, and services."""
    from .browser import BrowserHistoryCollector
    from .chat import ChatInboxCollector
    from .clipcontext import ClipContextCollector
    from .window import WindowFocusCollector

    resolved_data = Path(data_dir).expanduser() if data_dir else default_data_dir()
    return {
        "data_dir": str(resolved_data),
        "hub": _hub_inventory(resolved_data),
        "channels": {
            "browser": BrowserHistoryCollector(data_dir=resolved_data).doctor(),
            "chat": ChatInboxCollector(data_dir=resolved_data).doctor(),
            "window": WindowFocusCollector().doctor(),
            "clipcontext": ClipContextCollector().doctor(),
        },
        "plugins": _discover_installed_plugins(resolved_data),
        "deliverables": {
            "browser_mv3_extension": _discover_extension_artifacts(resolved_data),
        },
        "services": macos_services_status(workbench_port=workbench_port),
    }
