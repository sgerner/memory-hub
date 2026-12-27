import { test } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { runExtra, EXTRA_READ_ONLY } from "../bin/extra.js";
import { COMMAND_OPTIONS, inferredProject, resetInferredProjectCache } from "../bin/memorex.js";

const execFileAsync = promisify(execFile);
const cliPath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../bin/memorex.js");

async function fixture(t) {
  const calls = [];
  const server = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    calls.push({ method: req.method, url: req.url, authorization: req.headers.authorization, body: raw ? JSON.parse(raw) : undefined });
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(req.url === "/capabilities"
      ? { actor: "test-actor", tools: [{ name: "knowledge", actions: ["search", "read"] }] }
      : { ok: true, path: req.url, body: raw ? JSON.parse(raw) : undefined }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  return { calls, url: `http://127.0.0.1:${server.address().port}` };
}

test("capabilities provides local memory command inventory without a personal token", async () => {
  process.env.MEMOREX_OFFLINE = "0";
  delete process.env.HUB_AGENT_TOKEN;
  delete process.env.HUB_AGENT_URL;
  const output = await runExtra("capabilities");
  assert.equal(output.handled, true);
  assert.ok(output.result.memory.commands.includes("recall"));
  assert.ok(output.result.memory.commands.includes("related"));
  assert.equal(output.result.personal, undefined);
});

test("personal capabilities and agent action use the configured trusted gateway", async (t) => {
  const { calls, url } = await fixture(t);
  process.env.HUB_AGENT_URL = url;
  process.env.HUB_AGENT_TOKEN = "actor-token";
  process.env.HUB_AGENT_TRUSTED_ORIGIN = new URL(url).origin;
  t.after(() => {
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TOKEN;
    delete process.env.HUB_AGENT_TRUSTED_ORIGIN;
  });
  const discovered = await runExtra("capabilities");
  assert.equal(discovered.result.personal.actor, "test-actor");
  const invoked = await runExtra("agent", ["knowledge", "search"], { "args-json": '{"query":"decisions"}' });
  assert.deepEqual(invoked.result.body, { action: "search", args: { query: "decisions" } });
  assert.equal(calls[0].authorization, "Bearer actor-token");
  assert.equal(calls[1].url, "/tools/knowledge");
});

test("batch accepts bounded read-only memory and personal calls", async (t) => {
  const { calls, url } = await fixture(t);
  process.env.HUB_AGENT_URL = url;
  process.env.HUB_AGENT_TOKEN = "actor-token";
  delete process.env.HUB_AGENT_TRUSTED_ORIGIN;
  t.after(() => {
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TOKEN;
  });
  const memoryCalls = [];
  const result = await runExtra("batch", [], {
    "input-json": JSON.stringify([["recall", "project decisions", "--limit", "2"], {
      tool: "knowledge", action: "search", args: { query: "project" },
    }]),
  }, async (argv) => {
    memoryCalls.push(argv);
    return { memory: true };
  });
  assert.equal(result.result.count, 2);
  assert.deepEqual(memoryCalls, [["recall", "project decisions", "--limit", "2"]]);
  assert.equal(calls.length, 1);
  await assert.rejects(runExtra("batch", [], { "input-json": JSON.stringify([["store", "secret"]]) }, async () => ({})), /not read-only/);
  assert.ok(EXTRA_READ_ONLY.memory.includes("history"));
  assert.ok(EXTRA_READ_ONLY.memory.includes("related"));
  await assert.rejects(runExtra("batch", [], { "input-json": JSON.stringify([{ tool: "work", action: "create", args: {} }]) }), /not an approved read-only/);
});

test("trusted origin must match exactly and cannot authorize another URL", async (t) => {
  const { url } = await fixture(t);
  process.env.HUB_AGENT_URL = "http://127.0.0.1:9999";
  process.env.HUB_AGENT_TRUSTED_ORIGIN = url;
  process.env.HUB_AGENT_TOKEN = "secret";
  t.after(() => {
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TRUSTED_ORIGIN;
    delete process.env.HUB_AGENT_TOKEN;
  });
  await assert.rejects(runExtra("capabilities"), /does not match/);
});

test("offline mode rejects personal calls and does not reach the gateway", async () => {
  process.env.MEMOREX_OFFLINE = "1";
  process.env.HUB_AGENT_URL = "http://127.0.0.1:1";
  process.env.HUB_AGENT_TOKEN = "actor-token";
  try {
    const capabilities = await runExtra("capabilities");
    assert.equal(capabilities.result.personal.offline, true);
    await assert.rejects(runExtra("agent", ["knowledge", "search"], { "args-json": "{}" }), /offline mode/);
    await assert.rejects(runExtra("batch", [], { "input-json": JSON.stringify([{ tool: "knowledge", action: "search", args: { query: "x" } }]) }), /offline mode/);
  } finally {
    delete process.env.MEMOREX_OFFLINE;
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TOKEN;
  }
});

test("batch executes read-only calls concurrently with bounded concurrency and preserves input order", async (t) => {
  let inFlight = 0;
  let maxConcurrent = 0;
  const delays = [90, 20, 70, 10, 80, 60, 15, 50, 5, 30];
  const server = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = raw ? JSON.parse(raw) : {};
    const id = body.args?.id ?? 0;
    inFlight += 1;
    if (inFlight > maxConcurrent) maxConcurrent = inFlight;
    await new Promise((resolve) => setTimeout(resolve, delays[id] ?? 10));
    inFlight -= 1;
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ id, ok: true }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const url = `http://127.0.0.1:${server.address().port}`;
  process.env.HUB_AGENT_URL = url;
  process.env.HUB_AGENT_TOKEN = "actor-token";
  delete process.env.HUB_AGENT_TRUSTED_ORIGIN;
  delete process.env.MEMOREX_OFFLINE;
  t.after(() => {
    server.close();
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TOKEN;
  });

  const input = Array.from({ length: 10 }, (_, i) => (
    i % 2 === 0
      ? { tool: "knowledge", action: "search", args: { id: i } }
      : ["recall", `query-${i}`]
  ));

  const output = await runExtra("batch", [], {
    "input-json": JSON.stringify(input),
  }, async (argv) => {
    const id = Number(argv[1].split("-")[1]);
    inFlight += 1;
    if (inFlight > maxConcurrent) maxConcurrent = inFlight;
    await new Promise((resolve) => setTimeout(resolve, delays[id]));
    inFlight -= 1;
    return { id, memory: true };
  });

  assert.equal(output.result.count, 10);
  assert.ok(maxConcurrent > 1, `expected concurrent execution, got maxConcurrent=${maxConcurrent}`);
  assert.ok(maxConcurrent <= 5, `expected bounded concurrency <= 5, got maxConcurrent=${maxConcurrent}`);
  assert.deepEqual(
    output.result.results.map((entry) => ({ index: entry.index, id: entry.result.id })),
    Array.from({ length: 10 }, (_, i) => ({ index: i + 1, id: i })),
  );
});

