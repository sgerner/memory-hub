import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { mkdir, mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { createOfflineRequest, handleOfflineCommand } from "../bin/offline.js";

const execFileAsync = promisify(execFile);
const CLI_PATH = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../bin/memorex.js");

function scopedQueueDir(root, config) {
  const hash = (value) => createHash("sha256").update(value).digest("hex");
  const identity = [
    process.env.MEMOREX_AGENT || "agent",
    process.env.MEMOREX_DEVICE || os.hostname(),
    config?.url || "",
    hash(config?.token || "anonymous"),
  ].join("\n");
  return path.join(root, hash(identity).slice(0, 24));
}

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

test("enqueue attaches queued_at and offline_queue_id metadata while preserving user keys and 0600 permissions", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-provenance-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  const config = { url: "https://hub.example", token: "token-provenance" };
  const originalMetadata = { project: "alpha", custom_tag: "v1" };
  const body = { content: "shipped feature", category: "agent", metadata: originalMetadata };
  const queued = await createOfflineRequest(assert.fail)("/v1/memories", "POST", body, config);
  assert.deepEqual(originalMetadata, { project: "alpha", custom_tag: "v1" });

  const filePath = path.join(scopedQueueDir(root, config), `${queued.id}.queued.json`);
  const info = await stat(filePath);
  assert.equal(info.mode & 0o777, 0o600);
  const stored = JSON.parse(await readFile(filePath, "utf8"));
  assert.equal(stored.body.metadata.project, "alpha");
  assert.equal(stored.body.metadata.custom_tag, "v1");
  assert.equal(stored.body.metadata.queued_at, stored.created_at);
  assert.equal(stored.body.metadata.offline_queue_id, queued.id);
});

test("replay backfills queued_at and offline_queue_id for legacy queued files while preserving user metadata", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-legacy-replay-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  delete process.env.MEMOREX_OFFLINE;
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-legacy" };
  const dir = scopedQueueDir(root, config);
  await mkdir(dir, { recursive: true, mode: 0o700 });

  const id = randomUUID();
  const legacyCreatedAt = "2026-01-15T10:20:30.000Z";
  const legacyItem = {
    id,
    created_at: legacyCreatedAt,
    url: config.url,
    token_hash: createHash("sha256").update(config.token).digest("hex"),
    agent: process.env.MEMOREX_AGENT || "agent",
    device: process.env.MEMOREX_DEVICE || os.hostname(),
    path: "/v1/memories",
    method: "POST",
    body: {
      content: "legacy memory",
      category: "agent",
      metadata: { project: "legacy-proj" },
    },
  };
  await writeFile(path.join(dir, `${id}.queued.json`), JSON.stringify(legacyItem, null, 2), { mode: 0o600, flag: "wx" });

  let sentBody;
  const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async (_path, _method, payload) => {
    sentBody = payload;
    return { id: 99 };
  });
  assert.equal(replay.result.outcomes[0].status, "sent");
  assert.deepEqual(sentBody.metadata, {
    project: "legacy-proj",
    queued_at: legacyCreatedAt,
    offline_queue_id: id,
  });
});

