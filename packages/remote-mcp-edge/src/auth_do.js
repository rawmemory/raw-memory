import {
  hashPassword,
  isValidRedirectUri,
  normalizeResource,
  normalizeScopes,
  randomId,
  randomToken,
  sha256Hex,
  timingSafeEqual,
  verifyPassword,
  verifyPkceS256,
} from "./security.js";

const AUTH_CODE_TTL_MS = 5 * 60 * 1000;
const CONSENT_TTL_MS = 10 * 60 * 1000;
const ACCESS_TOKEN_TTL_MS = 24 * 60 * 60 * 1000;
const REFRESH_TOKEN_TTL_MS = 30 * 24 * 60 * 60 * 1000;
const SESSION_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const CSRF_TTL_MS = 30 * 60 * 1000;
const SIGNIN_WINDOW_MS = 15 * 60 * 1000;
const SIGNIN_MAX_FAILURES = 10;
const SIGNIN_MAX_IP_FAILURES = 30;
const SIGNIN_EMAIL_BACKOFF_START = 15;
const SIGNIN_MAX_EMAIL_FAILURES = 30;
const SIGNIN_BACKOFF_BASE_MS = 1000;
const SIGNIN_BACKOFF_MAX_MS = 60 * 1000;
const SIGNUP_WINDOW_MS = 60 * 60 * 1000;
const SIGNUP_MAX_PER_IP = 5;
const DCR_WINDOW_MS = 60 * 60 * 1000;
const DCR_MAX_PER_IP = 10;
const OAUTH_CLIENT_STALE_MS = 90 * 24 * 60 * 60 * 1000;
const MAX_OAUTH_CLIENTS = 5000;
const MAX_REDIRECT_URIS = 10;
const DUMMY_PASSWORD_HASH =
  "pbkdf2_sha256$100000$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";

function json(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", ...extraHeaders },
  });
}

