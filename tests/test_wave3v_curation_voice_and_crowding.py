"""Wave 3V-3 regression suite (#638 / #610):
  1. P0-2: `commit_curation_batch` mixed/dialogue voice episode protection
     (summary-free persistence, safe FTS indexing, non-voice semantic_vectors purge).
  2. P1-3: `_episode_dict` voice fallback title PII redaction & strict L0.5 blob resolution.
  3. P1-4: Daily AutoDream `project_profiles` / `user_profile` trust-gate (`deferred`/`limited`/
     `notes`/`held`), DB `parent_project` preservation, and `withheld_project_refs` sanitization.
  4. Residual crowding (`store.py`): Stage-1 `body_blob_sha256` saturation supplement,
     `soft` tier offset (+10/+20) preventing duplicate `browser/search_query` clones from
     jumping ahead of `unique` `page_visit` hits, `browser/search_query` unique caps (1/ep, 2 total),
     and separate `is_mech_tool` episode cap (2/ep).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub.dream_runner import (
    _apply_structured_dream_payload,
    prepare_daily_dream_brief,
)
from context_hub.entity_registry import EntityRegistry
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import (
    CurationBatchIn,
    EpisodeCurationIn,
    ProjectProfileIn,
    RawEventIn,
    UserProfileIn,
    now_ms,
)
from context_hub.store import HubStore, HubStoreError


def _seed_voice_ev(
    store: HubStore,
    ev_id: str,
    *,
    title: str,
    text: str,
    episode_id: str,
    assessment: str,
    t_start: int,
    capture_mode: str = "always_on",
    privacy: str = "shareable",
    spans: list[dict[str, Any]] | None = None,
) -> None:
    """Ingest an automatic voice event and apply its reviewed speaker_assessment cleanly."""
    if spans is None:
        if assessment == "dialogue":
            parts = [p.strip() for p in text.split("|") if p.strip()]
            if len(parts) < 2:
                parts = [text[: max(1, len(text) // 2)], text[max(1, len(text) // 2) :]]
            spans = [
                {"text": parts[0], "speaker_slot": 1, "start": 0.0, "end": 4.0},
                {"text": parts[1], "speaker_slot": 2, "start": 4.5, "end": 8.0},
            ]
            text = f"{parts[0]} {parts[1]}"
        else:
            spans = [{"text": text, "speaker_slot": 1, "start": 0.0, "end": 6.0}]
    store.ingest_event(
        RawEventIn(
            id=ev_id,
            source="voice",
            kind="transcript_segment",
            t_start=t_start,
            t_end=t_start + 8_000,
            actor="self" if assessment == "personal_note" else "unknown",
            episode_id=episode_id,
            content={"title": title, "text": text, "spans": spans},
            context={"capture_mode": capture_mode, "source_device": "iphone"},
            provenance={"connector": "record-for-agent/icloud-drive", "source_id": f"src-{ev_id}"},
            privacy={"tier": privacy},
        ),
        write_l0=False,
        sync_md=False,
    )
    with store._tx(True) as conn:
        raw_json = conn.execute("SELECT event_json FROM raw_events WHERE id=?", (ev_id,)).fetchone()[0]
        obj = json.loads(raw_json)
        ctx = obj.setdefault("context", {})
        ctx["speaker_assessment"] = assessment
        if assessment in {"personal_note", "dialogue"}:
            ctx["transcript_status"] = "human_verified"
            ctx["verified_at_ms"] = now_ms()
            ctx["self_speaker_present"] = True
        conn.execute(
            "UPDATE raw_events SET event_json=? WHERE id=?",
            (json.dumps(obj, ensure_ascii=False), ev_id),
        )
        expected_va = {"personal_note": 2, "dialogue": 1}.get(assessment, 0)
        actual_va = conn.execute(
            "SELECT rm_voice_allowed(event_json, body_text, privacy_tier, body_blob_sha256) "
            "FROM raw_events WHERE id=?",
            (ev_id,),
        ).fetchone()[0]
        assert actual_va == expected_va, f"Expected va={expected_va} for {assessment}, got {actual_va}"


def _make_ev(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = None,
    title: str = "Document",
    text: str = "body",
    t_start: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict[str, Any] | None = None,
    locator: str | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=ts + 1_000,
        actor=actor,
        project=project,
        episode_id=episode_id,
        content={"title": title, "text": text},
        context=dict(context or {}),
        provenance={
            "connector": f"test-{source}",
            "source_id": f"src-{ev_id}",
            "locator": locator or f"test://{source}/{ev_id}",
        },
        privacy={"tier": privacy},
    )


# ---------------------------------------------------------------------------
# 1. P0-2: `commit_curation_batch` Mixed/Dialogue Voice Episode Protection
# ---------------------------------------------------------------------------


def test_w3v_commit_curation_batch_mixed_voice_dialogue_stays_summary_free_and_visible(
    tmp_path: Path,
) -> None:
    """Curating a voice episode containing both a `personal_note` (`va=2`) and a verified
    `dialogue` (`va=1`) clip MUST persist empty `summary`/`overview` so `episode_scope_sql`
    keeps the curated voice episode visible to agents, and omit dropped summary/overview from
    `episodes_fts`."""
    base = now_ms() - 600_000
    ep_id = "ep_voice_mixed_dlg"
    with closing(HubStore(tmp_path / "hub_p0_2_dlg")) as store:
        _seed_voice_ev(
            store,
            "ev_v_note",
            title="Sprint planning reminder",
            text="I need to finalize my storage migration checklist before Friday.",
            episode_id=ep_id,
            assessment="personal_note",
            t_start=base,
        )
        _seed_voice_ev(
            store,
            "ev_v_dlg",
            title="Partner sync",
            text="Are we meeting at three tomorrow? | Yes, I will see you in room B.",
            episode_id=ep_id,
            assessment="dialogue",
            t_start=base + 15_000,
        )
        # Ensure SQLite episode has primary_source='voice'
        ep_before = store.get_episode(ep_id, agent=True)
        assert ep_before is not None
        assert ep_before["primary_source"] == "voice"

        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="autodream:test",
                episodes=[
                    EpisodeCurationIn(
                        episode_id=ep_id,
                        title="Storage migration voice notes",
                        summary="UNGROUNDED_SUMMARY_TOKEN_XYZ should be stripped",
                        overview="UNGROUNDED_OVERVIEW_TOKEN_XYZ should be stripped",
                        entities=["StorageMigration"],
                        evidence_ids=["ev_v_note"],
                    )
                ],
            ),
            sync_md=False,
        )

        ep_after = store.get_episode(ep_id, agent=True)
        assert ep_after is not None, "Mixed voice episode disappeared from agent reads after curation"
        assert ep_after["status"] == "curated"
        assert ep_after["summary"] == ""
        assert ep_after["overview"] == ""
        assert ep_after["title"] == "Storage migration voice notes"
        assert set(ep_after["event_ids"]) == {"ev_v_note", "ev_v_dlg"}

        with store._tx(False) as conn:
            fts_row = conn.execute(
                "SELECT tokens FROM episodes_fts WHERE episode_id=?", (ep_id,)
            ).fetchone()
            assert fts_row is not None
            tokens = str(fts_row["tokens"])
            assert "ungrounded_summary_token_xyz" not in tokens.lower()
            assert "ungrounded_overview_token_xyz" not in tokens.lower()
            assert "storagemigration" in tokens.lower()


def test_w3v_commit_curation_batch_mixed_voice_ambient_stays_visible_and_non_voice_purges_vectors(
    tmp_path: Path,
) -> None:
    """Voice episode with `va=2` + `va=0` (ambient_media) stays visible with empty summary and
    sanitized title; pure `va=2` voice episode keeps its summary; non-voice episode containing
    a `va < 2` voice child purges its episode `semantic_vectors` row."""
    base = now_ms() - 600_000
    ep_amb = "ep_voice_amb"
    ep_pure = "ep_voice_pure"
    ep_non_voice = "ep_chat_with_voice"
    with closing(HubStore(tmp_path / "hub_p0_2_amb")) as store:
        # 1. Mixed va=2 + va=0 ambient_media voice episode
        _seed_voice_ev(
            store,
            "ev_amb_0",
            title="SUPPRESSED_AMBIENT_HEADING",
            text="Background TV broadcast SUPPRESSED_AMBIENT_TEXT",
            episode_id=ep_amb,
            assessment="ambient_media",
            t_start=base,
        )
        _seed_voice_ev(
            store,
            "ev_amb_note",
            title="Clean solo voice memo",
            text="I will ship my WAL verification patch tonight.",
            episode_id=ep_amb,
            assessment="personal_note",
            t_start=base + 10_000,
        )

        # 2. Pure va=2 voice episode (manual voice note, no va<2 sibling)
        _seed_voice_ev(
            store,
            "ev_pure_note",
            title="Pure solo memo",
            text="I need to keep my storage verification notes ready before Friday.",
            episode_id=ep_pure,
            assessment="personal_note",
            t_start=base + 30_000,
        )

        # 3. Non-voice episode (`primary_source='ai_chat'`) with a va=1 dialogue voice child attached
        store.ingest_event(
            _make_ev(
                "ev_chat_main",
                source="ai_chat",
                kind="chat_turn",
                title="Architecture review",
                text="Reviewed WAL durability constraints.",
                t_start=base + 60_000,
                episode_id=ep_non_voice,
            ),
            write_l0=False,
            sync_md=False,
        )
        _seed_voice_ev(
            store,
            "ev_voice_attached_dlg",
            title="Hallway voice chat",
            text="Did we finish the deploy? | Almost done on my end.",
            episode_id=ep_non_voice,
            assessment="dialogue",
            t_start=base + 65_000,
        )
        # Seed a semantic_vectors entry for the non-voice episode
        with store._tx(True) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO semantic_vectors
                   (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                   VALUES ('episode', ?, 'test-model', 2, 'hash1', X'0000803F00000000', ?)""",
                (ep_non_voice, now_ms()),
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='episode' AND item_id=?",
                    (ep_non_voice,),
                ).fetchone()[0]
                == 1
            )

        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="autodream:test",
                episodes=[
                    EpisodeCurationIn(
                        episode_id=ep_amb,
                        title="SUPPRESSED_AMBIENT_HEADING",
                        summary="DROPPED_AMBIENT_SUMMARY",
                        overview="DROPPED_AMBIENT_OVERVIEW",
                        evidence_ids=["ev_amb_note"],
                    ),
                    EpisodeCurationIn(
                        episode_id=ep_pure,
                        title="Pure Voice Summary Title",
                        summary="Kept summary for pure personal_note voice episode.",
                        overview="Kept overview for pure personal_note voice episode.",
                        evidence_ids=["ev_pure_note"],
                    ),
                    EpisodeCurationIn(
                        episode_id=ep_non_voice,
                        title="Chat + voice session",
                        summary="Chat summary.",
                        evidence_ids=["ev_chat_main"],
                    ),
                ],
            ),
            sync_md=False,
        )

        # Mixed ambient voice episode stays visible, summary-free, and derives title from eligible clip
        got_amb = store.get_episode(ep_amb, agent=True)
        assert got_amb is not None
        assert got_amb["summary"] == ""
        assert got_amb["overview"] == ""
        assert got_amb["event_ids"] == ["ev_amb_note"]
        assert "SUPPRESSED_AMBIENT" not in got_amb["title"]
        assert got_amb["title"] == "Clean solo voice memo"

        # Pure va=2 voice episode retains summary & overview
        got_pure = store.get_episode(ep_pure, agent=True)
        assert got_pure is not None
        assert got_pure["summary"] == "Kept summary for pure personal_note voice episode."
        assert got_pure["overview"] == "Kept overview for pure personal_note voice episode."

        # Non-voice episode with va<2 voice child purged its episode semantic_vectors
        with store._tx(False) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='episode' AND item_id=?",
                    (ep_non_voice,),
                ).fetchone()[0]
                == 0
            )


