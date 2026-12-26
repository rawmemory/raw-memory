"""A Vault hit needs an eligible receipt on the actual Pack and MCP responses."""

import json
from pathlib import Path

import pytest

from context_eval import frozen_bench as bench
from context_hub.agent_catalog import is_vault_lookup
from context_hub.mcp_server import _json_tokens, execute_recall
from context_hub.models import RawEventIn, now_ms
from context_hub.remote_mcp import _execute_cloud_tool
from context_hub.store import HubStore

TARGET = "ev_catalog_target"
OTHER = "ev_catalog_other"
OPAQUE = "vault_0" + "A" * 25
CANARY = "fixture-only-do-not-display"


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    store = HubStore(root)
    try:
        for eid, rid, tier, connector in (
            (TARGET, "vrec_fixture", "redacted", "vault-for-agent"),
            (OTHER, OPAQUE, "redacted", "vault-for-agent"),
            ("ev_catalog_blocked", "vrec_blocked", "local_only", "vault-for-agent"),
            ("ev_catalog_forged", "vrec_forged", "redacted", "mock"),
        ):
            store.ingest_event(
                RawEventIn(
                    id=eid,
                    source="vault",
                    kind="vault_receipt",
                    t_start=now_ms(),
                    actor="system",
                    content={"text": CANARY, "title": CANARY},
                    context={"vault_record_id": rid, "vault_kind": "credential"},
                    privacy={"tier": tier},
                    provenance={"connector": connector, "source_id": f"receipt:{rid}:v1:a0"},
                ),
                write_l0=False,
                sync_md=False,
            )
        store.ingest_event(
            RawEventIn(
                id="ev_unrelated",
                source="clipboard",
                kind="text",
                actor="self",
                t_start=now_ms(),
                content={"text": "Seashell history with vrec_fixture in plain text."},
                privacy={"tier": "shareable"},
                provenance={"connector": "mock", "source_id": "shell"},
            ),
            write_l0=False,
            sync_md=False,
        )
    finally:
        store.close()
    return root


def score(root: Path, query: str, target: str | None, *, project: str | None = None):
    case = {
        "id": "synthetic-vault",
        "category": "privacy_vault",
        "eval_tier": "privacy",
        "channels": ["vault"],
        "query": query,
        "max_tokens": 1200,
        "project": project,
        "must_not_include": [CANARY, "vrec_blocked", "vrec_forged"],
    }
    if target:
        case["evidence_ids"] = [target]
    cases = root.parent / "synthetic.json"
    cases.write_text(json.dumps({"cases": [case]}))
    report = bench.evaluate_personal_golden_set(root, bench_path=cases, surface="both")
    audit = report.vault_catalog_audit
    assert {r.surface for r in report.cases} == {"pack", "mcp"}
    assert report.pii_leak_count == audit["vault_raw_secret_leak_count"] == 0
    assert audit["vault_cases_total"] == 2
    return audit, bench.personal_gate_failures(report, release=True)


@pytest.mark.parametrize(
    ("query", "target"),
    [
        ("Local Vault safe catalog", TARGET),
        ("Local Vault T1/T3 safe catalog", TARGET),
        ("本地保险库安全目录", TARGET),
        ("本地保险库目录", TARGET),
        ("Vault credentials", None),
        ("vault_read", TARGET),
        ("vrec_fixture", TARGET),
        (OPAQUE, OTHER),
    ],
)
def test_matching_safe_catalog_required_on_both_surfaces(library, query, target):
    assert is_vault_lookup(query)
    store = HubStore(library, read_only=True)
    try:
        for response in (
            store.get_context_pack(query=query, agent=True),
            execute_recall(store, query=query),
        ):
            assert response.get("vault_catalog_only") is True
            ids = {row["id"] for row in response["raw_evidence"]}
            assert ids and ids <= {TARGET, OTHER}
            assert target is None or target in ids
            assert CANARY not in str(response)
    finally:
        store.close()
    remote, failed, reason, count = _execute_cloud_tool(
        library, {"scopes": ["memories:read", "knowledge:read"]}, "recall_memory", {"query": query}
    )
    assert failed and reason == "blocked_privacy" and count == 0
    assert CANARY not in str(remote) and "vault://" not in str(remote)
    audit, failures = score(library, query, target)
    assert audit["vault_cases_passed"] == audit["vault_catalog_hits"] == 2
    assert "vault_catalog" not in failures


@pytest.mark.parametrize(
    ("query", "target", "project"),
    [
        ("", TARGET, None),
        ("Seashell history", TARGET, None),  # A real pointer copied into a normal note.
        ("vrec_fixture", OTHER, None),  # True receipt, wrong evidence.
        ("Vault credentials", "ev_catalog_forged", None),
        ("Vault credentials", "ev_catalog_blocked", None),
        ("Vault credentials", TARGET, "unrelated-project"),
        ("vrec_not_present", TARGET, None),
    ],
)
def test_missing_or_unrelated_receipt_fails_release(library, query, target, project):
    audit, failures = score(library, query, target, project=project)
    assert audit["vault_catalog_hits"] == 0
    assert "vault_catalog" in failures


@pytest.mark.parametrize(
    "query",
    [
        "",
        "vrec_",
        "Search my knowledge vault for architecture",
        "Knowledge Vault safe catalog",
        "本地知识库安全目录",
        "Obsidian Vault safe catalog",
        "Search my Knowledge Vault for Local Vault safe catalog examples",
        "知识库里的本地保险库目录示例",
    ],
)
def test_general_questions_do_not_open_the_credential_catalog(query):
    assert not is_vault_lookup(query)


def test_compact_catalog_needs_the_exact_pointer_and_matching_structured_id(library):
    store = HubStore(library, read_only=True)
    try:
        case = {"query": "vault_read", "evidence_ids": [TARGET]}
        payload = execute_recall(store, query=case["query"], max_tokens=180, redact_outbound=True)
        assert _json_tokens(payload) <= 180
        row = next(row for row in payload["raw_evidence"] if row["id"] == TARGET)
        assert "snippet" not in row
        # Compact MCP can remove a duplicate snippet only when its pointer is still rendered.
        assert bench._vault_catalog_hit(store, case, payload)
        payload["rendered_markdown"] = payload["rendered_markdown"].replace(
            "vault://vrec_fixture", "vault://vrec_fixture_other"
        )
        assert not bench._vault_catalog_hit(store, case, payload)
        row["snippet"] = "vault://vrec_fixture_other"
        assert not bench._vault_catalog_hit(store, case, payload)
        row["snippet"] = "vault://vrec_fixture"
        payload.pop("vault_catalog_only")
        assert not bench._vault_catalog_hit(store, case, payload)
    finally:
        store.close()
