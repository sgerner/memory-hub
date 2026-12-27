import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { doctorAgents } from "./agents.js";
import { hubConfig } from "./extra.js";

const DEFAULT_CONFIG = path.join(os.homedir(), ".config", "memorex", "config.json");

function parseArgs(argv) {
  const values = {};
  const rest = [];
  for (let i = 0; i < argv.length; i += 1) {
    const item = argv[i];
    if (item === "--") { rest.push(...argv.slice(i)); break; }
    if (item === "--agent-profile" || item === "--config") {
      if (!argv[i + 1] || argv[i + 1].startsWith("--")) throw new Error(`${item} requires a value`);
      values[item === "--agent-profile" ? "profile" : "config"] = argv[++i];
    } else if (item.startsWith("--agent-profile=") || item.startsWith("--config=")) {
      const [key, value] = item.split(/=(.*)/s).slice(0, 2);
      values[key === "--agent-profile" ? "profile" : "config"] = value;
    } else rest.push(item);
  }
  return { values, rest };
}

function configPath(override) {
  return path.resolve(override ?? process.env.MEMOREX_CONFIG ?? DEFAULT_CONFIG);
}

async function readConfig(file) {
  try {
    const parsed = JSON.parse(await fs.readFile(file, "utf8"));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("configuration must be a JSON object");
    return parsed;
  } catch (error) {
    if (error.code === "ENOENT") return { profiles: {} };
    throw new Error(`cannot read ${file}: ${error.message}`);
  }
}

function safeName(value, label) {
  if (!/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/.test(value ?? "")) throw new Error(`${label} must be 1–64 letters, numbers, dots, dashes, or underscores`);
  return value;
}

function resolveSecret(value) {
  if (typeof value !== "string") return undefined;
  const match = value.match(/^(?:env:|\$)([A-Za-z_][A-Za-z0-9_]*)$/);
  return match ? process.env[match[1]] : value;
}

async function writeConfig(file, config) {
  await fs.mkdir(path.dirname(file), { recursive: true, mode: 0o700 });
  const temporary = `${file}.${process.pid}.${Date.now()}.tmp`;
  try {
    await fs.writeFile(temporary, `${JSON.stringify(config, null, 2)}\n`, { mode: 0o600, flag: "wx" });
    await fs.rename(temporary, file);
    await fs.chmod(file, 0o600);
  } finally {
    await fs.rm(temporary, { force: true });
  }
}

function optionPairs(args) {
  const result = {};
  for (let i = 0; i < args.length; i += 1) {
    const key = args[i];
    if (!key.startsWith("--")) throw new Error(`unexpected setup argument: ${key}`);
    const name = key.slice(2);
    if (!new Set(["url", "token-env", "agent", "device", "profile", "project", "mail-token-env", "personal-url", "personal-token-env"]).has(name)) {
      throw new Error(`unknown setup option: ${key}`);
    }
    if (!args[i + 1] || args[i + 1].startsWith("--")) throw new Error(`${key} requires a value`);
    result[name] = args[++i];
  }
  return result;
}

async function setup(args, file) {
  const options = optionPairs(args);
  const name = safeName(options.profile ?? "default", "profile name");
  const config = await readConfig(file);
  config.profiles ??= {};
  const previous = config.profiles[name] ?? {};
  const profile = { ...previous };
  if (options.url) {
    let url;
    try { url = new URL(options.url); } catch { throw new Error("--url must be a valid http or https URL"); }
    if (!["http:", "https:"].includes(url.protocol)) throw new Error("--url must use http or https");
    if (url.username || url.password || url.search || url.hash) throw new Error("--url cannot contain credentials, a query, or a fragment");
    profile.url = options.url.replace(/\/$/, "");
  }
  if (options["token-env"]) {
    safeName(options["token-env"], "environment variable name");
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(options["token-env"])) throw new Error("--token-env must be an environment variable name");
    profile.token = `env:${options["token-env"]}`;
  } else if (!profile.token && process.env.MEMOREX_TOKEN) {
    profile.token = "env:MEMOREX_TOKEN";
  }
  profile.agent = options.agent ?? profile.agent ?? process.env.MEMOREX_AGENT ?? "agent";
  profile.device = options.device ?? profile.device ?? process.env.MEMOREX_DEVICE ?? os.hostname();
  safeName(profile.agent, "agent name");
  safeName(profile.device, "device name");
  if (options.project !== undefined) profile.project = options.project;
  if (options["mail-token-env"]) {
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(options["mail-token-env"])) throw new Error("--mail-token-env must be an environment variable name");
    profile.mailToken = `env:${options["mail-token-env"]}`;
  }
  if (options["personal-url"]) {
    let url;
    try { url = new URL(options["personal-url"]); } catch { throw new Error("--personal-url must be a valid http or https URL"); }
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
      throw new Error("--personal-url must be an http or https URL without credentials, query, or fragment");
    }
    profile.personalUrl = options["personal-url"].replace(/\/$/, "");
  }
  if (options["personal-token-env"]) {
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(options["personal-token-env"])) throw new Error("--personal-token-env must be an environment variable name");
    profile.personalToken = `env:${options["personal-token-env"]}`;
  }
  config.profiles[name] = profile;
  config.defaultProfile = name;
  await writeConfig(file, config);
  console.log(`Configured profile "${name}" in ${file}`);
  console.log(`Agent ${profile.agent} on ${profile.device}. Provide secrets through the configured environment variables.`);
}

