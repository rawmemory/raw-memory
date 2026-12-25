"""Conservative reasons to review an assistant reply. No closure or assignment."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Literal

Reason = Literal["decision", "blocked", "reported_delivery", "response"]

# Check a whole statement, rather than matching "completed" inside a denial.
# Quoted examples and code are still available from the cited original.
_NONCLAIM = re.compile(
    r"举例|比如|示例|例如|占位|上次|之前|曾经|原先|原本|当时|一度|刚才说|假设|如果|假如|倘若|一旦|可能会"
    r"|请勿|请不要|暂不|不再|不用|不必|无需|不需要|不用等|没必要|已(?:经)?(?:不再|取消|无需)|还没(?!恢复|解决|修好)|并没|并未|尚未完成|未能|没有完成|不是说|未完成|不要说"
    r"|\be\.g\.|\b(?:if|unless|once|suppose|example|quote[d]?|sample (?:text|notice|field)|previously|formerly|yesterday|"
    r"used to|no longer|not|never|no|none|nothing|without evidence|placeholder|dry[- ]run|(?:do|does|is|was|were|are|did|have|has|had|wo|would|should|could)n't|can(?:not|'t) say|no need|will be|would be|might be|could be)\b", re.I,
)
_PARTIAL = re.compile(
    r"部分(?:已|完成)|只(?:完成|做完|处理|改完)|第[一二三四五六七八九十\d]+步|[0-9]{1,3}\s{0,5}[%％]|还在|接下来|仍在|"
    r"前一项|还差|仍有.{0,16}在进行|剩下的|未完成|还有.{0,20}(?:没|待|要做)|\b(?:only|part (?:one|two|\d+)|remaining|in progress|still working|incomplete)\b",
    re.I,
)
_RESOLVED = re.compile(
    r"已(?:经)?(?:解决|解除|恢复|绕过|排除)|可以继续|现已正常|问题解决|"
    r"\b(?:resolved|unblocked|restored|now works|can (?:now )?proceed|fixed now)\b", re.I,
)
_DECISION = re.compile(
    r"(?:只差|只剩|仍需|还?需要?|等待|等|待|麻烦|请)(?:你|您|本人|用户)(?:来|亲自|手动|在本机|先|明确|最后|自行|再|现在|帮我|签字)?"
    r"(?:确[认定]|同意|审批|批准|授权|提供|决定|拍板|验收|登录|操作|选择|点击|回复|补充|签字|发给我)"
    r"|(?:请|麻烦)(?:先|再|帮忙|帮我)?(?:确认|确定|批准|审批|授权|提供|决定|拍板|选择|告诉我|补充|发我|回复)"
    r"|(?:你|您)(?:是|要|想|希望|选|更倾向|觉得|看).{0,48}还是.{1,48}[?？]"
    r"|(?:麻烦|请|你把|您把).{0,32}(?:发给我|发我|开给我|给我开通|授权给我)"
    r"|(?:需|等|请)(?:要)?(?:你|您)从.{1,30}(?:选择|挑选|选一个)"
    r"|(?:你|您)(?:来|得|先)?拍板|(?:选|定|用|订|挑)哪(?:个|一|种|套|份|间|版).{0,24}[?？]"
    r"|(?:麻烦|请)(?:你|您)?给.{0,25}(?:授权|许可|权限)"
    r"|确认.{0,20}(?:的话我再|后我再|后才能)"
    r"|\b(?:(?:requires?|waiting for|awaiting|pending|needs?|(?:cannot|can't) (?:continue|proceed) without) your (?:approval|confirmation|decision|permission|input|sign-off)"
    r"|(?:needs?|waiting for) you to (?:confirm|approve|choose|decide|send|provide|sign off)"
    r"|(?:please|(?:could|can|would|will) you(?: please)?) (?:confirm|decide|approve|grant|choose|share|provide|send|let me know)"
    r"|let me know (?:which|whether|what|your)|should (?:I|we) (?!be |have ).{1,76}(?=[?？])"
    r"|(?:do|would) you want .{1,65} or .{1,62}(?=[?？])"
    r"|(?:do|would) you (?:want me to|prefer)|should I (?:use|choose|go with|proceed))\b",
    re.I,
)
_BLOCKED = re.compile(
    r"(?:当前|现在|目前|暂时|仍然|依然|还)(?:只能停|停在|受阻|阻塞|卡在|无法|没法)"
    r"|(?:无法|没法)(?:再|正常)?(?:继续|访问|提交|交付|发布|发送|安排|部署|合并|打开|读取|导出|上传|完成|执行|生成)"
    r"|没有(?:访问|操作|写入)?权限|权限不足|尚未解决|被阻塞|暂时.{1,6}不出来"
    r"|\b(?:blocked (?:by|on|until)|(?:currently|is|still) (?:blocked|on hold)|(?:cannot|can't|unable to) "
    r"(?:proceed|continue|access|submit|export|finish|complete|deploy|upload|start|open|read|write|send|run)|access (?:was )?denied|permission denied)\b",
    re.I,
)
_DELIVERY = re.compile(
    r"已(?:经)?(?:全部|全部都|正式|成功|按要求)?(?:发出|完成|交付|提交|实现|合并|发布|上线|部署|修复|做好|处理|"
    r"做完|改完|校对完毕|整理完毕|生成|上传|发给|发送|交稿|导出|存入|放进|放到|传到|打包完成)"
    r"|完成了|全部做完|整理完毕|待验收|请验收|已出结果"
    r"|\b(?:delivered|shipped|deployed|merged|(?:is|are|all) done|completed|finished|submitted|uploaded|published|ready for review)\b",
    re.I,
)

_CORRECTION = re.compile(r"更正[，。,:： ]|刚才说错|表述有误|收回前言|\b(?:correction[,:!]|I was (?:wrong|mistaken))", re.I)
# Keep conditionals attached to file names, versions and abbreviations.
_STATEMENT = re.compile(
    r"(?:[^。！？!?.；;]|\.(?=[a-z0-9_])|(?<=\b(?:e\.g|i\.e))\.)+[。！？!?.；;]*", re.I,
)
_WITHDRAWAL = re.compile(
    r"(?:(?:现?已(?:经)?解决|resolved)[，,:：—\s-]+)?"
    r"(?:(?:不再需要|不需要|不用|无需|不必)(?:你|您)?再?(?:确认|审批|批准)了?"
    r"|(?:no need for|(?:I |we )?no longer need) your (?:confirmation|approval)"
    r"|no need to (?:confirm|approve))\s*[.。!！;；]*", re.I,
)
_CONFIRM = re.compile(r"确认|\bconfirm(?:ation)?\b", re.I)
_APPROVE = re.compile(r"审批|批准|\bapprov(?:e|al)\b", re.I)
# Ignore word-internal apostrophes. After a word, a single quote may
# close a quotation but must not start one (as in a plural possessive).
_QUOTED = re.compile(
    r"""["“”「」『』‘]|`+|(?<![a-zA-Z0-9_])'|(?P<end>['’](?![a-zA-Z0-9_]))"""
)
_MEASURE_OR_DECADE = re.compile(r"""(?<=\d)"|'(?=\d{2}[sS]\b)""")
_CLOSE = {'"': '"', "'": "'", "“": "”", "「": "」", "『": "』", "‘": "’"}


