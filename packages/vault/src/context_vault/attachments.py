"""Magic-bytes validation, dimension parsing, safe HEIC preview transcoding, and copy-only watermarking for Vault attachments."""

from __future__ import annotations

import io
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zlib
from contextlib import suppress
from pathlib import Path

from context_hub.atomic_io import ensure_valid_tempdir

MAX_ATTACHMENT_BYTES: int = 20 * 1024 * 1024  # 20 MiB
MAX_IMAGE_DIMENSION: int = 16_384
MAX_IMAGE_PIXELS: int = 25_000_000
MAX_PURE_PY_PNG_PIXELS: int = 12_000_000
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

ALLOWED_ATTACHMENT_MIMES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/heic",
        "image/heif",
        "application/pdf",
    }
)

SAFE_INLINE_PREVIEW_MIMES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "application/pdf",
    }
)

_MIME_ALIASES: dict[str, str] = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "image/x-png": "image/png",
    "image/heic-sequence": "image/heic",
    "image/heif-sequence": "image/heif",
}

_FORBIDDEN_DECLARED_MIMES: frozenset[str] = frozenset(
    {
        "image/svg+xml",
        "text/html",
        "application/xhtml+xml",
        "text/javascript",
        "application/javascript",
        "application/ecmascript",
        "text/xml",
        "application/xml",
        "application/x-executable",
        "application/x-msdownload",
        "application/x-sh",
        "application/x-mach-binary",
    }
)

_FORBIDDEN_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".svg",
        ".svgz",
        ".html",
        ".htm",
        ".xhtml",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".exe",
        ".dll",
        ".sh",
        ".bash",
        ".zsh",
        ".bat",
        ".cmd",
        ".ps1",
        ".dmg",
        ".pkg",
        ".app",
        ".xml",
        ".php",
    }
)

_HEIC_BRANDS: frozenset[bytes] = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}
)
_HEIF_BRANDS: frozenset[bytes] = frozenset({b"mif1", b"msf1"})

_MIME_DEFAULT_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "application/pdf": ".pdf",
}


def validate_request_id(request_id: str) -> str:
    """Strictly validate an ephemeral delivery request_id against an allowlist (blocks path traversal)."""
    raw = str(request_id or "")
    if not _SAFE_REQUEST_ID_RE.fullmatch(raw):
        raise ValueError(f"Invalid Vault request_id: {request_id!r}")
    return raw


def _validate_image_dimensions_bounds(width: int | None, height: int | None) -> None:
    """Reject image headers exceeding strict dimension or pixel-count decompression-bomb limits."""
    if width is None or height is None:
        return
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions: {width}x{height}")
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        raise ValueError(
            f"Image dimensions ({width}x{height}) exceed maximum allowed dimension of {MAX_IMAGE_DIMENSION}px"
        )
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError(
            f"Image pixel count ({width * height}) exceeds maximum allowed {MAX_IMAGE_PIXELS} pixels"
        )


def validate_attachment_filename(filename: str) -> str:
    """Sanitize a filename and reject dangerous executable/active-document extensions."""
    safe_name = Path(str(filename or "")).name.strip()[:180]
    if not safe_name or safe_name in {".", ".."}:
        safe_name = "attachment.bin"
    # Reject control characters / path separators
    safe_name = "".join(ch for ch in safe_name if ord(ch) >= 32 and ch not in {"/", "\\", "\x00"})
    if not safe_name or safe_name in {".", ".."}:
        safe_name = "attachment.bin"
    ext = Path(safe_name).suffix.lower()
    if ext in _FORBIDDEN_EXTENSIONS:
        raise ValueError(f"Unsupported or unsafe attachment file extension: {ext!r}")
    return safe_name


def _detect_magic_mime(data: bytes) -> str | None:
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 5 and data[:5] == b"%PDF-":
        return "application/pdf"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        box_size = struct.unpack(">I", data[:4])[0]
        if box_size == 0 or box_size > len(data):
            box_end = min(len(data), 64)
        else:
            box_end = min(len(data), max(12, min(box_size, 128)))
        major = data[8:12]
        compat: list[bytes] = []
        pos = 16
        while pos + 4 <= box_end:
            compat.append(data[pos : pos + 4])
            pos += 4
        brands = [major, *compat]
        if any(b in _HEIC_BRANDS for b in brands):
            return "image/heic"
        if any(b in _HEIF_BRANDS for b in brands):
            return "image/heif"
    return None


