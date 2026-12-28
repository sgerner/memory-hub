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
    await call({ previousCategory: "work", previousId: "7", content: "corrected repo-b fact" }, "memory_supersede");
    assert.deepEqual(calls[3].metadata, {});
    assert.equal("inherit_project_scope" in calls[3], false);
    assert.equal("category" in calls[3], false);
    await call(
      {
        previousCategory: "documents",
        previousId: "9",
        content: "moved fact",
        category: "notes",
        metadata: { project: "other-repo" },
        inheritProjectScope: false,
      },
      "memory_supersede",
    );
    assert.deepEqual(calls[4].metadata, { project: "other-repo" });
    assert.equal(calls[4].inherit_project_scope, false);
    assert.equal(calls[4].category, "notes");
    assert.ok((await call({ query: "wrong" })).isError);
    assert.ok((await call({ query: "a".repeat(1001) })).isError);
    assert.equal(calls.length, 6);
  });
}

test("both MCP adapters expose bounded memory_read/memory_thread/memory_open/memory_history/memory_related alongside memory_get", async t => {
  const paths = [];
  const historyPayload = {
    category: "agent",
    id: "2",
    items: [
      { category: "agent", id: "1", lifecycle_status: "archived" },
      { category: "agent", id: "2", lifecycle_status: "active" },
    ],
    truncated: true,
    broken_link: true,
  };
  const relatedPayload = {
    requested: { category: "agent", id: "2" },
    related_to: [{ category: "code", id: "10", summary: "Outgoing link" }],
    referenced_by: [{ category: "agent", id: "11", summary: "Incoming backlink" }],
    truncated: false,
  };
  const server = createServer((req, res) => {
    paths.push(req.url);
    res.writeHead(200, { "Content-Type": "application/json" });
    if (req.url.includes("/read?")) res.end(JSON.stringify({ text: "slice", total_chars: 9000 }));
    else if (req.url.includes("/thread?")) res.end(JSON.stringify({ messages: [{ id: "9" }], total: 12 }));
    else if (req.url.endsWith("/open")) res.end(JSON.stringify({ url: "https://dashboard.example/m/1", category: "agent", id: "1" }));
    else if (req.url.includes("/history?")) res.end(JSON.stringify(historyPayload));
    else if (req.url.includes("/related?")) res.end(JSON.stringify(relatedPayload));
    else res.end(JSON.stringify({ ok: true }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const url = "http://127.0.0.1:" + server.address().port;
  const env = { PATH: process.env.PATH, MEMORY_GATEWAY_URL: url, MEMORY_GATEWAY_TOKEN: "test" };

  for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    try {
      const tools = (await client.listTools()).tools.map(tool => tool.name);
      for (const name of ["memory_get", "memory_read", "memory_thread", "memory_recent", "memory_open", "memory_history", "memory_related"]) {
        assert.ok(tools.includes(name), plugin + " missing " + name);
      }
      const call = (args, name) => client.callTool({ name, arguments: args });
      const before = paths.length;
      const read = await call({ category: "agent", memoryId: "a/b", offset: 4000, limit: 100 }, "memory_read");
      assert.ok(!read.isError, read.content[0].text);
      assert.equal(JSON.parse(read.content[0].text).text, "slice");
      assert.equal(paths[before], "/v1/memories/agent/a%2Fb/read?offset=4000&limit=100");

      await call({ category: "agent", memoryId: "1" }, "memory_read");
      assert.equal(paths.at(-1), "/v1/memories/agent/1/read?offset=0&limit=4000");

      const thread = await call({ category: "emails", memoryId: "9" }, "memory_thread");
      assert.ok(!thread.isError, thread.content[0].text);
      assert.equal(paths.at(-1), "/v1/memories/emails/9/thread?offset=0&limit=10");

      const open = await call({ category: "agent", memoryId: "1" }, "memory_open");
      assert.equal(JSON.parse(open.content[0].text).url, "https://dashboard.example/m/1");
      assert.equal(paths.at(-1), "/v1/memories/agent/1/open");

      const historyDefault = await call({ category: "agent", memoryId: "2" }, "memory_history");
      assert.ok(!historyDefault.isError, historyDefault.content[0].text);
      assert.equal(paths.at(-1), "/v1/memories/agent/2/history?max_hops=20");
      assert.deepEqual(JSON.parse(historyDefault.content[0].text), historyPayload);

      const historyDiffFalse = await call({ category: "agent", memoryId: "2", includeDiff: false }, "memory_history");
      assert.ok(!historyDiffFalse.isError, historyDiffFalse.content[0].text);
      assert.equal(paths.at(-1), "/v1/memories/agent/2/history?max_hops=20");

      const historyCustom = await call({ category: "agent", memoryId: "a/b", maxHops: 5, includeDiff: true }, "memory_history");
      assert.ok(!historyCustom.isError, historyCustom.content[0].text);
      assert.equal(paths.at(-1), "/v1/memories/agent/a%2Fb/history?max_hops=5&include_diff=true");
      assert.deepEqual(JSON.parse(historyCustom.content[0].text), historyPayload);

      const relatedDefault = await call({ category: "agent", memoryId: "2" }, "memory_related");
      assert.ok(!relatedDefault.isError, relatedDefault.content[0].text);
      assert.equal(paths.at(-1), "/v1/memories/agent/2/related?limit=20");
      assert.deepEqual(JSON.parse(relatedDefault.content[0].text), relatedPayload);

      const relatedInactiveFalse = await call({ category: "agent", memoryId: "2", includeInactive: false }, "memory_related");
      assert.ok(!relatedInactiveFalse.isError, relatedInactiveFalse.content[0].text);
      assert.equal(paths.at(-1), "/v1/memories/agent/2/related?limit=20");

      const relatedCustom = await call({ category: "agent", memoryId: "a/b", limit: 5, includeInactive: true }, "memory_related");
      assert.ok(!relatedCustom.isError, relatedCustom.content[0].text);
      assert.equal(paths.at(-1), "/v1/memories/agent/a%2Fb/related?limit=5&include_inactive=true");
      assert.deepEqual(JSON.parse(relatedCustom.content[0].text), relatedPayload);

      await call({ category: "agent", memoryId: "1", includeInactive: true }, "memory_read");
      assert.equal(paths.at(-1), "/v1/memories/agent/1/read?offset=0&limit=4000&include_inactive=true");

      await call({ category: "agent", memoryId: "1", includeInactive: true }, "memory_open");
      assert.equal(paths.at(-1), "/v1/memories/agent/1/open?include_inactive=true");

      const sent = paths.length;
      assert.ok((await call({ category: "agent", memoryId: "1" }, "memory_thread")).isError);
      assert.ok((await call({ category: "emails", memoryId: "1", limit: 31 }, "memory_thread")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", limit: 16001 }, "memory_read")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", offset: -1 }, "memory_read")).isError);
      assert.ok((await call({ category: "agent", memoryId: "" }, "memory_open")).isError);
      assert.ok((await call({ category: "", memoryId: "1" }, "memory_history")).isError);
      assert.ok((await call({ category: "   ", memoryId: "1" }, "memory_history")).isError);
      assert.ok((await call({ category: "agent", memoryId: "" }, "memory_history")).isError);
      assert.ok((await call({ category: "agent", memoryId: "   " }, "memory_history")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", maxHops: 0 }, "memory_history")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", maxHops: 51 }, "memory_history")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", maxHops: 1.5 }, "memory_history")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", maxHops: "5" }, "memory_history")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", includeDiff: "true" }, "memory_history")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", includeDiff: 1 }, "memory_history")).isError);
      assert.ok((await call({ category: "", memoryId: "1" }, "memory_related")).isError);
      assert.ok((await call({ category: "   ", memoryId: "1" }, "memory_related")).isError);
      assert.ok((await call({ category: "agent", memoryId: "" }, "memory_related")).isError);
      assert.ok((await call({ category: "agent", memoryId: "   " }, "memory_related")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", limit: 0 }, "memory_related")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", limit: 51 }, "memory_related")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", limit: 1.5 }, "memory_related")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", limit: "5" }, "memory_related")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", includeInactive: "true" }, "memory_related")).isError);
      assert.ok((await call({ category: "agent", memoryId: "1", includeInactive: 1 }, "memory_related")).isError);
      assert.equal(paths.length, sent);
    } finally {
      await client.close();
    }
  }
});

