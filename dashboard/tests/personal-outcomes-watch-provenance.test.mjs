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
			if (!addr || typeof addr === 'string') return srv.close(() => reject(new Error('Failed to allocate port')));
			srv.close(() => resolve(addr.port));
		});
	});
}

async function waitForServer(baseUrl, proc) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) throw new Error(`Dashboard exited early with code ${proc.exitCode}`);
		try {
			const response = await fetch(`${baseUrl}/`, { headers: { authorization: authHeader } });
			if (response.ok || response.status === 401) return;
		} catch {}
		await new Promise((resolve) => setTimeout(resolve, 150));
	}
	throw new Error('Timed out waiting for dashboard server');
}

function makeStub({ failWatches = false, omitWatchTitles = false, staleCoverage = false } = {}) {
	return `
const originalFetch = globalThis.fetch;
const now = Math.floor(Date.now() / 1000);
const rpcCalls = [];
const watches = [
	{
		id: 'watch-renewal-1',
		version: 2,
		kind: 'renewal',
		state: 'active',
		actor: 'dashboard',
		title: 'Q4 vendor renewal',
		due_date: '2026-12-30',
		next_step: 'Confirm renewal scope with procurement.',
		evidence: ['emails:101']
	},
	{
		id: 'watch-decision-1',
		version: 1,
		kind: 'decision',
		state: 'proposed',
		actor: 'claude-helper',
		title: 'API gateway migration sign-off',
		query: 'gateway migration',
		scope: 'documents',
		evidence: []
	},
	{
		id: 'watch-opportunity-1',
		version: 2,
		kind: 'opportunity',
		state: 'active',
		actor: 'radar-agent',
		title: 'Enterprise pilot leads',
		query: 'pilot program',
		scope: 'emails',
		evidence: []
	},
	{
		id: 'watch-routine-1',
		version: 2,
		kind: 'routine',
		state: 'active',
		actor: 'routine-detector',
		title: 'Weekly invoice handoff',
		query: 'OPAQUE_SECRET_ROUTINE_KEY_999',
		scope: 'emails',
		evidence: []
	},
	{
		id: 'watch-accounting-1',
		version: 3,
		kind: 'routine',
		state: 'paused',
		actor: 'finance-bot',
		title: 'Farin receipt sync',
		query: 'OPAQUE_SECRET_ACCOUNTING_KEY_888',
		scope: 'emails',
		evidence: []
	},
	{
		id: 'watch-no-actor',
		version: 1,
		kind: 'change',
		state: 'paused',
		title: 'Legacy monitor without actor',
		query: 'legacy',
		scope: 'all',
		evidence: []
	}
];

const watchTitleById = new Map(watches.map((w) => [w.id, w.title]));
const enrichFinding = (finding) => {
	if (${omitWatchTitles ? 'true' : 'false'} || !finding.watch_id) return finding;
	const watch_title = watchTitleById.get(finding.watch_id);
	return watch_title ? { ...finding, watch_title } : finding;
};

const findings = [
	{
		id: 'f-renewal',
		revision: 'rev-1',
		feed: 'renewals',
		state: 'ready',
		priority: 4,
		coverage: 'ok',
		title: 'Cloudflare enterprise contract renewal window opens',
		reason: 'Renewal notice window opens in 14 days.',
		next_step: 'Review seat utilization.',
		due_date: '2026-12-30',
		project: 'Vendor Ops',
		watch_id: 'watch-renewal-1',
		evidence: ['emails:101'],
		changed: now,
		quiet_until: 0,
		disposition: null
	},
	{
		id: 'f-decision',
		revision: 'rev-2',
		feed: 'decisions',
		state: 'ready',
		priority: 3,
		coverage: 'ok',
		title: 'Gateway migration sign-off requested',
		reason: 'Matched watched phrase in architecture doc.',
		watch_id: 'watch-decision-1',
		evidence: ['documents:202'],
		changed: now,
		quiet_until: 0,
		disposition: null
	},
	{
		id: 'f-opportunity',
		revision: 'rev-3',
		feed: 'opportunities',
		state: 'ready',
		priority: 3,
		coverage: 'ok',
		title: 'New enterprise pilot inquiry',
		reason: 'Matched watched phrase in inbound mail.',
		watch_id: 'watch-opportunity-1',
		evidence: ['emails:203'],
		changed: now,
		quiet_until: 0,
		disposition: null
	},
	{
		id: 'f-routine',
		revision: 'rev-4',
		feed: 'routines',
		state: 'ready',
		priority: 3,
		coverage: 'ok',
		title: 'Invoice handoff missing forward',
		reason: 'Expected forward was not detected.',
		watch_id: 'watch-routine-1',
		evidence: ['emails:204'],
		changed: now,
		quiet_until: 0,
		disposition: null
	},
	{
		id: 'f-accounting',
		revision: 'rev-5',
		feed: 'accounting',
		state: 'ready',
		priority: 3,
		coverage: 'ok',
		title: 'Farin receipt upload pending',
		reason: 'Receipt has not been matched in Farin.',
		watch_id: 'watch-accounting-1',
		evidence: ['emails:205'],
		changed: now,
		quiet_until: 0,
		disposition: null
	},
	{
		id: 'f-automatic',
		revision: 'rev-6',
		feed: 'decisions',
		state: 'ready',
		priority: 3,
		coverage: 'ok',
		title: 'API rate limit policy moved to approved',
		reason: 'Updated rate limit thresholds were signed off.',
		watch_id: null,
		evidence: ['documents:206'],
		changed: now,
		quiet_until: 0,
		disposition: null
	}
];

const coverageEntries = ['renewals', 'decisions', 'opportunities', 'routines', 'accounting'].map((feed, idx) => ({
	feed,
	state: ${staleCoverage ? 'true' : 'false'} && idx === 0 ? 'stale' : 'ok',
	checked: ${staleCoverage ? 'true' : 'false'} && idx === 0 ? now - 7201 : now
}));

globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/work') {
		return Response.json({ items: [], unresolved: 0 });
	}
	if (url === 'http://personal-hub:3122/tools/outcomes') {
		const body = JSON.parse(init.body);
		rpcCalls.push({ action: body.action, args: body.args ?? {} });
		process.stderr.write('RPC_CALL:' + JSON.stringify({ action: body.action, args: body.args ?? {} }) + '\\n');
		if (body.action === 'watches') {
			if (${failWatches ? 'true' : 'false'}) {
				return new Response('unavailable', { status: 503 });
			}
			return Response.json({ items: watches });
		}
		if (body.action === 'summary') {
			return Response.json({
				coverage: coverageEntries.map((entry) => ({
					...entry,
					verified: now,
					reason: '',
					metrics: {}
				})),
				events: {},
				days: 30,
				counts: { ready: findings.length }
			});
		}
		if (body.action === 'list') {
			const limit = body.args?.limit ?? 100;
			const items = findings.slice(0, limit).map(enrichFinding);
			const payload = { items, total: findings.length };
			if (body.args?.include_status === true) {
				payload.coverage = coverageEntries;
				payload.proposed_count = watches.filter((w) => w.state === 'proposed').length;
			}
			return Response.json(payload);
		}
		if (body.action === 'get') {
			const item = findings.find((f) => f.id === body.args?.id);
			return item ? Response.json(enrichFinding(item)) : new Response(null, { status: 404 });
		}
		if (body.action === 'history') {
			return Response.json({ items: [] });
		}
	}
	return originalFetch(input, init);
};
`;
}

