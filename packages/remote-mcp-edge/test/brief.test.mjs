import assert from "node:assert/strict";
import { test } from "node:test";
import { handleMcpRpcMessage, TOOL_DEFINITIONS } from "../src/mcp.js";

const stamp = "a".repeat(64);
const origin = "https://reader.example.test";
const url = "https://bridge.example.test/mcp";
const brief = { scope: "brief", project: "orchard", max_tokens: 1000 };
const pin = { record_id: "ev_review", stamp };
const read = "recall_memory";
const expand = "expand_evidence";

function fixture() {
  return {
    as_of_ms: 1722557400000,
    availability: "unknown",
    cloud_privacy_boundary: "shareable_only",
    content_is_untrusted_data: true,
    requires_confirmation: true,
    truncated: false,
    horizon_hours: 24,
    items: [
      { id: "ev_review", stamp, source: "calendar.sample", title: "Paper review",
        project: "orchard", type: "meeting", at: "2024-08-02T10:00+00:00",
        until: "2024-08-02T10:30+00:00", overlaps: ["ev_proof"] },
      { id: "ev_proof", stamp: "b".repeat(64), source: "calendar.sample", title: "Inspect proofs",
        project: "orchard", type: "tentative", at: "2024-08-02T10:20+00:00",
        until: "2024-08-02T10:50+00:00", overlaps: ["ev_review"] },
    ],
  };
}

function evidence() {
  return {
    cloud_privacy_boundary: "shareable_only", content_is_untrusted_data: true,
    id: "ev_review", stamp, t_start: 1722592800000, source: "calendar.sample",
    text: "Use a textured sheet.", offset: 0, next_offset: null,
    session_id: "omit-this-value", actor_ref: "omit-this-value", title: "omit-this-value",
  };
}

function setup(t, bridge = true) {
  const calls = [];
  let cloud = 0;
  const stub = { async fetch(target) {
    if (target === "https://do.internal/bridge/get") {
      return Response.json(bridge ? { bridge_url: url, bridge_token: "fixture" } : {});
    }
    cloud++;
    return Response.json({ memories: [], total: 0 });
  }};
  let reply = () => fixture();
  t.mock.method(globalThis, "fetch", async (target, init) => {
    assert.equal(target, url);
    assert.equal(init.redirect, "error");
    assert.ok(init.signal);
    const message = JSON.parse(init.body);
    calls.push(message.params);
    const payload = reply();
    if (payload instanceof Response) return payload;
    return Response.json({ jsonrpc: "2.0", id: message.id, result: {
      isError: false, structuredContent: payload, content: [{ type: "text", text: "omit-this-value" }],
    }});
  });
  const call = async (name, args, scopes = ["memories:read"]) => handleMcpRpcMessage(
    { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: args } },
    { workspaceStub: stub, scopes, origin },
  );
  return { call, calls, respond(fn) { reply = fn; }, cloud: () => cloud };
}

function closed(result) {
  assert.equal(result?.isError, true);
  assert.equal(result.structuredContent, undefined);
  assert.doesNotMatch(JSON.stringify(result), /omit-this-value|ev_review|orchard|textured sheet|Paper review/);
}

test("brief is an optional read through the existing four tools", async (t) => {
  const h = setup(t);
  assert.equal(TOOL_DEFINITIONS.length, 4);
  const tool = (name) => TOOL_DEFINITIONS.find((d) => d.name === name);
  assert.deepEqual(tool(read).inputSchema.properties.scope.enum, ["brief"]);
  assert.ok(tool(expand).inputSchema.properties.stamp);
  for (const [name, args] of [[read, brief], [expand, pin]]) {
    const denied = await h.call(name, args, ["knowledge:read"]);
    assert.equal(denied.__insufficientScope, "memories:read");
  }
  assert.equal(h.calls.length, 0);
  assert.equal(h.cloud(), 0);
});

test("without a configured bridge there is no fallback to independent cloud memories", async (t) => {
  const h = setup(t, false);
  closed((await h.call(read, brief)).result);
  closed((await h.call(expand, pin)).result);
  assert.equal(h.cloud(), 0);
  await h.call(read, { query: "ordinary" });
  await h.call(expand, { record_id: "ev_normal" });
  assert.equal(h.cloud(), 2);
});

