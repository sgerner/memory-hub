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
    const match = parsed.pathname.match(/^\/v1\/memories\/([^/]+)\/([^/]+)\/history$/);
    if (!match) {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ detail: "Not found" }));
      return;
    }
    const category = decodeURIComponent(match[1]);
    const id = decodeURIComponent(match[2]);
    const maxHops = Number(parsed.searchParams.get("max_hops") ?? "20");
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        items: [
          { category, id, lifecycle_status: "archived", recorded_at: "2026-10-12", summary: "Old revision" },
          { category, id: `${id}_head`, lifecycle_status: "active", recorded_at: "2026-12-02", summary: "Active head" },
        ],
        requested: { category, id },
        requested_index: 0,
        head: { category, id: `${id}_head`, lifecycle_status: "active" },
        count: 2,
        max_hops: maxHops,
        truncated: false,
        broken_link: false,
      }),
    );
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

test("memorex history fetches gateway history with default and custom --max-hops", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [cliPath, ...args, "--url", gateway.url, "--token", "test-token"]);

    const defaultRes = JSON.parse((await run("history", "agent", "mem_auth_v1")).stdout);
    assert.equal(defaultRes.count, 2);
    assert.equal(defaultRes.requested_index, 0);
    assert.equal(defaultRes.head.id, "mem_auth_v1_head");
    assert.equal(defaultRes.max_hops, 20);
    assert.equal(defaultRes.truncated, false);
    assert.equal(defaultRes.broken_link, false);
    assert.equal(gateway.requests.at(-1).method, "GET");
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/agent/mem_auth_v1/history?max_hops=20");
    assert.equal(gateway.requests.at(-1).auth, "Bearer test-token");

    const customRes = JSON.parse((await run("history", "agent", "a/b c?d", "--max-hops", "10")).stdout);
    assert.equal(customRes.max_hops, 10);
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/agent/a%2Fb%20c%3Fd/history?max_hops=10");
  } finally {
    await gateway.close();
  }
});

test("memorex history validates category, id, and --max-hops before requesting", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [cliPath, ...args, "--url", gateway.url, "--token", "test-token"]);

    await assert.rejects(run("history"), /history requires category and id/);
    await assert.rejects(run("history", "agent"), /history requires category and id/);
    await assert.rejects(run("history", "INVALID", "123"), /invalid category/);
    await assert.rejects(run("history", "agent", "123", "--max-hops", "0"), /between 1 and 50/);
    await assert.rejects(run("history", "agent", "123", "--max-hops", "51"), /between 1 and 50/);
    await assert.rejects(run("history", "agent", "123", "--max-hops", "-5"), /between 1 and 50/);
    await assert.rejects(run("history", "agent", "123", "--max-hops", "2.5"), /between 1 and 50/);
    await assert.rejects(run("history", "agent", "123", "--max-hops", "abc"), /--max-hops must be a number/);
    assert.equal(gateway.requests.length, 0);
  } finally {
    await gateway.close();
  }
});

test("memorex --help documents history command", async () => {
  const { stdout } = await execFileAsync(process.execPath, [cliPath, "--help"]);
  assert.match(stdout, /memorex history <category> <id> \[--max-hops <number>\]/);
});
