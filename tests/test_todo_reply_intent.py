"""Assistant reports can request review. They never indicate owner acceptance."""

import pytest

from context_hub.todo_model import Signal
from context_hub.todo_signals import with_response


def check(text):
    ask = {"id": "ev_in", "ref": "a" * 64, "stamp": "1" * 64, "source": "ai_chat",
           "role": "self", "text": "请你整理画册。", "t_start": 3, "reflexive_filtered": False}
    answer = {"id": "ev_out", "ref": "b" * 64, "stamp": "2" * 64, "source": "ai_chat",
              "role": "agent", "text": text, "t_start": 4}
    signal = Signal(id=ask["id"], ref=ask["ref"], stamp=ask["stamp"], slot="task", key="one", at=3,
                    kind="project", event="request", owner="agent", quote=[0, 7], spans={})
    result, = with_response(ask, answer, [signal])
    assert result.event == "request" and result.owner == "agent"
    assert result.related[0].id == answer["id"]
    x, y = result.response_span
    assert 0 <= x < y <= len(text) and y - x <= 220
    return result.outcome, text[x:y]


@pytest.mark.parametrize("reply", [
    "图册尚未完成，正在排版。",
    "这个阶段不需要你确认，我会继续核对。",
    "不必等你批准。还在核对。",
    "印厂之前没有权限，现在已经恢复了。",
    "如果提交失败，可能需要你确认。",
    "请不要说已经完成了。",
    "这里写的是“请你确认报价”，只是一个示例。",
    "> 我已完成清单。\n这句话还要改。",
    "```txt\n当前阻塞\n```\n草稿还在准备。",
    "只完成了第一步，还在做第二步。",
    "我已完成了 20% 的内容。",
    "A test log says \"blocked by a missing file\".",
    "It was blocked by an issue that has since been resolved.",
    "The draft has not been completed yet.",
    "We no longer need your approval.",
    "If the paper changes, I will need your confirmation.",
    "Once the job is completed, I will send the proof.",
    "The sample field is `completed`.",
    "I completed part one. The remaining work is in progress.",
    "The guide can be printed without your approval.",
    "I haven't finished the report yet.",
    "The status isn't completed.",
    "The draft wasn't delivered.",
    "I can't say the draft is finished.",
    "I cannot see any errors in the margins.",
    "They need your permission in the example, not in this job.",
    "The sample notice reads: Please confirm this form.",
    "变更还没有完成。审批只是举例。",
    "等你确认的步骤已经取消，先不处理。",
    "当前阻塞已经解除，可以继续。",
    "我之前说已完成。更正，实际还在整理。",
    "我已完成排版。更正，文件没有生成。",
    "I have finished the export. Correction, the file was never generated.",
    "如果以后你需要的话，请告诉我。",
    "The checklist is not done.",
    "The script prints `completed` as a placeholder. Nothing was uploaded.",
    "Nothing has been submitted yet.",
    "No files were delivered.",
    "No version has been published.",
    "The paper is not ready. No work is complete.",
    "There is no evidence the export was completed.",
    "I am not currently blocked: the printer is just slow.",
    "I do not need to ask which one I should print.",
    "I finished part one. Should I be worried?",
    "If the room is unavailable, should we cancel?",
    "The sample ticket says 'Should I cancel?'",
    "申请写入授权的流程已经取消。",
    "请确认这句话只是示例。",
    "他问“选哪种纸？”我还在试色。",
    "还没完成全部内容。",
    "前一项已完成，当前仍有工作在进行。",
    "模板" + "请" * 31_980,
    "The label is ``I need your confirmation``.",
    "The line reads 'I need your confirmation'.",
    "The line reads ‘I need your confirmation’.",
    "已完成" + "1" * 31_980 + "%",
    "“" * 31_980 + "你要确认",
    "````note\n```\n请你确认报价。\n```\n````",
    "这是一段没有结束的引用“需要你确认内容。",
    "I am editing 'the story'. The example is \"I need your approval.\"",
    "已完成" + "”" * 31_980,
])
def test_uncertain_and_quoted_replies_are_not_high_priority(reply):
    assert check(reply)[0] == "response"


@pytest.mark.parametrize(("reply", "reason"), [
    ("我已完成 `paper.txt` 的导出。", "reported_delivery"),
    ("《展览手册》已经提交。", "reported_delivery"),
    ("等待你授权后才能导出。", "decision"),
    ("还需你从两种材质里选择。", "decision"),
    ("待你审批后合并。", "decision"),
    ("这一步需要你把表格发给我。", "decision"),
    ("We need you to approve the final copy.", "decision"),
    ("Awaiting your sign-off to publish.", "decision"),
    ("I cannot continue without your approval.", "decision"),
    ("I finished comparing both papers. Do you want art paper or card stock?", "decision"),
    ("Do you want to print the blue or yellow cover?", "decision"),
    ("I finished comparing both options. Should I print the first or wait?", "decision"),
    ("The plan is ready for review. Let me know which version you want printed.", "decision"),
    ("Should we postpone the print run?", "decision"),
    ("选哪种纸？你拍板以后我再印。", "decision"),
    ("两版都已完成。定哪一版？", "decision"),
    ("麻烦给我开一下目录的写入授权。", "decision"),
    ("现在需要你选择纸张。", "decision"),
    ("你想印金色还是银色？", "decision"),
    ("请确认要印多少本，我再提交报价。", "decision"),
    ("麻烦把图册的访问权限开给我。", "decision"),
    ("请告诉我用哪一版。", "decision"),
    ("我已经完成了。请你确认封面。", "decision"),
    ("当前阻塞，请你批准延长时间。", "decision"),
    ("Printing is currently blocked: the press is out of ink.", "blocked"),
    ("无法提交报价，机器还没恢复。", "blocked"),
    ("The delivery is on hold because the freezer broke.", "blocked"),
    ("目前卡在字体许可。", "blocked"),
    ("目前无法读取原始表格。", "blocked"),
    ("文件损坏，暂时没法继续。", "blocked"),
    ("The requested checklist is done.", "reported_delivery"),
    ("所有标注已校对完毕，可以打印了。", "reported_delivery"),
    ("我已完成打样清单。", "reported_delivery"),
    ("整套画册已上传到交付目录。", "reported_delivery"),
    ("画册已经整理完毕。", "reported_delivery"),
    ("Which version would you prefer, matte or gloss?", "decision"),
    ("Could you please approve the new budget?", "decision"),
    ("I need your approval to send the package.", "decision"),
    ("I'm blocked by the missing materials.", "blocked"),
    ("I can't proceed until the paper is in stock.", "blocked"),
    ("The map has been delivered.", "reported_delivery"),
    ("I have finished the layout.", "reported_delivery"),
])
def test_review_reason_does_not_change_the_original_request(reply, reason):
    assert check(reply)[0] == reason


def test_retain_offsets_even_after_quoted_multiline_text():
    text = "> I need your approval.\n" + "部分材料已到。" * 100 + "\n目前卡在材料成本，无法继续。"
    reason, quote = check(text)
    assert reason == "blocked" and "目前卡在材料成本" in quote
