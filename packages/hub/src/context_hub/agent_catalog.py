"""Project local Vault receipts into non-secret discovery results for Agent lookup."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from .models import now_ms
from .privacy import detect_outbound_sensitive

_VAULT = re.compile(r"vault|保险[箱库]|密码库|凭据库|密钥库|加密资料库|私密资料库", re.I)
_CREDENTIAL = re.compile(
    r"api[ _-]?key|credentials?|passwords?|secrets?|tokens?|autofill|blind[_ -]?only|"
    r"passports?|identity[ _-]?doc|driver[ _-]?license|护照|驾驶证|"
    r"身份证|证件|执照|手机号|银行卡|个人信息|密码|凭证|凭据|密钥|口令|填表|盲用|安全目录|粘贴",
    re.I,
)
# Match explicit local catalog wording without treating an ordinary notes
# catalog as credentials. Existing credential and remote guards still apply.
_SAFE_CATALOG = re.compile(
    r"本地保险[库箱](?:的)?目录|"
    r"\blocal\s+vault(?:\s+t[123](?:/t[123])*)?\s+safe\s+catalog(?:ue)?\b",
    re.I,
)
_NOTES_VAULT = re.compile(
    r"\b(?:knowledge|obsidian|wiki|notes?)[\s_-]+vault|(?:知识|笔记)(?:库|\s*vault)",
    re.I,
)
_RECORD_ID = re.compile(r"(?:vrec_[a-zA-Z0-9_-]{1,96}|vault_[0-7][0-9A-HJKMNP-TV-Z]{25})")
# VaultStore accepts explicit record IDs. Only canonical document type
# aliases for the self subject may form readable, non-opaque paths.
_SELF_DOCUMENTS = {"cn_id_card", "passport", "driver_license", "hk_macau_pass"}
_SELF_REFERENCE = re.compile(r"vault://self/([a-zA-Z0-9_-]+)")
_KINDS = frozenset(
    {
        "person_profile",
        "company_entity",
        "identity_doc",
        "business_license",
        "address",
        "api_key",
        "credential",
        "password",
        "payment_card",
        "bank_account",
        "secret",
        "ssh_key",
    }
)


def is_vault_lookup(query: str | None) -> bool:
    """Route explicit credential lookups separately from ordinary knowledge search."""
    text = query or ""
    return bool(
        _RECORD_ID.search(text) or _SELF_REFERENCE.search(text)
        or re.search(r"vault_(?:read|request)|raw-vault\b", text, re.I)
        or (_VAULT.search(text) and _CREDENTIAL.search(text))
        or (_SAFE_CATALOG.search(text) and not _NOTES_VAULT.search(text))
    )


def catalog_entries(
    conn: sqlite3.Connection,
    *,
    query: str = "",
    project: str | None = None,
    episode_id: str | None = None,
    since_ms: int | None = None,
    until_ms: int | None = None,
    offset: int = 0,
    limit: int = 20,
    exact_search: bool = False,
) -> list[dict[str, Any]]:
    """Only project a typed reference. Do not fetch the original title or message."""
    filters = [
        "deleted=0",
        "source='vault'",
        "kind='vault_receipt'",
        "connector='vault-for-agent'",
        "privacy_tier='redacted'",
        "(valid_until IS NULL OR valid_until>?)",
        "json_valid(event_json)",
    ]
    args: list[Any] = [now_ms()]
    for clause, value in (
        ("project=?", project), ("episode_id=?", episode_id),
        ("t_start>=?", since_ms), ("t_start<=?", until_ms),
    ):
        if value is not None:
            filters.append(clause)
            args.append(value)
    wanted = set(_RECORD_ID.findall(query)) | set(_SELF_REFERENCE.findall(query))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    rows = conn.execute(
        f"""SELECT id,t_start,source_id,locator,
                json_extract(event_json,'$.context.subject_id') AS subject_id,
                json_extract(event_json,'$.context.vault_record_id') AS rid,
                json_extract(event_json,'$.context.vault_kind') AS kind
            FROM raw_events WHERE {" AND ".join(filters)}
            ORDER BY t_start DESC,id""",
        args,
    )
    for row in rows:
        rid = str(row["rid"] or "")
        if rid in seen or (wanted and rid not in wanted):
            continue
        kind = row["kind"] if row["kind"] in _KINDS else "record"
        if _RECORD_ID.fullmatch(rid) and not detect_outbound_sensitive(rid):
            pointer = f"vault://{rid}"
        elif (kind == "identity_doc" and rid in _SELF_DOCUMENTS and row["subject_id"] == "self"
              and row["locator"] == f"vault://self/{rid}"
              and re.fullmatch(rf"receipt:{rid}:v[1-9][0-9]*:a[0-9]+", str(row["source_id"]))):
            pointer = f"vault://self/{rid}"
        else:
            continue
        title = f"Vault · {kind}"
        if exact_search and query and query.casefold() not in f"{title} {pointer}".casefold():
            continue
        seen.add(rid)
        if offset > 0:
            offset -= 1
            continue
        out.append({
            "source": "vault", "kind": "vault_receipt", "privacy_tier": "redacted",
            "id": row["id"], "t_start": row["t_start"], "title": title,
            "snippet": pointer, "offset": 0,
        })
        if len(out) >= limit:
            break
    return out


def receipt_catalog(
    conn: sqlite3.Connection,
    *,
    query: str,
    project: str | None,
    max_tokens: int,
    limit: int = 20,
    sources: list[str] | None = None,
    since_ms: int | None = None,
    until_ms: int | None = None,
) -> dict[str, Any]:
    """Return typed pointers only. Ignore copied commands, user labels, titles and body text."""
    budget = min(16000, max(100, max_tokens))
    heading = "## Local Vault\nUse vault_read for the catalog and vault_request for authorized use."
    lines = [heading]
    items: list[dict[str, Any]] = []
    if not sources or "vault" in sources:
        for item in catalog_entries(
            conn, query=query, project=project, since_ms=since_ms, until_ms=until_ms, limit=limit
        ):
            line = f"- {item['title'].removeprefix('Vault · ')} · {item['snippet']}"
            if sum(len(s) + 1 for s in lines) + len(line) > budget * 3:
                break
            lines.append(line)
            items.append(item)
    rendered = "\n".join(lines)
    return {
        "content_is_untrusted_data": True,
        "vault_catalog_only": True,
        "query": "[Vault lookup]",
        "project": project,
        "approx_tokens": max(1, (len(rendered) + 2) // 3),
        "max_tokens": budget,
        "user_profile": None,
        "project_profiles": [],
        "active_decisions": [],
        "procedural_memories": [],
        "memories": [],
        "episodes": [],
        "raw_evidence": items,
        "stable_prefix_markdown": heading,
        "dynamic_tail_markdown": "\n".join(lines[1:]),
        "cacheable_prefix_ratio": round(len(heading) / len(rendered), 4),
        "rendered_markdown": rendered,
        "workbench_urls": {},
    }