test("explicit recall project overrides the environment and rejects blank scope", async t => {
  const { calls, env } = await fixture(t);
  const recall = project => run(process.execPath, [cli, "recall", "query", "--project", project], { env });
  await recall("owner/repo");
  assert.equal(calls[0].project, "owner/repo");
  await assert.rejects(recall(" "), /nonblank/);
  assert.equal(calls.length, 1);
});

test("CLI and MCP adapters skip stale enrichment and metadata fields while needs_enrichment is truthy", async t => {
  const rows = [
    {
      category: "agent",
      id: 1,
      document: "Updated fact for true string",
      metadata: {
        needs_enrichment: "true",
        title: "Stale Meta Title 1",
        summary: "Stale meta summary 1",
        enrichment_title: "Stale Title 1",
        enrichment_summary: "Stale summary 1",
      },
    },
    {
      category: "agent",
      id: 2,
      document: "Updated fact for 1 and yes",
      metadata: {
        needs_enrichment: "1",
        title: "Stale Meta Title 2",
        summary: "Stale meta summary 2",
        enrichment_title: "Stale Title 2",
        enrichment_summary: "Stale summary 2",
      },
    },
    {
      category: "agent",
      id: 3,
      document: "Updated fact for YES",
      metadata: {
        needs_enrichment: "YES",
        title: "Stale Meta Title 3",
        summary: "Stale meta summary 3",
        enrichment_title: "Stale Title 3",
        enrichment_summary: "Stale summary 3",
      },
    },
    {
      category: "agent",
      id: 4,
      document: "Updated fact for boolean true",
      metadata: {
        needs_enrichment: true,
        title: "Stale Meta Title 4",
        summary: "Stale meta summary 4",
        enrichment_title: "Stale Title 4",
        enrichment_summary: "Stale summary 4",
      },
    },
    {
      category: "agent",
      id: 5,
      document: "Re-enriched document text",
      metadata: {
        needs_enrichment: "False",
        title: "Old Meta Title",
        summary: "Old meta summary",
        enrichment_title: "Fresh Title",
        enrichment_summary: "Fresh enrichment summary",
      },
    },
    {
      category: "agent",
      id: 6,
      document: "Completed without enrichment fields",
      metadata: {
        needs_enrichment: false,
        title: "Explicit Meta Title",
        summary: "Explicit meta summary",
      },
    },
  ];
  const server = createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ results: rows, searched_categories: ["agent", "code"] }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const url = "http://127.0.0.1:" + server.address().port;
  const env = {
    PATH: process.env.PATH,
    MEMORY_GATEWAY_URL: url,
    MEMORY_GATEWAY_TOKEN: "test",
    MEMOREX_URL: url,
    MEMOREX_TOKEN: "test",
  };

  const expected = [
    "Updated fact for true string",
    "Updated fact for 1 and yes",
    "Updated fact for YES",
    "Updated fact for boolean true",
    "Fresh Title: Fresh enrichment summary",
    "Explicit Meta Title: Explicit meta summary",
  ];

  const { stdout } = await run(process.execPath, [cli, "recall", "patched", "--limit", "6"], { env });
  assert.deepEqual(JSON.parse(stdout).results.map(hit => hit.summary), expected);

  for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    try {
      const result = await client.callTool({ name: "memory_recall", arguments: { query: "patched", limit: 6 } });
      assert.ok(!result.isError, result.content[0].text);
      assert.deepEqual(JSON.parse(result.content[0].text).results.map(hit => hit.summary), expected);
    } finally {
      await client.close();
    }
  }
});



