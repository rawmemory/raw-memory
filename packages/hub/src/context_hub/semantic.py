"""Local-first Semantic Embedding Index & Hybrid RRF Engine for Raw Memory.

Design goals:
  - 100% local & offline-capable via quantized ONNX (`fastembed`) + pure `numpy` cosine search.
  - Zero external vector DB daemon (stores float32 blobs directly inside SQLite `semantic_vectors`).
  - Graceful fallback: if `fastembed` / `numpy` is not installed, `semantic_available()` returns
    False and `HubStore` runs its 2ms Hybrid BM25 engine with zero errors.
  - Optional persistent content-hash embedding cache (`embed_cache.sqlite3`) so repeated
    benchmark runs and re-indexing avoid redundant ONNX inference.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import math
import os
import re
import sqlite3
import stat
import threading
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .temporal import TemporalWindow, relative_date_phrases, turn_time_proximity

MULTILINGUAL_EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_EMBED_MODEL = os.environ.get("RAW_MEMORY_EMBED_MODEL", MULTILINGUAL_EMBED_MODEL)
DEFAULT_SEMANTIC_MIN_SCORE = 0.45
DEFAULT_RERANK_MODEL = os.environ.get("RAW_MEMORY_RERANK_MODEL", "Xenova/ms-marco-MiniLM-L-12-v2")
MULTILINGUAL_RERANK_MODEL = os.environ.get(
    "RAW_MEMORY_MULTILINGUAL_RERANK_MODEL", "BAAI/bge-reranker-v2-m3-int8"
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_ASSISTANT_RECALL_RE = re.compile(
    r"\b(?:did you|you (?:had |previously |earlier )?(?:recommended|suggested|provided|mentioned|"
    r"told|said|gave|listed|wrote|explained|proposed|shared|made|created|outlined|described|sent)"
    r"|your (?:previous|earlier|last) (?:recommendation|suggestion|advice|list|response|answer)"
    r"|your (?:recommendation|suggestion|response|answer) (?:earlier|last time))\b"
    r"|你(?:之前|上次)(?:推荐|建议|说过|提到|告诉|列出|写的)|你(?:推荐的|建议的|说过|提到过|写的)",
    re.I,
)
_SHARED_RECALL_RE = re.compile(
    r"\b(?:remind me|we (?:discussed|talked about)|our previous (?:chat|conversation|discussion))\b"
    r"|提醒我(?:一下|之前)",
    re.I,
)
_ADVICE_RE = re.compile(
    r"\b(?:(?:can|could|would|will) you (?:please )?(?:suggest|recommend|advise)|"
    r"any (?:\w+ ){0,2}(?:ideas|advice|tips|suggestions|recommendations)|"
    r"what (?:do you think|should I)|do you think (?:it|I)|"
    r"(?:please |^)(?:recommend|suggest))\b"
    r"|有什么(?:建议|推荐)|帮我推荐|你觉得我该",
    re.I,
)
_PREFERENCE_RE = re.compile(
    r"\b(?:I (?:also |really |usually |always |generally )?(?:like|love|prefer|enjoy|avoid|"
    r"dislike|hate|use|need|can['’]t|cannot)|I (?:usually|always|often)|"
    r"I(?:['’]m| am) (?:a |an )?(?:allergic|sensitive|intolerant|vegetarian|vegan)|"
    r"my (?:favou?rite|usual|preferred|allergies|diet))\b"
    r"|我(?:更?喜欢|偏好|习惯|通常|不能|不吃|常用)|过敏",
    re.I,
)
_TIME_QUESTION_RE = re.compile(
    r"(?:^|[.?!]\s+)\s*when\b|"
    r"\b(?:(?:what|which) (?:date|day|year|month|time)|how (?:long|many (?:days|weeks|months|years))|"
    r"how (?:many|much)\b[^?!.]{1,100}\b(?:before|after|since)|"
    r"most recently|(?:first|earlier|later)(?=[?,:]|\s+(?:in|out of|between)\b|$))\b"
    r"|何时|什么时候|多久|最早|最近一次",
    re.I,
)
_QUANTITY_QUESTION_RE = re.compile(r"\b(?:how many|how much|what percentage)\b|多少|百分之几", re.I)
_VALUE_PATTERNS = (
    (
        re.compile(r"\bwhat time\b|几点", re.I),
        re.compile(r"\b\d{1,2}(?::[0-5]\d|\s*[ap]\.?m\.?)\b|\d{1,2}点", re.I),
    ),
    (re.compile(r"\bwhat year\b|哪一年", re.I), re.compile(r"\b(?:19|20)\d{2}\b|\d{4}年")),
    (re.compile(r"\bpercentage\b|百分之几", re.I), re.compile(r"\d\s*(?:%|per ?cent)|百分之", re.I)),
    (
        re.compile(r"\b(?:cost|paid|price|money|spent|spend|fare|budget)\b|多少钱|花了多少", re.I),
        re.compile(r"[$£€¥]\s*\d|\d\s*(?:dollars?|euros?|pounds?|元)", re.I),
    ),
)
_VISUAL_QUESTION_RE = re.compile(
    r"\b(?:photos?|pictures?|images?|screenshots?|depict(?:s|ed)?|look(?:s|ed)? like)\b|照片|图片|截图",
    re.I,
)
_REACTION_RE = re.compile(
    r"^(?:wow|sounds|(?:so )?glad|great|awesome|congrats|amazing|cool|nice|oh|yeah)\b"
    r"|^(?:哇|听起来|太好了|恭喜)",
    re.I,
)
_SPEECH_ACT_RE = re.compile(
    r"\b(?:ask(?:ed|ing)?|questions?|repl(?:y|ied)|respond(?:ed)?|react(?:ed|ion)?|response|"
    r"say|said|answer(?:ed)?)\b|问了|说了|回答|回应|反应",
    re.I,
)
_FIRST_HAND_RE = re.compile(r"\b(?:I|we|my|our|me)\b|我", re.I)
_SELF_RECALL_RE = re.compile(
    r"\b(?:what|which|where|when|why|how)\s+(?:(?:did|do|have|was) )?I\b", re.I
)

_MODEL_CACHE_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, Any] = {}
_RERANKER_CACHE: dict[str, Any] = {}

_DIRECT_EMBED_CACHE_MAX_ENTRIES = 256
_DIRECT_EMBED_CACHE_MAX_CHARS = 1024
_DIRECT_EMBED_CACHE_MAX_BATCH = 16
_DIRECT_EMBED_CACHE_LOCK = threading.Lock()
# (model_name, clipped_text) -> (embedder_ref_or_id, dim, float32_vec_bytes)
_DIRECT_EMBED_CACHE: OrderedDict[tuple[str, str], tuple[Any, int, bytes]] = OrderedDict()


def query_targets_assistant(query: str) -> bool:
    """Return True if the query explicitly recalls a prior assistant response/recommendation."""
    if _ASSISTANT_RECALL_RE.search(query or ""):
        return True
    return bool(
        _SHARED_RECALL_RE.search(query or "")
        and not _SELF_RECALL_RE.search(query)
        and not _ADVICE_RE.search(query)
    )


def conversation_turn_bonus(
    query: str,
    actor: str,
    text: str,
    *,
    recorded_ms: int = 0,
    window: TemporalWindow | None = None,
) -> float:
    """Soft authority prior for recall, requests for advice and dated personal events."""
    bonus = 0.0
    if recorded_ms > 0 and window is not None and window.specificity == "point":
        proximity = turn_time_proximity(text, recorded_ms, window)
        if proximity > 0.2:
            bonus += 0.34 * proximity
    role = actor.casefold()
    if query_targets_assistant(query):
        # A shared discussion may have started with a user-supplied source.
        # Reserve the strong authority prior for explicit attribution.
        if role == "assistant":
            bonus += 0.40 if _ASSISTANT_RECALL_RE.search(query) else 0.14
        return bonus
    if role not in ("self", "user"):
        return bonus
    if _ADVICE_RE.search(query):
        return bonus + 0.28 + (0.20 if _PREFERENCE_RE.search(text) else 0.0)
    if _QUANTITY_QUESTION_RE.search(query):
        bonus += 0.08
    # Require the requested unit. A timestamp in the session header or an
    # unrelated number in a turn is not evidence for an amount.
    if any(intent.search(query) and value.search(text) for intent, value in _VALUE_PATTERNS):
        bonus += 0.10
    if _TIME_QUESTION_RE.search(query):
        return bonus + 0.24 + (0.10 if relative_date_phrases(text) else 0.0)
    return bonus + 0.16


def recall_passage(query: str, text: str, previous: str) -> str:
    """Keep a bounded answer passage and its prompt, even for non-question instructions."""
    from .blob_store import extract_query_centered_snippet

    excerpt, _ = extract_query_centered_snippet(text, query, max_chars=850)
    if previous:
        excerpt += f"\n[In reply to] {previous[:180]}"
    return excerpt


def dialogue_evidence_bonus(
    query: str, text: str, *, has_attachment: bool = False, open_inference: bool = False
) -> float:
    """Favor factual answers over conversational echoes without rewarding every pronoun."""
    timed = bool(_TIME_QUESTION_RE.search(query))
    text = text.strip()
    statements = " ".join(
        s for s in re.split(r"(?<=[.!?])\s+|(?<=[。！？])", text) if not s.endswith(("?", "？"))
    )
    firsthand = bool(_FIRST_HAND_RE.search(statements))
    if not (timed or open_inference):
        # A photograph need not answer a question about the surrounding discussion.
        if has_attachment:
            return 0.02 if _VISUAL_QUESTION_RE.search(query) else 0.0
        if firsthand or _SPEECH_ACT_RE.search(query):
            return 0.0
        if text.endswith(("?", "？")) or (_REACTION_RE.search(text) and len(text) <= 160):
            return -0.08
        return 0.0

    # Dated experiences and open-ended inferences benefit from personal context.
    score = 0.06 if has_attachment else 0.0
    if firsthand and (len(statements.split()) >= 4 or _CJK_RE.search(statements)):
        score += 0.10
    if timed and relative_date_phrases(statements):
        score += 0.12
    return score


def select_rerank_model(query: str, override: str | None = None) -> str:
    """Choose the best local ONNX Cross-Encoder: multilingual int8 for CJK, MiniLM-L-12 for Latin."""
    if override:
        return override
    if _CJK_RE.search(query or ""):
        return MULTILINGUAL_RERANK_MODEL
    return DEFAULT_RERANK_MODEL


def semantic_available() -> bool:
    """Return True if optional local semantic dependencies (`fastembed` + `numpy`) are installed."""
    try:
        import fastembed  # noqa: F401
        import numpy  # noqa: F401

        return True
    except Exception:
        return False


def reranker_available() -> bool:
    """Return True if local ONNX `TextCrossEncoder` reranker is available."""
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder  # noqa: F401

        return True
    except Exception:
        return False


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def get_embedder(model_name: str = DEFAULT_EMBED_MODEL, *, download: bool = False) -> Any:
    """Use the local model cache during normal reads, search and background indexing."""
    cached = _MODEL_CACHE.get(model_name)
    if cached is not None:
        return cached
    with _MODEL_CACHE_LOCK:
        cached = _MODEL_CACHE.get(model_name)
        if cached is None:
            from fastembed import TextEmbedding

            cached = TextEmbedding(model_name=model_name, local_files_only=not download)
            _MODEL_CACHE[model_name] = cached
        return cached


def get_reranker(model_name: str = DEFAULT_RERANK_MODEL, *, download: bool = False) -> Any:
    """Lazily load and cache a local ONNX `fastembed.TextCrossEncoder` model."""
    if model_name not in _RERANKER_CACHE:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        _RERANKER_CACHE[model_name] = TextCrossEncoder(model_name=model_name, local_files_only=not download)
    return _RERANKER_CACHE[model_name]


def rerank_candidates(
    query: str,
    candidates: list[tuple[str, str]],
    *,
    model_name: str = DEFAULT_RERANK_MODEL,
    max_chars: int = 1200,
) -> list[tuple[str, float]]:
    """Score `(item_id, text)` candidates with a local ONNX Cross-Encoder, sorted descending."""
    if not candidates or not query.strip() or not reranker_available():
        return []
    reranker = get_reranker(model_name)
    docs = [txt[:max_chars] for _, txt in candidates]
    # Limit padding from long answers. Restore input order before sorting to
    # preserve the original stable tie-break, including for duplicate passages.
    order = sorted(range(len(docs)), key=lambda i: len(docs[i]))
    scores = [0.0] * len(docs)
    logits = reranker.rerank(query.strip(), [docs[i] for i in order], batch_size=8)
    for i, logit in zip(order, logits, strict=True):
        scores[i] = float(logit)
    paired = [(candidates[i][0], scores[i]) for i in range(len(candidates))]
    paired.sort(key=lambda kv: kv[1], reverse=True)
    return paired


DEFAULT_EMBED_CACHE_RAM_MAX_ENTRIES = 4096


def _guard_and_chmod_sqlite_file(path: Path, *, create: bool) -> None:
    """Refuse symlink/non-regular SQLite files and enforce private `0o600` mode."""
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    if create:
        flags = os.O_RDWR | os.O_CREAT | o_nofollow | o_nonblock | o_cloexec
        fd = os.open(path, flags, 0o600)
    else:
        try:
            lst = path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(lst.st_mode):
            raise OSError(errno.ELOOP, f"Refusing symlinked embed cache sidecar: {path}")
        if not stat.S_ISREG(lst.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular embed cache sidecar: {path}")
        flags = os.O_RDONLY | o_nofollow | o_nonblock | o_cloexec
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular embed cache file: {path}")
        if hasattr(os, "fchmod") and stat.S_IMODE(st.st_mode) != 0o600:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


class PersistentEmbedCache:
    """Content-addressed SQLite cache (`(model, text_hash) -> float32 bytes`) for fast re-runs."""

    def __init__(self, cache_path: Path, *, max_ram_entries: int = DEFAULT_EMBED_CACHE_RAM_MAX_ENTRIES):
        self.cache_path = Path(cache_path).expanduser()
        self._max_ram_entries = max(1, int(max_ram_entries))
        self.cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._conn: sqlite3.Connection | None = self._open_conn()
        self._ram: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._dim: dict[str, int] = {}

    def _open_conn(self) -> sqlite3.Connection:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _guard_and_chmod_sqlite_file(self.cache_path, create=True)
        wal_path = Path(f"{self.cache_path}-wal")
        shm_path = Path(f"{self.cache_path}-shm")
        _guard_and_chmod_sqlite_file(wal_path, create=False)
        _guard_and_chmod_sqlite_file(shm_path, create=False)

        conn = sqlite3.connect(str(self.cache_path), timeout=20, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS embed_cache (
                       model TEXT NOT NULL,
                       text_hash TEXT NOT NULL,
                       dim INTEGER NOT NULL,
                       vec_blob BLOB NOT NULL,
                       PRIMARY KEY(model, text_hash)
                   )"""
            )
            _guard_and_chmod_sqlite_file(wal_path, create=False)
            _guard_and_chmod_sqlite_file(shm_path, create=False)
        except BaseException:
            conn.close()
            raise
        return conn

    def _ram_get(self, key: tuple[str, str]) -> bytes | None:
        blob = self._ram.get(key)
        if blob is not None:
            self._ram.move_to_end(key)
        return blob

    def _ram_put(self, key: tuple[str, str], blob: bytes) -> None:
        self._ram[key] = blob
        self._ram.move_to_end(key)
        while len(self._ram) > self._max_ram_entries:
            self._ram.popitem(last=False)

    def close(self) -> None:
        if getattr(self, "_conn", None) is not None:
            self._conn.close()
            self._conn = None

    def embed_texts(
        self,
        texts: list[str],
        *,
        model_name: str = DEFAULT_EMBED_MODEL,
        batch_size: int = 64,
    ) -> Any:
        """Return an L2-normalized `(len(texts), dim)` float32 numpy array."""
        import numpy as np

        if not texts:
            return np.zeros((0, 0), dtype=np.float32)

        hashes = [text_sha256(t) for t in texts]
        uniq_hashes = list(dict.fromkeys(hashes))
        found: dict[str, bytes] = {}
        dim = self._dim.get(model_name, 0)

        need_db: list[str] = []
        for th in uniq_hashes:
            cached = self._ram_get((model_name, th))
            if cached is not None:
                found[th] = cached
            else:
                need_db.append(th)

        conn = self._conn
        if conn is None:
            conn = self._open_conn()
            self._conn = conn

        if need_db:
            for start in range(0, len(need_db), 400):
                chunk = need_db[start : start + 400]
                ph = ",".join("?" for _ in chunk)
                for th, d, blob in conn.execute(
                    f"SELECT text_hash, dim, vec_blob FROM embed_cache WHERE model=? AND text_hash IN ({ph})",
                    [model_name, *chunk],
                ).fetchall():
                    found[th] = blob
                    self._ram_put((model_name, th), blob)
                    dim = int(d)
                    self._dim[model_name] = dim

        missing_pairs: list[tuple[str, str]] = []
        seen_missing: set[str] = set()
        for t, th in zip(texts, hashes, strict=False):
            if th not in found and th not in seen_missing:
                seen_missing.add(th)
                missing_pairs.append((th, t[:2000]))

        if missing_pairs:
            embedder = get_embedder(model_name)
            vecs = list(
                embedder.embed([t for _, t in missing_pairs], batch_size=batch_size)
            )
            to_insert: list[tuple[str, str, int, bytes]] = []
            for (th, _), raw_v in zip(missing_pairs, vecs, strict=False):
                arr = np.asarray(raw_v, dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                if norm > 0:
                    arr = arr / norm
                blob = arr.tobytes()
                found[th] = blob
                dim = int(arr.shape[0])
                self._dim[model_name] = dim
                to_insert.append((model_name, th, dim, blob))
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany(
                    "INSERT OR IGNORE INTO embed_cache(model, text_hash, dim, vec_blob) VALUES (?, ?, ?, ?)",
                    to_insert,
                )
                conn.commit()
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
                raise
            for _, th, _, blob in to_insert:
                self._ram_put((model_name, th), blob)

        mat = np.empty((len(texts), dim), dtype=np.float32)
        for i, th in enumerate(hashes):
            mat[i] = np.frombuffer(found[th], dtype=np.float32)
        return mat


def clear_direct_embed_cache() -> None:
    """Clear the bounded in-memory query LRU cache used by `embed_texts_direct`."""
    with _DIRECT_EMBED_CACHE_LOCK:
        _DIRECT_EMBED_CACHE.clear()


def _embedder_identity_token(embedder: Any) -> Any:
    try:
        return weakref.ref(embedder)
    except TypeError:
        return id(embedder)


def _matches_embedder_token(token: Any, embedder: Any) -> bool:
    if isinstance(token, weakref.ReferenceType):
        return token() is embedder
    return token == id(embedder)


def embed_texts_direct(
    texts: list[str],
    *,
    model_name: str = DEFAULT_EMBED_MODEL,
    batch_size: int = 64,
) -> Any:
    """Encode texts directly into L2-normalized float32 vectors with a bounded short-query RAM LRU."""
    import numpy as np

    if not texts:
        return np.zeros((0, 0), dtype=np.float32)

    embedder = get_embedder(model_name)
    clipped = [t[:2000] for t in texts]

    # Bulk indexing batches bypass the compact short-query LRU so they never evict hot recall queries.
    if len(clipped) > _DIRECT_EMBED_CACHE_MAX_BATCH:
        vecs = list(embedder.embed(clipped, batch_size=batch_size))
        mat = np.asarray(vecs, dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return mat / norms

    cached_rows: dict[int, tuple[int, bytes]] = {}
    missing_order: list[str] = []
    missing_seen: set[str] = set()
    dim = 0

    with _DIRECT_EMBED_CACHE_LOCK:
        for idx, txt in enumerate(clipped):
            if len(txt) <= _DIRECT_EMBED_CACHE_MAX_CHARS:
                key = (model_name, txt)
                hit = _DIRECT_EMBED_CACHE.get(key)
                if hit is not None and _matches_embedder_token(hit[0], embedder):
                    _DIRECT_EMBED_CACHE.move_to_end(key)
                    cached_rows[idx] = (hit[1], hit[2])
                    if dim == 0:
                        dim = hit[1]
                    continue
            if txt not in missing_seen:
                missing_seen.add(txt)
                missing_order.append(txt)

    computed: dict[str, bytes] = {}
    if missing_order:
        vecs = list(embedder.embed(missing_order, batch_size=batch_size))
        mat = np.asarray(vecs, dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        normed = np.asarray(mat / norms, dtype=np.float32)
        if dim == 0 and normed.ndim == 2:
            dim = int(normed.shape[1])
        emb_tok = _embedder_identity_token(embedder)
        to_cache: list[tuple[tuple[str, str], tuple[Any, int, bytes]]] = []
        for i, txt in enumerate(missing_order):
            row_vec = np.ascontiguousarray(normed[i], dtype=np.float32)
            vec_bytes = row_vec.tobytes()
            computed[txt] = vec_bytes
            if len(txt) <= _DIRECT_EMBED_CACHE_MAX_CHARS:
                to_cache.append(((model_name, txt), (emb_tok, int(row_vec.shape[0]), vec_bytes)))
        if to_cache:
            with _DIRECT_EMBED_CACHE_LOCK:
                for key, val in to_cache:
                    _DIRECT_EMBED_CACHE[key] = val
                    _DIRECT_EMBED_CACHE.move_to_end(key)
                while len(_DIRECT_EMBED_CACHE) > _DIRECT_EMBED_CACHE_MAX_ENTRIES:
                    _DIRECT_EMBED_CACHE.popitem(last=False)

    # Always allocate a fresh writable float32 array so callers can never mutate cached vectors.
    out = np.empty((len(clipped), dim), dtype=np.float32)
    for idx, txt in enumerate(clipped):
        hit_pair = cached_rows.get(idx)
        vec_bytes = hit_pair[1] if hit_pair is not None else computed[txt]
        out[idx] = np.frombuffer(vec_bytes, dtype=np.float32)
    return out


def cosine_top_k(
    query_vec: Any,
    item_ids: list[str],
    matrix: Any,
    *,
    top_k: int = 20,
    min_score: float = 0.22,
) -> list[tuple[str, float]]:
    """Fast vectorized cosine similarity ranking over L2-normalized float32 rows."""
    import numpy as np

    if not item_ids or matrix.size == 0:
        return []
    scores = matrix @ query_vec
    k = min(top_k, len(item_ids))
    if k <= 0:
        return []
    if k < len(item_ids):
        top_idx = np.argpartition(scores, -k)[-k:]
        top_idx = top_idx[np.argsort(scores[top_idx])[::-1]]
    else:
        top_idx = np.argsort(scores)[::-1]
    out: list[tuple[str, float]] = []
    for idx in top_idx:
        sc = float(scores[idx])
        if sc >= min_score:
            out.append((item_ids[int(idx)], sc))
    return out


def rrf_fuse_lists(
    ranked_lists: list[tuple[list[str], float]],
    *,
    k: float = 20.0,
) -> list[str]:
    """Reciprocal Rank Fusion across weighted ranked ID lists."""
    scores: dict[str, float] = {}
    for ids, weight in ranked_lists:
        for rank, item_id in enumerate(ids):
            scores[item_id] = scores.get(item_id, 0.0) + weight / (k + rank + 1)
    return [item_id for item_id, _ in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)]


def calibrate_rerank_blend(
    rrf_order: list[str],
    ce_scored_pairs: list[tuple[str, float]],
    *,
    extra_bonuses: dict[str, float] | None = None,
    high_ce_weight: float = 0.78,
    low_ce_weight: float = 0.42,
    rrf_k: float = 15.0,
) -> list[tuple[str, float]]:
    """Confidence-adaptive calibrated fusion of Stage-1 RRF order and Cross-Encoder logits.

    Preserves the Cross-Encoder's actual confidence margin (via temperature-scaled sigmoid +
    min-max normalization) instead of discarding logit magnitudes in rank-only RRF, while
    smoothly shifting weight back toward Stage-1 Dense/BM25 RRF when all CE logits are low
    (e.g. abstract zero-overlap preference queries).
    """
    if not ce_scored_pairs:
        return [(cid, 1.0 / (rrf_k + idx + 1)) for idx, cid in enumerate(rrf_order)]

    rrf_raw: dict[str, float] = {}
    for idx, cid in enumerate(rrf_order):
        if cid not in rrf_raw:
            rrf_raw[cid] = 1.0 / (rrf_k + idx + 1)
    max_rrf = max(rrf_raw.values()) if rrf_raw else 1.0

    logits = [sc for _, sc in ce_scored_pairs]
    max_l = max(logits)
    min_l = min(logits)
    span_l = max(1e-6, max_l - min_l)

    # Smooth confidence gate based on top Cross-Encoder logit:
    # max_logit <= -6.0 -> low_ce_weight; max_logit >= +1.0 -> high_ce_weight
    conf = max(0.0, min(1.0, (max_l + 6.0) / 7.0))
    alpha = low_ce_weight + conf * (high_ce_weight - low_ce_weight)

    ce_norm: dict[str, float] = {}
    for cid, sc in ce_scored_pairs:
        sig = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, sc / 2.0))))
        mm = (sc - min_l) / span_l
        ce_norm[cid] = 0.55 * sig + 0.45 * mm

    all_ids = list(dict.fromkeys([cid for cid, _ in ce_scored_pairs] + rrf_order))
    bonuses = extra_bonuses or {}
    blended: list[tuple[str, float]] = []
    for cid in all_ids:
        r_n = rrf_raw.get(cid, 0.0) / max_rrf
        c_n = ce_norm.get(cid, 0.0)
        blended.append((cid, alpha * c_n + (1.0 - alpha) * r_n + bonuses.get(cid, 0.0)))
    blended.sort(key=lambda kv: kv[1], reverse=True)
    return blended
