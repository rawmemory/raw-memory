"""Conservative local triage. A rule can propose work, never authorize it.

All four categories use exact, versioned evidence spans. Agent review operates
on the same contract and can add what was not expressible as a local rule.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from typing import Any

from .anchors import is_valid_issue_tracker_key
from .context_changes import digest
from .conversation_signals import is_pseudo_self_turn, project_reply
from .store import HubStoreError
from .todo_language import (
    clear_closure,
    date_span,
    declined_help,
    mentions_date,
    owner_change,
    tentative_promise,
)
from .todo_model import Event, Kind, Owner, Pin, Record, Signal
from .todo_replies import prose_lines, reply_reason

_TICKET = re.compile(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{1,11}-[1-9]\d{0,7})(?![a-zA-Z0-9])")
_FOLDED_TICKET = re.compile(_TICKET.pattern, re.I | re.ASCII)
_NAMED = re.compile(r"(?:【([^】\n]{3,56})】|《([^》\n]{3,56})》)")
_EXPIRES = re.compile(
    r"(?:链接|邀请|密码|验证码|优惠|地址|下载|文件|有效期).{0,18}(?:过期|失效|到期|有效)|到期时间|expires?|valid until",
    re.I,
)
_PASSIVE = re.compile(
    r"初筛|等待通知|待安排|另行通知|如有需要|如果有|有机会|有空再|可能会|可以考虑|(?:maybe|might|if needed)\b",
    re.I,
)
_QUESTION = re.compile(
    r"为什么|怎么还|还有哪些|是否已经|怎么样了|进[度展].{0,8}[?？吗]|没解决|[?？]\s*$|\b(?:why|any updates?)\b",
    re.I,
)
# Match the speaker's action, not a word prefix in "来自", "来过这里",
# "会计专业" or a relative clause ("我负责的…"). Exclude only that match:
# the same sentence may still contain a real request or promise.
_VOLUNTEER = r"来(?!自|过(?:这里|那里|这儿|那儿|此地))"
# An unqualified skill or a description of a habit is not a future plan.
# Match a complete ability phrase so that an object or time qualifier
# ("我会画一张海报", "我会说几句开场白") can still express an undertaking.
_ABILITY = (
    r"(?:游泳|跑步|骑车|开车|画画|摄影|拍照|唱歌|跳舞|打球|编程|做饭|"
    r"弹(?:钢琴|吉他|琴)|(?:说|讲)?(?:[一二两三四五六七八九十多几]+种语言|[中英法德日俄西韩][语文]))"
    r"(?=[、，,。.!！；;\s]|$)"
)
_COMMIT = rf"(?:{_VOLUNTEER}|会(?!计(?:师|学|专业|资格)|见了|经常|时常|偶尔|习惯性|{_ABILITY})|负责(?!的))"
_PERSONAL = re.compile(
    rf"(?:我(?:{_COMMIT}|承诺|答应|一定|亲自)|交给我(?:来做)?|我这边{_COMMIT}|"
    r"我(?:(?:下下|下|这|本)?(?:周|星期)[一二三四五六日天]|明天|后天|今天|今晚).{0,12}(?:发|交|整理|提交|去|做|联系|安排|开会)|\bI(?:'ll| will| promise to| am responsible for)\b)",
    re.I,
)
_REQUEST = re.compile(
    r"请(?:你|帮我|帮忙|给我|先|把|将|做|提供|整理|确认|安排|修改|实现|开发|修复|继续|检查|提交|补|更新|写|只|在|为|发)|帮我(?:把|做|整理|检查|实现|开发|修复|确认|安排|写|继续|提交|补|改|找|生成)|麻烦(?:你|帮我)|"
    rf"你(?:{_VOLUNTEER}|负责(?!的)|去做|先做|先把)|"
    r"\b(?:please|could you|can you)\s",
    re.I,
)
_MEET = re.compile(
    r"约好|约定|定在|约在|确认.{0,12}(?:见面|碰面|开会)|不见不散|已经约|约了|到时见|(?:一起|我们).{0,20}(?:开会|见面|碰面|吃饭|同步一下)|\b(?:scheduled|meet at|see you)\b",
    re.I,
)
_WAIT = re.compile(
    r"(?:改为|改成|先|还在|继续|需要)?(?:等(?:待)?(?:新(?:版本?|包)|对方|回复|审批|确认|反馈|上线|审核|结果|候选|发布|通知|回信|我|你|他|她)|等到|等待|暂缓|延期到|推迟到|先不发|先暂停|受阻|卡在|被阻塞|blocked (?:by|on)|wait(?:ing)? (?:for|until))[^，。；！\n]{0,80}",
    re.I,
)
_CANCEL = re.compile(
    r"(?:取消|撤销)我(?:之前|原来)?(?:承诺|负责|答应|安排)|"
    r"取消[。.！! ]*$|算了[。！! ]*$|(?:不用|不要|先别|先不要|别)(?:再)?(?:发|做|继续|交付|执行|发布|提交|处理|启动)|"
    r"取消(?:了|这个|该|原|计划|发布|安排|交付|需求|任务|会议|约定|本次|此次|\s|$)|作废|不用再|不再(?:做|发|继续)|先别(?:做|发|执行)|不要再(?:做|发|继续)|停止(?:执行|开发|发布)|撤销(?:这个|该|任务|计划|发布)|放弃(?:这个|该|计划|发布)|\b(?:cancel(?:led|ed)?|do not proceed|stop work)\b",
    re.I,
)
_AMEND = re.compile(
    r"改(?:成|为|到|期)|调整为|换成|只(?:保留|使用|要第二|用第)|以.{1,24}为准|之前.{0,16}(?:不对|不算|有误)|暂不|不定了|延期|推迟|不按.{0,12}(?:做|发|交)|\b(?:instead|change to|reschedule|only (?:use|keep)|keep only)\b",
    re.I,
)
_DONE = re.compile(
    r"(?:我已|已经|确认)?(?:验收通过|确认完成|验收完毕|我已完成|我已经完成|已由我完成)|\bI (?:(?:have )?finished|approve the deliverable|confirm completion)\b",
    re.I,
)
_DELIVERY = re.compile(
    r"已(?:发出|完成|交付|提交|实现|合并|发布|上线|部署|修复|做好|处理)|完成了|待验收|请验收|已出结果|\b(?:delivered|shipped|deployed|merged|completed)\b",
    re.I,
)
_DECIDE = re.compile(
    r"(?:需要|等待|请|等你|等我)(?:我|你|本人)?(?:来)?(?:拍板|决策|决定|审批|验收|最终确认)|需要你确认|需你确认|待你确认|needs? (?:your|owner) (?:approval|decision)",
    re.I,
)
_ACTIONABLE = re.compile(
    r"(?:待办|下一步|TODO|Action item|任务|交付物)\s*[:：]|待(?:处理|验收|提交|确认)|^[-*]\s*\[ \]",
    re.I,
)
_ACK = re.compile(r"已接收|正在执行|正在处理|已认领|\b(?:accepted|in progress)\b", re.I)
_NEGATE = re.compile(
    r"(?:不(?:能|应(?:该)?|必|要|用|想|许)?|还?没(?:有)?|并?未)(?:再|去|算|算是|被)?(?:确认|验收|取消|作废|交付|提交|通过)"
    r"|(?:不要|别|请勿|禁止|请先不要|暂不)(?:再)?取消"
    r"|\b(?:do(?:es)? not|don't|never)\s+(?:cancel|claim|confirm|mark|complete)\b|"
    r"尚未|还没|并没|没有|并未|未完成|不是|别急|要不要|是否|如果|除非|假设|比如|例如|不要取消|不取消|未取消|没取消|not (?:yet|done|delivered|cancel)",
    re.I,
)
_QUOTED = re.compile(
    r"^\s*(?:>|[“「『\x22])|原话(?:是|如下|[：:])|(?:引用|举例|示例|模板|例句|翻译|照抄|转述|复述)"
    r"[\s:：为是]*(?:[“「『\x22]|如下)|(?:他|她|对方|同事|别人|助手|助理)说[过：:，,\s“「『\x22]|"
    r"^\s*(?:quote|example|sample|forwarded message)\b",
    re.I,
)
_NOT_CLOSURE = re.compile(
    r"验收通过(?:后|前|才能|的条件|时|再)|确认完成(?:后|前|时|再)|(?:请|等|需|待|要|应该|计划|考虑|希望).{0,10}(?:验收通过|确认完成|取消)"
    r"|(?:假如|倘若|若|不确定|才算|意味着|怎样|如何|怎么|是否|尚未|也许|可能)|"
    r"\b(?:if|whether|should|might|maybe|once|when|how|could|would)\b",
    re.I,
)
_FACETS = (
    ("ios", r"(?<![a-z])ios(?![a-z])|苹果端"),
    ("android", r"android|安卓"),
    ("web", r"(?<![a-z])web(?![a-z])|网页(?:版|端)?"),
    ("native", r"原生|客户端|native"),
    ("api", r"(?<![a-z])api(?![a-z])"),
)
_SPLIT = re.compile(r"[^。！；;\n]+[。！；;]?")
_RULE_SKIP = {
    "agent_memory_quote",
    "notification_message",
    "window_focus",
    "app_focus",
    "page_visit",
    "copy",
    "search_query",
    "bookmark",
    "star",
    "vault_receipt",
    "task_receipt",
    "recording_coverage",
}


def content(item: dict[str, Any]) -> str:
    """Keep quoted machine questions separate from the user's actual answer."""
    if item["source"] == "calendar.local":
        if item["text"].startswith(item["title"]):
            return item["text"].strip()[:32000]
        return (item["title"] + "\n" + item["text"]).strip()[:32000]
    text = (item["text"] or item["title"])[:32000]
    if item["source"] == "ai_chat" and item["role"] == "self":
        reply = project_reply(text, filtered=item["reflexive_filtered"])
        if reply is not None:
            return reply.authored
    return text


