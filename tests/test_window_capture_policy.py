"""Synthetic focus samples, retry receipts and device-only evidence reads."""

import datetime as dt
import io
import json
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
from test_capture_audience import _cloud

from context_collectors.runtime import DirectHubSink, HttpHubSink, HubCheckpointStore
from context_collectors.window import (
    WindowFocusCollector,
    WindowSample,
    coalesce_window_samples,
    is_blocked_window,
    sample_to_raw_event,
)
from context_hub.delivery import external_delivery
from context_hub.mobile_export import export_mobile_snapshot
from context_hub.models import PrivacyRuleIn, now_ms
from context_hub.store import HubStore


def _sample(name="Mail", title="SyntheticSorrel", *, at=None, legacy=False):
    start = at or now_ms() - 100_000
    return WindowSample(
        name, "org.example." + name.casefold(), title, start, start + 22_000,
        legacy_capture=legacy,
    )


def _event(*args, **kwargs):
    return sample_to_raw_event(_sample(*args, **kwargs), device_id="synthetic")


def test_selected_windows_are_citable_on_device_after_replay_but_never_exported(tmp_path):
    with closing(HubStore(tmp_path / "db")) as store:
        for app in ("Mail", "Messages", "TeamChat", "Messenger", "Outlook", "Editor"):
            event = _event(app, "SyntheticSorrel" + app)
            assert event.privacy.tier == "shareable"
            assert event.privacy.locked and event.privacy.device_bound
            store.ingest_event(event)
        store.rebuild_from_l0()
        rows = store.list_raw(agent=True)
        assert len(rows) == 6
        for row in rows:
            assert row["privacy"]["locked"] and row["privacy"]["device_bound"]
            assert "SyntheticSorrel" in store.get_raw(row["id"], agent=True)["title"]
            response, error, _, _ = _cloud(store, "expand_evidence", id=row["id"])
            assert error and "SyntheticSorrel" not in str(response)
        with external_delivery():
            assert not store.list_raw(agent=True)
        folder = tmp_path / "export"
        export_mobile_snapshot(store, folder)
        assert all(b"SyntheticSorrel" not in f.read_bytes() for f in folder.rglob("*") if f.is_file())


@pytest.mark.parametrize("priority", [10, 100])
def test_focus_rule_and_historical_grants_are_not_replaced(tmp_path, priority):
    at = now_ms() - 90_000
    with closing(HubStore(tmp_path)) as store:
        # Simulate replay of two pre-upgrade records. A live delivery by an
        # older client after the upgrade is still a new, device-bound capture.
        restricted = store.ingest_event(_event(at=at, legacy=True), write_l0=False)["event"]
        shared = store.ingest_event(_event("Editor", at=at, legacy=True), write_l0=False)["event"]
        late = store.ingest_event(_event("Editor", at=at + 25_000, legacy=True))["event"]
        assert late["privacy"]["device_bound"]
        store.ingest_event(_event(at=at))
        store.ingest_event(_event("Editor", at=at))
        assert store.get_raw(restricted["id"])["privacy"]["tier"] == "local_only"
        assert not store.get_raw(shared["id"])["privacy"].get("device_bound")
        store.upsert_privacy_rule(PrivacyRuleIn(
            scope="source", match_value="window", default_tier="local_only", priority=priority,
        ))
        blocked = store.ingest_event(_event("TeamChat", at=at + 44_000))["event"]
        assert blocked["privacy"]["tier"] == "local_only"
        assert blocked["privacy"]["locked"] and blocked["privacy"]["device_bound"]
        with external_delivery():
            assert store.get_raw(shared["id"], agent=True)["title"] == shared["title"]


def test_bridge_and_native_focus_apply_the_same_gate(tmp_path, monkeypatch):
    collector = WindowFocusCollector()
    monkeypatch.setattr(collector, "_activitywatch_available", lambda: True)
    windows = [
        _sample("Mail"), _sample("TeamChat"), _sample("Wallet"),
        _sample("Messages", "Verification code 000000"),
    ]
    for sample in windows:
        sample.source_kind = "activitywatch"
    monkeypatch.setattr("context_collectors.window.fetch_activitywatch_window_samples", lambda **_: windows)
    with closing(HubStore(tmp_path)) as store:
        result = collector.sync(DirectHubSink(store), HubCheckpointStore(store))
        assert result.created == 2
        rows = store.list_raw(agent=True)
        assert {r["context"]["app_name"] for r in rows} == {"Mail", "TeamChat"}
        assert all(r["privacy"]["locked"] and r["privacy"]["device_bound"] for r in rows)
        assert len(store.list_raw(agent=False)) == 2


