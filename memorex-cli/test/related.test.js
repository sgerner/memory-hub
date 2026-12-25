import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import http from "node:http";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);
const cliPath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../bin/memorex.js");

function startMockGateway() {
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push({ method: req.method, url: req.url, auth: req.headers.authorization });
    const parsed = new URL(req.url, "http://127.0.0.1");

    const relatedMatch = parsed.pathname.match(/^\/v1\/memories\/([^/]+)\/([^/]+)\/related$/);
    if (relatedMatch) {
      const category = decodeURIComponent(relatedMatch[1]);
      const id = decodeURIComponent(relatedMatch[2]);
      const limit = Number(parsed.searchParams.get("limit") ?? "20");
      const includeInactive = parsed.searchParams.get("include_inactive") === "true";
      res.writeHead(200, { "Content-Type": "application/json" });
      if (id === "empty") {
        res.end(
          JSON.stringify({
            requested: { category, id },
            related_to: [],
            referenced_by: [],
            limit,
            include_inactive: includeInactive,
            truncated: false,
          }),
        );
        return;
      }
      res.end(
        JSON.stringify({
          requested: { category, id },
          related_to: [
            {
              category: "code",
              id: "7",
              document: "OAuth token rotation helper",
              lifecycle_status: "active",
              recorded_at: "2026-12-01",
              provenance: "repo: sgerner/memory-hub",
              missing: false,
            },
            {
              category: "agent",
              id: "404",
              document: "",
              lifecycle_status: null,
              recorded_at: null,
              provenance: null,
              missing: true,
            },
          ],
          referenced_by: [
            {
              category: "agent",
              id: "55",
              document: "Follow-up ADR citing this decision",
              lifecycle_status: "archived",
              recorded_at: "2026-12-05",
              provenance: "decision · project: memory-hub",
            },
          ],
          limit,
          include_inactive: includeInactive,
          truncated: true,
        }),
      );
      return;
    }

    const readMatch = parsed.pathname.match(/^\/v1\/memories\/([^/]+)\/([^/]+)\/read$/);
    if (readMatch) {
      const category = decodeURIComponent(readMatch[1]);
      const id = decodeURIComponent(readMatch[2]);
      const includeRelated = parsed.searchParams.get("include_related") === "true";
      res.writeHead(200, { "Content-Type": "application/json" });
      if (includeRelated) {
        res.end(
          JSON.stringify({
            category,
            id,
            lifecycle_status: "active",
            offset: 0,
            total: 18,
            text: "Decision body text",
            next_offset: null,
            related_to: [
              {
                category: "code",
                id: "7",
                document: "OAuth token rotation helper",
                lifecycle_status: "active",
                recorded_at: "2026-12-01",
                missing: false,
              },
            ],
            referenced_by: [
              {
                category: "agent",
                id: "55",
                document: "Citing note",
                lifecycle_status: "active",
              },
            ],
            related_truncated: false,
          }),
        );
      } else {
        res.end(
          JSON.stringify({
            category,
            id,
            lifecycle_status: "active",
            offset: 0,
            total: 18,
            text: "Decision body text",
            next_offset: null,
            related_to: [
              { category: "code", id: "7" },
              { category: "agent", id: "12" },
            ],
          }),
        );
      }
      return;
    }

    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ detail: "Not found" }));
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      resolve({
        url: `http://127.0.0.1:${server.address().port}`,
        requests,
        close: () => new Promise((done) => server.close(done)),
      });
    });
  });
}

test("memorex related fetches gateway related endpoint with default and custom options", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [cliPath, ...args, "--url", gateway.url, "--token", "test-token"]);

    const defaultRes = JSON.parse((await run("related", "agent", "42")).stdout);
    assert.equal(defaultRes.related_to.length, 2);
    assert.equal(defaultRes.referenced_by.length, 1);
    assert.equal(defaultRes.truncated, true);
    assert.equal(gateway.requests.at(-1).method, "GET");
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/agent/42/related?limit=20");
    assert.equal(gateway.requests.at(-1).auth, "Bearer test-token");

    const customRes = JSON.parse(
      (await run("related", "agent", "42", "--limit", "10", "--inactive")).stdout,
    );
    assert.equal(customRes.limit, 10);
    assert.equal(customRes.include_inactive, true);
    assert.equal(
      gateway.requests.at(-1).url,
      "/v1/memories/agent/42/related?limit=10&include_inactive=true",
    );
  } finally {
    await gateway.close();
  }
});

test("memorex related validates category, id, and --limit before requesting", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [cliPath, ...args, "--url", gateway.url, "--token", "test-token"]);

    await assert.rejects(run("related"), /related requires category and id/);
    await assert.rejects(run("related", "agent"), /related requires category and id/);
    await assert.rejects(run("related", "INVALID", "42"), /invalid category/);
    await assert.rejects(run("related", "agent", "42", "--limit", "0"), /between 1 and 50/);
    await assert.rejects(run("related", "agent", "42", "--limit", "51"), /between 1 and 50/);
    await assert.rejects(run("related", "agent", "42", "--limit", "2.5"), /between 1 and 50/);
    await assert.rejects(run("related", "agent", "42", "--limit", "abc"), /--limit must be a number/);
    assert.equal(gateway.requests.length, 0);
  } finally {
    await gateway.close();
  }
});

test("memorex related --format text and memorex read --format text render readable link lines", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [cliPath, ...args, "--url", gateway.url, "--token", "test-token"]);

    const relatedText = (await run("related", "agent", "42", "--format", "text")).stdout.trim().split("\n");
    assert.deepEqual(relatedText, [
      "Related to:",
      "  [code/7] 2026-12-01 [active] OAuth token rotation helper repo: sgerner/memory-hub",
      "  [agent/404] [missing]",
      "Referenced by:",
      "  [agent/55] 2026-12-05 [archived] Follow-up ADR citing this decision decision · project: memory-hub",
      "[truncated]",
    ]);

    const emptyText = (await run("related", "agent", "empty", "--format", "text")).stdout.trim();
    assert.equal(emptyText, "No related memories");

    // memorex read --format text formats bare related_to links cleanly instead of raw JSON
    const readBareText = (await run("read", "agent", "42", "--format", "text")).stdout;
    assert.match(readBareText, /related_to:\n  \[code\/7\]\n  \[agent\/12\]/);
    assert.doesNotMatch(readBareText, /"category":/);

    // memorex read --related --format text forwards include_related=true and formats hydrated links
    const readHydratedText = (await run("read", "agent", "42", "--related", "--format", "text")).stdout;
    assert.equal(
      gateway.requests.at(-1).url,
      "/v1/memories/agent/42/read?offset=0&limit=4000&include_related=true",
    );
    assert.match(
      readHydratedText,
      /related_to:\n  \[code\/7\] 2026-12-01 \[active\] OAuth token rotation helper/,
    );
    assert.match(readHydratedText, /referenced_by:\n  \[agent\/55\] \[active\] Citing note/);
  } finally {
    await gateway.close();
  }
});

test("memorex --help documents related command", async () => {
  const { stdout } = await execFileAsync(process.execPath, [cliPath, "--help"]);
  assert.match(stdout, /memorex related <category> <id> \[--limit <number>\] \[--inactive\]/);
});