for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP forwards opt-in explain and preserves explanation in compact mode", async t => {
    const calls = [];
    const hitExplanation = {
      matched_via: "hybrid",
      vector_score: 0.842,
      text_score: 0.61,
      recency_multiplier: 0.96,
      hybrid_score: 0.781,
      cross_encoder_score: 0.914,
      ranked_by: "cross_encoder",
    };
    const topExplanation = {
      reranker_applied: true,
      lexical_timed_out: true,
      budget_timed_out: false,
      cache_hit: false,
      latency_ms: 142,
    };
    const server = createServer(async (req, res) => {
      let raw = "";
      for await (const chunk of req) raw += chunk;
      const body = JSON.parse(raw);
      calls.push(body);
      res.writeHead(200, { "Content-Type": "application/json" });
      if (body.explain) {
        res.end(JSON.stringify({
          results: [{
            category: "agent",
            id: "mem-1",
            summary: "Prefer Authentik forward auth.",
            explanation: hitExplanation,
          }],
          searched_categories: body.categories,
          explanation: topExplanation,
        }));
        return;
      }
      res.end(JSON.stringify({
        results: [{ category: "agent", id: "mem-1", summary: "Prefer Authentik forward auth." }],
        searched_categories: body.categories,
      }));
    });
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    t.after(() => server.close());

    const url = "http://127.0.0.1:" + server.address().port;
    const env = { PATH: process.env.PATH, MEMORY_GATEWAY_URL: url, MEMORY_GATEWAY_TOKEN: "test" };
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());

    const defaultRes = await client.callTool({ name: "memory_recall", arguments: { query: "forward auth" } });
    assert.ok(!defaultRes.isError, defaultRes.content[0].text);
    assert.equal("explain" in calls[0], false, "explain must be omitted by default");
    const defaultPayload = JSON.parse(defaultRes.content[0].text);
    assert.equal("explanation" in defaultPayload, false);
    assert.deepEqual(Object.keys(defaultPayload.results[0]).sort(), ["category", "id", "summary"]);

    const explainRes = await client.callTool({
      name: "memory_recall",
      arguments: { query: "forward auth", explain: true },
    });
    assert.ok(!explainRes.isError, explainRes.content[0].text);
    assert.equal(calls[1].explain, true);
    assert.equal(calls[1].compact, true);
    const explainPayload = JSON.parse(explainRes.content[0].text);
    assert.deepEqual(explainPayload.explanation, topExplanation);
    assert.deepEqual(explainPayload.results[0].explanation, hitExplanation);
  });
}



