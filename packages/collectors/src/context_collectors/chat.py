"""Chat for Agent — Platform-Neutral Multi-Format Chat Archive & Inbox Collector.

Implements strict privacy-by-default ingestion of user-owned exported chat archives & threads
(100% compliant — NEVER decrypts third-party app databases or hooks process memory):
  - Supported formats:
      1. Structured session JSON (`session`, `serverId`/`localId`, quotes, voice transcripts,
         shared links, file references)
      2. Standard chat archive JSON / JSONL (`meta`, `members`, typed `messages`)
      3. Pasted & merged-forward plain-text threads (`.txt` / `.md` / direct paste)
      4. Exported HTML transcripts (`.html` / `.htm`)
      5. ZIP archive bundles (`.zip`) containing multiple chat exports (zip-slip & zip-bomb safe)
      6. Generic desktop JSON (`{"name", "type", "id", "messages": [...]}`)
      7. Generic chat JSON / JSONL arrays & CSV exports
      8. Opt-in Clip-for-Agent structured chat thread promotion bridge
  - Overlap-Safe Deterministic Deduplication:
      Uses platform/server message IDs when present; falls back to deterministic
      `(session, timestamp, sender, content, occurrence)` fingerprints when only batch-local
      sequential `localId` (1..N) exists, preventing collisions across overlapping exports while
      preserving `import_batch_sha256` and `record_index` provenance.
  - Capture boundary:
      Imports apply exclusions before storage. A manually connected device agent
      can use new records. Project mappings have no effect on access.
"""

from __future__ import annotations

import contextlib
import csv
import datetime
import hashlib
import html
import io
import json
import os
import re
import stat
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from context_hub.atomic_io import atomic_write_json, backup_corrupt_file, read_json_dict_safe
from context_hub.cloud_files import is_placeholder
from context_hub.models import EventLinkInput, PrivacyTier, RawEventIn

from .runtime import CheckpointBackend, HubSink, SyncReport, default_device_id

_NOISE_MESSAGE_EXACT = frozenset(
    {
        "[动画表情]",
        "[表情]",
        "[图片]",
        "[语音]",
        "[视频]",
        "[Sticker]",
        "[Photo]",
        "[Image]",
        "[Emoji]",
    }
)
_SYSTEM_NOISE_RE = re.compile(
    r"^(?:.*撤回了一条消息|你已添加了.*|以上是打招呼的内容|.*加入了群聊|.*邀请.*加入了群聊|.*拍了拍.*|以下为新消息)$"
)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'`()\[\]{}\u4e00-\u9fff]+", re.I)

# Pasted / merged-forward chat thread patterns
_MERGED_GROUP_HDR_RE = re.compile(
    r"^(?:群聊)?[「\"“'](.+?)[」\"”'](?:的聊天记录|聊天记录)$"
)
_MERGED_DM_HDR_RE = re.compile(r"^(.+?)(?:和|与)(.+?)的聊天记录$")
_DATE_DIVIDER_RE = re.compile(
    r"^[—\-=\s]*(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?[—\-=\s]*$"
)
# Pattern 1: "张三 2026/11/25 14:30" or "张三 2026-11-25 14:30:12" or "张三 11-25 14:30" or "张三 14:30"
_CHAT_HEADER_SENDER_FIRST_RE = re.compile(
    r"^(?P<sender>[^\n:：]{1,64}?)\s+"
    r"(?:(?P<date>(?:20\d{2}[-/])?\d{1,2}[-/]\d{1,2})\s+)?"
    r"(?P<time>\d{1,2}:\d{2}(?::\d{2})?)(?P<offset>Z|[+-]\d{2}:?\d{2})?\s*[:：]?$"
)
# Pattern 2: "[2026-11-25 14:30:12] 张三: 内容" or "[2026-11-25 14:30:12] 张三:\n内容" or "2026/11/25 14:30 张三：内容"
_CHAT_INLINE_TS_FIRST_RE = re.compile(
    r"^\[?(?P<date>20\d{2}[-/]\d{1,2}[-/]\d{1,2})\s+(?P<time>\d{1,2}:\d{2}(?::\d{2})?)(?P<offset>Z|[+-]\d{2}:?\d{2})?\]?\s+"
    r"(?P<sender>[^:：\n]{1,64}?)\s*[:：]\s*(?P<body>.*)$"
)
# Pattern 2b (quoted sender header): "2026-11-25 14:30:00 '发送者'"
_CHAT_QUOTED_SENDER_HDR_RE = re.compile(
    r"^(?P<date>20\d{2}[-/]\d{1,2}[-/]\d{1,2})\s+(?P<time>\d{1,2}:\d{2}(?::\d{2})?)(?P<offset>Z|[+-]\d{2}:?\d{2})?\s+'(?P<sender>[^']{1,64})'\s*$"
)
# Pattern 3: "张三 2026/11/25 14:30: 内容"
_CHAT_INLINE_SENDER_FIRST_RE = re.compile(
    r"^(?P<sender>[^:：\n]{1,64}?)\s+(?P<date>20\d{2}[-/]\d{1,2}[-/]\d{1,2})\s+"
    r"(?P<time>\d{1,2}:\d{2}(?::\d{2})?)(?P<offset>Z|[+-]\d{2}:?\d{2})?\s*[:：]\s*(?P<body>.+)$"
)
# Inline quote divider inside message body
_CHAT_QUOTE_BLOCK_RE = re.compile(
    r"^[「\"](?P<quote>[^」\"]+?)[」\"]\s*\n[-—\s]{6,}\n(?P<reply>.*)$",
    re.S,
)

_MAX_ZIP_FILES = 100
_MAX_ZIP_MEMBER_BYTES = 20 * 1024 * 1024
_MAX_ZIP_TOTAL_BYTES = 50 * 1024 * 1024
_MAX_CHAT_FILE_BYTES = 50 * 1024 * 1024
_SUPPORTED_CHAT_SUFFIXES = frozenset({".json", ".jsonl", ".csv", ".txt", ".md", ".html", ".htm", ".zip"})


