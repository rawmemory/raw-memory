"""Synthetic AX loss/recovery tests. Never probe real windows or permissions."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from context_collectors import window
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_hub.store import HubStore


@pytest.mark.parametrize(
    ("raw", "trusted", "title"),
    [
        ("read\tPreview\tapp.example\tFixture\t", True, "Fixture"),
        ("read\tPreview\tapp.example\t\t", True, ""),
        ("denied\tPreview\tapp.example\tStale\tfile:///tmp/fixture.pdf", False, ""),
        ("unknown\tPreview\tapp.example\t\t", None, ""),
        ("read\tPreview\tapp.example\tPrivate Browsing\t", None, None),
        ("read\tPreview\tapp.example\tBad\tShape\t", None, None),
    ],
)
def test_native_window_parser(
    raw: str, trusted: bool | None, title: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(window.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(window, "is_macos_screen_locked", lambda: False)
    monkeypatch.setattr(window, "sample_macos_idle_seconds", lambda: 0)

    def mock_run(command, **kwargs):
        assert command[:2] == ["osascript", "-e"]
        return subprocess.CompletedProcess(command, 0, stdout=raw + "\n", stderr="")

    monkeypatch.setattr(window.subprocess, "run", mock_run)
    sample = window.sample_macos_active_window()
    if title is None:
        assert sample is None
        return
    assert sample is not None and sample.window_title == title
    assert sample.accessibility_trusted is trusted
    assert sample.document_path == ""
    if trusted is None:
        assert (
            "accessibility_trusted"
            not in window.sample_to_raw_event(sample, device_id="test").context
        )


def test_ax_state_survives_checkpoints_without_relabeling_denied_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(window.platform, "system", lambda: "Darwin")
    store = HubStore(tmp_path / "hub")
    sink, checkpoints = DirectHubSink(store), HubCheckpointStore(store)

    def point(seconds: int, trusted: bool, title: str = "") -> window.WindowSample:
        ts = 1_766_100_000_000 + seconds * 1000
        return window.WindowSample(
            "Preview", "app.example", title, ts, ts, accessibility_trusted=trusted
        )

    ticks = iter(
        [
            point(0, False),
            point(12, False),
            point(15, True),
            point(27, True),
            point(33, True, "Fixture"),
            point(48, True, "Fixture"),
            point(52, False),
            point(65, False),
            None,
        ]
    )
    collector = window.WindowFocusCollector(
        native_sampler=lambda: next(ticks),
        screen_lock_checker=lambda: False,
        min_dwell_ms=10_000,
    )
    monkeypatch.setattr(collector, "_activitywatch_available", lambda: False)
    reports = [run_collector(collector, sink, checkpoints) for _ in range(9)]
    assert [r.status for r in reports[:3]] == ["degraded", "degraded", "ok"]
    latest = sorted(store.list_raw(sources=["window"], agent=False), key=lambda r: r["t_start"])
    contexts = [r["context"] for r in latest]
    assert [c["accessibility_trusted"] for c in contexts] == [False, True, True, False]
    assert [c["window_title_status"] for c in contexts] == [
        "permission_denied",
        "empty",
        "present",
        "permission_denied",
    ]
    assert [c["window_title"] for c in contexts] == ["", "", "Fixture", ""]
    assert [c["active_dwell_ms"] for c in contexts] == [12_000, 12_000, 15_000, 13_000]
    assert "Fixture" not in str(latest[-1])


def test_permission_change_cannot_be_hidden_as_flicker() -> None:
    def segment(start: int, end: int, trusted: bool) -> window.WindowSample:
        return window.WindowSample(
            "Preview", "app.example", "", start, end, accessibility_trusted=trusted
        )

    result = window.coalesce_window_samples(
        [
            segment(0, 13_000, True),
            segment(13_000, 14_000, False),
            segment(14_000, 28_000, True),
        ]
    )
    assert [sample.wall_dwell_ms for sample in result] == [13_000, 14_000]


def test_explicit_denial_scrubs_stale_metadata_before_project_and_text() -> None:
    sample = window.WindowSample(
        "Preview",
        "app.example",
        "stale-label",
        0,
        12_000,
        accessibility_trusted=False,
        document_path="~/Projects/stale-label/test.pdf",
        document_project="stale-label",
        document_name="stale-label.pdf",
        document_ext="pdf",
    )
    event = window.sample_to_raw_event(sample, device_id="test")
    assert "stale-label" not in str(event)
    assert event.context["window_title"] == ""
    assert "document_ext" not in event.context
