"""Unit & integration tests for REC-112: Long-document `raw_chunks_fts` & Query-Centered Snippets."""

from __future__ import annotations

from pathlib import Path

from context_hub.blob_store import (
    INLINE_BODY_LIMIT,
    MAX_FTS_CHUNKS_PER_EVENT,
    chunk_text_with_offsets,
    extract_query_centered_snippet,
)
from context_hub.mcp_server import build_mcp_server
from context_hub.models import RawEventIn
from context_hub.store import HubStore


def _long_doc_event(
    ev_id: str,
    *,
    title: str,
    text: str,
    source: str = "notes.obsidian",
    kind: str = "note",
    privacy: str = "shareable",
    project: str | None = "research-notes",
) -> RawEventIn:
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=1_764_000_000_000,
        t_end=1_764_000_000_000,
        actor="self",
        project=project,
        content={"title": title, "text": text},
        provenance={
            "connector": f"test-{source}",
            "source_id": f"src-{ev_id}",
            "locator": f"obsidian://{ev_id}.md",
        },
        privacy={"tier": privacy},
    )


def test_chunk_text_with_offsets_aligns_verbatim_and_covers_beyond_48_chunks() -> None:
    para = "背景段落：普通系统说明与常规架构描述，不含任何特殊检索标记词。\n\n"
    # Build > 70,000 chars so we exceed MAX_FTS_CHUNKS_PER_EVENT * 1200 (~57k chars)
    prefix = "  \n" + (para * 2100)
    deep_needle = "深埋尾部关键结论：iPhone 端候选工具包括 StupidMirror 与 Persome Companion 与 Omi。"
    huge_doc = prefix + deep_needle + "\n\n结尾常规总结。"
    assert len(huge_doc) > 65_000

    chunks = chunk_text_with_offsets(huge_doc)
    assert len(chunks) > MAX_FTS_CHUNKS_PER_EVENT
    for offset, piece in chunks:
        assert huge_doc.startswith(piece, offset), f"Misaligned chunk offset {offset}"

    last_offset, last_piece = chunks[-1]
    assert last_offset > 60_000
    assert "StupidMirror" in last_piece


def test_query_centered_snippet_skips_preamble_and_preserves_short_acronyms() -> None:
    doc = (
        "---\ntitle: Mac and iPhone Context Capture\ntags: [research, mac, iphone]\n---\n\n"
        "# Mac + iPhone 个人上下文采集选型\n"
        "> 生成日期：2026-11-04\n"
        "> 原始问题：从 Mac 和 iPhone 获取个人 Context 的工具选型。\n"
        "> 研究口径：仅静态文档阅读，不含实机耗电测试。\n\n"
        + ("常规平台能力对比与权限清单背景说明。\n\n" * 180)
        + "## iPhone 手机端重点候选工具\n"
        "在 iPhone 补充采集中，无需 API Key 的轻量入口配合 Omi 麦克风转写、"
        "Persome Companion 分享同步与 StupidMirror 投屏 OCR 构成完整方案。\n\n"
        + ("后续验证矩阵与附录参考链接列表。\n\n" * 40)
    )
    query = "我 11 月初调研从 Mac 和 iPhone 获取个人 Context 时，无需 API Key 与 iPhone 端筛出了哪些工具如 Omi 和 StupidMirror？"
    snippet, offset = extract_query_centered_snippet(doc, query, max_chars=320)

    assert len(snippet) <= 320
    assert offset > 500
    assert doc.startswith(snippet, offset)
    assert "StupidMirror" in snippet
    assert "Omi" in snippet
    assert "API Key" in snippet
    assert "研究口径" not in snippet


