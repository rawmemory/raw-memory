import { McpAuthStore } from "./auth_do.js";
import { handleMcpRpcMessage, SERVER_INFO } from "./mcp.js";
import { renderAccountPage, renderAuthorizePage, renderLandingPage } from "./pages.js";
import {
  isAllowedResource,
  isSameOriginPost,
  isSafePublicHttpsUrl,
  isValidRedirectUri,
  normalizeResource,
  normalizeScopes,
  parseCookies,
  PayloadTooLargeError,
  randomToken,
  readBoundedFormData,
  readBoundedJson,
  readBoundedText,
  sha256Hex,
  SUPPORTED_SCOPES,
  timingSafeEqual,
} from "./security.js";
import { McpWorkspaceStore } from "./workspace_do.js";

export { McpAuthStore, McpWorkspaceStore };

const SESSION_COOKIE = "rm_mcp_session";
const CSRF_COOKIE = "rm_mcp_csrf";
const CIMD_MAX_BYTES = 64 * 1024;
const AUTH_BODY_MAX_BYTES = 64 * 1024;
const MCP_BODY_MAX_BYTES = 256 * 1024;
const TOKEN_WINDOW_MS = 5 * 60 * 1000;
const TOKEN_MAX_PER_IP = 30;
const TOKEN_MAX_PER_CLIENT = 30;
const MCP_WINDOW_MS = 60 * 1000;
const MCP_MAX_PER_IP = 120;
const MCP_MAX_PER_CLIENT = 60;
const MCP_AUTH_FAIL_WINDOW_MS = 5 * 60 * 1000;
const MCP_AUTH_FAIL_MAX_PER_IP = 20;
const ALLOWED_CONSENT_ACTIONS = new Set([
  "approve",
  "deny",
  "signin_and_approve",
  "signup_and_approve",
]);

function getOrigin(request, env) {
  if (env && env.PUBLIC_ORIGIN) return String(env.PUBLIC_ORIGIN).replace(/\/+$/, "");
  const u = new URL(request.url);
  return `${u.protocol}//${u.host}`;
}

function corsHeaders(extra = {}) {
  return {
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET, POST, DELETE, OPTIONS",
    "access-control-allow-headers":
      "Authorization, Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version",
    "access-control-expose-headers": "Mcp-Session-Id, WWW-Authenticate",
    ...extra,
  };
}

function jsonResp(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: corsHeaders({
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      ...extraHeaders,
    }),
  });
}

function validatedRedirectOrigin(redirectUri) {
  if (!isValidRedirectUri(redirectUri)) return "";
  try {
    const parsed = new URL(redirectUri.trim());
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return "";
    const parsedOrigin = parsed.origin;
    if (!parsedOrigin || parsedOrigin === "null" || /[\s;,'"\\]/.test(parsedOrigin)) return "";
    return parsedOrigin;
  } catch {
    return "";
  }
}

function getClientIp(request) {
  const cf = (request.headers.get("cf-connecting-ip") || "").trim();
  if (cf) return cf.slice(0, 128);
  const xff = (request.headers.get("x-forwarded-for") || "").split(",")[0].trim();
  return xff.slice(0, 128);
}

function htmlResp(html, status = 200, extraHeaders = {}, cookies = [], { formActionOrigin = "" } = {}) {
  const safeFormOrigin = formActionOrigin ? validatedRedirectOrigin(formActionOrigin) : "";
  const formAction = safeFormOrigin ? `'self' ${safeFormOrigin}` : "'self'";
  const headers = new Headers({
    "content-type": "text/html; charset=utf-8",
    "cache-control": "no-store",
    "content-security-policy":
      `default-src 'none'; style-src 'unsafe-inline'; form-action ${formAction}; frame-ancestors 'none'; base-uri 'none'`,
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    ...extraHeaders,
  });
  for (const c of cookies) {
    if (c) headers.append("set-cookie", c);
  }
  return new Response(html, { status, headers });
}

function sessionCookieHeader(token, maxAgeSeconds) {
  return `${SESSION_COOKIE}=${encodeURIComponent(token)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${maxAgeSeconds}`;
}

function csrfCookieHeader(token) {
  return `${CSRF_COOKIE}=${encodeURIComponent(token)}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=1800`;
}

function getAuthStub(env) {
  return env.MCP_AUTH.get(env.MCP_AUTH.idFromName("global"));
}

function getWorkspaceStub(env, userId) {
  return env.MCP_WORKSPACE.get(env.MCP_WORKSPACE.idFromName(`user:${userId}`));
}

function getRateLimitStub(env) {
  return env.MCP_WORKSPACE.get(env.MCP_WORKSPACE.idFromName("ratelimit:global"));
}

function readPositiveIntLimit(env, key, fallback) {
  const raw = Number(env?.[key]);
  return Number.isInteger(raw) && raw >= 1 ? raw : fallback;
}

async function checkEdgeRateLimit(
  env,
  { scope, bucketKey, maxAttempts, windowMs, peek = false, recordOnly = false },
) {
  const rlStub = getRateLimitStub(env);
  const resp = await rlStub.fetch("https://do.internal/ratelimit/consume", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      scope,
      bucket_key: bucketKey || "unknown",
      max_attempts: maxAttempts,
      window_ms: windowMs,
      peek,
      record_only: recordOnly,
    }),
  });
  const data = await resp.json().catch(() => ({}));
  const retryAfter = Number(resp.headers.get("retry-after") || data.retry_after || 1);
  return {
    allowed: resp.ok && data.allowed !== false,
    retryAfter: Math.max(1, Number.isFinite(retryAfter) ? retryAfter : 1),
  };
}

