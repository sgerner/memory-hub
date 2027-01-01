// Read-only checks behind `memorex doctor --agents`.
// Agent config files hold tokens: report statuses and paths only, never file contents or parse errors.
import fs from "node:fs/promises";
import { spawn } from "node:child_process";
import { constants } from "node:fs";
import os from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";

const HOOK_NAME = "memory-hub-hook.mjs";
const HOOK_MODES = new Set(["auto", "off", "recall-only", "save-only"]);
const IGNORE_MARKER = ".memory-hub-ignore";
const CODEX_PLUGIN = 'plugins."memory-hub@personal"';
const CODEX_TRUST = [
  'hooks.state."memory-hub@personal:hooks/hooks.json:user_prompt_submit:0:0"',
  'hooks.state."memory-hub@personal:hooks/hooks.json:stop:0:0"',
];
// The newest page of memories per category; 250 is the gateway's maximum.
const OVERVIEW = "/v1/overview?sample_limit=1&document_max_chars=1";
const recentRoute = (category) => `/v1/memories/${encodeURIComponent(category)}?limit=250&include_inactive=true&document_max_chars=1`;

const home = (...parts) => path.join(os.homedir(), ...parts);
const installBase = (...parts) => path.join(process.env.MEMORY_HUB_INSTALL_BASE || os.homedir(), ...parts);
const read = (file) => fs.readFile(file, "utf8").catch(() => null);
const list = (value) => (Array.isArray(value) ? value : []);

// Parses JSON or JSONC; a missing or malformed file is null.
async function readJson(file) {
  const text = await read(file);
  if (text === null) return null;
  const strings = String.raw`("(?:\\.|[^"\\])*")`;
  try {
    return JSON.parse(text
      .replace(new RegExp(String.raw`${strings}|//.*|/\*[\s\S]*?\*/`, "g"), (_, string) => string ?? "")
      .replace(new RegExp(String.raw`${strings}|,(?=\s*[}\]])`, "g"), (_, string) => string ?? ""));
  } catch {
    return null;
  }
}

async function onPath(command) {
  const extensions = process.platform === "win32" ? [".exe", ".cmd", ".bat"] : [""];
  for (const directory of (process.env.PATH ?? "").split(path.delimiter).filter(Boolean)) {
    for (const extension of extensions) {
      const file = path.join(directory, command + extension);
      try {
        await fs.access(file, constants.X_OK);
        if ((await fs.stat(file)).isFile()) return true;
      } catch { /* not here */ }
    }
  }
  return false;
}

// "missing" without an installed copy, "stale" when it differs from the source copy.
async function compareHook(installed, source) {
  const current = await read(installed);
  if (current === null) return "missing";
  const latest = await read(source);
  return latest !== null && latest !== current ? "stale" : "ok";
}

async function hookScriptPath(groups) {
  for (const hook of list(groups).flatMap((group) => list(group?.hooks))) {
    const match = typeof hook?.command === "string"
      && hook.command.match(/"([^"]*memory-hub-hook\.mjs)"|'([^']*memory-hub-hook\.mjs)'|(\S*memory-hub-hook\.mjs)/);
    if (!match) continue;
    const script = (match[1] ?? match[2] ?? match[3]).replace(/^(~|\$HOME\b|\$\{HOME\})/, () => os.homedir());
    if (path.isAbsolute(script) && await read(script) !== null) return script;
  }
  return null;
}

