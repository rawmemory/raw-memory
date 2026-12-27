"""Local transcript retrieval for explicit questions about past recordings."""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import re
import sqlite3
import stat
import threading
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .audio_narrative import classify_ambient_media_signal
from .blob_store import BlobStore
from .evidence_visibility import (
    blob_store_for_conn,
    has_raw_blob_col,
    resolve_raw_body,
)
from .models import now_ms
from .speaker_review import supported_assessment
from .tokenizer import extract_salient_query_units, normalize_text

_AUDIO = r"(?:语音(?:备忘录?)?|录音(?:笔|转写|内容)?|音频(?:记录|转写)?|转写|原声|口述|语记|闪念胶囊)"
_ZH_GAP_WIDE = r"[^，。？！?!,.;；\n]{0,16}"
_ZH_GAP_TIGHT = r"[^，。？！?!,.;；\n]{0,4}"
_ZH_GAP_POST = r"[^，。？！?!,.;；\n]{0,8}"
_EN_AUDIO = (
    r"(?:(?:voice|audio)\s+(?:memo|note|recording|transcript)s?"
    r"|recorded\s+(?:call|meeting|note|memo|session)s?"
    r"|recordings?|transcripts?)"
)
_RECALL = re.compile(
    rf"(?:之前|以前|上次|当时|昨天|前天|上周|上个月|刚才|刚刚|曾经|我的|那段|那天|那次|最近|一段|那条|回忆|回顾){_ZH_GAP_WIDE}{_AUDIO}"
    rf"|(?:查|找|从|听){_ZH_GAP_TIGHT}{_AUDIO}"
    rf"|{_AUDIO}{_ZH_GAP_POST}(?:中|里|提到|谈到|说过|讲过|聊过|说了|讲了|聊了|讨论过|说到|讲到|聊到|记录|要点|内容)"
    rf"|\b(?:my|our|the|that|this|last|previous|earlier|recent)\s+(?:[a-z]+\s+){{0,2}}{_EN_AUDIO}\b"
    rf"|\b(?:in|from)\s+(?:a|an|the|my|our|that|this)\s+(?:[a-z]+\s+){{0,2}}{_EN_AUDIO}\b",
    re.IGNORECASE,
)
_NON_RECALL_AUDIO_TOOL = re.compile(
    r"(?:录音软件|语音软件|录音工具|转写工具|转写软件|语音识别|音频格式|降噪工具|怎么录|如何录|怎么转写|如何转写)"
    r"|\b(?:how\s+to\s+(?:record|transcribe)|best\s+(?:recording|transcription)\s+(?:app|tool|software))\b",
    re.IGNORECASE,
)
_PERSONAL_PAST_ANCHOR = re.compile(
    r"(?:之前|以前|上次|当时|昨天|前天|上周|上个月|刚才|刚刚|曾经|我的|那段|那天|那次|回忆|回顾)"
    r"|\b(?:my|our|that|last|previous|earlier)\b",
    re.IGNORECASE,
)
_CHANNEL_TERMS = frozenset(
    [
        "语音",
        "录音",
        "音频",
        "转写",
        "原声",
        "口述",
        "语记",
        "闪念",
        "胶囊",
        "备忘",
        "忘录",
        "备忘录",
        "之前",
        "以前",
        "最近",
        "昨天",
        "前天",
        "上周",
        "刚才",
        "刚刚",
        "曾经",
        "查找",
        "里面",
        "上次",
        "当时",
        "记录",
        "内容",
        "回顾",
        "回忆",
        "提到",
        "谈到",
        "说过",
        "讲过",
        "聊过",
        "说了",
        "讲了",
        "聊了",
        "关于",
        "voice",
        "audio",
        "memo",
        "memos",
        "note",
        "notes",
        "recording",
        "recordings",
        "recorded",
        "transcript",
        "transcripts",
        "recent",
        "previous",
        "earlier",
        "last",
    ]
)


def is_voice_recall_query(query: str) -> bool:
    """Return True when `query` explicitly asks to recall content from past recordings."""
    if not query or not _RECALL.search(query):
        return False
    return not (_NON_RECALL_AUDIO_TOOL.search(query) and not _PERSONAL_PAST_ANCHOR.search(query))


_VOICE_RECALL_CACHE_MAX = 64
_VOICE_RECALL_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class _VoiceRecallCandidate:
    raw_id: str
    t_start: int
    norm_text: str
    episode_id: Any
    session: Any
    group: tuple[Any, ...]


