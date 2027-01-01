import { createHash, randomUUID } from "node:crypto";
import { link, mkdir, readFile, readdir, rename, rm, stat, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";

const UUID_PATTERN = /^[a-f0-9-]{36}$/;
const REQUEUE_STAGING_PATTERN = /^([a-f0-9-]{36})\.claimed\.json\.([1-9]\d*)\.[a-f0-9-]{36}\.requeue$/;
const STATE_SUFFIXES = [
  ["sent", "completed"],
  ["claimed", "quarantined"],
  ["queued", "queued"],
];
const OFFLINE_USAGE = "usage: memorex offline status [--verbose] | inspect <id> | replay --confirm | requeue <id> --confirm | discard <id>";
const REPLAY_CONCURRENCY = 5;
const STALE_UNOWNED_CLAIM_MS = 60_000;

const defaultRoot = path.join(os.homedir(), ".local", "state", "memorex");
const cacheRoot = () => process.env.MEMOREX_CACHE_DIR || path.join(os.homedir(), ".cache", "memorex", "responses");
const hash = (value) => createHash("sha256").update(value).digest("hex");
const identityScope = (config) => {
  const identity = [
    process.env.MEMOREX_AGENT || "agent",
    process.env.MEMOREX_DEVICE || os.hostname(),
    config?.url || "",
    hash(config?.token || "anonymous"),
  ].join("\n");
  return hash(identity).slice(0, 24);
};
const cacheScopeRoot = (config) => path.join(cacheRoot(), identityScope(config));
const queueRoot = (config) => {
  const root = process.env.MEMOREX_QUEUE_DIR || path.join(defaultRoot, "offline-queue");
  return path.join(root, identityScope(config));
};

async function secureDirectory(directory) {
  await mkdir(directory, { recursive: true, mode: 0o700 });
  const info = await stat(directory);
  if ((info.mode & 0o077) !== 0) {
    throw new Error(`local directory must be private (mode 0700): ${directory}`);
  }
}

function isCacheable(pathname, method, config) {
  if (method !== "GET" || !process.env.MEMOREX_CACHE_TTL_SEC) return false;
  if (config.token && config.token === process.env.MEMORY_MAIL_TOKEN) return false;
  if (/\/(?:open|original|attachments)(?:\/|\?|$)/.test(pathname)) return false;
  return /^\/v1\/memories\/(agent|code|documents|obsidian)(?:\/|\?)/.test(pathname);
}

function isCacheableRecall(pathname, method, body) {
  return method === "POST" && pathname === "/v1/recall" && body?.profile === "coding" &&
    body?.compact === true && !(body?.categories || []).some((category) => category === "emails");
}

function isMemoryMutation(pathname, method) {
  if (typeof pathname !== "string" || typeof method !== "string") return false;
  const normalizedMethod = method.toUpperCase();
  if (normalizedMethod === "GET" || normalizedMethod === "HEAD" || normalizedMethod === "OPTIONS") return false;
  if (/^\/v1\/memories\/preview(?:\?|$)/.test(pathname)) return false;
  return /^\/v1\/memories(?:\/|\?|$)/.test(pathname);
}

function cacheKey(pathname, method, body, config) {
  return hash([
    config.url,
    hash(config.token || "anonymous"),
    process.env.MEMOREX_AGENT || "agent",
    process.env.MEMOREX_DEVICE || os.hostname(),
    method,
    pathname,
    body === undefined ? "" : JSON.stringify(body),
  ].join("\n"));
}

async function readCache(key, ttl, config) {
  try {
    const filename = path.join(cacheScopeRoot(config), `${key}.json`);
    const info = await stat(filename);
    const age = (Date.now() - info.mtimeMs) / 1000;
    if (age > ttl || info.size > 2_000_000) return undefined;
    return JSON.parse(await readFile(filename, "utf8"));
  } catch {
    return undefined;
  }
}

async function writeCache(key, value, config) {
  const directory = cacheScopeRoot(config);
  await secureDirectory(directory);
  const filename = path.join(directory, `${key}.json`);
  const temporary = `${filename}.${process.pid}.${randomUUID()}.tmp`;
  const data = JSON.stringify(value);
  if (Buffer.byteLength(data) > 2_000_000) return;
  try {
    await writeFile(temporary, data, { mode: 0o600, flag: "wx" });
    await rename(temporary, filename);
  } finally {
    await rm(temporary, { force: true });
  }
}

async function clearCacheScope(config) {
  await rm(cacheScopeRoot(config), { recursive: true, force: true });
}

async function writeJsonAtomic(filename, value) {
  const temporary = `${filename}.${process.pid}.${randomUUID()}.tmp`;
  const data = JSON.stringify(value, null, 2);
  try {
    await writeFile(temporary, data, { mode: 0o600, flag: "wx" });
    await rename(temporary, filename);
  } finally {
    await rm(temporary, { force: true });
  }
}

async function writeJsonExclusiveAtomic(filename, value) {
  const temporary = `${filename}.${process.pid}.${randomUUID()}.tmp`;
  const data = JSON.stringify(value, null, 2);
  try {
    await writeFile(temporary, data, { mode: 0o600, flag: "wx" });
    await link(temporary, filename);
  } finally {
    await rm(temporary, { force: true });
  }
}

async function fileExists(filename) {
  try {
    await stat(filename);
    return true;
  } catch (error) {
    if (error.code === "ENOENT") return false;
    throw error;
  }
}

function isProcessAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error.code === "ESRCH") return false;
    if (error.code === "EPERM") return true;
    throw error;
  }
}

