"""Deterministic browser evidence checks. Never infer a read from dwell alone."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

# Exact, generic status messages only. A headline or a post about loading,
# authentication or redirects remains valid content. Never match substrings.
_STATUS = frozenset({
    "请稍候", "请稍后", "请等待", "请稍等", "加载中", "正在加载", "页面加载中", "正在加载页面",
    "载入中", "正在载入", "正在跳转", "跳转中", "正在重定向", "重定向中", "空白页", "新标签页",
    "請稍候", "請稍後", "請稍等", "載入中", "正在載入", "正在重新導向", "please wait",
    "just a moment", "loading", "loading page", "loading content", "redirecting", "redirecting you",
    "new tab", "blank page", "about:blank",
})
_SPACE = re.compile(r"[\s\u200b\ufeff]+")
_URL = re.compile(r"^https?://\S+$", re.I)


def is_placeholder(value: str) -> bool:
    """Check a whole title or a short fragment, never the start of an article."""
    if not value or not value.strip():
        return True
    if _URL.fullmatch(value.strip()):
        return True
    if len(value) > 256:
        return False
    label = _SPACE.sub(" ", unicodedata.normalize("NFKC", value)).strip(" .…!。").casefold()
    return not label or label in _STATUS


def history_metadata_only(ctx: dict[str, Any], content: dict[str, Any]) -> bool:
    """Recognize the history collector's full-title + URL stub, including tiered text."""
    if ctx.get("content_source") or ctx.get("body_enriched"):
        return ctx.get("content_source") == "metadata_only"
    url = content.get("url_norm") or content.get("url")
    if not isinstance(url, str) or not _URL.fullmatch(url):
        return False
    text = str(content.get("text") or "").strip()
    title = str(content.get("title") or "").strip()
    if not text:
        return False
    blob = content.get("body_blob_sha256")
    first, sep, last = text.partition("\n")
    if not blob:
        return last == url and first[:240].strip() == title

    # Either the heading or the URL can overflow the inline preview. Match
    # the exact original blob without disk I/O. The store strips leading
    # whitespace, so a record with no heading may contain only the URL.
    size = content.get("body_char_len")
    if type(size) is not int:
        return False
    if not title and url.startswith(text):
        return any(size == len(stub) and hashlib.sha256(stub.encode()).hexdigest() == blob
                   for stub in (url, "\n" + url))
    length = size - len(url) - 1
    if sep:
        if len(first) != length or not url.startswith(last):
            return False
        heading = first
    else:
        summary = content.get("summary")
        if not isinstance(summary, str) or not len(text) <= length <= len(summary) or not summary.startswith(text):
            return False
        heading = summary[:length]
    if heading[:240].strip() != title or "\n" in heading:
        return False
    return hashlib.sha256(f"{heading}\n{url}".encode()).hexdigest() == blob


def preview(kind: str, ctx: dict[str, Any], content: dict[str, Any]) -> tuple[str, str]:
    """Return real title and body fragments without modifying the evidence."""
    raw_title = str(content.get("title") or "").strip()
    if kind in ("bookmark_change", "bookmark_reconcile"):
        # The collector labels a diff with the event type, not the bookmark name.
        return "", ""
    if kind == "excerpt":
        raw_title = raw_title.removesuffix(" · 划词摘录").removesuffix(" · 主动剪藏")
    title = "" if is_placeholder(raw_title) else raw_title[:240]
    text = str(content.get("text") or "").strip()
    if kind == "excerpt" or (kind == "content_note" and ctx.get("note_target") == "selection"):
        # A deliberately selected excerpt may itself be a URL.
        return title, text[:512]
    if kind == "bookmark" or (kind == "page_visit" and history_metadata_only(ctx, content)):
        return title, ""
    if kind == "page_visit":
        # Older imports also used "title\nURL", sometimes without a source tag.
        first, sep, rest = text.partition("\n")
        if sep and (first.strip() == raw_title or not raw_title) and _URL.fullmatch(rest.strip()):
            return title or ("" if is_placeholder(first) else first.strip()[:240]), ""
    if kind in ("page_visit", "page_read", "page_pin", "object_view"):
        # Heading and body can come from the very same DOM text nodes.
        # A duplicated heading supplies no independent evidence of a body.
        fragment = text.lstrip("# ").strip()
        if raw_title and fragment.startswith(raw_title):
            rest = fragment[len(raw_title):]
            if not rest or (rest[0].isspace() and (rest.strip() == raw_title or is_placeholder(rest))):
                return title, ""
            if not title and rest[0].isspace():
                text = rest.strip()
        if is_placeholder(fragment):
            return title, ""
    elif is_placeholder(text):
        return title, ""
    return title, text[:512]
