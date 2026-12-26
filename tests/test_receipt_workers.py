"""Verify the same, ordered local comparison under concurrent parsing."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from context_collectors import capture_audit
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat.parsers import parse_codex_file
from context_hub.store import HubStore


def _rollout(path: Path, number: int) -> None:
    stamp = datetime.fromtimestamp(int(time.time() / 3600) * 3600 - 3600, UTC).isoformat()
    session = f"sample-{number}"
    msg = {
        "type": "item_completed",
        "thread_id": session,
        "item": {
            "id": "row",
            "type": "UserMessage",
            "content": [{"type": "text", "text": "Synthetic private body"}],
        },
    }
    path.write_text(
        json.dumps({"type": "session_meta", "timestamp": stamp, "payload": {"id": session}})
        + "\n"
        + json.dumps({"type": "event_msg", "timestamp": stamp, "payload": msg})
        + "\n"
    )


@pytest.fixture
def archive(tmp_path, monkeypatch):
    data = tmp_path / "data"
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    paths = []
    store = HubStore(data)
    try:
        for n in range(12):
            f = sessions / f"rollout-{n}.jsonl"
            _rollout(f, n if n < 10 else n - 4)
            if n == 7:
                f.write_text(f.read_text() + "broken\n")
            paths.append(f)
            if n == 0:
                continue
            st = f.stat()
            store.set_collector_checkpoint(
                "ai_chat",
                f"codex:{f}",
                inode=st.st_ino,
                file_size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                byte_offset=st.st_size - int(n == 1),
            )
        for n in (2, 3, 5):
            (one,) = parse_codex_file(paths[n])
            store.ingest_event(one)
        store.delete_raw(
            next(
                e["id"]
                for e in store.list_raw()
                if e["provenance"]["source_id"].startswith("sample-5:")
            )
        )
    finally:
        store.close()
    module = AIChatCollector(paths=AIChatPaths(codex_sessions=sessions))
    monkeypatch.setattr(capture_audit, "AIChatCollector", lambda **kw: module)
    return data, paths


def test_ordered_receipts_equal_and_local_only(archive, monkeypatch):
    data, paths = archive
    paths[3].write_text("")  # Changed after enrollment.
    before = {p: p.read_bytes() for p in paths}

    def snapshot():
        result = capture_audit.compare_capture(data, "ai_chat", days=30)
        result.pop("since_ms")
        result.pop("through_ms")
        return result

    monkeypatch.setattr(capture_audit, "_parallel", lambda inputs: False)
    serial = snapshot()
    assert serial["status"] == "partial" and serial["sources"]["compared"] == 9
    monkeypatch.setattr(capture_audit, "_parallel", lambda inputs: True)
    assert serial["sources"]["duplicate"] == 2
    assert serial["counts"]["deleted"] == 1
    assert serial["sources"]["malformed_lines"] == 1
    parallel = snapshot()
    assert parallel == serial
    assert before == {p: p.read_bytes() for p in paths}
    assert str(data) not in json.dumps(parallel)


def test_pausing_while_readers_are_live_drops_all_results(archive, monkeypatch):
    from contextlib import contextmanager

    from context_collectors import capture_rollouts as workers

    monkeypatch.setattr(capture_audit, "_parallel", lambda _: True)
    data, _ = archive
    live = []
    original = workers._reader
    receive = workers._validate

    @contextmanager
    def watch():
        with original() as reader:
            live.append(reader)
            yield reader

    def suspend(raw, *args):
        assert b"Synthetic private body" not in raw
        assert b"sample-" not in raw and b"rollout" not in raw
        assert str(data).encode() not in raw
        (data / "privacy_pause.json").write_text('{"paused":true}')
        return receive(raw, *args)

    monkeypatch.setattr(workers, "_reader", watch)
    monkeypatch.setattr(workers, "_validate", suspend)
    res = capture_audit.compare_capture(data, "ai_chat", days=30)
    assert len(live) == 3 and all(p.poll() is not None for p in live)
    assert res["status"] == "disabled_or_paused"
    assert "counts" not in res and "sources" not in res


def test_worker_enrollment_and_no_path_arguments(archive, monkeypatch):
    from context_collectors import capture_rollouts as workers

    data, paths = archive
    payload = paths[6]
    st = payload.stat()
    enrolled = (st.st_mtime_ns, st.st_ino, st.st_size, payload)
    monkeypatch.setenv("PYTHONPATH", str(data))
    monkeypatch.setenv("UNRELATED_PRIVATE_SETTING", "hidden")
    original = workers.subprocess.Popen

    def spawn(command, **kw):
        assert "-I" in command and "-B" in command
        assert command[-2:] == ["-m", "context_collectors.capture_rollouts"]
        assert str(data) not in str(command)
        assert str(payload) not in str(command)
        assert "PYTHONPATH" not in kw["env"] and "UNRELATED_PRIVATE_SETTING" not in kw["env"]
        return original(command, **kw)

    monkeypatch.setattr(workers.subprocess, "Popen", spawn)
    with workers._reader() as reader:
        # A pause must also stop decompression children on POSIX.
        assert os.getpgid(reader.pid) == reader.pid

    def unexpected(*args):
        pytest.fail("unexpected fallback")

    monkeypatch.setattr(workers, "_inspect_file", unexpected)
    end = int(time.time() * 1000)
    assert len(list(workers.ordered(data, [enrolled], 0, end))[0][1]) == 1
    sibling = payload.with_suffix(".moved")
    payload.rename(sibling)
    payload.symlink_to(sibling)
    assert list(workers.ordered(data, [enrolled], 0, end)) == ["changed_during_read"]


@pytest.mark.parametrize("failure", ["startup", "framing", "oversize", "timeout"])
@pytest.mark.parametrize("owner", [False, True], ids=["cli", "owner"])
def test_worker_transport_failure_retries_only_for_cli(archive, monkeypatch, failure, owner):
    from threading import Event

    from context_collectors import capture_rollouts as workers

    data, _ = archive
    monkeypatch.setattr(capture_audit, "_parallel", lambda _: False)
    expected = capture_audit.compare_capture(data, "ai_chat", days=30)
    monkeypatch.setattr(capture_audit, "_parallel", lambda _: True)

    def fail(*args, **kw):
        raise OSError("No transport")

    if failure == "startup":
        monkeypatch.setattr(workers, "_reader", fail)
    if failure == "oversize":
        monkeypatch.setattr(workers, "_MAX_REPLY", 5)
    if failure == "timeout":
        monkeypatch.setattr(workers, "_TIMEOUT", 0)
    if failure == "framing":
        # Force a commit before the next frame, regardless of reader order.
        monkeypatch.setattr(workers, "_MAX_AHEAD", 1)
        base = workers._validate
        applied = []

        def invalid(buf, *args):
            # Deliver at least one input, then lose a reply mid-scan.
            if applied:
                return base(b'{"unexpected":"value"}', *args)
            return base(buf, *args)

        record = capture_audit._record

        def accepted(*args):
            applied.append(True)
            return record(*args)

        monkeypatch.setattr(capture_audit, "_record", accepted)
        monkeypatch.setattr(workers, "_validate", invalid)
    if owner:
        def unexpected(*args):
            pytest.fail("A cancellable comparison retried in the parent")

        monkeypatch.setattr(workers, "_inspect_file", unexpected)
        with capture_audit.stop_comparison_on(Event()):
            res = capture_audit.compare_capture(data, "ai_chat", days=30)
        assert res["status"] == "comparison_failed"
        assert "counts" not in res and "sources" not in res
        return
    res = capture_audit.compare_capture(data, "ai_chat", days=30)
    for field in ("status", "sources", "counts"):
        assert res[field] == expected[field]


@pytest.mark.skipif(os.name != "posix", reason="Only POSIX readers use process groups")
def test_disconnect_during_single_reader_timeout_takes_precedence(tmp_path, monkeypatch):
    from threading import Event

    from context_collectors import capture_rollouts as workers

    cancel = Event()
    jobs = [(0, 1, 8, tmp_path / "rollout-1.jsonl.zst")]

    def timeout(*args):
        cancel.set()
        raise TimeoutError

    monkeypatch.setattr(workers, "_readers", timeout)
    with capture_audit.stop_comparison_on(cancel), pytest.raises(capture_audit._Blocked):
        list(capture_audit._receipts(tmp_path, jobs, 0, 1))


def test_does_not_launch_for_small_archives_or_limited_cpu(tmp_path, monkeypatch):
    jobs = [(0, i, 1024 * 1024 * 2, tmp_path / str(i)) for i in range(25)]
    monkeypatch.setattr(capture_audit.os, "cpu_count", lambda: 2)
    assert not capture_audit._parallel(jobs)
    monkeypatch.setattr(capture_audit.os, "cpu_count", lambda: 8)
    assert not capture_audit._parallel(jobs[:20])
    assert not capture_audit._parallel([(0, 0, 7, tmp_path)] * 50)
    if capture_audit.os.name == "posix":
        assert capture_audit._parallel(jobs)


@pytest.mark.parametrize(
    "invalid",
    [
        ["untrusted", [], 0, 0],
        [False, [], 0, 0],
        [0, [], 1, 0],
        [0, [], 0, True],
        [0, [["sample", 2, True, True, "1" * 64, "user", 2]], 0, 0],
        [0, [["0" * 64, 1, False, False, "1" * 64, "assistant", 1]], 0, 0],
        [0, [["0" * 64, 2, "yes", True, "1" * 64, "user", 3]], 0, 0],
        [0, ["row"], 0, 0],
        [0, [[None, 2, True, False, "1" * 64, "user", 3]], 0, 0],
        [0, [["0" * 64, 2, True, False, "untrusted", "user", 3]], 0, 0],
        [0, [["0" * 64, 2, True, False, "1" * 64, "untrusted", 3]], 0, 0],
        [0, [["0" * 64, 2, True, False, "1" * 64, "user", False]], 0, 0],
    ],
)
def test_worker_reply_is_bounded_to_valid_identity_facts(invalid):
    from context_collectors.capture_rollouts import _validate

    with pytest.raises(ValueError):
        _validate(json.dumps([*invalid, 0, 0]).encode(), 2, 10)


def test_buffered_result_is_rechecked_before_counting(archive, monkeypatch):
    from context_collectors import capture_rollouts as workers

    root, paths = archive
    # Simulate a source changing after the worker finished but before its turn
    # in the ordered merge. The original stale identities must not be counted.
    baseline = capture_audit.compare_capture(root, "ai_chat", days=30)

    def racing(root, jobs, start, end):
        receipts = [capture_audit._inspect_file(job, start, end) for job in jobs]
        paths[7].write_text("changed\n")
        yield from receipts

    monkeypatch.setattr(capture_audit, "_parallel", lambda _: True)
    monkeypatch.setattr(workers, "ordered", racing)
    result = capture_audit.compare_capture(root, "ai_chat", days=30)
    assert result["sources"]["changed_during_read"] == 1
    assert result["sources"]["compared"] == baseline["sources"]["compared"] - 1
    assert result["sources"]["malformed_lines"] == 0


def test_large_valid_reply_uses_multiple_pipe_reads(tmp_path, monkeypatch):
    from context_collectors import capture_rollouts as workers

    root = tmp_path / "data"
    root.mkdir()
    path = tmp_path / "rollout-large.jsonl"
    _rollout(path, 11)
    metadata, body = path.read_text().splitlines()
    sample = json.loads(body)
    with path.open("w") as f:
        print(metadata, file=f)
        for i in range(1400):
            sample["payload"]["item"]["id"] = f"row-{i}"
            sample["payload"]["item"]["content"][0]["text"] = f"Synthetic instruction {i}"
            print(json.dumps(sample), file=f)
    st = path.stat()
    job = (st.st_mtime_ns, st.st_ino, st.st_size, path)
    end = int(time.time() * 1000)
    expected = capture_audit._inspect_file(job, 0, end)
    assert len(expected[1]) == 1400

    def no_fallback(*args):
        pytest.fail("A complete multi-read reply was lost")

    monkeypatch.setattr(workers, "_inspect_file", no_fallback)
    assert list(workers.ordered(root, [job], 0, end)) == [expected]


@pytest.mark.skipif(os.name != "posix", reason="Only POSIX readers use process groups")
@pytest.mark.parametrize("exit_mode", ["controller_exit", "reader_exit", "cancel"])
def test_reader_group_releases_a_blocked_decoder(tmp_path, exit_mode):
    """The decoder can outlive its reader even after receiving SIGTERM."""
    import fcntl
    import subprocess
    import sys

    root = tmp_path / "data"
    root.mkdir()
    sample = tmp_path / "rollout-blocked.jsonl.zst"
    sample.write_bytes(b"fixture")
    # A private test decoder holds a lock until its process exits. Probing
    # the lock also works when a container init hasn't reaped a zombie yet.
    decoder = tmp_path / "zstd"
    decoder.write_text(
        "#!/usr/bin/env python3\n"
        "import fcntl, pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "parent = pathlib.Path(__file__).parent\n"
        "lock = (parent/'held').open('a')\n"
        "fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "(parent/'ready').touch()\n"
        "deadline = time.monotonic() + 30\n"
        "while not (parent/'stop').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
    )
    decoder.chmod(0o700)
    controller = """
