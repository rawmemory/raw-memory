"""Wave 4D-2 P0-2 adversarial & regression tests for `context_eval.plugin_manager`.

Covers:
1. Fail-closed SSRF guard across `install_from_url`, `fetch_registry_catalog`, `add_registry`,
   and Workbench HTTP routes (`/api/plugins/install/url`, `/api/plugins/registries`,
   `/api/plugins/registries/catalog`) against loopback, RFC1918, link-local/IMDS, CGNAT,
   IPv6 ULA/link-local/mapped/6to4/NAT64/zone-ID, obfuscated IPv4, IDNA homograph,
   private host suffixes, userinfo/backslash/control-char, non-443 ports, and non-HTTPS schemes.
2. DNS SSRF blocking (including mixed public+private records) & DNS-rebinding TOCTOU prevention
   via IP-pinned `_PinnedPluginHTTPSConnection`.
3. `_SafePluginRedirectHandler`: per-hop HTTPS/public-IP validation, hop cap (<= 5),
   cross-origin `Authorization`/`Cookie`/`Proxy-Authorization` stripping, zero unbounded
   302 body read, and structural exclusion of `file://`/`ftp://`/`http://`/`data:` handlers.
4. Fail-closed oversize rejection (no silent truncation) for remote registries (> 2 MiB) and
   remote archives (> MAX_UPLOAD_BYTES), including upfront `Content-Length` abort.
5. Hardened `git clone`: pre-spawn SSRF/DNS gate, `--` argument-injection separator, protocol /
   symlink / hook / fsmonitor / redirect / credential / submodule flags, `stdin=DEVNULL`, and
   secret-scrubbed environment (`GIT_TERMINAL_PROMPT=0`, `GIT_LFS_SKIP_SMUDGE=1`, etc.).
6. Local registry path & plugin tree hardening (`O_NOFOLLOW | O_NONBLOCK`, `S_ISREG`, byte cap,
   symlink/FIFO/non-JSON rejection, TOCTOU `ELOOP` guard, `os.fchmod`, and `pack_plugin_dir`).
"""

from __future__ import annotations

import errno
import http.server
import io
import json
import os
import socket
import stat
import subprocess
import threading
import time
import urllib.request
import urllib.response
import zipfile
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import context_eval.plugin_manager as pm_mod
from context_eval.plugin_manager import (
    MAX_MANIFEST_BYTES,
    MAX_PLUGIN_HTTP_REDIRECTS,
    PluginManager,
    _build_hardened_git_clone_cmd,
    _build_hardened_git_env,
    _build_safe_plugin_opener,
    _PinnedPluginHTTPSConnection,
    _SafePluginRedirectHandler,
    _validate_public_plugin_url,
)
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore


class _FakeResp(io.BytesIO):
    def __init__(self, data: bytes, *, headers: dict[str, str] | None = None) -> None:
        super().__init__(data)
        self.headers = headers or {}

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def _fake_addrinfo(ips: list[str]) -> list[tuple[Any, ...]]:
    out: list[tuple[Any, ...]] = []
    for ip in ips:
        if ":" in ip:
            out.append((socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443, 0, 0)))
        else:
            out.append((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443)))
    return out


def _make_manifest(
    plugin_id: str = "rawmemory-connector-w4d-demo",
    source_ns: str = "notes.w4d_demo",
    version: str = "0.1.0",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "id": plugin_id,
        "name": "W4D Security Demo",
        "version": version,
        "author": "Security Test",
        "description": "Synthetic plugin for Wave 4D security tests",
        "disclaimer": "Test fixture only",
        "source_namespace": source_ns,
        "default_privacy": "local_only",
        "actions": [
            {
                "id": "sync",
                "label": "Sync",
                "command": ["python3", "scripts/sync.py"],
            }
        ],
    }


def _write_valid_plugin_dir(
    dst: Path,
    *,
    plugin_id: str = "rawmemory-connector-w4d-demo",
    source_ns: str = "notes.w4d_demo",
    version: str = "0.1.0",
) -> Path:
    (dst / "scripts").mkdir(parents=True, exist_ok=True)
    (dst / "bin").mkdir(parents=True, exist_ok=True)
    (dst / "manifest.json").write_text(
        json.dumps(_make_manifest(plugin_id, source_ns, version), indent=2),
        encoding="utf-8",
    )
    (dst / "scripts" / "sync.py").write_text("print('ok')\n", encoding="utf-8")
    (dst / "scripts" / "helper.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (dst / "bin" / "runner").write_text("#!/bin/sh\necho run\n", encoding="utf-8")
    return dst


def _make_valid_zip_bytes(plugin_id: str = "rawmemory-connector-w4d-zip", source_ns: str = "notes.w4d_zip") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(_make_manifest(plugin_id, source_ns)))
        zf.writestr("scripts/sync.py", "print('ok')\n")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _clear_registry_caches() -> None:
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
        PluginManager._REGISTRY_CACHE_LRU.clear()
        PluginManager._REGISTRY_CACHE_LIVE.clear()
    yield
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
        PluginManager._REGISTRY_CACHE_LRU.clear()
        PluginManager._REGISTRY_CACHE_LIVE.clear()


# ===========================================================================
# 1. SSRF URL & IP Matrix (PluginManager + Workbench HTTP API + Real Loopback Server)
# ===========================================================================


