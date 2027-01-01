import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import fs from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { hookPolicy } from "../bin/agents.js";

const CLI = fileURLToPath(new URL("../bin/memorex.js", import.meta.url));
const SECRET = "fake-secret-token-123";
const PLUGIN = '[plugins."memory-hub@personal"]\nenabled = true\n';
const TRUST_PROMPT = '[hooks.state."memory-hub@personal:hooks/hooks.json:user_prompt_submit:0:0"]\n';
const TRUST_STOP = '[hooks.state."memory-hub@personal:hooks/hooks.json:stop:0:0"]\n';
const TRUST = `${TRUST_PROMPT}${TRUST_STOP}`;
const CACHE = "plugins/cache/personal/memory-hub/0.1.0/hooks/memory-hub-hook.mjs";

async function fixture(t, respond) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "memorex-agents-test-"));
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    const [status, body] = respond?.(req.url) ?? [200, { memories: [] }];
    res.writeHead(status, { "content-type": "application/json" });
    res.end(typeof body === "string" ? body : JSON.stringify(body));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    await new Promise((resolve) => server.close(resolve));
    await fs.rm(root, { recursive: true, force: true });
  });
  const write = async (file, content, mode) => {
    const target = path.join(root, file);
    await fs.mkdir(path.dirname(target), { recursive: true });
    await fs.writeFile(target, typeof content === "string" ? content : JSON.stringify(content), { mode });
  };
  const install = (...commands) => Promise.all(commands.map((name) => write(`bin/${name}`, "#!/bin/sh\n", 0o755)));
  const run = (env = {}, args = ["doctor", "--agents"], { cwd } = {}) => new Promise((resolve) => {
    execFile(process.execPath, [CLI, ...args], {
      ...(cwd ? { cwd } : {}),
      env: {
        HOME: root,
        PATH: path.join(root, "bin"),
        MEMOREX_CONFIG: path.join(root, "memorex.json"),
        MEMOREX_URL: `http://127.0.0.1:${server.address().port}`,
        MEMOREX_TOKEN: SECRET,
        ...env,
      },
    }, (error, stdout, stderr) => {
      assert.ok(!`${stdout}${stderr}`.includes(SECRET), "output leaked a token");
      const lines = args.includes("--agents") ? stdout.trim().split("\n").filter(Boolean).map((line) => JSON.parse(line)) : [];
      resolve({ code: error?.code ?? 0, lines, stderr });
    });
  });
  return { root, requests, write, install, run };
}

async function wireEverything({ root, write, install }) {
  await install("claude", "codex", "agy", "opencode");
  const script = "plugins/memory-hub/hooks/memory-hub-hook.mjs";
  await write(script, "current");
  const command = (event) => [{ hooks: [{ type: "command", command: `TOKEN=${SECRET} node "$HOME/${script}" ${event} claude` }] }];
  await write(".claude/settings.json", { env: { TOKEN: SECRET }, hooks: { UserPromptSubmit: command("user-prompt-submit"), Stop: command("stop") } });
  await write(".claude.json", { mcpServers: { "memory-hub": { env: { TOKEN: SECRET } } } });
  await write(".codex/config.toml", `token = "${SECRET}"\n${PLUGIN}${TRUST}trusted_hash = "${SECRET}"\n`);
  await write(`.codex/${CACHE}`, "current");
  await write("plugins/antigravity-memory-hub/hooks/memory-hub-hooks.mjs", `// ${SECRET}`);
  await write(".gemini/config/plugins/memory-hub/hooks/memory-hub-hooks.mjs", `// ${SECRET}`);
  await write(".gemini/config/mcp_config.json", { mcpServers: { "memory-hub": { env: { TOKEN: SECRET } } } });
  await write(".config/opencode/opencode.jsonc", `{
    // ${SECRET}
    "mcp": { "memory-hub": { "url": "http://example/*not-a-comment*/", "headers": { "Authorization": "${SECRET}" }, }, },
  }`);
  return root;
}

