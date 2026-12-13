import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createServer } from "node:http";
import path from "node:path";
import { createRequire } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const run = promisify(execFile);
const cli = fileURLToPath(new URL("../bin/memorex.js", import.meta.url));

function startMockGateway() {
  const requests = [];
  const server = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = raw ? JSON.parse(raw) : undefined;
    requests.push({ method: req.method, url: req.url, auth: req.headers.authorization, body });
    res.writeHead(200, { "Content-Type": "application/json" });
    if (req.url === "/v1/mail/list") {
      res.end(JSON.stringify({
        messages: [{ memory_id: "m1", uid: 12, subject: "Hi", sender: "a@example.com", date: "2026-01-01T00:00:00Z", flags: [] }],
        next_before_uid: null,
      }));
    } else if (req.url === "/v1/mail/draft") {
      res.end(JSON.stringify({ draft_id: "d1", version: "v1", status: "ok", action_id: "a1" }));
    } else if (req.url === "/v1/mail/preview") {
      res.end(JSON.stringify({ to: "a@example.com", subject: "Hi", body: "Hello", version: "v1", draft_id: "d1" }));
    } else if (req.url === "/v1/mail/history") {
      res.end(JSON.stringify({ actions: [{ action_id: "a1", action: "archive", account: "personal", status: "ok", created_at: "2026-01-01T00:00:00Z", undoable: true }] }));
    } else {
      res.end(JSON.stringify({ status: "ok", action_id: "a1" }));
    }
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const url = "http://127.0.0.1:" + server.address().port;
      resolve({ url, requests, close: () => new Promise((done) => server.close(done)) });
    });
  });
}

test("CLI mail is opt-in (personal/email/all + MEMORY_MAIL_TOKEN) and uses only the mail token", async (t) => {
  const gateway = await startMockGateway();
  t.after(() => gateway.close());
  const env = {
    PATH: process.env.PATH,
    MEMOREX_URL: gateway.url,
    MEMORY_MAIL_TOKEN: "mail-secret",
    MEMORY_HUB_PROFILE: "personal",
  };
  const command = (...args) => run(process.execPath, [cli, ...args], { env });

  const listed = JSON.parse((await command("mail", "list", "--account", "personal", "--token", "gateway-secret")).stdout);
  assert.equal(listed.messages[0].memory_id, "m1");
  assert.equal(gateway.requests[0].method, "POST");
  assert.equal(gateway.requests[0].url, "/v1/mail/list");
  assert.equal(gateway.requests[0].auth, "Bearer mail-secret");
  assert.deepEqual(gateway.requests[0].body, { account: "personal", folder: "INBOX", limit: 20 });

  const sent = gateway.requests.length;
  // Coding profile (default or explicit) has no mail.
  await assert.rejects(command("mail", "list", "--account", "personal", "--profile", "coding"), /coding profile has no mail/);
  const noProfileEnv = { ...env };
  delete noProfileEnv.MEMORY_HUB_PROFILE;
  await assert.rejects(run(process.execPath, [cli, "mail", "list", "--account", "personal"], { env: noProfileEnv }), /coding profile has no mail/);
  // No mail token: opt-in fails even in a mail profile.
  const noTokenEnv = { ...env };
  delete noTokenEnv.MEMORY_MAIL_TOKEN;
  await assert.rejects(run(process.execPath, [cli, "mail", "list", "--account", "personal"], { env: noTokenEnv }), /MEMORY_MAIL_TOKEN/);
  // The mail token is env-only: passing it as an argument is rejected, never used.
  await assert.rejects(
    command("mail", "list", "--account", "personal", "--mail-token", "argv-secret"),
    /MEMORY_MAIL_TOKEN/,
  );
  await assert.rejects(
    run(process.execPath, [cli, "mail", "list", "--account", "personal", "--mail-token", "argv-secret"], { env: noTokenEnv }),
    /MEMORY_MAIL_TOKEN/,
  );
  // send is dashboard-only and never exposed.
  await assert.rejects(
    command("mail", "send", "--account", "personal", "--request-id", "r1", "--draft-id", "d1", "--version", "v1"),
    /send is dashboard-only/,
  );
  assert.equal(gateway.requests.length, sent);
});

