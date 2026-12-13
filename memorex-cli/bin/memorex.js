#!/usr/bin/env node
import { execFileSync } from "node:child_process";
import path from "node:path";

import fs from "node:fs";
import { fileURLToPath } from "node:url";

export const EXPORT_SCHEMA_VERSION = 1;
export const PROFILE_CATEGORIES = {
  coding: ["agent", "code"],
  personal: ["agent", "emails", "documents", "obsidian"],
  email: ["emails"],
  all: ["agent", "emails", "obsidian", "documents", "code"],
};
export const DEFAULT_CATEGORIES = PROFILE_CATEGORIES.coding;
export const EXPORT_FORMATS = ["ndjson", "json", "markdown"];
export const EXPORT_PAGE_LIMIT = 250;
export const INTERNAL_METADATA_KEYS = new Set([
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
  memorex recall <query> [--profile coding|personal|email|all] [--category <name> ...] [--limit <number>] [--full] [--inactive] [--recency-decay <number>] [--filter key:op:value]
  memorex list <category> [--limit <number>] [--offset <number>] [--before-id <id>] [--inactive]
  memorex export [--profile coding|personal|email|all] [--category <name> ...] [--format ndjson|json|markdown] [--inactive] [--out <path>]
  memorex get <category> <id>
  memorex store <content> [--category agent] [--kind fact] [--importance 0.5] [--confidence 0.8] [--retention normal] [--agent <name>] [--related-to <id1,id2>]
  memorex patch <category> <id> [--content <text>] [--agent <name>] [--meta key=value] [--related-to <id1,id2>]
  memorex supersede <category> <id> <content> [--new-category agent] [--kind fact] [--reason <text>] [--agent <name>]
  memorex archive <category> <id> --reason <text> [--agent <name>]
  memorex forget <category> <id> --reason <text> [--agent <name>]

Configuration:
  MEMOREX_URL       Gateway base URL, for example https://your-memory-domain.example
  MEMOREX_TOKEN     Agent gateway bearer token
  MEMORY_HUB_PROFILE  Default recall/export profile (coding, personal, email, or all)
  MEMORY_HUB_PROJECT  Project scope; empty disables CLI inference
  --url / --token   Overrides the corresponding environment variable`);
}

export function parse(tokens) {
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
    if (["inactive", "json", "full"].includes(key)) {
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

function metadata(values = []) {
  return Object.fromEntries(values.map((pair) => {
    const separator = pair.indexOf("=");
    if (separator < 1) {
      throw new Error(`metadata must be key=value: ${pair}`);
    }
    return [pair.slice(0, separator), pair.slice(separator + 1)];
  }));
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

function configuredProject() {
  const project = process.env.MEMORY_HUB_PROJECT;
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

function recallProject(profile, hasExplicitCategories) {
  const project = configuredProject();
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

function compactHit(row) {
  const category = row.category;
  const id = row?.id ?? row?.memory_id;

  const meta = row.metadata && typeof row.metadata === "object" ? row.metadata : {};
  const title = String(meta.enrichment_title || meta.title || "").trim();
  const body = String(row.summary ?? meta.enrichment_summary ?? meta.summary ?? row.document ?? row.content ?? "");
  const summaryText = title && title !== body ? `${title}: ${body}` : body;
  const flattened = summaryText.replace(/\s+/gu, " ").trim();
  const chars = [...flattened];
  const summary = chars.length > 260 ? `${chars.slice(0, 259).join("")}…` : flattened;
  return { category, id, summary };
}

function compactRecall(response, allowedCategories) {
  const results = validateRecallScope(response, allowedCategories).map(compactHit);
  if (Array.isArray(response)) return results;

  const compact = { results };
  for (const key of ["success", "partial", "failed_categories", "timed_out_categories", "searched_categories"]) {
    if (Object.hasOwn(response, key)) compact[key] = response[key];
  }
  return compact;
}

function fullRecall(response, allowedCategories) {
  validateRecallScope(response, allowedCategories);
  return response;
}

export function sanitizeMetadata(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return {};
  }
  const cleaned = {};
  for (const [key, value] of Object.entries(raw)) {
    if (!INTERNAL_METADATA_KEYS.has(key)) {
      cleaned[key] = value;
    }
  }
  return cleaned;
}

export function normalizeExportRecord(category, memory) {
  return {
    schema_version: EXPORT_SCHEMA_VERSION,
    category: memory.category ?? category,
    id: memory.id,
    document: memory.document ?? "",
    metadata: sanitizeMetadata(memory.metadata),
  };
}

export function formatExport(records, format = "ndjson") {
  if (format === "ndjson") {
    return records.length
      ? `${records.map((record) => JSON.stringify(record)).join("\n")}\n`
      : "";
  }
  if (format === "json") {
    return `${JSON.stringify(records, null, 2)}\n`;
  }
  if (format === "markdown") {
    const lines = [
      "# Memory Export",
      "",
      `- **schema_version**: ${EXPORT_SCHEMA_VERSION}`,
      `- **total_records**: ${records.length}`,
    ];
    const grouped = new Map();
    for (const record of records) {
      if (!grouped.has(record.category)) {
        grouped.set(record.category, []);
      }
      grouped.get(record.category).push(record);
    }
    for (const [category, items] of grouped.entries()) {
      lines.push("", `## ${category}`);
      for (const item of items) {
        lines.push("", `### ${item.category} #${item.id}`, "");
        lines.push(`- **schema_version**: ${item.schema_version}`);
        lines.push(`- **category**: ${item.category}`);
        lines.push(`- **id**: ${item.id}`);
        for (const key of Object.keys(item.metadata).sort()) {
          const value = item.metadata[key];
          const rendered = typeof value === "string" ? value : JSON.stringify(value);
          lines.push(`- **${key}**: ${rendered}`);
        }
        lines.push("", String(item.document));
      }
    }
    return `${lines.join("\n")}\n`;
  }
  throw new Error(`--format must be one of: ${EXPORT_FORMATS.join(", ")}`);
}

