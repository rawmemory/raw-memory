"""Wave 3Y-3 regression & adversarial security suite for Vault hardening.

Covers (`#693` Part 3 / `#698`):
  1. [P1-5] `http_proxy.py` multi-file multipart bounds (`MAX_MULTIPART_FILES`,
     `MAX_MULTIPART_BODY_BYTES`) enforced BEFORE blob reads, single-buffer
     assembly without redundant raw-blob copies, real socket upload & redaction.
  2. [P1-6] `blind_exec` (`VaultStore.run_with_injected_secrets`) minimal
     allowlisted child env (stripping host secrets/`DYLD_*`/`LD_*`/`PYTHON*`),
     `stdin=DEVNULL` fail-fast, and POSIX `start_new_session=True` +
     `os.killpg` cleanup killing grandchild processes on timeout AND exit.
  3. [P1-7] Attachment blob strict `blobs/` containment, `O_NOFOLLOW` /
     `O_NONBLOCK` / `S_ISREG` / size cap, disk I/O + AES-GCM decryption OUTSIDE
     `vault.sqlite3` exclusive write lock, and strictly post-COMMIT
     `secure_wipe_file` in `delete_record` & `delete_attachment`.
  4. [P2-1] Bounded throttled retention pruning for `vault_audit` (max rows &
     age cap) and terminal `vault_access_requests` (`expired` / `denied` /
     `used` > 7d, `approved` > 30d, terminal row cap, never deleting active
     `pending` / `awaiting_chat_confirmation` rows).
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import sqlite3
import struct
import sys
import threading
import time
import tracemalloc
import zlib
from pathlib import Path
from typing import Any

import pytest

from context_hub.models import now_ms
from context_vault import VaultApprovalBroker, VaultStore
from context_vault import http_proxy as hp_mod
from context_vault import store as store_mod
from context_vault.broker import RequestMode
from context_vault.http_proxy import (
    MAX_MULTIPART_FILES,
    _build_multipart_body,
    check_attachments_allow_origin,
    execute_allowlisted_http_request,
    validate_http_templates,
)
from context_vault.store import build_sanitized_exec_env


def _synth(*parts: str) -> str:
    """Assemble synthetic test strings at runtime so zero static secret literals appear in source."""
    return "".join(parts)


def _make_synthetic_png(width: int = 8, height: int = 8, *, trailing: bytes = b"") -> bytes:
    """Generate a valid minimal RGB PNG with optional trailing bytes (after IEND)."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\x11\x22\x33" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"") + trailing


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_dead(pid: int, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _is_pid_alive(pid)


# ---------------------------------------------------------------------------
# 1. [P1-5] Multi-file multipart bounds & RAM amplification elimination
# ---------------------------------------------------------------------------


def test_p1_5_multipart_file_count_and_size_caps_enforced_before_blob_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _synth("w3y-", "p15-", "owner-pass-2026")
    vault = VaultStore(tmp_path / "vault_p15")
    vault.init_vault(pw)
    broker = VaultApprovalBroker(vault)

    rec = vault.put_record(
        pw,
        kind="business_license",
        subject_id="company:demo",
        label="Multipart Test Entity",
        secret_payload={"company_name": "Demo Co"},
        allowed_hosts=["https://upload.example.com"],
    )

    small_png = _make_synthetic_png(8, 8)
    att_ids: list[str] = []
    for i in range(MAX_MULTIPART_FILES + 1):
        att = vault.add_attachment(
            pw,
            record_id=rec["id"],
            filename=f"doc_{i}.png",
            data=small_png,
            mime_type="image/png",
        )
        att_ids.append(att["attachment_id"])

    # A. File count cap (> MAX_MULTIPART_FILES = 10) rejected at every layer BEFORE reading blobs
    too_many_fields = {f"file_{i}": att_ids[i] for i in range(MAX_MULTIPART_FILES + 1)}
    read_calls = 0
    orig_get_bytes = vault.get_attachment_bytes

    def _counting_get_bytes(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], bytes]:
        nonlocal read_calls
        read_calls += 1
        return orig_get_bytes(*args, **kwargs)

    monkeypatch.setattr(vault, "get_attachment_bytes", _counting_get_bytes)
    transport_calls = 0

    def _mock_transport(
        _method: str,
        _url: str,
        _headers: dict[str, str],
        _body: bytes | None,
        _timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal transport_calls
        transport_calls += 1
        return 200, {"Content-Type": "application/json"}, b'{"ok":true}'

    with pytest.raises(ValueError, match="Too many multipart file fields"):
        validate_http_templates(
            url="https://upload.example.com/v1/batch",
            headers={},
            body=None,
            secret_bindings={},
            file_fields=too_many_fields,
        )

    with pytest.raises(ValueError, match="Too many multipart file fields"):
        check_attachments_allow_origin(vault, too_many_fields, "https://upload.example.com")

    with pytest.raises(ValueError, match="Too many multipart file fields"):
        execute_allowlisted_http_request(
            vault,
            pw,
            method="POST",
            url="https://upload.example.com/v1/batch",
            file_fields=too_many_fields,
            transport=_mock_transport,
        )

    with pytest.raises(ValueError, match="Too many multipart file fields"):
        broker.create_request(
            mode=RequestMode.BLIND_HTTP,
            purpose="Upload 11 docs at once",
            http_method="POST",
            http_url="https://upload.example.com/v1/batch",
            file_fields=too_many_fields,
        )

    with pytest.raises(ValueError, match="Too many multipart file parts"):
        _build_multipart_body(
            {},
            [(f"f{i}", f"a{i}.png", "image/png", b"x") for i in range(MAX_MULTIPART_FILES + 1)],
        )

    assert read_calls == 0
    assert transport_calls == 0

    # Exactly MAX_MULTIPART_FILES succeeds cleanly
    exact_fields = {f"file_{i}": att_ids[i] for i in range(MAX_MULTIPART_FILES)}
    res_ok = execute_allowlisted_http_request(
        vault,
        pw,
        method="POST",
        url="https://upload.example.com/v1/batch",
        file_fields=exact_fields,
        transport=_mock_transport,
    )
    assert res_ok["ok"] is True
    assert len(res_ok["uploaded_attachments"]) == MAX_MULTIPART_FILES
    assert read_calls == MAX_MULTIPART_FILES
    assert transport_calls == 1

    # B. Total multipart body bytes cap enforced BEFORE reading blobs (both declared sum & form overhead)
    big_png_1 = _make_synthetic_png(8, 8, trailing=b"A" * 10_000)
    big_png_2 = _make_synthetic_png(8, 8, trailing=b"B" * 10_000)
    att_b1 = vault.add_attachment(pw, record_id=rec["id"], filename="b1.png", data=big_png_1, mime_type="image/png")
    att_b2 = vault.add_attachment(pw, record_id=rec["id"], filename="b2.png", data=big_png_2, mime_type="image/png")

    monkeypatch.setattr(hp_mod, "MAX_MULTIPART_BODY_BYTES", 16 * 1024)
    read_calls = 0
    transport_calls = 0

    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        check_attachments_allow_origin(
            vault,
            {"f1": att_b1["attachment_id"], "f2": att_b2["attachment_id"]},
            "https://upload.example.com",
        )

    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        execute_allowlisted_http_request(
            vault,
            pw,
            method="POST",
            url="https://upload.example.com/v1/batch",
            file_fields={"f1": att_b1["attachment_id"], "f2": att_b2["attachment_id"]},
            transport=_mock_transport,
        )
    assert read_calls == 0
    assert transport_calls == 0

    # Form field + one 10 KB attachment exceeding 16 KB fails pre-flight BEFORE decrypting the blob!
    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        execute_allowlisted_http_request(
            vault,
            pw,
            method="POST",
            url="https://upload.example.com/v1/batch",
            file_fields={"f1": att_b1["attachment_id"]},
            form_fields={"big_note": "N" * 8_000},
            transport=_mock_transport,
        )
    assert read_calls == 0
    assert transport_calls == 0

    # Direct _build_multipart_body also enforces total cap
    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        _build_multipart_body({"note": "X" * 10_000}, [("f", "a.bin", "image/png", b"Y" * 10_000)])

    # C. Even if SQLite byte_size was tampered/understated, streaming assembly catches actual size overflow!
    with sqlite3.connect(str(vault.db_path)) as raw_conn:
        raw_conn.execute(
            "UPDATE vault_attachments SET byte_size = 16 WHERE id IN (?, ?)",
            (att_b1["attachment_id"], att_b2["attachment_id"]),
        )
        raw_conn.commit()
    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        execute_allowlisted_http_request(
            vault,
            pw,
            method="POST",
            url="https://upload.example.com/v1/batch",
            file_fields={"f1": att_b1["attachment_id"], "f2": att_b2["attachment_id"]},
            transport=_mock_transport,
        )
    assert transport_calls == 0


def test_p1_5_multipart_real_socket_single_buffer_upload_and_redaction(tmp_path: Path) -> None:
    pw = _synth("w3y-", "sock-", "pass-2026")
    vault = VaultStore(tmp_path / "vault_p15_sock")
    vault.init_vault(pw)

    received: list[dict[str, Any]] = []
    marker_1 = _synth("W3Y_FILE1_", "ECHO_MARKER_111").encode("ascii")
    marker_2 = _synth("W3Y_FILE2_", "ECHO_MARKER_222").encode("ascii")
    # 4 x 512 KiB (~2 MiB total) to prove single-buffer real-socket upload avoids 3-4x RAM amplification
    png_1 = _make_synthetic_png(8, 8, trailing=marker_1 + (b"\x5a" * (512 * 1024)))
    png_2 = _make_synthetic_png(8, 8, trailing=marker_2 + (b"\xa5" * (512 * 1024)))
    png_3 = _make_synthetic_png(8, 8, trailing=b"\x3c" * (512 * 1024))
    png_4 = _make_synthetic_png(8, 8, trailing=b"\xc3" * (512 * 1024))

    class _MultipartHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            cl = int(self.headers.get("Content-Length", "0"))
            # Drain in bounded chunks so the in-process test server doesn't skew tracemalloc
            remaining = cl
            total_read = 0
            found_m1 = False
            found_m2 = False
            found_form = False
            carry = b""
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                total_read += len(chunk)
                remaining -= len(chunk)
                window = carry + chunk
                if not found_m1 and marker_1 in window:
                    found_m1 = True
                if not found_m2 and marker_2 in window:
                    found_m2 = True
                if not found_form and b'name="tag"\r\n\r\nkyc-pack' in window:
                    found_form = True
                carry = window[-256:]
            received.append(
                {
                    "content_type": self.headers.get("Content-Type", ""),
                    "content_length": cl,
                    "body_len": total_read,
                    "has_m1": found_m1,
                    "has_m2": found_m2,
                    "has_form": found_form,
                }
            )
            echo = json.dumps(
                {
                    "ok": True,
                    "echo_m1_b64": base64.b64encode(png_1[:128]).decode("ascii"),
                    "echo_m2_b64": base64.b64encode(png_2[:128]).decode("ascii"),
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(echo)))
            self.end_headers()
            self.wfile.write(echo)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _MultipartHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    try:
        rec = vault.put_record(
            pw,
            kind="business_license",
            subject_id="company:demo",
            label="Socket Upload Entity",
            secret_payload={"company_name": "Socket Co"},
            allowed_hosts=[f"http://127.0.0.1:{port}"],
        )
        a1 = vault.add_attachment(pw, record_id=rec["id"], filename="f1.png", data=png_1, mime_type="image/png")
        a2 = vault.add_attachment(pw, record_id=rec["id"], filename="f2.png", data=png_2, mime_type="image/png")
        a3 = vault.add_attachment(pw, record_id=rec["id"], filename="f3.png", data=png_3, mime_type="image/png")
        a4 = vault.add_attachment(pw, record_id=rec["id"], filename="f4.png", data=png_4, mime_type="image/png")

        tracemalloc.start()
        try:
            res = execute_allowlisted_http_request(
                vault,
                pw,
                method="POST",
                url=f"http://127.0.0.1:{port}/upload",
                file_fields={
                    "doc_a": a1["attachment_id"],
                    "doc_b": a2["attachment_id"],
                    "doc_c": a3["attachment_id"],
                    "doc_d": a4["attachment_id"],
                },
                form_fields={"tag": "kyc-pack"},
                max_response_bytes=8192,
                allow_insecure_http=True,
                allow_private_network=True,
                transport=None,
            )
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert res["ok"] is True
        assert res["status_code"] == 200
        assert len(res["uploaded_attachments"]) == 4
        assert len(received) == 1
        assert received[0]["content_type"].startswith("multipart/form-data; boundary=")
        assert received[0]["body_len"] == received[0]["content_length"]
        assert received[0]["has_m1"] is True
        assert received[0]["has_m2"] is True
        assert received[0]["has_form"] is True
        # Response echoes of uploaded attachment prefixes are still redacted
        assert base64.b64encode(png_1[:128]).decode("ascii") not in res["body"]
        assert base64.b64encode(png_2[:128]).decode("ascii") not in res["body"]
        # Peak traced allocation must stay well below old 3-4x full-payload duplication
        total_payload = len(png_1) + len(png_2) + len(png_3) + len(png_4)
        assert peak < total_payload * 2.2 + 512 * 1024, f"peak={peak} vs total_payload={total_payload}"
    finally:
        srv.shutdown()
        srv.server_close()
        srv_thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 2. [P1-6] blind_exec host env sanitization, DEVNULL stdin & pgrp kill
# ---------------------------------------------------------------------------


def test_p1_6_blind_exec_sanitizes_host_env_and_preserves_allowlisted_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _synth("w3y-", "p16-", "env-pass-2026")
    vault = VaultStore(tmp_path / "vault_p16_env")
    vault.init_vault(pw)
    approved_val = _synth("rm_w3y_", "approved_secret_", "887766")
    rec = vault.put_record(
        pw,
        kind="api_key",
        label="Env Test Key",
        secret_payload={"value": approved_val},
        allowed_commands=[Path(sys.executable).name],
    )

    leaked_host_vars = {
        "OPENAI_API_KEY": _synth("sk-host-", "openai-leak-1"),
        "AWS_SECRET_ACCESS_KEY": _synth("aws-host-", "secret-leak-2"),
        "GITHUB_TOKEN": _synth("ghp_host_", "token_leak_3"),
        "RAW_VAULT_PASSPHRASE": pw,
        "HOST_PRIVATE_TOKEN": _synth("host_priv_", "9999"),
        "DYLD_INSERT_LIBRARIES": "/tmp/fake_dyld.dylib",
        "LD_PRELOAD": "/tmp/fake_ld.so",
        "PYTHONPATH": "/tmp/injected_pypath",
        "PYTHONSTARTUP": "/tmp/injected_startup.py",
        "NODE_OPTIONS": "--require=/tmp/evil.js",
        "BASH_ENV": "/tmp/evil.sh",
        "HTTP_PROXY": "http://127.0.0.1:9999",
    }
    for k, v in leaked_host_vars.items():
        monkeypatch.setenv(k, v)

    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/cert.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/ssl/cert.pem")

    # Direct helper check including PATH fallback when missing
    env_unit = build_sanitized_exec_env({"APPROVED_KEY": "ok"}, base_env={"OPENAI_API_KEY": "nope", "LC_CTYPE": "UTF-8"})
    assert "OPENAI_API_KEY" not in env_unit
    assert env_unit["LC_CTYPE"] == "UTF-8"
    assert env_unit["APPROVED_KEY"] == "ok"
    assert env_unit.get("PATH")

    # End-to-end blind_exec check: child sees ONLY allowlisted safe vars + injected secret
    res = vault.run_with_injected_secrets(
        pw,
        env_bindings={"APPROVED_KEY": rec["id"]},
        command=[
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({k: (len(v) if k=='APPROVED_KEY' else v) for k, v in os.environ.items()}))",
        ],
    )
    assert res["returncode"] == 0
    child_env = json.loads(res["stdout"])
    for forbidden_key in leaked_host_vars:
        assert forbidden_key not in child_env, f"Host env leaked into blind_exec child: {forbidden_key}"
    assert child_env["APPROVED_KEY"] == len(approved_val)
    assert child_env["LANG"] == "en_US.UTF-8"
    assert child_env["LC_ALL"] == "en_US.UTF-8"
    assert child_env["TERM"] == "xterm-256color"
    assert child_env["SSL_CERT_FILE"] == "/etc/ssl/cert.pem"
    assert child_env["REQUESTS_CA_BUNDLE"] == "/etc/ssl/cert.pem"
    assert child_env.get("PATH")


