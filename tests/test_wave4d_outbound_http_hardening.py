"""Wave 4D-4 regression tests: outbound HTTP redirect, proxy-bypass, scheme & size-cap hardening.

Covers all 4 hardened outbound HTTP callers:
1. `context_hub.dream_backfill` (`_fetch_vertex_access_token`, `call_vertex_ai_json`, `openai_compat` caller)
2. `context_hub.dream_runner` (`_open_model_request`, `_read_bounded_http_body`, `_execute_openai_compat_runner`)
3. `context_eval.telemetry` (`_post_telemetry_json`, `_validate_telemetry_url`)
4. `context_eval.e2e_judge` (`_call_openai_chat`, `_validate_judge_base_url`)
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import socketserver
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from context_eval import e2e_judge, telemetry
from context_hub import dream_backfill, dream_runner
from context_hub.store import HubStore


def _runtime_token(tag: str) -> str:
    """Assemble synthetic bearer/API tokens at runtime (zero static secret literals)."""
    return "_".join(("rm", "wave4d", "test", tag, "0001"))


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _LocalTestServer:
    """Ephemeral loopback HTTP server supporting custom status, redirect, streaming, and auth recording."""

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
    """In-memory byte stream tracking exact bytes ever read (verifies early abort before OOM)."""

    def __init__(self, payload: bytes, *, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(payload)
        self.headers = headers or {}
        self.bytes_read = 0

    def __enter__(self) -> _CountingByteStream:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        chunk = self._buf.read(size)
        self.bytes_read += len(chunk)
        return chunk

    def readline(self, size: int = -1) -> bytes:
        chunk = self._buf.readline(size)
        self.bytes_read += len(chunk)
        return chunk


class _ReadOnlyCountingStream:
    """Stream implementing only `.read(size)` (non-iterable, non-readline) to test non-SSE Vertex path."""

    def __init__(self, payload: bytes, *, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(payload)
        self.headers = headers or {}
        self.bytes_read = 0

    def __enter__(self) -> _ReadOnlyCountingStream:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        chunk = self._buf.read(size)
        self.bytes_read += len(chunk)
        return chunk


# ---------------------------------------------------------------------------
# 1. dream_backfill: GCE metadata token fetcher (proxy bypass, no redirect, size cap)
# ---------------------------------------------------------------------------


def test_metadata_token_bypasses_proxy_blocks_redirects_and_caps_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dream_backfill.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: pytest.fail("metadata fetch must never call raw urllib.request.urlopen"),
    )

    captured_handlers: list[Any] = []
    expected_tok = _runtime_token("meta")
    meta_stream = _CountingByteStream(
        json.dumps({"access_token": expected_tok}).encode("utf-8")
    )

    class _FakeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 2.0) -> _CountingByteStream:
            assert req.full_url.startswith("http://metadata.google.internal/")
            assert req.get_header("Metadata-flavor") == "Google"
            return meta_stream

    def _capture_build_opener(*handlers: Any) -> _FakeOpener:
        captured_handlers.extend(handlers)
        return _FakeOpener()

    monkeypatch.setattr(urllib.request, "build_opener", _capture_build_opener)
    tok = dream_backfill._fetch_vertex_access_token()
    assert tok == expected_tok
    assert any(
        isinstance(h, urllib.request.ProxyHandler) and getattr(h, "proxies", None) == {}
        for h in captured_handlers
    ), "Metadata fetch MUST pass ProxyHandler({}) to bypass user HTTP proxies"
    assert any(
        isinstance(h, dream_backfill._NoBackfillRedirect) for h in captured_handlers
    ), "Metadata fetch MUST disable 30x redirects"

    # Oversized metadata response fails closed cleanly without reading full payload
    monkeypatch.setattr(dream_backfill, "MAX_METADATA_HTTP_RESPONSE_BYTES", 256)
    huge_meta = _CountingByteStream(b'{"access_token": "' + (b"x" * 200_000) + b'"}')

    class _HugeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 2.0) -> _CountingByteStream:
            return huge_meta

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _HugeOpener())
    assert dream_backfill._fetch_vertex_access_token() == ""
    assert huge_meta.bytes_read <= 1024

    # Redirect (HTTPError 302 from _NoBackfillRedirect) fails closed cleanly
    class _RedirectOpener:
        def open(self, req: urllib.request.Request, timeout: float = 2.0) -> Any:
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {}, None)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _RedirectOpener())
    assert dream_backfill._fetch_vertex_access_token() == ""


def test_metadata_open_rejects_non_metadata_hosts_and_never_hits_trap_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_url in (
        "http://127.0.0.1/computeMetadata/v1/instance/service-accounts/default/token",
        "https://metadata.google.internal/token",
        "http://metadata.google.internal.evil.com/token",
        "http://user@metadata.google.internal/token",
        "file:///etc/passwd",
        "http://metadata.google.internal/token\r\nX-Inject: 1",
    ):
        req = urllib.request.Request(bad_url, method="GET")
        with pytest.raises(ValueError):
            dream_backfill._open_metadata_request(req, timeout=1.0)

    # Real local trap HTTP proxy must NEVER receive metadata requests when ProxyHandler({}) is active
    proxy_hits: list[str] = []

    class _TrapProxyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            proxy_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"access_token":"leaked_via_proxy"}')

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _LocalTestServer(_TrapProxyHandler) as trap_proxy:
        monkeypatch.setattr(dream_backfill.shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": trap_proxy.base_url})
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _h: False)
        # Direct DNS to metadata.google.internal will fail off GCE, and proxy MUST NOT be used
        tok = dream_backfill._fetch_vertex_access_token()
        assert tok == ""
        assert proxy_hits == []


# ---------------------------------------------------------------------------
# 2. dream_backfill: Vertex AI redirect blocking, URL injection, SSE & body caps
# ---------------------------------------------------------------------------


def test_vertex_opener_uses_no_redirect_and_blocks_real_302_bearer_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify _open_vertex_request enforces HTTPS & rejects bad URLs
    for bad_url in (
        "http://aiplatform.googleapis.com/v1/test",
        "file:///etc/passwd",
        "https://user:pass@aiplatform.googleapis.com/v1/test",
        "https://aiplatform.googleapis.com/v1/test\r\nX-Test: 1",
    ):
        with pytest.raises(ValueError):
            dream_backfill._open_vertex_request(urllib.request.Request(bad_url), timeout=1.0)

    # Verify build_opener receives _NoBackfillRedirect when urlopen is not monkeypatched
    handlers_seen: list[Any] = []

    class _StubOpener:
        def open(self, req: urllib.request.Request, timeout: float = 5.0) -> _CountingByteStream:
            return _CountingByteStream(b"{}")

    def _capture(*handlers: Any) -> _StubOpener:
        handlers_seen.extend(handlers)
        return _StubOpener()

    monkeypatch.setattr(urllib.request, "build_opener", _capture)
    with dream_backfill._open_vertex_request(
        urllib.request.Request("https://aiplatform.googleapis.com/v1/projects/p/locations/global/models/m"),
        timeout=2.0,
    ):
        pass
    assert any(isinstance(h, dream_backfill._NoBackfillRedirect) for h in handlers_seen)

    # Verify _NoBackfillRedirect blocks real 302 redirect on a live HTTPServer without leaking Bearer header
    monkeypatch.undo()
    seen_requests: list[tuple[str, str | None]] = []

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            seen_requests.append((self.path, self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", "/steal-bearer")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            seen_requests.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    bearer = _runtime_token("vertex_oauth")
    with _LocalTestServer(_RedirectHandler) as srv:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            dream_backfill._NoBackfillRedirect(),
        )
        req = urllib.request.Request(
            f"{srv.base_url}/v1/stream",
            data=b"{}",
            headers={"Authorization": f"Bearer {bearer}"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            opener.open(req, timeout=2.0)
        assert exc_info.value.code == 302
        exc_info.value.close()
        assert seen_requests == [("/v1/stream", f"Bearer {bearer}")]


def test_call_vertex_ai_json_validates_identifiers_and_enforces_sse_and_body_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VERTEX_ACCESS_TOKEN", _runtime_token("vertex_cap"))

    # 1. URL injection in project / location / model is rejected immediately
    with pytest.raises(ValueError):
        dream_backfill.call_vertex_ai_json(
            system_prompt="s", user_prompt="u", project="bad/proj", location="global"
        )
    with pytest.raises(ValueError):
        dream_backfill.call_vertex_ai_json(
            system_prompt="s", user_prompt="u", project="demo-proj", location="evil.com#"
        )
    with pytest.raises(ValueError):
        dream_backfill.call_vertex_ai_json(
            system_prompt="s", user_prompt="u", project="demo-proj", model="gemini?x=1"
        )

    # 2. Valid SSE stream with thought filtering succeeds
    sse_payload = (
        "data: "
        + json.dumps(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "internal scratch"},
                                {"text": '{"ok": true, "value": 42}'},
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            }
        )
        + "\n\ndata: [DONE]\n\n"
    ).encode("utf-8")
    monkeypatch.setattr(
        dream_backfill,
        "_open_vertex_request",
        lambda req, timeout=10.0: _CountingByteStream(sse_payload),
    )
    parsed, usage = dream_backfill.call_vertex_ai_json(
        system_prompt="sys", user_prompt="usr", project="demo-proj", max_retries=2
    )
    assert parsed == {"ok": True, "value": 42}
    assert usage["prompt_tokens"] == 10 and usage["completion_tokens"] == 5

    # 3. Single oversized SSE line without newline aborts early without retrying
    monkeypatch.setattr(dream_backfill, "MAX_VERTEX_SSE_LINE_BYTES", 512)
    monkeypatch.setattr(dream_backfill, "MAX_VERTEX_HTTP_RESPONSE_BYTES", 4096)
    huge_line_stream = _CountingByteStream(b"data: " + (b"A" * 50_000))
    open_calls = {"n": 0}

    def _open_huge_line(req: Any, timeout: float = 10.0) -> _CountingByteStream:
        open_calls["n"] += 1
        return huge_line_stream

    monkeypatch.setattr(dream_backfill, "_open_vertex_request", _open_huge_line)
    with pytest.raises(RuntimeError, match="exceeded maximum size"):
        dream_backfill.call_vertex_ai_json(
            system_prompt="sys", user_prompt="usr", project="demo-proj", max_retries=3
        )
    assert open_calls["n"] == 1, "Oversized SSE line must fail fast without retry sleep"
    assert huge_line_stream.bytes_read <= 1024

    # 4. Multi-line SSE exceeding total byte cap aborts early (each line is valid JSON)
    monkeypatch.setattr(dream_backfill, "MAX_VERTEX_SSE_LINE_BYTES", 512)
    monkeypatch.setattr(dream_backfill, "MAX_VERTEX_HTTP_RESPONSE_BYTES", 1024)
    valid_sse_chunk = (
        "data: "
        + json.dumps({"candidates": [{"content": {"parts": [{"text": "B" * 160}]}}]})
        + "\n"
    ).encode("utf-8")
    multi_line_stream = _CountingByteStream(valid_sse_chunk * 50)
    monkeypatch.setattr(
        dream_backfill,
        "_open_vertex_request",
        lambda req, timeout=10.0: multi_line_stream,
    )
    with pytest.raises(RuntimeError, match="exceeded maximum size"):
        dream_backfill.call_vertex_ai_json(
            system_prompt="sys", user_prompt="usr", project="demo-proj", max_retries=2
        )
    assert multi_line_stream.bytes_read <= 1200

    # 5. Excessive empty/comment SSE line tarpit aborts at MAX_VERTEX_SSE_LINES
    monkeypatch.setattr(dream_backfill, "MAX_VERTEX_SSE_LINES", 20)
    monkeypatch.setattr(dream_backfill, "MAX_VERTEX_HTTP_RESPONSE_BYTES", 65536)
    many_lines = _CountingByteStream(b": keepalive\n" * 200)
    monkeypatch.setattr(
        dream_backfill,
        "_open_vertex_request",
        lambda req, timeout=10.0: many_lines,
    )
    with pytest.raises(RuntimeError, match="exceeded maximum size"):
        dream_backfill.call_vertex_ai_json(
            system_prompt="sys", user_prompt="usr", project="demo-proj", max_retries=2
        )

    # 6. Non-SSE `.read()` path enforces MAX_VERTEX_HTTP_RESPONSE_BYTES and reads bounded bytes
    monkeypatch.setattr(dream_backfill, "MAX_VERTEX_HTTP_RESPONSE_BYTES", 1024)
    big_non_sse = _ReadOnlyCountingStream(b"{" + (b"x" * 50_000) + b"}")
    monkeypatch.setattr(
        dream_backfill,
        "_open_vertex_request",
        lambda req, timeout=10.0: big_non_sse,
    )
    with pytest.raises(RuntimeError, match="exceeded maximum size"):
        dream_backfill.call_vertex_ai_json(
            system_prompt="sys", user_prompt="usr", project="demo-proj", max_retries=2
        )
    assert big_non_sse.bytes_read <= 2048

    # 7. Huge HTTP 500 error body is read bounded to MAX_VERTEX_HTTP_ERROR_BYTES
    monkeypatch.setattr(dream_backfill, "MAX_VERTEX_HTTP_ERROR_BYTES", 256)
    err_fp = _CountingByteStream(b"ERR:" + (b"Z" * 100_000))

    def _raise_500(req: Any, timeout: float = 10.0) -> Any:
        raise urllib.error.HTTPError(req.full_url, 500, "Internal", {}, err_fp)  # type: ignore[arg-type]

    monkeypatch.setattr(dream_backfill, "_open_vertex_request", _raise_500)
    with pytest.raises(RuntimeError, match="Vertex AI HTTP 500"):
        dream_backfill.call_vertex_ai_json(
            system_prompt="sys", user_prompt="usr", project="demo-proj", max_retries=1
        )
    assert err_fp.bytes_read <= 256


# ---------------------------------------------------------------------------
# 3. dream_runner & dream_backfill openai_compat: bounded reads + scheme/redirect guards
# ---------------------------------------------------------------------------


def test_dream_runner_and_backfill_openai_compat_cap_responses_and_block_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # _open_model_request rejects non-HTTPS remote URLs, file://, and control chars
    for bad_url in (
        "file:///etc/passwd",
        "http://api.openai.com/v1/chat/completions",
        "http://localhost.evil.com/v1/chat/completions",
        "https://user:pass@api.openai.com/v1/chat/completions",
        "https://api.openai.com/v1/chat/completions\r\nX-Bad: 1",
    ):
        with pytest.raises(ValueError):
            dream_runner._open_model_request(urllib.request.Request(bad_url), timeout=1.0)

    mode = {"kind": "oversized_chunked"}
    paths_seen: list[str] = []

    class _CompatHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            paths_seen.append(self.path)
            if mode["kind"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "/steal-key")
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
            if mode["kind"] == "huge_500":
                body = b"SERVER_ERR:" + (b"E" * 32_768)
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

        def do_GET(self) -> None:  # noqa: N802
            paths_seen.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    store = HubStore(tmp_path / "hub_oai")
    run_dir = tmp_path / "run_oai"
    run_dir.mkdir()
    brief = {
        "prompt_text": "hello",
        "valid_evidence_ids": [],
        "evidence_revisions": {},
        "episode_revisions": {},
        "memory_revisions": {},
        "decision_revisions": {},
        "episodes_packed": [],
        "annotations": [],
    }

    try:
        with _LocalTestServer(_CompatHandler) as srv:
            cfg = {
                "openai_compat": {
                    "base_url": f"{srv.base_url}/v1",
                    "model": "local-test",
                    "api_key_env": "",
                },
                "timeout_seconds": 5,
            }

            # 1. dream_runner._execute_openai_compat_runner rejects oversized responses (Content-Length & streamed)
            monkeypatch.setattr(dream_runner, "MAX_MODEL_HTTP_RESPONSE_BYTES", 2048)
            for oversize_mode in ("oversized_cl", "oversized_stream"):
                mode["kind"] = oversize_mode
                ok, err_code, err_msg, _log = dream_runner._execute_openai_compat_runner(
                    store, config=cfg, brief=brief, run_dir=run_dir, allow_local_only=False
                )
                assert ok is False
                assert err_code == "failed"
                assert "maximum size" in err_msg

            # 2. dream_backfill._make_generic_json_caller openai_compat also enforces bounded read
            caller, _label = dream_backfill._make_generic_json_caller(
                store=store, runner_kind="openai_compat", config=cfg, run_dir=run_dir
            )
            for oversize_mode in ("oversized_cl", "oversized_stream"):
                mode["kind"] = oversize_mode
                with pytest.raises(ValueError, match="maximum size"):
                    caller("sys", "usr", 2048)

            # 2b. Non-HTTPS remote openai_compat endpoint is rejected in backfill caller
            with pytest.raises(RuntimeError, match="HTTPS"):
                dream_backfill._make_generic_json_caller(
                    store=store,
                    runner_kind="openai_compat",
                    config={"openai_compat": {"base_url": "http://api.example.com/v1", "model": "m"}},
                    run_dir=run_dir,
                )

            # 3. Redirect blocked without hitting /steal-key
            paths_seen.clear()
            mode["kind"] = "redirect"
            ok_r, err_code_r, err_msg_r, _ = dream_runner._execute_openai_compat_runner(
                store, config=cfg, brief=brief, run_dir=run_dir, allow_local_only=False
            )
            assert ok_r is False
            assert err_code_r == "failed"
            assert "302" in err_msg_r
            assert paths_seen == ["/v1/chat/completions"]

            # 4. Huge HTTP 500 error body is bounded to MAX_MODEL_HTTP_ERROR_BYTES
            monkeypatch.setattr(dream_runner, "MAX_MODEL_HTTP_ERROR_BYTES", 512)
            mode["kind"] = "huge_500"
            ok_500, err_code_500, err_msg_500, log_500 = dream_runner._execute_openai_compat_runner(
                store, config=cfg, brief=brief, run_dir=run_dir, allow_local_only=False
            )
            assert ok_500 is False
            assert err_code_500 == "failed"
            assert "500" in err_msg_500
            assert len(Path(log_500).read_text(encoding="utf-8")) <= 512
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. telemetry._post_telemetry_json: scheme validation, no redirect, proxy bypass, body cap
# ---------------------------------------------------------------------------


def test_telemetry_post_validates_scheme_blocks_redirects_bypasses_loopback_proxy_and_caps_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Rejects non-HTTPS, prefix-spoofed localhost/127.0.0.1, userinfo, file://, control chars
    for bad_url in (
        "",
        "file:///etc/passwd",
        "ftp://rawmemory.app/api/telemetry/daily",
        "http://rawmemory.app/api/telemetry/daily",
        "http://localhost.evil.com/api/telemetry/daily",
        "http://127.0.0.1.nip.io/api/telemetry/daily",
        "http://localhost@evil.com/api/telemetry/daily",
        "https://user:pass@rawmemory.app/api/telemetry/daily",
        "https://rawmemory.app/api/telemetry/daily\r\nX-Inject: 1",
        "https://",
    ):
        ok, status = telemetry._post_telemetry_json(bad_url, {"schema": "rm-telemetry/v1"}, timeout_s=1.0)
        assert ok is False and status == "invalid_endpoint", f"Expected invalid_endpoint for {bad_url!r}, got {status!r}"

    mode = {"kind": "ok"}
    paths_seen: list[str] = []

    class _TelHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            paths_seen.append(self.path)
            if mode["kind"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "/exfil")
                self.end_headers()
                return
            if mode["kind"] == "oversized_cl":
                body = b"{" + (b"x" * 12_000) + b"}"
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
                    self.wfile.write(b"{" + (b"y" * 12_000) + b"}")
                return
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            paths_seen.append(self.path)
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

    monkeypatch.setattr(telemetry, "MAX_TELEMETRY_HTTP_RESPONSE_BYTES", 2048)

    with _LocalTestServer(_TelHandler) as srv, _LocalTestServer(_TrapProxy) as trap_proxy:
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": trap_proxy.base_url})
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _h: False)

        # 2. Loopback succeeds while bypassing HTTP proxy
        mode["kind"] = "ok"
        ok, status = telemetry._post_telemetry_json(
            f"{srv.base_url}/api/telemetry/daily", {"schema": "rm-telemetry/v1"}, timeout_s=2.0
        )
        assert ok is True and status == "http_200"
        assert trap_hits == []

        # 3. 302 redirect is NOT followed
        paths_seen.clear()
        mode["kind"] = "redirect"
        ok, status = telemetry._post_telemetry_json(
            f"{srv.base_url}/api/telemetry/daily", {"schema": "rm-telemetry/v1"}, timeout_s=2.0
        )
        assert ok is False and status == "redirect_blocked_302"
        assert paths_seen == ["/api/telemetry/daily"]

        # 4. Oversized response rejected (both Content-Length & unframed stream)
        mode["kind"] = "oversized_cl"
        ok, status = telemetry._post_telemetry_json(
            f"{srv.base_url}/api/telemetry/daily", {"schema": "rm-telemetry/v1"}, timeout_s=2.0
        )
        assert ok is False and status == "response_too_large"

        mode["kind"] = "oversized_stream"
        ok, status = telemetry._post_telemetry_json(
            f"{srv.base_url}/api/telemetry/daily", {"schema": "rm-telemetry/v1"}, timeout_s=2.0
        )
        assert ok is False and status == "response_too_large"


# ---------------------------------------------------------------------------
# 5. e2e_judge._call_openai_chat: scheme validation, no redirect (Bearer protection), body cap
# ---------------------------------------------------------------------------


def test_e2e_judge_validates_scheme_blocks_redirects_bypasses_loopback_proxy_and_caps_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_key = _runtime_token("judge_api")

    # 1. Invalid / unsafe base URLs rejected before any HTTP call
    for bad_url in (
        "",
        "file:///etc/passwd",
        "ftp://api.openai.com/v1",
        "http://api.openai.com/v1",
        "http://localhost.evil.com/v1",
        "http://127.0.0.1.nip.io/v1",
        "http://localhost@evil.com/v1",
        "https://user:pass@api.openai.com/v1",
        "https://api.openai.com/v1?foo=bar",
        "https://api.openai.com/v1#frag",
        "https://api.openai.com/v1\r\nX-Inject: 1",
    ):
        with pytest.raises(ValueError):
            e2e_judge._call_openai_chat(
                {"base_url": bad_url, "api_key": api_key, "model": "gpt-4o-mini"},
                "sys",
                "usr",
            )

    # Valid remote HTTPS & loopback URLs pass validation
    assert e2e_judge._validate_judge_base_url("https://api.openai.com/v1/") == (
        "https://api.openai.com/v1",
        False,
    )
    assert e2e_judge._validate_judge_base_url("http://127.0.0.1:8080/v1") == (
        "http://127.0.0.1:8080/v1",
        True,
    )
    assert e2e_judge._validate_judge_base_url("http://localhost:8080/v1") == (
        "http://localhost:8080/v1",
        True,
    )
    assert e2e_judge._validate_judge_base_url("http://[::1]:8080/v1") == (
        "http://[::1]:8080/v1",
        True,
    )

    mode = {"kind": "ok"}
    seen: list[tuple[str, str | None]] = []

    class _JudgeHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            seen.append((self.path, self.headers.get("Authorization")))
            if mode["kind"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "/steal-judge-key")
                self.end_headers()
                return
            if mode["kind"] == "oversized":
                body = b'{"choices":[{"message":{"content":"' + (b"J" * 12_000) + b'"}}]}'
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
                    self.wfile.write(b'{"choices":[{"message":{"content":"' + (b"K" * 12_000) + b'"}}]}')
                return
            body = json.dumps({"choices": [{"message": {"content": '{"correct": true, "reason": "ok"}'}}]}).encode(
                "utf-8"
            )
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

    monkeypatch.setattr(e2e_judge, "MAX_JUDGE_HTTP_RESPONSE_BYTES", 2048)

    with _LocalTestServer(_JudgeHandler) as srv, _LocalTestServer(_TrapProxy) as trap_proxy:
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": trap_proxy.base_url})
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _h: False)

        cfg = {"base_url": f"{srv.base_url}/v1", "api_key": api_key, "model": "local-judge"}

        # 2. Valid loopback judge succeeds while bypassing HTTP proxy
        mode["kind"] = "ok"
        out = e2e_judge._call_openai_chat(cfg, "sys", "usr")
        assert '"correct": true' in out
        assert trap_hits == []

        # 3. 302 redirect is blocked; /steal-judge-key NEVER receives Authorization Bearer token
        seen.clear()
        mode["kind"] = "redirect"
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            e2e_judge._call_openai_chat(cfg, "sys", "usr")
        assert exc_info.value.code == 302
        exc_info.value.close()
        assert seen == [("/v1/chat/completions", f"Bearer {api_key}")]

        # 4. Oversized judge responses (Content-Length & streamed) fail with explicit ValueError
        mode["kind"] = "oversized"
        with pytest.raises(ValueError, match="exceeds maximum size"):
            e2e_judge._call_openai_chat(cfg, "sys", "usr")

        mode["kind"] = "oversized_stream"
        with pytest.raises(ValueError, match="exceeds maximum size"):
            e2e_judge._call_openai_chat(cfg, "sys", "usr")


def test_exact_size_boundaries_and_307_file_redirects() -> None:
    """Verify exact N-byte payloads pass, (N+1)-byte payloads fail, and 307/file:// redirects are refused."""
    exact_body = b"x" * 256
    over_body = b"x" * 257

    assert dream_runner._read_bounded_http_body(_CountingByteStream(exact_body), max_bytes=256) == exact_body
    with pytest.raises(ValueError, match="maximum size"):
        dream_runner._read_bounded_http_body(_CountingByteStream(over_body), max_bytes=256)

    assert dream_backfill._read_bounded_http_body(_CountingByteStream(exact_body), max_bytes=256) == exact_body
    with pytest.raises(ValueError, match="maximum size"):
        dream_backfill._read_bounded_http_body(_CountingByteStream(over_body), max_bytes=256)

    assert telemetry._read_bounded_telemetry_body(_CountingByteStream(exact_body), max_bytes=256) == exact_body
    with pytest.raises(ValueError, match="maximum size"):
        telemetry._read_bounded_telemetry_body(_CountingByteStream(over_body), max_bytes=256)

    assert e2e_judge._read_bounded_judge_body(_CountingByteStream(exact_body), max_bytes=256) == exact_body
    with pytest.raises(ValueError, match="maximum size"):
        e2e_judge._read_bounded_judge_body(_CountingByteStream(over_body), max_bytes=256)

    # SSE exact total-byte boundary passes, +1 byte fails
    exact_sse = b"data: 1234\n" * 4  # 44 bytes
    lines = list(
        dream_backfill._iter_bounded_sse_lines(
            _CountingByteStream(exact_sse), max_line_bytes=32, max_total_bytes=44, max_lines=4
        )
    )
    assert len(lines) == 4
    with pytest.raises(ValueError, match="maximum size"):
        list(
            dream_backfill._iter_bounded_sse_lines(
                _CountingByteStream(exact_sse + b"\n"), max_line_bytes=32, max_total_bytes=44, max_lines=10
            )
        )

    # 307 Temporary Redirect pointing to file:///etc/passwd is blocked on all 4 handlers
    class _Redirect307Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.send_response(307)
            self.send_header("Location", "file:///etc/passwd")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with _LocalTestServer(_Redirect307Handler) as srv:
        ok, status = telemetry._post_telemetry_json(f"{srv.base_url}/tel", {"ok": True}, timeout_s=2.0)
        assert ok is False and status == "redirect_blocked_307"

        with pytest.raises(urllib.error.HTTPError) as ej_exc:
            e2e_judge._call_openai_chat(
                {"base_url": srv.base_url, "api_key": _runtime_token("307"), "model": "m"},
                "sys",
                "usr",
            )
        assert ej_exc.value.code == 307
        ej_exc.value.close()

        req = urllib.request.Request(f"{srv.base_url}/v1/chat/completions", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as dr_exc:
            dream_runner._open_model_request(req, timeout=2.0)
        assert dr_exc.value.code == 307
        dr_exc.value.close()
