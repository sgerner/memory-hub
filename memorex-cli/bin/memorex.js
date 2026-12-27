#!/usr/bin/env node
import { execFileSync } from "node:child_process";
import { readFileSync, realpathSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { prepare } from "./profiles.js";
import { contextBundle, render } from "./output.js";
import { runExtra } from "./extra.js";
import { createOfflineRequest, handleOfflineCommand } from "./offline.js";
const PROFILE_CATEGORIES = {
  coding: ["agent", "code"],
  personal: ["agent", "emails", "documents", "obsidian"],
  email: ["emails"],
  all: null,
};
const CATEGORY_PATTERN = /^[a-z][a-z0-9_]{0,62}$/;

function fail(message) {
  console.error(`memorex: ${message}`);
  process.exitCode = 1;
}

function usage() {
  console.log(`Usage:
  memorex setup --profile <name> --agent <agent> [--device <name>] [--url <url>] [--token-env <name>]
  memorex doctor [--agents] [--agent-profile <name>]
  memorex capabilities
  memorex agent <tool> <action> [--args-json <object>]
  memorex batch [--input-json <array>]
  memorex context <query> [recall options | --personal] [--max-tokens <number>]
  memorex offline status [--verbose] | inspect <id> | replay --confirm | requeue <id> --confirm | discard <id>
  memorex health
  memorex ready
  memorex overview [--limit <number>]
  memorex queue
  memorex recall <query> [--project <name>] [--profile coding|personal|email|all] [--category <name> ...] [--limit <number>] [--full] [--inactive] [--explain] [--min-score <0..1>] [--recency-decay <number>] [--filter key:op:value] [--filter-json <json>]
  memorex recent [--project <name>] [--limit <number>]
  memorex list <category> [--limit <number>] [--offset <number>] [--inactive] [--status <state>] [--project <name>]
  memorex get <category> <id>
  memorex read <category> <id> [--offset <number>] [--limit <number>] [--inactive]
  memorex thread <category> <id> [--offset <number>] [--limit <number>]
  memorex open <category> <id> [--inactive]
  memorex history <category> <id> [--max-hops <number>] [--diff]
  memorex related <category> <id> [--limit <number>] [--inactive]
  memorex store <content> [--project <name>] [--category agent] [--kind fact] [--importance 0.5] [--confidence 0.8] [--retention normal] [--agent <name>] [--meta key=value] [--related-to <id1,id2>]
  memorex patch <category> <id> [--content <text>] [--agent <name>] [--meta key=value] [--related-to <id1,id2>]
  memorex supersede <category> <id> <content> [--project <name>] [--new-category <category>] [--kind fact] [--importance 0.5] [--confidence 0.8] [--retention normal] [--reason <text>] [--agent <name>] [--meta key=value] [--related-to <id1,id2>]
  memorex archive <category> <id> --reason <text> [--agent <name>]
  memorex forget <category> <id> --reason <text> [--agent <name>]
  memorex restore <category> <id> --reason <text> [--agent <name>]
  memorex mail <list|draft|archive|move|flag|history|undo|preview> [--profile personal|email|all] [--account <name>] [--request-id <id>] [--folder <name>] [--limit <number>] [--before-uid <positive-int|gmail:cursor>] [--to <one address>] [--subject <text>] [--body <text>] [--reply-to-id <memory id>] [--draft-id <id>] [--memory-id <id>] [--flag seen|flagged] [--enabled true|false] [--action-id <id>]

Output:
  --format compact|json|text   Minified JSON, indented JSON, or readable text
  --json                       Shorthand for --format json
  --max-tokens <number>        Budget for recall, context, recent, list, read, get, history, related or thread
  --agent-profile <name>       Use a configured agent identity

Configuration:
  MEMOREX_URL       Gateway base URL, for example https://your-memory-domain.example
  MEMOREX_TOKEN     Agent gateway bearer token
  MEMORY_MAIL_TOKEN Bearer token for mail requests only (separate from MEMOREX_TOKEN; mail is opt-in, env only)
  MEMORY_HUB_PROFILE  Default recall profile (coding, personal, email, or all)
  MEMORY_HUB_PROJECT  Project scope; empty disables CLI inference
  --url / --token   Overrides the corresponding environment variable

Recall filters:
  --filter          Repeatable key:op:value filter (sends string values only; use --filter-json for numbers, booleans, or null)
  --filter-json     Repeatable JSON filter object or array of {key, op, value} objects with native JSON types`);
}

const GLOBAL_OPTIONS = ["url", "token", "format", "json"];
const MAX_TOKENS_COMMANDS = new Set([
  "recall",
  "context",
  "recent",
  "list",
  "get",
  "read",
  "history",
  "related",
  "thread",
]);
const BOOLEAN_OPTIONS = new Set([
  "inactive",
  "json",
  "full",
  "explain",
  "confirm",
  "personal",
  "verbose",
  "diff",
]);
const REPEATABLE_OPTIONS = new Set(["category", "meta", "filter", "filter-json"]);

const RECALL_OPTIONS = [
  ...GLOBAL_OPTIONS,
  "max-tokens",
  "personal",
  "project",
  "profile",
  "category",
  "limit",
  "full",
  "inactive",
  "explain",
  "min-score",
  "recency-decay",
  "meta",
  "filter",
  "filter-json",
];

export const COMMAND_OPTIONS = Object.freeze({
  capabilities: new Set(["format", "json"]),
  agent: new Set(["format", "json", "args-json"]),
  batch: new Set(["format", "json", "input-json"]),
  offline: new Set([...GLOBAL_OPTIONS, "verbose", "confirm"]),
  ready: new Set(GLOBAL_OPTIONS),
  health: new Set(GLOBAL_OPTIONS),
  overview: new Set([...GLOBAL_OPTIONS, "limit"]),
  queue: new Set(GLOBAL_OPTIONS),
  recall: new Set(RECALL_OPTIONS),
  context: new Set(RECALL_OPTIONS),
  recent: new Set([...GLOBAL_OPTIONS, "max-tokens", "project", "limit"]),
  list: new Set([...GLOBAL_OPTIONS, "max-tokens", "limit", "offset", "inactive", "status", "project"]),
  get: new Set([...GLOBAL_OPTIONS, "max-tokens"]),
  read: new Set([...GLOBAL_OPTIONS, "max-tokens", "offset", "limit", "inactive"]),
  thread: new Set([...GLOBAL_OPTIONS, "max-tokens", "offset", "limit"]),
  open: new Set([...GLOBAL_OPTIONS, "inactive"]),
  history: new Set([...GLOBAL_OPTIONS, "max-tokens", "max-hops", "diff"]),
  related: new Set([...GLOBAL_OPTIONS, "max-tokens", "limit", "inactive"]),
  store: new Set([
    ...GLOBAL_OPTIONS,
    "project",
    "category",
    "kind",
    "importance",
    "confidence",
    "retention",
    "agent",
    "meta",
    "related-to",
  ]),
  patch: new Set([...GLOBAL_OPTIONS, "content", "agent", "meta", "related-to"]),
  supersede: new Set([
    ...GLOBAL_OPTIONS,
    "project",
    "new-category",
    "kind",
    "importance",
    "confidence",
    "retention",
    "reason",
    "agent",
    "meta",
    "related-to",
  ]),
  archive: new Set([...GLOBAL_OPTIONS, "reason", "agent"]),
  forget: new Set([...GLOBAL_OPTIONS, "reason", "agent"]),
  restore: new Set([...GLOBAL_OPTIONS, "reason", "agent"]),
  mail: new Set([
    ...GLOBAL_OPTIONS,
    "profile",
    "account",
    "request-id",
    "folder",
    "limit",
    "before-uid",
    "to",
    "subject",
    "body",
    "reply-to-id",
    "draft-id",
    "memory-id",
    "flag",
    "enabled",
    "action-id",
  ]),
});

function parse(tokens, command, { inBatch = false } = {}) {
  const allowedOptions = command !== undefined && Object.hasOwn(COMMAND_OPTIONS, command)
    ? COMMAND_OPTIONS[command]
    : null;
  const positional = [];
  const options = Object.create(null);
  const filterArgs = [];
  for (let index = 0; index < tokens.length; index += 1) {
    const token = tokens[index];
    if (!token.startsWith("--")) {
      positional.push(token);
      continue;
    }
    if (token === "--") { positional.push(...tokens.slice(index + 1)); break; }
    const key = token.slice(2);
    if (key === "mail-token") {
      throw new Error("--mail-token is not accepted; set MEMORY_MAIL_TOKEN in the environment");
    }
    if (inBatch && ["format", "json", "agent-profile", "config"].includes(key)) {
      throw new Error("set format and agent profile on the batch command");
    }
    if (allowedOptions && !allowedOptions.has(key)) {
      if (key === "max-tokens" && !MAX_TOKENS_COMMANDS.has(command)) {
        throw new Error("--max-tokens is only available on memory reads");
      }
      if (key === "personal" && !["context", "recall"].includes(command)) {
        throw new Error("--personal requires context or recall");
      }
      const isUnsupportedMailAction = command === "mail" && positional.length > 0 && !MAIL_ACTIONS.includes(positional[0]);
      if (!isUnsupportedMailAction) {
        throw new Error(`${command} does not support --${key}`);
      }
    }
    if (BOOLEAN_OPTIONS.has(key)) {
      options[key] = true;
      continue;
    }
    const value = tokens[index + 1];
    if (value === undefined || value.startsWith("--")) {
      throw new Error(`--${key} requires a value`);
    }
    index += 1;
    if (REPEATABLE_OPTIONS.has(key)) {
      options[key] ??= [];
      options[key].push(value);
      if (key === "filter" || key === "filter-json") {
        filterArgs.push({ kind: key, value });
      }
    } else {
      options[key] = value;
    }
  }
  return { positional, options, filterArgs };
}

const ALLOWED_FILTER_OPS = ["=", "!=", ">", ">=", "<", "<=", "in", "contains"];
const FILTER_KEY_PATTERN = /^[a-z][a-z0-9_]{0,62}$/;
const DISALLOWED_FILTER_KEYS = new Set([
  "id",
  "document",
  "document_tsv",
  "embedding",
  "embedding_source_text",
  "embedding_status",
  "embedding_queued_at",
  "embedding_started_at",
  "embedding_finished_at",
  "embedding_available_at",
  "embedding_attempts",
  "embedding_error",
]);

function metadata(values = []) {
  return Object.fromEntries(values.map((pair) => {
    const separator = pair.indexOf("=");
    if (separator < 1) {
      throw new Error(`metadata must be key=value: ${pair}`);
    }
    return [pair.slice(0, separator), pair.slice(separator + 1)];
  }));
}

function parseRelatedTo(value) {
  if (value === undefined) return undefined;
  return value.split(",").map((item) => item.trim()).filter(Boolean);
}

function parseFilter(token) {
  const firstColon = token.indexOf(":");
  const secondColon = firstColon === -1 ? -1 : token.indexOf(":", firstColon + 1);
  if (firstColon < 1 || secondColon === -1 || secondColon === firstColon + 1) {
    throw new Error(`filter must be key:op:value: ${token}`);
  }
  const rawKey = token.slice(0, firstColon);
  const rawOp = token.slice(firstColon + 1, secondColon);
  const rawValue = token.slice(secondColon + 1);

  const key = rawKey.toLowerCase();
  if (!FILTER_KEY_PATTERN.test(key) || DISALLOWED_FILTER_KEYS.has(key)) {
    throw new Error(`invalid or disallowed filter key: ${rawKey}`);
  }

  const op = rawOp.trim().toLowerCase();
  if (!ALLOWED_FILTER_OPS.includes(op)) {
    throw new Error(
      `unsupported filter operator "${rawOp}" (allowed: ${ALLOWED_FILTER_OPS.join(", ")})`,
    );
  }

  if (op === "in") {
    const values = rawValue.split(",").map((item) => item.trim()).filter(Boolean);
    if (values.length === 0) {
      throw new Error(`filter operator "in" requires at least one value: ${token}`);
    }
    return { key, op, value: values };
  }

  if (rawValue.length === 0) {
    throw new Error(`filter must include a value (key:op:value): ${token}`);
  }

  return { key, op, value: rawValue };
}

function isFilterScalar(value) {
  return (
    typeof value === "string" ||
    typeof value === "boolean" ||
    (typeof value === "number" && Number.isFinite(value))
  );
}

function validateJsonFilter(entry) {
  if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
    throw new Error("--filter-json entries must be objects with key, op, and value");
  }
  if (typeof entry.key !== "string") {
    throw new Error("--filter-json entry key must be a string");
  }
  const key = entry.key.toLowerCase();
  if (!FILTER_KEY_PATTERN.test(key) || DISALLOWED_FILTER_KEYS.has(key)) {
    throw new Error(`invalid or disallowed filter key: ${entry.key}`);
  }
  if (typeof entry.op !== "string") {
    throw new Error("--filter-json entry op must be a string");
  }
  const op = entry.op.trim().toLowerCase();
  if (!ALLOWED_FILTER_OPS.includes(op)) {
    throw new Error(
      `unsupported filter operator "${entry.op}" (allowed: ${ALLOWED_FILTER_OPS.join(", ")})`,
    );
  }
  if (!Object.hasOwn(entry, "value") || entry.value === undefined) {
    throw new Error("--filter-json entry must include a value");
  }
  const { value } = entry;
  if (op === "in") {
    if (!Array.isArray(value) || value.length === 0) {
      throw new Error('filter operator "in" requires a non-empty array of scalar values');
    }
    for (const item of value) {
      if (!isFilterScalar(item) || (typeof item === "string" && !item.trim())) {
        throw new Error('filter operator "in" values must be non-null, non-empty scalars');
      }
    }
  } else if (op === "=" || op === "!=") {
    if (value !== null && !isFilterScalar(value)) {
      throw new Error(`filter operator "${op}" requires a scalar or null value`);
    }
  } else if (value === null || !isFilterScalar(value)) {
    throw new Error(`filter operator "${op}" requires a non-null scalar value`);
  }
  return { key, op, value };
}