async function startDashboard(t, options = {}) {
	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const stderr = [];
	const proc = spawn(
		process.execPath,
		['--import', `data:text/javascript,${encodeURIComponent(makeStub(options))}`, serverEntry],
		{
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
		}
	);
	proc.stderr.on('data', (chunk) => stderr.push(chunk));
	t.after(() => {
		if (proc.exitCode === null) proc.kill('SIGTERM');
	});
	await waitForServer(baseUrl, proc);
	const serverLog = () => Buffer.concat(stderr).toString();
	const rpcCalls = () =>
		serverLog()
			.split('\n')
			.filter((line) => line.startsWith('RPC_CALL:'))
			.map((line) => JSON.parse(line.slice('RPC_CALL:'.length)));
	const resetRpcCalls = () => {
		stderr.length = 0;
	};
	return { baseUrl, serverLog, rpcCalls, resetRpcCalls };
}

test('Outcomes render watch provenance links across feeds and views, strip routine queries, and avoid watches/summary RPCs on today/open/all/detail', async (t) => {
	const { baseUrl, serverLog, rpcCalls, resetRpcCalls } = await startDashboard(t);

	// 1. Open view: all 5 watch-backed feeds + automatic finding, single outcomes.list RPC
	resetRpcCalls();
	const openRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=open`, {
		headers: { authorization: authHeader }
	});
	assert.equal(openRes.status, 200, serverLog());
	const openHtml = await openRes.text();
	const openCalls = rpcCalls();
	assert.deepEqual(
		openCalls.map((c) => c.action),
		['list'],
		`Open view should only call outcomes.list, got: ${JSON.stringify(openCalls)}`
	);
	assert.equal(openCalls[0].args.include_status, true);

	// Feed filter dropdown is populated from lightweight coverage, and no stale-coverage warning
	assert.match(openHtml, /<option value="renewals">renewals<\/option>/);
	assert.match(openHtml, /<option value="accounting">accounting<\/option>/);
	assert.doesNotMatch(openHtml, /Some sources have limited coverage|Source coverage is unknown/);

	// Routine opaque queries must never leak into SSR output
	assert.doesNotMatch(openHtml, /OPAQUE_SECRET_ROUTINE_KEY_999/);
	assert.doesNotMatch(openHtml, /OPAQUE_SECRET_ACCOUNTING_KEY_888/);

	// Watch-backed findings across all 5 feeds render an anchor link to #watch-<id>
	for (const [watchId, watchTitle] of [
		['watch-renewal-1', 'Q4 vendor renewal'],
		['watch-decision-1', 'API gateway migration sign-off'],
		['watch-opportunity-1', 'Enterprise pilot leads'],
		['watch-routine-1', 'Weekly invoice handoff'],
		['watch-accounting-1', 'Farin receipt sync']
	]) {
		assert.match(
			openHtml,
			new RegExp(`href="/personal\\?view=Outcomes&amp;section=watches#watch-${watchId}"[^>]*>\\s*Watch: ${watchTitle}`)
		);
	}

	// Automatic finding omits any watch link
	const autoIdx = openHtml.indexOf('API rate limit policy moved to approved');
	assert.notEqual(autoIdx, -1);
	const autoArticleEnd = openHtml.indexOf('</article>', autoIdx);
	const autoSection = openHtml.slice(autoIdx, autoArticleEnd);
	assert.doesNotMatch(autoSection, /section=watches#watch-/);
	assert.doesNotMatch(autoSection, /Inspect watch/);

	// 2. All updates view renders watch links with single outcomes.list RPC
	resetRpcCalls();
	const allRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=all`, {
		headers: { authorization: authHeader }
	});
	assert.equal(allRes.status, 200, serverLog());
	const allHtml = await allRes.text();
	const allCalls = rpcCalls();
	assert.deepEqual(
		allCalls.map((c) => c.action),
		['list'],
		`All view should only call outcomes.list, got: ${JSON.stringify(allCalls)}`
	);
	assert.equal(allCalls[0].args.include_status, true);
	assert.equal(allCalls[0].args.all, true);
	assert.match(allHtml, /href="\/personal\?view=Outcomes&amp;section=watches#watch-watch-renewal-1"[^>]*>\s*Watch: Q4 vendor renewal/);
	assert.doesNotMatch(allHtml, /OPAQUE_SECRET_ROUTINE_KEY_999/);

	// 3. Today view renders watch links and proposedCount with single outcomes.list RPC
	resetRpcCalls();
	const todayRes = await fetch(`${baseUrl}/personal?view=Today`, {
		headers: { authorization: authHeader }
	});
	assert.equal(todayRes.status, 200, serverLog());
	const todayHtml = await todayRes.text();
	const todayCalls = rpcCalls();
	assert.deepEqual(
		todayCalls.map((c) => c.action),
		['list'],
		`Today view should only call outcomes.list, got: ${JSON.stringify(todayCalls)}`
	);
	assert.equal(todayCalls[0].args.include_status, true);
	assert.equal(todayCalls[0].args.limit, 3);
	assert.match(todayHtml, /1 watch awaiting approval/);
	assert.match(todayHtml, /href="\/personal\?view=Outcomes&amp;section=watches#watch-watch-renewal-1"[^>]*>\s*Watch: Q4 vendor renewal/);
	assert.doesNotMatch(todayHtml, /OPAQUE_SECRET_ROUTINE_KEY_999/);

	// 4. Detail view renders watch link using only outcomes.get + outcomes.history (zero watches/summary)
	resetRpcCalls();
	const detailWatchRes = await fetch(`${baseUrl}/personal?view=Outcomes&item=f-renewal`, {
		headers: { authorization: authHeader }
	});
	assert.equal(detailWatchRes.status, 200, serverLog());
	const detailWatchHtml = await detailWatchRes.text();
	const detailCalls = rpcCalls();
	assert.deepEqual(
		detailCalls.map((c) => c.action).sort(),
		['get', 'history'],
		`Detail view should only call outcomes.get and outcomes.history, got: ${JSON.stringify(detailCalls)}`
	);
	assert.match(detailWatchHtml, /href="\/personal\?view=Outcomes&amp;section=watches#watch-watch-renewal-1"[^>]*>\s*Watch: Q4 vendor renewal/);

	const detailAutoRes = await fetch(`${baseUrl}/personal?view=Outcomes&item=f-automatic`, {
		headers: { authorization: authHeader }
	});
	assert.equal(detailAutoRes.status, 200, serverLog());
	const detailAutoHtml = await detailAutoRes.text();
	assert.doesNotMatch(detailAutoHtml, /section=watches#watch-/);

	// 5. Verify SvelteKit __data.json payload has watches: null and summary: null on today/open/all/detail
	for (const query of [
		'view=Today',
		'view=Outcomes&section=open',
		'view=Outcomes&section=all',
		'view=Outcomes&item=f-renewal'
	]) {
		resetRpcCalls();
		const dataRes = await fetch(`${baseUrl}/personal/__data.json?${query}`, {
			headers: { authorization: authHeader }
		});
		assert.equal(dataRes.status, 200, `${query}: ${serverLog()}`);
		const jsonText = await dataRes.text();
		assert.doesNotMatch(jsonText, /OPAQUE_SECRET_ROUTINE_KEY_999/);
		assert.doesNotMatch(jsonText, /OPAQUE_SECRET_ACCOUNTING_KEY_888/);
		const calls = rpcCalls();
		assert.ok(
			!calls.some((c) => c.action === 'watches' || c.action === 'summary'),
			`${query} unexpectedly called watches/summary: ${JSON.stringify(calls)}`
		);
		const parsed = JSON.parse(jsonText);
		const pageNode = parsed.nodes.find((n) => n?.type === 'data' && Array.isArray(n.data) && n.data[0]?.outcomes !== undefined);
		assert.ok(pageNode, `Missing page data node for ${query}`);
		const outcomesRef = pageNode.data[0].outcomes;
		const outcomesObj = pageNode.data[outcomesRef];
		assert.equal(pageNode.data[outcomesObj.watches], null, `${query}: expected outcomes.watches === null`);
		assert.equal(pageNode.data[outcomesObj.summary], null, `${query}: expected outcomes.summary === null`);
	}

	// 6. Watches section still calls outcomes.watches, renders anchor ids, target highlight classes, and Proposed by <actor>
	resetRpcCalls();
	const watchesRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=watches`, {
		headers: { authorization: authHeader }
	});
	assert.equal(watchesRes.status, 200, serverLog());
	const watchesHtml = await watchesRes.text();
	assert.deepEqual(
		rpcCalls().map((c) => c.action),
		['watches']
	);
	assert.doesNotMatch(watchesHtml, /OPAQUE_SECRET_ROUTINE_KEY_999/);
	assert.doesNotMatch(watchesHtml, /OPAQUE_SECRET_ACCOUNTING_KEY_888/);

	assert.match(
		watchesHtml,
		/<article id="watch-watch-renewal-1"[^>]*class="[^"]*scroll-mt-4[^"]*target:border-l-2 target:border-primary-400 target:pl-4[^"]*"/
	);
	assert.match(watchesHtml, /<span class="badge preset-tonal">Proposed by dashboard<\/span>/);
	assert.match(watchesHtml, /<span class="badge preset-tonal">Proposed by claude-helper<\/span>/);
	assert.match(watchesHtml, /<span class="badge preset-tonal">Proposed by finance-bot<\/span>/);

	// Watch without actor omits Proposed by badge
	const noActorIdx = watchesHtml.indexOf('id="watch-watch-no-actor"');
	assert.notEqual(noActorIdx, -1);
	const noActorEnd = watchesHtml.indexOf('</article>', noActorIdx);
	assert.doesNotMatch(watchesHtml.slice(noActorIdx, noActorEnd), /Proposed by/);

	// 7. Coverage section still calls outcomes.summary
	resetRpcCalls();
	const coverageRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=coverage`, {
		headers: { authorization: authHeader }
	});
	assert.equal(coverageRes.status, 200, serverLog());
	assert.deepEqual(
		rpcCalls().map((c) => c.action),
		['summary']
	);
});