@dataclass(frozen=True)
class _VoiceRecallCacheEntry:
    db_token: tuple[Any, ...]
    built_cur_ms: int
    earliest_valid_until_ms: int | None
    blob_sigs: tuple[tuple[str, tuple[int, int, int, int, int] | None], ...]
    candidates: tuple[_VoiceRecallCandidate, ...]
    bigram_postings: Mapping[str, tuple[int, ...]]


_VOICE_RECALL_CACHE: OrderedDict[tuple[Any, ...], _VoiceRecallCacheEntry] = OrderedDict()


def clear_voice_recall_cache() -> None:
    """Clear the bounded eligible voice-candidate LRU cache."""
    with _VOICE_RECALL_CACHE_LOCK:
        _VOICE_RECALL_CACHE.clear()


def _pread_bytes(fd: int, length: int, offset: int) -> bytes:
    if length <= 0:
        return b""
    if hasattr(os, "pread"):
        return os.pread(fd, length, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, length)


def _regular_file_sig_nofollow(
    path: str,
    *,
    head_start: int = 0,
    head_len: int = 0,
    tail_len: int = 0,
    include_inode_mtime: bool = True,
    treat_empty_as_absent: bool = False,
) -> tuple[Any, ...] | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ("nonreg", int(st.st_mode))
        if treat_empty_as_absent and st.st_size == 0:
            return None
        head = _pread_bytes(fd, head_len, head_start) if (head_len > 0 and st.st_size > head_start) else b""
        tail = (
            _pread_bytes(fd, min(tail_len, st.st_size), max(0, st.st_size - tail_len))
            if (tail_len > 0 and st.st_size > 0)
            else b""
        )
        if include_inode_mtime:
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, head, tail)
        return (st.st_size, head, tail)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return ("oserr", int(exc.errno or errno.EIO))
    finally:
        if fd >= 0:
            os.close(fd)


def _file_token_for_conn(conn: sqlite3.Connection, db_resolved: str) -> tuple[Any, ...] | None:
    """Compute `(schema_version, db_sig, wal_sig, shm_sig)` for an already-resolved file DB."""
    try:
        sv = int(conn.execute("PRAGMA schema_version").fetchone()[0] or 0)
    except sqlite3.Error:
        return None
    db_sig = _regular_file_sig_nofollow(
        db_resolved,
        head_start=24,
        head_len=20,
        include_inode_mtime=True,
    )
    if db_sig is None or (db_sig and isinstance(db_sig[0], str)):
        return None
    wal_sig = _regular_file_sig_nofollow(
        f"{db_resolved}-wal",
        head_start=0,
        head_len=32,
        tail_len=32,
        include_inode_mtime=True,
        treat_empty_as_absent=True,
    )
    if wal_sig is not None and isinstance(wal_sig[0], str):
        return None
    shm_sig = _regular_file_sig_nofollow(
        f"{db_resolved}-shm",
        head_start=0,
        head_len=48,
        include_inode_mtime=False,
    )
    if shm_sig is not None and isinstance(shm_sig[0], str):
        return None
    return (sv, db_sig, wal_sig, shm_sig)


def _open_fresh_ro_conn(db_resolved: str) -> sqlite3.Connection | None:
    """Open a short-lived autocommit `?mode=ro` connection whose WAL read-mark is guaranteed current."""
    ro: sqlite3.Connection | None = None
    try:
        ro = sqlite3.connect(
            f"{Path(db_resolved).as_uri()}?mode=ro",
            uri=True,
            isolation_level=None,
            timeout=5.0,
        )
        ro.row_factory = sqlite3.Row
        ro.execute("PRAGMA query_only=ON")
        ro.execute("PRAGMA busy_timeout=5000")
        ro.execute("PRAGMA temp_store=MEMORY")
        return ro
    except sqlite3.Error:
        if ro is not None:
            with contextlib.suppress(sqlite3.Error):
                ro.close()
        return None