test("failed replay persists claimed_at, last_error, and failed_at with 0600 mode, and inspect/status --verbose omit token_hash", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-inspect-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  const config = { url: "https://hub.example", token: "secret-token-inspect" };
  const queued = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "architecture decision record", category: "agent", metadata: { project: "beta" } },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => {
    throw new Error("503 upstream unavailable");
  });
  assert.equal(replay.result.outcomes[0].status, "quarantined");

  const claimedPath = path.join(scopedQueueDir(root, config), `${queued.id}.claimed.json`);
  const claimedInfo = await stat(claimedPath);
  assert.equal(claimedInfo.mode & 0o777, 0o600);
  const claimedOnDisk = JSON.parse(await readFile(claimedPath, "utf8"));
  assert.ok(claimedOnDisk.claimed_at);
  assert.ok(claimedOnDisk.failed_at);
  assert.equal(claimedOnDisk.last_error, "503 upstream unavailable");

  const defaultStatus = await handleOfflineCommand(["offline", "status"], config);
  assert.deepEqual(defaultStatus.result, { queued: [], quarantined: [queued.id], completed: [] });

  const verboseStatus = await handleOfflineCommand(["offline", "status", "--verbose"], config);
  assert.equal(verboseStatus.result.quarantined.length, 1);
  const summary = verboseStatus.result.quarantined[0];
  assert.equal(summary.id, queued.id);
  assert.equal(summary.state, "quarantined");
  assert.equal(summary.last_error, "503 upstream unavailable");
  assert.ok(summary.claimed_at);
  assert.ok(summary.failed_at);
  assert.equal(summary.category, "agent");
  assert.equal(summary.content_preview, "architecture decision record");
  assert.equal(summary.recall_filter, `offline_queue_id:=:${queued.id}`);
  assert.equal(JSON.stringify(verboseStatus.result).includes("token_hash"), false);

  const inspected = await handleOfflineCommand(["offline", "inspect", queued.id], config);
  assert.equal(inspected.result.id, queued.id);
  assert.equal(inspected.result.state, "quarantined");
  assert.equal(inspected.result.last_error, "503 upstream unavailable");
  assert.equal(inspected.result.claimed_at, claimedOnDisk.claimed_at);
  assert.equal(inspected.result.failed_at, claimedOnDisk.failed_at);
  assert.equal(inspected.result.queued_at, claimedOnDisk.created_at);
  assert.equal(inspected.result.recall_filter, `offline_queue_id:=:${queued.id}`);
  assert.equal(inspected.result.body.content, "architecture decision record");
  assert.equal(inspected.result.body.metadata.project, "beta");
  assert.equal(inspected.result.body.metadata.offline_queue_id, queued.id);
  assert.equal(JSON.stringify(inspected.result).includes("token_hash"), false);
  assert.equal(JSON.stringify(inspected.result).includes(claimedOnDisk.token_hash), false);
});

test("requeue --confirm moves quarantined item back to queued preserving timestamps and metadata and enforces safety checks", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-requeue-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  const config = { url: "https://hub.example", token: "token-requeue" };
  const queued = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "retryable note", category: "agent", metadata: { project: "gamma", env: "prod" } },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  const dir = scopedQueueDir(root, config);
  const originalFile = JSON.parse(await readFile(path.join(dir, `${queued.id}.queued.json`), "utf8"));

  await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => {
    throw new Error("network reset");
  });

  // Missing --confirm rejected
  await assert.rejects(handleOfflineCommand(["offline", "requeue", queued.id], config), /usage/);

  // Requeue succeeds with --confirm
  const requeued = await handleOfflineCommand(["offline", "requeue", queued.id, "--confirm"], config);
  assert.deepEqual(requeued.result, { requeued: queued.id });

  const requeuedPath = path.join(dir, `${queued.id}.queued.json`);
  const requeuedInfo = await stat(requeuedPath);
  assert.equal(requeuedInfo.mode & 0o777, 0o600);
  const requeuedDisk = JSON.parse(await readFile(requeuedPath, "utf8"));
  assert.equal(requeuedDisk.created_at, originalFile.created_at);
  assert.equal(requeuedDisk.body.metadata.queued_at, originalFile.created_at);
  assert.equal(requeuedDisk.body.metadata.offline_queue_id, queued.id);
  assert.equal(requeuedDisk.body.metadata.project, "gamma");
  assert.equal(requeuedDisk.body.metadata.env, "prod");
  assert.equal(requeuedDisk.claimed_at, undefined);
  assert.equal(requeuedDisk.last_error, undefined);
  assert.equal(requeuedDisk.failed_at, undefined);
  assert.ok(requeuedDisk.requeued_at);

  // Rejects requeue if not quarantined
  await assert.rejects(
    handleOfflineCommand(["offline", "requeue", queued.id, "--confirm"], config),
    /not quarantined/,
  );

  // Rejects requeue if both .claimed.json and .queued.json already exist
  await writeFile(path.join(dir, `${queued.id}.claimed.json`), JSON.stringify(originalFile), { mode: 0o600 });
  await assert.rejects(
    handleOfflineCommand(["offline", "requeue", queued.id, "--confirm"], config),
    /already queued/,
  );
  await rm(path.join(dir, `${queued.id}.claimed.json`));

  // Replaying requeued item succeeds with original provenance metadata
  let sentBody;
  const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async (_p, _m, body) => {
    sentBody = body;
    return { id: 123 };
  });
  assert.equal(replay.result.outcomes[0].status, "sent");
  assert.equal(sentBody.metadata.queued_at, originalFile.created_at);
  assert.equal(sentBody.metadata.offline_queue_id, queued.id);
  assert.equal(sentBody.metadata.project, "gamma");

  // Inspect completed item
  const completedInspect = await handleOfflineCommand(["offline", "inspect", queued.id], config);
  assert.equal(completedInspect.result.state, "completed");
  assert.ok(completedInspect.result.completed_at);
  assert.equal(completedInspect.result.recall_filter, `offline_queue_id:=:${queued.id}`);
  assert.equal(JSON.stringify(completedInspect.result).includes("token_hash"), false);
});

