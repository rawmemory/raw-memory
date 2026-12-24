"""Check the original transcript before widening the scope of an automatic voice note."""

from __future__ import annotations

import re

# A bookmark can mean "interesting play" or "save this lecture". Require a
# first-person or deliberate note cue in the cited words as well as the
# curator's interpretation. Missing language support abstains safely.
_PERSONAL = re.compile(
    r"我(?![们們国國方队隊军軍校司])|自己|本人|备忘|備忘|提醒我|私[はがの]|自分|내가|저는|"
    r"\b(?:i|me|my|myself|mine|yo|mi|mí|je|moi|mon|ma|mes|ich|mein|mir|mich|io|mio|mia|eu|meu|minha|я|мой|моя)\b",
    re.IGNORECASE,
)


# Evidence of an intentional note or first-person undertaking must appear
# in the quote. Past-tense commentary and "I" alone do not establish it.
# This is a minimum evidence check. The editable skill decides meaning.
_OWNER_INTENT = re.compile(
    r"(?:自[己我]|本人).{0,9}(?:记|記|留|存|录|錄|提醒|提个醒|待办)|"
    r"(?:提醒|留给|留給|记给|記給)(?:我|自己)|"
    r"备忘|備忘|记下来|記下來|记一下|記一下|记个事|记一条|记住|記住|标记一下|"
    r"(?:我|本人|自己).{0,10}(?:提醒|记录|紀錄|記錄|口述|笔记|筆記|待办|待辦|个人安排|收获|教训|想法|习惯|習慣|新决定)|"
    r"我(?:这边|這邊|已经|刚|剛|今天|这次|個人|个人|会后|會後)?(?:答应|答應|承诺|承諾|决定|決定|负责|負責|跟进|跟進|拍板|打算|准备|準備|想到|计划|計劃|需要|必须|得|要把|想给|想买|愿意|約好|约好)|"
    r"(?:会后|會後|散会后|散會後)我(?:来|來|把|会|會|去|负责|負責|发|發|同步|整理)|"
    r"(?<!让)(?<!讓)我来(?!介绍|讲|给大家|跟大家|展示|演示|分享|带大家|教|读)|"
    r"我(?:在|到|从|打算)?(?:明[天早晚]|后天|後天|今晚|今夜|以后|以後|下次|今后|今後|下个?月|下周|下个?礼拜|"
    r"本周|周[一二三四五六日天末]|星期[一二三四五六日天]|[一二三四五六七八九十\d]{1,3}号)|"
    r"(?:由我|交给我)(?:来|负责|負責|处理|跟进|跟進)|"
    r"\b(?:note to (?:my)?self|my (?:own )?(?:reminder|to.do|plan|decision)|remind me|"
    r"i(?:'ve| have)? (?:promised?|decided|agreed|plan|intend|need|must|prefer|commit|want to remember)|"
    r"i(?:'m| am) (?:taking ownership of|handling|following up (?:on|with))|"
    r"i(?:'ll| will| am going to)\b.{0,65}\b(?:tomorrow|tonight|next|today|this|before|by|on|after))\b|"
    r"(?:私[はが]|自分).{0,16}(?:予定|忘れ|メモ|約束|決め)|(?:내가|저는).{0,12}(?:기억|약속|계획)|"
    r"\b(?:yo (?:prometí|decidí)|je (?:dois|promets)|ich (?:muss|werde)|eu (?:vou|prometi))\b",
    re.IGNORECASE,
)


