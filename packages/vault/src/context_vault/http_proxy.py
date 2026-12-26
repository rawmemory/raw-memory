"""Controlled Domain-Allowlisted HTTP Proxy for Vault for Agent (REC-89).

Security invariants (fail-closed):
  - Requires at least one bound Vault secret AND an explicit non-empty `allowed_hosts`
    allowlist on EVERY referenced Vault record matching `target_origin`.
  - Refuses empty allowlists, wildcard hosts, embedded URL credentials, non-HTTPS targets
    (unless explicitly opted in for controlled tests), CR/LF header injection, and any
    placeholder inside URL scheme or netloc.
  - Blocks SSRF against private, loopback, link-local, multicast, unspecified, and reserved
    IP addresses (checking both IP literals and DNS resolution before opening sockets).
  - Never follows HTTP redirects (`301/302/303/307/308` returned unfollowed with `redirect_blocked=True`).
  - Redacts raw secrets, URL-encoded variants, Base64 variants, card-formatted variants, and
    expanded auth header tokens from response body, response headers, URL, and error messages.
  - Logs ONLY non-secret metadata to `vault_audit`.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import re
import secrets
import socket
import ssl
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import quote as url_quote
from urllib.parse import urlsplit

from context_hub.models import now_ms

from .attachments import MAX_ATTACHMENT_BYTES
from .crypto import decrypt_payload
from .entities import canonicalize_origin, resolve_record_field_value

if TYPE_CHECKING:
    from .store import VaultStore

ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
MAX_MULTIPART_FILES: int = 10
MAX_MULTIPART_BODY_BYTES: int = max(25 * 1024 * 1024, MAX_ATTACHMENT_BYTES + 5 * 1024 * 1024)
_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ANY_PLACEHOLDER_RE = re.compile(r"\{\{([^}]*)\}\}")
_VALID_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_LOCAL_HOSTNAMES: frozenset[str] = frozenset({"localhost", "ip6-localhost", "ip6-loopback"})
_LOCAL_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_BLOCKED_REQUEST_HEADERS: frozenset[str] = frozenset(
    {
        "host",
        "transfer-encoding",
        "content-length",
        "connection",
        "keep-alive",
        "upgrade",
        "te",
        "trailer",
    }
)
_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")

HttpTransport = Callable[
    [str, str, dict[str, str], bytes | None, float],
    tuple[int, Mapping[str, str], bytes],
]


def _is_blocked_request_header(name: str) -> bool:
    low = (name or "").strip().lower()
    return low in _BLOCKED_REQUEST_HEADERS or low.startswith("proxy-")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection pinned to an already-validated IP address (eliminates DNS rebinding TOCTOU)."""

    def __init__(self, host: str, port: int, *, pinned_ip: str, timeout: float) -> None:
        super().__init__(host, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
            self.source_address,
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to a validated IP while preserving TLS SNI, cert verification, and Host header."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        pinned_ip: str,
        timeout: float,
        context: ssl.SSLContext | None = None,
    ) -> None:
        ssl_ctx = context or ssl.create_default_context()
        super().__init__(host, port=port, timeout=timeout, context=ssl_ctx)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
            self.source_address,
        )
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except BaseException:
            with suppress(OSError):
                raw_sock.close()
            raise


def _has_ctl_chars(text: str) -> bool:
    return any(ord(ch) < 32 and ch not in ("\t",) or ord(ch) == 127 for ch in text)


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_blocked_ip(ip.ipv4_mapped)
        if ip in _NAT64_WELL_KNOWN_NET or ip in _NAT64_LOCAL_NET:
            return True
        if ip.sixtofour is not None and _is_blocked_ip(ip.sixtofour):
            return True
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            if _is_blocked_ip(server_ip) or _is_blocked_ip(client_ip):
                return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def _is_local_hostname(hostname: str) -> bool:
    h = hostname.lower().rstrip(".")
    return h in _LOCAL_HOSTNAMES or any(h.endswith(sfx) for sfx in _LOCAL_SUFFIXES)


