#!/usr/bin/env node
import { execFileSync } from "node:child_process";
import path from "node:path";

const args = process.argv.slice(2);
const PROFILE_CATEGORIES = {
  coding: ["agent", "code"],
  personal: ["agent", "emails", "documents", "obsidian"],
  email: ["emails"],
  all: ["agent", "emails", "obsidian", "documents", "code"],
};
const CATEGORY_PATTERN = /^[a-z][a-z0-9_]{0,62}$/;

function fail(message) {
  console.error(`memorex: ${message}`);
  process.exitCode = 1;
}

function usage() {
  console.log(`Usage:
  memorex health
  memorex ready
  memorex overview [--limit <number>]
  memorex queue
  memorex recall <query> [--project <name>] [--profile coding|personal|email|all] [--category <name> ...] [--limit <number>] [--full] [--inactive] [--explain] [--recency-decay <number>] [--filter key:op:value]
  memorex list <category> [--limit <number>] [--offset <number>] [--inactive]
  memorex get <category> <id>
  memorex read <category> <id> [--offset <number>] [--limit <number>]
  memorex thread <category> <id> [--offset <number>] [--limit <number>]
  memorex open <category> <id>
  memorex store <content> [--category agent] [--kind fact] [--importance 0.5] [--confidence 0.8] [--retention normal] [--agent <name>] [--related-to <id1,id2>]
  memorex patch <category> <id> [--content <text>] [--agent <name>] [--meta key=value] [--related-to <id1,id2>]
  memorex supersede <category> <id> <content> [--new-category agent] [--kind fact] [--reason <text>] [--agent <name>] [--meta key=value]
  memorex archive <category> <id> --reason <text> [--agent <name>]
  memorex forget <category> <id> --reason <text> [--agent <name>]
  memorex restore <category> <id> --reason <text> [--agent <name>]
  memorex mail <list|draft|archive|move|flag|history|undo|preview> [--profile personal|email|all] [--account <name>] [--request-id <id>] [--folder <name>] [--limit <number>] [--before-uid <positive-int|gmail:cursor>] [--to <one address>] [--subject <text>] [--body <text>] [--reply-to-id <memory id>] [--draft-id <id>] [--memory-id <id>] [--flag seen|flagged] [--enabled true|false] [--action-id <id>]

Configuration:
  MEMOREX_URL       Gateway base URL, for example https://your-memory-domain.example
  MEMOREX_TOKEN     Agent gateway bearer token
  MEMORY_MAIL_TOKEN Bearer token for mail requests only (separate from MEMOREX_TOKEN; mail is opt-in, env only)
  MEMORY_HUB_PROFILE  Default recall profile (coding, personal, email, or all)
  MEMORY_HUB_PROJECT  Project scope; empty disables CLI inference
  --url / --token   Overrides the corresponding environment variable`);
}

function parse(tokens) {
  const positional = [];
  const options = {};
  for (let index = 0; index < tokens.length; index += 1) {
    const token = tokens[index];
    if (!token.startsWith("--")) {
      positional.push(token);
      continue;
    }
    if (token === "--") { positional.push(...tokens.slice(index + 1)); break; }
    const key = token.slice(2);
    if (["inactive", "json", "full", "explain"].includes(key)) {
      options[key] = true;
      continue;
    }
    const value = tokens[index + 1];
    if (value === undefined || value.startsWith("--")) {
      throw new Error(`--${key} requires a value`);
    }
    index += 1;
    if (["category", "meta", "filter"].includes(key)) {
      options[key] ??= [];
      options[key].push(value);
    } else {
      options[key] = value;
    }
  }
  return { positional, options };
}

