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
_CANCEL_WHOLE = re.compile(
    r"(?:(?:算了[，, ]*)?(?:不用(?:再)?(?:整理|准备|安排|跟进|推进|处理|做|写|发)了[，, ]+)?)"
    r"取消(?:这|此|该)项(?:任务|计划|安排|需求|交付|操作|工作)"
    r"|(?:这项|这次|这个|该项|本次|此项)(?:任务|计划|安排|需求|交付|操作|工作)(?:已经|已)?取消(?:了)?"
    r"|cancel (?:this|the) (?:task|assignment|request|plan)",
    re.I,
)
_HOLD = re.compile(
    r"(?:先|还在|需要|继续)?等(?:待)?[\u4e00-\u9fff]{1,12}"
    r"(?:审批|审核|确认|批复|回复|反馈|通知|回信|验收|签字)(?:下来|通过|完成|到位)?(?:之)?后(?:再|才)"
    r"|先(?:不用|不要|别)(?:发(?:送|布)?|提交|交付|执行|启动|处理)(?:了)?(?:$|[，, ])"
    r"|(?:(?:目前|现在)?(?:只能|得|需要)|[^，]{1,64}，(?:还要|得|只能))等[^。！？，]{1,44}(?:才能|才可|才会)"
    r"|(?:I am |I'm |I’m |we are |we're )?waiting on\b|wait on\b"
    r"|(?:I|we) [^,]{1,80}, but (?:I am|we are) waiting on\b"
    r"|(?:holding(?: (?:this|it))?|blocked)\s+until\b"
    r"|(?:please )?hold off(?: for now)?$"
    r"|(?:please )?(?:do not|don't|don’t) (?:send|submit|publish|dispatch|start)(?: it| this)?(?: yet)?$",
    re.I,
)
_CONDITIONAL = re.compile(
    r"不确定|也许|假设|如果|除非|可能|等不及|是否|请问|[?？]"
    r"|\b(?:if|whether|might|maybe|hypothetically|unless|example)\b",
    re.I,
)


# Refusing help can contain all the words of a positive request. Match
# negative imperatives before searching for a request anywhere in the text.
_DECLINE = re.compile(
    r"(?:那就|现在|暂时)?(?:请你?|麻烦你|你)?(?:先|暂时)?"
    r"(?:(?:不用|不需要|不要|别|无需|不必|禁止|请勿)(?:再)?(?:你|帮我|帮忙|替我|代我|麻烦你)"
    r"|(?:别|不要|请勿)(?:再)?(?:帮|替|代|安排|确认|整理|发送|提交|执行|处理|修改|联系)"
    r"|暂停|暂缓|等一?下(?:[，,。.!！ ]|$)|不用了(?:[，,。.!！ ]|$)"
    r"|不用(?:发|发布|提交|交付|执行|启动|处理)(?:了)?(?:[，,。.!！ ]|$))"
    r"|(?:actually,? )?(?:please )?(?:(?:don't|don’t|do not|never) (?!cancel\b|forget\b|hesitate\b)"
    r"|pause\b|stop (?:\w+ing\b|this\b|the\b)|hold (?:off\b(?! on cancel)|[^.,]{1,96} until\b))"
    r"|never mind[,. ]+(?:skip|stop|leave)\b"
    r"|(?:there(?:'s| is) )?no need (?:for you )?to\b",
    re.I,
)
_TAKE_BACK = re.compile(
    r"(?:(?:这个|这件事|这项任务|这个工作|接下来|还是|改由)[，, ]*)?"
    r"我自己(?:来|负责|会|处理|跟进|去|做|整理|联系|提交|核对|安排|确认|决定|检查)"
    r"|I(?:'m|’m| am) taking (?:this|it) over\b|I got this, no need to\b"
    r"|I(?:'ll|’ll| will) (?:handle|do|take care of) (?:it|this) myself\b",
    re.I,
)
_TAKEOVER = re.compile(
    r"[，,]\s*(?:(?:今天|明天|后天|今晚|下班后)?(?:上午|下午|晚上)?(?:还是|改由)?)"
    r"我(?:自己|亲自|来)(?!的|不|没|可能|考虑|也许|试试)"
    r"|[,.]\s*I(?:'ll|’ll| will) (?:handle|do|take care of|take over)\b",
    re.I,
)


def declined_help(statement: str) -> str | None:
    """Suspend a refusal; never infer acceptance, execution or permanent closure."""
    text = statement.strip(" :：，,、\t")
    direct = _TAKE_BACK.match(text)
    if not direct and not _DECLINE.match(text):
        return None
    if _CONDITIONAL.search(text) or re.search(r"不要取消|别取消|(?:帮我|替我|你)取消", text):
        return "ambiguous"
    if direct or _TAKEOVER.search(text):
        return "takeover"
    return "hold"


def owner_change(statement: str) -> str | None:
    """Only classify a complete, anchored owner statement after removing its ticket."""
    text = statement.strip(" :：，,、\t").rstrip("。.！!;； ")
    if not text or _CONDITIONAL.search(text):
        return None
    if _CANCEL_WHOLE.fullmatch(text):
        return "cancel"
    if re.search(
        r"(?:先不要|别|不再|不用)等|(?:不|没|别|不用|不要)(?:再)?取消"
        r"|\b(?:do not|don't|never) cancel\b", text, re.I,
    ):
        return None
    if _HOLD.match(text):
        if re.match(r"先(?:不用|不要|别)|(?:please )?(?:hold off|do not|don't|don’t)", text, re.I):
            return "hold"
        return "wait"
    # Scope can be ambiguous even with a ticket. Freeze the previous
    # instruction for review without deciding which deliverable was dropped.
    if re.search(
        r"(?:仅|只|部分|整项|整个|全部|正式|直接|彻底|整体)取消|(?:先|暂时)不要执行"
        r"|\b(?:cancel only|only cancel|call off|cancell?ing|hold off on (?:sending|submitting|publishing))\b",
        text, re.I,
    ) and "hold off on cancel" not in text.casefold():
        return "partial"
    return None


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
