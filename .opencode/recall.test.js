import test from "node:test";
import assert from "node:assert/strict";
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

test("memory_read/thread/open use bounded paging, encode ids, and reject invalid input before fetching", async (t) => {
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
    return Response.json({ text: "slice", url: "https://dashboard.example/m/1" });
  });
  const { tool } = await MemoryHubPlugin({});
  for (const name of ["memory_get", "memory_read", "memory_thread", "memory_open"]) {
    assert.ok(tool[name], name);
  }
  await tool.memory_read.execute({ category: "agent", memoryId: "a/b" });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/a%2Fb/read?offset=0&limit=4000");
  await tool.memory_read.execute({ category: "agent", memoryId: "1", offset: 4000, limit: 16000 });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/1/read?offset=4000&limit=16000");
  await tool.memory_thread.execute({ category: "emails", memoryId: "9" });
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/emails/9/thread?offset=0&limit=10");
  const opened = JSON.parse(await tool.memory_open.execute({ category: "agent", memoryId: "1" }));
  assert.equal(opened.url, "https://dashboard.example/m/1");
  assert.equal(urls.at(-1), "http://127.0.0.1:3112/v1/memories/agent/1/open");

  const sent = urls.length;
  await assert.rejects(tool.memory_read.execute({ category: "agent", memoryId: "1", limit: 16001 }), /between 1 and 16000/);
  await assert.rejects(tool.memory_read.execute({ category: "agent", memoryId: "1", limit: 0 }));
  await assert.rejects(tool.memory_read.execute({ category: "agent", memoryId: "1", offset: -1 }), /offset/);
  await assert.rejects(tool.memory_read.execute({ category: "agent", memoryId: "1", limit: 1.5 }));
  await assert.rejects(tool.memory_thread.execute({ category: "agent", memoryId: "1" }), /emails/);
  await assert.rejects(tool.memory_thread.execute({ category: "emails", memoryId: "1", limit: 31 }), /between 1 and 30/);
  await assert.rejects(tool.memory_open.execute({ category: "", memoryId: "1" }));
  await assert.rejects(tool.memory_open.execute({ category: "agent", memoryId: "" }));
  assert.equal(urls.length, sent);
});

test("refuses unrelated content from a legacy gateway", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  t.mock.method(globalThis, "fetch", async () => Response.json({ results: [{ category: "emails", document: "private" }] }));
  const { tool } = await MemoryHubPlugin({});
  await assert.rejects(tool.memory_recall.execute({ query: "build", profile: "coding" }), /Unexpected/);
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
