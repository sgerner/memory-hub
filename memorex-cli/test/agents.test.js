import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import fs from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const CLI = fileURLToPath(new URL("../bin/memorex.js", import.meta.url));
const SECRET = "fake-secret-token-123";
const PLUGIN = '[plugins."memory-hub@personal"]\nenabled = true\n';
const TRUST = '[hooks.state."memory-hub@personal:hooks/hooks.json:user_prompt_submit:0:0"]\n';
const CACHE = "plugins/cache/personal/memory-hub/0.1.0/hooks/memory-hub-hook.mjs";

async function fixture(t, respond) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "memorex-agents-test-"));
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    const [status, body] = respond?.() ?? [200, { memories: [] }];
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
  const run = (env = {}, args = ["doctor", "--agents"]) => new Promise((resolve) => {
    execFile(process.execPath, [CLI, ...args], {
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