# ---------------------------------------------------------------------------
# 2. P1-3: `_episode_dict` Voice Fallback Title PII Redaction & L0.5 Blob
# ---------------------------------------------------------------------------


def test_w3v_episode_dict_voice_fallback_title_redacts_pii_and_resolves_l05_blob_strictly(
    tmp_path: Path,
) -> None:
    """`_episode_dict` MUST redact PII in voice fallback titles (both `r.title`, inline
    `body_text`, and tiered L0.5 `body_blob_sha256`), fail closed on missing/corrupt blobs,
    and apply defense-in-depth redaction even when no suppressed voice sibling exists."""
    base = now_ms() - 600_000
    secret_email = "alice.private@example.com"
    secret_phone = "13812345678"
    secret_token = "sk-" + "proj-" + "1234567890abcdef1234567890abcdef"

    with closing(HubStore(tmp_path / "hub_p1_3")) as store:
        # Case A: Suppressed sibling + eligible clip whose title has raw email/phone/token
        ep_a = "ep_v_pii_title"
        _seed_voice_ev(
            store,
            "ev_a_sup",
            title="TV anchor speaking",
            text="News anchor reading weather.",
            episode_id=ep_a,
            assessment="ambient_media",
            t_start=base,
        )
        _seed_voice_ev(
            store,
            "ev_a_ok",
            title=f"Call {secret_email}   at\n{secret_phone}",
            text="I need to follow up on my reminder today.",
            episode_id=ep_a,
            assessment="personal_note",
            t_start=base + 5_000,
        )
        # Simulate legacy unredacted API token sitting in raw_events.title on a shareable row
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET title=? WHERE id='ev_a_ok'",
                (f"Call {secret_email}   at\n{secret_phone} using {secret_token}",),
            )
        got_a = store.get_episode(ep_a, agent=True)
        assert got_a is not None
        assert secret_email not in got_a["title"]
        assert secret_phone not in got_a["title"]
        assert secret_token not in got_a["title"]
        assert "\n" not in got_a["title"]
        assert "  " not in got_a["title"]
        assert "[REDACTED:" in got_a["title"]

        # Case B: Suppressed sibling + eligible clip with placeholder title & inline body PII
        ep_b = "ep_v_pii_body"
        _seed_voice_ev(
            store,
            "ev_b_sup",
            title="Background radio",
            text="Radio ad.",
            episode_id=ep_b,
            assessment="ambient_media",
            t_start=base + 20_000,
        )
        _seed_voice_ev(
            store,
            "ev_b_ok",
            title="",
            text=f"我记一下，联系 {secret_email}   或 {secret_phone} 确认发票。",
            episode_id=ep_b,
            assessment="personal_note",
            t_start=base + 25_000,
        )
        got_b = store.get_episode(ep_b, agent=True)
        assert got_b is not None
        assert secret_email not in got_b["title"]
        assert secret_phone not in got_b["title"]
        assert "我记一下" in got_b["title"]
        assert "[REDACTED:" in got_b["title"]

        # Case C: Tiered L0.5 blob resolution + fail-closed on missing/corrupt blob
        ep_c = "ep_v_blob"
        _seed_voice_ev(
            store,
            "ev_c_sup",
            title="Ambient clip",
            text="Ambient chatter.",
            episode_id=ep_c,
            assessment="ambient_media",
            t_start=base + 40_000,
        )
        long_blob_text = (
            f"I need to send my tiered transcript heading to {secret_email} before Friday. "
            + ("Extended transcript context for storage tiering. " * 200)
        )
        _seed_voice_ev(
            store,
            "ev_c_blob",
            title="",
            text=long_blob_text,
            episode_id=ep_c,
            assessment="personal_note",
            capture_mode="manual",
            t_start=base + 45_000,
        )
        with store._tx(True) as conn:
            blob_sha = conn.execute(
                "SELECT body_blob_sha256 FROM raw_events WHERE id='ev_c_blob'"
            ).fetchone()[0]
            assert blob_sha, "Expected long voice body to be tiered into L0.5 blob"
            # Clear auto-title and overwrite inline preview to confirm title comes from resolved blob
            conn.execute(
                "UPDATE raw_events SET title='', body_text='STALE_INLINE_PREVIEW' WHERE id='ev_c_blob'"
            )
        got_c = store.get_episode(ep_c, agent=True)
        assert got_c is not None
        assert "tiered transcript heading" in got_c["title"]
        assert "STALE_INLINE_PREVIEW" not in got_c["title"]
        assert secret_email not in got_c["title"]
        assert "[REDACTED:" in got_c["title"]

        # Corrupt the voice blob on disk -> rm_voice_allowed fails closed (episode hidden when no other eligible clip)
        blob_path = store.blobs._path_for(blob_sha)
        blob_path.write_bytes(b"corrupted-gzip-payload")
        with pytest.raises(HubStoreError):
            store.get_episode(ep_c, agent=True)

        # Case C2: Corrupt L0.5 blob on an eligible non-voice sibling inside a voice episode ->
        # `_episode_dict` MUST fail closed (`resolve_raw_body(..., strict=True)` -> None),
        # never leaking `STALE_INLINE_PREVIEW`, and fall back to `"语音记录"`.
        ep_c2 = "ep_v_blob_fail_closed"
        _seed_voice_ev(
            store,
            "ev_c2_sup",
            title="Ambient clip",
            text="Ambient chatter.",
            episode_id=ep_c2,
            assessment="ambient_media",
            t_start=base + 50_000,
        )
        store.ingest_event(
            _make_ev(
                "ev_c2_corrupt_member",
                source="notes.manual",
                kind="note",
                title="",
                text="Long tiered note body that will be corrupted. " * 220,
                t_start=base + 52_000,
                episode_id=ep_c2,
            ),
            write_l0=False,
            sync_md=False,
        )
        _seed_voice_ev(
            store,
            "ev_c2_ok",
            title="",
            text="I need to verify my clean fallback clip tomorrow.",
            episode_id=ep_c2,
            assessment="personal_note",
            t_start=base + 55_000,
        )
        with store._tx(True) as conn:
            corrupt_sha = conn.execute(
                "SELECT body_blob_sha256 FROM raw_events WHERE id='ev_c2_corrupt_member'"
            ).fetchone()[0]
            assert corrupt_sha
            conn.execute(
                "UPDATE raw_events SET title='', body_text='STALE_CORRUPT_PREVIEW' WHERE id='ev_c2_corrupt_member'"
            )
            conn.execute("UPDATE raw_events SET title='' WHERE id='ev_c2_ok'")
            store.blobs._path_for(corrupt_sha).write_bytes(b"corrupted-gzip-payload")
        got_c2 = store.get_episode(ep_c2, agent=True)
        assert got_c2 is not None
        assert "STALE_CORRUPT_PREVIEW" not in got_c2["title"]
        assert "clean fallback clip" in got_c2["title"]

        # Case D: Defense-in-depth when NO suppressed voice sibling exists (legacy unredacted title)
        ep_d = "ep_v_legacy_title"
        _seed_voice_ev(
            store,
            "ev_d_ok",
            title="Clean memo",
            text="I need to review my pure personal note with clean content tomorrow.",
            episode_id=ep_d,
            assessment="personal_note",
            t_start=base + 60_000,
        )
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE episodes SET title=? WHERE id=?",
                (f"Legacy heading {secret_email} {secret_phone}", ep_d),
            )
        got_d = store.get_episode(ep_d, agent=True)
        assert got_d is not None
        assert secret_email not in got_d["title"]
        assert secret_phone not in got_d["title"]
        assert "[REDACTED:" in got_d["title"]