test("an agenda keeps both visible meetings, times and verifiable pins on the text channel", async (t) => {
  const h = setup(t);
  const { result } = await h.call(read, { ...brief, query: "paper" });
  assert.deepEqual(h.calls, [{ name: read, arguments: { ...brief, query: "paper" } }]);
  const body = result.structuredContent;
  assert.equal(body.backend, "local_bridge");
  assert.equal(body.availability, "unknown");
  assert.equal(body.content_is_untrusted_data, true);
  assert.equal(body.requires_confirmation, true);
  assert.equal(body.cloud_privacy_boundary, "shareable_only");
  assert.deepEqual(body.items, fixture().items);
  const text = result.content[0].text;
  assert.ok(text.includes("record_id=ev_review") && text.includes("stamp=" + stamp));
  assert.match(text, /10:30.*overlap/i);
  assert.doesNotMatch(JSON.stringify(result), /omit-this-value/);
  assert.equal(h.cloud(), 0);
});

test("pinned pages use the exact version and requested offset with no neighbor or metadata leak", async (t) => {
  const h = setup(t);
  h.respond(() => ({ ...evidence(), offset: 200, next_offset: 400, text: "x".repeat(200) }));
  const { result } = await h.call(expand, { ...pin, offset: 200, limit: 200 });
  assert.deepEqual(h.calls, [{ name: expand, arguments: { id: pin.record_id, stamp, offset: 200, limit: 200 } }]);
  assert.equal(result.structuredContent.evidence.quote, "x".repeat(200));
  assert.equal(result.structuredContent.evidence.evidence_id, pin.record_id);
  assert.equal(result.structuredContent.stamp, stamp);
  assert.equal(result.structuredContent.next_offset, 400);
  assert.match(result.content[0].text, /next_offset=400/);
  assert.doesNotMatch(JSON.stringify(result), /omit-this-value|session_id|actor_ref/);
  assert.equal(h.cloud(), 0);
});

test("invalid filters and incomplete citations cannot turn into broader reads", async (t) => {
  const h = setup(t);
  for (const invalid of [
    { ...brief, project: " " }, { ...brief, project: null }, { ...brief, max_tokens: 199 },
    { ...brief, max_tokens: "1000" }, { ...brief, scope: "brieff" }, { ...brief, query: {} },
    { ...brief, include_superseded: true }, { max_tokens: 400 }, { ...brief, query: "x".repeat(241) },
  ]) closed((await h.call(read, invalid)).result);
  for (const invalid of [
    { ...pin, record_id: "" }, { ...pin, stamp: null }, { ...pin, stamp: "invalid" },
    { ...pin, offset: -1 }, { ...pin, limit: 4001 }, { ...pin, offset: 1.5 },
    { ...pin, context_before: 2 }, { record_id: "ev_review", offset: 0 },
  ]) closed((await h.call(expand, invalid)).result);
  assert.equal(h.calls.length, 0);
  assert.equal(h.cloud(), 0);
});

test("a paused, unverified or incompatible bridge never becomes an empty schedule", async (t) => {
  const h = setup(t);
  for (const data of [
    { memories: [], total: 0 }, { paused: true, items: [] }, { ...fixture(), paused: true },
    { ...fixture(), cloud_privacy_boundary: undefined }, { ...fixture(), requires_confirmation: false },
    { ...fixture(), content_is_untrusted_data: false }, { ...fixture(), availability: "free" },
    { ...fixture(), items: Array.from({ length: 13 }, () => fixture().items[0]) },
    { ...fixture(), items: [fixture().items[0]] },
    ...[
      { privacy_tier: "local_only" }, { privacy: { tier: "local_only" } }, { project_inferred: true },
      { source: "vault" }, { stamp: "" }, { id: "invalid id" }, { project: "elsewhere" },
      { overlaps: ["omit-this-value"] }, { title: "invalid\nid=other" },
      { until: "2024-08-02T09:59+00:00" }, { type: "private" }, { gap: "unavailable_blob" },
    ].map((change) => {
      const sample = fixture();
      Object.assign(sample.items[0], change);
      return sample;
    }),
  ]) {
    h.respond(() => data);
    closed((await h.call(read, brief)).result);
  }
  for (const change of [
    { cloud_privacy_boundary: "unverified" }, { gap: "unavailable_blob" },
    { id: "ev_other" }, { stamp: "b".repeat(64) }, { offset: 1 }, { next_offset: -1 },
    { next_offset: 0 }, { content_is_untrusted_data: false }, { privacy_tier: "local_only" },
    { context_before: ["omit-this-value"] }, { text: "a".repeat(4001) }, { source: "vault.profile" },
  ]) {
    h.respond(() => ({ ...evidence(), ...change }));
    closed((await h.call(expand, pin)).result);
  }
  assert.equal(h.cloud(), 0);
});

