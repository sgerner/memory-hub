import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import { MemoryHubPlugin } from "./plugins/memory-hub.js";

test("OpenCode scopes recall and stores without idle or compaction requests", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ results: [] });
  });
  const plugin = await MemoryHubPlugin({ worktree: "/projects/demo" });
  assert.deepEqual(Object.keys(plugin), ["tool"]);
  const { memory_recall, memory_store } = plugin.tool;
  await memory_recall.execute({ query: "policy" });
  assert.deepEqual(requests[0], { query: "policy", categories: ["agent", "code"],
    profile: "coding", project: "demo", compact: true, limit: 3, metadata: {}, include_inactive: false });
  await memory_recall.execute({ query: "receipt", profile: "email" });
  assert.deepEqual(requests[1].categories, ["emails"]);
  assert.equal(requests[1].project, undefined);
  await memory_store.execute({ content: "test preference" });
  assert.equal(requests[2].metadata.project, "demo");
  await assert.rejects(memory_recall.execute({ query: "x".repeat(1001) }));
  assert.equal(requests.length, 3);
});

test("memory_read/thread/open/history/related use bounded paging, encode ids, and reject invalid input before fetching", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  const previousUrl = process.env.MEMORY_GATEWAY_URL;
  process.env.MEMORY_GATEWAY_URL = "http://127.0.0.1:3112";
  t.after(() => {
    if (previousUrl === undefined) delete process.env.MEMORY_GATEWAY_URL;
    else process.env.MEMORY_GATEWAY_URL = previousUrl;
  });
  const historyPayload = {
    category: "agent",
    id: "2",
    items: [
      { category: "agent", id: "1", lifecycle_status: "archived" },
      { category: "agent", id: "2", lifecycle_status: "active" },
    ],
    truncated: true,
    broken_link: true,
  };
  const relatedPayload = {
    requested: { category: "agent", id: "2" },
    related_to: [{ category: "code", id: "10", summary: "Outgoing link" }],
    referenced_by: [{ category: "agent", id: "11", summary: "Incoming backlink" }],
    truncated: false,
  };
  const urls = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    const target = String(url);
    urls.push(target);
    if (target.includes("/history?")) return Response.json(historyPayload);
    if (target.includes("/related?")) return Response.json(relatedPayload);
    return Response.json({ text: "slice", url: "https://dashboard.example/m/1" });
  });
  const { tool } = await MemoryHubPlugin({});
  for (const name of ["memory_get", "memory_read", "memory_thread", "memory_open", "memory_history", "memory_related"]) {
    assert.ok(tool[name], name);
  }
  await assert.rejects(tool.memory_recent.execute({}), /project is required/);
  await tool.memory_recent.execute({ project: "Demo App", limit: 5 });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/recent?project=Demo+App&limit=5");
  await tool.memory_read.execute({ category: "agent", memoryId: "a/b" });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/a%2Fb/read?offset=0&limit=4000");
  await tool.memory_read.execute({ category: "agent", memoryId: "1", offset: 4000, limit: 16000 });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/1/read?offset=4000&limit=16000");
  await tool.memory_thread.execute({ category: "emails", memoryId: "9" });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/emails/9/thread?offset=0&limit=10");
  const opened = JSON.parse(await tool.memory_open.execute({ category: "agent", memoryId: "1" }));
  assert.equal(opened.url, "https://dashboard.example/m/1");
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/1/open");

  const historyDefault = JSON.parse(await tool.memory_history.execute({ category: "agent", memoryId: "2" }));
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/2/history?max_hops=20");
  assert.deepEqual(historyDefault, historyPayload);

  await tool.memory_history.execute({ category: "agent", memoryId: "2", includeDiff: false });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/2/history?max_hops=20");

  const historyCustom = JSON.parse(await tool.memory_history.execute({ category: "agent", memoryId: "a/b", maxHops: 5, includeDiff: true }));
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/a%2Fb/history?max_hops=5&include_diff=true");
  assert.deepEqual(historyCustom, historyPayload);

  const relatedDefault = JSON.parse(await tool.memory_related.execute({ category: "agent", memoryId: "2" }));
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/2/related?limit=20");
  assert.deepEqual(relatedDefault, relatedPayload);

  await tool.memory_related.execute({ category: "agent", memoryId: "2", includeInactive: false });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/2/related?limit=20");

  const relatedCustom = JSON.parse(await tool.memory_related.execute({ category: "agent", memoryId: "a/b", limit: 5, includeInactive: true }));
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/a%2Fb/related?limit=5&include_inactive=true");
  assert.deepEqual(relatedCustom, relatedPayload);

  const sent = urls.length;
  await assert.rejects(tool.memory_read.execute({ category: "agent", memoryId: "1", limit: 16001 }), /between 1 and 16000/);
  await assert.rejects(tool.memory_read.execute({ category: "agent", memoryId: "1", limit: 0 }));
  await assert.rejects(tool.memory_read.execute({ category: "agent", memoryId: "1", offset: -1 }), /offset/);
  await assert.rejects(tool.memory_read.execute({ category: "agent", memoryId: "1", limit: 1.5 }));
  await assert.rejects(tool.memory_thread.execute({ category: "agent", memoryId: "1" }), /emails/);
  await assert.rejects(tool.memory_thread.execute({ category: "emails", memoryId: "1", limit: 31 }), /between 1 and 30/);
  await assert.rejects(tool.memory_open.execute({ category: "", memoryId: "1" }));
  await assert.rejects(tool.memory_open.execute({ category: "agent", memoryId: "" }));
  await assert.rejects(tool.memory_history.execute({ category: "", memoryId: "1" }));
  await assert.rejects(tool.memory_history.execute({ category: "   ", memoryId: "1" }));
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "" }));
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "   " }));
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "1", maxHops: 0 }), /between 1 and 50/);
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "1", maxHops: 51 }), /between 1 and 50/);
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "1", maxHops: 1.5 }), /between 1 and 50/);
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "1", maxHops: "5" }), /between 1 and 50/);
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "1", maxHops: null }), /between 1 and 50/);
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "1", includeDiff: "true" }), /boolean/);
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "1", includeDiff: 1 }), /boolean/);
  await assert.rejects(tool.memory_history.execute({ category: "agent", memoryId: "1", includeDiff: null }), /boolean/);
  await assert.rejects(tool.memory_related.execute({ category: "", memoryId: "1" }));
  await assert.rejects(tool.memory_related.execute({ category: "   ", memoryId: "1" }));
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "" }));
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "   " }));
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "1", limit: 0 }), /between 1 and 50/);
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "1", limit: 51 }), /between 1 and 50/);
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "1", limit: 1.5 }), /between 1 and 50/);
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "1", limit: "5" }), /between 1 and 50/);
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "1", limit: null }), /between 1 and 50/);
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "1", includeInactive: "true" }), /boolean/);
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "1", includeInactive: 1 }), /boolean/);
  await assert.rejects(tool.memory_related.execute({ category: "agent", memoryId: "1", includeInactive: null }), /boolean/);
  assert.equal(urls.length, sent);
});

