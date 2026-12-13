import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

const run = promisify(execFile);
const cli = fileURLToPath(new URL("bin/memorex.js", import.meta.url));

async function fixture(t) {
  const calls = [];
  const server = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    calls.push(body);
    const category = body.query === "wrong" ? "emails" : body.categories?.[0];
    if (body.query === "canary") {
      const results = ["emails", "code", "agent"].filter(c => body.categories.includes(c))
        .map((category, id) => ({ category, id, summary: category + "-canary" }));
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ results, searched_categories: body.categories }));
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({
      results: [{ category, id: 1, document: "raw".repeat(4000), metadata: { summary: "useful" } }],
      partial: true, failed_categories: ["code"]
    }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const url = "http://127.0.0.1:" + server.address().port;
  const env = { PATH: process.env.PATH, MEMORY_HUB_PROJECT: "demo",
    MEMORY_GATEWAY_URL: url, MEMORY_GATEWAY_TOKEN: "test", MEMOREX_URL: url, MEMOREX_TOKEN: "test" };
  return { calls, env };
}

test("CLI uses compact, project-scoped recall and explicit full output", async t => {
  const { calls, env } = await fixture(t);
  const command = (...args) => run(process.execPath, [cli, ...args], { env });
  const { stdout } = await command("recall", "previous", "policy");
  assert.equal(calls[0].query, "previous policy");
  assert.equal(calls[0].project, "demo");
  assert.deepEqual(calls[0].categories, ["agent", "code"]);
  assert.equal(calls[0].limit, 3);
  assert.equal(calls[0].compact, true);
  assert.ok(stdout.length < 300 && JSON.parse(stdout).partial);
  env.MEMORY_HUB_PROJECT = "";
  const full = await command("recall", "receipt", "--profile", "email", "--full");
  assert.deepEqual(calls[1].categories, ["emails"]);
  assert.equal(calls[1].project, undefined);
  assert.equal(JSON.parse(full.stdout).results[0].document.length, 12000);
  await assert.rejects(command("recall", "wrong"), /unexpected category/);
  await assert.rejects(command("recall", "😀".repeat(1001)), /1000/);
  await assert.rejects(command("recall", "test", "--limit", "0"), /integer/);
  assert.equal(calls.length, 3);
});

test("same query keeps coding and email canaries separate, with explicit category override", async t => {
  const { env } = await fixture(t);
  delete env.MEMORY_HUB_PROJECT;
  const command = async (...args) => {
    const { stdout } = await run(process.execPath, [cli, "recall", "canary", ...args], { env });
    return JSON.parse(stdout).results.map(row => row.summary);
  };
  assert.deepEqual(await command(), ["code-canary", "agent-canary"]);
  assert.deepEqual(await command("--category", "emails"), ["emails-canary"]);
  assert.deepEqual(await command("--profile", "email"), ["emails-canary"]);
  assert.deepEqual(await command(), ["code-canary", "agent-canary"]);
});

for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP validates scope and projects, including writes", async t => {
    const { calls, env } = await fixture(t);
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());
    const call = (args, name = "memory_recall") => client.callTool({ name, arguments: args });
    const result = await call({ query: "policy" });
    assert.ok(!result.isError, result.content[0].text);
    assert.deepEqual(calls[0].categories, ["agent", "code"]);
    assert.equal(calls[0].project, "demo");
    assert.equal(calls[0].compact, true);
    assert.equal(calls[0].limit, 3);
    assert.equal(JSON.parse(result.content[0].text).results[0].summary, "useful");
    assert.ok(result.content[0].text.length < 300);
    await call({ query: "invoice", profile: "email", project: "", full: true });
    assert.deepEqual(calls[1].categories, ["emails"]);
    assert.equal(calls[1].project, undefined);
    assert.equal(calls[1].compact, false);
    await call({ content: "convention" }, "memory_store");
    assert.equal(calls[2].metadata.project, "demo");
    assert.ok((await call({ query: "wrong" })).isError);
    assert.ok((await call({ query: "a".repeat(1001) })).isError);
    assert.equal(calls.length, 4);
  });
}

test("explicit recall project overrides the environment and rejects blank scope", async t => {
  const { calls, env } = await fixture(t);
  const recall = project => run(process.execPath, [cli, "recall", "query", "--project", project], { env });
  await recall("owner/repo");
  assert.equal(calls[0].project, "owner/repo");
  await assert.rejects(recall(" "), /nonblank/);
  assert.equal(calls.length, 1);
});