# ---------------------------------------------------------------------------
# 3. P1-4: Daily AutoDream `project_profiles` / `user_profile` Trust-Gate
# ---------------------------------------------------------------------------


def test_w3v_daily_dream_preserves_db_parent_project_when_llm_omits_it(tmp_path: Path) -> None:
    """Daily AutoDream `project_profiles` updates MUST preserve existing DB `parent_project`
    when the LLM payload omits `parent_project` (instead of wiping it to `None`)."""
    base = now_ms() - 45 * 60_000
    with closing(HubStore(tmp_path / "hub_p1_4_parent")) as store:
        ev = store.ingest_event(
            _make_ev(
                "ev_child_1",
                source="ai_chat",
                kind="chat_turn",
                project="sub-service",
                title="Sub-service rollout",
                text="Sub-service metrics stabilized after the latest deploy.",
                t_start=base,
            ),
            write_l0=False,
            sync_md=False,
        )["event"]
        store.upsert_project_profile(
            ProjectProfileIn(
                project="parent-platform",
                display_name="Parent Platform",
                summary="Umbrella platform.",
                evidence_ids=[ev["id"]],
                updated_by="autodream:prev",
            )
        )
        store.upsert_project_profile(
            ProjectProfileIn(
                project="sub-service",
                display_name="Sub Service",
                parent_project="parent-platform",
                summary="Initial sub-service profile.",
                evidence_ids=[ev["id"]],
                updated_by="autodream:prev",
            )
        )
        assert store.get_project_profile("sub-service")["parent_project"] == "parent-platform"

        brief = prepare_daily_dream_brief(store, allow_local_only=False, expand_on_empty=False)
        assert ev["id"] in brief["valid_evidence_ids"]
        _apply_structured_dream_payload(
            store,
            parsed={
                "summary": "Daily clean update",
                "project_profiles": [
                    {
                        "project": "sub-service",
                        "display_name": "Sub Service Updated",
                        "summary": "Updated summary without repeating parent_project.",
                        "evidence_ids": [ev["id"]],
                    }
                ],
            },
            brief=brief,
            curator_agent="autodream:test",
            allow_local_only=False,
        )
        updated = store.get_project_profile("sub-service")
        assert updated is not None
        assert updated["summary"] == "Updated summary without repeating parent_project."
        assert updated["parent_project"] == "parent-platform"


