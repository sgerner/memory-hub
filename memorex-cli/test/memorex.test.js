import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import http from "node:http";
import os from "node:os";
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
        const mockCategory = parsed?.categories?.[0] ?? "agent";
        res.end(
          JSON.stringify({
            results: [
              {
                id: "1",
                category: mockCategory,
                document: "Authentication uses bearer tokens.",
              },
            ],
            searched_categories: [mockCategory],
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

test("memorex --help documents --explain, --filter-json, --project on writes, and --json", async () => {
  const { stdout } = await execFileAsync(process.execPath, [cliPath, "--help"]);
  assert.match(stdout, /memorex recall .*--explain/);
  assert.match(stdout, /memorex recall .*--filter-json <json>/);
  assert.match(stdout, /--filter\s+.*string values only/i);
  assert.match(stdout, /memorex store .*--project <name>/);
  assert.match(stdout, /memorex supersede .*--project <name>/);
  assert.match(stdout, /memorex supersede .*--meta key=value/);
  assert.match(stdout, /Output:[\s\S]*--json\s+/);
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

    await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "agent",
      "mem-100",
      "Updated deployment checklist clearing links",
      "--related-to",
      "",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 3);
    assert.equal(gateway.requests[2].method, "POST");
    assert.equal(gateway.requests[2].url, "/v1/memories/supersede");
    assert.deepEqual(gateway.requests[2].body.related_to, []);
  } finally {
    await gateway.close();
  }
});

test("memorex patch and store parse --related-to empty, trimmed, and omitted values", async () => {
  const gateway = await startMockGateway();
  try {
    await execFileAsync(process.execPath, [
      cliPath,
      "patch",
      "agent",
      "mem-100",
      "--related-to",
      "",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 1);
    assert.equal(gateway.requests[0].method, "PATCH");
    assert.equal(gateway.requests[0].url, "/v1/memories/agent/mem-100");
    assert.deepEqual(gateway.requests[0].body.related_to, []);

    await execFileAsync(process.execPath, [
      cliPath,
      "patch",
      "agent",
      "mem-100",
      "--related-to",
      " mem-4102 , , emails/e-99 , ",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 2);
    assert.deepEqual(gateway.requests[1].body.related_to, ["mem-4102", "emails/e-99"]);

    await execFileAsync(process.execPath, [
      cliPath,
      "patch",
      "agent",
      "mem-100",
      "--content",
      "Updated body only",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 3);
    assert.equal("related_to" in gateway.requests[2].body, false);

    await execFileAsync(process.execPath, [
      cliPath,
      "store",
      "Note with trimmed links",
      "--related-to",
      " mem-1 , , emails/e-2 ",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 4);
    assert.equal(gateway.requests[3].method, "POST");
    assert.equal(gateway.requests[3].url, "/v1/memories");
    assert.deepEqual(gateway.requests[3].body.related_to, ["mem-1", "emails/e-2"]);

    await execFileAsync(process.execPath, [
      cliPath,
      "store",
      "Note without links",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 5);
    assert.equal("related_to" in gateway.requests[4].body, false);
  } finally {
    await gateway.close();
  }
});

test("memorex rejects unknown or unsupported flags across memory commands before calling gateway", async () => {
  const gateway = await startMockGateway();
  try {
    const invalidInvocations = [
      [["recall", "deploy", "--min_score", "0.8"], /recall does not support --min_score/],
      [["recall", "deploy", "--include-inactive", "rollback"], /recall does not support --include-inactive/],
      [["recall", "deploy", "--include-inactive"], /recall does not support --include-inactive/],
      [["context", "deploy", "--bogus", "1"], /context does not support --bogus/],
      [["recent", "--project", "demo", "--inactive"], /recent does not support --inactive/],
      [["list", "agent", "--full"], /list does not support --full/],
      [["get", "agent", "1", "--limit", "5"], /get does not support --limit/],
      [["read", "agent", "1", "--full"], /read does not support --full/],
      [["thread", "emails", "1", "--inactive"], /thread does not support --inactive/],
      [["open", "agent", "1", "--limit", "5"], /open does not support --limit/],
      [["history", "agent", "1", "--inactive"], /history does not support --inactive/],
      [["store", "note", "--unknown-flag", "val"], /store does not support --unknown-flag/],
      [["patch", "agent", "1", "--project", "target-app"], /patch does not support --project/],
      [["supersede", "agent", "1", "updated", "--category", "agent"], /supersede does not support --category/],
      [["archive", "agent", "1", "--reason", "done", "--project", "x"], /archive does not support --project/],
      [["forget", "agent", "1", "--reason", "done", "--full"], /forget does not support --full/],
      [["restore", "agent", "1", "--reason", "undo", "--limit", "1"], /restore does not support --limit/],
      [["overview", "--inactive"], /overview does not support --inactive/],
      [["health", "--limit", "1"], /health does not support --limit/],
      [["ready", "--limit", "1"], /ready does not support --limit/],
      [["queue", "--limit", "1"], /queue does not support --limit/],
    ];

    for (const [args, expectedError] of invalidInvocations) {
      await assert.rejects(
        execFileAsync(process.execPath, [
          cliPath,
          ...args,
          "--url",
          gateway.url,
          "--token",
          "test-token",
        ]),
        (error) => {
          assert.equal(error.code, 1);
          assert.match(error.stderr, expectedError);
          return true;
        },
        `expected rejection for: ${args.join(" ")}`,
      );
    }

    assert.equal(gateway.requests.length, 0);
  } finally {
    await gateway.close();
  }
});

test("memorex store and supersede support --project with precedence, validation, and conflict checks", async (t) => {
  const gateway = await startMockGateway();
  const repoDir = await mkdtemp(path.join(os.tmpdir(), "memorex-store-proj-"));
  t.after(async () => {
    await gateway.close();
    await rm(repoDir, { recursive: true, force: true });
  });
  await execFileAsync("git", ["init", "-q", repoDir]);

  const env = {
    ...process.env,
    MEMORY_HUB_PROJECT: "env-project",
    MEMORY_HUB_PROFILE: "coding",
  };
  const run = (args, extraEnv = env) =>
    execFileAsync(
      process.execPath,
      [cliPath, ...args, "--url", gateway.url, "--token", "test-token"],
      { cwd: repoDir, env: extraEnv },
    );

  // store --project overrides both MEMORY_HUB_PROJECT and Git repo inference.
  await run(["store", "note", "--project", "target-app"]);
  assert.equal(gateway.requests.at(-1).url, "/v1/memories");
  assert.equal(gateway.requests.at(-1).body.metadata.project, "target-app");

  // store --project overrides Git repo inference even when MEMORY_HUB_PROJECT is unset.
  const noProjectEnv = { ...env };
  delete noProjectEnv.MEMORY_HUB_PROJECT;
  await run(["store", "note", "--project", "  target-app  "], noProjectEnv);
  assert.equal(gateway.requests.at(-1).body.metadata.project, "target-app");

  // store --project matches identical --meta project=...
  await run(["store", "note", "--project", "target-app", "--meta", "project=target-app"]);
  assert.equal(gateway.requests.at(-1).body.metadata.project, "target-app");

  // supersede --project sends metadata.project.
  await run(["supersede", "agent", "1", "updated", "--project", "target-app"]);
  assert.equal(gateway.requests.at(-1).url, "/v1/memories/supersede");
  assert.deepEqual(gateway.requests.at(-1).body.metadata, { project: "target-app" });

  // supersede --project matches identical --meta project=...
  await run(["supersede", "agent", "1", "updated", "--project", "target-app", "--meta", "project=target-app", "--meta", "topic=ops"]);
  assert.deepEqual(gateway.requests.at(-1).body.metadata, { project: "target-app", topic: "ops" });

  const sentBeforeErrors = gateway.requests.length;

  const invalidCases = [
    [["store", "note", "--project", ""], /--project requires a nonblank name/],
    [["store", "note", "--project", "   "], /--project requires a nonblank name/],
    [["store", "note", "--project", "😀".repeat(201)], /at most 200 Unicode characters/],
    [["store", "note", "--project", "target-app", "--meta", "project=other-app"], /conflicts with --meta project/],
    [["supersede", "agent", "1", "updated", "--project", ""], /--project requires a nonblank name/],
    [["supersede", "agent", "1", "updated", "--project", "   "], /--project requires a nonblank name/],
    [["supersede", "agent", "1", "updated", "--project", "a".repeat(201)], /at most 200 Unicode characters/],
    [["supersede", "agent", "1", "updated", "--project", "target-app", "--meta", "project=other-app"], /conflicts with --meta project/],
  ];

  for (const [args, expectedError] of invalidCases) {
    await assert.rejects(
      run(args),
      (error) => {
        assert.equal(error.code, 1);
        assert.match(error.stderr, expectedError);
        return true;
      },
      `expected failure for: ${args.join(" ")}`,
    );
  }

  assert.equal(gateway.requests.length, sentBeforeErrors);
});

test("memorex --json outputs indented JSON matching --format json and rejects conflicting --format", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [
        cliPath,
        ...args,
        "--url",
        gateway.url,
        "--token",
        "test-token",
      ]);

    const { stdout: compactOut } = await run("recall", "deploy");
    const { stdout: jsonFlagOut } = await run("recall", "deploy", "--json");
    const { stdout: formatJsonOut } = await run("recall", "deploy", "--format", "json");
    const { stdout: bothSameOut } = await run("recall", "deploy", "--json", "--format", "json");

    assert.equal(compactOut.trim().includes("\n"), false);
    assert.equal(jsonFlagOut.trim().includes("\n"), true);
    assert.equal(jsonFlagOut, formatJsonOut);
    assert.equal(bothSameOut, formatJsonOut);

    const sentBeforeErrors = gateway.requests.length;

    for (const conflictArgs of [
      ["recall", "deploy", "--json", "--format", "text"],
      ["recall", "deploy", "--json", "--format", "compact"],
      ["recall", "deploy", "--format", "text", "--json"],
    ]) {
      await assert.rejects(
        run(...conflictArgs),
        (error) => {
          assert.equal(error.code, 1);
          assert.match(error.stderr, /--json conflicts with --format/);
          return true;
        },
      );
    }

    assert.equal(gateway.requests.length, sentBeforeErrors);
  } finally {
    await gateway.close();
  }
});

test("memorex batch validates subcommand flags before calling gateway and supports outer --json", async () => {
  const gateway = await startMockGateway();
  try {
    const env = {
      ...process.env,
      MEMOREX_URL: gateway.url,
      MEMOREX_TOKEN: "test-token",
    };
    const runBatch = (items, extraArgs = []) =>
      execFileAsync(
        process.execPath,
        [cliPath, "batch", "--input-json", JSON.stringify(items), ...extraArgs],
        { env },
      );

    await assert.rejects(
      runBatch([["recall", "deploy", "--min_score", "0.8"]]),
      (error) => {
        assert.equal(error.code, 1);
        assert.match(error.stderr, /recall does not support --min_score/);
        return true;
      },
    );

    await assert.rejects(
      runBatch([["recall", "deploy", "--include-inactive", "rollback"]]),
      (error) => {
        assert.equal(error.code, 1);
        assert.match(error.stderr, /recall does not support --include-inactive/);
        return true;
      },
    );

    await assert.rejects(
      runBatch([["recall", "deploy", "--json"]]),
      (error) => {
        assert.equal(error.code, 1);
        assert.match(error.stderr, /set format and agent profile on the batch command/);
        return true;
      },
    );

    await assert.rejects(
      runBatch([["health", "--max-tokens", "100"]]),
      (error) => {
        assert.equal(error.code, 1);
        assert.match(error.stderr, /--max-tokens is only available on memory reads/);
        return true;
      },
    );

    assert.equal(gateway.requests.length, 0);

    // Outer --json is accepted on batch and formats indented JSON.
    const { stdout } = await runBatch([["recall", "deploy"]], ["--json"]);
    assert.equal(stdout.trim().includes("\n"), true);
    const parsed = JSON.parse(stdout);
    assert.equal(parsed.count, 1);
    assert.equal(gateway.requests.length, 1);
  } finally {
    await gateway.close();
  }
});

test("memorex supersede forwards --retention, --importance, and --confidence and rejects non-numeric scores locally", async () => {
  const requests = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => {
      body += chunk;
    });
    req.on("end", () => {
      const parsed = body ? JSON.parse(body) : null;
      requests.push({ method: req.method, url: req.url, body: parsed });
      if (
        (parsed?.importance !== undefined && (parsed.importance < 0 || parsed.importance > 1)) ||
        (parsed?.confidence !== undefined && (parsed.confidence < 0 || parsed.confidence > 1)) ||
        (parsed?.retention !== undefined && !["ephemeral", "normal", "durable"].includes(parsed.retention))
      ) {
        res.writeHead(422, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ detail: "validation error" }));
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, id: 101 }));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const url = `http://127.0.0.1:${port}`;
  try {
    // Explicit retention, importance, and confidence are posted.
    const { stdout } = await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "agent",
      "42",
      "updated durable decision",
      "--retention",
      "durable",
      "--importance",
      "0.95",
      "--confidence",
      "0.9",
      "--url",
      url,
      "--token",
      "test-token",
    ]);
    assert.equal(JSON.parse(stdout).ok, true);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/v1/memories/supersede");
    assert.equal(requests[0].body.retention, "durable");
    assert.equal(requests[0].body.importance, 0.95);
    assert.equal(requests[0].body.confidence, 0.9);

    // Zero score values are preserved as numeric 0.
    await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "agent",
      "43",
      "zero scored",
      "--importance",
      "0",
      "--confidence",
      "0",
      "--url",
      url,
      "--token",
      "test-token",
    ]);
    assert.equal(requests.length, 2);
    assert.equal(requests[1].body.importance, 0);
    assert.equal(requests[1].body.confidence, 0);

    // Omitting the flags leaves them undefined so gateway defaults apply.
    await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "agent",
      "44",
      "default supersede",
      "--url",
      url,
      "--token",
      "test-token",
    ]);
    assert.equal(requests.length, 3);
    assert.equal("importance" in requests[2].body, false);
    assert.equal("confidence" in requests[2].body, false);
    assert.equal("retention" in requests[2].body, false);

    // Non-numeric --importance and --confidence fail locally without sending an HTTP request.
    for (const [flag, badValue] of [["--importance", "not-a-number"], ["--confidence", "high"]]) {
      await assert.rejects(
        execFileAsync(process.execPath, [
          cliPath,
          "supersede",
          "agent",
          "45",
          "bad score",
          flag,
          badValue,
          "--url",
          url,
          "--token",
          "test-token",
        ]),
        (error) => {
          assert.equal(error.code, 1);
          assert.match(error.stderr, new RegExp(`${flag} must be a number`));
          return true;
        },
      );
    }
    assert.equal(requests.length, 3);

    // Out-of-range scores fail locally, like store.
    await assert.rejects(
      execFileAsync(process.execPath, [
        cliPath, "supersede", "agent", "46", "out of range", "--importance", "1.5",
        "--url", url, "--token", "test-token",
      ]),
      /--importance must be between 0 and 1/,
    );
    assert.equal(requests.length, 3);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test("MCP plugin scripts keep boundedLifecycleStatus parity with memorex-cli", async () => {
  const { readFile } = await import("node:fs/promises");
  const extractHelper = (src) => {
    const match = src.match(/function boundedLifecycleStatus\(value\) \{[\s\S]*?\n\}/);
    assert.ok(match, "boundedLifecycleStatus helper not found");
    return match[0];
  };
  const cliHelper = extractHelper(await readFile(cliPath, "utf8"));
  const memoryHubHelper = extractHelper(
    await readFile(path.resolve(__dirname, "../../plugins/memory-hub/scripts/memory-hub-mcp.mjs"), "utf8"),
  );
  const antigravityHelper = extractHelper(
    await readFile(path.resolve(__dirname, "../../plugins/antigravity-memory-hub/scripts/memory-hub-mcp.mjs"), "utf8"),
  );
  assert.equal(memoryHubHelper, cliHelper);
  assert.equal(antigravityHelper, cliHelper);
});

