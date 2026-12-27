"""Bounded, short-lived readers for large local receipt comparisons.

Only the parent owns a SQLite connection. A pipe carries one enrolled file at a
time; replies contain digests and role flags, never text, labels or raw IDs.
Use the installed module in isolated mode, not fork or an import of the
caller's main script. The CLI can fall back to the serial reader.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from threading import Thread

from .ai_chat.parsers import _CODEX_DEDUP_WINDOW_MS
from .capture_audit import _Blocked, _check, _inspect_file, _stop

_WORKERS = 3
_MAX_REPLY = 8 * 1024 * 1024
_MAX_AHEAD = 48
_TIMEOUT = 120
_ERRORS = {"changed_during_read", "incomplete_read", "read_errors"}


def _watch_owner(fd: int) -> None:
    # The controller is the only writer. stdin can stay busy inside a
    # decoder, so its EOF alone cannot bound the lifetime of this group.
    try:
        os.read(fd, 1)
    finally:
        pid = os.getpid()
        if pid == os.getpgrp() == os.getsid(0):
            os.killpg(pid, signal.SIGKILL)
        os._exit(1)


def _worker() -> None:
    owner = int(os.environ.pop("_RECEIPT_OWNER_FD"))
    os.set_inheritable(owner, False)
    Thread(target=_watch_owner, args=(owner,), daemon=True).start()
    for request in sys.stdin.buffer:
        root, start, end, mtime, inode, size, path = json.loads(request)
        try:
            _check(Path(root), "ai_chat")
            result = _inspect_file((mtime, inode, size, Path(path)), start, end)
        except _Blocked:
            result = "paused"
        print(json.dumps(result, separators=(",", ":")), flush=True)


def _validate(raw: bytearray, start: int, end: int) -> list | str:
    reply = json.loads(raw)
    if reply == "paused":
        raise _Blocked
    if isinstance(reply, str) and reply in _ERRORS:
        return reply
    if not isinstance(reply, list) or len(reply) != 6:
        raise ValueError
    malformed, turns, pending, undated, unrecognized, uncertain = reply
    if not isinstance(turns, list) or any(
        type(x) is not int or not 0 <= x < 2**53 for x in (malformed, pending, undated, unrecognized, uncertain)
    ) or pending or uncertain > len(turns):
        raise ValueError
    for item in turns:
        if not isinstance(item, list) or len(item) not in (7, 8):
            raise ValueError
        digest, stamp, sub, owner, body, role, order = item[:7]
        proofs = body if isinstance(body, list) and len(body) == 3 else [body]
        if (
            not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or any(not isinstance(proof, str) or not re.fullmatch("[0-9a-f]{64}", proof) for proof in proofs)
            or role not in ("user", "assistant", "tool")
            or type(order) is not int or order < 1
            or type(stamp) is not int
            or not start <= stamp <= end
            or type(sub) is not bool
            or type(owner) is not bool
        ):
            raise ValueError
        if len(item) == 8:
            copies = item[7]
            if role == "tool" or not isinstance(copies, list) or not 1 <= len(copies) <= 2:
                raise ValueError
            for copy in copies:
                if (not isinstance(copy, list) or len(copy) != 3
                        or not isinstance(copy[0], str) or not re.fullmatch("[0-9a-f]{64}", copy[0])
                        or type(copy[1]) is not int or not start <= copy[1] <= stamp
                        or stamp - copy[1] > _CODEX_DEDUP_WINDOW_MS
                        or type(copy[2]) is not int or not 1 <= copy[2] < order):
                    raise ValueError
    return reply


@contextmanager
def _reader():
    env = {
        key: os.environ[key]
        for key in ("HOME", "PATH", "TZ", "LANG", "TMPDIR", "CFFIXED_USER_HOME")
        if key in os.environ
    }
    cmd = [sys.executable, "-I", "-B", "-m", "context_collectors.capture_rollouts"]
    with ExitStack() as lifetime:
        owner, keepalive = os.pipe()
        lifetime.callback(os.close, keepalive)
        try:
            proc = lifetime.enter_context(subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={**env, "_RECEIPT_OWNER_FD": str(owner)},
                pass_fds=(owner,),
                start_new_session=True,
                bufsize=0,
            ))
        finally:
            os.close(owner)
        try:
            yield proc
        finally:
            # These isolated readers have no writes to flush. Stop the whole
            # group, including any decoder that outlived the leader, before
            # Popen.__exit__ reaps it. Even poll() can release its PID.
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)


def _readers(root: Path, jobs: list, start: int, end: int, single: bool) -> Iterator:
    sent = done = ready_bytes = 0
    active = {}
    ready = {}
    with ExitStack() as lifetime:
        sel = lifetime.enter_context(selectors.DefaultSelector())
        _check(root, "ai_chat")
        limit = min(len(jobs), 1 if single else _WORKERS)
        idle = [lifetime.enter_context(_reader()) for _ in range(limit)]
        while done < len(jobs):
            # A large transcript should not stall every reader. Bound both
            # the number of out-of-order files and their serialized size.
            while idle and sent < min(len(jobs), done + _MAX_AHEAD) and ready_bytes < _MAX_REPLY:
                _check(root, "ai_chat")
                proc = idle.pop()
                mtime, inode, size, path = jobs[sent]
                request = (
                    json.dumps([str(root), start, end, mtime, inode, size, str(path)]).encode()
                    + b"\n"
                )
                if proc.stdin.write(request) != len(request):
                    raise OSError
                active[proc] = (sent, bytearray(), time.monotonic())
                sel.register(proc.stdout, selectors.EVENT_READ, proc)
                sent += 1
            _check(root, "ai_chat")
            if any(time.monotonic() - t > _TIMEOUT for _, _, t in active.values()):
                raise TimeoutError
            for key, _ in sel.select(timeout=0.25):
                proc = key.data
                index, buf, _ = active[proc]
                chunk = os.read(key.fd, 65536)
                if not chunk or len(buf) + len(chunk) > _MAX_REPLY:
                    raise OSError
                buf.extend(chunk)
                if chunk.endswith(b"\n"):
                    ready[index] = _validate(buf, start, end), len(buf)
                    ready_bytes += len(buf)
                    sel.unregister(proc.stdout)
                    del active[proc]
                    idle.append(proc)
            while done in ready:
                _check(root, "ai_chat")
                result, size = ready.pop(done)
                ready_bytes -= size
                yield result
                done += 1


def ordered(root: Path, jobs: list, start: int, end: int, *, single: bool = False) -> Iterator:
    """Commit in input order. Only the CLI retries unreported files locally."""
    done = 0
    try:
        for result in _readers(root, jobs, start, end, single):
            yield result
            done += 1
        return
    except (OSError, ValueError):
        # A stalled decoder in the parent cannot be stopped on disconnect.
        if _stop.get() is not None:
            _check(root, "ai_chat")
            raise
    for item in jobs[done:]:
        _check(root, "ai_chat")
        yield _inspect_file(item, start, end)


if __name__ == "__main__":
    try:
        _worker()
    except Exception:
        # A source or decoder error must never log the path, message or input.
        raise SystemExit(1) from None
