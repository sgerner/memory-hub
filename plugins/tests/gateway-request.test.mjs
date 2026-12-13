import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { registerHooks } from 'node:module';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, '..', '..');

const MOCK_MODULES = {
  '@modelcontextprotocol/sdk/server/mcp.js': `
    export class McpServer {
      registerTool() {}
      async connect() {}
    }
  `,
  '@modelcontextprotocol/sdk/server/stdio.js': `
    export class StdioServerTransport {}
  `,
  zod: `
    const chain = () => new Proxy(function () { return chain(); }, {
      get(_t, prop) {
        if (prop === 'then') return undefined;
        return () => chain();
      },
    });
    export const object = () => chain();
    export const string = () => chain();
    export const number = () => chain();
    export const boolean = () => chain();
    export const array = () => chain();
    export const any = () => chain();
  `,
  '@opencode-ai/plugin': `
    const chain = () => new Proxy(function () { return chain(); }, {
      get(_t, prop) {
        if (prop === 'then') return undefined;
        return () => chain();
      },
    });
    export function tool(def) { return def; }
    tool.schema = {
      string: () => chain(),
      number: () => chain(),
      boolean: () => chain(),
    };
  `,
};

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (Object.hasOwn(MOCK_MODULES, specifier)) {
      return {
        url: `mock-plugin-dep:///${encodeURIComponent(specifier)}`,
        shortCircuit: true,
      };
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.startsWith('mock-plugin-dep:///')) {
      const specifier = decodeURIComponent(url.slice('mock-plugin-dep:///'.length));
      return {
        format: 'module',
        source: MOCK_MODULES[specifier],
        shortCircuit: true,
      };
    }
    return nextLoad(url, context);
  },
});

const codexHook = await import(path.join(REPO_ROOT, 'plugins/memory-hub/hooks/memory-hub-hook.mjs'));
const codexMcp = await import(path.join(REPO_ROOT, 'plugins/memory-hub/scripts/memory-hub-mcp.mjs'));
const antigravityHook = await import(
  path.join(REPO_ROOT, 'plugins/antigravity-memory-hub/hooks/memory-hub-hooks.mjs')
);
const antigravityMcp = await import(
  path.join(REPO_ROOT, 'plugins/antigravity-memory-hub/scripts/memory-hub-mcp.mjs')
);
const { MemoryHubPlugin } = await import(path.join(REPO_ROOT, '.opencode/plugins/memory-hub.js'));

const openCodePlugin = await MemoryHubPlugin({
  client: { app: { log: async () => {} } },
});

const PLUGINS = [
  {
    name: 'codex hook (plugins/memory-hub/hooks/memory-hub-hook.mjs)',
    invoke: () => codexHook.gatewayRequest('/v1/queue-status', { timeoutMs: 1500 }),
  },
  {
    name: 'codex mcp (plugins/memory-hub/scripts/memory-hub-mcp.mjs)',
    invoke: () => codexMcp.gatewayRequest('/v1/queue-status'),
  },
  {
    name: 'opencode plugin (.opencode/plugins/memory-hub.js)',
    invoke: async () => JSON.parse(await openCodePlugin.tool.memory_queue_status.execute({})),
  },
  {
    name: 'antigravity hook (plugins/antigravity-memory-hub/hooks/memory-hub-hooks.mjs)',
    invoke: () => antigravityHook.gatewayRequest('/v1/queue-status', { timeoutMs: 1500 }),
  },
  {
    name: 'antigravity mcp (plugins/antigravity-memory-hub/scripts/memory-hub-mcp.mjs)',
    invoke: () => antigravityMcp.gatewayRequest('/v1/queue-status'),
  },
];

async function findClosedPort(host = '127.0.0.2') {
  return await new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, host, () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

function withEnv(overrides, fn) {
  const previous = {};
  for (const [key, value] of Object.entries(overrides)) {
    previous[key] = Object.hasOwn(process.env, key) ? process.env[key] : undefined;
    if (value === undefined) {
      delete process.env[key];
    } else {
      process.env[key] = value;
    }
  }
  const restore = () => {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) {
        delete process.env[key];
      } else {
        process.env[key] = value;
      }
    }
  };
  return Promise.resolve()
    .then(fn)
    .finally(restore);
}

