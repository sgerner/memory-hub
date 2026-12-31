import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const GATEWAY_TOKEN = 'dashboard-gateway-semantic-test-token';
const MAIL_TOKEN = 'dashboard-mail-semantic-test-token';
const HUB_TOKEN = 'test-hub-semantic-token';
const PASSWORD = 'semantic-test-password-123';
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

function startFakeGateway(port) {
	const activeMemory = {
		category: 'agent',
		id: 'mem-1',
		document: 'Rotate gateway API tokens every 90 days.',
		metadata: {
			title: 'Token rotation policy',
			memory_kind: 'decision',
			retention: 'normal',
			source: 'test',
			recorded_at: '2026-12-12T10:00:00Z',
			lifecycle_status: 'active'
		}
	};

	const server = createServer((req, res) => {
		const chunks = [];
		req.on('data', (chunk) => chunks.push(chunk));
		req.on('end', () => {
			const url = new URL(req.url ?? '/', 'http://gateway.test');
			const send = (status, body) => {
				res.writeHead(status, { 'Content-Type': 'application/json' });
				res.end(JSON.stringify(body));
			};
			const pathname = url.pathname;

			if (pathname === '/v1/queue-status') {
				return send(200, {
					totals: { embedding_pending: 2, enrichment_pending: 1 },
					categories: {},
					generated_at: '2026-12-12T00:00:00Z'
				});
			}
			if (pathname === '/v1/memories/agent/mem-1') {
				return send(200, activeMemory);
			}
			if (pathname === '/v1/memories/agent') {
				return send(200, { memories: [activeMemory] });
			}
			if (pathname === '/v1/memories' && req.method === 'POST') {
				return send(200, { id: 'mem-new-1' });
			}
			if (pathname === '/v1/recall' && req.method === 'POST') {
				return send(200, { results: [activeMemory] });
			}
			if (pathname.startsWith('/v1/memories/')) {
				return send(200, { memories: [] });
			}
			if (pathname === '/v1/mail/accounts') {
				return send(200, { accounts: ['work'] });
			}
			if (pathname === '/v1/mail/list') {
				return send(200, { messages: [], next_before_uid: null });
			}
			if (pathname === '/v1/mail/history') {
				return send(200, { actions: [] });
			}
			if (pathname === '/v1/mail/draft') {
				return send(200, { status: 'completed', action_id: 'act-draft-1', draft_id: 'draft-1', version: 'v1' });
			}
			return send(404, { detail: `Unexpected: ${pathname}` });
		});
	});
	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

const mockAgentsPayload = {
	items: [
		{
			id: 'agent-1',
			name: 'Claude Desktop',
			calls: 42,
			errors: 0,
			p95_ms: 185,
			bytes: 12400,
			context_calls: 19,
			abstained: 1,
			helpful: 11,
			actions: [{ tool: 'focus', action: 'context', calls: 19, errors: 0 }]
		},
		{
			id: 'agent-2',
			name: 'Codex CLI',
			calls: 18,
			errors: 1,
			p95_ms: 210,
			bytes: 6400,
			context_calls: 8,
			abstained: 0,
			helpful: 5,
			actions: [{ tool: 'atlas', action: 'sources', calls: 8, errors: 1 }]
		}
	]
};

const fetchStubSource = `
const origFetch = globalThis.fetch;
const agentsPayload = ${JSON.stringify(mockAgentsPayload)};
globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/operations') {
		return new Response(JSON.stringify(agentsPayload), {
			status: 200,
			headers: { 'content-type': 'application/json' }
		});
	}
	return origFetch(input, init);
};
`;

const fetchStubImport = `data:text/javascript,${encodeURIComponent(fetchStubSource)}`;

async function stop(proc) {
	if (proc.exitCode !== null) return;
	proc.kill('SIGTERM');
	await new Promise((resolve) => proc.once('exit', resolve));
}

test('WCAG 2.2 SC 1.3.1 semantic HTML and ARIA associations across /, /memories/[category]/[id], /personal?view=Agents, and /settings', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-semantic-a11y-test-'));
	await mkdir(path.join(dataDir, 'status'), { recursive: true });
	await mkdir(path.join(dataDir, 'backups'), { recursive: true });
	await writeFile(
		path.join(dataDir, 'status', 'email-worker.json'),
		JSON.stringify({
			service: 'email-worker',
			status: 'error',
			current_account: 'work',
			last_error: 'IMAP authentication failed'
		})
	);
	await writeFile(
		path.join(dataDir, 'backups', 'manifest.json'),
		JSON.stringify({
			repository: 'kopia-local',
			last_snapshot: '2026-12-12T03:00:00Z',
			nested: {
				snapshots: 14,
				compression: 'zstd'
			}
		})
	);

	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const gateway = await startFakeGateway(gatewayPort);
	const baseUrl = `http://127.0.0.1:${dashboardPort}`;
	const proc = spawn(process.execPath, ['--import', fetchStubImport, serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(dashboardPort),
			ORIGIN: baseUrl,
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
			MEMORY_GATEWAY_TOKEN: GATEWAY_TOKEN,
			MEMORY_MAIL_ADMIN_TOKEN: MAIL_TOKEN,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD,
			HUB_DASHBOARD_TOKEN: HUB_TOKEN
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc, { authorization: authHeader });

		// 1. /: #health is a named <aside aria-label="System status"> containing worker alerts, with no <h2> before <h1>Memory</h1>.
		const homeRes = await fetch(`${baseUrl}/`, { headers: { authorization: authHeader } });
		assert.equal(homeRes.status, 200, `GET / failed; stderr=${stderr}`);
		const homeHtml = await homeRes.text();

		assert.match(
			homeHtml,
			/<button[^>]*aria-controls="health"[^>]*>/,
			'header status toggle must keep aria-controls="health"'
		);
		const asideMatch = homeHtml.match(
			/<aside\b[^>]*\bid="health"[^>]*\baria-label="System status"[^>]*>([\s\S]*?)<\/aside>/
		);
		assert.ok(asideMatch, '/ must render #health as <aside id="health" aria-label="System status">');
		assert.match(
			asideMatch[1],
			/<div\b[^>]*\brole="alert"[^>]*>[\s\S]*?Email worker[\s\S]*?IMAP authentication failed/,
			'#health <aside> landmark must contain worker role="alert" banners'
		);

		const h1Index = homeHtml.search(/<h1\b[^>]*>\s*Memory\s*<\/h1>/);
		assert.ok(h1Index > -1, '/ must render <h1>Memory</h1>');
		const beforeH1 = homeHtml.slice(0, h1Index);
		assert.ok(!/<h2\b/i.test(beforeH1), '/ must not render any <h2> before <h1>Memory</h1>');

		const layoutSource = await readFile(path.join(dashboardDir, 'src', 'routes', '+layout.svelte'), 'utf8');
		assert.match(
			layoutSource,
			/<p class="text-xl font-semibold">System status<\/p>/,
			'+layout.svelte must render System status title as <p> instead of <h2>'
		);
		assert.ok(
			!/<h2\b[^>]*>System status<\/h2>/.test(layoutSource),
			'+layout.svelte must not render <h2>System status</h2>'
		);

		// 2. /memories/[category]/[id]: invalid supersede submission renders #supersede-error linked by aria-describedby and aria-invalid="true".
		const invalidSupersedeRes = await fetch(`${baseUrl}/memories/agent/mem-1?/supersede`, {
			method: 'POST',
			headers: {
				accept: 'text/html',
				'content-type': 'application/x-www-form-urlencoded',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({
				content: '   ',
				kind: 'decision',
				retention: 'normal',
				reason: ''
			}).toString()
		});
		assert.equal(invalidSupersedeRes.status, 400, `POST invalid supersede failed; stderr=${stderr}`);
		const invalidSupersedeHtml = await invalidSupersedeRes.text();

		assert.match(
			invalidSupersedeHtml,
			/<p\b[^>]*\bid="supersede-error"[^>]*\brole="status"[^>]*>Replacement content is required\.<\/p>/,
			'invalid supersede form must render <p id="supersede-error" role="status">'
		);
		const textareaMatch = invalidSupersedeHtml.match(/<textarea\b[^>]*\bid="supersede-content"[^>]*>/);
		assert.ok(textareaMatch, 'invalid supersede form must render #supersede-content textarea');
		assert.match(textareaMatch[0], /\baria-invalid="true"/, '#supersede-content must set aria-invalid="true" on error');
		assert.match(
			textareaMatch[0],
			/\baria-describedby="supersede-error"/,
			'#supersede-content must set aria-describedby="supersede-error" on error'
		);

		const memoryPageSource = await readFile(
			path.join(dashboardDir, 'src', 'routes', 'memories', '[category]', '[id]', '+page.svelte'),
			'utf8'
		);
		assert.match(
			memoryPageSource,
			/aria-describedby=\{supersedeError\?\.message \? 'supersede-error' : undefined\}/,
			'#supersede-content must conditionally bind aria-describedby only when supersedeError?.message is present'
		);

		// 3. /personal?view=Agents: section uses <h2> and every agent <article> uses <h3>.
		const agentsRes = await fetch(`${baseUrl}/personal?view=Agents`, {
			headers: { authorization: authHeader }
		});
		assert.equal(agentsRes.status, 200, `GET /personal?view=Agents failed; stderr=${stderr}`);
		const agentsHtml = await agentsRes.text();

		assert.match(
			agentsHtml,
			/<h2\b[^>]*>Personal bridge · past 30 days<\/h2>/,
			'/personal?view=Agents must render section <h2> heading'
		);
		const articleMatches = [...agentsHtml.matchAll(/<article\b[^>]*>([\s\S]*?)<\/article>/g)];
		assert.equal(articleMatches.length, 2, 'expected two agent <article> cards');
		for (const [index, match] of articleMatches.entries()) {
			const expectedName = mockAgentsPayload.items[index].name;
			assert.match(
				match[1],
				new RegExp(`<h3\\b[^>]*>${expectedName}</h3>`),
				`agent card ${expectedName} must render as <h3>`
			);
			assert.ok(!/<h2\b/i.test(match[1]), `agent card ${expectedName} must not render <h2>`);
		}

		// 4. /settings: System Backup manifest renders <dl> with <dt> and <dd> per flattened entry.
		const settingsRes = await fetch(`${baseUrl}/settings`, {
			headers: { authorization: authHeader }
		});
		assert.equal(settingsRes.status, 200, `GET /settings failed; stderr=${stderr}`);
		const settingsHtml = await settingsRes.text();

		const backupDlMatch = settingsHtml.match(/<dl\b[^>]*class="divide-y divide-surface-800"[^>]*>([\s\S]*?)<\/dl>/);
		assert.ok(backupDlMatch, '/settings System Backup manifest must render a <dl>');
		const dtMatches = [...backupDlMatch[1].matchAll(/<dt\b[^>]*>([\s\S]*?)<\/dt>/g)].map((m) => m[1].trim());
		const ddMatches = [...backupDlMatch[1].matchAll(/<dd\b[^>]*>([\s\S]*?)<\/dd>/g)].map((m) => m[1].trim());
		assert.deepEqual(dtMatches, ['repository', 'last_snapshot', 'nested.snapshots', 'nested.compression']);
		assert.deepEqual(ddMatches, ['kopia-local', '2026-12-12T03:00:00Z', '14', 'zstd']);
		assert.ok(!/<span\b/i.test(backupDlMatch[1]), 'System Backup manifest <dl> should not use <span> for keys/values');

		assert.match(
			settingsHtml,
			/<h4\b[^>]*\btabindex="-1"[^>]*>\s*File Explorer\s*<\/h4>/,
			'/settings must render File Explorer as <h4 tabindex="-1">'
		);
		assert.ok(
			!/<p\b[^>]*>\s*File Explorer\s*<\/p>/i.test(settingsHtml),
			'/settings must not render File Explorer as <p>'
		);
		assert.match(
			settingsHtml,
			/<h4\b[^>]*\btabindex="-1"[^>]*>\s*Vault Explorer\s*<\/h4>/,
			'/settings must render Vault Explorer as <h4 tabindex="-1">'
		);
		assert.ok(
			!/<p\b[^>]*>\s*Vault Explorer\s*<\/p>/i.test(settingsHtml),
			'/settings must not render Vault Explorer as <p>'
		);

		// 5. Home (/) and Mail (/mail) form error banners expose stable IDs linked via aria-invalid and aria-describedby.
		const postForm = (route, fields) =>
			fetch(`${baseUrl}${route}`, {
				method: 'POST',
				headers: {
					accept: 'text/html',
					'content-type': 'application/x-www-form-urlencoded',
					origin: baseUrl,
					authorization: authHeader
				},
				body: new URLSearchParams(fields).toString()
			});

		// 5a. Initial GET / renders no aria-invalid="true" and no dangling home-form-error reference.
		assert.ok(!/\baria-invalid="true"/.test(homeHtml), 'initial GET / must not render aria-invalid="true"');
		assert.ok(!/\bhome-form-error\b/.test(homeHtml), 'initial GET / must not reference home-form-error');

		// 5b. Invalid ?/recall (blank query) -> #home-form-error + #query-input linked.
		const blankRecallRes = await postForm('/?/recall', { query: '   ', project: '' });
		assert.equal(blankRecallRes.status, 400, `POST blank ?/recall failed; stderr=${stderr}`);
		const blankRecallHtml = await blankRecallRes.text();
		assert.match(
			blankRecallHtml,
			/<p\b[^>]*\brole="alert"[^>]*\bid="home-form-error"[^>]*>Enter a search query\.<\/p>/,
			'blank ?/recall must render <p role="alert" id="home-form-error">'
		);
		const queryInputMatch = blankRecallHtml.match(/<textarea\b[^>]*\bid="query-input"[^>]*>/);
		assert.ok(queryInputMatch, 'blank ?/recall must render #query-input');
		assert.match(queryInputMatch[0], /\baria-invalid="true"/, '#query-input must set aria-invalid="true" on blank query');
		assert.match(
			queryInputMatch[0],
			/\baria-describedby="home-form-error"/,
			'#query-input must reference home-form-error on blank query'
		);

		// 5c. Invalid ?/recall (overlong project) -> #home-form-error + #query-project linked.
		const overlongRecallRes = await postForm('/?/recall', { query: 'tokens', project: 'p'.repeat(201) });
		assert.equal(overlongRecallRes.status, 400, `POST overlong project ?/recall failed; stderr=${stderr}`);
		const overlongRecallHtml = await overlongRecallRes.text();
		assert.match(
			overlongRecallHtml,
			/<p\b[^>]*\brole="alert"[^>]*\bid="home-form-error"[^>]*>Project filter must be 200 characters or fewer\.<\/p>/,
			'overlong project ?/recall must render <p role="alert" id="home-form-error">'
		);
		const queryProjectMatch = overlongRecallHtml.match(/<input\b[^>]*\bid="query-project"[^>]*>/);
		assert.ok(queryProjectMatch, 'overlong project ?/recall must render #query-project');
		assert.match(queryProjectMatch[0], /\baria-invalid="true"/, '#query-project must set aria-invalid="true" on error');
		assert.match(
			queryProjectMatch[0],
			/\baria-describedby="home-form-error"/,
			'#query-project must reference home-form-error on error'
		);

		// 5d. Invalid ?/store (blank content) -> #home-form-error + #record-content linked, #record-project keeps record-project-help only.
		const blankStoreRes = await postForm('/?/store', { content: '   ', project: 'alpha' });
		assert.equal(blankStoreRes.status, 400, `POST blank ?/store failed; stderr=${stderr}`);
		const blankStoreHtml = await blankStoreRes.text();
		assert.match(
			blankStoreHtml,
			/<p\b[^>]*\brole="alert"[^>]*\bid="home-form-error"[^>]*>Memory content is required\.<\/p>/,
			'blank ?/store must render <p role="alert" id="home-form-error">'
		);
		const recordContentMatch = blankStoreHtml.match(/<textarea\b[^>]*\bid="record-content"[^>]*>/);
		assert.ok(recordContentMatch, 'blank ?/store must render #record-content');
		assert.match(recordContentMatch[0], /\baria-invalid="true"/, '#record-content must set aria-invalid="true" on blank content');
		assert.match(
			recordContentMatch[0],
			/\baria-describedby="home-form-error"/,
			'#record-content must reference home-form-error on blank content'
		);
		const recordProjectCleanMatch = blankStoreHtml.match(/<input\b[^>]*\bid="record-project"[^>]*>/);
		assert.ok(recordProjectCleanMatch, 'blank ?/store must render #record-project');
		assert.ok(!/\baria-invalid="true"/.test(recordProjectCleanMatch[0]), '#record-project must not set aria-invalid="true" on content error');
		assert.match(
			recordProjectCleanMatch[0],
			/\baria-describedby="record-project-help"/,
			'#record-project must keep aria-describedby="record-project-help" when project is valid'
		);

		// 5e. Invalid ?/store (overlong project) -> #home-form-error + #record-project preserves record-project-help.
		const overlongStoreRes = await postForm('/?/store', { content: 'Valid memory content', project: 'p'.repeat(201) });
		assert.equal(overlongStoreRes.status, 400, `POST overlong project ?/store failed; stderr=${stderr}`);
		const overlongStoreHtml = await overlongStoreRes.text();
		assert.match(
			overlongStoreHtml,
			/<p\b[^>]*\brole="alert"[^>]*\bid="home-form-error"[^>]*>Project filter must be 200 characters or fewer\.<\/p>/,
			'overlong project ?/store must render <p role="alert" id="home-form-error">'
		);
		const recordProjectErrorMatch = overlongStoreHtml.match(/<input\b[^>]*\bid="record-project"[^>]*>/);
		assert.ok(recordProjectErrorMatch, 'overlong project ?/store must render #record-project');
		assert.match(recordProjectErrorMatch[0], /\baria-invalid="true"/, '#record-project must set aria-invalid="true" on overlong project');
		assert.match(
			recordProjectErrorMatch[0],
			/\baria-describedby="record-project-help home-form-error"/,
			'#record-project must preserve record-project-help alongside home-form-error'
		);

		// 5f. Successful ?/store renders no aria-invalid="true", no home-form-error, and preserves record-project-help.
		const okStoreRes = await postForm('/?/store', { content: 'Valid memory content', project: 'alpha' });
		assert.equal(okStoreRes.status, 200, `POST valid ?/store failed; stderr=${stderr}`);
		const okStoreHtml = await okStoreRes.text();
		assert.ok(!/\baria-invalid="true"/.test(okStoreHtml), 'successful ?/store must not render aria-invalid="true"');
		assert.ok(!/\bhome-form-error\b/.test(okStoreHtml), 'successful ?/store must not render or reference home-form-error');
		assert.match(
			okStoreHtml,
			/<input\b[^>]*\bid="record-project"[^>]*\baria-describedby="record-project-help"/,
			'successful ?/store must preserve record-project-help on #record-project'
		);

		// 5g. Initial GET /mail renders no aria-invalid="true" and no dangling mail-form-error reference.
		const mailRes = await fetch(`${baseUrl}/mail`, { headers: { authorization: authHeader } });
		assert.equal(mailRes.status, 200, `GET /mail failed; stderr=${stderr}`);
		const mailHtml = await mailRes.text();
		assert.ok(!/\baria-invalid="true"/.test(mailHtml), 'initial GET /mail must not render aria-invalid="true"');
		assert.ok(!/\bmail-form-error\b/.test(mailHtml), 'initial GET /mail must not reference mail-form-error');

		// 5h. Invalid /mail?/draft cases -> #mail-form-error + failing control linked.
		const draftCases = [
			{
				label: 'missing account',
				fields: { account: '', to: 'alice@example.com', subject: 'Hello', body: 'World' },
				tag: 'select',
				controlId: 'draft-account'
			},
			{
				label: 'invalid to',
				fields: { account: 'work', to: 'not-an-email', subject: 'Hello', body: 'World' },
				tag: 'input',
				controlId: 'draft-to'
			},
			{
				label: 'blank subject',
				fields: { account: 'work', to: 'alice@example.com', subject: '   ', body: 'World' },
				tag: 'input',
				controlId: 'draft-subject'
			},
			{
				label: 'blank body',
				fields: { account: 'work', to: 'alice@example.com', subject: 'Hello', body: '   ' },
				tag: 'textarea',
				controlId: 'draft-body'
			}
		];
		for (const draftCase of draftCases) {
			const res = await postForm('/mail?/draft', draftCase.fields);
			assert.equal(res.status, 400, `POST invalid /mail?/draft (${draftCase.label}) failed; stderr=${stderr}`);
			const html = await res.text();
			assert.match(
				html,
				/<div\b[^>]*\bid="mail-form-error"[^>]*\brole="alert"[^>]*>/,
				`invalid /mail?/draft (${draftCase.label}) must render <div id="mail-form-error" role="alert">`
			);
			const controlMatch = html.match(new RegExp(`<${draftCase.tag}\\b[^>]*\\bid="${draftCase.controlId}"[^>]*>`));
			assert.ok(controlMatch, `invalid /mail?/draft (${draftCase.label}) must render #${draftCase.controlId}`);
			assert.match(
				controlMatch[0],
				/\baria-invalid="true"/,
				`#${draftCase.controlId} must set aria-invalid="true" on ${draftCase.label}`
			);
			assert.match(
				controlMatch[0],
				/\baria-describedby="mail-form-error"/,
				`#${draftCase.controlId} must set aria-describedby="mail-form-error" on ${draftCase.label}`
			);
		}

		// 5i. Invalid /mail?/preview (missing draft_id) -> #mail-form-error + #preview-account and #preview-draft-id linked.
		const invalidPreviewRes = await postForm('/mail?/preview', { account: 'work', draft_id: '   ' });
		assert.equal(invalidPreviewRes.status, 400, `POST invalid /mail?/preview failed; stderr=${stderr}`);
		const invalidPreviewHtml = await invalidPreviewRes.text();
		assert.match(
			invalidPreviewHtml,
			/<div\b[^>]*\bid="mail-form-error"[^>]*\brole="alert"[^>]*>/,
			'invalid /mail?/preview must render <div id="mail-form-error" role="alert">'
		);
		const previewAccountMatch = invalidPreviewHtml.match(/<select\b[^>]*\bid="preview-account"[^>]*>/);
		assert.ok(previewAccountMatch, 'invalid /mail?/preview must render #preview-account');
		assert.match(previewAccountMatch[0], /\baria-invalid="true"/, '#preview-account must set aria-invalid="true" on preview error');
		assert.match(
			previewAccountMatch[0],
			/\baria-describedby="mail-form-error"/,
			'#preview-account must set aria-describedby="mail-form-error" on preview error'
		);
		const previewDraftIdMatch = invalidPreviewHtml.match(/<input\b[^>]*\bid="preview-draft-id"[^>]*>/);
		assert.ok(previewDraftIdMatch, 'invalid /mail?/preview must render #preview-draft-id');
		assert.match(previewDraftIdMatch[0], /\baria-invalid="true"/, '#preview-draft-id must set aria-invalid="true" on preview error');
		assert.match(
			previewDraftIdMatch[0],
			/\baria-describedby="mail-form-error"/,
			'#preview-draft-id must set aria-describedby="mail-form-error" on preview error'
		);

		// 5j. Successful /mail?/draft renders no aria-invalid="true" and no mail-form-error.
		const okDraftRes = await postForm('/mail?/draft', {
			account: 'work',
			to: 'alice@example.com',
			subject: 'Hello',
			body: 'World'
		});
		assert.equal(okDraftRes.status, 200, `POST valid /mail?/draft failed; stderr=${stderr}`);
		const okDraftHtml = await okDraftRes.text();
		assert.ok(!/\baria-invalid="true"/.test(okDraftHtml), 'successful /mail?/draft must not render aria-invalid="true"');
		assert.ok(!/\bmail-form-error\b/.test(okDraftHtml), 'successful /mail?/draft must not render or reference mail-form-error');
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