def test_raw_chunks_fts_deep_recall_snippet_offset_and_expand_drilldown(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        preamble = (
            "# 长篇调研报告：跨端上下文采集\n"
            "> 生成日期：2026-11-04\n"
            "> 原始问题：调研跨端上下文采集方法。\n"
            "> 证据范围：官方文档与开源实现分析。\n\n"
        )
        filler = "第一章至第五章背景说明：桌面无障碍 API、浏览器历史与常规文件系统观察。\n\n" * 1800
        deep_section = (
            "## 第八章 手机端核心工具结论\n"
            "最终筛出的 iPhone 端工具包含 StupidMirror、Omi 与 Persome Companion，"
            "用于补充桌面端 Screenpipe 与 Retrace 的覆盖盲区。\n"
        )
        tail = "\n\n## 第九章 后续测试清单\n待验证权限与耗电。\n" * 20
        full_body = preamble + filler + deep_section + tail
        assert len(full_body) > 65_000

        store.ingest_event(
            _long_doc_event(
                "ev_obs_long_01",
                title="长篇调研报告：跨端上下文采集",
                text=full_body,
            )
        )

        # Verify raw_chunks_fts has >48 chunks and exact offsets
        with store._tx(False) as conn:
            chunk_rows = conn.execute(
                "SELECT chunk_offset, chunk_len FROM raw_chunks_fts WHERE raw_id=?",
                ("ev_obs_long_01",),
            ).fetchall()
        assert len(chunk_rows) > MAX_FTS_CHUNKS_PER_EVENT
        assert any(int(r["chunk_offset"]) > 55_000 for r in chunk_rows)

        # Query a needle buried past char 60,000 (beyond raw_fts 48-chunk limit!)
        q = "StupidMirror Omi Persome Companion"
        list_hits = store.list_raw(q=q, agent=True)
        assert [h["id"] for h in list_hits] == ["ev_obs_long_01"]

        searched = store.search_context(q, limit=5, agent=True)
        assert len(searched["raw_matches"]) == 1
        hit = searched["raw_matches"][0]
        assert hit["id"] == "ev_obs_long_01"
        assert len(hit["snippet"]) <= 320
        assert hit["offset"] > 50_000
        assert full_body.startswith(hit["snippet"], hit["offset"])
        assert "StupidMirror" in hit["snippet"]

        # Context Pack preserves query-centered snippet + offset under compact 1200-token budget
        pack = store.get_context_pack(query=q, max_tokens=1200, agent=True)
        assert pack["approx_tokens"] <= 1200
        assert len(pack["raw_evidence"]) == 1
        ev_pack = pack["raw_evidence"][0]
        assert ev_pack["offset"] == hit["offset"]
        assert "StupidMirror" in ev_pack["snippet"]
        assert f"offset={ev_pack['offset']}" in pack["rendered_markdown"]

        # Agent drills straight into the exact blob offset via expand / expand_evidence
        expanded = store.expand("ev_obs_long_01", level="raw", offset=ev_pack["offset"], limit=600, agent=True)
        fc = expanded["record"]["full_content"]
        assert fc["storage"] == "blob"
        assert fc["offset"] == ev_pack["offset"]
        assert "Persome Companion" in fc["text"]

        # Also verify MCP expand_evidence accepts the returned offset cleanly
        import asyncio

        mcp = build_mcp_server(store, profile="compact")

        async def _call_mcp():
            _, res = await mcp.call_tool(
                "expand_evidence",
                {"id": "ev_obs_long_01", "offset": ev_pack["offset"], "limit": 500},
            )
            return res

        mcp_res = asyncio.run(_call_mcp())
        assert "StupidMirror" in mcp_res["record"]["full_content"]["text"]
    finally:
        store.close()


def test_raw_chunks_fts_privacy_cascade_delete_backfill_and_rebuild(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        filler = "常规产品架构综述与组件列表，无敏感或测试标签。\n\n" * 180
        pub_body = filler + "\n核心发现：采用银杏叶七号方案处理本地音频分片。\n"
        priv_body = filler + "\n私有记录：绝密翡翠九号仅限本机存储。\n"
        assert len(pub_body) > INLINE_BODY_LIMIT
        assert len(priv_body) > INLINE_BODY_LIMIT

        store.ingest_event(
            _long_doc_event("ev_pub_blob", title="公开架构长文", text=pub_body, privacy="shareable")
        )
        store.ingest_event(
            _long_doc_event("ev_priv_blob", title="私密长文", text=priv_body, privacy="local_only")
        )

        # local_only record must have 0 rows in raw_chunks_fts from the start
        with store._tx(False) as conn:
            pub_cnt = conn.execute(
                "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id='ev_pub_blob'"
            ).fetchone()[0]
            priv_cnt = conn.execute(
                "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id='ev_priv_blob'"
            ).fetchone()[0]
        assert pub_cnt > 1
        assert priv_cnt == 0
        assert store.search_context("翡翠九号", agent=True)["raw_matches"] == []

        # Demote ev_pub_blob -> local_only: raw_chunks_fts must be scrubbed immediately
        store.update_raw_privacy("ev_pub_blob", "local_only")
        with store._tx(False) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id='ev_pub_blob'"
                ).fetchone()[0]
                == 0
            )
        assert store.search_context("银杏叶七号", agent=True)["raw_matches"] == []

        # Promote ev_pub_blob back -> shareable: raw_chunks_fts is restored from blob
        store.update_raw_privacy("ev_pub_blob", "shareable")
        with store._tx(False) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id='ev_pub_blob'"
                ).fetchone()[0]
                > 1
            )
        assert [r["id"] for r in store.search_context("银杏叶七号", agent=True)["raw_matches"]] == [
            "ev_pub_blob"
        ]

        # Simulate legacy un-backfilled DB state -> backfill_raw_chunks_fts restores cleanly
        with store._tx(True) as conn:
            conn.execute("DELETE FROM raw_chunks_fts")
        bf1 = store.backfill_raw_chunks_fts()
        assert bf1["indexed_events"] == 1
        assert bf1["chunks_written"] > 1
        # Second backfill is idempotent
        bf2 = store.backfill_raw_chunks_fts()
        assert bf2["indexed_events"] == 0
        assert bf2["chunks_written"] == 0

        # L0 rebuild preserves raw_chunks_fts for shareable and skips local_only
        rebuilt = store.rebuild_from_l0()
        assert rebuilt["replayed_raw_events"] == 2
        assert [r["id"] for r in store.search_context("银杏叶七号", agent=True)["raw_matches"]] == [
            "ev_pub_blob"
        ]
        with store._tx(False) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id='ev_priv_blob'"
                ).fetchone()[0]
                == 0
            )

        # Delete raw event -> purges both raw_fts and raw_chunks_fts
        store.delete_raw("ev_pub_blob")
        with store._tx(False) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id='ev_pub_blob'"
                ).fetchone()[0]
                == 0
            )
        assert store.search_context("银杏叶七号", agent=True)["raw_matches"] == []
    finally:
        store.close()