function parseJsonFilter(raw) {
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    throw new Error(`invalid --filter-json JSON: ${error.message}`);
  }
  let entries;
  if (Array.isArray(parsed)) {
    entries = parsed;
  } else if (parsed && typeof parsed === "object") {
    entries = [parsed];
  } else {
    throw new Error("--filter-json must be a JSON object or an array of filter objects");
  }
  return entries.map(validateJsonFilter);
}

function parseFilters(values) {
  if (!values) return undefined;
  return values.map(parseFilter);
}

function parseAllFilters(filterArgs) {
  if (!filterArgs || filterArgs.length === 0) return undefined;
  const result = [];
  for (const arg of filterArgs) {
    if (arg.kind === "filter") {
      result.push(parseFilter(arg.value));
    } else if (arg.kind === "filter-json") {
      result.push(...parseJsonFilter(arg.value));
    }
  }
  return result.length > 0 ? result : undefined;
}

function optionNumber(options, key, fallback) {
  if (options[key] === undefined) return fallback;
  const raw = options[key];
  if (
    typeof raw === "boolean" ||
    raw === null ||
    (typeof raw !== "number" && typeof raw !== "string") ||
    !String(raw).trim()
  ) {
    throw new Error(`--${key} must be a number`);
  }
  const value = Number(raw);
  if (!Number.isFinite(value)) {
    throw new Error(`--${key} must be a number`);
  }
  return value;
}