test("CLI and both MCP adapters pass through bounded gateway provenance/dates only, with no extra requests", async t => {
  let requestCount = 0;
  const server = createServer(async (req, res) => {
    requestCount += 1;
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    res.writeHead(200, { "Content-Type": "application/json" });
    if (body.query === "compact-gw") {
      res.end(JSON.stringify({
        results: [{
          category: "agent",
          id: 7,
          summary: "Gateway compact hit",
          provenance: "decision · source: codex-hook · by: codex",
          recorded_at: "2026-12-09",
        }],
        searched_categories: body.categories,
      }));
      return;
    }
    if (body.query === "hostile-gw") {
      res.end(JSON.stringify({
        results: [{
          category: "agent",
          id: 9,
          summary: "Hostile hit",
          provenance: "repo: a/b\ninjected\u0000 " + "y".repeat(300),
          recorded_at: "not-a-date",
          metadata: {
            repo: "sgerner/memory-hub",
            sender: "Alice Example <alice@example.com>",
            updated_at: 1731542400,
          },
        }],
        searched_categories: body.categories,
      }));
      return;
    }
    res.end(JSON.stringify({
      results: [{
        category: "code",
        id: 8,
        document: "Legacy uncompacted hit",
        metadata: {
          repo: "sgerner/memory-hub",
          path: "agent-gateway/main.py",
          source: "code",
          updated_at: 1731542400,
        },
      }],
      searched_categories: body.categories,
    }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const url = "http://127.0.0.1:" + server.address().port;
  const env = {
    PATH: process.env.PATH,
    MEMORY_HUB_PROJECT: "demo",
    MEMORY_GATEWAY_URL: url,
    MEMORY_GATEWAY_TOKEN: "test",
    MEMOREX_URL: url,
    MEMOREX_TOKEN: "test",
  };

  const compactCli = JSON.parse((await run(process.execPath, [cli, "recall", "compact-gw"], { env })).stdout);
  assert.deepEqual(compactCli.results, [{
    category: "agent",
    id: 7,
    summary: "Gateway compact hit",
    provenance: "decision · source: codex-hook · by: codex",
    recorded_at: "2026-12-09",
  }]);

  // Metadata-only rows get no synthesized provenance or date: formatting is the gateway's job.
  const legacyCli = JSON.parse((await run(process.execPath, [cli, "recall", "legacy-gw"], { env })).stdout);
  assert.deepEqual(legacyCli.results, [{
    category: "code",
    id: 8,
    summary: "Legacy uncompacted hit",
  }]);

  const hostileCli = JSON.parse((await run(process.execPath, [cli, "recall", "hostile-gw"], { env })).stdout).results[0];
  assert.equal(hostileCli.summary, "Hostile hit");
  assert.equal([...hostileCli.provenance].length, 140);
  assert.ok(hostileCli.provenance.startsWith("repo: a/b injected"));
  assert.ok(hostileCli.provenance.endsWith("…"));
  assert.ok(!hostileCli.provenance.includes("\n"));
  assert.ok(!("recorded_at" in hostileCli));

  for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    try {
      const compactMcp = await client.callTool({ name: "memory_recall", arguments: { query: "compact-gw" } });
      assert.ok(!compactMcp.isError, compactMcp.content[0].text);
      assert.deepEqual(JSON.parse(compactMcp.content[0].text).results, [{
        category: "agent",
        id: 7,
        summary: "Gateway compact hit",
        provenance: "decision · source: codex-hook · by: codex",
        recorded_at: "2026-12-09",
      }]);

      const legacyMcp = await client.callTool({ name: "memory_recall", arguments: { query: "legacy-gw" } });
      assert.ok(!legacyMcp.isError, legacyMcp.content[0].text);
      assert.deepEqual(JSON.parse(legacyMcp.content[0].text).results, [{
        category: "code",
        id: 8,
        summary: "Legacy uncompacted hit",
      }]);

      const hostileMcp = await client.callTool({ name: "memory_recall", arguments: { query: "hostile-gw" } });
      assert.ok(!hostileMcp.isError, hostileMcp.content[0].text);
      const hostileHit = JSON.parse(hostileMcp.content[0].text).results[0];
      assert.equal([...hostileHit.provenance].length, 140);
      assert.ok(hostileHit.provenance.startsWith("repo: a/b injected"));
      assert.ok(!hostileHit.provenance.includes("\n"));
      assert.ok(!("recorded_at" in hostileHit));
    } finally {
      await client.close();
    }
  }
  // 3 CLI recalls + 3 recalls per MCP adapter, and nothing else.
  assert.equal(requestCount, 9);
});

for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP memory_recall forwards optional filters (array or JSON) and managed metadata", async t => {
    const { calls, env } = await fixture(t);
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());

    const tools = (await client.listTools()).tools;
    const recallTool = tools.find(tool => tool.name === "memory_recall");
    assert.ok(recallTool, "memory_recall tool should be registered");
    assert.ok("filters" in recallTool.inputSchema.properties, "filters should be in inputSchema");
    assert.ok(!(recallTool.inputSchema.required || []).includes("filters"), "filters must be optional");

    const call = args => client.callTool({ name: "memory_recall", arguments: args });

    // Omitting filters omits the key from POST /v1/recall
    const legacy = await call({ query: "policy", metadata: { memory_kind: "procedure", retention: "durable" } });
    assert.ok(!legacy.isError, legacy.content[0].text);
    assert.equal("filters" in calls[0], false);
    assert.deepEqual(calls[0].metadata, { memory_kind: "procedure", retention: "durable" });

    // Array filters normalize operator casing and forward cleanly
    const arrayFilters = [
      { key: "importance", op: ">=", value: 0.8 },
      { key: "memory_kind", op: "IN", value: ["decision", "procedure"] },
      { key: "archive_reason", op: "=", value: null },
    ];
    const withArray = await call({ query: "policy", filters: arrayFilters });
    assert.ok(!withArray.isError, withArray.content[0].text);
    assert.deepEqual(calls[1].filters, [
      { key: "importance", op: ">=", value: 0.8 },
      { key: "memory_kind", op: "in", value: ["decision", "procedure"] },
      { key: "archive_reason", op: "=", value: null },
    ]);

    // JSON string filters parse and forward cleanly
    const withJson = await call({
      query: "policy",
      filters: JSON.stringify([{ key: "confidence", op: ">", value: 0.7 }, { key: "tag", op: "contains", value: "sec" }]),
    });
    assert.ok(!withJson.isError, withJson.content[0].text);
    assert.deepEqual(calls[2].filters, [
      { key: "confidence", op: ">", value: 0.7 },
      { key: "tag", op: "contains", value: "sec" },
    ]);

    // Invalid filters fail before calling gateway
    const sentBeforeErrors = calls.length;
    assert.ok((await call({ query: "policy", filters: "{not-json" })).isError);
    assert.ok((await call({ query: "policy", filters: { key: "importance", op: ">=", value: 0.8 } })).isError);
    assert.ok((await call({ query: "policy", filters: [{ key: "importance", op: "eq", value: 0.8 }] })).isError);
    assert.ok((await call({ query: "policy", filters: [{ key: "importance", op: ">=" }] })).isError);
    assert.equal(calls.length, sentBeforeErrors);
  });
}

test("CLI recall forwards optional --min-score and rejects out-of-range or non-numeric values", async t => {
  const { calls, env } = await fixture(t);
  const command = (...args) => run(process.execPath, [cli, "recall", "policy", ...args], { env });

  await command();
  assert.equal("min_score" in calls[0], false);

  await command("--min-score", "0.65");
  assert.equal(calls[1].min_score, 0.65);

  await command("--min-score", "0");
  assert.equal(calls[2].min_score, 0);

  const sentBeforeErrors = calls.length;
  await assert.rejects(command("--min-score", "-0.1"), /between 0 and 1/);
  await assert.rejects(command("--min-score", "1.1"), /between 0 and 1/);
  await assert.rejects(command("--min-score", "abc"), /number/);
  await assert.rejects(command("--min-score", ""), /number/);
  assert.equal(calls.length, sentBeforeErrors);
});