test('Outcomes degrade gracefully to fallback Inspect watch link when watch_title is absent and show stale-coverage banner from lightweight coverage', async (t) => {
	const { baseUrl, serverLog, rpcCalls, resetRpcCalls } = await startDashboard(t, {
		failWatches: true,
		omitWatchTitles: true,
		staleCoverage: true
	});

	for (const urlPath of [
		'/personal?view=Outcomes&section=open',
		'/personal?view=Outcomes&section=all',
		'/personal?view=Outcomes&item=f-renewal',
		'/personal?view=Today'
	]) {
		resetRpcCalls();
		const res = await fetch(`${baseUrl}${urlPath}`, {
			headers: { authorization: authHeader }
		});
		assert.equal(res.status, 200, `${urlPath}: ${serverLog()}`);
		const html = await res.text();
		assert.match(html, /Cloudflare enterprise contract renewal window opens/, urlPath);
		assert.match(
			html,
			/href="\/personal\?view=Outcomes&amp;section=watches#watch-watch-renewal-1"[^>]*>\s*Inspect watch/,
			urlPath
		);
		if (!urlPath.includes('item=')) {
			assert.match(html, /Some sources have limited coverage/, urlPath);
		}
		const calls = rpcCalls();
		assert.ok(
			!calls.some((c) => c.action === 'watches' || c.action === 'summary'),
			`${urlPath} unexpectedly called watches/summary: ${JSON.stringify(calls)}`
		);
	}
});
