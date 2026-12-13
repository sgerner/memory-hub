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

test("refuses unrelated content from a legacy gateway", async (t) => {
  process.env.MEMORY_GATEWAY_TOKEN = "test";
  t.mock.method(globalThis, "fetch", async () => Response.json({ results: [{ category: "emails", document: "private" }] }));
  const { tool } = await MemoryHubPlugin({});
  await assert.rejects(tool.memory_recall.execute({ query: "build", profile: "coding" }), /Unexpected/);
});
