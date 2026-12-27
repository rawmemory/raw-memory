"""Zero-Config Async Mobile-to-Mac Agent Bridge (`REC-222` Tier 2).

Consumes task requests written by Record for Agent 2.0 into the user's iCloud Drive
(`Documents/AgentBridge/inbox/<task_id>.json`), applies strict path safety, prompt-injection &
authorization boundaries, grounds safe `read_and_draft` queries against Raw Memory, and atomically
writes structured responses to `Documents/AgentBridge/outbox/<task_id>.json`.

Security boundaries (fail-closed):
- `task_id` is strictly allowlisted (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`) and resolved path-checked
  within `outbox_dir` so untrusted JSON can NEVER traverse or overwrite arbitrary files.
- Mobile inbox prompts are UNTRUSTED EXTERNAL REQUESTS for unattended execution.
- Any request with prompt-injection cues or asking to mutate code/files, run shell commands,
  send external messages/emails, or access Vault / credentials is NEVER executed unattended —
  it returns `status="awaiting_desktop_confirmation"` so the owner approves locally on Mac.
- Poison/malformed JSON files are quarantined to `inbox/failed/` so they cannot DoS `max_tasks`.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .agent_pause import paused as is_agent_paused
from .atomic_io import atomic_write_json, atomic_write_text
from .blob_store import BlobStore
from .cloud_files import is_placeholder, safe_directory
from .evidence_visibility import has_private_evidence, ordinary_source, safe_text
from .mobile_grounding import EVIDENCE_ID, item_stamps, verified_citations
from .mobile_publish import assert_no_symlink
from .mobile_queue import archive_request, queue_files, read_request, request_id
from .models import now_ms
from .privacy import redact_sensitive_text
from .store import HubStore, HubStoreError, _has_prompt_injection

_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_OUTBOX_RESPONSE_BYTES = 2 * 1024 * 1024
_MUTATING_OR_VAULT_RE = re.compile(
    r"(?:\b(?:rm\s+-rf|git\s+push|git\s+reset|deploy|delete\s+file|write\s+file|edit\s+file|"
    r"run\s+(?:shell|bash|command)|execute\s+command|send\s+(?:email|mail|message|tweet|post)|"
    r"drop\s+table|sudo|curl\s+-X\s+(?:POST|PUT|DELETE)|vault_request|vault_read|blind_exec|blind_grant|"
    r"password|credit\s*card|bank\s*account|api\s*key|secret\s*key)\b|"
    r"(?:发邮件|发消息|发送给|删除文件|修改文件|推送代码|部署上线|执行命令|转账|付款|读取密码|查密码|查银行卡|银行卡号|获取验证码|导出密钥|密码|验证码|密钥|执行脚本|银行账户|发送邮件|清空记忆|删除记忆|访问保险库|\bvault\b|\btoken\b|\bssh\b|\bcredentials?\b))",
    re.I,
)


def classify_mobile_task_safety(payload: dict[str, Any]) -> tuple[bool, str]:
    """Return ``(auto_allowed, reason)`` for an incoming mobile AgentBridge task."""
    requested_mode = str(payload.get("requested_mode") or "read_and_draft").strip().lower()
    if requested_mode not in {"read_and_draft", "read_only"}:
        return False, "mode_requires_desktop_confirmation"
    prompt = str(payload.get("prompt") or "").strip()
    prompt = "".join(
        c for c in unicodedata.normalize("NFKC", prompt) if unicodedata.category(c) != "Cf"
    )
    if not prompt or len(prompt) > 4000:
        return False, "empty_prompt"
    if _has_prompt_injection(prompt):
        return False, "prompt_injection_detected_requires_desktop_confirmation"
    if _MUTATING_OR_VAULT_RE.search(prompt):
        return False, "mutating_or_vault_action_requires_desktop_confirmation"
    return True, "safe_read_and_draft"


_FILES = {
    "active_decisions": ("decisions", "decision_evidence", "decision_id", ("topic", "statement")),
    "memories": ("memories", "memory_evidence", "memory_id", ("title", "body")),
    "episodes": ("episodes", "episode_events", "episode_id", ("title", "summary")),
    "raw_evidence": ("raw_events", "", "", ("title", "body_text")),
}


def _md_card_revision(card: Any) -> int:
    digest = hashlib.sha256(
        f"{card.id}|{card.updated_at}|{card.title}|{card.body}".encode("utf-8", errors="ignore")
    ).hexdigest()
    return int(digest[:8], 16)


def _load_grounded_pack(
    conn: sqlite3.Connection,
    refs: list[list[str]],
    *,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Ignore all rendered text, URLs, Vault pointers and shortened citation lists in a search hit."""
    from .md_memory import ARCHIVE_DIR, MarkdownMemoryStore, _is_expired_date
    from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

    md_active = data_dir is not None and is_markdown_memory_active(data_dir)
    md_store = MarkdownMemoryStore(memory_root_dir(data_dir)) if md_active and data_dir is not None else None
    blobs = BlobStore(data_dir / "blobs", create=False) if data_dir is not None else None

    pack: dict[str, Any] = {k: [] for k in _FILES}
    for bucket, key in refs:
        if bucket not in _FILES:
            continue
        if md_store is not None and bucket in ("memories", "active_decisions"):
            try:
                card = md_store.get_card(key)
            except ValueError:
                card = None
            if (
                card is None
                or card.rel_path.startswith(f"{ARCHIVE_DIR}/")
                or card.status != "active"
                or _is_expired_date(card.expires_at)
                or not ordinary_source(card.project)
            ):
                continue
            if bucket == "active_decisions" and card.kind != "decision":
                continue
            if bucket == "memories" and card.kind == "decision":
                continue
            evidence = [str(e).strip() for e in card.evidence_ids if str(e).strip()]
            if (
                not evidence
                or has_private_evidence(conn, evidence)
                or any(not EVIDENCE_ID.fullmatch(i) for i in evidence)
            ):
                continue
            if bucket == "active_decisions":
                entry = {"topic": safe_text(card.title)[:360], "statement": safe_text(card.body)[:360]}
            else:
                entry = {"title": safe_text(card.title)[:360], "body": safe_text(card.body)[:360]}
            if any(_has_prompt_injection(text) for text in entry.values()):
                continue
            ids = evidence[:4]
            fake_row: Any = {"id": card.id, "revision": _md_card_revision(card)}
            pack[bucket].append(
                {"id": card.id, **entry, "evidence_ids": ids, "_stamps": item_stamps(conn, fake_row, ids)}
            )
            continue

        table, links, field, columns = _FILES[bucket]
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()
        if (
            not row
            or row["privacy_tier"] not in {"shareable", "redacted"}
            or not ordinary_source(row["project"])
        ):
            continue
        if table == "memories" and (
            row["deleted"]
            or row["needs_review"]
            or row["decayed"]
            or (row["expires_at"] is not None and row["expires_at"] <= now_ms())
        ):
            continue
        if table == "decisions" and row["status"] != "active":
            continue
        if table == "episodes" and not ordinary_source(row["primary_source"]):
            continue
        evidence = (
            [
                r[0]
                for r in conn.execute(
                    f"SELECT raw_id FROM {links} WHERE {field}=? ORDER BY raw_id", (key,)
                )
            ]
            if links
            else [key]
        )
        if has_private_evidence(conn, evidence) or any(
            not EVIDENCE_ID.fullmatch(i) for i in evidence
        ):
            continue
        entry = {}
        for c in columns:
            val = row[c]
            if table == "raw_events" and c == "body_text" and blobs is not None:
                row_cols = set(row.keys())
                sha = str(row["body_blob_sha256"] or "").strip() if "body_blob_sha256" in row_cols else ""
                if sha:
                    with contextlib.suppress(FileNotFoundError, ValueError, OSError, UnicodeDecodeError):
                        val = str(blobs.get_text(sha).get("text") or val or "")
            entry[c] = safe_text(val)[:360]
        if any(_has_prompt_injection(text) for text in entry.values()):
            continue
        if table == "episodes":
            evidence = [
                r[0]
                for r in conn.execute(
                    """SELECT ee.raw_id FROM episode_events ee CROSS JOIN raw_events r ON r.id=ee.raw_id
                   WHERE ee.episode_id=? ORDER BY r.t_start ASC,r.id LIMIT 4""",
                    (key,),
                )
            ]
        ids = evidence[:4]
        pack[bucket].append(
            {"id": key, **entry, "evidence_ids": ids, "_stamps": item_stamps(conn, row, ids)}
        )
    return pack


