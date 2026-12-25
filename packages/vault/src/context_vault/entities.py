"""Structured Identity, Company, Payment Card, Credential, Tiered Access & Autofill Schemas for Vault for Agent.

Supports:
  - Multiple subjects (`self`, `partner:<slug>`, `company:<slug>`, `family:<slug>`).
  - Multi-valued contact fields (phones, emails, addresses, bank accounts) plus payment cards & login credentials.
  - Three explicit local consumption tiers per field/record:
      1. `agent_readable` (T1): Low-sensitivity profile/address/company metadata projected locally for instant Agent use.
      2. `approval_required` (T2): Medium-sensitivity PII (phones, ID numbers, bank accounts) released only per owner approval.
      3. `blind_only` (T3): High-sensitivity secrets (payment cards, passwords, API keys, attachments) that NEVER reveal
         plaintext to LLMs — consumed strictly via owner-approved blind execution or origin-bound blind grants.
  - Automatic field extraction from linked documents (e.g. ID cards / business licenses -> unified Form-Fill bundle).
  - Deterministic masking (`mask_value`) so Raw Memory & Agents only see structural pointers until authorized.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

SubjectType = Literal["self", "partner", "company", "family", "other"]
AccessTier = Literal["agent_readable", "approval_required", "blind_only"]
AttachmentAccessTier = Literal["approval_required", "blind_only"]

VALID_ACCESS_TIERS: frozenset[str] = frozenset({"agent_readable", "approval_required", "blind_only"})
VALID_ATTACHMENT_ACCESS_TIERS: frozenset[str] = frozenset({"approval_required", "blind_only"})

ATTACHMENT_SLOTS: dict[str, dict[str, str]] = {
    "id_front": {
        "slot": "id_front",
        "label_zh": "身份证人像面",
        "label_en": "ID Front",
    },
    "id_back": {
        "slot": "id_back",
        "label_zh": "身份证国徽面",
        "label_en": "ID Back",
    },
    "id_handheld": {
        "slot": "id_handheld",
        "label_zh": "手持身份证",
        "label_en": "Handheld ID",
    },
    "license_original": {
        "slot": "license_original",
        "label_zh": "营业执照正本",
        "label_en": "Business License Original",
    },
    "license_copy": {
        "slot": "license_copy",
        "label_zh": "营业执照副本",
        "label_en": "Business License Copy",
    },
    "license_stamped": {
        "slot": "license_stamped",
        "label_zh": "盖章复印件",
        "label_en": "Stamped Copy",
    },
    "passport_bio": {
        "slot": "passport_bio",
        "label_zh": "护照资料页",
        "label_en": "Passport Bio Page",
    },
    "custom": {
        "slot": "custom",
        "label_zh": "证件/图片原件",
        "label_en": "Custom Document",
    },
}

VALID_ATTACHMENT_SLOTS: frozenset[str] = frozenset(ATTACHMENT_SLOTS.keys())

ATTACHMENT_PRESETS_BY_TYPE: dict[str, list[dict[str, str]]] = {
    "identity_doc": [
        ATTACHMENT_SLOTS["id_front"],
        ATTACHMENT_SLOTS["id_back"],
        ATTACHMENT_SLOTS["id_handheld"],
        ATTACHMENT_SLOTS["passport_bio"],
        ATTACHMENT_SLOTS["custom"],
    ],
    "cn_id_card": [
        ATTACHMENT_SLOTS["id_front"],
        ATTACHMENT_SLOTS["id_back"],
        ATTACHMENT_SLOTS["id_handheld"],
    ],
    "passport": [
        ATTACHMENT_SLOTS["passport_bio"],
        ATTACHMENT_SLOTS["custom"],
    ],
    "business_license": [
        ATTACHMENT_SLOTS["license_original"],
        ATTACHMENT_SLOTS["license_copy"],
        ATTACHMENT_SLOTS["license_stamped"],
        ATTACHMENT_SLOTS["custom"],
    ],
    "company_entity": [
        ATTACHMENT_SLOTS["license_original"],
        ATTACHMENT_SLOTS["license_copy"],
        ATTACHMENT_SLOTS["license_stamped"],
        ATTACHMENT_SLOTS["custom"],
    ],
    "person_profile": [
        ATTACHMENT_SLOTS["id_front"],
        ATTACHMENT_SLOTS["id_back"],
        ATTACHMENT_SLOTS["passport_bio"],
        ATTACHMENT_SLOTS["custom"],
    ],
    "default": [
        ATTACHMENT_SLOTS["custom"],
    ],
}


def normalize_attachment_slot(slot: str | None) -> str:
    """Validate and canonicalize a semantic attachment slot (defaults to `custom`)."""
    s = (slot or "").strip().lower()
    if not s:
        return "custom"
    if s not in VALID_ATTACHMENT_SLOTS:
        raise ValueError(
            f"Invalid attachment slot {slot!r}; allowed={sorted(VALID_ATTACHMENT_SLOTS)}"
        )
    return s


def attachment_slot_label(slot: str | None) -> str:
    """Return the human-readable Chinese display label for an attachment slot."""
    key = (slot or "custom").strip().lower()
    info = ATTACHMENT_SLOTS.get(key) or ATTACHMENT_SLOTS["custom"]
    return info["label_zh"]


def normalize_attachment_access_tier(tier: str | None) -> AttachmentAccessTier:
    """Enforce fail-closed attachment tier (`approval_required` or `blind_only`; NEVER `agent_readable`)."""
    t = (tier or "").strip().lower()
    if not t:
        return "approval_required"
    if t == "agent_readable":
        raise ValueError(
            "Attachment access_tier cannot be 'agent_readable'; "
            "documents/images must be 'approval_required' or 'blind_only'"
        )
    if t not in VALID_ATTACHMENT_ACCESS_TIERS:
        raise ValueError(
            f"Invalid attachment access_tier {tier!r}; allowed={sorted(VALID_ATTACHMENT_ACCESS_TIERS)}"
        )
    return t  # type: ignore[return-value]


def get_attachment_presets() -> dict[str, Any]:
    """Return canonical attachment slots and per-record-type presets for UI and API consumers."""
    return {
        "slots": {k: dict(v) for k, v in ATTACHMENT_SLOTS.items()},
        "presets_by_type": {
            k: [dict(item) for item in items] for k, items in ATTACHMENT_PRESETS_BY_TYPE.items()
        },
        "allowed_tiers": sorted(VALID_ATTACHMENT_ACCESS_TIERS),
    }

# Records whose secret payloads are strictly blind-only by default
STRICT_BLIND_ONLY_KINDS: frozenset[str] = frozenset({"payment_card", "credential", "api_key"})

# Specific field keys that are permanently ineligible for `agent_readable` plaintext projection.
# They remain AES-256-GCM encrypted only and can NEVER be exposed via `vault_read` or `scoped_fields`.
HARD_BLIND_ONLY_FIELDS: frozenset[str] = frozenset(
    {
        "card_number",
        "cvv",
        "cvc",
        "security_code",
        "pin",
        "password",
        "passcode",
        "totp_secret",
        "secret",
        "value",
        "api_key",
        "token",
        "private_key",
        "recovery_codes",
    }
)

# Default per-field consumption tiers (owner can override any non-hard-blind field globally or per record).
# Default philosophy: all standard personal & public company profile info is directly usable by Agents;
# only privacy/financial identifiers (ID numbers, bank accounts, tax/credit codes) and high-sensitivity
# secrets (payment cards, passwords, API keys) require owner confirmation by default.
DEFAULT_FIELD_TIERS: dict[str, AccessTier] = {
    # Direct-use by default (personal profile, contacts, addresses & basic company identity)
    "full_name": "agent_readable",
    "legal_name_en": "agent_readable",
    "nickname": "agent_readable",
    "role_relation": "agent_readable",
    "birth_date": "agent_readable",
    "nationality": "agent_readable",
    "gender": "agent_readable",
    "phones": "agent_readable",
    "emails": "agent_readable",
    "addresses": "agent_readable",
    "full_address": "agent_readable",
    "address": "agent_readable",
    "country": "agent_readable",
    "province": "agent_readable",
    "city": "agent_readable",
    "postal_code": "agent_readable",
    "holder_name": "agent_readable",
    "holder_name_en": "agent_readable",
    "custom_fields": "agent_readable",
    "notes": "agent_readable",
    "company_name": "agent_readable",
    "company_name_en": "agent_readable",
    "company_type": "agent_readable",
    "legal_representative": "agent_readable",
    "registered_capital": "agent_readable",
    "established_date": "agent_readable",
    "registered_address": "agent_readable",
    "operating_address": "agent_readable",
    "business_scope": "agent_readable",
    "valid_until": "agent_readable",
    "registration_authority": "agent_readable",
    # Privacy & financial identifiers: require owner confirmation by default
    "tax_id": "approval_required",
    "unified_social_credit_code": "approval_required",
    "doc_type": "approval_required",
    "doc_number": "approval_required",
    "issue_date": "approval_required",
    "expiry_date": "approval_required",
    "issuing_authority": "approval_required",
    "bank_accounts": "approval_required",
    "cardholder_name": "approval_required",
    "billing_address": "approval_required",
    "service_name": "approval_required",
    "login_url": "approval_required",
    "username": "approval_required",
    # High-sensitivity secrets: encrypted blind-only (never exposed in plaintext to Agents)
    "card_number": "blind_only",
    "expiry_month": "blind_only",
    "expiry_year": "blind_only",
    "cvv": "blind_only",
    "password": "blind_only",
    "totp_secret": "blind_only",
    "value": "blind_only",
}

FIELD_DISPLAY_LABELS: dict[str, str] = {
    "full_name": "姓名",
    "legal_name_en": "英文法定名",
    "nickname": "常用称呼",
    "role_relation": "身份 / 关系",
    "birth_date": "出生日期",
    "gender": "性别",
    "nationality": "国籍 / 民族",
    "phones": "电话号码",
    "emails": "电子邮箱",
    "addresses": "常用地址与邮编",
    "full_address": "详细地址",
    "country": "国家",
    "province": "省 / 州",
    "city": "城市",
    "postal_code": "邮编",
    "bank_accounts": "银行收款账户",
    "company_name": "企业全称",
    "company_name_en": "英文企业名",
    "unified_social_credit_code": "统一社会信用代码",
    "company_type": "企业类型",
    "legal_representative": "法定代表人",
    "registered_capital": "注册资本",
    "established_date": "成立日期",
    "registered_address": "注册地址",
    "operating_address": "办公地址",
    "business_scope": "经营范围",
    "tax_id": "纳税人识别号",
    "doc_type": "证件类型",
    "holder_name": "持证人姓名",
    "holder_name_en": "持证人英文名",
    "doc_number": "证件号码",
    "address": "证件住址",
    "issue_date": "签发日期",
    "expiry_date": "有效期至",
    "valid_until": "营业期限",
    "issuing_authority": "签发机关",
    "registration_authority": "登记机关",
    "custom_fields": "自定义字段",
    "notes": "备注",
    "cardholder_name": "持卡人姓名",
    "card_number": "信用卡号",
    "expiry_month": "有效期（月）",
    "expiry_year": "有效期（年）",
    "cvv": "安全码 (CVV)",
    "brand": "卡组织",
    "billing_address": "账单地址",
    "service_name": "服务 / 网站名",
    "login_url": "登录网址",
    "username": "登录账号 / 用户名",
    "password": "登录密码",
    "totp_secret": "双重验证密钥 (TOTP)",
    "api_key": "API Key",
    "value": "加密凭据",
}


class PhoneEntry(BaseModel):
    label: str = "主力"
    number: str
    country_code: str = "+86"
    primary: bool = False
    note: str = ""


class EmailEntry(BaseModel):
    label: str = "个人"
    address: str
    primary: bool = False
    note: str = ""


class AddressEntry(BaseModel):
    label: str = "现居"
    full_address: str
    country: str = "中国"
    province: str = ""
    city: str = ""
    postal_code: str = ""
    primary: bool = False


class BankAccountEntry(BaseModel):
    label: str = "主账户"
    bank_name: str = ""
    account_name: str = ""
    account_number: str = ""
    branch: str = ""
    swift_code: str = ""


class PersonProfilePayload(BaseModel):
    full_name: str = ""
    legal_name_en: str = ""
    nickname: str = ""
    role_relation: str = ""  # e.g. "本人" / "联合创始人" / "合伙人"
    birth_date: str = ""  # YYYY-MM-DD
    gender: str = ""
    nationality: str = ""
    phones: list[PhoneEntry] = Field(default_factory=list)
    emails: list[EmailEntry] = Field(default_factory=list)
    addresses: list[AddressEntry] = Field(default_factory=list)
    bank_accounts: list[BankAccountEntry] = Field(default_factory=list)
    custom_fields: dict[str, str] = Field(default_factory=dict)


class CompanyEntityPayload(BaseModel):
    company_name: str = ""
    company_name_en: str = ""
    unified_social_credit_code: str = ""  # 统一社会信用代码
    company_type: str = ""  # e.g. 有限责任公司
    legal_representative: str = ""  # 法定代表人
    registered_capital: str = ""
    established_date: str = ""
    registered_address: str = ""
    operating_address: str = ""
    business_scope: str = ""
    tax_id: str = ""
    phones: list[PhoneEntry] = Field(default_factory=list)
    emails: list[EmailEntry] = Field(default_factory=list)
    bank_accounts: list[BankAccountEntry] = Field(default_factory=list)
    custom_fields: dict[str, str] = Field(default_factory=dict)


class IdentityDocPayload(BaseModel):
    doc_type: Literal["cn_id_card", "passport", "hk_macau_pass", "driver_license", "other"] = "cn_id_card"
    holder_name: str = ""
    holder_name_en: str = ""
    doc_number: str = ""
    birth_date: str = ""
    gender: str = ""
    nationality: str = ""
    address: str = ""
    issue_date: str = ""
    expiry_date: str = ""
    issuing_authority: str = ""
    notes: str = ""


class BusinessLicensePayload(BaseModel):
    company_name: str = ""
    unified_social_credit_code: str = ""
    company_type: str = ""
    legal_representative: str = ""
    registered_capital: str = ""
    established_date: str = ""
    valid_until: str = ""
    registered_address: str = ""
    business_scope: str = ""
    registration_authority: str = ""
    notes: str = ""


class PaymentCardPayload(BaseModel):
    brand: str = ""  # Visa / Mastercard / Amex / UnionPay
    cardholder_name: str = ""
    card_number: str = ""
    expiry_month: str = ""
    expiry_year: str = ""
    cvv: str = ""
    billing_address: str = ""
    notes: str = ""


class CredentialPayload(BaseModel):
    service_name: str = ""
    login_url: str = ""
    username: str = ""
    password: str = ""
    totp_secret: str = ""
    notes: str = ""


class ApiKeyPayload(BaseModel):
    value: str = ""
    service_name: str = ""
    login_url: str = ""
    key_type: str = ""
    masked_preview: str = ""
    correlation_source: str = ""
    notes: str = ""


_CN_ID_RE = re.compile(r"^[1-9]\d{5}((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\d{2}(\d)[0-9Xx]$")


def extract_cn_id_metadata(id_number: str) -> dict[str, str]:
    """Deterministically parse birth_date and gender from an 18-digit Chinese Resident ID number."""
    cleaned = id_number.strip().upper()
    m = _CN_ID_RE.match(cleaned)
    if not m:
        return {}
    year, month, day, seq_digit = m.groups()
    return {
        "birth_date": f"{year}-{month}-{day}",
        "gender": "男" if int(seq_digit) % 2 == 1 else "女",
    }


_ORIGIN_HOST_RE = re.compile(r"^[a-z0-9._-]+$|^[0-9a-f:]+$")


def canonicalize_origin(raw: str | None) -> str:
    """Normalize a URL or origin into strict `scheme://host[:port]` for origin-bound blind grants."""
    s = (raw or "").strip()
    if not s or any(ch in s for ch in (" ", "\t", "\r", "\n", "\\")) or any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return ""
    if "://" not in s:
        s = "https://" + s
    try:
        parsed = urlsplit(s)
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    netloc = parsed.netloc or ""
    if "@" in netloc or "*" in netloc:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if scheme not in {"http", "https"} or not host or "@" in host or "*" in host:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    if not _ORIGIN_HOST_RE.match(host):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return ""
    host_fmt = f"[{host}]" if ":" in host else host
    try:
        port = parsed.port
    except ValueError:
        return ""
    default_port = 443 if scheme == "https" else 80
    if port and port != default_port:
        return f"{scheme}://{host_fmt}:{port}"
    return f"{scheme}://{host_fmt}"


def normalize_allowed_hosts(hosts: list[str] | tuple[str, ...] | None) -> list[str]:
    """Canonicalize an allowlist of origins/hosts, failing closed on invalid/wildcard entries."""
    if not hosts:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in hosts:
        item = str(raw or "").strip()
        if not item:
            raise ValueError("Allowed host entry must not be empty")
        norm = canonicalize_origin(item)
        if not norm:
            raise ValueError(f"Invalid or wildcard allowed host: {raw!r}")
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return sorted(out)


def is_hard_blind_field(record_kind: str, field_key: str) -> bool:
    """Return True if a field is permanently prohibited from plaintext `agent_readable` projection."""
    fk = (field_key or "").strip().lower()
    if fk in HARD_BLIND_ONLY_FIELDS:
        return True
    if record_kind == "api_key":
        return True
    if record_kind == "payment_card" and fk in {"card_number", "cvv", "cvc", "expiry_month", "expiry_year", "pin"}:
        return True
    return bool(record_kind == "credential" and fk in {"password", "totp_secret", "recovery_codes"})


def resolve_field_tier(
    record_kind: str,
    field_key: str,
    *,
    record_default_tier: str | None = None,
    record_field_tiers: dict[str, str] | None = None,
    global_field_tiers: dict[str, str] | None = None,
) -> AccessTier:
    """Resolve the effective consumption tier for `(record_kind, field_key)` with fail-closed invariants.

    Precedence:
      1. Hard blind-only invariant (`card_number`, `cvv`, `password`, `api_key`, etc.) -> always `blind_only`
      2. Explicit per-record field override (`record_field_tiers[field_key]`)
      3. Explicit per-record default tier (`record_default_tier`)
      4. Explicit global owner policy override (`global_field_tiers[field_key]`)
      5. Built-in default (`DEFAULT_FIELD_TIERS`, or `blind_only` for secret kinds, else `approval_required`)
    """
    fk = (field_key or "").strip()
    if is_hard_blind_field(record_kind, fk):
        return "blind_only"

    for cand in (
        (record_field_tiers or {}).get(fk),
        record_default_tier,
        (global_field_tiers or {}).get(fk),
    ):
        if cand in VALID_ACCESS_TIERS:
            if (
                cand == "agent_readable"
                and record_kind in STRICT_BLIND_ONLY_KINDS
                and fk not in {"brand", "service_name", "login_url", "cardholder_name"}
            ):
                # Secret record types never auto-project plaintext unless explicitly non-secret metadata
                return "blind_only"
            return cand  # type: ignore[return-value]

    if record_kind in STRICT_BLIND_ONLY_KINDS:
        if fk in {"brand", "service_name", "login_url"}:
            return "approval_required"
        return "blind_only"

    return DEFAULT_FIELD_TIERS.get(fk, "approval_required")


def field_display_label(field_key: str, *, record_kind: str | None = None) -> str:
    fk = (field_key or "").strip()
    if fk == "value":
        rk = (record_kind or "").strip().lower()
        if rk == "api_key":
            return "API Key"
        if rk == "credential":
            return "登录密码"
        if rk == "note":
            return "加密备忘"
        return "加密凭据"
    if fk.lower() in {"api_key", "apikey", "access_token", "secret_key"}:
        return "API Key"
    return FIELD_DISPLAY_LABELS.get(fk, fk)


def _is_non_empty(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (list, dict)):
        return len(val) > 0
    return True


def build_safe_field_hint(record_kind: str, field_key: str, value: Any, tier: AccessTier) -> str:
    """Produce a strictly non-secret structural hint for the Agent catalog (never exposes T2/T3 plaintext)."""
    if tier == "agent_readable":
        return "Agent 可直读"
    fk = (field_key or "").strip().lower()
    if fk == "card_number":
        digits = re.sub(r"\D+", "", str(value or ""))
        last4 = digits[-4:] if len(digits) >= 4 else "****"
        return f"尾号 •••• {last4}（仅盲用）"
    if fk in {"cvv", "cvc", "password", "totp_secret", "value"}:
        return "已加密保护（仅盲用，永不向 AI 暴露明文）"
    if fk in {"expiry_month", "expiry_year"}:
        return "已加密有效期（仅盲用）"
    if isinstance(value, list):
        labels = [
            str(x.get("label") or "").strip()
            for x in value
            if isinstance(x, dict) and str(x.get("label") or "").strip()
        ]
        suffix = f"（{', '.join(labels[:3])}）" if labels else ""
        return f"{len(value)} 项{suffix}"
    if isinstance(value, dict):
        keys = [str(k) for k in list(value.keys())[:4]]
        return f"{len(value)} 项（{', '.join(keys)}）" if keys else "已加密"
    if fk == "doc_number":
        return mask_value("generic", str(value or ""))
    if fk in {"username", "email"}:
        return mask_value("email", str(value or ""))
    if fk == "login_url":
        orig = canonicalize_origin(str(value or ""))
        return orig or "已记录网址"
    if fk in {"brand", "service_name", "doc_type", "key_type", "correlation_source"}:
        return str(value or "")[:40]
    if fk == "masked_preview":
        return mask_api_key_preview(str(value or "")) if not str(value or "").count("...") else str(value or "")[:32]
    return "需审批后放行" if tier == "approval_required" else "仅盲用"


_BIRTH_DATE_ALIASES: frozenset[str] = frozenset(
    {"birth_date", "birthdate", "birthday", "dob", "date_of_birth", "出生日期", "生日"}
)
_BIRTH_DATE_RE = re.compile(r"^(\d{4})([-/.年])\d{1,2}([-/.月])\d{1,2}(日?)$")


def _canonical_profile_field_key(field_key: str) -> str:
    """Canonicalize known self-profile field aliases (notably `birth_date`) to prevent duplicates."""
    raw = str(field_key or "").strip()
    if not raw:
        return ""
    if raw.casefold() in _BIRTH_DATE_ALIASES:
        return "birth_date"
    return raw


def _is_duplicate_of_basic_fields(key: str, basic_fields: dict[str, Any]) -> bool:
    """Return True if `key` (or its alias/display label) already exists in `basic_fields`."""
    raw = str(key or "").strip()
    if not raw:
        return True
    canon = _canonical_profile_field_key(raw)
    if canon in basic_fields:
        return True
    low = raw.casefold()
    for bk in basic_fields:
        bk_str = str(bk).strip()
        if low == bk_str.casefold():
            return True
        lbl = FIELD_DISPLAY_LABELS.get(bk_str, "")
        if lbl and low == lbl.casefold():
            return True
    return False


def extract_record_fields_with_tiers(
    record_kind: str,
    payload: dict[str, Any],
    *,
    record_default_tier: str | None = None,
    record_field_tiers: dict[str, str] | None = None,
    global_field_tiers: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Flatten a decrypted record payload into typed field entries with effective tiers and safe hints."""
    entries: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return entries

    # For Chinese ID cards, synthesize deterministic birth_date/gender if missing
    effective_payload = dict(payload)
    if record_kind == "identity_doc" and str(payload.get("doc_type") or "") == "cn_id_card":
        auto_cn = extract_cn_id_metadata(str(payload.get("doc_number") or ""))
        for k, v in auto_cn.items():
            if not str(effective_payload.get(k) or "").strip() and v:
                effective_payload[k] = v

    # Deduplicate canonical birth_date aliases (prefer explicit `birth_date` if non-empty)
    explicit_birth_date = str(effective_payload.get("birth_date") or "").strip()
    top_level_canonical: dict[str, Any] = {}
    ordered_items: list[tuple[str, Any]] = []
    seen_canonical: set[str] = set()
    for raw_key, raw_val in effective_payload.items():
        fk_raw = str(raw_key).strip()
        if not fk_raw or not _is_non_empty(raw_val):
            continue
        fk = _canonical_profile_field_key(fk_raw)
        if fk == "birth_date":
            if "birth_date" in seen_canonical:
                continue
            if fk_raw != "birth_date" and explicit_birth_date:
                continue
        if fk in seen_canonical:
            continue
        seen_canonical.add(fk)
        if fk != "custom_fields":
            top_level_canonical[fk] = raw_val
        ordered_items.append((fk, raw_val))

    for fk, raw_val in ordered_items:
        val_out = raw_val
        if fk == "custom_fields" and isinstance(raw_val, dict):
            cleaned_custom = {
                str(ck): cv
                for ck, cv in raw_val.items()
                if _is_non_empty(cv) and not _is_duplicate_of_basic_fields(str(ck), top_level_canonical)
            }
            if not cleaned_custom:
                continue
            val_out = cleaned_custom
        tier = resolve_field_tier(
            record_kind,
            fk,
            record_default_tier=record_default_tier,
            record_field_tiers=record_field_tiers,
            global_field_tiers=global_field_tiers,
        )
        entries.append(
            {
                "field_key": fk,
                "field_label": field_display_label(fk, record_kind=record_kind),
                "tier": tier,
                "hard_blind": is_hard_blind_field(record_kind, fk),
                "hint": build_safe_field_hint(record_kind, fk, val_out, tier),
                "value": val_out,
            }
        )
    return entries


