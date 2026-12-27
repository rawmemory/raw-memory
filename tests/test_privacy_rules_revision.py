"""A transient restriction must invalidate even a delayed, unchanged snapshot."""

import sqlite3

import pytest

from context_hub.models import PrivacyRuleIn
from context_hub.store import HubStore


def test_privacy_rules_revision_detects_edit_and_undo(tmp_path):
    hub = HubStore(tmp_path)
    try:
        before = hub.list_privacy_rules()
        v0 = hub.privacy_rules_revision()
        rule = PrivacyRuleIn(scope="domain", match_value="test.invalid", default_tier="local_only")
        saved = hub.upsert_privacy_rule(rule)
        v1 = hub.privacy_rules_revision()
        hub.upsert_privacy_rule(rule.model_copy(update={"priority": 7}))
        v2 = hub.privacy_rules_revision()
        hub.delete_privacy_rule(saved["id"])
        v3 = hub.privacy_rules_revision()
        assert hub.list_privacy_rules() == before
        assert v0 < v1 < v2 < v3
        with pytest.raises(RuntimeError, match="rollback"), hub.batch_write():
            hub.upsert_privacy_rule(rule)
            assert hub.privacy_rules_revision() > v3
            raise RuntimeError("rollback")
        assert hub.privacy_rules_revision() == v3
    finally:
        hub.close()
    reopened = HubStore(tmp_path)
    try:
        assert reopened.privacy_rules_revision() == v3
    finally:
        reopened.close()


def test_existing_archive_gets_revision_without_losing_restrictions(tmp_path):
    hub = HubStore(tmp_path)
    try:
        rule = PrivacyRuleIn(scope="domain", match_value="kept.invalid", default_tier="local_only")
        saved = hub.upsert_privacy_rule(rule)
        before = hub.list_privacy_rules()
    finally:
        hub.close()
    with sqlite3.connect(tmp_path / "hub.sqlite3") as con:
        for op in ("insert", "update", "delete"):
            con.execute(f"DROP TRIGGER privacy_rules_after_{op}")
        con.execute("DROP TABLE privacy_rule_revision")
    con.close()
    reopened = HubStore(tmp_path)
    try:
        assert reopened.list_privacy_rules() == before
        revision = reopened.privacy_rules_revision()
        reopened.delete_privacy_rule(saved["id"])
        assert reopened.privacy_rules_revision() > revision
    finally:
        reopened.close()