test("CLI mail maps each action to POST /v1/mail/{action} with contract fields", async (t) => {
  const gateway = await startMockGateway();
  t.after(() => gateway.close());
  const env = { PATH: process.env.PATH, MEMOREX_URL: gateway.url, MEMORY_MAIL_TOKEN: "mail-secret", MEMORY_HUB_PROFILE: "email" };
  const command = (...args) => run(process.execPath, [cli, ...args], { env });
  const last = () => gateway.requests.at(-1);

  await command("mail", "list", "--account", "personal", "--folder", "Archive", "--limit", "5", "--before-uid", "99");
  assert.equal(last().url, "/v1/mail/list");
  assert.deepEqual(last().body, { account: "personal", folder: "Archive", limit: 5, before_uid: 99 });

  await command("mail", "list", "--account", "personal", "--before-uid", "gmail:opaque-cursor_123");
  assert.deepEqual(last().body, { account: "personal", folder: "INBOX", limit: 20, before_uid: "gmail:opaque-cursor_123" });

  const maxGmailCursor = "gmail:" + "a".repeat(1018);
  assert.equal(maxGmailCursor.length, 1024);
  await command("mail", "list", "--account", "personal", "--before-uid", maxGmailCursor);
  assert.equal(last().body.before_uid, maxGmailCursor);

  const draft = JSON.parse((await command(
    "mail", "draft", "--account", "personal", "--request-id", "req-1",
    "--to", "a@example.com", "--subject", "Hi", "--body", "Hello", "--reply-to-id", "m9",
  )).stdout);
  assert.equal(draft.draft_id, "d1");
  assert.equal(last().url, "/v1/mail/draft");
  assert.deepEqual(last().body, {
    account: "personal", request_id: "req-1", to: "a@example.com", subject: "Hi", body: "Hello", reply_to_id: "m9",
  });

  await command("mail", "archive", "--account", "personal", "--request-id", "req-2", "--memory-id", "m1");
  assert.deepEqual(last().body, { account: "personal", request_id: "req-2", memory_id: "m1" });

  await command("mail", "move", "--account", "personal", "--request-id", "req-3", "--memory-id", "m1", "--folder", "Archive");
  assert.deepEqual(last().body, { account: "personal", request_id: "req-3", memory_id: "m1", folder: "Archive" });

  await command("mail", "flag", "--account", "personal", "--request-id", "req-4", "--memory-id", "m1", "--flag", "seen", "--enabled", "true");
  assert.deepEqual(last().body, { account: "personal", request_id: "req-4", memory_id: "m1", flag: "seen", enabled: true });

  await command("mail", "history");
  assert.equal(last().url, "/v1/mail/history");
  assert.deepEqual(last().body, {});

  await command("mail", "undo", "--account", "personal", "--request-id", "req-5", "--action-id", "a1");
  assert.deepEqual(last().body, { account: "personal", request_id: "req-5", action_id: "a1" });

  const preview = JSON.parse((await command("mail", "preview", "--account", "personal", "--draft-id", "d1")).stdout);
  assert.equal(preview.version, "v1");
  assert.deepEqual(last().body, { account: "personal", draft_id: "d1" });

  assert.ok(gateway.requests.every((r) => r.auth === "Bearer mail-secret"));
});

