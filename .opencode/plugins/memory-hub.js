import { basename } from "node:path";
import { tool } from "@opencode-ai/plugin";

const DEFAULT_GATEWAY_URL = "http://127.0.0.1:3112";
const DEFAULT_AGENT = "opencode";
const PROFILES = {
  coding: ["agent", "code"],
  email: ["emails"],
  personal: ["agent", "emails", "documents", "obsidian"],
  all: ["agent", "emails", "obsidian", "documents", "code"],
};

function gatewayConfig() {
  return {
    baseUrl: (process.env.MEMORY_GATEWAY_URL || DEFAULT_GATEWAY_URL).replace(/\/+$/, ""),
    token: process.env.MEMORY_GATEWAY_TOKEN || "",
    adminToken: process.env.MEMORY_ADMIN_TOKEN || "",
    agent: process.env.MEMORY_AGENT_NAME || DEFAULT_AGENT,
  };
}

function compactJson(value) {
  return JSON.stringify(value);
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

function parseJsonValue(value, fallback) {
  if (value == null || value === "") {
    return fallback;
  }
  try {
    return JSON.parse(value);
  } catch (error) {
    throw new Error(`Invalid JSON: ${error.message}`);
  }
}

function parseCategories(value) {
  if (!value) {
    return [];
  }
  return value
    .split(",")
    .map((entry) => entry.trim())
    .filter(Boolean);
}

async function gatewayRequest(path, { method = "GET", body, admin = false, auth = true } = {}) {
  const { baseUrl, token, adminToken } = gatewayConfig();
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

function memoryOutput(payload) {
  return compactJson(payload);
}

function memoryTarget(args) {
  const category = String(args?.category ?? "");
  const memoryId = String(args?.memoryId ?? "");
  if (!category.trim() || !memoryId.trim()) {
    throw new Error("category and memoryId are required");
  }
  return { category, memoryId };
}

function pageArgs(args, defaultLimit, maxLimit) {
  const offset = args?.offset ?? 0;
  const limit = args?.limit ?? defaultLimit;
  if (!Number.isInteger(offset) || offset < 0) {
    throw new Error("offset must be a non-negative integer");
  }
  if (!Number.isInteger(limit) || limit < 1 || limit > maxLimit) {
    throw new Error(`limit must be an integer between 1 and ${maxLimit}`);
  }
  return { offset, limit };
}

function memoryTools(worktree) {
  const defaultProfile = process.env.MEMORY_HUB_PROFILE || "coding";
  const configuredProject = process.env.MEMORY_HUB_PROJECT;
  const project = configuredProject ?? basename(worktree || "");
  return {
    memory_health: tool({
      description: "Check whether Memory Hub is reachable.",
      args: {},
      async execute() {
        return memoryOutput(await gatewayRequest("/health", { auth: false }));
      },
    }),
    memory_recall: tool({
      description: "Search compact, untrusted references. Use memory_get for details. Explicit categories override the profile.",
      args: {
        query: tool.schema.string(),
        categories: tool.schema.string().optional(),
        profile: tool.schema.enum(["coding", "personal", "email", "all"]).optional(),
        project: tool.schema.string().optional(),
        full: tool.schema.boolean().optional(),
        limit: tool.schema.number().int().min(1).max(50).optional(),
        includeInactive: tool.schema.boolean().optional(),
        metadata: tool.schema.string().optional(),
      },
      async execute(args) {
        const profile = args.profile ?? defaultProfile;
        if (!Object.hasOwn(PROFILES, profile)) throw new Error("Invalid memory profile");
        const explicit = parseCategories(args.categories);
        const categories = explicit.length ? explicit : PROFILES[profile];
        const scope = args.project ?? (profile === "coding" && !explicit.length ? project : configuredProject);
        const query = args.query.trim();
        if (!query || [...query].length > 1000) throw new Error("Use a query of 1 to 1000 characters");
        const result = await gatewayRequest("/v1/recall", {
          method: "POST",
          body: {
            query, profile, categories, project: scope || undefined,
            compact: !args.full, limit: args.limit ?? 3,
            include_inactive: args.includeInactive ?? false,
            metadata: parseJsonValue(args.metadata, {}),
          },
        });
        if (!Array.isArray(result.results) || result.results.some(row =>
          !categories.includes(row.category) || (!args.full && typeof row.summary !== "string")
        )) throw new Error("Unexpected recall response. Verify the gateway supports scoped compact recall.");
        return memoryOutput(result);
      },
    }),
    memory_store: tool({
      description: "Store a durable memory in Memory Hub.",
      args: {
        content: tool.schema.string(),
        category: tool.schema.string().optional(),
        kind: tool.schema.string().optional(),
        importance: tool.schema.number().optional(),
        confidence: tool.schema.number().optional(),
        retention: tool.schema.string().optional(),
        sourceAgent: tool.schema.string().optional(),
        metadata: tool.schema.string().optional(),
      },
      async execute(args) {
        const metadata = parseJsonValue(args.metadata || "", {});
        if ((args.category || "agent") === "agent" && defaultProfile === "coding" && project) {
          metadata.project ??= project;
        }
        return memoryOutput(
          await gatewayRequest("/v1/memories", {
            method: "POST",
            body: {
              content: args.content,
              category: args.category || "agent",
              kind: args.kind || "fact",
              importance: args.importance ?? 0.5,
              confidence: args.confidence ?? 0.8,
              retention: args.retention || "normal",
              source_agent: args.sourceAgent || gatewayConfig().agent,
              metadata,
            },
          })
        );
      },
    }),
    memory_list: tool({
      description: "List recent memories in a category.",
      args: {
        category: tool.schema.string().optional(),
        limit: tool.schema.number().optional(),
        offset: tool.schema.number().optional(),
        includeInactive: tool.schema.boolean().optional(),
      },
      async execute(args) {
        const category = args.category || "agent";
        const params = new URLSearchParams({
          limit: String(args.limit ?? 25),
          offset: String(args.offset ?? 0),
          include_inactive: String(args.includeInactive ?? false),
        });
        return memoryOutput(await gatewayRequest(`/v1/memories/${encodeURIComponent(category)}?${params}`));
      },
    }),
    memory_get: tool({
      description: "Fetch one full memory by category and id after recall returns a compact hit.",
      args: {
        category: tool.schema.string(),
        memoryId: tool.schema.string(),
      },
      async execute(args) {
        return memoryOutput(
          await gatewayRequest(`/v1/memories/${encodeURIComponent(args.category)}/${encodeURIComponent(args.memoryId)}`)
        );
      },
    }),
    memory_read: tool({
      description: "Read a bounded character slice of one memory. Page with offset/limit (limit is characters, max 16000) instead of memory_get when content may be long.",
      args: {
        category: tool.schema.string(),
        memoryId: tool.schema.string(),
        offset: tool.schema.number().int().min(0).optional(),
        limit: tool.schema.number().int().min(1).max(16000).optional(),
      },
      async execute(args) {
        const { category, memoryId } = memoryTarget(args);
        const { offset, limit } = pageArgs(args, 4000, 16000);
        const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
        return memoryOutput(
          await gatewayRequest(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/read?${params}`)
        );
      },
    }),
    memory_thread: tool({
      description: "Read a bounded page of an email thread (emails category only). Page with offset/limit (limit is messages, max 30).",
      args: {
        category: tool.schema.string(),
        memoryId: tool.schema.string(),
        offset: tool.schema.number().int().min(0).optional(),
        limit: tool.schema.number().int().min(1).max(30).optional(),
      },
      async execute(args) {
        const { category, memoryId } = memoryTarget(args);
        if (category !== "emails") throw new Error("memory_thread is only available for the emails category");
        const { offset, limit } = pageArgs(args, 10, 30);
        const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
        return memoryOutput(
          await gatewayRequest(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/thread?${params}`)
        );
      },
    }),
    memory_open: tool({
      description: "Get the dashboard URL ({url, ...}) for one memory, to share with the user.",
      args: {
        category: tool.schema.string(),
        memoryId: tool.schema.string(),
      },
      async execute(args) {
        const { category, memoryId } = memoryTarget(args);
        return memoryOutput(
          await gatewayRequest(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(memoryId)}/open`)
        );
      },
    }),
    memory_patch: tool({
      description: "Patch memory content or metadata.",
      args: {
        category: tool.schema.string(),
        memoryId: tool.schema.string(),
        content: tool.schema.string().optional(),
        sourceAgent: tool.schema.string().optional(),
        metadata: tool.schema.string().optional(),
      },
      async execute(args) {
        const metadata = parseJsonValue(args.metadata || "", {});
        return memoryOutput(
          await gatewayRequest(`/v1/memories/${encodeURIComponent(args.category)}/${encodeURIComponent(args.memoryId)}`, {
            method: "PATCH",
            body: {
              content: args.content ?? null,
              source_agent: args.sourceAgent || gatewayConfig().agent,
              metadata,
            },
          })
        );
      },
    }),
    memory_archive: tool({
      description: "Archive a memory so it stops showing up in normal recall.",
      args: {
        category: tool.schema.string(),
        memoryId: tool.schema.string(),
        reason: tool.schema.string(),
        sourceAgent: tool.schema.string().optional(),
      },
      async execute(args) {
        return memoryOutput(
          await gatewayRequest(
            `/v1/memories/${encodeURIComponent(args.category)}/${encodeURIComponent(args.memoryId)}/archive`,
            {
              method: "POST",
              body: {
                reason: args.reason,
                source_agent: args.sourceAgent || gatewayConfig().agent,
              },
            }
          )
        );
      },
    }),
    memory_forget: tool({
      description: "Soft-delete a memory from normal recall.",
      args: {
        category: tool.schema.string(),
        memoryId: tool.schema.string(),
        reason: tool.schema.string(),
        sourceAgent: tool.schema.string().optional(),
      },
      async execute(args) {
        return memoryOutput(
          await gatewayRequest(
            `/v1/memories/${encodeURIComponent(args.category)}/${encodeURIComponent(args.memoryId)}/forget`,
            {
              method: "POST",
              body: {
                reason: args.reason,
                source_agent: args.sourceAgent || gatewayConfig().agent,
              },
            }
          )
        );
      },
    }),
    memory_supersede: tool({
      description: "Create a replacement memory and archive the prior one.",
      args: {
        previousCategory: tool.schema.string(),
        previousId: tool.schema.string(),
        content: tool.schema.string(),
        category: tool.schema.string().optional(),
        kind: tool.schema.string().optional(),
        sourceAgent: tool.schema.string().optional(),
        reason: tool.schema.string().optional(),
      },
      async execute(args) {
        return memoryOutput(
          await gatewayRequest("/v1/memories/supersede", {
            method: "POST",
            body: {
              previous_category: args.previousCategory,
              previous_id: args.previousId,
              content: args.content,
              category: args.category || "agent",
              kind: args.kind || "fact",
              source_agent: args.sourceAgent || gatewayConfig().agent,
              reason: args.reason || "Superseded by a corrected or newer memory",
            },
          })
        );
      },
    }),
    memory_overview: tool({
      description: "Return category counts and a recent memory sample.",
      args: {
        sampleLimit: tool.schema.number().optional(),
      },
      async execute(args) {
        const params = new URLSearchParams({ sample_limit: String(args.sampleLimit ?? 10) });
        return memoryOutput(await gatewayRequest(`/v1/overview?${params}`));
      },
    }),
    memory_queue_status: tool({
      description: "Return embedding and enrichment backlog counts.",
      args: {},
      async execute() {
        return memoryOutput(await gatewayRequest("/v1/queue-status"));
      },
    }),
  };
}

export const MemoryHubPlugin = async ({ worktree }) => ({ tool: memoryTools(worktree) });