def _outside_quotes(line: str, closing: list[str]) -> str:
    """Carry nested quotes across lines in one pass, preserving offsets."""
    pieces = []
    start = 0
    for m in _QUOTED.finditer(line):
        mark = m[0]
        if closing:
            if mark == closing[-1]:
                closing.pop()
                if not closing:
                    pieces.append(" " * (m.end() - start))
                    start = m.end()
            elif _CLOSE.get(mark) == closing[-1]:
                # Only another opener of this pair can hide its closer.
                closing.append(closing[-1])
            continue
        # A digit can precede a real closing quote, as in "page 14".
        if m.lastgroup == "end" or _MEASURE_OR_DECADE.match(line, m.start()):
            continue
        end = mark if mark.startswith("`") else _CLOSE.get(mark)
        if end is None:
            return ""
        pieces.append(line[start:m.start()])
        start = m.start()
        closing.append(end)
    if not closing:
        pieces.append(line[start:])
    return "".join(pieces)


def _prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """Markdown blocks never open or close a quotation in surrounding prose."""
    offset = 0
    fence = ""
    for line in text.splitlines(keepends=True):
        start = offset
        offset += len(line)
        clean = line.lstrip()
        if fence:
            if clean.startswith(fence) and not clean.rstrip().strip(fence[0]):
                fence = ""
            continue
        if clean.startswith(("```", "~~~")):
            fence = clean[:len(clean) - len(clean.lstrip(clean[0]))]
            continue
        if clean.startswith((">", "│", "|")):
            continue
        yield start, line


def prose_lines(text: str) -> Iterator[tuple[int, str, str]]:
    """Yield source offsets, original lines and unquoted prose for both sides of a turn."""
    lines = list(_prose_lines(text))
    # An unmatched straight quote can only mask its own line. Check possible
    # closers once so a genuine multiline quote can span a Markdown block.
    last = {
        m[0]: start + m.start()
        for start, line in lines for m in _QUOTED.finditer(line) if m[0] in {"'", '"'}
    }
    closing: list[str] = []
    for start, line in lines:
        visible = _outside_quotes(line, closing)
        if closing and last.get(closing[-1], len(text)) < start + len(line):
            closing.clear()
        yield start, line, visible


def _statements(text: str) -> Iterator[tuple[int, str]]:
    for start, _, visible in prose_lines(text):
        for part in _STATEMENT.finditer(visible):
            yield start + part.start(), part[0].replace("’", "'")


def _action(request: str) -> str:
    if _CONFIRM.search(request):
        return "confirm"
    if _APPROVE.search(request):
        return "approve"
    return "other"


def reply_reason(text: str) -> tuple[Reason, int]:
    """Choose a reason and the literal offset of its supporting statement."""
    decisions: dict[str, int] = {}
    block = delivery = None
    for start, statement in _statements(text):
        if _CORRECTION.search(statement):
            return "response", 0
        # Only a standalone withdrawal can revoke a matching earlier ask.
        if _WITHDRAWAL.fullmatch(statement.strip()):
            decisions.pop(_action(statement), None)
            continue
        if _NONCLAIM.search(statement):
            continue
        if m := _DECISION.search(statement):
            decisions.setdefault(_action(m[0]), start + m.start())
        if block is None and (m := _BLOCKED.search(statement)):
            block = start + m.start()
        if delivery is None and (m := _DELIVERY.search(statement)):
            delivery = start + m.start()
    if decisions:
        return "decision", min(decisions.values())
    if block is not None:
        if not _RESOLVED.search(text[block:]):
            return "blocked", block
    elif delivery is not None and not _PARTIAL.search(text):
        return "reported_delivery", delivery
    return "response", 0