async function claude() {
  const configDir = process.env.CLAUDE_CONFIG_DIR || home(".claude");
  const file = path.join(configDir, "settings.json");
  const settings = await readJson(file);
  const promptScript = await hookScriptPath(settings?.hooks?.UserPromptSubmit);
  const stopScript = await hookScriptPath(settings?.hooks?.Stop);
  let hook;
  if (!promptScript || !stopScript) hook = "missing";
  else if (settings.disableAllHooks === true) hook = "disabled";
  else {
    const source = installBase("plugins", "memory-hub", "hooks", HOOK_NAME);
    const statuses = await Promise.all([promptScript, stopScript].map((script) => compareHook(script, source)));
    hook = statuses.includes("missing") ? "missing" : statuses.includes("stale") ? "stale" : "ok";
  }
  // Claude Code reads only this file when CLAUDE_CONFIG_DIR is set, not ~/.claude.json.
  const mcpFile = path.join(process.env.CLAUDE_CONFIG_DIR || os.homedir(), ".claude.json");
  const mcp = Boolean((await readJson(mcpFile))?.mcpServers?.["memory-hub"]);
  let fix;
  if (hook === "disabled") fix = `Remove "disableAllHooks" from ${file}.`;
  else if (hook === "missing") fix = `Add ${HOOK_NAME} UserPromptSubmit and Stop hooks to ${file}, and check that the file is valid JSON and the script exists.`;
  else if (hook === "stale") fix = "Reinstall the Memory Hub hooks for Claude Code.";
  else if (!mcp) fix = "Add the memory-hub MCP server with `claude mcp add`.";
  return [{ hook, mcp, fix }];
}

