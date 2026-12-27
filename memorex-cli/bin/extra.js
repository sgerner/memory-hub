import { stdin as input } from "node:process";

const PERSONAL_READ_ACTIONS = new Set([
  "knowledge.search", "knowledge.read", "knowledge.open", "knowledge.thread",
  "work.brief", "work.list", "work.get", "work.history",
  "files.list", "files.read",
  "operations.ready", "operations.queue", "operations.usage",
  "mail.accounts", "mail.list", "mail.history", "mail.preview",
]);
const MEMORY_READ_COMMANDS = new Set([
  "health", "ready", "overview", "queue", "recall", "context", "recent", "list", "get", "read",
  "thread", "open", "history", "related",
]);
const NAME_PATTERN = /^[a-z][a-z0-9_-]{0,62}$/;
const MAX_BATCH_ITEMS = 10;
const BATCH_CONCURRENCY = 5;
const MAX_BATCH_RESULT_BYTES = 2 * 1024 * 1024;
const MAX_ARGS_BYTES = 512 * 1024;

export function hubConfig() {
  const raw = process.env.HUB_AGENT_URL || "http://127.0.0.1:3122";
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    throw new Error("HUB_AGENT_URL must be a valid URL");
  }
  if (!["http:", "https:"].includes(parsed.protocol) || !parsed.hostname) {
    throw new Error("HUB_AGENT_URL must use http or https and include a host");
  }
  if (parsed.username || parsed.password || parsed.search || parsed.hash) {
    throw new Error("HUB_AGENT_URL must not contain credentials, a query, or a fragment");
  }
  const origin = parsed.origin;
  const trustedOrigin = process.env.HUB_AGENT_TRUSTED_ORIGIN;
  const loopback = ["localhost", "127.0.0.1", "::1", "[::1]"].includes(parsed.hostname.toLowerCase());
  if (parsed.protocol === "http:" && !loopback && origin !== trustedOrigin) {
    throw new Error("HUB_AGENT_URL must use HTTPS, loopback HTTP, or match HUB_AGENT_TRUSTED_ORIGIN exactly");
  }
  if (trustedOrigin) {
    let trusted;
    try { trusted = new URL(trustedOrigin); } catch { throw new Error("HUB_AGENT_TRUSTED_ORIGIN must be a valid origin"); }
    if (trusted.origin !== trustedOrigin || trusted.pathname !== "/" || trusted.search || trusted.hash || trusted.username || trusted.password) {
      throw new Error("HUB_AGENT_TRUSTED_ORIGIN must be an exact origin without a path or credentials");
    }
    if (origin !== trusted.origin) throw new Error("HUB_AGENT_URL does not match HUB_AGENT_TRUSTED_ORIGIN");
  }
  const token = (process.env.HUB_AGENT_TOKEN || "").trim();
  if (/[\s\x00-\x1f\x7f]/u.test(token)) {
    throw new Error("HUB_AGENT_TOKEN contains whitespace or control characters");
  }
  return { url: raw.replace(/\/$/, ""), token };
}

