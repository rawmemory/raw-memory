"""Recognize a named subject in authorized pack candidates, never as an access grant."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

from .anchors import is_valid_issue_tracker_key
from .bilingual import bilingual_concept_ids
from .tokenizer import extract_salient_query_units, normalize_text, score_query_salience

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
    r"(?:落地|交付|研发|开发)?(?:进展|进度)(?:到了)?|(?:开发|研发)?阶段|近况|现状|状态|情况|动态|"
    r"怎么样|如何|到哪(?:一步|里|儿)?|整体|顺利|最新|更新|"
    r"\b(?:status|progress(?:ing)?|updates?|going|doing|(?:coming|moving) along|stands?|latest|"
    r"overview|briefing|up to date|catch me up|fill me in|shaping up|where are we at|where|state|big picture|summarize|happening)\b",
    re.ASCII,
)
# Match complete label fields, never a stem or a shared prefix. A first
# identifier is also common in subjects with no explicit field separator.
_FIELD = re.compile(r"^([^|·/:—\n]{2,64})\s*(?:[|·—]|:\s|\s/ )")
_LABEL = re.compile(r"^(?:\[([^\]\n]{2,64})\]|【([^】\n]{2,64})】|「([^」\n]{2,64})」)")
_REPOSITORY = re.compile(r"[a-z0-9][a-z0-9_.-]+/[a-z0-9][a-z0-9_.-]+")
_TICKET = r"[A-Z][A-Z0-9]{1,9}-\d{1,6}"
_TICKET_PREFIX = re.compile(rf"^(?:({_TICKET}):|\[({_TICKET})\])\s+")
_TICKET_QUERY = re.compile(rf"(?<![\w-]){_TICKET}(?![\w-])", re.ASCII | re.IGNORECASE)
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


def _project_title(title: str, requested: str) -> str:
    # In a board-only result the issue key can hide the only project label.
    # Leave an explicit ticket query and non-ticket headings intact.
    match = _TICKET_PREFIX.match(title)
    if match:
        key = match[1] or match[2]
        if key.casefold() not in requested and is_valid_issue_tracker_key(key):
            return title[match.end() :]
    return title


def project_heading(title: str, requested: str = "") -> str:
    """Read a visible project label, preserving a directly requested ticket key."""
    caption = _project_title(title, requested)
    text = normalize_text(caption[:72]).strip()
    label = _LABEL.match(text)
    if label:
        return label[label.lastindex].strip()
    repo = _REPOSITORY.match(text)
    if repo and re.match(r"\s*(?:[|·—]|:\s|$)", text[repo.end():]):
        return repo[0]
    head = _FIELD.match(text)
    if head:
        return head[1].strip()
    # A short board title can consist of the key and a single name.
    # Do not give an arbitrary sentence in another source this treatment.
    if caption != title and re.fullmatch(r"[\u3400-\u9fff]{2,20}", text):
        return text
    word = _IDENTIFIER.match(caption)
    if word and re.search("[a-z][A-Z]|[A-Za-z][0-9]", word[1]):
        return normalize_text(word[1])
    return ""


def _valid(name: str) -> bool:
    return (
        2 <= len(name) <= 64
        and not _RESERVED.fullmatch(name)
        and not name.isnumeric()
        and bool(_NAME.fullmatch(name) or _REPOSITORY.fullmatch(name))
        and (not name.isascii() or (len(name) >= 4 and bool(re.search("[a-z]", name))))
    )


_ACTIVITY = re.compile(
    r"\b(?:meetings?|minutes|reviews?|sessions?|syncs?|check-ins?|agendas?|standups?|"
    r"notes?|memos?|reports?|kick-?off|planning|launch|onboarding|follow-ups?|action items?)\b|"
    r"评审|例会|会议|纪要|周会|日报|周报|上线|需求|测试|排期|方案|验收|待办|部署|联调|通知|计划书"
)
_MEETING_KIND = re.compile(
    r"\b(?:meetings?|syncs?|stand-?ups?|check-ins?|calls?)\b|会议|例会|周会|开会", re.ASCII,
)
_MEETING = re.compile(_MEETING_KIND.pattern + r"|\b(?:agendas?|schedules?)\b|议程|行程", re.ASCII)
# The general request parser can already have removed 下 or 什么.
_MEETING_TIME = re.compile(
    r"\b(?:upcoming|when|time|have|will|soon|scheduled)\b|接\s*下?\s*来|近期|下?次|时候|几点|时间|何时",
    re.ASCII,
)
_BRANCH = re.compile(
    r"分部|分公司|分支|[东南西北]区|(?:升级|国际|海外|移动|国内|企业|校园)版|"
    r" (?:east|west|north|south|next|plus|pro|international)\b",
    re.ASCII,
)
_COMPACT = re.compile(
    r"([\u3400-\u9fff]{2,4})(?:近况|进展|进度)(?:如何|怎么样|怎样|呢)?[？?]?"
)


def compact_subject(query: str) -> str:
    """A short unspaced Chinese status question is otherwise one exact FTS term."""
    match = _COMPACT.fullmatch(query.strip())
    if match and _valid(match[1]) and not _CONSTRAINT.search(match[1]):
        return match[1]
    return ""


def _literal(name: str, titles: list[str]) -> re.Pattern[str]:
    # Mandarin does not use spaces as word boundaries. Repeated, longer
    # identifiers in titles distinguish a sibling from ordinary running text.
    suffixes = Counter()
    for title in titles:
        tail = title.partition(name)[2]
        if tail and not tail.startswith(("的", "项目", "已经", "目前")):
            suffix = re.match(r"[\u3400-\u9fff]{2}", tail)
            if suffix and not _ACTIVITY.search(suffix[0]):
                suffixes[suffix[0]] += 1
    rivals = "".join("|" + re.escape(s) for s, count in suffixes.items() if count > 1)
    return re.compile(
        rf"(?<![a-z0-9_.-]){re.escape(name)}(?![a-z0-9_-]|\.[a-z0-9]|{_BRANCH.pattern}{rivals})",
        re.ASCII,
    )


@dataclass(frozen=True)
class Overview:
    name: str
    subject: re.Pattern[str]
    channels: tuple[str, ...]
    # For a topic-specific question, the name alone is not evidence.
    topic: str = ""
    window: tuple[int, int | None] | None = None
    meetings_only: bool = False

    def accepts_kind(self, kind: str | None) -> bool:
        # Apple reminders and Lark tasks share the calendar namespace. Their
        # timestamps may represent creation, first sighting or a deadline.
        return not self.meetings_only or kind == "calendar_event"

    def matches_time(self, start: int | None, end: int | None) -> bool:
        if self.window is None:
            return True
        if start is None:
            return False
        lower, upper = self.window
        if upper is None:
            return start >= lower
        return start < upper and max(start + 1, end or start) > lower

    def in_schedule(
        self, rows: list[dict[str, Any]], ends: dict[str, int] | None = None
    ) -> list[dict[str, Any]]:
        """Filter actual event intervals, never collection or import timestamps."""
        if self.window is None:
            return rows
        selected = (
            row for row in rows if self.matches_time(
                row.get("t_start"), ends.get(row["id"]) if ends is not None else row.get("t_end")
            )
        )
        return sorted(selected, key=lambda row: row["t_start"])

    def mentions(self, text: str) -> bool:
        return self.subject.search(normalize_text(text)) is not None

    def accepts(self, source: str) -> bool:
        return not self.channels or source.partition(".")[0] in self.channels

    def different_heading(self, title: str) -> bool:
        caption = _project_title(title, self.name)
        if caption != title and not self.mentions(caption):
            return True
        heading = project_heading(title, self.name)
        title = caption
        if not heading or heading == self.name:
            return False
        if heading.startswith(self.name):
            return not self.mentions(heading) or not _ACTIVITY.search(heading[len(self.name) :])
        # A task ID may precede the subject (e.g. "DES-12: Atlas signoff").
        # Reject a different project label only for a body-only reference.
        marker = _FIELD.match(title)
        return bool(
            marker
            and _valid(heading)
            and _CODE.search(marker[1])
            and not self.mentions(title)
            and not _ACTIVITY.search(heading)
        )

    def matches_title(self, title: str) -> bool:
        return not self.different_heading(title) and self.mentions(title)

    def matches_background(self, source: str, title: str, snippet: str) -> bool:
        return (
            self.accepts(source)
            and not self.different_heading(title)
            and (self.mentions(title) or self.mentions(snippet))
        )

    @cached_property
    def _meeting_topic(self) -> str | None:
        """None for another request, empty for a general meeting request."""
        rest, count = _MEETING.subn(" ", self.topic)
        if not count:
            return None
        return _MEETING_TIME.sub(" ", rest).strip(" ？?。.,，!！")

    @cached_property
    def topic_units(self) -> list[tuple[str, str, str | tuple[str, ...]]]:
        # A meeting label alone cannot answer a question about a particular subject.
        return extract_salient_query_units(self._meeting_topic or self.topic)

    @cached_property
    def _translation(self) -> tuple[bool, set[str]]:
        zh = any(unit[0] == "zh" for unit in self.topic_units)
        return zh, bilingual_concept_ids(self._meeting_topic or self.topic, language="zh" if zh else "en")

    def supports_topic(self, source: str, title: str, text: str, *, state: str = "") -> bool:
        """Additional check for background rows without an accepted raw match."""
        units = self.topic_units
        if not units:
            return True
        # A general request for meetings names an activity, not a specific
        # topic. Its calendar label and description can be in any language.
        if self._meeting_topic == "" and source.startswith(("calendar.", "meetings.")):
            return True
        content = self.subject.sub(" ", normalize_text(f"{title}\n{text}"))
        if score_query_salience(units, body=content)[0] > 0:
            return True
        if state and score_query_salience(units, body=state)[2] == 1:
            return True
        # Match the Markdown reader's cross-language rule. A single generic
        # concept or a project slug cannot validate an unrelated background row.
        zh, concepts = self._translation
        return len(concepts) >= 2 and concepts <= bilingual_concept_ids(
            content, language="en" if zh else "zh"
        )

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


def _qualified_subject(query: str, text: str, labels: set[str], titles: list[str]) -> str:
    """Do not turn an explicit longer name into its still-visible parent."""
    for slug in _REPOSITORY.finditer(text):
        owner = slug[0].partition("/")[0]
        if (
            _valid(slug[0])
            and not text[:slug.start()].endswith("/")
            and not text[slug.end():].startswith("/")
            and (owner in labels or any(t.startswith(owner + "/") for t in titles))
        ):
            return slug[0]
    for pair in re.finditer(r"\b([A-Z][a-z]+) ([A-Z][a-z]+|[0-9]+)\b", query, re.ASCII):
        parent, extra = normalize_text(pair[1]), normalize_text(pair[2])
        common_words = (_RESERVED, _STATUS, _ACTIVITY, _SOURCE, _REQUEST)
        if parent in labels and not any(p.fullmatch(extra) for p in common_words):
            return normalize_text(pair[0])
    front = re.match(
        r"([\u3400-\u9fff]{2,16}?)(?:的?项目)?(?:最新|最近|目前|当前|现在)?"
        r"(?=(?:研发|开发|落地|交付)?(?:进展|进度)|近况|现状|状态)",
        text,
    )
    if front:
        parent = max((h for h in labels if front[1].startswith(h)), key=len, default="")
        extra = front[1][len(parent):]
        if (
            parent and _strip_request(_SOURCE.sub("", extra)).strip()
            and not _CONSTRAINT.search(extra) and not _ACTIVITY.search(extra)
        ):
            return front[1]
    return ""


def _subject(query: str, text: str, labels: set[str], titles: list[str]) -> str:
    names = {label for label in labels if label in text}
    longer = _qualified_subject(query, text, labels, titles)
    if longer and all(n in longer and n not in text.replace(longer, " ") for n in names):
        return longer
    # Prefer the longest name unless the shorter one was also requested.
    if names:
        name = max(names, key=len)
        if any(other != name and other in text.replace(name, " ") for other in names):
            return ""
        return name
    # The target header itself can disappear after a withdrawal. Preserve
    # both words in a name such as Blue River even if only Blue Waters remains.
    for match in re.finditer(r"\b[A-Z][a-z]+ [A-Z][a-z]+\b", query, re.ASCII):
        phrase = normalize_text(match[0])
        if any(t.startswith(phrase.split()[0] + " ") for t in titles):
            return phrase
    front = re.match(
        r"([\u3400-\u9fff]{2,20}?|[a-z][a-z0-9_.-]{3,})"
        r"(?=\s*(?:的?项目|的?整体|当前|目前|最近|现在|近况|进展|进度|状态|现状|情况|latest\b|$))",
        text,
    )
    if front and _valid(front[1]) and any(front[1] in t for t in titles):
        return front[1]
    # Retain the requested spelling when a similar, but non-identical, name
    # is all that is left in the recent activity list.
    for word in re.findall(r"\b[A-Z][a-z]{4,}\b", query, re.ASCII):
        name = normalize_text(word)
        if _valid(name) and any(t.startswith(name[:4]) for t in titles):
            return name
    # Match the exact prefix before interpreting channel nouns in a name.
    for label in sorted(labels, key=lambda n: (-len(n), n)):
        for n in range(len(label) - 1, 1, -1):
            prefix = label[:n]
            if prefix in text and _valid(prefix):
                return prefix
    return ""


_DATE = re.compile(
    r"\b(?:(?:next|this|last) week|(?:tomorrow|today|yesterday)(?: (?:morning|afternoon|(?:at )?(?:noon|midday)))?|next)\b|"
    r"(?:今天|明天|昨天|[本这上下]周[一二三四五六日天])(?: ?(?:上午|下午|中午))?|[本这上下]周",
    re.ASCII,
)


def _calendar_window(phrase: str, at: int) -> tuple[int, int | None]:
    if phrase == "next":
        return at, None
    # Convert both local midnights separately, including 23- and 25-hour days.
    start = datetime.fromtimestamp(at / 1000).replace(hour=0, minute=0, second=0, microsecond=0)
    part = phrase[-2:] if phrase.endswith(("上午", "下午", "中午")) else ""
    phrase = phrase.removesuffix(part).rstrip()
    if phrase.endswith((" morning", " afternoon", " noon", " midday")):
        phrase, _, part = phrase.rpartition(" ")
        phrase = phrase.removesuffix(" at")
    weekday = phrase[2] if len(phrase) == 3 and phrase[1] == "周" else ""
    phrase = phrase.removesuffix(weekday)
    days = 7 if phrase.endswith(("周", "week")) else 1
    if days == 7:
        start -= timedelta(days=start.weekday())
    if phrase in ("tomorrow", "明天", "next week", "下周"):
        start += timedelta(days=days)
    if phrase in ("yesterday", "昨天", "last week", "上周"):
        start -= timedelta(days=days)
    if weekday:
        start += timedelta(days="一二三四五六日".index(weekday.replace("天", "日")))
        days = 1
    # Local noon is 11:00–13:00. Keep the existing halves unchanged.
    if part in ("中午", "noon", "midday"):
        start += timedelta(hours=11)
        end = start + timedelta(hours=2)
    else:
        if part in ("下午", "afternoon"):
            start += timedelta(hours=12)
        end = start + (timedelta(hours=12) if part else timedelta(days=days))
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


@dataclass(frozen=True)
class Agenda:
    window: tuple[int, int | None]
    meetings_only: bool


_AGENDA_FILLER = re.compile(
    r"请问|请|帮我|查一下|看一下|看看|列出|有哪些|有什么|还有|多少|安排|几点|什么时候|"
    r"时间|告诉我|[我的是有几场个要吗呢啊在]|"
    r"\b(?:what(?:['’]s)?|when|which|is|are|do|does|i|we|my|our|have|a|the|any|list|please|"
    r"show|me|on|for|scheduled|time|how|many)\b",
    re.ASCII,
)


def parse_agenda(query: str, at: int) -> Agenda | None:
    """A bare, read-only calendar question must have no leftover subject or modifier."""
    if not 2 <= len(query) <= 160:
        return None
    text = " ".join(normalize_text(query).split()).strip(" .?？。")
    when = _DATE.search(text)
    if not when:
        return None
    rest = text[:when.start()] + " " + re.sub(r"^['’]s\b", "", text[when.end():], flags=re.ASCII)
    if re.search(r"\bschedule\b", rest) and _MEETING_KIND.search(rest):
        # "Schedule a meeting" is a request to write, not to read a calendar.
        return None
    if not (_MEETING.search(rest) or re.search(_CHANNELS["calendar"], rest, re.ASCII)):
        return None
    rest = _MEETING.sub(" ", rest)
    rest = re.sub(_CHANNELS["calendar"], " ", rest, flags=re.ASCII)
    if _AGENDA_FILLER.sub(" ", rest).strip(" ,，"):
        return None
    return Agenda(_calendar_window(when[0], at), bool(_MEETING_KIND.search(text)))


def parse_overview(
    query: str, titles: Iterable[str] = (), *, context_at: int | None = None
) -> Overview | None:
    """Match a user's named overview to visible subjects. Do not issue a new search."""
    if not 2 <= len(query) <= 300:
        return None
    text = " ".join(normalize_text(query).split()).strip(".")
    original = list(titles)
    headings = [project_heading(t, text) for t in original]
    normalized = [normalize_text(_project_title(t, text)[:160]) for t in original]
    labels = {n for n in headings if _valid(n)}
    # A different issue on the same board is not a fallback for a
    # withdrawn key. Keep the requested digits, not a shared prefix.
    keys = set(_TICKET_QUERY.findall(text))
    key = next(iter(keys)) if len(keys) == 1 else ""
    if key and is_valid_issue_tracker_key(key) and any(
        (m := _TICKET_PREFIX.match(t))
        and (m[1] or m[2]).partition("-")[0].casefold() == key.partition("-")[0]
        for t in original
    ):
        name = key
    else:
        name = _subject(query, text, labels, normalized)
    if not name:
        # A withdrawal can remove the last heading for an explicit project code.
        # Keep that constraint on an otherwise complete, read-only meeting query
        # so empty results cannot fall back to unrelated recent activity.
        trimmed = query.strip()
        prefix = _IDENTIFIER.match(trimmed)
        if context_at is not None and prefix and _CODE.search(prefix[1]):
            code = normalize_text(prefix[1])
            agenda = parse_agenda(trimmed[prefix.end():], context_at)
            if _valid(code) and agenda and agenda.meetings_only:
                return Overview(
                    code, _literal(code, normalized), ("calendar",),
                    window=agenda.window, meetings_only=True,
                )
        return None
    anchor = re.compile(rf"(?<![a-z0-9_.-]){re.escape(name)}(?![a-z0-9_-]|\.[a-z0-9])")
    if not anchor.search(text):
        return None
    rest = anchor.sub(" ", text).strip()
    # Only narrow a context pack for an explicit label. Ordinary search,
    # comparisons, exclusions and general status questions keep their own scope.
    spelling = re.search(re.escape(name), query, re.IGNORECASE)
    if (
        context_at is not None and not _CONSTRAINT.fullmatch(name)
        and any(label.startswith(name) for label in labels)
        and (
            not name.isascii() or (spelling and not spelling[0].islower())
            # Typing a known code in lowercase should not discard its date filter.
            # A plain phrase like "design notes" still uses ordinary search.
            or any(
                heading == name
                and (word := _IDENTIFIER.match(_project_title(title, text).strip()))
                and normalize_text(word[1]) == name and _CODE.search(word[1])
                for heading, title in zip(headings, original, strict=True)
            )
        )
    ):
        source = _SOURCE.fullmatch(rest.strip(" ,，。.?？"))
        if source and source.lastgroup:
            return Overview(name, _literal(name, normalized), (source.lastgroup,))
        when = _DATE.search(rest)
        if when:
            remainder = _DATE.sub(" ", rest, count=1)
            requested = {m.lastgroup for m in _SOURCE.finditer(remainder)}
            if (
                not _CONSTRAINT.search(remainder)
                and requested <= {"calendar"}
                # Asking for a write-up still needs notes, transcripts and mail.
                and not re.search(r"纪要|记录|总结|摘要|汇总|\b(?:minutes|summary|transcript)\b", remainder)
                and (requested or _MEETING.search(remainder))
            ):
                topic = _strip_request(_SOURCE.sub(" ", _MEETING.sub(" ", remainder)))
                # A leftover single character may still constrain the date or subject.
                if not re.search(r"\w", _MEETING_TIME.sub(" ", topic)):
                    return Overview(
                        name, _literal(name, normalized), ("calendar",),
                        window=_calendar_window(when[0], context_at),
                        meetings_only=bool(_MEETING_KIND.search(remainder)),
                    )
    if _CONSTRAINT.search(rest) or _CONSTRAINT.fullmatch(name):
        return None
    sources = tuple(dict.fromkeys(m.lastgroup for m in _SOURCE.finditer(rest) if m.lastgroup))
    framing = _SOURCE.sub(" ", rest)
    main, _, followup = framing.partition("?")
    status = bool(_STATUS.search(main))
    repeated = headings.count(name) >= 2
    rival = any(h != name and h.startswith(name) for h in labels)
    clear_name = bool(spelling and _CODE.search(spelling[0]))
    if not rest and len(name) >= 3:
        clear_name |= (
            query[0].isupper() and (rival or name not in labels or len(normalized) > 1)
        ) or (not name.isascii() and (rival or name not in labels or len(name) >= 4))
    if not name.isascii():
        clear_name |= f"{name}项目" in text or (
            repeated and (len(name) >= 3 or (bool(rest) and rival))
        )
        # A named branch still identifies its parent when a topic word
        # follows it, e.g. a Chinese project name plus "invoice".
        if rival and len(name) >= 3:
            clear_name |= any(h.startswith(name) and _BRANCH.match(h[len(name):]) for h in labels)
    field_list = repeated and "、" in rest
    if not status and len(sources) < 2:
        # A single ordinary search word or noun in a heading isn't a project.
        # Preserve the regular stem, substring, and body-only retrieval path.
        if not clear_name and not field_list:
            return None
        if not rest:
            return Overview(name, _literal(name, normalized), ())
        # A title-cased phrase inferred from running text can be just one
        # item in a compound question. Keep the earlier topics searchable
        # unless the user or a visible heading establishes project scope.
        if (
            " " in name
            and name not in labels
            and not re.search(r"项目|\bproject\b", rest, re.ASCII)
            and _has_topic(text.partition(name)[0])
        ):
            return None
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
            # Keep requested evidence sources for agenda and meeting questions.
            channels = sources if _MEETING.search(topic) else ()
            return Overview(name, _literal(name, normalized), channels, topic)
    if not (status or len(sources) >= 2):
        return None
    return Overview(name, _literal(name, normalized), sources)


