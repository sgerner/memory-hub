import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import net from 'node:net';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const PASSWORD = 'test-password-123';
const HUB_TOKEN = 'test-hub-token';
const authHeader = 'Basic ' + Buffer.from(`memory:${PASSWORD}`).toString('base64');

function getFreePort() {
	return new Promise((resolve, reject) => {
		const srv = net.createServer();
		srv.unref();
		srv.on('error', reject);
		srv.listen(0, '127.0.0.1', () => {
			const addr = srv.address();
			if (!addr || typeof addr === 'string') {
				srv.close(() => reject(new Error('Failed to allocate port')));
				return;
			}
			const { port } = addr;
			srv.close(() => resolve(port));
		});
	});
}

async function waitForServer(baseUrl, proc, headers = {}) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) throw new Error(`Dashboard exited early with code ${proc.exitCode}`);
		try {
			const res = await fetch(`${baseUrl}/`, { headers });
			if (res.ok || res.status === 401) return;
		} catch {
			// still starting
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server');
}

const mockResponses = {
	'work:brief': {
		items: [
			{
				id: 'doc-1',
				category: 'documents',
				title: 'Q4 architecture plan',
				results: [
					{
						category: 'obsidian',
						id: 'ev-title',
						title: 'Migration checklist',
						excerpt: 'Checklist details that should yield to proof.title.'
					},
					{
						category: 'emails',
						id: 'ev-excerpt',
						title: '',
						excerpt: 'Line one\n  with extra   whitespace for evidence excerpt context.'
					},
					{
						category: 'code',
						id: 'ev-fallback',
						title: '   ',
						excerpt: '   '
					}
				]
			},
			{
				id: 'doc-untitled',
				category: 'agent',
				title: '   '
			}
		]
	},
	'atlas:people': {
		items: [
			{
				id: 'person-1',
				name: 'Alice Chen',
				source_count: 4
			}
		]
	},
	'atlas:timeline': {
		items: [
			{
				id: 'msg-409',
				category: 'emails',
				title: 'Re: Revised architecture document timing',
				occurred_at: '2026-03-14T15:00:00Z'
			}
		]
	},
	'chronicle:history': {
		items: [
			{
				id: 'assert-v2',
				assertion_id: 'assert-v2',
				subject: 'Atlas',
				predicate: 'delivery_date',
				value: '2026-03-20',
				valid_from: '2026-03-14T15:00:00Z',
				valid_to: null,
				current: true,
				source: { category: 'emails', id: 'msg-409' }
			},
			{
				id: 'assert-v1',
				assertion_id: 'assert-v1',
				subject: 'Atlas',
				predicate: 'delivery_date',
				value: '2026-03-15',
				valid_from: '2026-03-01T09:00:00Z',
				valid_to: '2026-03-14T15:00:00Z',
				current: false,
				evidence: {
					references: [
						{ category: 'documents', id: 'doc-101' },
						{ category: 'obsidian', id: 'note-7' }
					]
				}
			}
		]
	},
	'operations:summary': {
		items: [
			{
				id: 'agent-1',
				name: 'Claude Code',
				calls: 12,
				errors: 0,
				p95_ms: 45,
				bytes: 1024,
				context_calls: 5,
				abstained: 0,
				helpful: 3,
				actions: [{ tool: 'memory', action: 'recall', calls: 12, errors: 0 }]
			},
			{
				id: 'agent-2',
				name: 'Cursor   Agent',
				calls: 4,
				errors: 1,
				actions: []
			},
			{
				id: 'agent-3',
				name: '   ',
				calls: 1,
				errors: 0,
				actions: []
			}
		]
	}
};

const fetchStubSource = `
const origFetch = globalThis.fetch;
const responses = ${JSON.stringify(mockResponses)};
globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url.startsWith('http://personal-hub:3122/tools/')) {
		const tool = url.slice('http://personal-hub:3122/tools/'.length);
		const body = JSON.parse(String(init?.body || '{}'));
		const key = tool + ':' + body.action;
		if (Object.hasOwn(responses, key)) {
			return new Response(JSON.stringify(responses[key]), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}
	}
	return origFetch(input, init);
};
`;

const fetchStubImport = `data:text/javascript,${encodeURIComponent(fetchStubSource)}`;

