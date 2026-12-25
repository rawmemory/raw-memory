/**
 * Cryptographic, OAuth PKCE, SSRF, and Hard Cloud Privacy Wall helpers.
 * Zero external dependencies — Web Crypto API only.
 */

const enc = new TextEncoder();

export const SUPPORTED_SCOPES = ["memories:read", "knowledge:read", "memories:write"];
export const DEFAULT_SCOPES = ["memories:read", "knowledge:read"];

const SECRET_PATTERNS = [
  /\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9_-]{12,}\b/i,
  /\bsk-[A-Za-z0-9_-]{16,}\b/,
  /\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b/,
  /\bgithub_pat_[A-Za-z0-9_]{22,}\b/,
  /\b(?:AKIA|ASIA|AIDA|AROA)[0-9A-Z]{16}\b/,
  /\blin_api_[A-Za-z0-9]{20,}\b/,
  /\bsbp_[A-Za-z0-9_-]{20,}\b/,
  /\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{16,}\b/,
  /\bxox[baprs]-[A-Za-z0-9-]{12,}\b/i,
  /\bAIza[0-9A-Za-z_-]{20,}\b/,
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/,
  /\b(?:password|passwd|passphrase|secret[\s_-]*key|api[\s_-]*key|access[\s_-]*token|cvv|cvc)\s*[:=]\s*\S+/i,
];

const CARD_CANDIDATE_RE = /(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)/g;

function passesLuhn(digits) {
  if (digits.length < 13 || digits.length > 19) return false;
  let sum = 0;
  let doubleDigit = false;
  for (let i = digits.length - 1; i >= 0; i -= 1) {
    let d = digits.charCodeAt(i) - 48;
    if (d < 0 || d > 9) return false;
    if (doubleDigit) {
      d *= 2;
      if (d > 9) d -= 9;
    }
    sum += d;
    doubleDigit = !doubleDigit;
  }
  return sum % 10 === 0;
}

function isPlausiblePaymentCard(digits) {
  const len = digits.length;
  const matchesNetwork =
    (/^4/.test(digits) && (len === 13 || len === 16 || len === 19)) ||
    (/^(?:5[1-5]|222[1-9]|22[3-9]\d|2[3-6]\d{2}|27[01]\d|2720)/.test(digits) && len === 16) ||
    (/^3[47]/.test(digits) && len === 15) ||
    (/^(?:6011|64[4-9]|65|62)/.test(digits) && len >= 16 && len <= 19) ||
    (/^(?:352[89]|35[3-8]\d)/.test(digits) && len >= 16 && len <= 19) ||
    (/^(?:30[0-5]|36|38|39)/.test(digits) && len >= 14 && len <= 19) ||
    (/^(?:50|5[6-9]|6)/.test(digits) && len >= 14 && len <= 19);
  return matchesNetwork && passesLuhn(digits);
}

const LOCAL_HOME_PATH_RE = /\/(?:Users|home)\/[A-Za-z0-9._-]+(?=\/|$)/g;
const WIN_HOME_PATH_RE = /[A-Za-z]:\\Users\\[A-Za-z0-9._-]+(?=\\|$)/g;

export function randomToken(bytes = 32) {
  const buf = new Uint8Array(bytes);
  crypto.getRandomValues(buf);
  return base64UrlEncode(buf);
}

export function randomId(prefix) {
  return `${prefix}_${randomToken(12)}`;
}

export function base64UrlEncode(bytes) {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function base64UrlDecode(str) {
  const padded = str.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (str.length % 4)) % 4);
  const binary = atob(padded);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

export async function sha256Hex(text) {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(String(text))));
  return [...digest].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function sha256Base64Url(text) {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(String(text))));
  return base64UrlEncode(digest);
}

export function timingSafeEqual(a, b) {
  const sa = String(a ?? "");
  const sb = String(b ?? "");
  const maxLen = Math.max(sa.length, sb.length);
  let diff = sa.length ^ sb.length;
  for (let i = 0; i < maxLen; i += 1) {
    diff |= (sa.charCodeAt(i) || 0) ^ (sb.charCodeAt(i) || 0);
  }
  return diff === 0;
}

export async function hashPassword(password) {
  const salt = new Uint8Array(16);
  crypto.getRandomValues(salt);
  const key = await crypto.subtle.importKey("raw", enc.encode(password), "PBKDF2", false, [
    "deriveBits",
  ]);
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", hash: "SHA-256", salt, iterations: 100000 },
    key,
    256,
  );
  return `pbkdf2_sha256$100000$${base64UrlEncode(salt)}$${base64UrlEncode(new Uint8Array(bits))}`;
}

export async function verifyPassword(password, stored) {
  if (!stored || typeof stored !== "string") return false;
  const parts = stored.split("$");
  if (parts.length !== 4 || parts[0] !== "pbkdf2_sha256") return false;
  const iterations = Number(parts[1]);
  if (!Number.isInteger(iterations) || iterations < 10000 || iterations > 600000) return false;
  const salt = base64UrlDecode(parts[2]);
  const expected = parts[3];
  const key = await crypto.subtle.importKey("raw", enc.encode(String(password)), "PBKDF2", false, [
    "deriveBits",
  ]);
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", hash: "SHA-256", salt, iterations },
    key,
    256,
  );
  return timingSafeEqual(base64UrlEncode(new Uint8Array(bits)), expected);
}