async function resolveClient(authStub, clientId, origin) {
  if (!clientId) return null;
  const resp = await authStub.fetch("https://do.internal/clients/get", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ client_id: clientId }),
  });
  if (resp.ok) {
    return await resp.json();
  }
  // Support Client ID Metadata Documents (CIMD): HTTPS URL identifying client metadata JSON
  if (isSafePublicHttpsUrl(clientId, origin)) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    try {
      const metaResp = await fetch(clientId, {
        headers: { accept: "application/json" },
        redirect: "error",
        signal: controller.signal,
      });
      if (!metaResp.ok) return null;
      const rawText = await readBoundedText(metaResp, CIMD_MAX_BYTES);
      const doc = JSON.parse(rawText);
      if (
        doc &&
        doc.client_id === clientId &&
        Array.isArray(doc.redirect_uris) &&
        doc.redirect_uris.length > 0 &&
        doc.redirect_uris.length <= 10 &&
        doc.redirect_uris.every((u) => isValidRedirectUri(u))
      ) {
        return {
          found: true,
          cimd: true,
          client_id: clientId,
          client_name: String(doc.client_name || new URL(clientId).hostname).slice(0, 120),
          redirect_uris: doc.redirect_uris,
          token_endpoint_auth_method: "none",
        };
      }
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }
  return null;
}

async function readSessionUser(request, authStub) {
  const cookies = parseCookies(request.headers.get("cookie"));
  const raw = cookies[SESSION_COOKIE];
  if (!raw) return null;
  const resp = await authStub.fetch("https://do.internal/sessions/verify", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ session_token: raw }),
  });
  const data = await resp.json();
  return data.valid ? { user_id: data.user_id, email: data.email, session_token: raw } : null;
}

async function ensureCsrfContext(request, authStub) {
  const cookies = parseCookies(request.headers.get("cookie"));
  let csrfCookieVal = cookies[CSRF_COOKIE];
  let setCookie = null;
  if (!csrfCookieVal || csrfCookieVal.length < 20) {
    csrfCookieVal = randomToken(24);
    setCookie = csrfCookieHeader(csrfCookieVal);
  }
  const cookieHash = await sha256Hex(csrfCookieVal);
  const resp = await authStub.fetch("https://do.internal/csrf/issue", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ cookie_hash: cookieHash }),
  });
  const data = await resp.json();
  return { nonce: data.nonce, cookieHash, setCookie };
}

async function verifyCsrfCookieAndNonce(request, authStub, nonce) {
  const cookies = parseCookies(request.headers.get("cookie"));
  const csrfCookieVal = cookies[CSRF_COOKIE];
  if (!csrfCookieVal || !nonce) return { valid: false, cookieHash: "" };
  const cookieHash = await sha256Hex(csrfCookieVal);
  const resp = await authStub.fetch("https://do.internal/csrf/consume", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ nonce, cookie_hash: cookieHash }),
  });
  const data = await resp.json();
  return { valid: Boolean(data.valid), cookieHash };
}

function buildAuthRedirect(redirectUri, params) {
  const target = new URL(redirectUri);
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") {
      target.searchParams.set(k, String(v));
    }
  }
  return target.toString();
}

function decodeFormPart(s) {
  return decodeURIComponent(String(s).replace(/\+/g, " "));
}

