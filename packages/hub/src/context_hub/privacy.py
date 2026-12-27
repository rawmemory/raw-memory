"""Channel/rule-based privacy policy engine and secret firewall."""

from __future__ import annotations

import re
import unicodedata
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from .models import PrivacyTier, RawEventIn, strictest_tier
from .scene_location import agent_voice_record

# An observation needs a grant recorded by the capturing device. A broad
# source rule, a replay, or an old extension payload cannot grant access.
PRIVATE_BROWSER_KINDS = frozenset({
    "page_activity", "reading_progress", "feed_view", "feed_reaction", "link_follow", "bookmark_change", "bookmark_reconcile",
    "object_view", "object_action", "media_progress", "content_note",
})

# High-confidence API key prefix detectors (ordered most-specific first so `sk-ant-`
# never double-matches generic `sk-`). Used for both secret firewalling and Clip-to-Vault
# in-memory API key interception (REC-262).
API_KEY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("anthropic_key", re.compile(r"(?<![A-Za-z0-9_-])sk-ant-(?:api\d{2}-)?[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")),
    ("openai_key", re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-|svcacct-|admin-|live-|test-)?(?!ant-)[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")),
    ("stripe_key", re.compile(r"(?<![A-Za-z0-9_-])(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}(?![A-Za-z0-9_-])")),
    ("github_pat", re.compile(r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{30,}(?![A-Za-z0-9_-])")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9_-])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}(?![A-Za-z0-9_-])")),
    ("aws_key", re.compile(r"(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}(?![A-Za-z0-9_-])")),
    ("google_api_key", re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{30,}(?![A-Za-z0-9_-])")),
    ("linear_api_key", re.compile(r"(?<![A-Za-z0-9_-])lin_api_[A-Za-z0-9]{24,}(?![A-Za-z0-9_-])")),
    ("supabase_key", re.compile(r"(?<![A-Za-z0-9_-])(?:sbp_[A-Za-z0-9_-]{24,}|sb_secret_[A-Za-z0-9_-]{20,})(?![A-Za-z0-9_-])")),
    ("groq_key", re.compile(r"(?<![A-Za-z0-9_-])gsk_[A-Za-z0-9]{24,}(?![A-Za-z0-9_-])")),
    ("huggingface_token", re.compile(r"(?<![A-Za-z0-9_-])hf_[A-Za-z0-9]{24,}(?![A-Za-z0-9_-])")),
    ("perplexity_key", re.compile(r"(?<![A-Za-z0-9_-])pplx-[A-Za-z0-9]{24,}(?![A-Za-z0-9_-])")),
    ("xai_key", re.compile(r"(?<![A-Za-z0-9_-])xai-[A-Za-z0-9]{24,}(?![A-Za-z0-9_-])")),
    ("slack_token", re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{20,}(?![A-Za-z0-9_-])")),
]

# Deterministic provider hints for high-confidence API key prefixes (Priority 3 fallback).
API_KEY_PROVIDER_HINTS: dict[str, dict[str, Any]] = {
    "anthropic_key": {
        "service_name": "Anthropic",
        "login_url": "https://console.anthropic.com",
        "allowed_hosts": ["https://api.anthropic.com"],
        "env_var": "ANTHROPIC_API_KEY",
    },
    "openai_key": {
        "service_name": "OpenAI",
        "login_url": "https://platform.openai.com",
        "allowed_hosts": ["https://api.openai.com"],
        "env_var": "OPENAI_API_KEY",
    },
    "stripe_key": {
        "service_name": "Stripe",
        "login_url": "https://dashboard.stripe.com",
        "allowed_hosts": ["https://api.stripe.com"],
        "env_var": "STRIPE_API_KEY",
    },
    "github_pat": {
        "service_name": "GitHub",
        "login_url": "https://github.com",
        "allowed_hosts": ["https://api.github.com"],
        "env_var": "GITHUB_TOKEN",
    },
    "github_token": {
        "service_name": "GitHub",
        "login_url": "https://github.com",
        "allowed_hosts": ["https://api.github.com"],
        "env_var": "GITHUB_TOKEN",
    },
    "aws_key": {
        "service_name": "AWS",
        "login_url": "https://console.aws.amazon.com",
        "allowed_hosts": ["https://sts.amazonaws.com"],
        "env_var": "AWS_ACCESS_KEY_ID",
    },
    "google_api_key": {
        "service_name": "Google Cloud / Gemini",
        "login_url": "https://aistudio.google.com",
        "allowed_hosts": ["https://generativelanguage.googleapis.com"],
        "env_var": "GEMINI_API_KEY",
    },
    "linear_api_key": {
        "service_name": "Linear",
        "login_url": "https://linear.app",
        "allowed_hosts": ["https://api.linear.app"],
        "env_var": "LINEAR_API_KEY",
    },
    "supabase_key": {
        "service_name": "Supabase",
        "login_url": "https://supabase.com",
        "allowed_hosts": ["https://api.supabase.com"],
        "env_var": "SUPABASE_ACCESS_TOKEN",
    },
    "groq_key": {
        "service_name": "Groq",
        "login_url": "https://console.groq.com",
        "allowed_hosts": ["https://api.groq.com"],
        "env_var": "GROQ_API_KEY",
    },
    "huggingface_token": {
        "service_name": "Hugging Face",
        "login_url": "https://huggingface.co",
        "allowed_hosts": ["https://huggingface.co", "https://api-inference.huggingface.co"],
        "env_var": "HF_TOKEN",
    },
    "perplexity_key": {
        "service_name": "Perplexity",
        "login_url": "https://www.perplexity.ai",
        "allowed_hosts": ["https://api.perplexity.ai"],
        "env_var": "PERPLEXITY_API_KEY",
    },
    "xai_key": {
        "service_name": "xAI",
        "login_url": "https://console.x.ai",
        "allowed_hosts": ["https://api.x.ai"],
        "env_var": "XAI_API_KEY",
    },
    "slack_token": {
        "service_name": "Slack",
        "login_url": "https://api.slack.com",
        "allowed_hosts": ["https://slack.com"],
        "env_var": "SLACK_BOT_TOKEN",
    },
}

# Single-pass O(N) ReDoS-free PEM & PGP private/secret key block pattern (case-insensitive).
# Covers RSA/EC/DSA/OPENSSH/ENCRYPTED/PGP PRIVATE KEY & SECRET KEY blocks: multi-line,
# single-line (space-separated or glued), JSON/env escaped `\n`, AND truncated blocks without END.
_PEM_BEGIN_HEADER = (
    r"-{4,5}[ \t]*+BEGIN[ \t]++"
    r"(?:(?!(?:PRIVATE|SECRET)[ \t]++KEY)[A-Z0-9][A-Z0-9_-]{0,23}[ \t]++){0,6}"
    r"(?:PRIVATE|SECRET)[ \t]++KEY(?:[ \t]++BLOCK)?[ \t]*+-{4,5}"
)
_PEM_END_MARKER = (
    r"-{4,5}[ \t]*+END[ \t]++"
    r"(?:(?!(?:PRIVATE|SECRET)[ \t]++KEY)[A-Z0-9][A-Z0-9_-]{0,23}[ \t]++){0,6}"
    r"(?:PRIVATE|SECRET)[ \t]++KEY(?:[ \t]++BLOCK)?[ \t]*+-{4,5}"
)
_PEM_LINE_SEP = r"[ \t]*+(?:\r\n|\n|\r|\\r\\n|\\n)[ \t]*+"
_PEM_ARMOR_HEADERS = (
    r"(?:[ \t]*+(?:"
    r"(?:\r\n|\n|\r)[ \t]*+(?:Proc-Type|DEK-Info|Version|Comment|MessageID|Hash|Charset|Subject|Cipher|MAC|KDF|X-[A-Za-z0-9-]{1,24}):[ \t]*+[^\r\n]{1,200}"
    r"|(?:\\r\\n|\\n)[ \t]*+(?:Proc-Type|DEK-Info|Version|Comment|MessageID|Hash|Charset|Subject|Cipher|MAC|KDF|X-[A-Za-z0-9-]{1,24}):[ \t]*+[^\r\n\"'\\]{1,200}"
    r"))*+"
)
_PEM_NEWLINE_B64_CHUNK = (
    r"(?:=[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{4,}+={0,2}|[A-Za-z0-9+/]{2,3}={1,2})"
    r"(?=[ \t]*+(?:\r\n|\n|\r|\\r\\n|\\n|[\"'}\])`<>]|…|\.{3}|$))"
)
_PEM_INLINE_B64_CHUNK = (
    r"(?:=[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{16,}+={0,2}|[A-Za-z0-9+/]{2,}+={1,2}"
    r"|(?=[a-z]*+[A-Z0-9+/])[A-Za-z0-9+/]{4,}+={0,2})"
    r"(?=[ \t\"'\r\n}\]),;`<>]|\\r?\\n|-{4,5}|…|\.{3}|$)"
)
_PEM_PRIVATE_KEY_RE = re.compile(
    _PEM_BEGIN_HEADER
    + _PEM_ARMOR_HEADERS
    + r"(?>"
    + r"(?:" + _PEM_LINE_SEP + r"){1,2}" + _PEM_NEWLINE_B64_CHUNK
    + r"(?:" + _PEM_LINE_SEP + _PEM_NEWLINE_B64_CHUNK + r")*+"
    + r"|"
    + r"[ \t]*+" + _PEM_INLINE_B64_CHUNK + r"(?:[ \t]++" + _PEM_INLINE_B64_CHUNK + r")*+"
    + r")?+"
    + r"(?>"
    + r"(?:" + _PEM_LINE_SEP + r"){1,2}" + _PEM_END_MARKER
    + r"|"
    + r"[ \t]*+" + _PEM_END_MARKER
    + r")?+",
    re.I,
)

# High-confidence secret detectors: never allow raw secrets to become shareable
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    *API_KEY_PATTERNS,
    ("private_key", _PEM_PRIVATE_KEY_RE),
    ("bearer_jwt", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}(?![A-Za-z0-9_-])")),
    (
        "basic_auth",
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:proxy[-_])?authorization[*_`~\"']{0,4}[ \t]*+[:=：][ \t]*+"
            r"(?:[*_`~\"']{1,4}[ \t]*+)?basic[ \t]++[*_`~\"']{0,4}"
            r"(?!(?-i:[a-z]++)(?![A-Za-z0-9+/=]))"
            r"[A-Za-z0-9+/=]{12,}+(?![A-Za-z0-9+/=])",
            re.I,
        ),
    ),
]