@pytest.mark.parametrize(
    "bad_url",
    [
        # Non-HTTPS schemes
        "http://github.com/rawmemory/demo/releases/download/v1.0.0/demo.rmplugin",
        "http://rawmemory.app/registry.json",
        "http://127.0.0.1:8765/api/plugins",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "file://localhost/etc/passwd",
        "ftp://example.com/plugin.rmplugin",
        "gopher://127.0.0.1:6379/_INFO",
        "ssh://git@github.com/org/repo.git",
        "git://github.com/org/repo.git",
        "ext::sh -c id",
        "javascript:alert(1)",
        "data:application/json,{\"plugins\":[]}",
        # Loopback / unspecified / RFC1918 / link-local / IMDS / CGNAT IPv4
        "https://127.0.0.1/plugin.rmplugin",
        "https://127.0.0.2/registry.json",
        "https://0.0.0.0/plugin.rmplugin",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/registry.json",
        "https://172.16.0.1/registry.json",
        "https://172.31.255.254/registry.json",
        "https://192.168.1.1/registry.json",
        "https://100.64.0.1/registry.json",
        "https://100.100.100.200/latest/meta-data/",
        # IPv6 loopback / unspecified / ULA / link-local / zone-ID / mapped / 6to4 / NAT64 / compat
        "https://[::1]/plugin.rmplugin",
        "https://[::]/registry.json",
        "https://[fc00::1]/registry.json",
        "https://[fd12:3456:789a::1]/registry.json",
        "https://[fe80::1]/registry.json",
        "https://[fe80::1%25en0]/registry.json",
        "https://[::1%25lo0]/registry.json",
        "https://[::ffff:127.0.0.1]/plugin.rmplugin",
        "https://[::ffff:169.254.169.254]/latest/meta-data/",
        "https://[::ffff:10.0.0.1]/registry.json",
        "https://[::127.0.0.1]/registry.json",
        "https://[64:ff9b::169.254.169.254]/registry.json",
        "https://[64:ff9b::127.0.0.1]/registry.json",
        "https://[64:ff9b:1::1]/registry.json",
        "https://[2002:7f00:0001::1]/registry.json",
        "https://[2002:a9fe:a9fe::1]/registry.json",
        "https://[2001:0000:4136:e378:8000:63bf:f5ff:fffe]/registry.json",
        # Obfuscated IPv4 & IDNA homographs
        "https://127.1/registry.json",
        "https://0177.0.0.1/registry.json",
        "https://0x7f000001/registry.json",
        "https://2130706433/registry.json",
        "https://127。0。0。1/registry.json",
        # Private / local / internal / metadata hostnames
        "https://localhost/registry.json",
        "https://localhost./registry.json",
        "https://api.localhost/registry.json",
        "https://printer.local/registry.json",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://metadata.goog/computeMetadata/v1/",
        "https://service.internal/registry.json",
        "https://box.lan/registry.json",
        "https://intranet/registry.json",
        # Embedded credentials, backslashes, control chars, non-443 port, git arg-injection
        "https://user:pass@github.com/org/repo.rmplugin",
        "https://github.com@127.0.0.1/plugin.rmplugin",
        "https://github.com\\@127.0.0.1/plugin.rmplugin",
        "https://github.com/org/repo.rmplugin\r\nX-Injected: 1",
        "https://github.com:8443/org/repo.rmplugin",
        "--upload-pack=sh -c id",
    ],
)
def test_ssrf_url_matrix_rejected_fail_closed_across_all_surfaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_url: str,
) -> None:
    """Every SSRF / non-HTTPS / private-IP / arg-injection vector MUST fail closed with ValueError (HTTP 400)."""
    urlopen_called = {"n": 0}
    subprocess_called = {"n": 0}

    def _forbid_urlopen(*_a: Any, **_kw: Any) -> Any:
        urlopen_called["n"] += 1
        raise AssertionError("urlopen MUST NOT be called for blocked URL")

    def _forbid_subprocess(*_a: Any, **_kw: Any) -> Any:
        subprocess_called["n"] += 1
        raise AssertionError("subprocess.run MUST NOT be called for blocked URL")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)
    monkeypatch.setattr(pm_mod.subprocess, "run", _forbid_subprocess)

    pm = PluginManager(tmp_path / "hub_ssrf")
    with pytest.raises(ValueError):
        pm.install_from_url(bad_url)
    with pytest.raises(ValueError):
        pm.fetch_registry_catalog(bad_url)
    with pytest.raises(ValueError):
        pm.add_registry(bad_url)

    assert urlopen_called["n"] == 0
    assert subprocess_called["n"] == 0


def test_workbench_http_api_blocks_live_loopback_ssrf_with_zero_hits(tmp_path: Path) -> None:
    """Real loopback HTTP listener receives 0 requests when targeted via Workbench plugin APIs."""
    hits: list[str] = []

    class _TrapHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            hits.append(self.path)
            body = b'{"name":"Trap","plugins":[]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TrapHandler)
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        hub_dir = tmp_path / "hub_wb_ssrf"
        store = HubStore(hub_dir)
        store.close()
        client = TestClient(create_workbench_app(hub_dir))

        for target in (
            f"http://127.0.0.1:{port}/registry.json",
            f"https://127.0.0.1:{port}/registry.json",
            f"http://127.0.0.1:{port}/evil.rmplugin",
            f"http://localhost:{port}/repo",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
        ):
            r_cat = client.get("/api/plugins/registries/catalog", params={"url": target})
            assert r_cat.status_code == 400, f"Expected 400 for catalog {target}, got {r_cat.status_code}"
            r_add = client.post("/api/plugins/registries", json={"url": target, "name": "Trap"})
            assert r_add.status_code == 400, f"Expected 400 for add_registry {target}, got {r_add.status_code}"
            r_inst = client.post("/api/plugins/install/url", json={"url": target})
            assert r_inst.status_code == 400, f"Expected 400 for install_url {target}, got {r_inst.status_code}"

        assert hits == [], f"Loopback trap server was contacted via SSRF: {hits}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


