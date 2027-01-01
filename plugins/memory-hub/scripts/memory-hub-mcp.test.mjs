import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const repositoryRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');

const MCP_SERVERS = [
  {
    name: 'plugins/memory-hub',
    script: path.join(repositoryRoot, 'plugins/memory-hub/scripts/memory-hub-mcp.mjs'),
    defaultAgent: 'codex',
    hasPurgeSourceAgent: false,
  },
  {
    name: 'plugins/antigravity-memory-hub',
    script: path.join(repositoryRoot, 'plugins/antigravity-memory-hub/scripts/memory-hub-mcp.mjs'),
    defaultAgent: 'antigravity',
    hasPurgeSourceAgent: true,
  },
];

const WRITE_AND_LIFECYCLE_TOOLS = [
  {
    name: 'memory_store',
    method: 'POST',
    path: '/v1/memories',
    args: { content: 'Use explicit timeouts on gateway calls.' },
  },
  {
    name: 'memory_patch',
    method: 'PATCH',
    path: '/v1/memories/agent/42',
    args: { category: 'agent', memoryId: '42', content: 'Updated timeout note.' },
  },
  {
    name: 'memory_archive',
    method: 'POST',
    path: '/v1/memories/agent/42/archive',
    args: { category: 'agent', memoryId: '42', reason: 'Replaced by newer guidance' },
  },
  {
    name: 'memory_forget',
    method: 'POST',
    path: '/v1/memories/agent/42/forget',
    args: { category: 'agent', memoryId: '42', reason: 'No longer relevant' },
  },
  {
    name: 'memory_restore',
    method: 'POST',
    path: '/v1/memories/agent/42/restore',
    args: { category: 'agent', memoryId: '42', reason: 'Still needed' },
  },
  {
    name: 'memory_supersede',
    method: 'POST',
    path: '/v1/memories/supersede',
    args: {
      previousCategory: 'agent',
      previousId: '42',
      content: 'Superseding timeout note.',
    },
  },
];

async function startMockGateway(t) {
  const requests = [];
  const server = createServer(async (req, res) => {
    let rawBody = '';
    for await (const chunk of req) rawBody += chunk;
    const body = rawBody ? JSON.parse(rawBody) : null;
    requests.push({ method: req.method, path: req.url, body });
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ ok: true }));
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const url = `http://127.0.0.1:${server.address().port}`;
  return { url, requests };
}

async function connectMcpClient(t, script, gatewayUrl, extraEnv = {}) {
  const require = createRequire(script);
  const { Client } = require('@modelcontextprotocol/sdk/client/index.js');
  const { StdioClientTransport } = require('@modelcontextprotocol/sdk/client/stdio.js');

  const env = {
    PATH: process.env.PATH,
    MEMORY_GATEWAY_URL: gatewayUrl,
    MEMORY_GATEWAY_TOKEN: 'mcp-test-token',
    ...extraEnv,
  };
  for (const [key, value] of Object.entries(env)) {
    if (value === undefined) delete env[key];
  }

  const client = new Client({ name: 'mcp-source-agent-test', version: '1.0.0' });
  await client.connect(
    new StdioClientTransport({
      command: process.execPath,
      args: [script],
      env,
    }),
  );
  t.after(() => client.close());
  return client;
}