@pytest.mark.parametrize("markdown_first", [True, False])
@pytest.mark.parametrize("taint_mode", ["limited", "notes", "held"])
def test_w3v_daily_dream_blocks_profile_overwrites_during_tainted_runs(
    tmp_path: Path, taint_mode: str, markdown_first: bool
) -> None:
    """When a daily run is tainted (`limited`, `notes`, or `held` non-empty), full-replacement
    overwrites of existing `project_profiles` and `user_profile` MUST be blocked even if the
    LLM cites an unrelated clean shareable event."""
    base = now_ms() - 45 * 60_000
    with closing(
        HubStore(tmp_path / f"hub_p1_4_taint_{taint_mode}", initialize_memory=markdown_first)
    ) as store:
        clean_ev = store.ingest_event(
            _make_ev(
                "ev_clean_1",
                source="ai_chat",
                kind="chat_turn",
                project="alpha-proj",
                title="Alpha status",
                text="Alpha engineering notes confirmed on schedule.",
                t_start=base,
            ),
            write_l0=False,
            sync_md=False,
        )["event"]
        store.upsert_project_profile(
            ProjectProfileIn(
                project="alpha-proj",
                display_name="Alpha Project",
                summary="ORIGINAL_PROJECT_SUMMARY",
                evidence_ids=[clean_ev["id"]],
                updated_by="autodream:prev",
            )
        )
        store.upsert_user_profile(
            UserProfileIn(
                profile_key="self",
                static_traits=["ORIGINAL_USER_TRAIT"],
                evidence_ids=[clean_ev["id"]],
                updated_by="autodream:prev",
            )
        )

        parsed: dict[str, Any] = {
            "summary": "Tainted attempt",
            "project_profiles": [
                {
                    "project": "alpha-proj",
                    "display_name": "Alpha Overwritten",
                    "summary": "OVERWRITTEN_PROJECT_SUMMARY",
                    "evidence_ids": [clean_ev["id"]],
                }
            ],
            "user_profile": {
                "static_traits": ["OVERWRITTEN_USER_TRAIT"],
                "evidence_ids": [clean_ev["id"]],
            },
        }

        if taint_mode == "limited":
            # Automatic voice clip left unreviewed -> excluded_ev / limited is non-empty!
            t = base + 5_000
            store.ingest_event(
                RawEventIn(
                    id="ev_voice_unreviewed",
                    source="voice",
                    kind="transcript_segment",
                    actor="unknown",
                    t_start=t,
                    t_end=t + 10_000,
                    privacy={"tier": "shareable"},
                    provenance={"connector": "record-for-agent/icloud-drive", "source_id": "v-lim"},
                    context={"capture_mode": "always_on", "source_device": "iphone"},
                    content={
                        "title": "Unreviewed clip",
                        "text": "Are we shipping today? Let us check.",
                        "spans": [
                            {"text": "Are we shipping today?", "speaker_slot": 1, "start": 0.0, "end": 4.0},
                            {"text": "Let us check.", "speaker_slot": 2, "start": 5.0, "end": 8.0},
                        ],
                    },
                ),
                write_l0=False,
                sync_md=False,
            )
        elif taint_mode == "notes":
            # Automatic voice clip reviewed as personal_note -> `notes` is non-empty!
            t = base + 5_000
            quote = "Remember to inspect the backup checksums on Monday morning."
            store.ingest_event(
                RawEventIn(
                    id="ev_voice_note_taint",
                    source="voice",
                    kind="transcript_segment",
                    actor="unknown",
                    t_start=t,
                    t_end=t + 10_000,
                    privacy={"tier": "shareable"},
                    provenance={"connector": "record-for-agent/icloud-drive", "source_id": "v-note"},
                    context={"capture_mode": "always_on", "source_device": "iphone"},
                    content={
                        "title": "Backup memo",
                        "text": quote,
                        "spans": [{"text": quote, "speaker_slot": 1, "start": 0.0, "end": 5.0}],
                    },
                ),
                write_l0=False,
                sync_md=False,
            )
            parsed["audio_attributions"] = [
                {"evidence_id": "ev_voice_note_taint", "verdict": "personal_note", "quote": quote}
            ]
        elif taint_mode == "held":
            # Tentative claim on an UNRELATED event triggers `held` while profiles cite clean_ev!
            other_ev = store.ingest_event(
                _make_ev(
                    "ev_other_tentative",
                    source="ai_chat",
                    kind="chat_turn",
                    project="beta-proj",
                    title="Beta hypothesis",
                    text="Maybe we will switch CI runner next quarter.",
                    t_start=base + 8_000,
                ),
                write_l0=False,
                sync_md=False,
            )["event"]
            parsed["memories"] = [
                {
                    "kind": "preference",
                    "title": "Tentative rule",
                    "body": "Unverified claim that must be held.",
                    "confidence": "tentative",
                    "evidence_ids": [other_ev["id"]],
                }
            ]

        brief = prepare_daily_dream_brief(store, allow_local_only=False, expand_on_empty=False)
        assert clean_ev["id"] in brief["valid_evidence_ids"]
        _apply_structured_dream_payload(
            store,
            parsed=parsed,
            brief=brief,
            curator_agent="autodream:test",
            allow_local_only=False,
        )
        assert store.get_project_profile("alpha-proj")["summary"] == "ORIGINAL_PROJECT_SUMMARY"
        assert store.get_user_profile()["static_traits"] == ["ORIGINAL_USER_TRAIT"]