for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP memory_recall forwards optional minScore and rejects invalid values", async t => {
    const { calls, env } = await fixture(t);
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());

    const tools = (await client.listTools()).tools;
    const recallTool = tools.find(tool => tool.name === "memory_recall");
    assert.ok("minScore" in recallTool.inputSchema.properties, "minScore should be in inputSchema");
    assert.ok(!(recallTool.inputSchema.required || []).includes("minScore"), "minScore must be optional");

    const call = args => client.callTool({ name: "memory_recall", arguments: args });

    const withoutCutoff = await call({ query: "policy" });
    assert.ok(!withoutCutoff.isError, withoutCutoff.content[0].text);
    assert.equal("min_score" in calls[0], false);

    const withCutoff = await call({ query: "policy", minScore: 0.7 });
    assert.ok(!withCutoff.isError, withCutoff.content[0].text);
    assert.equal(calls[1].min_score, 0.7);

    const withZero = await call({ query: "policy", minScore: 0 });
    assert.ok(!withZero.isError, withZero.content[0].text);
    assert.equal(calls[2].min_score, 0);

    const sentBeforeErrors = calls.length;
    assert.ok((await call({ query: "policy", minScore: -0.1 })).isError);
    assert.ok((await call({ query: "policy", minScore: 1.1 })).isError);
    assert.ok((await call({ query: "policy", minScore: "0.5" })).isError);
    assert.equal(calls.length, sentBeforeErrors);
  });
}

for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP parses JSON string metadata and rejects invalid metadata across tool handlers", async t => {
    const { calls, env } = await fixture(t);
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());

    const call = (name, args) => client.callTool({ name, arguments: args });

    // JSON string objects parse cleanly across all four metadata-accepting handlers
    const recallJson = await call("memory_recall", {
      query: "policy",
      metadata: JSON.stringify({ memory_kind: "decision", topic: "auth" }),
    });
    assert.ok(!recallJson.isError, recallJson.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, { memory_kind: "decision", topic: "auth" });

    // memory_store parses JSON string metadata and preserves storeMetadata project injection
    const storeJson = await call("memory_store", {
      content: "auth convention",
      metadata: JSON.stringify({ topic: "auth" }),
    });
    assert.ok(!storeJson.isError, storeJson.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, { topic: "auth", project: "demo" });

    // Explicit project in JSON string metadata is preserved over MEMORY_HUB_PROJECT
    const storeJsonProject = await call("memory_store", {
      content: "other repo convention",
      metadata: JSON.stringify({ project: "custom-repo", topic: "ci" }),
    });
    assert.ok(!storeJsonProject.isError, storeJsonProject.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, { project: "custom-repo", topic: "ci" });

    const patchJson = await call("memory_patch", {
      category: "agent",
      memoryId: "42",
      metadata: JSON.stringify({ topic: "updated", verified: true }),
    });
    assert.ok(!patchJson.isError, patchJson.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, { topic: "updated", verified: true });

    const supersedeJson = await call("memory_supersede", {
      previousCategory: "agent",
      previousId: "42",
      content: "new fact",
      metadata: JSON.stringify({ source: "audit" }),
    });
    assert.ok(!supersedeJson.isError, supersedeJson.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, { source: "audit" });

    // Blank/whitespace-only strings fall back to {} (with project injection on store)
    const recallBlank = await call("memory_recall", { query: "policy", metadata: "" });
    assert.ok(!recallBlank.isError, recallBlank.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, {});

    const storeWhitespace = await call("memory_store", { content: "blank meta", metadata: "   \t\n " });
    assert.ok(!storeWhitespace.isError, storeWhitespace.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, { project: "demo" });

    const patchBlank = await call("memory_patch", { category: "agent", memoryId: "42", metadata: "   " });
    assert.ok(!patchBlank.isError, patchBlank.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, {});

    // Plain objects continue to work as before
    const patchObject = await call("memory_patch", {
      category: "agent",
      memoryId: "42",
      metadata: { reviewed: true },
    });
    assert.ok(!patchObject.isError, patchObject.content[0].text);
    assert.deepEqual(calls.at(-1).metadata, { reviewed: true });

    // Malformed JSON and non-object JSON/native values fail before calling gateway
    const sentBeforeErrors = calls.length;
    const invalidCases = [
      ["memory_recall", { query: "policy", metadata: "{bad-json" }],
      ["memory_recall", { query: "policy", metadata: "[]" }],
      ["memory_recall", { query: "policy", metadata: "123" }],
      ["memory_recall", { query: "policy", metadata: "null" }],
      ["memory_recall", { query: "policy", metadata: '"text"' }],
      ["memory_recall", { query: "policy", metadata: [1, 2] }],
      ["memory_store", { content: "x", metadata: "{bad-json" }],
      ["memory_store", { content: "x", metadata: "[]" }],
      ["memory_store", { content: "x", metadata: "123" }],
      ["memory_patch", { category: "agent", memoryId: "42", metadata: "{bad-json" }],
      ["memory_patch", { category: "agent", memoryId: "42", metadata: "[]" }],
      ["memory_patch", { category: "agent", memoryId: "42", metadata: 123 }],
      ["memory_supersede", { previousCategory: "agent", previousId: "42", content: "x", metadata: "{bad-json" }],
      ["memory_supersede", { previousCategory: "agent", previousId: "42", content: "x", metadata: "[]" }],
      ["memory_supersede", { previousCategory: "agent", previousId: "42", content: "x", metadata: "123" }],
    ];
    for (const [name, args] of invalidCases) {
      const res = await call(name, args);
      assert.ok(res.isError, `${name} should reject metadata=${JSON.stringify(args.metadata)}`);
    }
    assert.equal(calls.length, sentBeforeErrors);
  });
}