def mask_value(kind: str, value: str) -> str:
    """Return a privacy-preserving masked display string for Agents or preview UI."""
    s = (value or "").strip()
    if not s:
        return ""
    if kind == "name":
        if len(s) <= 1:
            return "***"
        return s[0] + "*" * (len(s) - 1) if len(s) <= 4 else f"{s[:2]}***{s[-1]}"
    if kind in {"text", "short"}:
        if len(s) <= 2:
            return "***"
        if len(s) <= 4:
            return f"{s[0]}***{s[-1]}"
        return f"{s[:2]}***{s[-1]}"
    if kind in {"birth_date", "date"}:
        m = _BIRTH_DATE_RE.match(s)
        if m:
            return f"{m.group(1)}{m.group(2)}**{m.group(3)}**{m.group(4) or ''}"
        if len(s) <= 4:
            return "***"
        return f"{s[:4]}-**-**" if s[:4].isdigit() else "***"
    if kind == "phone":
        digits = re.sub(r"\s+", "", s)
        if len(digits) <= 7:
            return "****"
        return f"{digits[:3]}****{digits[-4:]}"
    if kind == "email":
        if "@" in s:
            local, domain = s.split("@", 1)
            if len(local) <= 1:
                return f"***@{domain}"
            prefix = local[:2] if len(local) > 2 else local[:1]
            return f"{prefix}***@{domain}"
        return "***"
    if kind == "address":
        return f"{s[:6]}***" if len(s) > 8 else "***"
    if kind == "card":
        digits = re.sub(r"\D+", "", s)
        if len(digits) < 4:
            return "••••"
        return f"•••• •••• •••• {digits[-4:]}"
    # doc_number / credit_code / bank_account / generic secret
    if len(s) <= 6:
        return "***"
    if len(s) <= 8:
        return f"{s[:2]}***{s[-2:]}"
    return f"{s[:4]}{'*' * min(10, len(s) - 8)}{s[-4:]}"