def test_wide_chunks_keep_the_full_document_within_the_row_budget():
    from context_hub.blob_store import MAX_ADAPTIVE_FTS_CHARS, MAX_BLOB_FTS_CHUNKS

    for text in ("X" * MAX_ADAPTIVE_FTS_CHARS, ("abc " * 151 + "\n\n") * 1800):
        pairs = chunk_text_with_offsets(text)
        assert 1 < len(pairs) <= MAX_BLOB_FTS_CHUNKS
        through = 0
        for offset, piece in pairs:
            assert not text[through:offset].strip()
            assert text.startswith(piece, offset)
            through = offset + len(piece)
        assert through == len(text.rstrip())
    assert len(chunk_text_with_offsets("x" * 5000, max_chunks=2)) == 2


def test_full_note_at_same_mtime_survives_late_retry_and_tail_is_searchable(tmp_path):
    import asyncio
    from contextlib import closing

    from context_hub.blob_store import MAX_BLOB_FTS_CHUNKS

    marker = "CanyonSaffron"
    body = ("filler letter " * 51000) + "The final invoice belongs to " + marker
    suffix = "\n...[truncated]"
    short = body[:120000-len(suffix)] + suffix

    def note(text, tier="shareable"):
        payload = _long_doc_event("ev_retry", title="Ledger", text=text, privacy=tier).model_dump()
        payload["context"] = {"char_len": len(body)}
        return payload

    with closing(HubStore(tmp_path)) as hub:
        assert hub.ingest_event(note(short))["status"] == "created"
        assert not hub.search_context(marker, agent=True)["raw_matches"]
        assert hub.ingest_event(note(body))["status"] == "updated"
        assert hub.ingest_event(note(short))["status"] == "existing"
        with hub._tx(False) as db:
            rows = db.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id='ev_retry'").fetchone()[0]
            assert 1 < rows <= MAX_BLOB_FTS_CHUNKS
        assert hub.list_raw(q=marker)[0]["id"] == "ev_retry"
        pack = hub.get_context_pack(query=marker, max_tokens=1200, agent=True)
        hit, = pack["raw_evidence"]
        assert hit["offset"] > 700000 and marker in hit["snippet"]
        assert body.startswith(hit["snippet"], hit["offset"])

        async def expand_tail():
            server = build_mcp_server(hub, profile="compact")
            _, result = await server.call_tool("expand_evidence", {
                "id": "ev_retry", "offset": hit["offset"], "limit": 600,
            })
            return result

        assert marker in str(asyncio.run(expand_tail()))
        assert hub.ingest_event(note(short, "local_only"))["status"] == "updated"
        assert hub.get_raw("ev_retry")["body_char_len"] == len(body)
        assert not hub.list_raw(q=marker, agent=True)


def test_late_note_retry_preserves_tail_when_parser_counted_trailing_whitespace(tmp_path):
    from contextlib import closing

    body = "plain text " * 12000 + "CedarMeadow"
    suffix = "\n...[truncated]"
    short = body[:120000-len(suffix)] + suffix

    def note(text):
        item = _long_doc_event("ev_whitespace", title="Draft", text=text, privacy="shareable").model_dump()
        item["context"] = {"char_len": len(body + "\n\n")}
        return item

    with closing(HubStore(tmp_path)) as hub:
        assert hub.ingest_event(note(body))["status"] == "created"
        assert hub.ingest_event(note(short))["status"] == "existing"
        assert hub.list_raw(q="CedarMeadow")[0]["id"] == "ev_whitespace"
