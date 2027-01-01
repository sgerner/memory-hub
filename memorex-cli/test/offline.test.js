import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { writeFileSync } from "node:fs";
import { mkdir, mkdtemp, readFile, readdir, rename, rm, stat, utimes, writeFile } from "node:fs/promises";
import http from "node:http";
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
  assert.equal(completedInspect.result.created_at, originalFile.created_at);
  assert.equal(completedInspect.result.queued_at, originalFile.created_at);
  assert.equal(completedInspect.result.category, "agent");
  assert.equal(completedInspect.result.memory_id, 123);
  assert.equal(completedInspect.result.content_preview, null);
  assert.equal(completedInspect.result.project, "gamma");
  assert.equal(completedInspect.result.recall_filter, `offline_queue_id:=:${queued.id}`);
  assert.equal(completedInspect.result.body, undefined);
  assert.equal(JSON.stringify(completedInspect.result).includes("token_hash"), false);
});

test("completed replay receipt persists provenance metadata with 0600 mode, omits token_hash and content, and surfaces in status --verbose and inspect", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-sent-receipt-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  const config = { url: "https://hub.example", token: "secret-receipt-token" };
  const longTail = "SENSITIVE_TAIL_BEYOND_PREVIEW_LIMIT";
  const longContent = `Line one\n\n${"a".repeat(120)} ${longTail}`;
  const withProject = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: longContent, category: "agent", metadata: { project: "delta", extra: "keep" } },
    config,
  );
  const withoutProject = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "plain note without project", category: "code" },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  const dir = scopedQueueDir(root, config);
  const queuedWithProject = JSON.parse(await readFile(path.join(dir, `${withProject.id}.queued.json`), "utf8"));
  const queuedWithoutProject = JSON.parse(await readFile(path.join(dir, `${withoutProject.id}.queued.json`), "utf8"));

  const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async (_p, _m, body) => {
    if (body.metadata.offline_queue_id === withProject.id) {
      return { id: "mem-42", category: "agent" };
    }
    // Simulate gateway response omitting id and category
    return { ok: true };
  });
  assert.equal(replay.result.outcomes.length, 2);
  assert.ok(replay.result.outcomes.every((o) => o.status === "sent"));

  // Verify on-disk receipt with project
  const sentPath1 = path.join(dir, `${withProject.id}.sent.json`);
  const sentInfo1 = await stat(sentPath1);
  assert.equal(sentInfo1.mode & 0o777, 0o600);
  const receipt1Raw = await readFile(sentPath1, "utf8");
  const receipt1 = JSON.parse(receipt1Raw);
  assert.equal(receipt1.id, withProject.id);
  assert.ok(receipt1.completed_at);
  assert.equal(receipt1.created_at, queuedWithProject.created_at);
  assert.equal(receipt1.queued_at, queuedWithProject.created_at);
  assert.equal(receipt1.category, "agent");
  assert.equal(receipt1.memory_id, "mem-42");
  assert.equal(receipt1.project, "delta");
  assert.equal(receipt1Raw.includes("Line one"), false);
  assert.equal(receipt1Raw.includes(longTail), false);
  assert.equal(receipt1Raw.includes("token_hash"), false);
  assert.equal(receipt1Raw.includes(queuedWithProject.token_hash), false);
  assert.equal(Object.hasOwn(receipt1, "body"), false);

  // Verify on-disk receipt without project and with missing gateway id/category
  const sentPath2 = path.join(dir, `${withoutProject.id}.sent.json`);
  const sentInfo2 = await stat(sentPath2);
  assert.equal(sentInfo2.mode & 0o777, 0o600);
  const receipt2Raw = await readFile(sentPath2, "utf8");
  const receipt2 = JSON.parse(receipt2Raw);
  assert.equal(receipt2.id, withoutProject.id);
  assert.ok(receipt2.completed_at);
  assert.equal(receipt2.created_at, queuedWithoutProject.created_at);
  assert.equal(receipt2.queued_at, queuedWithoutProject.created_at);
  assert.equal(receipt2.category, "code");
  assert.equal(receipt2.memory_id, null);
  assert.equal(receipt2Raw.includes("plain note"), false);
  assert.equal(Object.hasOwn(receipt2, "project"), false);

  // Verify status --verbose surfaces provenance fields
  const verbose = await handleOfflineCommand(["offline", "status", "--verbose"], config);
  assert.equal(verbose.result.completed.length, 2);
  const byId = Object.fromEntries(verbose.result.completed.map((entry) => [entry.id, entry]));
  assert.equal(byId[withProject.id].state, "completed");
  assert.equal(byId[withProject.id].created_at, queuedWithProject.created_at);
  assert.equal(byId[withProject.id].queued_at, queuedWithProject.created_at);
  assert.equal(byId[withProject.id].completed_at, receipt1.completed_at);
  assert.equal(byId[withProject.id].category, "agent");
  assert.equal(byId[withProject.id].memory_id, "mem-42");
  assert.equal(byId[withProject.id].content_preview, null);
  assert.equal(byId[withProject.id].recall_filter, `offline_queue_id:=:${withProject.id}`);

  assert.equal(byId[withoutProject.id].category, "code");
  assert.equal(byId[withoutProject.id].memory_id, null);
  assert.equal(byId[withoutProject.id].content_preview, null);
  assert.equal(JSON.stringify(verbose.result).includes("token_hash"), false);

  // Verify inspect surfaces provenance fields and optional project
  const inspected1 = await handleOfflineCommand(["offline", "inspect", withProject.id], config);
  assert.equal(inspected1.result.id, withProject.id);
  assert.equal(inspected1.result.state, "completed");
  assert.equal(inspected1.result.created_at, queuedWithProject.created_at);
  assert.equal(inspected1.result.queued_at, queuedWithProject.created_at);
  assert.equal(inspected1.result.completed_at, receipt1.completed_at);
  assert.equal(inspected1.result.category, "agent");
  assert.equal(inspected1.result.memory_id, "mem-42");
  assert.equal(inspected1.result.content_preview, null);
  assert.equal(inspected1.result.project, "delta");
  assert.equal(Object.hasOwn(inspected1.result, "body"), false);
  assert.equal(JSON.stringify(inspected1.result).includes("token_hash"), false);

  const inspected2 = await handleOfflineCommand(["offline", "inspect", withoutProject.id], config);
  assert.equal(inspected2.result.id, withoutProject.id);
  assert.equal(inspected2.result.state, "completed");
  assert.equal(inspected2.result.category, "code");
  assert.equal(inspected2.result.memory_id, null);
  assert.equal(inspected2.result.content_preview, null);
  assert.equal(Object.hasOwn(inspected2.result, "project"), false);
});