test("doctor --agents reports wired agents and their newest memory", async (t) => {
  const memory = (created_by, recorded_at) => ({ document: SECRET, metadata: { created_by, recorded_at } });
  const f = await fixture(t, () => [200, { memories: [
    memory("Codex", "2026-03-02T10:00:00Z"), memory("codex", "2026-01-01T00:00:00Z"),
    memory("antigravity", "2026-02-03T00:00:00Z"), memory("claude", "2026-04-05T00:00:00Z"),
  ] }]);
  await wireEverything(f);
  const { code, lines } = await f.run();
  assert.equal(code, 0);
  assert.deepEqual(lines, [
    { agent: "claude", hook: "ok", mcp: true, last_memory: "2026-04-05" },
    { agent: "codex", hook: "ok", mcp: true, last_memory: "2026-03-02" },
    { agent: "agy", hook: "ok", mcp: true, last_memory: "2026-02-03" },
    { agent: "opencode", hook: "unsupported", mcp: true, last_memory: null },
  ]);
  assert.equal(f.requests.length, 1);
  assert.match(f.requests[0], /^\/v1\/memories\/agent\?limit=250&/);
});

test("doctor --agents finds disabled and stale hooks in both Codex homes", async (t) => {
  const f = await fixture(t);
  await wireEverything(f);
  const custom = path.join(f.root, "custom");
  await f.write("custom/config.toml", `[features]\nhooks = false # ${SECRET}\n${PLUGIN}${TRUST}`);
  await f.write(`.codex/${CACHE}`, `old ${SECRET}`);
  await f.write(".gemini/config/plugins/memory-hub/hooks/memory-hub-hooks.mjs", "old");
  const { lines } = await f.run({ CODEX_HOME: custom });
  const [first, second] = lines.filter((line) => line.agent === "codex");
  assert.deepEqual([first.home, first.hook, first.mcp], [custom, "disabled", true]);
  assert.match(first.fix, /\[features\]/);
  assert.deepEqual([second.home, second.hook], [path.join(f.root, ".codex"), "stale"]);
  assert.equal(lines.find((line) => line.agent === "agy").hook, "stale");
});

test("doctor --agents asks Codex whether its hooks are approved", async (t) => {
  const f = await fixture(t);
  await wireEverything(f);
  const reply = (trustStatus) => f.write("bin/codex", `#!${process.execPath}
    require("node:readline").createInterface({ input: process.stdin }).on("line", (line) => {
      const { id, method } = JSON.parse(line);
      const hook = { pluginId: "memory-hub@personal", command: "${SECRET}", trustStatus: "${trustStatus}" };
      if (id) console.log(JSON.stringify({ id, result: method === "hooks/list" ? { data: [{ hooks: [hook] }] } : {} }));
    });
  `, 0o755);
  const codex = async () => (await f.run()).lines.find((line) => line.agent === "codex");
  await reply("trusted");
  assert.equal((await codex()).hook, "ok");
  await reply("modified");
  const report = await codex();
  assert.equal(report.hook, "unapproved");
  assert.match(report.fix, /^Start codex and approve/);
});

test("doctor --agents finds an MCP server inside the Antigravity plugin", async (t) => {
  const f = await fixture(t);
  await f.install("agy");
  await f.write(".gemini/config/plugins/memory-hub/mcp_config.json", { mcpServers: { "memory-hub": { env: { TOKEN: SECRET } } } });
  assert.equal((await f.run()).lines.find((line) => line.agent === "agy").mcp, true);
});

test("doctor --agents asks for Codex hook approval without a trust entry", async (t) => {
  const f = await fixture(t);
  await f.install("codex");
  await f.write(".codex/config.toml", PLUGIN);
  const { lines } = await f.run();
  assert.deepEqual(lines.map((line) => [line.agent, line.installed, line.hook]), [
    ["claude", false, undefined], ["codex", undefined, "missing"], ["agy", false, undefined], ["opencode", false, undefined],
  ]);
  assert.match(lines[1].fix, /Approve .* in Codex/);
});