test("memorex list forwards --status and --project and rejects unknown flags cleanly", async () => {
  const gateway = await startMockGateway();
  try {
    await execFileAsync(process.execPath, [
      cliPath,
      "list",
      "agent",
      "--status",
      "archived",
      "--project",
      "demo-app",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);
    assert.equal(gateway.requests.length, 1);
    assert.equal(gateway.requests[0].method, "GET");
    assert.equal(
      gateway.requests[0].url,
      "/v1/memories/agent?limit=25&offset=0&include_inactive=false&lifecycle_status=archived&project=demo-app",
    );

    // Omitting --status and --project preserves default query parameters
    await execFileAsync(process.execPath, [
      cliPath,
      "list",
      "agent",
      "--limit",
      "10",
      "--offset",
      "5",
      "--inactive",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);
    assert.equal(gateway.requests.length, 2);
    assert.equal(
      gateway.requests[1].url,
      "/v1/memories/agent?limit=10&offset=5&include_inactive=true",
    );

    // Unknown flags fail locally without calling gateway
    await assert.rejects(
      execFileAsync(process.execPath, [
        cliPath,
        "list",
        "agent",
        "--unknown-flag",
        "value",
        "--url",
        gateway.url,
        "--token",
        "test-token",
      ]),
      (error) => {
        assert.equal(error.code, 1);
        assert.match(error.stderr, /list does not support --unknown-flag/);
        return true;
      },
    );
    assert.equal(gateway.requests.length, 2);

    // --help documents --status and --project on memorex list
    const { stdout } = await execFileAsync(process.execPath, [cliPath, "--help"]);
    assert.match(stdout, /memorex list .*--status <state>.*--project <name>/);
  } finally {
    await gateway.close();
  }
});

test("memorex recall and context skip inferred Git project when project metadata or filters are set", async (t) => {
  const gateway = await startMockGateway();
  const repoDir = await mkdtemp(path.join(os.tmpdir(), "memorex-recall-proj-"));
  t.after(async () => {
    await gateway.close();
    await rm(repoDir, { recursive: true, force: true });
  });
  await execFileAsync("git", ["init", "-q", repoDir]);
  const inferredName = path.basename(repoDir);

  const baseEnv = { ...process.env, MEMORY_HUB_PROFILE: "coding" };
  delete baseEnv.MEMORY_HUB_PROJECT;

  const run = (args, extraEnv = baseEnv) =>
    execFileAsync(
      process.execPath,
      [cliPath, ...args, "--url", gateway.url, "--token", "test-token"],
      { cwd: repoDir, env: extraEnv },
    );

  for (const command of ["recall", "context"]) {
    // Unfiltered in-repo call still infers and sends the Git project.
    await run([command, "deploy"]);
    assert.equal(gateway.requests.at(-1).body.project, inferredName);

    // Non-project metadata/filters still infer and send the Git project.
    await run([command, "deploy", "--meta", "topic=ops", "--filter", "tag:=:prod"]);
    assert.equal(gateway.requests.at(-1).body.project, inferredName);

    // --meta project=... and mixed-case --meta Project=... omit top-level inferred project.
    await run([command, "deploy", "--meta", "project=other-repo"]);
    assert.equal("project" in gateway.requests.at(-1).body, false);
    assert.deepEqual(gateway.requests.at(-1).body.metadata, { project: "other-repo" });

    await run([command, "deploy", "--meta", "Project=other-repo"]);
    assert.equal("project" in gateway.requests.at(-1).body, false);
    assert.deepEqual(gateway.requests.at(-1).body.metadata, { Project: "other-repo" });

    // --filter project:=:... and mixed-case --filter Project:=:... omit top-level inferred project.
    await run([command, "deploy", "--filter", "project:=:other-repo"]);
    assert.equal("project" in gateway.requests.at(-1).body, false);
    assert.deepEqual(gateway.requests.at(-1).body.filters, [
      { key: "project", op: "=", value: "other-repo" },
    ]);

    await run([command, "deploy", "--filter", "Project:=:other-repo"]);
    assert.equal("project" in gateway.requests.at(-1).body, false);
    assert.deepEqual(gateway.requests.at(-1).body.filters, [
      { key: "project", op: "=", value: "other-repo" },
    ]);

    // --filter-json with "in" over multiple projects (including mixed-case key) omits inferred project.
    await run([
      command,
      "deploy",
      "--filter-json",
      '[{"key":"Project","op":"in","value":["other-repo","third-repo"]}]',
    ]);
    assert.equal("project" in gateway.requests.at(-1).body, false);
    assert.deepEqual(gateway.requests.at(-1).body.filters, [
      { key: "project", op: "in", value: ["other-repo", "third-repo"] },
    ]);

    // All four project filter keys (including mixed case) omit inferred project.
    for (const [metaKey, filterKey] of [
      ["repo", "repo"],
      ["Repository", "Repository"],
      ["Enrichment_Project", "Enrichment_Project"],
    ]) {
      await run([command, "deploy", "--meta", `${metaKey}=other-repo`]);
      assert.equal("project" in gateway.requests.at(-1).body, false, `${command} --meta ${metaKey}`);

      await run([command, "deploy", "--filter", `${filterKey}:=:other-repo`]);
      assert.equal("project" in gateway.requests.at(-1).body, false, `${command} --filter ${filterKey}`);

      await run([
        command,
        "deploy",
        "--filter-json",
        JSON.stringify([{ key: filterKey, op: "=", value: "other-repo" }]),
      ]);
      assert.equal("project" in gateway.requests.at(-1).body, false, `${command} --filter-json ${filterKey}`);
    }

    // Explicit --project still sends top-level project even when --meta, --filter, --profile, or --category bypasses default scope.
    await run([command, "deploy", "--project", "forced-repo", "--meta", "project=other-repo"]);
    assert.equal(gateway.requests.at(-1).body.project, "forced-repo");

    await run([command, "deploy", "--project", "forced-repo", "--filter", "repo:=:other-repo"]);
    assert.equal(gateway.requests.at(-1).body.project, "forced-repo");

    await run([command, "deploy", "--project", "forced-repo", "--profile", "email"]);
    assert.equal(gateway.requests.at(-1).body.project, "forced-repo");

    await run([command, "deploy", "--project", "forced-repo", "--category", "emails"]);
    assert.equal(gateway.requests.at(-1).body.project, "forced-repo");

    // Configured MEMORY_HUB_PROJECT is used on unfiltered coding calls, but omitted on non-coding profiles,
    // explicit categories, and any of the four project filter keys.
    const configuredEnv = { ...baseEnv, MEMORY_HUB_PROJECT: "env-repo" };
    await run([command, "deploy"], configuredEnv);
    assert.equal(gateway.requests.at(-1).body.project, "env-repo");

    for (const profile of ["personal", "email", "all"]) {
      await run([command, "deploy", "--profile", profile], configuredEnv);
      assert.equal("project" in gateway.requests.at(-1).body, false, `${command} --profile ${profile} with MEMORY_HUB_PROJECT`);
    }

    await run([command, "deploy", "--category", "emails"], configuredEnv);
    assert.equal("project" in gateway.requests.at(-1).body, false, `${command} --category emails with MEMORY_HUB_PROJECT`);

    for (const key of ["project", "repo", "repository", "enrichment_project"]) {
      await run([command, "deploy", "--meta", `${key}=other-repo`], configuredEnv);
      assert.equal("project" in gateway.requests.at(-1).body, false, `${command} --meta ${key} with MEMORY_HUB_PROJECT`);

      await run([command, "deploy", "--filter", `${key}:=:other-repo`], configuredEnv);
      assert.equal("project" in gateway.requests.at(-1).body, false, `${command} --filter ${key} with MEMORY_HUB_PROJECT`);
    }

    // Explicit --project still overrides configured MEMORY_HUB_PROJECT on bypassed calls.
    await run([command, "deploy", "--project", "forced-repo", "--profile", "personal"], configuredEnv);
    assert.equal(gateway.requests.at(-1).body.project, "forced-repo");
  }
});

test("memorex supersede omits category by default and forwards --new-category override", async () => {
  const gateway = await startMockGateway();
  try {
    await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "work",
      "12",
      "updated work memory",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 1);
    assert.equal(gateway.requests[0].url, "/v1/memories/supersede");
    assert.equal(gateway.requests[0].body.previous_category, "work");
    assert.equal("category" in gateway.requests[0].body, false);

    await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "work",
      "12",
      "reclassified memory",
      "--new-category",
      "notes",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);

    assert.equal(gateway.requests.length, 2);
    assert.equal(gateway.requests[1].body.previous_category, "work");
    assert.equal(gateway.requests[1].body.category, "notes");
  } finally {
    await gateway.close();
  }
});