def _verify_public_hostname(hostname: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise PermissionError(f"DNS resolution failed for '{hostname}' (fail-closed)") from exc
    if not infos:
        raise PermissionError(f"DNS returned no addresses for '{hostname}' (fail-closed)")
    pinned_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise PermissionError(f"Unparseable resolved address for '{hostname}'") from exc
        if _is_blocked_ip(ip_obj):
            raise PermissionError(
                f"Blocked non-public resolved IP '{ip_obj}' for host '{hostname}' (SSRF guard)"
            )
        ip_str = str(ip_obj)
        if ip_str not in seen:
            seen.add(ip_str)
            pinned_ips.append(ip_str)
    if not pinned_ips:
        raise PermissionError(f"DNS returned no usable addresses for '{hostname}' (fail-closed)")
    return pinned_ips


def _resolve_hostname_allow_private(hostname: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise PermissionError(f"DNS resolution failed for '{hostname}'") from exc
    ips = list(dict.fromkeys(str(info[4][0]).split("%", 1)[0] for info in infos))
    if not ips:
        raise PermissionError(f"DNS returned no addresses for '{hostname}'")
    return ips


def validate_proxy_target(
    url: str,
    *,
    method: str = "GET",
    allow_insecure_http: bool = False,
    allow_private_network: bool = False,
) -> dict[str, Any]:
    """Validate method, URL structure, origin, and static SSRF invariants (fail-closed)."""
    meth = (method or "GET").strip().upper()
    if meth not in ALLOWED_HTTP_METHODS:
        raise ValueError(f"Unsupported HTTP method {meth!r}; allowed={sorted(ALLOWED_HTTP_METHODS)}")

    raw_url = (url or "").strip()
    if not raw_url or _has_ctl_chars(raw_url):
        raise ValueError("Proxy URL must be non-empty and free of control characters")

    try:
        parsed = urlsplit(raw_url)
    except ValueError as exc:
        raise ValueError(f"Malformed proxy URL: {exc}") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise PermissionError(f"Unsupported URL scheme {scheme!r} (only https:// is permitted)")
    if scheme != "https" and not allow_insecure_http:
        raise PermissionError("Controlled HTTP proxy requires https:// origin (fail-closed)")
    if parsed.username is not None or parsed.password is not None:
        raise PermissionError("Proxy URL must not contain embedded userinfo credentials")
    if "{{" in parsed.netloc or "}}" in parsed.netloc or "{{" in parsed.scheme:
        raise PermissionError("Secret placeholders are forbidden inside URL scheme or host authority")

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValueError("Proxy URL must include a valid hostname")

    if not allow_private_network:
        if _is_local_hostname(hostname):
            raise PermissionError(f"Blocked local/internal hostname '{hostname}' (SSRF guard)")
        try:
            lit_ip = ipaddress.ip_address(hostname)
        except ValueError:
            lit_ip = None
        if lit_ip is not None and _is_blocked_ip(lit_ip):
            raise PermissionError(f"Blocked non-public IP literal '{hostname}' (SSRF guard)")

    origin = canonicalize_origin(raw_url)
    if not origin:
        raise ValueError("Invalid target origin in proxy URL")

    default_port = 443 if scheme == "https" else 80
    port = parsed.port or default_port
    return {
        "method": meth,
        "url": raw_url,
        "scheme": scheme,
        "hostname": hostname,
        "port": port,
        "target_origin": origin,
    }


def validate_http_templates(
    *,
    url: str,
    headers: Mapping[str, str] | None,
    body: str | None,
    secret_bindings: Mapping[str, str],
    file_fields: Mapping[str, str] | None = None,
    form_fields: Mapping[str, str] | None = None,
) -> set[str]:
    """Verify every template placeholder matches `secret_bindings` and headers/form fields are safe."""
    has_files = bool(file_fields)
    if not secret_bindings and not has_files:
        raise ValueError("`secret_bindings` or `file_fields` must bind at least one Vault record/attachment")
    for var_name in secret_bindings:
        if not _VAR_NAME_RE.match(str(var_name).strip()):
            raise ValueError(f"Invalid secret binding variable name: {var_name!r}")
    if file_fields and len(file_fields) > MAX_MULTIPART_FILES:
        raise ValueError(
            f"Too many multipart file fields ({len(file_fields)} > {MAX_MULTIPART_FILES} max)"
        )
    for field_name, att_id in (file_fields or {}).items():
        fn = str(field_name or "").strip()
        aid = str(att_id or "").strip()
        if not fn or _has_ctl_chars(fn) or "\r" in fn or "\n" in fn or '"' in fn:
            raise ValueError(f"Invalid multipart file field name: {field_name!r}")
        if not aid:
            raise ValueError(f"Attachment ID for file field {fn!r} must not be empty")

    referenced: set[str] = set()

    def _scan(text: str) -> None:
        for m in _ANY_PLACEHOLDER_RE.finditer(text):
            inner = m.group(1).strip()
            if not _VAR_NAME_RE.match(inner):
                raise ValueError(f"Malformed placeholder '{{{{{m.group(1)}}}}}'")
            if inner not in secret_bindings:
                raise ValueError(f"Unbound secret placeholder '{{{{{inner}}}}}'")
            referenced.add(inner)

    _scan(url)
    for k, v in (headers or {}).items():
        hk = str(k)
        hv = str(v)
        if not _HEADER_NAME_RE.match(hk) or _has_ctl_chars(hv) or "\n" in hv or "\r" in hv:
            raise ValueError(f"Invalid or unsafe HTTP header {hk!r}")
        if _is_blocked_request_header(hk):
            raise PermissionError(f"Blocked forbidden HTTP request header {hk!r} (fail-closed)")
        _scan(hv)
    if body is not None:
        _scan(str(body))
    for fk, fv in (form_fields or {}).items():
        fn = str(fk or "").strip()
        if not fn or _has_ctl_chars(fn) or "\r" in fn or "\n" in fn or '"' in fn:
            raise ValueError(f"Invalid multipart form field name: {fk!r}")
        _scan(str(fv))

    unused = sorted(set(secret_bindings.keys()) - referenced)
    if unused:
        raise ValueError(
            f"Bound secret variable(s) {unused} are not referenced via {{{{VAR}}}} in url/headers/body/form_fields"
        )
    return referenced


def check_attachments_allow_origin(
    vault: VaultStore,
    file_fields: Mapping[str, str],
    target_origin: str,
    *,
    actor: str = "agent",
) -> list[dict[str, Any]]:
    """Fail-closed check verifying EVERY attachment's parent record explicitly allowlists `target_origin`."""
    norm_target = canonicalize_origin(target_origin)
    if not norm_target:
        raise ValueError("Invalid target_origin")
    if len(file_fields) > MAX_MULTIPART_FILES:
        raise ValueError(
            f"Too many multipart file fields ({len(file_fields)} > {MAX_MULTIPART_FILES} max)"
        )

    bound_files: list[dict[str, Any]] = []
    declared_total_bytes = 0
    with vault._tx(False) as conn:
        for field_name, att_id in file_fields.items():
            aid = str(att_id or "").strip()
            att_row = conn.execute(
                "SELECT * FROM vault_attachments WHERE id=? AND deleted=0",
                (aid,),
            ).fetchone()
            if att_row is None:
                raise KeyError(f"Vault attachment not found: {aid}")
            rid = str(att_row["record_id"])
            rec_row = conn.execute(
                "SELECT * FROM vault_records WHERE id=? AND deleted=0",
                (rid,),
            ).fetchone()
            if rec_row is None:
                raise KeyError(f"Vault record not found for attachment {aid}: {rid}")
            raw_hosts = json.loads(rec_row["allowed_hosts_json"] or "[]")
            allowed_hosts = sorted(
                {o for o in (canonicalize_origin(str(h)) for h in raw_hosts) if o}
            )
            if not allowed_hosts or norm_target not in allowed_hosts:
                vault.record_audit(
                    rid,
                    "http_proxy_denied",
                    actor,
                    f"Blocked HTTP attachment upload of {aid} to {norm_target} (allowed_hosts={allowed_hosts})",
                )
                raise PermissionError(
                    f"Origin '{norm_target}' is not in allowed_hosts for vault record {rid} "
                    f"(attachment {aid}, allowed={allowed_hosts}; fail-closed)"
                )
            declared_total_bytes += max(0, int(att_row["byte_size"] or 0))
            if declared_total_bytes > MAX_MULTIPART_BODY_BYTES:
                raise ValueError(
                    f"Total multipart upload size exceeds maximum allowed {MAX_MULTIPART_BODY_BYTES} bytes"
                )
            bound_files.append(
                {
                    "field_name": str(field_name).strip(),
                    "attachment_id": aid,
                    "record_id": rid,
                    "att_row": att_row,
                    "rec_row": rec_row,
                }
            )
    return bound_files


def _format_multipart_form_part(b_bytes: bytes, name: str, val: str) -> bytes:
    safe_name = name.replace('"', "_").replace("\r", "").replace("\n", "")
    return (
        b"--"
        + b_bytes
        + b'\r\nContent-Disposition: form-data; name="'
        + safe_name.encode("utf-8")
        + b'"\r\n\r\n'
        + val.encode("utf-8")
        + b"\r\n"
    )


def _format_multipart_file_header(
    b_bytes: bytes,
    field_name: str,
    filename: str,
    mime_type: str,
) -> bytes:
    safe_field = field_name.replace('"', "_").replace("\r", "").replace("\n", "")
    safe_fname = filename.replace('"', "_").replace("\r", "").replace("\n", "") or "attachment.bin"
    safe_mime = (
        (mime_type or "application/octet-stream")
        .split(";", 1)[0]
        .replace("\r", "")
        .replace("\n", "")
        .strip()
        or "application/octet-stream"
    )
    return (
        b"--"
        + b_bytes
        + b'\r\nContent-Disposition: form-data; name="'
        + safe_field.encode("utf-8")
        + b'"; filename="'
        + safe_fname.encode("utf-8")
        + b'"\r\nContent-Type: '
        + safe_mime.encode("ascii", errors="ignore")
        + b"\r\n\r\n"
    )


def _build_multipart_body(
    form_fields: Mapping[str, str],
    files: Sequence[tuple[str, str, str, bytes]],
    *,
    max_files: int | None = None,
    max_body_bytes: int | None = None,
) -> tuple[bytes, str]:
    """Encode a bounded RFC 7578 `multipart/form-data` payload in a single contiguous buffer."""
    eff_max_files = MAX_MULTIPART_FILES if max_files is None else int(max_files)
    eff_max_bytes = MAX_MULTIPART_BODY_BYTES if max_body_bytes is None else int(max_body_bytes)
    if len(files) > eff_max_files:
        raise ValueError(f"Too many multipart file parts ({len(files)} > {eff_max_files} max)")
    boundary = f"----RawMemoryVault{secrets.token_hex(16)}"
    b_bytes = boundary.encode("ascii")
    closing = b"--" + b_bytes + b"--\r\n"

    form_parts = [_format_multipart_form_part(b_bytes, name, val) for name, val in form_fields.items()]
    file_headers = [
        _format_multipart_file_header(b_bytes, field_name, filename, mime_type)
        for field_name, filename, mime_type, _raw in files
    ]
    total_size = (
        sum(len(p) for p in form_parts)
        + sum(len(hdr) + len(raw) + 2 for hdr, (_, _, _, raw) in zip(file_headers, files, strict=True))
        + len(closing)
    )
    if total_size > eff_max_bytes:
        raise ValueError(
            f"Total multipart upload size ({total_size} bytes) exceeds maximum allowed {eff_max_bytes} bytes"
        )

    buf = bytearray()
    for part in form_parts:
        buf.extend(part)
    for hdr, (_, _, _, raw_bytes) in zip(file_headers, files, strict=True):
        buf.extend(hdr)
        buf.extend(raw_bytes)
        buf.extend(b"\r\n")
    buf.extend(closing)
    out = bytes(buf)
    buf.clear()
    return out, f"multipart/form-data; boundary={boundary}"


def check_bindings_allow_origin(
    vault: VaultStore,
    secret_bindings: Mapping[str, str],
    target_origin: str,
    *,
    actor: str = "agent",
) -> list[dict[str, Any]]:
    """Fail-closed check verifying EVERY bound Vault record explicitly allowlists `target_origin`."""
    norm_target = canonicalize_origin(target_origin)
    if not norm_target:
        raise ValueError("Invalid target_origin")

    bound_records: list[dict[str, Any]] = []
    with vault._tx(False) as conn:
        for var_name, spec in secret_bindings.items():
            rid, field_spec = (
                spec.split(":", 1) if ":" in spec else (spec, "")
            )
            rid = rid.strip()
            row = conn.execute(
                "SELECT * FROM vault_records WHERE id=? AND deleted=0",
                (rid,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Vault record not found: {rid}")
            raw_hosts = json.loads(row["allowed_hosts_json"] or "[]")
            allowed_hosts = sorted(
                {o for o in (canonicalize_origin(str(h)) for h in raw_hosts) if o}
            )
            if not allowed_hosts or norm_target not in allowed_hosts:
                vault.record_audit(
                    rid,
                    "http_proxy_denied",
                    actor,
                    f"Blocked HTTP proxy to {norm_target} (allowed_hosts={allowed_hosts})",
                )
                raise PermissionError(
                    f"Origin '{norm_target}' is not in allowed_hosts for vault record {rid} "
                    f"(allowed={allowed_hosts}; fail-closed)"
                )
            bound_records.append(
                {
                    "var_name": var_name,
                    "record_id": rid,
                    "field_spec": field_spec.strip() or None,
                    "row": row,
                }
            )
    return bound_records


def _expand_attachment_redaction_needles(
    attachment_payloads: Sequence[bytes],
    max_scan_bytes: int,
) -> list[str]:
    """Derive bounded redaction needles so server-echoed base64/text fragments of uploaded docs are scrubbed."""
    needles: list[str] = []
    for raw in attachment_payloads:
        if not raw:
            continue
        sample = raw[:max_scan_bytes]
        for b64 in (
            base64.b64encode(sample).decode("ascii"),
            base64.urlsafe_b64encode(sample).decode("ascii"),
        ):
            if len(b64) >= 16:
                needles.append(b64)
                stripped = b64.rstrip("=")
                if len(stripped) >= 16:
                    needles.append(stripped)
                # Catch truncated echoes by adding sliding slices (prefix, middle, suffix)
                if len(b64) > 64:
                    needles.append(b64[:48])
                    mid = len(b64) // 2
                    needles.append(b64[max(0, mid - 24) : mid + 24])
                    needles.append(b64[-48:])
        # Also scrub printable ASCII runs (>= 12 chars) inside small/synthetic payloads if echoed literally
        if len(sample) <= 65536:
            for m in re.finditer(rb"[ -~]{12,128}", sample):
                tok = m.group(0).decode("ascii", errors="ignore")
                if len(tok) >= 12:
                    needles.append(tok)
    return needles


_REDACTION_MARKER = "***VAULT_REDACTED***"
_REDACTION_MARKER_BYTES = _REDACTION_MARKER.encode("utf-8")
_MAX_REDACTION_OVERLAP_BYTES = 4096


def _expand_redaction_needles(
    secrets_by_var: Mapping[str, str],
    rendered_secret_headers: Sequence[str] = (),
) -> list[str]:
    needles: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        if candidate and candidate not in seen:
            seen.add(candidate)
            needles.append(candidate)

    for val in secrets_by_var.values():
        if not val:
            continue
        _add(val)
        if len(val) >= 3:
            encoded = url_quote(val, safe="")
            if encoded != val and len(encoded) >= 4:
                _add(encoded)
        if len(val) >= 4:
            raw_bytes = val.encode("utf-8")
            b64_inputs: list[bytes] = [raw_bytes]
            if len(raw_bytes) >= 6:
                # Cover HTTP Basic Auth headers from `curl -u "$SECRET:"` and `curl -u ":$SECRET"`.
                b64_inputs.append(raw_bytes + b":")
                b64_inputs.append(b":" + raw_bytes)
            for payload_bytes in b64_inputs:
                for b64 in (
                    base64.b64encode(payload_bytes).decode("ascii"),
                    base64.urlsafe_b64encode(payload_bytes).decode("ascii"),
                ):
                    if len(b64) >= 6:
                        _add(b64)
                        stripped = b64.rstrip("=")
                        if len(stripped) >= 6:
                            _add(stripped)
            # Cover arbitrary `username:$SECRET` Basic Auth alignments (Base64 offsets 1 & 2 modulo 3).
            if len(raw_bytes) >= 12:
                for offset in (1, 2):
                    chunk_len = ((len(raw_bytes) - offset) // 3) * 3
                    if chunk_len >= 9:
                        core = raw_bytes[offset : offset + chunk_len]
                        for b64 in (
                            base64.b64encode(core).decode("ascii"),
                            base64.urlsafe_b64encode(core).decode("ascii"),
                        ):
                            if len(b64) >= 12:
                                _add(b64)
    for hval in rendered_secret_headers:
        clean = hval.strip()
        if not clean:
            continue
        _add(clean)
        parts = clean.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() in {"bearer", "basic", "token", "apikey"}:
            tok = parts[1].strip()
            if len(tok) >= 3:
                _add(tok)
    return needles


def _build_redaction_variants(secrets_values: Sequence[str]) -> list[str]:
    """Expand raw needles with URL-encoded and card-formatted variants, sorted longest-first.

    Preserves 3-character non-whitespace secrets (e.g. 3-digit CVVs / short PINs); short
    variants (< 4 chars) are matched with boundary guards in `_find_merged_redaction_spans`
    so unrelated longer numbers/words (e.g. `12345` for CVV `234`) are never corrupted.
    """
    variants: set[str] = set()
    for raw in secrets_values:
        val = str(raw or "")
        if len(val) < 3 or not val.strip():
            continue
        variants.add(val)
        encoded = url_quote(val, safe="")
        if encoded != val and len(encoded) >= 4:
            variants.add(encoded)
        # Also scrub digit-only & 4-digit grouped card number variants (e.g. "4242 4242 4242 9876")
        digits = re.sub(r"\D+", "", val)
        if len(digits) >= 12:
            variants.add(digits)
            groups = [digits[i : i + 4] for i in range(0, len(digits), 4)]
            variants.add(" ".join(groups))
            variants.add("-".join(groups))
    return sorted(variants, key=len, reverse=True)


def _is_ascii_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def _short_variant_boundaries_ok(text: str, pos: int, end: int, variant: str) -> bool:
    """Boundary guard for 3-char secrets so e.g. CVV '234' redacts `cvv=234` / `"234"` without corrupting `12345`."""
    if variant.isascii() and variant.isdigit():
        left_ok = pos == 0 or not _is_ascii_digit(text[pos - 1])
        right_ok = end == len(text) or not _is_ascii_digit(text[end])
        return left_ok and right_ok
    left_ok = (not variant[0].isalnum()) or pos == 0 or not text[pos - 1].isalnum()
    right_ok = (not variant[-1].isalnum()) or end == len(text) or not text[end].isalnum()
    return left_ok and right_ok


def _redaction_overlap_margin(needles: Sequence[str]) -> int:
    """Compute bounded lookahead bytes past `cap` so secrets straddling `cap` are redacted whole."""
    variants = _build_redaction_variants(needles)
    if not variants:
        return 0
    max_utf8_len = max(len(v.encode("utf-8")) for v in variants)
    return min(_MAX_REDACTION_OVERLAP_BYTES, max_utf8_len + 64)


def _truncate_str_utf8_safe(text: str, max_bytes: int) -> str:
    """Return the longest prefix of `text` whose UTF-8 encoding is `<= max_bytes`."""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    cut = max_bytes
    while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
        cut -= 1
    return encoded[:cut].decode("utf-8")


def _trim_incomplete_trailing_utf8(data: bytes, *, min_len: int = 0) -> bytes:
    """Trim an incomplete trailing multi-byte UTF-8 sequence (1..3 bytes) without going below `min_len`."""
    end = len(data)
    floor = max(0, min_len)
    if end <= floor:
        return data
    idx = end - 1
    cont_count = 0
    while idx >= floor and cont_count < 3 and (data[idx] & 0xC0) == 0x80:
        idx -= 1
        cont_count += 1
    if idx < floor:
        return data
    lead = data[idx]
    if (lead & 0x80) == 0:
        return data
    if (lead & 0xE0) == 0xC0:
        expected = 2
    elif (lead & 0xF0) == 0xE0:
        expected = 3
    elif (lead & 0xF8) == 0xF0:
        expected = 4
    else:
        return data
    if (end - idx) < expected:
        return data[:idx]
    return data


def _find_merged_redaction_spans(
    text: str,
    variants: Sequence[str],
    *,
    limit_start: int | None,
    allow_eof_prefix_for_long_variants: bool,
) -> list[tuple[int, int]]:
    if not variants or not text:
        return []
    search_end = len(text) if limit_start is None else min(limit_start, len(text))
    if search_end <= 0:
        return []

    spans: list[tuple[int, int]] = []
    for v in variants:
        v_len = len(v)
        is_short = v_len < 4
        last_s = -1
        last_e = -1
        pos = text.find(v, 0)
        while pos != -1 and pos < search_end:
            end = pos + v_len
            if not is_short or _short_variant_boundaries_ok(text, pos, end, v):
                if last_e > pos:
                    if end > last_e:
                        last_e = end
                else:
                    if last_s != -1:
                        spans.append((last_s, last_e))
                    last_s = pos
                    last_e = end
            pos = text.find(v, pos + 1)
        if last_s != -1:
            spans.append((last_s, last_e))

        # Catch secrets near/above `_MAX_REDACTION_OVERLAP_BYTES` clipped at the lookahead EOF
        # (including 4093..4096B secrets when up to 3 trailing incomplete UTF-8 bytes are trimmed).
        if allow_eof_prefix_for_long_variants and len(v.encode("utf-8")) > _MAX_REDACTION_OVERLAP_BYTES - 4:
            anchor = v[: min(64, v_len)]
            pos = text.find(anchor, 0)
            while pos != -1 and pos < search_end:
                rem = len(text) - pos
                if rem < v_len and text[pos:] == v[:rem]:
                    spans.append((pos, len(text)))
                    break
                pos = text.find(anchor, pos + 1)

    if not spans:
        return []
    spans.sort()
    merged: list[tuple[int, int]] = []
    cur_s, cur_e = spans[0]
    for s, e in spans[1:]:
        if s < cur_e:
            if e > cur_e:
                cur_e = e
        else:
            merged.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    merged.append((cur_s, cur_e))
    return merged


def redact_text_with_needles(text: str, secrets_values: Sequence[str]) -> str:
    """Replace all secret variants in `text` (merged spans; boundary-aware for 3-char secrets)."""
    if not text:
        return text
    variants = _build_redaction_variants(secrets_values)
    if not variants:
        return text
    spans = _find_merged_redaction_spans(
        text,
        variants,
        limit_start=None,
        allow_eof_prefix_for_long_variants=False,
    )
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for s, e in spans:
        if s > cursor:
            parts.append(text[cursor:s])
        parts.append(_REDACTION_MARKER)
        cursor = e
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


def redact_and_truncate_bytes(
    raw_bytes: bytes,
    *,
    cap: int,
    needles: Sequence[str],
) -> tuple[str, bool]:
    """Redact all secret variants BEFORE bounding output to `<= cap` UTF-8 bytes.

    Guarantees:
      - Secrets straddling byte `cap` are matched across `cap + overlap_margin` and NEVER leak a prefix.
      - Secrets starting past `cap` inside the lookahead margin NEVER shift left into returned output
        even when earlier redactions shrink the buffer.
      - Output NEVER exceeds `cap` UTF-8 bytes (or `cap` chars) when truncated, NEVER splits a
        multi-byte UTF-8 codepoint, and NEVER cuts inside `***VAULT_REDACTED***`.
    """
    eff_cap = max(1, int(cap))
    variants = _build_redaction_variants(needles)
    truncated = len(raw_bytes) > eff_cap

    if not truncated:
        decoded = raw_bytes.decode("utf-8", errors="replace")
        if not variants:
            return decoded, False
        spans = _find_merged_redaction_spans(
            decoded,
            variants,
            limit_start=None,
            allow_eof_prefix_for_long_variants=False,
        )
        if not spans:
            return decoded, False
        parts: list[str] = []
        cursor = 0
        for s, e in spans:
            if s > cursor:
                parts.append(decoded[cursor:s])
            parts.append(_REDACTION_MARKER)
            cursor = e
        if cursor < len(decoded):
            parts.append(decoded[cursor:])
        redacted = "".join(parts)
        if len(redacted.encode("utf-8")) <= eff_cap:
            return redacted, False
        # Redaction expansion pushed output above `eff_cap`; assemble within cap cleanly below.
        full_text = decoded
        head_char_limit = len(decoded)
        truncated = True
    else:
        overlap_margin = (
            min(_MAX_REDACTION_OVERLAP_BYTES, max(len(v.encode("utf-8")) for v in variants) + 64)
            if variants
            else 0
        )
        window_limit = eff_cap + overlap_margin
        window_bytes = raw_bytes[:window_limit]
        clipped_at_window = len(raw_bytes) >= window_limit

        split_byte = eff_cap
        # Do not split a multi-byte UTF-8 codepoint at `eff_cap`.
        while (
            split_byte > 0
            and split_byte < len(raw_bytes)
            and (raw_bytes[split_byte] & 0xC0) == 0x80
            and (eff_cap - split_byte) < 4
        ):
            split_byte -= 1

        if clipped_at_window:
            # Trim any incomplete multi-byte UTF-8 sequence cut at `window_limit` so
            # decoding `tail_text` never appends `\ufffd` and breaks EOF prefix matching.
            window_bytes = _trim_incomplete_trailing_utf8(window_bytes, min_len=split_byte)

        head_text = window_bytes[:split_byte].decode("utf-8", errors="replace")
        tail_text = window_bytes[split_byte:].decode("utf-8", errors="replace")
        full_text = head_text + tail_text
        head_char_limit = len(head_text)
        spans = (
            _find_merged_redaction_spans(
                full_text,
                variants,
                limit_start=head_char_limit,
                allow_eof_prefix_for_long_variants=clipped_at_window,
            )
            if variants
            else []
        )

    out_parts: list[str] = []
    out_bytes = 0
    cursor = 0
    for s, e in spans:
        if s >= head_char_limit:
            break
        if s > cursor:
            plain = full_text[cursor:s]
            plain_bytes = len(plain.encode("utf-8"))
            if out_bytes + plain_bytes <= eff_cap:
                out_parts.append(plain)
                out_bytes += plain_bytes
            else:
                piece = _truncate_str_utf8_safe(plain, eff_cap - out_bytes)
                if piece:
                    out_parts.append(piece)
                    out_bytes += len(piece.encode("utf-8"))
                cursor = head_char_limit
                break
        if out_bytes + len(_REDACTION_MARKER_BYTES) <= eff_cap:
            out_parts.append(_REDACTION_MARKER)
            out_bytes += len(_REDACTION_MARKER_BYTES)
        else:
            # Never emit a half-cut redaction marker at the trailing edge.
            cursor = head_char_limit
            break
        cursor = e
        if cursor >= head_char_limit:
            break

    if cursor < head_char_limit and out_bytes < eff_cap:
        rem_plain = full_text[cursor:head_char_limit]
        rem_bytes = len(rem_plain.encode("utf-8"))
        if out_bytes + rem_bytes <= eff_cap:
            out_parts.append(rem_plain)
            out_bytes += rem_bytes
        else:
            piece = _truncate_str_utf8_safe(rem_plain, eff_cap - out_bytes)
            if piece:
                out_parts.append(piece)
                out_bytes += len(piece.encode("utf-8"))

    return "".join(out_parts), truncated


def execute_allowlisted_http_request(
    vault: VaultStore,
    passphrase: str,
    *,
    method: str = "GET",
    url: str,
    headers: Mapping[str, str] | None = None,
    body: str | None = None,
    secret_bindings: Mapping[str, str] | None = None,
    file_fields: Mapping[str, str] | None = None,
    form_fields: Mapping[str, str] | None = None,
    timeout_seconds: float = 20.0,
    max_response_bytes: int = 256 * 1024,
    allow_insecure_http: bool = False,
    allow_private_network: bool = False,
    transport: HttpTransport | None = None,
    actor: str = "agent",
) -> dict[str, Any]:
    """Execute an HTTPS request with in-memory secret/attachment injection, host allowlist, and output redaction."""
    from .store import redact_secrets

    bindings = dict(secret_bindings or {})
    clean_file_fields = {
        str(k).strip(): str(v).strip()
        for k, v in (file_fields or {}).items()
        if str(k).strip()
    }
    clean_form_fields = {
        str(k).strip(): str(v)
        for k, v in (form_fields or {}).items()
        if str(k).strip()
    }

    key = vault.unlock_key(passphrase)
    target = validate_proxy_target(
        url,
        method=method,
        allow_insecure_http=allow_insecure_http,
        allow_private_network=allow_private_network,
    )
    validate_http_templates(
        url=url,
        headers=headers,
        body=body,
        secret_bindings=bindings,
        file_fields=clean_file_fields,
        form_fields=clean_form_fields,
    )
    bound_items = (
        check_bindings_allow_origin(
            vault,
            bindings,
            target["target_origin"],
            actor=actor,
        )
        if bindings
        else []
    )
    bound_files = (
        check_attachments_allow_origin(
            vault,
            clean_file_fields,
            target["target_origin"],
            actor=actor,
        )
        if clean_file_fields
        else []
    )

    secrets_by_var: dict[str, str] = {}
    for item in bound_items:
        row = item["row"]
        aad = f"{row['id']}:{row['kind']}:v{row['version']}"
        payload = decrypt_payload(
            key,
            base64.b64decode(row["nonce_b64"].encode("ascii")),
            base64.b64decode(row["ciphertext_b64"].encode("ascii")),
            aad=aad,
        )
        _, _, secret_str = resolve_record_field_value(
            str(row["kind"]),
            payload,
            item["field_spec"],
        )
        if _has_ctl_chars(secret_str) or "\r" in secret_str or "\n" in secret_str:
            raise ValueError(f"Secret value for {item['var_name']} contains unsafe control characters")
        secrets_by_var[str(item["var_name"])] = secret_str

    def _sub(text: str, *, url_encode: bool = False) -> str:
        def _repl(match: re.Match[str]) -> str:
            var = match.group(1).strip()
            val = secrets_by_var[var]
            return url_quote(val, safe="") if url_encode else val

        return _VALID_PLACEHOLDER_RE.sub(_repl, text)

    rendered_url = _sub(target["url"], url_encode=True)
    if canonicalize_origin(rendered_url) != target["target_origin"]:
        raise PermissionError("Rendered proxy URL altered target origin (fail-closed)")

    rendered_headers: dict[str, str] = {}
    secret_header_values: list[str] = []
    for hk, hv in (headers or {}).items():
        hk_str = str(hk)
        if _is_blocked_request_header(hk_str):
            raise PermissionError(f"Blocked forbidden HTTP request header {hk_str!r} (fail-closed)")
        hv_str = str(hv)
        has_var = bool(_VALID_PLACEHOLDER_RE.search(hv_str))
        rendered_val = _sub(hv_str, url_encode=False)
        if _has_ctl_chars(rendered_val) or "\r" in rendered_val or "\n" in rendered_val:
            raise ValueError(f"Rendered header {hk!r} contains unsafe control characters")
        rendered_headers[hk_str] = rendered_val
        if has_var:
            secret_header_values.append(rendered_val)

    timeout = max(1.0, min(float(timeout_seconds), 60.0))
    cap = max(1024, min(int(max_response_bytes), 1024 * 1024))

    body_bytes: bytes | bytearray | None = None
    body_buf: bytearray | None = None
    uploaded_attachments: list[dict[str, Any]] = []
    attachment_needles: list[str] = []
    if bound_files:
        if len(bound_files) > MAX_MULTIPART_FILES:
            raise ValueError(
                f"Too many multipart file fields ({len(bound_files)} > {MAX_MULTIPART_FILES} max)"
            )
        rendered_form: dict[str, str] = {
            fk: _sub(fv, url_encode=False) for fk, fv in clean_form_fields.items()
        }
        if body is not None and not rendered_form:
            rendered_body_str = _sub(str(body), url_encode=False)
            if rendered_body_str.strip():
                rendered_form["payload"] = rendered_body_str

        boundary = f"----RawMemoryVault{secrets.token_hex(16)}"
        b_bytes = boundary.encode("ascii")
        closing = b"--" + b_bytes + b"--\r\n"

        # Pre-flight size check BEFORE reading or decrypting any attachment blobs from disk.
        form_parts = [
            _format_multipart_form_part(b_bytes, fk, fv) for fk, fv in rendered_form.items()
        ]
        estimated_total = sum(len(p) for p in form_parts) + len(closing)
        for bf in bound_files:
            att_row = bf["att_row"]
            est_hdr = _format_multipart_file_header(
                b_bytes,
                bf["field_name"],
                str(att_row["filename"]),
                str(att_row["mime_type"]),
            )
            estimated_total += len(est_hdr) + max(0, int(att_row["byte_size"] or 0)) + 2
            if estimated_total > MAX_MULTIPART_BODY_BYTES:
                raise ValueError(
                    f"Total multipart upload size ({estimated_total} bytes) exceeds maximum allowed "
                    f"{MAX_MULTIPART_BODY_BYTES} bytes"
                )

        # Assemble directly into a single bytearray, extracting bounded redaction needles and
        # immediately dropping each decrypted attachment buffer to avoid 3-4x RAM amplification.
        body_buf = bytearray()
        try:
            for part in form_parts:
                body_buf.extend(part)
            form_parts.clear()

            for bf in bound_files:
                att_meta, att_raw = vault.get_attachment_bytes(
                    passphrase,
                    bf["attachment_id"],
                    actor=f"{actor}->http_proxy",
                )
                try:
                    file_hdr = _format_multipart_file_header(
                        b_bytes,
                        bf["field_name"],
                        str(att_meta["filename"]),
                        str(att_meta["mime_type"]),
                    )
                    projected = len(body_buf) + len(file_hdr) + len(att_raw) + 2 + len(closing)
                    if projected > MAX_MULTIPART_BODY_BYTES:
                        raise ValueError(
                            f"Total multipart upload size ({projected} bytes) exceeds maximum allowed "
                            f"{MAX_MULTIPART_BODY_BYTES} bytes"
                        )
                    attachment_needles.extend(_expand_attachment_redaction_needles((att_raw,), cap))
                    body_buf.extend(file_hdr)
                    body_buf.extend(att_raw)
                    body_buf.extend(b"\r\n")
                    uploaded_attachments.append(
                        {
                            "field_name": bf["field_name"],
                            "attachment_id": bf["attachment_id"],
                            "record_id": bf["record_id"],
                            "slot": att_meta.get("slot", "custom"),
                            "label": att_meta.get("label", ""),
                            "filename": att_meta["filename"],
                            "mime_type": att_meta["mime_type"],
                            "byte_size": len(att_raw),
                        }
                    )
                finally:
                    del att_raw

            body_buf.extend(closing)
        except BaseException:
            body_buf.clear()
            raise

        body_bytes = body_buf
        for existing_k in [k for k in rendered_headers if k.lower() == "content-type"]:
            rendered_headers.pop(existing_k, None)
        rendered_headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif body is not None:
        body_bytes = _sub(str(body), url_encode=False).encode("utf-8")

    needles = _expand_redaction_needles(secrets_by_var, secret_header_values)
    if attachment_needles:
        needles.extend(attachment_needles)
    overlap_margin = _redaction_overlap_margin(needles)
    read_limit = cap + overlap_margin + 1

    pinned_ips: list[str] = []
    if transport is None:
        try:
            if allow_private_network:
                pinned_ips = _resolve_hostname_allow_private(target["hostname"], int(target["port"]))
            else:
                pinned_ips = _verify_public_hostname(target["hostname"], int(target["port"]))
        except BaseException:
            if body_buf is not None:
                body_buf.clear()
            raise

    status_code = 0
    raw_resp_headers: dict[str, str] = {}
    raw_resp_bytes = b""
    redirect_blocked = False

    if transport is not None:
        transport_body: bytes | None
        if body_buf is not None:
            transport_body = bytes(body_buf)
            body_buf.clear()
            body_bytes = None
        else:
            transport_body = bytes(body_bytes) if body_bytes is not None else None
        try:
            status_code, hdrs_map, raw_resp_bytes = transport(
                target["method"],
                rendered_url,
                rendered_headers,
                transport_body,
                timeout,
            )
            raw_resp_headers = {str(k): str(v) for k, v in hdrs_map.items()}
            redirect_blocked = 300 <= int(status_code) < 400
        except Exception as exc:
            safe_err = redact_secrets(str(exc), needles)
            raise RuntimeError(f"Controlled HTTP proxy transport error: {safe_err}") from None
    else:
        parsed_rendered = urlsplit(rendered_url)
        req_target = parsed_rendered.path or "/"
        if parsed_rendered.query:
            req_target = f"{req_target}?{parsed_rendered.query}"
        last_exc: Exception | None = None
        connected_ok = False
        try:
            for pinned_ip in pinned_ips:
                conn: http.client.HTTPConnection
                if target["scheme"] == "https":
                    conn = _PinnedHTTPSConnection(
                        target["hostname"],
                        int(target["port"]),
                        pinned_ip=pinned_ip,
                        timeout=timeout,
                    )
                else:
                    conn = _PinnedHTTPConnection(
                        target["hostname"],
                        int(target["port"]),
                        pinned_ip=pinned_ip,
                        timeout=timeout,
                    )
                try:
                    conn.request(
                        target["method"],
                        req_target,
                        body=body_bytes,
                        headers=rendered_headers,
                    )
                    resp = conn.getresponse()
                    status_code = int(resp.status)
                    redirect_blocked = 300 <= status_code < 400
                    raw_resp_headers = {str(k): str(v) for k, v in resp.getheaders()}
                    raw_resp_bytes = resp.read(read_limit)
                    connected_ok = True
                    break
                except (http.client.HTTPException, ssl.SSLError, OSError, TimeoutError) as exc:
                    last_exc = exc
                    if isinstance(exc, ssl.SSLError):
                        break
                finally:
                    with suppress(Exception):
                        conn.close()
        finally:
            if body_buf is not None:
                body_buf.clear()
        if not connected_ok:
            safe_err = redact_secrets(str(last_exc or "connection failed"), needles)
            raise RuntimeError(f"Controlled HTTP proxy request failed: {safe_err}") from None

    redacted_body, truncated = redact_and_truncate_bytes(
        raw_resp_bytes,
        cap=cap,
        needles=needles,
    )
    redacted_headers = {
        str(k): redact_secrets(str(v), needles)
        for k, v in raw_resp_headers.items()
    }
    safe_url = redact_secrets(rendered_url, needles)

    now = now_ms()
    with vault._tx(True) as conn:
        for item in bound_items:
            vault._audit(
                conn,
                item["record_id"],
                "http_proxy_request",
                actor,
                f"{target['method']} {target['target_origin']} -> HTTP {status_code} (redirect_blocked={redirect_blocked})",
                now,
            )
        for bf in bound_files:
            vault._audit(
                conn,
                bf["record_id"],
                "http_proxy_attachment_upload",
                actor,
                f"Uploaded encrypted attachment {bf['attachment_id']} ({bf['field_name']}) to {target['target_origin']} -> HTTP {status_code}",
                now,
            )

    out: dict[str, Any] = {
        "ok": 200 <= int(status_code) < 300,
        "status_code": int(status_code),
        "method": target["method"],
        "target_origin": target["target_origin"],
        "url": safe_url,
        "headers": redacted_headers,
        "body": redacted_body,
        "body_truncated": truncated,
        "redirect_blocked": redirect_blocked,
        "secrets_redacted": True,
        "content_is_untrusted_data": True,
    }
    if uploaded_attachments:
        out["uploaded_attachments"] = uploaded_attachments
    return out
