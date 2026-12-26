"""All Agent interfaces must redact the same evidence, while owners retain originals."""

import asyncio
import copy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.frozen_bench import _scan_outbound_leaks
from context_hub.api import create_app
from context_hub.mcp_server import _redact_expanded_payload, build_mcp_server, execute_expand
from context_hub.models import RawEventIn
from context_hub.store import INLINE_BODY_LIMIT, HubStore, HubStoreError

PHONE = "13812345678"
EMAIL = "fixture@example.invalid"
EVIDENCE = "ev_01" + PHONE + "A" * 13
DIGEST = "ab" + PHONE + "a" * 51


def example(**values):
    event = {
        "id": EVIDENCE,
        "source": "voice",
        "kind": "transcript",
        "t_start": 1_770_000_000_000,
        "actor": "self",
        "content": {
            "title": "Dendrochronology",
            "transcript": "Dendrochronology " + PHONE,
            "segments": [{"start_ms": 230, "text": "call " + PHONE}],
        },
        "privacy": {"tier": "shareable"},
        "provenance": {"connector": "mock", "source_id": "fixture", "extra": {"other": [EMAIL]}},
    }
    event.update(values)
    return RawEventIn(**event)


def test_recursive_redaction_keeps_only_well_formed_ids_and_does_not_mutate():
    payload = {
        "evidence_ids": [EVIDENCE],
        "record": {
            "id": EVIDENCE,
            "content_hash": DIGEST,
            "memos": {EMAIL: [[PHONE]]},
            "extra": {"id": EMAIL, "source_hash": PHONE, "api_key": "fixture-opaque-value"},
        },
    }
    original = copy.deepcopy(payload)
    result = _redact_expanded_payload(payload)
    assert payload == original
    assert result["record"]["id"] == result["evidence_ids"][0] == EVIDENCE
    assert result["record"]["content_hash"] == DIGEST
    assert EMAIL not in str(result) and PHONE not in str(result["record"]["extra"])
    assert "fixture-opaque-value" not in str(result)
    assert result["record"]["memos"] == {"[REDACTED:email]": [["[REDACTED:cn_mobile]"]]}
    assert not _scan_outbound_leaks(result)
    assert _scan_outbound_leaks({"id": EMAIL, "sha256": PHONE}) == ["id", "sha256"]
    assert _redact_expanded_payload(result) == result


@pytest.mark.parametrize(
    "profile,tool",
    [
        ("lite", "expand"),
        ("compact", "expand_evidence"),
        ("curator", "expand"),
        ("full", "expand"),
    ],
)
def test_every_profile_redacts_transcripts_and_provenance(tmp_path, profile, tool):
    store = HubStore(tmp_path)
    store.ingest_event(example())
    mcp = build_mcp_server(store, profile=profile)
    _, out = asyncio.run(mcp.call_tool(tool, {"id": EVIDENCE, "level": "raw"}))
    assert out["record"]["id"] == EVIDENCE
    assert "[REDACTED:cn_mobile]" in out["record"]["content"]["segments"][0]["text"]
    assert EMAIL not in str(out)
    assert not _scan_outbound_leaks(out)
    assert store.get_raw(EVIDENCE)["content"]["transcript"].endswith(PHONE)
    store.close()


@pytest.mark.parametrize(
    "profile,tool",
    [
        ("lite", "recall"),
        ("compact", "recall_memory"),
        ("full", "get_context_pack"),
        ("full", "search_context"),
    ],
)
def test_real_recall_tool_redacts_text_including_rendered_pack(tmp_path, profile, tool):
    store = HubStore(tmp_path)
    store.ingest_event(example(id="ev_sample"))
    mcp = build_mcp_server(store, profile=profile)
    _, out = asyncio.run(mcp.call_tool(tool, {"query": "Dendrochronology"}))
    assert "ev_sample" in str(out)
    assert PHONE not in json.dumps(out)
    assert EMAIL not in str(out)
    store.close()