async function recoverOrphanedRequeueFiles(directory) {
  const files = (await readdir(directory)).sort();
  for (const name of files) {
    const match = REQUEUE_STAGING_PATTERN.exec(name);
    if (!match) continue;
    const id = match[1];
    const pid = Number(match[2]);
    if (!Number.isSafeInteger(pid) || pid <= 0) continue;
    if (isProcessAlive(pid)) continue;

    const staging = path.join(directory, name);
    const sent = path.join(directory, `${id}.sent.json`);
    const queued = path.join(directory, `${id}.queued.json`);
    const claimed = path.join(directory, `${id}.claimed.json`);

    if (await fileExists(sent) || await fileExists(queued)) {
      await rm(staging, { force: true });
      continue;
    }

    try {
      await link(staging, claimed);
    } catch (error) {
      if (error.code === "ENOENT") continue;
      if (error.code !== "EEXIST") throw error;
    }
    await rm(staging, { force: true });
  }
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function withProvenanceMetadata(body, { createdAt, id, overwrite = false }) {
  const existingMetadata = isPlainObject(body?.metadata) ? body.metadata : {};
  const nextMetadata = { ...existingMetadata };
  if (overwrite || nextMetadata.queued_at === undefined) {
    if (createdAt !== undefined) nextMetadata.queued_at = createdAt;
  }
  if (overwrite || nextMetadata.offline_queue_id === undefined) {
    if (id !== undefined) nextMetadata.offline_queue_id = id;
  }
  return {
    ...body,
    metadata: nextMetadata,
  };
}

function contentPreview(content) {
  if (typeof content !== "string") return null;
  const flattened = content.replace(/\s+/gu, " ").trim();
  const chars = [...flattened];
  return chars.length > 120 ? `${chars.slice(0, 119).join("")}…` : flattened;
}

function recallFilterHint(id) {
  return `offline_queue_id:=:${id}`;
}

async function readQueueEntry(filePath, state, fallbackId) {
  let raw;
  try {
    raw = await readFile(filePath, "utf8");
  } catch (error) {
    return { ok: false, id: fallbackId, state, error: error.message };
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    return { ok: false, id: fallbackId, state, corrupt: true, error: error.message };
  }
  if (!isPlainObject(parsed)) {
    return { ok: false, id: fallbackId, state, corrupt: true, error: "queue entry must be a JSON object" };
  }
  return { ok: true, id: typeof parsed.id === "string" && parsed.id ? parsed.id : fallbackId, state, data: parsed };
}

function summarizeEntry(entry) {
  if (!entry.ok) {
    return {
      id: entry.id,
      state: entry.state,
      corrupt: Boolean(entry.corrupt),
      error: entry.error,
      recall_filter: recallFilterHint(entry.id),
    };
  }
  const { id, state, data } = entry;
  return {
    id,
    state,
    created_at: data.created_at ?? null,
    queued_at: data.queued_at ?? data.body?.metadata?.queued_at ?? data.created_at ?? null,
    claimed_at: data.claimed_at ?? null,
    failed_at: data.failed_at ?? null,
    completed_at: data.completed_at ?? null,
    last_error: data.last_error ?? null,
    memory_id: data.memory_id ?? null,
    category: data.category ?? data.body?.category ?? null,
    content_preview: contentPreview(data.body?.content),
    recall_filter: recallFilterHint(id),
  };
}

function inspectEntry(entry) {
  if (!entry.ok) {
    return {
      id: entry.id,
      state: entry.state,
      corrupt: Boolean(entry.corrupt),
      error: entry.error,
      last_error: null,
      recall_filter: recallFilterHint(entry.id),
    };
  }
  const { id, state, data } = entry;
  const inspected = {
    id,
    state,
    created_at: data.created_at ?? null,
    queued_at: data.queued_at ?? data.body?.metadata?.queued_at ?? data.created_at ?? null,
    claimed_at: data.claimed_at ?? null,
    failed_at: data.failed_at ?? null,
    completed_at: data.completed_at ?? null,
    last_error: data.last_error ?? null,
    memory_id: data.memory_id ?? null,
    category: data.category ?? data.body?.category ?? null,
    content_preview: contentPreview(data.body?.content),
    recall_filter: recallFilterHint(id),
  };
  const project = data.project ?? data.body?.metadata?.project;
  if (project !== undefined) inspected.project = project;
  if (data.requeued_at !== undefined) inspected.requeued_at = data.requeued_at;
  if (data.url !== undefined) inspected.url = data.url;
  if (data.agent !== undefined) inspected.agent = data.agent;
  if (data.device !== undefined) inspected.device = data.device;
  if (data.method !== undefined) inspected.method = data.method;
  if (data.path !== undefined) inspected.path = data.path;
  if (data.body !== undefined) inspected.body = data.body;
  return inspected;
}

async function enqueueStore(pathname, method, body, config) {
  const directory = queueRoot(config);
  await secureDirectory(directory);
  const id = randomUUID();
  const createdAt = new Date().toISOString();
  const item = {
    id,
    created_at: createdAt,
    url: config.url,
    token_hash: hash(config.token || "anonymous"),
    agent: process.env.MEMOREX_AGENT || "agent",
    device: process.env.MEMOREX_DEVICE || os.hostname(),
    path: pathname,
    method,
    body: withProvenanceMetadata(body, { createdAt, id, overwrite: true }),
  };
  // Publish with a rename so a concurrent replay never reads a half-written item.
  await writeJsonAtomic(path.join(directory, `${id}.queued.json`), item);
  return { queued: true, id };
}

export function createOfflineRequest(request) {
  return async (pathname, method, body, config) => {
    const ttl = Number(process.env.MEMOREX_CACHE_TTL_SEC || 0);
    const cacheable = Number.isFinite(ttl) && ttl > 0 &&
      (isCacheable(pathname, method, config) || isCacheableRecall(pathname, method, body));
    const key = cacheable ? cacheKey(pathname, method, body, config) : null;

    if (cacheable) {
      const cached = await readCache(key, ttl, config);
      if (cached !== undefined) {
        console.error("memorex: using a locally cached response");
        return cached;
      }
    }

    if (process.env.MEMOREX_OFFLINE === "1") {
      if (method === "POST" && pathname === "/v1/memories" && body?.category !== "emails") {
        if (typeof body.content !== "string" || !body.content.trim() || !/^[a-z][a-z0-9_]{0,62}$/.test(body.category || "agent")) {
          throw new Error("offline queue requires a valid memory store body");
        }
        return enqueueStore(pathname, method, body, config);
      }
      throw new Error("no eligible cached result or store operation; no network request was made");
    }

    const result = await request(pathname, method, body, config);
    if (isMemoryMutation(pathname, method)) {
      if (result?.success !== false) {
        await clearCacheScope(config);
      }
    } else if (
      cacheable &&
      !result?.partial &&
      !result?.degraded &&
      !result?.embedding_fallback &&
      result?.success !== false
    ) {
      await writeCache(key, result, config);
    }
    return result;
  };
}

export async function handleOfflineCommand(args, config, request) {
  if (args[0] !== "offline") return undefined;
  const action = args[1];
  const directory = queueRoot(config);
  await secureDirectory(directory);
  if (action === "status" && (args.length === 2 || (args.length === 3 && args[2] === "--verbose"))) {
    await recoverOrphanedRequeueFiles(directory);
    const verbose = args[2] === "--verbose";
    const files = (await readdir(directory)).sort();
    const completedFiles = files.filter((name) => name.endsWith(".sent.json"));
    const completedIds = new Set(completedFiles.map((name) => name.split(".")[0]));
    const queuedFiles = files.filter((name) => name.endsWith(".queued.json") && !completedIds.has(name.split(".")[0]));
    const quarantinedFiles = files.filter((name) => name.endsWith(".claimed.json") && !completedIds.has(name.split(".")[0]));
    if (!verbose) {
      return { handled: true, result: {
        queued: queuedFiles.map((name) => name.split(".")[0]),
        quarantined: quarantinedFiles.map((name) => name.split(".")[0]),
        completed: completedFiles.map((name) => name.split(".")[0]),
      } };
    }
    const loadGroup = (names, state) => Promise.all(
      names.map(async (name) => summarizeEntry(await readQueueEntry(path.join(directory, name), state, name.split(".")[0]))),
    );
    return { handled: true, result: {
      queued: await loadGroup(queuedFiles, "queued"),
      quarantined: await loadGroup(quarantinedFiles, "quarantined"),
      completed: await loadGroup(completedFiles, "completed"),
    } };
  }
  if (action === "inspect" && args.length === 3 && UUID_PATTERN.test(args[2])) {
    await recoverOrphanedRequeueFiles(directory);
    const id = args[2];
    for (const [suffix, state] of STATE_SUFFIXES) {
      const candidate = path.join(directory, `${id}.${suffix}.json`);
      try {
        await stat(candidate);
      } catch (error) {
        if (error.code === "ENOENT") continue;
        throw error;
      }
      const entry = await readQueueEntry(candidate, state, id);
      return { handled: true, result: inspectEntry(entry) };
    }
    throw new Error(`offline queue item not found: ${id}`);
  }
  if (action === "requeue" && args.length === 4 && UUID_PATTERN.test(args[2]) && args[3] === "--confirm") {
    await recoverOrphanedRequeueFiles(directory);
    const id = args[2];
    const claimed = path.join(directory, `${id}.claimed.json`);
    const queued = path.join(directory, `${id}.queued.json`);
    const sent = path.join(directory, `${id}.sent.json`);
    if (await fileExists(sent)) {
      await rm(claimed, { force: true });
      throw new Error(`offline queue item is already completed: ${id}`);
    }
    let raw;
    try {
      raw = await readFile(claimed, "utf8");
    } catch (error) {
      if (error.code === "ENOENT") {
        throw new Error(`offline queue item is not quarantined: ${id}`);
      }
      throw error;
    }
    if (await fileExists(queued)) {
      throw new Error(`offline queue item is already queued: ${id}`);
    }
    let item;
    try {
      item = JSON.parse(raw);
    } catch (error) {
      throw new Error(`quarantined item has corrupt JSON: ${id} (${error.message})`);
    }
    if (!isPlainObject(item)) {
      throw new Error(`quarantined item has corrupt JSON: ${id}`);
    }
    if (!item.failed_at) {
      if (Number.isInteger(item.claim_pid) && item.claim_pid > 0) {
        if (isProcessAlive(item.claim_pid)) {
          throw new Error(`offline queue item is currently in flight: ${id}`);
        }
      } else if (item.claim_pid == null) {
        const parsedClaimedAt = typeof item.claimed_at === "string" ? Date.parse(item.claimed_at) : Number.NaN;
        let claimedAtMs = Number.isFinite(parsedClaimedAt) ? parsedClaimedAt : Number.NaN;
        if (!Number.isFinite(claimedAtMs)) {
          try {
            claimedAtMs = (await stat(claimed)).ctimeMs;
          } catch (error) {
            if (error.code === "ENOENT") {
              throw new Error(`offline queue item is not quarantined: ${id}`);
            }
            throw error;
          }
        }
        if (Date.now() - claimedAtMs < STALE_UNOWNED_CLAIM_MS) {
          throw new Error(`offline queue item is currently in flight: ${id}`);
        }
      } else {
        throw new Error(`offline queue item is currently in flight: ${id}`);
      }
    }
    const requeuedItem = { ...item, requeued_at: new Date().toISOString() };
    delete requeuedItem.claimed_at;
    delete requeuedItem.claim_token;
    delete requeuedItem.claim_pid;
    delete requeuedItem.last_error;
    delete requeuedItem.failed_at;
    const staging = `${claimed}.${process.pid}.${randomUUID()}.requeue`;
    try {
      await rename(claimed, staging);
    } catch (error) {
      if (error.code === "ENOENT") throw new Error(`offline queue item is not quarantined: ${id}`);
      throw error;
    }
    try {
      if (await fileExists(sent)) {
        await rm(staging, { force: true });
        throw new Error(`offline queue item is already completed: ${id}`);
      }
      await writeJsonExclusiveAtomic(queued, requeuedItem);
    } catch (error) {
      if (error.code === "EEXIST") {
        try {
          await rename(staging, claimed);
        } catch {}
        throw new Error(`offline queue item is already queued: ${id}`);
      }
      if (await fileExists(staging)) {
        try {
          await rename(staging, claimed);
        } catch {}
      }
      throw error;
    }
    await rm(staging, { force: true });
    return { handled: true, result: { requeued: id } };
  }
  if (action === "discard" && args.length === 3 && UUID_PATTERN.test(args[2])) {
    await recoverOrphanedRequeueFiles(directory);
    let removed = false;
    for (const suffix of ["queued", "claimed", "sent"]) {
      try { await rm(path.join(directory, `${args[2]}.${suffix}.json`)); removed = true; } catch {}
    }
    if (!removed) throw new Error(`offline queue item not found: ${args[2]}`);
    return { handled: true, result: { discarded: args[2] } };
  }
  if (action === "replay" && args.length === 3 && args[2] === "--confirm") {
    if (process.env.MEMOREX_OFFLINE === "1") {
      throw new Error("cannot replay while MEMOREX_OFFLINE=1");
    }
    await recoverOrphanedRequeueFiles(directory);
    const queued = (await readdir(directory)).filter((name) => name.endsWith(".queued.json")).sort();
    const outcomes = new Array(queued.length);
    let nextIndex = 0;
    let failed = false;
    let fatalError;
    let cacheInvalidationNeeded = false;

    async function worker() {
      while (!failed && nextIndex < queued.length) {
        const index = nextIndex;
        nextIndex += 1;
        const name = queued[index];
        const source = path.join(directory, name);
        const claimed = source.replace(/\.queued\.json$/, ".claimed.json");
        const sent = source.replace(/\.queued\.json$/, ".sent.json");
        try {
          await rename(source, claimed);
        } catch (error) {
          if (error.code === "ENOENT") continue; // Another process claimed this item.
          if (!failed) {
            failed = true;
            fatalError = error;
          }
          return;
        }
        let item;
        let claimPersisted = false;
        const claimToken = randomUUID();
        try {
          if (await fileExists(sent)) {
            await rm(claimed, { force: true });
            outcomes[index] = { id: name.split(".")[0], status: "sent", already_sent: true };
            continue;
          }
          const parsed = JSON.parse(await readFile(claimed, "utf8"));
          if (!isPlainObject(parsed)) {
            throw new Error("queued item must be a JSON object");
          }
          item = {
            ...parsed,
            claimed_at: new Date().toISOString(),
            claim_token: claimToken,
            claim_pid: process.pid,
          };
          await writeJsonAtomic(claimed, item);
          claimPersisted = true;
          if (item.url !== config.url || item.token_hash !== hash(config.token || "anonymous") ||
              item.agent !== (process.env.MEMOREX_AGENT || "agent") ||
              item.device !== (process.env.MEMOREX_DEVICE || os.hostname())) {
            throw new Error("queued item gateway or token does not match current configuration");
          }
          if (item.method !== "POST" || item.path !== "/v1/memories" ||
              typeof item.body?.content !== "string" || !item.body.content.trim() ||
              item.body.category === "emails" || !/^[a-z][a-z0-9_]{0,62}$/.test(item.body.category || "agent")) {
            throw new Error("queued item is not a valid memory store");
          }
          const replayBody = withProvenanceMetadata(item.body, {
            createdAt: item.created_at,
            id: item.id,
            overwrite: false,
          });
          if (await fileExists(sent)) {
            await rm(claimed, { force: true });
            outcomes[index] = { id: item.id, status: "sent", already_sent: true };
            continue;
          }
          const result = await request(item.path, item.method, replayBody, config);
          if (result?.success !== false) cacheInvalidationNeeded = true;
          const completedReceipt = {
            id: item.id,
            completed_at: new Date().toISOString(),
            created_at: item.created_at ?? null,
            queued_at: replayBody.metadata?.queued_at ?? item.created_at ?? null,
            category: result?.category ?? replayBody.category ?? null,
            memory_id: result?.id ?? null,
          };
          if (replayBody.metadata?.project !== undefined) {
            completedReceipt.project = replayBody.metadata.project;
          }
          await writeJsonExclusiveAtomic(sent, completedReceipt);
          // The send succeeded even if a requeue or discard already moved the claim.
          await rm(claimed, { force: true });
          outcomes[index] = { id: item.id, status: "sent", result };
        } catch (error) {
          // A claim is never automatically retried because the server may have committed it.
          try {
            if (await fileExists(sent)) {
              await rm(claimed, { force: true });
              outcomes[index] = { id: item?.id || name.split(".")[0], status: "sent", already_sent: true };
              continue;
            }
          } catch {}
          if (isPlainObject(item)) {
            try {
              const current = JSON.parse(await readFile(claimed, "utf8"));
              if (
                isPlainObject(current) &&
                (current.claim_token === claimToken || (!claimPersisted && current.claim_token === undefined))
              ) {
                await writeJsonAtomic(claimed, {
                  ...item,
                  last_error: error.message,
                  failed_at: new Date().toISOString(),
                });
              }
            } catch {}
          }
          outcomes[index] = { id: name.split(".")[0], status: "quarantined", error: error.message };
        }
      }
    }


    const workerCount = Math.min(REPLAY_CONCURRENCY, queued.length);
    await Promise.all(Array.from({ length: workerCount }, () => worker()));
    if (cacheInvalidationNeeded) await clearCacheScope(config);
    if (failed) throw fatalError;
    return { handled: true, result: { outcomes: outcomes.filter((outcome) => outcome !== undefined) } };
  }
  throw new Error(OFFLINE_USAGE);
}