import json, os, signal, subprocess, sys
from pathlib import Path
from context_collectors.capture_rollouts import _reader
base = Path(sys.argv[1])
path = base / 'rollout-blocked.jsonl.zst'
st = path.stat()
# Production uses an in-process decoder. Inject one stuck descendant to
# exercise process group cleanup without making the production reader run
# an executable from PATH.
original = subprocess.Popen
def spawn(command, **kwargs):
    program = '''
import subprocess, sys
from contextlib import contextmanager
from context_collectors.ai_chat import parsers
from context_collectors.capture_rollouts import _worker
@contextmanager
def blocked(path):
    subprocess.run([sys.executable, str(path.parent / "zstd")], check=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    yield ()
parsers.open_maybe_zstd = blocked
_worker()
'''
    assert command[-2:] == ['-m', 'context_collectors.capture_rollouts']
    return original(command[:-2] + ['-c', program], **kwargs)
subprocess.Popen = spawn
with _reader() as proc:
    print(proc.pid, flush=True)
    request = [str(base / 'data'), 0, 1, st.st_mtime_ns, st.st_ino, st.st_size, str(path)]
    proc.stdin.write((json.dumps(request) + '\\n').encode())
    sys.stdin.readline()
    if sys.argv[2] == "controller_exit":
        os._exit(0)
    if sys.argv[2] == "reader_exit":
        os.kill(proc.pid, signal.SIGKILL)
        assert proc.stdout.read(1) == b""  # Observe EOF without reaping the leader.