test("refuses unrelated content from a legacy gateway", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  t.mock.method(globalThis, "fetch", async () => Response.json({ results: [{ category: "emails", document: "private" }] }));
  const { tool } = await MemoryHubPlugin({});
  await assert.rejects(tool.memory_recall.execute({ query: "build", profile: "coding" }), /Unexpected/);
});

test("OpenCode memory_supersede forwards metadata and inheritProjectScope without injecting cwd project", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), body: JSON.parse(init.body) });
    return Response.json({ memory: { id: 42 }, previous: { id: "7", status: "archived" } });
  });
  const { tool } = await MemoryHubPlugin({ worktree: "/projects/repo-a" });

  // Without explicit metadata, cwd project ("repo-a") must NOT be injected so backend inherits original scope.
  await tool.memory_supersede.execute({
    previousCategory: "agent",
    previousId: "7",
    content: "corrected repo-b fact",
  });
  assert.deepEqual(requests[0].body.metadata, {});
  assert.equal("inherit_project_scope" in requests[0].body, false);

  // Explicit metadata and inheritProjectScope are forwarded cleanly.
  await tool.memory_supersede.execute({
    previousCategory: "documents",
    previousId: "9",
    content: "moved fact",
    category: "agent",
    metadata: JSON.stringify({ project: "other-repo", topic: "infra" }),
    inheritProjectScope: false,
  });
  assert.deepEqual(requests[1].body.metadata, { project: "other-repo", topic: "infra" });
  assert.equal(requests[1].body.inherit_project_scope, false);
});


test("OpenCode memory_recall forwards opt-in explain and preserves explanation in compact mode", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  const hitExplanation = {
    matched_via: "lexical",
    vector_score: 0,
    text_score: 0.64,
    recency_multiplier: 1,
    hybrid_score: 0.64,
    cross_encoder_score: null,
    ranked_by: "hybrid",
  };
  const topExplanation = {
    reranker_applied: false,
    lexical_timed_out: false,
    budget_timed_out: false,
    cache_hit: false,
    latency_ms: 48,
  };
  t.mock.method(globalThis, "fetch", async (_, init) => {
    const body = JSON.parse(init.body);
    requests.push(body);
    if (body.explain) {
      return Response.json({
        results: [{ category: "code", id: "mem-2", summary: "Traefik forwardAuth", explanation: hitExplanation }],
        explanation: topExplanation,
      });
    }
    return Response.json({
      results: [{ category: "code", id: "mem-2", summary: "Traefik forwardAuth" }],
    });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });
  const defaultOut = JSON.parse(await tool.memory_recall.execute({ query: "forwardAuth" }));
  assert.equal("explain" in requests[0], false);
  assert.equal("explanation" in defaultOut, false);
  assert.equal("explanation" in defaultOut.results[0], false);

  const explainOut = JSON.parse(await tool.memory_recall.execute({ query: "forwardAuth", explain: true }));
  assert.equal(requests[1].explain, true);
  assert.equal(requests[1].compact, true);
  assert.deepEqual(explainOut.explanation, topExplanation);
  assert.deepEqual(explainOut.results[0].explanation, hitExplanation);
});
test("memory_read/open forward includeInactive and memory_restore posts to restore endpoint", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  const previousUrl = process.env.MEMORY_GATEWAY_URL;
  process.env.MEMORY_GATEWAY_URL = "http://127.0.0.1:3112";
  t.after(() => {
    if (previousUrl === undefined) delete process.env.MEMORY_GATEWAY_URL;
    else process.env.MEMORY_GATEWAY_URL = previousUrl;
  });
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url: String(url), method: init?.method || "GET", body: init?.body ? JSON.parse(init.body) : null });
    return Response.json({ id: "4821", category: "agent", lifecycle_status: "active", success: true });
  });
  const { tool } = await MemoryHubPlugin({});
  assert.ok(tool.memory_restore, "memory_restore should be registered");

  await tool.memory_read.execute({ category: "agent", memoryId: "4821", includeInactive: true });
  assert.equal(calls.at(-1).url, "http://127.0.0.1:3112/v1/memories/agent/4821/read?offset=0&limit=4000&include_inactive=true");

  await tool.memory_open.execute({ category: "agent", memoryId: "4821", includeInactive: true });
  assert.equal(calls.at(-1).url, "http://127.0.0.1:3112/v1/memories/agent/4821/open?include_inactive=true");

  const restored = JSON.parse(await tool.memory_restore.execute({
    category: "agent",
    memoryId: "4821",
    reason: "Archived by mistake",
    sourceAgent: "opencode-audit",
  }));
  assert.equal(restored.success, true);
  assert.deepEqual(calls.at(-1), {
    url: "http://127.0.0.1:3112/v1/memories/agent/4821/restore",
    method: "POST",
    body: { reason: "Archived by mistake", source_agent: "opencode-audit" },
  });

  await assert.rejects(tool.memory_restore.execute({ category: "", memoryId: "4821", reason: "nope" }));
});

