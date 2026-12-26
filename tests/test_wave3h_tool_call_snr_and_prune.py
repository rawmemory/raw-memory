"""Wave 3H-1 Shift-Left Tests: Tool-Call Signal-to-Noise Guard & Reversible Derived-Index Prune."""

from __future__ import annotations

import json
import sqlite3
import struct
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from context_collectors.ai_chat.parsers import (
    parse_acp_transcript,
    parse_atif_trajectory,
    parse_claude_code_records,
    parse_codex_file,
    parse_opencode_json_export,
)
from context_hub import relations as cc_relations
from context_hub import semantic
from context_hub.models import RawEventIn
from context_hub.store import HubStore, HubStoreError
from context_hub.tool_signal import (
    is_mechanical_ai_tool_record,
    mechanical_ai_tool_sql,
    query_targets_tool_trace,
)


class _FakeMatrix:
    """Minimal float32-row matrix matching HubStore's semantic embedder interface."""

    def __init__(self, rows: list[bytes], dim: int) -> None:
        self._rows = rows
        self.shape = (len(rows), dim)

    def __getitem__(self, idx: int) -> bytes:
        return self._rows[idx]


class _FakeEmbedCache:
    """Deterministic lightweight embedder for semantic coverage/purge unit tests."""

    def __init__(self, model_name: str = "fake-wave3h-model", dim: int = 8) -> None:
        self.model_name = model_name
        self.dim = dim
        self.embedded_texts: list[str] = []

    def embed_texts(
        self, texts: list[str], *, model_name: str | None = None, batch_size: int = 32
    ) -> _FakeMatrix:
        self.embedded_texts.extend(texts)
        rows: list[bytes] = []
        for idx, txt in enumerate(texts):
            seed = (sum(ord(ch) for ch in txt[:64]) + idx) % 97
            vec = [0.0] * self.dim
            vec[seed % self.dim] = 1.0
            rows.append(struct.pack(f"<{self.dim}f", *vec))
        return _FakeMatrix(rows, self.dim)


def _ai_turn(
    raw_id: str,
    text: str,
    *,
    role: str = "assistant",
    actor: str = "codex",
    kind: str = "chat_turn",
    t_start: int = 1_772_000_000_000,
    project: str | None = "proj-snr",
    session_id: str = "sess-snr-1",
    extra_ctx: dict[str, Any] | None = None,
    title: str | None = None,
) -> RawEventIn:
    ctx: dict[str, Any] = {
        "session_id": session_id,
        "provider": "codex",
        "role": role,
        "origin": "tool" if role == "tool" else "user",
    }
    if extra_ctx:
        ctx.update(extra_ctx)
    return RawEventIn(
        id=raw_id,
        source="ai_chat",
        kind=kind,
        t_start=t_start,
        t_end=t_start,
        actor="self" if role == "user" else actor,
        project=project,
        content={
            "role": role,
            "title": title or f"[codex] {text.splitlines()[0][:80]}",
            "text": text,
        },
        context=ctx,
        provenance={
            "connector": "chat-history/codex",
            "source_id": f"{session_id}:{raw_id}",
            "locator": f"codex://{session_id}#{raw_id}",
        },
        privacy={"tier": "shareable"},
    )


# ----------------------------------------------------------------------
# 1. Canonical Classifier + Bilingual Intent Escape Hatch + 2-Valued SQL
# ----------------------------------------------------------------------


def test_w3h_classifier_and_bilingual_intent_precision(tmp_path: Path) -> None:
    # Positive mechanical tool records
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "chat_turn", "body_text": "[tool_call: exec] command=ls -la"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "chat_turn", "body_text": "  \n[tool_result: Bash (error)]\nFAILED"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "chat_turn", "body_text": "[tool_result]\nstdout line"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "chat_turn", "body_text": "[tool_result (error, exit=1)]\nboom"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "chat_turn", "curation_tier": "tool_trace", "body_text": "short"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "tool_call", "body_text": "custom"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "mcp_tool_use", "body_text": "custom"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "server_tool_result", "body_text": "custom"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "chat_turn", "context": {"role": "tool"}, "body_text": "ok"}
    )
    assert is_mechanical_ai_tool_record(
        {"source": "ai_chat", "kind": "chat_turn", "context": {"origin": "tool"}, "body_text": "ok"}
    )

    # Negative: NEVER misclassify real human/assistant prose turns or non-ai_chat records!
    assert not is_mechanical_ai_tool_record(
        {
            "source": "ai_chat",
            "kind": "chat_turn",
            "context": {"role": "assistant", "origin": "user", "has_tool_calls": True},
            "body_text": "Inspecting the parser file now.\n\n[tool_call: Read] file_path=src/parser.py",
        }
    )
    assert not is_mechanical_ai_tool_record(
        {
            "source": "ai_chat",
            "kind": "chat_turn",
            "context": {"role": "user", "origin": "user"},
            "body_text": "Can we stop [tool_call: exec] rows from flooding recall?",
        }
    )
    # Compact candidate centered mid-turn (offset > 0) must not misclassify a prose turn
    assert not is_mechanical_ai_tool_record(
        {
            "source": "ai_chat",
            "kind": "chat_turn",
            "offset": 42,
            "snippet": "[tool_call: Read] file_path=src/parser.py",
        }
    )
    # Non-ai_chat sources are never classified as mechanical AI tool records
    assert not is_mechanical_ai_tool_record(
        {"source": "notes.obsidian", "kind": "note", "body_text": "[tool_call: exec] example note"}
    )
    assert not is_mechanical_ai_tool_record(None)

    # Works directly on sqlite3.Row with zero json.loads
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE raw_events (source TEXT, kind TEXT, curation_tier TEXT, body_text TEXT)"
    )
    conn.executemany(
        "INSERT INTO raw_events VALUES (?, ?, ?, ?)",
        [
            ("ai_chat", "chat_turn", None, "[tool_call: exec] ls"),
            ("ai_chat", "chat_turn", None, "Normal assistant explanation with no prefix."),
            ("ai_chat", "chat_turn", "tool_trace", "opaque summary"),
            ("ai_chat", "mcp_tool_use", None, "custom payload"),
            ("notes.obsidian", "note", None, "[tool_call: exec] doc example"),
            (None, None, None, None),
        ],
    )
    rows = conn.execute("SELECT * FROM raw_events").fetchall()
    assert [is_mechanical_ai_tool_record(r) for r in rows] == [True, False, True, True, False, False]

    # SQL predicate is strictly 2-valued (NOT predicate works even when curation_tier IS NULL!)
    sql_pred = mechanical_ai_tool_sql("r")
    matched = [
        bool(r[0])
        for r in conn.execute(f"SELECT ({sql_pred}) FROM raw_events r").fetchall()
    ]
    inverted = [
        bool(r[0])
        for r in conn.execute(f"SELECT (NOT {sql_pred}) FROM raw_events r").fetchall()
    ]
    assert matched == [True, False, True, True, False, False]
    assert inverted == [False, True, False, False, True, True]
    conn.close()

    with pytest.raises(ValueError):
        mechanical_ai_tool_sql("r; DROP TABLE raw_events")

    # Bilingual tool-intent escape hatch
    for q in (
        "What shell command did codex run?",
        "Show me the bash stdout and stderr",
        "Check pytest exit code and traceback",
        "Which tool_call failed during git status?",
        "curl -I error log",
        "刚才终端执行了什么命令？",
        "上次跑 pytest 报错堆栈输出了什么",
        "查看日志和退出码",
        "find [tool_call: exec] records",
    ):
        assert query_targets_tool_trace(q), f"Expected True for: {q}"

    for q in (
        "What did we decide about Raw Memory privacy?",
        "Summarize our architecture design for AppUIDB",
        "昨天讨论的架构方案与权衡",
        "我的偏好和写作风格是什么",
        "",
        None,
    ):
        assert not query_targets_tool_trace(q), f"Expected False for: {q}"


# ----------------------------------------------------------------------
# 2. Parser & Ingest `curation_tier="tool_trace"` Tagging (Preserving kind="chat_turn")
# ----------------------------------------------------------------------