def _activitywatch(monkeypatch, buckets):
    """Mutable AW fixtures. The server excludes rows whose start is at or before its cursor."""
    def request(url, timeout, *, loopback_only):
        assert loopback_only is True
        parts = urlsplit(url if isinstance(url, str) else url.full_url)
        if parts.path == "/api/0/buckets/":
            body = {name: {"type": "currentwindow"} for name in buckets}
        else:
            name = parts.path.split("/")[-2]
            params = parse_qs(parts.query)
            start = dt.datetime.fromisoformat(params["start"][0]) if "start" in params else None
            body = []
            for at, duration, title in buckets[name]:
                ts = dt.datetime.fromtimestamp(at / 1000, tz=dt.UTC)
                if not start or ts > start:
                    body.append({
                        "timestamp": ts.isoformat(), "duration": duration,
                        "data": {"app": "Mail", "title": title},
                    })
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr("context_collectors.window.open_loopback_aware", request)
    monkeypatch.setattr(WindowFocusCollector, "_activitywatch_available", lambda _: True)
    return lambda: WindowFocusCollector(native_sampler=lambda: None, screen_lock_checker=lambda: False)


@pytest.mark.parametrize("old_checkpoint", [False, True])
def test_aw_growing_dwell_crosses_threshold_and_updates_once_after_restart(tmp_path, monkeypatch, old_checkpoint):
    at = now_ms() - 4_000_000
    name = "synthetic-device"
    title = "SyntheticMutableForeground"
    buckets = {name: [(at, 4, title)]}
    collector = _activitywatch(monkeypatch, buckets)
    key = f"aw:{collector().activitywatch_url}"
    with closing(HubStore(tmp_path)) as store:
        cp, sink = HubCheckpointStore(store), DirectHubSink(store)
        if old_checkpoint:
            cp.put("window", key, cursor={"last_ts_ms": at + 4_000})
        else:
            assert collector().sync(sink, cp).events_emitted == 0
        buckets[name] = [(at, 10, title)]
        assert collector().sync(sink, cp).created == 1
        first, = store.list_raw(agent=True)
        for seconds in (1800, 3600):
            buckets[name] = [(at, seconds, title)]
            assert collector().sync(sink, cp).updated == 1
            assert collector().sync(sink, cp).events_emitted == 0
            row, = store.list_raw(agent=True)
            assert row["id"] == first["id"] and row["t_end"] == at + seconds * 1000
            assert row["context"]["active_dwell_ms"] == seconds * 1000
        cursor = str(cp.get("window", key)["cursor"])
        assert name not in cursor and title not in cursor


def test_aw_short_fragments_and_independent_buckets_retry_after_partial_delivery(tmp_path, monkeypatch):
    at = now_ms() - 300_000
    buckets = {"one": [(at, 6, "A")], "two": [(at + 50_000, 20, "B")]}
    collector = _activitywatch(monkeypatch, buckets)
    key = f"aw:{collector().activitywatch_url}"
    with closing(HubStore(tmp_path)) as store:
        cp, sink = HubCheckpointStore(store), DirectHubSink(store)
        assert collector().sync(sink, cp).created == 1
        checkpoint = cp.get("window", key)["cursor"]
        buckets["one"].append((at + 6_000, 6, "A"))
        buckets["two"].append((at + 71_000, 12, "C"))
        with monkeypatch.context() as m:
            m.setattr(sink, "emit_batch", lambda *_: {"created": 1})
            with pytest.raises(OSError, match="Incomplete"):
                collector().sync(sink, cp)
        assert cp.get("window", key)["cursor"] == checkpoint
        assert collector().sync(sink, cp).created == 2
        assert collector().sync(sink, cp).events_emitted == 0
        assert sorted((r["t_start"], r["t_end"]) for r in store.list_raw(agent=True)) == [
            (at, at + 12_000), (at + 50_000, at + 70_000), (at + 71_000, at + 83_000),
        ]


