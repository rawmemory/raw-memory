"""Local Codex CLI adapter. No title lookup, shell invocation or implicit fallback."""

from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

from context_collectors.runtime import default_device_id
from context_hub.context_changes import digest
from context_hub.session_host import (
    Anchor,
    GuardedProgress,
    Progress,
    Receipt,
    Target,
    Unavailable,
    marker,
)

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_MAX_OUTPUT = 2 * 1024 * 1024
_MAX_LINE = 32 * 1024 * 1024
_REVOCATION_INTERVAL = 0.5
_DISABLED = (
    "Code Mode is unavailable because code-mode host is disabled. Code mode will fail closed;"
)
_MODEL_FALLBACK = re.compile(
    r"Model metadata for `[^`\r\n]{1,128}` not found\. "
    r"Defaulting to fallback metadata; this can degrade performance and cause issues\."
)

# One-shot text only. Ignore user-defined actions, hosts and hooks. Use the
# local CLI's own login. Never inherit model credentials from the server.
_TEXT_ARGS = (
    "exec",
    "--ignore-user-config",
    "-s",
    "read-only",
    "--disable",
    "hooks",
    "--disable",
    "apps",
    "--disable",
    "shell_tool",
    "--disable",
    "unified_exec",
    "--disable",
    "code_mode_host",
    "--disable",
    "code_mode",
    "--disable",
    "plugins",
    "--disable",
    "in_app_browser",
    "--disable",
    "memories",
    "--disable",
    "multi_agent",
    "--disable",
    "view_image",
    "--disable",
    "image_generation",
    "--disable",
    "goals",
    "--disable",
    "sleep_tool",
    "-c",
    "project_doc_max_bytes=0",
    "-c",
    'web_search="disabled"',
    "-c",
    'approval_policy="never"',
    "--skip-git-repo-check",
    "--json",
)


def _environment(home: Path) -> dict[str, str]:
    network = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
    keep = (
        "HOME",
        "PATH",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "USER",
        "SYSTEMROOT",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        *network,
        *(k.lower() for k in network),
    )
    return {**{k: os.environ[k] for k in keep if k in os.environ}, "CODEX_HOME": str(home)}


def _stamp(path: Path) -> tuple[int, int, int, int]:
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


class _RevokedInFlight(Exception):
    """Some or all of the prompt has already reached stdin."""


