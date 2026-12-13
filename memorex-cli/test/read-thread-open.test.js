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
    requests.push({ method: req.method, url: req.url });
    res.writeHead(200, { "Content-Type": "application/json" });
    if (req.url.endsWith("/read") || req.url.includes("/read?")) {
      res.end(JSON.stringify({ text: "slice", total_chars: 9000 }));
    } else if (req.url.includes("/thread?")) {
      res.end(JSON.stringify({ messages: [{ id: "9" }], total: 12 }));
    } else if (req.url.endsWith("/open")) {
      res.end(JSON.stringify({ url: "https://dashboard.example/m/123", category: "agent", id: "123" }));
    } else {
      res.end(JSON.stringify({ ok: true }));
    }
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

test("memorex read/thread/open use bounded defaults and URL-encode category/id", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [cliPath, ...args, "--url", gateway.url, "--token", "test-token"]);
    const read = JSON.parse((await run("read", "agent", "123")).stdout);
    assert.equal(read.text, "slice");
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/agent/123/read?offset=0&limit=4000");

    await run("read", "emails", "a/b c?d", "--offset", "4000", "--limit", "16000");
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/emails/a%2Fb%20c%3Fd/read?offset=4000&limit=16000");

    const thread = JSON.parse((await run("thread", "emails", "9")).stdout);
    assert.equal(thread.total, 12);
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/emails/9/thread?offset=0&limit=10");

    await run("thread", "emails", "9", "--offset", "10", "--limit", "30");
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/emails/9/thread?offset=10&limit=30");

    const open = JSON.parse((await run("open", "agent", "123")).stdout);
    assert.equal(open.url, "https://dashboard.example/m/123");
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/agent/123/open");
    assert.ok(gateway.requests.every((request) => request.method === "GET"));
  } finally {
    await gateway.close();
  }
});

test("memorex read/thread reject invalid paging and non-email threads before requesting", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [cliPath, ...args, "--url", gateway.url, "--token", "test-token"]);
    await assert.rejects(run("read", "agent", "1", "--limit", "16001"), /between 1 and 16000/);
    await assert.rejects(run("read", "agent", "1", "--limit", "0"), /between 1 and 16000/);
    await assert.rejects(run("read", "agent", "1", "--offset", "-1"), /non-negative|between 0/);
    await assert.rejects(run("read", "agent", "1", "--offset", "1.5"), /integer/);
    await assert.rejects(run("thread", "agent", "1"), /emails category/);
    await assert.rejects(run("thread", "emails", "1", "--limit", "31"), /between 1 and 30/);
    await assert.rejects(run("read", "agent"), /requires category and id/);
    await assert.rejects(run("open", "agent"), /requires category and id/);
    assert.equal(gateway.requests.length, 0);
  } finally {
    await gateway.close();
  }
});

test("memorex --help documents read, thread, and open", async () => {
  const { stdout } = await execFileAsync(process.execPath, [cliPath, "--help"]);
  assert.match(stdout, /memorex read <category> <id>/);
  assert.match(stdout, /memorex thread <category> <id>/);
  assert.match(stdout, /memorex open <category> <id>/);
});
