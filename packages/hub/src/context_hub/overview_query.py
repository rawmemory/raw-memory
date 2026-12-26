"""Recognize a named subject in authorized pack candidates, never as an access grant."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from .tokenizer import normalize_text

# A citation request names the provenance. An email need not say "email"
# and a project label can itself contain a channel name.
_CHANNELS = {
    "email": r"电子邮件|邮件|邮箱|\be-?mails?\b|\bmail\b",
    "calendar": r"日历|日程|\bcalendars?\b",
    "notes": r"笔记|备忘录|\bnotes?\b",
    "files": r"文件|文档|\b(?:files?|documents?)\b",
    "voice": r"录音|语音|\b(?:recordings?|voice)\b",
    "browser": r"网页|浏览记录|\b(?:webpages?|browser)\b",
    "ai_chat": r"对话|聊天记录|\b(?:chats?|conversations?)\b",
    "clipboard": r"剪贴板|\bclipboard\b",
}
_SOURCE = re.compile("|".join(f"(?P<{k}>{v})" for k, v in _CHANNELS.items()), re.ASCII)
_STATUS = re.compile(
    r"进展|进度|近况|现状|状态|情况|动态|怎么样|如何|到哪(?:一步|里|儿)?|整体|顺利|最新|更新|"
    r"\b(?:status|progress(?:ing)?|updates?|going|doing|coming along|stands?|latest|"
    r"overview|briefing|up to date|catch me up|fill me in|shaping up|where are we at|where|state|big picture|summarize|happening)\b",
    re.ASCII,
)
# Match complete label fields, never a stem or a shared prefix. A first
# identifier is also common in subjects with no explicit field separator.
_FIELD = re.compile(r"^([^|·/:—\n]{2,64})\s*[|·/:—]")
_IDENTIFIER = re.compile(r"^([a-zA-Z][a-zA-Z0-9_.-]{2,63})(?:\s|$)")
_NAME = re.compile(r"[\w.-]+(?: [\w.-]+){0,3}")
_RESERVED = frozenset(
    [
        "project",
        "status",
        "progress",
        "latest",
        "update",
        "updates",
        "notes",
        "calendar",
        "email",
        "today",
        "yesterday",
        "tomorrow",
        "current",
        "week",
        "year",
        "month",
        "work",
        "team",
        "everything",
        "项目",
        "邮件",
        "日历",
        "笔记",
        "最近",
        "工作",
        "今天",
        "昨天",
        "上周",
        "本周",
        "团队",
    ]
)
_EXCLUDE = re.compile(r"仅|只看|不要|排除|除了|\b(?:not|exclude|without|only|except)\b", re.ASCII)


def _heading(title: str) -> str:
    head = _FIELD.match(normalize_text(title[:72]).strip())
    if head:
        return head[1].strip()
    word = _IDENTIFIER.match(title)
    if word and re.search("[a-z][A-Z]|[A-Za-z][0-9]", word[1]):
        return normalize_text(word[1])
    return ""


def _valid(name: str) -> bool:
    return (
        2 <= len(name) <= 64
        and name not in _RESERVED
        and not name.isnumeric()
        and bool(_NAME.fullmatch(name))
        and (not name.isascii() or (len(name) >= 4 and bool(re.search("[a-z]", name))))
    )


def _literal(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w.-]){re.escape(name)}(?![\w-]|\.[a-z0-9])")


@dataclass(frozen=True)
class Overview:
    name: str
    subject: re.Pattern[str]
    channels: tuple[str, ...]
    # For a topic-specific question, the name alone is not evidence.
    topic: str = ""

    def mentions(self, text: str) -> bool:
        return self.subject.search(normalize_text(text)) is not None

    def accepts(self, source: str) -> bool:
        return not self.channels or source.partition(".")[0] in self.channels

    def matches_title(self, title: str) -> bool:
        head = _heading(title)
        if head and head != self.name and head.startswith(self.name):
            return False
        return self.mentions(title)


def parse_overview(query: str, titles: Iterable[str] = ()) -> Overview | None:
    """Identify a single literal subject, never infer a project filter or issue a new search."""
    if not 2 <= len(query) <= 300:
        return None
    text = " ".join(normalize_text(query).split()).strip(".")
    if _EXCLUDE.search(text):
        return None
    labels = {name for t in titles if (name := _heading(t)) and _valid(name)}
    if not labels:
        return None
    names = {label for label in labels if label in text}
    # A longer heading wins only when the shorter name isn't also requested.
    names = {
        n
        for n in names
        if not any(n != m and n in m and n not in text.replace(m, "") for m in names)
    }
    if len(names) > 1:
        return None
    name = names.pop() if names else ""
    # After withdrawal, only a prefix neighbour may remain in FTS. Recover
    # the literal subject from the request, never from the neighbouring data.
    if not name:
        residue = _REQUEST.sub(" ", _STATUS.sub(" ", _SOURCE.sub(" ", text)))
        name = " ".join(re.findall(r"[a-z0-9_.-]+|[\u3400-\u9fff]+", residue))
        if not _valid(name) or not any(label.startswith(name) for label in labels):
            return None
    # Reject identifier continuations, but allow Chinese question particles.
    anchor = re.compile(rf"(?<![a-z0-9_.-]){re.escape(name)}(?![a-z0-9_-]|\.[a-z0-9])")
    if not anchor.search(text):
        return None
    rest = anchor.sub(" ", text).strip()
    sources = tuple(dict.fromkeys(m.lastgroup for m in _SOURCE.finditer(rest) if m.lastgroup))
    # Multiple channel nouns (or explicit provenance wording) distinguish
    # citation requests from ordinary topics such as "email migration".
    if len(sources) == 1 and not re.search(
        r"根据|来自|原文|依据|\b(?:cite|from|evidence)\b", rest, re.ASCII
    ):
        sources = ()
    subject = _literal(name)
    if not rest or not rest.strip(" ?!。，,"):
        return Overview(name, subject, sources)
    framing = _SOURCE.sub(" ", rest)
    main, _, followup = framing.partition("?")
    overview = bool(_STATUS.search(main) or len(sources) >= 2)
    # A full overview may be followed by a list of specific questions.
    # Never promote the title alone for requests about an extra topic.
    if (
        overview
        and not _has_topic(main)
        and (
            not followup
            or not _has_topic(followup)
            or (not sources and re.search("[,、]", followup))
        )
    ):
        return Overview(name, subject, sources)
    return Overview(name, subject, sources, rest)


def _has_topic(fragment: str) -> bool:
    return bool(_TOPIC.search(_REQUEST.sub(" ", _STATUS.sub(" ", fragment))))


_REQUEST = re.compile(
    r"请问|帮我|我想|麻烦你|可以|能否|告诉我|了解|看看|一下|这个|那个|项目|这边|"
    r"最近|目前|当前|现在|有什么|还有|哪些|什么|推进|进行得|结合|对照|相关|看下|"
    r"原始|原文|证据|依据|出处|来源|引用|标明|附上|参考|根据|给出|提供|列出|说明|"
    r"分别|来自|信息|内容|总结|摘要|综合|安排|关于|一并|汇总|同步|梳理|查看|简要|简单|"
    r"整理|整合|注明|标出|一份|每条|对应|同时|需要|注意|关注|变化|给我|"
    r"[的了和与及请用从吗呢能是啊在有查做把跟都里下中还并我给新]|"
    r"\b(?:what['’]s|how['’]s|what|how|where|is|are|do|you|we|the|of|for|on|in|and|with|"
    r"from|my|this|at|to|by|a|an|any|can|could|please|right now|now|quick|project|current|"
    r"overall|full|general|recent|show|give|me|tell|cit(?:e|ing|ations?)|original|evidence|sources?|details|"
    r"bring|walk|need|know|about|everything|should|be|aware|regarding|main|all|each|three|"
    r"using|based|references?|referencing|events?|include|brief|compile|making|sure|"
    r"summarize|summary|review|check(?:ing)?|pull(?:ing)?|look(?:ing)?|through|make sure|things)\b",
    re.ASCII,
)
_TOPIC = re.compile(r"[a-z0-9_-]{2,}|[\u3400-\u9fff]{2,}")