const ALLOWED_FILTER_OPS = ["=", "!=", ">", ">=", "<", "<=", "in", "contains"];
const FILTER_KEY_PATTERN = /^[a-z][a-z0-9_]{0,62}$/;
const DISALLOWED_FILTER_KEYS = new Set([
  "id",
  "document",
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

function parseFilters(values) {
  if (!values) return undefined;
  return values.map(parseFilter);
}

function optionNumber(options, key, fallback) {
  if (options[key] === undefined) return fallback;
  const value = Number(options[key]);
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

const READ_DEFAULT_LIMIT = 4000;
const READ_MAX_LIMIT = 16000;
const THREAD_DEFAULT_LIMIT = 10;
const THREAD_MAX_LIMIT = 30;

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

function inferredProject() {
  try {
    const root = execFileSync("git", ["rev-parse", "--show-toplevel"], {
      cwd: process.cwd(),
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    return root ? path.basename(root) : null;
  } catch {
    return null;
  }
}

function recallProject(profile, hasExplicitCategories, override) {
  if (override !== undefined && !override.trim()) throw new Error("--project requires a nonblank name");
  const project = configuredProject(override);
  if (project !== undefined) return project || undefined;
  if (profile !== "coding" || hasExplicitCategories) return undefined;
  return inferredProject() || undefined;
}

function storeMetadata(category, values) {
  const result = metadata(values);
  if (category === "agent" && profileOption(process.env.MEMORY_HUB_PROFILE) === "coding" && result.project === undefined) {
    const project = configuredProject();
    const resolved = project === undefined ? inferredProject() : project;
    if (resolved) result.project = resolved;
  }
  return result;
}

function validateRecallScope(response, allowedCategories) {
  const rows = Array.isArray(response) ? response : response?.results;
  if (!Array.isArray(rows) || response?.success === false) {
    throw new Error("gateway returned an unsupported recall response");
  }
  if (response.searched_categories !== undefined &&
      (!Array.isArray(response.searched_categories) ||
       response.searched_categories.some(category => !allowedCategories.includes(category)))) {
    throw new Error("gateway searched unexpected categories");
  }
  for (const row of rows) {
    if (!allowedCategories.includes(row?.category)) throw new Error("gateway returned an unexpected category");
    if ((row.id ?? row.memory_id) == null) throw new Error("gateway returned a hit without an ID");
  }
  return rows;
}

const PROVENANCE_MAX_PATH_LEN = 48;
const PROVENANCE_MAX_REPO_LEN = 40;
const PROVENANCE_MAX_SENDER_LEN = 36;
const PROVENANCE_MAX_REASON_LEN = 64;
const PROVENANCE_MAX_TOKEN_LEN = 32;
const PROVENANCE_MAX_LEN = 140;
const PROVENANCE_CATEGORY_SOURCE_ALIASES = {
  agent: new Set(["agent"]),
  emails: new Set(["email", "emails"]),
  obsidian: new Set(["obsidian"]),
  documents: new Set(["document", "documents"]),
  code: new Set(["code"]),
};

function cleanProvenanceString(value) {
  if (typeof value === "string") {
    return value.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/gu, " ").trim();
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    return String(value);
  }
  return "";
}

function clipProvenanceText(value, limit = PROVENANCE_MAX_TOKEN_LEN) {
  const text = cleanProvenanceString(value);
  if (!text) return "";
  const chars = [...text];
  if (limit <= 1 || chars.length <= limit) return text;
  return `${chars.slice(0, limit - 1).join("")}…`;
}

function clipProvenancePath(value, limit = PROVENANCE_MAX_PATH_LEN) {
  const raw = cleanProvenanceString(value).replace(/\\/g, "/");
  if (!raw) return "";
  const chars = [...raw];
  if (limit <= 1 || chars.length <= limit) return raw;

  const segments = raw.split("/").filter(Boolean);
  if (segments.length <= 1) {
    return `${chars.slice(0, limit - 1).join("")}…`;
  }

  let tail = segments[segments.length - 1];
  for (let i = segments.length - 2; i >= 0; i -= 1) {
    const candidate = `${segments[i]}/${tail}`;
    if ([...candidate].length + 2 > limit) break;
    tail = candidate;
  }

  if ([...tail].length + 2 <= limit) {
    return `…/${tail}`;
  }
  return `…${chars.slice(-(limit - 1)).join("")}`;
}

function formatDateValue(value) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") {
    return null;
  }
  const trimmed = typeof value === "string" ? value.trim() : String(value).trim();
  if (!trimmed) return null;
  const asNumber = Number(trimmed);
  const date = Number.isFinite(asNumber)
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

function formatMemoryDate(metadata) {
  if (!metadata || typeof metadata !== "object") return null;
  for (const key of ["recorded_at", "updated_at", "created_at"]) {
    const raw = metadata[key];
    if (raw !== null && raw !== undefined && raw !== "") {
      return formatDateValue(raw);
    }
  }
  return null;
}

function formatRepoLocation(repoRaw, pathRaw) {
  const repo = clipProvenanceText(repoRaw, PROVENANCE_MAX_REPO_LEN);
  if (!repo) return "";
  const relPath = cleanProvenanceString(pathRaw).replace(/^\/+/, "");
  if (!relPath) return repo;
  const clippedPath = clipProvenancePath(relPath, Math.max(20, PROVENANCE_MAX_PATH_LEN - Math.min([...repo].length, 24)));
  return `${repo}:${clippedPath}`;
}

function formatProvenance(categoryRaw, metadata) {
  if (!metadata || typeof metadata !== "object") return "";
  const normalizedCategory = cleanProvenanceString(categoryRaw).toLowerCase();
  const category = normalizedCategory === "email" ? "emails" : normalizedCategory;
  const tokens = [];
  const seenTokens = new Set();
  const seenOrigins = new Set();

  const pushToken = (token) => {
    const normalized = token.trim();
    if (!normalized) return;
    const key = normalized.toLowerCase();
    if (seenTokens.has(key)) return;
    seenTokens.add(key);
    tokens.push(normalized);
  };

  const kind = clipProvenanceText(metadata.memory_kind || metadata.kind, PROVENANCE_MAX_TOKEN_LEN);
  if (kind) pushToken(kind);

  const repo = cleanProvenanceString(metadata.repo);
  const repoPath = cleanProvenanceString(metadata.path);
  const filePath = cleanProvenanceString(metadata.file_path);
  const sender = cleanProvenanceString(metadata.sender);
  const source = cleanProvenanceString(metadata.source || metadata.plugin);
  const createdBy = cleanProvenanceString(metadata.created_by);

  let hasSpecificLocator = false;
  if (category === "code") {
    if (repo) {
      hasSpecificLocator = true;
      seenOrigins.add(repo.toLowerCase());
      pushToken(`repo: ${formatRepoLocation(repo, repoPath)}`);
    } else if (filePath) {
      hasSpecificLocator = true;
      pushToken(`file: ${clipProvenancePath(filePath)}`);
    }
  } else if (category === "emails") {
    if (sender) {
      hasSpecificLocator = true;
      seenOrigins.add(sender.toLowerCase());
      pushToken(`from: ${clipProvenanceText(sender, PROVENANCE_MAX_SENDER_LEN)}`);
    }
  } else if (category === "obsidian" || category === "documents") {
    if (filePath) {
      hasSpecificLocator = true;
      pushToken(`file: ${clipProvenancePath(filePath)}`);
    }
  } else {
    if (repo) {
      hasSpecificLocator = true;
      seenOrigins.add(repo.toLowerCase());
      pushToken(`repo: ${formatRepoLocation(repo, repoPath)}`);
    }
    if (filePath) {
      hasSpecificLocator = true;
      pushToken(`file: ${clipProvenancePath(filePath)}`);
    }
    if (sender) {
      hasSpecificLocator = true;
      seenOrigins.add(sender.toLowerCase());
      pushToken(`from: ${clipProvenanceText(sender, PROVENANCE_MAX_SENDER_LEN)}`);
    }
  }

  const aliases = PROVENANCE_CATEGORY_SOURCE_ALIASES[category];
  const redundantSource = hasSpecificLocator && Boolean(aliases?.has(source.toLowerCase()));
  if (source && !seenOrigins.has(source.toLowerCase()) && !redundantSource) {
    seenOrigins.add(source.toLowerCase());
    pushToken(`source: ${clipProvenanceText(source)}`);
  }

  if (createdBy && !seenOrigins.has(createdBy.toLowerCase())) {
    seenOrigins.add(createdBy.toLowerCase());
    pushToken(`by: ${clipProvenanceText(createdBy)}`);
  }

  if (category === "code" && !repo && !filePath && repoPath) {
    pushToken(`file: ${clipProvenancePath(repoPath)}`);
  }

  const supersedesRaw = cleanProvenanceString(metadata.supersedes_id).replace(/^#+/, "");
  if (supersedesRaw) {
    pushToken(`supersedes: #${[...supersedesRaw].slice(0, 6).join("")}`);
  }

  const status = cleanProvenanceString(metadata.lifecycle_status).toLowerCase() || "active";
  if (status !== "active") {
    const modifiedBy = clipProvenanceText(metadata.modified_by, PROVENANCE_MAX_TOKEN_LEN);
    const rawReason = status === "forgotten"
      ? (metadata.forget_reason ?? metadata.archive_reason)
      : (metadata.archive_reason ?? metadata.forget_reason);
    const reason = clipProvenanceText(rawReason, PROVENANCE_MAX_REASON_LEN);
    if (modifiedBy && reason) pushToken(`${status} by ${modifiedBy}: ${reason}`);
    else if (reason) pushToken(`${status}: ${reason}`);
    else if (modifiedBy) pushToken(`${status} by ${modifiedBy}`);
  }

  return clipProvenanceText(tokens.join(" · "), PROVENANCE_MAX_LEN);
}

function isEnrichmentPending(metadata) {
  const value = metadata?.needs_enrichment;
  if (typeof value === "boolean") return value;
  if (value == null) return false;
  const normalized = String(value).trim().toLowerCase();
  return normalized === "true" || normalized === "1" || normalized === "yes";
}

function compactHit(row) {
  const category = row.category;
  const id = row?.id ?? row?.memory_id;

  const meta = row.metadata && typeof row.metadata === "object" ? row.metadata : {};
  const pending = isEnrichmentPending(meta);
  const title = String((pending ? null : meta.enrichment_title) || meta.title || "").trim();
  const body = String(row.summary ?? (pending ? null : meta.enrichment_summary) ?? meta.summary ?? row.document ?? row.content ?? "");
  const summaryText = title && title !== body ? `${title}: ${body}` : body;
  const flattened = summaryText.replace(/\s+/gu, " ").trim();
  const chars = [...flattened];
  const summary = chars.length > 260 ? `${chars.slice(0, 259).join("")}…` : flattened;
  const hit = { category, id, summary };
  const provenance = clipProvenanceText(row.provenance, PROVENANCE_MAX_LEN) || formatProvenance(category, meta);
  if (provenance) {
    hit.provenance = provenance;
  }
  const recordedAt = formatDateValue(row.recorded_at) || formatMemoryDate(meta);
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
  for (const key of ["success", "partial", "failed_categories", "timed_out_categories", "searched_categories", "explanation"]) {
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

async function request(path, method, body, config) {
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
    throw new Error(`${response.status} ${value.detail ?? value.message ?? response.statusText}`);
  }
  return value;
}

async function main() {
  if (!args.length || args.includes("--help") || args.includes("-h")) {
    usage();
    return;
  }

  const command = args[0];
  const { positional, options } = parse(args.slice(1));
  if (options["mail-token"] !== undefined) {
    throw new Error("--mail-token is not accepted; set MEMORY_MAIL_TOKEN in the environment");
  }
  const config = {
    url: (options.url ?? process.env.MEMOREX_URL ?? "http://127.0.0.1:3112").replace(/\/$/, ""),
    token: options.token ?? process.env.MEMOREX_TOKEN,
  };
  const mailToken = process.env.MEMORY_MAIL_TOKEN;
  if (command !== "health" && command !== "mail" && !config.token) {
    throw new Error("set MEMOREX_TOKEN or pass --token");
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
    case "recall":
      if (!positional.length) throw new Error("recall requires a query");
      {
        const query = validateQuery(positional.join(" "));
        const profile = profileOption(options.profile ?? process.env.MEMORY_HUB_PROFILE);
        const explicitCategories = validateCategories(categoryOption(options));
        const categories = explicitCategories.length ? explicitCategories : PROFILE_CATEGORIES[profile];
        const requestBody = {
          query,
          profile,
          categories,
          project: recallProject(profile, explicitCategories.length > 0, options.project),
          compact: !options.full,
          limit: optionInteger(options, "limit", 3, { min: 1, max: 50 }),
          include_inactive: Boolean(options.inactive),
          explain: options.explain ? true : undefined,
          metadata: metadata(options.meta),
          recency_decay: options["recency-decay"] ? optionNumber(options, "recency-decay") : undefined,
          filters: parseFilters(options.filter),
        };
        const response = await request("/v1/recall", "POST", requestBody, config);
        result = options.full ? fullRecall(response, categories) : compactRecall(response, categories);
      }
      break;
    case "list":
      if (!positional[0]) throw new Error("list requires a category");
      result = await request(
        `/v1/memories/${encodeURIComponent(positional[0])}?limit=${encodeURIComponent(optionNumber(options, "limit", 25))}&offset=${encodeURIComponent(optionNumber(options, "offset", 0))}&include_inactive=${Boolean(options.inactive)}`,
        "GET",
        undefined,
        config,
      );
      break;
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
      result = await request(
        memoryPath(category, id, "/read", { offset: String(offset), limit: String(limit) }),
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
      result = await request(memoryPath(category, id, "/open"), "GET", undefined, config);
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
          importance: options.importance ? optionNumber(options, "importance") : undefined,
          confidence: options.confidence ? optionNumber(options, "confidence") : undefined,
          retention: options.retention,
          source_agent: options.agent,
          metadata: storeMetadata(targetCategory, options.meta),
          related_to: options["related-to"] ? options["related-to"].split(",") : undefined,
        }, config);
      }
      break;
    case "patch":
      if (!positional[0] || !positional[1]) throw new Error("patch requires category and id");
      result = await request(`/v1/memories/${encodeURIComponent(positional[0])}/${encodeURIComponent(positional[1])}`, "PATCH", {
        content: options.content,
        source_agent: options.agent,
        metadata: metadata(options.meta),
        related_to: options["related-to"] ? options["related-to"].split(",") : undefined,
      }, config);
      break;
    case "supersede":
      if (!positional[0] || !positional[1] || !positional[2]) {
        throw new Error("supersede requires category, id, and new content");
      }
      {
        const targetCategory = options["new-category"] || "agent";
        result = await request("/v1/memories/supersede", "POST", {
          previous_category: positional[0],
          previous_id: positional[1],
          content: positional[2],
          category: targetCategory,
          kind: options.kind,
          reason: options.reason,
          source_agent: options.agent,
          metadata: metadata(options.meta),
        }, config);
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
        { reason: options.reason, source_agent: options.agent },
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
  const compactOutput = ["read", "thread", "open"].includes(command) || (command === "recall" && !options.full);
  console.log(JSON.stringify(result, null, compactOutput ? 0 : 2));
}

main().catch((error) => fail(error.message));