def test_w3h_parsers_and_ingest_stamp_tool_trace_only_on_pure_mechanical_turns(
    tmp_path: Path,
) -> None:
    # Codex rollout
    rollout = tmp_path / "rollout-w3h.jsonl"
    rollout.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {
                    "timestamp": "2026-12-26T10:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "sess-codex-w3h", "cwd": "/workspace/demo", "source": "cli"},
                },
                {
                    "timestamp": "2026-12-26T10:00:01Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Check test suite status"}],
                    },
                },
                {
                    "timestamp": "2026-12-26T10:00:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec",
                        "call_id": "fc_1",
                        "arguments": json.dumps({"command": "pytest -q"}),
                    },
                },
                {
                    "timestamp": "2026-12-26T10:00:03Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "fc_1",
                        "output": "12 passed in 0.4s",
                    },
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    codex_events = parse_codex_file(rollout, project="demo")
    assert len(codex_events) == 3
    assert all(ev.kind == "chat_turn" for ev in codex_events)
    assert codex_events[0].context.get("curation_tier") is None
    assert codex_events[1].context.get("curation_tier") == "tool_trace"
    assert codex_events[2].context.get("curation_tier") == "tool_trace"

    # Claude Code: pure tool_use/tool_result stamped; mixed prose+tool_use NOT stamped!
    claude_records = [
        (
            1,
            {
                "type": "assistant",
                "uuid": "a-mixed",
                "sessionId": "cl-1",
                "timestamp": "2026-12-26T10:01:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Let me read the store module first."},
                        {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"file_path": "store.py"}},
                    ],
                },
            },
        ),
        (
            2,
            {
                "type": "assistant",
                "uuid": "a-pure",
                "sessionId": "cl-1",
                "timestamp": "2026-12-26T10:01:01Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "tu-2", "name": "Bash", "input": {"command": "ruff check ."}},
                    ],
                },
            },
        ),
        (
            3,
            {
                "type": "user",
                "uuid": "u-res",
                "sessionId": "cl-1",
                "timestamp": "2026-12-26T10:01:02Z",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu-2", "content": "All checks passed!"},
                    ],
                },
            },
        ),
    ]
    claude_events, _ = parse_claude_code_records(claude_records, path=tmp_path / "cl.jsonl")
    assert len(claude_events) == 3
    assert all(ev.kind == "chat_turn" for ev in claude_events)
    mixed_ev, pure_call_ev, pure_res_ev = claude_events
    assert mixed_ev.context.get("has_tool_calls") is True
    assert mixed_ev.context.get("curation_tier") is None
    assert not is_mechanical_ai_tool_record(mixed_ev.model_dump())
    assert pure_call_ev.context.get("curation_tier") == "tool_trace"
    assert pure_res_ev.context.get("curation_tier") == "tool_trace"

    # ATIF, OpenCode, ACP pure tool turns also stamp tool_trace while keeping kind="chat_turn"
    atif_events = parse_atif_trajectory(
        {
            "schema_version": "ATIF-v1.2",
            "session_id": "atif-1",
            "agent": {"name": "demo-agent"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "message": "Explaining the fix before running tests.",
                    "tool_calls": [{"tool_call_id": "c1", "function_name": "exec", "arguments": {"cmd": "pytest"}}],
                    "observation": {"results": [{"source_call_id": "c1", "content": "ok"}]},
                },
                {
                    "step_id": 2,
                    "source": "agent",
                    "message": "",
                    "tool_calls": [{"tool_call_id": "c2", "function_name": "exec", "arguments": {"cmd": "ls"}}],
                },
            ],
        }
    )
    assert atif_events[0].context.get("curation_tier") is None  # mixed prose + tool_call
    assert atif_events[1].context.get("curation_tier") == "tool_trace"  # observation
    assert atif_events[2].context.get("curation_tier") == "tool_trace"  # pure tool_call

    oc_events = parse_opencode_json_export(
        {
            "id": "oc-1",
            "messages": [
                {
                    "id": "m1",
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "tool-invocation",
                            "toolInvocation": {
                                "toolName": "bash",
                                "callID": "oc-c1",
                                "state": "result",
                                "args": {"command": "ls"},
                                "result": "file.py",
                            },
                        }
                    ],
                }
            ],
        }
    )
    assert len(oc_events) == 2
    assert all(ev.kind == "chat_turn" and ev.context.get("curation_tier") == "tool_trace" for ev in oc_events)

    acp_events = parse_acp_transcript(
        [
            {
                "sessionId": "acp-1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "title": "shell",
                    "rawInput": {"command": "pwd"},
                    "status": "completed",
                    "rawOutput": "/tmp",
                },
            }
        ]
    )
    assert len(acp_events) == 2
    assert all(ev.kind == "chat_turn" and ev.context.get("curation_tier") == "tool_trace" for ev in acp_events)

    # HubStore.ingest_event stamps curation_tier="tool_trace" even on untagged mechanical inputs
    with closing(HubStore(tmp_path / "hub_ingest")) as store:
        store.ingest_event(
            _ai_turn("raw_untagged_tool", "[tool_call: exec] command=git status"),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "raw_mixed_prose",
                "We decided to keep SQLite WAL passive.\n\n[tool_call: Read] file_path=store.py",
                extra_ctx={"has_tool_calls": True},
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "raw_curated_override",
                "[tool_call: exec] command=important-manual-pin",
                extra_ctx={"curation_tier": "curated"},
            ),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(False) as conn:
            rows = {
                r["id"]: (r["kind"], r["curation_tier"])
                for r in conn.execute("SELECT id, kind, curation_tier FROM raw_events").fetchall()
            }
        assert rows["raw_untagged_tool"] == ("chat_turn", "tool_trace")
        assert rows["raw_mixed_prose"] == ("chat_turn", None)
        assert rows["raw_curated_override"] == ("chat_turn", "curated")


# ----------------------------------------------------------------------
# 3. Retrieval SNR Guards: 100-Tool Flood, Escape Hatch, Pack Cap, Paginated list_raw
# ----------------------------------------------------------------------


def test_w3h_retrieval_never_starved_by_100_tool_rows_and_honors_escape_hatch(
    tmp_path: Path,
) -> None:
    base_ts = 1_772_100_000_000
    with closing(HubStore(tmp_path / "hub_flood")) as store:
        # 100 short mechanical tool turns matching "zirconium" (short docs -> better raw BM25!)
        for i in range(100):
            body = (
                f"[tool_call: exec] command=pytest tests/test_zirconium_{i}.py"
                if i % 2 == 0
                else f"[tool_result: exec (exit=0)]\nzirconium check {i} ok"
            )
            store.ingest_event(
                _ai_turn(
                    f"tool_{i:03d}",
                    body,
                    role="assistant" if i % 2 == 0 else "tool",
                    t_start=base_ts + i * 1_000,
                    project="proj-flood",
                    session_id="sess-flood",
                ),
                write_l0=False,
                sync_md=False,
            )

        # 2 real substantive human + mixed assistant turns (longer -> worse raw BM25!)
        filler = "Detailed architectural review context across subsystems and latency budgets. " * 6
        store.ingest_event(
            _ai_turn(
                "human_real",
                f"{filler} We finalized the zirconium rollout milestones and release checklist for Q4.",
                role="user",
                t_start=base_ts + 200_000,
                project="proj-flood",
                session_id="sess-flood",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "asst_mixed_real",
                f"{filler} Confirmed the zirconium rollout milestones and updated the design doc.\n\n[tool_call: Read] file_path=docs/zirconium.md",
                role="assistant",
                t_start=base_ts + 201_000,
                project="proj-flood",
                session_id="sess-flood",
                extra_ctx={"has_tool_calls": True},
            ),
            write_l0=False,
            sync_md=False,
        )

        # (a) Unfiltered AND project-scoped normal recall: real turns MUST NOT be starved!
        for scope_kwargs in ({}, {"project": "proj-flood"}):
            res = store.search_context(
                "zirconium rollout milestones design",
                agent=True,
                limit=10,
                **scope_kwargs,
            )
            top_ids = [r["id"] for r in res["raw_matches"][:2]]
            assert set(top_ids) == {"human_real", "asst_mixed_real"}, (
                f"Real turns displaced in scope={scope_kwargs}: got {top_ids}"
            )

            pack = store.get_context_pack(
                query="zirconium rollout milestones design",
                agent=True,
                max_tokens=2000,
                **scope_kwargs,
            )
            pack_ids = [r["id"] for r in pack["raw_evidence"]]
            assert "human_real" in pack_ids
            assert "asst_mixed_real" in pack_ids
            assert not any(pid.startswith("tool_") for pid in pack_ids), (
                f"Mechanical tool rows leaked into pack when non-tool survived: {pack_ids}"
            )

        # (b) Bilingual tool-intent escape hatch DOES recall [tool_call:] / [tool_result:]!
        for tool_q in (
            "what pytest command ran on zirconium?",
            "终端执行了什么命令输出 zirconium",
        ):
            res_tool = store.search_context(tool_q, agent=True, limit=10)
            assert any(r["id"].startswith("tool_") for r in res_tool["raw_matches"]), (
                f"Tool-intent query failed to recall tool traces: {tool_q}"
            )
            pack_tool = store.get_context_pack(query=tool_q, agent=True, max_tokens=2000)
            assert any(r["id"].startswith("tool_") for r in pack_tool["raw_evidence"]), (
                f"Tool-intent pack failed to recall tool traces: {tool_q}"
            )

        # (c) Paginated list_raw() (no query) & owner search (agent=False) stay unaffected!
        page0 = store.list_raw(limit=15, offset=0, agent=True)
        assert len(page0) == 15
        assert any(r["id"].startswith("tool_") for r in page0)
        ep_id = page0[0]["episode_id"]
        ep_rows = store.list_raw(episode_id=ep_id, q="zirconium", limit=15, offset=0, agent=True)
        assert any(r["id"].startswith("tool_") for r in ep_rows)
        owner_rows = store.list_raw(q="zirconium", limit=10, offset=0, agent=False)
        assert any(r["id"].startswith("tool_") for r in owner_rows)


def test_w3h_pack_filter_tool_cap_and_rrf_low_signal_demotion(tmp_path: Path) -> None:
    # Direct _filter_raw_evidence_for_pack checks:
    # 1. >=1 non-tool survivor => 0 mechanical tool rows
    mixed_rows = [
        {"id": "t1", "source": "ai_chat", "kind": "chat_turn", "snippet": "[tool_call: exec] cobalt alpha"},
        {"id": "t2", "source": "ai_chat", "kind": "chat_turn", "snippet": "[tool_result: exec]\ncobalt alpha"},
        {"id": "prose1", "source": "ai_chat", "kind": "chat_turn", "snippet": "We finalized cobalt alpha architecture."},
    ]
    out_mixed = HubStore._filter_raw_evidence_for_pack(mixed_rows, query="cobalt alpha architecture")
    assert [r["id"] for r in out_mixed] == ["prose1"]

    # 2. Exclusively mechanical tool rows matched => at most 1 fallback
    only_tool_rows = [
        {"id": "t1", "source": "ai_chat", "kind": "chat_turn", "snippet": "[tool_call: exec] cobalt alpha"},
        {"id": "t2", "source": "ai_chat", "kind": "chat_turn", "snippet": "[tool_result: exec]\ncobalt alpha"},
        {"id": "t3", "source": "ai_chat", "kind": "chat_turn", "snippet": "[tool_result]\ncobalt alpha"},
    ]
    out_fallback = HubStore._filter_raw_evidence_for_pack(only_tool_rows, query="cobalt alpha")
    assert len(out_fallback) == 1
    assert out_fallback[0]["id"] == "t1"

    # 3. Tool-intent query recalls multiple mechanical tool rows normally
    out_tool_q = HubStore._filter_raw_evidence_for_pack(
        only_tool_rows, query="which shell command ran cobalt alpha?"
    )
    assert len(out_tool_q) >= 2

    # 4. RRF cross-tier signal_factor=0.15 + low_signal_raw_ids population
    with closing(HubStore(tmp_path / "hub_rrf")) as store:
        store.ingest_event(
            _ai_turn(
                "rrf_tool_1",
                "[tool_call: exec] command=echo obsidian_beacon",
                t_start=1_772_200_000_000,
                session_id="sess-tool-only",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "rrf_prose_1",
                "Human discussion about obsidian_beacon roadmap and priorities.",
                role="user",
                t_start=1_772_200_010_000,
                session_id="sess-human",
            ),
            write_l0=False,
            sync_md=False,
        )
        _, meta_normal = store._search_context_impl("obsidian_beacon", agent=True, limit=10)
        assert "rrf_tool_1" in meta_normal["low_signal_raw_ids"]
        assert "rrf_prose_1" not in meta_normal["low_signal_raw_ids"]

        _, meta_tool = store._search_context_impl(
            "what shell command ran obsidian_beacon?", agent=True, limit=10
        )
        assert "rrf_tool_1" not in meta_tool["low_signal_raw_ids"]