test("legacy .sent.json receipts with only id and completed_at remain compatible in status --verbose and inspect", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-legacy-sent-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-legacy-sent" };
  const dir = scopedQueueDir(root, config);
  await mkdir(dir, { recursive: true, mode: 0o700 });

  const id = randomUUID();
  const completedAt = "2026-02-01T12:00:00.000Z";
  await writeFile(path.join(dir, `${id}.sent.json`), JSON.stringify({ id, completed_at: completedAt }), { mode: 0o600 });

  const verbose = await handleOfflineCommand(["offline", "status", "--verbose"], config);
  assert.equal(verbose.result.completed.length, 1);
  assert.deepEqual(verbose.result.completed[0], {
    id,
    state: "completed",
    created_at: null,
    queued_at: null,
    claimed_at: null,
    failed_at: null,
    completed_at: completedAt,
    last_error: null,
    memory_id: null,
    category: null,
    content_preview: null,
    recall_filter: `offline_queue_id:=:${id}`,
  });

  const inspected = await handleOfflineCommand(["offline", "inspect", id], config);
  assert.deepEqual(inspected.result, {
    id,
    state: "completed",
    created_at: null,
    queued_at: null,
    claimed_at: null,
    failed_at: null,
    completed_at: completedAt,
    last_error: null,
    memory_id: null,
    category: null,
    content_preview: null,
    recall_filter: `offline_queue_id:=:${id}`,
  });
  assert.equal(Object.hasOwn(inspected.result, "project"), false);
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

test("memory mutations clear identity-scoped cache for store, patch, supersede, archive, forget, and restore while isolating other identities", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-cache-invalidate-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_CACHE_DIR", "MEMOREX_CACHE_TTL_SEC", "MEMOREX_AGENT", "MEMOREX_DEVICE"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_CACHE_DIR = root;
  process.env.MEMOREX_CACHE_TTL_SEC = "300";
  delete process.env.MEMOREX_OFFLINE;

  const configA = { url: "https://hub.example", token: "token-a" };
  const configB = { url: "https://hub.example", token: "token-b" };
  const getPath = "/v1/memories/agent/mem-1";
  const recallBody = { profile: "coding", compact: true, categories: ["agent"], query: "status" };

  const mutations = [
    ["store", "/v1/memories", "POST", { content: "new note", category: "agent" }],
    ["patch", "/v1/memories/agent/mem-1", "PATCH", { content: "patched note" }],
    ["supersede", "/v1/memories/supersede", "POST", { previous_category: "agent", previous_id: "mem-1", content: "replacement" }],
    ["archive", "/v1/memories/agent/mem-1/archive", "POST", { reason: "done" }],
    ["forget", "/v1/memories/agent/mem-1/forget", "POST", { reason: "obsolete" }],
    ["restore", "/v1/memories/agent/mem-1/restore", "POST", { reason: "needed" }],
  ];

  for (const [label, mutationPath, mutationMethod, mutationBody] of mutations) {
    let version = 1;
    let callsA = 0;
    let callsB = 0;
    const wrapped = createOfflineRequest(async (pathname, method, _body, config) => {
      if (config.token === configA.token) callsA += 1;
      if (config.token === configB.token) callsB += 1;
      if (method === "GET") return { id: "mem-1", version, label };
      if (pathname === "/v1/recall") return { results: [{ id: "mem-1", version, label }] };
      return { ok: true, action: label };
    });

    // Populate caches for identity A and identity B
    assert.deepEqual(await wrapped(getPath, "GET", undefined, configA), { id: "mem-1", version: 1, label });
    assert.deepEqual(await wrapped("/v1/recall", "POST", recallBody, configA), { results: [{ id: "mem-1", version: 1, label }] });
    assert.deepEqual(await wrapped(getPath, "GET", undefined, configB), { id: "mem-1", version: 1, label });
    assert.equal(callsA, 2);
    assert.equal(callsB, 1);

    // Run mutation for identity A
    version = 2;
    await wrapped(mutationPath, mutationMethod, mutationBody, configA);
    assert.equal(callsA, 3);

    // Identity A reads must bypass cleared cache and fetch fresh version 2
    assert.deepEqual(await wrapped(getPath, "GET", undefined, configA), { id: "mem-1", version: 2, label });
    assert.deepEqual(await wrapped("/v1/recall", "POST", recallBody, configA), { results: [{ id: "mem-1", version: 2, label }] });
    assert.equal(callsA, 5, `expected fresh reads for identity A after ${label}`);

    // Identity B must still serve its isolated cached version 1 without hitting backend
    assert.deepEqual(await wrapped(getPath, "GET", undefined, configB), { id: "mem-1", version: 1, label });
    assert.equal(callsB, 1, `expected identity B cache to stay isolated after ${label}`);

    // Clean up A and B caches before next iteration
    await rm(scopedQueueDir(root, configA), { recursive: true, force: true });
    await rm(scopedQueueDir(root, configB), { recursive: true, force: true });
  }
});

test("mutations clear cache even when MEMOREX_CACHE_TTL_SEC is unset, ignore missing cache dir, and preserve cache on failures, offline queue, or non-memory POSTs", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-cache-edges-test-"));
  const queueDir = await mkdtemp(path.join(os.tmpdir(), "memorex-cache-edges-queue-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_CACHE_DIR", "MEMOREX_CACHE_TTL_SEC", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
    await rm(queueDir, { recursive: true, force: true });
  });
  process.env.MEMOREX_CACHE_DIR = root;
  process.env.MEMOREX_QUEUE_DIR = queueDir;
  delete process.env.MEMOREX_OFFLINE;

  const config = { url: "https://hub.example", token: "token-edges" };
  const getPath = "/v1/memories/agent/mem-edge";
  let version = 1;
  let calls = 0;
  let failMutation = false;
  let mutationResult = { ok: true };

  const wrapped = createOfflineRequest(async (pathname, method) => {
    calls += 1;
    if (method === "GET") return { id: "mem-edge", version };
    if (pathname === "/v1/mail/archive") return { ok: true };
    if (pathname === "/v1/recall") return { results: [{ id: "mem-edge", version }] };
    if (failMutation) throw new Error("500 backend failure");
    return mutationResult;
  });

  // Mutation when cache directory does not exist yet must succeed without ENOENT error
  await wrapped("/v1/memories", "POST", { content: "initial", category: "agent" }, config);
  assert.equal(calls, 1);

  // Populate cache with TTL enabled
  process.env.MEMOREX_CACHE_TTL_SEC = "300";
  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-edge", version: 1 });
  assert.equal(calls, 2);

  // Failed mutation (thrown error) preserves cache
  version = 2;
  failMutation = true;
  await assert.rejects(wrapped("/v1/memories", "POST", { content: "bad", category: "agent" }, config), /500 backend failure/);
  failMutation = false;
  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-edge", version: 1 });
  assert.equal(calls, 3);

  // Unsuccessful mutation response ({ success: false }) preserves cache
  mutationResult = { success: false, error: "rejected" };
  await wrapped("/v1/memories", "POST", { content: "rejected", category: "agent" }, config);
  mutationResult = { ok: true };
  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-edge", version: 1 });
  assert.equal(calls, 4);

  // Offline queueing (MEMOREX_OFFLINE=1) preserves cache
  process.env.MEMOREX_OFFLINE = "1";
  const queued = await wrapped("/v1/memories", "POST", { content: "offline note", category: "agent" }, config);
  assert.equal(queued.queued, true);
  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-edge", version: 1 });
  delete process.env.MEMOREX_OFFLINE;
  assert.equal(calls, 4);

  // Non-memory POST requests (/v1/recall non-compact and /v1/mail/...) preserve cache
  await wrapped("/v1/recall", "POST", { profile: "personal", compact: false, query: "test" }, config);
  await wrapped("/v1/mail/archive", "POST", { uid: 1 }, config);
  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-edge", version: 1 });
  assert.equal(calls, 6);

  // Mutation run with MEMOREX_CACHE_TTL_SEC unset still clears prior cached reads
  delete process.env.MEMOREX_CACHE_TTL_SEC;
  await wrapped("/v1/memories/agent/mem-edge", "PATCH", { content: "updated" }, config);
  assert.equal(calls, 7);

  // Re-enabling TTL must fetch fresh version 2 instead of stale version 1
  process.env.MEMOREX_CACHE_TTL_SEC = "300";
  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-edge", version: 2 });
  assert.equal(calls, 8);
});