async function request(path, method = "GET", body, { url, token }) {
  const headers = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(`${url}${path}`, {
    method,
    redirect: "error",
    signal: AbortSignal.timeout(30000),
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const bytes = new Uint8Array(await response.arrayBuffer());
  if (bytes.byteLength > 10 * 1024 * 1024) throw new Error("personal gateway response exceeded 10 MiB");
  let value;
  const raw = new TextDecoder().decode(bytes);
  try {
    value = raw ? JSON.parse(raw) : {};
  } catch {
    value = { message: raw };
  }
  if (!response.ok) {
    throw new Error(`personal gateway returned ${response.status}${value.detail ? `: ${value.detail}` : ""}`);
  }
  return value;
}

function validName(value, label) {
  if (typeof value !== "string" || !NAME_PATTERN.test(value)) {
    throw new Error(`${label} must contain only lowercase letters, numbers, underscores, or hyphens`);
  }
  return value;
}

async function readStdinJson(description) {
  if (input.isTTY) throw new Error(`${description} requires --input-json or JSON on stdin`);
  let raw = "";
  input.setEncoding("utf8");
  for await (const chunk of input) {
    raw += chunk;
    if (Buffer.byteLength(raw) > MAX_ARGS_BYTES) throw new Error("input exceeded 512 KiB");
  }
  if (!raw.trim() && description === "agent arguments") return {};
  if (!raw.trim()) throw new Error(`${description} requires JSON on stdin`);
  return parseJson(raw, description);
}

function parseJson(raw, label) {
  try {
    return JSON.parse(raw);
  } catch {
    throw new Error(`${label} must be valid JSON`);
  }
}

function inputJson(options, label) {
  if (options["input-json"] !== undefined) {
    if (Buffer.byteLength(options["input-json"]) > MAX_ARGS_BYTES) throw new Error("input exceeded 512 KiB");
    return parseJson(options["input-json"], label);
  }
  return readStdinJson(label);
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

async function capabilities(options) {
  const memory = {
    interface: "memorex",
    commands: [...MEMORY_READ_COMMANDS],
    writeCommands: ["store", "patch", "supersede", "archive", "forget", "restore", "mail"],
  };
  const result = { memory };
  if (options && Object.keys(options).length) throw new Error("capabilities does not accept options");
  if (process.env.MEMOREX_OFFLINE === "1") {
    result.personal = { available: false, offline: true };
    return result;
  }
  const cfg = hubConfig();
  if (cfg.token) {
    result.personal = await request("/capabilities", "GET", undefined, cfg);
  } else if (process.env.HUB_AGENT_URL) {
    result.personal = { configured: true, authenticated: false, note: "Set HUB_AGENT_TOKEN to discover personal tools." };
  }
  return result;
}

function preparePersonalCall(tool, action, args) {
  if (process.env.MEMOREX_OFFLINE === "1") throw new Error("personal gateway calls are unavailable in offline mode");
  validName(tool, "tool");
  validName(action, "action");
  if (!isObject(args)) throw new Error("personal tool arguments must be a JSON object");
  const body = { action, args };
  if (Buffer.byteLength(JSON.stringify(body)) > MAX_ARGS_BYTES) {
    throw new Error("personal tool request exceeded 512 KiB");
  }
  return { path: `/tools/${encodeURIComponent(tool)}`, body };
}

async function personalCall(tool, action, args, config) {
  const prepared = preparePersonalCall(tool, action, args);
  return request(prepared.path, "POST", prepared.body, config);
}

async function batch(inputValue, runMemory) {
  if (!Array.isArray(inputValue) || inputValue.length < 1 || inputValue.length > MAX_BATCH_ITEMS) {
    throw new Error(`batch input must be an array containing 1 to ${MAX_BATCH_ITEMS} calls`);
  }

  let personalConfig;
  const tasks = [];
  for (const [index, item] of inputValue.entries()) {
    if (Array.isArray(item)) {
      if (!item.length || item.some((part) => typeof part !== "string")) {
        throw new Error(`batch item ${index + 1} must be a string command array`);
      }
      if (item.some((part) => ["--url", "--token", "--mail-token"].some((flag) => part === flag || part.startsWith(`${flag}=`)))) {
        throw new Error("batch memory calls cannot override gateway credentials or URLs");
      }
      if (!MEMORY_READ_COMMANDS.has(item[0])) {
        throw new Error(`batch item ${index + 1} uses a command that is not read-only`);
      }
      if (typeof runMemory !== "function") throw new Error("memory batch execution is unavailable");
      tasks.push({ index, run: () => runMemory(item) });
    } else if (isObject(item)) {
      const tool = validName(item.tool, "tool");
      const action = validName(item.action, "action");
      if (!PERSONAL_READ_ACTIONS.has(`${tool}.${action}`)) {
        throw new Error(`batch item ${index + 1} is not an approved read-only personal action`);
      }
      const prepared = preparePersonalCall(tool, action, item.args ?? {});
      personalConfig ??= hubConfig();
      const config = personalConfig;
      tasks.push({ index, run: () => request(prepared.path, "POST", prepared.body, config) });
    } else {
      throw new Error(`batch item ${index + 1} must be a memory command array or personal tool object`);
    }
  }

  const results = new Array(tasks.length);
  let nextIndex = 0;
  let totalBytes = 0;
  let failed = false;
  let firstError;

  async function worker() {
    while (!failed && nextIndex < tasks.length) {
      const task = tasks[nextIndex];
      nextIndex += 1;
      try {
        const result = await task.run();
        if (failed) return;
        const encoded = JSON.stringify(result);
        const size = encoded === undefined ? 0 : Buffer.byteLength(encoded);
        if (totalBytes + size > MAX_BATCH_RESULT_BYTES) {
          failed = true;
          firstError = new Error("batch results exceeded 2 MiB");
          return;
        }
        totalBytes += size;
        results[task.index] = { index: task.index + 1, result };
      } catch (error) {
        if (!failed) {
          failed = true;
          firstError = error;
        }
        return;
      }
    }
  }

  const workerCount = Math.min(BATCH_CONCURRENCY, tasks.length);
  await Promise.all(Array.from({ length: workerCount }, () => worker()));
  if (failed) throw firstError;
  return { results, count: results.length };
}

export async function runExtra(command, positional = [], options = {}, runMemory) {
  if (command === "capabilities") {
    if (positional.length) throw new Error("capabilities takes no arguments");
    return { handled: true, result: await capabilities(options) };
  }
  if (command === "agent") {
    const unsupported = Object.keys(options).filter((key) => key !== "args-json");
    if (unsupported.length) throw new Error(`agent does not support --${unsupported[0]}`);
    if (positional.length !== 2) throw new Error("agent requires a personal tool and action");
    const args = options["args-json"] !== undefined
      ? parseJson(options["args-json"], "--args-json")
      : input.isTTY ? {} : await readStdinJson("agent arguments");
    return { handled: true, result: await personalCall(positional[0], positional[1], args, hubConfig()) };
  }
  if (command === "batch") {
    const unsupported = Object.keys(options).filter((key) => key !== "input-json");
    if (unsupported.length) throw new Error(`batch does not support --${unsupported[0]}`);
    if (positional.length) throw new Error("batch accepts calls as a JSON array through --input-json or stdin");
    const value = await inputJson(options, "batch input");
    return { handled: true, result: await batch(value, runMemory) };
  }
  return { handled: false };
}

export const EXTRA_READ_ONLY = Object.freeze({
  personal: [...PERSONAL_READ_ACTIONS],
  memory: [...MEMORY_READ_COMMANDS],
});