test("memorex supersede omits blank --new-category values and forwards trimmed or invalid non-blank overrides", async () => {
  const gateway = await startMockGateway();
  try {
    // Omitted, empty, and whitespace-only --new-category omit payload.category.
    const omittedCases = [
      [],
      ["--new-category", ""],
      ["--new-category", "   \t "],
    ];
    for (const extraArgs of omittedCases) {
      await execFileAsync(process.execPath, [
        cliPath,
        "supersede",
        "work",
        "12",
        "updated work memory",
        ...extraArgs,
        "--url",
        gateway.url,
        "--token",
        "test-token",
      ]);
      const req = gateway.requests.at(-1);
      assert.equal(req.url, "/v1/memories/supersede");
      assert.equal(req.body.previous_category, "work");
      assert.equal("category" in req.body, false, `category should be omitted for ${JSON.stringify(extraArgs)}`);
    }

    // Valid overrides (including surrounded by whitespace) are trimmed and forwarded.
    for (const raw of ["notes", "  notes  "]) {
      await execFileAsync(process.execPath, [
        cliPath,
        "supersede",
        "work",
        "12",
        "reclassified memory",
        "--new-category",
        raw,
        "--url",
        gateway.url,
        "--token",
        "test-token",
      ]);
      assert.equal(gateway.requests.at(-1).body.category, "notes");
    }

    // Invalid non-blank --new-category is forwarded to the gateway (not silently dropped).
    await execFileAsync(process.execPath, [
      cliPath,
      "supersede",
      "work",
      "12",
      "invalid category memory",
      "--new-category",
      "INVALID!",
      "--url",
      gateway.url,
      "--token",
      "test-token",
    ]);
    assert.equal(gateway.requests.at(-1).body.category, "INVALID!");
  } finally {
    await gateway.close();
  }
});