DEFAULT_COPY_FIELD_BY_KIND: dict[str, tuple[str, ...]] = {
    "api_key": ("value",),
    "credential": ("password", "totp_secret", "username"),
    "payment_card": ("card_number", "cvv"),
    "identity_doc": ("doc_number",),
    "business_license": ("unified_social_credit_code",),
    "person_profile": ("phones", "emails", "addresses", "full_name"),
    "company_entity": ("unified_social_credit_code", "tax_id", "company_name"),
    "address": ("full_address", "address", "value"),
    "note": ("value", "text", "notes"),
}


def mask_api_key_preview(value: str) -> str:
    """Return a strict masked API key preview (e.g. `sk-p...9x2a`), never exposing middle characters."""
    s = (value or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"', "`"}:
        s = s[1:-1].strip()
    if len(s) < 16:
        return "••••••••"
    return f"{s[:4]}...{s[-4:]}"


def mask_field_preview(field_key: str, value: str) -> str:
    """Return a strictly zero-leak masked preview for receipts/CLI output."""
    fk = (field_key or "").strip().lower()
    if fk in {"password", "passcode", "totp_secret", "cvv", "cvc", "security_code", "pin", "private_key", "recovery_codes"}:
        return "••••••••"
    if fk == "card_number":
        return mask_value("card", value)
    if fk in {"phones", "phone", "mobile"}:
        return mask_value("phone", value)
    if fk in {"emails", "email", "username"}:
        return mask_value("email", value)
    if fk in {"addresses", "address", "full_address", "registered_address", "operating_address", "billing_address"}:
        return mask_value("address", value)
    if fk in {"full_name", "legal_name_en", "holder_name", "holder_name_en", "cardholder_name", "legal_representative"}:
        return mask_value("name", value)
    if fk in {"gender", "nationality", "nickname", "role_relation"}:
        return mask_value("text", value)
    if fk in _BIRTH_DATE_ALIASES:
        return mask_value("birth_date", value)
    if fk in {"value", "secret", "api_key", "token"}:
        s = (value or "").strip()
        if len(s) <= 8:
            return "••••••••"
        return f"{s[:3]}{'*' * min(10, len(s) - 6)}{s[-3:]}"
    return mask_value("generic", value)


def coerce_field_to_str(field_key: str, value: Any) -> str:
    """Coerce a structured field value (str, scalar, list of entries, dict) into a single copyable string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return str(value)
    fk = (field_key or "").strip().lower()
    if isinstance(value, list) and value:
        chosen = next((x for x in value if isinstance(x, dict) and x.get("primary")), value[0])
        if isinstance(chosen, str):
            return chosen.strip()
        if isinstance(chosen, dict):
            for key in ("number", "address", "full_address", "account_number", "account_no", "value"):
                cand = str(chosen.get(key) or "").strip()
                if cand:
                    return cand
            if fk == "phones":
                return str(chosen.get("number") or "").strip()
            if fk == "emails":
                return str(chosen.get("address") or "").strip()
            if fk == "addresses":
                return str(chosen.get("full_address") or chosen.get("address") or "").strip()
            if fk == "bank_accounts":
                return str(chosen.get("account_number") or chosen.get("account_no") or "").strip()
        return str(chosen).strip()
    if isinstance(value, dict):
        for key in ("value", "number", "address", "full_address", "account_number"):
            cand = str(value.get(key) or "").strip()
            if cand:
                return cand
        return ""
    return str(value).strip()


def resolve_record_field_value(
    record_kind: str,
    payload: dict[str, Any],
    field_spec: str | None = None,
) -> tuple[str, Any, str]:
    """Resolve `(field_key, raw_value, copyable_str)` from a decrypted record payload."""
    if not isinstance(payload, dict):
        raise ValueError("Vault record payload must be an object")

    effective = dict(payload)
    if record_kind == "identity_doc" and str(payload.get("doc_type") or "") == "cn_id_card":
        for k, v in extract_cn_id_metadata(str(payload.get("doc_number") or "")).items():
            if not str(effective.get(k) or "").strip() and v:
                effective[k] = v

    spec = (field_spec or "").strip()
    if spec:
        if spec in effective and _is_non_empty(effective[spec]):
            raw_val = effective[spec]
            str_val = coerce_field_to_str(spec, raw_val)
            if not str_val:
                raise ValueError(f"Field '{spec}' is empty")
            return spec, raw_val, str_val
        # Support dotted nested path e.g. `phones.0.number` or `custom_fields.Team ID`
        if "." in spec:
            cur: Any = effective
            parts = spec.split(".")
            for part in parts:
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                elif isinstance(cur, list) and part.isdigit() and 0 <= int(part) < len(cur):
                    cur = cur[int(part)]
                else:
                    cur = None
                    break
            if _is_non_empty(cur):
                leaf_key = parts[0]
                str_val = coerce_field_to_str(leaf_key, cur)
                if str_val:
                    return spec, cur, str_val
        raise KeyError(f"Field '{spec}' not found or empty in vault record")

    for cand in DEFAULT_COPY_FIELD_BY_KIND.get(record_kind, ("value",)):
        if cand in effective and _is_non_empty(effective[cand]):
            str_val = coerce_field_to_str(cand, effective[cand])
            if str_val:
                return cand, effective[cand], str_val

    non_empty = [k for k, v in effective.items() if _is_non_empty(v) and coerce_field_to_str(k, v)]
    if len(non_empty) == 1:
        only_key = non_empty[0]
        return only_key, effective[only_key], coerce_field_to_str(only_key, effective[only_key])
    if non_empty:
        raise ValueError(
            f"Record kind '{record_kind}' has multiple fields {non_empty}; specify `<record_id>:<field>`"
        )
    raise ValueError("Vault record has no non-empty copyable field")


def flatten_autofill_bundle_fields(
    bundle: dict[str, Any],
    *,
    fields: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Flatten a unified autofill bundle into a control-ready `{field_key: value}` map (no T3 secrets)."""
    flat: dict[str, Any] = {}
    for k, v in (bundle.get("basic_fields") or {}).items():
        if _is_non_empty(v):
            flat[str(k)] = v
    for list_key in ("phones", "emails", "addresses", "bank_accounts"):
        items = bundle.get(list_key) or []
        if items:
            flat[list_key] = items
            if list_key == "addresses" and isinstance(items[0], dict) and items[0].get("postal_code"):
                flat.setdefault("postal_code", str(items[0]["postal_code"]))
    for doc in bundle.get("documents") or []:
        if not isinstance(doc, dict):
            continue
        if doc.get("doc_number"):
            flat.setdefault("doc_number", str(doc["doc_number"]))
        if doc.get("company_name"):
            flat.setdefault("company_name", str(doc["company_name"]))
    for ck, cv in (bundle.get("custom_fields") or {}).items():
        ck_str = str(ck).strip()
        if not ck_str or not _is_non_empty(cv):
            continue
        if _is_duplicate_of_basic_fields(ck_str, flat):
            continue
        flat.setdefault(ck_str, cv)

    if fields:
        wanted = {str(f).strip() for f in fields if str(f).strip()}
        return {k: v for k, v in flat.items() if k in wanted}
    return flat


def merge_autofill_bundle(
    subject_id: str,
    decrypted_records: list[dict[str, Any]],
    *,
    masked: bool = False,
) -> dict[str, Any]:
    """Aggregate base profile + extracted document/card/credential fields for one subject into a unified Form-Fill sheet.

    Supports multi-valued phones, emails, addresses, bank accounts, payment cards, credentials,
    and linked documents (`cn_id_card`, `passport`, `business_license`, etc.).
    """
    is_company = subject_id.startswith("company:") or any(
        r.get("kind") in {"company_entity", "business_license"} for r in decrypted_records
    )

    def _m(kind: str, val: str) -> str:
        return mask_value(kind, val) if masked else val

    base: dict[str, Any] = {
        "subject_id": subject_id,
        "entity_type": "company" if is_company else "person",
        "masked": masked,
        "basic_fields": {},
        "phones": [],
        "emails": [],
        "addresses": [],
        "bank_accounts": [],
        "documents": [],
        "payment_cards": [],
        "credentials": [],
        "api_keys": [],
        "custom_fields": {},
        "record_count": len(decrypted_records),
    }

    seen_phones: set[str] = set()
    seen_emails: set[str] = set()
    seen_addrs: set[str] = set()
    seen_banks: set[str] = set()
    pending_custom_fields: dict[str, str] = {}

    def _extract_birth_date(sec_map: dict[str, Any]) -> str:
        for alias in ("birth_date", "birthdate", "birthday", "dob", "date_of_birth", "出生日期", "生日"):
            cand = str(sec_map.get(alias) or "").strip()
            if cand:
                return cand
        return ""

    def _set_basic(key: str, val: str, mask_kind: str = "generic", *, overwrite: bool = False) -> None:
        v = (val or "").strip()
        if not v:
            return
        if overwrite or key not in base["basic_fields"]:
            base["basic_fields"][key] = _m(mask_kind, v) if mask_kind != "plain" else v

    def _add_phone(item: dict[str, Any]) -> None:
        num = str(item.get("number") or "").strip()
        if not num or num in seen_phones:
            return
        seen_phones.add(num)
        base["phones"].append(
            {
                "label": str(item.get("label") or "电话"),
                "country_code": str(item.get("country_code") or "+86"),
                "number": _m("phone", num),
                "primary": bool(item.get("primary")),
                "note": str(item.get("note") or ""),
            }
        )

    def _add_email(item: dict[str, Any]) -> None:
        addr = str(item.get("address") or "").strip()
        if not addr or addr.casefold() in seen_emails:
            return
        seen_emails.add(addr.casefold())
        base["emails"].append(
            {
                "label": str(item.get("label") or "邮箱"),
                "address": _m("email", addr),
                "primary": bool(item.get("primary")),
                "note": str(item.get("note") or ""),
            }
        )

    def _add_addr(item: dict[str, Any]) -> None:
        full = str(item.get("full_address") or item.get("address") or "").strip()
        if not full or full in seen_addrs:
            return
        seen_addrs.add(full)
        base["addresses"].append(
            {
                "label": str(item.get("label") or "地址"),
                "full_address": _m("address", full),
                "country": str(item.get("country") or ""),
                "province": str(item.get("province") or ""),
                "city": str(item.get("city") or ""),
                "postal_code": str(item.get("postal_code") or ""),
                "primary": bool(item.get("primary")),
            }
        )

    def _add_bank(item: dict[str, Any]) -> None:
        acct = str(item.get("account_number") or item.get("account_no") or "").strip()
        if not acct or acct in seen_banks:
            return
        seen_banks.add(acct)
        base["bank_accounts"].append(
            {
                "label": str(item.get("label") or "账户"),
                "bank_name": str(item.get("bank_name") or ""),
                "account_name": _m("name", str(item.get("account_name") or "")),
                "account_number": _m("generic", acct),
                "branch": str(item.get("branch") or ""),
                "swift_code": str(item.get("swift_code") or ""),
            }
        )

    # Pass 1: Base entity profiles take priority for user-curated fields
    for rec in decrypted_records:
        kind = rec.get("kind")
        sec = rec.get("secret") or {}
        if kind in {"person_profile", "profile"}:
            _set_basic("full_name", str(sec.get("full_name") or sec.get("name") or ""), "name", overwrite=True)
            _set_basic("legal_name_en", str(sec.get("legal_name_en") or sec.get("english_name") or ""), "name", overwrite=True)
            _set_basic("nickname", str(sec.get("nickname") or ""), "text", overwrite=True)
            _set_basic("role_relation", str(sec.get("role_relation") or ""), "text", overwrite=True)
            _set_basic("birth_date", _extract_birth_date(sec), "birth_date", overwrite=True)
            _set_basic("gender", str(sec.get("gender") or ""), "text", overwrite=True)
            _set_basic("nationality", str(sec.get("nationality") or ""), "text", overwrite=True)
            for flat_loc_key in ("country", "province", "city", "postal_code"):
                if sec.get(flat_loc_key):
                    _set_basic(flat_loc_key, str(sec.get(flat_loc_key) or ""), "plain", overwrite=True)
            for p in sec.get("phones") or []:
                if isinstance(p, dict):
                    _add_phone(p)
                elif isinstance(p, str) and p.strip():
                    _add_phone({"label": "电话", "number": p.strip()})
            flat_phone = str(sec.get("phone") or sec.get("mobile") or "").strip()
            if flat_phone:
                _add_phone({"label": "电话", "number": flat_phone, "primary": not base["phones"]})
            for e in sec.get("emails") or []:
                if isinstance(e, dict):
                    _add_email(e)
                elif isinstance(e, str) and e.strip():
                    _add_email({"label": "邮箱", "address": e.strip()})
            flat_email = str(sec.get("email") or "").strip()
            if flat_email:
                _add_email({"label": "邮箱", "address": flat_email, "primary": not base["emails"]})
            for a in sec.get("addresses") or []:
                if isinstance(a, dict):
                    _add_addr(a)
                elif isinstance(a, str) and a.strip():
                    _add_addr({"label": "地址", "full_address": a.strip()})
            flat_addr = str(sec.get("full_address") or sec.get("address") or "").strip()
            if flat_addr:
                _add_addr(
                    {
                        "label": str(sec.get("label") or rec.get("label") or "地址"),
                        "full_address": flat_addr,
                        "country": str(sec.get("country") or ""),
                        "province": str(sec.get("province") or ""),
                        "city": str(sec.get("city") or ""),
                        "postal_code": str(sec.get("postal_code") or ""),
                        "primary": not base["addresses"],
                    }
                )
            for b in sec.get("bank_accounts") or []:
                if isinstance(b, dict):
                    _add_bank(b)
            for ck, cv in (sec.get("custom_fields") or {}).items():
                ck_str = str(ck).strip()
                cv_str = str(cv or "").strip()
                if ck_str and cv_str:
                    pending_custom_fields[ck_str] = cv_str

        elif kind == "address":
            _add_addr(
                {
                    "label": str(sec.get("label") or rec.get("label") or "地址"),
                    "full_address": str(sec.get("full_address") or sec.get("address") or sec.get("value") or ""),
                    "country": str(sec.get("country") or ""),
                    "province": str(sec.get("province") or ""),
                    "city": str(sec.get("city") or ""),
                    "postal_code": str(sec.get("postal_code") or ""),
                    "primary": bool(sec.get("primary")),
                }
            )

        elif kind == "company_entity":
            _set_basic("company_name", str(sec.get("company_name") or ""), "plain", overwrite=True)
            _set_basic("company_name_en", str(sec.get("company_name_en") or ""), "plain", overwrite=True)
            _set_basic(
                "unified_social_credit_code",
                str(sec.get("unified_social_credit_code") or ""),
                "generic",
                overwrite=True,
            )
            _set_basic("company_type", str(sec.get("company_type") or ""), "plain", overwrite=True)
            _set_basic(
                "legal_representative",
                str(sec.get("legal_representative") or ""),
                "name",
                overwrite=True,
            )
            _set_basic("registered_capital", str(sec.get("registered_capital") or ""), "plain", overwrite=True)
            _set_basic("established_date", str(sec.get("established_date") or ""), "plain", overwrite=True)
            _set_basic("tax_id", str(sec.get("tax_id") or ""), "generic", overwrite=True)
            _set_basic("business_scope", str(sec.get("business_scope") or ""), "plain", overwrite=True)
            if sec.get("registered_address"):
                _add_addr({"label": "注册地址", "full_address": sec["registered_address"], "primary": True})
            if sec.get("operating_address"):
                _add_addr({"label": "办公地址", "full_address": sec["operating_address"]})
            for p in sec.get("phones") or []:
                if isinstance(p, dict):
                    _add_phone(p)
            for e in sec.get("emails") or []:
                if isinstance(e, dict):
                    _add_email(e)
            for b in sec.get("bank_accounts") or []:
                if isinstance(b, dict):
                    _add_bank(b)
            for ck, cv in (sec.get("custom_fields") or {}).items():
                ck_str = str(ck).strip()
                cv_str = str(cv or "").strip()
                if ck_str and cv_str:
                    pending_custom_fields[ck_str] = cv_str

    # Pass 2: Extract & backfill missing autofill fields from linked Identity Docs, Licenses, Cards & Credentials
    for rec in decrypted_records:
        kind = rec.get("kind")
        sec = rec.get("secret") or {}
        if kind == "identity_doc":
            doc_type = str(sec.get("doc_type") or "other")
            doc_num = str(sec.get("doc_number") or "")
            auto_cn = extract_cn_id_metadata(doc_num) if doc_type == "cn_id_card" else {}
            _set_basic("full_name", str(sec.get("holder_name") or ""), "name")
            _set_basic("legal_name_en", str(sec.get("holder_name_en") or ""), "name")
            _set_basic("birth_date", _extract_birth_date(sec) or str(auto_cn.get("birth_date") or ""), "birth_date")
            _set_basic("gender", str(sec.get("gender") or auto_cn.get("gender") or ""), "text")
            _set_basic("nationality", str(sec.get("nationality") or ""), "text")
            if sec.get("address"):
                _add_addr({"label": f"证件住址({doc_type})", "full_address": sec["address"]})
            base["documents"].append(
                {
                    "record_id": rec["id"],
                    "kind": kind,
                    "label": rec["label"],
                    "doc_type": doc_type,
                    "holder_name": _m("name", str(sec.get("holder_name") or "")),
                    "doc_number": _m("generic", doc_num),
                    "issue_date": str(sec.get("issue_date") or ""),
                    "expiry_date": str(sec.get("expiry_date") or ""),
                    "issuing_authority": str(sec.get("issuing_authority") or ""),
                    "attachments": rec.get("attachments") or [],
                }
            )
        elif kind == "business_license":
            _set_basic("company_name", str(sec.get("company_name") or ""), "plain")
            _set_basic(
                "unified_social_credit_code",
                str(sec.get("unified_social_credit_code") or ""),
                "generic",
            )
            _set_basic("company_type", str(sec.get("company_type") or ""), "plain")
            _set_basic("legal_representative", str(sec.get("legal_representative") or ""), "name")
            _set_basic("registered_capital", str(sec.get("registered_capital") or ""), "plain")
            _set_basic("established_date", str(sec.get("established_date") or ""), "plain")
            _set_basic("business_scope", str(sec.get("business_scope") or ""), "plain")
            if sec.get("registered_address"):
                _add_addr({"label": "营业执照注册地址", "full_address": sec["registered_address"], "primary": True})
            base["documents"].append(
                {
                    "record_id": rec["id"],
                    "kind": kind,
                    "label": rec["label"],
                    "doc_type": "business_license",
                    "company_name": str(sec.get("company_name") or ""),
                    "doc_number": _m("generic", str(sec.get("unified_social_credit_code") or "")),
                    "issue_date": str(sec.get("established_date") or ""),
                    "expiry_date": str(sec.get("valid_until") or ""),
                    "issuing_authority": str(sec.get("registration_authority") or ""),
                    "attachments": rec.get("attachments") or [],
                }
            )
        elif kind == "payment_card":
            raw_num = str(sec.get("card_number") or "")
            digits = re.sub(r"\D+", "", raw_num)
            exp_m = str(sec.get("expiry_month") or "").strip()
            exp_y = str(sec.get("expiry_year") or "").strip()
            expiry = f"{exp_m}/{exp_y}" if (exp_m or exp_y) else ""
            base["payment_cards"].append(
                {
                    "record_id": rec["id"],
                    "label": rec["label"],
                    "auto_blind": bool(rec.get("auto_blind")),
                    "brand": str(sec.get("brand") or ""),
                    "cardholder_name": _m("name", str(sec.get("cardholder_name") or "")),
                    "card_number": _m("card", raw_num),
                    "last4": digits[-4:] if len(digits) >= 4 else "",
                    "expiry": "••/••" if masked and expiry else expiry,
                    "cvv": "•••" if masked and sec.get("cvv") else str(sec.get("cvv") or ""),
                    "billing_address": _m("address", str(sec.get("billing_address") or "")),
                }
            )
        elif kind == "credential":
            base["credentials"].append(
                {
                    "record_id": rec["id"],
                    "label": rec["label"],
                    "auto_blind": bool(rec.get("auto_blind")),
                    "service_name": str(sec.get("service_name") or rec["label"]),
                    "login_url": str(sec.get("login_url") or ""),
                    "username": _m("email", str(sec.get("username") or "")),
                    "password": "••••••••" if masked and sec.get("password") else str(sec.get("password") or ""),
                    "has_totp": bool(str(sec.get("totp_secret") or "").strip()),
                }
            )
        elif kind == "api_key":
            raw_val = str(sec.get("value") or "")
            base["api_keys"].append(
                {
                    "record_id": rec["id"],
                    "label": rec["label"],
                    "auto_blind": bool(rec.get("auto_blind")),
                    "value": _m("generic", raw_val) if raw_val else "••••••••",
                    "allowed_commands": rec.get("allowed_commands") or [],
                }
            )

    # Pass 3: Deduplicate custom_fields against basic_fields (e.g. avoid duplicate birth_date / 出生日期 rows)
    for ck, cv in pending_custom_fields.items():
        if _canonical_profile_field_key(ck) == "birth_date":
            _set_basic("birth_date", cv, "birth_date")
            continue
        if _is_duplicate_of_basic_fields(ck, base["basic_fields"]):
            continue
        base["custom_fields"][ck] = _m("generic", cv)

    return base