test("CLI and both MCP adapters omit categories for profile=all and validate unconstrained responses", async t => {
  const calls = [];
  const server = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    calls.push(body);
    res.writeHead(200, { "Content-Type": "application/json" });
    if (body.query === "bad-category") {
      res.end(JSON.stringify({
        results: [{ category: "BAD CAT!", id: 1, summary: "bad" }],
        searched_categories: ["notes"],
      }));
      return;
    }
    if (body.query === "bad-searched") {
      res.end(JSON.stringify({
        results: [{ category: "notes", id: 1, summary: "ok" }],
        searched_categories: ["notes", "BAD!"],
      }));
      return;
    }
    if (body.query === "missing-id") {
      res.end(JSON.stringify({
        results: [{ category: "notes", summary: "no id" }],
        searched_categories: ["notes"],
      }));
      return;
    }
    if (body.query === "failed-payload") {
      res.end(JSON.stringify({
        success: false,
        results: [],
      }));
      return;
    }
    if (body.query === "out-of-scope") {
      res.end(JSON.stringify({
        results: [{ category: "emails", id: 2, summary: "wrong scope" }],
        searched_categories: ["emails"],
      }));
      return;
    }
    res.end(JSON.stringify({
      results: [
        { category: "agent", id: 1, summary: "agent hit" },
        { category: "notes", id: 2, summary: "custom notes hit" },
      ],
      searched_categories: ["agent", "emails", "code", "notes"],
    }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const url = "http://127.0.0.1:" + server.address().port;
  const env = {
    PATH: process.env.PATH,
    MEMORY_GATEWAY_URL: url,
    MEMORY_GATEWAY_TOKEN: "test",
    MEMOREX_URL: url,
    MEMOREX_TOKEN: "test",
  };

  // CLI: --profile all --json omits categories and accepts custom `notes` hits
  const { stdout } = await run(process.execPath, [cli, "recall", "deploy checklist", "--profile", "all", "--json"], { env });
  assert.equal("categories" in calls.at(-1), false);
  assert.equal(calls.at(-1).profile, "all");
  const cliOut = JSON.parse(stdout);
  assert.deepEqual(cliOut.searched_categories, ["agent", "emails", "code", "notes"]);
  assert.deepEqual(cliOut.results.map(r => r.category), ["agent", "notes"]);

  // CLI: explicit --category with --profile all still sends categories and enforces allowlist
  await assert.rejects(
    run(process.execPath, [cli, "recall", "out-of-scope", "--profile", "all", "--category", "notes"], { env }),
    /unexpected/
  );
  assert.deepEqual(calls.at(-1).categories, ["notes"]);

  // CLI: unconstrained --profile all still rejects malformed categories, invalid searched_categories, missing IDs, and success: false
  await assert.rejects(run(process.execPath, [cli, "recall", "bad-category", "--profile", "all"], { env }), /unexpected category/);
  await assert.rejects(run(process.execPath, [cli, "recall", "bad-searched", "--profile", "all"], { env }), /unexpected categories/);
  await assert.rejects(run(process.execPath, [cli, "recall", "missing-id", "--profile", "all"], { env }), /without an ID/);
  await assert.rejects(run(process.execPath, [cli, "recall", "failed-payload", "--profile", "all"], { env }), /unsupported recall response/);

  // Both MCP servers
  for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    try {
      const call = (args) => client.callTool({ name: "memory_recall", arguments: args });
      const res = await call({ query: "deploy checklist", profile: "all" });
      assert.ok(!res.isError, `${plugin}: ${res.content[0].text}`);
      assert.equal("categories" in calls.at(-1), false);
      assert.equal(calls.at(-1).profile, "all");
      const parsed = JSON.parse(res.content[0].text);
      assert.deepEqual(parsed.searched_categories, ["agent", "emails", "code", "notes"]);
      assert.deepEqual(parsed.results.map(r => r.category), ["agent", "notes"]);

      // Explicit categories with profile="all" still send categories and reject out-of-scope rows
      const explicitOutOfScope = await call({ query: "out-of-scope", profile: "all", categories: ["notes"] });
      assert.ok(explicitOutOfScope.isError, `${plugin} should reject out-of-scope row for explicit categories`);
      assert.deepEqual(calls.at(-1).categories, ["notes"]);

      // Malformed / invalid responses are rejected in unconstrained mode
      for (const badQuery of ["bad-category", "bad-searched", "missing-id", "failed-payload"]) {
        const badRes = await call({ query: badQuery, profile: "all" });
        assert.ok(badRes.isError, `${plugin} should reject ${badQuery}`);
      }
    } finally {
      await client.close();
    }
  }
});

for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP forwards optional relatedTo on store, patch, and supersede", async (t) => {
    const { calls, env } = await fixture(t);
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());

    const call = (name, args) => client.callTool({ name, arguments: args });

    const storeRes = await call("memory_store", {
      content: "Linked decision",
      relatedTo: ["mem-4102", "emails/e-99"],
    });
    assert.ok(!storeRes.isError, storeRes.content[0].text);
    assert.deepEqual(calls.at(-1).related_to, ["mem-4102", "emails/e-99"]);

    const patchRes = await call("memory_patch", {
      category: "agent",
      memoryId: "mem-9000",
      relatedTo: ["mem-4102", "mem-4108"],
    });
    assert.ok(!patchRes.isError, patchRes.content[0].text);
    assert.deepEqual(calls.at(-1).related_to, ["mem-4102", "mem-4108"]);

    const supersedeRes = await call("memory_supersede", {
      previousCategory: "agent",
      previousId: "mem-9000",
      content: "Replaced linked decision",
      relatedTo: ["mem-4102", "mem-4108", "mem-4115"],
    });
    assert.ok(!supersedeRes.isError, supersedeRes.content[0].text);
    assert.deepEqual(calls.at(-1).related_to, ["mem-4102", "mem-4108", "mem-4115"]);

    const tooManyRes = await call("memory_store", {
      content: "Over limit",
      relatedTo: Array.from({ length: 51 }, (_, i) => `mem-${i}`),
    });
    assert.ok(tooManyRes.isError, `${plugin} should reject >50 relatedTo items`);
  });

  test(plugin + " MCP forwards importance, confidence, and retention on memory_supersede", async (t) => {
    const { calls, env } = await fixture(t);
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());

    const call = (name, args) => client.callTool({ name, arguments: args });

    // Explicit values
    const explicitRes = await call("memory_supersede", {
      previousCategory: "agent",
      previousId: "42",
      content: "Promoted durable memory",
      retention: "durable",
      importance: 0.95,
      confidence: 0.9,
    });
    assert.ok(!explicitRes.isError, explicitRes.content[0].text);
    assert.equal(calls.at(-1).retention, "durable");
    assert.equal(calls.at(-1).importance, 0.95);
    assert.equal(calls.at(-1).confidence, 0.9);

    // Zero boundary values preserved
    const zeroRes = await call("memory_supersede", {
      previousCategory: "agent",
      previousId: "43",
      content: "Zero scored memory",
      retention: "ephemeral",
      importance: 0,
      confidence: 0,
    });
    assert.ok(!zeroRes.isError, zeroRes.content[0].text);
    assert.equal(calls.at(-1).retention, "ephemeral");
    assert.equal(calls.at(-1).importance, 0);
    assert.equal(calls.at(-1).confidence, 0);

    // Defaults when omitted
    const defaultRes = await call("memory_supersede", {
      previousCategory: "agent",
      previousId: "44",
      content: "Default memory",
    });
    assert.ok(!defaultRes.isError, defaultRes.content[0].text);
    assert.equal(calls.at(-1).retention, "normal");
    assert.equal(calls.at(-1).importance, 0.5);
    assert.equal(calls.at(-1).confidence, 0.8);

    // Out-of-range scores rejected by inputSchema before gateway request
    const callsBeforeInvalid = calls.length;
    const badImportance = await call("memory_supersede", {
      previousCategory: "agent",
      previousId: "45",
      content: "Invalid importance",
      importance: 1.5,
    });
    assert.ok(badImportance.isError, `${plugin} should reject importance > 1`);
    const badConfidence = await call("memory_supersede", {
      previousCategory: "agent",
      previousId: "45",
      content: "Invalid confidence",
      confidence: -0.1,
    });
    assert.ok(badConfidence.isError, `${plugin} should reject confidence < 0`);
    assert.equal(calls.length, callsBeforeInvalid);
  });

  test(plugin + " MCP memory_list serializes optional lifecycleStatus and project", async (t) => {
    const urls = [];
    const server = createServer((req, res) => {
      urls.push(req.url);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ memories: [], category: "agent", limit: 25, offset: 0, include_inactive: false }));
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    t.after(() => server.close());
    const url = "http://127.0.0.1:" + server.address().port;
    const env = {
      PATH: process.env.PATH,
      MEMORY_HUB_PROJECT: "demo",
      MEMORY_GATEWAY_URL: url,
      MEMORY_GATEWAY_TOKEN: "test",
    };

    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());

    const call = (args) => client.callTool({ name: "memory_list", arguments: args });

    // Omitting optional filters preserves default unscoped active listing
    const defaultRes = await call({ category: "agent" });
    assert.ok(!defaultRes.isError, defaultRes.content[0].text);
    assert.equal(urls.at(-1), "/v1/memories/agent?limit=25&offset=0&include_inactive=false");

    // Passing lifecycleStatus and project serializes both query parameters
    const filteredRes = await call({
      category: "agent",
      limit: 10,
      offset: 5,
      lifecycleStatus: "superseded",
      project: "memory-hub",
    });
    assert.ok(!filteredRes.isError, filteredRes.content[0].text);
    assert.equal(
      urls.at(-1),
      "/v1/memories/agent?limit=10&offset=5&include_inactive=false&lifecycle_status=superseded&project=memory-hub",
    );

    // Invalid lifecycleStatus is rejected by schema before calling gateway
    const countBefore = urls.length;
    const invalidRes = await call({ category: "agent", lifecycleStatus: "deleted" });
    assert.ok(invalidRes.isError, `${plugin} should reject invalid lifecycleStatus`);
    assert.equal(urls.length, countBefore);
  });
}

