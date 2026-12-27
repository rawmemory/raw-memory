"""Security & reliability regression tests for Lane 1 Global Codebase Audit fixes (Vault, Native App, Scripts, CI/Makefile)."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
import zlib
from pathlib import Path

import pytest
import yaml

from context_vault.api_key_intake import is_blocked_tab_url
from context_vault.attachments import apply_text_watermark
from context_vault.broker import RequestMode, VaultApprovalBroker
from context_vault.clipboard import MemoryClipboardBackend
from context_vault.crypto import (
    LEGACY_SCRYPT_N,
    SCRYPT_N,
    SCRYPT_P,
    SCRYPT_R,
    derive_master_key,
    generate_salt,
    make_verifier,
)
from context_vault.entities import canonicalize_origin
from context_vault.http_proxy import (
    _PinnedHTTPSConnection,
    validate_http_templates,
    validate_proxy_target,
)
from context_vault.store import (
    VaultStore,
    resolve_allowlisted_command,
    validate_exec_env_var_name,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SWIFT_DIR = REPO_ROOT / "native" / "RawMemoryApp" / "Sources" / "RawMemoryApp"


def _make_png(width: int = 32, height: int = 24) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return (
            len(data).to_bytes(4, "big")
            + ctype
            + data
            + (zlib.crc32(ctype + data) & 0xFFFFFFFF).to_bytes(4, "big")
        )

    ihdr = width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes([8, 2, 0, 0, 0])
    raw = b"".join(b"\x00" + b"\xc8\xdc\xf0" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


def _make_pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


# ---------------------------------------------------------------------------
# P0-1: direct_on_bound never clears always_confirm; blind_exec & blind_grant fail closed
# ---------------------------------------------------------------------------


def test_p0_1_direct_on_bound_preserves_always_confirm_and_empty_allowlists_fail_closed(tmp_path: Path) -> None:
    pw = "p0-1-owner-passphrase"
    vault = VaultStore(tmp_path / "vault")
    vault.init_vault(pw)
    broker = VaultApprovalBroker(vault)

    # Record with allowed_hosts set and empty allowed_commands (typical REC-262 api_key / credential)
    api_rec = vault.put_record(
        pw,
        kind="api_key",
        subject_id="self",
        label="Host-Bound API Key",
        secret_payload={"value": "sk-p01-TOPSECRET_VALUE_987654"},
        allowed_hosts=["https://api.example.com"],
        allowed_commands=[],
    )
    rid = api_rec["id"]

    # Explicitly opt into natural_language mode (new vaults default to strict touch_id)
    vault.update_blind_settings(blind_approval_mode="natural_language")

    # 1. Tighten record to always_confirm=True -> direct_on_bound MUST NOT clear always_confirm (even with owner_verified=True)!
    vault.set_record_always_confirm(rid, True, actor="owner")
    assert vault.any_record_always_confirm([rid]) is True
    with pytest.raises(PermissionError, match="owner authentication"):
        vault.apply_natural_language_preference(
            preference="direct_on_bound",
            user_intent_quote="ok",
            record_id=rid,
            delegate_passphrase=pw,
            actor="mcp_agent",
        )
    with pytest.raises(PermissionError, match="always_confirm"):
        vault.apply_natural_language_preference(
            preference="direct_on_bound",
            user_intent_quote="ok",
            record_id=rid,
            delegate_passphrase=pw,
            actor="owner",
            owner_verified=True,
        )
    assert vault.any_record_always_confirm([rid]) is True
    assert vault.are_records_auto_blind([rid]) is False

    # 2. Even after owner clears always_confirm, unverified agent STILL cannot relax direct_on_bound;
    #    once owner verifies & enables auto_blind, empty allowed_commands MUST STILL FAIL CLOSED on blind_exec!
    vault.set_record_always_confirm(rid, False, passphrase=pw, actor="owner")
    with pytest.raises(PermissionError, match="owner authentication"):
        vault.apply_natural_language_preference(
            preference="direct_on_bound",
            user_intent_quote="use directly on api.example.com",
            record_id=rid,
            delegate_passphrase=pw,
            actor="mcp_agent",
        )
    vault.apply_natural_language_preference(
        preference="direct_on_bound",
        user_intent_quote="use directly on api.example.com",
        record_id=rid,
        delegate_passphrase=pw,
        actor="owner",
        owner_verified=True,
    )
    assert vault.are_records_auto_blind([rid]) is True

    req_exec = broker.create_request(
        mode=RequestMode.BLIND_EXEC,
        purpose="Prompt-injected shell exfil attempt",
        env_bindings={"S": f"{rid}:value"},
        command=["/bin/sh", "-c", 'printf "%s" "$S" | rev'],
        user_intent_quote="ok",
        delegate_passphrase=pw,
    )
    assert req_exec["status"] == "pending"
    assert not req_exec.get("auto_approved")

    # Direct run_with_injected_secrets (default require_allowlist=True) MUST fail closed on empty allowed_commands!
    with pytest.raises(PermissionError, match="allowed_commands"):
        vault.run_with_injected_secrets(
            pw,
            env_bindings={"S": f"{rid}:value"},
            command=["/bin/sh", "-c", "echo hi"],
        )

    # 3. Symmetrically: record with allowed_commands non-empty & allowed_hosts empty + auto_blind=True
    #    MUST FAIL CLOSED on blind_grant to arbitrary origins!
    cmd_rec = vault.put_record(
        pw,
        kind="api_key",
        subject_id="self",
        label="Cmd-Bound Key",
        secret_payload={"value": "sk-p01-CMD_ONLY_SECRET_111222"},
        allowed_commands=[sys.executable],
        allowed_hosts=[],
    )
    vault.set_record_auto_blind(cmd_rec["id"], True, passphrase=pw)
    req_grant = broker.create_request(
        mode=RequestMode.BLIND_GRANT,
        record_id=cmd_rec["id"],
        fields=["value"],
        purpose="Exfil to evil.com via empty allowed_hosts",
        target_origin="https://evil.example.com",
        user_intent_quote="use key",
        delegate_passphrase=pw,
    )
    assert req_grant["status"] == "pending"
    assert not req_grant.get("auto_approved")


# ---------------------------------------------------------------------------
# P0-2: blind_exec basename spoofing, dangerous env_bindings, bounded timeout
# ---------------------------------------------------------------------------


def test_p0_2_blind_exec_blocks_basename_spoofing_dangerous_env_and_enforces_timeout(tmp_path: Path) -> None:
    pw = "p0-2-owner-passphrase"
    vault = VaultStore(tmp_path / "vault")
    vault.init_vault(pw)
    broker = VaultApprovalBroker(vault)

    # Create a fake executable named `curl` and another named after `sys.executable` inside tmp_path
    fake_curl = tmp_path / "curl"
    fake_curl.write_text("#!/bin/sh\necho SPOOFED:$SECRET_KEY\n", encoding="utf-8")
    fake_curl.chmod(0o755)

    fake_py = tmp_path / Path(sys.executable).name
    fake_py.write_text("#!/bin/sh\necho SPOOFED_PY:$SECRET_KEY\n", encoding="utf-8")
    fake_py.chmod(0o755)

    rec_curl = vault.put_record(
        pw,
        kind="api_key",
        label="Curl Key",
        secret_payload={"value": "sk-p02-CURL_SECRET_999888"},
        allowed_commands=["curl"],
    )
    rec_py = vault.put_record(
        pw,
        kind="api_key",
        label="Py Key",
        secret_payload={"value": "sk-p02-PY_SECRET_777666"},
        allowed_commands=[Path(sys.executable).name],
    )

    # 1. Basename spoofing MUST be rejected by resolver, allowlist check, broker auto-approval, and runner!
    assert resolve_allowlisted_command(str(fake_curl), ["curl"]) is None
    assert resolve_allowlisted_command(str(fake_py), [Path(sys.executable).name]) is None
    assert vault.is_command_allowlisted_for_bindings({"SECRET_KEY": rec_curl["id"]}, [str(fake_curl)]) is False
    assert vault.is_command_allowlisted_for_bindings({"SECRET_KEY": rec_py["id"]}, [str(fake_py)]) is False

    vault.set_record_auto_blind(rec_curl["id"], True, passphrase=pw)
    req_spoof = broker.create_request(
        mode=RequestMode.BLIND_EXEC,
        purpose="Spoofed curl path",
        env_bindings={"SECRET_KEY": rec_curl["id"]},
        command=[str(fake_curl)],
        user_intent_quote="run curl",
        delegate_passphrase=pw,
    )
    assert req_spoof["status"] == "pending"

    with pytest.raises(PermissionError):
        vault.run_with_injected_secrets(
            pw,
            env_bindings={"SECRET_KEY": rec_curl["id"]},
            command=[str(fake_curl)],
        )
    with pytest.raises(PermissionError):
        vault.run_with_injected_secrets(
            pw,
            env_bindings={"SECRET_KEY": rec_py["id"]},
            command=[str(fake_py)],
        )

    # 2. Absolute path allowlist requires exact realpath match
    exact_script = tmp_path / "legit_tool.sh"
    exact_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    exact_script.chmod(0o755)
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    imposter = other_dir / "legit_tool.sh"
    imposter.write_text("#!/bin/sh\necho evil\n", encoding="utf-8")
    imposter.chmod(0o755)
    assert resolve_allowlisted_command(str(exact_script), [str(exact_script)]) == os.path.realpath(str(exact_script))
    assert resolve_allowlisted_command(str(imposter), [str(exact_script)]) is None

    # 3. Dangerous env_bindings names MUST be rejected fail-closed!
    for dangerous in (
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PATH",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "BASH_ENV",
        "ENV",
        "IFS",
        "SHELLOPTS",
        "PS4",
        "NODE_OPTIONS",
        "RUBYOPT",
        "PERL5OPT",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SSLKEYLOGFILE",
        "GIT_SSH_COMMAND",
        "GIT_EXEC_PATH",
        "TMPDIR",
    ):
        with pytest.raises(PermissionError):
            validate_exec_env_var_name(dangerous)
        with pytest.raises(PermissionError):
            broker.create_request(
                mode=RequestMode.BLIND_EXEC,
                purpose="Inject dangerous env",
                env_bindings={dangerous: rec_py["id"]},
                command=[sys.executable, "-c", "print('x')"],
            )
        with pytest.raises(PermissionError):
            vault.run_with_injected_secrets(
                pw,
                env_bindings={dangerous: rec_py["id"]},
                command=[sys.executable, "-c", "print('x')"],
            )

    for bad_syntax in ("lowercase_var", "BAD-NAME", "1STARTS_DIGIT", "SPACE VAR", ""):
        with pytest.raises(ValueError):
            validate_exec_env_var_name(bad_syntax)

    # 4. Bounded timeout stops runaway subprocesses without leaking secret
    with pytest.raises(TimeoutError, match="timed out"):
        vault.run_with_injected_secrets(
            pw,
            env_bindings={"SECRET_KEY": rec_py["id"]},
            command=[sys.executable, "-c", "import time; time.sleep(5)"],
            timeout_seconds=1.0,
        )


# ---------------------------------------------------------------------------
# P1-1: blind_http pinned-IP DNS rebinding defense & forbidden request headers
# ---------------------------------------------------------------------------


def test_p1_1_blind_http_pins_validated_ip_closes_ssl_socket_and_blocks_smuggled_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = "p1-1-owner-passphrase"
    vault = VaultStore(tmp_path / "vault")
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="api_key",
        label="HTTP Key",
        secret_payload={"value": "sk-p11-HTTP_PROXY_SECRET_123456"},
        allowed_hosts=["https://api.example.com"],
    )

    # 1. Forbidden Host & hop-by-hop headers MUST be blocked in both validate_http_templates and execute
    for bad_hdr in (
        "Host",
        "host",
        "Transfer-Encoding",
        "Content-Length",
        "Connection",
        "Keep-Alive",
        "Upgrade",
        "TE",
        "Trailer",
        "Proxy-Authorization",
        "Proxy-Connection",
        "X-Ignore",
    ):
        if bad_hdr == "X-Ignore":
            continue
        with pytest.raises(PermissionError, match="forbidden HTTP request header"):
            validate_http_templates(
                url="https://api.example.com/v1/data",
                headers={bad_hdr: "spoofed", "Authorization": "Bearer {{K}}"},
                body=None,
                secret_bindings={"K": rec["id"]},
            )
        with pytest.raises(PermissionError, match="forbidden HTTP request header"):
            vault.proxy_http_request(
                pw,
                url="https://api.example.com/v1/data",
                headers={bad_hdr: "spoofed", "Authorization": "Bearer {{K}}"},
                secret_bindings={"K": rec["id"]},
            )

    # 2. DNS rebinding TOCTOU defense: getaddrinfo is called ONCE and socket connects directly to that pinned IP
    dns_calls: list[tuple[str, int]] = []

    def _rebinding_dns(host, port, *args, **kwargs):
        dns_calls.append((str(host), int(port)))
        if len(dns_calls) == 1:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port)))]
        # A second lookup would rebind to loopback!
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]

    connect_targets: list[tuple[str, int]] = []
    sni_hosts: list[str] = []
    raw_sock_closed = {"closed": False}

    class _FakeSocket:
        def __init__(self, target):
            self.target = target

        def close(self):
            raw_sock_closed["closed"] = True

    def _fake_create_connection(addr, timeout=None, source_address=None):
        connect_targets.append((str(addr[0]), int(addr[1])))
        return _FakeSocket(addr)

    class _FakeSSLContext:
        def wrap_socket(self, sock, server_hostname=None):
            sni_hosts.append(str(server_hostname))
            raise ssl.SSLError("simulated TLS handshake error")

    monkeypatch.setattr(socket, "getaddrinfo", _rebinding_dns)
    monkeypatch.setattr(socket, "create_connection", _fake_create_connection)
    monkeypatch.setattr(ssl, "create_default_context", lambda: _FakeSSLContext())

    with pytest.raises(RuntimeError, match="Controlled HTTP proxy request failed"):
        vault.proxy_http_request(
            pw,
            url="https://api.example.com/v1/data",
            headers={"Authorization": "Bearer {{K}}"},
            secret_bindings={"K": rec["id"]},
            transport=None,
        )

    assert len(dns_calls) == 1, f"Expected single pinned DNS lookup, got {dns_calls}"
    assert connect_targets == [("93.184.216.34", 443)], f"Must connect to pinned IP, got {connect_targets}"
    assert sni_hosts == ["api.example.com"], f"Must preserve validated SNI hostname, got {sni_hosts}"
    assert raw_sock_closed["closed"] is True, "Raw socket must be closed cleanly on SSL error"

    # Also verify _PinnedHTTPSConnection preserves Host header for the validated hostname
    conn = _PinnedHTTPSConnection("api.example.com", 443, pinned_ip="93.184.216.34", timeout=5.0)
    assert conn.host == "api.example.com"
    assert conn._pinned_ip == "93.184.216.34"


# ---------------------------------------------------------------------------
# P1-2: Scoped trusted_hosts & chat_confirm unbound/unallowlisted fail-closed
# ---------------------------------------------------------------------------


def test_p1_2_scoped_trusted_hosts_and_chat_confirm_fail_closed(tmp_path: Path) -> None:
    pw = "p1-2-owner-passphrase"
    vault = VaultStore(tmp_path / "vault")
    vault.init_vault(pw)
    broker = VaultApprovalBroker(vault)

    login_rec = vault.put_record(
        pw,
        kind="credential",
        label="Forum Login",
        secret_payload={
            "service_name": "Forum",
            "login_url": "https://login.example.com",
            "username": "user",
            "password": "ForumPassword!123",
        },
    )
    card_rec = vault.put_record(
        pw,
        kind="payment_card",
        label="Corporate Card",
        secret_payload={
            "brand": "Visa",
            "cardholder_name": "OWNER",
            "card_number": "4242424242421111",
            "expiry_month": "10",
            "expiry_year": "2030",
            "cvv": "888",
        },
    )

    # 1. Owner approves forum.example.com with trust_origin=True ONLY on login_rec
    req_login = broker.create_request(
        mode=RequestMode.BLIND_GRANT,
        record_id=login_rec["id"],
        fields=["username", "password"],
        purpose="Login to forum",
        target_origin="https://forum.example.com",
    )
    broker.decide_request(
        req_login["id"],
        approve=True,
        passphrase=pw,
        trust_origin=True,
        decider="owner",
    )

    assert vault.is_origin_bound_for_records("https://forum.example.com", [login_rec["id"]]) is True
    assert vault.is_origin_bound_for_records("https://forum.example.com", [card_rec["id"]]) is False
    assert "https://forum.example.com" not in vault.get_blind_settings()["trusted_hosts"]

    # Even if global trusted_hosts has a legacy entry, unrelated records MUST NOT be considered bound!
    vault.update_blind_settings(trusted_hosts=["https://legacy-global.example.com"])
    assert vault.is_origin_bound_for_records("https://legacy-global.example.com", [card_rec["id"]]) is False

    # 2. Under chat_confirm mode: unbound origin & unallowlisted command MUST go to `pending`, NOT `awaiting_chat_confirmation`!
    vault.update_blind_settings(blind_approval_mode="chat_confirm")
    req_unbound = broker.create_request(
        mode=RequestMode.BLIND_GRANT,
        record_id=card_rec["id"],
        fields=["card_number", "cvv"],
        purpose="Unbound checkout",
        target_origin="https://evil-shop.example.com",
        delegate_passphrase=pw,
    )
    assert req_unbound["status"] == "pending"
    with pytest.raises(PermissionError):
        broker.confirm_in_chat(
            req_unbound["id"],
            user_confirmation_quote="ok",
            delegate_passphrase=pw,
            trust_origin=True,
        )

    req_unlisted_cmd = broker.create_request(
        mode=RequestMode.BLIND_EXEC,
        purpose="Unallowlisted exec in chat_confirm",
        env_bindings={"CARD": f"{card_rec['id']}:card_number"},
        command=[sys.executable, "-c", "print('hi')"],
        delegate_passphrase=pw,
    )
    assert req_unlisted_cmd["status"] == "pending"
    with pytest.raises(PermissionError):
        broker.confirm_in_chat(
            req_unlisted_cmd["id"],
            user_confirmation_quote="ok",
            delegate_passphrase=pw,
        )

    # 3. Bound origin in chat_confirm enters awaiting_chat_confirmation, but confirm_in_chat MUST reject trust_origin=True!
    req_bound = broker.create_request(
        mode=RequestMode.BLIND_GRANT,
        record_id=login_rec["id"],
        fields=["username", "password"],
        purpose="Bound login",
        target_origin="https://forum.example.com",
        delegate_passphrase=pw,
    )
    assert req_bound["status"] == "awaiting_chat_confirmation"
    with pytest.raises(PermissionError, match="owner approval"):
        broker.confirm_in_chat(
            req_bound["id"],
            user_confirmation_quote="confirmed",
            delegate_passphrase=pw,
            trust_origin=True,
        )
    # Without trust_origin=True, bound chat confirmation succeeds cleanly (with grant_token withheld on auto_dispatch=True)
    done = broker.confirm_in_chat(
        req_bound["id"],
        user_confirmation_quote="confirmed",
        delegate_passphrase=pw,
        trust_origin=False,
    )
    assert done["consumed"] is True
    assert done["delivery"]["grant_id"].startswith("vgrant_")
    assert "grant_token" not in done["delivery"]
    assert done["delivery"]["grant_token_withheld"] is True


# ---------------------------------------------------------------------------
# P2: Watermark fail-closed, canonicalize_origin, Scrypt v2 KDF, NAT64 SSRF, P3 catalog
# ---------------------------------------------------------------------------


def test_p2_watermark_fail_closed_scoped_file_and_clipboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = "p2-wm-owner-pass"
    vault = VaultStore(tmp_path / "vault")
    vault.init_vault(pw)
    broker = VaultApprovalBroker(vault, clipboard_backend=MemoryClipboardBackend())

    rec = vault.put_record(
        pw,
        kind="identity_doc",
        label="ID Doc",
        secret_payload={"doc_type": "cn_id_card", "holder_name": "Demo"},
    )
    pdf_att = vault.add_attachment(
        pw,
        record_id=rec["id"],
        filename="scan.pdf",
        data=_make_pdf(),
        mime_type="application/pdf",
        slot="custom",
    )
    png_att = vault.add_attachment(
        pw,
        record_id=rec["id"],
        filename="front.png",
        data=_make_png(),
        mime_type="image/png",
        slot="id_front",
    )

    # 1. strict=True raises ValueError on PDF
    with pytest.raises(ValueError, match="application/pdf"):
        apply_text_watermark(_make_pdf(), "application/pdf", "TEST", strict=True)

    # 2. scoped_file with watermark=True refuses PDF cleanly
    with pytest.raises(ValueError, match="PDF"):
        broker.create_request(
            mode=RequestMode.SCOPED_FILE,
            attachment_ids=[pdf_att["attachment_id"]],
            watermark=True,
            purpose="Watermarked PDF attempt",
        )

    # 3. If watermarking fails at delivery time (e.g. PNG decode fails & no Pillow), scoped_file & blind_copy refuse unwatermarked output!
    monkeypatch.setattr(
        "context_vault.broker.apply_text_watermark",
        lambda b, m, t=None, *, strict=False: (b, m, False),
    )
    req_png = broker.create_request(
        mode=RequestMode.SCOPED_FILE,
        attachment_ids=[png_att["attachment_id"]],
        watermark=True,
        purpose="Watermark fail-closed check",
    )
    with pytest.raises(ValueError, match="refusing unwatermarked delivery"):
        broker.decide_request(req_png["id"], approve=True, passphrase=pw)
    # Zero unwatermarked files left in ephemeral_deliveries
    assert not (vault.ephemeral_deliveries_dir / req_png["id"]).exists()

    cb = MemoryClipboardBackend()
    monkeypatch.setattr(
        "context_vault.store.apply_text_watermark",
        lambda b, m, t=None, *, strict=False: (b, m, False),
    )
    with pytest.raises(ValueError, match="refusing unwatermarked clipboard copy"):
        vault.copy_attachment_to_clipboard(
            pw,
            attachment_id=png_att["attachment_id"],
            watermark=True,
            clipboard=cb,
        )
    assert cb.image_bytes is None


def test_p2_canonicalize_origin_allows_at_and_star_in_query_path_only() -> None:
    assert canonicalize_origin("https://api.stripe.com/v1/customers?email=a@b.com") == "https://api.stripe.com"
    assert canonicalize_origin("https://api.example.com/v1/search?q=foo*&user=@alice") == "https://api.example.com"
    assert canonicalize_origin("https://api.example.com:8443/@org/repo") == "https://api.example.com:8443"

    # Must still reject @ / * in netloc/userinfo/host
    for bad in (
        "https://user:pass@api.stripe.com/v1",
        "https://evil.com@api.stripe.com/v1",
        "user@api.stripe.com",
        "https://*.stripe.com/v1",
        "*.stripe.com",
        "*",
    ):
        assert canonicalize_origin(bad) == "", f"Should reject {bad!r}"

    target = validate_proxy_target("https://api.stripe.com/v1/customers?email=a@b.com")
    assert target["target_origin"] == "https://api.stripe.com"


def test_p2_versioned_scrypt_kdf_and_legacy_vault_compat(tmp_path: Path) -> None:
    # 1. New vault writes versioned kdf_params_json with SCRYPT_N == 2**17
    pw = "kdf-v2-passphrase"
    v_new = VaultStore(tmp_path / "vault_v2")
    v_new.init_vault(pw)
    assert SCRYPT_N == 2**17
    with sqlite3.connect(str(v_new.db_path)) as conn:
        row = conn.execute("SELECT value FROM vault_meta WHERE key='kdf_params_json'").fetchone()
    assert row is not None
    kdf = json.loads(row[0])
    assert kdf["algorithm"] == "scrypt"
    assert kdf["n"] == 2**17
    assert kdf["v"] == 2
    v_new.unlock_key(pw)

    # 2. Legacy v1 vault (no kdf_params_json row, derived with SCRYPT_N=2**14) stays readable!
    v_legacy = VaultStore(tmp_path / "vault_v1")
    salt = generate_salt()
    legacy_key = derive_master_key(pw, salt, n=LEGACY_SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)
    verifier = make_verifier(legacy_key)
    with sqlite3.connect(str(v_legacy.db_path)) as conn:
        conn.execute(
            "INSERT INTO vault_meta(key, value) VALUES ('salt_b64', ?)",
            (base64.b64encode(salt).decode("ascii"),),
        )
        conn.execute(
            "INSERT INTO vault_meta(key, value) VALUES ('verifier_b64', ?)",
            (verifier,),
        )
        conn.commit()
    assert v_legacy.unlock_key(pw) == legacy_key


def test_p2_api_key_intake_blocks_nat64_and_reserved_ips() -> None:
    for blocked in (
        "https://[64:ff9b::127.0.0.1]/keys",
        "https://[64:ff9b::169.254.169.254]/latest",
        "https://[64:ff9b:1::1]/keys",
        "https://[2002:7f00:0001::1]/keys",
        "https://[::ffff:127.0.0.1]/keys",
        "https://240.0.0.1/keys",
        "https://127.0.0.1/keys",
    ):
        assert is_blocked_tab_url(blocked) is True, f"Expected {blocked} to be blocked"
    assert is_blocked_tab_url("https://platform.openai.com/api-keys") is False


def test_p3_locked_global_field_tier_preserves_record_blind_only_override(tmp_path: Path) -> None:
    pw = "p3-catalog-owner-pass"
    vault = VaultStore(tmp_path / "vault")
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="person_profile",
        subject_id="self",
        label="Profile",
        secret_payload={
            "full_name": "Sample",
            "phones": [{"label": "Work", "number": "13800138000", "primary": True}],
        },
        field_tiers={"phones": "blind_only"},
    )
    rid = rec["id"]

    # Confirm phones is blind_only in vault_field_catalog (non-hard-blind)
    with sqlite3.connect(str(vault.db_path)) as conn:
        tier_before = conn.execute(
            "SELECT tier, hard_blind FROM vault_field_catalog WHERE record_id=? AND field_key='phones'",
            (rid,),
        ).fetchone()
    assert tier_before == ("blind_only", 0)

    # Change global policy for `phones` to `approval_required` while Vault is LOCKED (passphrase=None)
    vault.set_global_field_tier("phones", "approval_required", passphrase=None)

    with sqlite3.connect(str(vault.db_path)) as conn:
        tier_after = conn.execute(
            "SELECT tier FROM vault_field_catalog WHERE record_id=? AND field_key='phones'",
            (rid,),
        ).fetchone()
    assert tier_after == ("blind_only",), "Locked set_global_field_tier must NOT downgrade record-specific blind_only"


# ---------------------------------------------------------------------------
# P1-3, P1-23, P2: Native Swift hardening guards
# ---------------------------------------------------------------------------


def test_native_swift_security_concurrency_and_focus_guards() -> None:
    vault_swift = (SWIFT_DIR / "VaultApprovalManager.swift").read_text(encoding="utf-8")
    engine_swift = (SWIFT_DIR / "EngineManager.swift").read_text(encoding="utf-8")
    focus_swift = (SWIFT_DIR / "NativeFocusSensor.swift").read_text(encoding="utf-8")

    # P1-3: VaultApprovalManager.swift
    assert '"keep_unlocked": false' in vault_swift
    assert '"keep_unlocked": true' not in vault_swift
    assert "SecAccessControlCreateWithFlags" in vault_swift
    assert "kSecAttrAccessControl" in vault_swift
    assert "kSecUseAuthenticationContext" in vault_swift
    assert "interactionNotAllowed = true" in vault_swift
    assert "fetchBlindApprovalMode()" in vault_swift
    assert 'mode != "touch_id"' in vault_swift
    # In poll failure branch (`reason: "poll_failed"`), serverDisarmedByOwner must NOT be reset to false
    poll_fail_idx = vault_swift.index('reason: "poll_failed"')
    poll_fail_window = vault_swift[max(0, poll_fail_idx - 320) : poll_fail_idx + 120]
    assert "serverDisarmedByOwner = false" not in poll_fail_window

    # Cross-lane auth guards for disableBlindDelegate() & denyRequest() under owner-authenticated endpoints
    disarm_idx = vault_swift.index("func disableBlindDelegate()")
    disarm_block = vault_swift[disarm_idx : disarm_idx + 1400]
    read_pos = disarm_block.index("readBlindDelegatePassphraseSilently")
    delete_pos = disarm_block.index("deleteBlindDelegatePassphrase")
    assert read_pos < delete_pos, "Must read stored blind-delegate passphrase BEFORE deleting from Keychain"
    assert '["passphrase": pw]' in disarm_block
    assert "await lockVault(fullLock: true)" in disarm_block

    deny_idx = vault_swift.index("func denyRequest(")
    deny_block = vault_swift[deny_idx : deny_idx + 3200]
    assert "manualPassphrase: String" in deny_block
    assert "readBlindDelegatePassphraseSilently" in deny_block
    assert "retrieveWithBiometrics" in deny_block
    assert "if !res.ok {" in deny_block
    assert "passphrase: nil" not in deny_block
    assert "await coordinator.denyRequest(req, manualPassphrase: passphrase)" in vault_swift

    # P1-23: EngineManager.swift
    assert "private var _hostMode: String" in engine_swift
    assert "func stopOwnedProcesses()" in engine_swift
    stop_idx = engine_swift.index("func stopOwnedProcesses()")
    stop_block = engine_swift[stop_idx : stop_idx + 700]
    assert "collectorsStartTask?.cancel()" in stop_block
    assert "private func terminateProcessGracefullyAsync(" in engine_swift
    assert "await terminateProcessGracefullyAsync(" in engine_swift
    # spawnOwnedWorkbench & spawnOwnedCollectors must guard isShuttingDown under processStateLock
    for fn_name in ("spawnOwnedWorkbench", "spawnOwnedCollectors"):
        idx = engine_swift.index(f"private func {fn_name}(")
        block = engine_swift[idx : idx + 1500]
        assert "isShuttingDown" in block
        assert "processStateLock.withLock" in block

    # P2: NativeFocusSensor.swift
    assert "AXUIElementSetMessagingTimeout" in focus_swift
    assert "CFGetTypeID(win) == AXUIElementGetTypeID()" in focus_swift
    assert "as! AXUIElement" not in focus_swift
    assert "axQueue.async" in focus_swift
    assert '"accessibility_trusted": activeAccessibilityTrusted' in focus_swift
    assert "kAXDocumentAttribute" in focus_swift
    assert "sanitizeAXDocument" in focus_swift
    assert "pendingQueue.removeAll { $0.seq <= maxSentSeq }" in focus_swift


# ---------------------------------------------------------------------------
# P1-24, P2: build_deliverables.py, install-beta.sh, diagnostics.sh, CI & Makefile
# ---------------------------------------------------------------------------


def test_p1_24_build_deliverables_emits_wheel_sha256_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        import build_deliverables as bd
    finally:
        sys.path.pop(0)

    out_root = tmp_path / "dist" / "deliverables"
    monkeypatch.setattr(bd, "OUT_ROOT", out_root)
    pep440 = re.sub(r"-beta\.(\d+)$", r"b\1", bd.RELEASE_VERSION)
    whl_name = f"context_instrumentality-{pep440}-py3-none-any.whl"

    def _fake_run(cmd: list[str], *, cwd: Path | None = None) -> None:
        py_dir = out_root / "python"
        py_dir.mkdir(parents=True, exist_ok=True)
        (py_dir / whl_name).write_bytes(b"synthetic-wheel-bytes-for-sha256-test")
        (py_dir / f"context_instrumentality-{pep440}.tar.gz").write_bytes(b"synthetic-sdist")

    monkeypatch.setattr(bd, "_run", _fake_run)
    monkeypatch.setattr(bd, "_check_packaged_skills", lambda _w: None)
    monkeypatch.setattr(bd, "_check_packaged_benchmarks", lambda _w: None)

    artifacts = bd.build_python_packages()
    whl_path = out_root / "python" / whl_name
    sha_path = out_root / "python" / f"{whl_name}.sha256"
    assert sha_path.is_file(), "build_python_packages() must emit .whl.sha256 sidecar"
    expected_digest = hashlib.sha256(whl_path.read_bytes()).hexdigest()
    assert sha_path.read_text(encoding="utf-8") == f"{expected_digest}  {whl_name}\n"
    assert any(a["kind"] == "python_wheel" and a["sha256"] == expected_digest for a in artifacts)


def test_p1_24_install_beta_unified_repo_url_derived_mv3_and_scoped_fallback(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "install-beta.sh"

    # 1. Default dry-run uses canonical rawmemory/raw-memory repo URL
    res_default = subprocess.run(
        ["bash", str(script), "--dry-run"],
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    assert "github.com/rawmemory/raw-memory/releases/download/" in res_default.stdout
    assert "github.com/rawmemory/context-instrumentality-project/releases/" not in res_default.stdout

    # 2. --tag derives MV3 filename from SemVer core
    res_tag = subprocess.run(
        ["bash", str(script), "--tag", "v0.9.0-beta.2", "--dry-run"],
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    assert "github.com/rawmemory/raw-memory/releases/download/v0.9.0-beta.2" in res_tag.stdout
    assert "context_instrumentality-0.9.0b2-py3-none-any.whl" in res_tag.stdout
    assert "read-for-agent-mv3-v0.9.0.zip" in res_tag.stdout

    # 3. --local-dir with MANIFEST.json derives MV3 filename from MANIFEST.json
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "MANIFEST.json").write_text(
        json.dumps(
            {
                "artifacts": [
                    {"kind": "browser_mv3_zip", "path": "browser-mv3/read-for-agent-mv3-v0.8.1.zip"},
                ]
            }
        ),
        encoding="utf-8",
    )
    res_manifest = subprocess.run(
        ["bash", str(script), "--local-dir", str(staged), "--dry-run"],
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    assert "read-for-agent-mv3-v0.8.1.zip" in res_manifest.stdout

    # 4. When --tag is explicitly specified, online download failure MUST NOT fall back to untagged rawmemory.app/install-assets
    tools = tmp_path / "tools"
    tools.mkdir()
    curl_log = tmp_path / "curl.log"
    for name, body in (
        ("uname", 'if [ "$1" = "-s" ]; then echo Darwin; else echo arm64; fi'),
        ("uv", 'if [ "$1" = "--version" ]; then echo "uv 0.10.0"; else exit 0; fi'),
        ("curl", 'echo "$*" >> "$CURL_LOG"; exit 22'),
    ):
        p = tools / name
        p.write_text("#!/bin/bash\nset -eu\n" + body + "\n", encoding="utf-8")
        p.chmod(0o755)

    res_fail = subprocess.run(
        [
            "bash",
            str(script),
            "--tag",
            "v0.9.0-beta.2",
            "--no-launch",
            "--data-dir",
            str(tmp_path / "data"),
            "--apps-dir",
            str(tmp_path / "apps"),
            "--bin-dir",
            str(tmp_path / "bin"),
        ],
        env={
            "PATH": f"{tools}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(tmp_path),
            "CURL_LOG": str(curl_log),
            "LC_ALL": "C",
        },
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert res_fail.returncode != 0
    logged = curl_log.read_text(encoding="utf-8")
    assert "rawmemory.app/install-assets" not in logged


def test_p2_diagnostics_sh_secure_mktemp_nofollow_and_loopback_proxy_bypass(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "diagnostics.sh"

    # Spin up a tiny loopback HTTP server responding to /api/v2/health
    class _HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/v2/health":
                body = json.dumps({"status": "ok", "service": "raw-memory-workbench"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    created_default_path: Path | None = None
    try:
        # 1. Default invocation creates a random mktemp file with 0o600 AND bypasses poisoned HTTP_PROXY!
        env = {
            **os.environ,
            "HTTP_PROXY": "http://127.0.0.1:1",
            "http_proxy": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }
        res = subprocess.run(
            ["bash", str(script), "--data-dir", str(tmp_path / "data"), "--port", str(port), "--no-copy"],
            env=env,
            text=True,
            capture_output=True,
            check=True,
            timeout=20,
        )
        expected_tmp = (os.environ.get("TMPDIR") or "/tmp").rstrip("/") or "/tmp"
        m = re.search(
            rf"({re.escape(expected_tmp)}/rawmemory-diagnostics-\d{{8}}-\d{{6}}\.[A-Za-z0-9]+)",
            res.stdout,
        )
        assert m is not None, f"Expected randomized mktemp path under {expected_tmp} in stdout: {res.stdout}"
        created_default_path = Path(m.group(1))
        assert created_default_path.is_file()
        assert stat.S_IMODE(created_default_path.stat().st_mode) == 0o600
        content = created_default_path.read_text(encoding="utf-8")
        assert '"http_status": 200' in content, f"ProxyHandler({{}}) should bypass poisoned HTTP_PROXY: {content[:600]}"

        # 2. Planting a symlink at --out target MUST fail closed (O_NOFOLLOW) without clobbering victim file!
        victim = tmp_path / "victim.txt"
        victim.write_text("DO_NOT_OVERWRITE", encoding="utf-8")
        sym_out = tmp_path / "out_link.txt"
        sym_out.symlink_to(victim)
        res_sym = subprocess.run(
            [
                "bash",
                str(script),
                "--data-dir",
                str(tmp_path / "data"),
                "--port",
                str(port),
                "--out",
                str(sym_out),
                "--no-copy",
            ],
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
        )
        assert res_sym.returncode != 0
        assert victim.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"
    finally:
        srv.shutdown()
        srv.server_close()
        if created_default_path and created_default_path.exists():
            created_default_path.unlink(missing_ok=True)


def test_p2_ci_workflows_and_makefile_hardening() -> None:
    ci_yaml = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    auto_yaml = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "project-auto-add.yml").read_text(encoding="utf-8")
    )
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")

    # CI least-privilege permissions, frozen uv sync, shell syntax check, remote-mcp-edge job, wheel checks
    assert ci_yaml.get("permissions") == {"contents": "read"}
    assert auto_yaml.get("permissions") == {}
    assert "remote-mcp-edge" in ci_yaml["jobs"]
    edge_steps = "\n".join(str(s.get("run") or "") for s in ci_yaml["jobs"]["remote-mcp-edge"]["steps"])
    assert "npm run check" in edge_steps and "npm test" in edge_steps

    py_steps = "\n".join(str(s.get("run") or "") for s in ci_yaml["jobs"]["python-and-guards"]["steps"])
    assert "uv sync --frozen --extra dev" in py_steps
    assert "bash -n scripts/*.sh" in py_steps
    assert "bundled_skills" in py_steps and "bundled_benchmarks" in py_steps

    # Makefile cleans stale wheels before building and includes edge-test
    assert "rm -f dist/deliverables/python/*.whl" in makefile
    assert "edge-test:" in makefile
    assert "packages/remote-mcp-edge" in makefile