def _drive(
    args: list[str],
    cwd: str,
    home: Path,
    prompt: str,
    timeout: float,
    consume: Callable[[dict[str, Any]], None],
    check: Callable[[bool], None] | None = None,
) -> int:
    """Bound input, output and wall time. Don't put material in argv or error logs."""
    data = memoryview(prompt.encode())
    if len(data) > 65536:
        raise Unavailable("material_too_large")
    if os.name != "posix":
        raise Unavailable("unsupported_host")
    if check:
        check(False)
    try:
        child = subprocess.Popen(
            args,
            cwd=cwd,
            env=_environment(home),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise Unavailable("host_unavailable") from exc
    assert child.stdin and child.stdout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            selector.register(child.stdin, selectors.EVENT_WRITE)
            size = 0
            buf = bytearray()
            end = time.monotonic() + timeout
            sent = False
            eof = False
            next_check = time.monotonic() + _REVOCATION_INTERVAL
            while True:
                now = time.monotonic()
                remaining = end - now
                if remaining <= 0:
                    raise TimeoutError
                if check:
                    if now >= next_check:
                        try:
                            check(False)
                        except Unavailable as exc:
                            if sent:
                                raise _RevokedInFlight(str(exc)) from exc
                            raise
                        next_check = now + _REVOCATION_INTERVAL
                    remaining = min(remaining, next_check - now)
                if eof:
                    # A host can close stdout but keep computing. Keep
                    # processing revocations until the actual process exits.
                    try:
                        return child.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        continue
                for key, _ in selector.select(remaining):
                    if key.fileobj is child.stdin:
                        if check and not sent:
                            check(True)
                        n = os.write(child.stdin.fileno(), data[:512])
                        sent = True
                        data = data[n:]
                        if not data:
                            selector.unregister(child.stdin)
                            child.stdin.close()
                        continue
                    chunk = os.read(child.stdout.fileno(), 65536)
                    if not chunk:
                        if buf.strip():
                            consume(json.loads(buf))
                        eof = True
                        break
                    size += len(chunk)
                    if size > _MAX_OUTPUT:
                        raise ValueError
                    buf.extend(chunk)
                    while (pos := buf.find(b"\n")) >= 0:
                        line = buf[:pos]
                        del buf[: pos + 1]
                        if line.strip():
                            consume(json.loads(line))
    finally:
        if child.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        child.stdin.close()
        child.stdout.close()


class CodexResume:
    provider = "codex"
    connector = "chat-history/codex"

    def __init__(
        self,
        *,
        home: Path | None = None,
        executable: str | None = None,
        workspaces: Path | None = None,
        device: str | None = None,
        timeout: float = 180,
    ):
        self.home = (
            (home or Path(os.environ.get("CODEX_HOME") or "~/.codex")).expanduser().resolve()
        )
        self.device = device or default_device_id()
        self.executable = executable or shutil.which("codex") or ""
        self.timeout = timeout
        self.workspaces = workspaces.absolute() if workspaces else None

    def new_anchor(self, project: str) -> Anchor:
        if not self.workspaces or not project:
            raise Unavailable("wrong_workspace")
        folder = self.workspaces / digest("text-only", project)[:20]
        if folder.resolve() != folder or (folder.exists() and not folder.is_dir()):
            raise Unavailable("wrong_workspace")
        return Anchor(
            self.provider, self.connector, "", str(folder), self.device, project, "isolated"
        )

    def _path(self, anchor: Anchor) -> Path:
        if anchor.provider != self.provider or anchor.connector != self.connector:
            raise Unavailable("wrong_host")
        if anchor.device != self.device:
            raise Unavailable("other_device")
        if anchor.child or anchor.origin not in {"user", "automation"}:
            raise Unavailable("not_main_thread")
        if not _UUID.fullmatch(anchor.session):
            raise Unavailable("missing_native_id")
        cwd = Path(anchor.workspace)
        if not anchor.project or not cwd.is_absolute() or not cwd.is_dir() or cwd.resolve() != cwd:
            raise Unavailable("wrong_workspace")
        root = self.home / "sessions"
        paths = list(root.glob("*/*/*/rollout-*-" + anchor.session + ".jsonl"))
        if len(paths) != 1:
            raise Unavailable("ambiguous_thread" if paths else "thread_missing")
        path = paths[0]
        if path.resolve() != path or not path.is_file():
            raise Unavailable("thread_missing")
        return path

    def _read(
        self, anchor: Anchor, *, fresh: bool = False, dispatch: str = "", prompt_hash: str = ""
    ) -> tuple[str, Receipt | None]:
        """Validate native ownership and idle turn. Only retain a matching receipt."""
        try:
            path = self._path(anchor)
            before = _stamp(path)
            found = False
            active = ""
            matched = ""
            used_tool = False
            finished = False
            receipt = None
            with path.open("rb") as fp:
                while line := fp.readline(_MAX_LINE + 1):
                    if len(line) > _MAX_LINE or not line.endswith(b"\n"):
                        raise Unavailable("thread_changing")
                    row = json.loads(line)
                    value = row.get("payload") or {}
                    kind = row.get("type")
                    if kind == "session_meta":
                        if found or value.get("id") != anchor.session:
                            raise Unavailable("identity_mismatch")
                        if value.get("cwd") != anchor.workspace:
                            raise Unavailable("wrong_workspace")
                        if (
                            value.get("parent_thread_id")
                            or value.get("agent_path")
                            or value.get("thread_source") not in {None, "user"}
                            or value.get("source") not in ("cli", "desktop", "vscode", "exec")
                            or (anchor.origin == "automation" and value.get("source") != "exec")
                            or (value.get("source") == "exec" and value.get("thread_source") != "user")
                        ):
                            raise Unavailable("not_main_thread")
                        found = True
                        if fresh:
                            break
                    elif kind == "turn_context" and value.get("cwd") not in (
                        None,
                        anchor.workspace,
                    ):
                        raise Unavailable("wrong_workspace")
                    elif kind == "response_item" and matched and active == matched:
                        # On resume the CLI can persist a reasoning-effort change
                        # after the user message. This record is not a tool call.
                        reasoning = value.get("reasoning")
                        if (value.get("type") == "configuration_update"
                                and set(value) == {"type", "reasoning"}
                                and isinstance(reasoning, dict) and set(reasoning) == {"effort"}
                                and reasoning["effort"] in ("none", "minimal", "low", "medium", "high", "xhigh")):
                            continue
                        if value.get("type") not in {"message", "reasoning", "additional_tools"}:
                            used_tool = True
                    elif kind == "event_msg":
                        if value.get("thread_id") not in (None, anchor.session):
                            raise Unavailable("identity_mismatch")
                        step = value.get("type")
                        tid = value.get("turn_id")
                        if step == "task_started":
                            if active or not tid or not found:
                                raise Unavailable("thread_busy")
                            active = tid
                        elif step == "item_completed" and dispatch and active and tid == active:
                            item = value.get("item", {})
                            if matched == active and item.get("type") not in {
                                "AgentMessage",
                                "Reasoning",
                                "UserMessage",
                            }:
                                used_tool = True
                            if (
                                item.get("type") == "UserMessage"
                                and value.get("thread_id") == anchor.session
                            ):
                                for piece in item.get("content", []):
                                    text = piece.get("text", "")
                                    if (
                                        text.startswith(marker(dispatch))
                                        and digest(text) == prompt_hash
                                    ):
                                        if matched:
                                            raise Unavailable("ambiguous_receipt")
                                        matched = active
                        elif step in ("task_complete", "turn_aborted"):
                            if not tid or active != tid:
                                raise Unavailable("unverified_thread")
                            if matched and tid == matched:
                                reply = value.get("last_agent_message") or ""
                                if used_tool:
                                    receipt = Receipt(
                                        dispatch, anchor.session, "blocked", True, "unexpected_tool"
                                    )
                                elif (
                                    step == "task_complete"
                                    and isinstance(reply, str)
                                    and reply.strip()
                                ):
                                    receipt = Receipt(
                                        dispatch, anchor.session, "returned", True, artifact=reply
                                    )
                                else:
                                    receipt = Receipt(
                                        dispatch, anchor.session, "blocked", True, "no_artifact"
                                    )
                            active = ""
                            finished = True
            if not found:
                raise Unavailable("identity_mismatch")
            if not fresh and (active or not finished) and not dispatch:
                raise Unavailable("thread_busy")
            if before != _stamp(path):
                raise Unavailable("thread_changing")
            return digest(before, _stamp(Path(anchor.workspace))[:2]), receipt
        except Unavailable:
            raise
        except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError) as exc:
            raise Unavailable("unverified_thread") from exc

    def prepare(self, anchor: Anchor, *, fresh: bool = False) -> Target:
        if (
            not self.executable
            or not os.path.isabs(self.executable)
            or not os.access(self.executable, os.X_OK)
        ):
            raise Unavailable("host_unavailable")
        if fresh and not anchor.session:
            if anchor != self.new_anchor(anchor.project):
                raise Unavailable("wrong_workspace")
            stamp = digest("new", anchor.workspace)
        else:
            stamp, _ = self._read(anchor, fresh=fresh)
        return Target(
            anchor,
            fresh,
            digest(stamp, self.executable, _stamp(Path(self.executable))),
            "Codex CLI · 只读文本",
        )

    def reconcile(self, anchor: Anchor, dispatch: str, prompt_hash: str) -> Receipt:
        _, receipt = self._read(anchor, dispatch=dispatch, prompt_hash=prompt_hash)
        return receipt or Receipt(dispatch, anchor.session, "unknown", reason="no_receipt")

    def deliver(self, target: Target, dispatch: str, prompt: str, progress: Progress) -> Receipt:
        expected = target.thread
        thread = ""
        accepted = running = terminal = failed = False
        artifact = ""

        def handle(event: dict[str, Any]) -> None:
            nonlocal accepted, running, terminal, artifact, failed, thread
            kind = event["type"]
            if terminal or failed:
                raise ValueError
            if kind == "thread.started":
                tid = event["thread_id"]
                if (
                    thread
                    or not _UUID.fullmatch(tid)
                    or (
                        (expected and tid != expected)
                        or (target.fresh and tid == target.anchor.session)
                    )
                ):
                    raise ValueError
                thread = tid
            elif kind == "turn.started":
                if not thread or accepted:
                    raise ValueError
                accepted = True
                if not progress("accepted", thread):
                    raise _RevokedInFlight("dispatch_revoked")
            elif kind in {"item.started", "item.updated", "item.completed"}:
                item = event["item"]
                # CLI 0.177 and 0.180 can emit these startup diagnostics
                # before the first turn. Neither acknowledges the prompt.
                if (
                    thread
                    and not accepted
                    and kind == "item.completed"
                    and item.get("type") == "error"
                    and (
                        str(item.get("message", "")).startswith(_DISABLED)
                        or (
                            item.get("severity") == "warning"
                            and _MODEL_FALLBACK.fullmatch(str(item.get("message", "")))
                        )
                    )
                ):
                    return
                if not accepted:
                    raise ValueError
                if not running and not progress("running", thread):
                    raise _RevokedInFlight("dispatch_revoked")
                running = True
                if item.get("type") not in {"agent_message", "reasoning"}:
                    raise Unavailable("unexpected_tool")
                if (
                    kind == "item.completed"
                    and item.get("type") == "agent_message"
                    and item.get("phase") == "final_answer"
                ):
                    if artifact:
                        raise ValueError
                    artifact = item["text"]
            elif kind == "turn.completed":
                if not accepted:
                    raise ValueError
                terminal = True
            elif kind == "turn.failed":
                failed = True
            elif kind not in {"error", "warning"}:
                raise ValueError

        args = [self.executable, *_TEXT_ARGS]
        if expected:
            args.extend(["resume", expected])
        try:
            if (
                not prompt.startswith(marker(dispatch))
                or self.prepare(target.anchor, fresh=target.fresh) != target
            ):
                raise Unavailable("thread_changing")
            if target.fresh and not target.anchor.session:
                folder = Path(target.anchor.workspace)
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                if folder.resolve() != folder:
                    raise Unavailable("wrong_workspace")
            code = _drive(
                [*args, "-"], target.anchor.workspace, self.home, prompt, self.timeout, handle,
                progress.check if isinstance(progress, GuardedProgress) else None,
            )
            if accepted and isinstance(progress, GuardedProgress):
                # The CLI may finish within a heartbeat. A newly paused
                # host defers the native read to explicit reconciliation.
                progress.check(False)
        except _RevokedInFlight as exc:
            return Receipt(dispatch, thread or expected, "unknown", accepted, str(exc))
        except Unavailable as exc:
            return Receipt(
                dispatch,
                thread or expected,
                "unknown" if accepted else "blocked",
                accepted,
                str(exc),
            )
        except (TimeoutError, subprocess.TimeoutExpired):
            return Receipt(dispatch, thread or expected, "unknown", accepted, "timeout")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return Receipt(dispatch, thread or expected, "unknown", accepted, "unverified_receipt")
        if failed:
            return Receipt(dispatch, thread or expected, "blocked", accepted, "host_failed")
        if code or not terminal or not isinstance(artifact, str):
            return Receipt(dispatch, thread or expected, "unknown", accepted, "no_receipt")
        if not artifact.strip():
            return Receipt(dispatch, thread, "blocked", accepted, "no_artifact")
        # A JSON stream on its own cannot prove that the right, text-only turn
        # was persisted to the original thread. Cross-check its native record.
        anchor = (
            replace(target.anchor, session=thread, origin="automation")
            if target.fresh
            else target.anchor
        )
        try:
            actual = self.reconcile(anchor, dispatch, digest(prompt))
        except Unavailable:
            actual = None
        if actual and actual.status == "blocked":
            return actual
        if not actual or not actual.accepted or actual.artifact.strip() != artifact.strip():
            return Receipt(dispatch, thread, "unknown", True, "unverified_receipt")
        return actual
