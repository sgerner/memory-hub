import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

import {
  DEFAULT_CATEGORIES,
  EXPORT_PAGE_LIMIT,
  EXPORT_SCHEMA_VERSION,
  INTERNAL_METADATA_KEYS,
  exportMemories,
} from "../bin/memorex.js";

const execFileAsync = promisify(execFile);
const CLI_PATH = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../bin/memorex.js");

function createSyntheticGateway(fixtureByCategory, { pageSizeOverride } = {}) {
  const requests = [];
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    requests.push({
      method: req.method,
      pathname: url.pathname,
      params: Object.fromEntries(url.searchParams.entries()),
      auth: req.headers.authorization,
    });

    if (req.headers.authorization !== "Bearer test-token") {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ detail: "Unauthorized" }));
      return;
    }

    const match = url.pathname.match(/^\/v1\/memories\/([a-z0-9_]+)$/);
    if (!match) {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ detail: "Not found" }));
      return;
    }

    const category = match[1];
    const limit = Number(url.searchParams.get("limit") ?? 25);
    const offset = Number(url.searchParams.get("offset") ?? 0);
    const beforeIdParam = url.searchParams.get("before_id");
    const beforeId = beforeIdParam !== null ? Number(beforeIdParam) : null;
    const includeInactive = url.searchParams.get("include_inactive") === "true";

    if (beforeId !== null && offset !== 0) {
      res.writeHead(422, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ detail: "before_id cannot be combined with a non-zero offset" }));
      return;
    }

    let rows = [...(fixtureByCategory[category] ?? [])];
    if (!includeInactive) {
      rows = rows.filter((r) => [undefined, null, "", "active"].includes(r.metadata?.lifecycle_status));
    }
    if (beforeId !== null) {
      rows = rows.filter((r) => Number(r.id) < beforeId);
    }
    rows.sort((a, b) => Number(b.id) - Number(a.id));

    const effectiveLimit = pageSizeOverride ? Math.min(limit, pageSizeOverride) : limit;
    const window = beforeId !== null ? rows.slice(0, effectiveLimit + 1) : rows.slice(offset, offset + effectiveLimit + 1);
    const hasMore = window.length > effectiveLimit;
    const page = window.slice(0, effectiveLimit);
    const nextCursor = hasMore && page.length ? page[page.length - 1].id : null;

    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        memories: page.map((item) => ({ category, ...item })),
        category,
        limit,
        offset,
        before_id: beforeId,
        include_inactive: includeInactive,
        has_more: hasMore,
        next_cursor: nextCursor,
      }),
    );
  });

  return { server, requests };
}