def test_aw_tail_crosses_neither_an_excluded_window_nor_the_legacy_history_bound(tmp_path, monkeypatch):
    at = now_ms() - 3_700_000
    buckets = {"watcher": [(at - 50_000, 20, "Old history"), (at, 3600, "A")]}
    collector = _activitywatch(monkeypatch, buckets)
    key = f"aw:{collector().activitywatch_url}"
    with closing(HubStore(tmp_path)) as store:
        cp, sink = HubCheckpointStore(store), DirectHubSink(store)
        cp.put("window", key, cursor={"last_ts_ms": at + 1_800_000})
        assert collector().sync(sink, cp).created == 1
        buckets["watcher"].extend([(at + 3_600_000, 1, "Password"), (at + 3_601_000, 2, "A")])
        assert collector().sync(sink, cp).events_emitted == 0
        buckets["watcher"][-1] = (at + 3_601_000, 11, "A")
        assert collector().sync(sink, cp).created == 1
        assert sorted(r["t_start"] for r in store.list_raw(agent=True)) == [at, at + 3_601_000]
        assert "Password" not in str(cp.get("window", key))


@pytest.mark.parametrize(("app", "title"), [
    ("Wallet", "Balance"), ("ExampleBank", "Account"), ("钱包", "余额"),
    ("Keychain Access", "Login"), ("Passwords", "Account"), ("SecurityAgent", "Login"),
    ("Mail", "密码"), ("TeamChat", "Password"), ("Browser", "Private Browsing"),
    ("Mail", "Verification code 123456"), ("Messages", "otp 654321"),
    ("Mail", "验证码"), ("TeamChat", "api_key=example"), ("Editor", "ghp_" + "X" * 36),
    ("Browser", "Incognito"), ("Editor", "seed phrase"), ("Editor", "Passkey"),
])
def test_focus_blocked_before_coalescing_or_direct_conversion(app, title):
    sample = _sample(app, title)
    assert is_blocked_window(app, sample.app_bundle, title)
    assert not coalesce_window_samples([sample])
    with pytest.raises(ValueError, match="excluded"):
        sample_to_raw_event(sample, device_id="synthetic")


def test_unversioned_open_focus_is_closed_before_new_collection(tmp_path, monkeypatch):
    monkeypatch.setattr("context_collectors.window.platform.system", lambda: "Darwin")
    at = now_ms() - 190_000
    old = _sample(at=at)
    samples = iter([_sample(at=at + 30_000), None])
    collector = WindowFocusCollector(
        native_sampler=lambda: next(samples), screen_lock_checker=lambda: False,
    )
    monkeypatch.setattr(collector, "_activitywatch_available", lambda: False)
    with closing(HubStore(tmp_path)) as store:
        cp, sink = HubCheckpointStore(store), DirectHubSink(store)
        cp.put("window", "macos_native:active", cursor={"open_session": {
            "app_name": old.app_name, "app_bundle": old.app_bundle, "window_title": old.window_title,
            "t_start": old.t_start, "t_end": old.t_end,
        }})
        assert collector.sync(sink, cp).created == 1
        assert not store.list_raw(agent=True)
        assert collector.sync(sink, cp).created == 1
        assert len(store.list_raw(agent=False)) == 2
        new, = store.list_raw(agent=True)
        assert new["t_start"] == at + 30_000 and new["privacy"]["device_bound"]


def test_window_spool_waits_for_capable_local_engine_and_preserves_old_scope(tmp_path, monkeypatch):
    sink = HttpHubSink("http://127.0.0.1:8765", spool_dir=tmp_path)
    receipts, calls = [], []
    support = {}

    def request(method, path, body):
        calls.append(method)
        if method == "GET":
            return support
        receipts.extend(body["events"])
        return {"created": len(body["events"])}

    monkeypatch.setattr(sink, "_request_json", request)
    assert sink.emit_batch("window", [_event(), _event("Editor")])["spooled"] == 2
    assert sink.emit_batch("window", [_event("Messages", legacy=True)])["spooled"] == 1
    for unavailable in (1, False, "true", None):
        support.update(device_bound_supported=unavailable)
        assert sink.drain_spool("window") == 0
    assert calls == ["GET"] * 5 and not receipts
    support.update(device_bound_supported=True)
    assert sink.drain_spool("window") == 3
    assert sink.drain_spool("window") == 0
    assert all(r["privacy"]["device_bound"] and r["privacy"]["locked"] for r in receipts[:2])
    assert receipts[2]["privacy"]["tier"] == "local_only"
    remote = HttpHubSink("https://example.invalid")
    monkeypatch.setattr(remote, "_request_json", lambda *_: pytest.fail("must not leave loopback"))
    with pytest.raises(OSError):
        remote.emit_batch("window", [_event()])