def detect_and_validate_attachment_mime(
    data: bytes,
    *,
    declared_mime: str | None = None,
    filename: str | None = None,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> str:
    """Strictly validate attachment bytes by magic header, size cap, filename, and MIME consistency.

    Permits only `image/jpeg`, `image/png`, `image/webp`, `image/heic`, `image/heif`, and `application/pdf`.
    Rejects empty/oversized payloads, SVG/HTML/JS/executables, unknown binaries, and spoofed MIME mismatches.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("Attachment data must be bytes")
    raw = bytes(data)
    if not raw:
        raise ValueError("Attachment data must not be empty")
    cap = max(1, int(max_bytes))
    if len(raw) > cap:
        raise ValueError(f"Attachment exceeds maximum allowed size of {cap} bytes")

    if filename is not None:
        validate_attachment_filename(filename)

    decl_norm = ""
    if declared_mime:
        decl_norm = str(declared_mime).split(";", 1)[0].strip().lower()
        decl_norm = _MIME_ALIASES.get(decl_norm, decl_norm)
        if decl_norm in _FORBIDDEN_DECLARED_MIMES:
            raise ValueError(f"Unsafe or forbidden attachment MIME type: {decl_norm!r}")

    detected = _detect_magic_mime(raw)
    if detected is None or detected not in ALLOWED_ATTACHMENT_MIMES:
        raise ValueError(
            "Unsupported or unsafe attachment format; only JPEG, PNG, WebP, HEIC/HEIF, and PDF are allowed"
        )

    if decl_norm and decl_norm != "application/octet-stream":
        if decl_norm not in ALLOWED_ATTACHMENT_MIMES:
            raise ValueError(
                f"Unsupported declared MIME type {decl_norm!r}; detected content is {detected!r}"
            )
        heif_family = {"image/heic", "image/heif"}
        if decl_norm != detected and not ({decl_norm, detected} <= heif_family):
            raise ValueError(
                f"Spoofed MIME mismatch: declared {decl_norm!r} does not match detected magic bytes {detected!r}"
            )

    if detected != "application/pdf":
        w, h = parse_image_dimensions(raw, detected)
        _validate_image_dimensions_bounds(w, h)

    return detected


def _parse_png_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None, None
    w, h = struct.unpack(">II", data[16:24])
    if w > 0 and h > 0:
        return int(w), int(h)
    return None, None


def _parse_jpeg_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None, None
    pos = 2
    n = len(data)
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3,
        0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB,
        0xCD, 0xCE, 0xCF,
    }
    while pos + 1 < n:
        while pos < n and data[pos] != 0xFF:
            pos += 1
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in {0xD8, 0xD9, 0x01} or (0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xDA:  # Start of scan
            break
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            break
        if marker in sof_markers and seg_len >= 7 and pos + 7 <= n:
            h, w = struct.unpack(">HH", data[pos + 3 : pos + 7])
            if w > 0 and h > 0:
                return int(w), int(h)
            return None, None
        pos += seg_len
    return None, None


def _parse_webp_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 24 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None, None
    chunk = data[12:16]
    if chunk == b"VP8 " and len(data) >= 30:
        if data[23:26] == b"\x9d\x01\x2a":
            raw_w, raw_h = struct.unpack("<HH", data[26:30])
            w, h = raw_w & 0x3FFF, raw_h & 0x3FFF
            if w > 0 and h > 0:
                return int(w), int(h)
    elif chunk == b"VP8L" and len(data) >= 25:
        if data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            if w > 0 and h > 0:
                return int(w), int(h)
    elif chunk == b"VP8X" and len(data) >= 30:
        w = int.from_bytes(data[24:27], "little") + 1
        h = int.from_bytes(data[27:30], "little") + 1
        if w > 0 and h > 0:
            return int(w), int(h)
    return None, None


def _parse_heic_dimensions(data: bytes) -> tuple[int | None, int | None]:
    # Scan ISOBMFF `ispe` (Image Spatial Extents) FullBox: 4B size + 'ispe' + 4B ver/flags + 4B W + 4B H
    idx = data.find(b"ispe")
    while idx != -1 and idx + 16 <= len(data):
        w, h = struct.unpack(">II", data[idx + 8 : idx + 16])
        if w > 0 and h > 0:
            return int(w), int(h)
        idx = data.find(b"ispe", idx + 4)
    return None, None


def parse_image_dimensions(data: bytes, mime_type: str) -> tuple[int | None, int | None]:
    """Extract `(width, height)` for raster images without raising on minimal/PDF payloads."""
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime == "application/pdf":
        return None, None
    w: int | None = None
    h: int | None = None
    if mime == "image/png":
        w, h = _parse_png_dimensions(data)
    elif mime == "image/jpeg":
        w, h = _parse_jpeg_dimensions(data)
    elif mime == "image/webp":
        w, h = _parse_webp_dimensions(data)
    elif mime in {"image/heic", "image/heif"}:
        w, h = _parse_heic_dimensions(data)

    if w is not None and h is not None:
        return w, h

    # Optional Pillow fallback if installed
    try:
        if mime in {"image/heic", "image/heif"}:
            with suppress(ImportError):
                import pillow_heif  # type: ignore[import-not-found]

                pillow_heif.register_heif_opener()
        from PIL import Image  # type: ignore[import-not-found]

        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(data)) as img:
            return int(img.width), int(img.height)
    except Exception as exc:
        if exc.__class__.__name__ == "DecompressionBombError":
            raise ValueError(f"Image exceeds maximum pixel limit: {exc}") from None
    return None, None


def _fchmod_dir_nofollow(dir_path: Path, mode: int = 0o700) -> bool:
    """Safely chmod a real directory via O_NOFOLLOW descriptor (never follows symlinks)."""
    if dir_path.is_symlink():
        return False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
    try:
        dfd = os.open(str(dir_path), flags)
    except OSError:
        return False
    try:
        if not stat.S_ISDIR(os.fstat(dfd).st_mode):
            return False
        os.fchmod(dfd, mode)
        return True
    except OSError:
        return False
    finally:
        with suppress(OSError):
            os.close(dfd)


def secure_wipe_file(path: Path) -> None:
    """Overwrite a real file with zero bytes via O_NOFOLLOW descriptor and unlink it (never follows symlinks)."""
    try:
        if path.is_symlink():
            path.unlink(missing_ok=True)
            return
        if not path.exists():
            return
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        # First make 0o400 read-only files writable strictly via O_NOFOLLOW fd (never path-based chmod!)
        try:
            rfd = os.open(str(path), os.O_RDONLY | nofollow)
        except OSError:
            path.unlink(missing_ok=True)
            return
        try:
            rst = os.fstat(rfd)
            if not stat.S_ISREG(rst.st_mode):
                return
            with suppress(OSError):
                os.fchmod(rfd, 0o600)
        finally:
            with suppress(OSError):
                os.close(rfd)

        try:
            fd = os.open(str(path), os.O_RDWR | nofollow)
        except OSError:
            path.unlink(missing_ok=True)
            return
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return
            with suppress(OSError):
                os.fchmod(fd, 0o600)
            size = int(st.st_size)
            if size > 0:
                chunk = b"\x00" * min(size, 65536)
                rem = size
                while rem > 0:
                    n = min(rem, len(chunk))
                    written = os.write(fd, chunk[:n])
                    if written <= 0:
                        break
                    rem -= written
                with suppress(OSError):
                    os.fsync(fd)
        finally:
            with suppress(OSError):
                os.close(fd)
        path.unlink(missing_ok=True)
    except OSError:
        with suppress(OSError):
            path.unlink(missing_ok=True)


def secure_wipe_tree(root: Path) -> int:
    """Securely wipe all regular files inside `root` without ever following symlinks."""
    # Check symlink FIRST before exists()/os.walk() so a symlink to an external dir is only unlinked!
    if root.is_symlink():
        root.unlink(missing_ok=True)
        return 0
    if not root.exists():
        return 0
    if not root.is_dir():
        secure_wipe_file(root)
        return 1
    wiped_files = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        dp = Path(dirpath)
        _fchmod_dir_nofollow(dp, 0o700)
        for fname in filenames:
            fp = dp / fname
            if fp.is_symlink():
                with suppress(OSError):
                    fp.unlink(missing_ok=True)
            else:
                secure_wipe_file(fp)
                wiped_files += 1
        for dname in dirnames:
            sub = dp / dname
            if sub.is_symlink():
                with suppress(OSError):
                    sub.unlink(missing_ok=True)
            else:
                _fchmod_dir_nofollow(sub, 0o700)
                with suppress(OSError):
                    sub.rmdir()
    if root.is_symlink():
        with suppress(OSError):
            root.unlink(missing_ok=True)
        return wiped_files
    _fchmod_dir_nofollow(root, 0o700)
    with suppress(OSError):
        root.rmdir()
    return wiped_files


def _sips_convert(raw_bytes: bytes, *, in_suffix: str, out_format: str) -> bytes | None:
    """Convert an image in an isolated `0o700` temp directory via macOS `sips` with immediate wipe."""
    if sys.platform != "darwin":
        return None
    suffix_to_mime = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".heic": "image/heic",
        ".heif": "image/heif",
    }
    hint_mime = suffix_to_mime.get(in_suffix.lower())
    if hint_mime:
        w, h = parse_image_dimensions(raw_bytes, hint_mime)
        _validate_image_dimensions_bounds(w, h)
    # Prefer SIP-protected system binary before PATH lookup
    sips_bin = "/usr/bin/sips" if os.access("/usr/bin/sips", os.X_OK) else shutil.which("sips")
    if not sips_bin:
        return None
    ensure_valid_tempdir()
    tmpdir = Path(tempfile.mkdtemp(prefix="rm_vault_img_"))
    try:
        os.chmod(tmpdir, 0o700)
        in_path = tmpdir / f"in{in_suffix}"
        out_ext = ".jpg" if out_format == "jpeg" else f".{out_format}"
        out_path = tmpdir / f"out{out_ext}"
        in_path.write_bytes(raw_bytes)
        os.chmod(in_path, 0o600)
        proc = subprocess.run(
            [sips_bin, "-s", "format", out_format, str(in_path), "--out", str(out_path)],
            capture_output=True,
            timeout=15.0,
            check=False,
        )
        if proc.returncode != 0 or out_path.is_symlink() or not out_path.is_file():
            return None
        out_size = out_path.stat().st_size
        if out_size <= 0 or out_size > MAX_ATTACHMENT_BYTES:
            return None
        return out_path.read_bytes()
    except Exception:
        return None
    finally:
        secure_wipe_tree(tmpdir)


def render_preview_bytes(raw_bytes: bytes, mime_type: str) -> tuple[bytes, str]:
    """Return browser-renderable preview bytes, converting HEIC/HEIF safely without modifying the original."""
    mime = (mime_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    if mime not in {"image/heic", "image/heif"}:
        return raw_bytes, mime

    w, h = parse_image_dimensions(raw_bytes, mime)
    _validate_image_dimensions_bounds(w, h)

    # 1. Try in-memory pillow_heif + Pillow if installed
    with suppress(Exception):
        import pillow_heif  # type: ignore[import-not-found]
        from PIL import Image  # type: ignore[import-not-found]

        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        pillow_heif.register_heif_opener()
        with Image.open(io.BytesIO(raw_bytes)) as img:
            _validate_image_dimensions_bounds(int(img.width), int(img.height))
            rgb = img.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=88)
            return buf.getvalue(), "image/jpeg"

    # 2. Fallback to macOS `sips` inside an isolated `0o700` temp directory
    converted = _sips_convert(raw_bytes, in_suffix=".heic", out_format="jpeg")
    if converted:
        return converted, "image/jpeg"

    raise RuntimeError("HEIC/HEIF preview transcoding is unavailable on this host")


def transcode_image_for_clipboard(raw_bytes: bytes, mime_type: str) -> tuple[bytes, str]:
    """Ensure image bytes are `image/png` or `image/jpeg` for concealed macOS pasteboard delivery."""
    mime = (mime_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    if mime in {"image/png", "image/jpeg"}:
        w, h = parse_image_dimensions(raw_bytes, mime)
        _validate_image_dimensions_bounds(w, h)
        return raw_bytes, mime
    if mime in {"image/heic", "image/heif"}:
        return render_preview_bytes(raw_bytes, mime)
    if mime == "image/webp":
        w, h = parse_image_dimensions(raw_bytes, mime)
        _validate_image_dimensions_bounds(w, h)
        with suppress(Exception):
            from PIL import Image  # type: ignore[import-not-found]

            Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
            with Image.open(io.BytesIO(raw_bytes)) as img:
                _validate_image_dimensions_bounds(int(img.width), int(img.height))
                buf = io.BytesIO()
                img.convert("RGBA").save(buf, format="PNG")
                return buf.getvalue(), "image/png"
        converted = _sips_convert(raw_bytes, in_suffix=".webp", out_format="png")
        if converted:
            return converted, "image/png"
        raise ValueError("WebP clipboard image transcoding is unavailable on this host")
    raise ValueError(f"Unsupported clipboard image MIME type: {mime!r}")


# ---------------------------------------------------------------------------
# Pure-stdlib 5x7 bitmap diagonal PNG watermark fallback (zero external deps)
# ---------------------------------------------------------------------------

_FONT_5X7: dict[str, tuple[str, ...]] = {
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "11110", "10001", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
}


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _decode_png_rgba(png_bytes: bytes) -> tuple[int, int, bytearray] | None:
    """Decode standard 8-bit non-interlaced PNG (color types 0, 2, 3, 4, 6) into RGBA bytearray."""
    if len(png_bytes) < 33 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = 0
    bit_depth = color_type = interlace = 0
    palette: bytes = b""
    idat_parts: list[bytes] = []
    n = len(png_bytes)
    while pos + 12 <= n:
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        cdata_start = pos + 8
        cdata_end = cdata_start + length
        if cdata_end + 4 > n:
            return None
        cdata = png_bytes[cdata_start:cdata_end]
        pos = cdata_end + 4
        if ctype == b"IHDR":
            if length < 13:
                return None
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", cdata[:13]
            )
        elif ctype == b"PLTE":
            palette = cdata
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break

    if width <= 0 or height <= 0 or bit_depth != 8 or interlace != 0 or not idat_parts:
        return None
    # Guard against huge memory decompression in pure-Python PNG decode
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION or width * height > MAX_PURE_PY_PNG_PIXELS:
        return None
    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = bpp_map.get(color_type)
    if bpp is None:
        return None
    stride = width * bpp
    expected = height * (stride + 1)
    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(b"".join(idat_parts), expected + 1)
        if not decomp.eof or len(raw) > expected:
            return None
    except zlib.error:
        return None
    if len(raw) < expected:
        return None

    prev_row = bytearray(stride)
    rgba = bytearray(width * height * 4)
    offset = 0
    for y in range(height):
        filt = raw[offset]
        offset += 1
        row = bytearray(raw[offset : offset + stride])
        offset += stride
        if filt == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif filt == 2:
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif filt == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif filt == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        elif filt != 0:
            return None

        out_base = y * width * 4
        if color_type == 6:
            rgba[out_base : out_base + width * 4] = row
        elif color_type == 2:
            for x in range(width):
                si = x * 3
                di = out_base + x * 4
                rgba[di] = row[si]
                rgba[di + 1] = row[si + 1]
                rgba[di + 2] = row[si + 2]
                rgba[di + 3] = 255
        elif color_type == 0:
            for x in range(width):
                g = row[x]
                di = out_base + x * 4
                rgba[di] = g
                rgba[di + 1] = g
                rgba[di + 2] = g
                rgba[di + 3] = 255
        elif color_type == 4:
            for x in range(width):
                g = row[x * 2]
                a = row[x * 2 + 1]
                di = out_base + x * 4
                rgba[di] = g
                rgba[di + 1] = g
                rgba[di + 2] = g
                rgba[di + 3] = a
        elif color_type == 3:
            if not palette:
                return None
            max_idx = len(palette) // 3
            for x in range(width):
                idx = row[x]
                if idx >= max_idx:
                    idx = 0
                di = out_base + x * 4
                rgba[di] = palette[idx * 3]
                rgba[di + 1] = palette[idx * 3 + 1]
                rgba[di + 2] = palette[idx * 3 + 2]
                rgba[di + 3] = 255
        prev_row = row
    return width, height, rgba


def _encode_png_rgba(width: int, height: int, rgba: bytearray, *, watermark_note: str = "") -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw_lines = bytearray()
    row_bytes = width * 4
    for y in range(height):
        raw_lines.append(0)
        start = y * row_bytes
        raw_lines.extend(rgba[start : start + row_bytes])
    idat = zlib.compress(bytes(raw_lines), level=6)
    chunks = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    if watermark_note:
        safe_txt = watermark_note.encode("latin-1", errors="replace")[:200]
        chunks.append(_png_chunk(b"tEXt", b"Vault-Watermark\x00" + safe_txt))
    chunks.append(_png_chunk(b"IDAT", idat))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"".join(chunks)


def _watermark_png_stdlib(png_bytes: bytes, text: str) -> bytes | None:
    decoded = _decode_png_rgba(png_bytes)
    if decoded is None:
        return None
    width, height, rgba = decoded

    # Render diagonal subtle translucent watermark stripes + ASCII glyphs across pixels
    ascii_text = "".join(ch if ch in _FONT_5X7 else " " for ch in text.upper()).strip()
    if not ascii_text:
        ascii_text = "VAULT VERIFY ONLY"
    ascii_text = ascii_text[:36]

    scale = max(1, min(3, min(width, height) // 80))
    char_w = 6 * scale
    char_h = 7 * scale
    text_w = len(ascii_text) * char_w

    def _blend_pixel(px: int, py: int, alpha: float = 0.28) -> None:
        if 0 <= px < width and 0 <= py < height:
            idx = (py * width + px) * 4
            # High-contrast subtle gray/reddish tint visible on both white & dark backgrounds
            lum = (rgba[idx] * 299 + rgba[idx + 1] * 587 + rgba[idx + 2] * 114) // 1000
            target_r, target_g, target_b = (160, 48, 48) if lum > 128 else (235, 190, 190)
            inv = 1.0 - alpha
            rgba[idx] = int(rgba[idx] * inv + target_r * alpha)
            rgba[idx + 1] = int(rgba[idx + 1] * inv + target_g * alpha)
            rgba[idx + 2] = int(rgba[idx + 2] * inv + target_b * alpha)

    # Subtle diagonal guide lines (stepped O(W*H/step_line) rather than scanning every pixel)
    step_line = max(24, min(width, height) // 3)
    for y in range(height):
        start_x = (-y) % step_line
        for x in range(start_x, width, step_line):
            _blend_pixel(x, y, alpha=0.14)

    # Diagonal text tiles (approx -26 deg slope: dy = -x // 2)
    step_y = max(char_h * 3, 28)
    step_x = max(text_w + 18, 48)
    for base_y in range(-height // 2, height + height // 2, step_y):
        for base_x in range(-text_w // 2, width + step_x, step_x):
            for ci, ch in enumerate(ascii_text):
                glyph = _FONT_5X7.get(ch)
                if not glyph:
                    continue
                gx0 = base_x + ci * char_w
                for gy, row_bits in enumerate(glyph):
                    for gx, bit in enumerate(row_bits):
                        if bit != "1":
                            continue
                        for sy in range(scale):
                            for sx in range(scale):
                                lx = gx0 + gx * scale + sx
                                ly = base_y + gy * scale + sy
                                # Rotate ~-25 deg around (base_x, base_y)
                                dx = lx - base_x
                                dy = ly - base_y
                                rx = base_x + int(dx * 0.906 + dy * 0.423)
                                ry = base_y + int(-dx * 0.423 + dy * 0.906)
                                _blend_pixel(rx, ry, alpha=0.30)

    return _encode_png_rgba(width, height, rgba, watermark_note=text)


def apply_text_watermark(
    image_bytes: bytes,
    mime_type: str,
    text: str | None = None,
    *,
    strict: bool = False,
) -> tuple[bytes, str, bool]:
    """Apply a subtle diagonal text watermark to a delivered copy ONLY (never mutates stored `.enc`).

    Returns `(output_bytes, output_mime, watermarked)`.
    When `strict=True`, raises `ValueError` instead of silently returning unwatermarked bytes
    (e.g. for PDFs, unsupported PNG variants, missing Pillow, or `sips` failure).
    """
    mime = (mime_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    wm_text = (text or "").strip()[:120] or "Raw Memory Vault · 仅供本次核验"
    if mime == "application/pdf":
        if strict:
            raise ValueError("Watermarking is not supported for application/pdf; refusing unwatermarked delivery")
        return image_bytes, mime, False

    w_hdr, h_hdr = parse_image_dimensions(image_bytes, mime)
    _validate_image_dimensions_bounds(w_hdr, h_hdr)

    # Path A: Rich Pillow watermark when PIL is installed
    try:
        if mime in {"image/heic", "image/heif"}:
            with suppress(ImportError):
                import pillow_heif  # type: ignore[import-not-found]

                pillow_heif.register_heif_opener()
        from PIL import Image, ImageDraw, ImageFont  # type: ignore[import-not-found]

        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(image_bytes)) as src_img:
            _validate_image_dimensions_bounds(int(src_img.width), int(src_img.height))
            base = src_img.convert("RGBA")
            w, h = base.size
            overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            tile_w = max(240, min(520, w))
            tile_h = max(120, min(260, h))
            tile = Image.new("RGBA", (tile_w, tile_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(tile)
            font = ImageFont.load_default()
            draw.text((16, tile_h // 2 - 8), wm_text, fill=(180, 36, 36, 92), font=font)
            rotated = tile.rotate(28, expand=True)
            rw, rh = rotated.size
            for y in range(-rh // 2, h + rh, max(rh - 20, 90)):
                for x in range(-rw // 2, w + rw, max(rw - 20, 140)):
                    overlay.alpha_composite(rotated, (x, y))
            composed = Image.alpha_composite(base, overlay)
            buf = io.BytesIO()
            if mime == "image/jpeg":
                composed.convert("RGB").save(buf, format="JPEG", quality=90)
                return buf.getvalue(), "image/jpeg", True
            if mime == "image/webp":
                composed.save(buf, format="WEBP", quality=90)
                return buf.getvalue(), "image/webp", True
            composed.save(buf, format="PNG")
            return buf.getvalue(), "image/png", True
    except ImportError:
        pass
    except Exception:
        # Fall through to stdlib fallback if Pillow fails on a format
        pass

    # Path B: Zero-dependency stdlib PNG diagonal pixel watermark (+ macOS sips transcode for JPEG/WebP/HEIC)
    if mime == "image/png":
        wm_png = _watermark_png_stdlib(image_bytes, wm_text)
        if wm_png is not None:
            return wm_png, "image/png", True
        if strict:
            raise ValueError("Unable to apply watermark to PNG image; refusing unwatermarked delivery")
        return image_bytes, mime, False

    if mime in {"image/jpeg", "image/webp", "image/heic", "image/heif"}:
        in_ext = _MIME_DEFAULT_EXT.get(mime, ".img")
        png_bytes = _sips_convert(image_bytes, in_suffix=in_ext, out_format="png")
        if png_bytes:
            wm_png = _watermark_png_stdlib(png_bytes, wm_text)
            if wm_png is not None:
                if mime == "image/jpeg":
                    wm_jpg = _sips_convert(wm_png, in_suffix=".png", out_format="jpeg")
                    if wm_jpg:
                        return wm_jpg, "image/jpeg", True
                return wm_png, "image/png", True

    if strict:
        raise ValueError(f"Unable to apply watermark for MIME type {mime!r}; refusing unwatermarked delivery")
    return image_bytes, mime, False


def extension_for_mime(mime_type: str) -> str:
    return _MIME_DEFAULT_EXT.get((mime_type or "").split(";", 1)[0].strip().lower(), ".bin")
