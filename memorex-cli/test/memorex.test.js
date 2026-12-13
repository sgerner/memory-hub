import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import http from "node:http";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);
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
      const body = raw ? JSON.parse(raw) : undefined;
      requests.push({
        method: req.method,
        url: req.url,
        headers: req.headers,
        body,
      });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          results: [],
          searched_categories: body?.categories ?? [],
        }),
      );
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
      { key: "project", op: "in", value: ["alpha"] },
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

function startMockGateway() {
  const requests = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => {
      body += chunk;
    });
    req.on("end", () => {
      const parsed = body ? JSON.parse(body) : undefined;
      requests.push({ method: req.method, url: req.url, body: parsed });
      res.writeHead(200, { "Content-Type": "application/json" });
      if (parsed?.explain) {
        res.end(
          JSON.stringify({
            results: [
              {
                id: "1",
                category: "agent",
                document: "Authentication uses bearer tokens.",
                explanation: {
                  matched_via: "hybrid",
                  vector_score: 0.85,
                  text_score: 0.9,
                  recency_multiplier: 1.0,
                  hybrid_score: 0.864,
                  cross_encoder_score: null,
                  ranked_by: "hybrid",
                },
              },
            ],
            searched_categories: ["agent"],
            explanation: {
              reranker_applied: false,
              lexical_timed_out: false,
              budget_timed_out: false,
              cache_hit: false,
              latency_ms: 9.5,
            },
          }),
        );
      } else {
        res.end(
          JSON.stringify({
            results: [
              {
                id: "1",
                category: "agent",
                document: "Authentication uses bearer tokens.",
              },
            ],
            searched_categories: ["agent"],
          }),
        );
      }
    });
  });

  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      resolve({
        url: `http://127.0.0.1:${address.port}`,
        requests,
        close: () => new Promise((done) => server.close(done)),
      });
    });
  });
}

test("memorex recall --explain sends explain: true and prints explanation fields", async () => {
  const gateway = await startMockGateway();
  try {
    const { stdout } = await execFileAsync(process.execPath, [
      CLI_PATH,
      "recall",
      "authentication decisions",
      "--explain",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 1);
    assert.equal(gateway.requests[0].url, "/v1/recall");
    assert.equal(gateway.requests[0].body.query, "authentication decisions");
    assert.equal(gateway.requests[0].body.explain, true);

    const output = JSON.parse(stdout);
    assert.equal(output.explanation.latency_ms, 9.5);
    assert.equal(output.explanation.lexical_timed_out, false);
    assert.equal(output.results[0].explanation.matched_via, "hybrid");
    assert.equal(output.results[0].explanation.ranked_by, "hybrid");
  } finally {
    await gateway.close();
  }
});

test("memorex recall without --explain omits explain in request and output", async () => {
  const gateway = await startMockGateway();
  try {
    const { stdout } = await execFileAsync(process.execPath, [
      CLI_PATH,
      "recall",
      "authentication decisions",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 1);
    assert.equal("explain" in gateway.requests[0].body, false);

    const output = JSON.parse(stdout);
    assert.equal("explanation" in output, false);
    assert.equal("explanation" in output.results[0], false);
  } finally {
    await gateway.close();
  }
});

test("memorex --help documents --explain on recall", async () => {
  const { stdout } = await execFileAsync(process.execPath, [CLI_PATH, "--help"]);
  assert.match(stdout, /memorex recall .*--explain/);
});