test("CLI and both MCP adapters preserve non-active lifecycle_status in compact recall/context and omit active", async t => {
  const rows = [
    { category: "agent", id: "a1", summary: "Active hit", lifecycle_status: "active" },
    { category: "agent", id: "a2", summary: "Implicit active hit" },
    { category: "agent", id: "s1", summary: "Superseded hit", lifecycle_status: "superseded" },
    { category: "agent", id: "r1", summary: "Archived hit", lifecycle_status: " archived \n" },
    { category: "agent", id: "f1", summary: "Forgotten hit", lifecycle_status: "forgotten" },
    { category: "agent", id: "e1", summary: "Expired hit", lifecycle_status: "expired" },
    { category: "agent", id: "m1", summary: "Metadata fallback hit", metadata: { lifecycle_status: "archived" } },
  ];
  const server = createServer(async (req, res) => {
    for await (const _chunk of req) { /* drain */ }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ results: rows, searched_categories: ["agent"] }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const url = "http://127.0.0.1:" + server.address().port;
  const env = {
    PATH: process.env.PATH,
    MEMORY_GATEWAY_URL: url,
    MEMORY_GATEWAY_TOKEN: "test",
    MEMOREX_URL: url,
    MEMOREX_TOKEN: "test",
    MEMOREX_CONFIG: "/nonexistent/memorex/config.json",
  };

  const assertStatuses = (results, label) => {
    const byId = Object.fromEntries(results.map(hit => [hit.id, hit]));
    assert.equal("lifecycle_status" in byId.a1, false, `${label}: active should omit lifecycle_status`);
    assert.equal("lifecycle_status" in byId.a2, false, `${label}: implicit active should omit lifecycle_status`);
    assert.equal(byId.s1.lifecycle_status, "superseded", `${label}: superseded`);
    assert.equal(byId.r1.lifecycle_status, "archived", `${label}: cleaned archived`);
    assert.equal(byId.f1.lifecycle_status, "forgotten", `${label}: forgotten`);
    assert.equal(byId.e1.lifecycle_status, "expired", `${label}: expired`);
    assert.equal(byId.m1.lifecycle_status, "archived", `${label}: metadata fallback archived`);
  };

  // CLI recall and context
  const recallOut = await run(process.execPath, [cli, "recall", "history", "--category", "agent", "--inactive"], { env });
  assertStatuses(JSON.parse(recallOut.stdout).results, "memorex recall");

  const contextOut = await run(process.execPath, [cli, "context", "history", "--category", "agent", "--inactive"], { env });
  assertStatuses(JSON.parse(contextOut.stdout).results, "memorex context");

  // Both MCP plugin bridges
  for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    try {
      const res = await client.callTool({
        name: "memory_recall",
        arguments: { query: "history", categories: ["agent"], includeInactive: true },
      });
      assert.ok(!res.isError, res.content[0].text);
      assertStatuses(JSON.parse(res.content[0].text).results, plugin);
    } finally {
      await client.close();
    }
  }
});

