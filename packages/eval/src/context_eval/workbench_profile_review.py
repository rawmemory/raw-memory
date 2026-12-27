"""Explicit, version-bound owner review for profiles put on hold by a correction."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from context_hub.dream_checkpoints import digest
from context_hub.evidence_visibility import has_private_evidence, safe_text, withheld_project_refs
from context_hub.models import now_ms
from context_hub.privacy import detect_outbound_sensitive
from context_hub.store import HubStore, HubStoreError

from .workbench_owner_memory import legacy_write

Kind = Literal["self", "project"]
_CHANGED = "档案或原文已更新，请关闭后重新核对。"
_BLOCKED = "所引用的原文已移除、受限或失效。档案会继续留在本机，Agent 无法读取。"


class _Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Kind
    key: str = Field(min_length=1, max_length=160)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirmed: StrictBool
    values: list[str] = Field(min_length=1)


def _fields(
    kind: Kind, profile: dict[str, Any], values: list[str] | None = None
) -> list[dict[str, str]]:
    """The owner can revise the shown text only. Never accept arbitrary object paths or links."""
    fields: list[dict[str, str]] = []

    def field(label: str, value: str) -> str:
        idx = len(fields)
        fields.append({"label": label, "value": value})
        if values is None:
            return value
        if idx >= len(values):
            raise HTTPException(409, _CHANGED)
        text = values[idx].strip()
        if len(text) > 4000 or "\x00" in text or detect_outbound_sensitive(text):
            raise HTTPException(400, "请移除敏感信息，单条内容不要超过 4000 字。")
        return text

    if kind == "self":
        profile["static_traits"] = [
            v for old in profile["static_traits"] if (v := field("长期画像", old))
        ]
        focus = []
        for item in profile["dynamic_focus"]:
            label = "近期焦点"
            if item.get("project"):
                label += " · " + item["project"]
            if item.get("expires_at") and int(item["expires_at"]) <= now_ms():
                label += " · 已到期"
            text = field(label, item["text"])
            if text:
                focus.append(item if text == item["text"] else {**item, "text": text, "updated_at": now_ms()})
        profile["dynamic_focus"] = focus
    else:
        profile["display_name"] = field("项目名称", profile["display_name"])
        profile["summary"] = field("项目摘要", profile["summary"])
        for col, label in (("repos", "代码仓库"), ("domains", "域名"), ("tech_notes", "技术备忘")):
            profile[col] = [v for old in profile[col] if (v := field(label, old))]
        pointers = []
        for item in profile["status_pointers"]:
            label = field("状态入口", item["label"])
            how = field("查看方法", item["how_to_check"])
            if bool(label) != bool(how):
                raise HTTPException(400, "请同时填写或清空状态入口与查看方法。")
            if label:
                pointers.append({"label": label, "how_to_check": how})
        profile["status_pointers"] = pointers
    if values is not None:
        if len(values) != len(fields):
            raise HTTPException(409, _CHANGED)
        if not any(v.strip() for v in values):
            raise HTTPException(400, "请至少保留一项内容，或暂不确认。")
    return fields


def _pending(
    store: HubStore, conn: sqlite3.Connection, kind: Kind, key: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    # Read the fields, source revisions and previews from one consistent snapshot.
    if kind == "self" and key == "self":
        row = conn.execute("SELECT * FROM user_profiles WHERE profile_key='self'").fetchone()
        profile = store._user_profile_dict(row, include_expired=True) if row else None
    elif kind == "project" and (store.project_resolver.resolve({"project": key}) or key.strip()) == key:
        row = conn.execute("SELECT * FROM project_profiles WHERE project=?", (key,)).fetchone()
        profile = store._profile_dict(row) if row else None
        if profile and not profile["parent_project"]:
            profile["parent_project"] = store.project_resolver.parent_of(key)
    else:
        raise HTTPException(409, _CHANGED)
    if not profile or not profile.get("needs_review"):
        raise HTTPException(409, _CHANGED)

    ids = profile["evidence_ids"]
    blocked = {"can_confirm": False, "message": _BLOCKED, "evidence": [], "fields": []}
    if has_private_evidence(conn, ids):
        return profile, blocked
    parents = {profile["parent_project"]} if profile.get("parent_project") else set()
    if parents and withheld_project_refs(conn, parents):
        return profile, blocked
    rows = conn.execute(
        """SELECT r.id,r.revision,r.privacy_tier,r.t_start,r.source,r.title,r.body_text
           FROM json_each(?) refs CROSS JOIN raw_events r WHERE r.id=refs.value ORDER BY refs.key""",
        (json.dumps(ids),),
    ).fetchall()
    evidence = [
        {"time": r["t_start"], "source": safe_text(r["source"]),
         "text": safe_text(r["body_text"] or r["title"] or "")[:500]}
        for r in rows
    ]
    versions = [[r["id"], r["revision"], r["privacy_tier"]] for r in rows]
    return profile, {
        "can_confirm": True,
        "fingerprint": digest([kind, key, profile, versions]),
        "evidence": evidence,
        "fields": _fields(kind, profile),
        "parent": profile.get("parent_project"),
    }


def register_profile_review(router: APIRouter, store: HubStore) -> None:
    @router.get("/api/memory/profile-review")
    def review(kind: Kind, key: str = Query(min_length=1, max_length=160)) -> JSONResponse:
        with store._tx(False) as conn:
            _, view = _pending(store, conn, kind, key)
        return JSONResponse(view, headers={"Cache-Control": "no-store"})

    @router.post("/api/memory/profile-review")
    def confirm(body: _Confirm) -> dict[str, bool]:
        if not body.confirmed:
            raise HTTPException(400, "请先核对原文和档案。")
        with legacy_write(store) as conn:
            profile, view = _pending(store, conn, body.kind, body.key)
            if not view["can_confirm"]:
                raise HTTPException(403, _BLOCKED)
            if view["fingerprint"] != body.fingerprint:
                raise HTTPException(409, _CHANGED)
            _fields(body.kind, profile, body.values)
            profile["updated_by"] = "owner"
            try:
                if body.kind == "self":
                    store.upsert_user_profile(profile)
                else:
                    store.upsert_project_profile(profile)
            except (HubStoreError, ValidationError) as exc:
                raise HTTPException(400, "请检查内容长度、档案关联及原文状态。") from exc
        store.sync_markdown_memory_layer(refresh_projects=body.kind == "project")
        return {"ok": True}