def test_p1_6_blind_exec_devnull_stdin_fails_fast(tmp_path: Path) -> None:
    pw = _synth("w3y-", "p16-", "stdin-pass-2026")
    vault = VaultStore(tmp_path / "vault_p16_stdin")
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="api_key",
        label="Stdin Test Key",
        secret_payload={"value": _synth("rm_stdin_", "tok_12345")},
        allowed_commands=[Path(sys.executable).name],
    )

    t0 = time.monotonic()
    res_eof = vault.run_with_injected_secrets(
        pw,
        env_bindings={"MY_TOK": rec["id"]},
        command=[sys.executable, "-c", "import sys; data = sys.stdin.read(); print('LEN=', len(data))"],
        timeout_seconds=10.0,
    )
    elapsed_eof = time.monotonic() - t0
    assert res_eof["returncode"] == 0
    assert "LEN= 0" in res_eof["stdout"]
    assert elapsed_eof < 3.0

    t1 = time.monotonic()
    res_prompt = vault.run_with_injected_secrets(
        pw,
        env_bindings={"MY_TOK": rec["id"]},
        command=[sys.executable, "-c", "input('password: ')"],
        timeout_seconds=10.0,
    )
    elapsed_prompt = time.monotonic() - t1
    assert res_prompt["returncode"] != 0
    assert "EOFError" in res_prompt["stderr"]
    assert elapsed_prompt < 3.0


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group isolation test")
def test_p1_6_blind_exec_kills_grandchild_process_group_on_timeout_and_exit(tmp_path: Path) -> None:
    pw = _synth("w3y-", "p16-", "pgrp-pass-2026")
    vault = VaultStore(tmp_path / "vault_p16_pgrp")
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="api_key",
        label="Pgrp Test Key",
        secret_payload={"value": _synth("rm_pgrp_", "secret_987654")},
        allowed_commands=[Path(sys.executable).name],
    )

    # A. Timeout MUST kill BOTH child and spawned grandchild via process-group SIGKILL
    pid_file_timeout = tmp_path / "grandchild_timeout.json"
    spawn_and_hang = (
        "import json, os, subprocess, sys, time; "
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"open({str(pid_file_timeout)!r}, 'w').write(json.dumps("
        "{'child_pid': os.getpid(), 'child_pgid': os.getpgrp(), 'grandchild_pid': g.pid, 'grandchild_pgid': os.getpgid(g.pid)})); "
        "time.sleep(60)"
    )
    with pytest.raises(TimeoutError, match="timed out"):
        vault.run_with_injected_secrets(
            pw,
            env_bindings={"PGRP_TOK": rec["id"]},
            command=[sys.executable, "-c", spawn_and_hang],
            timeout_seconds=1.0,
        )
    info_timeout = json.loads(pid_file_timeout.read_text(encoding="utf-8"))
    assert info_timeout["child_pgid"] == info_timeout["child_pid"]
    assert info_timeout["child_pgid"] != os.getpgrp()
    assert info_timeout["grandchild_pgid"] == info_timeout["child_pgid"]
    assert _wait_pid_dead(info_timeout["grandchild_pid"], timeout=2.0), "Grandchild survived blind_exec timeout!"

    # B. Fast-exiting child leaving behind a detached-stdio grandchild MUST NOT let grandchild escape alive
    pid_file_detached = tmp_path / "grandchild_detached.txt"
    spawn_detached_and_exit = (
        "import subprocess, sys; "
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"open({str(pid_file_detached)!r}, 'w').write(str(g.pid)); "
        "print('CHILD_EXITED')"
    )
    res_det = vault.run_with_injected_secrets(
        pw,
        env_bindings={"PGRP_TOK": rec["id"]},
        command=[sys.executable, "-c", spawn_detached_and_exit],
        timeout_seconds=10.0,
    )
    assert res_det["returncode"] == 0
    assert "CHILD_EXITED" in res_det["stdout"]
    gpid_det = int(pid_file_detached.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(gpid_det, timeout=2.0), "Detached grandchild escaped after parent exit!"

    # C. Grandchild inheriting stdout/stderr pipes MUST be killed immediately on parent exit (zero hang!)
    pid_file_pipe = tmp_path / "grandchild_pipe.txt"
    spawn_pipe_and_exit = (
        "import subprocess, sys; "
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file_pipe)!r}, 'w').write(str(g.pid)); "
        "print('PIPE_PARENT_DONE', flush=True)"
    )
    t0 = time.monotonic()
    res_pipe = vault.run_with_injected_secrets(
        pw,
        env_bindings={"PGRP_TOK": rec["id"]},
        command=[sys.executable, "-c", spawn_pipe_and_exit],
        timeout_seconds=10.0,
    )
    elapsed_pipe = time.monotonic() - t0
    assert res_pipe["returncode"] == 0
    assert "PIPE_PARENT_DONE" in res_pipe["stdout"]
    assert elapsed_pipe < 3.0, f"Pipe-inheriting grandchild stalled blind_exec for {elapsed_pipe:.2f}s"
    gpid_pipe = int(pid_file_pipe.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(gpid_pipe, timeout=2.0), "Pipe-inheriting grandchild survived parent exit!"


# ---------------------------------------------------------------------------
# 3. [P1-7] Attachment blob containment/O_NOFOLLOW/cap, lock release & post-commit wipe
# ---------------------------------------------------------------------------


def test_p1_7_get_attachment_bytes_blocks_traversal_symlinks_fifo_and_oversized_blob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _synth("w3y-", "p17-", "blob-pass-2026")
    vault = VaultStore(tmp_path / "vault_p17_blob")
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="identity_doc",
        subject_id="self",
        label="Blob Guard Doc",
        secret_payload={"doc_type": "id_card"},
    )
    png = _make_synthetic_png(16, 16)
    att = vault.add_attachment(pw, record_id=rec["id"], filename="id.png", data=png, mime_type="image/png")
    att_id = att["attachment_id"]
    orig_relpath = f"blobs/{att_id}.enc"
    blob_path = vault.vault_dir / orig_relpath
    orig_ciphertext = blob_path.read_bytes()

    def _set_relpath(rel: str) -> None:
        with sqlite3.connect(str(vault.db_path)) as c:
            c.execute("UPDATE vault_attachments SET blob_relpath=? WHERE id=?", (rel, att_id))
            c.commit()

    # A. Path traversal, dot segments, double slashes, absolute paths, and non-blobs paths MUST fail closed
    outside_secret = tmp_path / "outside.bin"
    outside_secret.write_bytes(orig_ciphertext)
    for bad_rel in (
        "../vault.sqlite3",
        f"../{outside_secret.name}",
        "blobs/../vault.sqlite3",
        f"blobs/./{att_id}.enc",
        f"blobs//{att_id}.enc",
        str(outside_secret),
        "/etc/hosts",
        "other/blob.enc",
        "",
        "blobs/bad\x00.enc",
        r"blobs\evil.enc",
    ):
        _set_relpath(bad_rel)
        with pytest.raises(PermissionError):
            vault.get_attachment_bytes(pw, att_id)
    _set_relpath(orig_relpath)

    # B. Symlink leaf blob MUST be rejected via O_NOFOLLOW / symlink check
    blob_path.unlink()
    blob_path.symlink_to(outside_secret)
    with pytest.raises(PermissionError, match="symlink"):
        vault.get_attachment_bytes(pw, att_id)
    blob_path.unlink()

    # C. Symlink intermediate subdirectory inside blobs/ MUST be rejected
    ext_dir = tmp_path / "ext_subdir"
    ext_dir.mkdir()
    (ext_dir / "sneaky.enc").write_bytes(orig_ciphertext)
    sub_sym = vault.blobs_dir / "sub"
    sub_sym.symlink_to(ext_dir)
    _set_relpath("blobs/sub/sneaky.enc")
    with pytest.raises(PermissionError, match="symlink"):
        vault.get_attachment_bytes(pw, att_id)
    sub_sym.unlink()
    _set_relpath(orig_relpath)

    # D. FIFO (named pipe) at blob path MUST fail fast with PermissionError (O_NONBLOCK + S_ISREG)
    if hasattr(os, "mkfifo"):
        os.mkfifo(str(blob_path))
        t0 = time.monotonic()
        with pytest.raises(PermissionError, match="regular file"):
            vault.get_attachment_bytes(pw, att_id)
        assert time.monotonic() - t0 < 2.0
        blob_path.unlink()

    # E. Directory at blob path MUST fail with PermissionError
    blob_path.mkdir()
    with pytest.raises(PermissionError, match="regular file"):
        vault.get_attachment_bytes(pw, att_id)
    blob_path.rmdir()

    # F. Oversized blob (> MAX_ATTACHMENT_BLOB_BYTES) rejected BEFORE unbounded RAM read
    # Use sparse file (> 20 MiB + 64 bytes) so 0 real disk blocks are consumed.
    with open(blob_path, "wb") as fh:
        fh.truncate(store_mod.MAX_ATTACHMENT_BLOB_BYTES + 1024)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        vault.get_attachment_bytes(pw, att_id)
    blob_path.unlink()

    # Also test small cap enforcement during read
    blob_path.write_bytes(orig_ciphertext)
    monkeypatch.setattr(store_mod, "MAX_ATTACHMENT_BLOB_BYTES", 32)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        vault.get_attachment_bytes(pw, att_id)
    monkeypatch.undo()

    # G. Symlink blobs_dir itself MUST be rejected
    blob_path.unlink()
    vault.blobs_dir.rmdir()
    vault.blobs_dir.symlink_to(ext_dir)
    (ext_dir / f"{att_id}.enc").write_bytes(orig_ciphertext)
    with pytest.raises(PermissionError, match="symlink"):
        vault.get_attachment_bytes(pw, att_id)
    vault.blobs_dir.unlink()
    vault.blobs_dir.mkdir(mode=0o700)
    blob_path.write_bytes(orig_ciphertext)

    # H. Restored valid blob decrypts cleanly
    meta, raw = vault.get_attachment_bytes(pw, att_id)
    assert raw == png
    assert meta["attachment_id"] == att_id