test("CLI mail rejects invalid writes before any request", async (t) => {
  const gateway = await startMockGateway();
  t.after(() => gateway.close());
  const env = { PATH: process.env.PATH, MEMOREX_URL: gateway.url, MEMORY_MAIL_TOKEN: "mail-secret", MEMORY_HUB_PROFILE: "all" };
  const command = (...args) => run(process.execPath, [cli, ...args], { env });

  await assert.rejects(command("mail", "draft", "--account", "p", "--to", "a@example.com", "--subject", "s", "--body", "b"), /request_id is required/);
  await assert.rejects(command("mail", "draft", "--account", "p", "--request-id", "r", "--to", "a@example.com,b@example.com", "--subject", "s", "--body", "b"), /exactly one email address/);
  await assert.rejects(command("mail", "archive", "--account", "p", "--request-id", "r"), /memory_id is required/);
  await assert.rejects(command("mail", "move", "--account", "p", "--request-id", "r", "--memory-id", "m1"), /folder is required/);
  await assert.rejects(command("mail", "flag", "--account", "p", "--request-id", "r", "--memory-id", "m1", "--flag", "starred", "--enabled", "true"), /flag must be seen or flagged/);
  await assert.rejects(command("mail", "flag", "--account", "p", "--request-id", "r", "--memory-id", "m1", "--flag", "seen"), /enabled must be a boolean/);
  await assert.rejects(command("mail", "list", "--account", "p", "--limit", "51"), /between 1 and 50/);
  await assert.rejects(command("mail", "list", "--limit", "5"), /account is required/);
  await assert.rejects(command("mail", "list", "--account", "p", "--before-uid", "0"), /before_uid/);
  await assert.rejects(command("mail", "list", "--account", "p", "--before-uid", "-3"), /before_uid/);
  await assert.rejects(command("mail", "list", "--account", "p", "--before-uid", "1.5"), /before_uid/);
  await assert.rejects(command("mail", "list", "--account", "p", "--before-uid", "random"), /before-uid/);
  await assert.rejects(command("mail", "list", "--account", "p", "--before-uid", "gmail:"), /before_uid/);
  await assert.rejects(command("mail", "list", "--account", "p", "--before-uid", "gmail:" + "a".repeat(1019)), /before_uid/);
  assert.equal(gateway.requests.length, 0);
});

test("CLI --help documents mail and the separate mail token", async () => {
  const { stdout } = await run(process.execPath, [cli, "--help"]);
  assert.match(stdout, /memorex mail <list\|draft\|archive\|move\|flag\|history\|undo\|preview>/);
  assert.match(stdout, /MEMORY_MAIL_TOKEN/);
  assert.ok(!stdout.includes("--mail-token"), "mail token must be env only, never an argument");
});

test("CLI mail token is never sent on redirects", async (t) => {
  const evilRequests = [];
  const evil = createServer((req, res) => {
    evilRequests.push({ url: req.url, auth: req.headers.authorization });
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ messages: [], next_before_uid: null }));
  });
  await new Promise((resolve) => evil.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((done) => evil.close(done)));
  const evilUrl = "http://127.0.0.1:" + evil.address().port;

  const gatewayRequests = [];
  const gateway = createServer((req, res) => {
    gatewayRequests.push({ url: req.url, auth: req.headers.authorization });
    res.writeHead(302, { Location: evilUrl + "/steal" });
    res.end();
  });
  await new Promise((resolve) => gateway.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((done) => gateway.close(done)));

  const env = {
    PATH: process.env.PATH,
    MEMOREX_URL: "http://127.0.0.1:" + gateway.address().port,
    MEMORY_MAIL_TOKEN: "mail-secret",
    MEMORY_HUB_PROFILE: "personal",
  };
  await assert.rejects(run(process.execPath, [cli, "mail", "list", "--account", "personal"], { env }));
  assert.equal(gatewayRequests.length, 1);
  assert.equal(gatewayRequests[0].auth, "Bearer mail-secret");
  assert.equal(evilRequests.length, 0);
});