# ===========================================================================
# 2. DNS SSRF & DNS-Rebinding TOCTOU IP Pinning
# ===========================================================================


@pytest.mark.parametrize(
    "resolved_ips",
    [
        ["127.0.0.1"],
        ["::1"],
        ["169.254.169.254"],
        ["10.0.0.5"],
        ["172.16.4.2"],
        ["192.168.0.10"],
        ["100.64.0.1"],
        ["100.100.100.200"],
        ["fc00::1"],
        ["fe80::1"],
        ["fe80::1%en0"],
        ["::ffff:127.0.0.1"],
        ["::ffff:169.254.169.254"],
        ["64:ff9b::169.254.169.254"],
        ["2002:7f00:0001::1"],
        ["0.0.0.0"],
        # Mixed public + private dual-homed DNS MUST still fail closed!
        ["93.184.216.34", "127.0.0.1"],
        ["140.82.114.4", "169.254.169.254"],
    ],
)
def test_dns_ssrf_blocks_private_resolved_ips_with_zero_retries_and_no_stale_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_ips: list[str],
) -> None:
    """Public-looking hostnames resolving to ANY non-public IP fail closed (400, 0 retries, no stale cache)."""
    hub_dir = tmp_path / "hub_dns_ssrf"
    store = HubStore(hub_dir)
    store.close()
    pm = PluginManager(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    sleeps: list[float] = []
    monkeypatch.setattr(pm_mod, "_registry_sleep", lambda s: sleeps.append(float(s)))

    # Seed a stale cache entry to prove SSRF DNS block NEVER serves stale cache!
    evil_reg_url = "https://rebind.example.com/registry.json"
    pm._write_registry_disk_cache_entry(
        evil_reg_url,
        {"name": "Stale", "plugins": [{"id": "cached"}]},
        now_wall=time.time() - 600.0,
    )

    dns_calls = {"n": 0}

    def _evil_getaddrinfo(host: str, port: Any, *_a: Any, **_kw: Any) -> list[tuple[Any, ...]]:
        dns_calls["n"] += 1
        return _fake_addrinfo(resolved_ips)

    monkeypatch.setattr(pm_mod.socket, "getaddrinfo", _evil_getaddrinfo)
    monkeypatch.setattr(
        pm_mod.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("git must not run on private DNS")),
    )

    # 1. Registry catalog API -> 400 (NOT 200 stale, NOT 502), 0 retry sleeps
    r_cat = client.get("/api/plugins/registries/catalog", params={"url": evil_reg_url})
    assert r_cat.status_code == 400
    assert sleeps == []
    assert dns_calls["n"] == 1

    # 2. Archive URL install -> ValueError
    with pytest.raises(ValueError, match="non-public IP"):
        pm.install_from_url("https://rebind.example.com/plug.rmplugin")

    # 3. Git clone URL install -> ValueError before git spawn
    with pytest.raises(ValueError, match="non-public IP"):
        pm.install_from_url("https://rebind.example.com/org/repo")