# Broader structural detectors for outbound evidence redaction & Wiki-First lint hygiene.
# Strictly generic structural patterns — zero personal literals.
OUTBOUND_SENSITIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    *SECRET_PATTERNS,
    ("bce_key", re.compile(r"\bbce-v3/[A-Za-z0-9/_-]{12,}")),
    (
        "labeled_api_key",
        re.compile(
            r"(?:(?:"
            r"(?:api[\s_-]?(?:key|token)|(?:aws[\s_-]?)?(?:client[\s_-]?)?secret(?:[\s_-]?(?:access[\s_-]?)?key)?|"
            r"(?:access|refresh|auth|bearer|id)[\s_-]?token|(?:access|private)[\s_-]?key)"
            r"[*_`~\"']{0,4}[ \t]*+[:=：][ \t]*+"
            r"(?:[*_`~\"']{1,4}[ \t]*+)?(?:\r?\n[ \t]*+)?(?:[*_`~\"']{1,4}[ \t]*+)?"
            r"(?!(?-i:[a-z]+(?:_[a-z]+){2,})(?![A-Za-z0-9+/=-]))"
            r"(?=[-_=/+]*+[A-Za-z0-9])[A-Za-z0-9+/=_-]{20,}|"
            r"authorization[*_`~\"']{0,4}[ \t]*+[:=：][ \t]*+"
            r"(?:[*_`~\"']{1,4}[ \t]*+)?bearer[ \t]++[*_`~\"']{0,4}"
            r"(?=[-_=/+.]*+[A-Za-z0-9])[A-Za-z0-9+/=_.-]{20,}|"
            r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{28,}[ \t]*+(?:这是我的|是我的)[^\r\n]{0,20}(?:api[\s_-]?key|token|secret)))",
            re.I,
        ),
    ),
    (
        "labeled_password",
        re.compile(
            r"(?:\b|(?<=_))pass(?:word|wd)[*_`~\"']{0,4}[ \t]*+[:=：][ \t]*+"
            r"(?:[*_`~\"']{1,4}[ \t]*+)?(?:\r?\n[ \t]*+)?(?:[*_`~\"']{1,4}[ \t]*+)?"
            r"(?=[0-9!@#$%^&*+=._-]*+[A-Za-z])(?=[A-Za-z!@#$%^&*+=._-]*+[0-9])"
            r"[A-Za-z0-9!@#$%^&*+=._-]{10,}",
            re.I,
        ),
    ),
    (
        "unlock_passcode",
        re.compile(
            r"解锁口令[*_`~\"']{0,4}[ \t]*+[:：][ \t]*+(?:[*_`~\"']{1,4}[ \t]*+)?"
            r"(?:\r?\n[ \t]*+)?[*_`~\"']{0,4}[A-Za-z0-9_-]{6,}",
            re.I,
        ),
    ),
    ("cn_uscc", re.compile(r"\b9[1239][0-9A-HJ-NPQRTUWXY]{16}\b")),
    (
        "private_ip",
        re.compile(r"\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b"),
    ),
    ("email", re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_])")),
    ("cn_mobile", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
]