test("offline replay clears scoped cache only when at least one store is sent and isolates other identities", async (t) => {
  const cacheDir = await mkdtemp(path.join(os.tmpdir(), "memorex-replay-cache-test-"));
  const queueDir = await mkdtemp(path.join(os.tmpdir(), "memorex-replay-queue-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_CACHE_DIR", "MEMOREX_CACHE_TTL_SEC", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(cacheDir, { recursive: true, force: true });
    await rm(queueDir, { recursive: true, force: true });
  });
  process.env.MEMOREX_CACHE_DIR = cacheDir;
  process.env.MEMOREX_QUEUE_DIR = queueDir;
  process.env.MEMOREX_CACHE_TTL_SEC = "300";
  delete process.env.MEMOREX_OFFLINE;

  const configA = { url: "https://hub.example", token: "replay-a" };
  const configB = { url: "https://hub.example", token: "replay-b" };
  const getPath = "/v1/memories/agent/mem-r";
  let version = 1;
  let callsA = 0;
  let callsB = 0;

  const wrapped = createOfflineRequest(async (_pathname, _method, _body, config) => {
    if (config.token === configA.token) callsA += 1;
    if (config.token === configB.token) callsB += 1;
    return { id: "mem-r", version };
  });

  // Populate caches for A and B
  assert.deepEqual(await wrapped(getPath, "GET", undefined, configA), { id: "mem-r", version: 1 });
  assert.deepEqual(await wrapped(getPath, "GET", undefined, configB), { id: "mem-r", version: 1 });
  assert.equal(callsA, 1);
  assert.equal(callsB, 1);

  // Empty replay must preserve cache
  version = 2;
  const emptyReplay = await handleOfflineCommand(["offline", "replay", "--confirm"], configA, assert.fail);
  assert.deepEqual(emptyReplay.result.outcomes, []);
  assert.deepEqual(await wrapped(getPath, "GET", undefined, configA), { id: "mem-r", version: 1 });
  assert.equal(callsA, 1);

  // Queue a store offline for A, then fail replay (quarantined) -> cache must be preserved
  process.env.MEMOREX_OFFLINE = "1";
  const failedItem = await wrapped("/v1/memories", "POST", { content: "will fail", category: "agent" }, configA);
  delete process.env.MEMOREX_OFFLINE;
  const failedReplay = await handleOfflineCommand(["offline", "replay", "--confirm"], configA, async () => {
    throw new Error("gateway 503");
  });
  assert.equal(failedReplay.result.outcomes[0].status, "quarantined");
  assert.deepEqual(await wrapped(getPath, "GET", undefined, configA), { id: "mem-r", version: 1 });
  assert.equal(callsA, 1);

  // Requeue and successfully replay with MEMOREX_CACHE_TTL_SEC unset -> cache for A must be cleared, B preserved
  await handleOfflineCommand(["offline", "requeue", failedItem.id, "--confirm"], configA);
  delete process.env.MEMOREX_CACHE_TTL_SEC;
  const okReplay = await handleOfflineCommand(["offline", "replay", "--confirm"], configA, async () => ({ id: "mem-new", category: "agent" }));
  assert.equal(okReplay.result.outcomes[0].status, "sent");

  process.env.MEMOREX_CACHE_TTL_SEC = "300";
  assert.deepEqual(await wrapped(getPath, "GET", undefined, configA), { id: "mem-r", version: 2 });
  assert.equal(callsA, 2);
  assert.deepEqual(await wrapped(getPath, "GET", undefined, configB), { id: "mem-r", version: 1 });
  assert.equal(callsB, 1);
});

test("CLI supersede invalidates cached recall and get responses under MEMOREX_CACHE_TTL_SEC", async (t) => {
  const cacheDir = await mkdtemp(path.join(os.tmpdir(), "memorex-cli-cache-e2e-"));
  let superseded = false;
  let recallHits = 0;
  let getHits = 0;

  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      res.setHeader("content-type", "application/json");
      if (req.method === "POST" && req.url === "/v1/recall") {
        recallHits += 1;
        const results = superseded
          ? [{ id: "mem-new", category: "agent", content: "new active fact", lifecycle_status: "active", score: 0.95 }]
          : [{ id: "mem-old", category: "agent", content: "old active fact", lifecycle_status: "active", score: 0.95 }];
        res.end(JSON.stringify({ results }));
        return;
      }
      if (req.method === "GET" && req.url === "/v1/memories/agent/mem-old") {
        getHits += 1;
        res.end(JSON.stringify({
          id: "mem-old",
          category: "agent",
          content: "old active fact",
          lifecycle_status: superseded ? "superseded" : "active",
        }));
        return;
      }
      if (req.method === "POST" && req.url === "/v1/memories/supersede") {
        superseded = true;
        res.end(JSON.stringify({ id: "mem-new", category: "agent", supersedes: "mem-old" }));
        return;
      }
      res.statusCode = 404;
      res.end(JSON.stringify({ error: "not found" }));
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  t.after(async () => {
    await new Promise((resolve) => server.close(resolve));
    await rm(cacheDir, { recursive: true, force: true });
  });

  const cliEnv = {
    ...process.env,
    MEMOREX_URL: `http://127.0.0.1:${port}`,
    MEMOREX_TOKEN: "cli-cache-e2e-token",
    MEMOREX_CACHE_DIR: cacheDir,
    MEMOREX_CACHE_TTL_SEC: "300",
    MEMORY_HUB_PROJECT: "demo",
  };

  // Initial recall and get populate the response cache
  const recall1 = JSON.parse((await execFileAsync(process.execPath, [CLI_PATH, "recall", "fact", "--project", "demo"], { env: cliEnv })).stdout);
  assert.equal(recall1.results[0].id, "mem-old");
  const get1 = JSON.parse((await execFileAsync(process.execPath, [CLI_PATH, "get", "agent", "mem-old"], { env: cliEnv })).stdout);
  assert.equal(get1.lifecycle_status, "active");
  assert.equal(recallHits, 1);
  assert.equal(getHits, 1);

  // Supersede mem-old -> must invalidate scoped cache
  await execFileAsync(process.execPath, [CLI_PATH, "supersede", "agent", "mem-old", "new active fact", "--project", "demo"], { env: cliEnv });

  // Subsequent recall and get must query the gateway and reflect the superseded state
  const recall2 = JSON.parse((await execFileAsync(process.execPath, [CLI_PATH, "recall", "fact", "--project", "demo"], { env: cliEnv })).stdout);
  assert.equal(recall2.results[0].id, "mem-new");
  const get2 = JSON.parse((await execFileAsync(process.execPath, [CLI_PATH, "get", "agent", "mem-old"], { env: cliEnv })).stdout);
  assert.equal(get2.lifecycle_status, "superseded");
  assert.equal(recallHits, 2);
  assert.equal(getHits, 2);
});