test("memorex store skips default project injection when --meta supplies a project alias key", async (t) => {
  const gateway = await startMockGateway();
  const repoDir = await mkdtemp(path.join(os.tmpdir(), "memorex-store-alias-"));
  t.after(async () => {
    await gateway.close();
    await rm(repoDir, { recursive: true, force: true });
  });
  await execFileAsync("git", ["init", "-q", repoDir]);

  const envWithProject = {
    ...process.env,
    MEMORY_HUB_PROFILE: "coding",
    MEMORY_HUB_PROJECT: "repo-a",
  };
  const envWithoutProject = {
    ...process.env,
    MEMORY_HUB_PROFILE: "coding",
  };
  delete envWithoutProject.MEMORY_HUB_PROJECT;

  const run = (args, env = envWithProject) =>
    execFileAsync(
      process.execPath,
      [cliPath, ...args, "--url", gateway.url, "--token", "test-token"],
      { cwd: repoDir, env },
    );

  // Default unscoped store and non-project --meta inject MEMORY_HUB_PROJECT for category="agent".
  await run(["store", "Workspace rule."]);
  assert.equal(gateway.requests.at(-1).body.metadata.project, "repo-a");

  await run(["store", "Workspace rule with topic.", "--meta", "topic=infra"]);
  assert.deepEqual(gateway.requests.at(-1).body.metadata, { topic: "infra", project: "repo-a" });

  // Explicit repo, repository, enrichment_project, and mixed-case/padded keys suppress default project injection.
  const aliasCases = [
    ["repo=repo-b", { repo: "repo-b" }],
    ["repository=org/repo-b", { repository: "org/repo-b" }],
    ["enrichment_project=repo-b", { enrichment_project: "repo-b" }],
    ["Repo=repo-b", { Repo: "repo-b" }],
    ["  Repository  =org/repo-b", { "  Repository  ": "org/repo-b" }],
    ["ENRICHMENT_PROJECT=repo-b", { ENRICHMENT_PROJECT: "repo-b" }],
    ["Project=repo-b", { Project: "repo-b" }],
  ];
  for (const [metaArg, expectedMeta] of aliasCases) {
    await run(["store", "Cross-repo rule.", "--meta", metaArg], envWithProject);
    const sentMeta = gateway.requests.at(-1).body.metadata;
    assert.deepEqual(sentMeta, expectedMeta);
    assert.equal("project" in sentMeta, false, `metadata.project should not be injected for --meta ${metaArg}`);

    // Also suppresses Git inferred project when MEMORY_HUB_PROJECT is unset.
    await run(["store", "Cross-repo rule inferred.", "--meta", metaArg], envWithoutProject);
    const sentInferredMeta = gateway.requests.at(-1).body.metadata;
    assert.deepEqual(sentInferredMeta, expectedMeta);
    assert.equal("project" in sentInferredMeta, false, `inferred project should not be injected for --meta ${metaArg}`);
  }

  // Explicit --project still sets metadata.project even when --meta supplies an alias key.
  await run(["store", "Forced project rule.", "--project", "forced-app", "--meta", "repo=repo-b"]);
  assert.deepEqual(gateway.requests.at(-1).body.metadata, { repo: "repo-b", project: "forced-app" });

  // Conflicting --project and --meta project is still rejected.
  await assert.rejects(
    run(["store", "Conflicting rule.", "--project", "forced-app", "--meta", "project=repo-b"]),
    (error) => {
      assert.equal(error.code, 1);
      assert.match(error.stderr, /conflicts with --meta project/);
      return true;
    },
  );
});