test('Personal Hub action links expose contextual aria-labels and hide decorative arrows', async (t) => {
	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const stderrChunks = [];

	const proc = spawn(process.execPath, ['--import', fetchStubImport, serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD,
			HUB_DASHBOARD_TOKEN: HUB_TOKEN
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});
	proc.stderr.on('data', (chunk) => stderrChunks.push(chunk));
	t.after(() => {
		if (proc.exitCode === null) proc.kill('SIGTERM');
	});

	await waitForServer(baseUrl, proc, { authorization: authHeader });

	// 1. Today view: Open source and View evidence links
	const todayRes = await fetch(`${baseUrl}/personal?view=Today`, {
		headers: { authorization: authHeader }
	});
	assert.equal(todayRes.status, 200, Buffer.concat(stderrChunks).toString());
	const todayHtml = await todayRes.text();

	assert.match(
		todayHtml,
		/<a[^>]*href="\/memories\/documents\/doc-1"[^>]*aria-label="Open source: Q4 architecture plan"[^>]*>Open source <span aria-hidden="true">↗<\/span><\/a>/,
		'Open source link renders contextual aria-label and hides decorative arrow'
	);

	// Untitled item omits aria-label instead of rendering a trailing colon
	const untitledLinkMatch = todayHtml.match(/<a\b[^>]*href="\/memories\/agent\/doc-untitled"[^>]*>[\s\S]*?<\/a>/);
	assert.ok(untitledLinkMatch, 'expected Open source link for untitled item');
	assert.ok(!/aria-label=/i.test(untitledLinkMatch[0]), 'untitled item Open source link omits aria-label');
	assert.match(
		untitledLinkMatch[0],
		/>Open source <span aria-hidden="true">↗<\/span><\/a>/,
		'untitled item Open source link still hides decorative arrow'
	);

	// View evidence prefers proof.title, then normalized proof.excerpt, then itemLabel
	assert.match(
		todayHtml,
		/<a[^>]*href="\/memories\/obsidian\/ev-title"[^>]*aria-label="View evidence: Migration checklist"[^>]*>View evidence <span aria-hidden="true">↗<\/span><\/a>/,
		'View evidence prefers proof.title when present'
	);
	assert.match(
		todayHtml,
		/<a[^>]*href="\/memories\/emails\/ev-excerpt"[^>]*aria-label="View evidence: Line one with extra whitespace for evidence excerpt context\."[^>]*>View evidence <span aria-hidden="true">↗<\/span><\/a>/,
		'View evidence falls back to normalized proof.excerpt when proof.title is empty'
	);
	assert.match(
		todayHtml,
		/<a[^>]*href="\/memories\/code\/ev-fallback"[^>]*aria-label="View evidence: Q4 architecture plan"[^>]*>View evidence <span aria-hidden="true">↗<\/span><\/a>/,
		'View evidence falls back to itemLabel when proof title and excerpt are blank'
	);

	// 2. People view: View timeline link
	const peopleRes = await fetch(`${baseUrl}/personal?view=People`, {
		headers: { authorization: authHeader }
	});
	assert.equal(peopleRes.status, 200, Buffer.concat(stderrChunks).toString());
	const peopleHtml = await peopleRes.text();

	assert.match(
		peopleHtml,
		/<a[^>]*href="\/personal\?view=Timeline&amp;person=Alice%20Chen"[^>]*aria-label="View timeline · 4 sources: Alice Chen"[^>]*>View timeline · 4 sources<\/a>/,
		'People view timeline link renders contextual aria-label with source count and name'
	);

	// 3. Timeline view: Chronicle lineage source links carry contextual aria-labels and hide decorative arrows
	const timelineRes = await fetch(`${baseUrl}/personal?view=Timeline&person=Alice%20Chen`, {
		headers: { authorization: authHeader }
	});
	assert.equal(timelineRes.status, 200, Buffer.concat(stderrChunks).toString());
	const timelineHtml = await timelineRes.text();

	assert.match(
		timelineHtml,
		/<a[^>]*href="\/memories\/emails\/msg-409"[^>]*aria-label="Open source: Atlas · delivery_date — 2026-03-20"[^>]*>\s*Open source <span aria-hidden="true">↗<\/span>\s*<\/a>/,
		'Chronicle single source link renders contextual aria-label with version heading and hides decorative arrow'
	);
	assert.match(
		timelineHtml,
		/<a[^>]*href="\/memories\/documents\/doc-101"[^>]*aria-label="documents:doc-101: Atlas · delivery_date — 2026-03-15"[^>]*>\s*documents:doc-101 <span aria-hidden="true">↗<\/span>\s*<\/a>/,
		'Chronicle multi-source link renders contextual aria-label with source label and version heading'
	);

	// 4. Agents view: Tool activity summaries carry contextual aria-labels when agent.name is non-empty and omit aria-label when blank
	const agentsRes = await fetch(`${baseUrl}/personal?view=Agents`, {
		headers: { authorization: authHeader }
	});
	assert.equal(agentsRes.status, 200, Buffer.concat(stderrChunks).toString());
	const agentsHtml = await agentsRes.text();

	assert.match(
		agentsHtml,
		/<summary\b[^>]*\baria-label="Tool activity: Claude Code"[^>]*>\s*Tool activity\s*<\/summary>/,
		'Agents Tool activity summary renders contextual aria-label for named agent'
	);
	assert.match(
		agentsHtml,
		/<summary\b[^>]*\baria-label="Tool activity: Cursor Agent"[^>]*>\s*Tool activity\s*<\/summary>/,
		'Agents Tool activity summary normalizes whitespace in agent.name'
	);
	const toolActivitySummaries = [...agentsHtml.matchAll(/<summary\b[^>]*>\s*Tool activity\s*<\/summary>/g)];
	assert.equal(toolActivitySummaries.length, 3, 'expected 3 Tool activity summaries for 3 agents');
	assert.ok(
		!/aria-label=/i.test(toolActivitySummaries[2][0]),
		'Agent with blank name omits aria-label on Tool activity summary instead of rendering a trailing colon'
	);
});
