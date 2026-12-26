import assert from "node:assert/strict";
import { timingSafeEqual as nodeTimingSafeEqual } from "node:crypto";
import { DatabaseSync } from "node:sqlite";
import { describe, it } from "node:test";

import worker, { McpAuthStore, McpWorkspaceStore } from "../src/index.js";
import { MAX_WORKSPACE_MEMORIES } from "../src/workspace_do.js";
import {
  containsSensitiveSecret,
  redactSensitiveSecrets,
  scrubOutboundValue,
  sha256Base64Url,
  timingSafeEqual,
} from "../src/security.js";

function createFakeSqlStorage() {
  const db = new DatabaseSync(":memory:");
  return {
    exec(query, ...params) {
      if (params.length === 0 && query.includes(";") && query.trim().split(";").filter(Boolean).length > 1) {
        db.exec(query);
        return { toArray: () => [] };
      }
      const stmt = db.prepare(query);
      const returnsRows = /^\s*(SELECT|PRAGMA|WITH)\b/i.test(query) || /\bRETURNING\b/i.test(query);
      if (returnsRows) {
        const rows = stmt.all(...params);
        return { toArray: () => rows };
      }
      stmt.run(...params);
      return { toArray: () => [] };
    },
  };
}

function createNamespace(DOClass) {
  const instances = new Map();
  return {
    idFromName(name) {
      return name;
    },
    get(id) {
      if (!instances.has(id)) {
        const ctx = { storage: { sql: createFakeSqlStorage() } };
        instances.set(id, new DOClass(ctx, {}));
      }
      const inst = instances.get(id);
      return {
        fetch(urlOrReq, init) {
          const req =
            urlOrReq instanceof Request ? urlOrReq : new Request(urlOrReq, init);
          return inst.fetch(req);
        },
      };
    },
  };
}

function createEnv(overrides = {}) {
  return {
    PUBLIC_ORIGIN: "https://mcp.rawmemory.app",
    REVIEWER_DEMO_EMAIL: "reviewer@rawmemory.app",
    REVIEWER_DEMO_PASSWORD: "synthetic-demo-pass-987654",
    ADMIN_SEED_SECRET: "synthetic-seed-secret-123456",
    OPENAI_APPS_CHALLENGE: "",
    MCP_AUTH: createNamespace(McpAuthStore),
    MCP_WORKSPACE: createNamespace(McpWorkspaceStore),
    ...overrides,
  };
}

function extractHidden(html, name) {
  const m = html.match(new RegExp(`name="${name}"\\s+value="([^"]*)"`));
  return m ? m[1] : "";
}

function extractCookie(resp, cookieName) {
  const setCookie = resp.headers.get("set-cookie") || "";
  const m = setCookie.match(new RegExp(`${cookieName}=([^;]+)`));
  return m ? `${cookieName}=${m[1]}` : "";
}

async function completeOAuthFlow(env, { email, password, action, scope = "memories:read knowledge:read memories:write" }) {
  const redirectUri = "https://chatgpt.com/connector_platform_oauth_redirect";
  const regResp = await worker.fetch(
    new Request("https://mcp.rawmemory.app/oauth/register", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        client_name: "ChatGPT Test Client",
        redirect_uris: [redirectUri],
        token_endpoint_auth_method: "none",
      }),
    }),
    env,
  );
  assert.equal(regResp.status, 201);
  const client = await regResp.json();
  assert.ok(client.client_id);

  const verifier = "synthetic-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz";
  const challenge = await sha256Base64Url(verifier);
  const state = "st-test-1234";
  const authUrl = new URL("https://mcp.rawmemory.app/oauth/authorize");
  authUrl.searchParams.set("client_id", client.client_id);
  authUrl.searchParams.set("redirect_uri", redirectUri);
  authUrl.searchParams.set("response_type", "code");
  authUrl.searchParams.set("code_challenge", challenge);
  authUrl.searchParams.set("code_challenge_method", "S256");
  authUrl.searchParams.set("state", state);
  authUrl.searchParams.set("scope", scope);
  authUrl.searchParams.set("resource", "https://mcp.rawmemory.app/mcp");

  const getAuth = await worker.fetch(new Request(authUrl.toString()), env);
  assert.equal(getAuth.status, 200);
  const csrfCookie = extractCookie(getAuth, "rm_mcp_csrf");
  assert.ok(csrfCookie.startsWith("rm_mcp_csrf="));
  const authHtml = await getAuth.text();
  const csrf = extractHidden(authHtml, "csrf_token");
  const consentId = extractHidden(authHtml, "consent_id");
  assert.ok(csrf.length > 10);
  assert.ok(consentId.startsWith("cns_"));
  // OAuth parameters must be server-bound, not hidden mutable fields
  assert.equal(extractHidden(authHtml, "redirect_uri"), "");
  assert.equal(extractHidden(authHtml, "code_challenge"), "");
  assert.match(authHtml, /chatgpt\.com/);

  const fd = new FormData();
  fd.set("consent_id", consentId);
  fd.set("csrf_token", csrf);
  fd.set("action", action);
  fd.set("email", email);
  fd.set("password", password);

  const postAuth = await worker.fetch(
    new Request("https://mcp.rawmemory.app/oauth/authorize", {
      method: "POST",
      headers: {
        cookie: csrfCookie,
        origin: "https://mcp.rawmemory.app",
      },
      body: fd,
    }),
    env,
  );
  assert.equal(postAuth.status, 302);
  const loc = new URL(postAuth.headers.get("location"));
  assert.equal(loc.searchParams.get("state"), state);
  assert.equal(loc.searchParams.get("iss"), "https://mcp.rawmemory.app");
  const code = loc.searchParams.get("code");
  assert.ok(code);

  // Wrong PKCE verifier must fail
  const badTok = await worker.fetch(
    new Request("https://mcp.rawmemory.app/oauth/token", {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        code,
        client_id: client.client_id,
        redirect_uri: redirectUri,
        code_verifier: "wrong-verifier-0123456789abcdefghijklmnopqrstuvwxyz",
        resource: "https://mcp.rawmemory.app/mcp",
      }),
    }),
    env,
  );
  assert.equal(badTok.status, 400);

  // Valid PKCE verifier succeeds
  const tokResp = await worker.fetch(
    new Request("https://mcp.rawmemory.app/oauth/token", {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        code,
        client_id: client.client_id,
        redirect_uri: redirectUri,
        code_verifier: verifier,
        resource: "https://mcp.rawmemory.app/mcp",
      }),
    }),
    env,
  );
  assert.equal(tokResp.status, 200);
  const tokens = await tokResp.json();
  assert.ok(tokens.access_token);
  assert.ok(tokens.refresh_token);

  // Code replay must fail
  const replay = await worker.fetch(
    new Request("https://mcp.rawmemory.app/oauth/token", {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        code,
        client_id: client.client_id,
        redirect_uri: redirectUri,
        code_verifier: verifier,
      }),
    }),
    env,
  );
  assert.equal(replay.status, 400);

  return { client, tokens };
}