test("doctor --agents survives missing and malformed config and a failing gateway", async (t) => {
  const f = await fixture(t, () => [500, SECRET]);
  await f.install("claude", "codex", "agy", "opencode");
  for (const file of [".claude/settings.json", ".claude.json", ".gemini/config/mcp_config.json", ".config/opencode/opencode.json"]) {
    await f.write(file, `{"token": "${SECRET}" oops`);
  }
  await f.write(".codex/config.toml", `[[[ ${SECRET}`);
  const { code, lines } = await f.run();
  assert.equal(code, 1);
  assert.deepEqual(lines.slice(0, 4).map((line) => [line.hook, line.mcp, line.last_memory, typeof line.fix]), [
    ["missing", false, null, "string"], ["missing", false, null, "string"],
    ["missing", false, null, "string"], ["unsupported", false, null, "string"],
  ]);
  assert.deepEqual(lines[4], { error: "memory gateway request failed (HTTP 500)" });
});

test("doctor --agents keeps unreadable gateway responses out of the error", async (t) => {
  const f = await fixture(t, () => [200, `${SECRET} is not JSON`]);
  const { code, lines } = await f.run();
  assert.equal(code, 1);
  assert.deepEqual(lines.at(-1), { error: "memory gateway unreachable or returned an invalid response" });
});

test("doctor still rejects other arguments", async (t) => {
  const f = await fixture(t);
  const { code, stderr } = await f.run({}, ["doctor", "--nope"]);
  assert.equal(code, 1);
  assert.match(stderr, /doctor accepts only profile and config selectors/);
});

test("doctor --agents falls back to /v1/overview active categories on HTTP 422", async (t) => {
  const memory = (created_by, recorded_at) => ({ document: SECRET, metadata: { created_by, recorded_at } });
  const f = await fixture(t, (url) => {
    if (url.startsWith("/v1/memories/agent?")) return [422, { detail: "unknown category" }];
    if (url === "/v1/overview?sample_limit=1&document_max_chars=1") {
      return [200, { categories: { work: { loaded: 1 }, notes: { loaded: 1 } } }];
    }
    if (url.startsWith("/v1/memories/work?")) return [200, { memories: [memory("claude", "2026-04-01T00:00:00Z")] }];
    if (url.startsWith("/v1/memories/notes?")) return [200, { memories: [memory("codex", "2026-04-06T00:00:00Z")] }];
    return [404, { detail: "not found" }];
  });
  await wireEverything(f);
  const { code, lines } = await f.run();
  assert.equal(code, 0);
  assert.equal(lines.find((line) => line.agent === "claude").last_memory, "2026-04-01");
  assert.equal(lines.find((line) => line.agent === "codex").last_memory, "2026-04-06");
  assert.equal(lines.find((line) => line.agent === "agy").last_memory, null);
  assert.deepEqual(f.requests.slice(0, 2), [
    "/v1/memories/agent?limit=250&include_inactive=true&document_max_chars=1",
    "/v1/overview?sample_limit=1&document_max_chars=1",
  ]);
  assert.equal(f.requests.length, 4);
});

test("doctor --agents handles empty overview categories and overview failures after HTTP 422", async (t) => {
  const empty = await fixture(t, (url) => {
    if (url.startsWith("/v1/memories/agent?")) return [422, { detail: "unknown category" }];
    if (url === "/v1/overview?sample_limit=1&document_max_chars=1") return [200, { categories: {} }];
    return [500, SECRET];
  });
  await wireEverything(empty);
  const emptyResult = await empty.run();
  assert.equal(emptyResult.code, 0);
  assert.equal(emptyResult.lines.find((line) => line.agent === "claude").last_memory, null);
  assert.equal(emptyResult.lines.some((line) => line.error), false);

  const failing = await fixture(t, (url) => {
    if (url.startsWith("/v1/memories/agent?")) return [422, { detail: "unknown category" }];
    if (url === "/v1/overview?sample_limit=1&document_max_chars=1") return [500, SECRET];
    return [404, {}];
  });
  await wireEverything(failing);
  const failingResult = await failing.run();
  assert.equal(failingResult.code, 1);
  assert.deepEqual(failingResult.lines.at(-1), { error: "memory gateway request failed (HTTP 500)" });
});

