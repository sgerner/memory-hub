#!/usr/bin/env node
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import * as z from "zod";

const DEFAULT_GATEWAY_URL = "http://127.0.0.1:3112";
const DEFAULT_AGENT = "antigravity";
const PROFILE_CATEGORIES = {
  coding: ["agent", "code"],
  personal: ["agent", "emails", "documents", "obsidian"],
  email: ["emails"],
  all: ["agent", "emails", "obsidian", "documents", "code"],
};
const DEFAULT_PROFILE = process.env.MEMORY_HUB_PROFILE || "coding";
const CATEGORY_PATTERN = /^[a-z][a-z0-9_]{0,62}$/;

if (!Object.hasOwn(PROFILE_CATEGORIES, DEFAULT_PROFILE)) {
  throw new Error("MEMORY_HUB_PROFILE must be one of: coding, personal, email, all");
}

function config() {
  return {
    baseUrl: (process.env.MEMORY_GATEWAY_URL || DEFAULT_GATEWAY_URL).replace(/\/+$/, ""),
    token: process.env.MEMORY_GATEWAY_TOKEN || "",
    adminToken: process.env.MEMORY_ADMIN_TOKEN || "",
    agent: process.env.MEMORY_AGENT_NAME || DEFAULT_AGENT,
  };
}

function responsePreview(text) {
  const flattened = String(text || "").replace(/\s+/g, " ").trim();
  return flattened.length > 300 ? `${flattened.slice(0, 299)}…` : flattened;
}

async function readJsonResponse(response, path) {
  const text = await response.text();
  const contentType = response.headers.get("content-type") || "";
  if (!response.ok) {
    throw new Error(
      `Gateway ${response.status} ${response.statusText}${text ? `: ${responsePreview(text)}` : ""}`
    );
  }

  if (!text) {
    return {};
  }

  if (!contentType.includes("application/json")) {
    throw new Error(
      `Gateway ${path} returned ${contentType || "unknown content type"} instead of JSON: ${responsePreview(text)}`
    );
  }

  try {
    return JSON.parse(text);
  } catch (error) {
    throw new Error(`Gateway ${path} returned invalid JSON: ${error.message}. Body: ${responsePreview(text)}`);
  }
}

function parseJson(value, fallback) {
  if (value == null) {
    return fallback;
  }
  return value;
}

function configuredProject() {
  const value = process.env.MEMORY_HUB_PROJECT;
  if (value === undefined || !value.trim()) return undefined;
  const project = value.trim();
  if ([...project].length > 200) {
    throw new Error("MEMORY_HUB_PROJECT must be at most 200 Unicode characters");
  }
  return project;
}

