"""L0.5 Content-Addressed Artifact Blob Store & Semantic Text Chunker.

Large verbatim payloads (full webpage Markdown, long audio transcripts, multi-turn AI chat
messages) are stored as immutable SHA-256 content-addressed files under `<data_dir>/blobs/`
so SQLite stays fast and compact while preserving 100% verbatim provenance and full-text
searchability across all chunks.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import secrets
import stat
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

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
# Adapt the window width only for documents that exhaust the natural splits.
# Preserve the row budget and bound tokenizer work separately from blob storage.
MAX_ADAPTIVE_FTS_CHARS = 2 * 1024 * 1024
MAX_BLOB_BYTES = 32 * 1024 * 1024  # 32 MiB hard cap on blob read/verify/write
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")
_DARWIN_SYSTEM_SYMLINK_DIRS: frozenset[Path] = frozenset({Path("/tmp"), Path("/var"), Path("/etc")})


def _is_valid_sha256_hex(digest: str) -> bool:
    return isinstance(digest, str) and len(digest) == 64 and all(c in _HEX_CHARS for c in digest)


def _is_os_root_symlink(path: Path) -> bool:
    return sys.platform == "darwin" and path in _DARWIN_SYSTEM_SYMLINK_DIRS


def _chmod_dir_0700(directory: Path) -> None:
    """Tighten a directory's permissions to 0o700 without following symlinks."""
    if os.name != "posix":
        return
    dir_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
    try:
        dfd = os.open(str(directory), dir_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Symlinked blob directory is forbidden: {directory}") from exc
        if exc.errno == errno.ENOTDIR:
            raise ValueError(f"Non-directory blob path is forbidden: {directory}") from exc
        raise
    try:
        fst = os.fstat(dfd)
        if not stat.S_ISDIR(fst.st_mode):
            raise ValueError(f"Non-directory blob path is forbidden: {directory}")
        if stat.S_IMODE(fst.st_mode) != 0o700:
            os.fchmod(dfd, 0o700)
    finally:
        os.close(dfd)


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
    if (chunk_size == FTS_CHUNK_SIZE and overlap == FTS_CHUNK_OVERLAP
            and max_chunks == MAX_BLOB_FTS_CHUNKS and end < total):
        # Keep the exact old offsets whenever they already cover the document.
        # Even adversarial newline placement cannot exhaust this second pass.
        limit = min(total, MAX_ADAPTIVE_FTS_CHARS)
        stride = (limit - overlap + max_chunks - 1) // max_chunks
        chunks.clear()
        for start in range(0, limit, stride):
            raw_piece = cleaned[start:min(start + stride + overlap, limit)]
            piece = raw_piece.strip()
            if piece:
                offset = stripped_left + start + len(raw_piece) - len(raw_piece.lstrip())
                chunks.append((offset, piece))
            if start + stride + overlap >= limit:
                break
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
            self._ensure_safe_dir(self.root)

    def _path_for(self, digest: str) -> Path:
        if not _is_valid_sha256_hex(digest):
            raise ValueError("Invalid blob sha256 digest.")
        return self.root / digest[:2] / f"{digest}.txt"

    def _assert_safe_parent_of_root(self) -> None:
        """Refuse symlinked immediate/nearest existing parent directory of `self.root`."""
        cur = self.root.parent
        while cur != cur.parent:
            if _is_os_root_symlink(cur):
                return
            try:
                st = cur.lstat()
            except FileNotFoundError:
                cur = cur.parent
                continue
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlinked blob store parent directory is forbidden: {cur}")
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"Non-directory blob store parent is forbidden: {cur}")
            return

    def _assert_safe_root(self, *, allow_missing: bool = False) -> bool:
        """Validate `self.root` (and nearest existing parent) are non-symlink directories.

        Returns True if `self.root` exists, False if missing and `allow_missing=True`.
        """
        self._assert_safe_parent_of_root()
        try:
            st = self.root.lstat()
        except FileNotFoundError:
            if allow_missing:
                return False
            raise
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Symlinked blob store root is forbidden: {self.root}")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Non-directory blob store root is forbidden: {self.root}")
        return True

    def _ensure_safe_dir(self, directory: Path) -> None:
        """Create/validate `self.root` and optional 2-hex bucket dir as real 0o700 directories."""
        self._assert_safe_parent_of_root()
        try:
            root_st = self.root.lstat()
        except FileNotFoundError:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            root_st = self.root.lstat()
        if stat.S_ISLNK(root_st.st_mode):
            raise ValueError(f"Symlinked blob store root is forbidden: {self.root}")
        if not stat.S_ISDIR(root_st.st_mode):
            raise ValueError(f"Non-directory blob store root is forbidden: {self.root}")
        _chmod_dir_0700(self.root)
        if directory == self.root:
            return
        try:
            rel = directory.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"Escaped blob bucket directory is forbidden: {directory}") from exc
        cur = self.root
        for part in rel.parts:
            cur = cur / part
            try:
                st = cur.lstat()
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(cur, 0o700)
                st = cur.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlinked blob bucket directory is forbidden: {cur}")
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"Non-directory blob bucket path is forbidden: {cur}")
            _chmod_dir_0700(cur)

    def _assert_safe_path(self, dest: Path) -> None:
        root_exists = self._assert_safe_root(allow_missing=True)
        if root_exists:
            try:
                pst = dest.parent.lstat()
            except FileNotFoundError:
                pst = None
            if pst is not None:
                if stat.S_ISLNK(pst.st_mode):
                    raise ValueError(f"Symlinked blob bucket directory is forbidden: {dest.parent}")
                if not stat.S_ISDIR(pst.st_mode):
                    raise ValueError(f"Non-directory blob bucket path is forbidden: {dest.parent}")
        if dest.is_symlink():
            raise ValueError(f"Symlinked blob file is forbidden: {dest}")

    def _read_blob_bytes_safe(self, dest: Path, *, max_bytes: int | None = None) -> bytes:
        """Open and read a blob file safely with O_NOFOLLOW | O_NONBLOCK, S_ISREG, and bounded max_bytes."""
        cap = MAX_BLOB_BYTES if max_bytes is None else max(1, int(max_bytes))
        self._assert_safe_path(dest)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(str(dest), flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"Symlinked blob file is forbidden: {dest}") from exc
            if exc.errno in (errno.EISDIR, errno.ENXIO):
                raise ValueError(f"Non-regular blob file is forbidden: {dest}") from exc
            raise
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise ValueError(f"Non-regular blob file is forbidden: {dest}")
            if fst.st_size > cap:
                raise ValueError(
                    f"Blob exceeds maximum allowed size ({fst.st_size} > {cap} bytes): {dest.name}"
                )
            fh = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        chunks: list[bytes] = []
        total_read = 0
        with fh:
            while True:
                to_read = min(65536, cap + 1 - total_read)
                chunk = fh.read(to_read)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > cap:
                    raise ValueError(
                        f"Blob exceeds maximum allowed size (> {cap} bytes): {dest.name}"
                    )
                chunks.append(chunk)
        return b"".join(chunks)

    def put_text(self, text: str) -> tuple[str, int]:
        """Atomically persist UTF-8 text by SHA-256 and return `(sha256, char_len)`."""
        encoded = text.encode("utf-8")
        if len(encoded) > MAX_BLOB_BYTES:
            raise ValueError(
                f"Blob payload exceeds maximum allowed size ({len(encoded)} > {MAX_BLOB_BYTES} bytes)"
            )
        digest = hashlib.sha256(encoded).hexdigest()
        dest = self._path_for(digest)
        self._ensure_safe_dir(dest.parent)

        # Deduplicate existing content-addressed file with zero TOCTOU via O_NOFOLLOW | O_NONBLOCK.
        read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        existing_fd = -1
        try:
            existing_fd = os.open(str(dest), read_flags)
        except FileNotFoundError:
            existing_fd = -1
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"Symlinked blob file is forbidden: {dest}") from exc
            if exc.errno in (errno.EISDIR, errno.ENXIO):
                raise ValueError(f"Non-regular blob file is forbidden: {dest}") from exc
            raise

        if existing_fd >= 0:
            try:
                fst = os.fstat(existing_fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ValueError(f"Non-regular blob file is forbidden: {dest}")
                if fst.st_size == len(encoded):
                    h = hashlib.sha256()
                    remaining = len(encoded) + 1
                    total = 0
                    while remaining > 0:
                        chunk = os.read(existing_fd, min(65536, remaining))
                        if not chunk:
                            break
                        total += len(chunk)
                        remaining -= len(chunk)
                        h.update(chunk)
                    if total == len(encoded) and h.hexdigest() == digest:
                        if os.name == "posix" and stat.S_IMODE(fst.st_mode) != 0o600:
                            with contextlib.suppress(OSError):
                                os.fchmod(existing_fd, 0o600)
                        # Refresh mtime on dedup hit so concurrent orphan GC (min_age_seconds)
                        # cannot reap a freshly re-referenced blob before SQLite commits.
                        with contextlib.suppress(OSError, TypeError):
                            os.utime(existing_fd, None)
                        return digest, len(text)
            finally:
                os.close(existing_fd)

        tmp_path: Path | None = None
        tmp_fd = -1
        create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        for _ in range(16):
            candidate = dest.parent / f".blob-{os.getpid()}-{secrets.token_hex(8)}.tmp"
            try:
                tmp_fd = os.open(str(candidate), create_flags, 0o600)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if tmp_fd < 0 or tmp_path is None:
            raise OSError(f"Failed to allocate unique temporary blob file in {dest.parent}")

        try:
            if os.name == "posix":
                os.fchmod(tmp_fd, 0o600)
            with os.fdopen(tmp_fd, "wb") as fh:
                tmp_fd = -1
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            self._assert_safe_path(dest)
            os.replace(tmp_path, dest)
        except BaseException:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise
        return digest, len(text)

    def has_blob(self, digest: str) -> bool:
        try:
            dest = self._path_for(digest)
            self._assert_safe_path(dest)
            st = dest.lstat()
            return stat.S_ISREG(st.st_mode)
        except (ValueError, OSError):
            return False

    def verify_blob_text(self, digest: str, *, max_bytes: int | None = None) -> str | None:
        """Return verified UTF-8 text iff blob is a non-symlink regular file matching its SHA-256."""
        try:
            dest = self._path_for(digest)
            raw = self._read_blob_bytes_safe(dest, max_bytes=max_bytes)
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
        max_bytes: int | None = None,
    ) -> dict[str, object]:
        """Read full or paginated UTF-8 text from the content-addressed blob store."""
        path = self._path_for(digest)
        try:
            raw = self._read_blob_bytes_safe(path, max_bytes=max_bytes)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"Blob not found: {digest}") from exc
        # Preserve original CRLF and lone CR code points cleanly via raw bytes decode.
        full = raw.decode("utf-8")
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

    def delete_blob(self, digest: str) -> bool:
        """Safely unlink one verified regular blob file by SHA-256, refusing symlinks/non-regular files."""
        dest = self._path_for(digest)
        self._assert_safe_path(dest)
        try:
            st = dest.lstat()
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Symlinked blob file is forbidden: {dest}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Non-regular blob file is forbidden: {dest}")
        try:
            os.unlink(dest)
        except FileNotFoundError:
            return False
        return True

    def gc_orphan_blobs(
        self,
        referenced_shas: set[str] | frozenset[str],
        *,
        min_age_seconds: float = 3600.0,
        max_delete: int = 2000,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Safely sweep stale unreferenced regular blobs under `blobs/` without following symlinks.

        Skips any blob referenced in `referenced_shas`, any file newer than `min_age_seconds`
        (preventing races with concurrent in-flight writes before DB commit), any symlink, and
        any non-regular or non-blob file. Respects `max_delete` and `dry_run=True`.
        """
        min_age = max(0.0, float(min_age_seconds))
        limit = max(0, int(max_delete))
        referenced = {
            s.strip().lower()
            for s in referenced_shas
            if isinstance(s, str) and s.strip()
        }

        scanned_files = 0
        scanned_bytes = 0
        referenced_kept = 0
        orphan_files = 0
        orphan_bytes = 0
        skipped_too_new = 0
        skipped_symlinks = 0
        skipped_non_regular = 0
        skipped_max_delete = 0
        deleted_files = 0
        deleted_bytes = 0
        would_delete_files = 0
        would_delete_bytes = 0

        if not self._assert_safe_root(allow_missing=True):
            return {
                "dry_run": bool(dry_run),
                "scanned_files": 0,
                "scanned_bytes": 0,
                "referenced_kept": 0,
                "orphan_files": 0,
                "orphan_bytes": 0,
                "skipped_too_new": 0,
                "skipped_symlinks": 0,
                "skipped_non_regular": 0,
                "skipped_max_delete": 0,
                "deleted_files": 0,
                "deleted_bytes": 0,
                "would_delete_files": 0,
                "would_delete_bytes": 0,
            }

        now = time.time()
        with os.scandir(self.root) as root_it:
            buckets = sorted(root_it, key=lambda e: e.name)

        for bucket in buckets:
            if bucket.is_symlink():
                skipped_symlinks += 1
                continue
            if not bucket.is_dir(follow_symlinks=False):
                continue
            bname = bucket.name
            if len(bname) != 2 or any(c not in _HEX_CHARS for c in bname):
                continue

            try:
                with os.scandir(bucket.path) as bucket_it:
                    entries = sorted(bucket_it, key=lambda e: e.name)
            except FileNotFoundError:
                continue

            for entry in entries:
                if entry.is_symlink():
                    skipped_symlinks += 1
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    skipped_non_regular += 1
                    continue
                name = entry.name
                if not name.endswith(".txt"):
                    continue
                sha = name[:-4]
                if not _is_valid_sha256_hex(sha) or sha[:2] != bname:
                    continue

                size = int(st.st_size)
                scanned_files += 1
                scanned_bytes += size

                if sha in referenced:
                    referenced_kept += 1
                    continue

                orphan_files += 1
                orphan_bytes += size

                age_seconds = now - float(st.st_mtime)
                if min_age > 0.0 and age_seconds < min_age:
                    skipped_too_new += 1
                    continue

                if would_delete_files >= limit:
                    skipped_max_delete += 1
                    continue

                if dry_run:
                    would_delete_files += 1
                    would_delete_bytes += size
                    continue

                # Final lstat guard immediately before unlink to catch concurrent mtime refresh or swap.
                try:
                    st_now = os.lstat(entry.path)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(st_now.st_mode):
                    skipped_symlinks += 1
                    continue
                if not stat.S_ISREG(st_now.st_mode) or st_now.st_ino != st.st_ino:
                    skipped_non_regular += 1
                    continue
                if min_age > 0.0 and (time.time() - float(st_now.st_mtime)) < min_age:
                    skipped_too_new += 1
                    continue

                try:
                    os.unlink(entry.path)
                except FileNotFoundError:
                    continue
                deleted_files += 1
                deleted_bytes += size
                would_delete_files += 1
                would_delete_bytes += size

        return {
            "dry_run": bool(dry_run),
            "scanned_files": scanned_files,
            "scanned_bytes": scanned_bytes,
            "referenced_kept": referenced_kept,
            "orphan_files": orphan_files,
            "orphan_bytes": orphan_bytes,
            "skipped_too_new": skipped_too_new,
            "skipped_symlinks": skipped_symlinks,
            "skipped_non_regular": skipped_non_regular,
            "skipped_max_delete": skipped_max_delete,
            "deleted_files": deleted_files,
            "deleted_bytes": deleted_bytes,
            "would_delete_files": would_delete_files,
            "would_delete_bytes": would_delete_bytes,
        }

    def stats(self) -> dict[str, int]:
        count = 0
        total_bytes = 0
        if not self._assert_safe_root(allow_missing=True):
            return {"blob_count": 0, "blob_bytes": 0}
        with os.scandir(self.root) as root_it:
            for bucket in root_it:
                if bucket.is_symlink() or not bucket.is_dir(follow_symlinks=False):
                    continue
                try:
                    with os.scandir(bucket.path) as bucket_it:
                        for entry in bucket_it:
                            if entry.is_symlink() or not entry.name.endswith(".txt"):
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            if stat.S_ISREG(st.st_mode):
                                count += 1
                                total_bytes += int(st.st_size)
                except FileNotFoundError:
                    continue
        return {"blob_count": count, "blob_bytes": total_bytes}
