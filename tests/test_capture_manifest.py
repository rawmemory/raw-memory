"""Ground truth is built from the fixture, never the ingestion parser or index."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from context_collectors import capture_manifest as manifest
from context_collectors.registry import set_builtin_module_config
from context_eval.bundled_connectors import BUNDLED_SOURCES
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore

_MARK = "synthetic-moonbeam-样例"
_AT = now_ms() - 240_000


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _key(source, sid):
    return _hash(json.dumps([source, _MARK, sid], ensure_ascii=False, separators=(",", ":")))


def _reference(source="example.sample", kind="entry", text=_MARK):
    first = {"key": _key(source, "a"), "state": "expected", "kind": kind, "version": "v1",
             "t_start": _AT, "body_sha256": _hash(text), "title_sha256": _hash(_MARK)}
    if source == "window":
        first["window_title_sha256"] = _hash("focus")
    return {"schema": "capture-reference-v1", "source": source, "connector": _MARK,
            "since_ms": _AT, "through_ms": _AT + 5, "snapshot_ms": _AT + 1000, "complete": True,
            "total": 1, "items": [first]}


def _ingest(hub, source="example.sample", kind="entry", text=_MARK, sid="a", at=_AT, expiry=None, context=None):
    event = RawEventIn.model_validate({
        "source": source, "kind": kind, "t_start": at, "t_end": at, "actor": "self",
        "content": {"title": _MARK, "text": text}, "valid_until": expiry,
        "context": {"window_title": "focus"} if context is None else context,
        "provenance": {"connector": _MARK, "source_id": sid, "version": "v1"},
        "privacy": {"tier": "local_only"},
    })
    return hub.ingest_event(event, sync_md=False)["event"]["id"]


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path / "hub")
    try:
        yield store
    finally:
        store.close()


def _compare(tmp_path, doc):
    path = tmp_path / "ref.json"
    path.write_text(json.dumps(doc))
    result = manifest.report(tmp_path / "hub", path)
    assert "moonbeam" not in json.dumps(result)
    return result


@pytest.mark.parametrize("source,kind", [
    ("window", "window_focus"), ("clipboard", "copy"), ("voice", "transcript_segment"),
    ("ai_chat", "chat_turn"), ("browser", "page_read"), ("example.sample", "entry"),
    *((ns, "entry") for ns in BUNDLED_SOURCES.values()),
])
def test_independent_fingerprint_across_sources(tmp_path, hub, source, kind):
    doc = _reference(source, kind)
    _ingest(hub, source, kind)
    result = _compare(tmp_path, doc)
    assert result["status"] == "observed_match", result
    assert result["counts"]["matched"] == result["expected"] == 1
    assert result["fields_requested"]["body_sha256"] == 1
    doc["items"][0]["body_sha256"] = _hash("other")
    assert _compare(tmp_path, doc)["counts"]["content_mismatch"] == 1


@pytest.mark.parametrize("field,change,reason", [
    ("version", "v0", "version_mismatch"), ("t_start", _AT + 1, "time_mismatch"),
    ("kind", "other", "kind_mismatch"), ("key", _hash("different"), "missing"),
])
def test_equal_totals_do_not_prove_capture(tmp_path, hub, field, change, reason):
    _ingest(hub)
    doc = _reference()
    doc["items"][0][field] = change
    result = _compare(tmp_path, doc)
    assert result["status"] == "review" and result["counts"][reason] == 1
    assert result["counts"]["index_only"] == int(field == "key")


def test_partial_empty_duplicate_unverifiable_lists_do_not_pass(tmp_path, hub):
    doc = _reference()
    assert _compare(tmp_path, dict(doc, items=[], total=0))["status"] == "review"
    _ingest(hub)
    for override in ({"complete": False}, {"total": 2}, {"items": doc["items"] * 2, "total": 2}):
        assert _compare(tmp_path, dict(doc, **override))["status"] == "review"
    for override in ({"source": "vault.secret"}, {"complete": 1}, {"total": True},
                     {"snapshot_ms": _AT}, {"snapshot_ms": now_ms()+60000}, {"extra": _MARK}):
        assert _compare(tmp_path, dict(doc, **override)) == {"status": "invalid_reference"}
    for src, kind in (("window", "window_focus"), ("clipboard", "copy"), ("browser", "page_read")):
        other = _reference(src, kind)
        other["items"][0].pop("body_sha256" if src != "window" else "window_title_sha256")
        assert _compare(tmp_path, other) == {"status": "invalid_reference"}


def test_deletion_expiry_and_exclusion_do_not_mask_resurrections(tmp_path, hub):
    doc = _reference()
    _ingest(hub)
    deleted = _ingest(hub, sid="b")
    _ingest(hub, sid="c", expiry=_AT+2)
    for sid, state in (("b", "withdrawn"), ("c", "expired"), ("d", "excluded")):
        doc["items"].append({"key": _key(doc["source"], sid), "state": state})
    doc["total"] = 4
    assert _compare(tmp_path, doc)["counts"]["retained_against_policy"] == 1
    hub.delete_raw(deleted)
    result = _compare(tmp_path, doc)
    assert result["status"] == "observed_match" and result["counts"]["expired"] == 1
    _ingest(hub, sid="d", at=_AT-5)
    assert _compare(tmp_path, doc)["counts"]["retained_against_policy"] == 1


def test_missing_receipt_and_cold_guard(tmp_path, hub):
    import sqlite3
    from contextlib import closing

    _ingest(hub)
    doc = _reference()
    key = _key(doc["source"], "x")
    doc["items"].append({"key": key, "state": "withdrawn"})
    doc["total"] = 2
    assert _compare(tmp_path, doc)["counts"]["unverified_withdrawal"] == 1
    with closing(sqlite3.connect(tmp_path / "hub/hub.sqlite3")) as db:
        db.execute("INSERT INTO replay_tombstones VALUES (?)", (key,))
        db.commit()
        assert _compare(tmp_path, doc)["status"] == "observed_match"
        db.execute("INSERT INTO replay_tombstones VALUES (?)", (_key(doc["source"], "a"),))
        db.commit()
        assert _compare(tmp_path, doc)["counts"]["retained_against_policy"] == 1


def test_damaged_body_cannot_match_a_surviving_title_or_digest(tmp_path, hub):
    body = _MARK * 5000
    doc = _reference(text=body)
    _ingest(hub, text=body)
    assert _compare(tmp_path, doc)["status"] == "observed_match"
    blob, = (tmp_path / "hub/blobs").glob("*/*.txt")
    blob.write_text("damaged")
    assert _compare(tmp_path, doc)["counts"]["content_unavailable"] == 1


def test_no_silent_discovery_or_consent_repair(tmp_path, hub):
    root = tmp_path / "hub"
    doc = _reference("clipboard", "copy")
    _ingest(hub, "clipboard", "copy")
    set_builtin_module_config(root, "clipboard", enabled=False)
    assert _compare(tmp_path, doc) == {"status": "disabled_or_paused"}
    paused = root / "privacy_pause.json"
    paused.write_text("{")
    assert _compare(tmp_path, _reference()) == {"status": "disabled_or_paused"}
    assert paused.read_text() == "{"
    path = tmp_path / "ref.json"
    link = tmp_path / "symlink"
    link.symlink_to(path)
    assert manifest.report(root, link) == {"status": "invalid_reference"}
    path.write_text('{"total":10,' + json.dumps(doc)[1:])
    assert manifest.report(root, path) == {"status": "invalid_reference"}


def test_cli_fixed_output_and_reference_change(tmp_path, hub, monkeypatch):
    _ingest(hub)
    doc = _reference()
    _compare(tmp_path, doc)
    ref = tmp_path / "ref.json"
    cmd = [sys.executable, "-IB", str(Path(__file__).parents[1] / "scripts/audit_capture_manifest.py"),
           "--source-dir", str(tmp_path / "hub"), "--manifest", str(ref)]
    for args, rc in (([], 0), ([_MARK], 2)):
        p = subprocess.run(cmd + args, capture_output=True, text=True)
        assert p.returncode == rc and not p.stderr and "moonbeam" not in p.stdout
        assert "status" in json.loads(p.stdout)
    original = manifest._compare

    def race(*args):
        value = original(*args)
        ref.write_text("{}")
        return value

    monkeypatch.setattr(manifest, "_compare", race)
    assert _compare(tmp_path, doc) == {"status": "reference_changed"}


def test_opt_in_separates_diagnostics_from_source_population(tmp_path, hub):
    from context_collectors.capture_coverage import report

    root = tmp_path / "hub"
    options = dict(since_ms=_AT, through_ms=_AT+5)
    with pytest.raises(ValueError):
        report(root, ["window"], **options, fields=True)
    for n, ctx in enumerate([
        {"window_title_status": "permission_denied"}, {"window_title": " "},
        {"window_title": _MARK}, {"window_title": _MARK, "accessibility_trusted": False},
        {"window_title_status": "access_revoked"},
    ]):
        _ingest(hub, "window", "window_focus", sid=str(n), at=_AT+n, context=ctx)
    _ingest(hub, "window", "window_focus", sid="expired", at=_AT, expiry=_AT+1)
    _ingest(hub, "clipboard", "copy")
    assert "field_receipts" not in report(root, ["window"], **options)["channels"][0]
    result = report(root, ["window", "clipboard", "browser"], **options, compare=True, fields=True)
    assert result["status"] == "review" and _MARK not in json.dumps(result, ensure_ascii=False)
    titles, copies, pages = (c["field_receipts"] for c in result["channels"])
    assert titles == {"independent_total": None, "basis": "indexed_receipts", "present": 1,
                      "denied": 3, "empty_or_unknown": 1, "first_denial_in_window_ms": _AT,
                      "trailing_denials_in_window_since_ms": _AT+3}
    assert copies["copies"] == copies["with_text_length"] == 1
    assert copies["latest_copy_in_window_ms"] == _AT
    assert pages["progress_visits"] == 0 and pages["independent_total"] is None


def test_owner_pauses_while_checking_content(tmp_path, hub, monkeypatch):
    _ingest(hub)
    original = manifest._match

    def paused(*args):
        verdict = original(*args)
        (tmp_path / "hub/privacy_pause.json").write_text("{")
        return verdict

    monkeypatch.setattr(manifest, "_match", paused)
    assert _compare(tmp_path, _reference()) == {"status": "disabled_or_paused"}


def test_expiry_during_comparison_disallows_green(tmp_path, hub, monkeypatch):
    from types import SimpleNamespace

    _ingest(hub, expiry=_AT + 60_000)
    clock = iter([_AT + 30_000, _AT + 61_000])
    monkeypatch.setattr(manifest, "time", SimpleNamespace(time_ns=lambda: next(clock) * 1_000_000))
    assert _compare(tmp_path, _reference()) == {"status": "archive_changed"}


@pytest.mark.parametrize("omitted", ["version", "body_sha256"])
def test_unverified_version_or_body_blocks_green(tmp_path, hub, omitted):
    _ingest(hub)
    doc = _reference()
    del doc["items"][0][omitted]
    result = _compare(tmp_path, doc)
    assert result["status"] == "review"
    assert result["counts"]["unverified_fields"] == 1
