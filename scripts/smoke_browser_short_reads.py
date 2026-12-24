"""Offline MV3 acceptance for the shipped 10s preview and 30s article gates.

Uses the same isolated temporary Hub, browser and synthetic activity signal
as bench_browser_attention. No live account, user data, or external requests.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from bench_browser_attention import STORY, browser_run, events, wait_for_events

from context_hub.blob_store import BlobStore


def reads(rows, url):
    return [r for r in rows if r["kind"] == "page_read" and r["content"]["url"] == url]


def verify(dist: Path, profile: Path):
    with browser_run(dist, profile, False) as (root, page, _, _, _):
        page.goto(STORY)
        cdp = page.context.new_cdp_session(page)
        cdp.send("Performance.enable")

        def script_ms():
            return next(m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]
                        if m["name"] == "ScriptDuration") * 1000

        def check_preview(url):
            page.wait_for_timeout(9000)
            assert not reads(events(root), url)
            before = script_ms()
            rows = wait_for_events(root, page, lambda rr: reads(rr, url))
            cost = round(script_ms() - before, 2)
            [sample] = reads(rows, url)
            ctx, body = sample["context"], sample["content"]
            assert ctx["capture_stage"] == "preview" and ctx["truncated"]
            assert ctx["capture_trigger"] == "implicit_dwell" and 10000 <= ctx["dwell_ms"] < 15000
            assert body["format"] == "plain_text" and 40 <= len(body["text"]) <= 2048
            assert "Testing the visibility" in body["text"] and "PRIVATE" not in str(sample)
            return sample, cost

        first, preview_ms = check_preview(STORY)
        next_url = STORY + "-long"
        page.goto(next_url)
        second, second_ms = check_preview(next_url)
        assert first["context"]["visit_id"] != second["context"]["visit_id"]
        page.wait_for_timeout(18000)
        assert reads(events(root), next_url)[0]["context"]["capture_stage"] == "preview"
        rows = wait_for_events(root, page, lambda rr: any(
            r["content"]["format"] == "markdown" for r in reads(rr, next_url)
        ))
        [complete] = reads(rows, next_url)
        [retained] = reads(rows, STORY)
        assert retained == first
        assert "capture_stage" not in complete["context"] and not complete["context"]["truncated"]
        assert complete["context"]["dwell_ms"] >= 30000
        assert complete["context"]["capture_seq"] > second["context"]["capture_seq"]
        assert complete["context"]["visit_id"] == second["context"]["visit_id"]
        assert complete["provenance"]["source_id"] == second["provenance"]["source_id"]
        body = complete["content"]
        sha = body.get("body_blob_sha256")
        text = BlobStore(root / "data" / "blobs", create=False).verify_blob_text(sha) if sha else body["text"]
        assert len(text) > 2048 and "PRIVATE" not in text
        print(json.dumps({
            "reads": 2, "retained_preview": True, "full_chars": len(text),
            "preview_dwell_ms": [r["context"]["dwell_ms"] for r in (first, second)],
            "full_dwell_ms": complete["context"]["dwell_ms"],
            "renderer_script_ms_around_preview": [preview_ms, second_ms],
        }))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("extensions/browser/dist"))
    parser.add_argument("--profile", type=Path, default=os.environ.get("RAW_MEMORY_FEED_PROFILE"))
    args = parser.parse_args()
    if not args.profile:
        parser.error("Pass --profile or set RAW_MEMORY_FEED_PROFILE")
    verify(args.dist, args.profile)