test("offline replay runs with bounded concurrency (>1 and <=5)", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-replay-concurrency-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  const config = { url: "https://hub.example", token: "token-concurrency" };
  const enqueue = createOfflineRequest(assert.fail);
  const queuedIds = [];
  for (let i = 0; i < 12; i += 1) {
    const queued = await enqueue("/v1/memories", "POST", { content: `queued note ${i}`, category: "agent" }, config);
    queuedIds.push(queued.id);
  }
  delete process.env.MEMOREX_OFFLINE;

  let inFlight = 0;
  let maxInFlight = 0;
  const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async (_p, _m, body) => {
    inFlight += 1;
    if (inFlight > maxInFlight) maxInFlight = inFlight;
    await new Promise((resolve) => setTimeout(resolve, 25));
    inFlight -= 1;
    return { id: `mem-${body.metadata.offline_queue_id}`, category: "agent" };
  });

  assert.equal(replay.result.outcomes.length, 12);
  assert.ok(replay.result.outcomes.every((outcome) => outcome.status === "sent"));
  assert.ok(maxInFlight > 1, `expected concurrent replay (maxInFlight > 1), got ${maxInFlight}`);
  assert.ok(maxInFlight <= 5, `expected bounded concurrency (maxInFlight <= 5), got ${maxInFlight}`);
  assert.deepEqual(replay.result.outcomes.map((outcome) => outcome.id), [...queuedIds].sort());
});

test("offline replay preserves sorted queue filename order even when earlier items respond slower", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-replay-order-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  const config = { url: "https://hub.example", token: "token-order" };
  const enqueue = createOfflineRequest(assert.fail);
  const queuedIds = [];
  for (let i = 0; i < 8; i += 1) {
    const queued = await enqueue("/v1/memories", "POST", { content: `ordered note ${i}`, category: "agent" }, config);
    queuedIds.push(queued.id);
  }
  delete process.env.MEMOREX_OFFLINE;

  const sortedIds = [...queuedIds].sort();
  const rankById = new Map(sortedIds.map((id, index) => [id, index]));
  const completionOrder = [];

  const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async (_p, _m, body) => {
    const id = body.metadata.offline_queue_id;
    const rank = rankById.get(id);
    const delayMs = (sortedIds.length - rank) * 15;
    await new Promise((resolve) => setTimeout(resolve, delayMs));
    completionOrder.push(id);
    return { id: `mem-${rank}`, category: "agent" };
  });

  assert.deepEqual(replay.result.outcomes.map((outcome) => outcome.id), sortedIds);
  assert.notDeepEqual(completionOrder, sortedIds);
});

test("offline replay isolates a failing item during concurrent replay and CLI exits with code 1", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-replay-partial-fail-test-"));
  t.after(async () => {
    await rm(root, { recursive: true, force: true });
  });

  let failingId;
  const server = http.createServer((req, res) => {
    if (req.method === "POST" && req.url === "/v1/memories") {
      let raw = "";
      req.on("data", (chunk) => { raw += chunk; });
      req.on("end", () => {
        const body = JSON.parse(raw);
        const queueId = body.metadata?.offline_queue_id;
        setTimeout(() => {
          if (queueId === failingId) {
            res.writeHead(503, { "Content-Type": "application/json" });
            res.end(JSON.stringify({ detail: "simulated item failure" }));
            return;
          }
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ id: `mem-${queueId}`, category: body.category || "agent" }));
        }, 15);
      });
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const { port } = server.address();
  const url = `http://127.0.0.1:${port}`;
  const baseEnv = {
    ...process.env,
    MEMOREX_QUEUE_DIR: root,
    MEMOREX_URL: url,
    MEMOREX_TOKEN: "cli-partial-fail-token",
    MEMORY_HUB_PROJECT: "",
  };

  const queuedIds = [];
  for (let i = 0; i < 6; i += 1) {
    const stored = await execFileAsync(
      process.execPath,
      [CLI_PATH, "store", `concurrent partial failure note ${i}`],
      { env: { ...baseEnv, MEMOREX_OFFLINE: "1" } },
    );
    queuedIds.push(JSON.parse(stored.stdout).id);
  }
  const sortedIds = [...queuedIds].sort();
  failingId = sortedIds[2];

  let replayOut;
  await assert.rejects(
    execFileAsync(process.execPath, [CLI_PATH, "offline", "replay", "--confirm"], { env: baseEnv }),
    (error) => {
      assert.equal(error.code, 1);
      replayOut = JSON.parse(error.stdout);
      return true;
    },
  );

  assert.equal(replayOut.outcomes.length, 6);
  assert.deepEqual(replayOut.outcomes.map((outcome) => outcome.id), sortedIds);
  for (const outcome of replayOut.outcomes) {
    if (outcome.id === failingId) {
      assert.equal(outcome.status, "quarantined");
      assert.match(outcome.error, /503/);
    } else {
      assert.equal(outcome.status, "sent");
    }
  }

  const config = { url, token: baseEnv.MEMOREX_TOKEN };
  const claimedPath = path.join(scopedQueueDir(root, config), `${failingId}.claimed.json`);
  const claimedInfo = await stat(claimedPath);
  assert.equal(claimedInfo.mode & 0o777, 0o600);
  const claimedDisk = JSON.parse(await readFile(claimedPath, "utf8"));
  assert.ok(claimedDisk.claimed_at);
  assert.ok(claimedDisk.failed_at);
  assert.match(claimedDisk.last_error, /503/);
});

test("overlapping offline replay calls deliver each queued item once with no undefined outcomes", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-replay-overlap-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  process.env.MEMOREX_OFFLINE = "1";
  const config = { url: "https://hub.example", token: "token-overlap" };
  const enqueue = createOfflineRequest(assert.fail);
  const queuedIds = [];
  for (let i = 0; i < 12; i += 1) {
    const queued = await enqueue("/v1/memories", "POST", { content: `overlap note ${i}`, category: "agent" }, config);
    queuedIds.push(queued.id);
  }
  delete process.env.MEMOREX_OFFLINE;

  const deliveredIds = [];
  const runReplay = () => handleOfflineCommand(["offline", "replay", "--confirm"], config, async (_p, _m, body) => {
    await new Promise((resolve) => setTimeout(resolve, 15));
    deliveredIds.push(body.metadata.offline_queue_id);
    return { id: `mem-${body.metadata.offline_queue_id}`, category: "agent" };
  });

  const [first, second] = await Promise.all([runReplay(), runReplay()]);
  assert.ok(first.result.outcomes.every((outcome) => outcome !== undefined));
  assert.ok(second.result.outcomes.every((outcome) => outcome !== undefined));

  const combinedOutcomes = [...first.result.outcomes, ...second.result.outcomes];
  assert.equal(deliveredIds.length, 12);
  assert.deepEqual([...deliveredIds].sort(), [...queuedIds].sort());
  assert.equal(combinedOutcomes.length, 12);
  assert.ok(combinedOutcomes.every((outcome) => outcome.status === "sent"));
  assert.deepEqual(combinedOutcomes.map((outcome) => outcome.id).sort(), [...queuedIds].sort());
});

