"""A fresh native CLI session can contain a pathless instruction envelope."""

import pytest

from context_collectors.ai_chat.parsers import is_human_visible_turn


@pytest.mark.parametrize("suffix", ["", " for /tmp/show", " for a b"])
@pytest.mark.parametrize("tail", ["", "\n<environment_context>dir</environment_context>\n"])
def test_session_instructions_are_not_requests(suffix, tail):
    packet = f"# AGENTS.md instructions{suffix}\r\n\r\n<INSTRUCTIONS>\nReminder\n</INSTRUCTIONS>{tail}"
    assert not is_human_visible_turn("user", packet)
    assert is_human_visible_turn("user", packet + "\nHow do I change this rule?")
    assert is_human_visible_turn("assistant", packet)
    assert is_human_visible_turn("user", "# AGENTS.md instructions\nPlease revise the introduction.")