// Line scan, not a TOML parser: maps "section.key" (and each section name) to its raw value.
function scanToml(text) {
  const values = new Map();
  let section = "";
  for (const line of (text ?? "").split("\n")) {
    const header = line.match(/^\s*\[+\s*(.*?)\s*\]+\s*(?:#.*)?$/);
    if (header) {
      section = header[1];
      values.set(section, true);
      continue;
    }
    const pair = line.match(/^\s*([\w.-]+)\s*=\s*([^#]*)/);
    if (pair) values.set(section ? `${section}.${pair[1]}` : pair[1], pair[2].trim());
  }
  return values;
}

// Codex refuses to run a plugin's hooks after its files change, until the user approves them again.
// Only Codex knows that state, so ask it. Returns null when it cannot say.
function codexHookTrust(directory) {
  return new Promise((resolve) => {
    const child = spawn("codex", ["app-server"], {
      env: { ...process.env, CODEX_HOME: directory },
      stdio: ["pipe", "pipe", "ignore"],
    });
    const finish = (value) => {
      clearTimeout(timer);
      child.kill();
      resolve(value);
    };
    const timer = setTimeout(finish, 10_000, null);
    const send = (message) => child.stdin.write(`${JSON.stringify(message)}\n`);
    child.on("error", () => finish(null));
    child.on("close", () => finish(null));
    child.stdin.on("error", () => {});
    createInterface({ input: child.stdout }).on("line", (line) => {
      let message;
      try {
        message = JSON.parse(line);
      } catch {
        return;
      }
      if (message?.id === 1) {
        send({ method: "initialized" });
        send({ id: 2, method: "hooks/list", params: { cwds: [directory] } });
      } else if (message?.id === 2) {
        const hooks = list(message.result?.data).flatMap((entry) => list(entry?.hooks))
          .filter((hook) => hook?.pluginId === "memory-hub@personal");
        finish(hooks.length ? hooks.every((hook) => hook.trustStatus === "trusted") : null);
      }
    });
    send({ id: 1, method: "initialize", params: { clientInfo: { name: "memorex", version: "1" } } });
  });
}

async function codexHome(directory) {
  const file = path.join(directory, "config.toml");
  const toml = scanToml(await read(file));
  const enabled = toml.get(`${CODEX_PLUGIN}.enabled`) === "true";
  const cache = path.join(directory, "plugins", "cache", "personal", "memory-hub");
  const version = (await fs.readdir(cache).catch(() => []))
    .sort((a, b) => a.localeCompare(b, undefined, { numeric: true })).at(-1);
  let hook;
  let fix;
  if (toml.get("features.hooks") === "false") {
    hook = "disabled";
    fix = `Set hooks = true under [features] in ${file}.`;
  } else if (!enabled) {
    hook = "missing";
    fix = `Install and enable the memory-hub@personal plugin in ${file}.`;
  } else if (CODEX_TRUST.some((entry) => !toml.has(entry))) {
    hook = "missing";
    fix = "Approve the memory-hub hooks in Codex.";
  } else if (CODEX_TRUST.some((entry) => toml.get(`${entry}.enabled`) === "false")) {
    hook = "disabled";
    fix = "Enable the memory-hub hooks in Codex.";
  } else {
    hook = version
      ? await compareHook(path.join(cache, version, "hooks", HOOK_NAME), installBase("plugins", "memory-hub", "hooks", HOOK_NAME))
      : "missing";
    if (hook !== "ok") fix = "Reinstall the memory-hub plugin in Codex.";
    else if (await codexHookTrust(directory) === false) {
      hook = "unapproved";
      fix = `Start codex${process.env.CODEX_HOME ? ` with CODEX_HOME=${directory}` : ""} and approve the memory-hub hooks when it asks you to review them.`;
    }
  }
  const server = "mcp_servers.memory-hub";
  const mcp = (enabled && toml.get(`${CODEX_PLUGIN}.mcp_servers.memory-hub.enabled`) !== "false")
    || (toml.has(server) && toml.get(`${server}.enabled`) !== "false");
  if (!mcp) fix ??= `Enable the memory-hub plugin or add [${server}] to ${file}.`;
  return { hook, mcp, fix };
}

async function codex() {
  const standard = home(".codex");
  const custom = path.resolve(process.env.CODEX_HOME || standard);
  if (custom === standard) return [await codexHome(standard)];
  return Promise.all([custom, standard].map(async (directory) => ({ home: directory, ...await codexHome(directory) })));
}

async function agy() {
  const plugin = home(".gemini", "config", "plugins", "memory-hub");
  const script = path.join("hooks", "memory-hub-hooks.mjs");
  let hook = await compareHook(path.join(plugin, script), installBase("plugins", "antigravity-memory-hub", script));
  if (hook !== "missing" && (await readJson(path.join(plugin, "hooks.json")))?.["memory-hub"]?.enabled === false) hook = "disabled";
  const file = home(".gemini", "config", "mcp_config.json");
  // The server can be registered for all of Antigravity or inside the plugin.
  const configs = await Promise.all([file, path.join(plugin, "mcp_config.json")].map(readJson));
  const mcp = configs.some((config) => config?.mcpServers?.["memory-hub"] && config.mcpServers["memory-hub"].disabled !== true);
  let fix;
  if (hook === "missing") fix = `Install the Memory Hub Antigravity plugin in ${plugin}.`;
  else if (hook === "stale") fix = "Reinstall the Memory Hub Antigravity plugin.";
  else if (hook === "disabled") fix = `Enable memory-hub in ${path.join(plugin, "hooks.json")}.`;
  else if (!mcp) fix = `Add the memory-hub MCP server to ${file}.`;
  return [{ hook, mcp, fix }];
}

async function opencode() {
  let mcp = false;
  for (const name of ["opencode.json", "opencode.jsonc"]) {
    const config = await readJson(home(".config", "opencode", name));
    const server = config?.mcp?.["memory-hub"];
    mcp ||= Boolean(server) && server.enabled !== false;
    mcp ||= list(config?.plugin).some((entry) => typeof entry === "string" && entry.endsWith("memory-hub.js"));
  }
  return [{ hook: "unsupported", mcp, fix: mcp ? undefined : "Add a memory-hub MCP server or plugin to ~/.config/opencode/opencode.json." }];
}

const AGENTS = [
  { agent: "claude", inspect: claude, sources: ["claude"], hooks: true },
  { agent: "codex", inspect: codex, sources: ["codex"], hooks: true },
  { agent: "agy", inspect: agy, sources: ["agy", "antigravity"], hooks: true },
  { agent: "opencode", inspect: opencode, sources: ["opencode"], hooks: false },
];

async function pathExists(targetPath) {
  try {
    await fs.lstat(targetPath);
    return true;
  } catch {
    return false;
  }
}

async function isRegularFile(targetPath) {
  try {
    return (await fs.stat(targetPath)).isFile();
  } catch {
    return false;
  }
}

async function walkForIgnoreMarker(startDir) {
  let dir = startDir;
  while (true) {
    const marker = path.join(dir, IGNORE_MARKER);
    if (await isRegularFile(marker)) return marker;
    if (await pathExists(path.join(dir, ".git"))) return null;
    const parent = path.dirname(dir);
    if (parent === dir) return null;
    dir = parent;
  }
}

async function findIgnoreMarker(cwd = process.cwd()) {
  const start = String(cwd || "").trim() || process.cwd();
  const resolved = path.resolve(start);
  const direct = await walkForIgnoreMarker(resolved);
  if (direct) return direct;
  try {
    const real = await fs.realpath(start);
    if (real !== resolved) return await walkForIgnoreMarker(real);
  } catch {
    // ignore broken symlinks or inaccessible paths
  }
  return null;
}

// Runtime hooks source agent.env, but doctor only accepts a simple literal assignment.
async function readLiteralAgentHookMode(env) {
  const configDir = env.XDG_CONFIG_HOME || home(".config");
  const text = await read(path.join(configDir, "memory-hub", "agent.env"));
  if (text === null) return null;

  let value = null;
  for (const line of text.split(/\r?\n/)) {
    if (!/^\s*(?:export\s+)?MEMORY_HUB_HOOK_MODE\s*=/.test(line)) continue;
    const match = line.match(
      /^\s*(?:export\s+)?MEMORY_HUB_HOOK_MODE\s*=\s*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([A-Za-z][A-Za-z-]*))(?:[ \t]+#.*|[ \t]*)$/,
    );
    if (!match) return null;
    value = (match[1] ?? match[2] ?? match[3] ?? "").trim();
    if (value && !/^[A-Za-z][A-Za-z-]*$/.test(value)) return null;
  }
  return value;
}

// Mirrors MEMORY_HUB_HOOK_MODE and .memory-hub-ignore rules in the runtime hook scripts
// without echoing raw env values or reading ignore-file contents.
export async function hookPolicy(cwd = process.cwd(), env = process.env) {
  const envRaw = String(env.MEMORY_HUB_HOOK_MODE ?? "").trim().toLowerCase();
  const agentEnvRaw = !env.MEMORY_GATEWAY_TOKEN && !envRaw ? await readLiteralAgentHookMode(env) : null;
  const fromAgentEnv = agentEnvRaw !== null && !env.MEMORY_GATEWAY_TOKEN && !envRaw;
  const raw = String(envRaw || agentEnvRaw || "").trim().toLowerCase();
  const invalidMode = Boolean(raw) && !HOOK_MODES.has(raw);
  const envMode = !raw ? "auto" : invalidMode ? "off" : raw;
  const ignoreFile = await findIgnoreMarker(cwd);
  const mode = envMode === "off" || ignoreFile ? "off" : envMode;
  if (mode === "auto") return { mode: "auto" };

  let optOut;
  let fix;
  if (invalidMode) {
    optOut = "invalid_hook_mode";
    fix = ignoreFile
      ? `MEMORY_HUB_HOOK_MODE${fromAgentEnv ? " in memory-hub/agent.env" : ""} has an unrecognized value (failed closed to off) and ${ignoreFile} opts this workspace out; unset or fix it and remove ${ignoreFile} to re-enable automatic hooks.`
      : `MEMORY_HUB_HOOK_MODE${fromAgentEnv ? " in memory-hub/agent.env" : ""} has an unrecognized value (failed closed to off); set it to auto, off, recall-only, or save-only.`;
  } else if (envMode === "off") {
    optOut = fromAgentEnv ? "agent_env" : "env";
    fix = ignoreFile
      ? `MEMORY_HUB_HOOK_MODE${fromAgentEnv ? " in memory-hub/agent.env" : "=off"} and ${ignoreFile} disable automatic hooks here; unset or set it to auto and remove ${ignoreFile} to re-enable.`
      : fromAgentEnv
        ? "MEMORY_HUB_HOOK_MODE in memory-hub/agent.env disables automatic hooks; set it to auto to re-enable."
        : "MEMORY_HUB_HOOK_MODE=off disables automatic hooks for this session; unset it or set MEMORY_HUB_HOOK_MODE=auto to re-enable.";
  } else if (ignoreFile) {
    optOut = "ignore_file";
    fix = `${ignoreFile} opts this workspace out of automatic hooks (effective mode: off); remove it to re-enable.`;
  } else if (envMode === "recall-only") {
    optOut = fromAgentEnv ? "agent_env" : "env";
    fix = fromAgentEnv
      ? "MEMORY_HUB_HOOK_MODE in memory-hub/agent.env disables automatic memory saves; set it to auto for full hooks."
      : "MEMORY_HUB_HOOK_MODE=recall-only disables automatic memory saves for this session; unset it or set MEMORY_HUB_HOOK_MODE=auto for full hooks.";
  } else {
    optOut = fromAgentEnv ? "agent_env" : "env";
    fix = fromAgentEnv
      ? "MEMORY_HUB_HOOK_MODE in memory-hub/agent.env disables automatic recall; set it to auto for full hooks."
      : "MEMORY_HUB_HOOK_MODE=save-only disables automatic recall for this session; unset it or set MEMORY_HUB_HOOK_MODE=auto for full hooks.";
  }

  return ignoreFile ? { mode, optOut, ignoreFile, fix } : { mode, optOut, fix };
}

function day(value) {
  if (typeof value !== "number" && typeof value !== "string") return null;
  if (typeof value === "string" && value.trim() === "") return null;
  const num = Number(value);
  const ms = Number.isFinite(num) ? (Math.abs(num) >= 1e12 ? num : num * 1000) : value;
  const date = new Date(ms);
  return Number.isNaN(date.getTime()) ? null : date.toISOString().slice(0, 10);
}

// The gateway stores a write's source_agent as metadata.created_by.
function lastMemory(memories, sources) {
  return memories
    .filter((memory) => sources.includes(String(memory?.metadata?.created_by).toLowerCase()))
    .map((memory) => day(memory.metadata.recorded_at || memory.metadata.created_at))
    .filter(Boolean)
    .sort()
    .at(-1) ?? null;
}

async function recentMemories(request) {
  if (process.env.MEMOREX_OFFLINE === "1") return { error: "offline: last_memory was not checked" };
  const token = process.env.MEMOREX_TOKEN;
  if (!token) return { error: "set MEMOREX_TOKEN to check last_memory" };
  try {
    const url = (process.env.MEMOREX_URL || "http://127.0.0.1:3112").replace(/\/$/, "");
    try {
      const data = await request(url, recentRoute("agent"), token);
      if (Array.isArray(data?.memories)) return { memories: data.memories };
    } catch (error) {
      if (!error.message.includes("(HTTP 422)")) throw error;
      const overview = await request(url, OVERVIEW, token);
      if (!overview?.categories || typeof overview.categories !== "object" || Array.isArray(overview.categories)) {
        return { error: "memory gateway unreachable or returned an invalid response" };
      }
      const categories = Object.keys(overview.categories);
      if (!categories.length) return { memories: [] };
      const pages = await Promise.all(categories.map((category) => request(url, recentRoute(category), token)));
      if (pages.every((page) => Array.isArray(page?.memories))) {
        return { memories: pages.flatMap((page) => page.memories) };
      }
    }
  } catch (error) {
    // Only the status code: other messages can quote the response or the configured URL.
    const status = error.message.match(/\(HTTP \d+\)/)?.[0];
    if (status) return { error: `memory gateway request failed ${status}` };
  }
  return { error: "memory gateway unreachable or returned an invalid response" };
}

export async function doctorAgents(request) {
  const [{ memories = [], error }, policy, reports] = await Promise.all([
    recentMemories(request),
    hookPolicy(),
    Promise.all(AGENTS.map(async ({ agent, inspect, sources, hooks }) => {
      if (!await onPath(agent)) return [{ agent, installed: false }];
      return (await inspect()).map(({ fix, ...status }) => ({ agent, ...status, sources, hooks, fix }));
    })),
  ]);
  for (const { sources, hooks, fix: baseFix, ...report } of reports.flat()) {
    let fix = baseFix;
    if (hooks && policy.mode !== "auto") {
      report.hook_mode = policy.mode;
      report.hook_opt_out = policy.optOut;
      if (policy.ignoreFile) report.ignore_file = policy.ignoreFile;
      fix ??= policy.fix;
    }
    if (sources) report.last_memory = lastMemory(memories, sources);
    console.log(JSON.stringify({ ...report, fix }));
  }
  if (error) {
    console.log(JSON.stringify({ error }));
    process.exitCode = 1;
  }
}