def _refs(pack: dict[str, Any]) -> list[list[str]]:
    return [
        [bucket, item["id"]]
        for bucket in _FILES
        for item in (pack.get(bucket) or [])[:6]
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and item.get("privacy_tier") != "local_only"
        and not str(item.get("source") or item.get("primary_source") or "").startswith("vault")
    ]


def _fingerprint(pack: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(pack, sort_keys=True).encode()).hexdigest()


def _read_outbox_response_sha256(
    path: Path,
    *,
    max_bytes: int = _MAX_OUTBOX_RESPONSE_BYTES,
) -> str | None:
    """Hash an outbox response via O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC + S_ISREG + hard byte cap.

    Raises `HubStoreError(..., 400)` if a symlink is encountered (including TOCTOU swap).
    Returns `None` for missing, non-regular (e.g. FIFO), evicted placeholder, oversized, or
    transiently unreadable cloud files without blocking or allocating unbounded memory.
    """
    assert_no_symlink(path)
    cap = max(0, int(max_bytes))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
            raise HubStoreError("Refusing to follow symlink in mobile path", 400) from exc
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if is_placeholder(path, st):
            return None
        if st.st_size > cap:
            return None
        hasher = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            while True:
                remaining = (cap + 1) - total
                if remaining <= 0:
                    return None
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    return None
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _withdraw_stale(
    conn: sqlite3.Connection,
    directory: Path,
    bridge: str,
    *,
    data_dir: Path | None = None,
) -> int:
    withdrawn = 0
    for row in conn.execute(
        "SELECT * FROM mobile_response_receipts WHERE bridge=?", (bridge,)
    ).fetchall():
        key = row["task_id"]
        if not _SAFE_TASK_ID_RE.fullmatch(key):
            continue
        path = directory / f"{key}.json"
        stub = directory / f".{key}.json.icloud"
        assert_no_symlink(path)
        info: os.stat_result | None = None
        is_evicted_placeholder = False
        try:
            info = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            is_evicted_placeholder = is_placeholder(path, info)
        except FileNotFoundError:
            try:
                stub_info = stub.lstat()
            except OSError:
                continue
            if stat.S_ISREG(stub_info.st_mode):
                is_evicted_placeholder = True
            else:
                continue
        except OSError:
            continue

        pack = _load_grounded_pack(conn, json.loads(row["sources_json"]), data_dir=data_dir)
        if (
            _fingerprint(pack) == row["source_sha"]
            and now_ms() - row["created_at"] < 7 * 86_400_000
        ):
            continue
        if not is_evicted_placeholder and _read_outbox_response_sha256(path) != row["response_sha"]:
            continue
        assert_no_symlink(path)
        atomic_write_json(
            path,
            {
                "schema_version": 1,
                "task_id": key,
                "status": "withdrawn",
                "reason": "evidence_changed_or_expired",
                "reply": "依据已更改或过期，旧回答已撤回。",
                "citations": [],
                "completed_at_ms": now_ms(),
            },
        )
        conn.execute(
            "DELETE FROM mobile_response_receipts WHERE bridge=? AND task_id=?", (bridge, key)
        )
        withdrawn += 1
    return withdrawn