test("requeue --confirm racing a running replay never loses, duplicates, or re-quarantines items", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-requeue-replay-race-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-requeue-replay-race" };
  const enqueue = createOfflineRequest(assert.fail);
  const replay = (request) => handleOfflineCommand(["offline", "replay", "--confirm"], config, request);

  process.env.MEMOREX_OFFLINE = "1";
  const ids = [];
  for (let i = 0; i < 200; i += 1) {
    ids.push((await enqueue("/v1/memories", "POST", { content: `race note ${i}` }, config)).id);
  }
  delete process.env.MEMOREX_OFFLINE;
  await replay(async () => { throw new Error("initial failure"); });

  const delivered = [];
  const send = async (_p, _m, body) => {
    delivered.push(body.metadata.offline_queue_id);
    return { id: "1" };
  };
  let requeuing = true;
  await Promise.all([
    (async () => {
      try {
        for (const id of ids) await handleOfflineCommand(["offline", "requeue", id, "--confirm"], config);
      } finally {
        requeuing = false; // Stop the replay loop even if a requeue fails.
      }
    })(),
    (async () => {
      while (requeuing) {
        for (const outcome of (await replay(send)).result.outcomes) assert.equal(outcome.status, "sent", outcome.error);
      }
    })(),
  ]);
  await replay(send);

  const status = (await handleOfflineCommand(["offline", "status"], config)).result;
  assert.deepEqual(status.queued, []);
  assert.deepEqual(status.quarantined, []);
  assert.deepEqual(status.completed.sort(), [...ids].sort());
  assert.deepEqual(delivered.sort(), [...ids].sort());
});

test("discarding an in-flight item does not resurrect it as quarantined after the send succeeds", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-discard-inflight-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-discard-inflight" };

  process.env.MEMOREX_OFFLINE = "1";
  const { id } = await createOfflineRequest(assert.fail)("/v1/memories", "POST", { content: "note" }, config);
  delete process.env.MEMOREX_OFFLINE;

  const { result } = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => {
    await handleOfflineCommand(["offline", "discard", id], config);
    return { id: "1" };
  });
  assert.equal(result.outcomes[0].status, "sent");
  const status = (await handleOfflineCommand(["offline", "status"], config)).result;
  assert.deepEqual(status.quarantined, []);
});

test("requeue --confirm rejects an in-flight replay without duplicating delivery", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-inflight-requeue-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-inflight-requeue" };

  process.env.MEMOREX_OFFLINE = "1";
  const { id } = await createOfflineRequest(assert.fail)("/v1/memories", "POST", { content: "in-flight note" }, config);
  delete process.env.MEMOREX_OFFLINE;

  const dir = scopedQueueDir(root, config);
  let sendCount = 0;
  let releaseRequest;
  const enteredRequest = new Promise((resolve) => {
    releaseRequest = resolve;
  });
  let finishRequest;
  const requestDone = new Promise((resolve) => {
    finishRequest = resolve;
  });

  const replayPromise = handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => {
    sendCount += 1;
    releaseRequest();
    await requestDone;
    return { id: "mem-inflight", category: "agent" };
  });

  await enteredRequest;
  const claimedDisk = JSON.parse(await readFile(path.join(dir, `${id}.claimed.json`), "utf8"));
  assert.equal(claimedDisk.claim_pid, process.pid);
  assert.ok(claimedDisk.claim_token);
  assert.equal(claimedDisk.failed_at, undefined);

  await assert.rejects(
    handleOfflineCommand(["offline", "requeue", id, "--confirm"], config),
    /in flight/,
  );

  // Still claimed, not queued
  assert.deepEqual((await readdir(dir)).sort(), [`${id}.claimed.json`]);

  finishRequest();
  const replay = await replayPromise;
  assert.equal(sendCount, 1);
  assert.equal(replay.result.outcomes[0].status, "sent");
  const status = (await handleOfflineCommand(["offline", "status"], config)).result;
  assert.deepEqual(status, { queued: [], quarantined: [], completed: [id] });
});

test("failing replay after concurrent discard does not resurrect .claimed.json and respects claim_token ownership", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-discard-fail-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-discard-fail" };
  const dir = scopedQueueDir(root, config);

  // Case 1: discard during in-flight failing replay does not recreate .claimed.json
  process.env.MEMOREX_OFFLINE = "1";
  const { id } = await createOfflineRequest(assert.fail)("/v1/memories", "POST", { content: "discarded note" }, config);
  delete process.env.MEMOREX_OFFLINE;

  await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => {
    await handleOfflineCommand(["offline", "discard", id], config);
    throw new Error("network timeout");
  });

  assert.deepEqual(await readdir(dir), []);
  const status = (await handleOfflineCommand(["offline", "status"], config)).result;
  assert.deepEqual(status, { queued: [], quarantined: [], completed: [] });
  await assert.rejects(handleOfflineCommand(["offline", "inspect", id], config), /not found/);

  // Case 2: if .claimed.json is replaced with a different claim_token, failing replay does not overwrite it
  process.env.MEMOREX_OFFLINE = "1";
  const second = await createOfflineRequest(assert.fail)("/v1/memories", "POST", { content: "token mismatch note" }, config);
  delete process.env.MEMOREX_OFFLINE;

  const claimedPath = path.join(dir, `${second.id}.claimed.json`);
  const replacementToken = randomUUID();
  await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => {
    const current = JSON.parse(await readFile(claimedPath, "utf8"));
    await writeFile(
      claimedPath,
      JSON.stringify({ ...current, claim_token: replacementToken }, null, 2),
      { mode: 0o600 },
    );
    throw new Error("stale attempt failure");
  });

  const onDisk = JSON.parse(await readFile(claimedPath, "utf8"));
  assert.equal(onDisk.claim_token, replacementToken);
  assert.equal(onDisk.failed_at, undefined);
  assert.equal(onDisk.last_error, undefined);
});

test("post-send crash recovery reconciles .sent.json precedence across inspect, status, requeue, and replay", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-post-send-crash-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-post-send-crash" };
  const dir = scopedQueueDir(root, config);

  process.env.MEMOREX_OFFLINE = "1";
  const { id } = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "crashed after receipt", category: "agent", metadata: { project: "omega" } },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  const originalQueued = JSON.parse(await readFile(path.join(dir, `${id}.queued.json`), "utf8"));
  await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => ({
    id: "mem-777",
    category: "agent",
  }));

  // Simulate crash leaving .claimed.json alongside .sent.json
  const claimedPath = path.join(dir, `${id}.claimed.json`);
  await writeFile(
    claimedPath,
    JSON.stringify({ ...originalQueued, claimed_at: new Date().toISOString(), failed_at: new Date().toISOString() }, null, 2),
    { mode: 0o600 },
  );

  const inspected = await handleOfflineCommand(["offline", "inspect", id], config);
  assert.equal(inspected.result.state, "completed");
  assert.equal(inspected.result.memory_id, "mem-777");

  const status = (await handleOfflineCommand(["offline", "status"], config)).result;
  assert.deepEqual(status, { queued: [], quarantined: [], completed: [id] });

  const verboseStatus = (await handleOfflineCommand(["offline", "status", "--verbose"], config)).result;
  assert.equal(verboseStatus.queued.length, 0);
  assert.equal(verboseStatus.quarantined.length, 0);
  assert.equal(verboseStatus.completed.length, 1);
  assert.equal(verboseStatus.completed[0].id, id);

  // Requeue rejects and cleans up stale .claimed.json
  await assert.rejects(
    handleOfflineCommand(["offline", "requeue", id, "--confirm"], config),
    /already completed/,
  );
  assert.deepEqual(await readdir(dir), [`${id}.sent.json`]);

  // Simulate stale .queued.json existing alongside .sent.json
  await writeFile(path.join(dir, `${id}.queued.json`), JSON.stringify(originalQueued, null, 2), { mode: 0o600 });
  const statusWithStaleQueued = (await handleOfflineCommand(["offline", "status"], config)).result;
  assert.deepEqual(statusWithStaleQueued, { queued: [], quarantined: [], completed: [id] });

  let sendCount = 0;
  const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => {
    sendCount += 1;
    return { id: "duplicate" };
  });
  assert.equal(sendCount, 0);
  assert.equal(replay.result.outcomes[0].status, "sent");
  assert.equal(replay.result.outcomes[0].already_sent, true);
  assert.deepEqual(await readdir(dir), [`${id}.sent.json`]);

  // Simulate .sent.json appearing while request is in-flight (EEXIST in catch reconciles to sent)
  process.env.MEMOREX_OFFLINE = "1";
  const second = await createOfflineRequest(assert.fail)("/v1/memories", "POST", { content: "racing receipt" }, config);
  delete process.env.MEMOREX_OFFLINE;
  const secondSentPath = path.join(dir, `${second.id}.sent.json`);
  const raceReplay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => {
    await writeFile(
      secondSentPath,
      JSON.stringify({ id: second.id, completed_at: new Date().toISOString(), memory_id: "mem-raced" }, null, 2),
      { mode: 0o600 },
    );
    return { id: "mem-raced" };
  });
  assert.equal(raceReplay.result.outcomes[0].status, "sent");
  assert.equal(raceReplay.result.outcomes[0].already_sent, true);
  assert.deepEqual((await readdir(dir)).sort(), [`${id}.sent.json`, `${second.id}.sent.json`].sort());
});

