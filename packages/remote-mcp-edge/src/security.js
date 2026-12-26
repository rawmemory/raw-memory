/**
 * Cryptographic, OAuth PKCE, SSRF, and Hard Cloud Privacy Wall helpers.
 * Zero external dependencies — Web Crypto API only.
 */

const enc = new TextEncoder();

export const SUPPORTED_SCOPES = ["memories:read", "knowledge:read", "memories:write"];
export const DEFAULT_SCOPES = ["memories:read", "knowledge:read"];

const REDACTED_SECRET = "[REDACTED_SECRET]";

const SECRET_PATTERNS = [
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----/i,
  /(?<![A-Za-z0-9])(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9_-]{12,}/i,
  /(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}/,
  /(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}/,
  /(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{22,}/,
  /(?<![A-Za-z0-9])(?:AKIA|ASIA|AIDA|AROA)[0-9A-Z]{16}(?![A-Za-z0-9])/,
  /(?<![A-Za-z0-9])lin_api_[A-Za-z0-9]{20,}/,
  /(?<![A-Za-z0-9])sbp_[A-Za-z0-9_-]{20,}/,
  /(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{16,}/,
  /(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{12,}/i,
  /(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{20,}/,
  /\bauthorization["']?\s*[:=]\s*["']?(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}["']?/i,
  /\b(?:password|passwd|passphrase|secret[\s_-]*key|api[\s_-]*key|access[\s_-]*token|refresh[\s_-]*token|auth[\s_-]*token|client[\s_-]*secret|private[\s_-]*key|cvv|cvc)["']?\s*[:=]\s*(?:"[^"\n]+"|'[^'\n]+'|\S+)/i,
];

const PEM_BLOCK_REDACT_RE =
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|$)/gi;

const SECRET_REDACT_PATTERNS = [
  PEM_BLOCK_REDACT_RE,
  ...SECRET_PATTERNS.slice(1).map(
    (re) => new RegExp(re.source, re.flags.includes("g") ? re.flags : `${re.flags}g`),
  ),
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

export async function timingSafeEqual(a, b) {
  const [digestA, digestB] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(String(a ?? ""))),
    crypto.subtle.digest("SHA-256", enc.encode(String(b ?? ""))),
  ]);
  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(digestA, digestB);
  }
  const bytesA = new Uint8Array(digestA);
  const bytesB = new Uint8Array(digestB);
  let diff = 0;
  for (let i = 0; i < bytesA.length; i += 1) {
    diff |= bytesA[i] ^ bytesB[i];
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
  return await timingSafeEqual(base64UrlEncode(new Uint8Array(bits)), expected);
}

export async function verifyPkceS256(codeVerifier, codeChallenge) {
  if (!codeVerifier || !codeChallenge) return false;
  if (!/^[A-Za-z0-9._~-]{43,128}$/.test(codeVerifier)) return false;
  const derived = await sha256Base64Url(codeVerifier);
  return await timingSafeEqual(derived, codeChallenge);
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

export class PayloadTooLargeError extends Error {
  constructor(maxBytes) {
    super(`Payload exceeds maximum allowed byte size (${maxBytes} bytes).`);
    this.name = "PayloadTooLargeError";
    this.maxBytes = maxBytes;
  }
}

export async function readBoundedBytes(message, maxBytes) {
  const lenHeader = message?.headers?.get("content-length");
  if (lenHeader !== null && lenHeader !== undefined && lenHeader !== "") {
    const declaredLen = Number(lenHeader.trim());
    if (Number.isFinite(declaredLen) && declaredLen > maxBytes) {
      if (message.body) {
        await message.body.cancel().catch(() => {});
      }
      throw new PayloadTooLargeError(maxBytes);
    }
  }
  if (!message?.body) return new Uint8Array(0);
  const reader = message.body.getReader();
  const chunks = [];
  let total = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    const chunk = value instanceof Uint8Array ? value : new Uint8Array(value);
    total += chunk.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => {});
      throw new PayloadTooLargeError(maxBytes);
    }
    chunks.push(chunk);
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return merged;
}

export async function readBoundedText(response, maxBytes) {
  const bytes = await readBoundedBytes(response, maxBytes);
  return new TextDecoder().decode(bytes);
}

export async function readBoundedJson(message, maxBytes) {
  const text = await readBoundedText(message, maxBytes);
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

export async function readBoundedFormData(request, maxBytes) {
  const bytes = await readBoundedBytes(request, maxBytes);
  const contentType = request.headers.get("content-type");
  if (!contentType) return null;
  try {
    return await new Response(bytes, { headers: { "content-type": contentType } }).formData();
  } catch {
    return null;
  }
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

export function redactSensitiveSecrets(text) {
  let out = String(text ?? "");
  if (!out) return "";
  for (const re of SECRET_REDACT_PATTERNS) {
    re.lastIndex = 0;
    out = out.replace(re, REDACTED_SECRET);
  }
  CARD_CANDIDATE_RE.lastIndex = 0;
  out = out.replace(CARD_CANDIDATE_RE, (match) => {
    const digits = match.replace(/[ -]/g, "");
    return isPlausiblePaymentCard(digits) ? REDACTED_SECRET : match;
  });
  return out;
}

export function scrubOutboundText(text) {
  const pathScrubbed = String(text ?? "")
    .replace(LOCAL_HOME_PATH_RE, "/Users/<redacted>")
    .replace(WIN_HOME_PATH_RE, "C:\\Users\\<redacted>");
  return redactSensitiveSecrets(pathScrubbed);
}

export function scrubOutboundValue(value, stack = new WeakSet()) {
  if (typeof value === "string") return scrubOutboundText(value);
  if (value === null || value === undefined || typeof value !== "object") return value;
  if (stack.has(value)) return null;
  stack.add(value);
  try {
    if (Array.isArray(value)) {
      return value.map((item) => scrubOutboundValue(item, stack));
    }
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      out[scrubOutboundText(k)] = scrubOutboundValue(v, stack);
    }
    return out;
  } finally {
    stack.delete(value);
  }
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
