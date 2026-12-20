import assert from "node:assert/strict";
import { mkdtemp, readdir, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { createOfflineRequest, handleOfflineCommand } from "../bin/offline.js";

test("opt-in cache serves bounded non-email reads when gateway is unavailable", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-cache-test-"));
  const old = { cache: process.env.MEMOREX_CACHE_DIR, ttl: process.env.MEMOREX_CACHE_TTL_SEC };
  process.env.MEMOREX_CACHE_DIR = root;
  process.env.MEMOREX_CACHE_TTL_SEC = "60";
  let online = true;
  let calls = 0;
  const wrapped = createOfflineRequest(async () => {
    calls += 1;
    if (!online) throw new Error("gateway unavailable");
    return { items: ["safe"] };
  });
  const config = { url: "https://hub.example", token: "token-a" };
  try {
    assert.deepEqual(await wrapped("/v1/memories/agent?limit=1", "GET", undefined, config), { items: ["safe"] });
    assert.deepEqual(await wrapped("/v1/recall", "POST", { profile: "coding", compact: true, categories: ["agent"] }, config), { items: ["safe"] });
    online = false;
    assert.deepEqual(await wrapped("/v1/memories/agent?limit=1", "GET", undefined, config), { items: ["safe"] });
    process.env.MEMOREX_OFFLINE = "1";
    assert.deepEqual(await wrapped("/v1/recall", "POST", { profile: "coding", compact: true, categories: ["agent"] }, config), { items: ["safe"] });
    await assert.rejects(wrapped("/v1/memories/agent/123/open", "GET", undefined, config), /no network request was made/);
    delete process.env.MEMOREX_OFFLINE;
    await assert.rejects(wrapped("/v1/memories/emails?limit=1", "GET", undefined, config), /gateway unavailable/);
    assert.equal(calls, 3);
  } finally {
    delete process.env.MEMOREX_OFFLINE;
    await rm(root, { recursive: true, force: true });
    if (old.cache === undefined) delete process.env.MEMOREX_CACHE_DIR; else process.env.MEMOREX_CACHE_DIR = old.cache;
    if (old.ttl === undefined) delete process.env.MEMOREX_CACHE_TTL_SEC; else process.env.MEMOREX_CACHE_TTL_SEC = old.ttl;
  }
});

test("offline mode queues store without network and replay quarantines uncertain outcomes", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-queue-test-"));
  const old = process.env.MEMOREX_QUEUE_DIR;
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  let sends = 0;
  const wrapped = createOfflineRequest(async () => { sends += 1; throw new Error("timeout"); });
  const config = { url: "https://hub.example", token: "token-a" };
  try {
    const queued = await wrapped("/v1/memories", "POST", { content: "decision", category: "agent" }, config);
    assert.equal(queued.queued, true);
    assert.equal(sends, 0);
    delete process.env.MEMOREX_OFFLINE;
    const status = await handleOfflineCommand(["offline", "status"], config, async () => ({}));
    assert.deepEqual(status.result, { queued: [queued.id], quarantined: [], completed: [] });
    await assert.rejects(handleOfflineCommand(["offline", "replay"], config, async () => ({})), /usage/);
    const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => { sends += 1; throw new Error("timeout"); });
    assert.equal(replay.result.outcomes[0].status, "quarantined");
    assert.deepEqual((await handleOfflineCommand(["offline", "status"], config)).result.quarantined, [queued.id]);
    const scopedDir = path.join(root, (await readdir(root))[0]);
    assert.equal((await readdir(scopedDir)).filter((name) => name.endsWith(".claimed.json")).length, 1);
  } finally {
    delete process.env.MEMOREX_OFFLINE;
    if (old === undefined) delete process.env.MEMOREX_QUEUE_DIR; else process.env.MEMOREX_QUEUE_DIR = old;
    await rm(root, { recursive: true, force: true });
  }
});

test("concurrent replays send a store once and isolate other credentials", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-replay-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  const config = { url: "https://hub.example", token: "first" };
  const queued = await createOfflineRequest(assert.fail)("/v1/memories", "POST", { content: "note", category: "agent" }, config);
  const args = ["offline", "replay", "--confirm"];
  await assert.rejects(handleOfflineCommand(args, config, assert.fail), /cannot replay/);
  delete process.env.MEMOREX_OFFLINE;
  const other = await handleOfflineCommand(args, { ...config, token: "other" }, assert.fail);
  assert.equal(other.result.outcomes.length, 0);
  let calls = 0;
  const replay = () => handleOfflineCommand(args, config, async () => { calls++; return { id: 11 }; });
  await Promise.all([replay(), replay()]);
  assert.equal(calls, 1);
  const status = () => handleOfflineCommand(["offline", "status"], config);
  assert.deepEqual((await status()).result.completed, [queued.id]);
  await handleOfflineCommand(["offline", "discard", queued.id], config);
  assert.deepEqual((await status()).result.completed, []);
});
