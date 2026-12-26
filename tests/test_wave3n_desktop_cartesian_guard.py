"""Wave 3N-5 regression & Shift-Left guards for desktop_context Cartesian join prevention.

Prevents regressions of the live P0 >120s (9.2B-row Cartesian join) hang in
`desktop_context.project_windows` by enforcing:
1. Pre-ANALYZE and post-ANALYZE skewed-table `EXPLAIN QUERY PLAN` invariants on the
   exact SQL executed by `project_windows()` (strictly driving via `idx_links_src`,
   ZERO `SCAN raw_events`, ZERO `idx_raw_privacy_time`, ZERO `idx_raw_active_source_health`).
2. End-to-end functional correctness for `get_raw()`, `list_raw()`, and
   `execute_expand()` on clipboard events with linked window context, including
   dynamic `local_only` / deleted / expired window filtering and `> 500`-ID chunk boundaries.
3. Repo-wide static Shift-Left guard across `packages/` blocking any `FROM json_each(...)`
   followed by a bare `JOIN` / `INNER JOIN` / comma-join instead of `CROSS JOIN`.
"""

from __future__ import annotations

import ast
import json
import math
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from context_hub import desktop_context, mobile_grounding
from context_hub.mcp_server import execute_expand
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent


class _CapturingConn:
    """Thin delegating proxy that captures exact parameterized SQL executed by a helper."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> sqlite3.Cursor:
        self.calls.append((sql, tuple(params)))
        return self._conn.execute(sql, params)


def _explain_details(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[str]:
    return [str(row[3]) for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _assert_project_windows_plan_is_indexed(details: list[str], *, label: str) -> None:
    joined = "\n".join(details)
    assert len(details) == 3, f"[{label}] Expected 3-step indexed seek plan, got:\n{joined}"
    assert "SEARCH l USING INDEX idx_links_src" in details[0], (
        f"[{label}] Outer loop MUST drive via idx_links_src, got:\n{joined}"
    )
    assert "SEARCH c USING INDEX" in details[1] and "id=?" in details[1], (
        f"[{label}] Second loop MUST probe clipboard raw_events by id, got:\n{joined}"
    )
    assert "SEARCH w USING INDEX" in details[2] and "id=?" in details[2], (
        f"[{label}] Third loop MUST probe window raw_events by id, got:\n{joined}"
    )
    for forbidden in (
        "SCAN raw_events",
        "SCAN w",
        "SCAN c",
        "SCAN l",
        "idx_raw_privacy_time",
        "idx_raw_active_source_health",
    ):
        assert forbidden not in joined, f"[{label}] Forbidden plan token {forbidden!r} in:\n{joined}"


def _seed_skewed_rows(
    conn: sqlite3.Connection,
    *,
    base_ms: int,
    n_windows: int = 500,
    n_ai_chat: int = 2_000,
    n_clips: int = 5,
    n_bg_links: int = 500,
) -> None:
    rows: list[tuple[Any, ...]] = []
    for i in range(n_windows):
        ev_id = f"ev_win_{i:04d}"
        ev_json = json.dumps(
            {
                "id": ev_id,
                "source": "window",
                "kind": "window_focus",
                "context": {
                    "app_name": "Cursor" if i == 0 else "Notes",
                    "app_bundle": "com.todesktop.cursor" if i == 0 else "com.apple.Notes",
                    "window_title": f"doc_{i}.md",
                    "document_name": f"doc_{i}.md",
                    "document_path": f"~/workspaces/proj/doc_{i}.md",
                },
            }
        )
        rows.append(
            (
                ev_id,
                "window",
                "window_focus",
                base_ms + i * 1_000,
                base_ms + i * 1_000 + 600,
                base_ms + i * 1_000,
                "self",
                "mac-eqp",
                "proj-eqp",
                "shareable",
                0,
                None,
                "focus-for-agent/macos-app",
                f"src_win_{i}",
                f"hash_win_{i}",
                f"Window {i}",
                f"[Cursor] doc_{i}.md",
                ev_json,
                base_ms,
                base_ms,
                1,
                18,
            )
        )
    for i in range(n_ai_chat):
        ev_id = f"ev_chat_{i:04d}"
        ev_json = json.dumps({"id": ev_id, "source": "ai_chat", "kind": "message", "context": {}})
        rows.append(
            (
                ev_id,
                "ai_chat",
                "message",
                base_ms + i * 100,
                base_ms + i * 100 + 50,
                base_ms + i * 100,
                "self",
                "mac-eqp",
                "proj-eqp",
                "shareable",
                0,
                None,
                "ai_chat",
                f"src_chat_{i}",
                f"hash_chat_{i}",
                f"Chat {i}",
                f"Message body {i}",
                ev_json,
                base_ms,
                base_ms,
                1,
                16,
            )
        )
    for i in range(n_clips):
        ev_id = f"ev_clip_{i:04d}"
        ev_json = json.dumps(
            {
                "id": ev_id,
                "source": "clipboard",
                "kind": "copy",
                "context": {"app_bundle": "com.todesktop.cursor"},
            }
        )
        rows.append(
            (
                ev_id,
                "clipboard",
                "copy",
                base_ms + i * 1_000 + 500,
                base_ms + i * 1_000 + 500,
                base_ms + i * 1_000 + 500,
                "self",
                "mac-eqp",
                None,
                "shareable",
                0,
                None,
                "clipcontext",
                f"src_clip_{i}",
                f"hash_clip_{i}",
                f"Copy {i}",
                f"Copied text {i}",
                ev_json,
                base_ms,
                base_ms,
                1,
                13,
            )
        )
    conn.executemany(
        """INSERT INTO raw_events(
            id, source, kind, t_start, t_end, t_observed, actor, device_id, project,
            privacy_tier, deleted, valid_until, connector, source_id, content_hash,
            title, body_text, event_json, created_at, updated_at, revision, body_char_len
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    conn.executemany(
        """INSERT INTO links(id, src_id, dst_id, relation, confidence, evidence, method, created_at)
           VALUES (?, ?, ?, 'during', 0.9, 'interval_overlap:window', 'deterministic_interval@v1', ?)""",
        [
            (f"lnk_bg_{i}", f"ev_chat_{i:04d}", f"ev_win_{i % n_windows:04d}", base_ms)
            for i in range(n_bg_links)
        ],
    )
    conn.execute(
        """INSERT INTO links(id, src_id, dst_id, relation, confidence, evidence, method, created_at)
           VALUES ('lnk_clip_src', 'ev_clip_0000', 'ev_win_0000', 'copied_from_window',
                   0.92, 'copy_source_window', 'deterministic_workflow@v2', ?)""",
        (base_ms,),
    )
    conn.execute(
        """INSERT INTO links(id, src_id, dst_id, relation, confidence, evidence, method, created_at)
           VALUES ('lnk_clip_dst', 'ev_clip_0000', 'ev_win_0001', 'switched_to_window',
                   0.84, 'copy_then_switch:500ms', 'deterministic_workflow@v2', ?)""",
        (base_ms,),
    )


def test_project_windows_query_plan_never_cartesian_pre_and_post_analyze(tmp_path: Path) -> None:
    """Both before ANALYZE (live DB state) and after ANALYZE on skewed tables, project_windows drives via idx_links_src."""
    store = HubStore(tmp_path / "hub_eqp")
    base_ms = now_ms() - 600_000

    with store._tx(True) as conn:
        _seed_skewed_rows(conn, base_ms=base_ms, n_windows=500, n_ai_chat=2_000, n_clips=5, n_bg_links=500)

        for phase in ("pre_analyze", "post_analyze"):
            if phase == "post_analyze":
                conn.execute("ANALYZE")

            # Single-event path (get_raw / expand_evidence)
            single_ev = [{"id": "ev_clip_0000", "source": "clipboard", "context": {}, "anchors": []}]
            cap_single = _CapturingConn(conn)
            desktop_context.project_windows(cap_single, single_ev)  # type: ignore[arg-type]
            assert len(cap_single.calls) == 1
            _assert_project_windows_plan_is_indexed(
                _explain_details(conn, *cap_single.calls[0]),
                label=f"{phase}/single_clip",
            )
            assert single_ev[0]["context"]["source_app"] == "Cursor"
            assert single_ev[0]["context"]["target_app"] == "Notes"
            assert single_ev[0]["context"]["workflow_trail"] == "Cursor (doc_0.md) -> Notes (doc_1.md) (+0.5s)"

            # Multi-event page path (list_raw)
            batch_evs = [
                {"id": f"ev_clip_{i:04d}", "source": "clipboard", "context": {}, "anchors": []}
                for i in range(5)
            ]
            cap_batch = _CapturingConn(conn)
            desktop_context.project_windows(cap_batch, batch_evs)  # type: ignore[arg-type]
            assert len(cap_batch.calls) == 1
            _assert_project_windows_plan_is_indexed(
                _explain_details(conn, *cap_batch.calls[0]),
                label=f"{phase}/batch_5_clips",
            )


def test_clipboard_window_projection_get_raw_list_raw_expand_and_chunk_boundary(tmp_path: Path) -> None:
    """Verify get_raw, list_raw, execute_expand, local_only window filtering, and >500-ID chunking."""
    store = HubStore(tmp_path / "hub_func")
    device_id = "mac-func-3n"
    base_ms = now_ms() - 120_000

    src_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms,
            t_end=base_ms + 30_000,
            actor="self",
            device_id=device_id,
            project="wave3n-proj",
            content={"title": "Cursor: design.md", "text": "[Cursor] design.md"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "design.md — wave3n-proj",
                "document_name": "design.md",
                "document_path": "~/workspaces/wave3n-proj/design.md",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-src-3n"),
            privacy=Privacy(tier="shareable"),
        )
    )
    src_win_id = src_win["event"]["id"]

    dst_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms + 35_000,
            t_end=base_ms + 70_000,
            actor="self",
            device_id=device_id,
            content={"title": "Notes: Review", "text": "[Notes] Review"},
            context={
                "app_name": "Notes",
                "app_bundle": "com.apple.Notes",
                "window_title": "Review Notes",
                "document_name": "Review.md",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-dst-3n"),
            privacy=Privacy(tier="shareable"),
        )
    )
    dst_win_id = dst_win["event"]["id"]

    clip = store.ingest_event(
        RawEventIn(
            source="clipboard",
            kind="copy",
            t_start=base_ms + 30_000,
            t_end=base_ms + 30_000,
            actor="self",
            device_id=device_id,
            content={"title": "Copied note", "text": "Index-driven clipboard context projection"},
            context={"app_bundle": "com.todesktop.cursor"},
            provenance=Provenance(connector="clipcontext", source_id="clip-3n-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    clip_id = clip["event"]["id"]

    def _assert_full_projection(ev: dict[str, Any]) -> None:
        ctx = ev["context"]
        assert ev["project"] == "wave3n-proj"
        assert ctx["project_inferred"] is True
        assert ctx["source_window_event_id"] == src_win_id
        assert ctx["source_app"] == "Cursor"
        assert ctx["source_window_title"] == "design.md — wave3n-proj"
        assert ctx["source_document"] == "design.md"
        assert ctx["source_document_path"] == "~/workspaces/wave3n-proj/design.md"
        assert ctx["target_window_event_id"] == dst_win_id
        assert ctx["target_app"] == "Notes"
        assert ctx["target_window_title"] == "Review Notes"
        assert ctx["target_document"] == "Review.md"
        assert ctx["target_app_bundle"] == "com.apple.Notes"
        assert ctx["target_switch_delay_ms"] == 5_000
        assert ctx["workflow_trail"] == "Cursor (design.md) -> Notes (Review.md) (+5.0s)"
        assert "doc:design.md" in ev["anchors"]
        assert "path:~/workspaces/wave3n-proj/design.md" in ev["anchors"]

    # 1. get_raw(), list_raw(), and execute_expand() all return identical window projection
    _assert_full_projection(store.get_raw(clip_id, agent=True))
    listed = store.list_raw(sources=["clipboard"], agent=True)
    assert len(listed) == 1
    _assert_full_projection(listed[0])
    expanded = execute_expand(store, item_id=clip_id, kind="raw", level="raw")
    assert expanded["kind"] == "raw"
    _assert_full_projection(expanded["record"])

    # 2. Reversible privacy filtering: flipping target window to local_only immediately hides target context
    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id=?", (dst_win_id,))

    for ev in (
        store.get_raw(clip_id, agent=True),
        store.list_raw(sources=["clipboard"], agent=True)[0],
        execute_expand(store, item_id=clip_id, kind="raw", level="raw")["record"],
    ):
        ctx = ev["context"]
        assert ctx["source_app"] == "Cursor"
        assert ctx["source_window_event_id"] == src_win_id
        assert "target_app" not in ctx
        assert "target_window_event_id" not in ctx
        assert "workflow_trail" not in ctx
        assert "Notes" not in json.dumps(ctx)
        assert "Review" not in json.dumps(ctx)

    # Expiring source window also strips source metadata dynamically
    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (now_ms() - 1_000, src_win_id))
    ev_expired = store.get_raw(clip_id, agent=True)
    assert "source_app" not in ev_expired["context"]
    assert "source_window_event_id" not in ev_expired["context"]

    # 3. > 500-ID chunk boundary (1,050 clipboard IDs across 3 chunks of <= 400)
    total_clips = 1_050
    sample_indices = (0, 399, 400, 550, 600, 799, 800, 1_049)
    with store._tx(True) as conn:
        raw_rows: list[tuple[Any, ...]] = []
        link_rows: list[tuple[Any, ...]] = []
        for idx in range(total_clips):
            cid = f"ev_chunk_clip_{idx:04d}"
            raw_rows.append(
                (
                    cid,
                    "clipboard",
                    "copy",
                    base_ms + idx,
                    base_ms + idx,
                    base_ms + idx,
                    "self",
                    device_id,
                    None,
                    "shareable",
                    0,
                    None,
                    "clipcontext",
                    f"chunk_clip_{idx}",
                    f"h_chunk_clip_{idx}",
                    f"Clip {idx}",
                    f"Clip body {idx}",
                    json.dumps({"id": cid, "source": "clipboard", "kind": "copy", "context": {}}),
                    base_ms,
                    base_ms,
                    1,
                    14,
                )
            )
        for idx in sample_indices:
            wid = f"ev_chunk_win_{idx:04d}"
            raw_rows.append(
                (
                    wid,
                    "window",
                    "window_focus",
                    base_ms + idx,
                    base_ms + idx + 5_000,
                    base_ms + idx,
                    "self",
                    device_id,
                    f"proj-{idx}",
                    "shareable",
                    0,
                    None,
                    "focus-for-agent/macos-app",
                    f"chunk_win_{idx}",
                    f"h_chunk_win_{idx}",
                    f"Win {idx}",
                    f"[Cursor] file_{idx}.py",
                    json.dumps(
                        {
                            "id": wid,
                            "source": "window",
                            "kind": "window_focus",
                            "context": {
                                "app_name": "Cursor",
                                "app_bundle": "com.todesktop.cursor",
                                "window_title": f"file_{idx}.py",
                                "document_name": f"file_{idx}.py",
                            },
                        }
                    ),
                    base_ms,
                    base_ms,
                    1,
                    20,
                )
            )
            link_rows.append(
                (
                    f"lnk_chunk_src_{idx}",
                    f"ev_chunk_clip_{idx:04d}",
                    wid,
                    "copied_from_window",
                    0.92,
                    "copy_source_window",
                    "deterministic_workflow@v2",
                    base_ms,
                )
            )
        # Attach a local_only target window to idx=600 (middle chunk) to confirm privacy filtering across chunks
        priv_wid = "ev_chunk_priv_target_0600"
        raw_rows.append(
            (
                priv_wid,
                "window",
                "window_focus",
                base_ms + 600 + 2_000,
                base_ms + 600 + 10_000,
                base_ms + 600 + 2_000,
                "self",
                device_id,
                None,
                "local_only",
                0,
                None,
                "focus-for-agent/macos-app",
                "chunk_priv_600",
                "h_chunk_priv_600",
                "Mail: Secret",
                "[Mail] Secret",
                json.dumps(
                    {
                        "id": priv_wid,
                        "source": "window",
                        "kind": "window_focus",
                        "context": {
                            "app_name": "Mail",
                            "app_bundle": "com.apple.mail",
                            "window_title": "Secret",
                        },
                    }
                ),
                base_ms,
                base_ms,
                1,
                13,
            )
        )
        link_rows.append(
            (
                "lnk_chunk_priv_600",
                "ev_chunk_clip_0600",
                priv_wid,
                "switched_to_window",
                0.84,
                "copy_then_switch:2000ms",
                "deterministic_workflow@v2",
                base_ms,
            )
        )
        conn.executemany(
            """INSERT INTO raw_events(
                id, source, kind, t_start, t_end, t_observed, actor, device_id, project,
                privacy_tier, deleted, valid_until, connector, source_id, content_hash,
                title, body_text, event_json, created_at, updated_at, revision, body_char_len
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            raw_rows,
        )
        conn.executemany(
            """INSERT INTO links(id, src_id, dst_id, relation, confidence, evidence, method, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            link_rows,
        )
        conn.execute("ANALYZE")

        chunk_events = [
            {"id": f"ev_chunk_clip_{idx:04d}", "source": "clipboard", "context": {}, "anchors": []}
            for idx in range(total_clips)
        ]
        cap = _CapturingConn(conn)
        desktop_context.project_windows(cap, chunk_events)  # type: ignore[arg-type]

        expected_chunks = math.ceil(total_clips / desktop_context._PROJECT_CHUNK_SIZE)
        assert len(cap.calls) == expected_chunks == 3
        for chunk_idx, (sql, params) in enumerate(cap.calls):
            _assert_project_windows_plan_is_indexed(
                _explain_details(conn, sql, params),
                label=f"chunk_{chunk_idx}",
            )

        by_id = {ev["id"]: ev for ev in chunk_events}
        for idx in sample_indices:
            ev = by_id[f"ev_chunk_clip_{idx:04d}"]
            assert ev["context"]["source_app"] == "Cursor"
            assert ev["context"]["source_document"] == f"file_{idx}.py"
            assert ev["project"] == f"proj-{idx}"
        # local_only target window at idx=600 MUST NOT leak
        assert "target_app" not in by_id["ev_chunk_clip_0600"]["context"]
        assert "Mail" not in json.dumps(by_id["ev_chunk_clip_0600"]["context"])


@dataclass(frozen=True)
class _JsonEachJoinViolation:
    rel_path: str
    lineno: int
    kind: str  # "immediate_bare_join" | "comma_join" | "trailing_bare_join"
    clause: str


_SQL_KEYWORDS = (
    r"JOIN|CROSS|LEFT|RIGHT|FULL|INNER|OUTER|NATURAL|"
    r"WHERE|GROUP|HAVING|ORDER|LIMIT|UNION|INTERSECT|EXCEPT|ON"
)
_FROM_JSON_EACH_RE = re.compile(
    rf"\bFROM\s+json_each\s*\((?:[^()]|\([^()]*\))*\)"
    rf"(?:\s+(?:AS\s+)?(?!\b(?:{_SQL_KEYWORDS})\b)[A-Za-z_]\w*)?",
    re.IGNORECASE,
)
_CLAUSE_END_RE = re.compile(
    r"\b(?:WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|UNION|INTERSECT|EXCEPT)\b|;",
    re.IGNORECASE,
)
_JOIN_TOKEN_RE = re.compile(
    r"(?:\b(?:CROSS|LEFT|RIGHT|FULL|INNER|OUTER|NATURAL)\s+)*\bJOIN\b",
    re.IGNORECASE,
)


def _extract_from_clause_after_json_each(sql: str, start_idx: int) -> str:
    """Slice from immediately after `FROM json_each(...) [alias]` until the end of its FROM clause."""
    depth = 0
    in_single_quote = False
    end = len(sql)
    i = start_idx
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            in_single_quote = not in_single_quote
        elif not in_single_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    end = i
                    break
                depth -= 1
            elif depth == 0:
                m = _CLAUSE_END_RE.match(sql, i)
                if m:
                    end = i
                    break
        i += 1
    return sql[start_idx:end]


def _has_top_level_comma(clause: str) -> bool:
    depth = 0
    in_single_quote = False
    for ch in clause:
        if ch == "'":
            in_single_quote = not in_single_quote
        elif not in_single_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                return True
    return False


def _find_json_each_bare_joins(sql: str, *, rel_path: str, lineno: int) -> list[_JsonEachJoinViolation]:
    """Detect bare JOIN / INNER JOIN / comma-joins inside any `FROM json_each(...)` FROM-clause."""
    cleaned = re.sub(r"--[^\n]*", " ", sql)
    violations: list[_JsonEachJoinViolation] = []
    for match in _FROM_JSON_EACH_RE.finditer(cleaned):
        tail = _extract_from_clause_after_json_each(cleaned, match.end())
        snippet = " ".join((match.group(0) + tail).split())[:220]
        if _has_top_level_comma(tail):
            violations.append(_JsonEachJoinViolation(rel_path, lineno, "comma_join", snippet))
            continue
        joins = [j.upper().split() for j in _JOIN_TOKEN_RE.findall(tail)]
        if not joins:
            continue
        # First join immediately following FROM json_each(...) MUST be CROSS JOIN (or LEFT JOIN)
        first = joins[0]
        if "CROSS" not in first and "LEFT" not in first:
            violations.append(_JsonEachJoinViolation(rel_path, lineno, "immediate_bare_join", snippet))
            continue
        # Any subsequent join in the same FROM json_each(...) chain without CROSS/LEFT also lets
        # SQLite reorder that table ahead of json_each(...).
        for later in joins[1:]:
            if "CROSS" not in later and "LEFT" not in later:
                violations.append(_JsonEachJoinViolation(rel_path, lineno, "trailing_bare_join", snippet))
                break
    return violations


def _extract_string_expressions(tree: ast.AST) -> list[tuple[int, str]]:
    """Extract top-level string literals, f-strings, and `+`-concatenated string expressions."""
    found: list[tuple[int, str]] = []

    def _flatten(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(
                v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{EXPR}"
                for v in node.values
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = _flatten(node.left)
            right = _flatten(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    def _visit(node: ast.AST) -> None:
        flat = _flatten(node)
        if flat is not None:
            found.append((getattr(node, "lineno", 0), flat))
            return
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(tree)
    return found


def test_repo_wide_from_json_each_join_shift_left_guard() -> None:
    """Static Shift-Left guard: NO `FROM json_each(...)` in `packages/` may use bare JOIN / comma-join."""
    # Self-test guard parser on canonical bad & good patterns so the detector cannot silently degrade
    assert [
        v.kind
        for v in _find_json_each_bare_joins(
            "SELECT * FROM json_each(?) batch JOIN links l ON l.src_id=batch.value",
            rel_path="<synthetic>",
            lineno=1,
        )
    ] == ["immediate_bare_join"]
    assert [
        v.kind
        for v in _find_json_each_bare_joins(
            "SELECT * FROM json_each(?) JOIN links l ON l.src_id=value",
            rel_path="<synthetic>",
            lineno=1,
        )
    ] == ["immediate_bare_join"]
    assert [
        v.kind
        for v in _find_json_each_bare_joins(
            "SELECT * FROM json_each(?) batch INNER JOIN raw_events r ON r.id=batch.value",
            rel_path="<synthetic>",
            lineno=1,
        )
    ] == ["immediate_bare_join"]
    assert [
        v.kind
        for v in _find_json_each_bare_joins(
            "SELECT * FROM json_each(?) batch, raw_events r WHERE r.id=batch.value",
            rel_path="<synthetic>",
            lineno=1,
        )
    ] == ["comma_join"]
    assert [
        v.kind
        for v in _find_json_each_bare_joins(
            "SELECT * FROM json_each(?) x CROSS JOIN t1 ON t1.id=x.value, t2 WHERE t2.id=t1.id",
            rel_path="<synthetic>",
            lineno=1,
        )
    ] == ["comma_join"]
    assert [
        v.kind
        for v in _find_json_each_bare_joins(
            "SELECT * FROM json_each(?) x CROSS JOIN t1 ON t1.id=x.value JOIN t2 ON t2.id=t1.id",
            rel_path="<synthetic>",
            lineno=1,
        )
    ] == ["trailing_bare_join"]
    assert (
        _find_json_each_bare_joins(
            "SELECT * FROM json_each(coalesce(?, '[]')) x CROSS JOIN links l ON l.src_id=coalesce(x.value, '') "
            "CROSS JOIN raw_events c ON c.id=l.src_id LEFT JOIN raw_events w ON w.id=l.dst_id",
            rel_path="<synthetic>",
            lineno=1,
        )
        == []
    )
    assert (
        _find_json_each_bare_joins(
            "SELECT r.id FROM raw_events r JOIN links l ON l.src_id=r.id "
            "WHERE r.id IN (SELECT value FROM json_each(?))",
            rel_path="<synthetic>",
            lineno=1,
        )
        == []
    )

    immediate_or_comma: list[_JsonEachJoinViolation] = []
    trailing: list[_JsonEachJoinViolation] = []
    packages_dir = _REPO_ROOT / "packages"
    for path in sorted(packages_dir.rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        if "json_each" not in src:
            continue
        rel = str(path.relative_to(_REPO_ROOT))
        tree = ast.parse(src, filename=rel)
        for lineno, text in _extract_string_expressions(tree):
            if "json_each" not in text:
                continue
            for v in _find_json_each_bare_joins(text, rel_path=rel, lineno=lineno):
                if v.kind == "trailing_bare_join":
                    trailing.append(v)
                else:
                    immediate_or_comma.append(v)

    assert not immediate_or_comma, (
        "Found bare/comma JOIN immediately after `FROM json_each(...)` (SQLite Cartesian join risk!):\n"
        + "\n".join(f"  - {v.rel_path}:{v.lineno} [{v.kind}]: {v.clause}" for v in immediate_or_comma)
    )

    assert not trailing, (
        "Found trailing bare JOIN after `FROM json_each(...) CROSS JOIN ...` "
        "(use CROSS JOIN for every joined table in the chain!):\n"
        + "\n".join(f"  - {v.rel_path}:{v.lineno}: {v.clause}" for v in trailing)
    )


def test_mobile_grounding_commitment_versions_query_plan_pre_and_post_analyze(tmp_path: Path) -> None:
    """`mobile_grounding.commitment_versions()` drives strictly json_each -> heads -> receipts pre/post ANALYZE."""
    store = HubStore(tmp_path / "hub_mobile_eqp")
    base_ms = now_ms() - 600_000
    ev = store.ingest_event(
        RawEventIn(
            source="notes.obsidian",
            kind="note",
            t_start=base_ms,
            t_end=base_ms,
            actor="self",
            device_id="mac-eqp",
            project="proj-mobile",
            content={"title": "Task Evidence", "text": "Commitment evidence body"},
            provenance=Provenance(connector="test/notes", source_id="mob-eqp-ev"),
            privacy=Privacy(tier="shareable"),
        ),
        write_l0=False,
        sync_md=False,
    )
    ev_id = ev["event"]["id"]

    with store._tx(True) as conn:
        mems = [
            (
                f"mem_mob_{i:04d}",
                "commitment",
                f"Task {i}",
                f"Body {i}",
                "proj-mobile",
                "shareable",
                "[]",
                "curator",
                1,
                0,
                base_ms,
                base_ms,
            )
            for i in range(500)
        ]
        conn.executemany(
            """INSERT INTO memories (
                   id, kind, title, body, project, privacy_tier, tags_json,
                   origin, revision, deleted, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            mems,
        )
        conn.executemany(
            "INSERT INTO mobile_commitment_heads VALUES (?,?,?,?)",
            [(f"mem_mob_{i:04d}", 1, 1, f"ver_{i}") for i in range(500)],
        )
        receipts = [("ack", f"mem_mob_{i:04d}", base_ms + i, f"req_{i}") for i in range(500)]
        receipts.extend(("remember", f"rem_{i:04d}", base_ms + i, f"rreq_{i}") for i in range(5_000))
        conn.executemany("INSERT INTO mobile_receipts VALUES (?,?,?,?)", receipts)

        sample_items = [
            {
                "id": "mem_mob_0001",
                "kind": "commitment",
                "revision": 1,
                "title": "Task 1",
                "body": "Body 1",
                "project": "proj-mobile",
                "tags": [],
                "evidence_ids": [ev_id],
            },
            {
                "id": "mem_mob_0002",
                "kind": "commitment",
                "revision": 1,
                "title": "Task 2",
                "body": "Body 2",
                "project": "proj-mobile",
                "tags": [],
                "evidence_ids": [ev_id],
            },
        ]

        for phase in ("pre_analyze", "post_analyze"):
            if phase == "post_analyze":
                conn.execute("ANALYZE")
            cap = _CapturingConn(conn)
            versions = mobile_grounding.commitment_versions(cap, sample_items)  # type: ignore[arg-type]
            assert set(versions) == {"mem_mob_0001", "mem_mob_0002"}

            head_calls = [c for c in cap.calls if "mobile_commitment_heads" in c[0] and "FROM json_each" in c[0]]
            assert len(head_calls) == 1
            details = _explain_details(conn, *head_calls[0])
            joined = "\n".join(details)
            assert len(details) == 3, f"[{phase}] Expected 3-step plan, got:\n{joined}"
            assert "SCAN x VIRTUAL TABLE" in details[0], f"[{phase}] Outer loop MUST be json_each x:\n{joined}"
            assert "SEARCH h USING INDEX" in details[1] and "memory_id=?" in details[1], (
                f"[{phase}] Second loop MUST probe mobile_commitment_heads by memory_id:\n{joined}"
            )
            assert (
                "SEARCH r USING INDEX" in details[2]
                and "operation=?" in details[2]
                and "subject=?" in details[2]
            ), f"[{phase}] Third loop MUST probe mobile_receipts by (operation, subject):\n{joined}"

        # Extreme skew (1 ack receipt, 500 heads): CROSS JOIN MUST still keep json_each -> heads first!
        conn.execute("DELETE FROM mobile_receipts")
        conn.execute("INSERT INTO mobile_receipts VALUES ('ack', 'mem_mob_0001', ?, 'req_only')", (base_ms,))
        conn.execute("ANALYZE")
        cap_skew = _CapturingConn(conn)
        mobile_grounding.commitment_versions(cap_skew, sample_items)  # type: ignore[arg-type]
        head_calls = [c for c in cap_skew.calls if "mobile_commitment_heads" in c[0] and "FROM json_each" in c[0]]
        assert len(head_calls) == 1
        skew_details = _explain_details(conn, *head_calls[0])
        skew_joined = "\n".join(skew_details)
        assert "SCAN x VIRTUAL TABLE" in skew_details[0], (
            f"[skewed_1_ack] Outer loop MUST stay json_each x, never reordered to receipts:\n{skew_joined}"
        )
        assert "SEARCH h USING INDEX" in skew_details[1] and "memory_id=?" in skew_details[1], (
            f"[skewed_1_ack] Second loop MUST stay mobile_commitment_heads:\n{skew_joined}"
        )