function extractClientCredentials(request, formParams) {
  const bodyClientId = formParams.get("client_id") || "";
  const bodyClientSecret = formParams.get("client_secret") || null;
  const authHeader = request.headers.get("authorization") || "";
  if (!authHeader) {
    return {
      ok: true,
      clientId: bodyClientId,
      clientSecret: bodyClientSecret,
      authMethod: bodyClientSecret !== null ? "client_secret_post" : "none",
    };
  }
  if (!authHeader.toLowerCase().startsWith("basic ")) {
    return { ok: false, error: "Unsupported authorization scheme on token endpoint." };
  }
  // RFC 6749 §2.3: reject multiple client authentication mechanisms
  if (bodyClientSecret !== null) {
    return { ok: false, error: "Multiple client authentication methods are not allowed." };
  }
  try {
    const decoded = atob(authHeader.slice(6).trim());
    const idx = decoded.indexOf(":");
    if (idx <= 0) {
      return { ok: false, error: "Malformed Basic client credentials." };
    }
    const basicId = decodeFormPart(decoded.slice(0, idx));
    const basicSecret = decodeFormPart(decoded.slice(idx + 1));
    if (bodyClientId && bodyClientId !== basicId) {
      return { ok: false, error: "Conflicting client_id in header and body." };
    }
    return {
      ok: true,
      clientId: basicId,
      clientSecret: basicSecret,
      authMethod: "client_secret_basic",
    };
  } catch {
    return { ok: false, error: "Malformed Basic authorization header." };
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const origin = getOrigin(request, env);

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    // 1. OpenAI Domain Verification Challenge
    if (url.pathname === "/.well-known/openai-apps-challenge" && request.method === "GET") {
      const challenge = String(env.OPENAI_APPS_CHALLENGE || "").trim();
      if (!challenge) {
        return new Response("Not Found", { status: 404, headers: { "cache-control": "no-store" } });
      }
      return new Response(challenge, {
        status: 200,
        headers: {
          "content-type": "text/plain; charset=utf-8",
          "cache-control": "no-store",
        },
      });
    }

    // 2. RFC 9728 Protected Resource Metadata
    if (
      (url.pathname === "/.well-known/oauth-protected-resource" ||
        url.pathname === "/.well-known/oauth-protected-resource/mcp") &&
      request.method === "GET"
    ) {
      return jsonResp({
        resource: `${origin}/mcp`,
        authorization_servers: [origin],
        scopes_supported: SUPPORTED_SCOPES,
        bearer_methods_supported: ["header"],
        resource_documentation: "https://rawmemory.app/mcp",
        resource_policy_uri: "https://rawmemory.app/privacy",
        resource_tos_uri: "https://shuxingapp.com/terms",
      });
    }

    // 3. RFC 8414 Authorization Server Metadata (+ OIDC discovery alias)
    if (
      (url.pathname === "/.well-known/oauth-authorization-server" ||
        url.pathname === "/.well-known/oauth-authorization-server/mcp" ||
        url.pathname === "/.well-known/openid-configuration") &&
      request.method === "GET"
    ) {
      return jsonResp({
        issuer: origin,
        authorization_endpoint: `${origin}/oauth/authorize`,
        token_endpoint: `${origin}/oauth/token`,
        registration_endpoint: `${origin}/oauth/register`,
        scopes_supported: SUPPORTED_SCOPES,
        response_types_supported: ["code"],
        grant_types_supported: ["authorization_code", "refresh_token"],
        code_challenge_methods_supported: ["S256"],
        token_endpoint_auth_methods_supported: ["none", "client_secret_post", "client_secret_basic"],
        authorization_response_iss_parameter_supported: true,
        client_id_metadata_document_supported: true,
        service_documentation: "https://rawmemory.app/mcp",
      });
    }

    // 4. Health & Landing
    if (url.pathname === "/health" && request.method === "GET") {
      return jsonResp({ ok: true, server: SERVER_INFO, mcp_url: `${origin}/mcp` });
    }
    if (url.pathname === "/" && request.method === "GET") {
      return htmlResp(renderLandingPage(origin));
    }

    const authStub = getAuthStub(env);

    // 5. Protected Admin Reviewer Seed Endpoint (Bearer ADMIN_SEED_SECRET only)
    if (url.pathname === "/internal/seed-reviewer" && request.method === "POST") {
      const secret = String(env.ADMIN_SEED_SECRET || "").trim();
      const authHeader = request.headers.get("authorization") || "";
      const provided = authHeader.toLowerCase().startsWith("bearer ")
        ? authHeader.slice(7).trim()
        : "";
      if (!secret || !provided || !(await timingSafeEqual(provided, secret))) {
        return jsonResp({ error: "unauthorized" }, 401);
      }
      const demoEmail = String(env.REVIEWER_DEMO_EMAIL || "reviewer@rawmemory.app").trim();
      const demoPassword = String(env.REVIEWER_DEMO_PASSWORD || "").trim();
      if (!demoPassword || demoPassword.length < 12) {
        return jsonResp({ error: "REVIEWER_DEMO_PASSWORD secret not configured" }, 500);
      }
      const userResp = await authStub.fetch("https://do.internal/users/upsert-seed", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ email: demoEmail, password: demoPassword }),
      });
      const userData = await userResp.json();
      if (!userResp.ok) return jsonResp(userData, userResp.status);
      const wsStub = getWorkspaceStub(env, userData.user_id);
      const seedResp = await wsStub.fetch("https://do.internal/seed-reviewer", { method: "POST" });
      const seedData = await seedResp.json();
      return jsonResp({ ok: true, email: demoEmail, user_id: userData.user_id, ...seedData });
    }

    // 6. RFC 7591 Dynamic Client Registration
    if (url.pathname === "/oauth/register" && request.method === "POST") {
      let payload;
      try {
        payload = await readBoundedJson(request, AUTH_BODY_MAX_BYTES);
      } catch (err) {
        if (err instanceof PayloadTooLargeError) {
          return jsonResp(
            { error: "payload_too_large", error_description: "Request body exceeds maximum allowed size." },
            413,
          );
        }
        return jsonResp({ error: "invalid_client_metadata" }, 400);
      }
      if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
        return jsonResp({ error: "invalid_client_metadata" }, 400);
      }
      const regResp = await authStub.fetch("https://do.internal/clients/register", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ ...payload, client_ip: getClientIp(request) }),
      });
      const data = await regResp.json();
      const extra = {};
      const retryAfter = regResp.headers.get("retry-after");
      if (retryAfter) extra["retry-after"] = retryAfter;
      return jsonResp(data, regResp.status, extra);
    }

    // 7. OAuth 2.1 Authorization Endpoint (GET + POST with server-side consent binding)
    if (url.pathname === "/oauth/authorize" && request.method === "GET") {
      const existingConsentId = url.searchParams.get("consent_id") || "";
      const mode = url.searchParams.get("mode") === "signup" ? "signup" : "signin";
      const sessionUser = await readSessionUser(request, authStub);
      const csrfCtx = await ensureCsrfContext(request, authStub);

      let consent = null;
      if (existingConsentId) {
        const cResp = await authStub.fetch("https://do.internal/consent/get", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            consent_id: existingConsentId,
            csrf_cookie_hash: csrfCtx.cookieHash,
          }),
        });
        const cData = await cResp.json();
        if (cResp.ok && cData.valid) {
          consent = cData;
        }
      }

      if (!consent) {
        const clientId = url.searchParams.get("client_id") || "";
        const redirectUri = url.searchParams.get("redirect_uri") || "";
        const responseType = url.searchParams.get("response_type") || "";
        const codeChallenge = url.searchParams.get("code_challenge") || "";
        const codeChallengeMethod = url.searchParams.get("code_challenge_method") || "";
        const state = url.searchParams.get("state") || "";
        const rawResource = (url.searchParams.get("resource") || "").trim();
        const resource = normalizeResource(rawResource || `${origin}/mcp`);
        const scopes = normalizeScopes(url.searchParams.get("scope"));

        const client = await resolveClient(authStub, clientId, origin);
        if (!client || !client.redirect_uris.includes(redirectUri)) {
          return htmlResp(
            "<h1>Invalid OAuth Request</h1><p>Unknown client_id or unregistered redirect_uri.</p>",
            400,
          );
        }
        if (responseType !== "code") {
          return Response.redirect(
            buildAuthRedirect(redirectUri, {
              error: "unsupported_response_type",
              state,
              iss: origin,
            }),
            302,
          );
        }
        if (codeChallengeMethod !== "S256" || !/^[A-Za-z0-9_-]{43,128}$/.test(codeChallenge)) {
          return Response.redirect(
            buildAuthRedirect(redirectUri, {
              error: "invalid_request",
              error_description: "PKCE S256 code_challenge is required.",
              state,
              iss: origin,
            }),
            302,
          );
        }
        if (rawResource && !isAllowedResource(rawResource, origin)) {
          return Response.redirect(
            buildAuthRedirect(redirectUri, {
              error: "invalid_target",
              error_description: "Requested resource is not served by this MCP server.",
              state,
              iss: origin,
            }),
            302,
          );
        }

        const createResp = await authStub.fetch("https://do.internal/consent/create", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            client_id: clientId,
            client_name: client.client_name,
            redirect_uri: redirectUri,
            scope: scopes.join(" "),
            code_challenge: codeChallenge,
            resource,
            state,
            csrf_cookie_hash: csrfCtx.cookieHash,
          }),
        });
        const created = await createResp.json();
        consent = {
          consent_id: created.consent_id,
          client_id: clientId,
          client_name: client.client_name,
          redirect_uri: redirectUri,
          scope: scopes.join(" "),
        };
      }

      const redirectHost = (() => {
        try {
          return new URL(consent.redirect_uri).host;
        } catch {
          return "";
        }
      })();
      return htmlResp(
        renderAuthorizePage({
          clientName: consent.client_name,
          redirectHost,
          scopes: normalizeScopes(consent.scope),
          mode,
          error: null,
          userEmail: sessionUser?.email || null,
          csrfToken: csrfCtx.nonce,
          consentId: consent.consent_id,
          switchModeUrl: {
            signin: `/oauth/authorize?consent_id=${encodeURIComponent(consent.consent_id)}&mode=signin`,
            signup: `/oauth/authorize?consent_id=${encodeURIComponent(consent.consent_id)}&mode=signup`,
          },
        }),
        200,
        {},
        csrfCtx.setCookie ? [csrfCtx.setCookie] : [],
        { formActionOrigin: consent.redirect_uri },
      );
    }

    if (url.pathname === "/oauth/authorize" && request.method === "POST") {
      if (!isSameOriginPost(request, origin)) {
        return htmlResp("<h1>Forbidden</h1><p>Cross-origin form submission rejected.</p>", 403);
      }
      let form;
      try {
        form = await readBoundedFormData(request, AUTH_BODY_MAX_BYTES);
      } catch (err) {
        if (err instanceof PayloadTooLargeError) {
          return htmlResp("<h1>Payload Too Large</h1><p>Request body exceeds maximum allowed size.</p>", 413);
        }
        form = null;
      }
      if (!form) {
        return htmlResp("<h1>Bad Request</h1><p>Expected form submission.</p>", 400);
      }
      const consentId = String(form.get("consent_id") || "");
      const action = String(form.get("action") || "");
      const csrfToken = String(form.get("csrf_token") || "");
      if (!ALLOWED_CONSENT_ACTIONS.has(action)) {
        return htmlResp("<h1>Bad Request</h1><p>Unsupported authorization action.</p>", 400);
      }

      const csrfCheck = await verifyCsrfCookieAndNonce(request, authStub, csrfToken);
      if (!csrfCheck.valid) {
        return htmlResp("<h1>Session Expired</h1><p>Please restart authorization from your AI client.</p>", 400);
      }

      // Look up server-bound OAuth parameters first (do not consume until auth succeeds or user denies)
      const consentResp = await authStub.fetch("https://do.internal/consent/get", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ consent_id: consentId, csrf_cookie_hash: csrfCheck.cookieHash }),
      });
      const consent = await consentResp.json();
      if (!consentResp.ok || !consent.valid) {
        return htmlResp("<h1>Authorization Expired</h1><p>Please restart authorization from your AI client.</p>", 400);
      }

      if (action === "deny") {
        await authStub.fetch("https://do.internal/consent/consume", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ consent_id: consentId, csrf_cookie_hash: csrfCheck.cookieHash }),
        });
        return Response.redirect(
          buildAuthRedirect(consent.redirect_uri, {
            error: "access_denied",
            state: consent.state,
            iss: origin,
          }),
          302,
        );
      }

      let user = await readSessionUser(request, authStub);
      let newSessionCookie = null;

      if (action === "approve") {
        if (!user) {
          return htmlResp("<h1>Authentication required</h1>", 401);
        }
      } else if (action === "signin_and_approve" || action === "signup_and_approve") {
        const email = String(form.get("email") || "");
        const password = String(form.get("password") || "");
        const endpoint = action === "signup_and_approve" ? "/users/signup" : "/users/signin";
        const authResp = await authStub.fetch(`https://do.internal${endpoint}`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ email, password, client_ip: getClientIp(request) }),
        });
        const authData = await authResp.json();
        if (!authResp.ok) {
          const nextCsrf = await ensureCsrfContext(request, authStub);
          const redirectHost = (() => {
            try {
              return new URL(consent.redirect_uri).host;
            } catch {
              return "";
            }
          })();
          const extraHeaders = {};
          const retryAfter = authResp.headers.get("retry-after");
          if (retryAfter) extraHeaders["retry-after"] = retryAfter;
          return htmlResp(
            renderAuthorizePage({
              clientName: consent.client_name,
              redirectHost,
              scopes: normalizeScopes(consent.scope),
              mode: action === "signup_and_approve" ? "signup" : "signin",
              error: authData.error || "Authentication failed.",
              userEmail: null,
              csrfToken: nextCsrf.nonce,
              consentId: consent.consent_id,
              switchModeUrl: {
                signin: `/oauth/authorize?consent_id=${encodeURIComponent(consent.consent_id)}&mode=signin`,
                signup: `/oauth/authorize?consent_id=${encodeURIComponent(consent.consent_id)}&mode=signup`,
              },
            }),
            authResp.status === 429 ? 429 : 401,
            extraHeaders,
            nextCsrf.setCookie ? [nextCsrf.setCookie] : [],
            { formActionOrigin: consent.redirect_uri },
          );
        }
        user = { user_id: authData.user_id, email: authData.email };
        const sessResp = await authStub.fetch("https://do.internal/sessions/create", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(user),
        });
        const sessData = await sessResp.json();
        newSessionCookie = sessionCookieHeader(sessData.session_token, 7 * 24 * 3600);
      }

      // Atomically consume server-side consent request before issuing authorization code
      const consumedResp = await authStub.fetch("https://do.internal/consent/consume", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ consent_id: consentId, csrf_cookie_hash: csrfCheck.cookieHash }),
      });
      if (!consumedResp.ok) {
        return htmlResp("<h1>Authorization Already Used</h1>", 400);
      }

      const codeResp = await authStub.fetch("https://do.internal/codes/issue", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          client_id: consent.client_id,
          user_id: user.user_id,
          redirect_uri: consent.redirect_uri,
          scope: consent.scope,
          code_challenge: consent.code_challenge,
          resource: consent.resource,
        }),
      });
      const codeData = await codeResp.json();
      const headers = new Headers({
        location: buildAuthRedirect(consent.redirect_uri, {
          code: codeData.code,
          state: consent.state,
          iss: origin,
        }),
      });
      if (newSessionCookie) {
        headers.append("set-cookie", newSessionCookie);
      }
      return new Response(null, { status: 302, headers });
    }

    // 8. OAuth 2.1 Token Endpoint
    if (url.pathname === "/oauth/token" && request.method === "POST") {
      const clientIp = getClientIp(request);
      const tokenIpRate = await checkEdgeRateLimit(env, {
        scope: "oauth_token_ip",
        bucketKey: clientIp || "unknown",
        maxAttempts: readPositiveIntLimit(env, "TOKEN_MAX_PER_IP", TOKEN_MAX_PER_IP),
        windowMs: TOKEN_WINDOW_MS,
      });
      if (!tokenIpRate.allowed) {
        return jsonResp(
          {
            error: "too_many_requests",
            error_description: "Too many token requests from this IP. Please try again later.",
          },
          429,
          { "retry-after": String(tokenIpRate.retryAfter) },
        );
      }

      const contentType = (request.headers.get("content-type") || "").toLowerCase();
      let rawBody;
      try {
        rawBody = await readBoundedText(request, AUTH_BODY_MAX_BYTES);
      } catch (err) {
        if (err instanceof PayloadTooLargeError) {
          return jsonResp(
            { error: "payload_too_large", error_description: "Request body exceeds maximum allowed size." },
            413,
          );
        }
        return jsonResp({ error: "invalid_request" }, 400);
      }
      let formParams;
      if (contentType.includes("application/json")) {
        let obj = null;
        try {
          obj = JSON.parse(rawBody);
        } catch {
          obj = null;
        }
        if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
          return jsonResp({ error: "invalid_request" }, 400);
        }
        formParams = new URLSearchParams(
          Object.entries(obj).map(([k, v]) => [k, String(v ?? "")]),
        );
      } else {
        formParams = new URLSearchParams(rawBody);
      }
      const grantType = formParams.get("grant_type") || "";
      const cred = extractClientCredentials(request, formParams);
      if (!cred.ok) {
        return jsonResp(
          { error: "invalid_client", error_description: cred.error },
          401,
          { "www-authenticate": 'Basic realm="rawmemory-mcp"' },
        );
      }

      if (cred.clientId) {
        const tokenClientRate = await checkEdgeRateLimit(env, {
          scope: "oauth_token_client",
          bucketKey: cred.clientId,
          maxAttempts: readPositiveIntLimit(env, "TOKEN_MAX_PER_CLIENT", TOKEN_MAX_PER_CLIENT),
          windowMs: TOKEN_WINDOW_MS,
        });
        if (!tokenClientRate.allowed) {
          return jsonResp(
            {
              error: "too_many_requests",
              error_description: "Too many token requests for this client. Please try again later.",
            },
            429,
            { "retry-after": String(tokenClientRate.retryAfter) },
          );
        }
      }

      const rawResource = (formParams.get("resource") || "").trim();
      if (rawResource && !isAllowedResource(rawResource, origin)) {
        return jsonResp(
          { error: "invalid_target", error_description: "Requested resource is not valid for this server." },
          400,
        );
      }

      if (grantType === "authorization_code") {
        const resp = await authStub.fetch("https://do.internal/codes/exchange", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            code: formParams.get("code") || "",
            client_id: cred.clientId,
            client_secret: cred.clientSecret,
            token_endpoint_auth_method: cred.authMethod,
            redirect_uri: formParams.get("redirect_uri") || "",
            code_verifier: formParams.get("code_verifier") || "",
            resource: rawResource,
          }),
        });
        const data = await resp.json();
        const extra = resp.status === 401 ? { "www-authenticate": 'Basic realm="rawmemory-mcp"' } : {};
        return jsonResp(data, resp.status, extra);
      }

      if (grantType === "refresh_token") {
        const resp = await authStub.fetch("https://do.internal/tokens/refresh", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            refresh_token: formParams.get("refresh_token") || "",
            client_id: cred.clientId,
            client_secret: cred.clientSecret,
            token_endpoint_auth_method: cred.authMethod,
            resource: rawResource,
          }),
        });
        const data = await resp.json();
        const extra = resp.status === 401 ? { "www-authenticate": 'Basic realm="rawmemory-mcp"' } : {};
        return jsonResp(data, resp.status, extra);
      }

      return jsonResp({ error: "unsupported_grant_type" }, 400);
    }

    // 9. Workspace & Optional Local Bridge Account Page
    if (url.pathname === "/account" && request.method === "GET") {
      const user = await readSessionUser(request, authStub);
      const csrfCtx = await ensureCsrfContext(request, authStub);
      const mode = url.searchParams.get("mode") === "signup" ? "signup" : "signin";
      const cookies = csrfCtx.setCookie ? [csrfCtx.setCookie] : [];
      if (!user) {
        return htmlResp(renderAccountPage({ userEmail: null, mode, csrfToken: csrfCtx.nonce }), 200, {}, cookies);
      }
      const wsStub = getWorkspaceStub(env, user.user_id);
      const stats = await (await wsStub.fetch("https://do.internal/stats")).json();
      return htmlResp(
        renderAccountPage({
          userEmail: user.email,
          csrfToken: csrfCtx.nonce,
          bridgeUrl: stats.bridge_url,
          bridgeHasToken: stats.bridge_has_token,
          memoryCount: stats.memory_count,
          noteCount: stats.note_count,
        }),
        200,
        {},
        cookies,
      );
    }

    if (url.pathname === "/account" && request.method === "POST") {
      if (!isSameOriginPost(request, origin)) {
        return htmlResp("<h1>Forbidden</h1><p>Cross-origin form submission rejected.</p>", 403);
      }
      let form;
      try {
        form = await readBoundedFormData(request, AUTH_BODY_MAX_BYTES);
      } catch (err) {
        if (err instanceof PayloadTooLargeError) {
          return htmlResp("<h1>Payload Too Large</h1><p>Request body exceeds maximum allowed size.</p>", 413);
        }
        form = null;
      }
      if (!form) {
        return htmlResp("<h1>Bad Request</h1><p>Expected form submission.</p>", 400);
      }
      const action = String(form.get("action") || "");
      const csrfToken = String(form.get("csrf_token") || "");
      const csrfCheck = await verifyCsrfCookieAndNonce(request, authStub, csrfToken);
      if (!csrfCheck.valid) {
        return htmlResp('<h1>Session Expired</h1><p><a href="/account">Reload</a></p>', 400);
      }

      if (action === "signin" || action === "signup") {
        const email = String(form.get("email") || "");
        const password = String(form.get("password") || "");
        const authResp = await authStub.fetch(
          `https://do.internal/users/${action === "signup" ? "signup" : "signin"}`,
          {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ email, password, client_ip: getClientIp(request) }),
          },
        );
        const data = await authResp.json();
        if (!authResp.ok) {
          const nextCsrf = await ensureCsrfContext(request, authStub);
          const extraHeaders = {};
          const retryAfter = authResp.headers.get("retry-after");
          if (retryAfter) extraHeaders["retry-after"] = retryAfter;
          return htmlResp(
            renderAccountPage({
              userEmail: null,
              mode: action,
              error: data.error || "Authentication failed.",
              csrfToken: nextCsrf.nonce,
            }),
            authResp.status === 429 ? 429 : 401,
            extraHeaders,
            nextCsrf.setCookie ? [nextCsrf.setCookie] : [],
          );
        }
        const sessResp = await authStub.fetch("https://do.internal/sessions/create", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ user_id: data.user_id, email: data.email }),
        });
        const sessData = await sessResp.json();
        return new Response(null, {
          status: 302,
          headers: {
            location: "/account",
            "set-cookie": sessionCookieHeader(sessData.session_token, 7 * 24 * 3600),
          },
        });
      }

      const user = await readSessionUser(request, authStub);
      if (!user) {
        return Response.redirect(`${origin}/account`, 302);
      }

      if (action === "signout") {
        await authStub.fetch("https://do.internal/sessions/revoke", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ session_token: user.session_token }),
        });
        return new Response(null, {
          status: 302,
          headers: {
            location: "/account",
            "set-cookie": sessionCookieHeader("", 0),
          },
        });
      }

      if (action === "save_bridge") {
        const wsStub = getWorkspaceStub(env, user.user_id);
        const saveResp = await wsStub.fetch("https://do.internal/bridge/set", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            bridge_url: String(form.get("bridge_url") || ""),
            bridge_token: String(form.get("bridge_token") || ""),
            clear_bridge_token: String(form.get("clear_bridge_token") || "") === "1",
            self_origin: origin,
          }),
        });
        const saveData = await saveResp.json();
        const stats = await (await wsStub.fetch("https://do.internal/stats")).json();
        const nextCsrf = await ensureCsrfContext(request, authStub);
        return htmlResp(
          renderAccountPage({
            userEmail: user.email,
            csrfToken: nextCsrf.nonce,
            error: saveResp.ok ? null : saveData.error,
            notice: saveResp.ok
              ? saveData.cleared
                ? "Local bridge cleared; using hosted Raw Memory workspace."
                : "Local Raw Memory bridge saved."
              : null,
            bridgeUrl: stats.bridge_url,
            bridgeHasToken: stats.bridge_has_token,
            memoryCount: stats.memory_count,
            noteCount: stats.note_count,
          }),
          saveResp.ok ? 200 : 400,
          {},
          nextCsrf.setCookie ? [nextCsrf.setCookie] : [],
        );
      }

      return htmlResp("<h1>Bad Request</h1><p>Unknown action.</p>", 400);
    }

    // 10. Streamable HTTP MCP Endpoint (/mcp) — enforce pre-auth rate limits + Bearer auth first
    if (url.pathname === "/mcp") {
      const clientIp = getClientIp(request);
      const authFailLimit = readPositiveIntLimit(
        env,
        "MCP_AUTH_FAIL_MAX_PER_IP",
        MCP_AUTH_FAIL_MAX_PER_IP,
      );
      const authFailPeek = await checkEdgeRateLimit(env, {
        scope: "mcp_auth_fail_ip",
        bucketKey: clientIp || "unknown",
        maxAttempts: authFailLimit,
        windowMs: MCP_AUTH_FAIL_WINDOW_MS,
        peek: true,
      });
      if (!authFailPeek.allowed) {
        return jsonResp(
          {
            error: "too_many_requests",
            error_description: "Too many failed authentication attempts from this IP. Please try again later.",
          },
          429,
          { "retry-after": String(authFailPeek.retryAfter) },
        );
      }

      const mcpIpRate = await checkEdgeRateLimit(env, {
        scope: "mcp_ip",
        bucketKey: clientIp || "unknown",
        maxAttempts: readPositiveIntLimit(env, "MCP_MAX_PER_IP", MCP_MAX_PER_IP),
        windowMs: MCP_WINDOW_MS,
      });
      if (!mcpIpRate.allowed) {
        return jsonResp(
          {
            error: "too_many_requests",
            error_description: "Too many MCP requests from this IP. Please retry later.",
          },
          429,
          { "retry-after": String(mcpIpRate.retryAfter) },
        );
      }

      const authHeader = request.headers.get("authorization") || "";
      const bearer = authHeader.toLowerCase().startsWith("bearer ")
        ? authHeader.slice(7).trim()
        : "";
      const baseWwwAuth = `Bearer resource_metadata="${origin}/.well-known/oauth-protected-resource", scope="${SUPPORTED_SCOPES.join(" ")}"`;
      if (!bearer) {
        await checkEdgeRateLimit(env, {
          scope: "mcp_auth_fail_ip",
          bucketKey: clientIp || "unknown",
          maxAttempts: authFailLimit,
          windowMs: MCP_AUTH_FAIL_WINDOW_MS,
          recordOnly: true,
        });
        return jsonResp(
          { error: "unauthorized", error_description: "OAuth 2.1 Bearer access token required." },
          401,
          { "www-authenticate": baseWwwAuth },
        );
      }

      const verifyResp = await authStub.fetch("https://do.internal/tokens/verify", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ access_token: bearer, resource: `${origin}/mcp` }),
      });
      const tokenInfo = await verifyResp.json();
      if (!verifyResp.ok || !tokenInfo.valid) {
        await checkEdgeRateLimit(env, {
          scope: "mcp_auth_fail_ip",
          bucketKey: clientIp || "unknown",
          maxAttempts: authFailLimit,
          windowMs: MCP_AUTH_FAIL_WINDOW_MS,
          recordOnly: true,
        });
        return jsonResp(
          { error: "invalid_token", error_description: "Access token is invalid or expired." },
          401,
          { "www-authenticate": `${baseWwwAuth}, error="invalid_token"` },
        );
      }

      const mcpClientRate = await checkEdgeRateLimit(env, {
        scope: "mcp_client",
        bucketKey: `${tokenInfo.user_id}:${tokenInfo.client_id || "default"}`,
        maxAttempts: readPositiveIntLimit(env, "MCP_MAX_PER_CLIENT", MCP_MAX_PER_CLIENT),
        windowMs: MCP_WINDOW_MS,
      });
      if (!mcpClientRate.allowed) {
        return jsonResp(
          {
            error: "too_many_requests",
            error_description: "Too many MCP requests for this client. Please retry later.",
          },
          429,
          { "retry-after": String(mcpClientRate.retryAfter) },
        );
      }

      if (request.method === "DELETE") {
        return new Response(null, { status: 204, headers: corsHeaders() });
      }
      if (request.method === "GET") {
        return jsonResp(
          { error: "Method Not Allowed. Use POST /mcp for Streamable HTTP JSON-RPC requests." },
          405,
          { allow: "POST, DELETE, OPTIONS" },
        );
      }
      if (request.method !== "POST") {
        return jsonResp({ error: "Method Not Allowed" }, 405, { allow: "POST, DELETE, OPTIONS" });
      }

      let payload;
      try {
        payload = await readBoundedJson(request, MCP_BODY_MAX_BYTES);
      } catch (err) {
        if (err instanceof PayloadTooLargeError) {
          return jsonResp(
            { jsonrpc: "2.0", id: null, error: { code: -32600, message: "Request payload too large" } },
            413,
          );
        }
        payload = null;
      }
      if (!payload || typeof payload !== "object") {
        return jsonResp(
          { jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } },
          400,
        );
      }

      const workspaceStub = getWorkspaceStub(env, tokenInfo.user_id);
      const context = { workspaceStub, scopes: tokenInfo.scopes || [], origin };

      if (Array.isArray(payload)) {
        if (payload.length === 0 || payload.length > 20) {
          return jsonResp(
            { jsonrpc: "2.0", id: null, error: { code: -32600, message: "Invalid batch size" } },
            400,
          );
        }
        const results = [];
        for (const item of payload) {
          const out = await handleMcpRpcMessage(item, context);
          if (out !== null) {
            results.push(out.__insufficientScope ? out.rpc : out);
          }
        }
        if (results.length === 0) {
          return new Response(null, { status: 202, headers: corsHeaders() });
        }
        return jsonResp(results, 200);
      }

      const out = await handleMcpRpcMessage(payload, context);
      if (out === null) {
        return new Response(null, { status: 202, headers: corsHeaders() });
      }
      if (out.__insufficientScope) {
        return jsonResp(out.rpc, 403, {
          "www-authenticate": `Bearer error="insufficient_scope", scope="${out.__insufficientScope}", resource_metadata="${origin}/.well-known/oauth-protected-resource"`,
        });
      }
      return jsonResp(out, 200);
    }

    return new Response("Not Found", { status: 404 });
  },
};