test("OpenCode memory_recall parses optional filters (array or JSON) and forwards managed metadata", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ results: [] });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  // Omitting filters preserves legacy payload without a filters key
  await tool.memory_recall.execute({
    query: "policy",
    metadata: JSON.stringify({ memory_kind: "procedure", retention: "durable" }),
  });
  assert.equal("filters" in requests[0], false);
  assert.deepEqual(requests[0].metadata, { memory_kind: "procedure", retention: "durable" });

  // Array filters normalize operator casing and forward to POST /v1/recall
  await tool.memory_recall.execute({
    query: "policy",
    filters: [
      { key: "importance", op: ">=", value: 0.8 },
      { key: "memory_kind", op: "IN", value: ["decision", "procedure"] },
      { key: "archive_reason", op: "=", value: null },
    ],
  });
  assert.deepEqual(requests[1].filters, [
    { key: "importance", op: ">=", value: 0.8 },
    { key: "memory_kind", op: "in", value: ["decision", "procedure"] },
    { key: "archive_reason", op: "=", value: null },
  ]);

  // JSON string filters parse and forward cleanly
  await tool.memory_recall.execute({
    query: "policy",
    filters: JSON.stringify([
      { key: "confidence", op: ">", value: 0.7 },
      { key: "tag", op: "contains", value: "sec" },
    ]),
  });
  assert.deepEqual(requests[2].filters, [
    { key: "confidence", op: ">", value: 0.7 },
    { key: "tag", op: "contains", value: "sec" },
  ]);

  // Invalid filters reject before calling fetch
  const sentBeforeErrors = requests.length;
  await assert.rejects(tool.memory_recall.execute({ query: "policy", filters: "{bad-json" }), /Invalid filters JSON/);
  await assert.rejects(tool.memory_recall.execute({ query: "policy", filters: { key: "importance", op: ">=", value: 0.8 } }), /array/);
  await assert.rejects(tool.memory_recall.execute({ query: "policy", filters: [{ key: "importance", op: "eq", value: 0.8 }] }), /Unsupported filter operator/);
  await assert.rejects(tool.memory_recall.execute({ query: "policy", filters: [{ key: "importance", op: ">=" }] }), /value is required/);
  assert.equal(requests.length, sentBeforeErrors);
});

test("OpenCode memory_recall validates minScore and forwards min_score only when provided", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ results: [] });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  // Schema exposes minScore (0..1, optional)
  assert.equal(tool.memory_recall.args.minScore.safeParse(undefined).success, true);
  assert.equal(tool.memory_recall.args.minScore.safeParse(0).success, true);
  assert.equal(tool.memory_recall.args.minScore.safeParse(0.75).success, true);
  assert.equal(tool.memory_recall.args.minScore.safeParse(1).success, true);
  assert.equal(tool.memory_recall.args.minScore.safeParse(-0.1).success, false);
  assert.equal(tool.memory_recall.args.minScore.safeParse(1.1).success, false);

  // Omitted minScore does not send min_score
  await tool.memory_recall.execute({ query: "policy" });
  assert.equal("min_score" in requests[0], false);

  // minScore: 0 is forwarded (not dropped as falsy)
  await tool.memory_recall.execute({ query: "policy", minScore: 0 });
  assert.equal(requests[1].min_score, 0);

  // Valid fractional and upper-bound minScore values are forwarded
  await tool.memory_recall.execute({ query: "policy", minScore: 0.75 });
  assert.equal(requests[2].min_score, 0.75);
  await tool.memory_recall.execute({ query: "policy", minScore: 1 });
  assert.equal(requests[3].min_score, 1);

  // Invalid minScore values reject before calling fetch
  const sentBeforeErrors = requests.length;
  for (const invalid of [-0.1, 1.1, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, "0.5", true, null]) {
    await assert.rejects(
      tool.memory_recall.execute({ query: "policy", minScore: invalid }),
      /minScore must be a finite number between 0 and 1/
    );
  }
  assert.equal(requests.length, sentBeforeErrors);
});

