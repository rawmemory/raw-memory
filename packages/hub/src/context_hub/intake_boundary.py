"""One-way redaction of new capture payloads before deriving or queuing anything."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .privacy import (
    _HARD_SENSITIVE_WINDOW_APP_TOKENS,
    API_KEY_PATTERNS,
    PRIVATE_BROWSER_KINDS,
    SECRET_PATTERNS,
    _is_hard_sensitive_window_event,
)

# Keep the same detection expressions as the privacy policy. The prefix check
# avoids running every detector over every small field of an ordinary event.
_PREFIX = re.compile(r"sk-|[sr]k_|github_pat_|gh[pousr]_|AKIA|AIza|lin_api_|sb[p_]|gsk_|hf_|pplx-|xai-|xox|eyJ|-----BEGIN ")
_API_TAGS = frozenset(name for name, _ in API_KEY_PATTERNS)
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_VALUES = re.compile("|".join(
    f"(?P<{name}>{pattern.pattern})" for name, pattern in SECRET_PATTERNS if name != "private_key"
))


def masked_identity(value: str) -> str:
    """Retain distinct source identities, including on revocation and retry."""
    if _PREFIX.search(value) and (_VALUES.search(value) or _PEM.search(value)):
        return "masked-" + hashlib.sha256(value.encode()).hexdigest()
    return value


_AUTHORED = frozenset({"text", "title", "summary", "note", "excerpts", "transcript", "body", "description"})


def _suppressed(event: dict[str, Any]) -> bool:
    ctx = event.get("context") or {}
    if (event.get("source") == "vault" or ctx.get("concealed") or ctx.get("vault_blind_copy")
            or _is_hard_sensitive_window_event(event)
            or (event.get("source") == "browser" and event.get("kind") in PRIVATE_BROWSER_KINDS)):
        return True
    # Never use a second app field or a lower-priority URL to unhide a
    # password manager. Other dashboards may legitimately contain a new key.
    content = event.get("content") or {}
    origins = [ctx.get(k) for k in ("app_name", "app_bundle", "application", "source_app", "window_title")]
    origins += [obj.get(k) for obj in (ctx, content) for k in ("source_url", "url_norm", "url")]
    origins.append((event.get("provenance") or {}).get("locator"))
    labels = " ".join(str(v) for v in origins if v).lower()
    return any(token in labels for token in (*_HARD_SENSITIVE_WINDOW_APP_TOKENS, "pass.proton.me"))


def protect_capture(
    event: dict[str, Any], candidates: list[dict[str, str]] | None = None
) -> None:
    """Mutate a fresh model dump, never the caller's event. No secret retry queue.

    The optional list belongs to a live caller and is cleared on every exit.
    Only authored content can propose a key. Metadata, identifiers, relay
    receipts and hidden sources are still scrubbed, without triggering prompts.
    """
    if candidates is not None and _suppressed(event):
        candidates = None
    tags: dict[str, None] = {}

    def clean(value: Any, *, propose: bool = False, content: bool = False) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, val in value.items():
                safe_key = masked_identity(key) if isinstance(key, str) else key
                if safe_key != key:
                    tags["secret"] = None
                if safe_key in result:
                    raise ValueError("Conflicting redacted fields")
                result[safe_key] = clean(val, propose=(key in _AUTHORED if content else propose))
            return result
        if isinstance(value, (list, tuple)):
            return [clean(part, propose=propose) for part in value]
        if isinstance(value, str) and len(value) >= 20 and _PREFIX.search(value):
            def replace(match: re.Match[str]) -> str:
                tag = match.lastgroup or "private_key"
                tags[tag] = None
                if (propose and candidates is not None and tag in _API_TAGS and len(candidates) < 5
                        and all(c["value"] != match[0] for c in candidates)):
                    candidates.append({"tag": tag, "value": match[0]})
                return f"[REDACTED:{tag}]"

            if "-----BEGIN " in value:
                value = _PEM.sub(replace, value)
            return _VALUES.sub(replace, value)
        return value

    prov = event["provenance"]
    # Never coalesce two revocable records into the same literal placeholder.
    for record, key in ((prov, "source_id"), (event, "id")):
        old = record.get(key)
        if old and (masked := masked_identity(old)) != old:
            record[key] = masked
            tags["secret"] = None
    body = event.get("content") or {}
    # A key rotation can leave exactly the same redacted prose. Track the
    # edition, not an individual credential, using the normal provenance field.
    for field, value in event.items():
        event[field] = clean(value, content=field == "content")
    if not tags:
        return
    privacy = event.setdefault("privacy", {})
    privacy["pii_tags"] = list(dict.fromkeys([*privacy.get("pii_tags", []), *tags]))
    privacy.update(tier="local_only", locked=True)
    prov = event["provenance"]
    if body != event.get("content") and not prov.get("content_hash"):
        original = [prov["source_id"], event["t_start"], event.get("t_end") or event["t_start"],
                    event.get("valid_until"), body]
        encoded = json.dumps(original, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        prov["content_hash"] = hashlib.sha256(encoded.encode()).hexdigest()