function optionInteger(options, key, fallback, { min = 1, max = Number.MAX_SAFE_INTEGER } = {}) {
  const value = optionNumber(options, key, fallback);
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new Error(`--${key} must be an integer between ${min} and ${max}`);
  }
  return value;
}

function optionUnitInterval(options, key) {
  if (options[key] === undefined) return undefined;
  const value = optionNumber(options, key);
  if (value < 0 || value > 1) {
    throw new Error(`--${key} must be between 0 and 1`);
  }
  return value;
}

function optionMinScore(options) {
  return optionUnitInterval(options, "min-score");
}

function optionRecencyDecay(options) {
  if (options["recency-decay"] === undefined) return undefined;
  const value = optionNumber(options, "recency-decay");
  if (value <= 0) {
    throw new Error("--recency-decay must be greater than 0");
  }
  return value;
}

const READ_DEFAULT_LIMIT = 4000;
const READ_MAX_LIMIT = 16000;
const THREAD_DEFAULT_LIMIT = 10;
const THREAD_MAX_LIMIT = 30;
const HISTORY_DEFAULT_MAX_HOPS = 20;
const HISTORY_MAX_HOPS = 50;
const RELATED_DEFAULT_LIMIT = 20;
const RELATED_MAX_LIMIT = 50;

function memoryTarget(positional, command) {
  const [category, id] = positional;
  if (!category?.trim() || !id?.trim()) {
    throw new Error(`${command} requires category and id`);
  }
  return { category, id };
}

function memoryPath(category, id, suffix = "", params) {
  const base = `/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(id)}${suffix}`;
  return params ? `${base}?${new URLSearchParams(params)}` : base;
}

function categoryOption(options) {
  const values = options.category ?? [];
  return (Array.isArray(values) ? values : [values]).map((value) => value.trim());
}