def test_cross_page_sensitive_fragment_is_redacted_before_slicing(tmp_path: Path):
    store = HubStore(tmp_path)
    padding = "example " * (INLINE_BODY_LIMIT // 8 + 2)
    store.ingest_event(example(id="ev_page", content={"text": padding + PHONE + " end"}))
    raw = store.get_raw_content("ev_page", offset=len(padding) + 2, limit=6)
    assert raw["text"] == PHONE[2:8]
    agent = execute_expand(store, item_id="ev_page", offset=len(padding) + 2, limit=6)
    page = agent["record"]["full_content"]
    assert raw["text"] not in page["text"] and page["returned_chars"] <= 6
    assert page["next_offset"] == len(padding) + 8
    store.close()


def test_vault_is_not_an_ordinary_transcript_or_neighbor(tmp_path):
    store = HubStore(tmp_path)
    store.ingest_event(example(id="ev_vault", source="vault", privacy={"tier": "redacted"}))
    with pytest.raises(HubStoreError):
        execute_expand(store, item_id="ev_vault")
    with pytest.raises(HubStoreError):
        store.get_evidence_context_window("ev_vault", agent=True)
    assert store.get_evidence_context_window("ev_vault", agent=False)["turns"]
    store.close()


def test_http_agent_and_owner_receive_different_views(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer " + app.state.agent_token}
        assert (
            client.post("/api/v2/events", json=example(id="ev_test").model_dump()).status_code
            == 201
        )
        for path in (
            "events/ev_test",
            "events/ev_test/content",
            "events",
            "search?q=Dendrochronology",
        ):
            url = "/api/v2/" + path
            owner = client.get(url)
            agent = client.get(url, headers=headers)
            assert owner.status_code == agent.status_code == 200
            assert PHONE in owner.text
            assert PHONE not in agent.text and EMAIL not in agent.text


def test_private_cli_fails_closed_and_omits_private_fields(tmp_path, capsys, monkeypatch):
    from context_eval import cli
    from context_eval.frozen_bench import PersonalBenchmarkReport, personal_gate_failures

    report = PersonalBenchmarkReport(
        suite_name=EMAIL,
        suite_version="v3",
        bench_path=EMAIL,
        data_dir=EMAIL,
        engine_label=EMAIL,
        evaluated_at_ms=1000,
        total_cases=20,
        passed_cases=15,
        overall_pass_rate=0.75,
        pii_leak_count=0,
        stale_leak_count=0,
        avg_tokens=75,
        avg_cacheable_prefix_ratio=0.1,
        p50_latency_ms=15,
        p95_latency_ms=30,
        channel_coverage={"covered_expected_channels": 10, "pack_returned_channels": {EMAIL: 3}},
        contamination_audit={"shareable_l0_sensitive_count": 99},
        expand_outbound_audit={"local_only_sample_tested": 10, "sensitive_shareable_scanned": 99},
        vault_catalog_audit={
            "vault_cases_total": 1,
            "vault_cases_passed": 1,
            "vault_catalog_hits": 1,
        },
    )
    monkeypatch.setattr(cli, "evaluate_personal_golden_set", lambda *args, **kwargs: report)
    args = [
        "bench-personal",
        "--aggregate-only",
        "--release-gate",
        "--out",
        str(tmp_path / "report"),
        "--json-out",
        str(tmp_path / "report.json"),
    ]
    assert cli.main(args) == 0
    stdout = capsys.readouterr().out
    assert EMAIL not in stdout
    assert stdout == (tmp_path / "report").read_text() == (tmp_path / "report.json").read_text()
    assert json.loads(stdout)["gate_failures"] == []
    assert cli.main([*args, "--min-pass-rate", "0.9"]) == 1
    report.expand_outbound_audit.update(outbound_leak_count=1, sensitive_shareable_scanned=1)
    report.stale_leak_count = 1
    report.vault_catalog_audit["vault_cases_passed"] = 0
    report.channel_coverage["covered_expected_channels"] = 1
    assert cli.main(args) == 1
    assert set(json.loads((tmp_path / "report").read_text())["gate_failures"]) == {
        "missing_channel",
        "vault_catalog",
        "stale_decision",
        "partial_expansion_audit",
        "expand_privacy",
    }
    report.total_cases = 0
    assert "empty_suite" in personal_gate_failures(report)


def test_sensitive_ids_without_body_matches_must_not_skip_audit():
    value = {"unrecognized_field": [{EMAIL: "safe string"}], "source_hash": PHONE}
    paths = _scan_outbound_leaks(value)
    assert len(paths) == 2 and EMAIL not in str(paths)
    assert not _scan_outbound_leaks(_redact_expanded_payload(value))


def test_irregular_contact_fields_in_mixed_language_metadata():
    raw = {"memo": "联系" + EMAIL + "核实", "extra": {"phone": int(PHONE)}}
    out = _redact_expanded_payload(raw)
    assert len(_scan_outbound_leaks(raw)) == 2
    assert out["memo"] == "联系[REDACTED:email]核实"
    assert out["extra"]["phone"] == "[REDACTED:cn_mobile]"
    assert not _scan_outbound_leaks(out)


def test_vault_lookup_uses_only_typed_local_pointers(tmp_path):
    from context_hub.mcp_server import execute_recall
    from context_hub.remote_mcp import _execute_cloud_tool

    store = HubStore(tmp_path)
    query = "Local Vault credentials and API keys"
    untrusted = "private-marker-do-not-return"
    for key, src, connector, kind, tier in [
        ("receipt", "vault", "vault-for-agent", "vault_receipt", "redacted"),
        ("clip", "clipboard", "paste", "text", "shareable"),
        ("fake", "vault", "mock", "vault_receipt", "redacted"),
        ("hidden", "vault", "vault-for-agent", "vault_receipt", "local_only"),
    ]:
        store.ingest_event(
            example(
                id="ev_" + key,
                source=src,
                kind=kind,
                privacy={"tier": tier},
                content={"text": query + " " + untrusted, "title": untrusted},
                context={
                    "vault_record_id": "vrec_" + key,
                    "vault_kind": "credential",
                    "notes": untrusted,
                },
                provenance={"connector": connector, "source_id": key},
            )
        )
    for response in (execute_recall(store, query=query), store.search_context(query)):
        assert response["vault_catalog_only"]
        assert "vrec_receipt" in str(response)
        assert untrusted not in str(response)
        assert "vrec_hidden" not in str(response) and "vrec_fake" not in str(response)
    assert not store.search_context(query, sources=["clipboard"])["raw_matches"]
    assert not store.get_context_pack(query="vrec_nonexistent")["raw_evidence"]
    assert not store.get_context_pack(query="Search my knowledge vault for architecture").get(
        "vault_catalog_only"
    )
    for profile, name in [
        ("lite", "recall"),
        ("compact", "recall_memory"),
        ("full", "get_context_pack"),
    ]:
        mcp = build_mcp_server(store, profile=profile)
        _, response = asyncio.run(mcp.call_tool(name, {"query": query}))
        assert response["vault_catalog_only"] and untrusted not in str(response)
        assert not any(k in response for k in ("knowledge_vault", "live_context"))
    payload, failed, reason, count = _execute_cloud_tool(
        tmp_path, {"scopes": ["memories:read", "knowledge:read"]}, "recall_memory", {"query": query}
    )
    assert failed and reason == "blocked_privacy" and count == 0
    assert "vrec_" not in str(payload)
    store.close()


@pytest.mark.parametrize("connected", [False, True])
def test_deleted_vault_record_retires_receipts_without_affecting_other_records(tmp_path, connected):
    from context_vault.store import VaultStore

    store = HubStore(tmp_path)
    vault = VaultStore(tmp_path / "vault")
    password = "fixture-only-passphrase"
    vault.init_vault(password)
    ids = [
        vault.put_record(
            password,
            kind="api_key",
            label=f"fixture-{i}",
            secret_payload={"value": f"fake-credential-{i}"},
        )["id"]
        for i in range(2)
    ]
    assert vault.sync_masked_receipts_to_hub(store)["created"] == 2
    query = "Vault API key"
    before = store.get_context_pack(query=query, agent=True)
    assert all(i in str(before) for i in ids)
    vault.delete_record(ids[0], hub_store=store if connected else None)
    if not connected:
        vault.sync_masked_receipts_to_hub(store)
    after = store.get_context_pack(query=query, agent=True)
    assert ids[0] not in str(after)
    assert ids[1] in str(after)
    assert len(store.list_raw(sources=["vault"], agent=True)) == 1
    vault.delete_record(ids[1])
    assert vault.sync_masked_receipts_to_hub(store)["synced"] == 0
    assert not store.list_raw(sources=["vault"], agent=True)
    assert not store.get_context_pack(query=query, agent=True)["raw_evidence"]
    store.close()


def test_outbound_identifier_exempts_sha256_stamp_not_real_phone() -> None:
    from context_eval.frozen_bench import _scan_outbound_leaks
    from context_hub.privacy import (
        detect_outbound_sensitive,
        is_outbound_identifier,
        redact_agent_payload,
    )

    # Synthetic 64-hex SHA-256 stamp whose digit substring matches cn_mobile (138xxxxxxxx)
    stamp_with_digits = "a" * 20 + "13812345678" + "b" * 33
    assert len(stamp_with_digits) == 64
    assert "cn_mobile" in detect_outbound_sensitive(stamp_with_digits)
    assert is_outbound_identifier("stamp", stamp_with_digits) is True
    assert is_outbound_identifier("evidence_id", "ev_01ARZ3NDEKTSV4RRFFQ69G5FAV") is True
    # Non-hash phone numbers placed into stamp or normal fields must NOT be exempted
    assert is_outbound_identifier("stamp", "13812345678") is False
    assert is_outbound_identifier("text", stamp_with_digits) is False

    clean_payload = {
        "items": [
            {
                "id": "ev_01ARZ3NDEKTSV4RRFFQ69G5FAV",
                "evidence_id": "ev_01ARZ3NDEKTSV4RRFFQ69G5FAV",
                "stamp": stamp_with_digits,
                "summary": "Safe project update with no phone number",
            }
        ]
    }
    redacted_clean = redact_agent_payload(clean_payload)
    assert redacted_clean["items"][0]["stamp"] == stamp_with_digits
    assert "outbound_redacted_tags" not in redacted_clean
    assert _scan_outbound_leaks(redacted_clean) == []

    # A real phone in a normal field OR a non-64-hex phone in stamp must still be caught & redacted
    dirty_payload = {
        "items": [
            {
                "stamp": "13812345678",
                "summary": "Reach owner at 13812345678 asap",
            }
        ]
    }
    assert set(_scan_outbound_leaks(dirty_payload)) == {"items[].stamp", "items[].summary"}
    redacted_dirty = redact_agent_payload(dirty_payload)
    assert "13812345678" not in str(redacted_dirty)
    assert "cn_mobile" in redacted_dirty.get("outbound_redacted_tags", [])