def test_w3v_daily_dream_strips_withheld_parent_project_static_parent_and_dynamic_focus(
    tmp_path: Path,
) -> None:
    """Daily AutoDream MUST strip LLM-proposed `parent_project` targeting a private-only
    project, pass `""` (not `None`) when a static `projects.yaml` parent is withheld, and
    drop `user_profile.dynamic_focus` entries pointing at withheld projects."""
    base = now_ms() - 45 * 60_000
    data_dir = tmp_path / "hub_p1_4_withheld"
    data_dir.mkdir(parents=True, exist_ok=True)
    reg = EntityRegistry(data_dir)
    reg.upsert_project("secret-umbrella", aliases=["secret-alias"])
    reg.upsert_project("static-child", parent_project="secret-umbrella")
    reg.upsert_project("open-app")
    with closing(HubStore(data_dir)) as store:
        # Private-only project (`local_only` evidence only -> withheld!)
        store.ingest_event(
            _make_ev(
                "ev_priv_umbrella",
                source="notes.obsidian",
                kind="note",
                project="secret-umbrella",
                title="Private roadmap",
                text="Confidential private umbrella notes.",
                t_start=base,
                privacy="local_only",
            ),
            write_l0=False,
            sync_md=False,
        )
        # Visible shareable events for open-app and static-child
        ev_open = store.ingest_event(
            _make_ev(
                "ev_open_1",
                source="ai_chat",
                kind="chat_turn",
                project="open-app",
                title="Open app release",
                text="Open app v1 release checklist completed.",
                t_start=base + 5_000,
            ),
            write_l0=False,
            sync_md=False,
        )["event"]
        ev_child = store.ingest_event(
            _make_ev(
                "ev_static_child_1",
                source="ai_chat",
                kind="chat_turn",
                project="static-child",
                title="Static child status",
                text="Static child CI checks passed.",
                t_start=base + 10_000,
            ),
            write_l0=False,
            sync_md=False,
        )["event"]

        brief = prepare_daily_dream_brief(store, allow_local_only=False, expand_on_empty=False)
        _apply_structured_dream_payload(
            store,
            parsed={
                "summary": "Clean daily profile sync",
                "project_profiles": [
                    {
                        "project": "open-app",
                        "display_name": "Open App",
                        "parent_project": "secret-alias",
                        "summary": "Public app.",
                        "evidence_ids": [ev_open["id"]],
                    },
                    {
                        "project": "static-child",
                        "display_name": "Static Child",
                        "summary": "Child with withheld static parent.",
                        "evidence_ids": [ev_child["id"]],
                    },
                ],
                "user_profile": {
                    "static_traits": ["Prefers deterministic local tests"],
                    "dynamic_focus": [
                        {"project": "secret-alias", "text": "LEAKY_PRIVATE_FOCUS", "ttl_days": 14},
                        {"project": "open-app", "text": "Ship Open App v1", "ttl_days": 14},
                    ],
                    "evidence_ids": [ev_open["id"]],
                },
            },
            brief=brief,
            curator_agent="autodream:test",
            allow_local_only=False,
        )

        with store._tx(False) as conn:
            open_par = conn.execute(
                "SELECT parent_project FROM project_profiles WHERE project='open-app'"
            ).fetchone()[0]
            child_par = conn.execute(
                "SELECT parent_project FROM project_profiles WHERE project='static-child'"
            ).fetchone()[0]
        assert open_par is None, f"Withheld alias parent leaked into DB: {open_par}"
        assert child_par is None, f"Withheld static parent leaked into DB: {child_par}"

        up = store.get_user_profile()
        assert up is not None
        focus_texts = [item["text"] for item in up["dynamic_focus"]]
        assert "Ship Open App v1" in focus_texts
        assert "LEAKY_PRIVATE_FOCUS" not in focus_texts


# ---------------------------------------------------------------------------
# 4. Residual Crowding (`store.py`): Blob Saturation, Soft Tier & Caps
# ---------------------------------------------------------------------------


