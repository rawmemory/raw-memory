"""Prevent an otherwise faithful voice summary from adding an unsupported deadline.

This screen checks explicit dates and clock times. Passing it is not a semantic
entailment test. The separate speaker and exact-quote checks still apply.
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterable
from typing import Any

from .audio_highlights import reviewed_words
from .curation_safety import citations
from .evidence_visibility import blob_store_for_conn, has_raw_blob_col, resolve_row_body
from .recording_calendar import recording_zone
from .temporal import _resolve_relative_match

_WEEKDAY = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_NUMBER = r"[\d零〇一二两三四五六七八九十廿]{1,4}"
_CN_HOUR = r"[零〇一二两三四五六七八九十廿]{1,3}"
_CN_MIN = (
    r"(?:半|一刻|三刻|"
    r"(?:零[一二三四五六七八九]|[一二三四五]十[一二三四五六七八九]?|\d{1,2})分?|"
    r"[零〇一二两三四五六七八九十]{1,3}分)"
)
_DATE = re.compile(
    r"(?<!\d)(?:\d{4}[-./])?\d{1,2}[-/]\d{1,2}(?!\d)|"
    rf"(?:{_NUMBER}年)?{_NUMBER}月(?:{_NUMBER}[日号號]?)?|{_NUMBER}[日号號]|"
    r"(?:上上|下下|上|下|本|这)?个?(?:周|星期|礼拜)[一二三四五六日天末1-7]|"
    r"(?:上上|下下|上|下|本|这)个?(?:周|星期|月|礼拜)|"
    r"大前天|大后天|[前昨今明后]天|[昨今明后][早晚夜]|上午|下午|中午|傍晚|凌晨|晚上|早上|"
    rf"(?<!\d)\d{{1,2}}(?:点|時|时)(?:半|一刻|三刻|\d{{1,2}}分?|[零〇一二两三四五六七八九十]{{1,3}}分?)?|"
    rf"{_CN_HOUR}(?:点|時|时){_CN_MIN}?|"
    r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?:\s?[ap]m)?(?!\d)|"
    rf"\b(?:{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,\s*\d{{4}})?|"
    rf"\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}(?:\s+\d{{4}})?|"
    rf"(?:(?:last|next|this)\s+)?{_WEEKDAY}|(?:last|next|this)\s+(?:week|month|year)|"
    r"the day after tomorrow|the day before yesterday|yesterday|today|tomorrow|tonight|"
    r"morning|afternoon|evening|noon|midnight|\d{1,2}\s?[ap]m)\b",
    re.I,
)
_CN_CLOCK_RE = re.compile(rf"^({_CN_HOUR})(点|時|时)(.*)$")
_CN_DEFAULT_CLOCK_HOURS = frozenset(
    {
        "零",
        "〇",
        "七",
        "八",
        "九",
        "十",
        "十一",
        "十二",
        "十三",
        "十四",
        "十五",
        "十六",
        "十七",
        "十八",
        "十九",
        "二十",
        "二十一",
        "二十二",
        "二十三",
        "二十四",
        "廿",
        "廿一",
        "廿二",
        "廿三",
        "廿四",
    }
)
_CN_MID_HOURS = frozenset({"二", "两", "三", "四", "五", "六"})
_CN_ENUM_BEFORE = re.compile(
    r"(?:第|这|那|共|总共|一共|以下|如下|以上|总结了?|汇总了?|梳理了?|提了|提出了?|说了|讲了|"
    r"聊了|列了|列出|列举|分了?|分为|分成|包括|包含|涵盖|涉及|强调了?|指出|补充了?|新增了?|"
    r"增加了?|少了|多了|差了?|有)$"
)
_CN_ENUM_AFTER = re.compile(
    r"^(?:建议|意见|问题|结论|想法|要求|原因|原则|内容|方面|事项|理由|变化|区别|优势|不足|"
    r"需求|目标|核心|关键|重点|要点|思考|体会|心得|经验|教训|难点|痛点|亮点|特点|特性|注意事项|共识)"
)
_CN_TIME_ANCHOR_BEFORE = re.compile(
    r"(?:"
    r"凌晨|早上|早晨|清早|清晨|一大早|上午|中午|午间|下午|傍晚|晚上|晚间|夜里|深夜|半夜|"
    r"大前天|大后天|[前昨今明后]天|[昨今明后][早晚夜]|"
    r"(?:周|星期|礼拜)[一二三四五六日天末1-7]|"
    r"[\d零〇一二两三四五六七八九十廿][日号號]"
    r")$"
)
_CN_ONE_CLOCK_BEFORE = re.compile(
    r"(?:"
    r"凌晨|早上|早晨|清早|清晨|一大早|上午|中午|午间|下午|傍晚|晚上|晚间|夜里|深夜|半夜|"
    r"大前天|大后天|[前昨今明后]天|[昨今明后][早晚夜]|"
    r"(?:周|星期|礼拜)[一二三四五六日天末1-7]|"
    r"[\d零〇一二两三四五六七八九十廿][日号號]|"
    r"约在?|定[在于]|将于|改[到在]|改期[到至]|推迟到|延迟到|延后到|推[到至]|延[到至]|提前到|"
    r"排[到在]|约到|等到|忙到|干到|弄到|做到|开到|聊到|写到|睡到|一直到|直到|快到|"
    r"(?<![学看遇找想拿收听买查得碰感])[到至]|"
    r"大概|大约|差不多|将近|临近|赶在|截至|截止|最晚|最早|每天|每日|每晚|从"
    r")$"
)
_CN_CLOCK_BEFORE = re.compile(
    r"(?:"
    r"凌晨|早上|早晨|清早|清晨|一大早|上午|中午|午间|下午|傍晚|晚上|晚间|夜里|深夜|半夜|"
    r"大前天|大后天|[前昨今明后]天|[昨今明后][早晚夜]|"
    r"(?:周|星期|礼拜)[一二三四五六日天末1-7]|"
    r"[\d零〇一二两三四五六七八九十廿][日号號]|"
    r"在|计划|预计|准备|安排|定[在于]|将于|"
    r"约在?|改[到在]|改期[到至]|推迟到|延迟到|延后到|推[到至]|延[到至]|提前到|"
    r"排[到在]|约到|等到|忙到|干到|弄到|做到|开到|聊到|写到|睡到|一直到|直到|快到|"
    r"(?<![学看遇找想拿收听买查得碰感])[到至]|"
    r"大概|大约|差不多|将近|临近|赶在|截至|截止|最晚|最早|每天|每日|每晚|从"
    r")$"
)
_CN_ONE_CLOCK_AFTER = re.compile(
    r"^(?:"
    r"钟|鐘|整|半|一刻|三刻|许|許|左右|前后|之前|之后|以前|以后|"
    r"多|几|幾|"
    r"开会|見|见|出发|集合|上线|发布|交付|截止|下班|上班|起床|睡觉|午休|起飞|落地|发车|到站|开始|结束|碰头|碰一下|对一下|沟通|面试|答辩|汇报|"
    r"在.{0,8}(?:见|開會|开会|出发|集合|碰|等)|"
    r":\d{2}"
    r")"
)
_CN_CLOCK_AFTER = re.compile(
    r"^(?:"
    r"钟|鐘|整|半|一刻|三刻|许|許|左右|前后|之前|之后|以前|以后|"
    r"多|几|幾|"
    r"提交|发|去|给|打|交|找|签|买|吃|回|来|走|到|等|做|看|聊|写|开|关|进|出|赶|接|送|飞|跑|约|考|播|讲|"
    r"开会|見|见|出发|集合|上线|发布|交付|截止|下班|上班|起床|睡觉|午休|起飞|落地|发车|到站|开始|结束|碰头|碰一下|对一下|沟通|面试|答辩|汇报|"
    r"在.{0,8}(?:见|開會|开会|出发|集合|碰|等)|"
    r":\d{2}"
    r")"
)
_CN_CLOCK_STRICT_AFTER = re.compile(r"^(?:钟|鐘|整|半|一刻|三刻|许|許|:\d{2})")
_CN_ONE_QUANT_BEFORE = re.compile(
    r"(?:早|晚|快|慢|差|好|有|了|多|少|再|更|微|略|大|小|高|低|轻|重|长|短|近|远|这|那|每|几|哪|加|给|带|留|花|省|抽|腾)$"
)
_CN_POINT_REL_AFTER = re.compile(r"^(?:前|后|後)(?![端提面景置进排期台])")


def _is_cn_clock_match(tok: str, before: str, after: str) -> bool:
    cm = _CN_CLOCK_RE.fullmatch(tok)
    if not cm:
        return True
    num, unit, suffix = cm.groups()
    before_s = before.rstrip()
    after_s = after.lstrip()
    if before_s.endswith("第"):
        return False
    if tok == "一点" and after_s.startswith("点"):
        return False
    if unit in ("时", "時") and num == "一" and (
        (suffix == "半" and after_s.startswith("会")) or after_s.startswith("半会")
    ):
        return False
    if suffix:
        return not (
            num == "一"
            and suffix == "十分"
            and before_s.endswith(("差", "好", "有", "了", "这", "那"))
        )
    if unit in ("时", "時"):
        return bool(
            _CN_TIME_ANCHOR_BEFORE.search(before_s) or _CN_CLOCK_STRICT_AFTER.search(after_s)
        )
    # "一点" is genuinely ambiguous ("a little"); keep strict positive-context gating.
    if num == "一":
        if _CN_ONE_CLOCK_BEFORE.search(before_s):
            return True
        if _CN_ONE_QUANT_BEFORE.search(before_s):
            return bool(_CN_CLOCK_STRICT_AFTER.search(after_s))
        return bool(_CN_ONE_CLOCK_AFTER.search(after_s))
    has_strong_clock = bool(
        _CN_TIME_ANCHOR_BEFORE.search(before_s) or _CN_CLOCK_STRICT_AFTER.search(after_s)
    )
    is_enum = bool(_CN_ENUM_BEFORE.search(before_s) or _CN_ENUM_AFTER.search(after_s))
    if num in _CN_DEFAULT_CLOCK_HOURS:
        return has_strong_clock or not is_enum
    if num in _CN_MID_HOURS:
        if is_enum and not has_strong_clock:
            return False
        return bool(
            _CN_CLOCK_BEFORE.search(before_s)
            or _CN_CLOCK_AFTER.search(after_s)
            or _CN_POINT_REL_AFTER.search(after_s)
        )
    return bool(has_strong_clock or (_CN_CLOCK_BEFORE.search(before_s) and not is_enum))


def _tokens(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    found: set[str] = set()
    for m in _DATE.finditer(text):
        tok = m[0]
        if not _is_cn_clock_match(tok, text[: m.start()], text[m.end() :]):
            continue
        found.add(re.sub(r"\s+", " ", tok).replace("星期", "周").replace("礼拜", "周"))
    return found


def supported_dates(event: dict[str, Any]) -> set[str]:
    context = event["context"]
    text = event["body_text"]
    selected = reviewed_words(context, text)
    dates = _tokens(text if selected is None else "\n".join(selected))
    if not dates:
        return dates
    try:
        stamp = event["t_start"] / 1000
        if stamp <= 0:
            return dates
        tz = recording_zone(context)
        if tz is None:
            return dates
        local = datetime.datetime.fromtimestamp(stamp, tz)
        end = (event.get("t_end") or event["t_start"]) / 1000
        if datetime.datetime.fromtimestamp(end, tz).date() != local.date():
            # A relative day on either side of midnight is ambiguous without a word timestamp.
            return dates
        for phrase in tuple(dates):
            # A bare weekday or broad "next week" is never an exact date.
            if phrase in {"today", "今天", "tonight", "今晚"}:
                dates.add(local.date().isoformat())
            elif phrase in {"明早", "明晚"}:
                dates.add((local.date() + datetime.timedelta(days=1)).isoformat())
            elif not phrase.endswith(("week", "month", "year")):
                resolved = _resolve_relative_match(phrase, local)
                if resolved and re.fullmatch(r"\d{4}-\d{2}-\d{2} .*", resolved[0]):
                    dates.add(resolved[0][:10])
    except (TypeError, OverflowError, ValueError, OSError, KeyError):
        # A missing calendar anchor cannot supply a new date.
        pass
    return dates


_CLOSING_SAME_DAY_PERIODS = frozenset(
    {
        "today",
        "今天",
        "tonight",
        "今早",
        "今晚",
        "今夜",
        "凌晨",
        "早上",
        "上午",
        "中午",
        "下午",
        "傍晚",
        "晚上",
        "morning",
        "afternoon",
        "evening",
        "noon",
        "midnight",
    }
)


def moment_dates_match(event: dict[str, Any], fields: dict[str, Any]) -> bool:
    claims = (
        _tokens(
            "\n".join(str(fields.get(k) or "") for k in ("headline", "scene_title", "summary"))
        )
        - _CLOSING_SAME_DAY_PERIODS
    )
    return not claims or claims <= supported_dates(event)


def closing_dates_match(text: str, events: Iterable[dict[str, Any]]) -> bool:
    claims = _tokens(text) - _CLOSING_SAME_DAY_PERIODS
    for event in events:
        if not claims:
            break
        claims -= supported_dates(event)
    return not claims


def date_conflicts(
    conn: sqlite3.Connection, claims: Iterable[tuple[list[str], str, str]]
) -> set[str]:
    """Return cited voice IDs to hold back. Never scan unrelated recordings."""
    checks = []
    refs = set()
    for ids, title, body in claims:
        if ids and (tokens := _tokens(f"{title}\n{body}")):
            checks.append((ids, tokens))
            refs.update(ids)
    if not checks:
        return set()
    eff_blobs = blob_store_for_conn(conn)
    blob_col = ",r.body_blob_sha256" if has_raw_blob_col(conn) else ""
    sources = {}
    for row in conn.execute(
        f"""SELECT r.id,r.body_text{blob_col},r.event_json,r.t_start,r.t_end FROM json_each(?) x
           CROSS JOIN raw_events r ON r.id=x.value WHERE r.source='voice' AND r.deleted=0""",
        (json.dumps(sorted(refs)),),
    ):
        sources[row["id"]] = supported_dates(
            {
                "body_text": resolve_row_body(row, eff_blobs) or "",
                "t_start": row["t_start"],
                "t_end": row["t_end"],
                "context": json.loads(row["event_json"]).get("context") or {},
            }
        )
    held = set()
    for ids, tokens in checks:
        linked = sources.keys() & set(ids)
        # A date in one recording and a time in another cannot be fused to
        # create a deadline that neither recording contains.
        if linked and not any(tokens <= sources[key] for key in linked):
            held.update(linked)
    return held


def draft_date_conflicts(
    conn: sqlite3.Connection, draft: dict[str, Any], allowed: set[str]
) -> tuple[set[str], set[str]]:
    """A bad proposed decision cannot suppress an independent, verbatim memory."""
    memories = date_conflicts(
        conn,
        (
            (citations(m, allowed), str(m.get("title") or ""), str(m.get("body") or ""))
            for m in draft.get("memories") or []
            if isinstance(m, dict)
        ),
    )
    changes = date_conflicts(
        conn,
        (
            (
                citations(item, allowed),
                str(item.get("topic") or ""),
                str(item.get("statement") or ""),
            )
            for section in ("decisions", "superseded_decisions")
            for item in draft.get(section) or []
            if isinstance(item, dict)
        ),
    )
    return memories, changes