async function runNodeScript(scriptPath, args, { input, env }) {
  return await new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [scriptPath, ...args], {
      env,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', (chunk) => {
      stdout += chunk;
    });
    child.stderr.on('data', (chunk) => {
      stderr += chunk;
    });
    child.on('error', reject);
    child.on('close', (status) => {
      resolve({ status, stdout, stderr });
    });
    child.stdin.end(input);
  });
}

test('single-target gateway policy across all five plugins', async (t) => {
  const receivedRequests = [];
  const localServer = http.createServer((req, res) => {
    receivedRequests.push({
      method: req.method,
      url: req.url,
      authorization: req.headers.authorization || '',
    });
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(
      JSON.stringify({
        ok: true,
        totals: { embedding_pending: 2, enrichment_pending: 1 },
        results: [{ category: 'code', id: 41, summary: 'Localhost recall test result.' }],
      })
    );
  });

  await new Promise((resolve, reject) => {
    localServer.once('error', reject);
    localServer.listen(3112, '127.0.0.1', resolve);
  });

  t.after(async () => {
    await new Promise((resolve) => localServer.close(resolve));
  });

  const closedPort = await findClosedPort('127.0.0.2');
  const unreachableRemoteUrl = `https://127.0.0.2:${closedPort}`;
  const canaryToken = 'CANARY_GW_TOKEN_LOCAL_TEST';

  for (const plugin of PLUGINS) {
    await t.test(`${plugin.name}: does not fall back to 127.0.0.1:3112 when remote HTTPS URL fails`, async () => {
      receivedRequests.length = 0;
      await withEnv(
        {
          MEMORY_GATEWAY_URL: unreachableRemoteUrl,
          MEMORY_GATEWAY_TOKEN: canaryToken,
        },
        async () => {
          await assert.rejects(() => plugin.invoke());
        }
      );
      assert.equal(receivedRequests.length, 0, 'localhost:3112 must receive zero requests');
    });

    await t.test(`${plugin.name}: rejects malformed MEMORY_GATEWAY_URL without contacting localhost`, async () => {
      for (const badUrl of ['not-a-valid-url', '://missing-scheme', 'ftp://127.0.0.1:3112', '/']) {
        receivedRequests.length = 0;
        await withEnv(
          {
            MEMORY_GATEWAY_URL: badUrl,
            MEMORY_GATEWAY_TOKEN: canaryToken,
          },
          async () => {
            await assert.rejects(() => plugin.invoke(), /Invalid MEMORY_GATEWAY_URL/);
          }
        );
        assert.equal(receivedRequests.length, 0, `localhost:3112 must receive zero requests for ${badUrl}`);
      }
    });

    await t.test(`${plugin.name}: uses http://127.0.0.1:3112 when MEMORY_GATEWAY_URL is unset or blank`, async () => {
      for (const unsetOrBlank of [undefined, '', '   ']) {
        receivedRequests.length = 0;
        await withEnv(
          {
            MEMORY_GATEWAY_URL: unsetOrBlank,
            MEMORY_GATEWAY_TOKEN: canaryToken,
          },
          async () => {
            const payload = await plugin.invoke();
            assert.equal(payload.ok, true);
          }
        );
        assert.equal(receivedRequests.length, 1);
        assert.equal(receivedRequests[0].url, '/v1/queue-status');
        assert.equal(receivedRequests[0].authorization, `Bearer ${canaryToken}`);
      }
    });
  }

  await t.test('codex hook CLI: fails open without contacting 127.0.0.1:3112 on remote failure or invalid URL', async (t) => {
    const hookScript = path.join(REPO_ROOT, 'plugins/memory-hub/hooks/memory-hub-hook.mjs');
    const tempDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-codex-cli-'));
    t.after(async () => {
      await rm(tempDir, { recursive: true, force: true });
    });

    const promptInput = JSON.stringify({
      hook_event_name: 'UserPromptSubmit',
      prompt: 'Recall prior decisions for this project',
      turn_id: 'cli-test-turn',
    }) + '\n';

    for (const gatewayUrl of [unreachableRemoteUrl, '://invalid-url']) {
      receivedRequests.length = 0;
      const result = await runNodeScript(hookScript, [], {
        input: promptInput,
        env: {
          ...process.env,
          PLUGIN_DATA: tempDir,
          MEMORY_HUB_PROFILE: 'coding',
          MEMORY_GATEWAY_URL: gatewayUrl,
          MEMORY_GATEWAY_TOKEN: canaryToken,
        },
      });
      assert.equal(result.status, 0, result.stderr);
      const output = JSON.parse(result.stdout);
      assert.deepEqual(output, { continue: true });
      assert.equal(output.hookSpecificOutput, undefined);
      assert.equal(receivedRequests.length, 0, `localhost:3112 must receive zero requests for ${gatewayUrl}`);
    }

    receivedRequests.length = 0;
    const envWithoutUrl = {
      ...process.env,
      PLUGIN_DATA: tempDir,
      MEMORY_HUB_PROFILE: 'coding',
      MEMORY_GATEWAY_TOKEN: canaryToken,
    };
    delete envWithoutUrl.MEMORY_GATEWAY_URL;
    const defaultResult = await runNodeScript(hookScript, [], {
      input: promptInput,
      env: envWithoutUrl,
    });
    assert.equal(defaultResult.status, 0, defaultResult.stderr);
    const defaultOutput = JSON.parse(defaultResult.stdout);
    assert.equal(defaultOutput.continue, true);
    assert.ok(defaultOutput.hookSpecificOutput?.additionalContext?.includes('Localhost recall test result.'));
    assert.equal(receivedRequests.length, 1);
    assert.equal(receivedRequests[0].url, '/v1/recall');
  });

  await t.test('antigravity hook CLI: fails open without contacting 127.0.0.1:3112 on remote failure or invalid URL', async (t) => {
    const hookScript = path.join(REPO_ROOT, 'plugins/antigravity-memory-hub/hooks/memory-hub-hooks.mjs');
    const tempDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-antigravity-cli-'));
    t.after(async () => {
      await rm(tempDir, { recursive: true, force: true });
    });

    const transcriptPath = path.join(tempDir, 'transcript.jsonl');
    await writeFile(
      transcriptPath,
      `${JSON.stringify({
        source: 'USER_EXPLICIT',
        type: 'USER_INPUT',
        content: '<USER_REQUEST>Recall prior decisions for this project</USER_REQUEST>',
      })}\n`,
      'utf8'
    );

    let convIndex = 0;
    for (const gatewayUrl of [unreachableRemoteUrl, '://invalid-url']) {
      receivedRequests.length = 0;
      const result = await runNodeScript(hookScript, ['pre-invocation'], {
        input: JSON.stringify({ conversationId: `cli-fail-${++convIndex}`, transcriptPath }) + '\n',
        env: {
          ...process.env,
          MEMORY_PLUGIN_STATE_DIR: tempDir,
          MEMORY_HUB_PROFILE: 'coding',
          MEMORY_GATEWAY_URL: gatewayUrl,
          MEMORY_GATEWAY_TOKEN: canaryToken,
        },
      });
      assert.equal(result.status, 0, result.stderr);
      const output = JSON.parse(result.stdout);
      assert.deepEqual(output, { injectSteps: [] });
      assert.equal(receivedRequests.length, 0, `localhost:3112 must receive zero requests for ${gatewayUrl}`);
    }

    receivedRequests.length = 0;
    const envWithoutUrl = {
      ...process.env,
      MEMORY_PLUGIN_STATE_DIR: tempDir,
      MEMORY_HUB_PROFILE: 'coding',
      MEMORY_GATEWAY_TOKEN: canaryToken,
    };
    delete envWithoutUrl.MEMORY_GATEWAY_URL;
    const defaultResult = await runNodeScript(hookScript, ['pre-invocation'], {
      input: JSON.stringify({ conversationId: 'cli-default', transcriptPath }) + '\n',
      env: envWithoutUrl,
    });
    assert.equal(defaultResult.status, 0, defaultResult.stderr);
    const defaultOutput = JSON.parse(defaultResult.stdout);
    assert.ok(defaultOutput.injectSteps?.[0]?.ephemeralMessage?.includes('Localhost recall test result.'));
    assert.equal(receivedRequests.length, 1);
    assert.equal(receivedRequests[0].url, '/v1/recall');
  });
});