def test_w3v_stage1_blob_saturation_supplement_recovers_starved_targets_and_skips_when_clean(
    tmp_path: Path,
) -> None:
    """When >=4 identical `body_blob_sha256` rows saturate Stage-1 `fetch_cap` and starve
    distinct targets out of `raw_fts`, 1 bounded supplement query MUST recover the targets
    into `and_ids` and top-5 — while non-saturated queries execute ZERO extra SQL."""
    base = now_ms() - 600_000
    # Long body (> INLINE_BODY_LIMIT) so HubStore tiers it into L0.5 with a shared body_blob_sha256
    dup_body = (
        "HyperLattice CompactFrame telemetry snapshot repeated identically. "
        + ("Routine telemetry filler block for deterministic blob tiering. " * 140)
    )
    pad = "Extended distinct architectural design commentary without extra term density. " * 8

    with closing(HubStore(tmp_path / "hub_w3v_blob_sat")) as store:
        # 100 identical-blob rows (> fetch_cap=90 for limit=15) across distinct source_ids
        for i in range(100):
            store.ingest_event(
                _make_ev(
                    f"ev_dup_blob_{i:03d}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"HyperLattice CompactFrame clone {i}",
                    text=dup_body,
                    t_start=base + i * 1_000,
                    episode_id=f"ep_dup_{i // 5}",
                ),
                write_l0=False,
                sync_md=False,
            )
        # 2 distinct-body targets matching BOTH query terms with lower raw BM25 (longer/older)
        for idx in range(2):
            store.ingest_event(
                _make_ev(
                    f"ev_starved_gold_{idx}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"Distinct postmortem {idx}",
                    text=f"{pad}{pad} HyperLattice CompactFrame starved target GOLD_{idx}.",
                    t_start=base - 50_000 - idx * 1_000,
                    episode_id=f"ep_gold_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )
        # Clean non-saturated query fixture (only 2 rows, distinct bodies)
        for idx in range(2):
            store.ingest_event(
                _make_ev(
                    f"ev_clean_q_{idx}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"ZephyrIndex note {idx}",
                    text=f"ZephyrIndex clean unique verification record {idx}.",
                    t_start=base + 200_000 + idx * 1_000,
                    episode_id=f"ep_clean_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )

        with store._tx(False) as conn:
            # Filtered query (`sources=['ai_chat']`) hits direct `LIMIT fetch_cap` (90)
            rows, and_ids, _ = store._query_raw_fts_with_chunks(
                conn,
                q="HyperLattice CompactFrame",
                sources=["ai_chat"],
                agent=True,
                limit=15,
                filter_voice=True,
                dedup_candidates=True,
            )
            ids = [r["id"] for r in rows]
            assert "ev_starved_gold_0" in and_ids, "Supplement failed to recover starved target 0"
            assert "ev_starved_gold_1" in and_ids, "Supplement failed to recover starved target 1"
            assert "ev_starved_gold_0" in ids[:5], f"Starved target 0 missing from top-5: {ids}"
            assert "ev_starved_gold_1" in ids[:5], f"Starved target 1 missing from top-5: {ids}"

            # Trace SQL on non-saturated query: MUST NOT execute any `NOT IN` blob supplement!
            traced_sql: list[str] = []
            conn.set_trace_callback(traced_sql.append)
            try:
                clean_rows, _, _ = store._query_raw_fts_with_chunks(
                    conn,
                    q="ZephyrIndex verification",
                    sources=["ai_chat"],
                    agent=True,
                    limit=15,
                    filter_voice=True,
                    dedup_candidates=True,
                )
            finally:
                conn.set_trace_callback(None)
            assert len(clean_rows) == 2
            assert not any("body_blob_sha256" in s and "NOT IN" in s for s in traced_sql), (
                f"Unexpected blob supplement SQL executed on non-saturated query: {traced_sql}"
            )


def test_w3v_soft_search_query_clones_never_jump_ahead_of_unique_title_only_page_visit(
    tmp_path: Path,
) -> None:
    """Structural `V2-11` regression guard:
      - `browser/search_query` in `unique_and`/`unique_or` is capped at 1 per episode & 2 total.
      - `_demote_title_only_within_tier` MUST NEVER promote `soft_and`/`soft_or` duplicate
        `browser/search_query` clones ahead of a `unique_and` `browser/page_visit` (`page_signal=1`)
        because `soft` items carry a `+10`/`+20` tier offset!
    """
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / "hub_w3v_v2_11")) as store:
        # 5 distinct-URL search_query rows in ONE episode (`ep_sq_main`) matching all query terms
        for i in range(5):
            q_url = f"https://search.example.test/search?q=CobaltVector+ShardIndex+v{i}"
            store.ingest_event(
                _make_ev(
                    f"ev_sq_main_{i}",
                    source="browser",
                    kind="search_query",
                    title=f"CobaltVector ShardIndex search {i}",
                    text=f"CobaltVector ShardIndex query variant {i}",
                    t_start=base + i * 1_000,
                    episode_id="ep_sq_main",
                    locator=q_url,
                    context={"url": q_url},
                ),
                write_l0=False,
                sync_md=False,
            )
        # 3 more distinct-URL search_query rows across 3 OTHER episodes
        for j in range(3):
            q_url = f"https://search.example.test/search?q=CobaltVector+ShardIndex+other+{j}"
            store.ingest_event(
                _make_ev(
                    f"ev_sq_other_{j}",
                    source="browser",
                    kind="search_query",
                    title=f"CobaltVector ShardIndex extra {j}",
                    text=f"CobaltVector ShardIndex extra query {j}",
                    t_start=base + 10_000 + j * 1_000,
                    episode_id=f"ep_sq_extra_{j}",
                    locator=q_url,
                    context={"url": q_url},
                ),
                write_l0=False,
                sync_md=False,
            )
        # Target `browser/page_visit` with `page_signal == 1` (title-only, no DOM body text!)
        # inside `ep_sq_main` — previously evicted by 2 search_queries AND buried behind soft_and!
        store.ingest_event(
            _make_ev(
                "ev_pv_title_only_gold",
                source="browser",
                kind="page_visit",
                title="CobaltVector ShardIndex Official Documentation",
                text="",
                t_start=base - 5_000,
                episode_id="ep_sq_main",
                locator="https://docs.example.test/cobaltvector/shardindex",
                context={
                    "url": "https://docs.example.test/cobaltvector/shardindex",
                    "dwell_ms": 18_000,
                },
            ),
            write_l0=False,
            sync_md=False,
        )

        with store._tx(False) as conn:
            rows, and_ids, _ = store._query_raw_fts_with_chunks(
                conn,
                q="CobaltVector ShardIndex",
                agent=True,
                limit=15,
                filter_voice=True,
                dedup_candidates=True,
            )
        ids = [r["id"] for r in rows]
        assert "ev_pv_title_only_gold" in and_ids
        pv_rank = ids.index("ev_pv_title_only_gold")
        # At most 2 unique search_query rows (<= 1 per episode) may appear ahead of the unique page_visit!
        ahead = rows[:pv_rank]
        ahead_sq = [r for r in ahead if r["source"] == "browser" and r["kind"] == "search_query"]
        assert len(ahead_sq) <= 2, f"Too many search_query clones ahead of page_visit: {ids}"
        assert len({r["episode_id"] for r in ahead_sq}) == len(ahead_sq), (
            f"Multiple search_query clones from same episode ahead of page_visit: {ahead_sq}"
        )
        assert pv_rank <= 2, f"Unique page_visit pushed down to rank #{pv_rank}: {ids}"


def test_w3v_weak_or_title_only_browser_stays_behind_real_body_soft_or_but_ahead_of_soft_search_clones(
    tmp_path: Path,
) -> None:
    """Guard for live `personal_bench_v1` Q21 + `V2-11` combined invariant:
      - In Stage-2 OR (`and_n == 0`), a weak 1-term title-only `browser/page_visit` (`page_signal=1`)
        MUST still be demoted behind real-body `soft_or` `ai_chat` rows (preventing weak browser tab
        titles from jumping ahead of real conversation bodies).
      - Meanwhile, `soft_or` `browser/search_query` clones carry the `+10/+20` tier offset and MUST
        NOT jump ahead of that `unique_or` `browser/page_visit`.
    """
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / "hub_w3v_q21_guard")) as store:
        # 4 real-body ai_chat turns in ONE episode matching 2 of 3 query terms (3 in unique_or, 1 in soft_or_prim)
        for i in range(4):
            store.ingest_event(
                _make_ev(
                    f"ev_chat_or_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"AuroraMesh turn {i}",
                    text=f"AuroraMesh QuorumGate discussion details turn {i} with full body context.",
                    t_start=base + 20_000 - i * 1_000,
                    episode_id="ep_chat_or",
                ),
                write_l0=False,
                sync_md=False,
            )
        # 4 distinct-URL browser/search_query rows matching 1 of 3 query terms (2 in unique_or, 2 in soft_or)
        for i in range(4):
            q_url = f"https://search.example.test/search?q=AuroraMesh+lookup+{i}"
            store.ingest_event(
                _make_ev(
                    f"ev_sq_or_{i}",
                    source="browser",
                    kind="search_query",
                    title=f"AuroraMesh search {i}",
                    text=f"AuroraMesh search query {i}",
                    t_start=base + 10_000 - i * 1_000,
                    episode_id=f"ep_sq_or_{i}",
                    locator=q_url,
                    context={"url": q_url},
                ),
                write_l0=False,
                sync_md=False,
            )
        # Weak 1-term title-only browser/page_visit (`page_signal == 1`) matching only "AuroraMesh"
        store.ingest_event(
            _make_ev(
                "ev_pv_weak_or",
                source="browser",
                kind="page_visit",
                title="AuroraMesh Home Tab",
                text="",
                t_start=base + 15_000,
                episode_id="ep_pv_weak",
                locator="https://docs.example.test/auroramesh/home",
                context={"url": "https://docs.example.test/auroramesh/home", "dwell_ms": 12_000},
            ),
            write_l0=False,
            sync_md=False,
        )

        # 3rd query term absent from all docs -> pure Stage-2 OR (`and_n == 0`)
        with store._tx(False) as conn:
            rows, and_ids, _ = store._query_raw_fts_with_chunks(
                conn,
                q="AuroraMesh QuorumGate UnmatchedThirdToken",
                agent=True,
                limit=15,
                filter_voice=True,
                dedup_candidates=True,
            )
        assert len(and_ids) == 0
        ids = [r["id"] for r in rows]
        pv_idx = ids.index("ev_pv_weak_or")
        # ALL 4 real-body ai_chat turns (including `ev_chat_or_3` in `soft_or`) stay AHEAD of weak title-only page_visit!
        chat_indices = [ids.index(f"ev_chat_or_{i}") for i in range(4)]
        assert max(chat_indices) < pv_idx, f"Weak title-only browser jumped ahead of real-body soft_or: {ids}"
        # At most 2 unique search_query rows sit ahead of `ev_pv_weak_or`; soft_or search clones stay behind!
        sq_ahead = [
            r for r in rows[:pv_idx] if r["source"] == "browser" and r["kind"] == "search_query"
        ]
        assert len(sq_ahead) <= 2, f"soft_or search_query clones jumped ahead of unique_or page_visit: {ids}"