SENSITIVE_DOMAINS: tuple[str, ...] = (
    "mail.google.com",
    "outlook.live.com",
    "outlook.office.com",
    "outlook.office365.com",
    "mail.qq.com",
    "icbc.com.cn",
    "cmbchina.com",
    "ccb.com",
    "abchina.com",
    "boc.cn",
    "chase.com",
    "bankofamerica.com",
    "alipay.com",
    "paypal.com",
    "dashboard.stripe.com",
    "1password.com",
    "bitwarden.com",
    "lastpass.com",
    "dashlane.com",
    "keepersecurity.com",
    "pass.proton.me",
)

# Host+path prefixes that are sensitive even when the root domain hosts public documentation.
SENSITIVE_DOMAIN_PATHS: tuple[tuple[str, str], ...] = (
    ("stripe.com", "/dashboard"),
)

# Approved non-sensitive capture sources that default to `shareable` under REC-319 shift-left
# privacy when no stricter rule, secret, sensitive domain, or private observation kind applies.
SHIFT_LEFT_DEFAULT_SHAREABLE_SOURCES: frozenset[str] = frozenset({"browser", "window"})

_HARD_SENSITIVE_WINDOW_APP_TOKENS: tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keychain",
    "keepass",
    "lastpass",
    "dashlane",
    "keepersecurity",
    "enpass",
    "protonpass",
)
_HARD_PRIVATE_WINDOW_TITLE_TOKENS: tuple[str, ...] = (
    "incognito",
    "inprivate",
    "private browsing",
    "无痕",
    "隐私浏览",
)

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "spm",
    "spm_id_from",
    "vd_source",
    "from",
    "ref",
    "ref_src",
    "ref_url",
    "dclid",
    "msclkid",
    "yclid",
    "isappinstalled",
    "share_source",
}

SENSITIVE_QUERY_KEYS = {
    "token",
    "access_token",
    "refresh_token",
    "auth",
    "code",
    "secret",
    "api_key",
    "apikey",
    "key",
    "password",
    "passwd",
    "session",
    "session_id",
    "sig",
    "signature",
}

EXTRA_SENSITIVE_URL_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "id_token",
        "auth_token",
        "client_secret",
        "oauth_token",
        "private_token",
        "bearer",
        "jwt",
        "authorization",
        "pwd",
        "state",
        "nonce",
        "csrf_token",
        "xsrf_token",
        "ticket",
        "sid",
        "jsessionid",
        "phpsessid",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "x-goog-signature",
        "x-goog-credential",
    }
)
SENSITIVE_URL_KEY_RE: re.Pattern[str] = re.compile(
    r"(?:^(?:x-amz-|x-goog-|oauth_)|(?:^|[_-])(?:token|secret|password|passwd|apikey|api_key|signature|credential|auth_key|access_key|private_key)$)",
    re.I,
)

# Used only to recognize untouched, previously shipped defaults during upgrade.
# A user rule (even with the same scope) must survive the transition.
LEGACY_CAPTURE_DEFAULTS = {
    "default-location": "物理位置轨迹默认仅本机可见，按需开启共享",
    "default-im": "所有 IM 聊天渠道默认仅本机可见，按白名单群组放行",
    "default-email": "邮件通道默认仅本机可见，按发件人/主题白名单放行",
}
DEVICE_BOUND_CHANNELS = frozenset({"im", "email", "location", "calendar", "wechat"})
DEVICE_BOUND_SOURCES = frozenset(
    {"files.local", "dev.git", "dev.linear", "dev.releases", "docs.lark", "meetings.lark", "window"}
)