def _strip_request(fragment: str) -> str:
    return _REQUEST.sub(" ", _STATUS.sub(" ", fragment))


def _has_topic(fragment: str) -> bool:
    return bool(_TOPIC.search(_strip_request(fragment)))


_REQUEST = re.compile(
    r"请问|帮我|我想|麻烦你|可以|能否|告诉我|了解|看看|一下|这个|那个|项目|这边|"
    r"最近|目前|当前|现在|有什么|还有|哪些|什么|推进|进行得|处于|结合|对照|相关|看下|"
    r"原始|原文|证据|依据|出处|来源|引用|标明|附上|参考|根据|给出|提供|列出|说明|"
    r"分别|来自|信息|内容|总结|摘要|综合|安排|关于|一并|汇总|同步|梳理|查看|简要|简单|"
    r"整理|整合|注明|标出|一份|每条|对应|同时|需要|注意|关注|变化|给我|列举|列明|列一下|"
    r"[的了和与及请用从吗呢能是啊在有查做把跟都里下中还并我给新]|"
    r"\b(?:what['’]s|how['’]s|what|how|where|is|are|do|does|you|we|the|of|for|on|in|and|with|"
    r"from|my|this|at|to|by|a|an|any|can|could|please|right now|now|quick|project|current|"
    r"overall|full|general|recent|show|give|me|tell|cit(?:e|ing|ations?)|original|evidence|sources?|details|"
    r"bring|walk|need|know|about|everything|should|be|aware|regarding|main|all|each|three|"
    r"using|based|references?|referencing|events?|include|brief|compile|making|sure|"
    r"summarize|summary|review|check(?:ing)?|pull(?:ing)?|look(?:ing)?|through|make sure|things)\b",
    re.ASCII,
)
_TOPIC = re.compile(r"[a-z0-9_-]{2,}|[\u3400-\u9fff]{2,}")