async function doctor(name) {
  if (process.env.MEMOREX_OFFLINE === "1") throw new Error("doctor requires a connection");
  const personal = Boolean(process.env.HUB_AGENT_URL || process.env.HUB_AGENT_TOKEN);
  const memory = Boolean(process.env.MEMOREX_URL || process.env.MEMOREX_TOKEN);
  const checkMemory = memory || !personal;
  console.log(`Profile: ${name} (${process.env.MEMOREX_AGENT ?? "agent"} on ${process.env.MEMOREX_DEVICE ?? os.hostname()})`);
  let memoryUrl;
  let memoryToken;
  if (checkMemory) {
    memoryUrl = (process.env.MEMOREX_URL || "http://127.0.0.1:3112").replace(/\/$/, "");
    memoryToken = process.env.MEMOREX_TOKEN;
    if (!memoryToken) throw new Error("set MEMOREX_TOKEN for the memory gateway");
  }
  let personalCfg;
  if (personal) {
    personalCfg = hubConfig();
  }
  const tasks = [];
  if (checkMemory) {
    tasks.push(check(memoryUrl, "/ready", memoryToken));
    tasks.push(check(memoryUrl, "/v1/queue-status", memoryToken));
  }
  if (personal) {
    tasks.push(check(personalCfg.url, "/capabilities", personalCfg.token));
  }
  const results = await Promise.all(tasks);
  if (checkMemory) {
    console.log("Memory gateway ready. Authenticated queue check passed.");
  }
  if (personal) {
    const data = results.at(-1);
    if (!Array.isArray(data?.tools)) throw new Error("invalid personal gateway capabilities");
    console.log(`Authentication: ${personalCfg.token ? "configured" : "not configured"}`);
    console.log(`Capabilities: ${data.tools.map(tool => tool.name ?? tool).join(", ")}`);
  }
}

async function check(url, route, token) {
  const headers = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await fetch(url + route, { headers, signal: AbortSignal.timeout(10000), redirect: "error" });
  if (!response.ok) throw new Error(`${route} check failed (HTTP ${response.status})`);
  return response.json();
}

export async function prepare(argv) {
  const { values, rest } = parseArgs(argv);
  const file = configPath(values.config);
  if (rest[0] === "setup") {
    if (values.profile) throw new Error("use setup --profile NAME to select the profile to configure");
    await setup(rest.slice(1), file);
    return null;
  }
  const config = await readConfig(file);
  const selected = values.profile ?? process.env.MEMOREX_AGENT_PROFILE ?? config.defaultProfile;
  const profiles = config.profiles ?? {};
  if (selected !== undefined && !Object.hasOwn(profiles, selected)) {
    throw new Error(`agent profile "${selected}" does not exist in ${file}`);
  }
  const profile = profiles[selected ?? "default"];
  if (profile) {
    if (profile.url) process.env.MEMOREX_URL = profile.url;
    if (profile.token || profile.url) process.env.MEMOREX_TOKEN = resolveSecret(profile.token) ?? "";
    if (profile.mailToken || profile.url) process.env.MEMORY_MAIL_TOKEN = resolveSecret(profile.mailToken) ?? "";
    if (profile.personalUrl) process.env.HUB_AGENT_URL = profile.personalUrl;
    if (profile.personalToken || profile.personalUrl) process.env.HUB_AGENT_TOKEN = resolveSecret(profile.personalToken) ?? "";
    if (profile.project !== undefined) process.env.MEMORY_HUB_PROJECT ??= profile.project;
    if (profile.agent) process.env.MEMOREX_AGENT ??= profile.agent;
    if (profile.device) process.env.MEMOREX_DEVICE ??= profile.device;
  }
  if (rest[0] === "doctor") {
    if (rest.length === 2 && rest[1] === "--agents") {
      await doctorAgents(check);
      return null;
    }
    if (rest.length !== 1) throw new Error("doctor accepts only profile and config selectors");
    await doctor(selected ?? "default");
    return null;
  }
  return rest;
}
