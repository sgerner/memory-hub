import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import http from "node:http";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CLI_PATH = path.resolve(__dirname, "../bin/memorex.js");

function runCli(args, env = {}) {
  return new Promise((resolve) => {
    execFile(
      process.execPath,
      [CLI_PATH, ...args],
      {
        env: {
          ...process.env,
          MEMOREX_URL: "",
          MEMOREX_TOKEN: "",
          ...env,
        },
      },
      (error, stdout, stderr) => {
        resolve({
          code: error ? error.code ?? 1 : 0,
          stdout,
          stderr,
        });
      },
    );
  });
}

async function withMockServer(fn) {
  const requests = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      requests.push({
        method: req.method,
        url: req.url,
        headers: req.headers,
        body: raw ? JSON.parse(raw) : undefined,
      });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, results: [] }));
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  try {
    await fn({ baseUrl, requests });
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

test("recall accumulates repeated --category flags into categories array", async () => {
  await withMockServer(async ({ baseUrl, requests }) => {
    const result = await runCli(
      ["recall", "deploy", "--category", "emails", "--category", "code"],
      { MEMOREX_URL: baseUrl, MEMOREX_TOKEN: "test-token" },
    );
    assert.equal(result.code, 0, result.stderr);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/v1/recall");
    assert.deepEqual(requests[0].body.categories, ["emails", "code"]);
  });
});

test("recall validates, normalizes, and preserves colons in --filter values", async () => {
  await withMockServer(async ({ baseUrl, requests }) => {
    const result = await runCli(
      [
        "recall",
        "deploy",
        "--category",
        "agent",
        "--filter",
        "project:IN:alpha",
        "--filter",
        "title:CONTAINS:release",
        "--filter",
        "url:=:https://example.com:8080/path",
        "--recency-decay",
        "7",
      ],
      { MEMOREX_URL: baseUrl, MEMOREX_TOKEN: "test-token" },
    );
    assert.equal(result.code, 0, result.stderr);
    assert.equal(requests.length, 1);
    assert.deepEqual(requests[0].body.categories, ["agent"]);
    assert.equal(requests[0].body.recency_decay, 7);
    assert.deepEqual(requests[0].body.filters, [
      { key: "project", op: "in", value: "alpha" },
      { key: "title", op: "contains", value: "release" },
      { key: "url", op: "=", value: "https://example.com:8080/path" },
    ]);
  });
});

test("recall exits 1 with usage hint on malformed --filter before sending HTTP request", async () => {
  await withMockServer(async ({ baseUrl, requests }) => {
    const result = await runCli(["recall", "deploy", "--filter", "bad"], {
      MEMOREX_URL: baseUrl,
      MEMOREX_TOKEN: "test-token",
    });
    assert.equal(result.code, 1);
    assert.equal(requests.length, 0);
    assert.match(result.stderr, /key:op:value/);
    assert.match(result.stderr, /contains/);
  });
});

test("recall exits 1 with usage hint on unsupported --filter operator", async () => {
  await withMockServer(async ({ baseUrl, requests }) => {
    const result = await runCli(
      ["recall", "deploy", "--filter", "project:INVALID_OP:alpha"],
      { MEMOREX_URL: baseUrl, MEMOREX_TOKEN: "test-token" },
    );
    assert.equal(result.code, 1);
    assert.equal(requests.length, 0);
    assert.match(result.stderr, /INVALID_OP/);
    assert.match(result.stderr, /key:op:value/);
    assert.match(result.stderr, /contains/);
  });
});

test("recall rejects --filter with empty key", async () => {
  await withMockServer(async ({ baseUrl, requests }) => {
    const result = await runCli(["recall", "deploy", "--filter", ":=:alpha"], {
      MEMOREX_URL: baseUrl,
      MEMOREX_TOKEN: "test-token",
    });
    assert.equal(result.code, 1);
    assert.equal(requests.length, 0);
    assert.match(result.stderr, /key:op:value/);
  });
});

test("store accepts a single --category and rejects duplicate --category flags", async () => {
  await withMockServer(async ({ baseUrl, requests }) => {
    const ok = await runCli(["store", "remember this", "--category", "agent"], {
      MEMOREX_URL: baseUrl,
      MEMOREX_TOKEN: "test-token",
    });
    assert.equal(ok.code, 0, ok.stderr);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/v1/memories");
    assert.equal(requests[0].body.category, "agent");

    const dup = await runCli(
      ["store", "remember this", "--category", "agent", "--category", "code"],
      { MEMOREX_URL: baseUrl, MEMOREX_TOKEN: "test-token" },
    );
    assert.equal(dup.code, 1);
    assert.equal(requests.length, 1);
    assert.match(dup.stderr, /--category/);
  });
});