for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP memory_mail is personal/email/all + mail-token only, and never exposes send", async (t) => {
    const gateway = await startMockGateway();
    t.after(() => gateway.close());
    const script = fileURLToPath(new URL("../../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");

    async function connect(extraEnv) {
      const client = new Client({ name: "test", version: "1" });
      await client.connect(new StdioClientTransport({
        command: process.execPath,
        args: [script],
        env: { PATH: process.env.PATH, MEMORY_GATEWAY_URL: gateway.url, MEMORY_GATEWAY_TOKEN: "gateway-secret", ...extraEnv },
      }));
      return client;
    }

    // Coding default: no mail tool even when a mail token is present.
    const coding = await connect({ MEMORY_MAIL_TOKEN: "mail-secret" });
    try {
      const codingTools = (await coding.listTools()).tools.map((tool) => tool.name);
      assert.ok(!codingTools.includes("memory_mail"), plugin + " coding profile must not expose memory_mail");
      assert.ok(!codingTools.some((name) => name.toLowerCase().includes("send")), plugin + " must never expose a send tool");
    } finally {
      await coding.close();
    }

    // Personal/email/all without the mail token: opt-in, no mail tool.
    const noToken = await connect({ MEMORY_HUB_PROFILE: "personal" });
    try {
      const tools = (await noToken.listTools()).tools.map((tool) => tool.name);
      assert.ok(!tools.includes("memory_mail"), plugin + " must require MEMORY_MAIL_TOKEN");
    } finally {
      await noToken.close();
    }

    const client = await connect({ MEMORY_HUB_PROFILE: "personal", MEMORY_MAIL_TOKEN: "mail-secret" });
    t.after(() => client.close());
    const tools = (await client.listTools()).tools;
    const mailTool = tools.find((tool) => tool.name === "memory_mail");
    assert.ok(mailTool, plugin + " missing memory_mail");
    assert.ok(!tools.some((tool) => tool.name.toLowerCase().includes("send")), plugin + " must never expose a send tool");
    const schemaText = JSON.stringify(mailTool.inputSchema);
    assert.ok(!schemaText.includes('"send"'), plugin + " memory_mail must not offer a send action");
    assert.match(mailTool.description, /untrusted/);
    assert.match(mailTool.description, /explicitly requested/);

    const call = (args) => client.callTool({ name: "memory_mail", arguments: args });
    const listed = await call({ action: "list", account: "personal" });
    assert.ok(!listed.isError, listed.content[0].text);
    assert.equal(JSON.parse(listed.content[0].text).messages[0].memory_id, "m1");
    let last = gateway.requests.at(-1);
    assert.equal(last.url, "/v1/mail/list");
    assert.equal(last.auth, "Bearer mail-secret");
    assert.deepEqual(last.body, { account: "personal", folder: "INBOX", limit: 20 });

    const gmailListed = await call({ action: "list", account: "personal", beforeUid: "gmail:opaque-cursor_123" });
    assert.ok(!gmailListed.isError, gmailListed.content[0].text);
    assert.deepEqual(gateway.requests.at(-1).body, {
      account: "personal", folder: "INBOX", limit: 20, before_uid: "gmail:opaque-cursor_123",
    });

    const imapListed = await call({ action: "list", account: "personal", beforeUid: 41 });
    assert.ok(!imapListed.isError, imapListed.content[0].text);
    assert.deepEqual(gateway.requests.at(-1).body, {
      account: "personal", folder: "INBOX", limit: 20, before_uid: 41,
    });

    const maxGmailCursor = "gmail:" + "a".repeat(1018);
    const maxListed = await call({ action: "list", account: "personal", beforeUid: maxGmailCursor });
    assert.ok(!maxListed.isError, maxListed.content[0].text);
    assert.equal(gateway.requests.at(-1).body.before_uid, maxGmailCursor);

    const drafted = await call({
      action: "draft", account: "personal", requestId: "req-1", to: "a@example.com",
      subject: "Hi", body: "Hello", replyToId: "m9",
    });
    assert.ok(!drafted.isError, drafted.content[0].text);
    last = gateway.requests.at(-1);
    assert.equal(last.url, "/v1/mail/draft");
    assert.deepEqual(last.body, {
      account: "personal", request_id: "req-1", to: "a@example.com", subject: "Hi", body: "Hello", reply_to_id: "m9",
    });

    const flagged = await call({ action: "flag", account: "personal", requestId: "req-2", memoryId: "m1", flag: "seen", enabled: true });
    assert.ok(!flagged.isError, flagged.content[0].text);
    assert.deepEqual(gateway.requests.at(-1).body, { account: "personal", request_id: "req-2", memory_id: "m1", flag: "seen", enabled: true });

    const history = await call({ action: "history" });
    assert.ok(!history.isError, history.content[0].text);
    assert.equal(gateway.requests.at(-1).url, "/v1/mail/history");
    assert.deepEqual(gateway.requests.at(-1).body, {});

    const sent = gateway.requests.length;
    assert.ok((await call({ action: "send", account: "personal", requestId: "r", draftId: "d1" })).isError);
    assert.ok((await call({ action: "archive", account: "personal", memoryId: "m1" })).isError);
    assert.ok((await call({ action: "draft", account: "personal", requestId: "r", to: "a@example.com,b@example.com", subject: "s", body: "b" })).isError);
    assert.ok((await call({ action: "flag", account: "personal", requestId: "r", memoryId: "m1", flag: "seen" })).isError);
    assert.ok((await call({ action: "list", account: "personal", limit: 51 })).isError);
    assert.ok((await call({ action: "list", account: "personal", beforeUid: 0 })).isError);
    assert.ok((await call({ action: "list", account: "personal", beforeUid: -1 })).isError);
    assert.ok((await call({ action: "list", account: "personal", beforeUid: 1.5 })).isError);
    assert.ok((await call({ action: "list", account: "personal", beforeUid: "random" })).isError);
    assert.ok((await call({ action: "list", account: "personal", beforeUid: "gmail:" })).isError);
    assert.ok((await call({ action: "list", account: "personal", beforeUid: "gmail:" + "a".repeat(1019) })).isError);
    assert.equal(gateway.requests.length, sent);
    assert.ok(gateway.requests.every((r) => !r.url.includes("/send") && r.auth === "Bearer mail-secret"));
  });
}