def _archive_signature(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_regular_file_bounded(path: Path, max_bytes: int = _MAX_CHAT_FILE_BYTES) -> bytes:
    """Read a regular non-symlink file with a hard byte limit (anti-OOM / anti-symlink)."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or is_placeholder(path, before):
        raise OSError(f"Refusing to read symlink or non-regular chat file: {path.name}")
    if before.st_size > max_bytes:
        raise ValueError(f"Chat export file exceeds size limit ({max_bytes} bytes): {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as fh:
        actual = os.fstat(fh.fileno())
        if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(before, actual):
            raise OSError(f"Chat file changed during open: {path.name}")
        data = fh.read(max_bytes + 1)
        if _archive_signature(before) != _archive_signature(os.fstat(fh.fileno())):
            raise OSError("Chat archive changed during read")
    if len(data) > max_bytes:
        raise ValueError(f"Chat export file exceeds size limit ({max_bytes} bytes): {path.name}")
    return data


def _read_zip_member_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int) -> bytes | None:
    """Read a ZIP member with a real decompressed byte cap, ignoring forged header sizes."""
    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
        return None
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
    return b"".join(chunks)


def default_chat_inbox_dir(data_dir: Path | None = None) -> Path:
    root = Path(data_dir) if data_dir else (Path.home() / ".local" / "share" / "context-hub-v2")
    return root.expanduser() / "inbox" / "chat"


def _valid_chat_policy(data: dict[str, Any]) -> bool:
    tiers = ("local_only", "redacted", "shareable")
    if data.get("default_allowed_tier", "shareable") not in tiers:
        return False
    if data.get("config_error"):
        return False
    for key in ("allow_sessions", "exclude_sessions", "ambient_watch_titles", "ambient_exclude_titles", "self_names", "watch_dirs"):
        value = data.get(key, [])
        if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
            return False
    for key in ("session_tiers", "session_aliases", "project_map", "session_display_names"):
        value = data.get(key, {})
        if not isinstance(value, dict) or not all(isinstance(item, str) for item in value.values()):
            return False
    if not all(tier in tiers for tier in data.get("session_tiers", {}).values()):
        return False
    return all(isinstance(data.get(flag, False), bool) for flag in (
        "ambient_ocr_enabled", "ocr_capture_all_local_only", "ambient_notif_enabled",
        "ocr_capture_all", "notif_capture_all",
        "notif_capture_all_local_only", "enable_clipboard_bridge", "capture_moments_enabled",
        "capture_articles_enabled", "articles_default_shareable", "capture_favorites_enabled",
        "capture_channels_enabled", "capture_miniprogram_enabled",
    ))


def load_chat_allowlist(path: Path | None) -> dict[str, Any]:
    """Read exclusions, attribution and capture controls, including earlier settings."""
    default: dict[str, Any] = {
        "allow_sessions": [],
        "exclude_sessions": [],
        "default_allowed_tier": "shareable",
        "session_tiers": {},
        "project_map": {},
        "self_names": [],
        "watch_dirs": [],
        "enable_clipboard_bridge": False,
        "ambient_ocr_enabled": False,
        "ocr_capture_all": False,
        "ambient_notif_enabled": False,
        "ambient_watch_titles": [],
        "ambient_exclude_titles": [],
        "notif_capture_all": False,
        "capture_moments_enabled": True,
        "capture_articles_enabled": True,
        "articles_default_shareable": False,
        "capture_favorites_enabled": True,
        "capture_channels_enabled": False,
        "capture_miniprogram_enabled": False,
        "session_aliases": {},
        "session_display_names": {},
    }
    if not path or (not path.is_symlink() and not path.exists()):
        return default
    data, corrupt = (None, True) if path.is_symlink() else read_json_dict_safe(path)
    if corrupt or not isinstance(data, dict) or not _valid_chat_policy(data):
        if not corrupt and path.is_file():
            backup_corrupt_file(path)
        return {**{k: False if isinstance(v, bool) else v for k, v in default.items()}, "config_error": True}
    return {
        "allow_sessions": [str(x) for x in (data.get("allow_sessions") or []) if str(x).strip()],
        "exclude_sessions": [x.strip() for x in data.get("exclude_sessions", []) if x.strip()],
        "default_allowed_tier": str(data.get("default_allowed_tier") or "shareable"),
        "session_tiers": {
            str(k): str(v)
            for k, v in (data.get("session_tiers") or {}).items()
            if str(k).strip() and str(v) in {"local_only", "redacted", "shareable"}
        },
        "project_map": {
            str(k): str(v)
            for k, v in (data.get("project_map") or {}).items()
            if str(k).strip() and str(v).strip()
        },
        "self_names": [str(x).strip() for x in (data.get("self_names") or []) if str(x).strip()],
        "watch_dirs": [str(x).strip() for x in (data.get("watch_dirs") or []) if str(x).strip()],
        "enable_clipboard_bridge": bool(data.get("enable_clipboard_bridge", False)),
        "ambient_ocr_enabled": bool(data.get("ambient_ocr_enabled", False)),
        "ocr_capture_all": data.get("ocr_capture_all", data.get("ocr_capture_all_local_only", False)),
        "ambient_notif_enabled": bool(data.get("ambient_notif_enabled", False)),
        "ambient_watch_titles": [
            str(x).strip() for x in (data.get("ambient_watch_titles") or []) if str(x).strip()
        ],
        "ambient_exclude_titles": [
            str(x).strip() for x in (data.get("ambient_exclude_titles") or []) if str(x).strip()
        ],
        "notif_capture_all": data.get("notif_capture_all", data.get("notif_capture_all_local_only", False)),
        "capture_moments_enabled": bool(data.get("capture_moments_enabled", True)),
        "capture_articles_enabled": bool(data.get("capture_articles_enabled", True)),
        "articles_default_shareable": bool(data.get("articles_default_shareable", False)),
        "capture_favorites_enabled": bool(data.get("capture_favorites_enabled", True)),
        "capture_channels_enabled": bool(data.get("capture_channels_enabled", False)),
        "capture_miniprogram_enabled": bool(data.get("capture_miniprogram_enabled", False)),
        "session_aliases": {
            str(k).strip(): str(v).strip()
            for k, v in (data.get("session_aliases") or {}).items()
            if str(k).strip() and str(v).strip()
        },
        "session_display_names": {
            str(k).strip(): str(v).strip()
            for k, v in (data.get("session_display_names") or {}).items()
            if str(k).strip() and str(v).strip()
        },
    }


def save_chat_allowlist(path: Path, allowlist: dict[str, Any]) -> dict[str, Any]:
    """Persist `chat_allowlist.json` safely with normalized structure."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not _valid_chat_policy(allowlist):
        raise ValueError("Invalid chat consent configuration")
    default_tier = str(allowlist.get("default_allowed_tier") or "shareable")
    normalized = {
        "exclude_sessions": sorted({x.strip() for x in allowlist.get("exclude_sessions", []) if x.strip()}),
        "allow_sessions": sorted(
            {str(x).strip() for x in (allowlist.get("allow_sessions") or []) if str(x).strip()}
        ),
        "default_allowed_tier": default_tier,
        "session_tiers": {
            str(k).strip(): str(v).strip()
            for k, v in (allowlist.get("session_tiers") or {}).items()
            if str(k).strip() and str(v).strip() in {"local_only", "redacted", "shareable"}
        },
        "project_map": {
            str(k).strip(): str(v).strip()
            for k, v in (allowlist.get("project_map") or {}).items()
            if str(k).strip() and str(v).strip()
        },
        "self_names": sorted(
            {str(x).strip() for x in (allowlist.get("self_names") or []) if str(x).strip()}
        ),
        "watch_dirs": sorted(
            {str(x).strip() for x in (allowlist.get("watch_dirs") or []) if str(x).strip()}
        ),
        "enable_clipboard_bridge": bool(allowlist.get("enable_clipboard_bridge", False)),
        "ambient_ocr_enabled": bool(allowlist.get("ambient_ocr_enabled", False)),
        "ocr_capture_all": allowlist.get("ocr_capture_all", allowlist.get("ocr_capture_all_local_only", False)),
        "ambient_notif_enabled": bool(allowlist.get("ambient_notif_enabled", False)),
        "ambient_watch_titles": sorted(
            {str(x).strip() for x in (allowlist.get("ambient_watch_titles") or []) if str(x).strip()}
        ),
        "ambient_exclude_titles": sorted(
            {str(x).strip() for x in (allowlist.get("ambient_exclude_titles") or []) if str(x).strip()}
        ),
        "notif_capture_all": allowlist.get("notif_capture_all", allowlist.get("notif_capture_all_local_only", False)),
        "capture_moments_enabled": bool(allowlist.get("capture_moments_enabled", True)),
        "capture_articles_enabled": bool(allowlist.get("capture_articles_enabled", True)),
        "articles_default_shareable": bool(allowlist.get("articles_default_shareable", False)),
        "capture_favorites_enabled": bool(allowlist.get("capture_favorites_enabled", True)),
        "capture_channels_enabled": bool(allowlist.get("capture_channels_enabled", False)),
        "capture_miniprogram_enabled": bool(allowlist.get("capture_miniprogram_enabled", False)),
        "session_aliases": {
            str(k).strip(): str(v).strip()
            for k, v in (allowlist.get("session_aliases") or {}).items()
            if str(k).strip() and str(v).strip()
        },
        "session_display_names": {
            str(k).strip(): str(v).strip()
            for k, v in (allowlist.get("session_display_names") or {}).items()
            if str(k).strip() and str(v).strip()
        },
    }
    atomic_write_json(target, normalized, mode=0o600)
    return normalized


def _parse_ts_ms(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    if isinstance(raw, (int, float)):
        val = int(raw)
        if val <= 0:
            return 0
        if val > 10_000_000_000_000:
            return val // 1000
        if val > 10_000_000_000:
            return val
        return val * 1000
    s = str(raw).strip()
    if s.isdigit():
        return _parse_ts_ms(int(s))
    cleaned = s.replace("Z", "+00:00").replace("/", "-")
    # Handle single-digit month/day like "2026-11-5 9:05"
    m = re.match(
        r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?(.*)$",
        cleaned,
    )
    if m:
        yr, mo, dy, hh, mm, ss, rest = m.groups()
        iso = f"{int(yr):04d}-{int(mo):02d}-{int(dy):02d}T{int(hh or 0):02d}:{int(mm or 0):02d}:{int(ss or 0):02d}{rest.strip()}"
        cleaned = iso
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def _flatten_rich_text_segments(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "".join(parts)
    return str(raw or "")


def _is_chat_noise(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if stripped in _NOISE_MESSAGE_EXACT:
        return True
    return bool(_SYSTEM_NOISE_RE.match(stripped))


# Preserve U+200C (ZWNJ) and U+200D (ZWJ) so multi-codepoint emojis (e.g. 👨‍👩‍👧‍👦, 👨‍💻) stay intact!
_INVISIBLE_AND_PUA_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff\ufffd\ue000-\uf8ff]+"
)
_HTML_ENTITY_HINT_RE = re.compile(r"&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]{2,8});")
_XML_ENVELOPE_PREFIX_RE = re.compile(
    r"^(?:[A-Za-z0-9_@.-]{3,64}:\s*\n)?\s*(?:<\?xml[^>]*\?>\s*)?<(sysmsg|msg|appmsg)\b",
    re.IGNORECASE,
)
_XML_ENTITY_ESCAPED_PREFIX_RE = re.compile(
    r"^(?:[A-Za-z0-9_@.-]{3,64}:\s*\n)?\s*(?:&lt;\?xml\b[^&]*\?&gt;\s*)?&lt;(sysmsg|msg|appmsg)\b",
    re.IGNORECASE,
)
_XML_STRUCTURE_HINT_RE = re.compile(
    r"(?:</(?:sysmsg|msg|appmsg)>|/>|<\?xml\b|<(?:appmsg|revokemsg|emoji|img|location|videomsg|voicemsg|voipmsg|pat|refermsg)\b|\btype\s*=\s*['\"])",
    re.IGNORECASE,
)
_XML_DOCTYPE_OR_ENTITY_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_XML_BARE_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_CDATA_SPLIT_RE = re.compile(r"(<!\[CDATA\[.*?\]\]>)", re.S)
_MAX_XML_PAYLOAD_CHARS = 128_000


def _decode_chat_bytes(raw_bytes: bytes) -> str:
    """Decode exported chat archives cleanly across UTF-8, UTF-16, and GB18030 without mojibake."""
    if not raw_bytes:
        return ""
    # Honor explicit BOMs decisively so a single bad byte never falls back to an unrelated charset
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes[3:].decode("utf-8", errors="replace")
    if raw_bytes.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        with contextlib.suppress(UnicodeDecodeError):
            return raw_bytes.decode("utf-32")
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16", errors="replace")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        gb_text = raw_bytes.decode("gb18030")
    except UnicodeDecodeError:
        gb_text = None
    if gb_text is not None:
        # Guard against UTF-8 with 1 stray invalid byte decoding cleanly as full-file GB18030 mojibake
        gb_pua = sum(1 for c in gb_text if 0xE000 <= ord(c) <= 0xF8FF)
        utf8_lossy = raw_bytes.decode("utf-8", errors="replace")
        utf8_bad = utf8_lossy.count("\ufffd")
        if gb_pua == 0 or utf8_bad > gb_pua:
            return gb_text
        return utf8_lossy
    return raw_bytes.decode("utf-8", errors="replace")


def _strip_invisible_only(text: str) -> str:
    return _INVISIBLE_AND_PUA_RE.sub("", text)


def _unescape_explicit_html_entities(text: str) -> str:
    """Decode only explicit semicolon-terminated entities (never `&copy=` / `&reg=` URL params)."""
    if "&" not in text:
        return text
    return _HTML_ENTITY_HINT_RE.sub(lambda m: html.unescape(m.group(0)), text)


def _strip_invisible_and_pua(text: str) -> str:
    cleaned = _strip_invisible_only(text)
    if "&" in cleaned:
        cleaned = _unescape_explicit_html_entities(cleaned)
        cleaned = _strip_invisible_only(cleaned)
    return cleaned


def _clean_chat_label(label: str) -> str:
    cleaned = _strip_invisible_and_pua(label)
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    return re.sub(r" {2,}", " ", cleaned).strip()


def _escape_bare_xml_amps(xml_text: str) -> str:
    parts = _CDATA_SPLIT_RE.split(xml_text)
    for i in range(0, len(parts), 2):
        parts[i] = _XML_BARE_AMP_RE.sub("&amp;", parts[i])
    return "".join(parts)


def _linear_extract_xml_tag(xml_body: str, tag: str) -> str:
    """O(n) tag extractor safe against quadratic regex backtracking on truncated/hostile XML."""
    low = xml_body.casefold()
    open_needle = f"<{tag.casefold()}>"
    close_needle = f"</{tag.casefold()}>"
    start = low.find(open_needle)
    if start == -1:
        return ""
    val_start = start + len(open_needle)
    end = low.find(close_needle, val_start)
    if end == -1:
        return ""
    val = xml_body[val_start:end].strip()
    if val.startswith("<![CDATA[") and val.endswith("]]>"):
        val = val[9:-3]
        return _strip_invisible_only(val).strip()
    return _strip_invisible_and_pua(val).strip()


def _unique_reference(node: ET.Element) -> str | None:
    """A nested quote is untrusted prose. Accept only one direct, well-formed identifier."""
    candidates = set()
    for field in node:
        tag = str(field.tag).casefold().split("}")[-1].replace("_", "")
        if not tag.endswith("id"):
            continue
        value = (field.text or "").strip()
        if (tag not in {"messageid", "msgid", "newmsgid", "svrid"}
                or len(field) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", value) or value == "0"):
            return None
        candidates.add(value)
    return candidates.pop() if len(candidates) == 1 else None


def _sender_flag(value: Any) -> bool:
    return value is True or (type(value) is int and value == 1) or (
        isinstance(value, str) and value.strip().casefold() in {"1", "true", "yes"}
    )


def _extract_xml_message_payload(
    raw_text: str, *, _depth: int = 0, references: dict[str, str] | None = None,
) -> tuple[bool, str, str | None]:
    """Handle raw IM XML payloads (`<sysmsg>`, `<msg>`, `<appmsg>`) without leaking XML markup.

    Returns `(handled, cleaned_text, extracted_url)`. When `handled=True` and `cleaned_text=""`,
    the payload is pure system/media XML noise (e.g. recall/pat/sticker/voip) and should be dropped.
    """
    if _depth > 2:
        return False, raw_text, None
    candidate = _strip_invisible_only(raw_text)
    if _XML_ENTITY_ESCAPED_PREFIX_RE.match(candidate) and (
        "&lt;/" in candidate or "/&gt;" in candidate
    ):
        candidate = _unescape_explicit_html_entities(candidate)
    if _XML_DOCTYPE_OR_ENTITY_RE.search(candidate) and re.search(
        r"<(?:sysmsg|msg|appmsg)\b", candidate, re.IGNORECASE
    ):
        return True, "", None
    m = _XML_ENVELOPE_PREFIX_RE.match(candidate)
    if not m:
        return False, raw_text, None
    xml_body = candidate[candidate.find("<") :].strip()
    if not _XML_STRUCTURE_HINT_RE.search(xml_body):
        return False, raw_text, None
    if len(xml_body) > _MAX_XML_PAYLOAD_CHARS or _XML_DOCTYPE_OR_ENTITY_RE.search(xml_body):
        return True, "", None

    def _first_text(node: ET.Element, *paths: str) -> str:
        for p in paths:
            el = node.find(p)
            if el is not None and el.text and el.text.strip():
                # ET already unescaped XML entities once; strip invisible/PUA without double-unescaping
                return _strip_invisible_only(el.text.strip())
        return ""

    root: ET.Element | None = None
    try:
        root = ET.fromstring(xml_body)
    except ET.ParseError:
        with contextlib.suppress(ET.ParseError):
            root = ET.fromstring(_escape_bare_xml_amps(xml_body))

    if root is None:
        # Genuinely truncated/unparseable XML: linear extraction for <appmsg>, drop known noise
        if re.search(r"<(?:sysmsg|revokemsg|pat|voipmsg)\b", xml_body, re.I):
            return True, "", None
        if re.search(r"<appmsg\b", xml_body, re.I):
            title = _linear_extract_xml_tag(xml_body, "title")
            des = _linear_extract_xml_tag(xml_body, "des")
            url_cand = _linear_extract_xml_tag(xml_body, "url")
            url = url_cand if re.match(r"^https?://", url_cand, re.I) else None
            app_type = _linear_extract_xml_tag(xml_body, "type")
            if app_type == "6" and title:
                return True, f"[文件] {title}", url
            if title or url:
                prefix = "[分享链接]" if (url or app_type == "5") else "[分享]"
                parts = [
                    f"{prefix} {title}" if title else prefix,
                    des if des and des != title else "",
                    url or "",
                ]
                return True, "\n".join(p for p in parts if p).strip(), url
        if re.search(r"<(?:emoji|img|videomsg|voicemsg)\b", xml_body, re.I):
            return True, "", None
        return False, raw_text, None

    tag_name = root.tag.casefold().split("}")[-1]
    recall = root.find(".//revokemsg")
    if tag_name == "sysmsg" or recall is not None:
        if (references is not None and tag_name == "sysmsg" and recall is not None
                and root.findall(".//revokemsg") == [recall] and recall in list(root)
                and (target := _unique_reference(recall))):
            references["recalled_source_id"] = target
        return True, "", None

    appmsg = root if tag_name == "appmsg" else root.find(".//appmsg")
    if appmsg is not None:
        title = _first_text(appmsg, "title")
        des = _first_text(appmsg, "des")
        url = _first_text(appmsg, "url") or None
        if url and not re.match(r"^https?://", url, re.I):
            url = None
        refer = appmsg.find("refermsg")
        if refer is not None and title:
            if references is not None:
                multiple = root.findall(".//refermsg") != [refer]
                if not multiple and (target := _unique_reference(refer)):
                    references["reply_to_id"] = target
                    # A linked quote must follow the target's current visibility.
                    return True, title, url
                if multiple or any(str(f.tag).casefold().endswith("id") for f in refer.iter()):
                    references["ambiguous_quote"] = "1"
                    return True, title, url
            q_sender = _first_text(refer, "displayname")
            q_body = _first_text(refer, "content")
            if q_body:
                q_handled, q_clean, _ = _extract_xml_message_payload(q_body, _depth=_depth + 1)
                q_body = q_clean if q_handled else q_body
            if q_body:
                quote = f"{q_sender}: {q_body}" if q_sender else q_body
                return True, f"[回复「{quote[:180]}」] {title}", url
            return True, title, url
        app_type = _first_text(appmsg, "type")
        if app_type == "6" and title:
            return True, f"[文件] {title}", url
        if title or url:
            prefix = "[分享链接]" if (url or app_type == "5") else "[分享]"
            parts = [
                f"{prefix} {title}" if title else prefix,
                des if des and des != title else "",
                url or "",
            ]
            return True, "\n".join(p for p in parts if p).strip(), url
        return True, "", None

    loc = root.find(".//location")
    if loc is not None:
        label = _strip_invisible_only(str(loc.attrib.get("poiname") or loc.attrib.get("label") or "")).strip()
        if label:
            return True, f"[位置] {label}", None

    # Legitimate plain text like `<msg>hello world</msg>` with no child elements or attributes
    if len(root) == 0 and not root.attrib and root.text and root.text.strip():
        return False, raw_text, None
    return True, "", None


def _clean_chat_text(
    raw_text: str, *, references: dict[str, str] | None = None,
) -> tuple[str, str | None, bool]:
    """Sanitize control/PUA/bidi artifacts, unescape explicit HTML entities, and clean raw XML envelopes.

    Returns `(cleaned_text, extracted_url, xml_handled)`.
    """
    if not raw_text:
        return "", None, False
    handled, xml_clean, xml_url = _extract_xml_message_payload(raw_text, references=references)
    if handled:
        cleaned = _strip_invisible_only(xml_clean).strip()
        clean_url = _strip_invisible_only(xml_url).strip() if xml_url else None
        return cleaned, clean_url or None, True
    cleaned = _strip_invisible_and_pua(raw_text).strip()
    return cleaned, None, False


def _resolve_session_policy(
    *,
    session_id: str,
    session_name: str,
    allowlist: dict[str, Any],
    explicit_project: str | None = None,
) -> tuple[PrivacyTier | None, str | None]:
    keys = {session_id.casefold(), session_name.casefold()}
    aliases = allowlist.get("session_aliases") or {}
    keys.update(v.strip().casefold() for k, v in aliases.items() if k.strip().casefold() in keys)
    excluded = {v.strip().casefold() for v in allowlist.get("exclude_sessions", [])}
    tiers = {tier for k, tier in allowlist.get("session_tiers", {}).items() if k.strip().casefold() in keys}
    if not tiers and any(item.casefold() in keys for item in allowlist.get("allow_sessions", [])):
        tiers.add(allowlist.get("default_allowed_tier", "shareable"))
    if keys & excluded or "local_only" in tiers:
        return None, None
    tier: PrivacyTier = "redacted" if "redacted" in tiers else "shareable"

    project = explicit_project
    if not project:
        pmap = allowlist.get("project_map") or {}
        for k, v in pmap.items():
            if k.casefold() in keys:
                project = str(v)
                break
    return tier, project


def _extract_rich_archive_message(
    msg: dict[str, Any],
) -> tuple[str, str | None, str | None, str, dict[str, str]]:
    """Keep native references separate from the sanitized message text."""
    msg_type = str(msg.get("type") or msg.get("msgType") or "text").strip().casefold()
    raw_base = str(msg.get("content") or msg.get("text") or "").strip()
    refs: dict[str, str] = {}
    base_text, xml_url, _ = _clean_chat_text(raw_base, references=refs)

    # 1. Voice message transcription
    transcript = str(
        msg.get("transcript") or msg.get("voiceText") or msg.get("asrText") or msg.get("transcription") or ""
    ).strip()
    if transcript and (not base_text or base_text in {"[语音]", "[Voice]"}):
        base_text = f"[语音转写] {transcript}"

    # 2. Shared link / article / link card
    raw_explicit_url = str(msg.get("url") or msg.get("linkUrl") or msg.get("link") or "").strip() or None
    shared_url = xml_url or (_strip_invisible_and_pua(raw_explicit_url).strip() if raw_explicit_url else None)
    link_title = str(msg.get("title") or msg.get("linkTitle") or "").strip()
    link_desc = str(msg.get("description") or msg.get("des") or "").strip()
    if isinstance(msg.get("linkCard"), dict):
        lc = msg["linkCard"]
        lc_url = str(lc.get("url") or "").strip()
        shared_url = shared_url or (_strip_invisible_and_pua(lc_url).strip() if lc_url else None)
        link_title = link_title or str(lc.get("title") or "").strip()
        link_desc = link_desc or str(lc.get("description") or "").strip()
    if shared_url and (not base_text or base_text in {"[链接]", "[卡片]"}):
        parts = [f"[分享链接] {link_title}" if link_title else "[分享链接]", link_desc, shared_url]
        base_text = "\n".join(p for p in parts if p)
    elif shared_url and base_text and shared_url not in base_text:
        base_text = f"{base_text}\n{shared_url}".strip()

    # 3. File / Attachment reference
    file_name = str(msg.get("fileName") or msg.get("filename") or "").strip()
    if file_name and (not base_text or base_text in {"[文件]", "[File]"}):
        base_text = f"[文件] {file_name}"

    # 4. Quote / Reply context (`referMsg`, `quoteContent`, `quotedContent`, `quotedSender`, `quotedMessage`)
    quote_text: str | None = None
    refer = msg.get("referMsg") or msg.get("quotedMessage") or msg.get("quote")
    if isinstance(refer, dict):
        q_sender = _clean_chat_label(str(refer.get("senderName") or refer.get("sender") or refer.get("displayName") or ""))
        q_body_raw = str(refer.get("content") or refer.get("text") or "").strip()
        q_body, _, _ = _clean_chat_text(q_body_raw)
        if q_body:
            quote_text = f"{q_sender}: {q_body}" if q_sender else q_body
    elif isinstance(refer, str) and refer.strip():
        q_body, _, _ = _clean_chat_text(refer.strip())
        quote_text = q_body or None
    if not quote_text:
        qc_raw = str(msg.get("quotedContent") or msg.get("quoteContent") or msg.get("quotedText") or "").strip()
        qs = _clean_chat_label(str(msg.get("quotedSender") or ""))
        if qc_raw:
            qc, _, _ = _clean_chat_text(qc_raw)
            if qc:
                quote_text = f"{qs}: {qc}" if qs else qc

    # Prefer a native link to a second copy of quoted text. Check both the
    # JSON envelope and the embedded card before accepting an unambiguous ID.
    targets = [msg.get(k) for k in ("replyToMessageId", "replyTo", "reply_to", "quoteId")]
    if isinstance(refer, dict):
        targets.extend(refer.get(k) for k in ("messageId", "platformMessageId", "serverId", "svrId", "id"))
    targets.append(refs.get("reply_to_id"))
    candidates = {str(t).strip() for t in targets if t is not None and t != ""}
    if candidates or refs.get("ambiguous_quote"):
        quote_text = None
        if len(candidates) == 1 and not refs.get("ambiguous_quote"):
            target = next(iter(candidates))
            if re.fullmatch(r"[A-Za-z0-9_-]{1,120}", target) and target not in {"0", "True", "False"}:
                refs["reply_to_id"] = target
            else:
                refs["ambiguous_quote"] = "1"
        else:
            refs["ambiguous_quote"] = "1"

    # 5. Location message fields
    loc_poi = str(msg.get("locationPoiname") or msg.get("locationLabel") or "").strip()
    if loc_poi and (not base_text or base_text in {"[位置]", "[Location]"}):
        base_text = f"[位置] {loc_poi}"

    if quote_text and base_text and quote_text not in base_text:
        base_text = f"[回复「{quote_text[:180]}」] {base_text}"

    # Extract embedded URL if no explicit shared_url
    if not shared_url and base_text:
        m = _URL_IN_TEXT_RE.search(base_text)
        if m:
            shared_url = _strip_invisible_only(m.group(0)).rstrip(".,;:!?)'\"`")

    return base_text, shared_url, quote_text, msg_type or "text", refs


def _extract_standard_chat_records(
    payload: dict[str, Any],
    *,
    default_sid: str,
    default_name: str,
) -> tuple[str, str, str, bool, list[dict[str, Any]]]:
    """Parse standard structured chat archive JSON (`meta`, `members`, `messages`)."""
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    platform = str(meta.get("platform") or "chat").strip().casefold() or "chat"
    session_id = str(
        meta.get("groupId") or meta.get("sessionId") or meta.get("id") or meta.get("name") or default_sid
    ).strip()
    session_name = str(meta.get("name") or session_id or default_name).strip()
    is_group = str(meta.get("type") or "").casefold() == "group" or "@chatroom" in session_id

    members_by_id: dict[str, dict[str, Any]] = {}
    for mem in payload.get("members") or []:
        if not isinstance(mem, dict):
            continue
        pid = str(mem.get("platformId") or mem.get("id") or "").strip()
        if not pid:
            continue
        dname = str(
            mem.get("groupNickname") or mem.get("remark") or mem.get("accountName") or pid
        ).strip()
        members_by_id[pid] = {
            "name": dname,
            "is_self": _sender_flag(mem.get("isSelf")) or _sender_flag(mem.get("isMe")),
        }

    records: list[dict[str, Any]] = []
    for idx, msg in enumerate(payload.get("messages") or [], 1):
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        # Standard archive non-text type codes: 5=emoji, 80=system, 99=recalled
        if mtype in {5, 80, 99, "system", "recall", "sticker"}:
            continue
        sender_key = str(msg.get("sender") or msg.get("senderId") or "").strip()
        minfo = members_by_id.get(sender_key) or {}
        sender_name = str(msg.get("accountName") or msg.get("senderName") or minfo.get("name") or sender_key or "unknown")
        is_self = _sender_flag(msg.get("isSelf")) or _sender_flag(minfo.get("is_self"))
        text, shared_url, quote_text, kind_tag, refs = _extract_rich_archive_message(msg)
        if mtype == 1 and not text and not refs:
            continue
        if mtype == 4 and not text and msg.get("fileName"):
            text = f"[文件] {msg['fileName']}"

        platform_id = str(
            msg.get("serverId") or msg.get("msgSvrId") or msg.get("platformMessageId") or msg.get("id") or ""
        ).strip()
        local_id = str(msg.get("localId") or "").strip() or None
        records.append(
            {
                "platform_id": platform_id or None,
                "local_id": local_id,
                "record_index": idx,
                "ts": msg.get("timestamp") or msg.get("createTime") or msg.get("time"),
                "sender": sender_name,
                "is_self": is_self,
                "text": text,
                "url": shared_url,
                "quote_text": quote_text,
                "msg_type": kind_tag,
                "references": refs,
                "session_id": session_id,
                "session_name": session_name,
                "is_group": is_group,
                "reply_to": str(msg.get("replyTo") or msg.get("quoteId") or ""),
            }
        )
    return platform, session_id, session_name, is_group, records


def looks_like_chat_thread(text: str) -> bool:
    """Return True if `text` looks like a multi-message copy-pasted or merged-forward chat thread."""
    if not text or len(text) < 20:
        return False
    lines = [ln.strip() for ln in _strip_invisible_only(text).splitlines() if ln.strip()]
    if len(lines) < 2:
        return False
    if _MERGED_GROUP_HDR_RE.match(lines[0]) or _MERGED_DM_HDR_RE.match(lines[0]):
        return True
    header_hits = 0
    for ln in lines[:40]:
        if (
            _CHAT_HEADER_SENDER_FIRST_RE.match(ln)
            or _CHAT_INLINE_TS_FIRST_RE.match(ln)
            or _CHAT_QUOTED_SENDER_HDR_RE.match(ln)
            or _CHAT_INLINE_SENDER_FIRST_RE.match(ln)
        ):
            header_hits += 1
            if header_hits >= 2:
                return True
    return False


def _source_zone(name: str | None) -> datetime.tzinfo | None:
    """None uses the OS time zone at the message date, including historical DST."""
    if name is None or not name.strip():
        return None
    name = name.strip()
    if name in {"UTC", "Z"}:
        return datetime.UTC
    offset = re.fullmatch(r"(?:UTC)?([+-])(\d{2}):?(\d{2})", name)
    if offset:
        h, m = int(offset[2]), int(offset[3])
        if m >= 60 or h > 14 or (h == 14 and m):
            raise ValueError("时区偏移无效。请使用 UTC±HH:MM。")
        return datetime.timezone(datetime.timedelta(minutes=(h * 60 + m) * (-1 if offset[1] == "-" else 1)))
    if len(name) <= 96 and re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", name):
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    raise ValueError("无法识别原始时区。请使用 Asia/Shanghai 或 UTC±HH:MM。")


def parse_pasted_chat_text(
    raw_text: str,
    *,
    session_name: str | None = None,
    session_id: str | None = None,
    is_group: bool | None = None,
    allowlist: dict[str, Any] | None = None,
    project: str | None = None,
    self_names: set[str] | None = None,
    reference_date: datetime.date | None = None,
    source_timezone: str | None = None,
    connector: str = "chat-for-agent/chat-paste",
    import_filename: str = "pasted_chat.txt",
    detected_platform: str | None = None,
    manual_import: bool = False,
) -> list[RawEventIn]:
    """Parse copy-pasted or merged-forward plain text chat threads into `RawEventIn`."""
    policy = allowlist or load_chat_allowlist(None)
    merged_self = {s.casefold() for s in (self_names or {"self", "me", "我"})}
    merged_self.update(s.casefold() for s in (policy.get("self_names") or []))

    lines = _INVISIBLE_AND_PUA_RE.sub("", raw_text).replace("\r\n", "\n").replace("\r", "\n").splitlines()
    detected_name = (session_name or "").strip()
    detected_group = is_group
    default_zone = _source_zone(source_timezone)
    cur_date = reference_date or datetime.datetime.now(default_zone).date()

    parsed_msgs: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None

    def _flush_active() -> None:
        nonlocal active
        if active is None:
            return
        body = "\n".join(active["body_lines"]).strip()
        if body:
            quote_text = None
            qm = _CHAT_QUOTE_BLOCK_RE.match(body)
            if qm:
                quote_text = qm.group("quote").strip()
                reply_body = qm.group("reply").strip()
                body = f"[回复「{quote_text[:180]}」] {reply_body}" if reply_body else body
            active["text"] = body
            active["quote_text"] = quote_text
            parsed_msgs.append(active)
        active = None

    def _resolve_ts(match: re.Match[str]) -> dict[str, Any]:
        nonlocal cur_date
        date_str, time_str, offset = match["date"], match["time"], match["offset"]
        if date_str:
            parts = [int(p) for p in re.split(r"[-/]", date_str)]
            if len(parts) == 3:
                cur_date = datetime.date(parts[0], parts[1], parts[2])
            elif len(parts) == 2:
                cur_date = datetime.date(cur_date.year, parts[0], parts[1])
        tparts = [int(p) for p in time_str.split(":")]
        hh = tparts[0]
        mm = tparts[1]
        ss = tparts[2] if len(tparts) > 2 else 0
        zone = _source_zone(offset) if offset else default_zone
        wall = datetime.datetime(cur_date.year, cur_date.month, cur_date.day, hh, mm, ss)
        dt = wall.replace(tzinfo=zone)
        epoch = dt.timestamp()
        local = datetime.datetime.fromtimestamp(epoch, zone)
        if local.replace(tzinfo=None) != wall:
            raise ValueError("该时间在所选时区不存在。请检查夏令时或填写明确的 UTC 偏移。")
        if not offset and dt.replace(fold=1).timestamp() != epoch:
            raise ValueError("该时间在夏令时切换时出现两次。请在时间后标注 UTC 偏移，例如 01:30-04:00。")
        # Existing naive pastes used UTC wall time in their identity. Preserve
        # that ID across upgrades while storing the actual instant for new rows.
        ts = int(epoch * 1000)
        return {
            "ts": ts,
            "fingerprint_ts": ts if offset else int(wall.replace(tzinfo=datetime.UTC).timestamp() * 1000),
            "source_time": dt.astimezone(zone).isoformat(),
        }

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            if active is not None and active["body_lines"]:
                active["body_lines"].append("")
            continue

        # Check merged-forward title on initial lines before first message
        if not parsed_msgs and active is None:
            gm = _MERGED_GROUP_HDR_RE.match(stripped)
            if gm:
                if not detected_name:
                    detected_name = gm.group(1).strip()
                if detected_group is None:
                    detected_group = True
                continue
            dm = _MERGED_DM_HDR_RE.match(stripped)
            if dm:
                if not detected_name:
                    detected_name = f"{dm.group(1).strip()} · {dm.group(2).strip()}"
                if detected_group is None:
                    detected_group = False
                continue

        ddm = _DATE_DIVIDER_RE.match(stripped)
        if ddm:
            _flush_active()
            cur_date = datetime.date(int(ddm.group(1)), int(ddm.group(2)), int(ddm.group(3)))
            continue

        m_wf_txt = _CHAT_QUOTED_SENDER_HDR_RE.match(stripped)
        if m_wf_txt:
            _flush_active()
            active = {
                "sender": m_wf_txt.group("sender").strip(),
                **_resolve_ts(m_wf_txt),
                "body_lines": [],
            }
            continue

        m_inline_ts = _CHAT_INLINE_TS_FIRST_RE.match(stripped)
        if m_inline_ts:
            _flush_active()
            active = {
                "sender": m_inline_ts.group("sender").strip(),
                **_resolve_ts(m_inline_ts),
                "body_lines": [m_inline_ts.group("body").strip()] if m_inline_ts.group("body").strip() else [],
            }
            continue

        m_inline_sender = _CHAT_INLINE_SENDER_FIRST_RE.match(stripped)
        if m_inline_sender:
            _flush_active()
            active = {
                "sender": m_inline_sender.group("sender").strip(),
                **_resolve_ts(m_inline_sender),
                "body_lines": [m_inline_sender.group("body").strip()],
            }
            continue

        m_hdr = _CHAT_HEADER_SENDER_FIRST_RE.match(stripped)
        if m_hdr:
            _flush_active()
            active = {
                "sender": m_hdr.group("sender").strip(),
                **_resolve_ts(m_hdr),
                "body_lines": [],
            }
            continue

        if active is not None:
            active["body_lines"].append(raw_line.rstrip())

    _flush_active()

    if not parsed_msgs:
        return []

    final_name = _clean_chat_label(detected_name or Path(import_filename).stem) or "微信会话"
    if detected_group is None:
        distinct_senders = {m["sender"].casefold() for m in parsed_msgs}
        detected_group = len(distinct_senders) >= 3
    if session_id and session_id.strip():
        final_sid = _clean_chat_label(session_id) or session_id.strip()
    else:
        sid_hash = hashlib.sha1(final_name.encode("utf-8")).hexdigest()[:12]
        final_sid = f"wx_paste_{sid_hash}"

    batch_sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16]
    records: list[dict[str, Any]] = []
    for idx, msg in enumerate(parsed_msgs, 1):
        text = msg["text"]
        records.append(
            {
                "platform_id": None,
                "local_id": str(idx),
                "record_index": idx,
                "ts": msg["ts"],
                "fingerprint_ts": msg["fingerprint_ts"],
                "source_time": msg["source_time"],
                "sender": msg["sender"],
                "is_self": msg["sender"].casefold() in merged_self,
                "text": text,
                "url": None,
                "quote_text": msg.get("quote_text"),
                "msg_type": "text",
                "session_id": final_sid,
                "session_name": final_name,
                "is_group": bool(detected_group),
                "reply_to": "",
            }
        )

    return _records_to_raw_events(
        records,
        detected_platform=detected_platform or "wechat",
        unspecified_platform=manual_import and not detected_platform,
        default_session_id=final_sid,
        default_session_name=final_name,
        default_is_group=bool(detected_group),
        policy=policy,
        explicit_project=project,
        self_low=merged_self,
        batch_sha256=batch_sha,
        import_filename=import_filename,
        connector_override=connector,
    )


class _ChatHTMLMessageParser(HTMLParser):
    """Lightweight stdlib HTML parser for exported HTML chat transcripts."""

    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self._text_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "template", "svg"}:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = True
        elif t in {"br", "p", "div", "li", "tr", "h1", "h2", "h3"}:
            self._text_chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "template", "svg"}:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = False
        elif t in {"p", "div", "li", "tr"}:
            self._text_chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title += data
        else:
            self._text_chunks.append(data)

    def extracted_text(self) -> str:
        raw = "".join(self._text_chunks)
        lines = [ln.strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


def _records_to_raw_events(
    raw_records: list[dict[str, Any]],
    *,
    detected_platform: str,
    default_session_id: str,
    default_session_name: str,
    default_is_group: bool,
    policy: dict[str, Any],
    explicit_project: str | None,
    self_low: set[str],
    batch_sha256: str,
    import_filename: str,
    connector_override: str | None = None,
    require_complete: bool = False,
    unspecified_platform: bool = False,
) -> list[RawEventIn]:
    events: list[RawEventIn] = []
    source_name = "wechat" if detected_platform == "wechat" else f"im.{detected_platform}"
    if not _valid_chat_policy(policy):
        raise ValueError("Chat capture settings are unavailable. Repair the exclusions before importing.")
    connector = connector_override or f"chat-for-agent/{detected_platform}"
    device_id = default_device_id()
    occurrence_counter: dict[tuple[str, int, str, str], int] = {}

    for fallback_idx, rec in enumerate(raw_records, 1):
        refs = dict(rec.get("references") or {})
        text, xml_url, xml_handled = _clean_chat_text(str(rec.get("text") or ""), references=refs)
        recall = refs.get("recalled_source_id")
        if recall:
            text = "[Message withdrawn]"
        if _is_chat_noise(text):
            continue
        t_start = _parse_ts_ms(rec.get("ts"))
        if t_start <= 0:
            if require_complete:
                raise ValueError("Message has no usable timestamp")
            continue

        sid = _clean_chat_label(str(rec.get("session_id") or default_session_id)) or str(default_session_id)
        sname = _clean_chat_label(str(rec.get("session_name") or default_session_name)) or sid
        is_grp = bool(rec.get("is_group")) if "is_group" in rec else default_is_group
        sender = _clean_chat_label(str(rec.get("sender") or "unknown")) or "unknown"
        is_self = _sender_flag(rec.get("is_self")) or sender.casefold() in self_low
        actor = "system" if recall else "self" if is_self else sender
        tier, resolved_proj = _resolve_session_policy(
            session_id=sid,
            session_name=sname,
            allowlist=policy,
            explicit_project=explicit_project,
        )
        if tier is None and not recall:
            continue

        # Overlap-safe deterministic ID strategy (Issue #7):
        # 1) Genuine platform/server ID -> stable across overlapping exports.
        # 2) Missing platform ID (or only batch-local 1..N `localId`) -> deterministic content+ts+sender+occ fingerprint.
        platform_id = str(rec.get("platform_id") or "").strip()
        local_id = str(rec.get("local_id") or "").strip() or None
        record_index = int(rec.get("record_index") or fallback_idx)
        if recall:
            tier = "local_only"
            id_kind = "withdrawal"
            locator_anchor = f"withdrawn-{recall}"
            source_id = f"{detected_platform}:{sid}:withdrawn:{recall}"
        elif platform_id:
            source_id = f"{detected_platform}:{sid}:{platform_id}"
            id_kind = "platform_id"
            locator_anchor = platform_id
        else:
            norm_text = " ".join(text.split())
            fingerprint_ts = int(rec.get("fingerprint_ts", t_start))
            occ_key = (sid, fingerprint_ts, sender.casefold(), norm_text)
            occ = occurrence_counter.get(occ_key, 0) + 1
            occurrence_counter[occ_key] = occ
            fp = hashlib.sha256(
                f"{detected_platform}|{sid}|{fingerprint_ts}|{sender.casefold()}|{norm_text}|{occ}".encode()
            ).hexdigest()[:20]
            source_id = f"{detected_platform}:{sid}:fp:{fp}"
            id_kind = "content_fingerprint"
            locator_anchor = f"fp-{fp}"

        day_str = datetime.datetime.fromtimestamp(t_start / 1000.0, tz=datetime.UTC).strftime("%Y%m%d")
        if rec.get("source_time"):
            day_str = rec["source_time"][:10].replace("-", "")
        ep_hash = hashlib.sha1(f"{detected_platform}:{sid}:{day_str}".encode()).hexdigest()[:14]

        content: dict[str, Any] = {
            "title": f"{sname} · {actor}",
            "text": text,
        }
        raw_rec_url = str(rec.get("url") or "").strip()
        clean_rec_url = _strip_invisible_and_pua(raw_rec_url).strip() if raw_rec_url else None
        eff_url = (xml_url or clean_rec_url) if xml_handled else (clean_rec_url or xml_url)
        if not eff_url:
            um_clean = _URL_IN_TEXT_RE.search(text)
            if um_clean:
                eff_url = _strip_invisible_only(um_clean.group(0)).rstrip(".,;:!?)'\"`")
        if eff_url:
            content["url"] = str(eff_url)

        context: dict[str, Any] = {
            "platform": detected_platform,
            "session_id": sid,
            "session_name": sname,
            "is_group": is_grp,
            "reply_to": None if refs.get("ambiguous_quote") else (
                str(refs.get("reply_to_id") or rec.get("reply_to") or "") or None
            ),
            "id_kind": id_kind,
            "import_batch_sha256": batch_sha256,
            "import_filename": import_filename,
            "record_index": record_index,
        }
        # Keep the historical namespace for native IDs, ACLs, references and
        # tombstones. It is not evidence that the user imported from WeChat.
        locator_scheme = detected_platform
        if unspecified_platform and detected_platform == "wechat" and not rec.get("platform_declared"):
            context["platform_declared"] = False
            locator_scheme = "chat-import"
        if rec.get("source_time"):
            context["source_time"] = rec["source_time"]
        if recall:
            context.update(recalled=True, recalled_source_id=recall)
            content = {"title": "Message withdrawn", "text": text}
        elif context["reply_to"]:
            context["reply_to_id"] = context["reply_to"]
        if local_id:
            context["local_id"] = local_id
        if rec.get("quote_text") and not recall and not context["reply_to"] and not refs.get("ambiguous_quote"):
            cleaned_quote, _, _ = _clean_chat_text(str(rec["quote_text"]))
            if cleaned_quote:
                context["quote_text"] = cleaned_quote[:400]
        if rec.get("msg_type") and rec["msg_type"] != "text":
            context["msg_type"] = str(rec["msg_type"])

        events.append(
            RawEventIn(
                source=source_name,
                kind="message_recall" if recall else "message",
                t_start=t_start,
                t_end=t_start,
                actor=actor,
                device_id=device_id,
                project=resolved_proj,
                episode_id=f"ep_chat_{ep_hash}",
                content=content,
                context=context,
                provenance={
                    "connector": connector,
                    "source_id": source_id,
                    "source_hash": batch_sha256,
                    "locator": f"{locator_scheme}://{sid}#{locator_anchor}",
                    "extra": {
                        "batch_sha256": batch_sha256,
                        "record_index": record_index,
                        "id_kind": id_kind,
                    },
                },
                privacy={
                    "tier": tier,
                    "device_bound": True,
                    "locked": tier != "shareable",
                    "pii_tags": [],
                },
            )
        )
    return events


def _parse_chat_bytes(
    raw_bytes: bytes,
    *,
    filename: str,
    platform_hint: str = "auto",
    allowlist: dict[str, Any] | None = None,
    project: str | None = None,
    self_names: set[str] | None = None,
    require_complete: bool = False,
    manual_import: bool = False,
) -> list[RawEventIn]:
    policy = allowlist or load_chat_allowlist(None)
    self_low = {s.casefold() for s in (self_names or {"self", "me", "我"})}
    self_low.update(s.casefold() for s in (policy.get("self_names") or []))
    suffix = Path(filename).suffix.casefold()
    stem = Path(filename).stem
    batch_sha = hashlib.sha256(raw_bytes).hexdigest()[:16]

    # ZIP archive bundle containing multiple exports
    if suffix == ".zip":
        all_events: list[RawEventIn] = []
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            count = 0
            total_decompressed = 0
            for info in zf.infolist():
                if info.is_dir():
                    continue
                inner_name = info.filename
                if inner_name.startswith(("/", "\\")) or ".." in Path(inner_name).parts:
                    continue
                if Path(inner_name).name.startswith(".") or "__MACOSX" in Path(inner_name).parts:
                    continue
                if Path(inner_name).name.casefold() in _SKIP_META_FILENAMES:
                    continue
                inner_suffix = Path(inner_name).suffix.casefold()
                if inner_suffix not in _SUPPORTED_CHAT_SUFFIXES - {".zip"}:
                    continue
                remaining_budget = _MAX_ZIP_TOTAL_BYTES - total_decompressed
                if remaining_budget <= 0:
                    if require_complete:
                        raise ValueError("Chat archive exceeds the total size limit")
                    break
                member_cap = min(_MAX_ZIP_MEMBER_BYTES, remaining_budget)
                if info.file_size > member_cap:
                    if require_complete:
                        raise ValueError("Chat archive member exceeds the size limit")
                    continue
                count += 1
                if count > _MAX_ZIP_FILES:
                    if require_complete:
                        raise ValueError("Too many chat archive members")
                    break
                member_bytes = _read_zip_member_bounded(zf, info, member_cap)
                if member_bytes is None:
                    if require_complete:
                        raise ValueError("Unavailable chat archive member")
                    continue
                total_decompressed += len(member_bytes)
                try:
                    all_events.extend(
                        _parse_chat_bytes(
                            member_bytes,
                            filename=Path(inner_name).name,
                            platform_hint=platform_hint,
                            allowlist=policy,
                            project=project,
                            self_names=self_names,
                            require_complete=require_complete,
                            manual_import=manual_import,
                        )
                    )
                except (ValueError, KeyError, UnicodeDecodeError):
                    if require_complete:
                        raise
                    continue
        return all_events

    text_content = _decode_chat_bytes(raw_bytes)

    if suffix in {".txt", ".md"}:
        return parse_pasted_chat_text(
            text_content,
            session_name=stem,
            allowlist=policy,
            project=project,
            self_names=self_names,
            connector="chat-for-agent/chat-text",
            import_filename=filename,
            detected_platform=platform_hint if platform_hint != "auto" else None,
            manual_import=manual_import,
        )

    if suffix in {".html", ".htm"}:
        hp = _ChatHTMLMessageParser()
        hp.feed(text_content)
        return parse_pasted_chat_text(
            hp.extracted_text(),
            session_name=hp.title.strip() or stem,
            allowlist=policy,
            project=project,
            self_names=self_names,
            connector="chat-for-agent/chat-html",
            import_filename=filename,
            detected_platform=platform_hint if platform_hint != "auto" else None,
            manual_import=manual_import,
        )

    raw_records: list[dict[str, Any]] = []
    session_id = stem
    session_name = stem
    is_group = False
    detected_platform = platform_hint if platform_hint != "auto" else "wechat"
    unspecified_platform = manual_import and platform_hint == "auto"

    if suffix == ".csv":
        for idx, row in enumerate(csv.DictReader(io.StringIO(text_content), strict=require_complete), 1):
            pid = str(
                row.get("serverId")
                or row.get("server_id")
                or row.get("msgSvrId")
                or row.get("id")
                or ""
            ).strip()
            msg_text = str(
                row.get("content")
                or row.get("text")
                or row.get("message")
                or row.get("内容")
                or row.get("消息内容")
                or ""
            )
            raw_records.append(
                {
                    "platform_id": pid or None,
                    "local_id": row.get("localId") or row.get("local_id") or f"row_{idx}",
                    "platform_declared": row.get("platform"),
                    "record_index": idx,
                    "ts": (
                        row.get("timestamp")
                        or row.get("time")
                        or row.get("date")
                        or row.get("时间")
                        or row.get("发送时间")
                    ),
                    "sender": (
                        row.get("sender")
                        or row.get("speaker")
                        or row.get("from")
                        or row.get("发送者")
                        or row.get("发言人")
                        or "unknown"
                    ),
                    "is_self": str(row.get("is_self") or row.get("isSend") or "").casefold() in {"1", "true", "yes"},
                    "text": msg_text,
                    "url": row.get("url") or None,
                    "session_id": row.get("session_id") or row.get("session") or row.get("会话ID") or session_id,
                    "session_name": row.get("session_name") or row.get("session") or row.get("会话") or session_name,
                    "reply_to": row.get("reply_to") or "",
                }
            )
    elif suffix == ".jsonl":
        archive_meta: dict[str, Any] | None = None
        archive_members: list[dict[str, Any]] = []
        archive_msgs: list[dict[str, Any]] = []
        for idx, line in enumerate(text_content.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if not isinstance(obj, dict):
                if require_complete:
                    raise ValueError("Expected a chat object on every JSONL line")
                continue
            if obj.get("_type") == "header" and isinstance(obj.get("meta"), dict):
                archive_meta = obj["meta"]
                continue
            if obj.get("_type") == "member":
                archive_members.append(obj)
                continue
            if obj.get("_type") == "message" and archive_meta is not None:
                archive_msgs.append(obj)
                continue
            # Support archive delta segment records (`op="upsert"`, `uid`, `payload`)
            if obj.get("schema") in {"chat-archive-delta/v1", "wechat-archive-delta/v1"}:
                if obj.get("op") != "upsert" or not isinstance(obj.get("payload"), dict):
                    if require_complete:
                        raise ValueError("Incomplete or unsupported chat update")
                    continue
                pl = obj["payload"]
                raw_mc = pl.get("message_content")
                if isinstance(raw_mc, dict):
                    if raw_mc.get("encoding") == "utf-8":
                        mc_text = str(raw_mc.get("value") or "")
                    else:
                        continue
                else:
                    mc_text = str(raw_mc or "")
                # Skip binary/non-text system records unless text
                ltype = int(pl.get("local_type") or 1) & 0xFFFFFFFF
                if ltype in {3, 43, 47, 10000, 10002}:
                    continue
                sess_u = str(pl.get("session_username") or session_id)
                send_u = str(pl.get("sender_username") or "unknown")
                pid = str(pl.get("server_id") or obj.get("uid") or "").strip()
                raw_records.append(
                    {
                        "platform_id": pid or None,
                        "local_id": str(pl.get("local_id") or f"wa_{idx}"),
                        "platform_declared": obj.get("schema") == "wechat-archive-delta/v1",
                        "record_index": idx,
                        "ts": pl.get("create_time"),
                        "sender": send_u,
                        "is_self": send_u.casefold() in self_low,
                        "text": mc_text,
                        "url": None,
                        "session_id": sess_u,
                        "session_name": sess_u,
                        "is_group": "@chatroom" in sess_u,
                        "reply_to": "",
                    }
                )
                continue

            pid = str(
                obj.get("serverId")
                or obj.get("server_id")
                or obj.get("msgSvrId")
                or obj.get("platformMessageId")
                or obj.get("id")
                or ""
            ).strip()
            text_val, shared_url, quote_text, kind_tag, refs = _extract_rich_archive_message(obj)
            raw_records.append(
                {
                    "platform_id": pid or None,
                    "local_id": obj.get("localId") or obj.get("local_id") or f"line_{idx}",
                    "platform_declared": obj.get("platform"),
                    "record_index": idx,
                    "ts": obj.get("createTime") or obj.get("create_time") or obj.get("timestamp") or obj.get("time") or obj.get("t_start"),
                    "sender": (
                        obj.get("senderDisplayName")
                        or obj.get("senderName")
                        or obj.get("speaker")
                        or obj.get("sender")
                        or obj.get("from")
                        or "unknown"
                    ),
                    "is_self": any(_sender_flag(obj.get(k)) for k in ("isSelf", "is_self", "isSend")),
                    "text": text_val,
                    "url": shared_url,
                    "quote_text": quote_text,
                    "msg_type": kind_tag,
                    "references": refs,
                    "session_id": obj.get("sessionId") or obj.get("session_id") or session_id,
                    "session_name": obj.get("sessionName") or obj.get("session_name") or session_name,
                    "reply_to": obj.get("replyToMessageId") or obj.get("replyTo") or obj.get("reply_to") or "",
                }
            )
        if archive_meta is not None and archive_msgs:
            unspecified_platform = False
            detected_platform, session_id, session_name, is_group, cl_recs = _extract_standard_chat_records(
                {"meta": archive_meta, "members": archive_members, "messages": archive_msgs},
                default_sid=session_id,
                default_name=session_name,
            )
            raw_records.extend(cl_recs)
    else:
        payload = json.loads(text_content)
        if require_complete:
            messages = payload.get("messages") if isinstance(payload, dict) else payload
            if not isinstance(messages, list) or any(not isinstance(msg, dict) for msg in messages):
                raise ValueError("Expected an array of message objects")
        if isinstance(payload, dict) and isinstance(payload.get("messages"), list):
            # 1) Standard structured chat archive JSON (`meta` + `members`)
            if isinstance(payload.get("chatlab"), dict) or (
                isinstance(payload.get("meta"), dict) and isinstance(payload.get("members"), list)
            ):
                unspecified_platform = False
                detected_platform, session_id, session_name, is_group, raw_records = _extract_standard_chat_records(
                    payload,
                    default_sid=session_id,
                    default_name=session_name,
                )
            # 2) Session-envelope JSON export (`session`, `displayName`, `senderDisplayName`, `senders[]`)
            elif isinstance(payload.get("session"), dict):
                sess = payload["session"]
                explicit_plat = str(payload.get("platform") or sess.get("platform") or "").strip().casefold()
                detected_platform = explicit_plat or (platform_hint if platform_hint != "auto" else "wechat")
                session_id = str(sess.get("accountId") or sess.get("wxid") or sess.get("id") or stem)
                if explicit_plat or sess.get("wxid") or session_id.endswith("@chatroom"):
                    unspecified_platform = False
                session_name = str(
                    sess.get("displayName")
                    or sess.get("name")
                    or sess.get("remark")
                    or sess.get("nickname")
                    or session_id
                )
                is_group = bool(
                    sess.get("isGroup")
                    or str(sess.get("type") or "") in {"群聊", "group"}
                    or "@chatroom" in session_id
                )
                account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
                owner_account_id = str(account.get("wxid") or account.get("accountId") or "").strip().casefold()
                indexed_senders: dict[int, dict[str, Any]] = {}
                for s_item in payload.get("senders") or []:
                    if isinstance(s_item, dict) and s_item.get("senderID") is not None:
                        with contextlib.suppress(TypeError, ValueError):
                            indexed_senders[int(s_item["senderID"])] = s_item

                for idx, msg in enumerate(payload["messages"], 1):
                    if not isinstance(msg, dict):
                        continue
                    text_val, shared_url, quote_text, kind_tag, refs = _extract_rich_archive_message(msg)
                    platform_id = str(
                        msg.get("platformMessageId")
                        or msg.get("serverId")
                        or msg.get("server_id")
                        or msg.get("msgSvrId")
                        or msg.get("svrId")
                        or msg.get("msgId")
                        or msg.get("id")
                        or ""
                    ).strip()
                    local_id = str(msg.get("localId") or msg.get("local_id") or "").strip() or None
                    indexed_sender = None
                    if msg.get("senderID") is not None:
                        try:
                            indexed_sender = indexed_senders.get(int(msg["senderID"]))
                        except (TypeError, ValueError):
                            indexed_sender = None
                    sender_id = str(
                        msg.get("senderUsername")
                        or msg.get("senderId")
                        or msg.get("senderWxid")
                        or (indexed_sender or {}).get("accountId")
                        or ""
                    ).strip().casefold()
                    sender_name = str(
                        msg.get("senderDisplayName")
                        or msg.get("senderName")
                        or (indexed_sender or {}).get("displayName")
                        or msg.get("sender")
                        or msg.get("senderUsername")
                        or "unknown"
                    )
                    is_self_msg = bool(
                        _sender_flag(msg.get("isSelf"))
                        or _sender_flag(msg.get("isSend"))
                        or (owner_account_id and sender_id == owner_account_id)
                    )
                    raw_records.append(
                        {
                            "platform_id": platform_id or None,
                            "local_id": local_id,
                            "record_index": idx,
                            "ts": msg.get("createTime") or msg.get("timestamp") or msg.get("time"),
                            "sender": sender_name,
                            "is_self": is_self_msg,
                            "text": text_val,
                            "url": shared_url,
                            "quote_text": quote_text,
                            "msg_type": kind_tag,
                            "references": refs,
                            "session_id": session_id,
                            "session_name": session_name,
                            "is_group": is_group,
                            "reply_to": msg.get("replyToMessageId") or msg.get("replyTo") or msg.get("quoteId") or "",
                        }
                    )
            else:
                # 3) Generic desktop JSON export (`{"name", "type", "id", "messages": [...]}`)
                explicit_plat = str(payload.get("platform") or "").strip().casefold()
                detected_platform = explicit_plat or (platform_hint if platform_hint != "auto" else "chat")
                session_id = str(payload.get("id") or stem)
                session_name = str(payload.get("name") or session_id)
                is_group = "group" in str(payload.get("type") or "").casefold()
                for idx, msg in enumerate(payload["messages"], 1):
                    if not isinstance(msg, dict) or msg.get("type") == "service":
                        continue
                    text_val = _flatten_rich_text_segments(msg.get("text"))
                    um = _URL_IN_TEXT_RE.search(text_val)
                    pid = str(msg.get("id") or "").strip()
                    raw_records.append(
                        {
                            "platform_id": pid or None,
                            "local_id": f"msg_{idx}",
                            "record_index": idx,
                            "ts": msg.get("date_unixtime") or msg.get("date"),
                            "sender": msg.get("from") or msg.get("actor") or "unknown",
                            "is_self": _sender_flag(msg.get("is_self")),
                            "text": text_val,
                            "url": um.group(0) if um else None,
                            "session_id": session_id,
                            "session_name": session_name,
                            "is_group": is_group,
                            "reply_to": msg.get("reply_to_message_id") or "",
                        }
                    )
        elif isinstance(payload, list):
            for idx, msg in enumerate(payload, 1):
                if not isinstance(msg, dict):
                    continue
                text_val, shared_url, quote_text, kind_tag, refs = _extract_rich_archive_message(msg)
                pid = str(
                    msg.get("serverId") or msg.get("msgSvrId") or msg.get("id") or ""
                ).strip()
                raw_records.append(
                    {
                        "platform_id": pid or None,
                        "local_id": msg.get("localId") or f"item_{idx}",
                        "platform_declared": msg.get("platform"),
                        "record_index": idx,
                        "ts": msg.get("createTime") or msg.get("timestamp") or msg.get("date"),
                        "sender": msg.get("senderName") or msg.get("sender") or msg.get("from") or "unknown",
                        "is_self": _sender_flag(msg.get("isSelf")) or _sender_flag(msg.get("is_self")),
                        "text": text_val,
                        "url": shared_url,
                        "quote_text": quote_text,
                        "msg_type": kind_tag,
                        "references": refs,
                        "session_id": msg.get("sessionId") or msg.get("session_id") or session_id,
                        "session_name": msg.get("sessionName") or msg.get("session_name") or session_name,
                        "reply_to": msg.get("replyTo") or msg.get("reply_to") or "",
                    }
                )

    return _records_to_raw_events(
        raw_records,
        detected_platform=detected_platform,
        default_session_id=session_id,
        default_session_name=session_name,
        default_is_group=is_group,
        policy=policy,
        explicit_project=project,
        self_low=self_low,
        batch_sha256=batch_sha,
        require_complete=require_complete,
        import_filename=filename,
        unspecified_platform=unspecified_platform,
    )


def parse_chat_export_file(
    path: Path,
    *,
    platform_hint: str = "auto",
    allowlist: dict[str, Any] | None = None,
    project: str | None = None,
    self_names: set[str] | None = None,
    require_complete: bool = False,
    manual_import: bool = False,
) -> list[RawEventIn]:
    """Parse a structured chat JSON, JSONL, TXT/MD, HTML, ZIP, or CSV archive safely."""
    return _parse_chat_bytes(
        _read_regular_file_bounded(path),
        filename=path.name,
        platform_hint=platform_hint,
        allowlist=allowlist,
        project=project,
        self_names=self_names,
        require_complete=require_complete,
        manual_import=manual_import,
    )


def promote_clipboard_chat_threads(
    store: Any,
    *,
    allowlist: dict[str, Any] | None = None,
    limit: int = 500,
    bundle_filters: tuple[str, ...] | None = None,
    detected_platform: str = "wechat",
) -> dict[str, int]:
    """Opt-in bridge: parse structured multi-message chat threads already in Clip for Agent.

    Promoted messages follow the same session exclusions as file imports
    and link back to the originating clipboard event via `relation='derived_from'`.
    """
    policy = allowlist or load_chat_allowlist(None)
    clips = store.list_raw(sources=["clipboard"], limit=limit, agent=False)
    scanned = 0
    matched = 0
    created = 0
    existing = 0

    for clip in clips:
        ctx = clip.get("context") or {}
        bundle = str(ctx.get("app_bundle") or "").casefold()
        if bundle_filters is not None and not any(tok in bundle for tok in bundle_filters):
            continue
        scanned += 1
        text = str((clip.get("content") or {}).get("text") or "")
        if not looks_like_chat_thread(text):
            continue
        ref_dt = datetime.datetime.fromtimestamp(
            int(clip.get("t_start") or 0) / 1000.0
        ).date()
        events = parse_pasted_chat_text(
            text,
            allowlist=policy,
            reference_date=ref_dt,
            connector="chat-for-agent/chat-clipboard",
            import_filename=f"clip_{clip['id']}.txt",
            detected_platform=detected_platform,
        )
        if not events:
            continue
        matched += 1
        for ev in events:
            ev.links.append(
                EventLinkInput(
                    target_id=clip["id"],
                    relation="derived_from",
                    confidence=1.0,
                    evidence="structured chat thread copied via Clip for Agent",
                )
            )
        res = store.ingest_batch(events)
        created += int(res.get("created", 0))
        existing += int(res.get("existing", 0))

    return {
        "clipboard_chat_scanned": scanned,
        "clipboard_wechat_scanned": scanned,
        "threads_matched": matched,
        "created": created,
        "existing": existing,
    }


_FORMAT_PRIORITY: dict[str, int] = {
    ".json": 0,
    ".jsonl": 1,
    ".csv": 2,
    ".txt": 3,
    ".md": 4,
    ".html": 5,
    ".htm": 6,
    ".zip": 7,
}
_SKIP_SCAN_DIRS = frozenset(
    {
        "media",
        "images",
        "image",
        "files",
        "video",
        "videos",
        "voice",
        "audio",
        "emoji",
        "sticker",
        "stickers",
        "avatars",
        "avatar",
        "assets",
        "static",
        ".git",
        "node_modules",
    }
)
_SKIP_META_FILENAMES = frozenset({"chat_allowlist.json", "browser_config.json", "config.json", "manifest.json"})


class ChatInboxCollector:
    """Chat for Agent dropbox collector syncing exported multi-format IM chat archives."""

    name = "chat"
    source = "chat"

    def __init__(
        self,
        *,
        inbox_dir: Path | None = None,
        allowlist_path: Path | None = None,
        data_dir: Path | None = None,
    ):
        self.inbox_dir = Path(inbox_dir or default_chat_inbox_dir(data_dir)).expanduser()
        self.allowlist_path = (
            Path(allowlist_path).expanduser()
            if allowlist_path
            else (self.inbox_dir / "chat_allowlist.json")
        )

    def _scan_roots(self, allowlist: dict[str, Any]) -> list[Path]:
        roots = [self.inbox_dir]
        for raw in allowlist.get("watch_dirs") or []:
            p = Path(raw).expanduser()
            if p.is_dir() and p not in roots:
                roots.append(p)
        return roots

    def _discover_files(self, allowlist: dict[str, Any] | None = None) -> list[Path]:
        """Discover chat export files while pruning media folders and deduplicating sibling formats.

        When a directory contains sibling exports of the exact same conversation in multiple
        formats (e.g. `chat.jsonl`, `chat.csv`, `chat.txt`), keep only the highest-fidelity
        structured format per `(directory, stem)` to prevent duplicate ingestion.
        """
        policy = allowlist if allowlist is not None else load_chat_allowlist(self.allowlist_path)
        candidates: list[Path] = []
        seen: set[Path] = set()
        for root in self._scan_roots(policy):
            if not root.is_dir() or root.is_symlink():
                continue
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dpath = Path(dirpath)
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if not d.startswith(".")
                    and d.casefold() not in _SKIP_SCAN_DIRS
                    and not (dpath / d).is_symlink()
                )
                for fname in sorted(filenames):
                    if fname.startswith(".") or fname.casefold() in _SKIP_META_FILENAMES:
                        continue
                    p = dpath / fname
                    if p.suffix.casefold() not in _SUPPORTED_CHAT_SUFFIXES or p.is_symlink():
                        continue
                    try:
                        st = p.lstat()
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        rp = p.resolve()
                    except OSError:
                        continue
                    if rp not in seen:
                        seen.add(rp)
                        candidates.append(p)

        # Deduplicate sibling files with identical `(parent, stem)` keeping highest-fidelity format
        best_by_stem: dict[tuple[Path, str], Path] = {}
        dirs_with_structured: set[Path] = set()
        for p in candidates:
            parent = p.parent.resolve()
            sfx = p.suffix.casefold()
            if sfx in {".json", ".jsonl", ".csv", ".txt", ".md"}:
                dirs_with_structured.add(parent)
            key = (parent, p.stem.casefold())
            prev = best_by_stem.get(key)
            if prev is None or _FORMAT_PRIORITY.get(sfx, 99) < _FORMAT_PRIORITY.get(prev.suffix.casefold(), 99):
                best_by_stem[key] = p

        # Skip viewer-shell `index.html` when structured exports already exist in the same folder
        files = [
            p
            for p in best_by_stem.values()
            if not (
                p.name.casefold() in {"index.html", "index.htm"}
                and p.parent.resolve() in dirs_with_structured
            )
        ]
        files.sort(key=lambda p: str(p))
        return files

    def doctor(self) -> dict[str, Any]:
        allowlist = load_chat_allowlist(self.allowlist_path)
        files = self._discover_files(allowlist)
        return {
            "collector": self.name,
            "source": self.source,
            "available": self.inbox_dir.is_dir() or bool(files),
            "inbox_dir": str(self.inbox_dir),
            "watch_dirs": list(allowlist.get("watch_dirs") or []),
            "export_files_found": len(files),
            "excluded_sessions": len(allowlist.get("exclude_sessions") or []),
            "config_error": bool(allowlist.get("config_error")),
            "supported_formats": sorted(_SUPPORTED_CHAT_SUFFIXES),
            "privacy_default": "shareable",
            "device_bound": True,
        }

    def sync(self, sink: HubSink, checkpoints: CheckpointBackend) -> SyncReport:
        report = SyncReport(collector=self.name, source=self.source)
        def retry() -> None:
            report.status = "degraded"
            report.skipped_errors += 1
            if not report.errors:
                report.errors.append("Unreadable, incomplete or changing chat archive. Checkpoint retained for retry.")

        allowlist = load_chat_allowlist(self.allowlist_path)
        files = self._discover_files(allowlist)
        if allowlist.get("config_error"):
            report.status = "degraded"
            report.errors.append("Chat exclusions unavailable. Capture paused until settings are repaired.")
            report.skipped_errors = 1
            return report
        if not files:
            report.status = "unconfigured" if not self.inbox_dir.is_dir() else "ok"
            report.message = "No chat export archives available"
            return report

        for path in files:
            report.sources_scanned += 1
            try:
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode) or is_placeholder(path, st):
                    raise OSError("Chat archive is unavailable")
                source_key = f"chat:{path.resolve(strict=True)}"
            except OSError:
                retry()
                continue
            cp = checkpoints.get(self.name, source_key)
            if (
                cp
                and cp.get("inode") == st.st_ino
                and cp.get("file_size") == st.st_size
                and cp.get("mtime_ns") == st.st_mtime_ns
                and isinstance(cp.get("cursor"), dict)
                and cp["cursor"].get("validated_ctime_ns") == st.st_ctime_ns
            ):
                report.sources_unchanged += 1
                continue
            try:
                # An interactive preview may display a valid subset. A durable
                # inbox checkpoint needs a stable and fully parsed snapshot.
                events = parse_chat_export_file(path, allowlist=allowlist, require_complete=True)
                if _archive_signature(path.lstat()) != _archive_signature(st):
                    raise OSError("Archive was replaced")
            except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError, csv.Error, zipfile.BadZipFile):
                retry()
                continue
            delivered = 0
            for idx in range(0, len(events), 500):
                chunk = events[idx : idx + 500]
                res = sink.emit_batch(self.name, chunk)
                if not report.complete(res, len(chunk)):
                    report.status = "degraded"
                    report.skipped_errors += 1
                    report.errors.append("Incomplete message archive receipt. Retry required.")
                    break
                delivered += len(chunk)
                report.events_emitted += len(chunk)
                report.add_receipt(res)
            if delivered != len(events):
                continue
            try:
                if _archive_signature(path.lstat()) != _archive_signature(st):
                    raise OSError("Archive changed during delivery")
            except OSError:
                retry()
                continue
            checkpoints.put(
                self.name,
                source_key,
                inode=st.st_ino,
                file_size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                cursor={"events": len(events), "validated_ctime_ns": st.st_ctime_ns},
            )
            report.watermark = str(st.st_mtime_ns)
        return report


# Platform-neutral alias used by the core Workbench paste importer
# Backward-compatible aliases (prefer the platform-neutral helpers above)
looks_like_wechat_thread = looks_like_chat_thread
parse_wechat_pasted_text = parse_pasted_chat_text


def promote_wechat_clipboard_threads(
    store: Any,
    *,
    allowlist: dict[str, Any] | None = None,
    limit: int = 500,
) -> dict[str, int]:
    """Deprecated compatibility alias for `promote_clipboard_chat_threads`."""
    return promote_clipboard_chat_threads(
        store,
        allowlist=allowlist,
        limit=limit,
        bundle_filters=("wechat", "xinwechat"),
        detected_platform="wechat",
    )