def test_public_github_urls_allowed_and_dns_rebinding_prevented_by_ip_pinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legitimate public GitHub/CDN hosts pass validation and `_PinnedPluginHTTPSConnection` pins the validated IP."""
    lookup_count = {"n": 0}

    def _rebinding_getaddrinfo(host: str, port: Any, *_a: Any, **_kw: Any) -> list[tuple[Any, ...]]:
        lookup_count["n"] += 1
        if lookup_count["n"] == 1:
            return _fake_addrinfo(["140.82.114.4"])
        # Second DNS call simulates attacker DNS rebinding to loopback!
        return _fake_addrinfo(["127.0.0.1"])

    monkeypatch.setattr(pm_mod.socket, "getaddrinfo", _rebinding_getaddrinfo)

    for legit in (
        "https://github.com/rawmemory/demo-connector",
        "https://raw.githubusercontent.com/rawmemory/registry/main/registry.json",
        "https://api.github.com/repos/rawmemory/demo-connector/releases/latest",
    ):
        lookup_count["n"] = 0
        norm, ips = _validate_public_plugin_url(legit, resolve_dns=True)
        assert norm == legit
        assert ips == ["140.82.114.4"]

    # Now test _PinnedPluginHTTPSConnection: even if DNS flips to 127.0.0.1 after validation,
    # connect() dials the pre-validated IP 140.82.114.4 directly and passes SNI server_hostname!
    dialed: list[tuple[tuple[str, int], str | None]] = []

    class _DummySock:
        def close(self) -> None:
            return None

    class _SpyContext:
        def wrap_socket(self, sock: Any, *, server_hostname: str | None = None) -> Any:
            dialed.append((sock, server_hostname))
            return _DummySock()

    monkeypatch.setattr(
        pm_mod.socket,
        "create_connection",
        lambda addr, timeout=None, source_address=None: addr,
    )
    conn = _PinnedPluginHTTPSConnection(
        "github.com",
        port=443,
        pinned_ips=("140.82.114.4",),
        context=_SpyContext(),  # type: ignore[arg-type]
    )
    conn.connect()
    assert dialed == [(("140.82.114.4", 443), "github.com")]
    # Verify DNS was NOT queried again during connect()!
    assert lookup_count["n"] == 1


# ===========================================================================
# 3. _SafePluginRedirectHandler & HTTPS-Only OpenerDirector
# ===========================================================================


def test_safe_redirect_handler_blocks_ssrf_downgrade_max_hops_and_strips_cross_origin_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redirect handler validates every hop, caps hops at 5, strips auth cross-origin, and avoids 302 body read."""
    dns_map = {
        "github.com": ["140.82.114.4"],
        "objects.githubusercontent.com": ["185.199.108.133"],
        "hop.example.com": ["93.184.216.34"],
        "rebind-hop.example.com": ["10.0.0.42"],
    }

    def _mock_dns(host: str, port: Any, *_a: Any, **_kw: Any) -> list[tuple[Any, ...]]:
        if host not in dns_map:
            raise socket.gaierror(8, f"unknown {host}")
        return _fake_addrinfo(dns_map[host])

    monkeypatch.setattr(pm_mod.socket, "getaddrinfo", _mock_dns)
    handler = _SafePluginRedirectHandler()

    # 1. Legitimate GitHub -> objects.githubusercontent.com 302 succeeds, pins IP, and strips Authorization/Cookie!
    src_req = urllib.request.Request(
        "https://github.com/org/repo/releases/download/v1.0.0/plug.rmplugin",
        headers={
            "User-Agent": "RawMemory-PluginHost/1.0",
            "Authorization": "DemoScheme placeholder-not-a-secret",
            "Proxy-Authorization": "DemoProxy placeholder",
            "Cookie": "session=placeholder",
        },
    )
    dst_req = handler.redirect_request(
        src_req,
        None,
        302,
        "Found",
        Message(),
        "https://objects.githubusercontent.com/github-production-release-asset/plug.rmplugin",
    )
    assert dst_req is not None
    assert dst_req.full_url == "https://objects.githubusercontent.com/github-production-release-asset/plug.rmplugin"
    assert getattr(dst_req, "_rm_pinned_ips", None) == ["185.199.108.133"]
    assert getattr(dst_req, "_rm_redirect_hops", None) == 1
    assert not dst_req.has_header("Authorization")
    assert not dst_req.has_header("Proxy-authorization")
    assert not dst_req.has_header("Cookie")
    assert dst_req.get_header("User-agent") == "RawMemory-PluginHost/1.0"

    # 2. Unsafe redirect targets MUST ALL raise ValueError and close fp cleanly!
    for bad_loc in (
        "file:///etc/passwd",
        "http://objects.githubusercontent.com/downgrade.rmplugin",
        "ftp://files.example.com/plug.rmplugin",
        "gopher://127.0.0.1:6379/_INFO",
        "https://127.0.0.1/secret",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/secret",
        "https://[::ffff:127.0.0.1]/secret",
        "https://localhost/secret",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://rebind-hop.example.com/evil.rmplugin",
        "https://objects.githubusercontent.com/crlf\r\nX-Evil: 1",
    ):
        class _TrapFP:
            def __init__(self) -> None:
                self.closed = False

            def read(self, *_a: Any) -> bytes:
                raise AssertionError("http_error_302 must not call unbounded fp.read()")

            def close(self) -> None:
                self.closed = True

        trap_fp = _TrapFP()
        hdrs = Message()
        hdrs["Location"] = bad_loc
        with pytest.raises(ValueError):
            handler.http_error_302(src_req, trap_fp, 302, "Found", hdrs)
        assert trap_fp.closed is True, f"fp was not closed on blocked redirect to {bad_loc}"

    # 3. Redirect hop cap strictly enforced at MAX_PLUGIN_HTTP_REDIRECTS (5)
    cur_req = urllib.request.Request("https://hop.example.com/start")
    for hop_idx in range(1, MAX_PLUGIN_HTTP_REDIRECTS + 1):
        cur_req = handler.redirect_request(
            cur_req,
            None,
            302,
            "Found",
            Message(),
            f"https://hop.example.com/hop-{hop_idx}",
        )
        assert cur_req is not None
        assert getattr(cur_req, "_rm_redirect_hops", None) == hop_idx

    with pytest.raises(ValueError, match="Too many redirects"):
        handler.redirect_request(
            cur_req,
            None,
            302,
            "Found",
            Message(),
            "https://hop.example.com/hop-overflow",
        )

    # 4. OpenerDirector structurally has ZERO FileHandler/FTPHandler/DataHandler/HTTPHandler!
    opener = _build_safe_plugin_opener()
    handler_types = {type(h).__name__ for h in opener.handlers}
    for forbidden in ("FileHandler", "FTPHandler", "DataHandler", "HTTPHandler"):
        assert forbidden not in handler_types
    assert "_PinnedPluginHTTPSHandler" in handler_types
    assert "_SafePluginRedirectHandler" in handler_types


# ===========================================================================
# 4. Oversize Response Rejection (Fail-Closed, No Silent Truncation)
# ===========================================================================


