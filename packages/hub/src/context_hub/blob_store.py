"""L0.5 Content-Addressed Artifact Blob Store & Semantic Text Chunker.

Large verbatim payloads (full webpage Markdown, long audio transcripts, multi-turn AI chat
messages) are stored as immutable SHA-256 content-addressed files under `<data_dir>/blobs/`
so SQLite stays fast and compact while preserving 100% verbatim provenance and full-text
searchability across all chunks.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import unicodedata
from pathlib import Path

from .tokenizer import (
    _CJK_RUN,
    _EN_STOPWORDS,
    _WORD_RUN,
    _ZH_SINGLE_CHAR_STOPWORDS,
    _ZH_STOPWORDS,
)

INLINE_BODY_LIMIT = 4096
FTS_CHUNK_SIZE = 1200
FTS_CHUNK_OVERLAP = 160
MAX_FTS_CHUNKS_PER_EVENT = 48
MAX_BLOB_FTS_CHUNKS = 512


def chunk_text_with_offsets(
    text: str,
    *,
    chunk_size: int = FTS_CHUNK_SIZE,
    overlap: int = FTS_CHUNK_OVERLAP,
    max_chunks: int = MAX_BLOB_FTS_CHUNKS,
) -> list[tuple[int, str]]:
    """Split large text into overlapping `(char_offset, chunk_text)` pairs on natural boundaries.

    Every returned `(offset, piece)` satisfies `text.startswith(piece, offset)` so search hits
    map directly back to byte/char pagination offsets in `BlobStore.get_text`.
    """
    stripped_left = len(text) - len(text.lstrip())
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [(stripped_left, cleaned)]

    chunks: list[tuple[int, str]] = []
    start = 0
    total = len(cleaned)
    while start < total and len(chunks) < max_chunks:
        end = min(total, start + chunk_size)
        if end < total:
            # Prefer splitting on double newline, then single newline, then whitespace
            split_at = cleaned.rfind("\n\n", start + chunk_size // 2, end)
            if split_at == -1:
                split_at = cleaned.rfind("\n", start + chunk_size // 2, end)
            if split_at == -1:
                split_at = cleaned.rfind(" ", start + chunk_size // 2, end)
            if split_at > start:
                end = split_at
        raw_piece = cleaned[start:end]
        leading_ws = len(raw_piece) - len(raw_piece.lstrip())
        piece = raw_piece.strip()
        if piece:
            chunks.append((stripped_left + start + leading_ws, piece))
        if end >= total:
            break
        next_start = max(start + 1, end - overlap)
        start = next_start
    return chunks


def chunk_text(
    text: str,
    *,
    chunk_size: int = FTS_CHUNK_SIZE,
    overlap: int = FTS_CHUNK_OVERLAP,
    max_chunks: int = MAX_FTS_CHUNKS_PER_EVENT,
) -> list[str]:
    """Split large text into overlapping chunks along natural paragraph/line boundaries."""
    return [
        piece
        for _, piece in chunk_text_with_offsets(
            text,
            chunk_size=chunk_size,
            overlap=overlap,
            max_chunks=max_chunks,
        )
    ]


def _extract_snippet_terms(query: str) -> list[tuple[str, float]]:
    """Extract salient Latin/CJK terms with weights for query-centered snippet selection."""
    norm = unicodedata.normalize("NFKC", query or "").strip()
    if not norm:
        return []
    weights: dict[str, float] = {}

    def _add(term: str, w: float) -> None:
        key = term.casefold()
        if not key:
            return
        if w > weights.get(key, 0.0):
            weights[key] = w

    norm_cf = norm.casefold()
    latin_found: list[str] = []
    for m in _WORD_RUN.finditer(norm_cf):
        word = m.group(0).strip(".-_")
        if not word or word in _EN_STOPWORDS:
            continue
        if len(word) == 1 and not word.isdigit():
            continue
        latin_found.append(word)
        w = 2.6 if (len(word) >= 3 or any(c.isdigit() for c in word)) else 2.0
        _add(word, w)
        if any(sep in word for sep in (".", "-", "_")):
            for sub in re.split(r"[._-]+", word):
                if len(sub) >= 2 and sub not in _EN_STOPWORDS:
                    _add(sub, 1.8)

    cjk_runs = [m.group(0) for m in _CJK_RUN.finditer(norm)]
    for run in cjk_runs:
        if (
            run in _ZH_STOPWORDS
            or (len(run) == 1 and run in _ZH_SINGLE_CHAR_STOPWORDS)
        ) and (latin_found or len(cjk_runs) > 1):
            continue
        if len(run) == 1:
            _add(run, 1.0)
        elif len(run) <= 4:
            _add(run, 2.2)
            if len(run) >= 3:
                for i in range(len(run) - 1):
                    bg = run[i : i + 2]
                    if bg not in _ZH_STOPWORDS:
                        _add(bg, 1.4)
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg not in _ZH_STOPWORDS:
                    _add(bg, 1.6)

    ranked = sorted(weights.items(), key=lambda kv: (kv[1], len(kv[0])), reverse=True)
    return ranked[:32]


def _preamble_offsets(text: str) -> tuple[int, int]:
    """Detect optional YAML frontmatter and leading Markdown `# title / > meta` preamble."""
    fm_end = 0
    if text.startswith("---\n") or text.startswith("---\r\n"):
        close_idx = text.find("\n---", 4)
        if 0 < close_idx <= 2000:
            nl = text.find("\n", close_idx + 4)
            fm_end = nl + 1 if nl != -1 else close_idx + 4

    header_end = fm_end
    pos = fm_end
    limit = min(len(text), fm_end + 600)
    saw_meta = False
    while pos < limit:
        nl = text.find("\n", pos)
        line_end = nl if nl != -1 else len(text)
        line = text[pos:line_end].strip()
        if not line:
            pos = line_end + 1
            if saw_meta:
                header_end = pos
            continue
        if line.startswith("#") and not saw_meta:
            pos = line_end + 1
            header_end = pos
            continue
        if line.startswith(">"):
            saw_meta = True
            pos = line_end + 1
            header_end = pos
            continue
        break
    return fm_end, header_end


def _snap_window(
    text: str,
    cluster_start: int,
    cluster_end: int,
    max_chars: int,
) -> tuple[str, int]:
    """Center a `<= max_chars` slice around `[cluster_start, cluster_end]` on clean boundaries."""
    total = len(text)
    if total <= max_chars:
        return text, 0

    center = (cluster_start + cluster_end) // 2
    win_start = max(0, center - max_chars // 2)
    win_end = min(total, win_start + max_chars)
    if win_end - win_start < max_chars:
        win_start = max(0, win_end - max_chars)

    if cluster_start < win_start:
        win_start = cluster_start
        win_end = min(total, win_start + max_chars)
    if cluster_end > win_end:
        win_end = min(total, cluster_end)
        win_start = max(0, win_end - max_chars)

    # Snap start forward ONLY to avoid splitting a line break or cutting mid-ASCII-word
    if win_start > 0 and win_start < cluster_start:
        max_fwd = min(cluster_start, win_start + 24)
        nl = text.find("\n", win_start, max_fwd)
        if nl != -1 and nl + 1 <= cluster_start and (nl + 1 - win_start) <= 16:
            win_start = nl + 1
        elif (
            text[win_start - 1].isascii()
            and text[win_start - 1].isalnum()
            and text[win_start].isascii()
            and text[win_start].isalnum()
        ):
            for idx in range(win_start, min(cluster_start, win_start + 16)):
                if not (text[idx].isascii() and text[idx].isalnum()):
                    if idx + 1 <= cluster_start:
                        win_start = idx + 1
                    break

    # Snap end backward cleanly if room remains after cluster_end
    win_end = min(total, win_start + max_chars)
    if win_end < total and win_end > cluster_end:
        min_back = max(cluster_end, win_end - 24)
        nl = text.rfind("\n", min_back, win_end)
        if nl != -1 and nl >= cluster_end:
            win_end = nl
        else:
            for idx in range(win_end - 1, min_back - 1, -1):
                if text[idx] in " \t。！？；：.!?;" and idx >= cluster_end:
                    win_end = idx + 1
                    break

    raw_slice = text[win_start:win_end]
    lead_trim = len(raw_slice) - len(raw_slice.lstrip())
    win_start += lead_trim
    snippet = raw_slice.strip()
    if len(snippet) > max_chars:
        snippet = snippet[:max_chars].rstrip()
    return snippet, win_start


def extract_query_centered_snippet(
    text: str,
    query: str,
    *,
    chunk_offset: int | None = None,
    chunk_len: int | None = None,
    max_chars: int = 320,
) -> tuple[str, int]:
    """Extract a `<= max_chars` query-centered verbatim excerpt and its 0-based char offset.

    When `chunk_offset` is supplied (from `raw_chunks_fts`), prioritizes centering inside that
    winning chunk; otherwise scans `text` for the densest multi-term match window while softly
    preferring body sections over leading YAML/header boilerplate.
    """
    if not text:
        return "", 0
    if len(text) <= max_chars:
        return text, 0

    terms = _extract_snippet_terms(query)
    if not terms:
        if chunk_offset is not None and 0 < chunk_offset < len(text):
            return _snap_window(text, chunk_offset, min(len(text), chunk_offset + 40), max_chars)
        return text[:max_chars], 0

    fm_end, header_end = _preamble_offsets(text)

    def _best_in_region(r_start: int, r_end: int) -> tuple[int, int, float, float] | None:
        region = text[r_start:r_end]
        if not region:
            return None
        matches: list[tuple[int, int, int, float, float]] = []
        for tidx, (term, base_w) in enumerate(terms):
            pat = re.compile(re.escape(term), re.IGNORECASE)
            for count, m in enumerate(pat.finditer(region)):
                if count >= 64:
                    break
                abs_s = r_start + m.start()
                abs_e = r_start + m.end()
                if abs_s < fm_end:
                    reg_mult = 0.20
                elif abs_s < header_end:
                    reg_mult = 0.45
                else:
                    reg_mult = 1.0
                eff_w = base_w * reg_mult
                matches.append((abs_s, abs_e, tidx, eff_w, reg_mult))
        if not matches:
            return None
        matches.sort(key=lambda item: (item[0], -item[3]))

        best_score = -1.0
        best_distinct = 0.0
        best_span = (matches[0][0], matches[0][1])
        best_in_body = False
        span_budget = max(40, max_chars - 32)
        n = len(matches)
        for i in range(n):
            c_start = matches[i][0]
            c_end = matches[i][1]
            term_counts: dict[int, int] = {matches[i][2]: 1}
            term_max_mult: dict[int, float] = {matches[i][2]: matches[i][4]}
            weight_sum = matches[i][3]
            j = i + 1
            while j < n and (matches[j][1] - c_start) <= span_budget:
                tid = matches[j][2]
                prev_cnt = term_counts.get(tid, 0)
                term_counts[tid] = prev_cnt + 1
                prev_mult = term_max_mult.get(tid, 0.0)
                if matches[j][4] > prev_mult:
                    term_max_mult[tid] = matches[j][4]
                # Sublinear TF: prevent repeating one word in URLs/tags from beating multi-concept prose
                if prev_cnt == 0:
                    weight_sum += matches[j][3]
                elif prev_cnt == 1:
                    weight_sum += matches[j][3] * 0.20
                c_end = max(c_end, matches[j][1])
                j += 1
            in_body = c_end > header_end
            eff_distinct = sum(term_max_mult.values())
            score = eff_distinct * 5.0 + weight_sum
            if (score > best_score + 1e-6) or (
                abs(score - best_score) <= 1e-6 and in_body and not best_in_body
            ):
                best_score = score
                best_distinct = eff_distinct
                best_span = (c_start, c_end)
                best_in_body = in_body
        return best_span[0], best_span[1], best_distinct, best_score

    best_chunk: tuple[int, int, float, float] | None = None
    if chunk_offset is not None and 0 <= chunk_offset < len(text):
        c_start = max(0, chunk_offset - 80)
        c_end = min(len(text), chunk_offset + (chunk_len or FTS_CHUNK_SIZE) + 80)
        best_chunk = _best_in_region(c_start, c_end)

    best_global = _best_in_region(0, len(text))

    best = best_chunk
    if best is None or (
        best_global is not None
        and (
            best_global[2] > best[2] + 1e-6
            or (abs(best_global[2] - best[2]) <= 1e-6 and best_global[3] > best[3] + 1.0)
        )
    ):
        best = best_global

    if best is not None:
        return _snap_window(text, best[0], best[1], max_chars)

    if chunk_offset is not None and 0 < chunk_offset < len(text):
        return _snap_window(text, chunk_offset, min(len(text), chunk_offset + 40), max_chars)
    return text[:max_chars], 0


class BlobStore:
    """Content-addressed UTF-8 text blob store under `<data_dir>/blobs/`."""

    def __init__(self, root: Path, *, create: bool = True):
        self.root = Path(root)
        if create:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path_for(self, digest: str) -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("Invalid blob sha256 digest.")
        return self.root / digest[:2] / f"{digest}.txt"

    def _assert_safe_path(self, dest: Path) -> None:
        if self.root.is_symlink():
            raise ValueError(f"Symlinked blob store root is forbidden: {self.root}")
        if dest.parent.is_symlink():
            raise ValueError(f"Symlinked blob bucket directory is forbidden: {dest.parent}")
        if dest.is_symlink():
            raise ValueError(f"Symlinked blob file is forbidden: {dest}")

    def put_text(self, text: str) -> tuple[str, int]:
        """Atomically persist UTF-8 text by SHA-256 and return `(sha256, char_len)`."""
        encoded = text.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        dest = self._path_for(digest)
        self._assert_safe_path(dest)
        if dest.is_file():
            try:
                if (
                    dest.stat().st_size == len(encoded)
                    and hashlib.sha256(dest.read_bytes()).hexdigest() == digest
                ):
                    return digest, len(text)
            except OSError:
                pass
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(
            dir=dest.parent, mode="wb", delete=False, prefix=".blob-"
        ) as tmp:
            tmp_path = Path(tmp.name)
            try:
                tmp.write(encoded)
                tmp.flush()
                os.fsync(tmp.fileno())
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dest)
        return digest, len(text)

    def has_blob(self, digest: str) -> bool:
        try:
            dest = self._path_for(digest)
            if self.root.is_symlink() or dest.parent.is_symlink() or dest.is_symlink():
                return False
            return dest.is_file()
        except ValueError:
            return False

    def verify_blob_text(self, digest: str) -> str | None:
        """Return verified UTF-8 text iff blob is a non-symlink regular file matching its SHA-256."""
        try:
            dest = self._path_for(digest)
            self._assert_safe_path(dest)
            if not dest.is_file():
                return None
            raw = dest.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                return None
            return raw.decode("utf-8")
        except (ValueError, OSError, UnicodeDecodeError):
            return None

    def get_text(
        self,
        digest: str,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> dict[str, object]:
        """Read full or paginated UTF-8 text from the content-addressed blob store."""
        path = self._path_for(digest)
        self._assert_safe_path(path)
        if not path.is_file():
            raise FileNotFoundError(f"Blob not found: {digest}")
        # Preserve original CRLF and lone CR code points. Universal newline
        # translation invalidates both the content digest and FTS offsets.
        with path.open(encoding="utf-8", newline="") as fh:
            full = fh.read()
        total = len(full)
        start = max(0, min(offset, total))
        if limit is None or limit <= 0:
            slice_text = full[start:]
            end = total
        else:
            end = min(total, start + limit)
            slice_text = full[start:end]
        return {
            "sha256": digest,
            "text": slice_text,
            "offset": start,
            "returned_chars": len(slice_text),
            "total_chars": total,
            "has_more": end < total,
            "next_offset": end if end < total else None,
        }

    def stats(self) -> dict[str, int]:
        count = 0
        total_bytes = 0
        for p in self.root.glob("*/*.txt"):
            if p.is_file():
                count += 1
                total_bytes += p.stat().st_size
        return {"blob_count": count, "blob_bytes": total_bytes}