export class McpAuthStore {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.sql = ctx.storage.sql;
    this._initSchema();
  }

  _initSchema() {
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS oauth_clients (
        client_id TEXT PRIMARY KEY,
        client_name TEXT NOT NULL,
        redirect_uris_json TEXT NOT NULL,
        token_endpoint_auth_method TEXT NOT NULL,
        client_secret_hash TEXT,
        created_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS auth_requests (
        consent_id TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        client_name TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        scope TEXT NOT NULL,
        code_challenge TEXT NOT NULL,
        resource TEXT NOT NULL,
        state TEXT NOT NULL,
        csrf_cookie_hash TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        used_at INTEGER
      );
      CREATE TABLE IF NOT EXISTS auth_codes (
        code_hash TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        scope TEXT NOT NULL,
        code_challenge TEXT NOT NULL,
        resource TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        used_at INTEGER
      );
      CREATE TABLE IF NOT EXISTS tokens (
        token_hash TEXT PRIMARY KEY,
        token_type TEXT NOT NULL,
        user_id TEXT NOT NULL,
        client_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        resource TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        revoked_at INTEGER
      );
      CREATE TABLE IF NOT EXISTS sessions (
        session_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        email TEXT NOT NULL,
        expires_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS csrf_tokens (
        nonce TEXT PRIMARY KEY,
        cookie_hash TEXT NOT NULL,
        expires_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS login_failures (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL,
        client_ip TEXT NOT NULL DEFAULT '',
        attempted_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS rate_limits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT NOT NULL,
        bucket_key TEXT NOT NULL,
        attempted_at INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_rate_limits_lookup
        ON rate_limits (scope, bucket_key, attempted_at);
      CREATE INDEX IF NOT EXISTS idx_login_failures_email_time
        ON login_failures (email, attempted_at);
      CREATE INDEX IF NOT EXISTS idx_login_failures_ip_time
        ON login_failures (client_ip, attempted_at);
    `);
    // Handle upgrades of existing DO storage tables safely
    try {
      this.sql.exec("ALTER TABLE csrf_tokens ADD COLUMN cookie_hash TEXT NOT NULL DEFAULT ''");
    } catch {
      // column already exists
    }
    try {
      this.sql.exec("ALTER TABLE login_failures ADD COLUMN client_ip TEXT NOT NULL DEFAULT ''");
    } catch {
      // column already exists
    }
  }

  _one(query, ...params) {
    const rows = this.sql.exec(query, ...params).toArray();
    return rows.length > 0 ? rows[0] : null;
  }

  _pruneExpired(now) {
    this.sql.exec("DELETE FROM csrf_tokens WHERE expires_at < ?", now);
    this.sql.exec("DELETE FROM auth_requests WHERE expires_at < ?", now);
    this.sql.exec("DELETE FROM auth_codes WHERE expires_at < ?", now);
    this.sql.exec("DELETE FROM sessions WHERE expires_at < ?", now);
    this.sql.exec("DELETE FROM tokens WHERE expires_at < ?", now);
    this.sql.exec("DELETE FROM login_failures WHERE attempted_at < ?", now - SIGNIN_WINDOW_MS);
    this.sql.exec("DELETE FROM rate_limits WHERE scope = 'signup' AND attempted_at < ?", now - SIGNUP_WINDOW_MS);
    this.sql.exec("DELETE FROM rate_limits WHERE scope = 'dcr' AND attempted_at < ?", now - DCR_WINDOW_MS);
    const clientCutoffSec = Math.floor((now - OAUTH_CLIENT_STALE_MS) / 1000);
    this.sql.exec(
      `DELETE FROM oauth_clients
       WHERE created_at < ?
         AND client_id NOT IN (SELECT DISTINCT client_id FROM tokens)
         AND client_id NOT IN (SELECT DISTINCT client_id FROM auth_codes)
         AND client_id NOT IN (SELECT DISTINCT client_id FROM auth_requests)`,
      clientCutoffSec,
    );
  }

  _consumeIpRateLimit(scope, clientIp, maxAttempts, windowMs, now) {
    const bucketKey = clientIp || "unknown";
    const cutoff = now - windowMs;
    this.sql.exec("DELETE FROM rate_limits WHERE scope = ? AND attempted_at < ?", scope, cutoff);
    const row = this._one(
      "SELECT COUNT(*) AS cnt, MIN(attempted_at) AS oldest FROM rate_limits WHERE scope = ? AND bucket_key = ? AND attempted_at >= ?",
      scope,
      bucketKey,
      cutoff,
    );
    const count = Number(row?.cnt || 0);
    if (count >= maxAttempts) {
      const oldest = Number(row?.oldest || now);
      const retryAfter = Math.max(1, Math.ceil((oldest + windowMs - now) / 1000));
      return { allowed: false, retryAfter };
    }
    this.sql.exec(
      "INSERT INTO rate_limits (scope, bucket_key, attempted_at) VALUES (?, ?, ?)",
      scope,
      bucketKey,
      now,
    );
    return { allowed: true, retryAfter: 0 };
  }

  async _verifyClientAuth(client, clientSecret, providedAuthMethod) {
    const expectedMethod = client ? String(client.token_endpoint_auth_method || "none") : "none";
    const actualMethod = providedAuthMethod || (clientSecret ? "client_secret_post" : "none");

    if (expectedMethod === "none") {
      if (actualMethod !== "none" || clientSecret) {
        return json(
          {
            error: "invalid_client",
            error_description:
              "Public client registered with token_endpoint_auth_method 'none' must not send client authentication credentials.",
          },
          401,
        );
      }
      return null;
    }

    if (expectedMethod !== "client_secret_basic" && expectedMethod !== "client_secret_post") {
      return json(
        { error: "invalid_client", error_description: "Unsupported registered client authentication method." },
        401,
      );
    }

    if (actualMethod !== expectedMethod) {
      return json(
        { error: "invalid_client", error_description: `Client must authenticate using ${expectedMethod}.` },
        401,
      );
    }

    if (!clientSecret) {
      return json({ error: "invalid_client", error_description: "Missing client_secret." }, 401);
    }

    const providedHash = await sha256Hex(clientSecret);
    if (!(await timingSafeEqual(providedHash, String(client.client_secret_hash || "")))) {
      return json({ error: "invalid_client", error_description: "Invalid client_secret." }, 401);
    }
    return null;
  }

  async fetch(request) {
    const url = new URL(request.url);
    const body = request.method === "POST" ? await request.json().catch(() => ({})) : {};

    if (url.pathname === "/csrf/issue" && request.method === "POST") {
      const nonce = randomToken(24);
      const cookieHash = String(body.cookie_hash || "");
      if (!cookieHash) return json({ error: "missing cookie binding" }, 400);
      const now = Date.now();
      this._pruneExpired(now);
      this.sql.exec(
        "INSERT INTO csrf_tokens (nonce, cookie_hash, expires_at) VALUES (?, ?, ?)",
        nonce,
        cookieHash,
        now + CSRF_TTL_MS,
      );
      return json({ nonce });
    }

    if (url.pathname === "/csrf/consume" && request.method === "POST") {
      const nonce = String(body.nonce || "");
      const cookieHash = String(body.cookie_hash || "");
      const now = Date.now();
      if (!nonce || !cookieHash) return json({ valid: false }, 400);
      const rows = this.sql
        .exec(
          "DELETE FROM csrf_tokens WHERE nonce = ? AND cookie_hash = ? AND expires_at >= ? RETURNING nonce",
          nonce,
          cookieHash,
          now,
        )
        .toArray();
      if (rows.length !== 1) {
        return json({ valid: false }, 400);
      }
      return json({ valid: true });
    }

    if (url.pathname === "/consent/create" && request.method === "POST") {
      const consentId = randomId("cns");
      const now = Date.now();
      this._pruneExpired(now);
      this.sql.exec(
        `INSERT INTO auth_requests
         (consent_id, client_id, client_name, redirect_uri, scope, code_challenge, resource, state, csrf_cookie_hash, expires_at, used_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)`,
        consentId,
        String(body.client_id || ""),
        String(body.client_name || "AI Assistant"),
        String(body.redirect_uri || ""),
        normalizeScopes(body.scope).join(" "),
        String(body.code_challenge || ""),
        normalizeResource(body.resource),
        String(body.state || ""),
        String(body.csrf_cookie_hash || ""),
        now + CONSENT_TTL_MS,
      );
      return json({ consent_id: consentId });
    }

    if (url.pathname === "/consent/get" && request.method === "POST") {
      const consentId = String(body.consent_id || "");
      const cookieHash = String(body.csrf_cookie_hash || "");
      const now = Date.now();
      const row = this._one("SELECT * FROM auth_requests WHERE consent_id = ?", consentId);
      if (
        !row ||
        row.used_at !== null ||
        Number(row.expires_at) < now ||
        !(await timingSafeEqual(String(row.csrf_cookie_hash || ""), cookieHash))
      ) {
        return json({ valid: false }, 400);
      }
      return json({
        valid: true,
        consent_id: String(row.consent_id),
        client_id: String(row.client_id),
        client_name: String(row.client_name),
        redirect_uri: String(row.redirect_uri),
        scope: String(row.scope),
        code_challenge: String(row.code_challenge),
        resource: String(row.resource),
        state: String(row.state),
      });
    }

    if (url.pathname === "/consent/consume" && request.method === "POST") {
      const consentId = String(body.consent_id || "");
      const cookieHash = String(body.csrf_cookie_hash || "");
      const now = Date.now();
      const rows = this.sql
        .exec(
          `UPDATE auth_requests SET used_at = ?
           WHERE consent_id = ? AND csrf_cookie_hash = ? AND used_at IS NULL AND expires_at >= ?
           RETURNING *`,
          now,
          consentId,
          cookieHash,
          now,
        )
        .toArray();
      if (rows.length !== 1) return json({ valid: false }, 400);
      const row = rows[0];
      return json({
        valid: true,
        consent_id: String(row.consent_id),
        client_id: String(row.client_id),
        client_name: String(row.client_name),
        redirect_uri: String(row.redirect_uri),
        scope: String(row.scope),
        code_challenge: String(row.code_challenge),
        resource: String(row.resource),
        state: String(row.state),
      });
    }

    if (url.pathname === "/users/signup" && request.method === "POST") {
      const email = String(body.email || "").trim().toLowerCase();
      const password = String(body.password || "");
      const clientIp = String(body.client_ip || "").trim().slice(0, 128);
      const now = Date.now();
      const rate = this._consumeIpRateLimit(
        "signup",
        clientIp,
        SIGNUP_MAX_PER_IP,
        SIGNUP_WINDOW_MS,
        now,
      );
      if (!rate.allowed) {
        return json(
          { error: "Too many sign-up attempts. Please wait and try again." },
          429,
          { "retry-after": String(rate.retryAfter) },
        );
      }
      if (!email || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
        return json({ error: "Please enter a valid email address." }, 400);
      }
      if (password.length < 8 || password.length > 128) {
        return json({ error: "Password must be between 8 and 128 characters." }, 400);
      }
      const existing = this._one("SELECT id FROM users WHERE email = ?", email);
      if (existing) {
        return json({ error: "An account with this email already exists. Please sign in." }, 409);
      }
      const id = randomId("usr");
      const passwordHash = await hashPassword(password);
      try {
        this.sql.exec(
          "INSERT INTO users (id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
          id,
          email,
          passwordHash,
          Date.now(),
        );
      } catch (err) {
        if (String(err?.message || "").toLowerCase().includes("unique")) {
          return json({ error: "An account with this email already exists. Please sign in." }, 409);
        }
        throw err;
      }
      return json({ user_id: id, email }, 201);
    }

    if (url.pathname === "/users/signin" && request.method === "POST") {
      const email = String(body.email || "").trim().toLowerCase();
      const password = String(body.password || "");
      const clientIp = String(body.client_ip || "").trim().slice(0, 128);
      const now = Date.now();
      this.sql.exec("DELETE FROM login_failures WHERE attempted_at < ?", now - SIGNIN_WINDOW_MS);
      const failRow = this._one(
        "SELECT COUNT(*) AS cnt FROM login_failures WHERE email = ? AND client_ip = ? AND attempted_at >= ?",
        email,
        clientIp,
        now - SIGNIN_WINDOW_MS,
      );
      if (Number(failRow?.cnt || 0) >= SIGNIN_MAX_FAILURES) {
        return json({ error: "Too many failed sign-in attempts. Please wait 15 minutes and try again." }, 429);
      }
      if (clientIp) {
        const ipFailRow = this._one(
          "SELECT COUNT(*) AS cnt FROM login_failures WHERE client_ip = ? AND attempted_at >= ?",
          clientIp,
          now - SIGNIN_WINDOW_MS,
        );
        if (Number(ipFailRow?.cnt || 0) >= SIGNIN_MAX_IP_FAILURES) {
          return json({ error: "Too many failed sign-in attempts. Please wait 15 minutes and try again." }, 429);
        }
      }
      if (email) {
        const emailFailRow = this._one(
          "SELECT COUNT(*) AS cnt, MAX(attempted_at) AS last_at, MIN(attempted_at) AS oldest_at FROM login_failures WHERE email = ? AND attempted_at >= ?",
          email,
          now - SIGNIN_WINDOW_MS,
        );
        const emailFailures = Number(emailFailRow?.cnt || 0);
        if (emailFailures >= SIGNIN_MAX_EMAIL_FAILURES) {
          const oldest = Number(emailFailRow?.oldest_at || now);
          const retryAfter = Math.max(1, Math.ceil((oldest + SIGNIN_WINDOW_MS - now) / 1000));
          return json(
            { error: "Too many failed sign-in attempts for this account. Please wait 15 minutes and try again." },
            429,
            { "retry-after": String(retryAfter) },
          );
        }
        if (emailFailures >= SIGNIN_EMAIL_BACKOFF_START) {
          const lastAt = Number(emailFailRow?.last_at || 0);
          const exponent = Math.min(10, emailFailures - SIGNIN_EMAIL_BACKOFF_START);
          const backoffMs = Math.min(SIGNIN_BACKOFF_MAX_MS, SIGNIN_BACKOFF_BASE_MS * (2 ** exponent));
          const remainingMs = lastAt + backoffMs - now;
          if (remainingMs > 0) {
            const retryAfter = Math.max(1, Math.ceil(remainingMs / 1000));
            return json(
              { error: "Too many failed sign-in attempts for this account. Please wait and try again." },
              429,
              { "retry-after": String(retryAfter) },
            );
          }
        }
      }
      const row = this._one(
        "SELECT id, email, password_hash FROM users WHERE email = ?",
        email,
      );
      const passwordValid = await verifyPassword(
        password,
        row ? String(row.password_hash) : DUMMY_PASSWORD_HASH,
      );
      if (!row || !passwordValid) {
        if (email || clientIp) {
          this.sql.exec(
            "INSERT INTO login_failures (email, client_ip, attempted_at) VALUES (?, ?, ?)",
            email,
            clientIp,
            now,
          );
        }
        return json({ error: "Invalid email or password." }, 401);
      }
      this.sql.exec("DELETE FROM login_failures WHERE email = ? AND client_ip = ?", email, clientIp);
      return json({ user_id: String(row.id), email: String(row.email) });
    }

    if (url.pathname === "/users/upsert-seed" && request.method === "POST") {
      const email = String(body.email || "").trim().toLowerCase();
      const password = String(body.password || "");
      if (!email || password.length < 8) {
        return json({ error: "Invalid reviewer seed payload." }, 400);
      }
      const passwordHash = await hashPassword(password);
      const existing = this._one("SELECT id FROM users WHERE email = ?", email);
      if (existing) {
        this.sql.exec(
          "UPDATE users SET password_hash = ? WHERE id = ?",
          passwordHash,
          String(existing.id),
        );
        return json({ user_id: String(existing.id), email, created: false });
      }
      const id = randomId("usr");
      this.sql.exec(
        "INSERT INTO users (id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
        id,
        email,
        passwordHash,
        Date.now(),
      );
      return json({ user_id: id, email, created: true }, 201);
    }

    if (url.pathname === "/sessions/create" && request.method === "POST") {
      const userId = String(body.user_id || "");
      const email = String(body.email || "");
      if (!userId || !email) return json({ error: "missing user" }, 400);
      const rawSession = randomToken(32);
      const sessionHash = await sha256Hex(rawSession);
      const now = Date.now();
      this._pruneExpired(now);
      const expiresAt = now + SESSION_TTL_MS;
      this.sql.exec(
        "INSERT INTO sessions (session_hash, user_id, email, expires_at) VALUES (?, ?, ?, ?)",
        sessionHash,
        userId,
        email,
        expiresAt,
      );
      return json({ session_token: rawSession, expires_at: expiresAt });
    }

    if (url.pathname === "/sessions/verify" && request.method === "POST") {
      const rawSession = String(body.session_token || "");
      if (!rawSession) return json({ valid: false });
      const sessionHash = await sha256Hex(rawSession);
      const row = this._one(
        "SELECT user_id, email, expires_at FROM sessions WHERE session_hash = ?",
        sessionHash,
      );
      if (!row || Number(row.expires_at) < Date.now()) {
        return json({ valid: false });
      }
      return json({ valid: true, user_id: String(row.user_id), email: String(row.email) });
    }

    if (url.pathname === "/sessions/revoke" && request.method === "POST") {
      const rawSession = String(body.session_token || "");
      if (rawSession) {
        const sessionHash = await sha256Hex(rawSession);
        this.sql.exec("DELETE FROM sessions WHERE session_hash = ?", sessionHash);
      }
      return json({ ok: true });
    }

    if (url.pathname === "/clients/register" && request.method === "POST") {
      const clientIp = String(body.client_ip || "").trim().slice(0, 128);
      const nowMs = Date.now();
      const rate = this._consumeIpRateLimit("dcr", clientIp, DCR_MAX_PER_IP, DCR_WINDOW_MS, nowMs);
      if (!rate.allowed) {
        return json(
          {
            error: "too_many_requests",
            error_description: "Too many client registration attempts. Please try again later.",
          },
          429,
          { "retry-after": String(rate.retryAfter) },
        );
      }
      const uris = Array.isArray(body.redirect_uris) ? body.redirect_uris : [];
      if (
        uris.length === 0 ||
        uris.length > MAX_REDIRECT_URIS ||
        !uris.every((u) => isValidRedirectUri(u))
      ) {
        return json(
          {
            error: "invalid_redirect_uri",
            error_description: `redirect_uris must contain 1-${MAX_REDIRECT_URIS} valid HTTPS or localhost URIs without credentials.`,
          },
          400,
        );
      }
      const authMethod = ["none", "client_secret_post", "client_secret_basic"].includes(
        body.token_endpoint_auth_method,
      )
        ? body.token_endpoint_auth_method
        : "none";
      this._pruneExpired(nowMs);
      const countRow = this._one("SELECT COUNT(*) AS cnt FROM oauth_clients");
      if (Number(countRow?.cnt || 0) >= MAX_OAUTH_CLIENTS) {
        const overflow = Number(countRow.cnt) - MAX_OAUTH_CLIENTS + 1;
        this.sql.exec(
          `DELETE FROM oauth_clients
           WHERE client_id IN (
             SELECT client_id FROM oauth_clients
             WHERE client_id NOT IN (SELECT DISTINCT client_id FROM tokens)
               AND client_id NOT IN (SELECT DISTINCT client_id FROM auth_codes)
               AND client_id NOT IN (SELECT DISTINCT client_id FROM auth_requests)
             ORDER BY created_at ASC
             LIMIT ?
           )`,
          overflow,
        );
        const afterRow = this._one("SELECT COUNT(*) AS cnt FROM oauth_clients");
        if (Number(afterRow?.cnt || 0) >= MAX_OAUTH_CLIENTS) {
          return json({ error: "too_many_clients" }, 429);
        }
      }
      const clientId = randomId("rmc");
      const clientName = String(body.client_name || "MCP Client").slice(0, 120);
      const now = Math.floor(nowMs / 1000);
      let clientSecret = null;
      let clientSecretHash = null;
      if (authMethod !== "none") {
        clientSecret = randomToken(32);
        clientSecretHash = await sha256Hex(clientSecret);
      }
      this.sql.exec(
        `INSERT INTO oauth_clients
         (client_id, client_name, redirect_uris_json, token_endpoint_auth_method, client_secret_hash, created_at)
         VALUES (?, ?, ?, ?, ?, ?)`,
        clientId,
        clientName,
        JSON.stringify(uris.map((u) => u.trim())),
        authMethod,
        clientSecretHash,
        now,
      );
      const resp = {
        client_id: clientId,
        client_id_issued_at: now,
        client_name: clientName,
        redirect_uris: uris.map((u) => u.trim()),
        grant_types: ["authorization_code", "refresh_token"],
        response_types: ["code"],
        token_endpoint_auth_method: authMethod,
      };
      if (clientSecret) {
        resp.client_secret = clientSecret;
        resp.client_secret_expires_at = 0;
      }
      return json(resp, 201);
    }

    if (url.pathname === "/clients/get" && request.method === "POST") {
      const clientId = String(body.client_id || "");
      const row = this._one(
        "SELECT client_id, client_name, redirect_uris_json, token_endpoint_auth_method FROM oauth_clients WHERE client_id = ?",
        clientId,
      );
      if (!row) return json({ found: false }, 404);
      return json({
        found: true,
        client_id: String(row.client_id),
        client_name: String(row.client_name),
        redirect_uris: JSON.parse(String(row.redirect_uris_json)),
        token_endpoint_auth_method: String(row.token_endpoint_auth_method),
      });
    }

    if (url.pathname === "/codes/issue" && request.method === "POST") {
      const code = randomToken(32);
      const codeHash = await sha256Hex(code);
      const scopes = normalizeScopes(body.scope).join(" ");
      this.sql.exec(
        `INSERT INTO auth_codes
         (code_hash, client_id, user_id, redirect_uri, scope, code_challenge, resource, expires_at, used_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)`,
        codeHash,
        String(body.client_id || ""),
        String(body.user_id || ""),
        String(body.redirect_uri || ""),
        scopes,
        String(body.code_challenge || ""),
        normalizeResource(body.resource),
        Date.now() + AUTH_CODE_TTL_MS,
      );
      return json({ code });
    }

    if (url.pathname === "/codes/exchange" && request.method === "POST") {
      const code = String(body.code || "");
      const clientId = String(body.client_id || "");
      const clientSecret = body.client_secret ? String(body.client_secret) : null;
      const redirectUri = String(body.redirect_uri || "");
      const codeVerifier = String(body.code_verifier || "");
      const requestedResource = normalizeResource(body.resource);
      const codeHash = await sha256Hex(code);
      const now = Date.now();

      const row = this._one("SELECT * FROM auth_codes WHERE code_hash = ?", codeHash);
      if (!row || row.used_at !== null || Number(row.expires_at) < now) {
        return json({ error: "invalid_grant", error_description: "Authorization code is invalid or expired." }, 400);
      }
      if (String(row.client_id) !== clientId || String(row.redirect_uri) !== redirectUri) {
        return json({ error: "invalid_grant", error_description: "Client or redirect_uri mismatch." }, 400);
      }
      const storedResource = String(row.resource || "");
      if (requestedResource && storedResource && requestedResource !== storedResource) {
        return json({ error: "invalid_target", error_description: "Resource mismatch." }, 400);
      }

      const client = this._one(
        "SELECT token_endpoint_auth_method, client_secret_hash FROM oauth_clients WHERE client_id = ?",
        clientId,
      );
      const clientAuthErr = await this._verifyClientAuth(
        client,
        clientSecret,
        body.token_endpoint_auth_method ? String(body.token_endpoint_auth_method) : "",
      );
      if (clientAuthErr) return clientAuthErr;

      const pkceOk = await verifyPkceS256(codeVerifier, String(row.code_challenge || ""));
      if (!pkceOk) {
        return json({ error: "invalid_grant", error_description: "PKCE S256 verification failed." }, 400);
      }

      // Atomic conditional single-use consumption prevents TOCTOU replay across awaits.
      const consumed = this.sql
        .exec(
          "UPDATE auth_codes SET used_at = ? WHERE code_hash = ? AND used_at IS NULL AND expires_at >= ? RETURNING code_hash",
          Date.now(),
          codeHash,
          Date.now(),
        )
        .toArray();
      if (consumed.length !== 1) {
        return json({ error: "invalid_grant", error_description: "Authorization code already used or expired." }, 400);
      }

      const accessToken = randomToken(32);
      const refreshToken = randomToken(32);
      const accessHash = await sha256Hex(accessToken);
      const refreshHash = await sha256Hex(refreshToken);
      const audience = storedResource || requestedResource || "";
      const issuedAt = Date.now();

      this.sql.exec(
        `INSERT INTO tokens (token_hash, token_type, user_id, client_id, scope, resource, expires_at, revoked_at)
         VALUES (?, 'access', ?, ?, ?, ?, ?, NULL)`,
        accessHash,
        String(row.user_id),
        clientId,
        String(row.scope),
        audience,
        issuedAt + ACCESS_TOKEN_TTL_MS,
      );
      this.sql.exec(
        `INSERT INTO tokens (token_hash, token_type, user_id, client_id, scope, resource, expires_at, revoked_at)
         VALUES (?, 'refresh', ?, ?, ?, ?, ?, NULL)`,
        refreshHash,
        String(row.user_id),
        clientId,
        String(row.scope),
        audience,
        issuedAt + REFRESH_TOKEN_TTL_MS,
      );

      return json({
        access_token: accessToken,
        token_type: "Bearer",
        expires_in: Math.floor(ACCESS_TOKEN_TTL_MS / 1000),
        refresh_token: refreshToken,
        scope: String(row.scope),
      });
    }

    if (url.pathname === "/tokens/refresh" && request.method === "POST") {
      const refreshToken = String(body.refresh_token || "");
      const clientId = String(body.client_id || "");
      const clientSecret = body.client_secret ? String(body.client_secret) : null;
      const requestedResource = normalizeResource(body.resource);
      const refreshHash = await sha256Hex(refreshToken);
      const now = Date.now();
      const row = this._one(
        "SELECT * FROM tokens WHERE token_hash = ? AND token_type = 'refresh'",
        refreshHash,
      );
      if (!row || row.revoked_at !== null || Number(row.expires_at) < now) {
        return json({ error: "invalid_grant", error_description: "Refresh token is invalid or expired." }, 400);
      }
      if (clientId && String(row.client_id) !== clientId) {
        return json({ error: "invalid_grant", error_description: "Client mismatch." }, 400);
      }
      const storedResource = String(row.resource || "");
      if (requestedResource && storedResource && requestedResource !== storedResource) {
        return json({ error: "invalid_target", error_description: "Resource mismatch." }, 400);
      }
      const client = this._one(
        "SELECT token_endpoint_auth_method, client_secret_hash FROM oauth_clients WHERE client_id = ?",
        String(row.client_id),
      );
      const clientAuthErr = await this._verifyClientAuth(
        client,
        clientSecret,
        body.token_endpoint_auth_method ? String(body.token_endpoint_auth_method) : "",
      );
      if (clientAuthErr) return clientAuthErr;

      // Atomic conditional single-use refresh token rotation prevents concurrent replay.
      const rotated = this.sql
        .exec(
          "UPDATE tokens SET revoked_at = ? WHERE token_hash = ? AND token_type = 'refresh' AND revoked_at IS NULL AND expires_at >= ? RETURNING token_hash",
          Date.now(),
          refreshHash,
          Date.now(),
        )
        .toArray();
      if (rotated.length !== 1) {
        return json({ error: "invalid_grant", error_description: "Refresh token already rotated or expired." }, 400);
      }

      const nextAccess = randomToken(32);
      const nextRefresh = randomToken(32);
      const nextAccessHash = await sha256Hex(nextAccess);
      const nextRefreshHash = await sha256Hex(nextRefresh);
      const issuedAt = Date.now();
      this.sql.exec(
        `INSERT INTO tokens (token_hash, token_type, user_id, client_id, scope, resource, expires_at, revoked_at)
         VALUES (?, 'access', ?, ?, ?, ?, ?, NULL)`,
        nextAccessHash,
        String(row.user_id),
        String(row.client_id),
        String(row.scope),
        storedResource,
        issuedAt + ACCESS_TOKEN_TTL_MS,
      );
      this.sql.exec(
        `INSERT INTO tokens (token_hash, token_type, user_id, client_id, scope, resource, expires_at, revoked_at)
         VALUES (?, 'refresh', ?, ?, ?, ?, ?, NULL)`,
        nextRefreshHash,
        String(row.user_id),
        String(row.client_id),
        String(row.scope),
        storedResource,
        issuedAt + REFRESH_TOKEN_TTL_MS,
      );
      return json({
        access_token: nextAccess,
        token_type: "Bearer",
        expires_in: Math.floor(ACCESS_TOKEN_TTL_MS / 1000),
        refresh_token: nextRefresh,
        scope: String(row.scope),
      });
    }

    if (url.pathname === "/tokens/verify" && request.method === "POST") {
      const token = String(body.access_token || "");
      const expectedResource = normalizeResource(body.resource);
      if (!token) return json({ valid: false }, 401);
      const tokenHash = await sha256Hex(token);
      const row = this._one(
        "SELECT * FROM tokens WHERE token_hash = ? AND token_type = 'access'",
        tokenHash,
      );
      if (!row || row.revoked_at !== null || Number(row.expires_at) < Date.now()) {
        return json({ valid: false }, 401);
      }
      const storedResource = String(row.resource || "");
      if (storedResource && expectedResource && storedResource !== expectedResource) {
        const storedOrigin = storedResource.replace(/\/mcp$/, "");
        const expectedOrigin = expectedResource.replace(/\/mcp$/, "");
        if (storedOrigin !== expectedOrigin) {
          return json({ valid: false, reason: "resource_mismatch" }, 401);
        }
      }
      return json({
        valid: true,
        user_id: String(row.user_id),
        client_id: String(row.client_id),
        scopes: String(row.scope || "").split(/\s+/).filter(Boolean),
      });
    }

    return json({ error: "not_found" }, 404);
  }
}