# ----------------------------------------------------------------------
# 4. Relation-Graph & Semantic Index SNR Guards
# ----------------------------------------------------------------------


def test_w3h_relations_skip_mechanical_tools_across_all_sync_and_backfill_paths(
    tmp_path: Path,
) -> None:
    base_ts = 1_772_300_000_000
    with closing(HubStore(tmp_path / "hub_rel")) as store:
        # Ingest real human turn, mixed prose+tool_call turn, and 2 pure mechanical tool turns
        store.ingest_event(
            _ai_turn(
                "rel_human",
                "We merged PR #42 for proj-rel.",
                role="user",
                t_start=base_ts,
                project="proj-rel",
                session_id="sess-rel",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "rel_mixed",
                "Running verification for proj-rel now.\n\n[tool_call: Bash] command=pytest",
                role="assistant",
                t_start=base_ts + 1_000,
                project="proj-rel",
                session_id="sess-rel",
                extra_ctx={"has_tool_calls": True},
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "rel_tool_call",
                "[tool_call: exec] command=pytest -q",
                role="assistant",
                t_start=base_ts + 2_000,
                project="proj-rel",
                session_id="sess-rel",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "rel_tool_res",
                "[tool_result: exec (exit=0)]\nAll passed",
                role="tool",
                t_start=base_ts + 3_000,
                project="proj-rel",
                session_id="sess-rel",
            ),
            write_l0=False,
            sync_md=False,
        )

        # (a) Live ingest: 0 relation entities/edges for mechanical tools; >0 for prose & mixed!
        with store._tx(False) as conn:
            ent_ids = {r[0] for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()}
            edge_ids = {
                r[0] for r in conn.execute("SELECT DISTINCT evidence_raw_id FROM relation_edges").fetchall()
            }
        assert "rel_human" in ent_ids
        assert "rel_mixed" in ent_ids
        assert "rel_tool_call" not in ent_ids
        assert "rel_tool_res" not in ent_ids
        assert "rel_tool_call" not in edge_ids
        assert "rel_tool_res" not in edge_ids

        # (b) rebuild_all_relations skips mechanical tools even if curation_tier was NULL (legacy row)
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET curation_tier = NULL")
            stats = cc_relations.rebuild_all_relations(conn, store.entity_registry, blobs=store.blobs)
            ent_ids = {r[0] for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()}
            edge_ids = {
                r[0] for r in conn.execute("SELECT DISTINCT evidence_raw_id FROM relation_edges").fetchall()
            }
        assert stats["events_indexed"] == 2
        assert ent_ids == {"rel_human", "rel_mixed"}
        assert "rel_tool_call" not in edge_ids
        assert "rel_tool_res" not in edge_ids

        # (c) backfill_relations_incremental skips mechanical tools cleanly
        with store._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
        bf = cc_relations.backfill_relations_incremental(store, limit=50, time_budget_s=5.0, reset=True)
        assert bf["ok"] is True
        assert bf["processed"] == 2
        assert bf["skipped_ineligible"] >= 2
        assert bf["completed"] is True
        with store._tx(False) as conn:
            ent_ids = {r[0] for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()}
        assert ent_ids == {"rel_human", "rel_mixed"}

        # (d) resync_incoming_relations_for_raw skips mechanical tool referencing target_raw_id
        with store._tx(True) as conn:
            conn.execute(
                """INSERT INTO raw_events (
                    id, source, connector, source_id, kind, t_start, t_end, t_observed,
                    actor, project, privacy_tier, curation_tier, title, body_text, event_json,
                    deleted, revision, created_at, updated_at
                ) VALUES (
                    'rel_tool_ref', 'ai_chat', 'chat-history/codex', 'sess-rel:ref', 'chat_turn',
                    ?, ?, ?, 'codex', 'proj-rel', 'shareable', NULL,
                    '[codex] [tool_call: exec]', '[tool_call: exec] grep rel_human',
                    ?, 0, 1, ?, ?
                )""",
                (
                    base_ts + 4_000,
                    base_ts + 4_000,
                    base_ts + 4_000,
                    json.dumps(
                        {
                            "id": "rel_tool_ref",
                            "source": "ai_chat",
                            "kind": "chat_turn",
                            "project": "proj-rel",
                            "t_start": base_ts + 4_000,
                            "content": {"text": "[tool_call: exec] grep rel_human"},
                            "context": {"session_id": "sess-rel", "ref": "rel_human"},
                        }
                    ),
                    base_ts + 4_000,
                    base_ts + 4_000,
                ),
            )
            resynced = cc_relations.resync_incoming_relations_for_raw(
                conn, "rel_human", store.entity_registry, blobs=store.blobs
            )
            has_ref = conn.execute(
                "SELECT 1 FROM relation_entities WHERE event_id='rel_tool_ref'"
            ).fetchone()
        assert resynced == 0
        assert has_ref is None


def test_w3h_semantic_excludes_tools_from_index_coverage_and_lazily_purges_bounded(
    tmp_path: Path,
) -> None:
    fake = _FakeEmbedCache()
    base_ts = 1_772_400_000_000
    with closing(HubStore(tmp_path / "hub_sem")) as store:
        # 10 real prose turns + 40 mechanical tool turns
        for i in range(10):
            store.ingest_event(
                _ai_turn(
                    f"sem_prose_{i:02d}",
                    f"Substantive architecture discussion #{i} on memory distillation and indexing.",
                    role="user",
                    t_start=base_ts + i * 1_000,
                    session_id="sess-sem",
                ),
                write_l0=False,
                sync_md=False,
            )
        for i in range(40):
            store.ingest_event(
                _ai_turn(
                    f"sem_tool_{i:02d}",
                    f"[tool_call: exec] command=echo verbose shell trace number {i} padding text",
                    role="assistant",
                    t_start=base_ts + 50_000 + i * 1_000,
                    session_id="sess-sem",
                ),
                write_l0=False,
                sync_md=False,
            )

        with patch.object(semantic, "semantic_available", return_value=True):
            res = store.index_semantic_incremental(
                kinds=("raw",),
                limit=100,
                time_budget_s=10.0,
                embed_cache=fake,
                model_name=fake.model_name,
                cleanup_stale_models=False,
            )
        assert res["indexed"]["raw"] == 10
        assert res["total_indexed"] == 10

        # Coverage denominator excludes the 40 mechanical tool rows -> 10/10 = 1.0 (enabled=True)!
        with store._tx(False) as conn:
            cov = store._semantic_kind_coverage(
                conn,
                model=fake.model_name,
                agent=True,
                at_ms=base_ts + 1_000_000,
            )
        enabled, ratio, weight = cov["raw"]
        assert enabled is True
        assert ratio == pytest.approx(1.0)
        assert weight > 0.55

        # Inject 5 already-embedded mechanical tool vectors + 1 deleted raw vector,
        # and verify bounded lazy purge: privacy/deleted vector purged immediately,
        # mechanical tool vectors purged in bounded batches (`batch_size=2, max_tool_rows=3`).
        vec_bytes = struct.pack("<8f", 1.0, *([0.0] * 7))
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted=1 WHERE id='sem_prose_00'")
            for i in range(5):
                conn.execute(
                    """INSERT OR REPLACE INTO semantic_vectors
                       (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                       VALUES ('raw', ?, ?, 8, ?, ?, ?)""",
                    (f"sem_tool_{i:02d}", fake.model_name, f"h{i}", vec_bytes, base_ts),
                )

        purged_1 = store._purge_ineligible_semantic_vectors(
            kinds=("raw",),
            at_ms=base_ts + 1_000_000,
            batch_size=2,
            max_tool_rows=3,
        )
        assert purged_1 == 4  # 1 deleted prose vector + 3 bounded tool vectors
        with store._tx(False) as conn:
            deleted_still_present = conn.execute(
                "SELECT 1 FROM semantic_vectors WHERE item_kind='raw' AND item_id='sem_prose_00'"
            ).fetchone()
            rem_tool_vecs = int(
                conn.execute(
                    "SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='raw' AND item_id LIKE 'sem_tool_%'"
                ).fetchone()[0]
            )
        assert deleted_still_present is None
        assert rem_tool_vecs == 2

        purged_2 = store._purge_ineligible_semantic_vectors(
            kinds=("raw",),
            at_ms=base_ts + 1_000_000,
            batch_size=2,
            max_tool_rows=3,
        )
        assert purged_2 == 2
        # Clean pass does 0 writes
        assert (
            store._purge_ineligible_semantic_vectors(
                kinds=("raw",), at_ms=base_ts + 1_000_000, batch_size=2, max_tool_rows=3
            )
            == 0
        )


# ----------------------------------------------------------------------
# 5. 100%-Reversible Derived-Index Cleanup Utility (`prune_mechanical_tool_derived_bloat`)
# ----------------------------------------------------------------------


