import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, readdir, rename, rm, stat, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";

const defaultRoot = path.join(os.homedir(), ".local", "state", "memorex");
const cacheRoot = () => process.env.MEMOREX_CACHE_DIR || path.join(os.homedir(), ".cache", "memorex", "responses");
const queueRoot = (config) => {
  const root = process.env.MEMOREX_QUEUE_DIR || path.join(defaultRoot, "offline-queue");
  const identity = [
    process.env.MEMOREX_AGENT || "agent",
    process.env.MEMOREX_DEVICE || os.hostname(),
    config?.url || "",
    hash(config?.token || "anonymous"),
  ].join("\n");
  return path.join(root, hash(identity).slice(0, 24));
};
const hash = (value) => createHash("sha256").update(value).digest("hex");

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

async function readCache(key, ttl) {
  try {
    const filename = path.join(cacheRoot(), `${key}.json`);
    const info = await stat(filename);
    const age = (Date.now() - info.mtimeMs) / 1000;
    if (age > ttl || info.size > 2_000_000) return undefined;
    return JSON.parse(await readFile(filename, "utf8"));
  } catch {
    return undefined;
  }
}

async function writeCache(key, value) {
  const directory = cacheRoot();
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

async function enqueueStore(pathname, method, body, config) {
  const directory = queueRoot(config);
  await secureDirectory(directory);
  const id = randomUUID();
  const item = {
    id,
    created_at: new Date().toISOString(),
    url: config.url,
    token_hash: hash(config.token || "anonymous"),
    agent: process.env.MEMOREX_AGENT || "agent",
    device: process.env.MEMOREX_DEVICE || os.hostname(),
    path: pathname,
    method,
    body,
  };
  await writeFile(path.join(directory, `${id}.queued.json`), JSON.stringify(item, null, 2), { mode: 0o600, flag: "wx" });
  return { queued: true, id };
}

export function createOfflineRequest(request) {
  return async (pathname, method, body, config) => {
    const ttl = Number(process.env.MEMOREX_CACHE_TTL_SEC || 0);
    const cacheable = Number.isFinite(ttl) && ttl > 0 &&
      (isCacheable(pathname, method, config) || isCacheableRecall(pathname, method, body));
    const key = cacheable ? cacheKey(pathname, method, body, config) : null;

    if (cacheable) {
      const cached = await readCache(key, ttl);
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
    if (cacheable && !result?.partial && result?.success !== false) await writeCache(key, result);
    return result;
  };
}

export async function handleOfflineCommand(args, config, request) {
  if (args[0] !== "offline") return undefined;
  const action = args[1];
  const directory = queueRoot(config);
  await secureDirectory(directory);
  if (action === "status" && args.length === 2) {
    const files = await readdir(directory);
    return { handled: true, result: {
      queued: files.filter((name) => name.endsWith(".queued.json")).map((name) => name.split(".")[0]),
      quarantined: files.filter((name) => name.endsWith(".claimed.json")).map((name) => name.split(".")[0]),
      completed: files.filter((name) => name.endsWith(".sent.json")).map((name) => name.split(".")[0]),
    } };
  }
  if (action === "discard" && args.length === 3 && /^[a-f0-9-]{36}$/.test(args[2])) {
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
    const queued = (await readdir(directory)).filter((name) => name.endsWith(".queued.json")).sort();
    const outcomes = [];
    for (const name of queued) {
      const source = path.join(directory, name);
      const claimed = source.replace(/\.queued\.json$/, ".claimed.json");
      try {
        await rename(source, claimed);
      } catch (error) {
        if (error.code === "ENOENT") continue; // Another process claimed this item.
        throw error;
      }
      let item;
      try {
        item = JSON.parse(await readFile(claimed, "utf8"));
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
        const result = await request(item.path, item.method, item.body, config);
        const sent = claimed.replace(/\.claimed\.json$/, ".sent.json");
        await writeFile(sent, JSON.stringify({ id: item.id, completed_at: new Date().toISOString() }), { mode: 0o600, flag: "wx" });
        await rm(claimed);
        outcomes.push({ id: item.id, status: "sent", result });
      } catch (error) {
        // A claim is never automatically retried because the server may have committed it.
        outcomes.push({ id: name.split(".")[0], status: "quarantined", error: error.message });
      }
    }
    return { handled: true, result: { outcomes } };
  }
  throw new Error("usage: memorex offline status | replay --confirm | discard <id>");
}
