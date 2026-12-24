"""Small local thumbnails. Never resolve any path or media URL supplied by a page."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import struct
import zlib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from context_hub.atomic_io import atomic_write_text
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAX_ENCODED = 192 * 1024


class WebImage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    position: int = Field(ge=1, le=6)
    png: str = Field(min_length=1, max_length=_MAX_ENCODED)


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _validated(encoded: str) -> bytes:
    """Accept only bounded, non-interlaced 8-bit RGB(A) canvas PNGs.

    Check the entire scan line stream before storage. Drop metadata, including
    any text, location or color-profile payload. Never invoke a media helper.
    """
    if not 1 <= len(encoded) <= _MAX_ENCODED:
        raise ValueError
    data = base64.b64decode(encoded, validate=True)
    if not data.startswith(_SIGNATURE):
        raise ValueError
    header = b""
    pixels = bytearray()
    cursor = len(_SIGNATURE)
    for _ in range(128):
        if cursor + 12 > len(data):
            raise ValueError
        size, kind = struct.unpack_from(">I4s", data, cursor)
        end = cursor + size + 12
        if end > len(data):
            raise ValueError
        part = data[cursor + 8 : end - 4]
        if zlib.crc32(kind + part) != int.from_bytes(data[end - 4 : end], "big"):
            raise ValueError
        cursor = end
        if not header:
            if kind != b"IHDR" or size != 13:
                raise ValueError
            header = part
            w, h, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", part)
            if not (0 < w <= 1600 and 0 < h <= 1600 and depth == 8 and color in (2, 6)):
                raise ValueError
            if compression or filtering or interlace:
                raise ValueError
        elif kind == b"IDAT":
            pixels.extend(part)
        elif kind == b"IEND":
            if size or cursor != len(data) or not pixels:
                raise ValueError
            break
        elif not re.fullmatch(rb"[a-z][A-Za-z]{3}", kind) or kind in (b"acTL", b"fcTL", b"fdAT"):
            raise ValueError
    else:
        raise ValueError
    stride = 1 + w * (3 if color == 2 else 4)
    inflater = zlib.decompressobj()
    try:
        raw = inflater.decompress(pixels, stride * h + 1)
    except zlib.error:
        raise ValueError from None
    if not inflater.eof or inflater.unused_data or len(raw) != stride * h or max(raw[::stride]) > 4:
        raise ValueError
    return (
        _SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"IDAT", bytes(pixels)) + _chunk(b"IEND", b"")
    )


def collect_images(images: list[WebImage], count: int, pending: dict[str, bytes]) -> list[dict]:
    result = {}
    if sum(len(i.png) for i in images) > 384 * 1024:
        raise ValueError
    for image in images:
        if image.position > count or image.position in result:
            raise ValueError
        data = _validated(image.png)
        digest = hashlib.sha256(data).hexdigest()
        pending[digest] = data
        result[image.position] = digest
    return [{"position": pos, "sha256": digest} for pos, digest in sorted(result.items())]


def _path(root: Path, digest: str) -> Path:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError
    folder = root / "ai_previews"
    dest = folder / digest
    if folder.is_symlink() or dest.is_symlink():
        raise ValueError
    return dest


def persist_images(root: Path, refs: list[dict], pending: dict[str, bytes]) -> None:
    for item in refs:
        key = item["sha256"]
        if key not in pending:
            continue
        dest = _path(root, key)
        dest.parent.mkdir(mode=0o700, exist_ok=True)
        data = base64.b64encode(pending[key]).decode("ascii")
        if (
            not dest.exists()
            or dest.stat().st_size != len(data)
            or dest.read_bytes() != data.encode()
        ):
            atomic_write_text(dest, data, mode=0o600)


def read_preview(store: HubStore, event_id: str, position: int) -> bytes:
    """Look up through a live turn. The client cannot request a digest directly."""
    with store._tx(False) as db:
        row = db.execute(
            """SELECT json_extract(event_json, '$.context.web_previews')
                 FROM raw_events WHERE id=? AND source='ai_chat' AND deleted=0
                 AND (valid_until IS NULL OR valid_until>?)
                 AND json_extract(event_json,'$.context.capture_method') IN ('web_dom','archive')""",
            (event_id, now_ms()),
        ).fetchone()
        try:
            refs = json.loads(row[0]) if row and row[0] else []
            key = next(r["sha256"] for r in refs if r["position"] == position)
            path = _path(store.data_dir, key)
            if not path.is_file() or path.stat().st_size > _MAX_ENCODED:
                raise ValueError
            data = _validated(path.read_text(encoding="ascii"))
            if hashlib.sha256(data).hexdigest() == key:
                return data
        except (ValueError, TypeError, OSError, KeyError, StopIteration):
            pass
    raise HubStoreError("Image preview unavailable", 404)
