import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import http from "node:http";
import { mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);
const cliPath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../bin/memorex.js");

test("memorex recent scopes to the Git project and honors budgets", async (t) => {
  const urls = [];
  const server = http.createServer((req, res) => {
    urls.push(req.url);
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({
      project: "demo",
      results: [1, 2, 3].map(id => ({ category: "agent", id, summary: `note ${id} ${"word ".repeat(40)}` })),
    }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const dir = await mkdtemp(path.join(os.tmpdir(), "recent-"));
  t.after(async () => {
    server.close();
    await rm(dir, { recursive: true, force: true });
  });
  const env = { ...process.env };
  delete env.MEMORY_HUB_PROJECT;
  delete env.MEMOREX_AGENT_PROFILE;
  const run = (cwd, ...args) => execFileAsync(process.execPath,
    [cliPath, "recent", ...args, "--url", `http://127.0.0.1:${server.address().port}`, "--token", "t"], { cwd, env });

  await assert.rejects(run(dir), /requires --project/);
  await assert.rejects(run(dir, "topic"), /takes no query/);
  assert.equal(urls.length, 0);

  const repo = path.join(dir, "demo");
  await execFileAsync("git", ["init", "-q", repo]);
  await run(repo);
  assert.equal(urls.at(-1), "/v1/recent?project=demo&limit=10");

  const { stdout } = await run(dir, "--project", "Demo App", "--limit", "3", "--max-tokens", "110");
  assert.equal(urls.at(-1), "/v1/recent?project=Demo+App&limit=3");
  const bounded = JSON.parse(stdout);
  assert.equal(bounded.truncated, true);
  assert.equal(bounded.results[0].id, 1);
});
