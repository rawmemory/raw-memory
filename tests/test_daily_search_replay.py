"""A visit-scoped search must never overrule its daily predecessor during replay."""

from __future__ import annotations

from contextlib import closing

import pytest

from context_hub.store import HubStore, HubStoreError

_TIME = 1_700_000_000_000
_DAILY = "ab" * 12
_VISIT = _DAILY + ":v42"


def _event(rid: str, source_id: str, *, observed: int = _TIME) -> dict:
    return {
        "id": rid, "source": "browser", "kind": "search_query",
        "t_start": _TIME, "t_end": _TIME, "t_observed": observed,
        "content": {"title": "Synthetic orchard"},
        "context": {"capture_method": "history", **({"visit_id": 42} if ":v" in source_id else {})},
        "privacy": {"tier": "shareable"},
        "provenance": {"connector": "history/example-search", "source_id": source_id},
    }


@pytest.mark.parametrize("policy", ["withdrawn", "redacted", "local_only", "shareable"])
def test_replay_without_l0_writes_respects_daily_policy_and_preserves_identity(tmp_path, policy):
    with closing(HubStore(tmp_path)) as store:
        store.ingest_event(_event("ev_daily", _DAILY))
        visit = _event("ev_visit", _VISIT)
        if policy == "withdrawn":
            store.delete_raw("ev_daily")
            with pytest.raises(HubStoreError) as exc:
                store.ingest_event(visit, write_l0=False)
            assert exc.value.status == 410
            return
        store.update_raw_privacy("ev_daily", policy)
        row = store.ingest_event(visit, write_l0=False)["event"]
        assert row["id"] == "ev_visit" and row["provenance"]["source_id"] == _VISIT
        assert row["privacy"]["tier"] == policy
        if policy != "shareable":
            assert row["privacy"]["locked"]


@pytest.mark.parametrize("legacy_first", [True, False])
@pytest.mark.parametrize("policy", ["withdrawn", "redacted", "local_only", "shareable"])
def test_cold_rebuild_retains_daily_controls_in_either_order(tmp_path, legacy_first, policy):
    with closing(HubStore(tmp_path)) as store:
        log = store.raw_log
        log.append(_event("ev_visit", _VISIT, observed=_TIME + int(legacy_first)))
        log.append(_event("ev_daily", _DAILY, observed=_TIME + int(not legacy_first)))
        log.append(_event("ev_other", "cd" * 12 + ":v42", observed=_TIME + 2))
        if policy == "withdrawn":
            log.record_tombstone("ev_daily", _TIME + 10)
        else:
            log.record_privacy_override("ev_daily", policy, _TIME + 10)
            log.record_privacy_override("ev_visit", "shareable", _TIME + 11, lock=False)
        archive = {p: p.read_bytes() for p in log.root.rglob("*.jsonl")}
        expected = 1 if policy == "withdrawn" else 3
        for restored in (expected, 0):
            report = store.rebuild_from_l0()
            assert report["restored_raw_events"] == restored
            assert report["indexed_raw_events"] == expected
            assert "ev_other" in {e["id"] for e in store.list_raw(agent=True)}
            rows = {e["id"]: e for e in store.list_raw()}
            if policy == "withdrawn":
                assert set(rows) == {"ev_other"}
            else:
                visit = rows["ev_visit"]
                assert visit["provenance"]["source_id"] == _VISIT
                assert rows["ev_daily"]["provenance"]["source_id"] == _DAILY
                assert visit["privacy"]["tier"] == policy
                if policy != "shareable":
                    assert visit["privacy"]["locked"]
                if policy == "local_only":
                    assert {e["id"] for e in store.list_raw(agent=True)} == {"ev_other"}
            assert archive == {p: p.read_bytes() for p in log.root.rglob("*.jsonl")}


@pytest.mark.parametrize("withdrawn", [True, False])
def test_rebuild_repairs_a_previously_indexed_visit(tmp_path, withdrawn):
    with closing(HubStore(tmp_path)) as store:
        store.ingest_event(_event("ev_visit", _VISIT))
        store.ingest_event(_event("ev_daily", _DAILY))
        if withdrawn:
            store.delete_raw("ev_daily")
        else:
            store.update_raw_privacy("ev_daily", "local_only")
        assert store.rebuild_from_l0()["restored_raw_events"] == 0
        assert not store.list_raw(agent=True)
        if withdrawn:
            assert not store.list_raw()
        else:
            visit = store.get_raw("ev_visit")
            assert visit["privacy"]["tier"] == "local_only"
            assert visit["privacy"]["locked"]


def test_rebuild_applies_effective_daily_grant_without_relaxing_visit_or_other_connectors(tmp_path):
    with closing(HubStore(tmp_path)) as store:
        daily = _event("ev_daily", _DAILY)
        daily["privacy"] = {"tier": "local_only", "locked": True}
        store.raw_log.append(daily)
        store.raw_log.record_privacy_override("ev_daily", "shareable", _TIME + 10, lock=False)
        store.raw_log.append(_event("ev_visit", _VISIT, observed=_TIME + 1))
        restricted = _event("ev_sensitive", _DAILY + ":v43")
        restricted["context"]["visit_id"] = 43
        restricted["privacy"] = {"tier": "local_only", "locked": True}
        store.raw_log.append(restricted)
        other = _event("ev_other", _DAILY)
        other["provenance"]["connector"] = "history/other-search"
        store.raw_log.append(other)
        store.raw_log.record_tombstone("ev_other", _TIME + 10)
        assert store.rebuild_from_l0()["restored_raw_events"] == 3
        assert {row["id"] for row in store.list_raw(agent=True)} == {"ev_daily", "ev_visit"}
        assert store.get_raw("ev_sensitive")["privacy"]["tier"] == "local_only"
