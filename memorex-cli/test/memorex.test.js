import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import http from "node:http";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const cliPath = path.resolve(__dirname, "../bin/memorex.js");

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
      cliPath,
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
      cliPath,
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

test("memorex --help documents --explain and --filter-json on recall", async () => {
  const { stdout } = await execFileAsync(process.execPath, [cliPath, "--help"]);
  assert.match(stdout, /memorex recall .*--explain/);
  assert.match(stdout, /memorex recall .*--filter-json <json>/);
  assert.match(stdout, /--filter\s+.*string values only/i);
  assert.match(stdout, /memorex supersede .*--meta key=value/);
});

test("memorex recall --filter-json forwards native JSON numbers, booleans, null, and typed in arrays", async () => {
  const gateway = await startMockGateway();
  try {
    await execFileAsync(process.execPath, [
      cliPath,
      "recall",
      "release notes",
      "--filter-json",
      '[{"key":"version","op":">=","value":10},{"key":"archived_at","op":"=","value":null},{"key":"verified","op":"!=","value":false},{"key":"Tier","op":" IN ","value":[1,2,"gold"]}]',
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 1);
    assert.equal(gateway.requests[0].url, "/v1/recall");
    assert.deepEqual(gateway.requests[0].body.filters, [
      { key: "version", op: ">=", value: 10 },
      { key: "archived_at", op: "=", value: null },
      { key: "verified", op: "!=", value: false },
      { key: "tier", op: "in", value: [1, 2, "gold"] },
    ]);
  } finally {
    await gateway.close();
  }
});

test("memorex recall --filter-json wraps a single JSON object into a one-element filters array", async () => {
  const gateway = await startMockGateway();
  try {
    await execFileAsync(process.execPath, [
      cliPath,
      "recall",
      "release notes",
      "--filter-json",
      '{"key":"version","op":">=","value":10}',
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 1);
    assert.deepEqual(gateway.requests[0].body.filters, [
      { key: "version", op: ">=", value: 10 },
    ]);
  } finally {
    await gateway.close();
  }
});

test("memorex recall merges repeatable --filter and --filter-json in command order while keeping --filter string serialization", async () => {
  const gateway = await startMockGateway();
  try {
    await execFileAsync(process.execPath, [
      cliPath,
      "recall",
      "release notes",
      "--filter",
      "project:=:1.0",
      "--filter-json",
      '[{"key":"version","op":">=","value":10},{"key":"archived_at","op":"=","value":null}]',
      "--filter",
      "tag:=:null",
      "--filter-json",
      '{"key":"score","op":">","value":0.5}',
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 1);
    assert.deepEqual(gateway.requests[0].body.filters, [
      { key: "project", op: "=", value: "1.0" },
      { key: "version", op: ">=", value: 10 },
      { key: "archived_at", op: "=", value: null },
      { key: "tag", op: "=", value: "null" },
      { key: "score", op: ">", value: 0.5 },
    ]);
  } finally {
    await gateway.close();
  }
});

test("memorex recall --filter-json rejects malformed JSON and invalid filter payloads locally before calling gateway", async () => {
  const gateway = await startMockGateway();
  try {
    const invalidCases = [
      ["{not-json", /invalid --filter-json JSON/],
      ["null", /must be a JSON object or an array/],
      ['"version"', /must be a JSON object or an array/],
      ["123", /must be a JSON object or an array/],
      ["[null]", /must be objects/],
      ['{"key":"embedding","op":"=","value":"x"}', /invalid or disallowed filter key/],
      ['{"key":"document_tsv","op":"=","value":"x"}', /invalid or disallowed filter key/],
      ['{"key":"DOCUMENT_TSV","op":"=","value":"x"}', /invalid or disallowed filter key/],
      ['{"key":"id","op":"=","value":1}', /invalid or disallowed filter key/],
      ['{"key":"bad key","op":"=","value":1}', /invalid or disallowed filter key/],
      ['{"key":"version","op":"eq","value":10}', /unsupported filter operator/],
      ['{"key":"version","op":">="}', /must include a value/],
      ['{"key":"version","op":">=","value":null}', /requires a non-null scalar value/],
      ['{"key":"version","op":">","value":null}', /requires a non-null scalar value/],
      ['{"key":"version","op":"<","value":null}', /requires a non-null scalar value/],
      ['{"key":"version","op":"<=","value":null}', /requires a non-null scalar value/],
      ['{"key":"tag","op":"contains","value":null}', /requires a non-null scalar value/],
      ['{"key":"tag","op":"=","value":{"nested":1}}', /requires a scalar or null value/],
      ['{"key":"tag","op":"in","value":[]}', /requires a non-empty array/],
      ['{"key":"tag","op":"in","value":"a,b"}', /requires a non-empty array/],
      ['{"key":"tag","op":"in","value":[1,null]}', /non-null, non-empty scalars/],
      ['{"key":"tag","op":"in","value":[" "]}', /non-null, non-empty scalars/],
    ];

    for (const [payload, expectedError] of invalidCases) {
      await assert.rejects(
        execFileAsync(process.execPath, [
          cliPath,
          "recall",
          "release notes",
          "--filter-json",
          payload,
          "--url",
          gateway.url,
          "--token",
          "test-token",
        ]),
        (error) => {
          assert.notEqual(error.code, 0);
          assert.match(error.stderr, expectedError);
          return true;
        },
        `expected failure for payload: ${payload}`,
      );
    }

    for (const badFilter of ["document_tsv:=:foo", "DOCUMENT_TSV:=:foo"]) {
      await assert.rejects(
        execFileAsync(process.execPath, [
          cliPath,
          "recall",
          "release notes",
          "--filter",
          badFilter,
          "--url",
          gateway.url,
          "--token",
          "test-token",
        ]),
        (error) => {
          assert.notEqual(error.code, 0);
          assert.match(error.stderr, /invalid or disallowed filter key/);
          return true;
        },
        `expected failure for --filter: ${badFilter}`,
      );
    }

    assert.equal(gateway.requests.length, 0);
  } finally {
    await gateway.close();
  }
});

test("memorex supersede omits MEMORY_HUB_PROJECT by default and forwards explicit --meta", async () => {
  const gateway = await startMockGateway();
  try {
    await execFileAsync(
      process.execPath,
      [
        cliPath,
        "supersede",
        "agent",
        "12",
        "corrected repo-b fact",
        "--url",
        gateway.url,
        "--token",
        "test-token",
      ],
      { env: { ...process.env, MEMORY_HUB_PROJECT: "repo-a", MEMORY_HUB_PROFILE: "coding" } },
    );

    assert.equal(gateway.requests.length, 1);
    assert.equal(gateway.requests[0].url, "/v1/memories/supersede");
    assert.deepEqual(gateway.requests[0].body.metadata, {});

    await execFileAsync(
      process.execPath,
      [
        cliPath,
        "supersede",
        "documents",
        "15",
        "re-scoped fact",
        "--new-category",
        "agent",
        "--meta",
        "project=other-repo",
        "--meta",
        "topic=ops",
        "--url",
        gateway.url,
        "--token",
        "test-token",
      ],
      { env: { ...process.env, MEMORY_HUB_PROJECT: "repo-a", MEMORY_HUB_PROFILE: "coding" } },
    );

    assert.equal(gateway.requests.length, 2);
    assert.equal(gateway.requests[1].url, "/v1/memories/supersede");
    assert.deepEqual(gateway.requests[1].body.metadata, { project: "other-repo", topic: "ops" });
  } finally {
    await gateway.close();
  }
});

test("memorex recall compact output preserves degraded and embedding_fallback and omits them when healthy", async () => {
  let degradedMode = true;
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => {
      body += chunk;
    });
    req.on("end", () => {
      res.writeHead(200, { "Content-Type": "application/json" });
      if (degradedMode) {
        res.end(
          JSON.stringify({
            results: [{ id: "1", category: "agent", document: "Fallback hit." }],
            searched_categories: ["agent"],
            partial: true,
            degraded: true,
            embedding_fallback: true,
            failed_categories: ["emails"],
            timed_out_categories: ["code"],
          }),
        );
      } else {
        res.end(
          JSON.stringify({
            results: [{ id: "1", category: "agent", document: "Healthy hit." }],
            searched_categories: ["agent"],
          }),
        );
      }
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const url = `http://127.0.0.1:${server.address().port}`;
  try {
    const degradedOut = JSON.parse(
      (
        await execFileAsync(process.execPath, [
          cliPath,
          "recall",
          "auth",
          "--category",
          "agent",
          "--url",
          url,
          "--token",
          "test-token",
        ])
      ).stdout,
    );
    assert.equal(degradedOut.partial, true);
    assert.equal(degradedOut.degraded, true);
    assert.equal(degradedOut.embedding_fallback, true);
    assert.deepEqual(degradedOut.failed_categories, ["emails"]);
    assert.deepEqual(degradedOut.timed_out_categories, ["code"]);

    degradedMode = false;
    const healthyOut = JSON.parse(
      (
        await execFileAsync(process.execPath, [
          cliPath,
          "recall",
          "auth",
          "--category",
          "agent",
          "--url",
          url,
          "--token",
          "test-token",
        ])
      ).stdout,
    );
    assert.equal("partial" in healthyOut, false);
    assert.equal("degraded" in healthyOut, false);
    assert.equal("embedding_fallback" in healthyOut, false);
  } finally {
    await new Promise((done) => server.close(done));
  }
});

test("MCP plugin scripts keep compactRecall allowlist parity with memorex-cli", async () => {
  const { readFile } = await import("node:fs/promises");
  const extractAllowlist = (src) => {
    const match = src.match(/function compactRecall[\s\S]*?for \(const key of (\[[^\]]+\])\)/);
    assert.ok(match, "compactRecall allowlist not found");
    return JSON.parse(match[1]);
  };
  const cliAllowlist = extractAllowlist(await readFile(cliPath, "utf8"));
  const memoryHubPlugin = extractAllowlist(
    await readFile(path.resolve(__dirname, "../../plugins/memory-hub/scripts/memory-hub-mcp.mjs"), "utf8"),
  );
  const antigravityPlugin = extractAllowlist(
    await readFile(path.resolve(__dirname, "../../plugins/antigravity-memory-hub/scripts/memory-hub-mcp.mjs"), "utf8"),
  );
  assert.ok(cliAllowlist.includes("degraded"));
  assert.ok(cliAllowlist.includes("embedding_fallback"));
  assert.deepEqual(memoryHubPlugin, cliAllowlist);
  assert.deepEqual(antigravityPlugin, cliAllowlist);
});

test("memorex supersede forwards --related-to as related_to array and omits it when not set", async () => {
  const gateway = await startMockGateway();
  try {
    await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "agent",
      "mem-100",
      "Updated deployment checklist",
      "--related-to",
      "mem-4102,emails/e-99",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 1);
    assert.equal(gateway.requests[0].method, "POST");
    assert.equal(gateway.requests[0].url, "/v1/memories/supersede");
    assert.deepEqual(gateway.requests[0].body.related_to, ["mem-4102", "emails/e-99"]);

    await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "agent",
      "mem-100",
      "Updated deployment checklist without links",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 2);
    assert.equal("related_to" in gateway.requests[1].body, false);
  } finally {
    await gateway.close();
  }
});