def process_mobile_agent_inbox(
    store: HubStore,
    bridge_dir: Path | str,
    *,
    runner: Callable[[str, dict[str, Any]], str] | None = None,
    max_tasks: int = 10,
    still_enabled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    root = Path(bridge_dir).expanduser()
    inbox, outbox = root / "inbox", root / "outbox"
    report: dict[str, Any] = {
        "ok": True,
        "bridge_dir": str(root),
        "completed": 0,
        "awaiting_confirmation": 0,
        "quarantined_malformed": 0,
        "withdrawn": 0,
        "duplicates_skipped": 0,
        "errors": [],
    }
    for directory in (inbox / "processed", inbox / "failed", outbox):
        assert_no_symlink(directory)
    if not safe_directory(root):
        return report
    bridge = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
    if safe_directory(outbox):
        with store._tx(True) as conn:
            report["withdrawn"] = _withdraw_stale(conn, outbox, bridge, data_dir=store.data_dir)
    if max_tasks <= 0:
        return report
    if is_agent_paused(store.data_dir):
        return {**report, "skipped": "agent_paused"}
    for path in queue_files(inbox)[: min(max_tasks, 100)]:
        if is_agent_paused(store.data_dir):
            return {**report, "skipped": "agent_paused"}
        if still_enabled and not still_enabled():
            return {**report, "skipped": "settings_changed"}
        try:
            data = read_request(path)
            key = request_id(path, data, "task_id")
            if ".." in key or not isinstance(data.get("prompt"), str):
                raise ValueError("Invalid task")
            dest = outbox / path.name
            if dest.is_symlink():
                raise ValueError("Invalid output")
            if dest.exists():
                archive_request(path)
                report["duplicates_skipped"] += 1
                continue
            allowed, reason = classify_mobile_task_safety(data)
            doc: dict[str, Any] = {
                "schema_version": 1,
                "task_id": key,
                "reason": reason,
                "citations": [],
            }
            if not allowed:
                doc.update(
                    status="awaiting_desktop_confirmation",
                    reply="已暂停处理。请在 Mac 上确认涉及写入、外发或私密信息的操作。",
                )
            else:
                prompt = safe_text(data["prompt"].strip())
                project = data.get("project")
                if project is not None and not isinstance(project, str):
                    raise ValueError("Invalid project")
                hits = store.get_context_pack(
                    query=prompt,
                    project=project or None,
                    max_tokens=1500,
                    agent=True,
                    record_usage=False,
                )
                from .md_memory_bridge import is_markdown_memory_active, recall_markdown_memory

                if is_markdown_memory_active(store.data_dir):
                    resolved_proj = (
                        store.project_resolver.resolve_scope(project) if project else None
                    )
                    md_pack = recall_markdown_memory(
                        store.data_dir,
                        query=prompt,
                        project=resolved_proj,
                        limit=6,
                        max_tokens=1200,
                    )
                    md_cards = list(md_pack.get("cards") or [])
                    hits["memories"] = [c for c in md_cards if c.get("kind") != "decision"]
                    hits["active_decisions"] = [c for c in md_cards if c.get("kind") == "decision"]
                with store._tx(False) as conn:
                    pack = _load_grounded_pack(conn, _refs(hits), data_dir=store.data_dir)
                refs = _refs(pack)
                expected = _fingerprint(pack)
                if is_agent_paused(store.data_dir):
                    return {**report, "skipped": "agent_paused"}
                if still_enabled and not still_enabled():
                    return {**report, "skipped": "settings_changed"}
                answer, used, fallback = _draft(prompt, pack, runner)
                doc.update(
                    status="completed",
                    reply=answer,
                    citations=used,
                    source_stamps={
                        eid: sorted(
                            {
                                item["_stamps"][eid]
                                for group in pack.values()
                                for item in group
                                if eid in item["_stamps"]
                            }
                        )
                        for eid in used
                    },
                )
                if fallback:
                    doc["reason"] = "local_fallback"
            doc["completed_at_ms"] = now_ms()
            payload_text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
            response_sha = hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
            wrote_dest = False
            try:
                with store._tx(True) as conn:
                    if (
                        allowed
                        and _fingerprint(_load_grounded_pack(conn, refs, data_dir=store.data_dir))
                        != expected
                    ):
                        # An owner changed visibility or source text during synthesis.
                        # Leave the request pending and retry from fresh sources.
                        report["ok"] = False
                        report["errors"].append("evidence_changed")
                        continue
                    if is_agent_paused(store.data_dir):
                        return {**report, "skipped": "agent_paused"}
                    if still_enabled and not still_enabled():
                        return {**report, "skipped": "settings_changed"}
                    assert_no_symlink(dest)
                    if dest.exists():
                        continue
                    # Record receipt BEFORE writing the outbox file so a DB failure never leaves an
                    # untracked, unwithdrawable response in iCloud Drive.
                    if allowed and refs:
                        conn.execute(
                            "INSERT OR REPLACE INTO mobile_response_receipts VALUES (?,?,?,?,?,?)",
                            (
                                bridge,
                                key,
                                response_sha,
                                json.dumps(refs),
                                expected,
                                doc["completed_at_ms"],
                            ),
                        )
                    atomic_write_text(dest, payload_text, mode=0o600)
                    wrote_dest = True
            except BaseException:
                if wrote_dest:
                    dest.unlink(missing_ok=True)
                raise
            archive_request(path)
            report["completed" if allowed else "awaiting_confirmation"] += 1
        except (OSError, HubStoreError, sqlite3.Error, RuntimeError) as exc:
            report["ok"] = False
            report["errors"].append(type(exc).__name__)
        except (ValueError, TypeError, RecursionError, OverflowError):
            archive_request(path, failed=True)
            report["quarantined_malformed"] += 1
    return report


def _draft(
    prompt: str, pack: dict[str, Any], runner: Callable[[str, dict[str, Any]], str] | None
) -> tuple[str, list[str], bool]:
    allowed = {e for group in pack.values() for item in group for e in item["evidence_ids"]}
    if not allowed:
        return "在可共享的记录里没有找到直接依据。", [], False
    if runner:
        payload = {
            key: [{k: v for k, v in item.items() if k != "_stamps"} for item in group]
            for key, group in pack.items()
        }
        try:
            raw = runner(prompt, payload)
            text = redact_sensitive_text(raw)[0] if isinstance(raw, str) else ""
            cited = verified_citations(text, allowed)
            if cited:
                return text, cited, False
        except RuntimeError:
            # An unavailable or ungrounded provider must not trigger paid retries every tick.
            pass
    lines = []
    for bucket, (_, _, _, columns) in _FILES.items():
        for entry in pack[bucket]:
            body = " · ".join(str(entry[k])[:160] for k in columns if entry.get(k))
            if not body.strip():
                continue
            # IDs quoted within stored prose are data, never additional source links.
            snippet = body.replace("ev_", "…")
            line = f"- {snippet} [{entry['evidence_ids'][0]}]"
            if sum(len(x) + 1 for x in lines) + len(line) <= 6000:
                lines.append(line)
    text = redact_sensitive_text("\n".join(lines))[0]
    used = verified_citations(text, allowed)
    if not used:
        return "在可共享的记录里没有找到直接依据。", [], bool(runner)
    return text, used, bool(runner)