test("corrupt JSON in .claimed.json does not crash status --verbose or inspect, and requeue rejects it", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-corrupt-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-corrupt" };
  const dir = scopedQueueDir(root, config);
  await mkdir(dir, { recursive: true, mode: 0o700 });
  const id = randomUUID();
  await writeFile(path.join(dir, `${id}.claimed.json`), "{not-valid-json", { mode: 0o600 });

  const verbose = await handleOfflineCommand(["offline", "status", "--verbose"], config);
  assert.equal(verbose.result.quarantined.length, 1);
  assert.equal(verbose.result.quarantined[0].id, id);
  assert.equal(verbose.result.quarantined[0].state, "quarantined");
  assert.equal(verbose.result.quarantined[0].corrupt, true);
  assert.ok(verbose.result.quarantined[0].error);

  const inspected = await handleOfflineCommand(["offline", "inspect", id], config);
  assert.equal(inspected.result.id, id);
  assert.equal(inspected.result.state, "quarantined");
  assert.equal(inspected.result.corrupt, true);
  assert.ok(inspected.result.error);
  assert.equal(inspected.result.recall_filter, `offline_queue_id:=:${id}`);

  await assert.rejects(
    handleOfflineCommand(["offline", "requeue", id, "--confirm"], config),
    /corrupt JSON/,
  );
});