def test_w3h_prune_mechanical_tool_derived_bloat_dry_run_execute_fts_and_idempotency(
    tmp_path: Path,
) -> None:
    base_ts = 1_772_500_000_000
    hub_dir = tmp_path / "hub_prune"
    with closing(HubStore(hub_dir)) as store:
        # Seed 3 real turns (human, assistant, mixed prose+tool_call)
        prose_ids = ["keep_human", "keep_asst", "keep_mixed"]
        store.ingest_event(
            _ai_turn(
                "keep_human",
                "Human planning note about sapphire protocol.",
                role="user",
                t_start=base_ts,
                project="proj-prune",
                session_id="sess-p",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "keep_asst",
                "Assistant summary of sapphire protocol trade-offs.",
                role="assistant",
                t_start=base_ts + 1_000,
                project="proj-prune",
                session_id="sess-p",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "keep_mixed",
                "Checking sapphire protocol config now.\n\n[tool_call: Read] file_path=cfg.yaml",
                role="assistant",
                t_start=base_ts + 2_000,
                project="proj-prune",
                session_id="sess-p",
                extra_ctx={"has_tool_calls": True},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Seed 6 mechanical tool turns + simulate pre-Wave-3H legacy state:
        # curation_tier=NULL + derived relation_entities, relation_edges, semantic_vectors,
        # tracked raw_fts/raw_fts_rowids, AND 1 untracked legacy raw_fts row!
        tool_ids: list[str] = []
        for i in range(6):
            tid = f"legacy_tool_{i}"
            tool_ids.append(tid)
            if i == 5:
                # Non-prefix mechanical kind with custom body
                ev = _ai_turn(
                    tid,
                    "custom synthetic mechanical payload sapphire",
                    role="tool",
                    kind="tool_call",
                    t_start=base_ts + 10_000 + i * 1_000,
                    project="proj-prune",
                    session_id="sess-p",
                )
            else:
                body = (
                    f"[tool_call: exec] command=echo sapphire_{i}"
                    if i % 2 == 0
                    else f"[tool_result: exec (exit=0)]\nsapphire_{i} ok"
                )
                ev = _ai_turn(
                    tid,
                    body,
                    role="assistant" if i % 2 == 0 else "tool",
                    t_start=base_ts + 10_000 + i * 1_000,
                    project="proj-prune",
                    session_id="sess-p",
                )
            store.ingest_event(ev, write_l0=False, sync_md=False)

        vec_bytes = struct.pack("<8f", 1.0, *([0.0] * 7))
        with store._tx(True) as conn:
            # Revert curation_tier to NULL on mechanical tool rows to emulate pre-Wave-3H DB
            conn.executemany(
                "UPDATE raw_events SET curation_tier = NULL WHERE id = ?",
                [(tid,) for tid in tool_ids],
            )
            # Inject legacy derived relation bloat (2 entities + 1 edge per tool row)
            for idx, tid in enumerate(tool_ids):
                conn.execute(
                    """INSERT OR REPLACE INTO relation_entities
                       (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                       VALUES (?, 'project', 'proj-prune', 'scope', 1.0, 'resolved', '{}')""",
                    (tid,),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO relation_entities
                       (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                       VALUES (?, 'session', 'sess-p', 'session', 1.0, 'resolved', '{}')""",
                    (tid,),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO relation_edges
                       (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                        evidence_raw_id, project, t_event, confidence, metadata_json)
                       VALUES (?, 'execution', 'raw', ?, 'executed_in', 'session', 'sess-p',
                               ?, 'proj-prune', ?, 1.0, '{}')""",
                    (f"rel_legacy_{idx}", tid, tid, base_ts + idx),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO semantic_vectors
                       (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                       VALUES ('raw', ?, 'fake-model', 8, ?, ?, ?)""",
                    (tid, f"th_{idx}", vec_bytes, base_ts),
                )
            # Also insert a semantic vector for a real prose turn (must survive!)
            conn.execute(
                """INSERT OR REPLACE INTO semantic_vectors
                   (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                   VALUES ('raw', 'keep_human', 'fake-model', 8, 'th_keep', ?, ?)""",
                (vec_bytes, base_ts),
            )
            # Drop tracking row on legacy_tool_0 to test untracked legacy raw_fts deletion too!
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id='legacy_tool_0'")

        # 1. Dry-run (prune_fts=False and prune_fts=True) makes ZERO mutations
        dry_no_fts = store.prune_mechanical_tool_derived_bloat(dry_run=True, prune_fts=False)
        assert dry_no_fts["dry_run"] is True
        assert dry_no_fts["tagged_events"] == 6
        assert dry_no_fts["deleted_relation_entities"] == 12
        assert dry_no_fts["deleted_relation_edges"] == 6
        assert dry_no_fts["deleted_semantic_vectors"] == 6
        assert dry_no_fts["deleted_fts_rows"] == 0
        assert dry_no_fts["has_more"] is True
        assert dry_no_fts["done"] is False
        assert dry_no_fts["next_after_rowid"] == 0
        assert dry_no_fts["batches_written"] == 0

        dry_with_fts = store.prune_mechanical_tool_derived_bloat(dry_run=True, prune_fts=True)
        assert dry_with_fts["dry_run"] is True
        assert dry_with_fts["deleted_fts_rows"] == 6
        assert dry_with_fts["has_more"] is True
        assert dry_with_fts["done"] is False

        # Verify nothing mutated by dry_run
        with store._tx(False) as conn:
            assert int(conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]) == 9
            assert (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM raw_events WHERE curation_tier='tool_trace'"
                    ).fetchone()[0]
                )
                == 0
            )

        # 2. Bounded incremental execution (`batch_size=3, max_batches=1`) immediately prunes
        #    relations, vectors, and tracked FTS on Batch 1 alongside tagging (no phase starvation!)
        part1 = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=3,
            prune_fts=True,
            max_batches=1,
            time_budget_s=20.0,
        )
        assert part1["dry_run"] is False
        assert part1["tagged_events"] == 3
        assert part1["deleted_relation_entities"] == 6
        assert part1["deleted_relation_edges"] == 3
        assert part1["deleted_semantic_vectors"] == 3
        # legacy_tool_0 had its raw_fts_rowids deleted (untracked), while legacy_tool_1/2 are tracked
        assert part1["deleted_fts_rows"] == 2
        assert part1["batches_written"] == 1
        assert part1["next_after_rowid"] > 0
        assert part1["has_more"] is True
        assert part1["done"] is False

        # 3. Resume from `next_after_rowid` to drain remaining rows + untracked legacy FTS row
        part2 = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=3,
            prune_fts=True,
            max_batches=None,
            time_budget_s=20.0,
            start_after_rowid=part1["next_after_rowid"],
        )
        assert part2["dry_run"] is False
        assert part2["tagged_events"] == 3
        assert part2["deleted_relation_entities"] == 6
        assert part2["deleted_relation_edges"] == 3
        assert part2["deleted_semantic_vectors"] == 3
        assert part2["deleted_fts_rows"] == 4  # 3 tracked + 1 untracked legacy_tool_0
        assert part2["next_after_rowid"] > part1["next_after_rowid"]
        assert part2["has_more"] is False
        assert part2["done"] is True
        assert part2["elapsed_ms"] >= 0

        # 4. Invariant checks: ZERO L0 raw_events deleted; prose derived indexes 100% intact; FTS valid!
        with store._tx(False) as conn:
            total_raw = int(conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0])
            tagged_raw = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_events WHERE curation_tier='tool_trace'"
                ).fetchone()[0]
            )
            rem_tool_ents = int(
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities WHERE event_id LIKE 'legacy_tool_%'"
                ).fetchone()[0]
            )
            rem_tool_edges = int(
                conn.execute(
                    "SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id LIKE 'legacy_tool_%'"
                ).fetchone()[0]
            )
            rem_tool_vecs = int(
                conn.execute(
                    "SELECT COUNT(*) FROM semantic_vectors WHERE item_id LIKE 'legacy_tool_%'"
                ).fetchone()[0]
            )
            rem_tool_fts = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_fts WHERE raw_id LIKE 'legacy_tool_%'"
                ).fetchone()[0]
            )
            rem_tool_rowids = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_fts_rowids WHERE raw_id LIKE 'legacy_tool_%'"
                ).fetchone()[0]
            )
            kept_prose_ents = {
                r[0] for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()
            }
            kept_prose_vecs = {
                r[0] for r in conn.execute("SELECT item_id FROM semantic_vectors").fetchall()
            }
            kept_prose_fts = {r[0] for r in conn.execute("SELECT raw_id FROM raw_fts").fetchall()}
            quick_check = str(conn.execute("PRAGMA quick_check(1)").fetchone()[0])

        assert total_raw == 9  # ZERO L0 deletion!
        assert tagged_raw == 6
        assert rem_tool_ents == 0
        assert rem_tool_edges == 0
        assert rem_tool_vecs == 0
        assert rem_tool_fts == 0
        assert rem_tool_rowids == 0
        assert set(prose_ids).issubset(kept_prose_ents)
        assert kept_prose_vecs == {"keep_human"}
        assert kept_prose_fts == set(prose_ids)
        assert quick_check == "ok"

        # FTS5 internal integrity check passes after deletes
        with store._tx(True) as conn:
            conn.execute("INSERT INTO raw_fts(raw_fts) VALUES('integrity-check')")

        # 5. Strict idempotency: second run acquires ZERO write transactions!
        write_tx_calls = 0
        orig_tx = store._tx

        def _spy_tx(write: bool = False, *, batch: bool = False):
            nonlocal write_tx_calls
            if write:
                write_tx_calls += 1
            return orig_tx(write, batch=batch)

        with patch.object(store, "_tx", side_effect=_spy_tx):
            clean_run = store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=3,
                prune_fts=True,
            )
        assert write_tx_calls == 0
        assert clean_run["tagged_events"] == 0
        assert clean_run["deleted_relation_entities"] == 0
        assert clean_run["deleted_relation_edges"] == 0
        assert clean_run["deleted_semantic_vectors"] == 0
        assert clean_run["deleted_fts_rows"] == 0
        assert clean_run["batches_written"] == 0
        assert clean_run["has_more"] is False
        assert clean_run["done"] is True

        # 6. Full reversibility: L0 rows still readable via get_raw() and FTS rebuildable
        raw_t0 = store.get_raw("legacy_tool_0")
        assert "[tool_call: exec]" in raw_t0["body_text"]
        assert raw_t0["curation_tier"] == "tool_trace"

    # 7. Read-only store guard: dry_run=True allowed, dry_run=False rejected with 403
    with closing(HubStore(hub_dir, read_only=True)) as ro_store:
        ro_dry = ro_store.prune_mechanical_tool_derived_bloat(dry_run=True, prune_fts=True)
        assert ro_dry["dry_run"] is True
        assert ro_dry["has_more"] is False
        assert ro_dry["done"] is True
        with pytest.raises(HubStoreError) as exc_info:
            ro_store.prune_mechanical_tool_derived_bloat(dry_run=False)
        assert exc_info.value.status == 403


def test_w3i_prune_batch1_combined_no_phase_starvation_and_keyset_resume(tmp_path: Path) -> None:
    """Wave 3I-3: Batch-1 combined prune + keyset resume + already-tagged leftover sweep."""
    base_ts = 1_772_600_000_000
    hub_dir = tmp_path / "hub_w3i_keyset"
    vec_bytes = struct.pack("<8f", 1.0, *([0.0] * 7))

    with closing(HubStore(hub_dir)) as store:
        # Seed 3 non-tool prose events that MUST remain completely untouched
        prose_ids = ["w3i_prose_0", "w3i_prose_1", "w3i_prose_2"]
        for i, pid in enumerate(prose_ids):
            store.ingest_event(
                _ai_turn(
                    pid,
                    f"Real architecture discussion note #{i} about amber protocol.",
                    role="user" if i == 0 else "assistant",
                    t_start=base_ts + i * 1_000,
                    project="proj-w3i",
                    session_id="sess-w3i",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Seed 10 mechanical tool rows + 1 manually pinned mechanical tool row
        tool_ids = [f"w3i_tool_{i}" for i in range(10)]
        for i, tid in enumerate(tool_ids):
            body = (
                f"[tool_call: bash] echo amber_{i}"
                if i % 2 == 0
                else f"[tool_result: bash (exit=0)]\namber_{i}"
            )
            store.ingest_event(
                _ai_turn(
                    tid,
                    body,
                    role="assistant" if i % 2 == 0 else "tool",
                    t_start=base_ts + 10_000 + i * 1_000,
                    project="proj-w3i",
                    session_id="sess-w3i",
                ),
                write_l0=False,
                sync_md=False,
            )
        store.ingest_event(
            _ai_turn(
                "w3i_tool_pinned",
                "[tool_call: bash] echo pinned_keep_tier",
                role="assistant",
                t_start=base_ts + 30_000,
                project="proj-w3i",
                session_id="sess-w3i",
                extra_ctx={"curation_tier": "pinned"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Emulate live #283 state:
        # - tool_0..tool_3 ALREADY tagged `tool_trace` WITH leftover relation_entities/edges/vectors
        # - tool_4..tool_9 untagged (NULL) WITH relation_entities/edges/vectors
        # - w3i_tool_pinned stays `pinned` WITH 1 leftover relation_entity
        # - prose_0..prose_2 have relations + vectors that must NEVER be touched
        with store._tx(True) as conn:
            conn.executemany(
                "UPDATE raw_events SET curation_tier = 'tool_trace' WHERE id = ?",
                [(tid,) for tid in tool_ids[:4]],
            )
            conn.executemany(
                "UPDATE raw_events SET curation_tier = NULL WHERE id = ?",
                [(tid,) for tid in tool_ids[4:]],
            )
            for idx, tid in enumerate(tool_ids):
                conn.execute(
                    """INSERT OR REPLACE INTO relation_entities
                       (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                       VALUES (?, 'project', 'proj-w3i', 'scope', 1.0, 'resolved', '{}')""",
                    (tid,),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO relation_entities
                       (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                       VALUES (?, 'session', 'sess-w3i', 'session', 1.0, 'resolved', '{}')""",
                    (tid,),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO relation_edges
                       (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                        evidence_raw_id, project, t_event, confidence, metadata_json)
                       VALUES (?, 'execution', 'raw', ?, 'executed_in', 'session', 'sess-w3i',
                               ?, 'proj-w3i', ?, 1.0, '{}')""",
                    (f"w3i_edge_{idx}", tid, tid, base_ts + idx),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO semantic_vectors
                       (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                       VALUES ('raw', ?, 'fake-model', 8, ?, ?, ?)""",
                    (tid, f"w3i_th_{idx}", vec_bytes, base_ts),
                )
            conn.execute(
                """INSERT OR REPLACE INTO relation_entities
                   (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                   VALUES ('w3i_tool_pinned', 'project', 'proj-w3i', 'scope', 1.0, 'resolved', '{}')"""
            )
            for idx, pid in enumerate(prose_ids):
                conn.execute(
                    """INSERT OR REPLACE INTO relation_edges
                       (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                        evidence_raw_id, project, t_event, confidence, metadata_json)
                       VALUES (?, 'project', 'raw', ?, 'discusses', 'project', 'proj-w3i',
                               ?, 'proj-w3i', ?, 1.0, '{}')""",
                    (f"w3i_prose_edge_{idx}", pid, pid, base_ts + idx),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO semantic_vectors
                       (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                       VALUES ('raw', ?, 'fake-model', 8, ?, ?, ?)""",
                    (pid, f"w3i_prose_th_{idx}", vec_bytes, base_ts),
                )

            tool_rowids = {
                str(r["id"]): int(r["rowid"])
                for r in conn.execute(
                    "SELECT rowid, id FROM raw_events WHERE id LIKE 'w3i_tool_%' ORDER BY rowid ASC"
                ).fetchall()
            }

        # 1. Dry-run preview must be 100% read-only and exact
        dry = store.prune_mechanical_tool_derived_bloat(dry_run=True, prune_fts=False)
        assert dry["dry_run"] is True
        assert dry["tagged_events"] == 6  # tool_4..tool_9 (tool_0..tool_3 already tagged; pinned protected)
        assert dry["deleted_relation_entities"] == 20  # 10 * 2 (w3i_tool_pinned protected)
        assert dry["deleted_relation_edges"] == 10
        assert dry["deleted_semantic_vectors"] == 10
        assert dry["has_more"] is True
        assert dry["done"] is False
        assert dry["next_after_rowid"] == 0

        # 2. Batch 1 (`max_batches=1, batch_size=2`): IMMEDIATELY deletes relations & vectors
        #    for already-tagged tool_0 & tool_1 (zero phase starvation!)
        b1 = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=2,
            prune_fts=False,
            max_batches=1,
            time_budget_s=20.0,
            start_after_rowid=0,
        )
        assert b1["batches_written"] == 1
        assert b1["tagged_events"] == 0  # tool_0 & tool_1 were already tagged `tool_trace`
        assert b1["deleted_relation_entities"] == 4
        assert b1["deleted_relation_edges"] == 2
        assert b1["deleted_semantic_vectors"] == 2
        assert b1["next_after_rowid"] == tool_rowids["w3i_tool_1"]
        assert b1["has_more"] is True
        assert b1["done"] is False

        # 3. Multi-call keyset resumption (`start_after_rowid` -> `next_after_rowid` -> `done=True`)
        totals = {
            "tagged_events": b1["tagged_events"],
            "deleted_relation_entities": b1["deleted_relation_entities"],
            "deleted_relation_edges": b1["deleted_relation_edges"],
            "deleted_semantic_vectors": b1["deleted_semantic_vectors"],
        }
        cursors = [b1["next_after_rowid"]]
        cursor = b1["next_after_rowid"]
        step = 1
        while True:
            step += 1
            assert step <= 10, "Keyset resume loop must terminate in bounded calls"
            res = store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=2,
                prune_fts=False,
                max_batches=1,
                time_budget_s=20.0,
                start_after_rowid=cursor,
            )
            assert res["next_after_rowid"] > cursor, "Cursor must strictly advance without revisiting rowids"
            if res["batches_written"] > 0 or not res["done"]:
                assert res["deleted_relation_entities"] > 0, "Every active batch must immediately prune relations"
            for k in totals:
                totals[k] += res[k]
            cursor = res["next_after_rowid"]
            cursors.append(cursor)
            if res["done"]:
                assert res["has_more"] is False
                break
            assert res["has_more"] is True

        assert cursors == sorted(set(cursors))
        assert totals == {
            "tagged_events": 6,
            "deleted_relation_entities": 20,
            "deleted_relation_edges": 10,
            "deleted_semantic_vectors": 10,
        }

        # 4. Invariants: zero L0 deletion, pinned tier + derived rows preserved, prose relations/vectors untouched
        with store._tx(False) as conn:
            assert int(conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]) == 14
            pinned_tier = conn.execute(
                "SELECT curation_tier FROM raw_events WHERE id='w3i_tool_pinned'"
            ).fetchone()[0]
            assert pinned_tier == "pinned"
            assert (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM relation_entities WHERE event_id = 'w3i_tool_pinned'"
                    ).fetchone()[0]
                )
                == 1
            )
            assert (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM relation_entities "
                        "WHERE event_id LIKE 'w3i_tool_%' AND event_id != 'w3i_tool_pinned'"
                    ).fetchone()[0]
                )
                == 0
            )
            assert (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id LIKE 'w3i_tool_%'"
                    ).fetchone()[0]
                )
                == 0
            )
            assert (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM semantic_vectors WHERE item_id LIKE 'w3i_tool_%'"
                    ).fetchone()[0]
                )
                == 0
            )
            prose_edges = {
                r[0] for r in conn.execute("SELECT evidence_raw_id FROM relation_edges").fetchall()
            }
            prose_vecs = {
                r[0] for r in conn.execute("SELECT item_id FROM semantic_vectors").fetchall()
            }
            assert prose_edges == set(prose_ids)
            assert prose_vecs == set(prose_ids)

        # 5. Strict idempotency from `start_after_rowid=0`: zero writes, all zeros, done=True
        write_tx_calls = 0
        orig_tx = store._tx

        def _spy_tx(write: bool = False, *, batch: bool = False):
            nonlocal write_tx_calls
            if write:
                write_tx_calls += 1
            return orig_tx(write, batch=batch)

        with patch.object(store, "_tx", side_effect=_spy_tx):
            second = store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=2,
                prune_fts=False,
                start_after_rowid=0,
            )
        assert write_tx_calls == 0
        assert second["tagged_events"] == 0
        assert second["deleted_relation_entities"] == 0
        assert second["deleted_relation_edges"] == 0
        assert second["deleted_semantic_vectors"] == 0
        assert second["deleted_fts_rows"] == 0
        assert second["batches_written"] == 0
        assert second["has_more"] is False
        assert second["done"] is True

        # 6. Strict keyset cursor proof: `start_after_rowid` never revisits earlier rowids
        with store._tx(True) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO relation_entities
                   (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                   VALUES ('w3i_tool_0', 'project', 'proj-w3i', 'scope', 1.0, 'resolved', '{}'),
                          ('w3i_tool_9', 'project', 'proj-w3i', 'scope', 1.0, 'resolved', '{}')"""
            )
        after_mid = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=5,
            prune_fts=False,
            start_after_rowid=tool_rowids["w3i_tool_5"],
        )
        assert after_mid["deleted_relation_entities"] == 1  # only w3i_tool_9 (> w3i_tool_5)
        assert after_mid["done"] is True
        assert after_mid["has_more"] is False
        with store._tx(False) as conn:
            rem_t0 = int(
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities WHERE event_id='w3i_tool_0'"
                ).fetchone()[0]
            )
            rem_t9 = int(
                conn.execute(
                    "SELECT COUNT(*) FROM relation_entities WHERE event_id='w3i_tool_9'"
                ).fetchone()[0]
            )
        assert rem_t0 == 1  # untouched because rowid <= start_after_rowid
        assert rem_t9 == 0

        # Starting from 0 sweeps the remaining earlier row cleanly
        sweep_t0 = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=5,
            prune_fts=False,
            start_after_rowid=0,
        )
        assert sweep_t0["deleted_relation_entities"] == 1
        assert sweep_t0["done"] is True
        assert sweep_t0["has_more"] is False

        # 7. `prune_fts=True` + mid-table `start_after_rowid`: dry_run == execute and
        #    untracked legacy FTS sweep NEVER reaches back to delete tracked `rowid <= mid`!
        mid_hub = tmp_path / "hub_w3i_fts_mid"
        with closing(HubStore(mid_hub)) as mid_store:
            for i in range(4):
                mid_store.ingest_event(
                    _ai_turn(
                        f"fts_mid_{i}",
                        f"[tool_call: exec] echo mid_{i}",
                        role="assistant",
                        t_start=base_ts + 50_000 + i * 1_000,
                        project="proj-w3i",
                        session_id="sess-w3i",
                    ),
                    write_l0=False,
                    sync_md=False,
                )
            with mid_store._tx(False) as conn:
                mid_rowids = {
                    str(r["id"]): int(r["rowid"])
                    for r in conn.execute("SELECT rowid, id FROM raw_events ORDER BY rowid ASC").fetchall()
                }
            mid_cursor = mid_rowids["fts_mid_1"]
            dry_mid = mid_store.prune_mechanical_tool_derived_bloat(
                dry_run=True,
                prune_fts=True,
                start_after_rowid=mid_cursor,
            )
            exec_mid = mid_store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=10,
                prune_fts=True,
                start_after_rowid=mid_cursor,
            )
            assert dry_mid["deleted_fts_rows"] == 2
            assert exec_mid["deleted_fts_rows"] == dry_mid["deleted_fts_rows"]
            assert exec_mid["done"] is True
            assert exec_mid["has_more"] is False
            with mid_store._tx(False) as conn:
                kept_fts = {r[0] for r in conn.execute("SELECT raw_id FROM raw_fts").fetchall()}
                kept_rowids = {r[0] for r in conn.execute("SELECT raw_id FROM raw_fts_rowids").fetchall()}
            assert kept_fts == {"fts_mid_0", "fts_mid_1"}
            assert kept_rowids == {"fts_mid_0", "fts_mid_1"}


def test_w3i_prune_chunked_in_params_and_explain_query_plan_guards(tmp_path: Path) -> None:
    """Wave 3I-3: >400-row chunked IN deletes + EXPLAIN QUERY PLAN guarantees (no TEMP B-TREE)."""
    base_ts = 1_772_700_000_000
    hub_dir = tmp_path / "hub_w3i_eqp"
    vec_bytes = struct.pack("<8f", 1.0, *([0.0] * 7))

    with closing(HubStore(hub_dir)) as store:
        # Bulk-insert 450 mechanical tool rows (> 400-param IN chunk boundary) + 50 non-tool rows
        with store._tx(True) as conn:
            raw_rows = []
            re_rows = []
            rg_rows = []
            sv_rows = []
            for i in range(500):
                rid = f"eqp_ev_{i:04d}"
                is_tool = i < 450
                src = "ai_chat" if is_tool else "browser"
                body = f"[tool_call: exec] echo {i}" if is_tool else f"Browser doc {i}"
                raw_rows.append(
                    (
                        rid,
                        src,
                        "test_conn",
                        f"src_{i}",
                        "chat_turn" if is_tool else "page_visit",
                        base_ts + i,
                        base_ts + i,
                        base_ts + i,
                        "dev",
                        "actor",
                        "proj-eqp",
                        None,
                        "shareable",
                        1.0,
                        None,
                        "title",
                        body,
                        None,
                        len(body),
                        None,
                        "{}",
                        f"hash_{i}",
                        None,
                        0,
                        1,
                        base_ts,
                        base_ts,
                    )
                )
                re_rows.append((rid, "project", "proj-eqp", "scope", 1.0, "resolved", "{}"))
                rg_rows.append(
                    (
                        f"eqp_rg_{i}",
                        "execution",
                        "raw",
                        rid,
                        "in",
                        "project",
                        "proj-eqp",
                        rid,
                        "proj-eqp",
                        base_ts + i,
                        1.0,
                        "{}",
                    )
                )
                sv_rows.append(("raw", rid, "fake-model", 8, f"th_{i}", vec_bytes, base_ts))
            conn.executemany(
                "INSERT INTO raw_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                raw_rows,
            )
            conn.executemany("INSERT INTO relation_entities VALUES (?,?,?,?,?,?,?)", re_rows)
            conn.executemany(
                "INSERT INTO relation_edges VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rg_rows
            )
            conn.executemany("INSERT INTO semantic_vectors VALUES (?,?,?,?,?,?,?)", sv_rows)
            conn.execute("ANALYZE")

        # 1. Verify EXPLAIN QUERY PLAN for keyset SELECT and all indexed DELETE statements
        mech_r = mechanical_ai_tool_sql("r")
        needs_work = (
            "COALESCE(r.curation_tier, '') NOT IN ('tool_trace', 'curated', 'manual', 'pinned') "
            "OR EXISTS (SELECT 1 FROM relation_entities re WHERE re.event_id = r.id) "
            "OR EXISTS (SELECT 1 FROM relation_edges rg WHERE rg.evidence_raw_id = r.id) "
            "OR EXISTS (SELECT 1 FROM semantic_vectors sv WHERE sv.item_kind = 'raw' AND sv.item_id = r.id)"
        )
        with store._tx(False) as conn:
            sel_plan = [
                str(r["detail"])
                for r in conn.execute(
                    f"""EXPLAIN QUERY PLAN
                        SELECT r.rowid AS _rowid, r.id, r.curation_tier
                        FROM raw_events r NOT INDEXED
                        WHERE r.rowid > ? AND r.rowid <= ?
                          AND {mech_r}
                          AND ({needs_work})
                        ORDER BY r.rowid ASC
                        LIMIT ?""",
                    (0, 50_000, 2000),
                ).fetchall()
            ]
            del_re_plan = [
                str(r["detail"])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM relation_entities WHERE event_id IN ('eqp_ev_0000', 'eqp_ev_0001')"
                ).fetchall()
            ]
            del_rg_plan = [
                str(r["detail"])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM relation_edges WHERE evidence_raw_id IN ('eqp_ev_0000', 'eqp_ev_0001')"
                ).fetchall()
            ]
            del_sv_plan = [
                str(r["detail"])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM semantic_vectors WHERE item_kind = 'raw' AND item_id IN ('eqp_ev_0000', 'eqp_ev_0001')"
                ).fetchall()
            ]

        sel_text = " | ".join(sel_plan)
        assert "TEMP B-TREE" not in sel_text, f"Unexpected TEMP B-TREE in keyset SELECT: {sel_plan}"
        assert "INTEGER PRIMARY KEY" in sel_text, f"Expected rowid keyset seek: {sel_plan}"
        assert "idx_rel_entities_event" in sel_text
        assert "idx_rel_edges_evidence" in sel_text
        assert "sqlite_autoindex_semantic_vectors_1" in sel_text
        assert any("idx_rel_entities_event" in d for d in del_re_plan), del_re_plan
        assert any("idx_rel_edges_evidence" in d for d in del_rg_plan), del_rg_plan
        assert any("sqlite_autoindex_semantic_vectors_1" in d for d in del_sv_plan), del_sv_plan

        # 2. Execute single batch > 400 rows (450 rows across 2 internal 400-param IN chunks)
        res = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=500,
            prune_fts=False,
            max_batches=1,
            time_budget_s=20.0,
        )
        assert res["batches_written"] == 1
        assert res["tagged_events"] == 450
        assert res["deleted_relation_entities"] == 450
        assert res["deleted_relation_edges"] == 450
        assert res["deleted_semantic_vectors"] == 450
        assert res["has_more"] is False
        assert res["done"] is True

        # Non-tool browser rows and their derived relations/vectors stay 100% intact
        with store._tx(False) as conn:
            assert int(conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]) == 500
            assert int(conn.execute("SELECT COUNT(*) FROM relation_entities").fetchone()[0]) == 50
            assert int(conn.execute("SELECT COUNT(*) FROM relation_edges").fetchone()[0]) == 50
            assert int(conn.execute("SELECT COUNT(*) FROM semantic_vectors").fetchone()[0]) == 50