test("doctor --agents reads MCP only from CLAUDE_CONFIG_DIR and detects stale Claude hooks", async (t) => {
  const f = await fixture(t);
  await f.install("claude");
  const configDir = path.join(f.root, "custom-claude");
  const source = "plugins/memory-hub/hooks/memory-hub-hook.mjs";
  const installed = "custom-hooks/memory-hub-hook.mjs";
  await f.write(source, "current");
  await f.write(installed, "current");
  const command = (event) => [{ hooks: [{ type: "command", command: `node "${path.join(f.root, installed)}" ${event} claude` }] }];
  await f.write("custom-claude/settings.json", { hooks: { UserPromptSubmit: command("user-prompt-submit"), Stop: command("stop") } });
  await f.write("custom-claude/.claude.json", { mcpServers: { "memory-hub": { env: { TOKEN: SECRET } } } });

  let claude = (await f.run({ CLAUDE_CONFIG_DIR: configDir })).lines.find((line) => line.agent === "claude");
  assert.deepEqual([claude.hook, claude.mcp, claude.fix], ["ok", true, undefined]);

  // A server registered only in ~/.claude.json is invisible to Claude under CLAUDE_CONFIG_DIR.
  await f.write("custom-claude/.claude.json", { mcpServers: {} });
  await f.write(".claude.json", { mcpServers: { "memory-hub": { env: { TOKEN: SECRET } } } });
  claude = (await f.run({ CLAUDE_CONFIG_DIR: configDir })).lines.find((line) => line.agent === "claude");
  assert.deepEqual([claude.hook, claude.mcp], ["ok", false]);

  // Stale Stop or UserPromptSubmit hook reports hook: "stale" with a reinstall hint.
  await f.write(installed, "outdated");
  claude = (await f.run({ CLAUDE_CONFIG_DIR: configDir })).lines.find((line) => line.agent === "claude");
  assert.equal(claude.hook, "stale");
  assert.match(claude.fix, /Reinstall/i);
});

test("doctor --agents compares hooks against MEMORY_HUB_INSTALL_BASE", async (t) => {
  const f = await fixture(t);
  await wireEverything(f);
  const installBase = path.join(f.root, "custom-base");
  await f.write("custom-base/plugins/memory-hub/hooks/memory-hub-hook.mjs", "newer-hook");
  await f.write("custom-base/plugins/antigravity-memory-hub/hooks/memory-hub-hooks.mjs", "newer-agy-hook");

  const { code, lines } = await f.run({ MEMORY_HUB_INSTALL_BASE: installBase });
  assert.equal(code, 0);
  assert.equal(lines.find((line) => line.agent === "claude").hook, "stale");
  assert.equal(lines.find((line) => line.agent === "codex").hook, "stale");
  assert.equal(lines.find((line) => line.agent === "agy").hook, "stale");

  // Missing source plugins under custom install base still report "ok" when installed copies exist.
  const emptyBase = path.join(f.root, "empty-base");
  const okLines = (await f.run({ MEMORY_HUB_INSTALL_BASE: emptyBase })).lines;
  assert.equal(okLines.find((line) => line.agent === "claude").hook, "ok");
  assert.equal(okLines.find((line) => line.agent === "codex").hook, "ok");
  assert.equal(okLines.find((line) => line.agent === "agy").hook, "ok");
});

test("doctor --agents checks Codex Stop hook trust for missing and disabled entries", async (t) => {
  const f = await fixture(t);
  await wireEverything(f);

  // Missing Stop hook trust entry
  await f.write(".codex/config.toml", `${PLUGIN}${TRUST_PROMPT}`);
  let codex = (await f.run()).lines.find((line) => line.agent === "codex");
  assert.equal(codex.hook, "missing");
  assert.match(codex.fix, /Approve .* in Codex/);

  // Disabled Stop hook trust entry
  await f.write(".codex/config.toml", `${PLUGIN}${TRUST_PROMPT}${TRUST_STOP}enabled = false\n`);
  codex = (await f.run()).lines.find((line) => line.agent === "codex");
  assert.equal(codex.hook, "disabled");
  assert.match(codex.fix, /Enable .* in Codex/);
});