def test_p1_7_get_attachment_bytes_does_not_hold_db_write_lock_during_io_and_decrypt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _synth("w3y-", "p17-", "lock-pass-2026")
    vault = VaultStore(tmp_path / "vault_p17_lock")
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="identity_doc",
        subject_id="self",
        label="Concurrency Doc",
        secret_payload={"doc_type": "passport"},
    )
    png = _make_synthetic_png(16, 16)
    att = vault.add_attachment(pw, record_id=rec["id"], filename="pass.png", data=png, mime_type="image/png")

    orig_read_safe = vault._read_blob_bytes_safe
    concurrent_write_succeeded = False

    def _probe_no_write_lock(*args: Any, **kwargs: Any) -> bytes:
        nonlocal concurrent_write_succeeded
        # Attempt an immediate exclusive write transaction with a tiny 200ms timeout while
        # get_attachment_bytes is in the middle of disk I/O. If vault.sqlite3's write lock
        # were held across blob I/O, this would raise OperationalError("database is locked").
        probe_conn = sqlite3.connect(str(vault.db_path), timeout=0.2, isolation_level=None)
        try:
            probe_conn.execute("BEGIN IMMEDIATE")
            probe_conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES ('w3y_lock_probe', 'ok') "
                "ON CONFLICT(key) DO UPDATE SET value='ok'"
            )
            probe_conn.commit()
            concurrent_write_succeeded = True
        finally:
            probe_conn.close()
        return orig_read_safe(*args, **kwargs)

    monkeypatch.setattr(vault, "_read_blob_bytes_safe", _probe_no_write_lock)

    meta, raw = vault.get_attachment_bytes(pw, att["attachment_id"], actor="concurrency-test")
    assert concurrent_write_succeeded is True
    assert raw == png
    assert meta["attachment_id"] == att["attachment_id"]
    # Audit log still recorded after decryption
    audits = vault.list_audit_log(limit=10)
    assert any(a["action"] == "download_att" and a["actor"] == "concurrency-test" for a in audits)