# ----------------------------------------------------------------------
# 6. Wave 3K-2: Phase-2 Untracked-FTS Exact Parity Short-Circuit & Soundness
# ----------------------------------------------------------------------


def test_w3k_phase2_fts_parity_shortcircuit_post_prune_tight_budget(tmp_path: Path) -> None:
    """1:1 tracked DB post-prune terminates cleanly (`has_more=False, done=True`) under tight budget."""
    base_ts = 1_772_800_000_000
    hub_dir = tmp_path / "hub_w3k_parity"

    with closing(HubStore(hub_dir)) as store:
        # Bulk-insert 2,000 already-pruned mechanical `tool_trace` rows (both prefix & non-prefix,
        # NOT in `raw_fts` / `raw_fts_rowids`) + 200 tracked prose rows (1:1 parity in `raw_fts`
        # and `raw_chunks_fts`).
        with store._tx(True) as conn:
            raw_rows = []
            for i in range(2000):
                rid = f"w3k_pruned_tool_{i:04d}"
                if i % 3 == 0:
                    kind = "tool_call"
                    body = json.dumps({"type": "tool_use", "name": "exec", "idx": i})
                elif i % 3 == 1:
                    kind = "mcp_tool_use"
                    body = f"opaque non-prefix mechanical payload {i}"
                else:
                    kind = "chat_turn"
                    body = f"[tool_call: exec] echo pruned_{i}"
                raw_rows.append(
                    (
                        rid,
                        "ai_chat",
                        "chat-history/codex",
                        f"sess-w3k:{rid}",
                        kind,
                        base_ts + i,
                        base_ts + i,
                        base_ts + i,
                        "dev",
                        "codex",
                        "proj-w3k",
                        None,
                        "shareable",
                        1.0,
                        "tool_trace",
                        f"[codex] {rid}",
                        body,
                        None,
                        len(body),
                        None,
                        "{}",
                        f"hash_t_{i}",
                        None,
                        0,
                        1,
                        base_ts,
                        base_ts,
                    )
                )
            for i in range(200):
                rid = f"w3k_prose_{i:04d}"
                body = f"Substantive human design decision #{i} about quartz memory architecture."
                raw_rows.append(
                    (
                        rid,
                        "ai_chat",
                        "chat-history/codex",
                        f"sess-w3k:{rid}",
                        "chat_turn",
                        base_ts + 50_000 + i,
                        base_ts + 50_000 + i,
                        base_ts + 50_000 + i,
                        "dev",
                        "self",
                        "proj-w3k",
                        None,
                        "shareable",
                        1.0,
                        None,
                        f"[codex] {rid}",
                        body,
                        None,
                        len(body),
                        None,
                        "{}",
                        f"hash_p_{i}",
                        None,
                        0,
                        1,
                        base_ts,
                        base_ts,
                    )
                )
            conn.executemany(
                "INSERT INTO raw_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                raw_rows,
            )
            # Track all 200 prose rows 1:1 in raw_fts & 20 in raw_chunks_fts
            for i in range(200):
                rid = f"w3k_prose_{i:04d}"
                cur = conn.execute(
                    "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                    (rid, f"substantive quartz memory design {i}"),
                )
                conn.execute(
                    "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES (?, 'raw_fts', ?)",
                    (rid, int(cur.lastrowid)),
                )
                if i < 20:
                    ccur = conn.execute(
                        "INSERT INTO raw_chunks_fts(raw_id, chunk_offset, chunk_len, tokens) VALUES (?, 0, 64, ?)",
                        (rid, f"quartz chunk {i}"),
                    )
                    conn.execute(
                        "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES (?, 'raw_chunks_fts', ?)",
                        (rid, int(ccur.lastrowid)),
                    )
            max_rowid = int(conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()[0])

            # 1. Exact parity helpers report zero untracked rows for both FTS tables
            assert store._list_untracked_fts_rowids(conn, "raw_fts") == []
            assert store._list_untracked_fts_rowids(conn, "raw_chunks_fts") == []
            assert store._has_untracked_fts_rows(conn, "raw_fts") is False
            assert store._has_untracked_fts_rows(conn, "raw_chunks_fts") is False

            # 2. EXPLAIN QUERY PLAN guards: parity EXCEPT uses compact *_docsize (no raw_fts/raw_events scan),
            #    chunk filter uses O(1) FTS5 rowid seek + covering PK index, fallback uses FTS5 keyset range!
            except_plan = [
                str(r["detail"])
                for r in conn.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT id FROM raw_fts_docsize
                       EXCEPT
                       SELECT fts_rowid FROM raw_fts_rowids WHERE tbl = ?""",
                    ("raw_fts",),
                ).fetchall()
            ]
            except_text = " | ".join(except_plan)
            assert "raw_fts_docsize" in except_text
            assert "raw_fts_rowids" in except_text
            assert "VIRTUAL TABLE" not in except_text
            assert "raw_events" not in except_text

            mech_r = mechanical_ai_tool_sql("r")
            chunk_plan = [
                str(r["detail"])
                for r in conn.execute(
                    f"""EXPLAIN QUERY PLAN
                        SELECT f.rowid AS _rowid, f.raw_id
                        FROM raw_fts f
                        CROSS JOIN raw_events r ON r.id = f.raw_id
                        WHERE f.rowid IN (?, ?)
                          AND {mech_r}
                          AND NOT EXISTS (
                              SELECT 1 FROM raw_fts_rowids m
                              WHERE m.raw_id = f.raw_id AND m.tbl = ? AND m.fts_rowid = f.rowid
                          )""",
                    (1, 2, "raw_fts"),
                ).fetchall()
            ]
            chunk_text = " | ".join(chunk_plan)
            assert "VIRTUAL TABLE INDEX 0:=" in chunk_text, chunk_plan
            assert "sqlite_autoindex_raw_fts_rowids_1" in chunk_text, chunk_plan
            assert "sqlite_autoindex_raw_events_1" in chunk_text, chunk_plan
            assert "TEMP B-TREE" not in chunk_text, chunk_plan

            fallback_plan = [
                str(r["detail"])
                for r in conn.execute(
                    f"""EXPLAIN QUERY PLAN
                        SELECT f.rowid AS _rowid, f.raw_id
                        FROM raw_fts f
                        CROSS JOIN raw_events r ON r.id = f.raw_id
                        WHERE f.rowid > ? AND f.rowid <= ?
                          AND {mech_r}
                          AND NOT EXISTS (
                              SELECT 1 FROM raw_fts_rowids m
                              WHERE m.raw_id = f.raw_id AND m.tbl = ? AND m.fts_rowid = f.rowid
                          )
                        ORDER BY f.rowid ASC
                        LIMIT ?""",
                    (0, 1000, "raw_fts", 100),
                ).fetchall()
            ]
            fallback_text = " | ".join(fallback_plan)
            assert "VIRTUAL TABLE INDEX 64:><" in fallback_text, fallback_plan
            assert "TEMP B-TREE" not in fallback_text, fallback_plan

        # 3. Phase-2 tail call (mirrors live Passes 36-37) with tight time_budget_s=0.05:
        #    terminates cleanly with ZERO write transactions, has_more=False, done=True!
        write_tx_calls = 0
        orig_tx = store._tx

        def _spy_tx(write: bool = False, *, batch: bool = False):
            nonlocal write_tx_calls
            if write:
                write_tx_calls += 1
            return orig_tx(write, batch=batch)

        with patch.object(store, "_tx", side_effect=_spy_tx):
            tail_exec = store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=1000,
                prune_fts=True,
                max_batches=15,
                time_budget_s=0.05,
                start_after_rowid=max_rowid,
            )
            full_exec = store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=1000,
                prune_fts=True,
                max_batches=15,
                time_budget_s=0.5,
                start_after_rowid=0,
            )
            tail_dry = store.prune_mechanical_tool_derived_bloat(
                dry_run=True,
                prune_fts=True,
                start_after_rowid=max_rowid,
            )

        assert write_tx_calls == 0
        for res in (tail_exec, full_exec, tail_dry):
            assert res["tagged_events"] == 0
            assert res["deleted_fts_rows"] == 0
            assert res["batches_written"] == 0
            assert res["has_more"] is False
            assert res["done"] is True
        assert tail_exec["elapsed_ms"] < 50.0


def test_w3k_phase2_soundness_orphan_rowids_cannot_mask_untracked_legacy_fts(
    tmp_path: Path,
) -> None:
    """Orphan `raw_fts_rowids` rows (even when total counts match 1:1) MUST NOT hide untracked FTS rows."""
    base_ts = 1_772_850_000_000
    hub_dir = tmp_path / "hub_w3k_orphan_soundness"

    with closing(HubStore(hub_dir)) as store:
        # Seed 3 prose turns + 2 mechanical tool turns (1 prefix, 1 non-prefix JSON tool_call)
        for i in range(3):
            store.ingest_event(
                _ai_turn(
                    f"keep_prose_{i}",
                    f"Human discussion note #{i} on emerald consistency invariants.",
                    role="user",
                    t_start=base_ts + i * 1_000,
                    project="proj-emerald",
                    session_id="sess-em",
                ),
                write_l0=False,
                sync_md=False,
            )
        store.ingest_event(
            _ai_turn(
                "untracked_prefix_tool",
                "[tool_call: exec] command=echo emerald_prefix",
                role="assistant",
                t_start=base_ts + 10_000,
                project="proj-emerald",
                session_id="sess-em",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _ai_turn(
                "untracked_json_tool",
                json.dumps({"type": "tool_use", "name": "read_file", "path": "emerald.py"}),
                role="tool",
                kind="tool_call",
                t_start=base_ts + 11_000,
                project="proj-emerald",
                session_id="sess-em",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Create exact count collision:
        # - Remove tracking rows for BOTH mechanical tool rows (2 genuine untracked FTS rows)
        # - Inject 2 orphan `raw_fts_rowids` rows (1 synthetic missing rowid + 1 deleted FTS rowid)
        with store._tx(True) as conn:
            conn.execute(
                "DELETE FROM raw_fts_rowids WHERE raw_id IN ('untracked_prefix_tool', 'untracked_json_tool')"
            )
            conn.execute("DELETE FROM raw_fts WHERE raw_id = 'keep_prose_2'")  # leaves orphan row in raw_fts_rowids
            conn.execute(
                "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES ('orphan_ghost_event', 'raw_fts', 999999)"
            )
            # Tag mechanical rows as already `tool_trace` so Phase 1 has 0 work and Phase 2 alone catches them
            conn.execute(
                "UPDATE raw_events SET curation_tier = 'tool_trace' "
                "WHERE id IN ('untracked_prefix_tool', 'untracked_json_tool')"
            )

            fts_cnt = int(conn.execute("SELECT COUNT(*) FROM raw_fts").fetchone()[0])
            tracked_cnt = int(
                conn.execute("SELECT COUNT(*) FROM raw_fts_rowids WHERE tbl = 'raw_fts'").fetchone()[0]
            )
            # Total counts are IDENTICAL (4 == 4), which would fool naive COUNT == COUNT!
            assert fts_cnt == tracked_cnt == 4
            assert store._has_untracked_fts_rows(conn, "raw_fts") is True
            untracked_fids = store._list_untracked_fts_rowids(conn, "raw_fts")
            assert untracked_fids is not None and len(untracked_fids) == 2

        # 1. dry_run=True detects both untracked rows with zero mutations
        dry = store.prune_mechanical_tool_derived_bloat(dry_run=True, prune_fts=True)
        assert dry["tagged_events"] == 0
        assert dry["deleted_fts_rows"] == 2
        assert dry["has_more"] is True
        assert dry["done"] is False

        # 2. Bounded execute (`batch_size=1, max_batches=1`): drains 1 row per call cleanly
        pass1 = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=1,
            prune_fts=True,
            max_batches=1,
            time_budget_s=10.0,
        )
        assert pass1["deleted_fts_rows"] == 1
        assert pass1["batches_written"] == 1
        assert pass1["has_more"] is True
        assert pass1["done"] is False

        pass2 = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=1,
            prune_fts=True,
            max_batches=1,
            time_budget_s=10.0,
            start_after_rowid=pass1["next_after_rowid"],
        )
        assert pass2["deleted_fts_rows"] == 1
        assert pass2["batches_written"] == 1
        assert pass2["has_more"] is False
        assert pass2["done"] is True

        # 3. Post-clean invariants: both mechanical FTS rows deleted, surviving prose intact,
        #    and remaining orphan rows do NOT cause false-positive work on subsequent runs!
        with store._tx(False) as conn:
            remaining_fts_ids = {r[0] for r in conn.execute("SELECT raw_id FROM raw_fts").fetchall()}
            assert remaining_fts_ids == {"keep_prose_0", "keep_prose_1"}
            assert store._has_untracked_fts_rows(conn, "raw_fts") is False
        with store._tx(True) as conn:
            conn.execute("INSERT INTO raw_fts(raw_fts) VALUES('integrity-check')")

        write_tx_calls = 0
        orig_tx = store._tx

        def _spy_tx(write: bool = False, *, batch: bool = False):
            nonlocal write_tx_calls
            if write:
                write_tx_calls += 1
            return orig_tx(write, batch=batch)

        with patch.object(store, "_tx", side_effect=_spy_tx):
            pass3 = store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=10,
                prune_fts=True,
                time_budget_s=5.0,
            )
        assert write_tx_calls == 0
        assert pass3["deleted_fts_rows"] == 0
        assert pass3["batches_written"] == 0
        assert pass3["has_more"] is False
        assert pass3["done"] is True


def test_w3k_phase2_legacy_untracked_nonprefix_chunks_and_docsize_fallback(tmp_path: Path) -> None:
    """Legacy untracked non-prefix tool rows (incl. JSON, empty-token, raw_chunks_fts, & fallback) clean cleanly."""
    base_ts = 1_772_900_000_000
    hub_dir = tmp_path / "hub_w3k_nonprefix_chunks"

    with closing(HubStore(hub_dir)) as store:
        # 1. Untracked prose turn (MUST survive!)
        store.ingest_event(
            _ai_turn(
                "untracked_keep_prose",
                "Human roadmap note about topaz indexing and latency budgets.",
                role="user",
                t_start=base_ts,
                project="proj-topaz",
                session_id="sess-topaz",
            ),
            write_l0=False,
            sync_md=False,
        )
        # 2. Untracked non-prefix JSON tool_use turn (with long payload -> also creates raw_chunks_fts!)
        long_json = json.dumps(
            {
                "type": "tool_use",
                "name": "read_file",
                "input": {"path": "topaz.py", "padding": "topaz_payload " * 250},
            }
        )
        store.ingest_event(
            _ai_turn(
                "legacy_nonprefix_json",
                long_json,
                role="tool",
                kind="mcp_tool_use",
                t_start=base_ts + 1_000,
                project="proj-topaz",
                session_id="sess-topaz",
            ),
            write_l0=False,
            sync_md=False,
        )
        # 3. Untracked non-prefix `kind="tool_call"` with custom body (zero `tool_call` token in text!)
        store.ingest_event(
            _ai_turn(
                "legacy_nonprefix_custom",
                "opaque binary digest 9f86d081884c7d659a2feaa0c55ad015",
                role="tool",
                kind="tool_call",
                t_start=base_ts + 2_000,
                project="proj-topaz",
                session_id="sess-topaz",
            ),
            write_l0=False,
            sync_md=False,
        )
        # 4. Untracked `tool_trace` row with empty FTS tokens (MATCH probes can never hit it!)
        store.ingest_event(
            _ai_turn(
                "legacy_empty_token_trace",
                "---",
                role="tool",
                t_start=base_ts + 3_000,
                project="proj-topaz",
                session_id="sess-topaz",
                extra_ctx={"curation_tier": "tool_trace"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Ensure raw_chunks_fts has at least 1 row for legacy_nonprefix_json, then strip ALL
        # `raw_fts_rowids` rows so every FTS row is untracked legacy state.
        with store._tx(True) as conn:
            chunk_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id = 'legacy_nonprefix_json'"
                ).fetchone()[0]
            )
            if chunk_cnt == 0:
                conn.execute(
                    "INSERT INTO raw_chunks_fts(raw_id, chunk_offset, chunk_len, tokens) "
                    "VALUES ('legacy_nonprefix_json', 0, 256, 'topaz_payload read_file')"
                )
                chunk_cnt = 1
            conn.execute("DELETE FROM raw_fts_rowids")
            expected_deleted = 3 + chunk_cnt

        dry = store.prune_mechanical_tool_derived_bloat(dry_run=True, prune_fts=True)
        assert dry["deleted_fts_rows"] == expected_deleted
        assert dry["has_more"] is True
        assert dry["done"] is False

        exec_res = store.prune_mechanical_tool_derived_bloat(
            dry_run=False,
            batch_size=10,
            prune_fts=True,
            time_budget_s=10.0,
        )
        assert exec_res["deleted_fts_rows"] == expected_deleted
        assert exec_res["has_more"] is False
        assert exec_res["done"] is True

        with store._tx(False) as conn:
            assert {r[0] for r in conn.execute("SELECT raw_id FROM raw_fts").fetchall()} == {
                "untracked_keep_prose"
            }
            assert {r[0] for r in conn.execute("SELECT raw_id FROM raw_chunks_fts").fetchall()} == set()
            assert int(conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]) == 4  # 0 L0 deletes!

        # 5. Defensive fallback path when `{tbl}_docsize` is unavailable (`_list_untracked_fts_rowids` -> None):
        #    re-insert 2 untracked non-prefix mechanical rows and verify dry_run + bounded execute clean both!
        with store._tx(True) as conn:
            conn.execute(
                "INSERT INTO raw_fts(raw_id, tokens) VALUES ('legacy_nonprefix_custom', 'opaque fallback 1')"
            )
            conn.execute(
                "INSERT INTO raw_fts(raw_id, tokens) VALUES ('legacy_empty_token_trace', '')"
            )

        with patch.object(HubStore, "_list_untracked_fts_rowids", return_value=None):
            fb_dry = store.prune_mechanical_tool_derived_bloat(dry_run=True, prune_fts=True)
            assert fb_dry["deleted_fts_rows"] == 2
            assert fb_dry["has_more"] is True
            assert fb_dry["done"] is False

            fb_p1 = store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=1,
                prune_fts=True,
                max_batches=1,
                time_budget_s=10.0,
            )
            assert fb_p1["deleted_fts_rows"] == 1
            assert fb_p1["batches_written"] == 1
            assert fb_p1["has_more"] is True
            assert fb_p1["done"] is False

            fb_p2 = store.prune_mechanical_tool_derived_bloat(
                dry_run=False,
                batch_size=1,
                prune_fts=True,
                max_batches=2,
                time_budget_s=10.0,
                start_after_rowid=fb_p1["next_after_rowid"],
            )
            assert fb_p2["deleted_fts_rows"] == 1
            assert fb_p2["batches_written"] == 1
            assert fb_p2["has_more"] is False
            assert fb_p2["done"] is True

        with store._tx(False) as conn:
            assert {r[0] for r in conn.execute("SELECT raw_id FROM raw_fts").fetchall()} == {
                "untracked_keep_prose"
            }
        with store._tx(True) as conn:
            conn.execute("INSERT INTO raw_fts(raw_fts) VALUES('integrity-check')")
            conn.execute("INSERT INTO raw_chunks_fts(raw_chunks_fts) VALUES('integrity-check')")
