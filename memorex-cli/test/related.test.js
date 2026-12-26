import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import http from "node:http";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);
const cliPath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../bin/memorex.js");

test("memorex related forwards its options and prints previews and bare links", async () => {
  const urls = [];
  const server = http.createServer((req, res) => {
    urls.push(req.url);
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({
      requested: { category: "agent", id: "42" },
      related_to: [
        { category: "code", id: "7", document: "Rotation helper", lifecycle_status: "active" },
        { category: "agent", id: "8", inactive: true },
        { category: "agent", id: "9", missing: true },
      ],
      referenced_by: [{ category: "agent", id: "55", document: "Follow-up ADR", lifecycle_status: "active" }],
      truncated: true,
    }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const env = {
      ...process.env,
      MEMOREX_URL: `http://127.0.0.1:${server.address().port}`,
      MEMOREX_TOKEN: "test-token",
    };
    const { stdout } = await execFileAsync(
      process.execPath,
      [cliPath, "related", "agent", "42", "--limit", "5", "--inactive", "--format", "text"],
      { env },
    );
    assert.deepEqual(urls, ["/v1/memories/agent/42/related?limit=5&include_inactive=true"]);
    assert.match(stdout, /Related to:\n {2}\[code\/7\] \[active\] Rotation helper/);
    assert.match(stdout, /\[agent\/8\] \[inactive\]\n {2}\[agent\/9\] \[missing\]/);
    assert.match(stdout, /Referenced by:\n {2}\[agent\/55\] \[active\] Follow-up ADR/);
    assert.match(stdout, /\[truncated/);
  } finally {
    server.close();
  }
});