test("OpenCode tools accept plain-object and JSON-string metadata, avoid mutation, and reject non-objects before fetch", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), method: init?.method || "GET", body: JSON.parse(init.body) });
    return Response.json({ results: [], id: "1" });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  // Schema allows both objects and strings across all four metadata-accepting tools
  for (const name of ["memory_recall", "memory_store", "memory_patch", "memory_supersede"]) {
    assert.equal(tool[name].args.metadata.safeParse({ topic: "infra" }).success, true, name);
    assert.equal(tool[name].args.metadata.safeParse('{"topic":"infra"}').success, true, name);
    assert.equal(tool[name].args.metadata.safeParse(undefined).success, true, name);
  }

  // memory_recall: plain object, JSON string, null/empty/whitespace
  await tool.memory_recall.execute({ query: "policy", metadata: { memory_kind: "decision" } });
  assert.deepEqual(requests.at(-1).body.metadata, { memory_kind: "decision" });
  await tool.memory_recall.execute({ query: "policy", metadata: JSON.stringify({ memory_kind: "fact" }) });
  assert.deepEqual(requests.at(-1).body.metadata, { memory_kind: "fact" });
  for (const empty of [undefined, null, "", "   "]) {
    await tool.memory_recall.execute({ query: "policy", metadata: empty });
    assert.deepEqual(requests.at(-1).body.metadata, {});
  }

  // memory_store: plain object is shallow-copied so project injection does not mutate caller object
  const callerMetadata = { topic: "routing" };
  await tool.memory_store.execute({ content: "remember routing", metadata: callerMetadata });
  assert.deepEqual(requests.at(-1).body.metadata, { topic: "routing", project: "demo" });
  assert.deepEqual(callerMetadata, { topic: "routing" });

  await tool.memory_store.execute({ content: "remember json", metadata: JSON.stringify({ topic: "json" }) });
  assert.deepEqual(requests.at(-1).body.metadata, { topic: "json", project: "demo" });

  // memory_patch: plain object and JSON string
  await tool.memory_patch.execute({ category: "agent", memoryId: "1", metadata: { reviewed: true } });
  assert.deepEqual(requests.at(-1).body.metadata, { reviewed: true });
  await tool.memory_patch.execute({ category: "agent", memoryId: "1", metadata: JSON.stringify({ reviewed: false }) });
  assert.deepEqual(requests.at(-1).body.metadata, { reviewed: false });

  // memory_supersede: plain object and JSON string
  await tool.memory_supersede.execute({
    previousCategory: "agent",
    previousId: "1",
    content: "updated fact",
    metadata: { topic: "infra" },
  });
  assert.deepEqual(requests.at(-1).body.metadata, { topic: "infra" });
  await tool.memory_supersede.execute({
    previousCategory: "agent",
    previousId: "1",
    content: "updated fact 2",
    metadata: JSON.stringify({ topic: "security" }),
  });
  assert.deepEqual(requests.at(-1).body.metadata, { topic: "security" });

  // Non-object and malformed metadata reject before calling fetch across all four tools
  const sentBeforeErrors = requests.length;
  const invalidObjects = ["null", "[1,2]", "42", '"text"', "true", [1, 2], 42, true, Number.NaN];
  for (const bad of invalidObjects) {
    await assert.rejects(tool.memory_recall.execute({ query: "policy", metadata: bad }), /metadata must be a JSON object/);
    await assert.rejects(tool.memory_store.execute({ content: "c", metadata: bad }), /metadata must be a JSON object/);
    await assert.rejects(tool.memory_patch.execute({ category: "agent", memoryId: "1", metadata: bad }), /metadata must be a JSON object/);
    await assert.rejects(
      tool.memory_supersede.execute({ previousCategory: "agent", previousId: "1", content: "c", metadata: bad }),
      /metadata must be a JSON object/
    );
  }
  await assert.rejects(tool.memory_recall.execute({ query: "policy", metadata: "{bad-json" }), /Invalid JSON/);
  await assert.rejects(tool.memory_store.execute({ content: "c", metadata: "{bad-json" }), /Invalid JSON/);
  await assert.rejects(tool.memory_patch.execute({ category: "agent", memoryId: "1", metadata: "{bad-json" }), /Invalid JSON/);
  await assert.rejects(
    tool.memory_supersede.execute({ previousCategory: "agent", previousId: "1", content: "c", metadata: "{bad-json" }),
    /Invalid JSON/
  );
  assert.equal(requests.length, sentBeforeErrors);
});

