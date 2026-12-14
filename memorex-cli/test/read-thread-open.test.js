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
  const inactiveIds = new Set(["inactive-1", "a/b inactive?1"]);
  const server = http.createServer((req, res) => {
    requests.push({ method: req.method, url: req.url });
    const parsed = new URL(req.url, "http://127.0.0.1");
    const match = parsed.pathname.match(/^\/v1\/memories\/([^/]+)\/([^/]+)\/(read|thread|open)$/);
    const category = match ? decodeURIComponent(match[1]) : null;
    const id = match ? decodeURIComponent(match[2]) : null;
    const action = match ? match[3] : null;
    const includeInactive = parsed.searchParams.get("include_inactive") === "true";

    if ((action === "read" || action === "open") && inactiveIds.has(id) && !includeInactive) {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ detail: "Memory not found" }));
      return;
    }

    res.writeHead(200, { "Content-Type": "application/json" });
    if (action === "read") {
      res.end(JSON.stringify({ text: "slice", total_chars: 9000 }));
    } else if (action === "thread") {
      res.end(JSON.stringify({ messages: [{ id: "9" }], total: 12 }));
    } else if (action === "open") {
      res.end(JSON.stringify({ url: `https://dashboard.example/m/${encodeURIComponent(id)}`, category, id }));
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

test("memorex read and open forward include_inactive=true only with --inactive", async () => {
  const gateway = await startMockGateway();
  try {
    const run = (...args) =>
      execFileAsync(process.execPath, [cliPath, ...args, "--url", gateway.url, "--token", "test-token"]);

    await assert.rejects(run("read", "agent", "inactive-1"), /404 Memory not found/);
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/agent/inactive-1/read?offset=0&limit=4000");

    const readInactive = JSON.parse((await run("read", "agent", "inactive-1", "--inactive")).stdout);
    assert.equal(readInactive.text, "slice");
    assert.equal(
      gateway.requests.at(-1).url,
      "/v1/memories/agent/inactive-1/read?offset=0&limit=4000&include_inactive=true",
    );

    const readEncoded = JSON.parse(
      (await run("read", "emails", "a/b inactive?1", "--offset", "200", "--limit", "500", "--inactive")).stdout,
    );
    assert.equal(readEncoded.text, "slice");
    assert.equal(
      gateway.requests.at(-1).url,
      "/v1/memories/emails/a%2Fb%20inactive%3F1/read?offset=200&limit=500&include_inactive=true",
    );

    await assert.rejects(run("open", "agent", "inactive-1"), /404 Memory not found/);
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/agent/inactive-1/open");

    const openInactive = JSON.parse((await run("open", "agent", "inactive-1", "--inactive")).stdout);
    assert.equal(openInactive.id, "inactive-1");
    assert.equal(gateway.requests.at(-1).url, "/v1/memories/agent/inactive-1/open?include_inactive=true");

    const openEncoded = JSON.parse((await run("open", "emails", "a/b inactive?1", "--inactive")).stdout);
    assert.equal(openEncoded.id, "a/b inactive?1");
    assert.equal(
      gateway.requests.at(-1).url,
      "/v1/memories/emails/a%2Fb%20inactive%3F1/open?include_inactive=true",
    );
  } finally {
    await gateway.close();
  }
});

test("memorex --help documents read, thread, and open", async () => {
  const { stdout } = await execFileAsync(process.execPath, [cliPath, "--help"]);
  assert.match(stdout, /memorex read <category> <id>.*\[--inactive\]/);
  assert.match(stdout, /memorex thread <category> <id>/);
  assert.match(stdout, /memorex open <category> <id> \[--inactive\]/);
});