for (const target of MCP_SERVERS) {
  test(`${target.name} uses MEMORY_AGENT_NAME when sourceAgent is omitted or blank, and honors explicit overrides`, async (t) => {
    const gateway = await startMockGateway(t);
    const client = await connectMcpClient(t, target.script, gateway.url, {
      MEMORY_AGENT_NAME: '  claude  ',
    });

    const { tools } = await client.listTools();
    const toolsByName = new Map(tools.map((tool) => [tool.name, tool]));
    for (const spec of WRITE_AND_LIFECYCLE_TOOLS) {
      const schema = toolsByName.get(spec.name)?.inputSchema;
      assert.ok(schema, `${spec.name} should be registered`);
      assert.equal(schema.properties.sourceAgent.default, undefined, `${spec.name}.sourceAgent should not hardcode a default`);
      assert.equal(schema.required?.includes('sourceAgent') ?? false, false, `${spec.name}.sourceAgent should be optional`);
    }
    if (target.hasPurgeSourceAgent) {
      const purgeSchema = toolsByName.get('memory_purge')?.inputSchema;
      assert.ok(purgeSchema, 'memory_purge should be registered');
      assert.equal(purgeSchema.properties.sourceAgent.default, undefined, 'memory_purge.sourceAgent should not hardcode a default');
      assert.equal(purgeSchema.required?.includes('sourceAgent') ?? false, false, 'memory_purge.sourceAgent should be optional');
    }

    for (const spec of WRITE_AND_LIFECYCLE_TOOLS) {
      // 1. Omitted sourceAgent resolves to trimmed MEMORY_AGENT_NAME.
      const omittedResult = await client.callTool({ name: spec.name, arguments: spec.args });
      assert.ok(!omittedResult.isError, `${spec.name} failed when sourceAgent omitted: ${omittedResult.content?.[0]?.text}`);
      const omittedReq = gateway.requests.at(-1);
      assert.equal(omittedReq.method, spec.method);
      assert.equal(omittedReq.path, spec.path);
      assert.equal(omittedReq.body.source_agent, 'claude', `${spec.name} should default source_agent to MEMORY_AGENT_NAME`);

      // 2. Blank/whitespace-only sourceAgent falls back to MEMORY_AGENT_NAME.
      const blankResult = await client.callTool({
        name: spec.name,
        arguments: { ...spec.args, sourceAgent: '   ' },
      });
      assert.ok(!blankResult.isError, `${spec.name} failed when sourceAgent blank: ${blankResult.content?.[0]?.text}`);
      assert.equal(gateway.requests.at(-1).body.source_agent, 'claude', `${spec.name} should ignore blank sourceAgent`);

      // 3. Explicit sourceAgent overrides MEMORY_AGENT_NAME (trimmed).
      const explicitResult = await client.callTool({
        name: spec.name,
        arguments: { ...spec.args, sourceAgent: '  reviewer-bot  ' },
      });
      assert.ok(!explicitResult.isError, `${spec.name} failed with explicit sourceAgent: ${explicitResult.content?.[0]?.text}`);
      assert.equal(gateway.requests.at(-1).body.source_agent, 'reviewer-bot', `${spec.name} should honor explicit sourceAgent`);
    }
  });

  test(`${target.name} falls back to DEFAULT_AGENT (${target.defaultAgent}) when MEMORY_AGENT_NAME is unset`, async (t) => {
    const gateway = await startMockGateway(t);
    const client = await connectMcpClient(t, target.script, gateway.url, {
      MEMORY_AGENT_NAME: undefined,
    });

    for (const spec of WRITE_AND_LIFECYCLE_TOOLS) {
      const result = await client.callTool({ name: spec.name, arguments: spec.args });
      assert.ok(!result.isError, `${spec.name} failed when MEMORY_AGENT_NAME unset: ${result.content?.[0]?.text}`);
      assert.equal(gateway.requests.at(-1).body.source_agent, target.defaultAgent);
    }
  });

  test(`${target.name} falls back to DEFAULT_AGENT (${target.defaultAgent}) when MEMORY_AGENT_NAME is blank`, async (t) => {
    const gateway = await startMockGateway(t);
    const client = await connectMcpClient(t, target.script, gateway.url, {
      MEMORY_AGENT_NAME: '   ',
    });

    for (const spec of WRITE_AND_LIFECYCLE_TOOLS) {
      const result = await client.callTool({ name: spec.name, arguments: spec.args });
      assert.ok(!result.isError, `${spec.name} failed when MEMORY_AGENT_NAME blank: ${result.content?.[0]?.text}`);
      assert.equal(gateway.requests.at(-1).body.source_agent, target.defaultAgent);
    }
  });

  test(`${target.name} memory_supersede omits blank category values and forwards trimmed or invalid non-blank overrides`, async (t) => {
    const gateway = await startMockGateway(t);
    const client = await connectMcpClient(t, target.script, gateway.url);
    const baseArgs = {
      previousCategory: 'work',
      previousId: '42',
      content: 'Superseding note.',
    };

    // Omitted, empty, and whitespace-only categories are omitted from the gateway payload.
    for (const extra of [{}, { category: '' }, { category: '   \t ' }]) {
      const res = await client.callTool({
        name: 'memory_supersede',
        arguments: { ...baseArgs, ...extra },
      });
      assert.ok(!res.isError, `memory_supersede failed for ${JSON.stringify(extra)}: ${res.content?.[0]?.text}`);
      const req = gateway.requests.at(-1);
      assert.equal(req.method, 'POST');
      assert.equal(req.path, '/v1/memories/supersede');
      assert.equal('category' in req.body, false, `category should be omitted for ${JSON.stringify(extra)}`);
    }

    // Valid overrides (including with surrounding whitespace) are trimmed and forwarded.
    for (const raw of ['notes', '  notes  ']) {
      const res = await client.callTool({
        name: 'memory_supersede',
        arguments: { ...baseArgs, category: raw },
      });
      assert.ok(!res.isError, `memory_supersede failed for ${JSON.stringify(raw)}: ${res.content?.[0]?.text}`);
      assert.equal(gateway.requests.at(-1).body.category, 'notes');
    }

    // Invalid non-blank category values are still forwarded so the gateway can reject them with 422.
    const invalidRes = await client.callTool({
      name: 'memory_supersede',
      arguments: { ...baseArgs, category: 'INVALID!' },
    });
    assert.ok(!invalidRes.isError, `memory_supersede failed for invalid category: ${invalidRes.content?.[0]?.text}`);
    assert.equal(gateway.requests.at(-1).body.category, 'INVALID!');
  });

  test(`${target.name} memory_store skips default project injection for explicit project alias keys and project: null`, async (t) => {
    const gateway = await startMockGateway(t);
    const client = await connectMcpClient(t, target.script, gateway.url, {
      MEMORY_HUB_PROFILE: 'coding',
      MEMORY_HUB_PROJECT: 'repo-a',
    });

    // Default unscoped case and non-project metadata inject MEMORY_HUB_PROJECT for category="agent".
    for (const extra of [{}, { metadata: JSON.stringify({ topic: 'infra' }) }]) {
      const res = await client.callTool({
        name: 'memory_store',
        arguments: { content: 'Workspace rule.', ...extra },
      });
      assert.ok(!res.isError, `memory_store failed for ${JSON.stringify(extra)}: ${res.content?.[0]?.text}`);
      assert.equal(gateway.requests.at(-1).body.metadata.project, 'repo-a');
    }

    // Explicit repo, repository, enrichment_project, and mixed-case/padded keys suppress default project injection.
    const aliasMetadataCases = [
      { repo: 'repo-b' },
      { repository: 'org/repo-b' },
      { enrichment_project: 'repo-b' },
      { Repo: 'repo-b' },
      { '  Repository  ': 'org/repo-b' },
      { ENRICHMENT_PROJECT: 'repo-b' },
      { Project: 'repo-b' },
    ];
    for (const meta of aliasMetadataCases) {
      const res = await client.callTool({
        name: 'memory_store',
        arguments: { content: 'Cross-repo rule.', metadata: JSON.stringify(meta) },
      });
      assert.ok(!res.isError, `memory_store failed for ${JSON.stringify(meta)}: ${res.content?.[0]?.text}`);
      const sentMetadata = gateway.requests.at(-1).body.metadata;
      assert.deepEqual(sentMetadata, meta);
      assert.equal('project' in sentMetadata, false, `metadata.project should not be injected for ${JSON.stringify(meta)}`);
    }

    // Explicit project: null is preserved instead of overwritten.
    const nullRes = await client.callTool({
      name: 'memory_store',
      arguments: { content: 'Unscoped global rule.', metadata: JSON.stringify({ project: null, topic: 'global' }) },
    });
    assert.ok(!nullRes.isError, `memory_store failed for project: null: ${nullRes.content?.[0]?.text}`);
    assert.deepEqual(gateway.requests.at(-1).body.metadata, { project: null, topic: 'global' });

    // Non-agent categories do not inject the default project.
    const nonAgentRes = await client.callTool({
      name: 'memory_store',
      arguments: { content: 'Non-agent note.', category: 'notes' },
    });
    assert.ok(!nonAgentRes.isError, `memory_store failed for category=notes: ${nonAgentRes.content?.[0]?.text}`);
    assert.deepEqual(gateway.requests.at(-1).body.metadata, {});
  });

  test(`${target.name} memory_store forwards checkSimilar and dryRun and omits them by default`, async (t) => {
    const gateway = await startMockGateway(t);
    const client = await connectMcpClient(t, target.script, gateway.url);

    const { tools } = await client.listTools();
    const storeSchema = tools.find((tool) => tool.name === 'memory_store')?.inputSchema;
    assert.ok(storeSchema, 'memory_store should be registered');
    assert.equal(storeSchema.properties.checkSimilar?.type, 'boolean');
    assert.equal(storeSchema.properties.dryRun?.type, 'boolean');

    // Default call omits check_similar and dry_run.
    const defaultRes = await client.callTool({
      name: 'memory_store',
      arguments: { content: 'Default MCP write.' },
    });
    assert.ok(!defaultRes.isError, `memory_store default failed: ${defaultRes.content?.[0]?.text}`);
    const defaultBody = gateway.requests.at(-1).body;
    assert.equal(gateway.requests.at(-1).path, "/v1/memories");
    assert.equal('check_similar' in defaultBody, false);
    assert.equal('dry_run' in defaultBody, false);

    // checkSimilar: true forwards check_similar: true.
    const checkRes = await client.callTool({
      name: 'memory_store',
      arguments: { content: 'Check similar MCP write.', checkSimilar: true },
    });
    assert.ok(!checkRes.isError, `memory_store checkSimilar failed: ${checkRes.content?.[0]?.text}`);
    const checkBody = gateway.requests.at(-1).body;
    assert.equal(gateway.requests.at(-1).path, "/v1/memories");
    assert.equal(checkBody.check_similar, true);
    assert.equal('dry_run' in checkBody, false);

    // dryRun: true forwards dry_run: true.
    const dryRes = await client.callTool({
      name: 'memory_store',
      arguments: { content: 'Dry run MCP write.', dryRun: true },
    });
    assert.ok(!dryRes.isError, `memory_store dryRun failed: ${dryRes.content?.[0]?.text}`);
    const dryBody = gateway.requests.at(-1).body;
    assert.equal(gateway.requests.at(-1).path, "/v1/memories/preview");
    assert.equal(dryBody.dry_run, true);
    assert.equal('check_similar' in dryBody, false);
  });

  test(`${target.name} memory_forget forwards optional archiveDerivedSyntheses and surfaces derived_syntheses`, async (t) => {
    const requests = [];
    let gatewayResponse = {
      category: 'agent',
      id: '42',
      status: 'forgotten',
      success: true,
      derived_syntheses: [
        { category: 'agent', id: '99', document: 'Synthesis preview', lifecycle_status: 'active' },
      ],
      derived_syntheses_truncated: false,
      warning: '1 active derived synthesis still references this note (agent/99). Review or archive them if needed.',
    };
    const server = createServer(async (req, res) => {
      let rawBody = '';
      for await (const chunk of req) rawBody += chunk;
      requests.push({ method: req.method, path: req.url, body: rawBody ? JSON.parse(rawBody) : null });
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(gatewayResponse));
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    t.after(() => new Promise((resolve) => server.close(resolve)));
    const gatewayUrl = `http://127.0.0.1:${server.address().port}`;
    const client = await connectMcpClient(t, target.script, gatewayUrl);

    const { tools } = await client.listTools();
    const forgetSchema = tools.find((tool) => tool.name === 'memory_forget')?.inputSchema;
    assert.ok(forgetSchema, 'memory_forget should be registered');
    assert.equal(forgetSchema.properties.archiveDerivedSyntheses?.type, 'boolean');
    assert.equal(forgetSchema.required?.includes('archiveDerivedSyntheses') ?? false, false);

    // Default call omits archive_derived_syntheses and surfaces derived_syntheses + warning.
    const defaultRes = await client.callTool({
      name: 'memory_forget',
      arguments: { category: 'agent', memoryId: '42', reason: 'Stale note' },
    });
    assert.ok(!defaultRes.isError, `memory_forget failed: ${defaultRes.content?.[0]?.text}`);
    assert.equal('archive_derived_syntheses' in requests.at(-1).body, false);
    const defaultPayload = JSON.parse(defaultRes.content[0].text);
    assert.equal(defaultPayload.derived_syntheses.length, 1);
    assert.equal(defaultPayload.derived_syntheses[0].id, '99');
    assert.match(defaultPayload.warning, /agent\/99/);

    // Opt-in archiveDerivedSyntheses: true forwards archive_derived_syntheses: true.
    gatewayResponse = {
      ...gatewayResponse,
      archived_derived_syntheses: [
        { category: 'agent', id: '99', document: 'Synthesis preview', lifecycle_status: 'archived' },
      ],
      failed_derived_syntheses: [],
    };
    const archiveRes = await client.callTool({
      name: 'memory_forget',
      arguments: {
        category: 'agent',
        memoryId: '42',
        reason: 'Sensitive note',
        archiveDerivedSyntheses: true,
      },
    });
    assert.ok(!archiveRes.isError, `memory_forget archive failed: ${archiveRes.content?.[0]?.text}`);
    assert.equal(requests.at(-1).body.archive_derived_syntheses, true);
    const archivePayload = JSON.parse(archiveRes.content[0].text);
    assert.equal(archivePayload.archived_derived_syntheses[0].id, '99');
  });
}