def legacy_capture_default(row: tuple[Any, ...]) -> bool:
    key, scope, match, tier, priority, description = row
    return (
        key in LEGACY_CAPTURE_DEFAULTS
        and scope == "source"
        and match == key.removeprefix("default-")
        and priority == 100
        and tier == "local_only"
        and description == LEGACY_CAPTURE_DEFAULTS[key]
    )


# Default channel policies tuned for real daily utility while respecting sensitivity
DEFAULT_CHANNEL_POLICIES: list[dict[str, Any]] = [
    {
        "id": "default-clipboard",
        "scope": "source",
        "match_value": "clipboard",
        "default_tier": "shareable",
        "priority": 100,
        "description": "剪贴板（已过滤密码管理器与高熵密钥）默认对本机 Agent 可见",
    },
    {
        "id": "default-browser",
        "scope": "source",
        "match_value": "browser",
        "default_tier": "shareable",
        "priority": 100,
        "description": "浏览器有效阅读摘录（已排除敏感域名与 URL 凭证）默认对本机 Agent 可见",
    },
    {
        "id": "default-ai-chat",
        "scope": "source",
        "match_value": "ai_chat",
        "default_tier": "shareable",
        "priority": 100,
        "description": "AI 对话历史默认对本机 Agent 可见，便于跨工具延续决策",
    },
    {
        "id": "default-voice",
        "scope": "source",
        "match_value": "voice",
        "default_tier": "shareable",
        "priority": 100,
        "description": "录音转写与片段默认对本机 Agent 可见",
    },
    {
        "id": "default-window",
        "scope": "source",
        "match_value": "window",
        "default_tier": "shareable",
        "priority": 100,
        "description": "窗口焦点时间骨架默认对本机 Agent 可见",
    },
    {
        "id": "default-location",
        "scope": "source",
        "match_value": "location",
        "default_tier": "shareable",
        "priority": 100,
        "description": "开启位置采集后，手动连接的本机 Agent 可使用新记录",
    },
    {
        "id": "default-vault",
        "scope": "source",
        "match_value": "vault",
        "default_tier": "redacted",
        "priority": 100,
        "description": "Vault 进入 Hub 的均为不含明文的脱敏操作回执与结构化指针",
    },
    {
        "id": "default-im",
        "scope": "source",
        "match_value": "im",
        "default_tier": "shareable",
        "priority": 100,
        "description": "开启聊天采集后，手动连接的本机 Agent 可使用新消息",
    },
    {
        "id": "default-email",
        "scope": "source",
        "match_value": "email",
        "default_tier": "shareable",
        "priority": 100,
        "description": "开启邮件采集后，手动连接的本机 Agent 可使用新邮件",
    },
    {
        "id": "default-notes",
        "scope": "source",
        "match_value": "notes",
        "default_tier": "shareable",
        "priority": 100,
        "description": "本地知识库（如 Obsidian Markdown）默认对本机 Agent 可见",
    },
    {
        "id": "default-calendar",
        "scope": "source",
        "match_value": "calendar",
        "default_tier": "shareable",
        "priority": 100,
        "description": "日程与会议元数据默认对本机 Agent 可见",
    },
]


HARD_SECRET_PII_TAGS = frozenset(
    {"secret", "password", "credential", "api_key", "access_token", *(tag for tag, _ in SECRET_PATTERNS)}
)


def privacy_is_locked(privacy: dict[str, Any]) -> bool:
    """Recognize both explicit restrictions and older records that only carried a privacy tag."""
    tags = {str(tag).casefold() for tag in privacy.get("pii_tags") or []}
    return bool(
        privacy.get("locked") or tags & HARD_SECRET_PII_TAGS
        or (
            privacy.get("tier") == "local_only"
            and tags & {"unlisted_im_chat", "sensitive_domain", "user_local_only_domain", "sensitive_app"}
        )
    )


def _extract_cf_chars(text: str) -> list[str]:
    """Return unique Unicode Format (`Cf`) characters in `text` (O(1) fast path on ASCII)."""
    if not text or text.isascii():
        return []
    return [ch for ch in set(text) if ord(ch) >= 0x80 and unicodedata.category(ch) == "Cf"]


def _strip_unicode_cf(text: str) -> str:
    """Remove all Unicode Format (`Cf`) invisible characters (ZWSP, ZWNJ, ZWJ, BOM, WJ, bidi, tags)."""
    cf_chars = _extract_cf_chars(text)
    if not cf_chars:
        return text
    return text.translate(str.maketrans("", "", "".join(cf_chars)))


def detect_secrets(text: str) -> list[str]:
    if not text:
        return []
    scan = _strip_unicode_cf(text)
    found: list[str] = []
    for tag, pattern in SECRET_PATTERNS:
        if pattern.search(scan):
            found.append(tag)
    return found


def extract_high_confidence_api_keys(text: str, *, max_keys: int = 5) -> list[dict[str, str]]:
    """Extract unique high-confidence API keys from `text` in memory (most-specific prefix first).

    Never logs or persists matched values. Callers MUST scrub returned dicts immediately after use.
    """
    if not text:
        return []
    scan = _strip_unicode_cf(text)
    cap = max(1, int(max_keys))
    matches: list[tuple[int, int, str, str]] = []
    for tag, pattern in API_KEY_PATTERNS:
        for m in pattern.finditer(scan):
            val = m.group(0).strip()
            if val:
                matches.append((m.start(), m.end(), tag, val))
    if not matches:
        return []
    # Prefer earliest start, then longest span (so overlapping specific patterns win cleanly)
    matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    out: list[dict[str, str]] = []
    seen_values: set[str] = set()
    occupied_spans: list[tuple[int, int]] = []
    for start, end, tag, val in matches:
        if any(not (end <= s or start >= e) for s, e in occupied_spans):
            continue
        occupied_spans.append((start, end))
        if val in seen_values:
            continue
        seen_values.add(val)
        out.append({"tag": tag, "value": val})
        if len(out) >= cap:
            break
    return out


