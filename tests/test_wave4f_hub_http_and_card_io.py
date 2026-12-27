"""Wave 4F-3 regression & adversarial security tests: Hub LLM HTTP & Knowledge Card I/O hardening.

Covers all hardened surfaces across `knowledge_cards.py` and `voice_fast_path.py`:
1. `context_hub.knowledge_cards._invoke_openai_compat_json`:
   - Strict URL validation (rejects non-HTTPS remote, file://, ftp://, prefix-spoofed localhost,
     userinfo, query/fragment, control chars, invalid/zero ports, CRLF/NUL tokens).
   - `_NoModelRedirect` blocks 302/307 redirects so `Authorization: Bearer` tokens never leak.
   - Loopback requests bypass environment HTTP proxies (`ProxyHandler({})`).
   - Bounded HTTP response reading (Content-Length + unframed stream early abort + exact N vs N+1).
2. `context_hub.voice_fast_path._invoke_openai_compat_voice` & run artifact I/O:
   - Strict URL validation, token control-char rejection, and `allow_local_only` loopback gate.
   - `_NoModelRedirect` blocks 302/307 redirects protecting Bearer credentials.
   - Loopback proxy bypass (`ProxyHandler({})`).
   - Bounded HTTP response reading AND bounded `HTTPError` body reading with `exc.close()` and redaction.
   - Symlink / FIFO / non-regular rejection for `dream_runs`, `run_dir`, `brief.md`, and runner logs.
3. `context_hub.knowledge_cards.get_card`, `_read_safe_archive_markdown_preview`, and siblings:
   - Strict containment (`is_relative_to(archive_root.resolve())`), rejecting `..`, absolute paths,
     NUL bytes, backslashes, hidden segments, non-Markdown extensions, symlinked dirs/files/archive_subdir,
     FIFOs (non-blocking `O_NONBLOCK` + `S_ISREG`), and directories masquerading as `.md`.
   - Bounded `dir_fd` + `O_NOFOLLOW | O_NONBLOCK` preview read (never slurping huge files into RAM)
     with clean multi-byte UTF-8 boundary handling (zero spurious U+FFFD).
   - Sibling hardening: `.git` `gitdir:` file redirect rejection in `_git_commit_archive`,
     symlinked `knowledge_config.json` refusal in `save_knowledge_config`, and non-regular target
     rejection in `_write_markdown_archive`.

Zero static secret literals: all test tokens are assembled dynamically at runtime.
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import socketserver
import stat
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub import dream_runner, knowledge_cards, voice_fast_path
from context_hub.knowledge_cards import (
    KnowledgeCardStore,
    _is_valid_openai_base_url,
    _read_safe_archive_markdown_preview,
    _resolve_safe_archive_dir,
    _resolve_safe_archive_markdown_path,
    save_knowledge_config,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _runtime_token(tag: str) -> str:
    """Assemble synthetic bearer/API tokens at runtime (zero static secret literals)."""
    return "_".join(("rm", "wave4f", "test", tag, "0001"))


def _runtime_openai_key(tag: str = "W4FVoice") -> str:
    """Assemble synthetic sk-proj-* shaped token at runtime to test redaction."""
    return "-".join(("sk", "proj", tag + ("X" * 28)))


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _LocalTestServer:
    """Ephemeral loopback HTTP server for redirect, proxy-bypass, and size-cap tests."""

    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self._handler_cls = handler_cls
        self._server: _ThreadedHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _LocalTestServer:
        self._server = _ThreadedHTTPServer(("127.0.0.1", 0), self._handler_cls)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __exit__(self, *_a: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class _CountingByteStream:
    """In-memory byte stream tracking exact bytes ever read and close state."""

    def __init__(self, payload: bytes, *, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(payload)
        self.headers = headers or {}
        self.bytes_read = 0
        self.closed = False

    def __enter__(self) -> _CountingByteStream:
        return self

    def __exit__(self, *_a: Any) -> None:
        self.close()

    def read(self, size: int = -1) -> bytes:
        chunk = self._buf.read(size)
        self.bytes_read += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True
        self._buf.close()


def _auto_voice_event(
    *,
    source_id: str,
    t_start: int,
    title: str = "Voice Test",
    body_text: str = "Let's finalize the bounded HTTP cap today. Agreed, cap both success and error responses.",
) -> RawEventIn:
    return RawEventIn(
        source="voice",
        kind="transcript_segment",
        t_start=t_start,
        t_end=t_start + 45_000,
        actor="self",
        content={
            "title": title,
            "text": body_text,
            "spans": [
                {"speaker_slot": 1, "start": 1.0, "end": 12.0, "text": "Let's finalize the bounded HTTP cap today."},
                {"speaker_slot": 2, "start": 13.0, "end": 26.0, "text": "Agreed, cap both success and error responses."},
            ],
        },
        context={
            "session_id": f"sess-{source_id}",
            "capture_mode": "always_on",
            "duration_seconds": 45.0,
            "speech_ratio": 0.72,
            "time_zone": "UTC",
        },
        provenance=Provenance(connector="watch_audio", source_id=source_id),
        privacy=Privacy(tier="shareable"),
    )


def _kc_voice_event(
    *,
    source_id: str,
    t_start: int,
    title: str = "Voice Test",
    body_text: str = "Verify bounded HTTP reads and safe knowledge card archive previews.",
) -> RawEventIn:
    return RawEventIn(
        source="voice",
        kind="transcript",
        t_start=t_start,
        t_end=t_start + 60_000,
        actor="self",
        content={"title": title, "text": body_text},
        context={},
        provenance=Provenance(connector="watch_audio", source_id=source_id),
        privacy=Privacy(tier="shareable"),
    )


_INVALID_OPENAI_BASE_URLS: tuple[str, ...] = (
    "",
    "   ",
    "file:///etc/passwd",
    "ftp://api.openai.com/v1",
    "gopher://127.0.0.1:6379/",
    "http://api.openai.com/v1",
    "http://169.254.169.254/latest/meta-data",
    "http://metadata.google.internal/computeMetadata/v1",
    "http://localhost.evil.com/v1",
    "http://127.0.0.1.nip.io/v1",
    "http://localhost@evil.com/v1",
    "http://user:pass@127.0.0.1:8080/v1",
    "https://user:pass@api.openai.com/v1",
    "https://api.openai.com/v1?foo=bar",
    "https://api.openai.com/v1#frag",
    "http://127.0.0.1:8080/v1?foo=bar",
    "http://127.0.0.1:8080/v1#frag",
    "https://api.openai.com/v1\r\nX-Inject: 1",
    "https://api.openai.com/v1\x00",
    "http://127.0.0.1:8080/v1\x01",
    "https://api.openai.com/v1\\evil",
    "https://",
    "https:///v1",
    "https://api.openai.com:0/v1",
    "http://127.0.0.1:0/v1",
    "https://api.openai.com:99999/v1",
    "https://api.openai.com /v1",
)


# ---------------------------------------------------------------------------
# 1. knowledge_cards._invoke_openai_compat_json: URL, redirect, proxy & size cap
# ---------------------------------------------------------------------------


def test_knowledge_cards_openai_url_validation_blocks_bad_schemes_userinfo_query_and_crlf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_kc_url"
    kstore = KnowledgeCardStore(hub_dir)
    env_var = "RM_W4F_KC_KEY"
    monkeypatch.setenv(env_var, _runtime_token("kc_url"))

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: pytest.fail("knowledge_cards must never call raw urllib.request.urlopen"),
    )
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_a, **_kw: pytest.fail("invalid URL must be rejected before build_opener"),
    )

    for bad_url in _INVALID_OPENAI_BASE_URLS:
        assert _is_valid_openai_base_url(bad_url) is False, f"Should reject {bad_url!r}"
        cfg = {"openai_compat": {"base_url": bad_url, "model": "gpt-test", "api_key_env": env_var}}
        obj, kind, dt = kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg)
        assert (obj, kind, dt) == (None, "", 0), f"Unexpected result for {bad_url!r}: {(obj, kind, dt)}"

    # Valid remote HTTPS and loopback URLs pass URL validator
    for ok_url in (
        "https://api.openai.com/v1",
        "https://custom.llm.internal:8443/v1",
        "http://127.0.0.1:11434/v1",
        "http://localhost:11434/v1",
        "http://[::1]:11434/v1",
        "https://127.0.0.1:8443/v1",
    ):
        assert _is_valid_openai_base_url(ok_url) is True, f"Should allow {ok_url!r}"

    # CRLF/LF/CR in API key env var is rejected before making any HTTP call
    for bad_tok in ("tok\r\nX-Inject: 1", "tok\nnext", "tok\rcarriage"):
        monkeypatch.setenv(env_var, bad_tok)
        cfg = {"openai_compat": {"base_url": "https://api.openai.com/v1", "model": "gpt-test", "api_key_env": env_var}}
        assert kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg) == (None, "", 0)

    # allow_local_only=True blocks remote HTTPS endpoints with privacy_blocked
    monkeypatch.setenv(env_var, _runtime_token("kc_priv"))
    remote_cfg = {"openai_compat": {"base_url": "https://api.openai.com/v1", "model": "gpt-test", "api_key_env": env_var}}
    assert kstore._invoke_openai_compat_json("prompt", dream_cfg=remote_cfg, allow_local_only=True) == (
        None,
        "privacy_blocked",
        0,
    )


def test_knowledge_cards_openai_blocks_redirects_bypasses_loopback_proxy_and_caps_response_size(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_kc_http"
    kstore = KnowledgeCardStore(hub_dir)
    env_var = "RM_W4F_KC_BEARER"
    api_token = _runtime_token("kc_bearer")
    monkeypatch.setenv(env_var, api_token)

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: pytest.fail("knowledge_cards must never call raw urllib.request.urlopen"),
    )

    mode = {"kind": "ok"}
    seen: list[tuple[str, str | None]] = []

    class _KCHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            seen.append((self.path, self.headers.get("Authorization")))
            if mode["kind"] == "redirect_302":
                self.send_response(302)
                self.send_header("Location", "/steal-kc-bearer")
                self.end_headers()
                return
            if mode["kind"] == "redirect_307_file":
                self.send_response(307)
                self.send_header("Location", "file:///etc/passwd")
                self.end_headers()
                return
            if mode["kind"] == "oversized_cl":
                body = b'{"choices":[{"message":{"content":"' + (b"A" * 16_384) + b'"}}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if mode["kind"] == "oversized_stream":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(b'{"choices":[{"message":{"content":"' + (b"S" * 16_384) + b'"}}]}')
                return
            if mode["kind"] == "http_500":
                body = b"INTERNAL:" + (b"E" * 16_384)
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps(
                {"choices": [{"message": {"content": json.dumps({"worthy": True, "title": "Safe Card", "items": []})}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    trap_hits: list[str] = []

    class _TrapProxy(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            trap_hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    monkeypatch.setattr(knowledge_cards, "MAX_MODEL_HTTP_RESPONSE_BYTES", 2048)

    with _LocalTestServer(_KCHandler) as srv, _LocalTestServer(_TrapProxy) as trap_proxy:
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": trap_proxy.base_url})
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _h: False)

        cfg = {
            "openai_compat": {
                "base_url": f"{srv.base_url}/v1",
                "model": "local-test",
                "api_key_env": env_var,
            }
        }

        # 1. Valid loopback response succeeds while bypassing proxy
        mode["kind"] = "ok"
        obj, kind, dt = kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg, timeout_seconds=5)
        assert obj == {"worthy": True, "title": "Safe Card", "items": []}
        assert kind == "openai_compat"
        assert dt >= 0
        assert trap_hits == []

        # 2. 302 and 307 redirects are blocked; /steal-kc-bearer NEVER receives Authorization
        for redir_kind in ("redirect_302", "redirect_307_file"):
            seen.clear()
            mode["kind"] = redir_kind
            assert kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg, timeout_seconds=5) == (None, "", 0)
            assert seen == [("/v1/chat/completions", f"Bearer {api_token}")]

        # 3. Oversized Content-Length and unframed stream both fail closed
        for oversize_kind in ("oversized_cl", "oversized_stream"):
            mode["kind"] = oversize_kind
            assert kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg, timeout_seconds=5) == (None, "", 0)

        # 4. HTTP 500 fails closed cleanly
        mode["kind"] = "http_500"
        assert kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg, timeout_seconds=5) == (None, "", 0)

    # 5. Counting stream proves early abort (never reads full 200 KiB payload) and exact N vs N+1 boundary
    exact_payload = json.dumps(
        {"choices": [{"message": {"content": json.dumps({"worthy": True, "ok": 1})}}]}
    ).encode("utf-8")
    monkeypatch.setattr(knowledge_cards, "MAX_MODEL_HTTP_RESPONSE_BYTES", len(exact_payload))
    exact_stream = _CountingByteStream(exact_payload)
    monkeypatch.setattr(knowledge_cards, "_open_model_request", lambda req, timeout=5.0: exact_stream)
    cfg_mock = {"openai_compat": {"base_url": "https://api.openai.com/v1", "model": "gpt-test", "api_key_env": env_var}}
    obj_exact, kind_exact, _ = kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg_mock)
    assert obj_exact == {"worthy": True, "ok": 1} and kind_exact == "openai_compat"
    assert exact_stream.closed is True

    over_by_one = _CountingByteStream(exact_payload + b" ")
    monkeypatch.setattr(knowledge_cards, "_open_model_request", lambda req, timeout=5.0: over_by_one)
    assert kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg_mock) == (None, "", 0)
    assert over_by_one.bytes_read == len(exact_payload) + 1
    assert over_by_one.closed is True

    huge_stream = _CountingByteStream(b'{"choices":[{"message":{"content":"' + (b"X" * 200_000) + b'"}}]}')
    monkeypatch.setattr(knowledge_cards, "MAX_MODEL_HTTP_RESPONSE_BYTES", 512)
    monkeypatch.setattr(knowledge_cards, "_open_model_request", lambda req, timeout=5.0: huge_stream)
    assert kstore._invoke_openai_compat_json("prompt", dream_cfg=cfg_mock) == (None, "", 0)
    assert huge_stream.bytes_read <= 513
    assert huge_stream.closed is True


# ---------------------------------------------------------------------------
# 2. voice_fast_path._invoke_openai_compat_voice & run artifact hardening
# ---------------------------------------------------------------------------


def _make_voice_brief(store: HubStore) -> dict[str, Any]:
    now = now_ms()
    ev = store.ingest_event(_auto_voice_event(source_id="vfp_http_1", t_start=now - 30 * 60_000))
    ev_id = str(ev["event"]["id"])
    return {
        "prompt_text": "curate this voice clip",
        "valid_evidence_ids": [ev_id],
        "meeting_event_ids": [],
        "evidence_revisions": {ev_id: 1},
        "episodes_packed": [],
    }


def test_voice_fast_path_openai_url_validation_blocks_bad_schemes_and_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = HubStore(tmp_path / "hub_vfp_url")
    run_dir = tmp_path / "run_vfp_url"
    run_dir.mkdir()
    env_var = "RM_W4F_VFP_KEY"
    monkeypatch.setenv(env_var, _runtime_token("vfp_url"))

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: pytest.fail("voice_fast_path must never call raw urllib.request.urlopen"),
    )
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_a, **_kw: pytest.fail("invalid URL must be rejected before build_opener"),
    )

    try:
        brief = _make_voice_brief(store)
        for bad_url in _INVALID_OPENAI_BASE_URLS:
            assert voice_fast_path._is_valid_openai_base_url(bad_url) is False
            cfg = {"openai_compat": {"base_url": bad_url, "model": "gpt-test", "api_key_env": env_var}}
            parsed, code, _msg, _mdl, _usg = voice_fast_path._invoke_openai_compat_voice(
                store, cfg=cfg, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
            )
            expected_code = "runner_missing" if not bad_url.strip() else "invalid_config"
            assert parsed is None and code == expected_code, f"For {bad_url!r} got code={code!r}"

        # CRLF/LF/CR in API key env var rejected as invalid_config before network I/O
        for bad_tok in ("tok\r\nX-Bad: 1", "tok\nline2", "tok\rcarriage"):
            monkeypatch.setenv(env_var, bad_tok)
            cfg = {"openai_compat": {"base_url": "https://api.openai.com/v1", "model": "gpt-test", "api_key_env": env_var}}
            parsed, code, _msg, _mdl, _usg = voice_fast_path._invoke_openai_compat_voice(
                store, cfg=cfg, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
            )
            assert parsed is None and code == "invalid_config"

        # allow_local_only=True rejects valid remote HTTPS with privacy_blocked
        monkeypatch.setenv(env_var, _runtime_token("vfp_priv"))
        cfg_priv = {
            "allow_local_only": True,
            "openai_compat": {"base_url": "https://api.openai.com/v1", "model": "gpt-test", "api_key_env": env_var},
        }
        parsed, code, _msg, _mdl, _usg = voice_fast_path._invoke_openai_compat_voice(
            store, cfg=cfg_priv, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
        )
        assert parsed is None and code == "privacy_blocked"
    finally:
        store.close()


def test_voice_fast_path_openai_blocks_redirects_bypasses_loopback_proxy_and_caps_body_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = HubStore(tmp_path / "hub_vfp_http")
    run_dir = tmp_path / "run_vfp_http"
    run_dir.mkdir()
    env_var = "RM_W4F_VFP_BEARER"
    api_token = _runtime_openai_key("VfpBearer")
    monkeypatch.setenv(env_var, api_token)

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: pytest.fail("voice_fast_path must never call raw urllib.request.urlopen"),
    )

    mode = {"kind": "ok"}
    seen: list[tuple[str, str | None]] = []

    class _VfpHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            seen.append((self.path, self.headers.get("Authorization")))
            if mode["kind"] == "redirect_302":
                self.send_response(302)
                self.send_header("Location", "/steal-vfp-bearer")
                self.end_headers()
                return
            if mode["kind"] == "redirect_307_file":
                self.send_response(307)
                self.send_header("Location", "file:///etc/passwd")
                self.end_headers()
                return
            if mode["kind"] == "oversized_cl":
                body = b'{"choices":[{"message":{"content":"' + (b"V" * 16_384) + b'"}}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if mode["kind"] == "oversized_stream":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(b'{"choices":[{"message":{"content":"' + (b"U" * 16_384) + b'"}}]}')
                return
            if mode["kind"] == "huge_500_secret":
                body = f"AUTH_ECHO={api_token} ".encode() + (b"E" * 32_768)
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps(
                {
                    "usage": {"prompt_tokens": 12, "completion_tokens": 7},
                    "choices": [{"message": {"content": json.dumps({"summary": "ok", "audio_attributions": []})}}],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    trap_hits: list[str] = []

    class _TrapProxy(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            trap_hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    monkeypatch.setattr(voice_fast_path, "MAX_MODEL_HTTP_RESPONSE_BYTES", 2048)
    monkeypatch.setattr(voice_fast_path, "MAX_MODEL_HTTP_ERROR_BYTES", 512)

    try:
        brief = _make_voice_brief(store)
        with _LocalTestServer(_VfpHandler) as srv, _LocalTestServer(_TrapProxy) as trap_proxy:
            monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": trap_proxy.base_url})
            monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _h: False)

            cfg = {
                "openai_compat": {
                    "base_url": f"{srv.base_url}/v1",
                    "model": "local-voice-model",
                    "api_key_env": env_var,
                }
            }

            # 1. Valid loopback response succeeds while bypassing proxy and writes 0o600 log
            mode["kind"] = "ok"
            parsed, code, msg, mdl, usage = voice_fast_path._invoke_openai_compat_voice(
                store, cfg=cfg, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
            )
            assert parsed == {"summary": "ok", "audio_attributions": []}
            assert code == "" and msg == "" and mdl == "local-voice-model"
            assert usage == {"input_tokens": 12, "output_tokens": 7, "thinking_tokens": 0}
            assert trap_hits == []
            log_path = run_dir / "runner_openai_compat.log"
            assert stat.S_IMODE(log_path.stat().st_mode) == 0o600

            # 2. 302 and 307 redirects are blocked; /steal-vfp-bearer NEVER receives Authorization
            for redir_kind, expected_http in (("redirect_302", "302"), ("redirect_307_file", "307")):
                seen.clear()
                mode["kind"] = redir_kind
                parsed_r, code_r, msg_r, _mdl_r, _usg_r = voice_fast_path._invoke_openai_compat_voice(
                    store, cfg=cfg, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
                )
                assert parsed_r is None and code_r == "failed"
                assert expected_http in msg_r
                assert seen == [("/v1/chat/completions", f"Bearer {api_token}")]

            # 3. Oversized Content-Length and unframed stream fail closed cleanly
            for oversize_kind in ("oversized_cl", "oversized_stream"):
                mode["kind"] = oversize_kind
                parsed_o, code_o, msg_o, _mdl_o, _usg_o = voice_fast_path._invoke_openai_compat_voice(
                    store, cfg=cfg, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
                )
                assert parsed_o is None and code_o == "failed"
                assert "maximum size" in msg_o

            # 4. Huge HTTP 500 error body is capped to MAX_MODEL_HTTP_ERROR_BYTES AND secrets redacted
            mode["kind"] = "huge_500_secret"
            parsed_e, code_e, msg_e, _mdl_e, _usg_e = voice_fast_path._invoke_openai_compat_voice(
                store, cfg=cfg, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
            )
            assert parsed_e is None and code_e == "failed"
            assert "500" in msg_e
            assert api_token not in msg_e
            log_text = log_path.read_text(encoding="utf-8")
            assert len(log_text) <= 512
            assert api_token not in log_text

        # 5. Counting stream checks early abort on both 200 body & HTTPError body + exact N vs N+1 boundary
        exact_payload = json.dumps(
            {"choices": [{"message": {"content": json.dumps({"summary": "exact", "audio_attributions": []})}}]}
        ).encode("utf-8")
        monkeypatch.setattr(voice_fast_path, "MAX_MODEL_HTTP_RESPONSE_BYTES", len(exact_payload))
        exact_stream = _CountingByteStream(exact_payload)
        monkeypatch.setattr(voice_fast_path, "_open_model_request", lambda req, timeout=5.0: exact_stream)
        cfg_mock = {
            "openai_compat": {"base_url": "https://api.openai.com/v1", "model": "m", "api_key_env": env_var}
        }
        p_ok, c_ok, _, _, _ = voice_fast_path._invoke_openai_compat_voice(
            store, cfg=cfg_mock, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
        )
        assert p_ok == {"summary": "exact", "audio_attributions": []} and c_ok == ""
        assert exact_stream.closed is True

        over_one = _CountingByteStream(exact_payload + b" ")
        monkeypatch.setattr(voice_fast_path, "_open_model_request", lambda req, timeout=5.0: over_one)
        p_over, c_over, m_over, _, _ = voice_fast_path._invoke_openai_compat_voice(
            store, cfg=cfg_mock, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
        )
        assert p_over is None and c_over == "failed" and "maximum size" in m_over
        assert over_one.bytes_read == len(exact_payload) + 1
        assert over_one.closed is True

        huge_body = _CountingByteStream(b'{"choices":[{"message":{"content":"' + (b"Z" * 200_000) + b'"}}]}')
        monkeypatch.setattr(voice_fast_path, "MAX_MODEL_HTTP_RESPONSE_BYTES", 512)
        monkeypatch.setattr(voice_fast_path, "_open_model_request", lambda req, timeout=5.0: huge_body)
        p_big, c_big, _, _, _ = voice_fast_path._invoke_openai_compat_voice(
            store, cfg=cfg_mock, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
        )
        assert p_big is None and c_big == "failed"
        assert huge_body.bytes_read <= 513
        assert huge_body.closed is True

        err_stream = _CountingByteStream(b"ERR:" + (b"Q" * 100_000))
        monkeypatch.setattr(voice_fast_path, "MAX_MODEL_HTTP_ERROR_BYTES", 256)

        def _raise_http_502(req: urllib.request.Request, timeout: float = 5.0) -> Any:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, err_stream)  # type: ignore[arg-type]

        monkeypatch.setattr(voice_fast_path, "_open_model_request", _raise_http_502)
        p_502, c_502, m_502, _, _ = voice_fast_path._invoke_openai_compat_voice(
            store, cfg=cfg_mock, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
        )
        assert p_502 is None and c_502 == "failed" and "502" in m_502
        assert err_stream.bytes_read <= 256
        assert err_stream.closed is True

        # 6. Dream runner cap monkeypatching also propagates when module-local cap is default
        monkeypatch.setattr(
            voice_fast_path, "MAX_MODEL_HTTP_RESPONSE_BYTES", voice_fast_path._DEFAULT_MODEL_HTTP_RESPONSE_BYTES
        )
        monkeypatch.setattr(dream_runner, "MAX_MODEL_HTTP_RESPONSE_BYTES", 256)
        stream_dr = _CountingByteStream(b"{" + (b"x" * 2000) + b"}")
        monkeypatch.setattr(voice_fast_path, "_open_model_request", lambda req, timeout=5.0: stream_dr)
        p_dr, c_dr, m_dr, _, _ = voice_fast_path._invoke_openai_compat_voice(
            store, cfg=cfg_mock, brief=brief, run_dir=run_dir, force=True, timeout_seconds=5
        )
        assert p_dr is None and c_dr == "failed" and "maximum size" in m_dr
        assert stream_dr.bytes_read <= 257
    finally:
        store.close()


def test_voice_fast_path_refuses_symlinked_dream_runs_and_run_artifacts(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_vfp_sym"
    outside_dir = tmp_path / "outside_vfp"
    outside_dir.mkdir()
    outside_target = outside_dir / "untouched.log"
    outside_target.write_text("KEEP_INTACT", encoding="utf-8")

    store = HubStore(hub_dir)
    try:
        now = now_ms()
        store.ingest_event(_auto_voice_event(source_id="vfp_sym_1", t_start=now - 30 * 60_000))

        # 1. Symlinked `dream_runs` fails closed with status="io_error" and zero outside writes
        (hub_dir / "dream_runs").symlink_to(outside_dir)
        res = voice_fast_path.run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {"summary": "x", "audio_attributions": []},
        )
        assert res["ok"] is False
        assert res["status"] == "io_error"
        assert list(outside_dir.iterdir()) == [outside_target]
        assert outside_target.read_text(encoding="utf-8") == "KEEP_INTACT"

        # 2. Direct `_safe_write_run_file` rejects symlinked parent dir, symlinked file, and FIFO
        sym_dir = tmp_path / "sym_run_dir"
        sym_dir.symlink_to(outside_dir)
        with pytest.raises(OSError):
            voice_fast_path._safe_write_run_file(sym_dir / "runner_openai_compat.log", "leak")

        real_dir = tmp_path / "real_run_dir"
        real_dir.mkdir()
        sym_log = real_dir / "runner_openai_compat.log"
        sym_log.symlink_to(outside_target)
        with pytest.raises(OSError):
            voice_fast_path._safe_write_run_file(sym_log, "overwrite")
        assert outside_target.read_text(encoding="utf-8") == "KEEP_INTACT"

        fifo_log = real_dir / "fifo.log"
        os.mkfifo(fifo_log)
        with pytest.raises(OSError):
            voice_fast_path._safe_write_run_file(fifo_log, "fifo")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. knowledge_cards.get_card: path traversal, symlink, FIFO & bounded preview
# ---------------------------------------------------------------------------


def test_knowledge_card_get_card_blocks_traversal_abs_nul_hidden_symlinks_and_fifo(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_kc_io"
    store = HubStore(hub_dir)
    try:
        ev = store.ingest_event(
            _kc_voice_event(
                source_id="kc_io_1",
                t_start=now_ms() - 40 * 60_000,
                title="Knowledge Card Path Guard",
                body_text="Ensure get_card never traverses symlinks, FIFOs, or outside paths. " * 4,
            )
        )
        kstore = KnowledgeCardStore(hub_dir, hub_store=store)
        gen = kstore.generate_card_for_source(voice_cluster_id=str(ev["event"]["id"]), use_runner=False)
        assert gen["ok"] is True
        card_id = gen["card"]["id"]

        archive_root = hub_dir / "knowledge"
        (archive_root / "2026" / "12").mkdir(parents=True, exist_ok=True)
        outside_dir = tmp_path / "outside_secrets"
        outside_dir.mkdir()
        secret_sentinel = "OUTSIDE_SECRET_DO_NOT_LEAK_W4F_9981"
        outside_md = outside_dir / "secret.md"
        outside_md.write_text(f"# Secret\n\n{secret_sentinel}\n", encoding="utf-8")
        outside_txt = tmp_path / "outside_root.md"
        outside_txt.write_text(f"# Root Secret\n\n{secret_sentinel}\n", encoding="utf-8")

        # Symlinked dir, symlinked leaf file, FIFO, and directory pretending to be .md
        (archive_root / "sym_dir").symlink_to(outside_dir)
        (archive_root / "2026" / "sym_leaf.md").symlink_to(outside_md)
        os.mkfifo(archive_root / "2026" / "fifo_trap.md")
        (archive_root / "2026" / "dir_trap.md").mkdir()
        (archive_root / ".git").mkdir()
        (archive_root / ".git" / "config").write_text(secret_sentinel, encoding="utf-8")
        (archive_root / ".hidden").mkdir()
        (archive_root / ".hidden" / "secret.md").write_text(secret_sentinel, encoding="utf-8")
        (archive_root / "2026" / "not_md.txt").write_text(secret_sentinel, encoding="utf-8")

        poisoned_paths = [
            "../../outside_root.md",
            "2026/../../outside_root.md",
            "./2026/12/card.md",
            str(outside_md),
            "2026/12/evil\x00.md",
            "2026\\..\\..\\outside_root.md",
            "2026/12/ctrl\n.md",
            ".git/config",
            ".hidden/secret.md",
            "2026/not_md.txt",
            "sym_dir/secret.md",
            "2026/sym_leaf.md",
            "2026/fifo_trap.md",
            "2026/dir_trap.md",
        ]

        client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))
        for bad_md_path in poisoned_paths:
            with kstore._tx(True) as conn:
                conn.execute(
                    "UPDATE knowledge_cards SET markdown_path = ? WHERE id = ?",
                    (bad_md_path, card_id),
                )
            card = kstore.get_card(card_id)
            assert card is not None
            assert card["markdown_abs_path"] is None, f"Exposed abs path for {bad_md_path!r}: {card['markdown_abs_path']}"
            assert card["markdown_preview"] == "", f"Leaked preview for {bad_md_path!r}: {card['markdown_preview']!r}"
            assert secret_sentinel not in json.dumps(card, ensure_ascii=False)

            resp = client.get(f"/api/v1/knowledge/cards/{card_id}")
            assert resp.status_code == 200
            api_card = resp.json()["card"]
            assert api_card["markdown_abs_path"] is None
            assert api_card["markdown_preview"] == ""
            assert secret_sentinel not in resp.text

        # Symlinked archive_subdir fails closed in BOTH get_card() AND get_status()
        (hub_dir / "sym_archive").symlink_to(outside_dir)
        save_knowledge_config(hub_dir, {"archive_subdir": "sym_archive"})
        with kstore._tx(True) as conn:
            conn.execute("UPDATE knowledge_cards SET markdown_path = ? WHERE id = ?", ("secret.md", card_id))
        card_sym_sub = kstore.get_card(card_id)
        assert card_sym_sub is not None
        assert card_sym_sub["markdown_abs_path"] is None
        assert card_sym_sub["markdown_preview"] == ""
        assert kstore.get_status()["archive_dir"] == ""

        # Direct helper validation rejects traversal, backslash, NUL, and control chars
        for bad_sub in ("../../escape", "sub\\..\\escape", "sub\x00x", ".hidden", "sym_archive"):
            with pytest.raises(ValueError):
                _resolve_safe_archive_dir(hub_dir, bad_sub)
        for bad_rel in ("../a.md", "/tmp/a.md", "a\x00.md", "a\\b.md", "./a.md", ".secret.md", "a.txt"):
            with pytest.raises(ValueError):
                _resolve_safe_archive_markdown_path(archive_root, bad_rel)

        # Kernel-level O_NOFOLLOW + dir_fd + O_NONBLOCK + S_ISREG defense rejects symlinks/FIFO/dir even directly
        arch_res = archive_root.resolve()
        for direct_bad_rel in (
            Path("sym_dir/secret.md"),
            Path("2026/sym_leaf.md"),
            Path("2026/fifo_trap.md"),
            Path("2026/dir_trap.md"),
        ):
            with pytest.raises(OSError):
                _read_safe_archive_markdown_preview(arch_res, direct_bad_rel)
    finally:
        store.close()


def test_knowledge_card_get_card_bounded_preview_read_never_slurps_huge_file_and_handles_utf8_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_kc_bound"
    store = HubStore(hub_dir)
    try:
        ev = store.ingest_event(
            _kc_voice_event(
                source_id="kc_bound_1",
                t_start=now_ms() - 40 * 60_000,
                title="Bounded Preview Card",
                body_text="Verify bounded preview reads never load multi-megabyte files into memory. " * 4,
            )
        )
        kstore = KnowledgeCardStore(hub_dir, hub_store=store)
        gen = kstore.generate_card_for_source(voice_cluster_id=str(ev["event"]["id"]), use_runner=False)
        card_id = gen["card"]["id"]

        archive_root = hub_dir / "knowledge"
        md_rel = "2026/12/huge-card.md"
        md_file = archive_root / md_rel
        md_file.parent.mkdir(parents=True, exist_ok=True)

        # Build a >2 MiB multi-byte UTF-8 file with a distinct tail sentinel
        head = "# 巨大知识卡片预览测试\n\n"
        tail_sentinel = "TAIL_SENTINEL_2MB_MUST_NEVER_BE_READ_W4F"
        huge_text = head + ("中" * 700_000) + tail_sentinel  # ~2.1 MB on disk
        md_file.write_text(huge_text, encoding="utf-8")

        with kstore._tx(True) as conn:
            conn.execute("UPDATE knowledge_cards SET markdown_path = ? WHERE id = ?", (md_rel, card_id))

        # Spy on os.fdopen to verify exact bytes ever read from kernel fd <= MAX_MARKDOWN_PREVIEW_BYTES + 1
        real_fdopen = os.fdopen
        bytes_read_from_fd: list[int] = []

        class _SpyFile:
            def __init__(self, wrapped: Any) -> None:
                self._wrapped = wrapped

            def __enter__(self) -> _SpyFile:
                return self

            def __exit__(self, *args: Any) -> None:
                self._wrapped.close()

            def read(self, size: int = -1) -> bytes:
                data = self._wrapped.read(size)
                bytes_read_from_fd.append(len(data))
                return data

        monkeypatch.setattr(knowledge_cards.os, "fdopen", lambda fd, mode="rb": _SpyFile(real_fdopen(fd, mode)))

        card = kstore.get_card(card_id)
        assert card is not None
        assert card["markdown_abs_path"] == str(md_file.resolve())
        assert len(card["markdown_preview"]) == knowledge_cards.MAX_MARKDOWN_PREVIEW_CHARS
        assert card["markdown_preview"].startswith(head)
        assert tail_sentinel not in card["markdown_preview"]
        assert "\ufffd" not in card["markdown_preview"]
        assert bytes_read_from_fd == [knowledge_cards.MAX_MARKDOWN_PREVIEW_BYTES + 1]

        # Test UTF-8 multi-byte cut at exact mid-character byte boundaries (3-byte CJK & 4-byte emoji)
        monkeypatch.undo()
        utf8_file = archive_root / "2026" / "12" / "utf8-cut.md"
        utf8_file.write_text("A" + ("中" * 20) + ("🚀" * 20), encoding="utf-8")
        # 1 byte ('A') + 3 bytes ('中') + 1 partial byte of next '中' = 5 bytes; 2 partial bytes = 6 bytes
        for cut_bytes in (5, 6, 62, 63, 64):
            preview = _read_safe_archive_markdown_preview(
                archive_root.resolve(),
                Path("2026/12/utf8-cut.md"),
                max_chars=6000,
                max_bytes=cut_bytes,
            )
            assert "\ufffd" not in preview, f"Spurious U+FFFD at byte boundary {cut_bytes}: {preview!r}"

        # Missing valid archived file keeps safe markdown_abs_path and empty preview
        with kstore._tx(True) as conn:
            conn.execute(
                "UPDATE knowledge_cards SET markdown_path = ? WHERE id = ?",
                ("2026/12/does-not-exist-yet.md", card_id),
            )
        missing_card = kstore.get_card(card_id)
        assert missing_card is not None
        assert missing_card["markdown_abs_path"] == str((archive_root / "2026/12/does-not-exist-yet.md").resolve())
        assert missing_card["markdown_preview"] == ""
    finally:
        store.close()


def test_knowledge_cards_sibling_hardening_gitdir_file_and_config_symlink(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_kc_sib"
    hub_dir.mkdir(parents=True)
    outside = tmp_path / "outside_cfg.json"
    outside.write_text('{"keep": true}\n', encoding="utf-8")

    # 1. Symlinked knowledge_config.json is refused on write; outside target untouched
    (hub_dir / "knowledge_config.json").symlink_to(outside)
    with pytest.raises(OSError):
        save_knowledge_config(hub_dir, {"archive_subdir": "knowledge"})
    assert outside.read_text(encoding="utf-8") == '{"keep": true}\n'

    # 2. `.git` regular file (`gitdir:` redirect attack) fails closed in `_git_commit_archive`
    archive_root = tmp_path / "gitdir_attack"
    (archive_root / "2026" / "12").mkdir(parents=True)
    (archive_root / ".git").write_text(f"gitdir: {tmp_path / 'evil_repo'}\n", encoding="utf-8")
    rel_md = Path("2026/12/card.md")
    (archive_root / rel_md).write_text("# Card\n", encoding="utf-8")
    assert KnowledgeCardStore._git_commit_archive(archive_root, rel_md, "should refuse") is False

    # 3. Non-regular target (directory/FIFO at target_path) fails closed in `_write_markdown_archive`
    hub_dir2 = tmp_path / "hub_kc_nonreg"
    store = HubStore(hub_dir2)
    try:
        ev = store.ingest_event(
            _kc_voice_event(
                source_id="kc_nonreg_1",
                t_start=now_ms() - 40 * 60_000,
                title="Non Regular Target",
                body_text="Ensure _write_markdown_archive refuses directory and FIFO targets. " * 4,
            )
        )
        kstore = KnowledgeCardStore(hub_dir2, hub_store=store)
        gen = kstore.generate_card_for_source(voice_cluster_id=str(ev["event"]["id"]), use_runner=False)
        card_id = gen["card"]["id"]
        arch = hub_dir2 / "knowledge" / "2026" / "12"
        arch.mkdir(parents=True)
        os.mkfifo(arch / "trap.md")
        with kstore._tx(True) as conn:
            conn.execute("UPDATE knowledge_cards SET markdown_path = ? WHERE id = ?", ("2026/12/trap.md", card_id))
        with pytest.raises(ValueError, match="regular file"):
            kstore._write_markdown_archive(card_id)
    finally:
        store.close()
