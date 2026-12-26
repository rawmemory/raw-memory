"""Tests for `raw-memory upgrade` and the non-blocking cache-only CLI `stderr` update notifier."""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest

from context_eval.app_update import _write_cache_atomic
from context_hub import cli as hub_cli
from context_hub import upgrade as hub_upgrade


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_mv3_zip(dest: Path, *, version: str = "9.9.9", wrapped_dist: bool = True) -> tuple[Path, str]:
    buf = io.BytesIO()
    prefix = "dist/" if wrapped_dist else ""
    manifest_bytes = json.dumps({"manifest_version": 3, "version": version}).encode("utf-8")
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}manifest.json", manifest_bytes)
        zf.writestr(f"{prefix}background.js", b"console.log('ok');\n")
    raw = buf.getvalue()
    dest.write_bytes(raw)
    return dest, _sha256_bytes(raw)


def _make_fake_wheel(dest: Path) -> tuple[Path, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("demo_pkg/__init__.py", b"__version__ = '9.9.9'\n")
        zf.writestr(
            "demo_pkg-9.9.9.dist-info/METADATA",
            b"Metadata-Version: 2.1\nName: demo-pkg\nVersion: 9.9.9\n",
        )
        zf.writestr(
            "demo_pkg-9.9.9.dist-info/WHEEL",
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr("demo_pkg-9.9.9.dist-info/RECORD", b"")
    raw = buf.getvalue()
    dest.write_bytes(raw)
    return dest, _sha256_bytes(raw)


def _make_test_hub_db(data_dir: Path, *, wal_mode: bool = False) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "hub.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO notes (body) VALUES ('preserve-me')")
        conn.commit()
    finally:
        conn.close()
    return db_path


def _create_staging_release(
    staging_dir: Path,
    *,
    tag: str = "v9.9.9",
    wheel_url: str = "https://rawmemory.app/install-assets/demo_pkg-9.9.9-py3-none-any.whl",
    ext_url: str = "https://rawmemory.app/install-assets/raw-memory-browser-mv3-v9.9.9.zip",
    include_ext: bool = True,
    include_dmg: bool = False,
    dmg_filename: str = "RawMemory-v9.9.9-darwin-arm64.dmg",
    override_wheel_sha: str | None = None,
    release_notes: str = "- Hardened upgrade engine\n- Faster recall",
) -> dict[str, Any]:
    staging_dir.mkdir(parents=True, exist_ok=True)
    wheel_path, wheel_sha = _make_fake_wheel(staging_dir / "demo_pkg-9.9.9-py3-none-any.whl")
    assets: list[dict[str, Any]] = [
        {
            "kind": "python_wheel",
            "filename": wheel_path.name,
            "sha256": override_wheel_sha if override_wheel_sha is not None else wheel_sha,
            "bytes": wheel_path.stat().st_size,
            "release_download_url": wheel_url,
            "description": "CLI & Hub wheel",
        }
    ]
    if include_ext:
        ext_path, ext_sha = _make_mv3_zip(staging_dir / "raw-memory-browser-mv3-v9.9.9.zip")
        assets.append(
            {
                "kind": "browser_mv3_zip",
                "filename": ext_path.name,
                "sha256": ext_sha,
                "bytes": ext_path.stat().st_size,
                "release_download_url": ext_url,
                "description": "Browser MV3 extension",
            }
        )
    if include_dmg:
        dmg_path = staging_dir / dmg_filename
        dmg_bytes = b"synthetic-dmg-payload"
        dmg_path.write_bytes(dmg_bytes)
        assets.append(
            {
                "kind": "macos_desktop_dmg",
                "filename": dmg_path.name,
                "sha256": _sha256_bytes(dmg_bytes),
                "bytes": len(dmg_bytes),
                "release_download_url": f"https://rawmemory.app/install-assets/{dmg_path.name}",
                "description": "macOS Desktop App",
            }
        )
    doc = {
        "release_tag": tag,
        "release_notes": release_notes,
        "beta_portal_url": "https://rawmemory.app/beta",
        "assets": assets,
    }
    (staging_dir / "RELEASE_MANIFEST.json").write_text(json.dumps(doc), encoding="utf-8")
    return doc


@contextlib.contextmanager
def _serve_local_http(routes: Any):
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            spec = routes.get(self.path)
            if spec is None:
                self.send_response(404)
                self.end_headers()
                return
            status, headers, body = spec
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


class _FakeTTYStream(io.StringIO):
    def __init__(self, *, is_tty: bool) -> None:
        super().__init__()
        self._is_tty = is_tty

    def isatty(self) -> bool:
        return self._is_tty


def test_url_allowlists_block_github_traversal_bad_ports_control_chars_and_direct_cdn() -> None:
    assert hub_upgrade.is_allowed_manifest_url("https://rawmemory.app/install-assets/RELEASE_MANIFEST.json")
    assert hub_upgrade.is_allowed_manifest_url("https://rawmemory.app:443/install-assets/RELEASE_MANIFEST.json")
    assert hub_upgrade.is_allowed_manifest_url("https://github.com/rawmemory/raw-memory/releases/latest")
    assert hub_upgrade.is_allowed_manifest_url("https://raw.githubusercontent.com/rawmemory/raw-memory/main/m.json")
    assert hub_upgrade.is_allowed_manifest_url("http://127.0.0.1:8765/manifest.json", allow_loopback=True)
    assert hub_upgrade.is_allowed_manifest_url("http://localhost.:8765/manifest.json", allow_loopback=True)
    assert hub_upgrade._is_loopback_url("http://localhost.:8765/manifest.json")

    # Path traversal & encoded traversal on GitHub MUST be rejected
    for bad_url in (
        "https://github.com/rawmemory/../attacker/repo/releases/download/v1/RELEASE_MANIFEST.json",
        "https://github.com/rawmemory/%2e%2e/attacker/repo/releases/download/v1/RELEASE_MANIFEST.json",
        "https://raw.githubusercontent.com/rawmemory/%252e%252e/attacker/repo/main/m.json",
        "https://github.com/rawmemory/repo/%25252e%25252e/evil/m.json",
        "https://github.com/rawmemory/repo/%2f..%2f..%2fattacker/m.json",
        "https://github.com/rawmemory/repo\\..\\attacker/m.json",
        "https://github.com/rawmemory/",
        "https://github.com/other-org/repo/releases/latest",
        # Direct GitHub CDN is NOT allowed as an initial manifest URL
        "https://objects.githubusercontent.com/attacker/RELEASE_MANIFEST.json",
        "https://release-assets.githubusercontent.com/attacker/RELEASE_MANIFEST.json",
        # Invalid/non-443 ports, control chars, whitespace, userinfo, fragment, HTTP remote
        "https://rawmemory.app:8443/install-assets/RELEASE_MANIFEST.json",
        "https://rawmemory.app:99999/install-assets/RELEASE_MANIFEST.json",
        "https://rawmemory.app/a b/RELEASE_MANIFEST.json",
        "https://rawmemory.app/a\r\n/RELEASE_MANIFEST.json",
        "http://rawmemory.app/install-assets/RELEASE_MANIFEST.json",
        "https://evil.example/manifest.json",
        "https://user:pass@rawmemory.app/manifest.json",
        "https://@rawmemory.app/manifest.json",
        "https://rawmemory.app/manifest.json#frag",
    ):
        assert not hub_upgrade.is_allowed_manifest_url(bad_url), f"Should reject manifest URL: {bad_url!r}"

    assert not hub_upgrade.is_allowed_manifest_url("http://127.0.0.1:8765/manifest.json", allow_loopback=False)
    assert not hub_upgrade.is_allowed_manifest_url("http://localhost.:8765/manifest.json", allow_loopback=False)

    assert hub_upgrade.is_allowed_asset_url("https://rawmemory.app/install-assets/a.whl")
    assert hub_upgrade.is_allowed_asset_url("https://github.com/rawmemory/raw-memory/releases/download/v1/a.whl")
    assert hub_upgrade.is_allowed_asset_url("https://objects.githubusercontent.com/github-production-release-asset/1")
    assert hub_upgrade.is_allowed_asset_url("https://release-assets.githubusercontent.com/1")
    assert not hub_upgrade.is_allowed_asset_url("https://github.com/rawmemory/../attacker/a.whl")
    assert not hub_upgrade.is_allowed_asset_url("https://objects.githubusercontent.com:8443/asset")
    assert not hub_upgrade.is_allowed_asset_url("http://127.0.0.1:8000/a.whl", allow_loopback=False)
    assert hub_upgrade.is_allowed_asset_url("http://127.0.0.1:8000/a.whl", allow_loopback=True)
    assert not hub_upgrade.is_allowed_asset_url("https://evil.example/a.whl", allow_loopback=True)


def test_github_release_manifest_redirect_to_cdn_allowed_only_via_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    # Direct objects.githubusercontent.com manifest is refused up front
    with pytest.raises(hub_upgrade.UpgradeError) as exc_direct:
        hub_upgrade.fetch_release_manifest(
            manifest_url="https://objects.githubusercontent.com/some/RELEASE_MANIFEST.json"
        )
    assert exc_direct.value.code == "UNTRUSTED_MANIFEST_URL"

    # Simulated GitHub Release 302 -> objects.githubusercontent.com passes redirect handler,
    # whereas redirect -> evil.example is blocked with UNTRUSTED_REDIRECT.
    captured_validators: list[Any] = []
    real_build_opener = urllib.request.build_opener

    def _capture_opener(*handlers: Any) -> Any:
        for h in handlers:
            if isinstance(h, hub_upgrade._ValidatedRedirectHandler):
                captured_validators.append(h)
        raise urllib.error.URLError("stop before live network")

    monkeypatch.setattr(urllib.request, "build_opener", _capture_opener)
    with pytest.raises(hub_upgrade.UpgradeError) as exc_net:
        hub_upgrade.fetch_release_manifest(
            manifest_url="https://github.com/rawmemory/raw-memory/releases/latest/download/RELEASE_MANIFEST.json"
        )
    assert exc_net.value.code == "NETWORK_ERROR"
    assert len(captured_validators) == 1
    handler = captured_validators[0]
    gh_req = urllib.request.Request(
        "https://github.com/rawmemory/raw-memory/releases/latest/download/RELEASE_MANIFEST.json"
    )
    redirected = handler.redirect_request(
        gh_req,
        None,
        302,
        "Found",
        {},
        "https://objects.githubusercontent.com/github-production-release-asset-123/RELEASE_MANIFEST.json",
    )
    assert redirected is not None
    assert redirected.full_url.startswith("https://objects.githubusercontent.com/")

    with pytest.raises(hub_upgrade.UpgradeError) as exc_evil:
        handler.redirect_request(gh_req, None, 302, "Found", {}, "https://evil.example/RELEASE_MANIFEST.json")
    assert exc_evil.value.code == "UNTRUSTED_REDIRECT"
    monkeypatch.setattr(urllib.request, "build_opener", real_build_opener)


def test_http_untrusted_redirect_and_http_404_fail_closed() -> None:
    routes = {
        "/redirect-evil": (302, {"Location": "https://evil.example/manifest.json"}, b""),
        "/missing": (404, {}, b"not found"),
    }
    with _serve_local_http(routes) as base_url:
        with pytest.raises(hub_upgrade.UpgradeError) as exc_redir:
            hub_upgrade.fetch_release_manifest(manifest_url=f"{base_url}/redirect-evil")
        assert exc_redir.value.code == "UNTRUSTED_REDIRECT"

        with pytest.raises(hub_upgrade.UpgradeError) as exc_404:
            hub_upgrade.fetch_release_manifest(manifest_url=f"{base_url}/missing")
        assert exc_404.value.code == "MANIFEST_HTTP_ERROR"


def test_manifest_validation_rejects_bad_checksum_filename_suffix_duplicates_and_missing_wheel(tmp_path: Path) -> None:
    # Missing / malformed SHA-256
    bad_sha_dir = tmp_path / "bad_sha"
    _create_staging_release(bad_sha_dir, override_wheel_sha="not-a-valid-sha256")
    with pytest.raises(hub_upgrade.UpgradeError) as exc:
        hub_upgrade.fetch_release_manifest(local_dir=bad_sha_dir)
    assert exc.value.code == "MISSING_CHECKSUM"

    # Unsafe traversal filename
    bad_name_dir = tmp_path / "bad_name"
    bad_name_dir.mkdir()
    (bad_name_dir / "RELEASE_MANIFEST.json").write_text(
        json.dumps(
            {
                "release_tag": "v9.9.9",
                "assets": [
                    {
                        "kind": "python_wheel",
                        "filename": "../evil.whl",
                        "sha256": "a" * 64,
                        "release_download_url": "https://rawmemory.app/install-assets/evil.whl",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(hub_upgrade.UpgradeError) as exc2:
        hub_upgrade.fetch_release_manifest(local_dir=bad_name_dir)
    assert exc2.value.code == "INVALID_FILENAME"

    # Wrong extension for kind
    bad_ext_dir = tmp_path / "bad_ext"
    bad_ext_dir.mkdir()
    (bad_ext_dir / "RELEASE_MANIFEST.json").write_text(
        json.dumps(
            {
                "release_tag": "v9.9.9",
                "assets": [
                    {
                        "kind": "python_wheel",
                        "filename": "not_a_wheel.sh",
                        "sha256": "a" * 64,
                        "release_download_url": "https://rawmemory.app/install-assets/not_a_wheel.sh",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(hub_upgrade.UpgradeError) as exc_ext:
        hub_upgrade.fetch_release_manifest(local_dir=bad_ext_dir)
    assert exc_ext.value.code == "INVALID_FILENAME"

    # Duplicate asset filename across kinds
    dup_dir = tmp_path / "dup_name"
    dup_dir.mkdir()
    (dup_dir / "RELEASE_MANIFEST.json").write_text(
        json.dumps(
            {
                "release_tag": "v9.9.9",
                "assets": [
                    {
                        "kind": "python_wheel",
                        "filename": "same.whl",
                        "sha256": "a" * 64,
                        "release_download_url": "https://rawmemory.app/install-assets/same.whl",
                    },
                    {
                        "kind": "other_asset",
                        "filename": "same.whl",
                        "sha256": "b" * 64,
                        "release_download_url": "https://rawmemory.app/install-assets/same.whl",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(hub_upgrade.UpgradeError) as exc_dup:
        hub_upgrade.fetch_release_manifest(local_dir=dup_dir)
    assert exc_dup.value.code == "DUPLICATE_FILENAME"

    # Missing python_wheel asset
    no_wheel_dir = tmp_path / "no_wheel"
    no_wheel_dir.mkdir()
    (no_wheel_dir / "RELEASE_MANIFEST.json").write_text(
        json.dumps({"release_tag": "v9.9.9", "assets": []}),
        encoding="utf-8",
    )
    with pytest.raises(hub_upgrade.UpgradeError) as exc3:
        hub_upgrade.fetch_release_manifest(local_dir=no_wheel_dir)
    assert exc3.value.code == "MISSING_WHEEL_ASSET"

    # Symlinked local RELEASE_MANIFEST.json rejected
    sym_manifest_dir = tmp_path / "sym_manifest"
    sym_manifest_dir.mkdir()
    real_m = tmp_path / "real_manifest.json"
    real_m.write_text('{"release_tag":"v9.9.9","assets":[]}', encoding="utf-8")
    os.symlink(real_m, sym_manifest_dir / "RELEASE_MANIFEST.json")
    with pytest.raises(hub_upgrade.UpgradeError) as exc_sym_m:
        hub_upgrade.fetch_release_manifest(local_dir=sym_manifest_dir)
    assert exc_sym_m.value.code == "UNSAFE_SYMLINK"


def test_terminal_escape_injection_blocked_in_manifest_notes_versions_and_notifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Malicious +... version tag with OSC 52 clipboard escape MUST be rejected
    evil_tag = "v9.9.9+\x1b]52;c;cHdu\x07\rfake"
    bad_tag_dir = tmp_path / "evil_tag"
    _create_staging_release(bad_tag_dir, tag=evil_tag)
    with pytest.raises(hub_upgrade.UpgradeError) as exc:
        hub_upgrade.fetch_release_manifest(local_dir=bad_tag_dir)
    assert exc.value.code == "INVALID_MANIFEST"
    assert "\x1b" not in exc.value.message

    # ANSI / OSC / BiDi escapes in release_notes MUST be stripped cleanly
    notes_dir = tmp_path / "evil_notes"
    _create_staging_release(
        notes_dir,
        tag="v9.9.9",
        release_notes="Safe \x1b]52;c;cHdu\x07\x1b[2K\u202eRelease\r\nSecond line",
    )
    parsed = hub_upgrade.fetch_release_manifest(local_dir=notes_dir)
    assert "\x1b" not in parsed["release_notes"]
    assert "\u202e" not in parsed["release_notes"]
    assert "\r" not in parsed["release_notes"]
    assert "Safe" in parsed["release_notes"]

    # Poisoned update_check_cache.json with ANSI escape in latest_version MUST stay silent
    data_dir = tmp_path / "hub"
    for var in ("RAWMEMORY_UPDATE_CHECK_DISABLED", "RAWMEMORY_NO_UPDATE_NOTIFIER", "CI"):
        monkeypatch.delenv(var, raising=False)
    _write_cache_atomic(data_dir, {"latest_version": evil_tag, "checked_at_ms": 1_700_000_000_000})
    tty_err = _FakeTTYStream(is_tty=True)
    assert (
        hub_upgrade.maybe_emit_cli_update_notice(
            "recall", data_dir, current_version="0.5.0b8", stderr=tty_err
        )
        is False
    )
    assert tty_err.getvalue() == ""


def test_tampered_artifact_symlink_and_fifo_fail_before_any_backup_or_live_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "hub"
    _make_test_hub_db(data_dir)
    staging_dir = tmp_path / "release"
    _create_staging_release(staging_dir, override_wheel_sha="0" * 64)

    existing_dist = data_dir / "extensions" / "browser" / "dist"
    existing_dist.mkdir(parents=True)
    (existing_dist / "marker.txt").write_text("original", encoding="utf-8")

    called_install = False

    def _never_called(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal called_install
        called_install = True
        return {}

    monkeypatch.setattr(hub_upgrade, "_install_python_wheel", _never_called)

    with pytest.raises(hub_upgrade.UpgradeError) as exc:
        hub_upgrade.run_cli_upgrade(
            data_dir,
            current_version="0.5.0b8",
            skip_app=True,
            local_dir=staging_dir,
        )
    assert exc.value.code == "SHA256_MISMATCH"
    assert not called_install
    # Must NOT have created backups/ or mutated dist/ before SHA-256 verification passed!
    assert not (data_dir / "backups").exists()
    assert (existing_dist / "marker.txt").read_text(encoding="utf-8") == "original"

    # Local symlinked artifact must be rejected
    sym_dir = tmp_path / "sym_release"
    doc = _create_staging_release(sym_dir)
    real_whl = sym_dir / doc["assets"][0]["filename"]
    moved = tmp_path / "elsewhere.whl"
    real_whl.rename(moved)
    os.symlink(moved, real_whl)
    with pytest.raises(hub_upgrade.UpgradeError) as exc_sym:
        hub_upgrade.run_cli_upgrade(
            data_dir,
            current_version="0.5.0b8",
            skip_app=True,
            local_dir=sym_dir,
        )
    assert exc_sym.value.code == "UNSAFE_SYMLINK"

    # Non-regular file (directory and real POSIX FIFO) fails closed immediately without blocking
    dir_as_file = tmp_path / "dir_release"
    doc2 = _create_staging_release(dir_as_file)
    whl_target = dir_as_file / doc2["assets"][0]["filename"]
    whl_target.unlink()
    whl_target.mkdir()
    with pytest.raises(hub_upgrade.UpgradeError) as exc_nonreg:
        hub_upgrade.run_cli_upgrade(
            data_dir,
            current_version="0.5.0b8",
            skip_app=True,
            local_dir=dir_as_file,
        )
    assert exc_nonreg.value.code == "UNSAFE_LOCAL_FILE"

    if hasattr(os, "mkfifo"):
        fifo_dir = tmp_path / "fifo_release"
        doc3 = _create_staging_release(fifo_dir)
        fifo_target = fifo_dir / doc3["assets"][0]["filename"]
        fifo_target.unlink()
        os.mkfifo(fifo_target)
        with pytest.raises(hub_upgrade.UpgradeError) as exc_fifo:
            hub_upgrade.run_cli_upgrade(
                data_dir,
                current_version="0.5.0b8",
                skip_app=True,
                local_dir=fifo_dir,
            )
        assert exc_fifo.value.code == "UNSAFE_LOCAL_FILE"


def test_sqlite_backup_handles_special_uri_chars_and_wal_mode(tmp_path: Path) -> None:
    special_dir = tmp_path / "hub #1?x=1%20test"
    db_path = _make_test_hub_db(special_dir, wal_mode=True)
    # Also keep an active WAL reader/writer connection open during online backup
    live_conn = sqlite3.connect(db_path)
    try:
        live_conn.execute("INSERT INTO notes (body) VALUES ('wal-row')")
        live_conn.commit()
        backup_path = hub_upgrade._backup_sqlite_if_exists(special_dir, "v9.9.9")
    finally:
        live_conn.close()

    assert backup_path is not None and backup_path.is_file()
    assert stat.S_IMODE(backup_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    verify_conn = sqlite3.connect(backup_path)
    try:
        rows = [r[0] for r in verify_conn.execute("SELECT body FROM notes ORDER BY id").fetchall()]
    finally:
        verify_conn.close()
    assert rows == ["preserve-me", "wal-row"]


def test_mv3_zip_hardening_zip_slip_symlinks_corrupt_missing_manifest_zip_bomb_and_broken_symlink_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "hub"
    existing_dist = data_dir / "extensions" / "browser" / "dist"
    existing_dist.mkdir(parents=True)
    (existing_dist / "manifest.json").write_text('{"version":"1.0.0"}', encoding="utf-8")

    # 1. Zip-slip traversal
    slip_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../../pwned.txt", b"bad")
    with pytest.raises(hub_upgrade.UpgradeError) as exc_slip:
        hub_upgrade._install_browser_mv3_zip(slip_zip, data_dir=data_dir)
    assert exc_slip.value.code == "UNSAFE_ARCHIVE"

    # 2. Symlink inside archive
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("dist/link")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(hub_upgrade.UpgradeError) as exc_sym:
        hub_upgrade._install_browser_mv3_zip(sym_zip, data_dir=data_dir)
    assert exc_sym.value.code == "UNSAFE_ARCHIVE"

    # 3. Corrupt / non-zip file
    corrupt_zip = tmp_path / "corrupt.zip"
    corrupt_zip.write_bytes(b"not a zip archive")
    with pytest.raises(hub_upgrade.UpgradeError) as exc_bad:
        hub_upgrade._install_browser_mv3_zip(corrupt_zip, data_dir=data_dir)
    assert exc_bad.value.code == "UNSAFE_ARCHIVE"

    # 4. Missing manifest.json
    no_manifest_zip = tmp_path / "no_manifest.zip"
    with zipfile.ZipFile(no_manifest_zip, "w") as zf:
        zf.writestr("dist/background.js", b"console.log(1);")
    with pytest.raises(hub_upgrade.UpgradeError) as exc_nom:
        hub_upgrade._install_browser_mv3_zip(no_manifest_zip, data_dir=data_dir)
    assert exc_nom.value.code == "INVALID_ARCHIVE"

    # 5. Zip-bomb uncompressed byte cap
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", b'{"manifest_version":3}')
        zf.writestr("big.bin", b"A" * 4096)
    monkeypatch.setattr(hub_upgrade, "MAX_EXTRACT_BYTES", 512)
    with pytest.raises(hub_upgrade.UpgradeError) as exc_bomb:
        hub_upgrade._install_browser_mv3_zip(bomb_zip, data_dir=data_dir)
    assert exc_bomb.value.code == "UNSAFE_ARCHIVE"
    monkeypatch.undo()

    assert json.loads((existing_dist / "manifest.json").read_text())["version"] == "1.0.0"

    # 6. Broken-symlink rollback on swap failure
    hub_upgrade._remove_path(existing_dist)
    os.symlink(tmp_path / "does-not-exist-target", existing_dist)
    assert existing_dist.is_symlink() and not existing_dist.exists()

    good_zip, _ = _make_mv3_zip(tmp_path / "good.zip", version="9.9.9", wrapped_dist=False)
    real_replace = os.replace
    calls = {"n": 0}

    def _fail_second_replace(src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated mv3 swap failure")
        real_replace(src, dst)

    monkeypatch.setattr(hub_upgrade.os, "replace", _fail_second_replace)
    with pytest.raises(OSError, match="simulated mv3 swap failure"):
        hub_upgrade._install_browser_mv3_zip(good_zip, data_dir=data_dir)
    assert existing_dist.is_symlink()
    monkeypatch.setattr(hub_upgrade.os, "replace", real_replace)

    # 7. Clean atomic replacement (flat layout without top-level dist/)
    res = hub_upgrade._install_browser_mv3_zip(good_zip, data_dir=data_dir)
    assert Path(res["path"]) == existing_dist
    assert json.loads((existing_dist / "manifest.json").read_text())["version"] == "9.9.9"
    assert not list((data_dir / "extensions" / "browser").glob(".dist.*"))


def test_macos_dmg_install_codesign_ditto_cleanup_rollback_and_intel_arch_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(hub_upgrade.platform, "machine", lambda: "arm64")

    apps_dir = tmp_path / "Apps"
    apps_dir.mkdir()
    old_app = apps_dir / "Raw Memory.app"
    (old_app / "Contents").mkdir(parents=True)
    (old_app / "Contents" / "Info.plist").write_text("OLD_VERSION", encoding="utf-8")

    dmg = tmp_path / "RawMemory-v9.9.9-darwin-arm64.dmg"
    dmg.write_bytes(b"fake-dmg")

    invoked_cmds: list[list[str]] = []
    codesign_rc = {"rc": 0}
    ditto_rc = {"rc": 0}
    symlink_src_app = {"enabled": False}

    new_plist_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict>'
        "<key>CFBundleIdentifier</key><string>app.rawmemory.desktop</string>"
        "<key>CFBundleShortVersionString</key><string>NEW_VERSION</string>"
        "</dict></plist>\n"
    )
    entitlements_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<plist version="1.0"><dict>'
        b"<key>com.apple.security.personal-information.calendars</key><true/>"
        b"<key>com.apple.security.automation.apple-events</key><true/>"
        b"</dict></plist>"
    )

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        invoked_cmds.append(list(cmd))
        if cmd[:2] == ["hdiutil", "attach"]:
            assert "-noautoopen" in cmd
            mnt = Path(cmd[cmd.index("-mountpoint") + 1])
            if symlink_src_app["enabled"]:
                os.symlink("/Applications/Fake.app", mnt / "Raw Memory.app")
            else:
                (mnt / "Raw Memory.app" / "Contents").mkdir(parents=True, exist_ok=True)
                (mnt / "Raw Memory.app" / "Contents" / "Info.plist").write_text(new_plist_xml, encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] == "ditto":
            src, dst = Path(cmd[1]), Path(cmd[2])
            (dst / "Contents").mkdir(parents=True, exist_ok=True)
            if ditto_rc["rc"] != 0:
                return subprocess.CompletedProcess(cmd, ditto_rc["rc"], "", "ditto failed")
            (dst / "Contents" / "Info.plist").write_text(
                (src / "Contents" / "Info.plist").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["codesign", "-d"]:
            return subprocess.CompletedProcess(cmd, codesign_rc["rc"], entitlements_xml, b"")
        if cmd[0] == "codesign":
            return subprocess.CompletedProcess(cmd, codesign_rc["rc"], "", "bad signature" if codesign_rc["rc"] else "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(hub_upgrade.subprocess, "run", _fake_run)

    # 1. Symlinked Raw Memory.app inside DMG is rejected before staging
    symlink_src_app["enabled"] = True
    with pytest.raises(hub_upgrade.UpgradeError) as exc_sym_dmg:
        hub_upgrade._install_macos_dmg(dmg, apps_dir=apps_dir, relaunch=False)
    assert exc_sym_dmg.value.code == "INVALID_DMG"
    symlink_src_app["enabled"] = False

    # 2. Failed ditto cleans up staging dir without leaving leftovers
    ditto_rc["rc"] = 1
    with pytest.raises(hub_upgrade.UpgradeError) as exc_ditto:
        hub_upgrade._install_macos_dmg(dmg, apps_dir=apps_dir, relaunch=False)
    assert exc_ditto.value.code == "APP_COPY_FAILED"
    assert not list(apps_dir.glob(".Raw Memory.app.*"))
    ditto_rc["rc"] = 0

    # 3. Failed codesign aborts BEFORE touching existing Raw Memory.app
    codesign_rc["rc"] = 1
    with pytest.raises(hub_upgrade.UpgradeError) as exc_sig:
        hub_upgrade._install_macos_dmg(dmg, apps_dir=apps_dir, relaunch=False)
    assert exc_sig.value.code == "INVALID_APP_SIGNATURE"
    assert (old_app / "Contents" / "Info.plist").read_text(encoding="utf-8") == "OLD_VERSION"
    assert not list(apps_dir.glob(".Raw Memory.app.*"))
    codesign_rc["rc"] = 0

    # 4. Successful install verifies codesign, never invokes osascript/pkill for custom apps_dir
    invoked_cmds.clear()
    res = hub_upgrade._install_macos_dmg(dmg, apps_dir=apps_dir, relaunch=False)
    assert res["skipped"] is False
    assert res["launched"] is False
    assert (old_app / "Contents" / "Info.plist").read_text(encoding="utf-8") == new_plist_xml
    assert any(c[:4] == ["codesign", "--verify", "--deep", "--strict"] for c in invoked_cmds)
    assert not any(c[0] in ("osascript", "pkill", "pgrep", "open") for c in invoked_cmds)
    assert not list(apps_dir.glob(".Raw Memory.app.*"))

    # 5. Rollback on os.replace failure restores previous Raw Memory.app
    real_replace = os.replace
    calls = {"n": 0}

    def _fail_second_replace(src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated swap failure")
        real_replace(src, dst)

    monkeypatch.setattr(hub_upgrade.os, "replace", _fail_second_replace)
    with pytest.raises(OSError, match="simulated swap failure"):
        hub_upgrade._install_macos_dmg(dmg, apps_dir=apps_dir, relaunch=False)
    assert (old_app / "Contents" / "Info.plist").read_text(encoding="utf-8") == new_plist_xml
    assert not list(apps_dir.glob(".Raw Memory.app.*"))
    monkeypatch.setattr(hub_upgrade.os, "replace", real_replace)

    # 6. Intel macOS (`x86_64`) excludes arm64 DMG from planned_assets BEFORE downloading
    monkeypatch.setattr(hub_upgrade.platform, "machine", lambda: "x86_64")
    staging_dir = tmp_path / "intel_release"
    _create_staging_release(staging_dir, tag="v9.9.9", include_dmg=True, dmg_filename="RawMemory-v9.9.9-darwin-arm64.dmg")
    plan = hub_upgrade.run_cli_upgrade(
        tmp_path / "intel_hub",
        current_version="0.5.0b8",
        dry_run=True,
        local_dir=staging_dir,
    )
    planned_kinds = [a["kind"] for a in plan["planned_assets"]]
    assert "macos_desktop_dmg" not in planned_kinds


def test_wheel_install_uv_fallback_pip_fallback_relative_data_dir_and_all_cli_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Create isolated runtime inside a relative data_dir
    monkeypatch.chdir(tmp_path)
    rel_data_dir = Path("rel-hub")
    bin_dir = tmp_path / "bin"
    runtime_bin = rel_data_dir / "runtime" / "bin"
    runtime_bin.mkdir(parents=True)
    for name in ("python", "raw-memory", "raw-memory-eval", "raw-collectors", "raw-vault"):
        p = runtime_bin / name
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(0o755)

    wheel_path, _ = _make_fake_wheel(tmp_path / "demo_pkg-9.9.9-py3-none-any.whl")

    # 1. Non-PATH `uv` lookup falls back to ~/.local/bin/uv
    fake_home = tmp_path / "fake_home"
    home_uv = fake_home / ".local" / "bin" / "uv"
    home_uv.parent.mkdir(parents=True)
    home_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    home_uv.chmod(0o755)
    monkeypatch.setattr(hub_upgrade.shutil, "which", lambda _name: None)
    monkeypatch.setattr(hub_upgrade.Path, "home", classmethod(lambda cls: fake_home))

    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "Installed", "")

    monkeypatch.setattr(hub_upgrade.subprocess, "run", _fake_run)

    res = hub_upgrade._install_python_wheel(wheel_path, data_dir=rel_data_dir, bin_dir=bin_dir, offline=False)
    assert res["isolated_runtime"] is True
    assert res["installer"] == "uv"
    assert captured[0][0] == str(home_uv)
    assert "--reinstall-package" in captured[0]
    assert "demo-pkg" in captured[0]
    assert "--reinstall" not in captured[0]

    # All 4 CLI symlinks must be absolute and valid even though rel_data_dir was relative!
    for cli_name in ("raw-memory", "raw-memory-eval", "raw-collectors", "raw-vault"):
        link = bin_dir / cli_name
        assert link.is_symlink()
        raw_target = os.readlink(link)
        assert os.path.isabs(raw_target), f"Symlink target must be absolute, got {raw_target!r}"
        assert link.resolve() == (tmp_path / rel_data_dir / "runtime" / "bin" / cli_name).resolve()

    # 2. Pip fallback when `uv` is completely unavailable
    monkeypatch.setattr(hub_upgrade, "_find_uv", lambda: None)
    captured.clear()
    res_pip = hub_upgrade._install_python_wheel(
        wheel_path, data_dir=rel_data_dir, bin_dir=bin_dir, offline=False, reinstall=True
    )
    assert res_pip["installer"] == "pip"
    assert captured[0][1:5] == ["-m", "pip", "install", "--upgrade"]
    assert "--force-reinstall" in captured[0]

    # 3. Refuses bare system Python when no isolated runtime exists
    empty_hub = tmp_path / "empty_hub"
    monkeypatch.setattr(sys, "prefix", "/usr")
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    with pytest.raises(hub_upgrade.UpgradeError) as exc:
        hub_upgrade._resolve_target_python(empty_hub)
    assert exc.value.code == "NO_ISOLATED_RUNTIME"


def test_verified_private_uv_is_consistent_with_installer_pins() -> None:
    script = (Path(__file__).resolve().parents[1] / "scripts/install-beta.sh").read_text()
    assert f'UV_BOOTSTRAP_VERSION="{hub_upgrade._PRIVATE_UV_VERSION}"' in script
    for machine, digest in hub_upgrade._PRIVATE_UV_SHA256.items():
        case = script.split(f"    {machine})", 1)[1].split(";;", 1)[0]
        assert f'UV_EXEC_SHA="{digest}"' in case


@pytest.mark.parametrize("case", ["verified", "tampered", "link", "folder-link", "non-executable"])
def test_cli_upgrade_validates_installer_managed_uv_before_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    root = tmp_path / "hub"
    runtime = root / "runtime"
    (runtime / "bin").mkdir(parents=True)
    python = runtime / "bin/python"
    python.touch(mode=0o700)
    private = runtime / f".rawmemory-uv-{hub_upgrade._PRIVATE_UV_VERSION}"
    private.mkdir()
    binary = private / "uv"
    binary.write_bytes(b"synthetic executable")
    binary.chmod(0o700)
    expected = hashlib.sha256(binary.read_bytes()).hexdigest()
    monkeypatch.setattr(hub_upgrade, "_find_uv", lambda: None)
    monkeypatch.setattr(hub_upgrade.platform, "machine", lambda: "arm64")
    monkeypatch.setitem(hub_upgrade._PRIVATE_UV_SHA256, "arm64", expected)
    if case == "tampered":
        binary.write_bytes(b"different")
    elif case == "link":
        binary.symlink_to(binary.rename(tmp_path / "elsewhere"))
    elif case == "folder-link":
        private.symlink_to(private.rename(tmp_path / "elsewhere"))
    elif case == "non-executable":
        binary.chmod(0o600)

    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(hub_upgrade.subprocess, "run", fake_run)
    wheel, _ = _make_fake_wheel(tmp_path / "sample-1.0.0-py3-none-any.whl")
    if case == "verified":
        result = hub_upgrade._install_python_wheel(wheel, data_dir=root, offline=True)
        assert result["installer"] == "uv"
        assert calls[0][0] == str(binary)
        assert "--offline" in calls[0] and "--only-binary" in calls[0]
    else:
        with pytest.raises(hub_upgrade.UpgradeError):
            hub_upgrade._install_python_wheel(wheel, data_dir=root, offline=True)
        assert not calls


def test_end_to_end_loopback_http_upgrade_backs_up_sqlite_and_merges_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "hub"
    _make_test_hub_db(data_dir)
    _write_cache_atomic(
        data_dir,
        {"dismissed_version": "v0.5.0-beta.7", "install_command": "curl -fsSL https://rawmemory.app/install | bash"},
    )

    wheel_path, wheel_sha = _make_fake_wheel(tmp_path / "context_instrumentality-9.9.9-py3-none-any.whl")
    ext_path, ext_sha = _make_mv3_zip(tmp_path / "raw-memory-browser-mv3-v9.9.9.zip", version="9.9.9")

    wheel_bytes = wheel_path.read_bytes()
    ext_bytes = ext_path.read_bytes()
    manifest_holder: dict[str, bytes] = {}

    class _DynamicRoutes(dict):
        def get(self, key: str, default: Any = None) -> Any:
            if key == "/RELEASE_MANIFEST.json":
                return (200, {"Content-Type": "application/json"}, manifest_holder["body"])
            if key == f"/{wheel_path.name}":
                return (200, {"Content-Type": "application/octet-stream"}, wheel_bytes)
            if key == f"/{ext_path.name}":
                return (200, {"Content-Type": "application/octet-stream"}, ext_bytes)
            return default

    installed_wheels: list[Path] = []

    def _fake_wheel_install(whl: Path, **kwargs: Any) -> dict[str, Any]:
        installed_wheels.append(whl)
        assert whl.is_file()
        assert _sha256_bytes(whl.read_bytes()) == wheel_sha
        return {"python": "/fake/runtime/bin/python", "isolated_runtime": True, "installer": "uv", "symlink": None}

    monkeypatch.setattr(hub_upgrade, "_install_python_wheel", _fake_wheel_install)

    with _serve_local_http(_DynamicRoutes()) as base_url:
        manifest_holder["body"] = json.dumps(
            {
                "release_tag": "v9.9.9",
                "release_notes": "- Self upgrade command",
                "beta_portal_url": "https://rawmemory.app/beta",
                "assets": [
                    {
                        "kind": "python_wheel",
                        "filename": wheel_path.name,
                        "sha256": wheel_sha,
                        "bytes": len(wheel_bytes),
                        "release_download_url": f"{base_url}/{wheel_path.name}",
                    },
                    {
                        "kind": "browser_mv3_zip",
                        "filename": ext_path.name,
                        "sha256": ext_sha,
                        "bytes": len(ext_bytes),
                        "release_download_url": f"{base_url}/{ext_path.name}",
                    },
                ],
            }
        ).encode("utf-8")

        res = hub_upgrade.run_cli_upgrade(
            data_dir,
            current_version="0.5.0b8",
            skip_app=True,
            manifest_url=f"{base_url}/RELEASE_MANIFEST.json",
        )

    assert res["ok"] is True
    assert res["action"] == "upgraded"
    assert res["upgraded"] is True
    assert len(installed_wheels) == 1

    backup_path = Path(res["backup_path"])
    assert backup_path.is_file()
    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    conn = sqlite3.connect(backup_path)
    try:
        rows = conn.execute("SELECT body FROM notes").fetchall()
    finally:
        conn.close()
    assert rows == [("preserve-me",)]

    ext_manifest = data_dir / "extensions" / "browser" / "dist" / "manifest.json"
    assert json.loads(ext_manifest.read_text(encoding="utf-8"))["version"] == "9.9.9"

    cache = json.loads((data_dir / "update_check_cache.json").read_text(encoding="utf-8"))
    assert cache["latest_version"] == "v9.9.9"
    assert cache["dismissed_version"] == "v0.5.0-beta.7"


def test_cli_upgrade_arg_ordering_check_dry_run_confirmation_gate_and_interactive_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "hub"
    staging_dir = tmp_path / "release"
    _create_staging_release(staging_dir, tag="v9.9.9")

    monkeypatch.setattr(hub_upgrade, "package_version", lambda: "0.5.0b8")

    # 1. --data-dir BEFORE `upgrade` and AFTER `upgrade` both work cleanly & stay read-only
    for argv in (
        ["--data-dir", str(data_dir), "upgrade", "--local-dir", str(staging_dir), "--check", "--json"],
        ["upgrade", "--data-dir", str(data_dir), "--local-dir", str(staging_dir), "--check", "--json"],
    ):
        rc = hub_cli.main(argv)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["action"] == "check"
        assert out["update_available"] is True
        assert not data_dir.exists()

    # 2. --dry-run --force on already-current version prints dry-run plan (plain text)
    monkeypatch.setattr(hub_upgrade, "package_version", lambda: "9.9.9")
    rc = hub_cli.main(["upgrade", "--data-dir", str(data_dir), "--local-dir", str(staging_dir), "--dry-run", "--force"])
    assert rc == 0
    txt = capsys.readouterr().out
    assert "Dry-run upgrade plan: 9.9.9 -> v9.9.9" in txt
    assert not data_dir.exists()

    # 3. Non-TTY or `sys.stdin is None` without --yes fails closed with exit code 2
    monkeypatch.setattr(hub_upgrade, "package_version", lambda: "0.5.0b8")
    monkeypatch.setattr(sys, "stdin", None)
    rc = hub_cli.main(["upgrade", "--data-dir", str(data_dir), "--local-dir", str(staging_dir), "--json"])
    assert rc == 2
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False
    assert err_payload["error"] == "CONFIRMATION_REQUIRED"

    # 4. Interactive TTY returning 'n' cancels cleanly without mutating
    monkeypatch.setattr(sys, "stdin", _FakeTTYStream(is_tty=True))
    monkeypatch.setattr("builtins.input", lambda _: "n")
    rc = hub_cli.main(["upgrade", "--data-dir", str(data_dir), "--local-dir", str(staging_dir)])
    assert rc == 0
    assert "Upgrade cancelled." in capsys.readouterr().out
    assert not data_dir.exists()

    # 5. --yes --skip-app executes upgrade cleanly
    monkeypatch.setattr(
        hub_upgrade,
        "_install_python_wheel",
        lambda whl, **kw: {"python": "/fake/py", "isolated_runtime": True, "installer": "uv", "symlink": None},
    )
    rc = hub_cli.main(
        ["upgrade", "--data-dir", str(data_dir), "--local-dir", str(staging_dir), "--yes", "--skip-app", "--json"]
    )
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["ok"] is True
    assert res["upgraded"] is True


def test_stderr_update_notifier_strictly_respects_tty_commands_env_and_cache_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "hub"
    for var in ("RAWMEMORY_UPDATE_CHECK_DISABLED", "RAWMEMORY_NO_UPDATE_NOTIFIER", "CI"):
        monkeypatch.delenv(var, raising=False)

    # Empty cache -> silent and spawns ZERO network / background threads
    tty_err = _FakeTTYStream(is_tty=True)
    threads_before = threading.active_count()
    assert (
        hub_upgrade.maybe_emit_cli_update_notice(
            "status", data_dir, current_version="0.5.0b8", stderr=tty_err
        )
        is False
    )
    assert tty_err.getvalue() == ""
    assert threading.active_count() == threads_before

    # Seed cache with newer version
    _write_cache_atomic(data_dir, {"latest_version": "v9.9.9", "checked_at_ms": 1_700_000_000_000})

    # Interactive human command on TTY -> emits single-line notice to stderr
    tty_err = _FakeTTYStream(is_tty=True)
    assert (
        hub_upgrade.maybe_emit_cli_update_notice(
            "recall", data_dir, current_version="0.5.0b8", stderr=tty_err
        )
        is True
    )
    notice = tty_err.getvalue()
    assert "[raw-memory] Update available: 0.5.0b8 -> v9.9.9" in notice
    assert "raw-memory upgrade" in notice
    assert notice.count("\n") == 1

    # Non-TTY stderr (AI agent / bridge.py / pipe) -> strictly silent
    pipe_err = _FakeTTYStream(is_tty=False)
    assert (
        hub_upgrade.maybe_emit_cli_update_notice(
            "recall", data_dir, current_version="0.5.0b8", stderr=pipe_err
        )
        is False
    )
    assert pipe_err.getvalue() == ""

    # Protocol / machine commands -> strictly silent even on TTY
    for cmd in hub_upgrade.SILENT_UPDATE_NOTICE_COMMANDS:
        s = _FakeTTYStream(is_tty=True)
        assert (
            hub_upgrade.maybe_emit_cli_update_notice(
                cmd, data_dir, current_version="0.5.0b8", stderr=s
            )
            is False
        )
        assert s.getvalue() == ""

    # --json -> strictly silent even on TTY
    s_json = _FakeTTYStream(is_tty=True)
    assert (
        hub_upgrade.maybe_emit_cli_update_notice(
            "recall", data_dir, as_json=True, current_version="0.5.0b8", stderr=s_json
        )
        is False
    )
    assert s_json.getvalue() == ""

    # Opt-out env vars & CI -> strictly silent
    for env_key in ("RAWMEMORY_UPDATE_CHECK_DISABLED", "RAWMEMORY_NO_UPDATE_NOTIFIER", "CI"):
        monkeypatch.setenv(env_key, "1")
        s_env = _FakeTTYStream(is_tty=True)
        assert (
            hub_upgrade.maybe_emit_cli_update_notice(
                "recall", data_dir, current_version="0.5.0b8", stderr=s_env
            )
            is False
        )
        assert s_env.getvalue() == ""
        monkeypatch.delenv(env_key, raising=False)

    # Dismissed version -> strictly silent
    _write_cache_atomic(
        data_dir,
        {"latest_version": "v9.9.9", "dismissed_version": "v9.9.9", "checked_at_ms": 1_700_000_000_000},
    )
    s_dis = _FakeTTYStream(is_tty=True)
    assert (
        hub_upgrade.maybe_emit_cli_update_notice(
            "recall", data_dir, current_version="0.5.0b8", stderr=s_dis
        )
        is False
    )
    assert s_dis.getvalue() == ""


def test_cli_main_emits_stderr_notice_only_on_tty_and_keeps_fast_path_zero_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "hub"
    for var in ("RAWMEMORY_UPDATE_CHECK_DISABLED", "RAWMEMORY_NO_UPDATE_NOTIFIER", "CI"):
        monkeypatch.delenv(var, raising=False)
    _write_cache_atomic(data_dir, {"latest_version": "v9.9.9", "checked_at_ms": 1_700_000_000_000})
    monkeypatch.setattr(hub_upgrade, "package_version", lambda: "0.5.0b8")

    # 1. Non-TTY stderr (default under pytest/pipes): stdout is clean JSON, stderr is empty
    rc = hub_cli.main(["--data-dir", str(data_dir), "status"])
    assert rc == 0
    captured = capsys.readouterr()
    assert isinstance(json.loads(captured.out), dict)
    assert captured.err == ""

    # 2. Simulated TTY stderr: stdout stays pure JSON, stderr gets single-line update notice
    fake_tty = _FakeTTYStream(is_tty=True)
    monkeypatch.setattr(sys, "stderr", fake_tty)
    rc = hub_cli.main(["--data-dir", str(data_dir), "status"])
    assert rc == 0
    captured2 = capsys.readouterr()
    assert isinstance(json.loads(captured2.out), dict)
    assert "[raw-memory] Update available: 0.5.0b8 -> v9.9.9" in fake_tty.getvalue()

    # 3. Closed stderr stream must NEVER crash a successful CLI command
    closed_err = _FakeTTYStream(is_tty=True)
    closed_err.close()
    monkeypatch.setattr(sys, "stderr", closed_err)
    rc = hub_cli.main(["--data-dir", str(data_dir), "status"])
    assert rc == 0
    assert isinstance(json.loads(capsys.readouterr().out), dict)