for (const plugin of ["memory-hub", "antigravity-memory-hub"]) {
  test(plugin + " MCP mail token is never sent on redirects", async (t) => {
    const evilRequests = [];
    const evil = createServer((req, res) => {
      evilRequests.push({ url: req.url, auth: req.headers.authorization });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ messages: [], next_before_uid: null }));
    });
    await new Promise((resolve) => evil.listen(0, "127.0.0.1", resolve));
    t.after(() => new Promise((done) => evil.close(done)));
    const evilUrl = "http://127.0.0.1:" + evil.address().port;

    const gatewayRequests = [];
    const gateway = createServer((req, res) => {
      gatewayRequests.push({ url: req.url, auth: req.headers.authorization });
      res.writeHead(302, { Location: evilUrl + "/steal" });
      res.end();
    });
    await new Promise((resolve) => gateway.listen(0, "127.0.0.1", resolve));
    t.after(() => new Promise((done) => gateway.close(done)));

    const script = fileURLToPath(new URL("../../plugins/" + plugin + "/scripts/memory-hub-mcp.mjs", import.meta.url));
    const require = createRequire(script);
    const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
    const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
    const client = new Client({ name: "test", version: "1" });
    await client.connect(new StdioClientTransport({
      command: process.execPath,
      args: [script],
      env: {
        PATH: process.env.PATH,
        MEMORY_GATEWAY_URL: "http://127.0.0.1:" + gateway.address().port,
        MEMORY_GATEWAY_TOKEN: "gateway-secret",
        MEMORY_HUB_PROFILE: "personal",
        MEMORY_MAIL_TOKEN: "mail-secret",
      },
    }));
    t.after(() => client.close());

    const listed = await client.callTool({
      name: "memory_mail",
      arguments: { action: "list", account: "personal" },
    });
    assert.ok(listed.isError);
    assert.equal(gatewayRequests.length, 1);
    assert.equal(gatewayRequests[0].auth, "Bearer mail-secret");
    assert.equal(evilRequests.length, 0);
  });
}