test("OpenCode memory_recall omits categories for profile=all, accepts custom categories, and validates unconstrained responses", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    const body = JSON.parse(init.body);
    requests.push(body);
    if (body.query === "bad-category") {
      return Response.json({
        results: [{ category: "Invalid!", id: "1", summary: "bad" }],
        searched_categories: ["notes"],
      });
    }
    if (body.query === "bad-searched") {
      return Response.json({
        results: [{ category: "notes", id: "1", summary: "ok" }],
        searched_categories: ["notes", "BadCat"],
      });
    }
    if (body.query === "missing-id") {
      return Response.json({
        results: [{ category: "notes", summary: "no id" }],
        searched_categories: ["notes"],
      });
    }
    if (body.query === "missing-summary") {
      return Response.json({
        results: [{ category: "notes", id: "1" }],
        searched_categories: ["notes"],
      });
    }
    if (body.query === "failed-payload") {
      return Response.json({
        success: false,
        results: [],
      });
    }
    if (body.query === "out-of-scope") {
      return Response.json({
        results: [{ category: "emails", id: "2", summary: "wrong scope" }],
        searched_categories: ["emails"],
      });
    }
    return Response.json({
      results: [
        { category: "agent", id: "1", summary: "agent hit" },
        { category: "notes", id: "2", summary: "custom notes hit" },
      ],
      searched_categories: ["agent", "emails", "code", "notes"],
    });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  const out = JSON.parse(await tool.memory_recall.execute({ query: "deploy checklist", profile: "all" }));
  assert.equal("categories" in requests.at(-1), false);
  assert.equal(requests.at(-1).profile, "all");
  assert.deepEqual(out.searched_categories, ["agent", "emails", "code", "notes"]);
  assert.deepEqual(out.results.map((r) => r.category), ["agent", "notes"]);

  // Explicit categories with profile="all" still send categories and enforce allowlist
  await assert.rejects(
    tool.memory_recall.execute({ query: "out-of-scope", profile: "all", categories: "notes" }),
    /Unexpected recall response/
  );
  assert.deepEqual(requests.at(-1).categories, ["notes"]);

  // Malformed categories, searched_categories, missing IDs, missing compact summary, and success: false are rejected
  for (const badQuery of ["bad-category", "bad-searched", "missing-id", "missing-summary", "failed-payload"]) {
    await assert.rejects(
      tool.memory_recall.execute({ query: badQuery, profile: "all" }),
      /Unexpected recall response/
    );
  }
});

test("OpenCode write tools forward optional relatedTo and enforce 50-item limit", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), method: init.method, body: JSON.parse(init.body) });
    return Response.json({ id: "mem-new", status: "ok" });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  await tool.memory_store.execute({
    content: "Linked decision",
    relatedTo: ["mem-4102", "emails/e-99"],
  });
  assert.deepEqual(requests.at(-1).body.related_to, ["mem-4102", "emails/e-99"]);

  await tool.memory_patch.execute({
    category: "agent",
    memoryId: "mem-9000",
    relatedTo: ["mem-4102", "mem-4108"],
  });
  assert.equal(requests.at(-1).method, "PATCH");
  assert.deepEqual(requests.at(-1).body.related_to, ["mem-4102", "mem-4108"]);

  await tool.memory_supersede.execute({
    previousCategory: "agent",
    previousId: "mem-9000",
    content: "Replacement decision",
    relatedTo: ["mem-4102", "mem-4108", "mem-4115"],
  });
  assert.deepEqual(requests.at(-1).body.related_to, ["mem-4102", "mem-4108", "mem-4115"]);

  const countBefore = requests.length;
  await assert.rejects(
    tool.memory_store.execute({
      content: "Too many links",
      relatedTo: Array.from({ length: 51 }, (_, i) => `mem-${i}`),
    }),
    /at most 50/
  );
  assert.equal(requests.length, countBefore);
});

test("OpenCode memory_store routes dry runs through the preview endpoint", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), body: JSON.parse(init.body) });
    return Response.json({ stored: false });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });
  await tool.memory_store.execute({ content: "Preview only.", dryRun: true });
  assert.match(requests[0].url, /\/v1\/memories\/preview$/);
  assert.equal(requests[0].body.dry_run, true);

  await tool.memory_store.execute({ content: "Persist normally." });
  assert.match(requests[1].url, /\/v1\/memories$/);
});

test("OpenCode memory_supersede forwards importance, confidence, and retention with defaults and range schema", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), method: init.method, body: JSON.parse(init.body) });
    return Response.json({ id: "mem-new", status: "ok" });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  // Explicit values
  await tool.memory_supersede.execute({
    previousCategory: "agent",
    previousId: "42",
    content: "Promoted durable memory",
    retention: "durable",
    importance: 0.95,
    confidence: 0.9,
  });
  assert.equal(requests.at(-1).body.retention, "durable");
  assert.equal(requests.at(-1).body.importance, 0.95);
  assert.equal(requests.at(-1).body.confidence, 0.9);

  // Zero boundary values preserved
  await tool.memory_supersede.execute({
    previousCategory: "agent",
    previousId: "43",
    content: "Zero scored memory",
    retention: "ephemeral",
    importance: 0,
    confidence: 0,
  });
  assert.equal(requests.at(-1).body.retention, "ephemeral");
  assert.equal(requests.at(-1).body.importance, 0);
  assert.equal(requests.at(-1).body.confidence, 0);

  // Omitted values fall back to defaults
  await tool.memory_supersede.execute({
    previousCategory: "agent",
    previousId: "44",
    content: "Default memory",
  });
  assert.equal(requests.at(-1).body.retention, "normal");
  assert.equal(requests.at(-1).body.importance, 0.5);
  assert.equal(requests.at(-1).body.confidence, 0.8);

  // Schema validates importance and confidence bounds [0, 1]
  assert.equal(tool.memory_supersede.args.importance.safeParse(0.95).success, true);
  assert.equal(tool.memory_supersede.args.importance.safeParse(1.5).success, false);
  assert.equal(tool.memory_supersede.args.confidence.safeParse(-0.1).success, false);
  assert.equal(tool.memory_supersede.args.retention.safeParse("durable").success, true);
});

