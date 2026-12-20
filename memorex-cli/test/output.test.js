import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { test } from "node:test";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";
import { countTokens } from "gpt-tokenizer/encoding/o200k_base";
import { render } from "../bin/output.js";

const cli = fileURLToPath(new URL("../bin/memorex.js", import.meta.url));
const hit = { category: "code", id: 2, summary: "🌎 中文 <|endoftext|> ".repeat(12) };
test("output respects the serialized o200k budget, preserves source keys and partial flags", async () => {
  for (const format of ["compact", "json", "text"]) {
    const output = await render({ results: [hit, hit], partial: true }, format, 85);
    assert.ok(countTokens(output + "\n", { disallowedSpecial: new Set() }) <= 85);
    if (format === "text") {
      assert.match(output, /partial results.*code\/2.*truncated/s);
    } else {
      const { results, partial, truncated } = JSON.parse(output);
      assert.ok(partial && truncated);
      assert.equal(results[0].id, 2);
      assert.ok(results[0].summary.endsWith("…"));
    }
  }
  await assert.rejects(render({ results: [hit] }, "compact", 1), /increase/);
  await assert.rejects(render({ document: "long".repeat(100) }, "json", 8), /exceeds/);
});

test("CLI context deduplicates in rank order and uses the selected gateway", async t => {
  const calls = [];
  const server = createServer(async (req, res) => {
    let data = "";
    for await (const chunk of req) data += chunk;
    calls.push([req.url, req.headers.authorization, JSON.parse(data)]);
    res.end(JSON.stringify({ results: [hit, hit], searched_categories: ["code"] }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const url = "http://127.0.0.1:" + server.address().port;
  const env = { PATH: process.env.PATH, MEMOREX_CONFIG: "/nonexistent/memorex/config.json",
    MEMOREX_TOKEN: "memory", MEMOREX_URL: url, HUB_AGENT_URL: url, HUB_AGENT_TOKEN: "personal" };
  const run = (...args) => promisify(execFile)(process.execPath, [cli, ...args], { env });
  const result = await run("context", "query", "--format", "json", "--project", "app");
  assert.equal(JSON.parse(result.stdout).results.length, 1);
  assert.equal(calls[0][2].project, "app");
  assert.equal(calls[0][1], "Bearer memory");
  const text = await run("context", "query", "--personal", "--category", "code", "--format", "text");
  assert.match(text.stdout, /^\[code\/2\]/);
  assert.deepEqual(calls[1], ["/tools/knowledge", "Bearer personal",
    { action: "search", args: { query: "query", category: "code", limit: 10 } }]);
  await assert.rejects(run("store", "test", "--max-tokens", "1"), /only available/);
  await assert.rejects(run("store", "test", "--format", "bad"), /invalid --format/);
  await assert.rejects(run("context", "query", "--personal", "--project", "app"), /does not support/);
  assert.equal(calls.length, 2);
});
