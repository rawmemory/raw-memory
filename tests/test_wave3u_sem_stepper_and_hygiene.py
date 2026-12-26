"""Wave 3U-1 regression suite:
1. `#545` P1-2: Strictly offline local ONNX readiness check, bounded `_SemanticBackfillStepper`
   in `collectors/cli.py:watch` (disk-guarded, serialized with `relations_backfill`, cooldown/lock
   aware, isolated error logging), plus best-effort bounded semantic nudge after `voice_fast_path`.
2. `#581` P1-7: `list_projects(agent=True)` suppresses `va=0` voice-only projects, enforces
   case-insensitive `vault`/`vault.*` exclusion, recomputes `last_activity_ms` accurately, and
   avoids calling `rm_voice_allowed` on non-voice rows.
3. `#536` P1-3: `prune_old_dream_runs(data_dir, keep_latest=14, max_age_days=30)` safely bounds
   `dream_runs/` retention across mixed prefixes while refusing symlinks and protecting active
   run directories & active lock files, wired best-effort at the end of `run_daily_dream`.
4. `#539` P2-9: `_insert_link` skips `local_only` and `vault`/`vault.*` raw events on write
   while preserving legitimate links between `shareable` and `redacted` events.
"""

from __future__ import annotations

import json
import os
import sqlite3
import struct
import sys
import time
import types
from collections import namedtuple
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from context_collectors import cli as collectors_cli
from context_hub import dream_runner, mobile_sync, semantic, voice_fast_path
from context_hub import store as store_mod
from context_hub.dream_runner import (
    DREAM_LOCK_FILENAME,
    VOICE_FAST_PATH_LOCK_FILENAME,
    prune_old_dream_runs,
    run_daily_dream,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, is_local_semantic_model_ready
from context_hub.voice_fast_path import (
    VOICE_FAST_PATH_STATE_FILENAME,
    load_voice_fast_path_state,
    run_voice_fast_path,
)

_DiskUsage = namedtuple("_DiskUsage", ("total", "used", "free"))
_GIB = 1024**3


def _fake_embed_vectors(texts: list[str], **_kwargs: Any) -> Any:
    """Deterministic lightweight vector batch avoiding ONNX inference or network I/O."""
    dim = 4
    rows = []
    for idx, t in enumerate(texts):
        h = float((abs(hash(t)) % 97) + 1 + idx)
        rows.append(struct.pack(f"<{dim}f", h, 1.0, 0.5, 0.25))

    class _Batch:
        ndim = 2
        shape = (len(rows), dim)

        def __getitem__(self, i: int) -> bytes:
            return rows[i]

    return _Batch()


def _make_ev(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = None,
    title: str = "Engineering note",
    text: str = "Substantive engineering discussion content for semantic indexing and linking.",
    t_start: int | None = None,
    t_end: int | None = None,
    valid_until: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict[str, Any] | None = None,
    spans: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
    device_id: str = "mac-test",
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    content: dict[str, Any] = {"title": title, "text": text}
    if spans is not None:
        content["spans"] = spans
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=t_end if t_end is not None else ts + 1000,
        valid_until=valid_until,
        device_id=device_id,
        actor=actor,
        project=project,
        episode_id=episode_id,
        content=content,
        context=dict(context or {}),
        provenance=Provenance(
            connector=f"test-{source}",
            source_id=f"src-{ev_id}",
            locator=f"test://{source}/{ev_id}",
        ),
        privacy=Privacy(tier=privacy),
        links=list(links or []),
    )


def _seed_pending_voice_clip(
    store: HubStore,
    *,
    ev_id: str,
    sid: str,
    t1: str,
    t2: str,
    age_minutes: int = 25,
    project: str | None = None,
) -> str:
    end_ms = now_ms() - age_minutes * 60_000
    ev = store.ingest_event(
        _make_ev(
            ev_id,
            source="voice",
            kind="transcript_segment",
            actor="unknown",
            project=project,
            title=t1[:48],
            text=f"{t1} {t2}",
            t_start=end_ms - 40_000,
            t_end=end_ms,
            context={
                "session_id": sid,
                "capture_mode": "always_on",
                "duration_seconds": 40.0,
                "speech_ratio": 0.65,
                "time_zone": "UTC",
            },
            spans=[
                {"text": t1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                {"text": t2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
            ],
        ),
        write_l0=False,
        sync_md=False,
    )
    return str(ev["event"]["id"])


# ===========================================================================
# 1. #545 P1-2: Offline Local ONNX Readiness & `_SemanticBackfillStepper`
# ===========================================================================


def test_is_local_semantic_model_ready_offline_probe_and_zero_dir_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`is_local_semantic_model_ready` checks cached files read-only without creating dirs or downloading."""
    model = semantic.MULTILINGUAL_EMBED_MODEL
    monkeypatch.setattr(semantic, "_MODEL_CACHE", {})
    monkeypatch.setattr(semantic, "semantic_available", lambda: True)

    class _FakeTextEmbedding:
        @staticmethod
        def list_supported_models() -> list[dict[str, Any]]:
            return [
                {
                    "model": model,
                    "model_file": "model_optimized.onnx",
                    "sources": {"hf": "Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q"},
                }
            ]

    monkeypatch.setitem(
        sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=_FakeTextEmbedding)
    )

    # 1. Absent cache dir -> returns False and MUST NOT create the directory!
    missing_cache = tmp_path / "does_not_exist_cache"
    assert is_local_semantic_model_ready(model, cache_dir=missing_cache) is False
    assert not missing_cache.exists()

    # 2. Empty cache dir -> returns False
    empty_cache = tmp_path / "empty_cache"
    empty_cache.mkdir()
    assert is_local_semantic_model_ready(model, cache_dir=empty_cache) is False

    # 3. Unknown model -> fail-closed False
    assert is_local_semantic_model_ready("org/nonexistent-custom-model", cache_dir=empty_cache) is False

    # 4. Valid HF snapshot layout -> returns True
    hf_cache = tmp_path / "hf_cache"
    snap = (
        hf_cache
        / "models--Qdrant--paraphrase-multilingual-MiniLM-L12-v2-onnx-Q"
        / "snapshots"
        / "deadbeef1234"
    )
    snap.mkdir(parents=True)
    (snap / "model_optimized.onnx").write_bytes(b"fake-onnx")
    assert is_local_semantic_model_ready(model, cache_dir=hf_cache) is True

    # 5. Valid legacy tar layout -> returns True
    legacy_cache = tmp_path / "legacy_cache"
    leg_dir = legacy_cache / "fast-paraphrase-multilingual-MiniLM-L12-v2"
    leg_dir.mkdir(parents=True)
    (leg_dir / "model_optimized.onnx").write_bytes(b"fake-onnx")
    assert is_local_semantic_model_ready(model, cache_dir=legacy_cache) is True

    # 6. Runtime missing (`semantic_available() == False`) -> returns False even if files exist
    monkeypatch.setattr(semantic, "semantic_available", lambda: False)
    assert is_local_semantic_model_ready(model, cache_dir=hf_cache) is False


def test_index_semantic_incremental_offline_only_blocks_missing_model_and_sets_hf_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`offline_only=True` skips cleanly when local cache is missing and sets `HF_HUB_OFFLINE=1` when ready."""
    embed_calls: list[dict[str, Any]] = []

    def _spy_embed(texts: list[str], **kwargs: Any) -> Any:
        embed_calls.append({"n": len(texts), "hf_offline": os.environ.get("HF_HUB_OFFLINE")})
        return _fake_embed_vectors(texts, **kwargs)

    monkeypatch.setattr(semantic, "semantic_available", lambda: True)
    monkeypatch.setattr(semantic, "embed_texts_direct", _spy_embed)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)

    with closing(HubStore(tmp_path / "hub_sem_offline")) as store:
        store.ingest_event(
            _make_ev(
                "ev_sem_off_1",
                project="alpha",
                title="Offline semantic indexing verification",
                text="Ensure offline semantic backfill never triggers network model downloads.",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Model not cached locally -> clean silent skip, zero embed calls
        monkeypatch.setattr(store_mod, "is_local_semantic_model_ready", lambda *_a, **_kw: False)
        r_skip = store.index_semantic_incremental(limit=16, time_budget_s=1.0, offline_only=True)
        assert r_skip["status"] == "unavailable"
        assert r_skip["reason"] == "local_model_not_ready"
        assert r_skip["total_indexed"] == 0
        assert embed_calls == []

        # Model cached locally -> runs with HF_HUB_OFFLINE=1 and restores env cleanly
        monkeypatch.setattr(store_mod, "is_local_semantic_model_ready", lambda *_a, **_kw: True)
        r_ok = store.index_semantic_incremental(limit=16, time_budget_s=1.0, offline_only=True)
        assert r_ok["status"] == "ok"
        assert r_ok["total_indexed"] >= 2  # episode + raw
        assert embed_calls
        assert all(c["hf_offline"] == "1" for c in embed_calls)
        assert "HF_HUB_OFFLINE" not in os.environ


def test_semantic_backfill_stepper_cooldown_pause_locks_readonly_and_silent_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_SemanticBackfillStepper` enforces readiness, cooldown, locks, pause, disabled env, and read-only."""
    hub_dir = tmp_path / "hub_stepper"
    clock = {"t": 1000.0}
    calls: list[dict[str, Any]] = []

    def _spy_index(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"status": "ok", "total_indexed": 4, "has_more": True}

    with closing(HubStore(hub_dir)) as store:
        # 1. Model not ready -> clean silent skip + respects cooldown
        stepper_unready = collectors_cli._SemanticBackfillStepper(
            store,
            limit=32,
            time_budget_s=2.0,
            interval_seconds=120.0,
            ready_check=lambda: False,
            index_fn=_spy_index,
            pause_check=lambda: False,
            monotonic_fn=lambda: clock["t"],
        )
        r1 = stepper_unready.maybe_step()
        assert r1["skipped"] == "model_not_ready"
        clock["t"] += 30.0
        assert stepper_unready.maybe_step()["skipped"] == "cooldown"
        assert calls == []

        # 2. Ready stepper: runs on first tick, obeys cooldown, runs again after interval
        stepper = collectors_cli._SemanticBackfillStepper(
            store,
            limit=32,
            time_budget_s=2.0,
            interval_seconds=150.0,
            ready_check=lambda: True,
            index_fn=_spy_index,
            pause_check=lambda: False,
            monotonic_fn=lambda: clock["t"],
        )
        r2 = stepper.maybe_step()
        assert r2["status"] == "ok"
        assert len(calls) == 1
        assert calls[0]["limit"] == 32
        assert calls[0]["time_budget_s"] == 2.0
        assert calls[0]["offline_only"] is True
        assert calls[0]["agent"] is True

        clock["t"] += 60.0
        assert stepper.maybe_step()["skipped"] == "cooldown"
        assert len(calls) == 1

        # Active dream.lock blocks default pause check; dead-PID stale lock does NOT block
        clock["t"] += 150.0
        live_stepper = collectors_cli._SemanticBackfillStepper(
            store,
            interval_seconds=150.0,
            ready_check=lambda: True,
            index_fn=_spy_index,
            monotonic_fn=lambda: clock["t"],
        )
        (hub_dir / DREAM_LOCK_FILENAME).write_text(
            json.dumps({"pid": os.getpid(), "run_key": "daily-2026-12-27", "started_at": now_ms()}),
            encoding="utf-8",
        )
        assert live_stepper.maybe_step()["skipped"] == "paused"
        (hub_dir / DREAM_LOCK_FILENAME).unlink()

        (hub_dir / VOICE_FAST_PATH_LOCK_FILENAME).write_text(
            json.dumps({"pid": os.getpid(), "run_key": "voice-fast-1", "started_at": now_ms()}),
            encoding="utf-8",
        )
        assert live_stepper.maybe_step()["skipped"] == "paused"
        (hub_dir / VOICE_FAST_PATH_LOCK_FILENAME).unlink()

        # Dead PID stale lock -> does not block!
        (hub_dir / DREAM_LOCK_FILENAME).write_text(
            json.dumps({"pid": 99_999_999, "run_key": "daily-stale", "started_at": now_ms() - 999999}),
            encoding="utf-8",
        )
        assert live_stepper.maybe_step()["status"] == "ok"
        assert len(calls) == 2
        (hub_dir / DREAM_LOCK_FILENAME).unlink()

        # SQLite lock -> clean skipped="locked"
        def _locked_index(**_kw: Any) -> dict[str, Any]:
            raise sqlite3.OperationalError("database is locked")

        locked_stepper = collectors_cli._SemanticBackfillStepper(
            store,
            interval_seconds=0.0,
            ready_check=lambda: True,
            index_fn=_locked_index,
            pause_check=lambda: False,
            monotonic_fn=lambda: clock["t"],
        )
        assert locked_stepper.maybe_step()["skipped"] == "locked"

        # Env disable flag
        monkeypatch.setenv("RAW_MEMORY_SEMANTIC_BACKFILL_DISABLED", "1")
        assert stepper.maybe_step()["skipped"] == "disabled"
        monkeypatch.delenv("RAW_MEMORY_SEMANTIC_BACKFILL_DISABLED", raising=False)

    # Read-only store skips cleanly
    with closing(HubStore(hub_dir, read_only=True)) as ro_store:
        ro_stepper = collectors_cli._SemanticBackfillStepper(
            ro_store,
            ready_check=lambda: True,
            index_fn=_spy_index,
            pause_check=lambda: False,
        )
        assert ro_stepper.maybe_step()["skipped"] == "read_only"


def test_cli_watch_on_tick_serializes_semantic_backfill_disk_guard_and_error_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`watch:_on_tick` pauses both backfills under <1 GiB, serializes them, yields on lock, and isolates errors."""
    hub_dir = tmp_path / "hub_watch_sem"
    HubStore(hub_dir).close()

    monkeypatch.setattr(collectors_cli, "_build_collectors", lambda *a, **kw: [])
    monkeypatch.setattr(mobile_sync, "sync_if_enabled", lambda _store: {"ok": True, "skipped": True})

    # Tick 1: 0.5 GiB (pause both)
    # Tick 2: 8 GiB + rel returns locked (sem yields!)
    # Tick 3: 8 GiB + rel ok -> sem runs AFTER rel completes (strict serialization!)
    # Tick 4: 8 GiB + sem raises RuntimeError with secret -> isolated + sanitized log, curation still runs!
    free_seq = [int(0.5 * _GIB), 8 * _GIB, 8 * _GIB, 8 * _GIB]
    tick_idx = {"i": 0}
    trace: list[str] = []
    fake_tok = "sk-" + "proj-supersecret1234567890abcd"

    def _disk_probe(_path: Path) -> _DiskUsage:
        cur = free_seq[min(tick_idx["i"], len(free_seq) - 1)]
        return _DiskUsage(100 * _GIB, 100 * _GIB - cur, cur)

    monkeypatch.setattr(collectors_cli.shutil, "disk_usage", _disk_probe)

    class _TraceRel:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def maybe_step(self) -> dict[str, Any]:
            t = tick_idx["i"]
            trace.append(f"rel:start:{t}")
            trace.append(f"rel:end:{t}")
            if t == 1:
                return {"ok": False, "skipped": "locked", "processed": 0}
            return {"ok": True, "completed": False, "processed": 5}

    class _TraceSem:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def maybe_step(self) -> dict[str, Any]:
            t = tick_idx["i"]
            trace.append(f"sem:start:{t}")
            if t == 3:
                raise RuntimeError(f"onnx failure at /Users/alice/private.db key={fake_tok}")
            trace.append(f"sem:end:{t}")
            return {"status": "ok", "total_indexed": 3}

    class _TraceCuration:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def maybe_dispatch(self) -> str | None:
            trace.append(f"cur:{tick_idx['i']}")
            return None

        def close(self) -> None:
            pass

    monkeypatch.setattr(collectors_cli, "_RelationsBackfillTicker", _TraceRel)
    monkeypatch.setattr(collectors_cli, "_SemanticBackfillStepper", _TraceSem)
    monkeypatch.setattr(collectors_cli, "_BackgroundCurationDispatcher", _TraceCuration)

    def _fake_watch(_cols: Any, _sink: Any, _cp: Any, *, on_tick: Any, **_kw: Any) -> list[Any]:
        for idx in range(4):
            tick_idx["i"] = idx
            on_tick([])
        return []

    monkeypatch.setattr(collectors_cli, "watch_collectors", _fake_watch)
    rc = collectors_cli.main(["--data-dir", str(hub_dir), "watch", "--collector", "window"])
    assert rc == 0

    # Tick 0 (< 1 GiB): neither rel nor sem ran; curation still ran
    assert "rel:start:0" not in trace
    assert "sem:start:0" not in trace
    assert "cur:0" in trace

    # Tick 1 (rel locked): sem yielded cleanly
    assert "rel:end:1" in trace
    assert "sem:start:1" not in trace

    # Tick 2 (healthy): strict sequential order rel:start -> rel:end -> sem:start -> sem:end -> cur
    i_rs, i_re, i_ss, i_se, i_c = (
        trace.index("rel:start:2"),
        trace.index("rel:end:2"),
        trace.index("sem:start:2"),
        trace.index("sem:end:2"),
        trace.index("cur:2"),
    )
    assert i_rs < i_re < i_ss < i_se < i_c

    # Tick 3 (sem raises): isolated, cur:3 still ran, error logged sanitized!
    assert "sem:start:3" in trace
    assert "cur:3" in trace
    err = capsys.readouterr().err
    assert "hook 'semantic_backfill'" in err
    assert "/Users/alice" not in err
    assert fake_tok not in err


# ===========================================================================
# 2. #545 P1-2: Voice Fast-Path Bounded Offline Semantic Nudge
# ===========================================================================


def test_voice_fast_path_commit_nudges_offline_semantic_index_for_attributed_clips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Newly attributed `dialogue` clips & parent episodes are indexed immediately; `ambient_media` stays excluded."""
    monkeypatch.setattr(semantic, "semantic_available", lambda: True)
    monkeypatch.setattr(semantic, "embed_texts_direct", _fake_embed_vectors)
    monkeypatch.setattr(store_mod, "is_local_semantic_model_ready", lambda *_a, **_kw: True)
    monkeypatch.setattr(voice_fast_path, "sync_if_enabled", lambda *_a, **_kw: {"ok": True})

    with closing(HubStore(tmp_path / "hub_vfp_sem")) as store:
        ev_dlg = _seed_pending_voice_clip(
            store,
            ev_id="ev_vfp_dlg",
            sid="sid-vfp-dlg",
            t1="下周二产品评审我们先把离线语义索引的开关默认打开。",
            t2="同意，先确保本地模型存在才索引，绝不触发联网下载。",
            project="proj-voice-sem",
        )
        ev_amb = _seed_pending_voice_clip(
            store,
            ev_id="ev_vfp_amb",
            sid="sid-vfp-amb",
            t1="欢迎大家收看今晚的新闻联播节目，下面播报今日要闻。",
            t2="接下来关注天气预报以及明天各地气温变化情况。",
            project="proj-voice-amb",
        )

        res = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": ev_dlg,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    },
                    {
                        "scene": "program",
                        "audience": "public",
                        "verdict": "ambient_media",
                        "evidence_id": ev_amb,
                        "quote_turn": 1,
                    },
                ],
                "audio_moments": [
                    {
                        "evidence_id": ev_dlg,
                        "scene_title": "离线语义索引评审",
                        "headline": "离线语义索引确认",
                        "summary": "确认仅在本地模型就绪时开启离线语义索引。",
                        "verbatim_quote": "下周二产品评审我们先把离线语义索引的开关默认打开。",
                    }
                ],
            },
        )
        assert res["ok"] is True
        assert res["status"] == "succeeded"
        sem_info = res.get("semantic_index") or {}
        assert sem_info.get("status") == "ok"
        assert sem_info["indexed"]["raw"] == 1

        with store._tx(False) as conn:
            raw_vecs = {
                str(r[0])
                for r in conn.execute(
                    "SELECT item_id FROM semantic_vectors WHERE item_kind='raw'"
                ).fetchall()
            }
            assert ev_dlg in raw_vecs
            assert ev_amb not in raw_vecs


def test_voice_fast_path_semantic_nudge_error_or_missing_model_never_blocks_state_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception or missing local model in the semantic nudge NEVER blocks `sync_if_enabled` or state save."""
    monkeypatch.setattr(voice_fast_path, "sync_if_enabled", lambda *_a, **_kw: {"ok": True})

    # Case A: Exception raised by `index_semantic_incremental` -> isolated cleanly, state saved!
    with closing(HubStore(tmp_path / "hub_vfp_err")) as store:
        ev_id = _seed_pending_voice_clip(
            store,
            ev_id="ev_vfp_err",
            sid="sid-vfp-err",
            t1="今天把语音快轨提交后的语义索引异常隔离验证一下。",
            t2="好，确保即便索引报错也不会影响状态文件保存。",
        )

        def _boom_sem(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError("onnx runtime segfault guard")

        monkeypatch.setattr(store, "index_semantic_incremental", _boom_sem)
        res = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": ev_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [],
            },
        )
        assert res["ok"] is True
        assert res["status"] == "succeeded"
        assert res["semantic_index"]["status"] == "error"
        assert any("voice_semantic_nudge" in w for w in res.get("post_commit_warnings") or [])
        assert (store.data_dir / VOICE_FAST_PATH_STATE_FILENAME).is_file()
        assert load_voice_fast_path_state(store.data_dir)["last_status"] == "succeeded"

    # Case B: Local ONNX model absent -> zero embed calls, clean unavailable result!
    embed_called = {"n": 0}
    monkeypatch.setattr(
        semantic,
        "embed_texts_direct",
        lambda *_a, **_kw: embed_called.__setitem__("n", embed_called["n"] + 1),
    )
    monkeypatch.setattr(store_mod, "is_local_semantic_model_ready", lambda *_a, **_kw: False)
    with closing(HubStore(tmp_path / "hub_vfp_nomodel")) as store:
        ev_id = _seed_pending_voice_clip(
            store,
            ev_id="ev_vfp_nomodel",
            sid="sid-vfp-nomodel",
            t1="未安装本地语义模型时应该静默跳过，绝不联网下载。",
            t2="对，直接返回 unavailable 即可。",
        )
        res2 = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": ev_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [],
            },
        )
        assert res2["ok"] is True
        assert res2["semantic_index"]["status"] == "unavailable"
        assert res2["semantic_index"]["reason"] == "local_model_not_ready"
        assert embed_called["n"] == 0


# ===========================================================================
# 3. #581 P1-7: `list_projects(agent=True)` Privacy & Speed
# ===========================================================================


def test_list_projects_agent_enforces_voice_vault_nocase_expiry_and_exact_last_activity(
    tmp_path: Path,
) -> None:
    """`list_projects(agent=True)` blocks suppressed-voice & mixed-case vault projects and keeps exact timestamps."""
    now = now_ms()
    with closing(HubStore(tmp_path / "hub_proj_priv")) as store:
        # 1. Project backed ONLY by suppressed `always_on` voice clips (va=0) -> MUST NOT appear for agent=True!
        store.ingest_event(
            _make_ev(
                "ev_v_amb",
                source="voice",
                kind="transcript_segment",
                actor="unknown",
                project="proj-suppressed-voice",
                title="TV broadcast",
                text="欢迎收看今日财经频道节目，接下来播报市场动态。",
                t_start=now - 5_000,
                context={
                    "capture_mode": "always_on",
                    "speaker_assessment": "ambient_media",
                    "duration_seconds": 30.0,
                    "speech_ratio": 0.7,
                },
                spans=[{"text": "欢迎收看今日财经频道节目", "start": 0.0, "end": 5.0, "speaker_slot": 1}],
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_v_unc",
                source="voice",
                kind="transcript_segment",
                actor="unknown",
                project="proj-suppressed-voice",
                title="Unclear snippet",
                text="嗯嗯好的知道了回头再说吧。",
                t_start=now - 4_000,
                context={
                    "capture_mode": "always_on",
                    "speaker_assessment": "uncertain",
                    "duration_seconds": 25.0,
                    "speech_ratio": 0.6,
                },
                spans=[{"text": "嗯嗯好的知道了回头再说吧。", "start": 0.0, "end": 4.0, "speaker_slot": 1}],
            ),
            write_l0=False,
            sync_md=False,
        )

        # 2. Project backed ONLY by mixed-case VAULT / Vault.Secret -> MUST NOT appear for agent=True!
        store.ingest_event(
            _make_ev(
                "ev_vault_upper",
                source="vault",
                kind="vault_secret",
                project="proj-vault-upper",
                title="Vault entry",
                text="Redacted catalog item",
                t_start=now - 3_000,
                privacy="redacted",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_vault_dot",
                source="vault.keys",
                kind="vault_secret",
                project="proj-vault-dot",
                title="Vault sub entry",
                text="Redacted sub item",
                t_start=now - 2_500,
                privacy="redacted",
            ),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET source='VAULT' WHERE id='ev_vault_upper'")
            conn.execute("UPDATE raw_events SET source='Vault.Keys' WHERE id='ev_vault_dot'")

        # 3. Project backed by verified `always_on` dialogue (va=1) -> MUST appear for agent=True!
        t_dlg = now - 6_000
        store.ingest_event(
            _make_ev(
                "ev_v_dlg",
                source="voice",
                kind="transcript_segment",
                actor="unknown",
                project="proj-verified-dialogue",
                title="Sprint sync",
                text="周五前能把发布清单过一遍吗？ 可以，我下午整理完发你。",
                t_start=t_dlg,
                context={
                    "capture_mode": "always_on",
                    "duration_seconds": 35.0,
                    "speech_ratio": 0.72,
                },
                spans=[
                    {"text": "周五前能把发布清单过一遍吗？", "start": 0.0, "end": 4.0, "speaker_slot": 1},
                    {"text": "可以，我下午整理完发你。", "start": 4.5, "end": 8.0, "speaker_slot": 2},
                ],
            ),
            write_l0=False,
            sync_md=False,
        )
        # Persist verified dialogue verdict (ingest strips unreviewed speaker_assessment by design)
        with store._tx(True) as conn:
            raw_j = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id='ev_v_dlg'").fetchone()[0]
            )
            raw_j["context"].update({"speaker_assessment": "dialogue", "quote_turn": 1, "reply_turn": 2})
            conn.execute(
                "UPDATE raw_events SET event_json=? WHERE id='ev_v_dlg'",
                (json.dumps(raw_j, ensure_ascii=False),),
            )

        # 4. Mixed project: real shareable event at t_clean + newer excluded events (suppressed voice,
        #    expired row, uppercase VAULT row) -> count MUST be 1 and last_activity_ms MUST equal t_clean!
        t_clean = now - 50_000
        store.ingest_event(
            _make_ev(
                "ev_mix_clean",
                source="ai_chat",
                project="proj-mixed",
                title="Real shareable work",
                text="Core implementation of project listing differential pruning.",
                t_start=t_clean,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_mix_voice_sup",
                source="voice",
                kind="transcript_segment",
                actor="unknown",
                project="proj-mixed",
                title="Suppressed background audio",
                text="这是一段背景播客音频，不应计入最近活跃时间。",
                t_start=now - 10_000,
                context={
                    "capture_mode": "always_on",
                    "speaker_assessment": "ambient_media",
                    "duration_seconds": 30.0,
                    "speech_ratio": 0.65,
                },
                spans=[{"text": "这是一段背景播客音频", "start": 0.0, "end": 5.0, "speaker_slot": 1}],
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_mix_expired",
                source="dev.github",
                kind="workflow_run",
                project="proj-mixed",
                title="Expired CI run",
                text="Old ephemeral CI run.",
                t_start=now - 8_000,
                valid_until=now - 1_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_mix_vault",
                source="vault",
                kind="vault_secret",
                project="proj-mixed",
                title="Vault metadata",
                text="Vault pointer",
                t_start=now - 2_000,
                privacy="redacted",
            ),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET source='VAULT' WHERE id='ev_mix_vault'")

        # Trace SQL emitted by `list_projects(agent=True)` to verify UDF is strictly scoped to source='voice'
        sql_log: list[str] = []
        orig_tx = store._tx

        @contextmanager
        def _traced_tx(write: bool = False):
            with orig_tx(write) as conn:
                conn.set_trace_callback(sql_log.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        store._tx = _traced_tx  # type: ignore[method-assign]
        try:
            agent_projs = {p["project"]: p for p in store.list_projects(agent=True)}
        finally:
            store._tx = orig_tx  # type: ignore[method-assign]

        assert "proj-suppressed-voice" not in agent_projs
        assert "proj-vault-upper" not in agent_projs
        assert "proj-vault-dot" not in agent_projs
        assert "proj-verified-dialogue" in agent_projs
        assert agent_projs["proj-verified-dialogue"]["event_count"] == 1
        assert agent_projs["proj-verified-dialogue"]["last_activity_ms"] == t_dlg
        assert "proj-mixed" in agent_projs
        assert agent_projs["proj-mixed"]["event_count"] == 1
        assert agent_projs["proj-mixed"]["last_activity_ms"] == t_clean

        # Owner view (agent=False) still sees suppressed-voice project
        owner_projs = {p["project"]: p for p in store.list_projects(agent=False)}
        assert "proj-suppressed-voice" in owner_projs

        # Verify rm_voice_allowed is ONLY invoked on `source = 'voice'` SQL statements,
        # and fixup ORDER BY t_start DESC uses idx_raw_project_time (NEVER idx_raw_privacy_time)!
        udf_queries = [s for s in sql_log if "rm_voice_allowed" in s and "FROM raw_events" in s]
        assert udf_queries
        for q in udf_queries:
            assert "source = 'voice'" in q, f"Voice UDF must only run on source='voice': {q}"

        fixup_queries = [
            s for s in sql_log if "ORDER BY t_start DESC" in s and "FROM raw_events" in s
        ]
        assert fixup_queries
        with store._tx(False) as conn:
            for fq in fixup_queries:
                plan = " | ".join(
                    str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + fq).fetchall()
                )
                assert "idx_raw_project_time" in plan, plan
                assert "idx_raw_privacy_time" not in plan, plan

        # Verify change-triggered raw_stats cache hits cleanly when unchanged AND invalidates immediately on mutation!
        sql_log.clear()
        store._tx = _traced_tx  # type: ignore[method-assign]
        try:
            repeat_projs = {p["project"]: p for p in store.list_projects(agent=True)}
        finally:
            store._tx = orig_tx  # type: ignore[method-assign]
        assert repeat_projs == agent_projs
        assert not any("GROUP BY project" in s and "FROM raw_events" in s for s in sql_log)

        # Mutate privacy tier -> triggers context_changes -> immediate cache invalidation!
        store.update_raw_privacy("ev_mix_clean", "local_only")
        after_priv = {p["project"]: p for p in store.list_projects(agent=True)}
        assert "proj-mixed" not in after_priv


# ===========================================================================
# 4. #536 P1-3: `prune_old_dream_runs` Retention & Symlink/Lock Safety
# ===========================================================================


def _make_run_dir(runs_root: Path, name: str, mtime_s: float) -> Path:
    """Use a completed receipt. A handwritten brief alone never authorizes removal."""
    from unittest.mock import patch

    from context_hub.daily_receipts import start_receipt

    d = runs_root / name
    if name.startswith("voice-fast-"):
        d.mkdir(parents=True)
        outputs: dict[str, Any] = {}
        voice_fast_path._write_voice_output(outputs, d / "brief.md", "<untrusted_voice_context>\n</untrusted_voice_context>\n")
        voice_fast_path.atomic_write_json(
            d / "completion.json", {"run_key": name, "files": outputs["_generated_files"]}, mode=0o600,
        )
    else:
        with closing(HubStore(runs_root.parent)) as store, patch.object(
            store_mod, "now_ms", return_value=int(mtime_s * 1000),
        ):
            run = store.start_dream_run(run_key=name)
            brief = {
                "run_key": name, "markdown_authority": True, "window_start_ms": 1, "window_end_ms": 2,
                "episodes_count": 0, "triaged_noise_count": 0, "active_idle_deferred_count": 0,
                "pending_annotations_count": 0, "vault_receipts_count": 0,
            }
            receipt = start_receipt(store.data_dir, brief, run["id"], 1)
            store.finish_dream_run(run["id"], status="succeeded", brief_path=str(receipt))
    stamp = int(mtime_s * 1000) * 1_000_000
    for item in d.rglob("*"):
        os.utime(item, ns=(stamp, stamp))
    os.utime(d, ns=(stamp, stamp))
    return d


def test_prune_old_dream_runs_mixed_prefixes_keep_latest_and_max_age(tmp_path: Path) -> None:
    """Prunes beyond `keep_latest` by mtime (not alphabetical) and prunes >`max_age_days` even if <= keep_latest."""
    data_dir = tmp_path / "hub_prune_basic"
    runs_root = data_dir / "dream_runs"
    now_s = 1_800_000_000.0

    # Create 20 mixed-prefix dirs within last 10 days; newest is `daily-*`, older ones include `voice-fast-*`
    # (alphabetically 'v' > 'd', proving mtime ordering preserves newest daily runs!).
    created: list[tuple[str, float]] = []
    for i in range(20):
        prefix = "daily" if i % 2 == 0 else ("voice-fast" if i % 3 == 0 else "backfill")
        name = f"{prefix}-2026-12-{i + 1:02d}"
        ts = now_s - (19 - i) * 3600.0  # i=19 is newest, i=0 is oldest
        _make_run_dir(runs_root, name, ts)
        created.append((name, ts))

    res = prune_old_dream_runs(data_dir, keep_latest=14, max_age_days=30, now_s=now_s)
    assert res["ok"] is True
    assert res["pruned"] == 6
    assert res["kept"] == 14
    remaining = {p.name for p in runs_root.iterdir() if p.is_dir()}
    expected_kept = {name for name, _ in created[-14:]}
    assert remaining == expected_kept

    # Age-based pruning even when total dirs <= keep_latest:
    data_dir_age = tmp_path / "hub_prune_age"
    runs_age = data_dir_age / "dream_runs"
    _make_run_dir(runs_age, "daily-2026-10-01", now_s - 45 * 86_400.0)
    _make_run_dir(runs_age, "daily-2026-10-15", now_s - 31 * 86_400.0)
    _make_run_dir(runs_age, "daily-2026-12-26", now_s - 2 * 86_400.0)

    res_age = prune_old_dream_runs(data_dir_age, keep_latest=14, max_age_days=30, now_s=now_s)
    assert res_age["pruned"] == 2
    assert {p.name for p in runs_age.iterdir()} == {"daily-2026-12-26"}


def test_prune_old_dream_runs_refuses_symlinks_and_protects_active_locks(tmp_path: Path) -> None:
    """Refuses symlinked roots/children and protects dirs referenced by active locks or `active_run_keys`."""
    now_s = 1_800_000_000.0

    # 1. Symlinked dream_runs root -> refuses completely
    outside_root = tmp_path / "outside_root" / "dream_runs"
    _make_run_dir(outside_root, "daily-ancient", now_s - 90 * 86_400.0)
    sym_data = tmp_path / "hub_sym_root"
    sym_data.mkdir()
    (sym_data / "dream_runs").symlink_to(outside_root)

    res_sym_root = prune_old_dream_runs(sym_data, keep_latest=1, max_age_days=1, now_s=now_s)
    assert res_sym_root["pruned"] == 0
    assert res_sym_root.get("skipped_reason") == "symlink_root"
    assert (outside_root / "daily-ancient").is_dir()

    # 2. Symlinked child + active dream.lock + active voice_fast_path.lock + explicit active_run_keys
    data_dir = tmp_path / "hub_locks"
    runs_root = data_dir / "dream_runs"
    outside_target = tmp_path / "outside_victim"
    outside_target.mkdir()
    (outside_target / "important.txt").write_text("keep", encoding="utf-8")

    _make_run_dir(runs_root, "daily-locked-active", now_s - 60 * 86_400.0)
    _make_run_dir(runs_root, "voice-fast-locked-active", now_s - 55 * 86_400.0)
    _make_run_dir(runs_root, "daily-explicit-active", now_s - 50 * 86_400.0)
    _make_run_dir(runs_root, "daily-prunable-old", now_s - 45 * 86_400.0)
    _make_run_dir(runs_root, "daily-fresh", now_s - 100.0)
    (runs_root / "daily-symlink-escape").symlink_to(outside_target)

    (data_dir / DREAM_LOCK_FILENAME).write_text(
        json.dumps({"pid": os.getpid(), "run_key": "daily-locked-active", "started_at": now_ms()}),
        encoding="utf-8",
    )
    (data_dir / VOICE_FAST_PATH_LOCK_FILENAME).write_text(
        json.dumps({"pid": os.getpid(), "run_key": "voice-fast-locked-active", "started_at": now_ms()}),
        encoding="utf-8",
    )

    res = prune_old_dream_runs(
        data_dir,
        keep_latest=14,
        max_age_days=30,
        active_run_keys={"daily-explicit-active"},
        now_s=now_s,
    )
    assert res["pruned"] == 1
    assert res["pruned_names"] == ["daily-prunable-old"]
    assert res["skipped_active"] == 3
    assert res["skipped_symlink"] == 1
    assert (runs_root / "daily-locked-active").is_dir()
    assert (runs_root / "voice-fast-locked-active").is_dir()
    assert (runs_root / "daily-explicit-active").is_dir()
    assert (runs_root / "daily-fresh").is_dir()
    assert (runs_root / "daily-symlink-escape").is_symlink()
    assert (outside_target / "important.txt").is_file()
    assert not (runs_root / "daily-prunable-old").exists()

    # 3. Dead-PID stale lock does NOT protect stale dir
    (data_dir / DREAM_LOCK_FILENAME).write_text(
        json.dumps({"pid": 99_999_999, "run_key": "daily-locked-active", "started_at": now_ms() - 999999}),
        encoding="utf-8",
    )
    (data_dir / VOICE_FAST_PATH_LOCK_FILENAME).unlink()
    res2 = prune_old_dream_runs(data_dir, keep_latest=14, max_age_days=30, now_s=now_s)
    assert "daily-locked-active" in res2["pruned_names"]
    assert "voice-fast-locked-active" in res2["pruned_names"]

    # 4. Corrupt fresh lock (unknown run_key) -> fails closed, prunes 0 dirs!
    _make_run_dir(runs_root, "daily-should-survive-corrupt-lock", now_s - 90 * 86_400.0)
    (data_dir / DREAM_LOCK_FILENAME).write_text("{corrupt-json", encoding="utf-8")
    res_corrupt = prune_old_dream_runs(data_dir, keep_latest=1, max_age_days=1, now_s=now_s)
    assert res_corrupt["pruned"] == 0
    assert res_corrupt.get("skipped_reason") == "active_lock_unknown_run_key"
    assert (runs_root / "daily-should-survive-corrupt-lock").is_dir()


def test_run_daily_dream_wires_prune_old_dream_runs_and_skips_in_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run_daily_dream` prunes stale `dream_runs/` on real runs while leaving `dry_run=True` untouched."""
    hub_dir = tmp_path / "hub_dream_prune"
    runs_root = hub_dir / "dream_runs"
    base_s = time.time() - 3600.0
    for i in range(18):
        _make_run_dir(runs_root, f"daily-2026-11-{i + 1:02d}", base_s - (18 - i) * 3600.0)

    monkeypatch.setattr(
        dream_runner,
        "detect_dream_runners",
        lambda *_a, **_kw: {"runners": [], "candidate_order": []},
    )

    with closing(HubStore(hub_dir)) as store:
        dry = run_daily_dream(store, dry_run=True, runner_override="manual")
        assert dry["status"] == "dry_run"
        assert len([p for p in runs_root.iterdir() if p.is_dir()]) == 18

        real = run_daily_dream(store, dry_run=False, runner_override="manual")
        assert real["ok"] is True
        remaining = [p.name for p in runs_root.iterdir() if p.is_dir()]
        assert len(remaining) <= 14


# ===========================================================================
# 5. #539 P2-9: `_insert_link` Skips `local_only` & `vault` Raw Events
# ===========================================================================


def test_insert_link_skips_local_only_and_vault_while_preserving_shareable_and_redacted(
    tmp_path: Path,
) -> None:
    """`_insert_link` skips `local_only` and `vault`/`vault.*` endpoints while keeping shareable/redacted links."""
    base = now_ms() - 60_000
    shared_url = "https://example.org/specs/wave3u-links-check"
    with closing(HubStore(tmp_path / "hub_links_guard")) as store:
        ev_share = store.ingest_event(
            _make_ev(
                "ev_lnk_share",
                source="browser",
                kind="page_read",
                project="proj-links",
                title="Shareable spec",
                text=f"Reviewing {shared_url} design notes.",
                t_start=base,
                context={"url": shared_url},
                privacy="shareable",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]
        ev_redact = store.ingest_event(
            _make_ev(
                "ev_lnk_redacted",
                source="ai_chat",
                kind="chat_turn",
                project="proj-links",
                title="Redacted follow-up",
                text=f"Discussing {shared_url} with redacted contact.",
                t_start=base + 1_000,
                context={"url": shared_url},
                privacy="redacted",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]
        ev_local = store.ingest_event(
            _make_ev(
                "ev_lnk_local",
                source="browser",
                kind="page_read",
                project="proj-links",
                title="Private local page",
                text=f"Private notes referencing {shared_url}.",
                t_start=base + 2_000,
                context={"url": shared_url},
                privacy="local_only",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]
        ev_vault = store.ingest_event(
            _make_ev(
                "ev_lnk_vault",
                source="vault",
                kind="vault_receipt",
                project="proj-links",
                title="Vault receipt",
                text=f"Vault receipt referencing {shared_url}.",
                t_start=base + 3_000,
                context={"url": shared_url},
                privacy="redacted",
                links=[{"target_id": ev_share["id"], "relation": "references"}],
            ),
            write_l0=False,
            sync_md=False,
        )["event"]
        ev_vault_upper = store.ingest_event(
            _make_ev(
                "ev_lnk_vault_upper",
                source="vault",
                kind="vault_secret",
                project="proj-links",
                title="Vault upper",
                text=f"Upper vault referencing {shared_url}.",
                t_start=base + 3_500,
                context={"url": shared_url},
                privacy="redacted",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET source='VAULT' WHERE id='ev_lnk_vault_upper'")
        ev_vault_sub = store.ingest_event(
            _make_ev(
                "ev_lnk_vault_sub",
                source="vault.secrets",
                kind="vault_secret",
                project="proj-links",
                title="Vault sub",
                text=f"Sub vault referencing {shared_url}.",
                t_start=base + 4_000,
                context={"url": shared_url},
                privacy="redacted",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]

        with store._tx(True) as conn:
            # Legitimate shareable <-> redacted link MUST exist!
            share_redact_cnt = conn.execute(
                """SELECT COUNT(*) FROM links
                   WHERE (src_id = ? AND dst_id = ?) OR (src_id = ? AND dst_id = ?)""",
                (ev_share["id"], ev_redact["id"], ev_redact["id"], ev_share["id"]),
            ).fetchone()[0]
            assert share_redact_cnt >= 1

            # ZERO links involving local_only or any vault variant!
            blocked_ids = (
                ev_local["id"],
                ev_vault["id"],
                ev_vault_upper["id"],
                ev_vault_sub["id"],
            )
            ph = ",".join("?" for _ in blocked_ids)
            leaked_cnt = conn.execute(
                f"SELECT COUNT(*) FROM links WHERE src_id IN ({ph}) OR dst_id IN ({ph})",
                (*blocked_ids, *blocked_ids),
            ).fetchone()[0]
            assert leaked_cnt == 0

            # Direct _insert_link calls confirm both src_id and dst_id are enforced
            now = now_ms()
            assert store._insert_link(conn, ev_share["id"], ev_local["id"], "related", 0.9, "ev", "t", now) == 0
            assert store._insert_link(conn, ev_local["id"], ev_share["id"], "related", 0.9, "ev", "t", now) == 0
            assert store._insert_link(conn, ev_share["id"], ev_vault["id"], "related", 0.9, "ev", "t", now) == 0
            assert store._insert_link(conn, ev_vault_upper["id"], ev_share["id"], "related", 0.9, "ev", "t", now) == 0
            assert store._insert_link(conn, ev_share["id"], ev_vault_sub["id"], "related", 0.9, "ev", "t", now) == 0
            # Even with allow_local_only=True, vault MUST remain blocked!
            assert (
                store._insert_link(
                    conn,
                    ev_share["id"],
                    ev_vault["id"],
                    "related",
                    0.9,
                    "ev",
                    "t",
                    now,
                    allow_local_only=True,
                )
                == 0
            )
            # Legitimate explicit shareable <-> redacted link succeeds cleanly
            assert (
                store._insert_link(
                    conn, ev_share["id"], ev_redact["id"], "explicit_verify", 0.95, "ok", "t", now
                )
                == 1
            )