def sanitize_origin_path_url(raw_url: str) -> str:
    """Return a clean `scheme://host[:port]/path` URL with query, fragment, userinfo & secrets stripped."""
    stripped = (raw_url or "").strip()
    if not stripped:
        return ""
    try:
        parts = urlsplit(stripped)
    except ValueError:
        return ""
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in {"http", "https"} or not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    host_fmt = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    netloc = f"{host_fmt}:{port}" if (port and port != default_port) else host_fmt
    clean_path = re.sub(r"/{2,}", "/", sanitize_url_path(parts.path or "/")).rstrip("/") or "/"
    return urlunsplit((scheme, netloc, clean_path, "", ""))


def detect_outbound_sensitive(text: str) -> list[str]:
    """Detect broader sensitive patterns (keys, private IPs, emails, phones, USCC, passcodes)."""
    if not text:
        return []
    scan = _strip_unicode_cf(text)
    found: list[str] = []
    for tag, pattern in OUTBOUND_SENSITIVE_PATTERNS:
        if pattern.search(scan):
            found.append(tag)
    return found


def redact_sensitive_text(text: str) -> tuple[str, list[str]]:
    """Redact structural secrets & PII spans in outbound evidence text.

    Returns `(redacted_text, matched_tags)` while preserving surrounding semantic context.
    Unicode Format (`Cf`) characters inserted inside secrets cannot evade redaction, while
    unrelated `Cf` characters (such as ZWJ emoji sequences in normal prose) stay intact.
    """
    if not text:
        return text, []
    cf_chars = _extract_cf_chars(text)
    if not cf_chars:
        out = text
        matched: list[str] = []
        for tag, pattern in OUTBOUND_SENSITIVE_PATTERNS:
            new_out, count = pattern.subn(f"[REDACTED:{tag}]", out)
            if count:
                matched.append(tag)
                out = new_out
        return out, matched

    cf_set = set(cf_chars)
    cur_text = text
    cur_stripped = text.translate(str.maketrans("", "", "".join(cf_chars)))
    orig_indices: list[int] | None = None
    matched = []

    for tag, pattern in OUTBOUND_SENSITIVE_PATTERNS:
        if orig_indices is None and len(cur_stripped) == len(cur_text):
            new_out, count = pattern.subn(f"[REDACTED:{tag}]", cur_text)
            if count:
                matched.append(tag)
                cur_text = new_out
                cur_stripped = new_out
            continue

        spans = [(m.start(), m.end()) for m in pattern.finditer(cur_stripped)]
        if not spans:
            continue

        if orig_indices is None:
            orig_indices = [i for i, ch in enumerate(cur_text) if ch not in cf_set]

        repl = f"[REDACTED:{tag}]"
        repl_len = len(repl)
        matched.append(tag)

        new_text_parts: list[str] = []
        new_stripped_parts: list[str] = []
        new_orig_indices: list[int] = []
        prev_o = 0
        prev_s = 0
        new_text_pos = 0

        for s_start, s_end in spans:
            if s_end <= s_start:
                continue
            o_start = orig_indices[s_start]
            o_end = orig_indices[s_end - 1] + 1

            if o_start > prev_o:
                new_text_parts.append(cur_text[prev_o:o_start])
            if s_start > prev_s:
                new_stripped_parts.append(cur_stripped[prev_s:s_start])
                shift = new_text_pos - prev_o
                new_orig_indices.extend(idx + shift for idx in orig_indices[prev_s:s_start])
            new_text_pos += o_start - prev_o

            new_text_parts.append(repl)
            new_stripped_parts.append(repl)
            new_orig_indices.extend(range(new_text_pos, new_text_pos + repl_len))
            new_text_pos += repl_len

            prev_o = o_end
            prev_s = s_end

        if prev_o < len(cur_text):
            new_text_parts.append(cur_text[prev_o:])
        if prev_s < len(cur_stripped):
            new_stripped_parts.append(cur_stripped[prev_s:])
            shift = new_text_pos - prev_o
            new_orig_indices.extend(idx + shift for idx in orig_indices[prev_s:])

        cur_text = "".join(new_text_parts)
        cur_stripped = "".join(new_stripped_parts)
        orig_indices = None if len(cur_stripped) == len(cur_text) else new_orig_indices

    return cur_text, matched


_AGENT_ID = re.compile(r"(?:ev|ep|mem|dec)_[0-7][0-9A-HJKMNP-TV-Z]{25}")
_AGENT_SHA256 = re.compile(r"[a-fA-F0-9]{64}")
_AGENT_SECRET_FIELDS = frozenset({
    "password", "passwd", "api_key", "apikey", "private_key", "client_secret",
    "authorization", "proxy_authorization", "access_token", "refresh_token", "id_token",
})


def is_outbound_identifier(key: str, value: str) -> bool:
    """Exempt typed internal references only. Connector-provided IDs can contain PII."""
    if key in {"sha256", "content_hash", "source_hash", "body_blob_sha256", "content_sha256", "stamp"}:
        return _AGENT_SHA256.fullmatch(value) is not None
    if key in {"id", "raw_id", "evidence_id", "episode_id", "decision_id", "memory_id", "evidence_ids",
               "raw_ids", "episode_ids", "decision_ids", "memory_ids", "src_id", "dst_id"}:
        return _AGENT_ID.fullmatch(value) is not None
    return False