test("OpenCode memory_list accepts optional lifecycleStatus and project and serializes query params", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  const previousUrl = process.env.MEMORY_GATEWAY_URL;
  process.env.MEMORY_GATEWAY_URL = "http://127.0.0.1:3112";
  t.after(() => {
    if (previousUrl === undefined) delete process.env.MEMORY_GATEWAY_URL;
    else process.env.MEMORY_GATEWAY_URL = previousUrl;
  });

  const urls = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    urls.push(String(url));
    return Response.json({ memories: [], category: "agent", limit: 25, offset: 0, include_inactive: false });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  // Omitting optional filters does not inject cwd project or lifecycle_status
  await tool.memory_list.execute({ category: "agent" });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent?limit=25&offset=0&include_inactive=false");

  // Explicit lifecycleStatus and project serialize to query params
  await tool.memory_list.execute({
    category: "agent",
    limit: 15,
    offset: 10,
    lifecycleStatus: "expired",
    project: "memory-hub",
  });
  assert.equal(
    urls.at(-1),
    "http://127.0.0.1:3112/v1/memories/agent?limit=15&offset=10&include_inactive=false&lifecycle_status=expired&project=memory-hub",
  );

  // Schema validates allowed lifecycleStatus enum values
  for (const state of ["active", "archived", "forgotten", "superseded", "expired"]) {
    assert.equal(tool.memory_list.args.lifecycleStatus.safeParse(state).success, true);
  }
  assert.equal(tool.memory_list.args.lifecycleStatus.safeParse("deleted").success, false);
  assert.equal(tool.memory_list.args.project.safeParse("memory-hub").success, true);
});



test("OpenCode names a linked worktree after its main checkout", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  const root = mkdtempSync(join(tmpdir(), "memory-hub-opencode-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const repo = join(root, "main-checkout");
  const worktree = join(root, "fix-something");
  execFileSync("git", ["init", "-q", repo]);
  execFileSync("git", ["-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "--allow-empty", "-m", "init"]);
  execFileSync("git", ["-C", repo, "worktree", "add", "-q", "--detach", worktree]);
  let body;
  t.mock.method(globalThis, "fetch", async (_, init) => {
    body = JSON.parse(init.body);
    return Response.json({ results: [] });
  });
  const plugin = await MemoryHubPlugin({ worktree });
  await plugin.tool.memory_recall.execute({ query: "policy" });
  assert.equal(body.project, basename(repo));

  execFileSync("git", ["-C", repo, "remote", "add", "origin", "https://example.com/team/real-name.git"]);
  const renamed = await MemoryHubPlugin({ worktree });
  await renamed.tool.memory_recall.execute({ query: "policy" });
  assert.equal(body.project, "real-name");
});

test("OpenCode memory_recall skips inferred worktree project when metadata or filters target project", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  t.after(() => {
    delete process.env.MEMORY_HUB_PROJECT;
  });

  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ results: [] });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  // Unfiltered coding recall still attaches inferred worktree project.
  await tool.memory_recall.execute({ query: "policy" });
  assert.equal(requests.at(-1).project, "demo");

  // Non-project metadata/filters still attach inferred worktree project.
  await tool.memory_recall.execute({
    query: "policy",
    metadata: { topic: "infra" },
    filters: [{ key: "tag", op: "=", value: "prod" }],
  });
  assert.equal(requests.at(-1).project, "demo");

  // metadata.project (lowercase or mixed-case, object or JSON string) omits inferred project.
  await tool.memory_recall.execute({ query: "policy", metadata: { project: "other-repo" } });
  assert.equal("project" in requests.at(-1), false);
  assert.deepEqual(requests.at(-1).metadata, { project: "other-repo" });

  await tool.memory_recall.execute({ query: "policy", metadata: JSON.stringify({ Project: "other-repo" }) });
  assert.equal("project" in requests.at(-1), false);
  assert.deepEqual(requests.at(-1).metadata, { Project: "other-repo" });

  // filters targeting project (lowercase or mixed-case, array or JSON string) omit inferred project.
  await tool.memory_recall.execute({
    query: "policy",
    filters: [{ key: "project", op: "=", value: "other-repo" }],
  });
  assert.equal("project" in requests.at(-1), false);

  await tool.memory_recall.execute({
    query: "policy",
    filters: JSON.stringify([{ key: "Project", op: "in", value: ["other-repo", "third-repo"] }]),
  });
  assert.equal("project" in requests.at(-1), false);

  // All four project filter keys (mixed-case, trimmed, object/JSON metadata, array/JSON filters) omit inferred project.
  for (const key of ["repo", "Repository", "  enrichment_project  "]) {
    await tool.memory_recall.execute({ query: "policy", metadata: { [key]: "other-repo" } });
    assert.equal("project" in requests.at(-1), false, `metadata.${key} should omit inferred project`);

    await tool.memory_recall.execute({ query: "policy", metadata: JSON.stringify({ [key]: "other-repo" }) });
    assert.equal("project" in requests.at(-1), false, `JSON metadata.${key} should omit inferred project`);

    await tool.memory_recall.execute({
      query: "policy",
      filters: [{ key, op: "=", value: "other-repo" }],
    });
    assert.equal("project" in requests.at(-1), false, `filters.${key} should omit inferred project`);

    await tool.memory_recall.execute({
      query: "policy",
      filters: JSON.stringify([{ key, op: "=", value: "other-repo" }]),
    });
    assert.equal("project" in requests.at(-1), false, `JSON filters.${key} should omit inferred project`);
  }

  // Explicit args.project still sends top-level project even when metadata/filters/profile/categories bypass default scope.
  for (const args of [
    { query: "policy", project: "forced-repo", metadata: { project: "other-repo" }, filters: [{ key: "project", op: "=", value: "other-repo" }] },
    { query: "policy", project: "forced-repo", profile: "personal" },
    { query: "policy", project: "forced-repo", categories: "emails" },
    { query: "policy", project: "forced-repo", filters: [{ key: "repo", op: "=", value: "other-repo" }] },
  ]) {
    await tool.memory_recall.execute(args);
    assert.equal(requests.at(-1).project, "forced-repo");
  }

  // Configured MEMORY_HUB_PROJECT is used on unfiltered coding recall, but omitted on non-coding profiles,
  // explicit categories, and any of the four project filter keys.
  process.env.MEMORY_HUB_PROJECT = "env-repo";
  const configured = await MemoryHubPlugin({ worktree: "/projects/demo" });

  await configured.tool.memory_recall.execute({ query: "policy" });
  assert.equal(requests.at(-1).project, "env-repo");

  for (const profile of ["personal", "email", "all"]) {
    await configured.tool.memory_recall.execute({ query: "receipt", profile });
    assert.equal("project" in requests.at(-1), false, `profile=${profile} should omit configured project`);
  }

  await configured.tool.memory_recall.execute({ query: "receipt", categories: "emails" });
  assert.equal("project" in requests.at(-1), false, "explicit categories should omit configured project");

  for (const key of ["project", "repo", "repository", "enrichment_project"]) {
    await configured.tool.memory_recall.execute({
      query: "policy",
      metadata: { [key]: "other-repo" },
    });
    assert.equal("project" in requests.at(-1), false, `metadata.${key} should omit configured project`);

    await configured.tool.memory_recall.execute({
      query: "policy",
      filters: [{ key, op: "=", value: "other-repo" }],
    });
    assert.equal("project" in requests.at(-1), false, `filters.${key} should omit configured project`);
  }

  // Explicit args.project still overrides configured MEMORY_HUB_PROJECT on bypassed calls.
  await configured.tool.memory_recall.execute({
    query: "receipt",
    profile: "email",
    project: "forced-repo",
  });
  assert.equal(requests.at(-1).project, "forced-repo");
});