test("doctor --agents normalizes epoch second and millisecond timestamps and ignores empty/boolean values", async (t) => {
  const memory = (created_by, recorded_at) => ({ document: SECRET, metadata: { created_by, recorded_at } });
  const f = await fixture(t, () => [200, { memories: [
    memory("claude", 1700000000),
    memory("codex", 1704067200000),
    memory("agy", "1706745600000"),
    memory("opencode", ""),
    memory("opencode", null),
    memory("opencode", false),
    memory("opencode", true),
  ] }]);
  await wireEverything(f);
  const { code, lines } = await f.run();
  assert.equal(code, 0);
  assert.equal(lines.find((line) => line.agent === "claude").last_memory, "2023-11-14");
  assert.equal(lines.find((line) => line.agent === "codex").last_memory, "2024-01-01");
  assert.equal(lines.find((line) => line.agent === "agy").last_memory, "2024-02-01");
  assert.equal(lines.find((line) => line.agent === "opencode").last_memory, null);
});

test("doctor --agents surfaces MEMORY_HUB_HOOK_MODE overrides and fail-closed values without leaking secrets", async (t) => {
  const f = await fixture(t);
  await wireEverything(f);
  const workdir = path.join(f.root, "workspace");
  await fs.mkdir(workdir, { recursive: true });

  // Explicit auto and whitespace-only values preserve default healthy NDJSON output.
  for (const mode of ["auto", "  AUTO  ", "   "]) {
    const { code, lines } = await f.run({ MEMORY_HUB_HOOK_MODE: mode }, ["doctor", "--agents"], { cwd: workdir });
    assert.equal(code, 0);
    assert.deepEqual(lines, [
      { agent: "claude", hook: "ok", mcp: true, last_memory: null },
      { agent: "codex", hook: "ok", mcp: true, last_memory: null },
      { agent: "agy", hook: "ok", mcp: true, last_memory: null },
      { agent: "opencode", hook: "unsupported", mcp: true, last_memory: null },
    ]);
  }

  // Valid non-auto modes attach hook_mode, hook_opt_out, and fix to hook-capable agents only.
  for (const [raw, expectedMode, fixPattern] of [
    ["off", "off", /MEMORY_HUB_HOOK_MODE=off disables automatic hooks/],
    ["RECALL-ONLY", "recall-only", /MEMORY_HUB_HOOK_MODE=recall-only disables automatic memory saves/],
    [" save-only ", "save-only", /MEMORY_HUB_HOOK_MODE=save-only disables automatic recall/],
  ]) {
    const { code, lines } = await f.run({ MEMORY_HUB_HOOK_MODE: raw }, ["doctor", "--agents"], { cwd: workdir });
    assert.equal(code, 0);
    for (const agent of ["claude", "codex", "agy"]) {
      const report = lines.find((line) => line.agent === agent);
      assert.equal(report.hook, "ok");
      assert.equal(report.hook_mode, expectedMode);
      assert.equal(report.hook_opt_out, "env");
      assert.equal(report.ignore_file, undefined);
      assert.match(report.fix, fixPattern);
    }
    assert.deepEqual(lines.find((line) => line.agent === "opencode"), {
      agent: "opencode", hook: "unsupported", mcp: true, last_memory: null,
    });
  }

  // Unrecognized value fails closed to off without echoing the raw secret-bearing env value.
  const failClosed = await f.run({ MEMORY_HUB_HOOK_MODE: `bogus-${SECRET}` }, ["doctor", "--agents"], { cwd: workdir });
  assert.equal(failClosed.code, 0);
  for (const agent of ["claude", "codex", "agy"]) {
    const report = failClosed.lines.find((line) => line.agent === agent);
    assert.equal(report.hook, "ok");
    assert.equal(report.hook_mode, "off");
    assert.equal(report.hook_opt_out, "invalid_hook_mode");
    assert.match(report.fix, /unrecognized value \(failed closed to off\)/);
  }
  assert.deepEqual(failClosed.lines.find((line) => line.agent === "opencode"), {
    agent: "opencode", hook: "unsupported", mcp: true, last_memory: null,
  });

  // Higher-priority wiring errors keep their wiring fix while still surfacing opt-out fields.
  await f.write(`.codex/${CACHE}`, "stale-copy");
  const withWiringError = await f.run({ MEMORY_HUB_HOOK_MODE: "off" }, ["doctor", "--agents"], { cwd: workdir });
  const codex = withWiringError.lines.find((line) => line.agent === "codex");
  assert.equal(codex.hook, "stale");
  assert.equal(codex.hook_mode, "off");
  assert.equal(codex.hook_opt_out, "env");
  assert.match(codex.fix, /Reinstall the memory-hub plugin in Codex/);
});