test("requeue recovers claims left by a dead PID (ESRCH) and rejects claims when process.kill returns EPERM", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-dead-pid-requeue-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-dead-pid" };
  const dir = scopedQueueDir(root, config);

  process.env.MEMOREX_OFFLINE = "1";
  const { id } = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "killed mid-replay", category: "agent", metadata: { project: "zeta" } },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  // Spawn and await a short-lived child process to obtain a guaranteed dead PID (ESRCH)
  const child = execFile(process.execPath, ["-e", ""]);
  const deadPid = child.pid;
  await new Promise((resolve) => child.once("exit", resolve));

  const queuedPath = path.join(dir, `${id}.queued.json`);
  const claimedPath = path.join(dir, `${id}.claimed.json`);
  const queuedItem = JSON.parse(await readFile(queuedPath, "utf8"));
  await rm(queuedPath);

  // Write a claim without failed_at simulating SIGKILL after claiming
  await writeFile(
    claimedPath,
    JSON.stringify({
      ...queuedItem,
      claimed_at: new Date().toISOString(),
      claim_token: randomUUID(),
      claim_pid: deadPid,
    }, null, 2),
    { mode: 0o600 },
  );

  // On EPERM from process.kill, treat PID as alive and reject requeue
  const originalKill = process.kill;
  process.kill = (pid, signal) => {
    if (pid === deadPid && signal === 0) {
      const err = new Error("operation not permitted");
      err.code = "EPERM";
      throw err;
    }
    return originalKill.call(process, pid, signal);
  };
  try {
    await assert.rejects(
      handleOfflineCommand(["offline", "requeue", id, "--confirm"], config),
      /in flight/,
    );
  } finally {
    process.kill = originalKill;
  }

  // With real process.kill returning ESRCH for deadPid, requeue succeeds and strips claim metadata
  const requeued = await handleOfflineCommand(["offline", "requeue", id, "--confirm"], config);
  assert.deepEqual(requeued.result, { requeued: id });
  assert.deepEqual(await readdir(dir), [`${id}.queued.json`]);

  const requeuedInfo = await stat(queuedPath);
  assert.equal(requeuedInfo.mode & 0o777, 0o600);
  const requeuedDisk = JSON.parse(await readFile(queuedPath, "utf8"));
  assert.equal(requeuedDisk.claimed_at, undefined);
  assert.equal(requeuedDisk.claim_token, undefined);
  assert.equal(requeuedDisk.claim_pid, undefined);
  assert.equal(requeuedDisk.last_error, undefined);
  assert.equal(requeuedDisk.failed_at, undefined);
  assert.ok(requeuedDisk.requeued_at);

  const replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => ({
    id: "mem-recovered",
    category: "agent",
  }));
  assert.equal(replay.result.outcomes[0].status, "sent");
});

async function spawnDeadPid() {
  const child = execFile(process.execPath, ["-e", ""]);
  const deadPid = child.pid;
  await new Promise((resolve) => child.once("exit", resolve));
  return deadPid;
}

test("requeue recovers stale unowned mid-claim crashes and legacy claims after 60s grace window", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-unowned-claim-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-unowned" };
  const dir = scopedQueueDir(root, config);

  // 1. Mid-claim crash: old .queued.json renamed to .claimed.json before claimed_at/claim_pid are written.
  process.env.MEMOREX_OFFLINE = "1";
  const midClaim = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "mid-claim crash on old queued item", category: "agent" },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  const midQueuedPath = path.join(dir, `${midClaim.id}.queued.json`);
  const midClaimedPath = path.join(dir, `${midClaim.id}.claimed.json`);
  const thirtyDaysAgo = new Date(Date.now() - 30 * 24 * 60 * 60 * 1000);
  const midQueuedItem = JSON.parse(await readFile(midQueuedPath, "utf8"));
  midQueuedItem.created_at = thirtyDaysAgo.toISOString();
  await writeFile(midQueuedPath, JSON.stringify(midQueuedItem, null, 2), { mode: 0o600 });
  await utimes(midQueuedPath, thirtyDaysAgo, thirtyDaysAgo);
  // POSIX rename updates ctimeMs even though mtime and created_at are 30 days old.
  await rename(midQueuedPath, midClaimedPath);

  // Within the 60s grace window, requeue must treat the unowned claim as in flight.
  await assert.rejects(
    handleOfflineCommand(["offline", "requeue", midClaim.id, "--confirm"], config),
    /in flight/,
  );

  // Once past STALE_UNOWNED_CLAIM_MS (60s), requeue recovers the mid-claim crash.
  const originalNow = Date.now;
  Date.now = () => originalNow() + 61_000;
  try {
    const requeued = await handleOfflineCommand(["offline", "requeue", midClaim.id, "--confirm"], config);
    assert.deepEqual(requeued.result, { requeued: midClaim.id });
  } finally {
    Date.now = originalNow;
  }

  const replayMid = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => ({
    id: "mem-mid-recovered",
    category: "agent",
  }));
  assert.equal(replayMid.result.outcomes[0].status, "sent");

  // 2. Legacy pre-PR-#586 claims with claimed_at but no claim_pid or failed_at.
  process.env.MEMOREX_OFFLINE = "1";
  const legacyRecent = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "recent unowned legacy claim", category: "agent" },
    config,
  );
  const legacyOld = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "30-day-old legacy claim", category: "agent" },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  const recentQueued = JSON.parse(await readFile(path.join(dir, `${legacyRecent.id}.queued.json`), "utf8"));
  await rm(path.join(dir, `${legacyRecent.id}.queued.json`));
  await writeFile(
    path.join(dir, `${legacyRecent.id}.claimed.json`),
    JSON.stringify({ ...recentQueued, claimed_at: new Date().toISOString() }, null, 2),
    { mode: 0o600 },
  );

  const oldQueued = JSON.parse(await readFile(path.join(dir, `${legacyOld.id}.queued.json`), "utf8"));
  await rm(path.join(dir, `${legacyOld.id}.queued.json`));
  await writeFile(
    path.join(dir, `${legacyOld.id}.claimed.json`),
    JSON.stringify({ ...oldQueued, claimed_at: thirtyDaysAgo.toISOString() }, null, 2),
    { mode: 0o600 },
  );

  await assert.rejects(
    handleOfflineCommand(["offline", "requeue", legacyRecent.id, "--confirm"], config),
    /in flight/,
  );

  const requeuedOld = await handleOfflineCommand(["offline", "requeue", legacyOld.id, "--confirm"], config);
  assert.deepEqual(requeuedOld.result, { requeued: legacyOld.id });
});

