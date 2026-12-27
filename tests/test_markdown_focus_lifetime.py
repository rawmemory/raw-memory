"""A focus can expire independently of the user's other Markdown profile entries."""

from __future__ import annotations

import json

import pytest

from context_hub import md_memory, md_memory_bridge
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import (
    expand_markdown_card,
    recall_markdown_memory,
    render_markdown_hook_context,
)
from context_hub.models import now_ms
from context_hub.remote_mcp import build_portable_context_brief
from context_hub.store import HubStore, HubStoreError


def test_profile_focus_expiry_matches_hook_recall_expansion_and_portable_brief(tmp_path, monkeypatch):
    hub = HubStore(tmp_path)
    try:
        ms = MarkdownMemoryStore(tmp_path / "memory")
        then = now_ms() + 10_000
        path = "user/profile.md"
        ms.upsert_card(
            card_id="user_profile", rel_path=path, kind="user_profile", scope="global", title="User profile",
            body=("# User profile\n\n## Current Focus\n"
                  f"- (atlas) RetiredItem <!-- until-ms={then} -->\n"
                  f"- (atlas) ActiveItem <!-- until-ms={then + 10_000} -->\n"
                  f"- (quartz) OtherProject <!-- until-ms={then + 10_000} -->"),
        )
        original = (ms.root / path).read_bytes()

        def as_of(at):
            for module in (md_memory, md_memory_bridge):
                monkeypatch.setattr(module, "now_ms", lambda: at)

        def views():
            return [
                render_markdown_hook_context(tmp_path, project="atlas"),
                json.dumps(recall_markdown_memory(tmp_path, project="atlas")),
                json.dumps(build_portable_context_brief(tmp_path, project="atlas", store=hub)),
            ]

        as_of(then - 1)
        assert all("RetiredItem" in text for text in views())
        as_of(then)
        for text in views():
            assert "ActiveItem" in text
            assert all(word not in text for word in ("RetiredItem", "OtherProject", "until-ms"))
        for key in ("user_profile", path):
            opened = expand_markdown_card(hub, key)
            assert opened and "ActiveItem" in opened["record"]["body"]
            assert all(word not in json.dumps(opened) for word in ("RetiredItem", "until-ms"))
        as_of(then + 10_000)
        for text in views():
            assert all(word not in text for word in ("ActiveItem", "RetiredItem", "OtherProject", "until-ms"))
        with pytest.raises(HubStoreError) as exc:
            expand_markdown_card(hub, "user_profile")
        assert exc.value.status == 403
        assert (ms.root / path).read_bytes() == original
    finally:
        hub.close()
