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

test("memorex --help documents --explain on recall", async () => {
  const { stdout } = await execFileAsync(process.execPath, [cliPath, "--help"]);
  assert.match(stdout, /memorex recall .*--explain/);
  assert.match(stdout, /memorex supersede .*--meta key=value/);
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