test("doctor --agents reads literal hook mode from XDG and home agent.env without executing it", async (t) => {
  const f = await fixture(t);
  await wireEverything(f);
  const workdir = path.join(f.root, "workspace");
  const canaryFile = path.join(f.root, "agent-env-sourced");
  await fs.mkdir(workdir, { recursive: true });

  const configs = [
    {
      configDir: path.join(f.root, "custom-config"),
      env: { XDG_CONFIG_HOME: path.join(f.root, "custom-config") },
    },
    {
      configDir: path.join(f.root, ".config"),
      env: {},
    },
  ];
  for (const { configDir, env } of configs) {
    const relativeEnvFile = path.relative(f.root, path.join(configDir, "memory-hub", "agent.env"));
    await f.write(
      relativeEnvFile,
      [
        `touch "${canaryFile}"`,
        "export MEMORY_HUB_HOOK_MODE='recall-only'",
        `export MEMORY_GATEWAY_TOKEN='${SECRET}'`,
        "",
      ].join("\n"),
    );

    const { code, lines } = await f.run(env, ["doctor", "--agents"], { cwd: workdir });
    assert.equal(code, 0);
    for (const agent of ["claude", "codex", "agy"]) {
      const report = lines.find((line) => line.agent === agent);
      assert.equal(report.hook_mode, "recall-only");
      assert.equal(report.hook_opt_out, "agent_env");
      assert.match(report.fix, /agent\.env disables automatic memory saves/);
    }
    assert.equal(await fs.access(canaryFile).then(() => true, () => false), false);
  }
});

test("doctor --agents detects ancestor .memory-hub-ignore files and respects .git boundaries", async (t) => {
  const f = await fixture(t);
  await wireEverything(f);

  // Ancestor .memory-hub-ignore file (with a secret inside to verify contents are never read).
  const repo = path.join(f.root, "repo");
  const nested = path.join(repo, "packages", "app");
  await fs.mkdir(nested, { recursive: true });
  await f.write("repo/.memory-hub-ignore", `${SECRET}\n`);
  const expectedIgnore = path.join(await fs.realpath(repo), ".memory-hub-ignore");

  const ancestorRun = await f.run({}, ["doctor", "--agents"], { cwd: nested });
  assert.equal(ancestorRun.code, 0);
  for (const agent of ["claude", "codex", "agy"]) {
    const report = ancestorRun.lines.find((line) => line.agent === agent);
    assert.equal(report.hook, "ok");
    assert.equal(report.hook_mode, "off");
    assert.equal(report.hook_opt_out, "ignore_file");
    assert.equal(report.ignore_file, expectedIgnore);
    assert.match(report.fix, /\.memory-hub-ignore opts this workspace out/);
  }
  assert.deepEqual(ancestorRun.lines.find((line) => line.agent === "opencode"), {
    agent: "opencode", hook: "unsupported", mcp: true, last_memory: null,
  });

  // .memory-hub-ignore overrides recall-only to effective mode off.
  const combinedRun = await f.run({ MEMORY_HUB_HOOK_MODE: "recall-only" }, ["doctor", "--agents"], { cwd: nested });
  const claudeCombined = combinedRun.lines.find((line) => line.agent === "claude");
  assert.equal(claudeCombined.hook_mode, "off");
  assert.equal(claudeCombined.hook_opt_out, "ignore_file");
  assert.equal(claudeCombined.ignore_file, expectedIgnore);

  // A directory named .memory-hub-ignore is ignored and does not trigger opt-out.
  const dirIgnoreRepo = path.join(f.root, "dir-ignore-repo");
  await fs.mkdir(path.join(dirIgnoreRepo, ".git"), { recursive: true });
  await fs.mkdir(path.join(dirIgnoreRepo, ".memory-hub-ignore"), { recursive: true });
  const dirIgnoreSub = path.join(dirIgnoreRepo, "sub");
  await fs.mkdir(dirIgnoreSub, { recursive: true });
  const dirIgnoreRun = await f.run({}, ["doctor", "--agents"], { cwd: dirIgnoreSub });
  assert.deepEqual(dirIgnoreRun.lines.find((line) => line.agent === "claude"), {
    agent: "claude", hook: "ok", mcp: true, last_memory: null,
  });

  // A .git directory stops the upward walk before reaching a parent .memory-hub-ignore.
  const parentWithIgnore = path.join(f.root, "parent-ignore");
  await f.write("parent-ignore/.memory-hub-ignore", "");
  const childGitDir = path.join(parentWithIgnore, "child-repo", "src");
  await fs.mkdir(path.join(parentWithIgnore, "child-repo", ".git"), { recursive: true });
  await fs.mkdir(childGitDir, { recursive: true });
  const gitDirStopRun = await f.run({}, ["doctor", "--agents"], { cwd: childGitDir });
  assert.deepEqual(gitDirStopRun.lines.find((line) => line.agent === "claude"), {
    agent: "claude", hook: "ok", mcp: true, last_memory: null,
  });

  // A .git file (used by Git worktrees) also stops the upward walk,
  // while .memory-hub-ignore in the same directory as .git is still detected.
  const worktree = path.join(parentWithIgnore, "worktree");
  const worktreeSub = path.join(worktree, "nested");
  await fs.mkdir(worktreeSub, { recursive: true });
  await f.write("parent-ignore/worktree/.git", "gitdir: ../child-repo/.git/worktrees/worktree\n");
  const worktreeStopRun = await f.run({}, ["doctor", "--agents"], { cwd: worktreeSub });
  assert.deepEqual(worktreeStopRun.lines.find((line) => line.agent === "claude"), {
    agent: "claude", hook: "ok", mcp: true, last_memory: null,
  });

  await f.write("parent-ignore/worktree/.memory-hub-ignore", "");
  const worktreeSameDirRun = await f.run({}, ["doctor", "--agents"], { cwd: worktreeSub });
  const worktreeClaude = worktreeSameDirRun.lines.find((line) => line.agent === "claude");
  assert.equal(worktreeClaude.hook_mode, "off");
  assert.equal(worktreeClaude.hook_opt_out, "ignore_file");
  assert.equal(worktreeClaude.ignore_file, path.join(await fs.realpath(worktree), ".memory-hub-ignore"));
});