def redact_agent_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Build a clean copy for an ordinary Agent response, including unknown connector fields.

    Redact map keys as well as values. Avoid mutating cached context packs and owner views.
    Vault-authorized responses have a separate, explicitly tiered contract.
    """
    tags: dict[str, None] = {}

    def scrub(text: str) -> str:
        cleaned, found = redact_sensitive_text(text)
        tags.update(dict.fromkeys(found))
        return cleaned

    def visit(obj: Any, field: str = "") -> Any:
        if isinstance(obj, str):
            return obj if is_outbound_identifier(field, obj) else scrub(obj)
        if type(obj) is int and 13_000_000_000 <= obj < 20_000_000_000:
            return scrub(str(obj))
        if isinstance(obj, (list, tuple)):
            return [visit(item, field) for item in obj]
        if not isinstance(obj, dict):
            return obj
        result: dict[str, Any] = {}
        for key, val in agent_voice_record(obj).items():
            name = str(key)
            if name in {"raw_asr_transcript", "original_apple_transcript"}:
                # The pre-correction machine transcript remains available to
                # the owner. Agents should quote only the current transcript.
                continue
            safe = scrub(name)
            if safe in result:
                base = safe
                index = 2
                while safe in result:
                    safe = f"{base}#{index}"
                    index += 1
            if name.casefold().replace("-", "_") in _AGENT_SECRET_FIELDS and val:
                result[safe] = "[REDACTED:credential]"
                tags["credential"] = None
            else:
                result[safe] = visit(val, name)
        return result

    result = visit(payload)
    if tags:
        previous = result.get("outbound_redacted_tags")
        known = [tag for tag in previous if isinstance(tag, str)] if isinstance(previous, list) else []
        result["outbound_redacted_tags"] = list(dict.fromkeys([*known, *tags]))
    return result


# Keep this contract aligned with the browser sanitizer. Compare decoded
# components, but never reinterpret an encoded slash in a stored route.
_CREDENTIAL_SEGMENT = re.compile(
    r"(?:(?:(?:access|refresh|private|id|auth)[-_]?)?token|api[-_]?key|"
    r"(?:client[-_]?)?secret|signature|(?:reset[-_]?)?password|password[-_]?reset|passwd)",
    re.I,
)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?:^|[?#&;/])(?:[\w-]*token|api[-_]?key|password|passwd|(?:client[-_]?)?secret|"
    r"signature|auth|session(?:[-_]?id)?)=", re.I,
)
_INLINE_URL = re.compile(r"""https?://[^\s<>"'\x60)]+""", re.I)


def sanitize_url_path(path: str) -> str:
    private_next = False
    safe = []
    for segment in path.split("/"):
        if not segment:
            safe.append("")
            continue
        decoded = unquote(unquote(segment)) if "%" in segment else segment
        parts = decoded.replace("\\", "/").split("/")
        private = (
            private_next or detect_secrets(decoded) or _CREDENTIAL_ASSIGNMENT.search(decoded)
            or any(_CREDENTIAL_SEGMENT.fullmatch(part) for part in parts[:-1])
        )
        safe.append("[REDACTED]" if private else segment)
        private_next = bool(_CREDENTIAL_SEGMENT.fullmatch(parts[-1]))
    return "/".join(safe)


def sensitive_url_param(key: str, value: str, *, tracking: bool = False) -> bool:
    name = re.sub(r"^(?:amp;)+", "", unquote(key).strip(), flags=re.I)
    plain = name.lower()
    camel = re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower()
    decoded = unquote(value)
    return bool(
        (tracking and (plain in TRACKING_PARAMS or plain.startswith("utm_")))
        or any(k in SENSITIVE_QUERY_KEYS or k in EXTRA_SENSITIVE_URL_QUERY_KEYS
               or SENSITIVE_URL_KEY_RE.search(k) for k in (plain, camel))
        or _CREDENTIAL_SEGMENT.fullmatch(name) or detect_secrets(name)
        or re.search(r"://[^/\s]+@", decoded) or sanitize_url_path(decoded) != decoded
    )


def scrub_inline_urls(text: str) -> str:
    """Preserve benign article URLs. Strip credentials even in titles or Markdown."""
    def clean(match: re.Match[str]) -> str:
        url = match.group()
        try:
            parts = urlsplit(url)
            if not parts.hostname:
                return "[REDACTED]"
            _ = parts.port
        except ValueError:
            return "[REDACTED]"
        path = sanitize_url_path(parts.path)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        query = [(k, v) for k, v in pairs if not sensitive_url_param(k, v, tracking=True)]
        fragment = unquote(parts.fragment)
        unsafe = any(c in fragment for c in "?=&") or sanitize_url_path(fragment) != fragment
        return urlunsplit((
            parts.scheme, parts.netloc.rsplit("@", 1)[-1], path,
            parts.query if len(query) == len(pairs) else urlencode(query),
            "" if unsafe else parts.fragment,
        ))
    return _INLINE_URL.sub(clean, text) if "://" in text else text


def canonicalize_url(raw_url: str) -> str:
    """Normalize URL for deterministic Promnesia-style matching and strip secret/tracking params."""
    raw_url = raw_url.strip().rstrip(".,;:!?)'\"`")
    try:
        parts = urlsplit(raw_url)
        port = parts.port
    except ValueError:
        return "" if raw_url.lower().startswith(("http://", "https://")) else raw_url
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return raw_url

    host = parts.hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    host = f"[{host}]" if ":" in host else host
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"

    path = re.sub(r"/{2,}", "/", sanitize_url_path(parts.path or "/"))
    if path != "/" and path.endswith("/"):
        path = path[:-1]

    cleaned_query: list[tuple[str, str]] = []
    for k, v in parse_qsl(parts.query, keep_blank_values=False):
        if sensitive_url_param(k, v, tracking=True):
            continue
        cleaned_query.append((k, v))
    cleaned_query.sort()
    query = urlencode(cleaned_query)

    return urlunsplit(("https", netloc, path, query, ""))


def sanitize_http_url(raw_url: str) -> str:
    """Use the same privacy policy before capture, indexing and retrieval."""
    return canonicalize_url(raw_url) if raw_url.strip().lower().startswith(("http://", "https://")) else raw_url