test("replay records failed_at on pre-persist writeJsonAtomic failure without clobbering another claim_token", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-pre-persist-fail-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-pre-persist" };
  const dir = scopedQueueDir(root, config);

  process.env.MEMOREX_OFFLINE = "1";
  const first = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "fails before claim_token persist", category: "agent" },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  // Fail writeJsonAtomic once before claim_token is written; catch block should record failed_at.
  const originalStringify = JSON.stringify;
  let injected = false;
  JSON.stringify = (value, ...rest) => {
    if (!injected && value && typeof value === "object" && value.id === first.id && value.claim_token && !value.failed_at) {
      injected = true;
      throw new Error("simulated pre-persist write failure");
    }
    return originalStringify(value, ...rest);
  };
  let replay;
  try {
    replay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, assert.fail);
  } finally {
    JSON.stringify = originalStringify;
  }

  assert.equal(injected, true);
  assert.equal(replay.result.outcomes[0].status, "quarantined");
  assert.match(replay.result.outcomes[0].error, /simulated pre-persist write failure/);

  const claimedDisk = JSON.parse(await readFile(path.join(dir, `${first.id}.claimed.json`), "utf8"));
  assert.ok(claimedDisk.failed_at);
  assert.equal(claimedDisk.last_error, "simulated pre-persist write failure");

  // Because failed_at was persisted, requeue succeeds immediately without waiting 60s.
  const requeued = await handleOfflineCommand(["offline", "requeue", first.id, "--confirm"], config);
  assert.deepEqual(requeued.result, { requeued: first.id });

  const recoveredReplay = await handleOfflineCommand(["offline", "replay", "--confirm"], config, async () => ({
    id: "mem-pre-persist-recovered",
    category: "agent",
  }));
  assert.equal(recoveredReplay.result.outcomes[0].status, "sent");

  // If another owner already wrote a different claim_token before catch runs, do not overwrite it.
  process.env.MEMOREX_OFFLINE = "1";
  const second = await createOfflineRequest(assert.fail)(
    "/v1/memories",
    "POST",
    { content: "owned by another claim_token", category: "agent" },
    config,
  );
  delete process.env.MEMOREX_OFFLINE;

  const secondClaimedPath = path.join(dir, `${second.id}.claimed.json`);
  const foreignToken = randomUUID();
  let injectedForeign = false;
  JSON.stringify = (value, ...rest) => {
    if (!injectedForeign && value && typeof value === "object" && value.id === second.id && value.claim_token && !value.failed_at) {
      injectedForeign = true;
      const foreignClaim = { ...value, claim_token: foreignToken };
      writeFileSync(secondClaimedPath, originalStringify(foreignClaim, null, 2), { mode: 0o600 });
      throw new Error("simulated pre-persist race");
    }
    return originalStringify(value, ...rest);
  };
  try {
    await handleOfflineCommand(["offline", "replay", "--confirm"], config, assert.fail);
  } finally {
    JSON.stringify = originalStringify;
  }

  const secondDisk = JSON.parse(await readFile(secondClaimedPath, "utf8"));
  assert.equal(secondDisk.claim_token, foreignToken);
  assert.equal(secondDisk.failed_at, undefined);
});