test("OpenCode memory_supersede omits category when unspecified and forwards explicit category", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ memory: { category: "work", id: "2" } });
  });
  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  await tool.memory_supersede.execute({
    previousCategory: "work",
    previousId: "1",
    content: "updated work fact",
  });
  assert.equal(requests[0].previous_category, "work");
  assert.equal("category" in requests[0], false);

  await tool.memory_supersede.execute({
    previousCategory: "work",
    previousId: "1",
    content: "moved to notes",
    category: "notes",
  });
  assert.equal(requests[1].previous_category, "work");
  assert.equal(requests[1].category, "notes");
});

test("OpenCode normalizes MEMORY_HUB_PROJECT and args.project in memory_recall and rejects overlong values", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  delete process.env.MEMORY_HUB_PROFILE;
  delete process.env.MEMORY_HUB_PROJECT;
  t.after(() => {
    delete process.env.MEMORY_HUB_PROJECT;
  });

  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ results: [] });
  });

  // Padded MEMORY_HUB_PROJECT is trimmed for recall and store.
  process.env.MEMORY_HUB_PROJECT = "  env-repo  ";
  const paddedEnv = await MemoryHubPlugin({ worktree: "/projects/demo" });
  await paddedEnv.tool.memory_recall.execute({ query: "policy" });
  assert.equal(requests.at(-1).project, "env-repo");
  await paddedEnv.tool.memory_store.execute({ content: "remember" });
  assert.equal(requests.at(-1).metadata.project, "env-repo");

  // Explicit blank MEMORY_HUB_PROJECT opts out of worktree inference instead of falling back to "demo".
  for (const blank of ["", "   \t\n  "]) {
    process.env.MEMORY_HUB_PROJECT = blank;
    const blankEnv = await MemoryHubPlugin({ worktree: "/projects/demo" });
    await blankEnv.tool.memory_recall.execute({ query: "policy" });
    assert.equal("project" in requests.at(-1), false);
    await blankEnv.tool.memory_store.execute({ content: "remember" });
    assert.equal("project" in requests.at(-1).metadata, false);
  }

  // Padded 200-Unicode-character MEMORY_HUB_PROJECT is accepted after trimming.
  const maxUnicode = "🚀".repeat(200);
  process.env.MEMORY_HUB_PROJECT = `  ${maxUnicode}  `;
  const maxEnv = await MemoryHubPlugin({ worktree: "/projects/demo" });
  await maxEnv.tool.memory_recall.execute({ query: "policy" });
  assert.equal(requests.at(-1).project, maxUnicode);

  // Overlong MEMORY_HUB_PROJECT (> 200 Unicode characters) rejects before calling fetch.
  const sentBeforeOverlongEnv = requests.length;
  process.env.MEMORY_HUB_PROJECT = "x".repeat(201);
  await assert.rejects(
    MemoryHubPlugin({ worktree: "/projects/demo" }),
    /MEMORY_HUB_PROJECT must be at most 200 Unicode characters/,
  );
  assert.equal(requests.length, sentBeforeOverlongEnv);

  // Padded args.project is trimmed; blank args.project omits project instead of falling back to default.
  process.env.MEMORY_HUB_PROJECT = "env-repo";
  const plugin = await MemoryHubPlugin({ worktree: "/projects/demo" });
  await plugin.tool.memory_recall.execute({ query: "policy", project: "  override-repo  " });
  assert.equal(requests.at(-1).project, "override-repo");

  for (const blank of ["", "   "]) {
    await plugin.tool.memory_recall.execute({ query: "policy", project: blank });
    assert.equal("project" in requests.at(-1), false);
  }

  // Padded 200-Unicode-character args.project is accepted after trimming.
  await plugin.tool.memory_recall.execute({ query: "policy", project: `  ${maxUnicode}  ` });
  assert.equal(requests.at(-1).project, maxUnicode);

  // Overlong args.project (> 200 Unicode characters) rejects before calling fetch.
  const sentBeforeOverlongArg = requests.length;
  await assert.rejects(
    plugin.tool.memory_recall.execute({ query: "policy", project: "x".repeat(201) }),
    /project must be at most 200 Unicode characters/,
  );
  assert.equal(requests.length, sentBeforeOverlongArg);
});

