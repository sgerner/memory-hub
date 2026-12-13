import test from "node:test";
import assert from "node:assert/strict";
import { MemoryHubPlugin } from "./plugins/memory-hub.js";

function setMailEnv({ profile, mailToken } = {}) {
  process.env.MEMORY_GATEWAY_TOKEN = "gateway-secret";
  process.env.MEMORY_GATEWAY_URL = "http://127.0.0.1:3112";
  if (profile === undefined) delete process.env.MEMORY_HUB_PROFILE;
  else process.env.MEMORY_HUB_PROFILE = profile;
  if (mailToken === undefined) delete process.env.MEMORY_MAIL_TOKEN;
  else process.env.MEMORY_MAIL_TOKEN = mailToken;
}

test("OpenCode memory_mail is personal/email/all + MEMORY_MAIL_TOKEN only, never send", async (t) => {
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({ url: String(url), auth: init.headers.Authorization, redirect: init.redirect, body: JSON.parse(init.body) });
    if (String(url).endsWith("/v1/mail/list")) {
      return Response.json({
        messages: [{ memory_id: "m1", uid: 12, subject: "Hi", sender: "a@example.com", date: "2026-01-01T00:00:00Z", flags: [] }],
        next_before_uid: null,
      });
    }
    if (String(url).endsWith("/v1/mail/draft")) {
      return Response.json({ draft_id: "d1", version: "v1", status: "ok", action_id: "a1" });
    }
    return Response.json({ status: "ok", action_id: "a1" });
  });

  // Coding default: no mail tool even with a mail token present.
  setMailEnv({ mailToken: "mail-secret" });
  let plugin = await MemoryHubPlugin({});
  assert.equal(plugin.tool.memory_mail, undefined);
  assert.ok(plugin.tool.memory_recall);

  // Mail profile without the separate token: still no mail tool.
  setMailEnv({ profile: "personal" });
  plugin = await MemoryHubPlugin({});
  assert.equal(plugin.tool.memory_mail, undefined);

  // Personal profile + mail token: one mail tool, mail token only.
  setMailEnv({ profile: "personal", mailToken: "mail-secret" });
  plugin = await MemoryHubPlugin({});
  const { memory_mail } = plugin.tool;
  assert.ok(memory_mail);
  assert.ok(!Object.keys(plugin.tool).some((name) => name.toLowerCase().includes("send")));

  const listed = JSON.parse(await memory_mail.execute({ action: "list", account: "personal" }));
  assert.equal(listed.messages[0].memory_id, "m1");
  assert.equal(requests.at(-1).url, "http://127.0.0.1:3112/v1/mail/list");
  assert.equal(requests.at(-1).auth, "Bearer mail-secret");
  assert.deepEqual(requests.at(-1).body, { account: "personal", folder: "INBOX", limit: 20 });

  // Gmail pagination: opaque gmail: cursor passes through verbatim.
  assert.equal(memory_mail.args.beforeUid.safeParse(41).success, true);
  assert.equal(memory_mail.args.beforeUid.safeParse("gmail:opaque-cursor_123").success, true);
  assert.equal(memory_mail.args.beforeUid.safeParse(0).success, false);
  assert.equal(memory_mail.args.beforeUid.safeParse("random").success, false);
  assert.equal(memory_mail.args.beforeUid.safeParse("gmail:" + "a".repeat(1019)).success, false);

  await memory_mail.execute({ action: "list", account: "personal", beforeUid: "gmail:opaque-cursor_123" });
  assert.deepEqual(requests.at(-1).body, {
    account: "personal", folder: "INBOX", limit: 20, before_uid: "gmail:opaque-cursor_123",
  });

  await memory_mail.execute({ action: "list", account: "personal", beforeUid: 41 });
  assert.deepEqual(requests.at(-1).body, { account: "personal", folder: "INBOX", limit: 20, before_uid: 41 });

  const maxGmailCursor = "gmail:" + "a".repeat(1018);
  assert.equal(maxGmailCursor.length, 1024);
  await memory_mail.execute({ action: "list", account: "personal", beforeUid: maxGmailCursor });
  assert.equal(requests.at(-1).body.before_uid, maxGmailCursor);

  await memory_mail.execute({
    action: "draft", account: "personal", requestId: "req-1", to: "a@example.com",
    subject: "Hi", body: "Hello", replyToId: "m9",
  });
  assert.equal(requests.at(-1).url, "http://127.0.0.1:3112/v1/mail/draft");
  assert.deepEqual(requests.at(-1).body, {
    account: "personal", request_id: "req-1", to: "a@example.com", subject: "Hi", body: "Hello", reply_to_id: "m9",
  });

  await memory_mail.execute({ action: "history" });
  assert.deepEqual(requests.at(-1).body, {});

  const sent = requests.length;
  await assert.rejects(memory_mail.execute({ action: "send", account: "personal", requestId: "r", draftId: "d1" }), /dashboard-only/);
  await assert.rejects(memory_mail.execute({ action: "archive", account: "personal", memoryId: "m1" }), /request_id is required/);
  await assert.rejects(memory_mail.execute({ action: "flag", account: "personal", requestId: "r", memoryId: "m1", flag: "seen" }), /enabled must be a boolean/);
  await assert.rejects(memory_mail.execute({ action: "list", account: "personal", limit: 51 }), /between 1 and 50/);
  await assert.rejects(memory_mail.execute({ action: "list", account: "personal", beforeUid: 0 }), /before_uid/);
  await assert.rejects(memory_mail.execute({ action: "list", account: "personal", beforeUid: -1 }), /before_uid/);
  await assert.rejects(memory_mail.execute({ action: "list", account: "personal", beforeUid: 1.5 }), /before_uid/);
  await assert.rejects(memory_mail.execute({ action: "list", account: "personal", beforeUid: "random" }), /before_uid/);
  await assert.rejects(memory_mail.execute({ action: "list", account: "personal", beforeUid: "gmail:" }), /before_uid/);
  await assert.rejects(memory_mail.execute({ action: "list", account: "personal", beforeUid: "gmail:" + "a".repeat(1019) }), /before_uid/);
  await assert.rejects(memory_mail.execute({ action: "draft", account: "personal", requestId: "r", to: "a@example.com,b@example.com", subject: "s", body: "b" }), /exactly one email address/);
  assert.equal(requests.length, sent);
  assert.ok(requests.every((r) => !r.url.includes("/send") && r.auth === "Bearer mail-secret"));
  assert.ok(requests.every((r) => r.redirect === "error"), "mail token must never be sent on redirects");
});
