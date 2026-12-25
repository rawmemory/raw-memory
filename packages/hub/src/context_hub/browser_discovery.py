"""Browser quality predicates for Agent discovery, independent of permissions.

Use existing raw events even on read-only stores that have never opened the
owner's browser view. Exact ID expansion still uses the original visibility
checks and can inspect the unfiltered history.
"""

from __future__ import annotations

import json

from .browser_quality import history_metadata_only, preview
from .models import now_ms


def page_signal(event_json: str) -> int:
    """Return 0 for a placeholder, 1 for a real title, 2 for usable content."""
    try:
        event = json.loads(event_json)
    except (TypeError, ValueError, RecursionError):
        return 0
    return signal(event)


def signal(event: dict) -> int:
    if not isinstance(event, dict) or not isinstance(event.get("content"), dict):
        return 0
    content = event["content"]
    ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
    excerpts = content.get("excerpts")
    if isinstance(excerpts, list) and any(
        isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip() for item in excerpts
    ):
        return 2
    if content.get("body_blob_sha256") and (
        event.get("kind") != "page_visit" or not history_metadata_only(ctx, content)
    ):
        return 2
    title, body = preview(event.get("kind"), ctx, content)
    # Some older desktop connectors used page_visit for an authored text
    # capture with no page URL or history provenance. Keep that actual text.
    if (title and content.get("text") == title and not content.get("url") and not content.get("url_norm")
            and not ctx.get("content_source") and not ctx.get("capture_method")):
        return 2
    return 2 if body else int(bool(title))


def raw_filter(alias: str = "r", *, include_titles: bool) -> str:
    # CASE short-circuits so non-browser, bookmark, pin and excerpt candidates
    # never send an event payload across the SQLite/Python boundary.
    if not alias.isidentifier():
        raise ValueError("Invalid SQL alias")
    # Most history imports put exactly the title and URL in the body. An
    # all-history recent page should not deserialize thousands of JSON rows
    # in Python. Fall through for annotations or nonstandard legacy payloads.
    skip_stub = "" if include_titles else f"""
        WHEN {alias}.kind='page_visit' AND {alias}.body_blob_sha256 IS NULL
         AND {alias}.body_text IN ({alias}.title||char(10)||{alias}.locator,{alias}.locator)
         AND instr({alias}.event_json,'"excerpts"')=0 THEN 0"""
    return f"""(CASE WHEN {alias}.source!='browser' THEN 1
        WHEN {alias}.valid_until IS NOT NULL AND {alias}.valid_until<={int(now_ms())} THEN 0
        WHEN {alias}.kind NOT IN ('page_visit','page_read') THEN 1
        {skip_stub}
        ELSE rm_browser_signal({alias}.event_json)>={1 if include_titles else 2} END)"""


def episode_filter(alias: str = "episodes", *, include_titles: bool) -> str:
    """Keep curated work and mixed episodes. Apply after full citation checks."""
    if not alias.isidentifier():
        raise ValueError("Invalid SQL alias")
    return f"""({alias}.primary_source!='browser' OR {alias}.status='curated'
        OR {alias}.summary!='' OR {alias}.overview!=''
        OR EXISTS (SELECT 1 FROM episode_events be CROSS JOIN raw_events br ON br.id=be.raw_id
                   WHERE be.episode_id={alias}.id AND br.deleted=0
                     AND {raw_filter('br', include_titles=include_titles)}))"""