def test_w3v_mech_tool_separate_episode_cap_preserves_human_slots_and_caps_tools_at_2_per_ep(
    tmp_path: Path,
) -> None:
    """`is_mech_tool` rows MUST NOT consume human `seen_ep_counts` slots, while being capped
    independently at `2/episode` via `seen_tool_ep_counts` so one noisy tool episode cannot
    monopolize the demoted tool tail."""
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / "hub_w3v_mech_cap")) as store:
        # 6 mechanical tool traces in `ep_mix` (short -> high BM25)
        for i in range(6):
            store.ingest_event(
                _make_ev(
                    f"ev_tool_a_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="codex",
                    title=f"[codex] exec {i}",
                    text=f"[tool_call: exec] rg 'VertexRelay CheckpointProbe' step_{i}",
                    t_start=base + 20_000 + i * 1_000,
                    episode_id="ep_mix",
                    context={"role": "assistant", "origin": "tool"},
                ),
                write_l0=False,
                sync_md=False,
            )
        # 2 human turns in the SAME `ep_mix` (longer -> lower raw BM25)
        pad = "Detailed human architecture commentary on checkpoint recovery semantics. " * 6
        for i in range(2):
            store.ingest_event(
                _make_ev(
                    f"ev_human_a_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self",
                    title=f"VertexRelay architecture turn {i}",
                    text=f"{pad} VertexRelay CheckpointProbe human decision {i}.",
                    t_start=base + i * 1_000,
                    episode_id="ep_mix",
                ),
                write_l0=False,
                sync_md=False,
            )
        # 2 mechanical tool traces in a SECOND episode (`ep_tool_b`, longer -> lower BM25 than ep_mix tools)
        for i in range(2):
            store.ingest_event(
                _make_ev(
                    f"ev_tool_b_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="codex",
                    title=f"[codex] exec other {i}",
                    text=f"[tool_call: exec] {pad} VertexRelay CheckpointProbe secondary_ep {i}",
                    t_start=base - 10_000 - i * 1_000,
                    episode_id="ep_tool_b",
                    context={"role": "assistant", "origin": "tool"},
                ),
                write_l0=False,
                sync_md=False,
            )

        with store._tx(False) as conn:
            rows, _, _ = store._query_raw_fts_with_chunks(
                conn,
                q="VertexRelay CheckpointProbe",
                agent=True,
                limit=15,
                filter_voice=True,
                dedup_candidates=True,
            )
        ids = [r["id"] for r in rows]
        # Both human turns from `ep_mix` occupy slots #0..#1 (never starved by the 6 tools in `ep_mix`!)
        assert set(ids[:2]) == {"ev_human_a_0", "ev_human_a_1"}, ids
        # In the demoted tool tail (#2..#5), `ep_mix` is capped at 2 tools so BOTH `ep_tool_b` tools
        # surface in slots #2..#5 BEFORE `ep_mix`'s 3rd..6th overflow tool traces!
        tool_head = ids[2:6]
        assert sum(1 for rid in tool_head if rid.startswith("ev_tool_a_")) == 2, ids
        assert {"ev_tool_b_0", "ev_tool_b_1"}.issubset(set(tool_head)), ids