test("batch validates all items upfront before starting any call", async (t) => {
  const { calls, url } = await fixture(t);
  process.env.HUB_AGENT_URL = url;
  process.env.HUB_AGENT_TOKEN = "actor-token";
  delete process.env.HUB_AGENT_TRUSTED_ORIGIN;
  delete process.env.MEMOREX_OFFLINE;
  t.after(() => {
    delete process.env.HUB_AGENT_URL;
    delete process.env.HUB_AGENT_TOKEN;
    delete process.env.MEMOREX_OFFLINE;
  });

  let memoryInvocations = 0;
  const runMemory = async () => {
    memoryInvocations += 1;
    return { ok: true };
  };

  // Invalid later memory command prevents earlier valid items from running.
  await assert.rejects(
    runExtra("batch", [], {
      "input-json": JSON.stringify([
        ["recall", "first"],
        { tool: "knowledge", action: "search", args: { query: "second" } },
        ["store", "not allowed"],
      ]),
    }, runMemory),
    /not read-only/,
  );
  assert.equal(memoryInvocations, 0);
  assert.equal(calls.length, 0);

  // Blocked credential flag in later item prevents earlier items from running.
  await assert.rejects(
    runExtra("batch", [], {
      "input-json": JSON.stringify([
        ["recall", "first"],
        ["recall", "second", "--token", "override"],
      ]),
    }, runMemory),
    /cannot override gateway credentials/,
  );
  assert.equal(memoryInvocations, 0);

  // Oversized personal args in later item prevents earlier items from running.
  await assert.rejects(
    runExtra("batch", [], {
      "input-json": JSON.stringify([
        ["recall", "first"],
        { tool: "knowledge", action: "search", args: { query: "x".repeat(512 * 1024) } },
      ]),
    }, runMemory),
    /exceeded 512 KiB/,
  );
  assert.equal(memoryInvocations, 0);
  assert.equal(calls.length, 0);

  // Offline mode with personal item rejects before earlier memory items execute.
  process.env.MEMOREX_OFFLINE = "1";
  await assert.rejects(
    runExtra("batch", [], {
      "input-json": JSON.stringify([
        ["recall", "first"],
        { tool: "knowledge", action: "search", args: { query: "second" } },
      ]),
    }, runMemory),
    /offline mode/,
  );
  assert.equal(memoryInvocations, 0);
  assert.equal(calls.length, 0);
});

