import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { describe, it } from "node:test";

import worker, { McpAuthStore, McpWorkspaceStore } from "../src/index.js";
import { containsSensitiveSecret, sha256Base64Url } from "../src/security.js";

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
});