test("memorex store supports --check-similar and --dry-run and documents them in --help", async () => {
  const { stdout: helpOut } = await execFileAsync(process.execPath, [cliPath, "--help"]);
  assert.match(helpOut, /memorex store .*--check-similar/);
  assert.match(helpOut, /memorex store .*--dry-run/);

  const gateway = await startMockGateway();
  try {
    const run = (args) =>
      execFileAsync(process.execPath, [
        cliPath,
        ...args,
        "--url",
        gateway.url,
        "--token",
        "test-token",
      ]);

    // Default store omits both flags.
    await run(["store", "Default note without conflict check."]);
    const defaultReq = gateway.requests.at(-1);
    assert.equal(defaultReq.method, "POST");
    assert.equal(defaultReq.url, "/v1/memories");
    assert.equal("check_similar" in defaultReq.body, false);
    assert.equal("dry_run" in defaultReq.body, false);

    // --check-similar forwards check_similar: true.
    await run(["store", "Updated preference.", "--check-similar"]);
    const checkReq = gateway.requests.at(-1);
    assert.equal(checkReq.body.check_similar, true);
    assert.equal("dry_run" in checkReq.body, false);

    // --dry-run forwards dry_run: true.
    await run(["store", "Preview changed decision.", "--dry-run"]);
    const dryReq = gateway.requests.at(-1);
    assert.equal(dryReq.url, "/v1/memories/preview");
    assert.equal(dryReq.body.dry_run, true);
    assert.equal("check_similar" in dryReq.body, false);

    // Both flags can be passed together.
    await run(["store", "Preview with both flags.", "--check-similar", "--dry-run"]);
    const bothReq = gateway.requests.at(-1);
    assert.equal(bothReq.url, "/v1/memories/preview");
    assert.equal(bothReq.body.check_similar, true);
    assert.equal(bothReq.body.dry_run, true);
  } finally {
    await gateway.close();
  }
});