"""
    env = {**os.environ, "PATH": f"{tmp_path}:{Path(sys.executable).parent}:{os.environ['PATH']}"}
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", controller, str(tmp_path), exit_mode],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
    ) as owner:
        reader = int(owner.stdout.readline())
        try:
            deadline = time.monotonic() + 12
            while not (tmp_path / "ready").is_file():
                assert time.monotonic() < deadline, "worker did not reach the synthetic decoder"
                time.sleep(0.02)
            assert os.getpgid(reader) == reader == os.getsid(reader)
            with (tmp_path / "held").open() as lock:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                owner.stdin.close()
                assert owner.wait(timeout=5) == 0
                deadline = time.monotonic() + 3
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        assert time.monotonic() < deadline, "decoder outlived the audit owner"
                        time.sleep(0.02)
        finally:
            (tmp_path / "stop").touch()
            if owner.poll() is None:
                owner.kill()


@pytest.mark.skipif(os.name != "posix", reason="Only POSIX readers use process groups")
def test_reader_never_signals_a_reaped_pid(monkeypatch):
    from context_collectors import capture_rollouts as workers

    def unexpected(*args):
        pytest.fail("A reaped group leader's PID may have been reused")

    with workers._reader() as reader:
        reader.stdin.close()
        assert reader.wait(timeout=10) == 0
        monkeypatch.setattr(workers.os, "killpg", unexpected)


@pytest.mark.skipif(os.name != "posix", reason="Only POSIX readers use process groups")
@pytest.mark.parametrize("suffix,size", [(".jsonl.zst", 8), (".jsonl", 4 * 1024**2)])
def test_serial_owner_check_is_interruptible_without_changing_cli(tmp_path, monkeypatch, suffix, size):
    from threading import Event

    from context_collectors import capture_rollouts

    monkeypatch.setattr(capture_audit.os, "cpu_count", lambda: 2)
    jobs = [(0, 1, size, tmp_path / ("rollout-1" + suffix))]
    calls = []

    def isolated(root, items, start, end, *, single=False):
        calls.append((items, single))
        yield [0, [], 0, 0]

    monkeypatch.setattr(capture_rollouts, "ordered", isolated)
    monkeypatch.setattr(capture_audit, "_inspect_file", lambda *a: "serial")
    cancel = Event()
    with capture_audit.stop_comparison_on(cancel):
        assert list(capture_audit._receipts(tmp_path, jobs, 0, 1)) == [[0, [], 0, 0]]
        assert calls == [(jobs, True)]
        cancel.set()
        with pytest.raises(capture_audit._Blocked):
            capture_audit._check(tmp_path, "ai_chat")
    assert list(capture_audit._receipts(tmp_path, jobs, 0, 1)) == ["serial"]
    assert len(calls) == 1