test("batch fails fast on rejection, stops claiming queued items, and avoids unhandled rejections", async () => {
  const started = [];
  const unhandled = [];
  const onUnhandled = (reason) => unhandled.push(reason);
  process.on("unhandledRejection", onUnhandled);
  try {
    const input = Array.from({ length: 10 }, (_, i) => ["recall", `item-${i}`]);
    await assert.rejects(
      runExtra("batch", [], { "input-json": JSON.stringify(input) }, async (argv) => {
        const id = Number(argv[1].split("-")[1]);
        started.push(id);
        if (id === 1) {
          await new Promise((resolve) => setTimeout(resolve, 10));
          throw new Error("item 1 boom");
        }
        if (id === 2) {
          await new Promise((resolve) => setTimeout(resolve, 40));
          throw new Error("item 2 secondary boom");
        }
        await new Promise((resolve) => setTimeout(resolve, 50));
        return { id };
      }),
      /item 1 boom/,
    );
    // Allow a tick to confirm no stray unhandled rejections escape after rejection.
    await new Promise((resolve) => setTimeout(resolve, 20));
    assert.equal(unhandled.length, 0);
    assert.ok(started.length <= 5, `expected queued items not to start after failure, started=${started.length}`);
  } finally {
    process.off("unhandledRejection", onUnhandled);
  }
});

test("batch enforces MAX_BATCH_RESULT_BYTES across concurrent items and stops claiming queued items", async () => {
  const started = [];
  const chunk = "a".repeat(700 * 1024);
  const input = Array.from({ length: 10 }, (_, i) => ["recall", `big-${i}`]);
  await assert.rejects(
    runExtra("batch", [], { "input-json": JSON.stringify(input) }, async (argv) => {
      const id = Number(argv[1].split("-")[1]);
      started.push(id);
      await new Promise((resolve) => setTimeout(resolve, 15 + id * 5));
      return { id, data: chunk };
    }),
    /batch results exceeded 2 MiB/,
  );
  assert.ok(started.length < 10, `expected worker pool to stop before starting all 10 items, started=${started.length}`);
});

test("inferredProject caches git project lookups and negative null results by cwd", async (t) => {
  const dirA = await mkdtemp(path.join(os.tmpdir(), "memorex-proj-a-"));
  const dirB = await mkdtemp(path.join(os.tmpdir(), "memorex-proj-b-"));
  t.after(async () => {
    resetInferredProjectCache();
    await rm(dirA, { recursive: true, force: true });
    await rm(dirB, { recursive: true, force: true });
  });

  resetInferredProjectCache();

  // Outside a Git repo: caches negative null result.
  assert.equal(inferredProject(dirA), null);
  await execFileAsync("git", ["init", "-q", dirA]);
  // Still returns cached null without re-running git.
  assert.equal(inferredProject(dirA), null);

  // Resetting cache picks up the newly initialized repository.
  resetInferredProjectCache();
  assert.equal(inferredProject(dirA), path.basename(dirA));

  // Positive lookup is also cached even if .git is removed.
  await rm(path.join(dirA, ".git"), { recursive: true, force: true });
  assert.equal(inferredProject(dirA), path.basename(dirA));

  // Distinct cwd is isolated in the cache.
  assert.equal(inferredProject(dirB), null);
  await execFileAsync("git", ["init", "-q", dirB]);
  resetInferredProjectCache();
  assert.equal(inferredProject(dirA), null);
  assert.equal(inferredProject(dirB), path.basename(dirB));

  // Works from nested subdirectories inside a .git directory repo.
  const nested = path.join(dirB, "packages", "app");
  await mkdir(nested, { recursive: true });
  assert.equal(inferredProject(nested), path.basename(dirB));
});

test("inferredProject reads the origin URL the way Git does", async (t) => {
  const repoDir = await mkdtemp(path.join(os.tmpdir(), "memorex-config-"));
  t.after(async () => {
    resetInferredProjectCache();
    await rm(repoDir, { recursive: true, force: true });
  });
  await execFileAsync("git", ["init", "-q", repoDir]);

  const url = "https://example.com/team/real-name.git";
  for (const [label, config] of Object.entries({
    "quoted URL": `[remote "origin"]\n\turl = "${url}"\n`,
    "inline comment": `[remote "origin"]\n\turl = ${url} # mirror\n`,
    "letter case": `[Remote "origin"]\n\tURL = ${url}\n`,
    "bracket in an earlier value": `[remote "origin"]\n\tfetch = +refs/heads/[ab]*:refs/remotes/origin/*\n\turl = ${url}\n`,
    "url on the section line": `[remote "origin"] url = ${url}\n`,
    "line continuation": `[remote "origin"]\n\turl = https://example.com/team/\\\nreal-name.git\n`,
    "repeated url": `[remote "origin"]\n\turl = https://example.com/team/old-name.git\n\turl = ${url}\n`,
  })) {
    await writeFile(path.join(repoDir, ".git", "config"), `[core]\n\trepositoryformatversion = 0\n${config}`);
    resetInferredProjectCache();
    assert.equal(inferredProject(repoDir), "real-name", label);
  }
});

