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
from .recording_calendar import recording_zone
from .temporal import _resolve_relative_match

_WEEKDAY = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_NUMBER = r"[\d零〇一二两三四五六七八九十廿]{1,4}"
_DATE = re.compile(
    r"(?<!\d)(?:\d{4}[-./])?\d{1,2}[-/]\d{1,2}(?!\d)|"
    rf"(?:{_NUMBER}年)?{_NUMBER}月(?:{_NUMBER}[日号號]?)?|{_NUMBER}[日号號]|"
    r"(?:上上|下下|上|下|本|这)?个?(?:周|星期|礼拜)[一二三四五六日天末1-7]|"
    r"(?:上上|下下|上|下|本|这)个?(?:周|星期|月|礼拜)|"
    r"大前天|大后天|[前昨今明后]天|[昨今明后][早晚夜]|上午|下午|中午|傍晚|凌晨|晚上|早上|"
    rf"{_NUMBER}(?:点|時|时)(?:半|一刻|三刻|{_NUMBER}分?)?|"
    r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?:\s?[ap]m)?(?!\d)|"
    rf"\b(?:{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,\s*\d{{4}})?|"
    rf"\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}(?:\s+\d{{4}})?|"
    rf"(?:(?:last|next|this)\s+)?{_WEEKDAY}|(?:last|next|this)\s+(?:week|month|year)|"
    r"the day after tomorrow|the day before yesterday|yesterday|today|tomorrow|tonight|"
    r"morning|afternoon|evening|noon|midnight|\d{1,2}\s?[ap]m)\b",
    re.I,
)


def _tokens(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    return {
        re.sub(r"\s+", " ", m[0]).replace("星期", "周").replace("礼拜", "周")
        for m in _DATE.finditer(text)
    }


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


def moment_dates_match(event: dict[str, Any], fields: dict[str, Any]) -> bool:
    claims = _tokens(
        "\n".join(str(fields.get(k) or "") for k in ("headline", "scene_title", "summary"))
    )
    return not claims or claims <= supported_dates(event)


_CLOSING_SAME_DAY_PERIODS = frozenset(
    {
        "today",
        "今天",
        "tonight",
        "今晚",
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
    sources = {}
    for row in conn.execute(
        """SELECT r.id,r.body_text,r.event_json,r.t_start,r.t_end FROM json_each(?) x
           CROSS JOIN raw_events r ON r.id=x.value WHERE r.source='voice' AND r.deleted=0""",
        (json.dumps(sorted(refs)),),
    ):
        sources[row["id"]] = supported_dates(
            {
                "body_text": row["body_text"] or "",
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