def _conn_db_identity_and_token(
    conn: sqlite3.Connection,
) -> tuple[str | None, tuple[Any, ...] | None, bool]:
    """Return `(resolved_db_path, db_change_token, is_pinned_ro_tx)` for file-backed SQLite connections.

    - In-memory DBs or non-`query_only` transactions (`in_transaction and not query_only`) bypass
      the shared cache completely (`(None, None, False)`).
    - Read-only snapshot transactions (`in_transaction and query_only`, e.g. `HubStore.read_snapshot()`)
      return `is_pinned_ro_tx=True` so callers may read warm cache hits, but on cache miss MUST
      populate via a fresh autocommit `?mode=ro` connection rather than `conn`'s potentially older
      WAL read-mark (preventing pre-revocation `V1` rows from poisoning `V2` cache entries).
    """
    try:
        db_raw = ""
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main":
                db_raw = str(row[2] or "")
                break
        if not db_raw:
            return None, None, False
        query_only = int(conn.execute("PRAGMA query_only").fetchone()[0] or 0)
        if conn.in_transaction and not query_only:
            return None, None, False
        is_pinned_ro_tx = bool(conn.in_transaction and query_only)
    except sqlite3.Error:
        return None, None, False

    try:
        db_resolved = str(Path(db_raw).resolve())
    except OSError:
        return None, None, False

    tok = _file_token_for_conn(conn, db_resolved)
    if tok is None:
        return None, None, False
    return db_resolved, tok, is_pinned_ro_tx


def _blob_lstat_sig(blobs: BlobStore | None, sha: str) -> tuple[int, int, int, int, int] | None:
    if blobs is None or not sha:
        return None
    path_fn = getattr(blobs, "_path_for", None)
    if not callable(path_fn):
        return None
    try:
        bp = path_fn(sha)
        st = os.lstat(bp)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (int(st.st_mode), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns), int(st.st_ctime_ns))
    except (OSError, ValueError):
        return None


def _blob_sigs_valid(
    blobs: BlobStore | None,
    blob_sigs: tuple[tuple[str, tuple[int, int, int, int, int] | None], ...],
) -> bool:
    if not blob_sigs:
        return True
    return all(_blob_lstat_sig(blobs, sha) == expected for sha, expected in blob_sigs)


def _blobs_identity(blobs: BlobStore | None) -> str | None:
    if blobs is None:
        return None
    root = getattr(blobs, "root", None)
    if root is None:
        return f"obj:{id(blobs)}"
    try:
        return str(Path(root).resolve())
    except OSError:
        return str(root)


def _build_bigram_postings(
    candidates: tuple[_VoiceRecallCandidate, ...],
) -> Mapping[str, tuple[int, ...]]:
    postings_mut: dict[str, list[int]] = defaultdict(list)
    for idx, cand in enumerate(candidates):
        text = cand.norm_text
        n_len = len(text)
        if n_len < 2:
            continue
        seen_bgs: set[str] = set()
        for pos in range(n_len - 1):
            bg = text[pos : pos + 2]
            if bg not in seen_bgs:
                seen_bgs.add(bg)
                postings_mut[bg].append(idx)
    return MappingProxyType({bg: tuple(idxs) for bg, idxs in postings_mut.items()})