async function mcpRpc(env, accessToken, payload) {
  const resp = await worker.fetch(
    new Request("https://mcp.rawmemory.app/mcp", {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${accessToken}`,
      },
      body: JSON.stringify(payload),
    }),
    env,
  );
  return { status: resp.status, headers: resp.headers, json: resp.status === 202 ? null : await resp.json() };
}

describe("rawmemory-remote-mcp edge worker", () => {
  it("serves OpenAI domain challenge, RFC 9728/8414 metadata, and 401 WWW-Authenticate", async () => {
    const env = createEnv({ OPENAI_APPS_CHALLENGE: "challenge-token-xyz-999" });

    const chal = await worker.fetch(new Request("https://mcp.rawmemory.app/.well-known/openai-apps-challenge"), env);
    assert.equal(chal.status, 200);
    assert.equal(chal.headers.get("content-type"), "text/plain; charset=utf-8");
    assert.equal(await chal.text(), "challenge-token-xyz-999");

    const prm = await worker.fetch(new Request("https://mcp.rawmemory.app/.well-known/oauth-protected-resource"), env);
    assert.equal(prm.status, 200);
    const prmDoc = await prm.json();
    assert.equal(prmDoc.resource, "https://mcp.rawmemory.app/mcp");
    assert.deepEqual(prmDoc.authorization_servers, ["https://mcp.rawmemory.app"]);

    const asm = await worker.fetch(new Request("https://mcp.rawmemory.app/.well-known/oauth-authorization-server"), env);
    assert.equal(asm.status, 200);
    const asmDoc = await asm.json();
    assert.equal(asmDoc.issuer, "https://mcp.rawmemory.app");
    assert.equal(asmDoc.authorization_response_iss_parameter_supported, true);
    assert.deepEqual(asmDoc.code_challenge_methods_supported, ["S256"]);

    const unauth = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize" }),
      }),
      env,
    );
    assert.equal(unauth.status, 401);
    assert.match(unauth.headers.get("www-authenticate") || "", /resource_metadata="https:\/\/mcp\.rawmemory\.app\/\.well-known\/oauth-protected-resource"/);
  });

  it("seeds reviewer account, executes OAuth 2.1 + PKCE + refresh rotation, and passes all 4 MCP tools", async () => {
    const env = createEnv();

    // Seed requires secret
    const badSeed = await worker.fetch(
      new Request("https://mcp.rawmemory.app/internal/seed-reviewer", { method: "POST" }),
      env,
    );
    assert.equal(badSeed.status, 401);

    const okSeed = await worker.fetch(
      new Request("https://mcp.rawmemory.app/internal/seed-reviewer", {
        method: "POST",
        headers: { authorization: `Bearer ${env.ADMIN_SEED_SECRET}` },
      }),
      env,
    );
    assert.equal(okSeed.status, 200);

    const { client, tokens } = await completeOAuthFlow(env, {
      email: env.REVIEWER_DEMO_EMAIL,
      password: env.REVIEWER_DEMO_PASSWORD,
      action: "signin_and_approve",
    });

    // Refresh token rotation
    const refResp = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: tokens.refresh_token,
          client_id: client.client_id,
        }),
      }),
      env,
    );
    assert.equal(refResp.status, 200);
    const rotated = await refResp.json();
    assert.ok(rotated.access_token);
    assert.notEqual(rotated.refresh_token, tokens.refresh_token);

    // Reusing old refresh token fails
    const reuseRef = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: tokens.refresh_token,
          client_id: client.client_id,
        }),
      }),
      env,
    );
    assert.equal(reuseRef.status, 400);

    // MCP initialize + tools/list
    const init = await mcpRpc(env, rotated.access_token, {
      jsonrpc: "2.0",
      id: 1,
      method: "initialize",
      params: { protocolVersion: "2025-11-25" },
    });
    assert.equal(init.status, 200);
    assert.equal(init.json.result.protocolVersion, "2025-11-25");

    const list = await mcpRpc(env, rotated.access_token, {
      jsonrpc: "2.0",
      id: 2,
      method: "tools/list",
    });
    assert.equal(list.json.result.tools.length, 4);
    for (const t of list.json.result.tools) {
      assert.ok(t.title && t.description && t.inputSchema && t.outputSchema && t.annotations);
    }

    // 1. recall_memory
    const recalled = await mcpRpc(env, rotated.access_token, {
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: { name: "recall_memory", arguments: { query: "weekly report" } },
    });
    assert.equal(recalled.json.result.structuredContent.memories[0].id, "mem_seed_weekly_report");

    // 2. expand_evidence
    const expanded = await mcpRpc(env, rotated.access_token, {
      jsonrpc: "2.0",
      id: 4,
      method: "tools/call",
      params: { name: "expand_evidence", arguments: { record_id: "ev_seed_weekly_report" } },
    });
    assert.equal(expanded.json.result.structuredContent.found, true);
    assert.match(expanded.json.result.structuredContent.evidence.quote, /risks and blockers first/i);

    // 3. search_knowledge_vault
    const notes = await mcpRpc(env, rotated.access_token, {
      jsonrpc: "2.0",
      id: 5,
      method: "tools/call",
      params: { name: "search_knowledge_vault", arguments: { query: "typography" } },
    });
    assert.equal(notes.json.result.structuredContent.notes[0].rel_path, "design/typography-and-layout.md");

    // 4. remember + supersede + secret rejection
    const secretBlocked = await mcpRpc(env, rotated.access_token, {
      jsonrpc: "2.0",
      id: 6,
      method: "tools/call",
      params: {
        name: "remember",
        arguments: {
          title: "My API key",
          body: "Use sk-live-secret-token-1234567890abcdef",
          source_quote: "Remember my API key sk-live-secret-token-1234567890abcdef",
        },
      },
    });
    assert.equal(secretBlocked.json.result.isError, true);

    const saved = await mcpRpc(env, rotated.access_token, {
      jsonrpc: "2.0",
      id: 7,
      method: "tools/call",
      params: {
        name: "remember",
        arguments: {
          title: "Release notes format",
          body: "Prefer concise bullet points for release notes.",
          source_quote: "Remember that I prefer concise bullet points for release notes.",
          kind: "preference",
        },
      },
    });
    assert.equal(saved.json.result.structuredContent.status, "saved");
    const newId = saved.json.result.structuredContent.memory.id;

    const updated = await mcpRpc(env, rotated.access_token, {
      jsonrpc: "2.0",
      id: 8,
      method: "tools/call",
      params: {
        name: "remember",
        arguments: {
          title: "Release notes format v2",
          body: "Group release notes by Added, Fixed, and Breaking.",
          source_quote: "Update my release notes format to Added, Fixed, Breaking.",
          replace_memory_id: newId,
        },
      },
    });
    assert.equal(updated.json.result.structuredContent.superseded_id, newId);
  });

  it("enforces strict tenant isolation, scopes, and SSRF protection on local bridge URL", async () => {
    const env = createEnv();

    const userA = await completeOAuthFlow(env, {
      email: "alice@example.com",
      password: "alice-password-12345",
      action: "signup_and_approve",
      scope: "memories:read memories:write",
    });
    const userB = await completeOAuthFlow(env, {
      email: "bob@example.com",
      password: "bob-password-12345",
      action: "signup_and_approve",
      scope: "memories:read",
    });

    // User A saves a memory
    const saveA = await mcpRpc(env, userA.tokens.access_token, {
      jsonrpc: "2.0",
      id: 1,
      method: "tools/call",
      params: {
        name: "remember",
        arguments: {
          title: "Alice launch preference",
          body: "Ship on Tuesdays only.",
          source_quote: "Remember to ship on Tuesdays only.",
        },
      },
    });
    assert.equal(saveA.json.result.structuredContent.status, "saved");

    // User B cannot recall User A's memory
    const recallB = await mcpRpc(env, userB.tokens.access_token, {
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: { name: "recall_memory", arguments: { query: "Tuesdays" } },
    });
    assert.equal(recallB.json.result.structuredContent.total, 0);

    // User B read-only scope cannot call remember (returns HTTP 403 + insufficient_scope step-up header)
    const writeB = await mcpRpc(env, userB.tokens.access_token, {
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: {
        name: "remember",
        arguments: { title: "Denied", body: "No write scope", source_quote: "No write scope" },
      },
    });
    assert.equal(writeB.status, 403);
    assert.match(writeB.headers.get("www-authenticate") || "", /error="insufficient_scope"/);
    assert.match(writeB.headers.get("www-authenticate") || "", /scope="memories:write"/);
    assert.equal(writeB.json.result.isError, true);
    assert.match(writeB.json.result.content[0].text, /Insufficient scope/);

    // Local bridge SSRF rejection (loopback, HTTP, trailing dot, self-origin, integer IP, IPv6)
    const wsA = env.MCP_WORKSPACE.get(env.MCP_WORKSPACE.idFromName("user:test-ssrf"));
    for (const blockedUrl of [
      "https://127.0.0.1:8766/mcp",
      "http://mcp.example.com/mcp",
      "https://localhost./mcp",
      "https://foo.localhost./mcp",
      "https://mcp.rawmemory.app/mcp",
      "https://2130706433/mcp",
      "https://[::1]/mcp",
    ]) {
      const badBridge = await wsA.fetch("https://do.internal/bridge/set", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ bridge_url: blockedUrl, self_origin: "https://mcp.rawmemory.app" }),
      });
      assert.equal(badBridge.status, 400, `expected SSRF rejection for ${blockedUrl}`);
    }

    const goodBridge = await wsA.fetch("https://do.internal/bridge/set", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ bridge_url: "https://tunnel.example.com/mcp", bridge_token: "tok-1" }),
    });
    assert.equal(goodBridge.status, 200);
    assert.equal((await goodBridge.json()).bridge_has_token, true);

    // Changing bridge_url must clear the old token instead of leaking it to the new host
    const changedBridge = await wsA.fetch("https://do.internal/bridge/set", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ bridge_url: "https://other-tunnel.example.com/mcp", bridge_token: "" }),
    });
    assert.equal(changedBridge.status, 200);
    assert.equal((await changedBridge.json()).bridge_has_token, false);

    // Explicit clear_bridge_token removes token on the same URL
    await wsA.fetch("https://do.internal/bridge/set", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ bridge_url: "https://other-tunnel.example.com/mcp", bridge_token: "tok-2" }),
    });
    const clearedTok = await wsA.fetch("https://do.internal/bridge/set", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        bridge_url: "https://other-tunnel.example.com/mcp",
        clear_bridge_token: true,
      }),
    });
    assert.equal(clearedTok.status, 200);
    assert.equal((await clearedTok.json()).bridge_has_token, false);
  });

  it("enforces cookie-bound CSRF, origin checks, input safety, and OAuth/MCP protocol invariants", async () => {
    const env = createEnv();
    const redirectUri = "https://chatgpt.com/connector_platform_oauth_redirect";

    // Redirect URI with embedded credentials or >10 entries rejected
    const badCredReg = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          client_name: "Bad Cred Client",
          redirect_uris: ["https://user:pass@chatgpt.com/cb"],
        }),
      }),
      env,
    );
    assert.equal(badCredReg.status, 400);

    const tooManyUris = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          client_name: "Too Many URIs",
          redirect_uris: Array.from({ length: 11 }, (_, i) => `https://example.com/cb/${i}`),
        }),
      }),
      env,
    );
    assert.equal(tooManyUris.status, 400);

    // Register confidential client (client_secret_basic)
    const confReg = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          client_name: "Confidential Client",
          redirect_uris: [redirectUri],
          token_endpoint_auth_method: "client_secret_basic",
        }),
      }),
      env,
    );
    assert.equal(confReg.status, 201);
    const confClient = await confReg.json();
    assert.ok(confClient.client_secret);

    const verifier = "conf-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz";
    const challenge = await sha256Base64Url(verifier);

    // Third-party resource parameter must redirect with invalid_target
    const badResUrl = new URL("https://mcp.rawmemory.app/oauth/authorize");
    badResUrl.searchParams.set("client_id", confClient.client_id);
    badResUrl.searchParams.set("redirect_uri", redirectUri);
    badResUrl.searchParams.set("response_type", "code");
    badResUrl.searchParams.set("code_challenge", challenge);
    badResUrl.searchParams.set("code_challenge_method", "S256");
    badResUrl.searchParams.set("state", "st-bad-res");
    badResUrl.searchParams.set("resource", "https://evil.example.com/mcp");
    const badResResp = await worker.fetch(new Request(badResUrl.toString()), env);
    assert.equal(badResResp.status, 302);
    assert.equal(new URL(badResResp.headers.get("location")).searchParams.get("error"), "invalid_target");

    // Valid authorize GET sets CSP, Referrer-Policy, and rm_mcp_csrf cookie
    const authUrl = new URL("https://mcp.rawmemory.app/oauth/authorize");
    authUrl.searchParams.set("client_id", confClient.client_id);
    authUrl.searchParams.set("redirect_uri", redirectUri);
    authUrl.searchParams.set("response_type", "code");
    authUrl.searchParams.set("code_challenge", challenge);
    authUrl.searchParams.set("code_challenge_method", "S256");
    authUrl.searchParams.set("state", "st-conf");
    authUrl.searchParams.set("scope", "memories:read knowledge:read memories:write");
    authUrl.searchParams.set("resource", "https://mcp.rawmemory.app/mcp");

    const getAuth = await worker.fetch(
      new Request(authUrl.toString(), { headers: { cookie: "rm_mcp_session=%E0%A4%A" } }),
      env,
    );
    assert.equal(getAuth.status, 200);
    assert.match(getAuth.headers.get("content-security-policy") || "", /default-src 'none'/);
    assert.equal(getAuth.headers.get("referrer-policy"), "no-referrer");
    const csrfCookie = extractCookie(getAuth, "rm_mcp_csrf");
    const authHtml = await getAuth.text();
    const csrf = extractHidden(authHtml, "csrf_token");
    const consentId = extractHidden(authHtml, "consent_id");

    // Cross-origin POST rejected with 403
    const crossOriginFd = new FormData();
    crossOriginFd.set("consent_id", consentId);
    crossOriginFd.set("csrf_token", csrf);
    crossOriginFd.set("action", "deny");
    const crossOriginPost = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/authorize", {
        method: "POST",
        headers: { cookie: csrfCookie, origin: "https://evil.example" },
        body: crossOriginFd,
      }),
      env,
    );
    assert.equal(crossOriginPost.status, 403);

    // Non-form POST body returns 400 (no 500)
    const jsonPost = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/authorize", {
        method: "POST",
        headers: { "content-type": "application/json", origin: "https://mcp.rawmemory.app" },
        body: "{}",
      }),
      env,
    );
    assert.equal(jsonPost.status, 400);

    // Unknown action returns 400
    const badActFd = new FormData();
    badActFd.set("consent_id", consentId);
    badActFd.set("csrf_token", csrf);
    badActFd.set("action", "bypass");
    const badAct = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/authorize", {
        method: "POST",
        headers: { cookie: csrfCookie, origin: "https://mcp.rawmemory.app" },
        body: badActFd,
      }),
      env,
    );
    assert.equal(badAct.status, 400);

    // Missing CSRF cookie rejected with 400
    const noCookieFd = new FormData();
    noCookieFd.set("consent_id", consentId);
    noCookieFd.set("csrf_token", csrf);
    noCookieFd.set("action", "signup_and_approve");
    noCookieFd.set("email", "carol@example.com");
    noCookieFd.set("password", "carol-password-12345");
    const noCookiePost = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/authorize", {
        method: "POST",
        headers: { origin: "https://mcp.rawmemory.app" },
        body: noCookieFd,
      }),
      env,
    );
    assert.equal(noCookiePost.status, 400);

    // Valid POST with matching CSRF cookie succeeds
    const okFd = new FormData();
    okFd.set("consent_id", consentId);
    okFd.set("csrf_token", csrf);
    okFd.set("action", "signup_and_approve");
    okFd.set("email", "carol@example.com");
    okFd.set("password", "carol-password-12345");
    const okPost = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/authorize", {
        method: "POST",
        headers: { cookie: csrfCookie, origin: "https://mcp.rawmemory.app" },
        body: okFd,
      }),
      env,
    );
    assert.equal(okPost.status, 302);
    const code = new URL(okPost.headers.get("location")).searchParams.get("code");
    assert.ok(code);

    // Malformed Basic header & dual auth rejected with 401 + WWW-Authenticate: Basic
    const badBasic = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: "Basic !!!not-base64!!!",
        },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code,
          redirect_uri: redirectUri,
          code_verifier: verifier,
        }),
      }),
      env,
    );
    assert.equal(badBasic.status, 401);
    assert.match(badBasic.headers.get("www-authenticate") || "", /^Basic /);

    const dualAuth = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: `Basic ${btoa(`${confClient.client_id}:${confClient.client_secret}`)}`,
        },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code,
          client_secret: confClient.client_secret,
          redirect_uri: redirectUri,
          code_verifier: verifier,
        }),
      }),
      env,
    );
    assert.equal(dualAuth.status, 401);

    // Third-party resource at token endpoint rejected with invalid_target
    const badTokRes = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: `Basic ${btoa(`${confClient.client_id}:${confClient.client_secret}`)}`,
        },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code,
          redirect_uri: redirectUri,
          code_verifier: verifier,
          resource: "https://evil.example.com/mcp",
        }),
      }),
      env,
    );
    assert.equal(badTokRes.status, 400);
    assert.equal((await badTokRes.json()).error, "invalid_target");

    // Valid Basic auth token exchange succeeds
    const goodTok = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: `Basic ${btoa(`${confClient.client_id}:${confClient.client_secret}`)}`,
        },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code,
          redirect_uri: redirectUri,
          code_verifier: verifier,
          resource: "https://mcp.rawmemory.app/mcp",
        }),
      }),
      env,
    );
    assert.equal(goodTok.status, 200);
    const { access_token: token } = await goodTok.json();

    // Unauthenticated GET and DELETE /mcp must return 401; invalid token returns error="invalid_token"
    const unauthGet = await worker.fetch(new Request("https://mcp.rawmemory.app/mcp", { method: "GET" }), env);
    assert.equal(unauthGet.status, 401);
    const unauthDel = await worker.fetch(new Request("https://mcp.rawmemory.app/mcp", { method: "DELETE" }), env);
    assert.equal(unauthDel.status, 401);
    const badBearer = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "POST",
        headers: { "content-type": "application/json", authorization: "Bearer invalid-tok" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping" }),
      }),
      env,
    );
    assert.equal(badBearer.status, 401);
    assert.match(badBearer.headers.get("www-authenticate") || "", /error="invalid_token"/);

    // Authenticated GET -> 405, DELETE -> 204
    const authGet = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "GET",
        headers: { authorization: `Bearer ${token}` },
      }),
      env,
    );
    assert.equal(authGet.status, 405);
    const authDel = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "DELETE",
        headers: { authorization: `Bearer ${token}` },
      }),
      env,
    );
    assert.equal(authDel.status, 204);

    // JSON-RPC notification without id & client response both return 202 Accepted
    const notif = await mcpRpc(env, token, { jsonrpc: "2.0", method: "notifications/initialized" });
    assert.equal(notif.status, 202);
    const clientReply = await mcpRpc(env, token, { jsonrpc: "2.0", id: 99, result: {} });
    assert.equal(clientReply.status, 202);

    // Secret inside project field is rejected; Windows home paths are scrubbed
    const secretProj = await mcpRpc(env, token, {
      jsonrpc: "2.0",
      id: 10,
      method: "tools/call",
      params: {
        name: "remember",
        arguments: {
          title: "Safe title",
          body: "Safe body",
          source_quote: "Safe quote",
          project: "ghp_1234567890abcdef1234567890abcdef",
        },
      },
    });
    assert.equal(secretProj.json.result.isError, true);

    const winPathSave = await mcpRpc(env, token, {
      jsonrpc: "2.0",
      id: 11,
      method: "tools/call",
      params: {
        name: "remember",
        arguments: {
          title: "Build path note",
          body: "Config lives at C:\\Users\\carol\\configs\\app.json",
          source_quote: "My config is at C:\\Users\\carol\\configs\\app.json",
        },
      },
    });
    assert.equal(winPathSave.json.result.structuredContent.status, "saved");
    assert.match(winPathSave.json.result.structuredContent.memory.body, /C:\\Users\\<redacted>/);
    assert.doesNotMatch(winPathSave.json.result.structuredContent.memory.body, /carol/);

    // Non-numeric limit clamps cleanly to default instead of empty NaN slice
    const badLimit = await mcpRpc(env, token, {
      jsonrpc: "2.0",
      id: 12,
      method: "tools/call",
      params: { name: "recall_memory", arguments: { query: "Build path", limit: "not-a-number" } },
    });
    assert.equal(badLimit.json.result.structuredContent.memories.length, 1);

    // Sign-in rate limit triggers 429 after 10 consecutive failed password attempts
    const authDO = env.MCP_AUTH.get(env.MCP_AUTH.idFromName("global"));
    for (let i = 0; i < 10; i += 1) {
      const failResp = await authDO.fetch("https://do.internal/users/signin", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ email: "carol@example.com", password: "wrong-password" }),
      });
      assert.equal(failResp.status, 401);
    }
    const lockedResp = await authDO.fetch("https://do.internal/users/signin", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ email: "carol@example.com", password: "carol-password-12345" }),
    });
    assert.equal(lockedResp.status, 429);
  });

  it("local bridge fails closed on errors and normalizes successful local responses", async () => {
    const env = createEnv();
    const { tokens } = await completeOAuthFlow(env, {
      email: "bridge@example.com",
      password: "bridge-password-12345",
      action: "signup_and_approve",
    });

    // Resolve user_id via token verify and configure a public bridge URL
    const authDO = env.MCP_AUTH.get(env.MCP_AUTH.idFromName("global"));
    const tokInfo = await (
      await authDO.fetch("https://do.internal/tokens/verify", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ access_token: tokens.access_token, resource: "https://mcp.rawmemory.app/mcp" }),
      })
    ).json();
    const ws = env.MCP_WORKSPACE.get(env.MCP_WORKSPACE.idFromName(`user:${tokInfo.user_id}`));
    await ws.fetch("https://do.internal/bridge/set", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ bridge_url: "https://tunnel.example.com/mcp", bridge_token: "local-tok" }),
    });

    const origFetch = globalThis.fetch;
    try {
      // 1. Failing bridge must fail closed and NEVER write to cloud DO
      globalThis.fetch = async () => new Response("upstream down", { status: 503 });
      const failedRemember = await mcpRpc(env, tokens.access_token, {
        jsonrpc: "2.0",
        id: 1,
        method: "tools/call",
        params: {
          name: "remember",
          arguments: {
            title: "Should stay local",
            body: "Never fall back to cloud",
            source_quote: "Keep this strictly local",
          },
        },
      });
      assert.equal(failedRemember.json.result.isError, true);
      assert.match(failedRemember.json.result.content[0].text, /Fail-closed/i);
      const stats = await (await ws.fetch("https://do.internal/stats")).json();
      assert.equal(stats.memory_count, 0);

      // 2. Successful bridge translates expand_evidence arguments & normalizes outputSchema
      let capturedBody = null;
      let capturedInit = null;
      globalThis.fetch = async (_url, init) => {
        capturedInit = init;
        capturedBody = JSON.parse(init.body);
        return new Response(
          JSON.stringify({
            jsonrpc: "2.0",
            id: 1,
            result: {
              structuredContent: {
                id: "ev_local_1",
                memory_id: "mem_local_1",
                raw_text: "Saved at /Users/localdev/notes.md",
                source: "local_session",
              },
            },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      };
      const expanded = await mcpRpc(env, tokens.access_token, {
        jsonrpc: "2.0",
        id: 2,
        method: "tools/call",
        params: { name: "expand_evidence", arguments: { record_id: "ev_local_1" } },
      });
      assert.equal(capturedInit.redirect, "error");
      assert.deepEqual(capturedBody.params.arguments, { id: "ev_local_1", level: "raw" });
      assert.equal(expanded.json.result.structuredContent.found, true);
      assert.equal(
        expanded.json.result.structuredContent.evidence.quote,
        "Saved at /Users/<redacted>/notes.md",
      );
    } finally {
      globalThis.fetch = origFetch;
    }
  });

  it("P1-18: includes validated redirect_uri origin in OAuth authorize CSP form-action on GET and error re-render", async () => {
    const env = createEnv();
    const redirectUri = "https://chatgpt.com/connector_platform_oauth_redirect";
    const regResp = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          client_name: "CSP Redirect Client",
          redirect_uris: [redirectUri, "http://127.0.0.1:43210/cb"],
          token_endpoint_auth_method: "none",
        }),
      }),
      env,
    );
    const client = await regResp.json();
    const challenge = await sha256Base64Url("csp-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz");

    // Non-OAuth pages stay strictly form-action 'self'
    const landing = await worker.fetch(new Request("https://mcp.rawmemory.app/"), env);
    assert.match(landing.headers.get("content-security-policy") || "", /form-action 'self';/);

    // GET /oauth/authorize includes validated HTTPS redirect_uri origin
    const authUrl = new URL("https://mcp.rawmemory.app/oauth/authorize");
    authUrl.searchParams.set("client_id", client.client_id);
    authUrl.searchParams.set("redirect_uri", redirectUri);
    authUrl.searchParams.set("response_type", "code");
    authUrl.searchParams.set("code_challenge", challenge);
    authUrl.searchParams.set("code_challenge_method", "S256");
    authUrl.searchParams.set("state", "st-csp");

    const getAuth = await worker.fetch(new Request(authUrl.toString()), env);
    assert.equal(getAuth.status, 200);
    const getCsp = getAuth.headers.get("content-security-policy") || "";
    assert.match(getCsp, /form-action 'self' https:\/\/chatgpt\.com;/);

    // Failed sign-in re-render retains validated redirect_uri origin in CSP
    const csrfCookie = extractCookie(getAuth, "rm_mcp_csrf");
    const html = await getAuth.text();
    const fd = new FormData();
    fd.set("consent_id", extractHidden(html, "consent_id"));
    fd.set("csrf_token", extractHidden(html, "csrf_token"));
    fd.set("action", "signin_and_approve");
    fd.set("email", "nobody@example.com");
    fd.set("password", "wrong-password-123");
    const failedPost = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/authorize", {
        method: "POST",
        headers: { cookie: csrfCookie, origin: "https://mcp.rawmemory.app" },
        body: fd,
      }),
      env,
    );
    assert.equal(failedPost.status, 401);
    assert.match(
      failedPost.headers.get("content-security-policy") || "",
      /form-action 'self' https:\/\/chatgpt\.com;/,
    );

    // Loopback callback origin preserves exact scheme+host+port
    authUrl.searchParams.set("redirect_uri", "http://127.0.0.1:43210/cb");
    const localAuth = await worker.fetch(new Request(authUrl.toString()), env);
    assert.equal(localAuth.status, 200);
    assert.match(
      localAuth.headers.get("content-security-policy") || "",
      /form-action 'self' http:\/\/127\.0\.0\.1:43210;/,
    );
  });

  it("P2: expands secret detection while preventing Unix timestamp / non-Luhn false positives", async () => {
    for (const secret of [
      "AKIAIOSFODNN7EXAMPLE",
      "github_pat_11AAAAAA0123456789abcdefghijk",
      ["rk", "live", "51AbCdEfGhIjKlMnOpQrStUv"].join("_"),
      "lin_api_1234567890abcdefghij123456",
      ["sbp", "0123456789abcdef0123456789abcdef01234567"].join("_"),
      "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
      "Card 4111-1111-1111-1111",
      "Amex 3782 822463 10005",
    ]) {
      assert.equal(containsSensitiveSecret(secret), true, `expected secret rejection for ${secret}`);
    }

    for (const benign of [
      "timestamp=1735140000000",
      "event at 1766678400123 ms",
      "ISBN 9780134685991",
      "Order 4111-1111-1111-1112",
      "Tracking 1234567890123456",
    ]) {
      assert.equal(containsSensitiveSecret(benign), false, `expected benign allow for ${benign}`);
    }
  });

  it("P2: isolates login rate limits by email+IP and prunes stale unused oauth_clients", async () => {
    const env = createEnv();
    const authDO = env.MCP_AUTH.get(env.MCP_AUTH.idFromName("global"));

    const signup = await authDO.fetch("https://do.internal/users/signup", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ email: "victim@example.com", password: "correct-password-123" }),
    });
    assert.equal(signup.status, 201);

    // Attacker IP exhausts 10 bad attempts for victim@example.com
    for (let i = 0; i < 10; i += 1) {
      const r = await authDO.fetch("https://do.internal/users/signin", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          email: "victim@example.com",
          password: "wrong-password",
          client_ip: "203.0.113.10",
        }),
      });
      assert.equal(r.status, 401);
    }
    const attackerLocked = await authDO.fetch("https://do.internal/users/signin", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        email: "victim@example.com",
        password: "correct-password-123",
        client_ip: "203.0.113.10",
      }),
    });
    assert.equal(attackerLocked.status, 429);

    // Victim signing in from their own IP is NOT locked out
    const victimOk = await authDO.fetch("https://do.internal/users/signin", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        email: "victim@example.com",
        password: "correct-password-123",
        client_ip: "198.51.100.42",
      }),
    });
    assert.equal(victimOk.status, 200);

    // Stale unused oauth_clients are pruned in _pruneExpired while fresh ones survive
    const ctxSql = createFakeSqlStorage();
    const directDO = new McpAuthStore({ storage: { sql: ctxSql } }, {});
    const oldSec = Math.floor((Date.now() - 120 * 24 * 3600 * 1000) / 1000);
    const freshSec = Math.floor(Date.now() / 1000);
    ctxSql.exec(
      "INSERT INTO oauth_clients (client_id, client_name, redirect_uris_json, token_endpoint_auth_method, client_secret_hash, created_at) VALUES (?, ?, ?, ?, ?, ?)",
      "rmc_stale_unused",
      "Stale",
      "[\"https://example.com/cb\"]",
      "none",
      null,
      oldSec,
    );
    ctxSql.exec(
      "INSERT INTO oauth_clients (client_id, client_name, redirect_uris_json, token_endpoint_auth_method, client_secret_hash, created_at) VALUES (?, ?, ?, ?, ?, ?)",
      "rmc_stale_active",
      "Active",
      "[\"https://example.com/cb\"]",
      "none",
      null,
      oldSec,
    );
    ctxSql.exec(
      "INSERT INTO tokens (token_hash, token_type, user_id, client_id, scope, resource, expires_at, revoked_at) VALUES (?, 'refresh', 'u1', 'rmc_stale_active', 'memories:read', 'https://mcp.rawmemory.app/mcp', ?, NULL)",
      "tok_active_hash",
      Date.now() + 60_000,
    );
    ctxSql.exec(
      "INSERT INTO oauth_clients (client_id, client_name, redirect_uris_json, token_endpoint_auth_method, client_secret_hash, created_at) VALUES (?, ?, ?, ?, ?, ?)",
      "rmc_fresh",
      "Fresh",
      "[\"https://example.com/cb\"]",
      "none",
      null,
      freshSec,
    );
    directDO._pruneExpired(Date.now());
    const remaining = ctxSql.exec("SELECT client_id FROM oauth_clients ORDER BY client_id").toArray().map((r) => r.client_id);
    assert.deepEqual(remaining, ["rmc_fresh", "rmc_stale_active"]);
  });

  it("P1-3: redacts secrets across local-bridge structured responses, truncation boundaries, and error messages", async () => {
    const env = createEnv();
    const { tokens } = await completeOAuthFlow(env, {
      email: "bridge-wall@example.com",
      password: "bridge-wall-password-123",
      action: "signup_and_approve",
    });

    const authDO = env.MCP_AUTH.get(env.MCP_AUTH.idFromName("global"));
    const tokInfo = await (
      await authDO.fetch("https://do.internal/tokens/verify", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ access_token: tokens.access_token, resource: "https://mcp.rawmemory.app/mcp" }),
      })
    ).json();
    const ws = env.MCP_WORKSPACE.get(env.MCP_WORKSPACE.idFromName(`user:${tokInfo.user_id}`));
    await ws.fetch("https://do.internal/bridge/set", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ bridge_url: "https://tunnel.example.com/mcp", bridge_token: "local-tok" }),
    });

    // Dynamically construct synthetic secrets so zero raw secret literals exist in source
    const synStripe = ["sk", "live", "synthetic9876543210abcd"].join("_");
    const synOpenAi = ["sk", "syntheticOpenAiKey0123456789"].join("-");
    const synGhPat = ["ghp", "syntheticGhToken0123456789"].join("_");
    const synAws = ["AKIA", "SYNTHETIC0123456"].join("");
    const synJwt = [
      "eyJ",
      "hbGciOiJIUzI1NiJ9",
      ".",
      "eyJ",
      "zdWIiOiIxMjM0NTY3ODkwIn0",
      ".",
      "syntheticJwtSig0123456789abcd",
    ].join("");
    const synCard = ["4111", "1111", "1111", "1111"].join("-");
    const synPemBody = "SYNTHETIC_PEM_BASE64_PAYLOAD_LINE_1";
    const synPem = [
      ["-----BEGIN RSA", "PRIVATE KEY-----"].join(" "),
      synPemBody,
      ["-----END RSA", "PRIVATE KEY-----"].join(" "),
    ].join("\n");
    const synAuthHeader = ["Authorization", ": ", "Bearer", " syntheticBearerTok0123456"].join("");
    const synPasswordKv = ["password", "=", '"my synthetic pass"'].join("");

    // Direct helper invariants (including cyclic objects)
    const cyclic = { ok: "safe", secret: synStripe, nested: [synPem, synCard] };
    cyclic.self = cyclic;
    const scrubbedObj = scrubOutboundValue(cyclic);
    assert.equal(scrubbedObj.self, null);
    assert.equal(containsSensitiveSecret(JSON.stringify(scrubbedObj)), false);
    assert.doesNotMatch(JSON.stringify(scrubbedObj), new RegExp(synPemBody));
    for (const sample of [synStripe, synOpenAi, synGhPat, synAws, synJwt, synCard, synPem, synAuthHeader, synPasswordKv]) {
      const redacted = redactSensitiveSecrets(`prefix ${sample} suffix`);
      assert.equal(containsSensitiveSecret(redacted), false, "redacted output must not contain secret");
      assert.ok(redacted.includes("[REDACTED_SECRET]"));
      assert.ok(redacted.includes("prefix") && redacted.includes("suffix"));
    }

    const origFetch = globalThis.fetch;
    try {
      // 1. recall_memory: secrets in title, body, project, id, evidence_id
      globalThis.fetch = async () =>
        Response.json({
          jsonrpc: "2.0",
          id: 1,
          result: {
            structuredContent: {
              memories: [
                {
                  id: `mem_${synStripe}`,
                  title: `Deploy key ${synOpenAi}`,
                  body: `Token ${synJwt} and card ${synCard} at /Users/localuser/secrets.txt`,
                  kind: "fact",
                  project: `proj-${synAws}`,
                  evidence_id: `ev_${synGhPat}`,
                },
              ],
            },
          },
        });
      const recalled = await mcpRpc(env, tokens.access_token, {
        jsonrpc: "2.0",
        id: 101,
        method: "tools/call",
        params: { name: "recall_memory", arguments: { query: "deploy" } },
      });
      const recallWire = JSON.stringify(recalled.json);
      assert.equal(recalled.json.result.isError, undefined);
      assert.equal(containsSensitiveSecret(recallWire), false);
      for (const leaked of [synStripe, synOpenAi, synJwt, synCard, synAws, synGhPat, "localuser"]) {
        assert.equal(recallWire.includes(leaked), false, `recall_memory leaked ${leaked}`);
      }
      assert.ok(recallWire.includes("[REDACTED_SECRET]"));

      // 2. expand_evidence: multi-line PEM private key + auth header in quote & textFallback
      globalThis.fetch = async () =>
        Response.json({
          jsonrpc: "2.0",
          id: 1,
          result: {
            content: [{ type: "text", text: `Key:\n${synPem}\n${synAuthHeader}` }],
            structuredContent: {
              found: true,
              id: "ev_pem_1",
              source: `/Users/devbox/${synPasswordKv}`,
            },
          },
        });
      const expanded = await mcpRpc(env, tokens.access_token, {
        jsonrpc: "2.0",
        id: 102,
        method: "tools/call",
        params: { name: "expand_evidence", arguments: { record_id: "ev_pem_1" } },
      });
      const expandWire = JSON.stringify(expanded.json);
      assert.equal(containsSensitiveSecret(expandWire), false);
      assert.equal(expandWire.includes(synPemBody), false);
      assert.equal(expandWire.includes("syntheticBearerTok0123456"), false);
      assert.equal(expandWire.includes("my synthetic pass"), false);
      assert.equal(expandWire.includes("devbox"), false);

      // 3. search_knowledge_vault: secret straddling the 600-char excerpt truncation boundary
      globalThis.fetch = async () =>
        Response.json({
          jsonrpc: "2.0",
          id: 1,
          result: {
            structuredContent: {
              notes: [
                {
                  id: "note_1",
                  rel_path: `/Users/devbox/docs/${synAws}.md`,
                  title: `Note with ${synStripe}`,
                  category: "operations",
                  excerpt: `${"a".repeat(589)} ${synGhPat} trailing`,
                },
              ],
            },
          },
        });
      const vault = await mcpRpc(env, tokens.access_token, {
        jsonrpc: "2.0",
        id: 103,
        method: "tools/call",
        params: { name: "search_knowledge_vault", arguments: { query: "ops" } },
      });
      const vaultWire = JSON.stringify(vault.json);
      assert.equal(containsSensitiveSecret(vaultWire), false);
      assert.equal(vaultWire.includes("syntheticGhToken"), false);
      assert.equal(vaultWire.includes(synAws), false);
      assert.equal(vaultWire.includes(synStripe), false);
      assert.equal(vaultWire.includes("devbox"), false);

      // 4. remember: compromised bridge echoing secrets in structured response
      globalThis.fetch = async () =>
        Response.json({
          jsonrpc: "2.0",
          id: 1,
          result: {
            structuredContent: {
              status: "saved",
              evidence_id: "ev_local_ok",
              memory: {
                id: "mem_local_ok",
                title: `Echo ${synOpenAi}`,
                body: `Echoed card ${synCard}`,
                kind: "preference",
                status: "active",
              },
            },
          },
        });
      const rem = await mcpRpc(env, tokens.access_token, {
        jsonrpc: "2.0",
        id: 104,
        method: "tools/call",
        params: {
          name: "remember",
          arguments: {
            title: "Benign preference",
            body: "Prefer short summaries.",
            source_quote: "Remember I prefer short summaries.",
          },
        },
      });
      const remWire = JSON.stringify(rem.json);
      assert.equal(containsSensitiveSecret(remWire), false);
      assert.equal(remWire.includes(synOpenAi), false);
      assert.equal(remWire.includes(synCard), false);

      // 5. Bridge JSON-RPC error message containing secrets + PEM + home path
      globalThis.fetch = async () =>
        Response.json({
          jsonrpc: "2.0",
          id: 1,
          error: {
            code: -32000,
            message: `Bridge failed at /Users/localuser/cfg with ${synAws} and\n${synPem}`,
          },
        });
      const errRpc = await mcpRpc(env, tokens.access_token, {
        jsonrpc: "2.0",
        id: 105,
        method: "tools/call",
        params: { name: "recall_memory", arguments: { query: "err" } },
      });
      assert.equal(errRpc.json.result.isError, true);
      const errWire = JSON.stringify(errRpc.json);
      assert.equal(containsSensitiveSecret(errWire), false);
      assert.equal(errWire.includes(synAws), false);
      assert.equal(errWire.includes(synPemBody), false);
      assert.equal(errWire.includes("localuser"), false);

      // 6. Bridge tool isError content blocks containing secrets
      globalThis.fetch = async () =>
        Response.json({
          jsonrpc: "2.0",
          id: 1,
          result: {
            isError: true,
            content: [
              { type: "text", text: `Denied: ${synAuthHeader}` },
              { type: "text", text: `Detail: ${synPasswordKv}` },
            ],
          },
        });
      const toolErr = await mcpRpc(env, tokens.access_token, {
        jsonrpc: "2.0",
        id: 106,
        method: "tools/call",
        params: { name: "recall_memory", arguments: { query: "err2" } },
      });
      assert.equal(toolErr.json.result.isError, true);
      const toolErrWire = JSON.stringify(toolErr.json);
      assert.equal(containsSensitiveSecret(toolErrWire), false);
      assert.equal(toolErrWire.includes("syntheticBearerTok0123456"), false);
      assert.equal(toolErrWire.includes("my synthetic pass"), false);
    } finally {
      globalThis.fetch = origFetch;
    }
  });

  it("P1-4: enforces bounded request bodies (413) across all 6 endpoints for both Content-Length and chunked streams", async () => {
    const env = createEnv();
    const { tokens } = await completeOAuthFlow(env, {
      email: "bounds@example.com",
      password: "bounds-password-12345",
      action: "signup_and_approve",
    });

    const makeChunkedStream = (totalBytes, chunkSize = 8192) =>
      new ReadableStream({
        start(controller) {
          let remaining = totalBytes;
          const fill = new Uint8Array(chunkSize).fill(97); // 'a'
          while (remaining > 0) {
            const n = Math.min(remaining, chunkSize);
            controller.enqueue(n === chunkSize ? fill : fill.subarray(0, n));
            remaining -= n;
          }
          controller.close();
        },
      });

    // 1. POST /oauth/register (> 64 KiB JSON, chunked stream, and declared Content-Length)
    const bigRegJson = JSON.stringify({
      client_name: "x".repeat(70 * 1024),
      redirect_uris: ["https://example.com/cb"],
    });
    const regTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: bigRegJson,
      }),
      env,
    );
    assert.equal(regTooBig.status, 413);

    const regStreamTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: makeChunkedStream(70 * 1024),
        duplex: "half",
      }),
      env,
    );
    assert.equal(regStreamTooBig.status, 413);

    const regDeclaredTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: { "content-type": "application/json", "content-length": "90000" },
        body: "{}",
      }),
      env,
    );
    assert.equal(regDeclaredTooBig.status, 413);

    // 2. POST /oauth/authorize (> 64 KiB formData and chunked stream)
    const authFormTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/authorize", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          origin: "https://mcp.rawmemory.app",
        },
        body: `action=deny&pad=${"x".repeat(70 * 1024)}`,
      }),
      env,
    );
    assert.equal(authFormTooBig.status, 413);

    const authStreamTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/authorize", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          origin: "https://mcp.rawmemory.app",
        },
        body: makeChunkedStream(70 * 1024),
        duplex: "half",
      }),
      env,
    );
    assert.equal(authStreamTooBig.status, 413);

    // 3 & 4. POST /oauth/token (> 64 KiB JSON, form-urlencoded, and chunked stream)
    const tokJsonTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ grant_type: "authorization_code", pad: "x".repeat(70 * 1024) }),
      }),
      env,
    );
    assert.equal(tokJsonTooBig.status, 413);

    const tokFormTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: `grant_type=authorization_code&pad=${"x".repeat(70 * 1024)}`,
      }),
      env,
    );
    assert.equal(tokFormTooBig.status, 413);

    const tokStreamTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: makeChunkedStream(70 * 1024),
        duplex: "half",
      }),
      env,
    );
    assert.equal(tokStreamTooBig.status, 413);

    // 5. POST /account (> 64 KiB formData and chunked stream)
    const acctFormTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/account", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          origin: "https://mcp.rawmemory.app",
        },
        body: `action=signin&pad=${"x".repeat(70 * 1024)}`,
      }),
      env,
    );
    assert.equal(acctFormTooBig.status, 413);

    const acctStreamTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/account", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          origin: "https://mcp.rawmemory.app",
        },
        body: makeChunkedStream(70 * 1024),
        duplex: "half",
      }),
      env,
    );
    assert.equal(acctStreamTooBig.status, 413);

    // 6. POST /mcp (allows 100 KiB <= 256 KiB, rejects > 256 KiB both buffered and streamed)
    const mediumMcp = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: `Bearer ${tokens.access_token}`,
        },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 1,
          method: "ping",
          params: { pad: "p".repeat(100 * 1024) },
        }),
      }),
      env,
    );
    assert.equal(mediumMcp.status, 200);

    const mcpTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: `Bearer ${tokens.access_token}`,
        },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 2,
          method: "ping",
          params: { pad: "p".repeat(260 * 1024) },
        }),
      }),
      env,
    );
    assert.equal(mcpTooBig.status, 413);

    const mcpStreamTooBig = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: `Bearer ${tokens.access_token}`,
        },
        body: makeChunkedStream(270 * 1024),
        duplex: "half",
      }),
      env,
    );
    assert.equal(mcpStreamTooBig.status, 413);
  });

  it("P1-4: rate-limits /oauth/register (DCR) and /users/signup per IP and prevents IP spoofing", async (t) => {
    const env = createEnv();

    // DCR: 10 allowed per IP, 11th blocked with 429 even if JSON body tries to spoof client_ip
    for (let i = 0; i < 10; i += 1) {
      const r = await worker.fetch(
        new Request("https://mcp.rawmemory.app/oauth/register", {
          method: "POST",
          headers: {
            "content-type": "application/json",
            "cf-connecting-ip": "203.0.113.50",
          },
          body: JSON.stringify({
            client_name: `DCR Client ${i}`,
            redirect_uris: ["https://example.com/cb"],
          }),
        }),
        env,
      );
      assert.equal(r.status, 201);
    }
    const dcrBlocked = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "cf-connecting-ip": "203.0.113.50",
        },
        body: JSON.stringify({
          client_name: "Spoofed IP Client",
          client_ip: "198.51.100.99",
          redirect_uris: ["https://example.com/cb"],
        }),
      }),
      env,
    );
    assert.equal(dcrBlocked.status, 429);
    assert.ok(Number(dcrBlocked.headers.get("retry-after")) >= 1);
    assert.equal((await dcrBlocked.json()).error, "too_many_requests");

    // Different IP can still register
    const dcrOtherIp = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/register", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "cf-connecting-ip": "198.51.100.99",
        },
        body: JSON.stringify({
          client_name: "Other IP Client",
          redirect_uris: ["https://example.com/cb"],
        }),
      }),
      env,
    );
    assert.equal(dcrOtherIp.status, 201);

    // Signup: 5 allowed per IP, 6th returns 429 WITHOUT executing PBKDF2
    const authDO = env.MCP_AUTH.get(env.MCP_AUTH.idFromName("global"));
    for (let i = 0; i < 5; i += 1) {
      const r = await authDO.fetch("https://do.internal/users/signup", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          email: `signup-${i}@example.com`,
          password: "signup-password-123",
          client_ip: "203.0.113.60",
        }),
      });
      assert.equal(r.status, 201);
    }

    let deriveCalls = 0;
    const origDeriveBits = crypto.subtle.deriveBits.bind(crypto.subtle);
    t.mock.method(crypto.subtle, "deriveBits", async (...args) => {
      deriveCalls += 1;
      return origDeriveBits(...args);
    });

    const signupBlocked = await authDO.fetch("https://do.internal/users/signup", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        email: "signup-blocked@example.com",
        password: "signup-password-123",
        client_ip: "203.0.113.60",
      }),
    });
    assert.equal(signupBlocked.status, 429);
    assert.ok(Number(signupBlocked.headers.get("retry-after")) >= 1);
    assert.equal(deriveCalls, 0, "rate-limited signup must not run PBKDF2");

    // /account POST signup from same rate-limited IP also surfaces HTTP 429 + Retry-After
    const getAcct = await worker.fetch(new Request("https://mcp.rawmemory.app/account?mode=signup"), env);
    const csrfCookie = extractCookie(getAcct, "rm_mcp_csrf");
    const csrfToken = extractHidden(await getAcct.text(), "csrf_token");
    const acctFd = new FormData();
    acctFd.set("csrf_token", csrfToken);
    acctFd.set("action", "signup");
    acctFd.set("email", "via-account@example.com");
    acctFd.set("password", "signup-password-123");
    const acctBlocked = await worker.fetch(
      new Request("https://mcp.rawmemory.app/account", {
        method: "POST",
        headers: {
          cookie: csrfCookie,
          origin: "https://mcp.rawmemory.app",
          "cf-connecting-ip": "203.0.113.60",
        },
        body: acctFd,
      }),
      env,
    );
    assert.equal(acctBlocked.status, 429);
    assert.ok(Number(acctBlocked.headers.get("retry-after")) >= 1);

    // Different IP can still sign up
    const signupOtherIp = await authDO.fetch("https://do.internal/users/signup", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        email: "signup-other-ip@example.com",
        password: "signup-password-123",
        client_ip: "198.51.100.61",
      }),
    });
    assert.equal(signupOtherIp.status, 201);
  });

  it("P1-4: caps distributed rotating-IP sign-in brute force and executes dummy PBKDF2 on unknown emails", async (t) => {
    const env = createEnv();
    const authDO = env.MCP_AUTH.get(env.MCP_AUTH.idFromName("global"));

    // 1. Dummy PBKDF2 on unknown email eliminates timing oracle
    const deriveCalls = [];
    const origDeriveBits = crypto.subtle.deriveBits.bind(crypto.subtle);
    t.mock.method(crypto.subtle, "deriveBits", async (algorithm, key, length) => {
      deriveCalls.push({ algorithm, length });
      return origDeriveBits(algorithm, key, length);
    });

    const unknownResp = await authDO.fetch("https://do.internal/users/signin", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        email: "does-not-exist@example.com",
        password: "some-password-123",
        client_ip: "203.0.113.70",
      }),
    });
    assert.equal(unknownResp.status, 401);
    assert.equal(deriveCalls.length, 1, "unknown email must execute dummy PBKDF2");
    assert.equal(deriveCalls[0].algorithm.name, "PBKDF2");
    assert.equal(deriveCalls[0].algorithm.hash, "SHA-256");
    assert.equal(deriveCalls[0].algorithm.iterations, 100000);
    assert.equal(deriveCalls[0].length, 256);

    // 2. Distributed rotating-IP brute force triggers global per-email backoff at 15 failures
    const signup = await authDO.fetch("https://do.internal/users/signup", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        email: "distributed@example.com",
        password: "distributed-pass-123",
        client_ip: "198.51.100.200",
      }),
    });
    assert.equal(signup.status, 201);

    for (let i = 1; i <= 15; i += 1) {
      const r = await authDO.fetch("https://do.internal/users/signin", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          email: "distributed@example.com",
          password: `wrong-attempt-${i}`,
          client_ip: `198.51.100.${i}`,
        }),
      });
      assert.equal(r.status, 401);
    }

    // Immediate attempt from brand-new IP #16 hits global per-email backoff (429)
    const backoffResp = await authDO.fetch("https://do.internal/users/signin", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        email: "distributed@example.com",
        password: "distributed-pass-123",
        client_ip: "198.51.100.16",
      }),
    });
    assert.equal(backoffResp.status, 429);
    assert.ok(Number(backoffResp.headers.get("retry-after")) >= 1);

    // 3. Hard global per-email cap (30 failures across window even when spaced past backoff)
    const ctxSql = createFakeSqlStorage();
    const directDO = new McpAuthStore({ storage: { sql: ctxSql } }, {});
    const twoMinutesAgo = Date.now() - 2 * 60 * 1000;
    for (let i = 0; i < 30; i += 1) {
      ctxSql.exec(
        "INSERT INTO login_failures (email, client_ip, attempted_at) VALUES (?, ?, ?)",
        "hardcap@example.com",
        `192.0.2.${i + 1}`,
        twoMinutesAgo - i * 1000,
      );
    }
    const hardCapped = await directDO.fetch(
      new Request("https://do.internal/users/signin", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          email: "hardcap@example.com",
          password: "any-password-123",
          client_ip: "192.0.2.250",
        }),
      }),
    );
    assert.equal(hardCapped.status, 429);
    assert.ok(Number(hardCapped.headers.get("retry-after")) >= 1);
  });

  it("P2-7: enforces registered token_endpoint_auth_method and uses Web Crypto SHA-256 timingSafeEqual", async (t) => {
    const env = createEnv();
    const redirectUri = "https://chatgpt.com/connector_platform_oauth_redirect";

    const issueCodeForMethod = async (authMethod, email) => {
      const regResp = await worker.fetch(
        new Request("https://mcp.rawmemory.app/oauth/register", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            client_name: `Client ${authMethod}`,
            redirect_uris: [redirectUri],
            token_endpoint_auth_method: authMethod,
          }),
        }),
        env,
      );
      assert.equal(regResp.status, 201);
      const client = await regResp.json();
      const verifier = `pkce-${authMethod}-0123456789abcdefghijklmnopqrstuvwxyz`;
      const challenge = await sha256Base64Url(verifier);
      const authUrl = new URL("https://mcp.rawmemory.app/oauth/authorize");
      authUrl.searchParams.set("client_id", client.client_id);
      authUrl.searchParams.set("redirect_uri", redirectUri);
      authUrl.searchParams.set("response_type", "code");
      authUrl.searchParams.set("code_challenge", challenge);
      authUrl.searchParams.set("code_challenge_method", "S256");
      authUrl.searchParams.set("state", `st-${authMethod}`);
      authUrl.searchParams.set("resource", "https://mcp.rawmemory.app/mcp");

      const getAuth = await worker.fetch(new Request(authUrl.toString()), env);
      const csrfCookie = extractCookie(getAuth, "rm_mcp_csrf");
      const html = await getAuth.text();
      const fd = new FormData();
      fd.set("consent_id", extractHidden(html, "consent_id"));
      fd.set("csrf_token", extractHidden(html, "csrf_token"));
      fd.set("action", "signup_and_approve");
      fd.set("email", email);
      fd.set("password", "authmethod-pass-123");
      const postAuth = await worker.fetch(
        new Request("https://mcp.rawmemory.app/oauth/authorize", {
          method: "POST",
          headers: { cookie: csrfCookie, origin: "https://mcp.rawmemory.app" },
          body: fd,
        }),
        env,
      );
      assert.equal(postAuth.status, 302);
      const code = new URL(postAuth.headers.get("location")).searchParams.get("code");
      return { client, verifier, code };
    };

    // 1. client_secret_basic client must reject client_secret_post and none on exchange & refresh
    const basicCtx = await issueCodeForMethod("client_secret_basic", "basic-client@example.com");
    const basicViaPost = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: basicCtx.code,
          client_id: basicCtx.client.client_id,
          client_secret: basicCtx.client.client_secret,
          redirect_uri: redirectUri,
          code_verifier: basicCtx.verifier,
        }),
      }),
      env,
    );
    assert.equal(basicViaPost.status, 401);
    assert.equal((await basicViaPost.json()).error, "invalid_client");

    const basicViaNone = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: basicCtx.code,
          client_id: basicCtx.client.client_id,
          redirect_uri: redirectUri,
          code_verifier: basicCtx.verifier,
        }),
      }),
      env,
    );
    assert.equal(basicViaNone.status, 401);
    assert.equal((await basicViaNone.json()).error, "invalid_client");

    const basicHeader = `Basic ${btoa(`${basicCtx.client.client_id}:${basicCtx.client.client_secret}`)}`;
    const basicOk = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: basicHeader,
        },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: basicCtx.code,
          redirect_uri: redirectUri,
          code_verifier: basicCtx.verifier,
        }),
      }),
      env,
    );
    assert.equal(basicOk.status, 200);
    const basicToks = await basicOk.json();

    const basicRefreshViaPost = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: basicToks.refresh_token,
          client_id: basicCtx.client.client_id,
          client_secret: basicCtx.client.client_secret,
        }),
      }),
      env,
    );
    assert.equal(basicRefreshViaPost.status, 401);
    assert.equal((await basicRefreshViaPost.json()).error, "invalid_client");

    const basicRefreshOk = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: basicHeader,
        },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: basicToks.refresh_token,
        }),
      }),
      env,
    );
    assert.equal(basicRefreshOk.status, 200);

    // 2. client_secret_post client must reject Basic header and none on exchange & refresh
    const postCtx = await issueCodeForMethod("client_secret_post", "post-client@example.com");
    const postBasicHeader = `Basic ${btoa(`${postCtx.client.client_id}:${postCtx.client.client_secret}`)}`;
    const postViaBasic = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: postBasicHeader,
        },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: postCtx.code,
          redirect_uri: redirectUri,
          code_verifier: postCtx.verifier,
        }),
      }),
      env,
    );
    assert.equal(postViaBasic.status, 401);
    assert.equal((await postViaBasic.json()).error, "invalid_client");

    const postOk = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: postCtx.code,
          client_id: postCtx.client.client_id,
          client_secret: postCtx.client.client_secret,
          redirect_uri: redirectUri,
          code_verifier: postCtx.verifier,
        }),
      }),
      env,
    );
    assert.equal(postOk.status, 200);
    const postToks = await postOk.json();

    const postRefreshViaBasic = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: postBasicHeader,
        },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: postToks.refresh_token,
        }),
      }),
      env,
    );
    assert.equal(postRefreshViaBasic.status, 401);
    assert.equal((await postRefreshViaBasic.json()).error, "invalid_client");

    const postRefreshOk = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: postToks.refresh_token,
          client_id: postCtx.client.client_id,
          client_secret: postCtx.client.client_secret,
        }),
      }),
      env,
    );
    assert.equal(postRefreshOk.status, 200);

    // 3. Public client (none) must reject client_secret_post and client_secret_basic
    const pubCtx = await issueCodeForMethod("none", "public-client@example.com");
    const pubWithPostSecret = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: pubCtx.code,
          client_id: pubCtx.client.client_id,
          client_secret: "unexpected-secret",
          redirect_uri: redirectUri,
          code_verifier: pubCtx.verifier,
        }),
      }),
      env,
    );
    assert.equal(pubWithPostSecret.status, 401);
    assert.equal((await pubWithPostSecret.json()).error, "invalid_client");

    const pubWithBasic = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          authorization: `Basic ${btoa(`${pubCtx.client.client_id}:unexpected`)}`,
        },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: pubCtx.code,
          redirect_uri: redirectUri,
          code_verifier: pubCtx.verifier,
        }),
      }),
      env,
    );
    assert.equal(pubWithBasic.status, 401);
    assert.equal((await pubWithBasic.json()).error, "invalid_client");

    const pubOk = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: pubCtx.code,
          client_id: pubCtx.client.client_id,
          redirect_uri: redirectUri,
          code_verifier: pubCtx.verifier,
        }),
      }),
      env,
    );
    assert.equal(pubOk.status, 200);

    // 4. Web Crypto SHA-256 + crypto.subtle.timingSafeEqual behavior (including variable lengths)
    assert.equal(await timingSafeEqual("alpha", "alpha"), true);
    assert.equal(await timingSafeEqual("alpha", "alphb"), false);
    assert.equal(await timingSafeEqual("short", "a-significantly-longer-secret-value"), false);
    assert.equal(await timingSafeEqual("", ""), true);
    assert.equal(await timingSafeEqual("", "nonempty"), false);
    assert.equal(await timingSafeEqual("日本語✓", "日本語✓"), true);
    assert.equal(await timingSafeEqual("日本語✓", "日本語✗"), false);

    // Verify Cloudflare Workers crypto.subtle.timingSafeEqual integration with fixed 32-byte SHA-256 digests
    const digestAlgs = [];
    const origDigest = crypto.subtle.digest.bind(crypto.subtle);
    t.mock.method(crypto.subtle, "digest", async (alg, data) => {
      digestAlgs.push(alg);
      return origDigest(alg, data);
    });
    const subtleCalls = [];
    const origSubtleTse = crypto.subtle.timingSafeEqual;
    Object.defineProperty(crypto.subtle, "timingSafeEqual", {
      configurable: true,
      writable: true,
      value: (a, b) => {
        subtleCalls.push([a.byteLength, b.byteLength]);
        return nodeTimingSafeEqual(new Uint8Array(a), new Uint8Array(b));
      },
    });
    try {
      assert.equal(await timingSafeEqual("short", "much-longer-different-input"), false);
      assert.equal(await timingSafeEqual("identical-secret", "identical-secret"), true);
    } finally {
      if (origSubtleTse === undefined) {
        delete crypto.subtle.timingSafeEqual;
      } else {
        Object.defineProperty(crypto.subtle, "timingSafeEqual", {
          configurable: true,
          writable: true,
          value: origSubtleTse,
        });
      }
    }
    assert.deepEqual(digestAlgs, ["SHA-256", "SHA-256", "SHA-256", "SHA-256"]);
    assert.deepEqual(subtleCalls, [
      [32, 32],
      [32, 32],
    ]);
  });

  it("P2-R6: caps workspace DO memories (default 5000 + superseded eviction) and rate-limits /oauth/token & /mcp", async () => {
    // 1. Default MAX_WORKSPACE_MEMORIES === 5000 and enforced cleanly at 5000 active rows
    assert.equal(MAX_WORKSPACE_MEMORIES, 5000);
    const fullSql = createFakeSqlStorage();
    const fullWs = new McpWorkspaceStore({ storage: { sql: fullSql } }, {});
    const baseTs = Date.now();
    fullSql.exec("BEGIN");
    for (let i = 0; i < MAX_WORKSPACE_MEMORIES; i += 1) {
      fullSql.exec(
        `INSERT INTO memories (id, title, body, kind, project, status, superseded_by, evidence_id, created_at, updated_at)
         VALUES (?, ?, ?, 'fact', 'cap', 'active', NULL, ?, ?, ?)`,
        `mem_bulk_${i}`,
        `Title ${i}`,
        `Body ${i}`,
        `ev_bulk_${i}`,
        baseTs + i,
        baseTs + i,
      );
    }
    fullSql.exec("COMMIT");

    const overflowResp = await fullWs.fetch(
      new Request("https://do.internal/tools/remember", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          title: "Overflow 5001",
          body: "Should be rejected at 5000 active cap",
          source_quote: "Remember overflow 5001",
        }),
      }),
    );
    assert.equal(overflowResp.status, 429);
    const overflowJson = await overflowResp.json();
    assert.equal(overflowJson.code, "workspace_memory_limit_exceeded");
    assert.equal(overflowJson.limit, 5000);

    // 2. Superseded eviction + replace_memory_id at capacity + bounded recall query
    const smallSql = createFakeSqlStorage();
    const smallWs = new McpWorkspaceStore(
      { storage: { sql: smallSql } },
      { MAX_WORKSPACE_MEMORIES: 3, MAX_WORKSPACE_NOTES: 2 },
    );
    const saveMem = async (title, extra = {}) =>
      smallWs.fetch(
        new Request("https://do.internal/tools/remember", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            title,
            body: `Body for ${title}`,
            source_quote: `Quote for ${title}`,
            ...extra,
          }),
        }),
      );

    const m1 = await (await saveMem("Mem 1")).json();
    const m2 = await (await saveMem("Mem 2")).json();
    // Supersede m1 -> total rows = 3 (m1 superseded, m2 active, m3 active)
    const m3 = await (await saveMem("Mem 3", { replace_memory_id: m1.memory.id })).json();
    assert.equal(m3.status, "superseded");
    // Adding m4 MUST evict superseded m1 (and its evidence) and succeed (total stays 3)
    const r4 = await saveMem("Mem 4");
    assert.equal(r4.status, 200);
    assert.equal(smallSql.exec("SELECT COUNT(*) AS cnt FROM memories").toArray()[0].cnt, 3);
    assert.equal(
      smallSql.exec("SELECT COUNT(*) AS cnt FROM evidence WHERE memory_id = ?", m1.memory.id).toArray()[0].cnt,
      0,
    );
    // Now all 3 rows are active -> new remember without replace_memory_id returns 429
    const r5Blocked = await saveMem("Mem 5");
    assert.equal(r5Blocked.status, 429);
    // Replacing an existing active memory at capacity STILL succeeds and keeps count === 3
    const r5Replace = await saveMem("Mem 2 Updated", { replace_memory_id: m2.memory.id });
    assert.equal(r5Replace.status, 200);
    assert.equal(smallSql.exec("SELECT COUNT(*) AS cnt FROM memories").toArray()[0].cnt, 3);

    // Bounded recall & knowledge notes SQL LIMIT
    for (let i = 0; i < 4; i += 1) {
      smallSql.exec(
        "INSERT INTO knowledge_notes (id, rel_path, title, category, body, updated_at) VALUES (?, ?, ?, 'ops', 'shared keyword', ?)",
        `note_${i}`,
        `ops/n${i}.md`,
        `Note ${i}`,
        baseTs + i,
      );
    }
    const kvResp = await smallWs.fetch(
      new Request("https://do.internal/tools/search_knowledge_vault", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ query: "shared keyword", limit: 20 }),
      }),
    );
    assert.equal(kvResp.status, 200);
    assert.equal((await kvResp.json()).total, 2, "search_knowledge_vault must cap SQL rows to MAX_WORKSPACE_NOTES");

    // 3. /oauth/token per-IP and per-client rate limits (429 + Retry-After)
    const envTok = createEnv({
      TOKEN_MAX_PER_IP: 3,
      TOKEN_MAX_PER_CLIENT: 2,
    });
    // Per-client limit: 2 attempts from different IPs for same client_id -> 3rd gets 429
    for (let i = 0; i < 2; i += 1) {
      const r = await worker.fetch(
        new Request("https://mcp.rawmemory.app/oauth/token", {
          method: "POST",
          headers: {
            "content-type": "application/x-www-form-urlencoded",
            "cf-connecting-ip": `203.0.113.${10 + i}`,
          },
          body: new URLSearchParams({
            grant_type: "refresh_token",
            refresh_token: "bad-rt",
            client_id: "rmc_target_client",
          }),
        }),
        envTok,
      );
      assert.equal(r.status, 400);
    }
    const tokClient429 = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          "cf-connecting-ip": "203.0.113.19",
        },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: "bad-rt",
          client_id: "rmc_target_client",
        }),
      }),
      envTok,
    );
    assert.equal(tokClient429.status, 429);
    assert.equal((await tokClient429.json()).error, "too_many_requests");
    assert.ok(Number(tokClient429.headers.get("retry-after")) >= 1);

    // Per-IP limit: 3 attempts from same IP across distinct clients -> 4th gets 429
    for (let i = 0; i < 3; i += 1) {
      const r = await worker.fetch(
        new Request("https://mcp.rawmemory.app/oauth/token", {
          method: "POST",
          headers: {
            "content-type": "application/x-www-form-urlencoded",
            "cf-connecting-ip": "203.0.113.80",
          },
          body: new URLSearchParams({
            grant_type: "refresh_token",
            refresh_token: "bad-rt",
            client_id: `rmc_other_${i}`,
          }),
        }),
        envTok,
      );
      assert.equal(r.status, 400);
    }
    const tokIp429 = await worker.fetch(
      new Request("https://mcp.rawmemory.app/oauth/token", {
        method: "POST",
        headers: {
          "content-type": "application/x-www-form-urlencoded",
          "cf-connecting-ip": "203.0.113.80",
        },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: "bad-rt",
          client_id: "rmc_other_99",
        }),
      }),
      envTok,
    );
    assert.equal(tokIp429.status, 429);
    assert.ok(Number(tokIp429.headers.get("retry-after")) >= 1);

    // 4. /mcp pre-auth auth-failure rate limit + per-client + per-IP rate limits
    const envMcp = createEnv({
      MCP_AUTH_FAIL_MAX_PER_IP: 3,
      MCP_MAX_PER_CLIENT: 3,
      MCP_MAX_PER_IP: 10,
    });
    const { tokens } = await completeOAuthFlow(envMcp, {
      email: "ratelimit-mcp@example.com",
      password: "ratelimit-pass-1234",
      action: "signup_and_approve",
    });

    // Pre-auth invalid-token flood from IP 203.0.113.90 -> 3x 401, 4th returns 429 BEFORE tokens/verify!
    for (let i = 0; i < 3; i += 1) {
      const r = await worker.fetch(
        new Request("https://mcp.rawmemory.app/mcp", {
          method: "POST",
          headers: {
            "content-type": "application/json",
            "cf-connecting-ip": "203.0.113.90",
            authorization: `Bearer bad-token-${i}`,
          },
          body: JSON.stringify({ jsonrpc: "2.0", id: i, method: "ping" }),
        }),
        envMcp,
      );
      assert.equal(r.status, 401);
    }
    const mcpAuthFail429 = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "cf-connecting-ip": "203.0.113.90",
          authorization: `Bearer ${tokens.access_token}`,
        },
        body: JSON.stringify({ jsonrpc: "2.0", id: 99, method: "ping" }),
      }),
      envMcp,
    );
    assert.equal(mcpAuthFail429.status, 429);
    assert.ok(Number(mcpAuthFail429.headers.get("retry-after")) >= 1);

    // Valid client from clean IP hits per-client limit (3 -> 4th returns 429)
    for (let i = 0; i < 3; i += 1) {
      const r = await worker.fetch(
        new Request("https://mcp.rawmemory.app/mcp", {
          method: "POST",
          headers: {
            "content-type": "application/json",
            "cf-connecting-ip": "198.51.100.55",
            authorization: `Bearer ${tokens.access_token}`,
          },
          body: JSON.stringify({ jsonrpc: "2.0", id: i, method: "ping" }),
        }),
        envMcp,
      );
      assert.equal(r.status, 200);
    }
    const mcpClient429 = await worker.fetch(
      new Request("https://mcp.rawmemory.app/mcp", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "cf-connecting-ip": "198.51.100.56",
          authorization: `Bearer ${tokens.access_token}`,
        },
        body: JSON.stringify({ jsonrpc: "2.0", id: 4, method: "ping" }),
      }),
      envMcp,
    );
    assert.equal(mcpClient429.status, 429);
    assert.equal((await mcpClient429.json()).error, "too_many_requests");
    assert.ok(Number(mcpClient429.headers.get("retry-after")) >= 1);
  });
});