def test_p1_7_delete_record_and_delete_attachment_wipe_strictly_after_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _synth("w3y-", "p17-", "wipe-pass-2026")
    vault = VaultStore(tmp_path / "vault_p17_wipe")
    vault.init_vault(pw)

    rec1 = vault.put_record(
        pw,
        kind="identity_doc",
        subject_id="self",
        label="Rollback Attach Test",
        secret_payload={"doc_type": "id_card"},
    )
    png1 = _make_synthetic_png(12, 12)
    att1 = vault.add_attachment(pw, record_id=rec1["id"], filename="front.png", data=png1, mime_type="image/png")
    blob1 = vault.blobs_dir / f"{att1['attachment_id']}.enc"
    ct1 = blob1.read_bytes()

    # A. Simulated failure BEFORE commit in delete_attachment MUST NOT wipe blob on disk!
    orig_audit = vault._audit

    def _fail_on_delete_att(conn: Any, record_id: Any, action: str, actor: str, detail: str, ts: int) -> None:
        if action == "delete_att":
            raise RuntimeError("simulated DB failure before COMMIT")
        orig_audit(conn, record_id, action, actor, detail, ts)

    monkeypatch.setattr(vault, "_audit", _fail_on_delete_att)
    with pytest.raises(RuntimeError, match="simulated DB failure"):
        vault.delete_attachment(att1["attachment_id"])

    monkeypatch.setattr(vault, "_audit", orig_audit)
    assert blob1.is_file()
    assert blob1.read_bytes() == ct1
    # Row rolled back cleanly AND attachment still decrypts intact!
    _, decrypted1 = vault.get_attachment_bytes(pw, att1["attachment_id"])
    assert decrypted1 == png1

    # Now normal delete_attachment commits AND wipes blob post-commit
    res_del_att = vault.delete_attachment(att1["attachment_id"])
    assert res_del_att["deleted"] is True
    assert not blob1.exists()

    # B. Simulated failure BEFORE commit in delete_record MUST NOT wipe attachment blobs on disk!
    rec2 = vault.put_record(
        pw,
        kind="business_license",
        subject_id="company:wipe",
        label="Rollback Record Test",
        secret_payload={"company_name": "Rollback Co"},
    )
    png2 = _make_synthetic_png(14, 14)
    att2 = vault.add_attachment(pw, record_id=rec2["id"], filename="lic.png", data=png2, mime_type="image/png")
    blob2 = vault.blobs_dir / f"{att2['attachment_id']}.enc"
    ct2 = blob2.read_bytes()

    def _fail_on_delete_rec(conn: Any, record_id: Any, action: str, actor: str, detail: str, ts: int) -> None:
        if action == "delete":
            raise RuntimeError("simulated record delete failure before COMMIT")
        orig_audit(conn, record_id, action, actor, detail, ts)

    monkeypatch.setattr(vault, "_audit", _fail_on_delete_rec)
    with pytest.raises(RuntimeError, match="simulated record delete failure"):
        vault.delete_record(rec2["id"])

    monkeypatch.setattr(vault, "_audit", orig_audit)
    assert blob2.is_file()
    assert blob2.read_bytes() == ct2
    _, decrypted2 = vault.get_attachment_bytes(pw, att2["attachment_id"])
    assert decrypted2 == png2

    # Normal delete_record commits AND wipes blob post-commit
    assert vault.delete_record(rec2["id"])["deleted"] is True
    assert not blob2.exists()

    # C. Tampered blob_relpath escaping blobs/ is NEVER wiped on delete!
    victim = tmp_path / "external_victim.txt"
    victim.write_text("DO_NOT_WIPE", encoding="utf-8")
    rec3 = vault.put_record(pw, kind="note", subject_id="self", label="Escape Wipe Test", secret_payload={"text": "x"})
    att3 = vault.add_attachment(pw, record_id=rec3["id"], filename="x.png", data=png1, mime_type="image/png")
    with sqlite3.connect(str(vault.db_path)) as c:
        c.execute(
            "UPDATE vault_attachments SET blob_relpath=? WHERE id=?",
            (f"../{victim.name}", att3["attachment_id"]),
        )
        c.commit()
    assert vault.delete_attachment(att3["attachment_id"])["deleted"] is True
    assert victim.is_file() and victim.read_text(encoding="utf-8") == "DO_NOT_WIPE"