def sanitize_browser_source_id(value: str) -> str:
    """Keep a legacy extension's session/clip key, never an OAuth fragment."""
    if not value.strip().lower().startswith(("http://", "https://")):
        return value
    url, _, suffix = value.partition("#")
    clean = sanitize_http_url(url)
    if re.fullmatch(r"[A-Za-z0-9_-]+(?:#(?:ex|clip|pin)-[A-Za-z0-9_-]+)?", suffix) and not detect_secrets(suffix):
        return f"{clean}#{suffix}"
    return clean


def sanitize_raw_event_urls(ev: RawEventIn) -> RawEventIn:
    """Strip sensitive query params/userinfo/fragments from HTTP(S) URLs across content, context & provenance."""
    content = dict(ev.content)
    changed_content = False
    for key in ("url", "url_norm", "source_url"):
        val = content.get(key)
        if isinstance(val, str) and val.strip().lower().startswith(("http://", "https://")):
            cleaned = sanitize_http_url(val)
            if cleaned != val:
                content[key] = cleaned
                changed_content = True
    if (
        isinstance(content.get("url"), str)
        and content["url"].strip().lower().startswith(("http://", "https://"))
        and not content.get("url_norm")
    ):
        content["url_norm"] = sanitize_http_url(content["url"])
        changed_content = True

    context = dict(ev.context)
    changed_context = False
    for key in ("url", "url_norm", "source_url", "markdown_source_url"):
        ctx_url = context.get(key)
        if isinstance(ctx_url, str) and ctx_url.strip().lower().startswith(("http://", "https://")):
            cleaned_ctx = sanitize_http_url(ctx_url)
            if cleaned_ctx != ctx_url:
                context[key] = cleaned_ctx
                changed_context = True

    provenance = ev.provenance
    if ev.source == "browser" and provenance.connector == "browser-mv3":
        source_id = sanitize_browser_source_id(provenance.source_id)
        if source_id != provenance.source_id:
            provenance = provenance.model_copy(update={"source_id": source_id})
        parent = context.get("parent_source_id")
        if isinstance(parent, str) and (clean_parent := sanitize_browser_source_id(parent)) != parent:
            context["parent_source_id"] = clean_parent
            changed_context = True
    if (
        isinstance(provenance.locator, str)
        and provenance.locator.strip().lower().startswith(("http://", "https://"))
    ):
        cleaned_loc = sanitize_http_url(provenance.locator)
        if cleaned_loc != provenance.locator:
            provenance = provenance.model_copy(update={"locator": cleaned_loc})

    if not changed_content and not changed_context and provenance is ev.provenance:
        return ev
    return ev.model_copy(update={"content": content, "context": context, "provenance": provenance})