test("doctor --agents and hookPolicy handle symlinked working directories and broken symlinks safely", async (t) => {
  const f = await fixture(t);
  await wireEverything(f);

  const realParent = path.join(f.root, "real-parent");
  const realTarget = path.join(realParent, "target-project", "sub");
  await fs.mkdir(realTarget, { recursive: true });
  await f.write("real-parent/.memory-hub-ignore", "");

  const linkDir = path.join(f.root, "links");
  await fs.mkdir(linkDir, { recursive: true });
  const symlinkedProject = path.join(linkDir, "linked-project");
  await fs.symlink(path.join(realParent, "target-project"), symlinkedProject);

  // CLI invoked with cwd inside a symlinked working directory finds the marker on its real path.
  const cliRun = await f.run({}, ["doctor", "--agents"], { cwd: path.join(symlinkedProject, "sub") });
  const claude = cliRun.lines.find((line) => line.agent === "claude");
  assert.equal(claude.hook_mode, "off");
  assert.equal(claude.hook_opt_out, "ignore_file");
  assert.equal(claude.ignore_file, path.join(await fs.realpath(realParent), ".memory-hub-ignore"));

  // Direct hookPolicy check with a logical symlink path (before realpath resolution) finds the real-path marker.
  const realPathPolicy = await hookPolicy(path.join(symlinkedProject, "sub"), {});
  assert.equal(realPathPolicy.mode, "off");
  assert.equal(realPathPolicy.optOut, "ignore_file");
  assert.equal(realPathPolicy.ignoreFile, path.join(await fs.realpath(realParent), ".memory-hub-ignore"));

  // Broken symlink path does not throw and defaults cleanly to auto.
  const brokenLink = path.join(linkDir, "broken-link");
  await fs.symlink(path.join(f.root, "does-not-exist"), brokenLink);
  const brokenPolicy = await hookPolicy(brokenLink, {});
  assert.deepEqual(brokenPolicy, { mode: "auto" });
});