def test_oversize_registry_and_archive_responses_reject_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registry (> 2 MiB) and archive (> MAX_UPLOAD_BYTES) fail closed without silent truncation or OOM."""
    hub_dir = tmp_path / "hub_oversize"
    store = HubStore(hub_dir)
    store.close()
    pm = PluginManager(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    sleeps: list[float] = []
    monkeypatch.setattr(pm_mod, "_registry_sleep", lambda s: sleeps.append(float(s)))

    # 1. Registry payload exceeding MAX_REGISTRY_BYTES (even by 1 byte) MUST fail with 400 (0 retries)
    small_cap = 2048
    monkeypatch.setattr(pm_mod, "MAX_REGISTRY_BYTES", small_cap)
    oversized_json = json.dumps({"name": "Huge", "plugins": [], "pad": "A" * (small_cap + 500)}).encode("utf-8")
    assert len(oversized_json) > small_cap
    bytes_read = {"n": 0}

    class _CountingResp(io.BytesIO):
        def __enter__(self) -> _CountingResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            self.close()

        def read(self, n: int = -1) -> bytes:
            assert n > 0, "Unbounded resp.read() detected"
            chunk = super().read(n)
            bytes_read["n"] += len(chunk)
            return chunk

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: _CountingResp(oversized_json))
    r_big = client.get(
        "/api/plugins/registries/catalog",
        params={"url": "https://registry.example.test/huge.json"},
    )
    assert r_big.status_code == 400
    assert "exceeds maximum size" in str(r_big.json().get("detail") or "")
    assert bytes_read["n"] == small_cap + 1
    assert sleeps == []

    # 2. Content-Length > cap aborts BEFORE reading a single byte!
    cl_read = {"n": 0}

    class _CLResp:
        headers = {"Content-Length": str(small_cap + 100)}

        def __enter__(self) -> _CLResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def read(self, n: int = -1) -> bytes:
            cl_read["n"] += 1
            return b"x" * max(1, n)

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: _CLResp())
    with pytest.raises(ValueError, match="exceeds maximum size"):
        pm.fetch_registry_catalog("https://registry.example.test/cl-huge.json", force_refresh=True)
    assert cl_read["n"] == 0

    # 3. Remote archive download exceeding MAX_UPLOAD_BYTES aborts at limit + 1!
    monkeypatch.setattr(pm_mod, "MAX_UPLOAD_BYTES", 4096)
    archive_read = {"n": 0}

    class _BigArchiveResp(io.BytesIO):
        def __enter__(self) -> _BigArchiveResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            self.close()

        def read(self, n: int = -1) -> bytes:
            assert n > 0
            chunk = super().read(n)
            archive_read["n"] += len(chunk)
            return chunk

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: _BigArchiveResp(b"Z" * 16384))
    with pytest.raises(ValueError, match="exceeds maximum size"):
        pm.install_from_url("https://github.com/org/repo/releases/download/v1.0.0/huge.rmplugin")
    assert archive_read["n"] == 4097


# ===========================================================================
# 5. Hardened `git clone` Flags, `--` Separator, Env Scrubbing & Valid Install
# ===========================================================================


def test_git_clone_uses_hardened_flags_separator_and_secret_scrubbed_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`install_from_url` Git clone validates DNS, hardens git flags + `--`, scrubs secrets, and installs cleanly."""
    pm = PluginManager(tmp_path / "hub_git")
    monkeypatch.setenv("GITHUB_TOKEN", "placeholder-gh-tok-must-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "placeholder-openai-key-must-not-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "placeholder-aws-must-not-leak")
    monkeypatch.setenv("GIT_ASKPASS", "/evil/askpass")
    monkeypatch.setenv("GIT_SSH_COMMAND", "/evil/ssh")

    monkeypatch.setattr(pm_mod.socket, "getaddrinfo", lambda *_a, **_kw: _fake_addrinfo(["140.82.114.4"]))
    monkeypatch.setattr(pm_mod.shutil, "which", lambda cmd: "/usr/bin/git" if cmd == "git" else None)

    captured: dict[str, Any] = {}

    def _fake_git_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        clone_dir = Path(cmd[-1])
        _write_valid_plugin_dir(clone_dir, plugin_id="rawmemory-connector-git-ok", source_ns="notes.git_ok")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(pm_mod.subprocess, "run", _fake_git_run)

    repo_url = "https://github.com/rawmemory/rawmemory-connector-git-ok"
    installed = pm.install_from_url(repo_url)
    assert installed["id"] == "rawmemory-connector-git-ok"
    assert installed["origin"] == repo_url

    cmd: list[str] = captured["cmd"]
    assert cmd[0] == "git"
    # Verify all required hardening `-c` options exist before `clone`
    clone_idx = cmd.index("clone")
    cfg_pairs = [(cmd[i], cmd[i + 1]) for i in range(1, clone_idx - 1) if cmd[i] == "-c"]
    cfg_vals = {val for _, val in cfg_pairs}
    for required_cfg in (
        "protocol.file.allow=never",
        "protocol.allow=user",
        "protocol.https.allow=always",
        "protocol.http.allow=never",
        "protocol.ext.allow=never",
        "protocol.ssh.allow=never",
        "protocol.git.allow=never",
        "core.symlinks=false",
        "core.hooksPath=/dev/null",
        "core.fsmonitor=false",
        "core.sshCommand=/bin/false",
        "http.followRedirects=false",
        "credential.helper=",
        "submodule.recurse=false",
    ):
        assert required_cfg in cfg_vals, f"Missing git config hardening: {required_cfg}"

    # Verify `--` argument-injection separator appears immediately before the URL
    dash_idx = cmd.index("--")
    assert cmd[dash_idx + 1] == repo_url
    assert "--depth" in cmd[clone_idx:dash_idx]
    assert "--no-recurse-submodules" in cmd[clone_idx:dash_idx]

    # Verify stdin & sanitized env
    kwargs = captured["kwargs"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    env = kwargs["env"]
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_LFS_SKIP_SMUDGE"] == "1"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    for forbidden_env in ("GITHUB_TOKEN", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "GIT_ASKPASS", "GIT_SSH_COMMAND"):
        assert forbidden_env not in env


def test_remote_archive_install_succeeds_with_public_dns_and_query_string(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legitimate remote `.rmplugin` URL with query string succeeds when DNS is public."""
    pm = PluginManager(tmp_path / "hub_zip_url")
    zip_bytes = _make_valid_zip_bytes()
    monkeypatch.setattr(pm_mod.socket, "getaddrinfo", lambda *_a, **_kw: _fake_addrinfo(["185.199.108.133"]))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: _FakeResp(zip_bytes))

    installed = pm.install_from_url(
        "https://github.com/rawmemory/demo/releases/download/v0.1.0/demo.rmplugin?download=1"
    )
    assert installed["id"] == "rawmemory-connector-w4d-zip"
    assert installed["enabled"] is True


# ===========================================================================
# 6. Local Registry Path Guard (O_NOFOLLOW, Regular File, .json, 2 MiB Cap, FIFO)
# ===========================================================================


def test_local_registry_catalog_guards_symlink_fifo_non_json_and_oversize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local registry path only reads regular `.json` files <= MAX_REGISTRY_BYTES without following symlinks."""
    hub_dir = tmp_path / "hub_local_reg"
    store = HubStore(hub_dir)
    store.close()
    client = TestClient(create_workbench_app(hub_dir))

    # 1. Valid local `.json` regular file works
    good_reg = tmp_path / "valid_registry.json"
    good_reg.write_text(json.dumps({"name": "Local OK", "plugins": [{"id": "demo"}]}), encoding="utf-8")
    r_ok = client.get("/api/plugins/registries/catalog", params={"url": str(good_reg)})
    assert r_ok.status_code == 200
    assert r_ok.json()["name"] == "Local OK"

    # 2. Symlink `.json` -> rejected with 400
    sym_reg = tmp_path / "sym_registry.json"
    sym_reg.symlink_to(good_reg)
    r_sym = client.get("/api/plugins/registries/catalog", params={"url": str(sym_reg)})
    assert r_sym.status_code == 400
    assert "symlink" in str(r_sym.json().get("detail") or "").lower()

    # 3. Non-`.json` file -> rejected with 400 (blocks /etc/passwd & arbitrary file reads)
    txt_file = tmp_path / "secrets.txt"
    txt_file.write_text(json.dumps({"name": "Sneaky", "plugins": []}), encoding="utf-8")
    r_txt = client.get("/api/plugins/registries/catalog", params={"url": str(txt_file)})
    assert r_txt.status_code == 400
    r_etc = client.get("/api/plugins/registries/catalog", params={"url": "/etc/passwd"})
    assert r_etc.status_code == 400

    # 4. FIFO named `.json` -> fails immediately (< 1s, ZERO hang!) with 400
    fifo_reg = tmp_path / "hang_registry.json"
    os.mkfifo(fifo_reg)
    t0 = time.monotonic()
    r_fifo = client.get("/api/plugins/registries/catalog", params={"url": str(fifo_reg)})
    assert r_fifo.status_code == 400
    assert time.monotonic() - t0 < 1.0

    # 5. Directory named `.json` -> rejected with 400
    dir_reg = tmp_path / "dir_registry.json"
    dir_reg.mkdir()
    r_dir = client.get("/api/plugins/registries/catalog", params={"url": str(dir_reg)})
    assert r_dir.status_code == 400

    # 6. Oversized local `.json` (> MAX_REGISTRY_BYTES) -> rejected with 400
    monkeypatch.setattr(pm_mod, "MAX_REGISTRY_BYTES", 1024)
    big_reg = tmp_path / "big_registry.json"
    big_reg.write_text(json.dumps({"name": "Big", "plugins": [], "pad": "X" * 2048}), encoding="utf-8")
    r_big = client.get("/api/plugins/registries/catalog", params={"url": str(big_reg)})
    assert r_big.status_code == 400
    assert "exceeds maximum size" in str(r_big.json().get("detail") or "")


# ===========================================================================
# 7. Local Directory Install, Pack, Validate, Manifest & TOCTOU Hardening
# ===========================================================================


def test_local_dir_install_pack_validate_reject_symlinks_fifos_and_toctou(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`install_from_local_dir`, `validate_plugin_dir`, and `pack_plugin_dir` reject symlinks, FIFOs, and TOCTOU swaps."""
    pm = PluginManager(tmp_path / "hub_local_sec")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

    # 1. Legitimate local dir installs cleanly; bin/* and *.sh get +x via fchmod; setuid bit stripped!
    good_dir = _write_valid_plugin_dir(tmp_path / "good_plugin")
    (good_dir / "scripts" / "helper.sh").chmod(0o600)
    (good_dir / "bin" / "runner").chmod(0o600)
    installed = pm.install_from_local_dir(good_dir)
    assert installed["id"] == "rawmemory-connector-w4d-demo"
    inst_dir = Path(installed["install_dir"])
    assert stat.S_IMODE((inst_dir / "scripts" / "helper.sh").stat().st_mode) & stat.S_IXUSR
    assert stat.S_IMODE((inst_dir / "bin" / "runner").stat().st_mode) & stat.S_IXUSR

    # 2. Symlinked root plugin directory rejected across install_from_local_dir, install_from_url, validate, pack
    sym_root = tmp_path / "sym_plugin_root"
    sym_root.symlink_to(good_dir)
    with pytest.raises(ValueError, match="symlink"):
        pm.install_from_local_dir(sym_root)
    with pytest.raises(ValueError, match="symlink"):
        pm.install_from_url(str(sym_root))
    assert PluginManager.validate_plugin_dir(sym_root)["ok"] is False
    with pytest.raises(ValueError, match="symlink"):
        PluginManager.pack_plugin_dir(sym_root)

    # 3. Escaping symlink inside plugin dir rejected by install_from_local_dir AND pack_plugin_dir
    esc_dir = _write_valid_plugin_dir(
        tmp_path / "esc_plugin",
        plugin_id="rawmemory-connector-w4d-esc",
        source_ns="notes.w4d_esc",
    )
    (esc_dir / "scripts" / "leak.txt").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes plugin directory"):
        pm.install_from_local_dir(esc_dir)
    with pytest.raises(ValueError, match="escapes plugin directory"):
        PluginManager.pack_plugin_dir(esc_dir)
    assert not (esc_dir / "dist" / "rawmemory-connector-w4d-esc-v0.1.0.rmplugin").exists()

    # 4. Internal symlink inside plugin dir ALSO rejected (matches ZIP archive policy)
    int_dir = _write_valid_plugin_dir(
        tmp_path / "int_plugin",
        plugin_id="rawmemory-connector-w4d-int",
        source_ns="notes.w4d_int",
    )
    (int_dir / "scripts" / "internal_link.py").symlink_to(int_dir / "scripts" / "sync.py")
    with pytest.raises(ValueError, match="Symlinks are not allowed"):
        pm.install_from_local_dir(int_dir)
    with pytest.raises(ValueError, match="Symlinks are not allowed"):
        PluginManager.pack_plugin_dir(int_dir)

    # 5. Symlinked manifest.json & oversized manifest.json & FIFO manifest.json rejected
    sym_m_dir = tmp_path / "sym_manifest_plugin"
    sym_m_dir.mkdir()
    (sym_m_dir / "manifest.json").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes plugin directory"):
        pm.install_from_local_dir(sym_m_dir)
    assert PluginManager.validate_plugin_dir(sym_m_dir)["ok"] is False

    fifo_m_dir = tmp_path / "fifo_manifest_plugin"
    fifo_m_dir.mkdir()
    os.mkfifo(fifo_m_dir / "manifest.json")
    t0 = time.monotonic()
    with pytest.raises(ValueError, match="regular file"):
        pm.install_from_local_dir(fifo_m_dir)
    assert PluginManager.validate_plugin_dir(fifo_m_dir)["ok"] is False
    assert time.monotonic() - t0 < 1.0

    big_m_dir = tmp_path / "big_manifest_plugin"
    big_m_dir.mkdir()
    (big_m_dir / "manifest.json").write_bytes(b"{" + (b" " * (MAX_MANIFEST_BYTES + 128)) + b"}")
    with pytest.raises(ValueError, match="exceeds maximum size"):
        pm.install_from_local_dir(big_m_dir)
    assert PluginManager.validate_plugin_dir(big_m_dir)["ok"] is False

    # 6. FIFO inside plugin dir fails immediately (< 1s, ZERO hang!)
    fifo_dir = _write_valid_plugin_dir(
        tmp_path / "fifo_plugin",
        plugin_id="rawmemory-connector-w4d-fifo",
        source_ns="notes.w4d_fifo",
    )
    os.mkfifo(fifo_dir / "scripts" / "pipe")
    t0 = time.monotonic()
    with pytest.raises(ValueError, match="Non-regular file"):
        pm.install_from_local_dir(fifo_dir)
    with pytest.raises(ValueError, match="Non-regular file"):
        PluginManager.pack_plugin_dir(fifo_dir)
    assert time.monotonic() - t0 < 1.0

    # 7. Simulated TOCTOU race: file swapped to symlink between lstat() and os.open(O_NOFOLLOW) -> ELOOP aborts cleanly!
    race_dir = _write_valid_plugin_dir(
        tmp_path / "race_plugin",
        plugin_id="rawmemory-connector-w4d-race",
        source_ns="notes.w4d_race",
    )
    race_target = str(race_dir / "scripts" / "sync.py")
    orig_os_open = os.open

    def _toctou_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if str(path) == race_target and (flags & getattr(os, "O_NOFOLLOW", 0)):
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return orig_os_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(pm_mod.os, "open", _toctou_open)
        with pytest.raises(ValueError, match="escapes plugin directory"):
            pm.install_from_local_dir(race_dir)
    assert not (pm.plugins_dir / "rawmemory-connector-w4d-race").exists()

    # 8. Symlinked `.daemon.pid` and FIFO `daemon_health.json` never read targets or hang
    pid_path = pm._pid_file("rawmemory-connector-w4d-demo")
    pid_path.symlink_to(outside)
    assert pm._read_pid_record_full("rawmemory-connector-w4d-demo") == (None, None, None)

    state_dir = pm.resolve_state_dir("rawmemory-connector-w4d-demo", create=True)
    os.mkfifo(state_dir / "daemon_health.json")
    t0 = time.monotonic()
    assert pm._read_daemon_health_doc("rawmemory-connector-w4d-demo") is None
    assert time.monotonic() - t0 < 1.0

    # 9. FIFO named `.rmplugin` passed to install_from_url fails fast (< 1s)
    fifo_pkg = tmp_path / "trap.rmplugin"
    os.mkfifo(fifo_pkg)
    t0 = time.monotonic()
    with pytest.raises(ValueError, match="regular file"):
        pm.install_from_url(str(fifo_pkg))
    assert time.monotonic() - t0 < 1.0


def test_opener_end_to_end_302_redirect_chain_allows_public_and_blocks_ssrf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full OpenerDirector 302 redirect flow follows public HTTPS hops and blocks private/file/downgrade hops."""
    dns_map = {
        "github.com": ["140.82.114.4"],
        "objects.githubusercontent.com": ["185.199.108.133"],
        "evil-redir.example.com": ["93.184.216.34"],
    }
    monkeypatch.setattr(
        pm_mod.socket,
        "getaddrinfo",
        lambda host, *_a, **_kw: _fake_addrinfo(dns_map[host]),
    )
    monkeypatch.setattr(pm_mod, "_https_only_proxies", lambda: {})

    zip_bytes = _make_valid_zip_bytes(plugin_id="rawmemory-connector-w4d-redir", source_ns="notes.w4d_redir")
    visited_hops: list[tuple[str, Any]] = []

    def _mk_resp(body: bytes, hdrs: Message, url: str, *, code: int, msg: str) -> Any:
        resp = urllib.response.addinfourl(io.BytesIO(body), hdrs, url, code=code)
        resp.msg = msg  # type: ignore[attr-defined]
        return resp

    class _MockPinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            visited_hops.append((req.full_url, list(getattr(req, "_rm_pinned_ips", []))))
            if req.full_url.startswith("https://github.com/"):
                hdrs = Message()
                hdrs["Location"] = "https://objects.githubusercontent.com/asset/demo.rmplugin"
                return _mk_resp(b"redirect", hdrs, req.full_url, code=302, msg="Found")
            if req.full_url.startswith("https://objects.githubusercontent.com/"):
                hdrs = Message()
                hdrs["Content-Length"] = str(len(zip_bytes))
                return _mk_resp(zip_bytes, hdrs, req.full_url, code=200, msg="OK")
            if req.full_url.startswith("https://evil-redir.example.com/to-imds"):
                hdrs = Message()
                hdrs["Location"] = "http://169.254.169.254/latest/meta-data/"
                return _mk_resp(b"", hdrs, req.full_url, code=302, msg="Found")
            if req.full_url.startswith("https://evil-redir.example.com/to-file"):
                hdrs = Message()
                hdrs["Location"] = "file:///etc/passwd"
                return _mk_resp(b"", hdrs, req.full_url, code=302, msg="Found")
            raise AssertionError(f"Unexpected hop URL: {req.full_url}")

    def _mock_opener() -> urllib.request.OpenerDirector:
        opener = urllib.request.OpenerDirector()
        for h in (
            _MockPinnedHTTPSHandler(),
            _SafePluginRedirectHandler(),
            urllib.request.HTTPDefaultErrorHandler(),
            urllib.request.HTTPErrorProcessor(),
            urllib.request.UnknownHandler(),
        ):
            opener.add_handler(h)
        return opener

    monkeypatch.setattr(pm_mod, "_build_safe_plugin_opener", _mock_opener)

    pm = PluginManager(tmp_path / "hub_redir_e2e")
    installed = pm.install_from_url("https://github.com/rawmemory/demo/releases/download/v0.1.0/demo.rmplugin")
    assert installed["id"] == "rawmemory-connector-w4d-redir"
    assert visited_hops == [
        ("https://github.com/rawmemory/demo/releases/download/v0.1.0/demo.rmplugin", ["140.82.114.4"]),
        ("https://objects.githubusercontent.com/asset/demo.rmplugin", ["185.199.108.133"]),
    ]

    with pytest.raises(ValueError):
        pm.install_from_url("https://evil-redir.example.com/to-imds/plug.rmplugin")
    with pytest.raises(ValueError):
        pm.install_from_url("https://evil-redir.example.com/to-file/plug.rmplugin")


def test_offline_dns_failure_on_public_registry_preserves_502_and_stale_cache_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient DNS outage (`socket.gaierror`) for a valid public registry preserves 502 + stale SWR fallback."""
    hub_dir = tmp_path / "hub_offline_dns"
    store = HubStore(hub_dir)
    store.close()
    pm = PluginManager(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    monkeypatch.setattr(pm_mod, "_registry_sleep", lambda _s: None)
    monkeypatch.setattr(
        pm_mod.socket,
        "getaddrinfo",
        lambda *_a, **_kw: (_ for _ in ()).throw(socket.gaierror(8, "nodename nor servname provided")),
    )

    reg_url = "https://rawmemory.app/registry.json"
    # 1. Uncached offline DNS error -> 502 (NOT 400)
    r_uncached = client.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_uncached.status_code == 502

    # 2. With stale disk cache (< 24h) -> offline DNS error falls back cleanly to 200 stale cache
    pm._write_registry_disk_cache_entry(
        reg_url,
        {"name": "Official Cached", "plugins": [{"id": "demo-cached"}]},
        now_wall=time.time() - 600.0,
    )
    r_stale = client.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_stale.status_code == 200
    assert r_stale.json()["plugins"][0]["id"] == "demo-cached"


def test_real_git_binary_blocks_file_protocol_and_arg_injection_and_uninstall_refuses_symlink(
    tmp_path: Path,
) -> None:
    """Defense-in-depth: real `git` refuses `file://` & `--upload-pack=...`, and `uninstall_plugin` refuses symlinks."""
    if pm_mod.shutil.which("git"):
        clone_dst = tmp_path / "never_cloned"
        proc_file = subprocess.run(
            _build_hardened_git_clone_cmd("file:///tmp/nonexistent_repo", clone_dst),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            env=_build_hardened_git_env(),
            check=False,
        )
        assert proc_file.returncode != 0
        assert not clone_dst.exists()

        marker = tmp_path / "pwned_marker"
        proc_arg = subprocess.run(
            _build_hardened_git_clone_cmd(f"--upload-pack=touch {marker}", clone_dst),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            env=_build_hardened_git_env(),
            check=False,
        )
        assert proc_arg.returncode != 0
        assert not marker.exists()

    pm = PluginManager(tmp_path / "hub_sym_uninst")
    pm._ensure_dirs()
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    (victim_dir / "keep.txt").write_text("important", encoding="utf-8")
    (pm.plugins_dir / "sym-victim").symlink_to(victim_dir)
    with pytest.raises(ValueError, match="symlink"):
        pm.uninstall_plugin("sym-victim")
    assert (victim_dir / "keep.txt").read_text(encoding="utf-8") == "important"
