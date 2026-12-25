import { test } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:http";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import { runExtra, EXTRA_READ_ONLY } from "../bin/extra.js";
import { inferredProject, resetInferredProjectCache } from "../bin/memorex.js";

const execFileAsync = promisify(execFile);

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

test("inferredProject falls back to git for worktree .git pointer files", async (t) => {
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
  assert.equal(inferredProject(wtDir), "feature-branch");
});
