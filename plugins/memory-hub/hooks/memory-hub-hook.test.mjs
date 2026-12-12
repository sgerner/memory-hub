import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const HOOK_PATH = path.join(__dirname, 'memory-hub-hook.mjs');

function startMockGateway() {
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (chunk) => {
      raw += chunk;
    });
    req.on('end', () => {
      requests.push({
        method: req.method,
        url: req.url,
        body: raw ? JSON.parse(raw) : null,
      });
      res.writeHead(200, { 'Content-Type': 'application/json' });
      if (req.url === '/v1/recall') {
        res.end(JSON.stringify({ results: [] }));
        return;
      }
      res.end(JSON.stringify({ id: 'mem-1', category: 'agent' }));
    });
  });

  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        url: `http://127.0.0.1:${port}`,
        requests,
        close: () => new Promise((done) => server.close(done)),
      });
    });
  });
}

function runHook(payload, env) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [HOOK_PATH], {
      env: { ...process.env, ...env },
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk) => {
      stdout += chunk;
    });
    child.stderr.on('data', (chunk) => {
      stderr += chunk;
    });
    child.on('error', reject);
    child.on('close', (code) => {
      resolve({ code, stdout, stderr });
    });
    child.stdin.end(JSON.stringify(payload));
  });
}

const DURABLE_PROMPT =
  'We decided to standardize all worker provenance metadata across every ingest pipeline so future agents can trace origin.';
const DURABLE_ASSISTANT =
  'Implemented bidirectional supersede links and added provenance metadata fields across agent-gateway, workers, and hooks.';

test('Stop hook propagates cwd from input, saved turn state, or null', async () => {
  const gateway = await startMockGateway();
  const pluginData = fs.mkdtempSync(path.join(os.tmpdir(), 'memory-hub-hook-test-'));
  const env = {
    MEMORY_GATEWAY_URL: gateway.url,
    MEMORY_GATEWAY_TOKEN: 'test-token',
    MEMORY_AGENT_NAME: 'codex-test',
    PLUGIN_DATA: pluginData,
  };

  try {
    // 1. Falls back to saved.cwd from UserPromptSubmit when Stop input omits cwd
    const promptResult = await runHook(
      {
        hook_event_name: 'UserPromptSubmit',
        session_id: 'sess-1',
        turn_id: 'turn-saved-cwd',
        cwd: '/workspace/from-prompt',
        prompt: DURABLE_PROMPT,
      },
      env
    );
    assert.equal(promptResult.code, 0);

    const stopSavedResult = await runHook(
      {
        hook_event_name: 'Stop',
        session_id: 'sess-1',
        turn_id: 'turn-saved-cwd',
        last_assistant_message: DURABLE_ASSISTANT,
      },
      env
    );
    assert.equal(stopSavedResult.code, 0);

    // 2. Prefers input.cwd over saved.cwd when both are present
    await runHook(
      {
        hook_event_name: 'UserPromptSubmit',
        session_id: 'sess-2',
        turn_id: 'turn-input-cwd',
        cwd: '/workspace/old-cwd',
        prompt: DURABLE_PROMPT,
      },
      env
    );
    await runHook(
      {
        hook_event_name: 'Stop',
        session_id: 'sess-2',
        turn_id: 'turn-input-cwd',
        cwd: '/workspace/from-stop',
        last_assistant_message: DURABLE_ASSISTANT,
      },
      env
    );

    // 3. Sets cwd to null when neither input nor saved state has cwd
    await runHook(
      {
        hook_event_name: 'Stop',
        session_id: 'sess-3',
        turn_id: 'turn-no-cwd',
        last_assistant_message: `${DURABLE_PROMPT} ${DURABLE_ASSISTANT}`,
      },
      env
    );

    const memoryPosts = gateway.requests.filter(
      (req) => req.method === 'POST' && req.url === '/v1/memories'
    );
    assert.equal(memoryPosts.length, 3);
    assert.equal(memoryPosts[0].body.metadata.cwd, '/workspace/from-prompt');
    assert.equal(memoryPosts[1].body.metadata.cwd, '/workspace/from-stop');
    assert.equal(memoryPosts[2].body.metadata.cwd, null);
  } finally {
    await gateway.close();
    fs.rmSync(pluginData, { recursive: true, force: true });
  }
});