test("inferredProject names a linked worktree after its main checkout", async (t) => {
  const repoDir = await mkdtemp(path.join(os.tmpdir(), "memorex-wt-repo-"));
  const wtParent = await mkdtemp(path.join(os.tmpdir(), "memorex-wt-parent-"));
  const wtDir = path.join(wtParent, "feature-branch");
  t.after(async () => {
    resetInferredProjectCache();
    await rm(repoDir, { recursive: true, force: true });
    await rm(wtParent, { recursive: true, force: true });
  });

  await execFileAsync("git", ["init", "-q", repoDir]);
  await execFileAsync("git", ["-C", repoDir, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-q", "-m", "init"]);
  await execFileAsync("git", ["-C", repoDir, "worktree", "add", "-q", "-b", "wt", wtDir]);

  resetInferredProjectCache();
  assert.equal(inferredProject(wtDir), path.basename(repoDir));

  for (const url of ["git@example.com:team/real-name.git", "https://example.com/team/real-name/"]) {
    await execFileAsync("git", ["-C", repoDir, "config", "remote.origin.url", url]);
    resetInferredProjectCache();
    assert.equal(inferredProject(wtDir), "real-name");
    assert.equal(inferredProject(repoDir), "real-name");
  }
});

test("COMMAND_OPTIONS stays in parity with EXTRA_READ_ONLY.memory and capabilities writeCommands", async () => {
  process.env.MEMOREX_OFFLINE = "0";
  delete process.env.HUB_AGENT_TOKEN;
  delete process.env.HUB_AGENT_URL;

  const output = await runExtra("capabilities");
  const readCommands = output.result.memory.commands;
  const writeCommands = output.result.memory.writeCommands;
  const metaCommands = ["capabilities", "agent", "batch", "offline"];

  assert.deepEqual(readCommands, EXTRA_READ_ONLY.memory);
  assert.ok(readCommands.includes("related"));

  const readSet = new Set(readCommands);
  const writeSet = new Set(writeCommands);
  const metaSet = new Set(metaCommands);

  for (const cmd of readSet) {
    assert.ok(!writeSet.has(cmd), `command ${cmd} should not be in both read and write lists`);
    assert.ok(!metaSet.has(cmd), `command ${cmd} should not be in both read and meta lists`);
  }
  for (const cmd of writeSet) {
    assert.ok(!metaSet.has(cmd), `command ${cmd} should not be in both write and meta lists`);
  }

  const allClassified = [...readSet, ...writeSet, ...metaSet].sort();
  const allRegistered = Object.keys(COMMAND_OPTIONS).sort();
  assert.deepEqual(allClassified, allRegistered);
});

test("CLI capabilities lists related and batch executes related with options and max-tokens", async (t) => {
  const requests = [];
  const server = createServer((req, res) => {
    requests.push({ method: req.method, url: req.url, authorization: req.headers.authorization });
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({
      requested: { category: "agent", id: "42" },
      related_to: [
        { category: "code", id: "7", document: "Rotation helper", lifecycle_status: "active" },
        { category: "agent", id: "8", inactive: true },
      ],
      referenced_by: [
        { category: "agent", id: "55", document: "Follow-up ADR", lifecycle_status: "active" },
      ],
      truncated: false,
    }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());

  const env = {
    ...process.env,
    MEMOREX_URL: `http://127.0.0.1:${server.address().port}`,
    MEMOREX_TOKEN: "test-token",
    MEMOREX_OFFLINE: "0",
  };
  delete env.HUB_AGENT_TOKEN;
  delete env.HUB_AGENT_URL;

  const capOut = await execFileAsync(process.execPath, [cliPath, "capabilities", "--json"], { env });
  const capJson = JSON.parse(capOut.stdout);
  assert.ok(capJson.memory.commands.includes("related"));

  const batchInput = JSON.stringify([
    ["related", "agent", "42", "--limit", "5", "--inactive", "--max-tokens", "500"],
  ]);
  const batchOut = await execFileAsync(
    process.execPath,
    [cliPath, "batch", "--input-json", batchInput],
    { env },
  );
  const batchJson = JSON.parse(batchOut.stdout);
  assert.equal(batchJson.count, 1);
  assert.equal(batchJson.results[0].index, 1);
  assert.deepEqual(batchJson.results[0].result.requested, { category: "agent", id: "42" });
  assert.equal(batchJson.results[0].result.related_to.length, 2);
  assert.deepEqual(requests, [{
    method: "GET",
    url: "/v1/memories/agent/42/related?limit=5&include_inactive=true",
    authorization: "Bearer test-token",
  }]);

  // Moderate --max-tokens budget truncates related_to/referenced_by instead of failing.
  const moderateInput = JSON.stringify([
    ["related", "agent", "42", "--max-tokens", "55"],
  ]);
  const moderateOut = await execFileAsync(
    process.execPath,
    [cliPath, "batch", "--input-json", moderateInput],
    { env },
  );
  const moderateJson = JSON.parse(moderateOut.stdout);
  assert.equal(moderateJson.results[0].result.truncated, true);
  assert.ok(moderateJson.results[0].result.omitted_count > 0);
  const keptLinks = moderateJson.results[0].result.related_to.length
    + moderateJson.results[0].result.referenced_by.length;
  assert.equal(moderateJson.results[0].result.omitted_count, 3 - keptLinks);

  // Impossibly tight --max-tokens budget rejects when metadata itself cannot fit.
  const tightInput = JSON.stringify([
    ["related", "agent", "42", "--max-tokens", "5"],
  ]);
  await assert.rejects(
    execFileAsync(process.execPath, [cliPath, "batch", "--input-json", tightInput], { env }),
    (err) => err.code === 1 && /increase --max-tokens to fit result metadata/.test(err.stderr),
  );
});

test("batched related still rejects credential overrides and batch-only output flags", async (t) => {
  let requestCount = 0;
  const server = createServer((_req, res) => {
    requestCount += 1;
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end("{}");
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());

  const env = {
    ...process.env,
    MEMOREX_URL: `http://127.0.0.1:${server.address().port}`,
    MEMOREX_TOKEN: "test-token",
    MEMOREX_OFFLINE: "0",
  };

  for (const args of [
    ["related", "agent", "42", "--url", "http://127.0.0.1:9999"],
    ["related", "agent", "42", "--token", "other-token"],
    ["related", "agent", "42", "--mail-token", "other-mail-token"],
  ]) {
    await assert.rejects(
      execFileAsync(process.execPath, [cliPath, "batch", "--input-json", JSON.stringify([args])], { env }),
      (err) => err.code === 1 && /cannot override gateway credentials or URLs/.test(err.stderr),
    );
  }

  for (const args of [
    ["related", "agent", "42", "--format", "text"],
    ["related", "agent", "42", "--json"],
  ]) {
    await assert.rejects(
      execFileAsync(process.execPath, [cliPath, "batch", "--input-json", JSON.stringify([args])], { env }),
      (err) => err.code === 1 && /set format and agent profile on the batch command/.test(err.stderr),
    );
  }

  assert.equal(requestCount, 0);
});

test("offline mode still lists related in capabilities and rejects uncached batched related without network", async (t) => {
  let requestCount = 0;
  const server = createServer((_req, res) => {
    requestCount += 1;
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end("{}");
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const cacheDir = await mkdtemp(path.join(os.tmpdir(), "memorex-offline-related-"));
  t.after(async () => {
    server.close();
    await rm(cacheDir, { recursive: true, force: true });
  });

  const env = {
    ...process.env,
    MEMOREX_URL: `http://127.0.0.1:${server.address().port}`,
    MEMOREX_TOKEN: "test-token",
    MEMOREX_OFFLINE: "1",
    MEMOREX_CACHE_DIR: cacheDir,
    MEMOREX_CACHE_TTL_SEC: "60",
  };
  delete env.HUB_AGENT_TOKEN;
  delete env.HUB_AGENT_URL;

  const capOut = await execFileAsync(process.execPath, [cliPath, "capabilities", "--json"], { env });
  const capJson = JSON.parse(capOut.stdout);
  assert.ok(capJson.memory.commands.includes("related"));
  assert.equal(capJson.personal.offline, true);

  await assert.rejects(
    execFileAsync(
      process.execPath,
      [cliPath, "batch", "--input-json", JSON.stringify([["related", "agent", "42"]])],
      { env },
    ),
    (err) => err.code === 1 && /no eligible cached result or store operation; no network request was made/.test(err.stderr),
  );
  assert.equal(requestCount, 0);
});
