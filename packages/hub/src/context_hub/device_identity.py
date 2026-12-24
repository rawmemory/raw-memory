"""Platform-neutral local device identity alias resolution with strict multi-device isolation.

On a single macOS host, independent first-party sensors legitimately emit different
`device_id` namespaces:
  - Python collectors (`default_device_id()`): `socket.gethostname().split(".")[0]` or `CONTEXT_HUB_DEVICE_ID`
  - Native macOS shell (`Host.current().localizedName`): macOS `ComputerName`
  - macOS Bonjour / DHCP transitions: `LocalHostName` / `HostName`
  - Clip for Agent local archive (`Raw/manifest.json` / `Agent/clipboard.json`): per-install UUID `deviceID`

This module resolves the local host's equivalence set so cross-channel linking and
clipboard-to-window correlation match across local namespaces while strictly isolating
any remote device ID (`device_id` outside the local equivalence set matches ONLY itself).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import platform
import socket
import subprocess
import threading
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

_OS_NAMES_LOCK = threading.Lock()
_OS_NAMES_CACHE: tuple[str, ...] | None = None

_CLIP_CACHE_LOCK = threading.Lock()
_CLIP_ID_CACHE: dict[str, tuple[tuple[int, int, int], str]] = {}

_KCF_STRING_ENCODING_UTF8 = 0x08000100


def _cfstring_to_py(cf: ctypes.CDLL, ref: int) -> str:
    if not ref:
        return ""
    length = cf.CFStringGetLength(ref)
    if length <= 0:
        return ""
    buf_size = cf.CFStringGetMaximumSizeForEncoding(length, _KCF_STRING_ENCODING_UTF8) + 1
    if buf_size <= 1 or buf_size > 4096:
        return ""
    buf = ctypes.create_string_buffer(buf_size)
    ok = cf.CFStringGetCString(ref, buf, buf_size, _KCF_STRING_ENCODING_UTF8)
    if not ok:
        return ""
    return buf.value.decode("utf-8", errors="ignore").strip()


def _macos_system_config_names() -> tuple[str, ...]:
    """Query macOS ComputerName and LocalHostName in-process via SystemConfiguration (zero subprocess)."""
    names: list[str] = []
    try:
        sc_path = ctypes.util.find_library("SystemConfiguration")
        cf_path = ctypes.util.find_library("CoreFoundation")
        if not sc_path or not cf_path:
            return ()
        sc = ctypes.CDLL(sc_path)
        cf = ctypes.CDLL(cf_path)

        sc.SCDynamicStoreCopyComputerName.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        sc.SCDynamicStoreCopyComputerName.restype = ctypes.c_void_p
        sc.SCDynamicStoreCopyLocalHostName.argtypes = [ctypes.c_void_p]
        sc.SCDynamicStoreCopyLocalHostName.restype = ctypes.c_void_p

        cf.CFStringGetLength.argtypes = [ctypes.c_void_p]
        cf.CFStringGetLength.restype = ctypes.c_long
        cf.CFStringGetMaximumSizeForEncoding.argtypes = [ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetMaximumSizeForEncoding.restype = ctypes.c_long
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        for getter in (
            lambda: sc.SCDynamicStoreCopyComputerName(None, None),
            lambda: sc.SCDynamicStoreCopyLocalHostName(None),
        ):
            ref = getter()
            if ref:
                try:
                    val = _cfstring_to_py(cf, ref)
                    if val:
                        names.append(val)
                finally:
                    cf.CFRelease(ref)
    except Exception:  # noqa: BLE001
        return ()
    return tuple(dict.fromkeys(names))


def _macos_host_names() -> tuple[str, ...]:
    """Return cached local macOS ComputerName / LocalHostName / HostName values."""
    global _OS_NAMES_CACHE
    if platform.system() != "Darwin":
        return ()
    with _OS_NAMES_LOCK:
        if _OS_NAMES_CACHE is not None:
            return _OS_NAMES_CACHE
        found = list(_macos_system_config_names())
        if not found:
            for key in ("ComputerName", "LocalHostName", "HostName"):
                try:
                    proc = subprocess.run(
                        ["scutil", "--get", key],
                        capture_output=True,
                        text=True,
                        timeout=1.5,
                        check=False,
                    )
                    if proc.returncode == 0 and proc.stdout.strip():
                        val = proc.stdout.strip()
                        found.append(val)
                        if "." in val:
                            found.append(val.split(".", 1)[0])
                except (OSError, subprocess.SubprocessError):
                    continue
        _OS_NAMES_CACHE = tuple(dict.fromkeys(v.strip() for v in found if v and v.strip()))
        return _OS_NAMES_CACHE


def _read_clipcontext_device_id(path: Path) -> str:
    """Stat-cached read of `deviceID` from a local ClipContext manifest or snapshot file."""
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        st = path.stat()
        sig = (st.st_ino, st.st_size, st.st_mtime_ns)
        key = str(path)
        with _CLIP_CACHE_LOCK:
            cached = _CLIP_ID_CACHE.get(key)
            if cached is not None and cached[0] == sig:
                return cached[1]
        # Bound read size for manifest/snapshot header; manifest.json is ~30KB, snapshot can be larger.
        if st.st_size > 32 * 1024 * 1024:
            return ""
        raw = json.loads(path.read_text(encoding="utf-8"))
        dev = ""
        if isinstance(raw, dict):
            val = raw.get("deviceID") or raw.get("device_id")
            if isinstance(val, str) and val.strip():
                dev = val.strip()[:160]
        with _CLIP_CACHE_LOCK:
            _CLIP_ID_CACHE[key] = (sig, dev)
        return dev
    except (OSError, ValueError, UnicodeDecodeError):
        return ""


def _local_clipcontext_device_ids() -> tuple[str, ...]:
    base = Path.home() / "Library" / "Application Support" / "ClipContext"
    candidates = [
        Path(os.environ.get("CONTEXT_CLIPCONTEXT_MANIFEST", str(base / "Raw" / "manifest.json"))).expanduser(),
        Path(os.environ.get("CONTEXT_CLIPCONTEXT_SNAPSHOT", str(base / "Agent" / "clipboard.json"))).expanduser(),
    ]
    found: list[str] = []
    for p in candidates:
        dev = _read_clipcontext_device_id(p)
        if dev:
            found.append(dev)
    return tuple(dict.fromkeys(found))


def local_device_id_aliases(
    *,
    extra_aliases: Iterable[str] | None = None,
    include_clipcontext_files: bool = True,
) -> frozenset[str]:
    """Return all known local `device_id` aliases belonging to THIS machine."""
    aliases: set[str] = set()

    env_dev = os.environ.get("CONTEXT_HUB_DEVICE_ID", "").strip()
    if env_dev:
        aliases.add(env_dev)

    env_extra = os.environ.get("RAW_MEMORY_LOCAL_DEVICE_ALIASES", "")
    for item in env_extra.split(","):
        cleaned = item.strip()
        if cleaned:
            aliases.add(cleaned)

    with suppress(OSError):
        host = socket.gethostname().strip()
        if host:
            aliases.add(host)
            short = host.split(".", 1)[0].strip()
            if short:
                aliases.add(short)

    for name in _macos_host_names():
        aliases.add(name)
        if "." in name:
            short = name.split(".", 1)[0].strip()
            if short:
                aliases.add(short)

    if include_clipcontext_files:
        for dev in _local_clipcontext_device_ids():
            aliases.add(dev)

    if extra_aliases is not None:
        for item in extra_aliases:
            cleaned = str(item or "").strip()
            if cleaned:
                aliases.add(cleaned)

    return frozenset(aliases)


def is_local_device_id(
    device_id: str | None,
    *,
    local_aliases: Iterable[str] | None = None,
    extra_aliases: Iterable[str] | None = None,
    include_clipcontext_files: bool = True,
) -> bool:
    """Return True iff `device_id` belongs to this machine's local alias set."""
    did = str(device_id or "").strip()
    if not did:
        return False
    aliases = (
        frozenset(str(a).strip() for a in local_aliases if str(a or "").strip())
        if local_aliases is not None
        else local_device_id_aliases(
            extra_aliases=extra_aliases,
            include_clipcontext_files=include_clipcontext_files,
        )
    )
    if did in aliases:
        return True
    did_cf = did.casefold()
    return any(a.casefold() == did_cf for a in aliases)


def equivalent_device_ids(
    device_id: str | None,
    *,
    local_aliases: Iterable[str] | None = None,
    extra_aliases: Iterable[str] | None = None,
    include_clipcontext_files: bool = True,
) -> list[str]:
    """Return equivalent device IDs for cross-channel joins on a single machine.

    - If `device_id` belongs to the local host alias set, returns all local aliases so
      cross-collector records on THIS Mac (hostname, ComputerName, LocalHostName, local
      ClipContext UUID) correlate cleanly.
    - If `device_id` is NOT in the local alias set (e.g. a remote synced machine), returns
      strictly `[device_id]` to preserve multi-device isolation.
    """
    did = str(device_id or "").strip()
    if not did:
        return []
    aliases = (
        frozenset(str(a).strip() for a in local_aliases if str(a or "").strip())
        if local_aliases is not None
        else local_device_id_aliases(
            extra_aliases=extra_aliases,
            include_clipcontext_files=include_clipcontext_files,
        )
    )
    if did in aliases or any(a.casefold() == did.casefold() for a in aliases):
        return sorted(aliases | {did})
    return [did]