_END_SENTENCE = re.compile(r"[。！？!?;；.\n]")
_NON_ASSERTION = re.compile(
    r"(?:假设|假設|假如|如果|倘若|要是|万一|萬一|是否|是不是|难道|難道|"
    r"有没有|有沒有|据说|據說|转述|轉述|听说|聽說|记不清|記不清|"
    r"没说|沒說|没说过|沒說過|并非|並非|(?:并)?不是|不是说|不是說|谁说|誰說|哪有|"
    r"有人说|有人說|(?<![跟对對向和给給找同与與])(?:别人说|別人說|他说|他說|她说|她說|他们说|他們說)|他们以为|他們以為|"
    r"剧本里|劇本裡|台词是|台詞是|播客里|播客裡|视频里|視頻裡|报道说|報道說)|"
    r"\b(?:if|suppose|assuming|hypothetically|whether|did i|do i|have i|should i|would i|"
    r"didn't say|did not say|never said|never promised|he said|she said|they said|"
    r"in the script|on the podcast|in the video)\b",
    re.IGNORECASE,
)
_CN_TIME_HEAD = (
    r"(?:明[天早晚]|后天|後天|今晚|今夜|以后|以後|下次|今后|今後|"
    r"(?:这|這|本|下)?个?月|(?:这|這|本|下)?(?:周|星期|礼拜|禮拜)[一二三四五六日天末]|"
    r"(?:这|這|本|下)周|[一二三四五六七八九十\d]{1,3}[号號日])"
    r"(?:之前|以前|前|之后|以後|后|以内|以內|内|內|左右|上午|下午|晚上|早上)?"
)
_CN_ADV = (
    r"(?:绝对|絕對|肯定|一定|实在|實在|根本|真的|应该|應該|还是|還是|"
    r"确实|確實|恐怕|可能|大概|估计|估計|暂时|暫時|基本|完全|都|也|就)\s*"
)
_NEGATED_CLAUSE = re.compile(
    rf"^(?:我(?:这边|這邊)?(?:在|到|从)?(?:{_CN_TIME_HEAD})?\s*"
    rf"(?:{_CN_ADV}){{0,3}}"
    r"(?:不会|不會|不能|不用|不需要|不必|没法|沒法|无法|無法|不可能|不把|就不|"
    r"不打算|不准备|不準備|不想|不去|不给|不給|不发|不發|不交|不送|不负责|不負責|"
    r"没有?答应|沒有?答應|没有?承诺|沒有?承諾|没有?决定|沒有?決定|没有?打算|沒有?打算|"
    r"不再|先不|暂不|暫不)|"
    r"i(?:'ll|\s+will|\s+am|'m)\s+(?:[a-z]+\s+){0,2}(?:not|never)\b|"
    r"i\s*(?:won't|cannot|can't|"
    r"didn't\s+(?:promise|agree|commit|decide)|did\s+not\s+(?:promise|agree|commit|decide)|"
    r"never\s+(?:promised|agreed|committed))\b)",
    re.IGNORECASE,
)
_NEXT_QUESTION = re.compile(r"[,，]\s*(?:你|您|咱们|can you\b|will you\b)", re.IGNORECASE)


def personal_evidence(text: str, original: str = "") -> bool:
    """Bind intent to an assertion in its original sentence, including omitted punctuation."""
    intent = _OWNER_INTENT.search(text)
    if not intent or not _PERSONAL.search(text):
        return False
    source = original or text
    at = source.find(text)
    if at < 0:
        return False
    point = at + intent.start()
    # Fixed bounds keep even a damaged, unpunctuated day-long transcript cheap.
    around = source[max(0, point - 420) : point]
    prefix = _END_SENTENCE.split(around)[-1]
    after = source[point : point + 421]
    end = _END_SENTENCE.search(after)
    clause = after[: end.start()] if end else after
    if (
        _NON_ASSERTION.search(prefix)
        or _NEGATED_CLAUSE.search(clause.lstrip())
        or re.search(r"的话[，,]|的話[，,]", clause)
    ):
        return False
    if (end and end[0] in "?？") or clause.rstrip().endswith(("吗", "嗎", "么", "麼")):
        # An independent promise can precede a question to the other person.
        return bool(_NEXT_QUESTION.search(clause))
    return True