test("memorex forget supports --archive-derived-syntheses and prints derived synthesis warnings in text mode", async (t) => {
  const requests = [];
  let nextResponse = {
    category: "agent",
    id: "42",
    status: "forgotten",
    success: true,
    derived_syntheses: [
      {
        category: "agent",
        id: "99",
        document: "Weekly synthesis referencing note 42.",
        lifecycle_status: "active",
      },
    ],
    derived_syntheses_truncated: false,
  };
  const server = http.createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    requests.push({
      method: req.method,
      url: req.url,
      body: raw ? JSON.parse(raw) : null,
    });
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(nextResponse));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const gatewayUrl = `http://127.0.0.1:${server.address().port}`;
  const run = (args) =>
    execFileAsync(process.execPath, [
      cliPath,
      ...args,
      "--url",
      gatewayUrl,
      "--token",
      "test-token",
    ]);

  // Default forget omits archive_derived_syntheses and warns in text mode.
  const defaultOut = await run(["forget", "agent", "42", "--reason", "Stale note", "--format", "text"]);
  assert.equal(requests.at(-1).url, "/v1/memories/agent/42/forget");
  assert.equal("archive_derived_syntheses" in requests.at(-1).body, false);
  assert.match(defaultOut.stdout, /Forgotten \[agent\/42\]/);
  assert.match(defaultOut.stdout, /Warning: 1 active derived synthesis still references this note:/);
  assert.match(defaultOut.stdout, /\[agent\/99\].*Weekly synthesis referencing note 42\./);

  // --archive-derived-syntheses forwards archive_derived_syntheses: true.
  nextResponse = {
    category: "agent",
    id: "42",
    status: "forgotten",
    success: true,
    derived_syntheses: [{ category: "agent", id: "99", document: "Synthesis", lifecycle_status: "active" }],
    derived_syntheses_truncated: false,
    archived_derived_syntheses: [{ category: "agent", id: "99", document: "Synthesis", lifecycle_status: "archived" }],
    failed_derived_syntheses: [],
  };
  const archiveOut = await run([
    "forget",
    "agent",
    "42",
    "--reason",
    "Sensitive note",
    "--archive-derived-syntheses",
    "--format",
    "text",
  ]);
  assert.equal(requests.at(-1).body.archive_derived_syntheses, true);
  assert.match(archiveOut.stdout, /Archived 1 derived synthesis:/);
  assert.match(archiveOut.stdout, /\[agent\/99\].*\[archived\]/);

  // archive and restore reject --archive-derived-syntheses.
  for (const cmd of ["archive", "restore"]) {
    await assert.rejects(
      run([cmd, "agent", "42", "--reason", "Check", "--archive-derived-syntheses"]),
      (error) => {
        assert.equal(error.code, 1);
        assert.match(error.stderr, new RegExp(`${cmd} does not support --archive-derived-syntheses`));
        return true;
      },
    );
  }
});


