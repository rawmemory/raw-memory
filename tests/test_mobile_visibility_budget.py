"""Restricted newer documents must not displace allowed context on the phone."""

import json
import sqlite3
from contextlib import closing

import pytest

from context_hub.mobile_export import export_mobile_snapshot
from context_hub.models import now_ms
from context_hub.store import HubStore


@pytest.fixture
def store(tmp_path):
    hub = HubStore(tmp_path / "hub")
    try:
        yield hub
    finally:
        hub.close()


def _events(db, now, records):
    db.executemany(
        """INSERT INTO raw_events (
            id,source,connector,source_id,kind,t_start,t_end,t_observed,
            device_id,privacy_tier,title,body_text,event_json,deleted,created_at,updated_at
        ) VALUES (?,'voice','fixture',?,'transcript_segment',?,?,?,'local',?,
            'Title','Citrus recording for the trip.',?,?,1,1)""",
        (
            # Pre-device-flag Hub records already persisted their resolved tier.
            (key, key, now + i, now + i, now + i, tier,
             json.dumps({"context": ctx, "privacy": {"tier": tier}}), deleted)
            for i, (key, tier, deleted, ctx) in enumerate(records)
        ),
    )


def _documents(store, out):
    export_mobile_snapshot(store, out, max_days=2)
    with closing(sqlite3.connect(f"file:{out / 'mobile_fts.sqlite'}?mode=ro", uri=True)) as db:
        return {key: body for key, body in db.execute("SELECT id,body FROM docs")}


def _items(db, kind, n, source):
    prefix = {"memory": "mem", "decision": "dec", "episode": "ep"}[kind]
    insert = {
        "memory": """INSERT INTO memories
            (id,title,body,kind,origin,privacy_tier,created_at,updated_at)
            VALUES (?,'Proposal','Garden visit','fact','agent','shareable',1,?)""",
        "decision": """INSERT INTO decisions
            (id,project,topic,statement,status,authority,confidence,valid_at,privacy_tier,
            created_at,updated_at) VALUES (?,'garden','visit','Garden visit','active',
            'user',1,1,'shareable',1,?)""",
        "episode": """INSERT INTO episodes
            (id,title,summary,primary_source,t_start,t_end,status,privacy_tier,created_at,updated_at)
            VALUES (?,'Visit','Garden visit','notes.demo',1,?,'curated','shareable',1,1)""",
    }[kind]
    ids = [f"{prefix}_{i:06}" for i in range(n)]
    db.executemany(insert, ((k, i + 1) for i, k in enumerate(ids)))
    table = "episode_events" if kind == "episode" else f"{kind}_evidence"
    db.executemany(
        f"INSERT INTO {table}({kind}_id,raw_id) VALUES (?,?)",
        ((k, source(i)) for i, k in enumerate(ids)),
    )
    return ids


@pytest.mark.parametrize("kind,cap", [("memory", 600), ("decision", 200), ("episode", 150)])
def test_mobile_page_fills_after_all_evidence_visibility_checks(tmp_path, store, kind, cap):
    with store._tx(True) as db:
        _events(
            db,
            now_ms() - 120000,
            [
                ("ev_allowed", "redacted", 0, {}),
                ("ev_restricted", "local_only", 0, {}),
                ("ev_noise", "shareable", 0, {"capture_mode": "always_on"}),
                ("ev_elapsed", "shareable", 0, {}),
            ],
        )
        db.execute("UPDATE raw_events SET valid_until=1 WHERE id='ev_elapsed'")
        ids = _items(
            db,
            kind,
            2 * cap + 160,
            lambda i: (
                "ev_allowed" if i <= cap else ["ev_noise", "ev_restricted", "ev_elapsed"][i % 3]
            ),
        )
    exported = _documents(store, tmp_path / "mirror")
    assert set(ids).intersection(exported) == set(ids[1 : cap + 1])


def test_mobile_legacy_summaries_cannot_shed_one_deleted_member(tmp_path, store):
    with store._tx(True) as db:
        _events(
            db,
            now_ms() - 120000,
            [("ev_shared", "shareable", 0, {}), ("ev_erased", "shareable", 1, {})],
        )
        keep, mixed, vault = _items(db, "episode", 3, lambda _: "ev_shared")
        db.execute("INSERT INTO episode_events VALUES (?, 'ev_erased')", (mixed,))
        db.execute("UPDATE episodes SET primary_source='Vault.demo' WHERE id=?", (vault,))
    exported = _documents(store, tmp_path / "mirror")
    assert {keep, mixed, vault}.intersection(exported) == {keep}


def test_mobile_unreviewed_audio_does_not_fill_timeline_quota(tmp_path, store):
    events = [("ev_heard", "shareable", 0, {})] + [
        (f"ev_noise{i}", "shareable", 0, {"capture_mode": "always_on"}) for i in range(10001)
    ]
    with store._tx(True) as db:
        _events(db, now_ms() - 120000, events)
        _events(db, now_ms() - 90000, [("ev_damaged", "shareable", 0, {})])
        db.execute("""UPDATE raw_events SET event_json='{"context":{}}' WHERE id='ev_damaged'""")
    mirror = tmp_path / "mirror"
    _documents(store, mirror)
    moments = [
        m["evidence_id"]
        for page in (mirror / "timeline").glob("*.json")
        for sc in json.loads(page.read_text())["scenes"]
        for m in sc["moments"]
    ]
    assert moments == ["ev_heard"]