export async function verifyPkceS256(codeVerifier, codeChallenge) {
  if (!codeVerifier || !codeChallenge) return false;
  if (!/^[A-Za-z0-9._~-]{43,128}$/.test(codeVerifier)) return false;
  const derived = await sha256Base64Url(codeVerifier);
  return timingSafeEqual(derived, codeChallenge);
}

export function normalizeScopes(rawScope) {
  const requested = String(rawScope || "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (requested.length === 0) return [...DEFAULT_SCOPES];
  const valid = requested.filter((s) => SUPPORTED_SCOPES.includes(s));
  return [...new Set(valid.length > 0 ? valid : DEFAULT_SCOPES)];
}

export function normalizeResource(url) {
  const raw = String(url || "").trim();
  if (!raw) return "";
  try {
    const parsed = new URL(raw);
    const pathname = parsed.pathname.replace(/\/+$/, "");
    return `${parsed.protocol.toLowerCase()}//${parsed.host.toLowerCase()}${pathname}`;
  } catch {
    return raw.replace(/\/+$/, "");
  }
}

export function isAllowedResource(resource, origin) {
  const normRes = normalizeResource(resource);
  const normOrigin = normalizeResource(origin);
  if (!normRes) return true;
  return normRes === normOrigin || normRes === `${normOrigin}/mcp`;
}

export function isValidRedirectUri(uri) {
  if (typeof uri !== "string" || !uri.trim() || uri.length > 2048) return false;
  try {
    const parsed = new URL(uri.trim());
    if (parsed.hash || parsed.username || parsed.password) return false;
    const host = parsed.hostname.toLowerCase().replace(/\.+$/, "");
    if (parsed.protocol === "https:") return Boolean(host);
    if (parsed.protocol === "http:") {
      return host === "localhost" || host === "127.0.0.1";
    }
    return false;
  } catch {
    return false;
  }
}

export function isSafePublicHttpsUrl(rawUrl, selfOrigin = "") {
  if (typeof rawUrl !== "string" || !rawUrl.trim() || rawUrl.length > 2048) return false;
  let parsed;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    return false;
  }
  if (parsed.protocol !== "https:") return false;
  if (parsed.username || parsed.password || parsed.hash) return false;
  const host = parsed.hostname.toLowerCase().replace(/^\[|\]$/g, "").replace(/\.+$/, "");
  if (!host || !host.includes(".")) return false;
  if (
    host === "localhost" ||
    host.endsWith(".localhost") ||
    host.endsWith(".local") ||
    host.endsWith(".internal") ||
    host.endsWith(".home.arpa")
  ) {
    return false;
  }
  // Reject IPv4, integer-IP, and IPv6 literals to prevent private-range SSRF.
  if (/^\d+\.\d+\.\d+\.\d+$/.test(host) || /^\d+$/.test(host) || host.includes(":")) {
    return false;
  }
  if (selfOrigin) {
    try {
      const selfHost = new URL(selfOrigin).hostname.toLowerCase().replace(/\.+$/, "");
      if (host === selfHost) return false;
    } catch {
      // ignore invalid selfOrigin
    }
  }
  return true;
}

export async function readBoundedText(response, maxBytes) {
  const lenHeader = response.headers.get("content-length");
  if (lenHeader && Number(lenHeader) > maxBytes) {
    throw new Error("Response exceeds maximum allowed byte size.");
  }
  if (!response.body) return "";
  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => {});
      throw new Error("Response exceeds maximum allowed byte size.");
    }
    chunks.push(value);
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return new TextDecoder().decode(merged);
}

export function containsSensitiveSecret(text) {
  const str = String(text || "");
  if (SECRET_PATTERNS.some((re) => re.test(str))) return true;
  CARD_CANDIDATE_RE.lastIndex = 0;
  let match;
  while ((match = CARD_CANDIDATE_RE.exec(str)) !== null) {
    const digits = match[0].replace(/[ -]/g, "");
    if (isPlausiblePaymentCard(digits)) return true;
  }
  return false;
}

export function scrubOutboundText(text) {
  return String(text || "")
    .replace(LOCAL_HOME_PATH_RE, "/Users/<redacted>")
    .replace(WIN_HOME_PATH_RE, "C:\\Users\\<redacted>");
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function parseCookies(cookieHeader) {
  const out = {};
  for (const part of String(cookieHeader || "").split(";")) {
    const idx = part.indexOf("=");
    if (idx <= 0) continue;
    const k = part.slice(0, idx).trim();
    const v = part.slice(idx + 1).trim();
    if (!k) continue;
    try {
      out[k] = decodeURIComponent(v);
    } catch {
      out[k] = v;
    }
  }
  return out;
}

export function isSameOriginPost(request, origin) {
  const secFetchSite = (request.headers.get("sec-fetch-site") || "").toLowerCase();
  if (secFetchSite && !["same-origin", "none"].includes(secFetchSite)) {
    return false;
  }
  const reqOrigin = request.headers.get("origin");
  if (reqOrigin) {
    return normalizeResource(reqOrigin) === normalizeResource(origin);
  }
  const referer = request.headers.get("referer");
  if (referer) {
    try {
      return normalizeResource(new URL(referer).origin) === normalizeResource(origin);
    } catch {
      return false;
    }
  }
  return true;
}