export async function exportMemories(options, config, fetchPage = request) {
  const format = (options.format ?? "ndjson").toLowerCase();
  if (!EXPORT_FORMATS.includes(format)) {
    throw new Error(`--format must be one of: ${EXPORT_FORMATS.join(", ")}`);
  }
  const profile = profileOption(options.profile ?? process.env.MEMORY_HUB_PROFILE);
  const requestedCategories = validateCategories(categoryOption(options));
  const categories = requestedCategories.length ? requestedCategories : PROFILE_CATEGORIES[profile];
  const includeInactive = Boolean(options.inactive);
  const records = [];

  for (const category of categories) {
    let beforeId;
    while (true) {
      const params = new URLSearchParams({
        limit: String(EXPORT_PAGE_LIMIT),
        include_inactive: String(includeInactive),
      });
      if (beforeId !== undefined) {
        params.set("before_id", String(beforeId));
      }
      const page = await fetchPage(
        `/v1/memories/${encodeURIComponent(category)}?${params.toString()}`,
        "GET",
        undefined,
        config,
      );
      if (!page || !Array.isArray(page.memories)) {
        throw new Error(`gateway returned an unsupported list response for category "${category}"`);
      }
      for (const memory of page.memories) {
        records.push(normalizeExportRecord(category, memory));
      }
      if (!page.has_more) {
        break;
      }
      if (page.next_cursor === null || page.next_cursor === undefined || page.next_cursor === "") {
        throw new Error(
          `export for category "${category}" failed: missing next_cursor despite has_more=true`,
        );
      }
      const nextCursor =
        typeof page.next_cursor === "number" || typeof page.next_cursor === "string"
          ? Number(page.next_cursor)
          : Number.NaN;
      if (!Number.isInteger(nextCursor)) {
        throw new Error(
          `export for category "${category}" failed: invalid next_cursor "${page.next_cursor}" despite has_more=true`,
        );
      }
      if (beforeId !== undefined && nextCursor >= beforeId) {
        throw new Error(
          `export for category "${category}" failed: non-advancing cursor ${nextCursor} (previous before_id=${beforeId}) despite has_more=true`,
        );
      }
      beforeId = nextCursor;
    }
  }

  return {
    records,
    format,
    output: formatExport(records, format),
  };
}

export async function request(path, method, body, config) {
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

export async function main(argv = process.argv.slice(2)) {
  if (!argv.length || argv.includes("--help") || argv.includes("-h")) {
    usage();
    return;
  }

  const command = argv[0];
  const { positional, options } = parse(argv.slice(1));
  const config = {
    url: (options.url ?? process.env.MEMOREX_URL ?? "http://127.0.0.1:3112").replace(/\/$/, ""),
    token: options.token ?? process.env.MEMOREX_TOKEN,
  };
  if (command !== "health" && !config.token) {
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
          project: recallProject(profile, explicitCategories.length > 0),
          compact: !options.full,
          limit: optionInteger(options, "limit", 3, { min: 1, max: 50 }),
          include_inactive: Boolean(options.inactive),
          metadata: metadata(options.meta),
          recency_decay: options["recency-decay"] ? optionNumber(options, "recency-decay") : undefined,
          filters: options.filter ? options.filter.map(f => {
            const parts = f.split(":");
            if (!parts[0] || !parts[1] || parts.length < 3) throw new Error("Use --filter key:op:value");
            return { key: parts[0], op: parts[1], value: parts.slice(2).join(":") };
          }) : undefined,
        };
        const response = await request("/v1/recall", "POST", requestBody, config);
        result = options.full ? fullRecall(response, categories) : compactRecall(response, categories);
      }
      break;
    case "list": {
      if (!positional[0]) throw new Error("list requires a category");
      const listParams = new URLSearchParams({
        limit: String(optionNumber(options, "limit", 25)),
        include_inactive: String(Boolean(options.inactive)),
      });
      if (options["before-id"] !== undefined) {
        const beforeId = optionNumber(options, "before-id");
        if (!Number.isInteger(beforeId)) {
          throw new Error("--before-id must be an integer");
        }
        listParams.set("before_id", String(beforeId));
        if (options.offset !== undefined) {
          listParams.set("offset", String(optionNumber(options, "offset")));
        }
      } else {
        listParams.set("offset", String(optionNumber(options, "offset", 0)));
      }
      result = await request(
        `/v1/memories/${encodeURIComponent(positional[0])}?${listParams.toString()}`,
        "GET",
        undefined,
        config,
      );
      break;
    }
    case "export": {
      const exported = await exportMemories(options, config);
      if (options.out) {
        fs.writeFileSync(options.out, exported.output, "utf8");
      } else {
        process.stdout.write(exported.output);
      }
      return;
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
          metadata: storeMetadata(targetCategory, options.meta),
        }, config);
      }
      break;
    case "archive":
    case "forget":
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
    default:
      throw new Error(`unknown command: ${command}`);
  }
  console.log(JSON.stringify(result, null, command === "recall" && !options.full ? 0 : 2));
}

const isDirectRun =
  process.argv[1] &&
  fs.realpathSync(fileURLToPath(import.meta.url)) === fs.realpathSync(process.argv[1]);

if (isDirectRun) {
  main().catch((error) => fail(error.message));
}