def _extract_event_url(event: dict[str, Any]) -> str | None:
    content = event.get("content") or {}
    context = event.get("context") or {}
    for candidate in (
        content.get("url_norm"),
        content.get("url"),
        context.get("url_norm"),
        context.get("url"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def extract_domain(event: dict[str, Any]) -> str | None:
    url = _extract_event_url(event)
    if url:
        try:
            host = urlsplit(url).hostname
            if host:
                return host.lower().rstrip(".")
        except ValueError:
            pass
    ctx_domain = (event.get("context") or {}).get("domain")
    if isinstance(ctx_domain, str) and ctx_domain.strip():
        return ctx_domain.strip().lower().rstrip(".")
    return None


def _is_sensitive_url_or_domain(event: dict[str, Any], domain: str | None) -> bool:
    if not domain:
        return False
    if any(domain == d or domain.endswith("." + d) for d in SENSITIVE_DOMAINS):
        return True
    url = _extract_event_url(event)
    if url:
        try:
            path = (urlsplit(url).path or "/").lower()
        except ValueError:
            path = "/"
        for dom, prefix in SENSITIVE_DOMAIN_PATHS:
            if (domain == dom or domain.endswith("." + dom)) and (
                path == prefix or path.startswith(prefix + "/")
            ):
                return True
    return False


def _is_hard_sensitive_window_event(event: dict[str, Any]) -> bool:
    """Hub-side defense-in-depth guard for password managers & incognito window focus events."""
    if str(event.get("source") or "").split(".")[0].lower() != "window":
        return False
    ctx = event.get("context") or {}
    content = event.get("content") or {}
    app_low = f"{ctx.get('app_name') or ''} {ctx.get('app_bundle') or ''}".lower()
    if any(tok in app_low for tok in _HARD_SENSITIVE_WINDOW_APP_TOKENS):
        return True
    title_low = f"{ctx.get('window_title') or ''} {content.get('title') or ''}".lower()
    return any(tok in title_low for tok in _HARD_PRIVATE_WINDOW_TITLE_TOKENS)


def _collect_event_secret_strings(obj: Any, out: list[str], *, max_depth: int = 8) -> None:
    """Recursively collect scannable string leaves & `key: value` pairs from `content`/`context`."""
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        cur, depth = stack.pop()
        if cur is None or depth > max_depth:
            continue
        if isinstance(cur, str):
            if cur:
                out.append(cur)
        elif isinstance(cur, dict):
            for k, v in cur.items():
                ks = k if isinstance(k, str) else ""
                if isinstance(v, str):
                    if ks and v:
                        out.append(f"{ks}: {v}")
                    elif v:
                        out.append(v)
                    elif ks:
                        out.append(ks)
                else:
                    if ks:
                        out.append(ks)
                    if v is not None and depth < max_depth:
                        stack.append((v, depth + 1))
        elif isinstance(cur, (list, tuple)):
            for item in cur:
                if isinstance(item, str):
                    if item:
                        out.append(item)
                elif item is not None and depth < max_depth:
                    stack.append((item, depth + 1))


def resolve_privacy_tier(
    event: dict[str, Any],
    rules: list[dict[str, Any]],
) -> tuple[PrivacyTier, list[str]]:
    """Determine effective privacy tier and detected pii_tags for an incoming event."""
    privacy = event.get("privacy") or {}
    existing_tags = list(dict.fromkeys(privacy.get("pii_tags") or []))
    content = event.get("content") or {}
    context = event.get("context") or {}
    text_parts: list[str] = []
    _collect_event_secret_strings(content, text_parts)
    _collect_event_secret_strings(context, text_parts)
    combined_text = "\n".join(text_parts)

    secret_tags = detect_secrets(combined_text)
    all_tags = list(dict.fromkeys(existing_tags + secret_tags))

    observation = event.get("source") == "browser" and event.get("kind") in PRIVATE_BROWSER_KINDS
    if observation:
        connector = (event.get("provenance") or {}).get("connector") or ""
        bookmark = event["kind"] in {"bookmark_change", "bookmark_reconcile"}
        known_origin = (
            connector.startswith("read-for-agent/") and connector.endswith("-bookmarks")
            if bookmark else connector == "browser-mv3" and context.get("capture_method") == "mv3"
        )
        if (not known_origin or privacy.get("device_bound") is not True or privacy.get("locked") is not True
                or privacy.get("tier") not in ("shareable", "redacted")):
            return "local_only", all_tags
        if {"user_local_only_domain", "sensitive_domain", "sensitive_app"}.intersection(existing_tags):
            return "local_only", all_tags

    # Hard firewall: detected raw credentials are ALWAYS locked to local_only
    if any(tag.casefold() in HARD_SECRET_PII_TAGS for tag in all_tags):
        return "local_only", all_tags

    # Hard defense-in-depth firewall for password manager or incognito/private window events
    if _is_hard_sensitive_window_event(event):
        return "local_only", list(dict.fromkeys(all_tags + ["sensitive_app"]))

    # Sensitive domains / dashboard paths default to local_only unless explicitly overridden as redacted
    domain = extract_domain(event)
    if _is_sensitive_url_or_domain(event, domain) and (observation or privacy.get("tier") != "redacted"):
        return "local_only", list(dict.fromkeys(all_tags + ["sensitive_domain"]))

    explicit = privacy.get("tier")
    is_locked = privacy_is_locked(privacy)

    source = str(event.get("source") or "")
    source_root = source.split(".")[0]
    connector = str((event.get("provenance") or {}).get("connector") or "")
    project = str(event.get("project") or context.get("project") or "")

    def _match_rules(rule_list: list[dict[str, Any]], *, host: str | None = domain) -> PrivacyTier | None:
        for rule in rule_list:
            scope = rule.get("scope")
            val = str(rule.get("match_value") or "").lower()
            tier = rule.get("default_tier")
            if tier not in ("local_only", "redacted", "shareable"):
                continue
            if scope == "domain" and host and (host == val or host.endswith("." + val)):
                return tier
            if scope == "project" and project and project.lower() == val:
                return tier
            if scope == "connector" and connector and connector.lower() == val:
                return tier
            if scope == "source" and (source.lower() == val or source_root.lower() == val):
                return tier
        return None

    sorted_rules = sorted(rules, key=lambda r: (int(r.get("priority", 100)), str(r.get("id", ""))))
    # Explicit user-configured high-priority overrides (priority < 100) govern ingest BEFORE
    # boilerplate plugin `privacy.tier` so plugin-level UI switches act as single source of truth.
    high_priority_rules = [r for r in sorted_rules if int(r.get("priority", 100)) < 100]
    hp_tier = _match_rules(high_priority_rules)
    hosts = [domain]
    if observation:
        # A link can lead from a restricted origin to an ordinary destination.
        # Apply the stricter boundary without attaching any sibling page data.
        for secondary in (content.get("source_url"), context.get("item_url")):
            if not secondary:
                continue
            linked = {"content": {"url": secondary}}
            linked_domain = extract_domain(linked)
            if not linked_domain or _is_sensitive_url_or_domain(linked, linked_domain):
                return "local_only", list(dict.fromkeys(all_tags + ["sensitive_domain"]))
            hosts.append(linked_domain)
    if source in {"browser", "window"}:
        # An opt-in to capture is not permission to bypass a narrower
        # exclusion. Check all scopes even for a locked device grant.
        limits = [
            tier for rule in sorted_rules if rule.get("default_tier") in ("local_only", "redacted")
            for host in hosts if (tier := _match_rules([rule], host=host))
        ]
        if limits:
            if explicit in ("local_only", "redacted", "shareable"):
                limits.append(explicit)
            hp_tier = strictest_tier(limits)
    if is_locked:
        # A source rule may restrict an item further but never broaden its individual grant.
        limit = explicit if explicit in ("local_only", "redacted", "shareable") else "local_only"
        return strictest_tier([limit, hp_tier]) if hp_tier else limit, all_tags
    if hp_tier is not None:
        return hp_tier, all_tags

    # Explicit tier provided on the event takes precedence over default-priority (>=100) channel policies
    if explicit in ("local_only", "redacted", "shareable"):
        return explicit, all_tags

    # Otherwise evaluate remaining rules (priority >= 100, including seeded channel defaults)
    default_rules = [r for r in sorted_rules if int(r.get("priority", 100)) >= 100]
    def_tier = _match_rules(default_rules)
    if def_tier is not None:
        return def_tier, all_tags

    # Shift-left single-layer gate (REC-319): approved non-sensitive browser/window captures
    # that passed all secret, sensitive-domain, sensitive-app, and private-kind checks above
    # default cleanly to shareable; unknown/unconfigured external sources still fail closed.
    if source_root.lower() in SHIFT_LEFT_DEFAULT_SHAREABLE_SOURCES:
        return "shareable", all_tags

    return "local_only", all_tags