async function withGateway(fixture, options, fn) {
  const { server, requests } = createSyntheticGateway(fixture, options);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  try {
    await fn({ baseUrl, requests });
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

const SYNTHETIC_FIXTURE = {
  agent: [
    {
      id: 10,
      document: "Active agent fact 10",
      metadata: {
        lifecycle_status: "active",
        memory_kind: "fact",
        embedding: [0.1, 0.2],
        embedding_status: "done",
        embedding_attempts: 1,
      },
    },
    {
      id: 9,
      document: "Archived agent note 9",
      metadata: { lifecycle_status: "archived", memory_kind: "episode" },
    },
    {
      id: 8,
      document: "Active agent fact 8",
      metadata: { memory_kind: "preference" },
    },
    {
      id: 7,
      document: "Forgotten agent note 7",
      metadata: { lifecycle_status: "forgotten" },
    },
    {
      id: 6,
      document: "Active agent fact 6",
      metadata: { lifecycle_status: "active", embedding_error: "none" },
    },
  ],
  emails: [
    { id: 2, document: "Email summary", metadata: { lifecycle_status: "active", subject: "Hello" } },
  ],
  obsidian: [
    { id: 3, document: "Obsidian note", metadata: { lifecycle_status: "active", path: "notes/a.md" } },
  ],
  documents: [
    { id: 4, document: "PDF excerpt", metadata: { lifecycle_status: "active" } },
  ],
  code: [
    { id: 5, document: "Code decision", metadata: { lifecycle_status: "active", repo: "memory-hub" } },
  ],
};

test("memorex export defaults to ndjson across all five categories using limit=250 and before_id", async () => {
  await withGateway(SYNTHETIC_FIXTURE, { pageSizeOverride: 2 }, async ({ baseUrl, requests }) => {
    const { stdout } = await execFileAsync(
      process.execPath,
      [CLI_PATH, "export", "--url", baseUrl, "--token", "test-token"],
    );

    const lines = stdout.trim().split("\n");
    const records = lines.map((line) => JSON.parse(line));

    // Active-only across all 5 categories: agent (10, 8, 6) + emails (2) + obsidian (3) + documents (4) + code (5)
    assert.equal(records.length, 7);
    assert.deepEqual(
      records.map((r) => [r.category, r.id]),
      [
        ["agent", 10],
        ["agent", 8],
        ["agent", 6],
        ["emails", 2],
        ["obsidian", 3],
        ["documents", 4],
        ["code", 5],
      ],
    );

    for (const record of records) {
      assert.equal(record.schema_version, EXPORT_SCHEMA_VERSION);
      assert.ok(typeof record.category === "string");
      assert.ok(record.id !== undefined);
      assert.ok(typeof record.document === "string");
      assert.ok(typeof record.metadata === "object" && record.metadata !== null);
      for (const forbidden of INTERNAL_METADATA_KEYS) {
        assert.equal(Object.hasOwn(record.metadata, forbidden), false);
      }
      assert.equal(Object.hasOwn(record, "embedding"), false);
    }

    // Verify all 5 categories were queried with limit=250 and include_inactive=false
    const queriedCategories = [...new Set(requests.map((r) => r.pathname.replace("/v1/memories/", "")))];
    assert.deepEqual(queriedCategories, DEFAULT_CATEGORIES);
    for (const req of requests) {
      assert.equal(req.params.limit, String(EXPORT_PAGE_LIMIT));
      assert.equal(req.params.include_inactive, "false");
    }

    // Verify second page of agent used before_id=8
    const agentRequests = requests.filter((r) => r.pathname === "/v1/memories/agent");
    assert.equal(agentRequests.length, 2);
    assert.equal(agentRequests[0].params.before_id, undefined);
    assert.equal(agentRequests[1].params.before_id, "8");
  });
});

test("memorex export supports json and markdown formats and --out file output", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "memorex-export-test-"));
  const jsonPath = path.join(tmpDir, "export.json");
  const mdPath = path.join(tmpDir, "export.md");

  try {
    await withGateway(SYNTHETIC_FIXTURE, {}, async ({ baseUrl }) => {
      await execFileAsync(process.execPath, [
        CLI_PATH,
        "export",
        "--category",
        "agent",
        "--format",
        "json",
        "--out",
        jsonPath,
        "--url",
        baseUrl,
        "--token",
        "test-token",
      ]);

      const parsed = JSON.parse(fs.readFileSync(jsonPath, "utf8"));
      assert.equal(parsed.length, 3);
      assert.deepEqual(parsed.map((r) => r.id), [10, 8, 6]);
      for (const record of parsed) {
        assert.equal(record.schema_version, EXPORT_SCHEMA_VERSION);
        for (const forbidden of INTERNAL_METADATA_KEYS) {
          assert.equal(Object.hasOwn(record.metadata, forbidden), false);
        }
      }

      const { stdout: mdStdout } = await execFileAsync(process.execPath, [
        CLI_PATH,
        "export",
        "--category",
        "agent",
        "--format",
        "markdown",
        "--url",
        baseUrl,
        "--token",
        "test-token",
      ]);

      assert.match(mdStdout, /^# Memory Export/m);
      assert.match(mdStdout, /^## agent/m);
      assert.match(mdStdout, /Active agent fact 10/);
      assert.doesNotMatch(mdStdout, /Archived agent note 9/);
      assert.doesNotMatch(mdStdout, /embedding_status/);

      await execFileAsync(process.execPath, [
        CLI_PATH,
        "export",
        "--category",
        "agent",
        "--format",
        "markdown",
        "--inactive",
        "--out",
        mdPath,
        "--url",
        baseUrl,
        "--token",
        "test-token",
      ]);

      const mdFile = fs.readFileSync(mdPath, "utf8");
      assert.match(mdFile, /Archived agent note 9/);
      assert.match(mdFile, /Forgotten agent note 7/);
    });
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("memorex export --inactive includes archived and forgotten memories", async () => {
  await withGateway(SYNTHETIC_FIXTURE, {}, async ({ baseUrl }) => {
    const { stdout } = await execFileAsync(process.execPath, [
      CLI_PATH,
      "export",
      "--category",
      "agent",
      "--format",
      "json",
      "--inactive",
      "--url",
      baseUrl,
      "--token",
      "test-token",
    ]);

    const records = JSON.parse(stdout);
    assert.deepEqual(records.map((r) => r.id), [10, 9, 8, 7, 6]);
  });
});

test("memorex list supports --before-id alongside --inactive", async () => {
  await withGateway(SYNTHETIC_FIXTURE, {}, async ({ baseUrl, requests }) => {
    const { stdout } = await execFileAsync(process.execPath, [
      CLI_PATH,
      "list",
      "agent",
      "--limit",
      "2",
      "--before-id",
      "10",
      "--url",
      baseUrl,
      "--token",
      "test-token",
    ]);

    const body = JSON.parse(stdout);
    assert.deepEqual(body.memories.map((m) => m.id), [8, 6]);
    assert.equal(body.has_more, false);
    assert.equal(requests[0].params.before_id, "10");
    assert.equal(requests[0].params.offset, undefined);
  });
});

test("exportMemories rejects unsupported --format values", async () => {
  await assert.rejects(
    () => exportMemories({ format: "xml" }, { url: "http://127.0.0.1:1", token: "t" }),
    /--format must be one of/,
  );
});
