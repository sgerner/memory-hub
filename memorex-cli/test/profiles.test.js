import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { prepare } from "../bin/profiles.js";

async function temporaryConfig() {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "memorex-profile-test-"));
  return { file: path.join(directory, "config.json"), clean: () => fs.rm(directory, { recursive: true, force: true }) };
}

test("setup writes a protected config with an environment secret reference", async () => {
  const temp = await temporaryConfig();
  const original = { ...process.env };
  try {
    delete process.env.MEMOREX_TOKEN;
    assert.equal(await prepare(["--config", temp.file, "setup", "--profile", "codex", "--url", "https://memory.example", "--token-env", "CODEX_MEMORY_TOKEN", "--agent", "codex", "--device", "laptop"]), null);
    const config = JSON.parse(await fs.readFile(temp.file, "utf8"));
    assert.equal(config.defaultProfile, "codex");
    assert.equal(config.profiles.codex.token, "env:CODEX_MEMORY_TOKEN");
    assert.equal(config.profiles.codex.device, "laptop");
    assert.equal((await fs.stat(temp.file)).mode & 0o777, 0o600);
  } finally {
    for (const key of Object.keys(process.env)) if (!(key in original)) delete process.env[key];
    Object.assign(process.env, original);
    await temp.clean();
  }
});

test("named profile applies defaults but explicit environment wins", async () => {
  const temp = await temporaryConfig();
  const old = { url: process.env.MEMOREX_URL, token: process.env.MEMOREX_TOKEN, agent: process.env.MEMOREX_AGENT, device: process.env.MEMOREX_DEVICE };
  try {
    await fs.mkdir(path.dirname(temp.file), { recursive: true });
    await fs.writeFile(temp.file, JSON.stringify({ defaultProfile: "work", profiles: { work: { url: "https://configured.example", token: "env:PROFILE_TOKEN", agent: "codex", device: "desktop" } } }));
    process.env.PROFILE_TOKEN = "profile-secret";
    delete process.env.MEMOREX_URL;
    delete process.env.MEMOREX_TOKEN;
    delete process.env.MEMOREX_AGENT;
    delete process.env.MEMOREX_DEVICE;
    assert.deepEqual(await prepare(["--config", temp.file, "--agent-profile", "work", "recall", "x"]), ["recall", "x"]);
    assert.equal(process.env.MEMOREX_URL, "https://configured.example");
    assert.equal(process.env.MEMOREX_TOKEN, "profile-secret");
    assert.equal(process.env.MEMOREX_AGENT, "codex");
    assert.equal(process.env.MEMOREX_DEVICE, "desktop");
  } finally {
    for (const [key, value] of Object.entries({ MEMOREX_URL: old.url, MEMOREX_TOKEN: old.token, MEMOREX_AGENT: old.agent, MEMOREX_DEVICE: old.device })) value === undefined ? delete process.env[key] : process.env[key] = value;
    delete process.env.PROFILE_TOKEN;
    await temp.clean();
  }
});

test("doctor checks personal capabilities without a bearer token and reports names", async () => {
  const temp = await temporaryConfig();
  const oldUrl = process.env.MEMOREX_URL;
  const oldToken = process.env.MEMOREX_TOKEN;
  const server = await import("node:http").then(({ default: http }) => new Promise((resolve) => {
    const instance = http.createServer((req, res) => {
      assert.equal(req.url, "/capabilities");
      assert.equal(req.headers.authorization, undefined);
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ tools: ["knowledge.search", "knowledge.store"] }));
    });
    instance.listen(0, "127.0.0.1", () => resolve(instance));
  }));
  const port = server.address().port;
  try {
    await fs.mkdir(path.dirname(temp.file), { recursive: true });
    await fs.writeFile(temp.file, JSON.stringify({ defaultProfile: "local", profiles: { local: { personalUrl: `http://127.0.0.1:${port}` } } }));
    delete process.env.MEMOREX_URL;
    delete process.env.MEMOREX_TOKEN;
    const previousLog = console.log;
    const output = [];
    console.log = (...parts) => output.push(parts.join(" "));
    try { assert.equal(await prepare(["--config", temp.file, "doctor"]), null); }
    finally { console.log = previousLog; }
    assert.match(output.join("\n"), /knowledge\.search, knowledge\.store/);
    assert.match(output.join("\n"), /Authentication: not configured/);
  } finally {
    oldUrl === undefined ? delete process.env.MEMOREX_URL : process.env.MEMOREX_URL = oldUrl;
    oldToken === undefined ? delete process.env.MEMOREX_TOKEN : process.env.MEMOREX_TOKEN = oldToken;
    await new Promise((resolve) => server.close(resolve));
    await temp.clean();
  }
});

test("doctor checks /ready, /v1/queue-status, and /capabilities concurrently", async () => {
  const temp = await temporaryConfig();
  const seen = new Set();
  let releaseAll;
  const barrier = new Promise((resolve) => { releaseAll = resolve; });
  const server = await import("node:http").then(({ default: http }) => new Promise((resolve) => {
    const instance = http.createServer(async (req, res) => {
      seen.add(req.url);
      if (seen.size === 3) releaseAll();
      const timedOut = await Promise.race([
        barrier.then(() => false),
        new Promise((r) => setTimeout(() => r(true), 2000)),
      ]);
      if (timedOut) {
        res.writeHead(500);
        res.end("not concurrent");
        return;
      }
      res.writeHead(200, { "content-type": "application/json" });
      res.end(req.url === "/capabilities" ? JSON.stringify({ tools: ["knowledge.search"] }) : JSON.stringify({ ok: true }));
    });
    instance.listen(0, "127.0.0.1", () => resolve(instance));
  }));
  const port = server.address().port;
  const old = {
    MEMOREX_URL: process.env.MEMOREX_URL,
    MEMOREX_TOKEN: process.env.MEMOREX_TOKEN,
    HUB_AGENT_URL: process.env.HUB_AGENT_URL,
    HUB_AGENT_TOKEN: process.env.HUB_AGENT_TOKEN,
  };
  try {
    await fs.mkdir(path.dirname(temp.file), { recursive: true });
    await fs.writeFile(temp.file, JSON.stringify({
      defaultProfile: "both",
      profiles: {
        both: {
          url: `http://127.0.0.1:${port}`,
          token: "mem-secret",
          personalUrl: `http://127.0.0.1:${port}`,
          personalToken: "hub-secret",
        },
      },
    }));
    const previousLog = console.log;
    const output = [];
    console.log = (...parts) => output.push(parts.join(" "));
    try { assert.equal(await prepare(["--config", temp.file, "doctor"]), null); }
    finally { console.log = previousLog; }
    assert.deepEqual([...seen].sort(), ["/capabilities", "/ready", "/v1/queue-status"]);
    assert.match(output.join("\n"), /Memory gateway ready/);
    assert.match(output.join("\n"), /knowledge\.search/);
  } finally {
    for (const [key, value] of Object.entries(old)) {
      value === undefined ? delete process.env[key] : process.env[key] = value;
    }
    await new Promise((resolve) => server.close(resolve));
    await temp.clean();
  }
});
