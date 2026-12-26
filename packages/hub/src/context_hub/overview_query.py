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
_FIELD = re.compile(r"^([^|·/:—\n]{2,64})\s*(?:[|·—]|:\s|\s/ )")
_IDENTIFIER = re.compile(r"^([a-zA-Z][a-zA-Z0-9_.-]{2,63})(?:\s|$)")
_CODE = re.compile(r"[a-z][A-Z]|[A-Za-z][0-9]|[a-zA-Z][-_.][a-zA-Z0-9]|[A-Z][a-z]+ [A-Z][a-z]+")
_NAME = re.compile(r"[\w.-]+(?: [\w.-]+){0,3}")
_RESERVED = re.compile(
    r"project|status|progress|latest|updates?|notes?|calendar|email|http[s]?|current|work|team|"
    r"everything|项目|邮件|日历|笔记|最近|工作|团队"
)
# Defer to the normal temporal and scope handling. A literal title must
# never bypass a request to narrow, exclude or compare evidence.
_CONSTRAINT = re.compile(
    r"仅|只|不要|排除|除了|忽略|跳过|不含|去掉|不包括|不看|对比|比较|"
    r"(?:上|下|本|这|本个|这个|上个|下个)(?:周|月|季度|星期)|[今明昨前后]天|"
    r"周[一二三四五六日天]|[一二三四五六七八九十两\d]+(?:天|月|日|周|年|小时|分钟)|"
    r"\b(?:skip|excluding|exclude|without|not|no|only|except|omit|ignore|avoid|minus|"
    r"compare|versus|vs|before|after|since|today|yesterday|tomorrow|last|next|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)day|"
    r"january|february|march|april|may|june|july|august|september|october|november|december|"
    r"days?|weeks?|months?|years?|hours?)\b|\b(?:19|20)\d{2}\b|://",
    re.ASCII,
)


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
        and not _RESERVED.fullmatch(name)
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

    def different_heading(self, title: str) -> bool:
        heading = _heading(title)
        return bool(heading and heading != self.name and heading.startswith(self.name))

    def matches_title(self, title: str) -> bool:
        return not self.different_heading(title) and self.mentions(title)

    def matches_field(self, text: str) -> bool:
        # One record can supply just one field of an enumerated request.
        # Match a meaningful leading bigram, not an arbitrary shared character.
        if not re.search(r"[,、]", self.topic):
            return False
        doc = normalize_text(text)
        return any(
            term[:2] in doc and _has_topic(term[:2])
            for term in re.findall(r"[\u3400-\u9fff]{2,}", _strip_request(self.topic))
        )


def _subject(text: str, labels: set[str]) -> str:
    names = {label for label in labels if label in text}
    # Prefer the longest name unless the shorter one was also requested.
    if names:
        name = max(names, key=len)
        if any(other != name and other in text.replace(name, " ") for other in names):
            return ""
        return name
    # The requested heading can disappear on withdrawal. Match its exact
    # prefix before interpreting channel nouns that may be part of the name.
    for label in sorted(labels, key=lambda n: (-len(n), n)):
        for n in range(len(label) - 1, 1, -1):
            prefix = label[:n]
            if prefix in text and _valid(prefix):
                return prefix
    return ""


def parse_overview(query: str, titles: Iterable[str] = ()) -> Overview | None:
    """Match a user's named overview to visible subjects. Do not issue a new search."""
    if not 2 <= len(query) <= 300:
        return None
    text = " ".join(normalize_text(query).split()).strip(".")
    headings = [_heading(t) for t in titles]
    labels = {n for n in headings if _valid(n)}
    name = _subject(text, labels)
    if not name:
        return None
    anchor = re.compile(rf"(?<![a-z0-9_.-]){re.escape(name)}(?![a-z0-9_-]|\.[a-z0-9])")
    if not anchor.search(text):
        return None
    rest = anchor.sub(" ", text).strip()
    if _CONSTRAINT.search(rest) or _CONSTRAINT.fullmatch(name):
        return None
    sources = tuple(dict.fromkeys(m.lastgroup for m in _SOURCE.finditer(rest) if m.lastgroup))
    framing = _SOURCE.sub(" ", rest)
    main, _, followup = framing.partition("?")
    status = bool(_STATUS.search(main))
    spelling = re.search(re.escape(name), query, re.IGNORECASE)
    repeated = headings.count(name) >= 2
    clear_name = bool(spelling and _CODE.search(spelling[0])) or (
        not name.isascii()
        and (
            f"{name}项目" in text
            or (len(name) >= 3 and (repeated or (not rest and name not in labels)))
        )
    )
    field_list = repeated and "、" in rest
    if (
        rest
        and not name.isascii()
        and repeated
        and name in labels
        and any(h != name and h.startswith(name) for h in labels)
    ):
        # Keep competing short names distinct for topic-specific questions too.
        clear_name = True
    if not status and len(sources) < 2:
        # A single ordinary search word or noun in a heading isn't a project.
        # Preserve the regular stem, substring, and body-only retrieval path.
        if not clear_name and not field_list:
            return None
        if not rest:
            return Overview(name, _literal(name), ())
    if _has_topic(main) or (followup and _has_topic(followup)):
        # Do not promote all the project rows for an additional topic. Keep a
        # stand-alone status question when followed by several new questions.
        interrogatives = re.findall(
            r"\b(?:who|what|when|where|how)\b|多少|几点|哪里|什么", followup
        )
        if not (status and not _has_topic(main) and not sources and len(interrogatives) >= 2):
            if not clear_name and not field_list:
                return None
            topic = _strip_request(_SOURCE.sub(" ", rest)).strip()
            if not topic:
                return None
            return Overview(name, _literal(name), (), topic)
    if not (status or len(sources) >= 2):
        return None
    return Overview(name, _literal(name), sources)


def _strip_request(fragment: str) -> str:
    return _REQUEST.sub(" ", _STATUS.sub(" ", fragment))


def _has_topic(fragment: str) -> bool:
    return bool(_TOPIC.search(_strip_request(fragment)))


_REQUEST = re.compile(
    r"请问|帮我|我想|麻烦你|可以|能否|告诉我|了解|看看|一下|这个|那个|项目|这边|"
    r"最近|目前|当前|现在|有什么|还有|哪些|什么|推进|进行得|结合|对照|相关|看下|"
    r"原始|原文|证据|依据|出处|来源|引用|标明|附上|参考|根据|给出|提供|列出|说明|"
    r"分别|来自|信息|内容|总结|摘要|综合|安排|关于|一并|汇总|同步|梳理|查看|简要|简单|"
    r"整理|整合|注明|标出|一份|每条|对应|同时|需要|注意|关注|变化|给我|列举|列明|列一下|"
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
