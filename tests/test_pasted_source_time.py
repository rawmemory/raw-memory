"""Pastes represent the source clock. Upgrading must not duplicate old imports."""

import datetime
import time

import pytest

from context_collectors.chat import parse_pasted_chat_text
from context_hub.store import HubStore


def paste(text, source_timezone=None):
    return parse_pasted_chat_text(text, source_timezone=source_timezone, session_id="source-team")


def test_new_paste_uses_wall_clock_and_keeps_original_dedup_key(tmp_path):
    text = "[2026-11-27 18:00] Ada: Packaging approved."
    sh, = paste(text, "Asia/Shanghai")
    fixed, = paste(text, "UTC+08:00")
    old, = paste(text, "UTC")
    assert sh.t_start == fixed.t_start == old.t_start - 8 * 3600000
    assert sh.context["source_time"] == "2026-11-27T18:00:00+08:00"
    assert sh.provenance.source_id == old.provenance.source_id
    assert paste(text)[0].t_start == int(datetime.datetime(2026, 11, 27, 18).timestamp()) * 1000
    hub = HubStore(tmp_path)
    try:
        assert hub.ingest_batch([old])["created"] == 1
        assert hub.ingest_batch([sh])["updated"] == 1
        assert hub.ingest_batch([sh])["existing"] == 1
        assert len(hub.list_raw()) == 1
        assert hub.list_raw()[0]["t_start"] == sh.t_start
    finally:
        hub.close()


@pytest.mark.parametrize("zone", ["UTC+25:00", "UTC-08:60", "../UTC", "Moon/Base", "UTC+14:10"])
def test_invalid_zone_is_rejected(zone):
    with pytest.raises(ValueError, match="时区"):
        paste("[2026-11-27 18:00] Ada: Packaging approved.", zone)


def test_source_day_boundary_and_explicit_offset_override():
    rows = paste(
        "[2026-11-27 00:10+08:00] Ada: One action.\n"
        "Ada 2026/11/27 20:00+0800: Another.\n"
        "2026-11-27 21:00Z 'Ada'\nReview again.\n"
        "Ada 2026/11/27 23:00-04:00\nDone.",
        "America/New_York",
    )
    assert len(rows) == 4
    assert len({row.episode_id for row in rows}) == 1
    assert [row.context["source_time"][-6:] for row in rows] == ["+08:00", "+08:00", "+00:00", "-04:00"]
    assert time.gmtime(rows[0].t_start / 1000).tm_mday == 26
    assert time.gmtime(rows[-1].t_start / 1000).tm_mday == 28


@pytest.mark.parametrize("stamp", ["2026-03-08 02:30", "2026-11-01 01:30"])
def test_dst_discontinuity_requires_offset(stamp):
    with pytest.raises(ValueError, match="夏令时"):
        paste(f"[{stamp}] Ada: Plan reviewed.", "America/New_York")
    assert paste(f"[{stamp}-04:00] Ada: Plan reviewed.", "America/New_York")
