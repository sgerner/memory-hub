import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { runExtra, EXTRA_READ_ONLY } from "../bin/extra.js";

async function fixture(t) {
  const calls = [];
  const server = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    calls.push({ method: req.method, url: req.url, authorization: req.headers.authorization, body: raw ? JSON.parse(raw) : undefined });
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(req.url === "/capabilities"
      ? { actor: "test-actor", tools: [{ name: "knowledge", actions: ["search", "read"] }] }
      : { ok: true, path: req.url, body: raw ? JSON.parse(raw) : undefined }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  return { calls, url: `http://127.0.0.1:${server.address().port}` };
}

test("capabilities provides local memory command inventory without a personal token", async () => {
  process.env.MEMOREX_OFFLINE = "0";
  delete process.env.HUB_AGENT_TOKEN;
  delete process.env.HUB_AGENT_URL;
  const output = await runExtra("capabilities");
  assert.equal(output.handled, true);
  assert.ok(output.result.memory.commands.includes("recall"));
  assert.equal(output.result.personal, undefined);
});

test("personal capabilities and agent action use the configured trusted gateway", async (t) => {
  const { calls, url } = await fixture(t);
  process.env.HUB_AGENT_URL = url;
  process.env.HUB_AGENT_TOKEN = "actor-token";
  process.env.HUB_AGENT_TRUSTED_ORIGIN = new URL(url).origin;
  t.after(() => {
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TOKEN;
    delete process.env.HUB_AGENT_TRUSTED_ORIGIN;
  });
  const discovered = await runExtra("capabilities");
  assert.equal(discovered.result.personal.actor, "test-actor");
  const invoked = await runExtra("agent", ["knowledge", "search"], { "args-json": '{"query":"decisions"}' });
  assert.deepEqual(invoked.result.body, { action: "search", args: { query: "decisions" } });
  assert.equal(calls[0].authorization, "Bearer actor-token");
  assert.equal(calls[1].url, "/tools/knowledge");
});

test("batch accepts bounded read-only memory and personal calls", async (t) => {
  const { calls, url } = await fixture(t);
  process.env.HUB_AGENT_URL = url;
  process.env.HUB_AGENT_TOKEN = "actor-token";
  delete process.env.HUB_AGENT_TRUSTED_ORIGIN;
  t.after(() => {
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TOKEN;
  });
  const memoryCalls = [];
  const result = await runExtra("batch", [], {
    "input-json": JSON.stringify([["recall", "project decisions", "--limit", "2"], {
      tool: "knowledge", action: "search", args: { query: "project" },
    }]),
  }, async (argv) => {
    memoryCalls.push(argv);
    return { memory: true };
  });
  assert.equal(result.result.count, 2);
  assert.deepEqual(memoryCalls, [["recall", "project decisions", "--limit", "2"]]);
  assert.equal(calls.length, 1);
  await assert.rejects(runExtra("batch", [], { "input-json": JSON.stringify([["store", "secret"]]) }, async () => ({})), /not read-only/);
  assert.ok(EXTRA_READ_ONLY.memory.includes("history"));
  await assert.rejects(runExtra("batch", [], { "input-json": JSON.stringify([{ tool: "work", action: "create", args: {} }]) }), /not an approved read-only/);
});

test("trusted origin must match exactly and cannot authorize another URL", async (t) => {
  const { url } = await fixture(t);
  process.env.HUB_AGENT_URL = "http://127.0.0.1:9999";
  process.env.HUB_AGENT_TRUSTED_ORIGIN = url;
  process.env.HUB_AGENT_TOKEN = "secret";
  t.after(() => {
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TRUSTED_ORIGIN;
    delete process.env.HUB_AGENT_TOKEN;
  });
  await assert.rejects(runExtra("capabilities"), /does not match/);
});

test("offline mode rejects personal calls and does not reach the gateway", async () => {
  process.env.MEMOREX_OFFLINE = "1";
  process.env.HUB_AGENT_URL = "http://127.0.0.1:1";
  process.env.HUB_AGENT_TOKEN = "actor-token";
  try {
    const capabilities = await runExtra("capabilities");
    assert.equal(capabilities.result.personal.offline, true);
    await assert.rejects(runExtra("agent", ["knowledge", "search"], { "args-json": "{}" }), /offline mode/);
    await assert.rejects(runExtra("batch", [], { "input-json": JSON.stringify([{ tool: "knowledge", action: "search", args: { query: "x" } }]) }), /offline mode/);
  } finally {
    delete process.env.MEMOREX_OFFLINE;
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TOKEN;
  }
});