# Positive anchors for an individual request, addressee, or scheduled task.
# These can only narrow the curator's decision, never identify a speaker.
_NOTE = re.compile(
    r"备忘|備忘|[笔筆][记記]|(?:个人|个人的|个|语音)[记記][录錄]|口述|我的待[办辦]|"
    r"(?:提醒|[记記][给給]|留[给給])(?:我|自己)|"
    r"(?:[给給为為].{0,4}自己|我自己).{0,6}(?:留|[记記]|[录錄]|存|提)|"
    r"[记記](?:下[来來]|一下|个事|一条)|[标標][记記]一下|"
    r"\b(?:note to (?:my)?self|my (?:own )?(?:reminder|to.do|plan)|remind me|i want to remember)\b",
    re.IGNORECASE,
)
_SELF_REQUEST = re.compile(
    r"(?:[给給为為].{0,4}自己|我自己).{0,6}(?:留|[记記]|[录錄]|存|提)|"
    r"提醒(?:我|自己)(?![们們])|(?:[记記][给給]|留[给給])(?:我|自己)|"
    r"(?:^|[，。,\s])(?:我的?|个人)?(?:语音)?[备備]忘[，。,:：\s]|"
    r"\b(?:note to (?:my)?self|remind me|i want to remember)\b",
    re.IGNORECASE,
)
_SCHEDULE = re.compile(
    r"明[天早晚]|后天|後天|今[夜晚]|(?:这|本|下|每)周|下个?月|(?:星期|礼拜|周)[一二三四五六日天末]|"
    r"(?:早|中|午|晚)[上午饭餐]|(?:上|下)午|[一二三四五六七八九十\d]{1,3}[号號點点]|"
    r"每[天月年]|下次|以后|以後|今后|月底|[上下]班|"
    r"\b(?:tomorrow|tonight|next|before|after|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)
_DUTY = re.compile(
    r"我(?:这边|這邊|已经|剛|刚|今天|这次|会后|會後)?(?:答[应應]|承[诺諾]|[约約]好|[负負][责責]|跟[进進]|得|需要|来(?![自到]))|"
    r"(?:会后|會後|散会后|散會後)我(?:来|來|把|会|會|负责|負責|发|發|同步|整理)|"
    r"(?:由我|交给我)(?:来|负责|負責|处理|跟进|跟進)|"
    r"\bi(?:'ve| have)? (?:promised?|agreed|need|must|commit)\b|"
    r"\bi(?:'ll| will| am|'m) (?:follow(?:ing)? up|deliver|take ownership|taking ownership|handl(?:e|ing))\b",
    re.IGNORECASE,
)
_RECIPIENT = re.compile(
    r"[发發送交带帶还還借转轉寄拿递遞分报][给給]|"
    r"(?:同步|反馈|反饋|交付|汇报|彙報|抄送)[给給]|"
    r"(?:[给給跟找替帮幫约約陪见見]|告诉|通知|联系|聯繫)(?:[你妳您他她爸妈爹娘哥姐弟妹家孩爷奶姑舅叔姨老小阿]|同事|客户|同学|朋友)|"
    r"(?:[给給跟找替帮幫约約陪见見]|通知|联系).{0,3}(?:老师|经理|师傅|主任|店长|主管|医生|先生|女士)|"
    r"\b(?:my (?:family|father|mother|son|daughter|partner|friend|team|colleague)|"
    r"for (?:him|her|them|(?:the |our )?(?:team|clients?|customers?|product|engineering))|"
    r"to (?:the |our )?(?:team|clients?|customers?|product|engineering))\b",
    re.IGNORECASE,
)
_ARRANGEMENT = re.compile(
    r"[带送借取拿]回|[发送交带退拿]去|[你您]|每[天月周]|下班|上班|以[后後]|今后|提前|"
    r"我(?:明[早晚天]|下周|周[一二三四五六日天]|今晚)(?:先|再|会去|[把去])|"
    r"\bi(?:'ll| will| decided)\b.{0,45}\b(?:on|by|before|after|tomorrow|tonight)\b",
    re.IGNORECASE,
)
_SPECIFIC_ITEM = re.compile(r"第[一二三四五六七八九十\d]+[份个项笔场次]")


def supports_use(text: str, original: str, *, purpose: str) -> bool:
    """Honor a direct note in the index, keep inferred tasks queryable on demand."""
    if not personal_evidence(text, original):
        return False
    if purpose == "moment":
        return True
    if purpose == "index":
        return bool(_SELF_REQUEST.search(text))
    if _NOTE.search(text):
        return True
    duty = _DUTY.search(text)
    return bool(
        _RECIPIENT.search(text)
        or (_SCHEDULE.search(text) and (duty or _ARRANGEMENT.search(text)))
        or (duty and _SPECIFIC_ITEM.search(text))
    )