def _fold(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def _facets(text: str) -> list[str]:
    names = [name for name, pattern in _FACETS if re.search(pattern, text, re.I)]
    if "native" in names and ("ios" in names or "android" in names):
        names.remove("native")
    return names


def ticket_refs(text: str) -> set[str]:
    return {m for m in _TICKET.findall(text) if is_valid_issue_tracker_key(m)}


def _clue(text: str) -> str:
    tickets = ticket_refs(text)
    if len(tickets) == 1:
        return next(iter(tickets))
    named = set(m.group() for m in _NAMED.finditer(text))
    return _fold(next(iter(named))) if not tickets and len(named) == 1 else ""


def _identity(item: dict[str, Any], text: str, clue: str, event: Event, owner: Owner) -> str:
    project = item["project"] if not item["project_inferred"] else ""
    # An explicit issue reference plus project is a strong anchor. With no
    # shared identifier require an exact action, same actor and same project.
    if project and clue:
        return digest("anchor", project, clue)
    group = project or item["session_ref"]
    if group and (event == "question" or (len(_fold(text)) >= 8 and owner in {"agent", "self"})):
        return digest("verbatim", group, item["actor_ref"], owner, _fold(text))
    return digest("single", item["ref"], _fold(text))


_INTRO = re.compile(
    r"(?:例句|示例|举例|原话|以下引文|引用|转述|翻译(?:如下|以下(?:内容)?)?|"
    r"\b(?:example|quote|sample|forwarded message))\s*[:：]\s*$", re.I,
)
_SPEAKER = re.compile(
    r"^\s*(?:(?:他|她|对方|同事|别人|助手|助理)说过?(?=[:：，,\s“「『‘\x22])|"
    r"(?!我)[\w·]{1,16}(?:说|表示|留言|回复|写道)(?=\s*[:：]))\s*[:：，,]?\s*"
)


def owner_prose(body: str) -> str:
    """Screen complete quotes before splitting sentences or attaching a shared ticket."""
    if not re.search(r"""["'“”‘’「」『』`>│|~:：]""", body):
        return body
    # Leave line breaks and offsets intact. Evidence is always sliced from body.
    result = list(re.sub(r"[^\r\n]", " ", body))
    example = False
    # A bare ticket in inline code is still an anchor. Normalize it before
    # masking so a surrounding quote or Markdown block always takes priority.
    normalized = re.sub(
        r"(?<!`)`" + _TICKET.pattern + r"`(?!`)",
        lambda m: f"·{m.group(1)}·" if is_valid_issue_tracker_key(m.group(1)) else m.group(0),
        body,
    )
    for start, line, visible in prose_lines(normalized):
        if example:
            example = bool(line.strip())
            continue
        if _INTRO.search(line):
            example = True
            continue
        speaker = _SPEAKER.match(line)
        if speaker:
            if not line[speaker.end():].startswith(("“", "「", "『", '"', "‘")):
                continue
            visible = " " * speaker.end() + visible[speaker.end():]
            # Punctuation joining an attribution to the owner's next sentence
            # does not belong to the evidence span.
            visible = re.sub(r"^(\s*)[，,]", r"\1 ", visible)
        result[start:start + len(visible)] = visible
    return "".join(result)


def _segments(text: str, original: str) -> Iterator[tuple[int, int, str]]:
    for match in _SPLIT.finditer(text):
        segment = match.group()
        parts = [(match.start(), segment)]
        # "Web delivered, iOS pending" contains different acceptance criteria.
        if len(_facets(segment)) > 1 or len(ticket_refs(segment)) > 1:
            parts = [
                (match.start() + m.start(), m.group()) for m in re.finditer(r"[^,，]+", segment)
            ]
        for start, part in parts:
            clean = part.strip()
            if len(clean) <= 650 and (len(clean) >= 4 or _CANCEL.fullmatch(clean) or declined_help(clean)):
                index = start + len(part) - len(part.lstrip())
                # A trailing inline label can be quoted. Keep its original span
                # without interpreting the quoted words as an instruction.
                end = index + len(original[index:start + len(part)].rstrip())
                yield index, end, clean


def _classify(item: dict[str, Any], text: str, clue: str) -> tuple[Kind, Event, Owner, bool] | None:
    role = item["role"]
    state = item.get("state", "").casefold()
    own = role == "self"
    helper = role == "agent"
    if item["source"] == "calendar.local":
        state = state.strip()
        if state in ("cancelled", "canceled", "deleted", "declined", "decline", "removed"):
            return "change", "cancel", "unknown", not own
        if state in ("completed", "done") or (item["kind"] == "reminder" and item.get("completed")):
            return "change", "confirmed", "self" if own else "unknown", not own
        if state in ("tentative", "unconfirmed") or (
            item["kind"] == "calendar_event" and state in ("needsaction", "pending")
        ):
            return "commitment", "schedule", "unknown", True
        return "commitment", "schedule", "self" if own else "unknown", not own
    if _EXPIRES.search(text) or _QUOTED.search(text) or (not own and _PASSIVE.search(text)):
        return None
    uncertain = bool(_NEGATE.search(text) or _QUESTION.search(text))
    if helper:
        if not clue or uncertain:
            return None
        if _DELIVERY.search(text):
            return "change", "delivery", "agent", True
        if _ACK.search(text):
            return "change", "acknowledged", "agent", True
        if _DECIDE.search(text):
            return "project", "decision", "unknown", True
        return None
    statement = _TICKET.sub(
        lambda m: "" if is_valid_issue_tracker_key(m.group(1)) else m.group(0),
        _NAMED.sub("", text),
    )
    if own and (refusal := declined_help(statement)):
        if refusal == "takeover":
            # A change belongs with the prior request. Projection marks a
            # change of owner for review and removes the obsolete deadline.
            return "commitment", "amend", "self", False
        if refusal == "ambiguous":
            return "change", "amend", "unknown", True
        return "change", "wait", "unknown", False
    if own and clue and not _QUESTION.search(text):
        change = owner_change(statement)
        if change == "cancel":
            return "change", "cancel", "unknown", False
        if change == "hold":
            # A refusal can suspend an existing request but never creates one.
            return "change", "wait", "unknown", False
        if change == "wait":
            return "project", "wait", "unknown", False
        if change == "partial":
            return "change", "amend", "unknown", True
    if _PASSIVE.search(text):
        return None
    if own and _QUESTION.search(text) and not _REQUEST.search(text):
        return "recurring", "question", "unknown", True
    if _NEGATE.search(text):
        return None
    if _WAIT.search(text):
        return "project", "wait", "unknown", not own or uncertain
    if _NOT_CLOSURE.search(text) and (_DONE.search(text) or _CANCEL.search(text)):
        return None
    if (_CANCEL.search(text) or _DONE.search(text)) and not clear_closure(statement):
        uncertain = True
    if _CANCEL.search(text):
        return "change", "cancel", "unknown", not own or uncertain
    if _AMEND.search(text):
        return "change", "amend", "unknown", not own or uncertain
    if _DONE.search(text):
        return "change", "confirmed", "self" if own else "unknown", not own or uncertain
    if _DECIDE.search(text):
        if own and re.search(r"(?:需|待|请|等|需要)你", text):
            return "project", "request", "agent" if item["source"] == "ai_chat" else "unknown", True
        return "project", "decision", "self" if own else "unknown", not own
    if _MEET.search(text) and mentions_date(text):
        if uncertain or re.search(
            r"(?:吗|么|好吗|方便|要不|建议|可以|能否|不如|有空|要不要|可否)", text
        ):
            return None
        return "commitment", "schedule", "self" if own else "unknown", not own or uncertain
    if _PERSONAL.search(text) and not tentative_promise(text):
        return "commitment", "promise", "self" if own else "other", not own or uncertain
    if _DELIVERY.search(text) or (item["kind"] == "issue" and state == "closed"):
        return "change", "delivery", "unknown", True
    if _REQUEST.search(text):
        return (
            "project",
            "request",
            "agent" if own and item["source"] == "ai_chat" else "unknown",
            not own or uncertain,
        )
    if _ACTIONABLE.search(text) or item["kind"] == "issue":
        return "project", "proposal", "unknown", True
    return None


def _excluded_speaker(item: dict[str, Any]) -> bool:
    """A readable transcript may contain an unattributed prompt or a tool envelope."""
    if (item["role"] in {"automation", "observation"} or item.get("tool_activity")
            or item["wire_role"] in ("tool", "system", "developer")):
        return True
    return item["source"] == "ai_chat" and (item["role"], item["wire_role"]) not in (
        ("self", "user"), ("agent", "assistant"),
    )


def extract(item: dict[str, Any]) -> tuple[list[Signal], str]:
    """Return signals or an explicit triage reason. Never silently truncate long requests."""
    if item.get("gap"):
        return [], "unavailable_blob"
    if _excluded_speaker(item) or item["kind"] in _RULE_SKIP:
        return [], "observation_or_automation"
    body = content(item)
    if not body or is_pseudo_self_turn(body)[0]:
        return [], "runtime_or_empty"
    if item.get("next_offset") is not None and item["source"] != "calendar.local":
        return [], "needs_long_review"
    if item["role"] == "agent" and not ticket_refs(body) and not _NAMED.search(body):
        return [], "assistant_only"
    calendar = item["source"] == "calendar.local"
    if not calendar and (len(body) > 2400 or body.count("\n") > 24 or "\x60\x60\x60" in body):
        return [], "needs_long_review"
    result = []
    prose = body if calendar else owner_prose(body)
    shared = _clue(prose)
    segments = [(0, len(body[:640]), body[:640])] if calendar else list(_segments(prose, body))
    for start, end, text in segments:
        # Retain the anchor on explicit refusals and single-ticket
        # reschedules. Never broaden grouping of positive requests.
        if item["role"] == "self" and not calendar:
            count = sum(1 for m in _FOLDED_TICKET.finditer(text) if is_valid_issue_tracker_key(m.group(1)))
            statement = _FOLDED_TICKET.sub(
                lambda m: "" if is_valid_issue_tracker_key(m.group(1)) else m.group(0),
                text,
            )
            if declined_help(statement) or (
                count == 1 and re.match(r"^\s*(?:改成|改为|改到|改期)", statement) and mentions_date(statement)
            ):
                text = _FOLDED_TICKET.sub(
                    lambda match: match.group().upper()
                    if is_valid_issue_tracker_key(match.group(1))
                    else match.group(),
                    text,
                )
        clue = _clue(text) or shared
        classified = _classify(item, text, clue)
        if not classified:
            continue
        kind, event, owner, uncertain = classified
        if (
            event in {"cancel", "confirmed", "delivery", "acknowledged", "amend"}
            and not calendar
            and not clue
            and (event in {"confirmed", "cancel"} or not item["session_id"])
        ):
            uncertain = True
        spans = {"title": [start, end], "next_step": [start, end]}
        if calendar:
            spans["title"] = spans["next_step"] = [0, len(text.splitlines()[0])]
        elif event in {"wait", "amend"} and (wait := _WAIT.search(text)):
            spans["trigger"] = [start + wait.start(), start + wait.end()]
        elif event in {"promise", "schedule", "request", "amend"} and mentions_date(text):
            span = date_span(text, appointment=event == "schedule")
            if span and not uncertain:
                spans["due"] = [start + span[0], start + span[1]]
            elif event == "schedule":
                uncertain = True
        facets = _facets(text)
        if len(facets) > 1 or len(ticket_refs(text)) > 1:
            uncertain = True
        facet = "|".join(facets)
        if clue and facet and re.search(r"(?:\bWeb\b|网页|iOS|Android|原生|客户端)", text, re.I):
            spans["deliverable"] = [start, end]
        result.append(
            Signal(
                id=item["id"],
                ref=item["ref"],
                stamp=item["stamp"],
                slot=digest(item["ref"], start),
                calendar_anchor=(
                    digest("anchor", item["project"], clue)
                    if calendar and _TICKET.fullmatch(clue) and is_valid_issue_tracker_key(clue) and _clue(item["title"]) == clue
                    and item["project"] and not item["project_inferred"]
                    else ""
                ),
                key=digest("calendar", item["ref"])
                if calendar
                else _identity(item, body[start:end], clue, event, owner),
                at=item["t_start"],
                kind=kind,
                event=event,
                owner=owner,
                spans=spans,
                quote=[start, end],
                facet=facet,
                actor=item["actor_ref"],
                speaker=item["role"],
                project_key=digest(item["project"])
                if item["role"] == "self" and item["project"] and not item["project_inferred"]
                else "",
                tentative=uncertain or item["project_inferred"],
            )
        )
    if not result:
        return [], "needs_long_review" if len(body) > 650 and not segments else "no_direct_signal"
    if refers_back(item, result):
        result[0].loose = True
        result[0].tentative = True
    return result, ""


_FOLLOW_UP = re.compile(
    r"^(?:(?:上面|刚才|前面|原来|之前)(?:的)?|这(?:一)?(?:件事|个|条|项|次))?"
    r"[\s，,]*(?:还是|那就|现在|那|先)?(?:等|改[到成为]|只保留|取消|作废|算了|暂停|不[用要]|别[发做]|延期|推迟|验收通过|我已完成)"
    r"|^(?:instead|keep only|wait for|cancel|stop work)\b",
    re.I,
)


def refers_back(ask: dict[str, Any], signals: list[Signal]) -> bool:
    text = content(ask)
    return bool(
        len(signals) == 1
        and signals[0].event in {"cancel", "amend", "wait", "confirmed"}
        and not _clue(text)
        and not ticket_refs(text)
        and not _NAMED.search(text)
        and len(text) <= 140
        and (_FOLLOW_UP.match(text) or declined_help(text))
    )


class Suggestion(Record):
    """Agent observations are proposals only. All quoted fields must be verifiable."""

    evidence: Pin
    quote: str
    kind: Kind
    event: Event
    owner: Owner = "unknown"
    title: str = ""
    next_step: str = ""
    deliverable: str = ""
    acceptance: str = ""
    due: str = ""
    trigger: str = ""
    supporting: list[Pin] = []
    contradicting: list[Pin] = []


def propose(item: dict[str, Any], suggestion: Suggestion) -> Signal:
    text = content(item)
    quote = suggestion.quote
    if (
        not 3 <= len(quote) <= 1200
        or text.count(quote) != 1
        or item["ref"] != suggestion.evidence.ref
        or _excluded_speaker(item)
        or is_pseudo_self_turn(text)[0]
    ):
        raise HubStoreError("An unambiguous authored quote is required", 409)
    start = text.index(quote)
    end = start + len(quote)
    spans = {"title": [start, end], "next_step": [start, end]}
    for field in ("title", "next_step", "deliverable", "acceptance", "due", "trigger"):
        value = getattr(suggestion, field)
        if value:
            if quote.count(value) != 1 or len(value) > 600:
                raise HubStoreError("Proposed fields must be unique spans of the quote", 409)
            pos = start + quote.index(value)
            spans[field] = [pos, pos + len(value)]
    if suggestion.due and (_EXPIRES.search(quote) or suggestion.trigger):
        raise HubStoreError("Unsupported deadline")
    owner = suggestion.owner
    if item["role"] != "self" and owner in {"agent", "self"}:
        owner = "unknown"
    return Signal(
        **suggestion.evidence.model_dump(),
        slot=digest("proposal", item["ref"], start),
        key=_identity(item, quote, _clue(quote), suggestion.event, owner),
        at=item["t_start"],
        kind=suggestion.kind,
        event=suggestion.event,
        owner=owner,
        spans=spans,
        quote=[start, end],
        mode="proposal",
        tentative=True,
        facet="|".join(_facets(suggestion.deliverable or quote)),
        actor=item["actor_ref"],
        related=suggestion.supporting + suggestion.contradicting,
        contradictions=[p.ref for p in suggestion.contradicting],
    )


def with_response(
    ask: dict[str, Any], answer: dict[str, Any] | None, signals: list[Signal]
) -> list[Signal]:
    if ask.get("reply_status") in {"over_limit", "tool_activity", "unordered"}:
        # Observed activity is neither a delivery nor a fresh assignment.
        for signal in signals:
            if signal.event in {"request", "amend"} and signal.owner != "self":
                signal.tentative = True
        return signals
    if not answer or not answer["text"] or answer.get("tool_activity") or answer["t_start"] < ask["t_start"]:
        return signals
    text = content(answer)
    authored = content(ask)
    if not text or not authored:
        return signals
    outcome, pointer = reply_reason(text)
    if not signals and outcome in {"decision", "blocked"} and len(authored) >= 4:
        prose = owner_prose(authored)
        if len(prose.strip()) < 4:
            return signals
        start = len(prose) - len(prose.lstrip())
        q = [start, min(len(authored), start + 360)]
        signals = [
            Signal(
                id=ask["id"],
                ref=ask["ref"],
                stamp=ask["stamp"],
                slot=digest(ask["ref"], start),
                key=_identity(ask, prose, _clue(prose), "decision", "unknown"),
                at=ask["t_start"],
                kind="project",
                event="decision",
                owner="unknown",
                quote=q,
                spans={"title": q, "next_step": q},
                tentative=True,
            )
        ]
    pin = Pin(id=answer["id"], ref=answer["ref"], stamp=answer["stamp"])
    start = max(0, pointer - 45)
    for s in signals:
        s.related = [pin]
        s.outcome = outcome
        s.response_span = [start, min(start + 220, len(text))]
    return signals