# ---------------------------------------------------------------------------
# 4. [P2-1] Bounded retention pruning for vault_audit & vault_access_requests
# ---------------------------------------------------------------------------


def test_p2_1_vault_audit_bounded_retention_and_throttling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _synth("w3y-", "p21-", "audit-pass-2026")
    vault = VaultStore(tmp_path / "vault_p21_audit")
    vault.init_vault(pw)

    # Verify covering index exists on vault_audit(created_at DESC, id DESC)
    with sqlite3.connect(str(vault.db_path)) as c:
        idx_names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert "idx_vault_audit_created" in idx_names

    now = now_ms()
    day_ms = 86_400 * 1000

    # A. Age-based pruning (> 90d) on automatic audit write
    with sqlite3.connect(str(vault.db_path)) as c:
        for i in range(5):
            c.execute(
                "INSERT INTO vault_audit(id, record_id, action, actor, detail, created_at) VALUES (?, NULL, 'old_act', 'test', 'old', ?)",
                (f"va_old_{i:03d}", now - (95 + i) * day_ms),
            )
            c.execute(
                "INSERT INTO vault_audit(id, record_id, action, actor, detail, created_at) VALUES (?, NULL, 'fresh_act', 'test', 'fresh', ?)",
                (f"va_fresh_{i:03d}", now - 2 * day_ms + i),
            )
        c.commit()

    # Reset throttle so next record_audit runs retention immediately (simulates startup/periodic trigger)
    vault._last_audit_prune_mono = 0.0
    vault.record_audit(None, "trigger_act", "owner", "trigger retention")

    with sqlite3.connect(str(vault.db_path)) as c:
        remaining_actions = [r[0] for r in c.execute("SELECT action FROM vault_audit").fetchall()]
    assert "old_act" not in remaining_actions
    assert remaining_actions.count("fresh_act") == 5
    assert "trigger_act" in remaining_actions

    # B. Row-count cap & write-count throttling
    monkeypatch.setattr(store_mod, "VAULT_AUDIT_MAX_ROWS", 50)
    monkeypatch.setattr(store_mod, "VAULT_AUDIT_PRUNE_EVERY_WRITES", 10)
    monkeypatch.setattr(store_mod, "VAULT_AUDIT_PRUNE_MIN_INTERVAL_SEC", 3600.0)

    with sqlite3.connect(str(vault.db_path)) as c:
        c.execute("DELETE FROM vault_audit")
        for i in range(70):
            c.execute(
                "INSERT INTO vault_audit(id, record_id, action, actor, detail, created_at) VALUES (?, NULL, 'seed', 'test', ?, ?)",
                (f"va_seed_{i:04d}", f"row-{i}", now - 10_000 + i),
            )
        c.commit()

    # Explicit prune drops 70 -> 50 keeping newest 50
    deleted = vault.prune_audit_log(max_rows=50, retention_days=90, now_ts_ms=now)
    assert deleted == 20
    with sqlite3.connect(str(vault.db_path)) as c:
        ids_after = [r[0] for r in c.execute("SELECT id FROM vault_audit ORDER BY created_at ASC").fetchall()]
    assert len(ids_after) == 50
    assert ids_after[0] == "va_seed_0020"
    assert ids_after[-1] == "va_seed_0069"

    # Next 9 writes stay fast (throttled: no prune SQL yet -> 59 rows)
    for i in range(9):
        vault.record_audit(None, "burst", "owner", f"burst-{i}")
    with sqlite3.connect(str(vault.db_path)) as c:
        count_mid = c.execute("SELECT COUNT(*) FROM vault_audit").fetchone()[0]
    assert count_mid == 59

    # 10th write hits VAULT_AUDIT_PRUNE_EVERY_WRITES and prunes back to exact cap (50)
    vault.record_audit(None, "burst", "owner", "burst-9")
    with sqlite3.connect(str(vault.db_path)) as c:
        count_pruned = c.execute("SELECT COUNT(*) FROM vault_audit").fetchone()[0]
    assert count_pruned == 50


