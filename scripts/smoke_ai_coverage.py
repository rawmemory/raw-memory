"""Synthetic 8,011-turn coverage and cold replay. Run with uv run python scripts/smoke_ai_coverage.py."""

from __future__ import annotations

import json
import shutil
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from context_collectors.ai_chat.archive import REFERENCE_SCHEMA
from context_collectors.ai_chat.coverage import archive_coverage, parse_coverage_file
from context_collectors.ai_chat.web_capture import WebObservation, save_turns, web_events
from context_hub.store import HubStore

N = 8011
START = 1_700_000_000_000
SID = "synthetic-long-session"


def _messages() -> list[dict]:
    return [
        dict(
            index=i,
            role="assistant" if i % 2 else "user",
            id=f"k-{i}",
            at=START + 1000 * i,
            text=f"Synthetic visible {i}",
        )
        for i in range(N)
    ]


def _capture(store: HubStore) -> None:
    messages = _messages()
    events = []
    for start in range(0, N, 24):
        batch = WebObservation(
            provider="chatgpt",
            host="chatgpt.com",
            session=SID,
            observed_at=START + 1000 * N,
            incomplete=False,
            history=True,
            turns=messages[start : start + 24],
        )
        events.extend(web_events(batch))
    assert save_turns(store, events).get("created") == N


def _compare(store: HubStore, path: Path, *, altered: bool) -> dict:
    # Regenerate the reference without reading back the stored records.
    messages = _messages()
    if altered:
        messages[20]["text"] = "Changed"
        messages[100]["role"] = "assistant"
        messages[4000]["index"], messages[4001]["index"] = 4001, 4000
        messages[-2]["at"] -= 2000
        messages[-1].pop("id")
    session = dict(provider="chatgpt", session_id=SID, messages=messages)
    path.write_text(json.dumps(dict(schema=REFERENCE_SCHEMA, sessions=[session])), encoding="utf-8")
    report = archive_coverage(store, parse_coverage_file(path))
    stats = report["messages"]
    assert report["sessions"]["matched"] == 1
    assert stats["visible_reference"] == stats["web"] == N
    assert stats["verified"] == (N - 6 if altered else N)
    assert stats["matched"] == (N - 2 if altered else N)
    for key in ("body_mismatch", "role_mismatch", "time_mismatch", "export_without_id"):
        assert stats[key] == int(altered)
    assert stats["order_mismatch"] == 2 * int(altered)
    return {"messages": stats, "recall": report["recall"]}


def main() -> None:
    with TemporaryDirectory(prefix="ai-coverage-") as directory:
        root = Path(directory)
        data, replay = root / "capture", root / "replay"
        path = root / "reference.json"
        with closing(HubStore(data)) as store:
            _capture(store)
            good = _compare(store, path, altered=False)
            bad = _compare(store, path, altered=True)
        # Transfer the append-only ledger only. The new database starts empty.
        shutil.copytree(data / "raw", replay / "raw")
        with closing(HubStore(replay)) as store:
            rebuilt = store.rebuild_from_l0()
            assert rebuilt["restored_raw_events"] == N
            assert _compare(store, path, altered=False) == good
            assert _compare(store, path, altered=True) == bad
    print(
        json.dumps(dict(synthetic=True, intact=good, altered=bad, replay=rebuilt), sort_keys=True)
    )


if __name__ == "__main__":
    main()