def _load_voice_candidates(
    conn: sqlite3.Connection,
    *,
    cur_ms: int,
    project: str | None,
    since_ms: int | None,
    until_ms: int | None,
    eff_blobs: BlobStore | None,
    max_rows: int,
) -> tuple[tuple[_VoiceRecallCandidate, ...], Mapping[str, tuple[int, ...]] | None]:
    db_id, db_tok_before, is_pinned_ro_tx = _conn_db_identity_and_token(conn)
    cache_key: tuple[Any, ...] | None = None
    if db_id is not None and db_tok_before is not None:
        cache_key = (
            db_id,
            _blobs_identity(eff_blobs),
            project,
            since_ms,
            until_ms,
            max_rows,
        )
        with _VOICE_RECALL_CACHE_LOCK:
            cached = _VOICE_RECALL_CACHE.get(cache_key)
            if cached is not None:
                _VOICE_RECALL_CACHE.move_to_end(cache_key)
        if (
            cached is not None
            and cached.db_token == db_tok_before
            and cur_ms >= cached.built_cur_ms
            and (cached.earliest_valid_until_ms is None or cur_ms < cached.earliest_valid_until_ms)
            and _blob_sigs_valid(eff_blobs, cached.blob_sigs)
        ):
            return cached.candidates, cached.bigram_postings

    fresh_ro: sqlite3.Connection | None = None
    query_conn = conn
    store_tok_before: tuple[Any, ...] | None = db_tok_before
    if is_pinned_ro_tx and db_id is not None:
        # Never populate the shared cache from rows queried on a pinned `read_snapshot()` whose
        # WAL read-mark may predate concurrent revocations. Query a fresh autocommit `?mode=ro`
        # connection between `fresh_tok_before` and `fresh_tok_after`, falling back to uncached
        # `conn` if opening `?mode=ro` fails.
        store_tok_before = None
        fresh_ro = _open_fresh_ro_conn(db_id)
        if fresh_ro is not None:
            fresh_tok = _file_token_for_conn(fresh_ro, db_id)
            if fresh_tok is not None:
                query_conn = fresh_ro
                store_tok_before = fresh_tok
            else:
                with contextlib.suppress(sqlite3.Error):
                    fresh_ro.close()
                fresh_ro = None

    try:
        has_blob = has_raw_blob_col(query_conn)
        blob_col_sql = ", body_blob_sha256" if has_blob else ""

        # Prefer the selective (source, time) index over scanning every shareable
        # channel. Unary + disables the privacy index, not the visibility condition.
        filters = [
            "source='voice'",
            "deleted=0",
            "+privacy_tier IN ('shareable','redacted')",
            "(valid_until IS NULL OR valid_until > ?)",
        ]
        args: list[object] = [cur_ms]
        for clause, value in (
            ("project=?", project),
            ("t_start>=?", since_ms),
            ("t_start<=?", until_ms),
        ):
            if value is not None:
                filters.append(clause)
                args.append(value)
        args.append(max_rows)
        raw_rows = query_conn.execute(
            f"""SELECT id, t_start, body_text{blob_col_sql}, privacy_tier, event_json,
                       project, connector, device_id, episode_id, valid_until
                FROM raw_events WHERE {" AND ".join(filters)}
                ORDER BY t_start DESC, id LIMIT ?""",
            args,
        ).fetchall()
        store_tok_after = (
            _file_token_for_conn(query_conn, db_id)
            if (cache_key is not None and db_id is not None and store_tok_before is not None)
            else None
        )
    finally:
        if fresh_ro is not None:
            with contextlib.suppress(sqlite3.Error):
                fresh_ro.close()

    # Parse event_json and resolve/verify any tiered L0.5 voice blob at most once per row.
    earliest_valid_until_ms: int | None = None
    blob_sig_map: dict[str, tuple[int, int, int, int, int] | None] = {}
    candidates: list[_VoiceRecallCandidate] = []
    for row in raw_rows:
        raw_vu = row["valid_until"]
        if raw_vu is not None:
            vu_i = int(raw_vu)
            if earliest_valid_until_ms is None or vu_i < earliest_valid_until_ms:
                earliest_valid_until_ms = vu_i
        if row["privacy_tier"] not in {"shareable", "redacted"}:
            continue
        try:
            payload = json.loads(row["event_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        ctx = payload.get("context", {})
        if not isinstance(ctx, dict):
            continue
        blob_sha = str(row["body_blob_sha256"] or "").strip() if has_blob else ""
        if not blob_sha:
            content_obj = payload.get("content")
            if isinstance(content_obj, dict):
                blob_sha = str(content_obj.get("body_blob_sha256") or "").strip()
        if blob_sha and eff_blobs is not None:
            if blob_sha not in blob_sig_map:
                blob_sig_map[blob_sha] = _blob_lstat_sig(eff_blobs, blob_sha)
            full_body = resolve_raw_body(
                row["body_text"], blob_sha, eff_blobs, event_json=payload, strict=True
            )
            if full_body is None:
                continue
        else:
            full_body = str(row["body_text"] or "")
        if not (
            supported_assessment(payload, full_body, purpose="memory")
            or (
                ctx.get("speaker_assessment") == "dialogue"
                and supported_assessment(payload, full_body, purpose="moment")
            )
        ):
            continue
        if classify_ambient_media_signal({"body_text": full_body, "context": ctx})["is_low_signal"]:
            continue
        raw_session = ctx.get("session_id")
        session = raw_session if isinstance(raw_session, (str, int, float)) else None
        candidates.append(
            _VoiceRecallCandidate(
                raw_id=str(row["id"]),
                t_start=int(row["t_start"]),
                norm_text=normalize_text(full_body),
                episode_id=row["episode_id"],
                session=session,
                group=(row["project"], row["connector"], row["device_id"], row["episode_id"], session),
            )
        )

    cand_tuple = tuple(candidates)
    postings: Mapping[str, tuple[int, ...]] | None = None
    if (
        cache_key is not None
        and store_tok_before is not None
        and store_tok_after == store_tok_before
    ):
        postings = _build_bigram_postings(cand_tuple)
        entry = _VoiceRecallCacheEntry(
            db_token=store_tok_before,
            built_cur_ms=cur_ms,
            earliest_valid_until_ms=earliest_valid_until_ms,
            blob_sigs=tuple(sorted(blob_sig_map.items())),
            candidates=cand_tuple,
            bigram_postings=postings,
        )
        with _VOICE_RECALL_CACHE_LOCK:
            _VOICE_RECALL_CACHE[cache_key] = entry
            _VOICE_RECALL_CACHE.move_to_end(cache_key)
            while len(_VOICE_RECALL_CACHE) > _VOICE_RECALL_CACHE_MAX:
                _VOICE_RECALL_CACHE.popitem(last=False)
    return cand_tuple, postings


def rank_voice_windows(
    conn: sqlite3.Connection,
    query: str,
    *,
    project: str | None = None,
    since_ms: int | None = None,
    until_ms: int | None = None,
    blobs: BlobStore | None = None,
    max_rows: int = 4096,
) -> list[str]:
    """Rank adjacent evidence without combining speakers, claims or citations.

    Only visible transcript bodies contribute term frequencies. Common auto-generated
    recording titles are deliberately excluded. This supplements full-history FTS,
    which still covers older recordings outside the bounded window.
    """
    if not is_voice_recall_query(query):
        return []
    units = extract_salient_query_units(query, project=project)
    terms = list(
        dict.fromkeys(
            term
            for kind, surface, grams in units
            for term in (grams if kind == "zh" else (surface,))
            if len(term) >= 2 and term not in _CHANNEL_TERMS
        )
    )[:48]
    if len(terms) < 2:
        return []

    eff_blobs = blobs if blobs is not None else blob_store_for_conn(conn)
    eff_max_rows = max(1, int(max_rows))
    cur_ms = int(now_ms())
    eligible_rows, bigram_postings = _load_voice_candidates(
        conn,
        cur_ms=cur_ms,
        project=project,
        since_ms=since_ms,
        until_ms=until_ms,
        eff_blobs=eff_blobs,
        max_rows=eff_max_rows,
    )
    if not eligible_rows:
        return []
    matches_by_idx: dict[int, set[str]] = {}
    counts: Counter[str] = Counter()
    if bigram_postings is not None:
        for term in terms:
            cand_idxs = bigram_postings.get(term[:2])
            if not cand_idxs:
                continue
            if len(term) == 2:
                counts[term] = len(cand_idxs)
                for idx in cand_idxs:
                    bucket = matches_by_idx.get(idx)
                    if bucket is None:
                        matches_by_idx[idx] = {term}
                    else:
                        bucket.add(term)
            else:
                hit_count = 0
                for idx in cand_idxs:
                    if term in eligible_rows[idx].norm_text:
                        hit_count += 1
                        bucket = matches_by_idx.get(idx)
                        if bucket is None:
                            matches_by_idx[idx] = {term}
                        else:
                            bucket.add(term)
                if hit_count:
                    counts[term] = hit_count
    else:
        for idx, cand in enumerate(eligible_rows):
            found = {term for term in terms if term in cand.norm_text}
            if found:
                matches_by_idx[idx] = found
                counts.update(found)
    if not matches_by_idx:
        return []

    n_rows = len(eligible_rows)
    weights = {
        term: math.log((n_rows + 1) / (count + 1)) for term, count in counts.items()
    }
    scores_by_idx = {
        idx: sum(weights[t] for t in sorted(found)) for idx, found in matches_by_idx.items()
    }
    ranked: list[tuple[float, str]] = []
    for i in sorted(matches_by_idx):
        cand = eligible_rows[i]
        joint = matches_by_idx[i].copy()
        support = scores_by_idx[i]
        if cand.episode_id or cand.session:
            for j in range(max(0, i - 5), min(n_rows, i + 6)):
                if i == j or j not in matches_by_idx or cand.group != eligible_rows[j].group:
                    continue
                if abs(cand.t_start - eligible_rows[j].t_start) <= 10 * 60_000:
                    joint.update(matches_by_idx[j])
                    support += scores_by_idx[j]
        if len(joint) < 2:
            continue
        # A repeated word alone cannot qualify an unrelated segment. Keep a direct
        # hit on each cited segment and weight broader contextual support less.
        score = scores_by_idx[i] + 0.6 * sum(weights[t] for t in sorted(joint)) + 0.15 * support
        ranked.append((score, cand.raw_id))
    ranked.sort(key=lambda item: -item[0])
    return [raw_id for _, raw_id in ranked[:3]]