# Markdown profiles use the same evidence rules without reading legacy profile tables.
_LEGACY_PROFILE_TABLES = {
    "memories",
    "decisions",
    "memory_evidence",
    "decision_evidence",
    "user_profiles",
    "project_profiles",
}


def _add_profile_source(store: HubStore, project: str, key: str, tier: str = "shareable") -> None:
    store.ingest_event(
        _make_ev(
            key,
            project=project,
            title="Studio",
            privacy=tier,
            text="The studio has finished the current milestone with all normal checks.",
            t_start=now_ms() - 2_400_000,
            context={"role": "user", "session_id": key},
        ),
        sync_md=False,
    )


def _apply_file_profile_updates(store: HubStore, updates: dict[str, Any]) -> None:
    denied = []

    def guard(action, name, col, db, trigger):
        if name in _LEGACY_PROFILE_TABLES:
            denied.append((name, col))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    brief = prepare_daily_dream_brief(store, allow_local_only=False, expand_on_empty=False)
    assert "ev_ok" in brief["valid_evidence_ids"]
    assert "ev_private" not in brief["valid_evidence_ids"]
    with store.batch_write():
        with store._tx(False) as conn:
            conn.set_authorizer(guard)
        _apply_structured_dream_payload(
            store,
            brief=brief,
            parsed={"summary": "synthesis", **updates},
            curator_agent="autodream:fixture",
            allow_local_only=False,
        )
    assert not denied


@pytest.mark.parametrize(
    "mode",
    [
        "retained",
        "static",
        "proposed_alias",
        "markdown_only",
        "retain_visible",
        "static_safe_fallback",
    ],
)
def test_markdown_hierarchy_and_focus(tmp_path: Path, mode: str) -> None:
    reg = EntityRegistry(tmp_path)
    reg.upsert_project("vault-group", aliases=["umbrella-alias"])
    reg.upsert_project(
        "stage",
        aliases=["stage-alias"],
        parent_project={
            "static": "vault-group",
            "static_safe_fallback": "safe-parent",
            "retain_visible": "vault-group",
        }.get(mode),
    )
    with closing(HubStore(tmp_path, initialize_memory=True)) as store:
        assert store.markdown_authority
        ms = MarkdownMemoryStore(tmp_path / "memory")
        _add_profile_source(store, "stage", "ev_ok")
        _add_profile_source(
            store,
            "different-place" if mode == "markdown_only" else "vault-group",
            "ev_private",
            "local_only",
        )
        if mode == "markdown_only":
            ms.upsert_project_readme(
                project="vault-group",
                display_name="private",
                evidence_ids=["ev_private"],
                summary="unavailable",
                author="autodream:seed",
            )
        if mode in ("retained", "retain_visible"):
            store.upsert_project_profile(
                dict(
                    project="stage",
                    parent_project="safe-parent" if mode == "retain_visible" else "vault-group",
                    summary="original",
                    evidence_ids=["ev_ok"],
                    updated_by="autodream:test",
                )
            )
        update = dict(project="stage-alias", summary="published", evidence_ids=["ev_ok"])
        if mode in ("proposed_alias", "markdown_only", "static_safe_fallback"):
            update["parent_project"] = "umbrella-alias"
        focus = [{"text": f"hidden {n}", "project": "umbrella-alias"} for n in range(12)]
        focus.extend({"text": f"visible {n}", "project": "stage"} for n in range(11))
        _apply_file_profile_updates(
            store,
            {
                "project_profiles": [update],
                "user_profile": {"dynamic_focus": focus, "evidence_ids": ["ev_ok"]},
            },
        )
        profile = store.get_project_profile("stage", agent=True)
        assert profile["summary"] == "published"
        assert profile["parent_project"] == (
            "safe-parent" if mode in ("static_safe_fallback", "retain_visible") else None
        )
        user = store.get_user_profile(agent=True)
        assert [row["text"] for row in user["dynamic_focus"]] == [f"visible {i}" for i in range(10)]
        full = ms.get_card("proj_stage").body + ms.get_card("user_profile").body
        assert not any(s in full for s in ("hidden ", "vault-group", "umbrella-alias"))
        with store._tx(False) as conn:
            assert all(
                conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0] == 0
                for name in _LEGACY_PROFILE_TABLES
            )


@pytest.mark.parametrize("defense", ["owner", "review_bound", "external"])
def test_protected_profile_writes(tmp_path: Path, defense: str) -> None:
    with closing(HubStore(tmp_path, initialize_memory=True)) as store:
        ms = MarkdownMemoryStore(tmp_path / "memory")
        _add_profile_source(store, "stage", "ev_ok")
        author = "owner" if defense == "owner" else "autodream:seed"
        store.upsert_project_profile(
            dict(project="stage", summary="original", updated_by=author, evidence_ids=["ev_ok"])
        )
        store.upsert_user_profile(
            dict(static_traits=["original"], updated_by=author, evidence_ids=["ev_ok"])
        )
        paths = [
            tmp_path / "memory" / rel for rel in ("user/profile.md", "projects/stage/README.md")
        ]
        if defense == "review_bound":
            ms.upsert_card(
                kind="fact",
                title="Unverified",
                body="Needs confirmation.",
                tags=["tentative"],
                evidence_ids=["ev_ok"],
                author="autodream:seed",
            )
        if defense == "external":
            for path in paths:
                path.write_text(path.read_text() + "\nOwner note.\n")
        before = [p.read_bytes() for p in paths]
        _apply_file_profile_updates(
            store,
            {
                "project_profiles": [
                    dict(project="stage", summary="overwritten", evidence_ids=["ev_ok"])
                ],
                "user_profile": dict(static_traits=["overwritten"], evidence_ids=["ev_ok"]),
            },
        )
        assert [p.read_bytes() for p in paths] == before


def test_all_focus_hidden_preserves_existing_profile(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path, initialize_memory=True)) as store:
        _add_profile_source(store, "stage", "ev_ok")
        _add_profile_source(store, "restricted", "ev_private", "local_only")
        store.upsert_user_profile(
            dict(static_traits=["original"], updated_by="autodream:seed", evidence_ids=["ev_ok"])
        )
        path = tmp_path / "memory" / "user" / "profile.md"
        before = path.read_bytes()
        focus = [{"project": "restricted", "text": "Unavailable task"}]
        _apply_file_profile_updates(
            store, {"user_profile": dict(dynamic_focus=focus, evidence_ids=["ev_ok"])}
        )
        assert path.read_bytes() == before