test("OpenCode memory_supersede trims padded category and omits blank category", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ memory: { category: "work", id: "2" } });
  });
  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  await tool.memory_supersede.execute({
    previousCategory: "work",
    previousId: "1",
    content: "moved to trimmed notes",
    category: "  notes  ",
  });
  assert.equal(requests.at(-1).category, "notes");

  for (const blank of ["", "   \t\n  "]) {
    await tool.memory_supersede.execute({
      previousCategory: "work",
      previousId: "1",
      content: "keep previous category",
      category: blank,
    });
    assert.equal("category" in requests.at(-1), false);
  }
});

test("OpenCode memory_store skips default project injection for explicit project alias keys and project: null", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  process.env.MEMORY_HUB_PROFILE = "coding";
  process.env.MEMORY_HUB_PROJECT = "repo-a";
  t.after(() => {
    delete process.env.MEMORY_HUB_PROFILE;
    delete process.env.MEMORY_HUB_PROJECT;
  });

  const requests = [];
  t.mock.method(globalThis, "fetch", async (_, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ id: "mem-1", status: "ok" });
  });

  const { tool } = await MemoryHubPlugin({ worktree: "/projects/demo" });

  // Default unscoped case and non-project metadata inject MEMORY_HUB_PROJECT for category="agent".
  await tool.memory_store.execute({ content: "Workspace rule." });
  assert.deepEqual(requests.at(-1).metadata, { project: "repo-a" });

  await tool.memory_store.execute({ content: "Workspace rule with topic.", metadata: { topic: "infra" } });
  assert.deepEqual(requests.at(-1).metadata, { topic: "infra", project: "repo-a" });

  // Explicit repo, repository, enrichment_project, and mixed-case/padded keys suppress default project injection.
  const aliasMetadataCases = [
    { repo: "repo-b" },
    { repository: "org/repo-b" },
    { enrichment_project: "repo-b" },
    { Repo: "repo-b" },
    { "  Repository  ": "org/repo-b" },
    { ENRICHMENT_PROJECT: "repo-b" },
    { Project: "repo-b" },
  ];
  for (const meta of aliasMetadataCases) {
    await tool.memory_store.execute({ content: "Cross-repo rule (object).", metadata: meta });
    assert.deepEqual(requests.at(-1).metadata, meta);
    assert.equal("project" in requests.at(-1).metadata, false, `object metadata should omit project for ${JSON.stringify(meta)}`);

    await tool.memory_store.execute({ content: "Cross-repo rule (JSON).", metadata: JSON.stringify(meta) });
    assert.deepEqual(requests.at(-1).metadata, meta);
    assert.equal("project" in requests.at(-1).metadata, false, `JSON metadata should omit project for ${JSON.stringify(meta)}`);
  }

  // Explicit project: null is preserved (both plain object and JSON string).
  await tool.memory_store.execute({ content: "Global rule (object).", metadata: { project: null, topic: "global" } });
  assert.deepEqual(requests.at(-1).metadata, { project: null, topic: "global" });

  await tool.memory_store.execute({ content: "Global rule (JSON).", metadata: JSON.stringify({ project: null }) });
  assert.deepEqual(requests.at(-1).metadata, { project: null });

  // Non-agent categories do not inject the default project.
  await tool.memory_store.execute({ content: "Non-agent note.", category: "notes" });
  assert.deepEqual(requests.at(-1).metadata, {});
});