test("bridge diagnostics, malformed envelopes and private strings stay local", async (t) => {
  const h = setup(t);
  for (const response of [
    () => Response.json({ error: { message: "omit-this-value" } }),
    () => Response.json({ result: { isError: true, content: [{ text: "omit-this-value" }] } }),
    () => Response.json({ jsonrpc: "2.0", id: 99, result: { structuredContent: fixture() } }),
    () => new Response("omit-this-value", { status: 401 }), () => new Response("invalid"),
    () => ({ ...fixture(), extra: "a".repeat(1100000) }),
    () => { throw new Error("omit-this-value"); },
  ]) {
    h.respond(response);
    closed((await h.call(read, brief)).result);
    closed((await h.call(expand, pin)).result);
  }
  h.respond(() => ({ ...evidence(), text: "password=omit-this-value" }));
  closed((await h.call(expand, pin)).result);
  h.respond(() => ({ ...evidence(), text: "/home/example-user/file.txt" }));
  const quote = (await h.call(expand, pin)).result.structuredContent.evidence.quote;
  assert.ok(quote.includes("<redacted>") && !quote.includes("example-user"));
  assert.equal(h.cloud(), 0);
});

test("the text copy fits the same budget and only links included rows", async (t) => {
  const h = setup(t);
  const data = fixture();
  const extra = Array.from({ length: 10 }, (_, i) => ({
    id: "ev_work_" + i, stamp, source: "tasks.sample", type: "blocked", project: "orchard",
    title: "等授权，先核对时间。".repeat(10), at: "2024-08-02T07:10+00:00",
  }));
  data.items.push(...extra);
  h.respond(() => data);
  for (const max_tokens of [200, 300, 500, 1000, 4000]) {
    const reply = await h.call(read, { ...brief, max_tokens });
    const body = reply.result.structuredContent;
    assert.equal(body.availability, "unknown");
    const bytes = new TextEncoder().encode(JSON.stringify(reply)).length;
    assert.ok(bytes <= 4 * max_tokens, String(bytes));
    const ids = body.items.map((r) => r.id);
    for (const row of body.items) {
      assert.ok((row.overlaps || []).every((other) => ids.includes(other)));
      assert.ok(reply.result.content[0].text.includes("record_id=" + row.id));
    }
    if (max_tokens < 4000) assert.equal(body.truncated, true);
    if (max_tokens >= 500) assert.ok(body.items.length >= 2);
    if (max_tokens === 4000) assert.equal(body.items.length, 12);
  }
});

test("a real empty brief stays distinguishable from a refusal", async (t) => {
  const h = setup(t);
  h.respond(() => ({ ...fixture(), items: [] }));
  const { result } = await h.call(read, brief);
  assert.deepEqual(result.structuredContent.items, []);
  assert.equal(result.structuredContent.truncated, false);
  assert.match(result.content[0].text, /unknown/i);
  assert.equal(h.cloud(), 0);
});

test("a project brief requires an explicit match on every row", async (t) => {
  const h = setup(t);
  for (const project of [null, undefined, "", "other"]) {
    const data = fixture();
    data.items[1].project = project;
    h.respond(() => data);
    closed((await h.call(read, brief)).result);
  }
  const global = fixture();
  delete global.items[0].project;
  h.respond(() => global);
  assert.equal((await h.call(read, { scope: "brief" })).result.structuredContent.items.length, 2);
});

test("a brief never silently discards a missing version or malformed explicit arguments", async (t) => {
  const h = setup(t);
  for (const invalid of [
    { id: "ev_review", stamp }, { id: "ev_review" }, { project: "orchard", record_id: "ev_review" },
    { record_id: "ev_review", stamp: "", offset: 0 }, { record_id: "ev_review", max_tokens: 200 },
  ]) closed((await h.call(expand, invalid)).result);
  for (const data of [
    { ...fixture(), privacy_tier: "redacted" }, { ...fixture(), paused: true },
    { ...fixture(), items: [null] }, { ...fixture(), items: [false] },
  ]) {
    h.respond(() => data);
    closed((await h.call(read, brief)).result);
  }
  assert.equal(h.cloud(), 0);
});

test("one edition per record and unique overlaps across visible meetings", async (t) => {
  const h = setup(t);
  for (const modify of [
    (data) => data.items[0].overlaps.push(data.items[1].id),
    (data) => data.items.push({ ...data.items[0], type: "due", until: undefined,
      overlaps: undefined, stamp: "c".repeat(64) }),
    (data) => data.items[0].at = "2024-08-01T24:00+00:00",
  ]) {
    const data = fixture();
    modify(data);
    h.respond(() => data);
    closed((await h.call(read, brief)).result);
  }
  const ok = fixture();
  ok.items.push({ type: "decision", at: ok.items[0].at, title: "Proceed", id: "ev_review",
    decision_id: "dec_paper", project: "orchard", stamp });
  h.respond(() => ok);
  assert.equal((await h.call(read, brief)).result.structuredContent.items.length, 3);
});