test("orphaned .requeue files are recovered for dead PIDs and preserved for live PIDs across commands", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-requeue-orphan-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_QUEUE_DIR"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_QUEUE_DIR = root;
  const config = { url: "https://hub.example", token: "token-orphan-requeue" };
  const dir = scopedQueueDir(root, config);
  const deadPid = await spawnDeadPid();

  const enqueueAndStage = async (content, pid, extraClaimFields = {}) => {
    process.env.MEMOREX_OFFLINE = "1";
    const { id } = await createOfflineRequest(assert.fail)("/v1/memories", "POST", { content, category: "agent" }, config);
    delete process.env.MEMOREX_OFFLINE;
    const queuedPath = path.join(dir, `${id}.queued.json`);
    const item = JSON.parse(await readFile(queuedPath, "utf8"));
    await rm(queuedPath);
    const claim = {
      ...item,
      claimed_at: new Date().toISOString(),
      claim_token: randomUUID(),
      claim_pid: deadPid,
      failed_at: new Date().toISOString(),
      last_error: "timeout",
      ...extraClaimFields,
    };
    const stagingName = `${id}.claimed.json.${pid}.${randomUUID()}.requeue`;
    await writeFile(path.join(dir, stagingName), JSON.stringify(claim, null, 2), { mode: 0o600 });
    return { id, item, claim, stagingName };
  };

  // 1. status recovers dead-PID .requeue and leaves live-PID .requeue alone.
  const forStatus = await enqueueAndStage("recover via status", deadPid);
  const liveItem = await enqueueAndStage("active requeue in progress", process.pid);

  const status = (await handleOfflineCommand(["offline", "status"], config)).result;
  assert.deepEqual(status.quarantined, [forStatus.id]);
  const filesAfterStatus = await readdir(dir);
  assert.ok(filesAfterStatus.includes(`${forStatus.id}.claimed.json`));
  assert.ok(!filesAfterStatus.includes(forStatus.stagingName));
  assert.ok(filesAfterStatus.includes(liveItem.stagingName));
  assert.ok(!filesAfterStatus.includes(`${liveItem.id}.claimed.json`));

  // EPERM on embedded PID is also treated as alive and skipped.
  const epermItem = await enqueueAndStage("eperm requeue", deadPid);
  const originalKill = process.kill;
  process.kill = (pid, signal) => {
    if (pid === deadPid && signal === 0) {
      const err = new Error("operation not permitted");
      err.code = "EPERM";
      throw err;
    }
    return originalKill.call(process, pid, signal);
  };
  try {
    await assert.rejects(
      handleOfflineCommand(["offline", "inspect", epermItem.id], config),
      /not found/,
    );
    assert.ok((await readdir(dir)).includes(epermItem.stagingName));
  } finally {
    process.kill = originalKill;
  }

  // 2. inspect recovers dead-PID .requeue (now with real process.kill returning ESRCH).
  const inspected = (await handleOfflineCommand(["offline", "inspect", epermItem.id], config)).result;
  assert.equal(inspected.state, "quarantined");
  assert.equal(inspected.id, epermItem.id);
  assert.ok(!(await readdir(dir)).includes(epermItem.stagingName));

  // 3. requeue recovers dead-PID .requeue and moves item to .queued.json.
  const forRequeue = await enqueueAndStage("recover via requeue", deadPid);
  const requeued = (await handleOfflineCommand(["offline", "requeue", forRequeue.id, "--confirm"], config)).result;
  assert.deepEqual(requeued, { requeued: forRequeue.id });
  assert.ok((await readdir(dir)).includes(`${forRequeue.id}.queued.json`));
  assert.ok(!(await readdir(dir)).includes(forRequeue.stagingName));

  // 4. discard recovers dead-PID .requeue and removes the restored claim.
  const forDiscard = await enqueueAndStage("recover via discard", deadPid);
  const discarded = (await handleOfflineCommand(["offline", "discard", forDiscard.id], config)).result;
  assert.deepEqual(discarded, { discarded: forDiscard.id });
  const filesAfterDiscard = await readdir(dir);
  assert.ok(!filesAfterDiscard.includes(forDiscard.stagingName));
  assert.ok(!filesAfterDiscard.includes(`${forDiscard.id}.claimed.json`));

  // 5. replay recovers dead-PID .requeue to .claimed.json without auto-replaying it,
  //    while still replaying genuinely queued items.
  const forReplay = await enqueueAndStage("recover via replay", deadPid);
  let sentIds = [];
  const replay = (await handleOfflineCommand(["offline", "replay", "--confirm"], config, async (_p, _m, body) => {
    sentIds.push(body.metadata.offline_queue_id);
    return { id: `mem-${body.metadata.offline_queue_id}`, category: "agent" };
  })).result;
  assert.deepEqual(sentIds, [forRequeue.id]);
  assert.equal(replay.outcomes.length, 1);
  assert.equal(replay.outcomes[0].id, forRequeue.id);
  assert.ok((await readdir(dir)).includes(`${forReplay.id}.claimed.json`));
  assert.ok(!(await readdir(dir)).includes(forReplay.stagingName));

  // 6. .sent.json precedence: dead-PID .requeue is deleted without restoring .claimed.json.
  const sentOrphan = await enqueueAndStage("sent precedence", deadPid);
  await writeFile(
    path.join(dir, `${sentOrphan.id}.sent.json`),
    JSON.stringify({ id: sentOrphan.id, completed_at: new Date().toISOString(), memory_id: "mem-sent" }, null, 2),
    { mode: 0o600 },
  );
  const inspectedSent = (await handleOfflineCommand(["offline", "inspect", sentOrphan.id], config)).result;
  assert.equal(inspectedSent.state, "completed");
  const filesAfterSent = await readdir(dir);
  assert.ok(!filesAfterSent.includes(sentOrphan.stagingName));
  assert.ok(!filesAfterSent.includes(`${sentOrphan.id}.claimed.json`));

  // 7. .queued.json precedence: dead-PID .requeue is deleted without restoring .claimed.json.
  const queuedOrphan = await enqueueAndStage("queued precedence", deadPid);
  await writeFile(
    path.join(dir, `${queuedOrphan.id}.queued.json`),
    JSON.stringify(queuedOrphan.item, null, 2),
    { mode: 0o600 },
  );
  const inspectedQueued = (await handleOfflineCommand(["offline", "inspect", queuedOrphan.id], config)).result;
  assert.equal(inspectedQueued.state, "queued");
  const filesAfterQueued = await readdir(dir);
  assert.ok(!filesAfterQueued.includes(queuedOrphan.stagingName));
  assert.ok(!filesAfterQueued.includes(`${queuedOrphan.id}.claimed.json`));

  // 8. Existing .claimed.json is never clobbered (EEXIST) and concurrent recovery does not fail.
  const existingClaimItem = await enqueueAndStage("orphan should not clobber", deadPid);
  const newerClaim = { ...existingClaimItem.claim, last_error: "newer claim preserved" };
  await writeFile(
    path.join(dir, `${existingClaimItem.id}.claimed.json`),
    JSON.stringify(newerClaim, null, 2),
    { mode: 0o600 },
  );
  const concurrentItem = await enqueueAndStage("concurrent recovery", deadPid);
  await Promise.all([
    handleOfflineCommand(["offline", "status"], config),
    handleOfflineCommand(["offline", "status"], config),
    handleOfflineCommand(["offline", "inspect", concurrentItem.id], config),
  ]);
  const preservedClaim = JSON.parse(await readFile(path.join(dir, `${existingClaimItem.id}.claimed.json`), "utf8"));
  assert.equal(preservedClaim.last_error, "newer claim preserved");
  const filesAfterConcurrent = await readdir(dir);
  assert.ok(!filesAfterConcurrent.includes(existingClaimItem.stagingName));
  assert.ok(filesAfterConcurrent.includes(`${concurrentItem.id}.claimed.json`));
  assert.ok(!filesAfterConcurrent.includes(concurrentItem.stagingName));
  // Live-PID staging file is still untouched.
  assert.ok(filesAfterConcurrent.includes(liveItem.stagingName));
});

test("POST /v1/memories/preview preserves cached reads while POST /v1/memories clears the cache", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "memorex-preview-cache-test-"));
  const env = { ...process.env };
  t.after(async () => {
    for (const name of ["MEMOREX_OFFLINE", "MEMOREX_CACHE_DIR", "MEMOREX_CACHE_TTL_SEC"]) {
      if (env[name] === undefined) delete process.env[name]; else process.env[name] = env[name];
    }
    await rm(root, { recursive: true, force: true });
  });
  process.env.MEMOREX_CACHE_DIR = root;
  process.env.MEMOREX_CACHE_TTL_SEC = "300";
  delete process.env.MEMOREX_OFFLINE;

  const config = { url: "https://hub.example", token: "token-preview" };
  const getPath = "/v1/memories/agent/mem-preview";
  const recallBody = { profile: "coding", compact: true, categories: ["agent"], query: "rolling updates" };

  let version = 1;
  let calls = 0;
  const wrapped = createOfflineRequest(async (pathname, method) => {
    calls += 1;
    if (method === "GET") return { id: "mem-preview", version };
    if (pathname === "/v1/recall") return { results: [{ id: "mem-preview", version }] };
    if (pathname.startsWith("/v1/memories/preview")) {
      return { stored: false, category: "agent", similar_memories: [], similar_check_status: "ok" };
    }
    return { id: "mem-new", category: "agent" };
  });

  // Populate cache with GET and compact coding recall.
  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-preview", version: 1 });
  assert.deepEqual(await wrapped("/v1/recall", "POST", recallBody, config), { results: [{ id: "mem-preview", version: 1 }] });
  assert.equal(calls, 2);

  // Read-only dry-run preview (with and without query string) must preserve cached reads.
  version = 2;
  const previewRes = await wrapped(
    "/v1/memories/preview",
    "POST",
    { content: "draft note", category: "agent", dry_run: true },
    config,
  );
  assert.equal(previewRes.stored, false);
  await wrapped(
    "/v1/memories/preview?check_similar=true",
    "POST",
    { content: "draft note", category: "agent", dry_run: true },
    config,
  );
  assert.equal(calls, 4);

  // Cached reads must still serve version 1 without hitting backend.
  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-preview", version: 1 });
  assert.deepEqual(await wrapped("/v1/recall", "POST", recallBody, config), { results: [{ id: "mem-preview", version: 1 }] });
  assert.equal(calls, 4);

  // Actual POST /v1/memories mutation must still clear the cache.
  await wrapped("/v1/memories", "POST", { content: "real note", category: "agent" }, config);
  assert.equal(calls, 5);

  assert.deepEqual(await wrapped(getPath, "GET", undefined, config), { id: "mem-preview", version: 2 });
  assert.deepEqual(await wrapped("/v1/recall", "POST", recallBody, config), { results: [{ id: "mem-preview", version: 2 }] });
  assert.equal(calls, 7);
});
