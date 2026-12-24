"""Conservative eligibility checks for high-impact fields in proposed work."""

from __future__ import annotations

import re
from datetime import date

# A word such as "approved" in a question, a quoted statement, a status
# label or an instruction for later is not an owner accepting an artifact.
# Only unqualified declarations can remove a task from the open list.
_CLOSE = re.compile(
    r"(?:(?:这个|该|本次|此次)?(?:任务|需求|项目|事项)?(?:已经|已|正式)?"
    r"(?:验收通过|确认完成|验收完毕|我(?:已|已经)完成(?:了)?(?:验收|核对|该任务|这个任务|交付|提交|检查)?|已由我完成)"
    r"|(?:我(?:决定|确认)?|现在|直接|那就|已经|已)?(?:取消|作废|撤销|放弃)"
    r"(?:(?:这个|该|本次|此次|原)?(?:任务|计划|安排|发布|需求|交付|会议|约定|事项|操作))?"
    r"|算了|(?:先别|先不要|不要|不用|停止)(?:再)?(?:做|发|继续|交付|执行|发布|提交|处理|启动|开发)"
    r"|I (?:finished|approve the deliverable|confirm completion)|cancel(?:led|ed)?|do not proceed|stop work)"
    r"(?:了)?[。.!！;；\s]*",
    re.I,
)
_NOT_A_PROMISE = re.compile(
    r"我(?:来|会|准备|打算|负责)?(?:不会|不一定|也许|可能|考虑|看看能不能|试试看|不确定)"
    r"|我会(?:不会|吗)|\bI(?:'ll| will) (?:not|maybe|consider|think about|see if|try to)\b",
    re.I,
)
_DATE = re.compile(
    r"(?<![\d./-])(?:20\d{2}[-/.年])?(?:1[0-2]|0?[1-9])[-/.月](?:3[01]|[12]\d|0?[1-9])(?:日|号)?(?![\d./-])"
    r"|(?:下下|下|这|本)?(?:周|星期)[一二三四五六日天]|今天|明天|后天|今晚|明晚"
    r"|\b(?:today|tomorrow|(?:next )?(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b",
    re.I,
)
_CLOCK = re.compile(
    r"\s*(?:(?:上|下)午|早上|晚上|中午)?\s*(?:[01]?\d|2[0-3]|[一二三四五六七八九十两]{1,3})(?:[:：][0-5]\d|[点时](?:半|\d{1,2}分?)?)"
)
_REFERENCE = re.compile(
    r"的|那天|当天|版|会议纪要|日志|数据|行情|情况|记录|话题|素材|版本|新闻|报表|截图|反馈|收据|回执|发生|停电"
    r"|['’]s\b|\s+(?:version|data|notes|report|meeting|weather)\b",
    re.I,
)
_BOUND = re.compile(
    r"(?:改[到成为]|调[到至]|推迟到|定在|约在|延期到|最晚|截止(?:到|至|日期为)?|不晚于|(?<![查放存])在|于"
    r"|\b(?:by|before|reschedule to|due on|due))$",
    re.I,
)
_ACTION = re.compile(
    r"(?:上午|下午|中午|早上|晚上)?(?:之前|前|截止|交|去|会|发|开会|联系|见|送|到|做|写|找|给|确认|生成|"
    r"输出|上线|提交|提供|准备|安排|完成|整理|检查|处理|修复|更新|负责|进行|发布|部署|同步|回|付|报|再|寄)"
)


def clear_closure(statement: str) -> bool:
    return bool(_CLOSE.fullmatch(statement.strip(" :：，,、\t")))


def tentative_promise(text: str) -> bool:
    return bool(_NOT_A_PROMISE.search(text))


def mentions_date(text: str) -> bool:
    return bool(_DATE.search(text))


def date_span(text: str, *, appointment: bool = False) -> tuple[int, int] | None:
    """Preserve a literal time only when it describes the action or an agreed meeting."""
    dates = list(_DATE.finditer(text))
    if len(dates) != 1:
        return None
    found = dates[0]
    values = [int(d) for d in re.findall(r"\d+", found.group())]
    if values:
        try:
            date(*([2000] + values if len(values) == 2 else values))
        except (ValueError, TypeError):
            return None
    clock = _CLOCK.match(text, found.end())
    end = clock.end() if clock else found.end()
    before, after = text[: found.start()].rstrip(), text[end:]
    if before.endswith(("上", "去年", "之前", "此前", "截至", "回顾", "复盘", "根据", "对比")):
        return None
    if _REFERENCE.match(after):
        return None
    if not appointment and not (
        _BOUND.search(before)
        or _ACTION.match(after.lstrip())
        or re.match(r"\s*(?:之前|前|截止)", after)
        or re.search(r"\b(?:deliver|submit|send|finish|publish)(?: [\w'-]+){0,4}$", before, re.I)
    ):
        return None
    return found.start(), end