def test_p2_1_vault_access_requests_bounded_retention_and_pending_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _synth("w3y-", "p21-", "req-pass-2026")
    vault = VaultStore(tmp_path / "vault_p21_req")
    vault.init_vault(pw)
    broker = VaultApprovalBroker(vault)

    now = now_ms()
    day_ms = 86_400 * 1000

    def _insert_req(
        req_id: str,
        *,
        status: str,
        created_at: int,
        expires_at: int,
        decided_at: int | None,
    ) -> None:
        with sqlite3.connect(str(vault.db_path)) as c:
            c.execute(
                """INSERT INTO vault_access_requests
                   (id, mode, agent_name, subject_id, record_id, requested_fields_json,
                    approved_fields_json, purpose, target_origin, env_bindings_json, command_json,
                    request_params_json, status, decision_note, decider, grant_id, created_at, expires_at, decided_at)
                   VALUES (?, 'scoped_fields', 'agent', 'self', NULL, '["phones"]', '[]', 'test', '', '{}', '[]', '{}', ?, '', '', NULL, ?, ?, ?)""",
                (req_id, status, created_at, expires_at, decided_at),
            )
            c.commit()

    # Active requests (MUST NEVER be deleted)
    _insert_req("vreq_active_pending", status="pending", created_at=now - 1000, expires_at=now + 300_000, decided_at=None)
    _insert_req(
        "vreq_active_chat",
        status="awaiting_chat_confirmation",
        created_at=now - 1000,
        expires_at=now + 300_000,
        decided_at=None,
    )
    # Recently expired pending (5m ago) -> swept to 'expired', KEPT (< 7d)
    _insert_req(
        "vreq_just_expired",
        status="pending",
        created_at=now - 600_000,
        expires_at=now - 300_000,
        decided_at=None,
    )
    # Ancient pending that expired 10d ago -> swept to 'expired' AND pruned immediately (> 7d)
    _insert_req(
        "vreq_ancient_pending",
        status="pending",
        created_at=now - 10 * day_ms - 300_000,
        expires_at=now - 10 * day_ms,
        decided_at=None,
    )
    # Old terminal rows (> 7d) -> MUST be pruned
    _insert_req("vreq_old_expired", status="expired", created_at=now - 9 * day_ms, expires_at=now - 9 * day_ms, decided_at=now - 9 * day_ms)
    _insert_req("vreq_old_denied", status="denied", created_at=now - 8 * day_ms, expires_at=now - 8 * day_ms, decided_at=now - 8 * day_ms)
    _insert_req("vreq_old_used", status="used", created_at=now - 8 * day_ms, expires_at=now - 8 * day_ms, decided_at=now - 8 * day_ms)
    # Recent terminal rows (< 7d) -> MUST be kept
    _insert_req("vreq_rec_expired", status="expired", created_at=now - 2 * day_ms, expires_at=now - 2 * day_ms, decided_at=now - 2 * day_ms)
    _insert_req("vreq_rec_denied", status="denied", created_at=now - 2 * day_ms, expires_at=now - 2 * day_ms, decided_at=now - 2 * day_ms)
    _insert_req("vreq_rec_used", status="used", created_at=now - 2 * day_ms, expires_at=now - 2 * day_ms, decided_at=now - 2 * day_ms)
    # Approved rows: > 30d pruned, < 30d kept
    _insert_req("vreq_old_approved", status="approved", created_at=now - 35 * day_ms, expires_at=now - 35 * day_ms, decided_at=now - 35 * day_ms)
    _insert_req("vreq_rec_approved", status="approved", created_at=now - 5 * day_ms, expires_at=now - 5 * day_ms, decided_at=now - 5 * day_ms)

    # First broker sweep runs expire + retention prune automatically
    items = broker.list_requests(status="all", limit=100)
    by_id = {item["id"]: item["status"] for item in items}

    assert by_id == {
        "vreq_active_pending": "pending",
        "vreq_active_chat": "awaiting_chat_confirmation",
        "vreq_just_expired": "expired",
        "vreq_rec_expired": "expired",
        "vreq_rec_denied": "denied",
        "vreq_rec_used": "used",
        "vreq_rec_approved": "approved",
    }

    # Terminal row cap bounds floods while preserving active pending requests
    for i in range(30):
        _insert_req(
            f"vreq_flood_{i:03d}",
            status="denied",
            created_at=now - 500_000 + i * 1000,
            expires_at=now - 400_000 + i * 1000,
            decided_at=now - 450_000 + i * 1000,
        )
    deleted_cap = vault.prune_access_requests(max_terminal_rows=10, now_ts_ms=now)
    assert deleted_cap >= 25
    with sqlite3.connect(str(vault.db_path)) as c:
        rows_after = c.execute("SELECT id, status FROM vault_access_requests").fetchall()
    active_ids = {r[0] for r in rows_after if r[1] in ("pending", "awaiting_chat_confirmation")}
    terminal_ids = {r[0] for r in rows_after if r[1] not in ("pending", "awaiting_chat_confirmation")}
    assert active_ids == {"vreq_active_pending", "vreq_active_chat"}
    assert len(terminal_ids) == 10

    # Verify throttling: inserting old row right after prune does NOT trigger immediate prune on read poll
    monkeypatch.setattr(store_mod, "VAULT_REQUEST_PRUNE_MIN_INTERVAL_SEC", 3600.0)
    _insert_req(
        "vreq_throttled_old",
        status="expired",
        created_at=now - 10 * day_ms,
        expires_at=now - 10 * day_ms,
        decided_at=now - 10 * day_ms,
    )
    assert any(r["id"] == "vreq_throttled_old" for r in broker.list_requests(status="all", limit=100))

    # Once throttle window expires, next sweep prunes it cleanly
    vault._last_req_prune_mono = 0.0
    assert not any(r["id"] == "vreq_throttled_old" for r in broker.list_requests(status="all", limit=100))