for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP omits configured project on non-coding profiles, explicit categories, and 4-key project filters, while honoring explicit project overrides", async t => {
    const calls = [];
    const server = createServer(async (req, res) => {
      let raw = "";
      for await (const chunk of req) raw += chunk;
      const body = JSON.parse(raw);
      calls.push(body);
      const category = body.categories?.[0] ?? "agent";
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({
        results: [{ category, id: 1, summary: "useful" }],
        ...(body.categories ? { searched_categories: body.categories } : {}),
      }));
    });
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    t.after(() => server.close());
    const url = "http://127.0.0.1:" + server.address().port;
    const env = {
      PATH: process.env.PATH,
      MEMORY_HUB_PROJECT: "demo",
      MEMORY_GATEWAY_URL: url,
      MEMORY_GATEWAY_TOKEN: "test",
    };
    const script = fileURLToPath(new URL("../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({ command: process.execPath, args: [script], env }));
    t.after(() => client.close());

    const call = (args) => client.callTool({ name: "memory_recall", arguments: args });

    // Unfiltered coding recall uses configured MEMORY_HUB_PROJECT ("demo").
    let res = await call({ query: "policy" });
    assert.ok(!res.isError, res.content[0].text);
    assert.equal(calls.at(-1).project, "demo");

    // Non-project metadata/filters still use configured project.
    res = await call({
      query: "policy",
      metadata: { topic: "infra" },
      filters: [{ key: "tag", op: "=", value: "prod" }],
    });
    assert.ok(!res.isError, res.content[0].text);
    assert.equal(calls.at(-1).project, "demo");

    // Non-coding profiles omit configured project when project override is omitted.
    for (const profile of ["personal", "email", "all"]) {
      res = await call({ query: "receipt", profile });
      assert.ok(!res.isError, res.content[0].text);
      assert.equal("project" in calls.at(-1), false, `${plugin}: profile=${profile} should omit project`);
    }

    // Explicit categories omit configured project when project override is omitted.
    res = await call({ query: "receipt", categories: ["emails"] });
    assert.ok(!res.isError, res.content[0].text);
    assert.equal("project" in calls.at(-1), false, `${plugin}: explicit categories should omit project`);

    // All four project filter keys in metadata (object and JSON string) and filters (array and JSON string, mixed case & whitespace) omit configured project.
    for (const key of ["project", "Repo", " repository ", "ENRICHMENT_PROJECT"]) {
      res = await call({ query: "policy", metadata: { [key]: "other-repo" } });
      assert.ok(!res.isError, res.content[0].text);
      assert.equal("project" in calls.at(-1), false, `${plugin}: metadata.${key} should omit project`);

      res = await call({ query: "policy", metadata: JSON.stringify({ [key]: "other-repo" }) });
      assert.ok(!res.isError, res.content[0].text);
      assert.equal("project" in calls.at(-1), false, `${plugin}: JSON metadata.${key} should omit project`);

      res = await call({ query: "policy", filters: [{ key, op: "=", value: "other-repo" }] });
      assert.ok(!res.isError, res.content[0].text);
      assert.equal("project" in calls.at(-1), false, `${plugin}: filters.${key} should omit project`);

      res = await call({ query: "policy", filters: JSON.stringify([{ key, op: "=", value: "other-repo" }]) });
      assert.ok(!res.isError, res.content[0].text);
      assert.equal("project" in calls.at(-1), false, `${plugin}: JSON filters.${key} should omit project`);
    }

    // Explicit project override still takes highest priority across all bypass conditions.
    for (const args of [
      { query: "receipt", profile: "personal", project: "forced-repo" },
      { query: "receipt", profile: "email", project: "forced-repo" },
      { query: "receipt", profile: "all", project: "forced-repo" },
      { query: "receipt", categories: ["emails"], project: "forced-repo" },
      { query: "policy", metadata: { repo: "other-repo" }, project: "forced-repo" },
      { query: "policy", filters: [{ key: "enrichment_project", op: "=", value: "other-repo" }], project: "forced-repo" },
    ]) {
      res = await call(args);
      assert.ok(!res.isError, res.content[0].text);
      assert.equal(calls.at(-1).project, "forced-repo");
    }
  });
}