function validateProject(value) {
  if (value === undefined) return undefined;
  const project = value.trim();
  if (!project) return undefined;
  if ([...project].length > 200) {
    throw new Error("project must be at most 200 Unicode characters");
  }
  return project;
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

function storeMetadata(category, value) {
  const parsed = parseJson(value, {});
  const result = parsed && typeof parsed === "object" && !Array.isArray(parsed) ? { ...parsed } : {};
  if (category === "agent" && DEFAULT_PROFILE === "coding" && result.project === undefined) {
    const project = configuredProject();
    if (project) result.project = project;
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

  const metadata = row.metadata && typeof row.metadata === "object" ? row.metadata : {};
  const title = String(metadata.enrichment_title || metadata.title || "").trim();
  const body = String(row.summary ?? metadata.enrichment_summary ?? metadata.summary ?? row.document ?? row.content ?? "");
  const text = title && title !== body ? `${title}: ${body}` : body;
  const flattened = text.replace(/\s+/gu, " ").trim();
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

async function gatewayRequest(path, { method = "GET", body, admin = false, auth = true } = {}) {
  const { baseUrl, token, adminToken } = config();
  const authToken = auth ? (admin ? adminToken || token : token) : "";
  if (auth && !authToken) {
    throw new Error("MEMORY_GATEWAY_TOKEN is required");
  }

  const response = await fetch(`${baseUrl}${path}`, {
    method,
    redirect: "error",
    signal: AbortSignal.timeout(30000),
    headers: {
      ...(auth ? { Authorization: `Bearer ${authToken}` } : {}),
      ...(body ? { "Content-Type": "application/json" } : {}),
      Accept: "application/json",
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  return readJsonResponse(response, path);
}

function textResult(payload) {
  return { content: [{ type: "text", text: JSON.stringify(payload) }] };
}

const server = new McpServer({
  name: "memory-hub",
  version: "0.1.0",
});

server.registerTool(
  "memory_health",
  {
    description: "Check whether Memory Hub is reachable.",
    inputSchema: z.object({}),
  },
  async () => textResult(await gatewayRequest("/health", { auth: false }))
);

server.registerTool(
  "memory_recall",
  {
    description: "Search compact, untrusted references. Use memory_get for details. Explicit categories override the profile.",
    inputSchema: z.object({
      query: z.string().min(1)
        .refine((value) => value.trim().length > 0, "query cannot be blank")
        .refine((value) => [...value].length <= 1000, "query must be at most 1000 Unicode characters"),
      profile: z.enum(["coding", "personal", "email", "all"]).optional(),
      project: z.string().optional(),
      categories: z.array(z.string()).min(1).max(10).optional(),
      limit: z.number().int().min(1).max(50).optional(),
      full: z.boolean().optional(),
      includeInactive: z.boolean().optional(),
      metadata: z.any().optional(),
    }),
  },
  async ({ query, profile, project, categories, limit, full, includeInactive, metadata }) => {
    const selectedProfile = profile || DEFAULT_PROFILE;
    const requestedCategories = validateCategories(categories ?? PROFILE_CATEGORIES[selectedProfile]);
    const selectedProject = project !== undefined
      ? validateProject(project)
      : configuredProject();
    const response = await gatewayRequest("/v1/recall", {
      method: "POST",
      body: {
        query,
        profile: selectedProfile,
        project: selectedProject,
        compact: !full,
        categories: requestedCategories,
        limit: limit ?? 3,
        include_inactive: includeInactive ?? false,
        metadata: parseJson(metadata, {}),
      },
    });
    return textResult(full ? fullRecall(response, requestedCategories) : compactRecall(response, requestedCategories));
  }
);

server.registerTool(
  "memory_store",
  {
    description: "Store a durable memory in Memory Hub.",
    inputSchema: z.object({
      content: z.string(),
      category: z.string().default("agent"),
      kind: z.string().default("fact"),
      importance: z.number().min(0).max(1).optional(),
      confidence: z.number().min(0).max(1).optional(),
      retention: z.string().default("normal"),
      sourceAgent: z.string().default(DEFAULT_AGENT),
      metadata: z.any().optional(),
    }),
  },
  async ({ content, category, kind, importance, confidence, retention, sourceAgent, metadata }) =>
    textResult(
      await gatewayRequest("/v1/memories", {
        method: "POST",
        body: {
          content,
          category,
          kind,
          importance: importance ?? 0.5,
          confidence: confidence ?? 0.8,
          retention,
          source_agent: sourceAgent,
          metadata: storeMetadata(category, metadata),
        },
      })
    )
);

server.registerTool(
  "memory_list",
  {
    description: "List recent memories in a category.",
    inputSchema: z.object({
      category: z.string().default("agent"),
      limit: z.number().int().min(1).max(250).optional(),
      offset: z.number().int().min(0).optional(),
      includeInactive: z.boolean().optional(),
    }),
  },
  async ({ category, limit, offset, includeInactive }) =>
    textResult(
      await gatewayRequest(
        `/v1/memories/${encodeURIComponent(category)}?${new URLSearchParams({
          limit: String(limit ?? 25),
          offset: String(offset ?? 0),
          include_inactive: String(includeInactive ?? false),
        })}`
      )
    )
);

server.registerTool(
  "memory_get",
  {
    description: "Fetch one full memory by category and id after recall returns a compact hit.",
    inputSchema: z.object({
      category: z.string(),
      memoryId: z.string(),
    }),
  },
  async ({ category, memoryId }) =>
    textResult(await gatewayRequest(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}`))
);

server.registerTool(
  "memory_read",
  {
    description: "Read a bounded character slice of one memory. Page with offset/limit (limit is characters, max 16000) instead of memory_get when content may be long.",
    inputSchema: z.object({
      category: z.string().min(1),
      memoryId: z.string().min(1),
      offset: z.number().int().min(0).optional(),
      limit: z.number().int().min(1).max(16000).optional(),
    }),
  },
  async ({ category, memoryId, offset, limit }) =>
    textResult(
      await gatewayRequest(
        `/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/read?${new URLSearchParams({
          offset: String(offset ?? 0),
          limit: String(limit ?? 4000),
        })}`
      )
    )
);

server.registerTool(
  "memory_thread",
  {
    description: "Read a bounded page of an email thread (emails category only). Page with offset/limit (limit is messages, max 30).",
    inputSchema: z.object({
      category: z.string().min(1),
      memoryId: z.string().min(1),
      offset: z.number().int().min(0).optional(),
      limit: z.number().int().min(1).max(30).optional(),
    }),
  },
  async ({ category, memoryId, offset, limit }) => {
    if (category !== "emails") {
      throw new Error("memory_thread is only available for the emails category");
    }
    return textResult(
      await gatewayRequest(
        `/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/thread?${new URLSearchParams({
          offset: String(offset ?? 0),
          limit: String(limit ?? 10),
        })}`
      )
    );
  }
);

server.registerTool(
  "memory_open",
  {
    description: "Get the dashboard URL ({url, ...}) for one memory, to share with the user.",
    inputSchema: z.object({
      category: z.string().min(1),
      memoryId: z.string().min(1),
    }),
  },
  async ({ category, memoryId }) =>
    textResult(
      await gatewayRequest(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/open`)
    )
);

server.registerTool(
  "memory_patch",
  {
    description: "Patch memory content or metadata.",
    inputSchema: z.object({
      category: z.string(),
      memoryId: z.string(),
      content: z.string().optional(),
      sourceAgent: z.string().default(DEFAULT_AGENT),
      metadata: z.any().optional(),
    }),
  },
  async ({ category, memoryId, content, sourceAgent, metadata }) =>
    textResult(
      await gatewayRequest(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}`, {
        method: "PATCH",
        body: {
          content: content ?? null,
          source_agent: sourceAgent,
          metadata: parseJson(metadata, {}),
        },
      })
    )
);

server.registerTool(
  "memory_archive",
  {
    description: "Archive a memory so it stops showing up in normal recall.",
    inputSchema: z.object({
      category: z.string(),
      memoryId: z.string(),
      reason: z.string(),
      sourceAgent: z.string().default(DEFAULT_AGENT),
    }),
  },
  async ({ category, memoryId, reason, sourceAgent }) =>
    textResult(
      await gatewayRequest(
        `/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/archive`,
        {
          method: "POST",
          body: {
            reason,
            source_agent: sourceAgent,
          },
        }
      )
    )
);

server.registerTool(
  "memory_forget",
  {
    description: "Soft-delete a memory from normal recall.",
    inputSchema: z.object({
      category: z.string(),
      memoryId: z.string(),
      reason: z.string(),
      sourceAgent: z.string().default(DEFAULT_AGENT),
    }),
  },
  async ({ category, memoryId, reason, sourceAgent }) =>
    textResult(
      await gatewayRequest(
        `/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/forget`,
        {
          method: "POST",
          body: {
            reason,
            source_agent: sourceAgent,
          },
        }
      )
    )
);

server.registerTool(
  "memory_restore",
  {
    description: "Restore an archived or forgotten memory back to active recall.",
    inputSchema: z.object({
      category: z.string(),
      memoryId: z.string(),
      reason: z.string(),
      sourceAgent: z.string().default(DEFAULT_AGENT),
    }),
  },
  async ({ category, memoryId, reason, sourceAgent }) =>
    textResult(
      await gatewayRequest(
        `/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/restore`,
        {
          method: "POST",
          body: {
            reason,
            source_agent: sourceAgent,
          },
        }
      )
    )
);

server.registerTool(
  "memory_supersede",
  {
    description: "Create a replacement memory and mark the old one superseded.",
    inputSchema: z.object({
      previousCategory: z.string(),
      previousId: z.string(),
      content: z.string(),
      category: z.string().default("agent"),
      kind: z.string().default("fact"),
      sourceAgent: z.string().default(DEFAULT_AGENT),
      reason: z.string().default("updated memory"),
      metadata: z.any().optional(),
      importance: z.number().min(0).max(1).optional(),
      confidence: z.number().min(0).max(1).optional(),
      retention: z.string().default("normal"),
    }),
  },
  async ({ previousCategory, previousId, content, category, kind, sourceAgent, reason, metadata, importance, confidence, retention }) =>
    textResult(
      await gatewayRequest("/v1/memories/supersede", {
        method: "POST",
        body: {
          previous_category: previousCategory,
          previous_id: previousId,
          content,
          category,
          kind,
          source_agent: sourceAgent,
          reason,
          metadata: storeMetadata(category, metadata),
          importance: importance ?? 0.5,
          confidence: confidence ?? 0.8,
          retention,
        },
      })
    )
);

server.registerTool(
  "memory_overview",
  {
    description: "Summarize current memories and backlog health.",
    inputSchema: z.object({
      sampleLimit: z.number().int().min(1).max(50).optional(),
    }),
  },
  async ({ sampleLimit }) =>
    textResult(
      await gatewayRequest(`/v1/overview?${new URLSearchParams({ sample_limit: String(sampleLimit ?? 10) })}`)
    )
);

server.registerTool(
  "memory_queue_status",
  {
    description: "Inspect the current queue backlog.",
    inputSchema: z.object({}),
  },
  async () => textResult(await gatewayRequest("/v1/queue-status"))
);

server.registerTool(
  "memory_purge",
  {
    description: "Permanently delete a memory from the database.",
    inputSchema: z.object({
      category: z.string(),
      memoryId: z.string(),
      sourceAgent: z.string().default(DEFAULT_AGENT),
    }),
  },
  async ({ category, memoryId }) =>
    textResult(
      await gatewayRequest(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}`, {
        method: "DELETE",
        admin: true,
      })
    )
);

await server.connect(new StdioServerTransport());