test("CLI supports offline status --verbose, inspect, requeue --confirm, and help text", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-cli-offline-test-"));
  t.after(async () => {
    await rm(root, { recursive: true, force: true });
  });
  const baseEnv = {
    ...process.env,
    MEMOREX_QUEUE_DIR: root,
    MEMOREX_URL: "http://127.0.0.1:1",
    MEMOREX_TOKEN: "cli-test-token",
    MEMORY_HUB_PROJECT: "",
  };

  const help = await execFileAsync(process.execPath, [CLI_PATH, "--help"], { env: baseEnv });
  assert.match(help.stdout, /memorex offline status \[--verbose\] \| inspect <id> \| replay --confirm \| requeue <id> --confirm \| discard <id>/);

  const stored = await execFileAsync(
    process.execPath,
    [CLI_PATH, "store", "offline cli note", "--meta", "project=demo"],
    { env: { ...baseEnv, MEMOREX_OFFLINE: "1" } },
  );
  const queued = JSON.parse(stored.stdout);
  assert.equal(queued.queued, true);

  const statusVerbose = await execFileAsync(
    process.execPath,
    [CLI_PATH, "offline", "status", "--verbose"],
    { env: baseEnv },
  );
  const statusData = JSON.parse(statusVerbose.stdout);
  assert.equal(statusData.queued.length, 1);
  assert.equal(statusData.queued[0].id, queued.id);
  assert.equal(statusData.queued[0].recall_filter, `offline_queue_id:=:${queued.id}`);
  assert.equal(statusVerbose.stdout.includes("token_hash"), false);

  const inspectOut = await execFileAsync(
    process.execPath,
    [CLI_PATH, "offline", "inspect", queued.id],
    { env: baseEnv },
  );
  const inspected = JSON.parse(inspectOut.stdout);
  assert.equal(inspected.state, "queued");
  assert.equal(inspected.body.metadata.project, "demo");
  assert.equal(inspected.body.metadata.offline_queue_id, queued.id);
  assert.equal(inspectOut.stdout.includes("token_hash"), false);

  // Replay against unreachable gateway quarantines and exits nonzero
  await assert.rejects(
    execFileAsync(process.execPath, [CLI_PATH, "offline", "replay", "--confirm"], { env: baseEnv }),
    (error) => {
      assert.equal(error.code, 1);
      const replayOut = JSON.parse(error.stdout);
      assert.equal(replayOut.outcomes[0].status, "quarantined");
      return true;
    },
  );

  const quarantinedInspect = JSON.parse(
    (await execFileAsync(process.execPath, [CLI_PATH, "offline", "inspect", queued.id], { env: baseEnv })).stdout,
  );
  assert.equal(quarantinedInspect.state, "quarantined");
  assert.ok(quarantinedInspect.last_error);
  assert.ok(quarantinedInspect.claimed_at);
  assert.ok(quarantinedInspect.failed_at);

  const requeueOut = JSON.parse(
    (await execFileAsync(process.execPath, [CLI_PATH, "offline", "requeue", queued.id, "--confirm"], { env: baseEnv })).stdout,
  );
  assert.deepEqual(requeueOut, { requeued: queued.id });

  const statusAfterRequeue = JSON.parse(
    (await execFileAsync(process.execPath, [CLI_PATH, "offline", "status"], { env: baseEnv })).stdout,
  );
  assert.deepEqual(statusAfterRequeue, { queued: [queued.id], quarantined: [], completed: [] });
});

test("createOfflineRequest never caches partial, degraded, or embedding_fallback recall responses", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-degraded-cache-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_CACHE_DIR", "MEMOREX_CACHE_TTL_SEC"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_CACHE_DIR = root;
  process.env.MEMOREX_CACHE_TTL_SEC = "60";
  const config = { url: "https://hub.example", token: "token-degraded" };

  for (const [label, degradedResponse] of [
    ["partial", { results: [{ id: "1" }], partial: true }],
    ["degraded", { results: [{ id: "1" }], degraded: true }],
    ["embedding_fallback", { results: [{ id: "1" }], embedding_fallback: true }],
  ]) {
    let calls = 0;
    const wrapped = createOfflineRequest(async () => {
      calls += 1;
      if (calls === 1) return degradedResponse;
      return { results: [{ id: "fresh" }] };
    });
    const body = { profile: "coding", compact: true, categories: ["agent"], query: `q-${label}` };

    const first = await wrapped("/v1/recall", "POST", body, config);
    assert.deepEqual(first, degradedResponse);

    // Next online call after recovery must hit backend instead of serving stale degraded cache.
    const second = await wrapped("/v1/recall", "POST", body, config);
    assert.deepEqual(second, { results: [{ id: "fresh" }] });
    assert.equal(calls, 2, `expected backend call after recovery for ${label}`);

    // Now that a healthy response was returned, offline mode serves the fresh cached response.
    process.env.MEMOREX_OFFLINE = "1";
    const cached = await wrapped("/v1/recall", "POST", body, config);
    delete process.env.MEMOREX_OFFLINE;
    assert.deepEqual(cached, { results: [{ id: "fresh" }] });
    assert.equal(calls, 2);
  }
});