function profileOption(value) {
  const profile = value || "coding";
  if (!Object.hasOwn(PROFILE_CATEGORIES, profile)) {
    throw new Error("profile must be one of: coding, personal, email, all");
  }
  return profile;
}

function validateQuery(query) {
  if (!query.trim()) {
    throw new Error("recall requires a non-empty query");
  }
  if ([...query].length > 1000) {
    throw new Error("recall query must be at most 1000 Unicode characters");
  }
  return query;
}

function validateCategories(categories) {
  if (categories.length > 10) throw new Error("Use at most 10 categories");
  for (const category of categories) {
    if (!CATEGORY_PATTERN.test(category)) {
      throw new Error(`invalid category: ${category}`);
    }
  }
  return categories;
}

function configuredProject(project = process.env.MEMORY_HUB_PROJECT) {
  if (project === undefined) return undefined;
  const trimmed = project.trim();
  if (!trimmed) return null;
  if ([...trimmed].length > 200) {
    throw new Error("MEMORY_HUB_PROJECT must be at most 200 Unicode characters");
  }
  return trimmed;
}

const inferredProjectCache = new Map();

export function resetInferredProjectCache() {
  inferredProjectCache.clear();
}

// Ingested code is filed under the origin repository's name, whatever the folder is called.
function repositoryName(url) {
  return url.trim().replace(/(?:\.git)?\/*$/, "").split(/[/:]/).pop();
}

function gitProjectFallback(cwd) {
  const git = (...args) => execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "ignore"],
  }).trim();
  try {
    const name = repositoryName(git("config", "--get", "remote.origin.url"));
    if (name) return name;
  } catch {
    // No origin remote, or not a repository.
  }
  try {
    const [root, commonDir] = git("rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir").split("\n");
    // Linked worktrees share the main checkout's .git, so they share its project name.
    const main = path.basename(commonDir || "") === ".git" ? path.dirname(commonDir) : root;
    return main ? path.basename(main) || null : null;
  } catch {
    return null;
  }
}

function findGitProjectName(cwd) {
  let dir = path.resolve(cwd);
  try {
    if (!statSync(dir).isDirectory()) return null;
  } catch {
    return null;
  }
  while (true) {
    const gitPath = path.join(dir, ".git");
    let st;
    try {
      st = statSync(gitPath);
    } catch (error) {
      if (error?.code !== "ENOENT") return gitProjectFallback(cwd);
      const parent = path.dirname(dir);
      if (parent === dir) return null;
      dir = parent;
      continue;
    }
    if (st.isFile()) {
      return gitProjectFallback(cwd);
    }
    if (!st.isDirectory()) {
      return gitProjectFallback(cwd);
    }
    try {
      if (!statSync(path.join(gitPath, "HEAD")).isFile()) {
        return gitProjectFallback(cwd);
      }
    } catch {
      return gitProjectFallback(cwd);
    }
    try {
      const config = readFileSync(path.join(gitPath, "config"), "utf8");
      if (/^\s*(?:worktree\s*=|\[include)/im.test(config)) {
        return gitProjectFallback(cwd);
      }
      const origin = config.match(/^\s*\[remote "origin"\][^[]*?^\s*url\s*=\s*(\S.*)$/m);
      const name = origin && repositoryName(origin[1]);
      if (name) return name;
    } catch (error) {
      if (error?.code !== "ENOENT") return gitProjectFallback(cwd);
    }
    return path.basename(dir) || null;
  }
}

export function inferredProject(cwd = process.cwd()) {
  if (inferredProjectCache.has(cwd)) {
    return inferredProjectCache.get(cwd);
  }
  const project = findGitProjectName(cwd);
  inferredProjectCache.set(cwd, project);
  return project;
}

function explicitProjectOption(override) {
  if (override === undefined) return undefined;
  const trimmed = override.trim();
  if (!trimmed) throw new Error("--project requires a nonblank name");
  if ([...trimmed].length > 200) {
    throw new Error("--project must be at most 200 Unicode characters");
  }
  return trimmed;
}

function hasExplicitProjectFilter(parsedMetadata, parsedFilters) {
  if (parsedMetadata && Object.keys(parsedMetadata).some((key) => key.toLowerCase() === "project")) {
    return true;
  }
  if (Array.isArray(parsedFilters) && parsedFilters.some((entry) => entry?.key?.toLowerCase() === "project")) {
    return true;
  }
  return false;
}

function recallProject(profile, hasExplicitCategories, override, explicitProjectFilter = false) {
  if (override !== undefined) return explicitProjectOption(override);
  const project = configuredProject();
  if (project !== undefined) return project || undefined;
  if (profile !== "coding" || hasExplicitCategories || explicitProjectFilter) return undefined;
  return inferredProject() || undefined;
}

function storeMetadata(category, values, projectOverride) {
  const explicitProject = explicitProjectOption(projectOverride);
  const result = metadata(values);
  if (process.env.MEMOREX_DEVICE) result.device = process.env.MEMOREX_DEVICE;
  if (explicitProject !== undefined) {
    if (result.project !== undefined && result.project !== explicitProject) {
      throw new Error("--project conflicts with --meta project");
    }
    result.project = explicitProject;
  } else if (category === "agent" && profileOption(process.env.MEMORY_HUB_PROFILE) === "coding" && result.project === undefined) {
    const project = configuredProject();
    const resolved = project === undefined ? inferredProject() : project;
    if (resolved) result.project = resolved;
  }
  return result;
}

function supersedeMetadata(values, projectOverride) {
  const explicitProject = explicitProjectOption(projectOverride);
  const result = metadata(values);
  if (explicitProject !== undefined) {
    if (result.project !== undefined && result.project !== explicitProject) {
      throw new Error("--project conflicts with --meta project");
    }
    result.project = explicitProject;
  }
  return result;
}

function validateRecallScope(response, allowedCategories) {
  const rows = Array.isArray(response) ? response : response?.results;
  if (!Array.isArray(rows) || response?.success === false) {
    throw new Error("gateway returned an unsupported recall response");
  }
  const isAllowedCategory = (category) =>
    typeof category === "string" &&
    CATEGORY_PATTERN.test(category) &&
    (allowedCategories == null || allowedCategories.includes(category));
  if (response.searched_categories !== undefined &&
      (!Array.isArray(response.searched_categories) ||
       response.searched_categories.some(category => !isAllowedCategory(category)))) {
    throw new Error("gateway searched unexpected categories");
  }
  for (const row of rows) {
    if (!isAllowedCategory(row?.category)) throw new Error("gateway returned an unexpected category");
    if ((row.id ?? row.memory_id) == null) throw new Error("gateway returned a hit without an ID");
  }
  return rows;
}

function isEnrichmentPending(metadata) {
  const value = metadata?.needs_enrichment;
  if (typeof value === "boolean") return value;
  if (value == null) return false;
  const normalized = String(value).trim().toLowerCase();
  return normalized === "true" || normalized === "1" || normalized === "yes";
}

const PROVENANCE_MAX_LEN = 140;

// The gateway owns provenance formatting. Clients only pass through its
// bounded string (sanitized and clipped here as defense in depth) and date.
function boundedProvenance(value) {
  if (typeof value !== "string") return "";
  const text = value.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/gu, " ").trim();
  const chars = [...text];
  return chars.length > PROVENANCE_MAX_LEN ? `${chars.slice(0, PROVENANCE_MAX_LEN - 1).join("")}…` : text;
}

function boundedRecordedAt(value) {
  if (typeof value !== "string" && typeof value !== "number") return null;
  const trimmed = String(value).trim();
  if (!trimmed) return null;
  const asNumber = Number(trimmed);
  const isNumeric = typeof value === "number" || /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(trimmed);
  const date = isNumeric
    ? new Date(Math.abs(asNumber) >= 1e12 ? asNumber : asNumber * 1000)
    : new Date(trimmed);
  if (Number.isNaN(date.valueOf())) return null;
  try {
    const iso = date.toISOString();
    return /^\d{4}-\d{2}-\d{2}T/.test(iso) ? iso.slice(0, 10) : null;
  } catch {
    return null;
  }
}

function boundedLifecycleStatus(value) {
  if (typeof value !== "string") return "";
  const text = value.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/gu, " ").trim();
  if (!text || text.toLowerCase() === "active") return "";
  return text;
}

function compactHit(row) {
  const category = row.category;
  const id = row?.id ?? row?.memory_id;

  const meta = row.metadata && typeof row.metadata === "object" ? row.metadata : {};
  const pending = isEnrichmentPending(meta);
  const title = pending ? "" : String(meta.enrichment_title || meta.title || "").trim();
  const body = String(row.summary ?? (pending ? null : meta.enrichment_summary) ?? (pending ? null : meta.summary) ?? row.document ?? row.content ?? "");
  const summaryText = title && title !== body ? `${title}: ${body}` : body;
  const flattened = summaryText.replace(/\s+/gu, " ").trim();
  const chars = [...flattened];
  const summary = chars.length > 260 ? `${chars.slice(0, 259).join("")}…` : flattened;
  const hit = { category, id, summary };
  const lifecycleStatus = boundedLifecycleStatus(
    typeof row.lifecycle_status === "string" && row.lifecycle_status.trim()
      ? row.lifecycle_status
      : meta.lifecycle_status,
  );
  if (lifecycleStatus) {
    hit.lifecycle_status = lifecycleStatus;
  }
  const provenance = boundedProvenance(row.provenance);
  if (provenance) {
    hit.provenance = provenance;
  }
  const recordedAt = boundedRecordedAt(row.recorded_at);
  if (recordedAt) {
    hit.recorded_at = recordedAt;
  }
  if (row.explanation && typeof row.explanation === "object") {
    hit.explanation = row.explanation;
  }
  return hit;
}

function compactRecall(response, allowedCategories) {
  const results = validateRecallScope(response, allowedCategories).map(compactHit);
  if (Array.isArray(response)) return results;

  const compact = { results };
  for (const key of ["success", "partial", "degraded", "embedding_fallback", "failed_categories", "timed_out_categories", "searched_categories", "explanation"]) {
    if (Object.hasOwn(response, key)) compact[key] = response[key];
  }
  return compact;
}

function fullRecall(response, allowedCategories) {
  validateRecallScope(response, allowedCategories);
  return response;
}

// Mail is opt-in: only personal/email/all profiles, only MEMORY_MAIL_TOKEN.
// send is dashboard-only and is never exposed here; there is no bulk or delete.
const MAIL_ACTIONS = ["list", "draft", "archive", "move", "flag", "history", "undo", "preview"];
const MAIL_WRITE_ACTIONS = new Set(["draft", "archive", "move", "flag", "undo"]);

function mailRequiredString(value, field) {
  if (typeof value !== "string" || !value.trim()) {
    throw new Error(`${field} is required`);
  }
  return value;
}

function mailOptionalString(value, field) {
  if (value === undefined) return undefined;
  if (typeof value !== "string" || !value.trim()) {
    throw new Error(`${field} must be a non-empty string`);
  }
  return value;
}

function mailLimit(value, { max = undefined } = {}) {
  if (value === undefined) return undefined;
  if (!Number.isInteger(value) || value < 1 || (max !== undefined && value > max)) {
    throw new Error(max === undefined
      ? "limit must be a positive integer"
      : `limit must be an integer between 1 and ${max}`);
  }
  return value;
}

function mailBeforeUid(value) {
  if (typeof value === "number") {
    if (!Number.isInteger(value) || value < 1) {
      throw new Error("before_uid must be a positive integer or a gmail: cursor");
    }
    return value;
  }
  if (
    typeof value === "string" &&
    value.length <= 1024 &&
    value.startsWith("gmail:") &&
    value.length > "gmail:".length &&
    !/\s/.test(value)
  ) {
    return value;
  }
  throw new Error("before_uid must be a positive integer or a gmail: cursor");
}

function mailActionBody(action, input = {}) {
  if (!MAIL_ACTIONS.includes(action)) {
    throw new Error(`unsupported mail action: ${action} (send is dashboard-only and is not exposed)`);
  }
  const body = {};
  if (action === "history") {
    const account = mailOptionalString(input.account, "account");
    if (account !== undefined) body.account = account;
    const limit = mailLimit(input.limit);
    if (limit !== undefined) body.limit = limit;
    return body;
  }
  body.account = mailRequiredString(input.account, "account");
  if (MAIL_WRITE_ACTIONS.has(action)) {
    body.request_id = mailRequiredString(input.requestId, "request_id");
  }
  if (action === "list") {
    body.folder = mailOptionalString(input.folder, "folder") ?? "INBOX";
    body.limit = mailLimit(input.limit, { max: 50 }) ?? 20;
    if (input.beforeUid !== undefined) {
      body.before_uid = mailBeforeUid(input.beforeUid);
    }
  } else if (action === "draft") {
    const to = mailRequiredString(input.to, "to");
    if (!/^[^\s@,;]+@[^\s@,;]+$/.test(to)) {
      throw new Error("to must be exactly one email address");
    }
    body.to = to;
    if (typeof input.subject !== "string") throw new Error("subject is required");
    if (typeof input.body !== "string") throw new Error("body is required");
    body.subject = input.subject;
    body.body = input.body;
    const replyToId = mailOptionalString(input.replyToId, "reply_to_id");
    if (replyToId !== undefined) body.reply_to_id = replyToId;
    const draftId = mailOptionalString(input.draftId, "draft_id");
    if (draftId !== undefined) body.draft_id = draftId;
  } else if (action === "archive") {
    body.memory_id = mailRequiredString(input.memoryId, "memory_id");
  } else if (action === "move") {
    body.memory_id = mailRequiredString(input.memoryId, "memory_id");
    body.folder = mailRequiredString(input.folder, "folder");
  } else if (action === "flag") {
    body.memory_id = mailRequiredString(input.memoryId, "memory_id");
    if (!["seen", "flagged"].includes(input.flag)) {
      throw new Error("flag must be seen or flagged");
    }
    body.flag = input.flag;
    if (typeof input.enabled !== "boolean") {
      throw new Error("enabled must be a boolean");
    }
    body.enabled = input.enabled;
  } else if (action === "undo") {
    body.action_id = mailRequiredString(input.actionId, "action_id");
  } else if (action === "preview") {
    body.draft_id = mailRequiredString(input.draftId, "draft_id");
  }
  return body;
}

function mailEnabledProfile(options) {
  const profile = profileOption(options.profile ?? process.env.MEMORY_HUB_PROFILE);
  if (profile === "coding") {
    throw new Error("mail requires --profile personal, email, or all (the coding profile has no mail tools)");
  }
  return profile;
}

async function networkRequest(path, method, body, config) {
  const headers = { Accept: "application/json" };
  if (config.token) {
    headers.Authorization = `Bearer ${config.token}`;
  }
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(`${config.url}${path}`, {
    method,
    signal: AbortSignal.timeout(30000),
    redirect: "error",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const responseBody = await response.text();
  let value;
  try {
    value = responseBody ? JSON.parse(responseBody) : {};
  } catch {
    value = { message: responseBody };
  }
  if (!response.ok) {
    const error = new Error(`${response.status} ${value.detail ?? value.message ?? response.statusText}`);
    error.status = response.status;
    throw error;
  }
  return value;
}

const request = createOfflineRequest(networkRequest);

async function main() {
  const raw = process.argv.slice(2);
  if (!raw.length || raw.includes("--help") || raw.includes("-h")) return usage();
  const args = await prepare(raw);
  if (!args) return;
  const command = args[0];
  if (!Object.hasOwn(COMMAND_OPTIONS, command)) {
    throw new Error(`unknown command: ${command}`);
  }
  const parsed = parse(args.slice(1), command);
  const { options, positional } = parsed;
  const compact = ["read", "thread", "open", "context", "recent"].includes(command) ||
    (command === "recall" && !options.full);
  if (options.format !== undefined && !["text", "json", "compact"].includes(options.format)) {
    throw new Error("invalid --format");
  }
  if (options.json && options.format !== undefined && options.format !== "json") {
    throw new Error(`--json conflicts with --format ${options.format}`);
  }
  const format = options.json ? "json" : (options.format ?? (compact ? "compact" : "json"));
  let budget;
  if (options["max-tokens"] !== undefined || command === "context") {
    if (!MAX_TOKENS_COMMANDS.has(command)) {
      throw new Error("--max-tokens is only available on memory reads");
    }
    budget = optionInteger(options, "max-tokens", 1500);
  }
  delete options.format;
  delete options.json;
  const extra = await runExtra(command, positional, options, async argv => {
    const item = parse(argv.slice(1), argv[0], { inBatch: true });
    const flags = item.options;
    const bounded = flags["max-tokens"] !== undefined || argv[0] === "context";
    const limit = bounded ? optionInteger(flags, "max-tokens", 1500) : undefined;
    const value = await runMemory(argv, item);
    return bounded ? JSON.parse(await render(value, "compact", limit)) : value;
  });
  const result = extra.handled ? extra.result : await runMemory(args, parsed);
  console.log(await render(result, format, budget));
}

async function runMemory(args, { positional, options, filterArgs }) {
  const command = args[0];
  if (options["mail-token"] !== undefined) {
    throw new Error("--mail-token is not accepted; set MEMORY_MAIL_TOKEN in the environment");
  }
  const config = {
    url: (options.url ?? process.env.MEMOREX_URL ?? "http://127.0.0.1:3112").replace(/\/$/, ""),
    token: options.token ?? process.env.MEMOREX_TOKEN,
  };
  if (options.personal) {
    if (!["context", "recall"].includes(command)) throw new Error("--personal requires context or recall");
    const allowed = ["personal", "category", "limit", "max-tokens", "explain", "min-score"];
    for (const key of Object.keys(options)) {
      if (!allowed.includes(key)) throw new Error(`--personal does not support --${key}`);
    }
    const categories = validateCategories(categoryOption(options));
    if (categories.length > 1) throw new Error("--personal accepts at most one category");
    const input = {
      query: validateQuery(positional.join(" ")),
      category: categories[0],
      limit: optionInteger(options, "limit", command === "context" ? 10 : 3, { max: 10 }),
      min_score: optionMinScore(options),
      explain: options.explain,
    };
    const response = await runExtra("agent", ["knowledge", "search"], { "args-json": JSON.stringify(input) });
    const hits = compactRecall(response.result, categories.length ? categories : null);
    return command === "context" ? contextBundle(hits) : hits;
  }
  const mailToken = process.env.MEMORY_MAIL_TOKEN;
  if (command !== "health" && command !== "mail" && !config.token) {
    throw new Error("set MEMOREX_TOKEN or pass --token");
  }

  if (command === "offline") {
    const response = await handleOfflineCommand(args, config, networkRequest);
    if (response.result.outcomes?.some(item => item.status === "quarantined")) process.exitCode = 1;
    return response.result;
  }
  let result;
  switch (command) {
    case "ready":
      result = await request("/ready", "GET", undefined, config);
      break;
    case "health":
      result = await request("/health", "GET", undefined, config);
      break;
    case "overview":
      result = await request(
        `/v1/overview?sample_limit=${encodeURIComponent(optionNumber(options, "limit", 10))}`,
        "GET",
        undefined,
        config,
      );
      break;
    case "queue":
      result = await request("/v1/queue-status", "GET", undefined, config);
      break;
    case "context":
      if (options.full) throw new Error("context requires compact hits, use recall for --full");
      // Fall through to the same validated, scoped retrieval as recall.
    case "recall":
      if (!positional.length) throw new Error("recall requires a query");
      {
        const query = validateQuery(positional.join(" "));
        const profile = profileOption(options.profile ?? process.env.MEMORY_HUB_PROFILE);
        const explicitCategories = validateCategories(categoryOption(options));
        const categories = explicitCategories.length ? explicitCategories : PROFILE_CATEGORIES[profile];
        const minScore = optionMinScore(options);
        const parsedMetadata = metadata(options.meta);
        const parsedFilters = parseAllFilters(filterArgs);
        const requestBody = {
          query,
          profile,
          ...(categories ? { categories } : {}),
          project: recallProject(
            profile,
            explicitCategories.length > 0,
            options.project,
            hasExplicitProjectFilter(parsedMetadata, parsedFilters),
          ),
          compact: !options.full,
          limit: optionInteger(options, "limit", command === "context" ? 10 : 3, { min: 1, max: 50 }),
          include_inactive: Boolean(options.inactive),
          explain: options.explain ? true : undefined,
          min_score: minScore,
          metadata: parsedMetadata,
          recency_decay: optionRecencyDecay(options),
          filters: parsedFilters,
        };
        const response = await request("/v1/recall", "POST", requestBody, config);
        result = options.full ? fullRecall(response, categories) : compactRecall(response, categories);
        if (command === "context") result = contextBundle(result);
      }
      break;
    case "recent": {
      if (positional.length) throw new Error("recent takes no query, use recall to search");
      const project = recallProject("coding", false, options.project);
      if (!project) throw new Error("recent requires --project outside a Git repository");
      const limit = optionInteger(options, "limit", 10, { min: 1, max: 50 });
      result = await request(`/v1/recent?${new URLSearchParams({ project, limit: String(limit) })}`, "GET", undefined, config);
      break;
    }
    case "list": {
      if (!positional[0]) throw new Error("list requires a category");
      const params = new URLSearchParams({
        limit: String(optionNumber(options, "limit", 25)),
        offset: String(optionNumber(options, "offset", 0)),
        include_inactive: String(Boolean(options.inactive)),
      });
      if (options.status !== undefined) {
        params.set("lifecycle_status", options.status);
      }
      if (options.project !== undefined) {
        params.set("project", options.project);
      }
      result = await request(
        `/v1/memories/${encodeURIComponent(positional[0])}?${params}`,
        "GET",
        undefined,
        config,
      );
      break;
    }
    case "get":
      if (!positional[0] || !positional[1]) throw new Error("get requires category and id");
      result = await request(
        `/v1/memories/${encodeURIComponent(positional[0])}/${encodeURIComponent(positional[1])}`,
        "GET",
        undefined,
        config,
      );
      break;
    case "read": {
      const { category, id } = memoryTarget(positional, command);
      const offset = optionInteger(options, "offset", 0, { min: 0 });
      const limit = optionInteger(options, "limit", READ_DEFAULT_LIMIT, { min: 1, max: READ_MAX_LIMIT });
      const params = { offset: String(offset), limit: String(limit) };
      if (options.inactive) params.include_inactive = "true";
      result = await request(
        memoryPath(category, id, "/read", params),
        "GET",
        undefined,
        config,
      );
      break;
    }
    case "thread": {
      const { category, id } = memoryTarget(positional, command);
      if (category !== "emails") throw new Error("thread is only available for the emails category");
      const offset = optionInteger(options, "offset", 0, { min: 0 });
      const limit = optionInteger(options, "limit", THREAD_DEFAULT_LIMIT, { min: 1, max: THREAD_MAX_LIMIT });
      result = await request(
        memoryPath(category, id, "/thread", { offset: String(offset), limit: String(limit) }),
        "GET",
        undefined,
        config,
      );
      break;
    }
    case "open": {
      const { category, id } = memoryTarget(positional, command);
      const params = options.inactive ? { include_inactive: "true" } : undefined;
      result = await request(memoryPath(category, id, "/open", params), "GET", undefined, config);
      break;
    }
    case "history": {
      const { category, id } = memoryTarget(positional, command);
      validateCategories([category]);
      const maxHops = optionInteger(options, "max-hops", HISTORY_DEFAULT_MAX_HOPS, {
        min: 1,
        max: HISTORY_MAX_HOPS,
      });
      const params = { max_hops: String(maxHops) };
      if (options.diff) {
        params.include_diff = "true";
      }
      result = await request(
        memoryPath(category, id, "/history", params),
        "GET",
        undefined,
        config,
      );
      break;
    }
    case "related": {
      const { category, id } = memoryTarget(positional, command);
      validateCategories([category]);
      const limit = optionInteger(options, "limit", RELATED_DEFAULT_LIMIT, {
        min: 1,
        max: RELATED_MAX_LIMIT,
      });
      const params = { limit: String(limit) };
      if (options.inactive) params.include_inactive = "true";
      result = await request(
        memoryPath(category, id, "/related", params),
        "GET",
        undefined,
        config,
      );
      break;
    }
    case "store":
      if (!positional[0]) throw new Error("store requires content");
      {
        const categoryValues = options.category ?? [];
        const category = Array.isArray(categoryValues) ? categoryValues.at(-1) : categoryValues;
        const targetCategory = category || "agent";
        result = await request("/v1/memories", "POST", {
          content: positional[0],
          category: targetCategory,
          kind: options.kind,
          importance: optionUnitInterval(options, "importance"),
          confidence: optionUnitInterval(options, "confidence"),
          retention: options.retention,
          source_agent: options.agent ?? process.env.MEMOREX_AGENT,
          metadata: storeMetadata(targetCategory, options.meta, options.project),
          related_to: parseRelatedTo(options["related-to"]),
        }, config);
      }
      break;
    case "patch":
      if (!positional[0] || !positional[1]) throw new Error("patch requires category and id");
      result = await request(`/v1/memories/${encodeURIComponent(positional[0])}/${encodeURIComponent(positional[1])}`, "PATCH", {
        content: options.content,
        source_agent: options.agent ?? process.env.MEMOREX_AGENT,
        metadata: metadata(options.meta),
        related_to: parseRelatedTo(options["related-to"]),
      }, config);
      break;
    case "supersede":
      if (!positional[0] || !positional[1] || !positional[2]) {
        throw new Error("supersede requires category, id, and new content");
      }
      {
        const payload = {
          previous_category: positional[0],
          previous_id: positional[1],
          content: positional[2],
          kind: options.kind,
          importance: optionUnitInterval(options, "importance"),
          confidence: optionUnitInterval(options, "confidence"),
          retention: options.retention,
          reason: options.reason,
          source_agent: options.agent ?? process.env.MEMOREX_AGENT,
          metadata: supersedeMetadata(options.meta, options.project),
          related_to: parseRelatedTo(options["related-to"]),
        };
        if (options["new-category"] !== undefined) {
          payload.category = options["new-category"];
        }
        result = await request("/v1/memories/supersede", "POST", payload, config);
      }
      break;
    case "archive":
    case "forget":
    case "restore":
      if (!positional[0] || !positional[1] || !options.reason) {
        throw new Error(`${command} requires category, id, and --reason`);
      }
      result = await request(
        `/v1/memories/${encodeURIComponent(positional[0])}/${encodeURIComponent(positional[1])}/${command}`,
        "POST",
        { reason: options.reason, source_agent: options.agent ?? process.env.MEMOREX_AGENT },
        config,
      );
      break;
    case "mail": {
      // Opt-in only: personal/email/all profile plus the separate mail token.
      // The gateway token is never used for mail requests.
      mailEnabledProfile(options);
      if (!mailToken) {
        throw new Error("set MEMORY_MAIL_TOKEN in the environment for mail");
      }
      if (positional.length !== 1) {
        throw new Error("mail requires exactly one action: list, draft, archive, move, flag, history, undo, or preview");
      }
      const action = positional[0];
      let enabled;
      if (options.enabled !== undefined) {
        if (options.enabled === "true") enabled = true;
        else if (options.enabled === "false") enabled = false;
        else throw new Error("--enabled must be true or false");
      }
      const numberOption = (key) => {
        if (options[key] === undefined) return undefined;
        const value = Number(options[key]);
        if (!Number.isFinite(value)) throw new Error(`--${key} must be a number`);
        return value;
      };
      const beforeUidOption = () => {
        const raw = options["before-uid"];
        if (raw === undefined) return undefined;
        if (raw.startsWith("gmail:")) return raw;
        const value = Number(raw);
        if (!Number.isFinite(value)) {
          throw new Error("--before-uid must be a positive integer or a gmail: cursor");
        }
        return value;
      };
      const mailBody = mailActionBody(action, {
        account: options.account,
        requestId: options["request-id"],
        folder: options.folder,
        limit: numberOption("limit"),
        beforeUid: beforeUidOption(),
        to: options.to,
        subject: options.subject,
        body: options.body,
        replyToId: options["reply-to-id"],
        draftId: options["draft-id"],
        memoryId: options["memory-id"],
        flag: options.flag,
        enabled,
        actionId: options["action-id"],
      });
      result = await request(`/v1/mail/${encodeURIComponent(action)}`, "POST", mailBody, {
        url: config.url,
        token: mailToken,
      });
      break;
    }
    default:
      throw new Error(`unknown command: ${command}`);
  }
  return result;
}

const isMain = (() => {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
  }
})();

if (isMain) {
  main().catch((error) => fail(error.message));
}
