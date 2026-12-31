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

const stub = `
const originalFetch = globalThis.fetch;
const futureQuiet = Math.floor(Date.now() / 1000) + 86400;
const findings = [
	{
		id: 'finding-irrelevant',
		revision: 'rev-1',
		feed: 'routines',
		state: 'ready',
		priority: 3,
		coverage: 'ok',
		title: 'Check possible handoff gaps',
		reason: '3 recurring messages have no linked forward after a day.',
		evidence: ['emails:10'],
		changed: 1800000000,
		quiet_until: 0,
		disposition: 'irrelevant'
	},
	{
		id: 'finding-snoozed',
		revision: 'rev-2',
		feed: 'accounting',
		state: 'ready',
		priority: 5,
		coverage: 'ok',
		title: 'Review reported intake failures',
		reason: 'Two automated intake webhooks returned validation errors during nightly sync.',
		evidence: ['emails:11'],
		changed: 1800000000,
		quiet_until: futureQuiet,
		disposition: null
	},
	{
		id: 'finding-done',
		revision: 'rev-3',
		feed: 'work',
		state: 'ready',
		priority: 3,
		coverage: 'ok',
		title: 'Confirm Q4 vendor invoice approval',
		reason: 'Waiting on finance sign-off.',
		evidence: ['emails:12'],
		changed: 1800000000,
		quiet_until: 0,
		disposition: 'done'
	},
	{
		id: 'finding-open',
		revision: 'rev-4',
		feed: 'work',
		state: 'ready',
		priority: 2,
		coverage: 'ok',
		title: 'Follow up on partner draft',
		reason: 'No reply in three days.',
		evidence: ['emails:13'],
		changed: 1800000000,
		quiet_until: 0,
		disposition: null
	}
];

globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/outcomes') {
		const body = JSON.parse(init.body);
		const coverage = [
			{ feed: 'routines', state: 'ok', checked: Math.floor(Date.now() / 1000), verified: Math.floor(Date.now() / 1000), reason: '', metrics: {} },
			{ feed: 'accounting', state: 'ok', checked: Math.floor(Date.now() / 1000), verified: Math.floor(Date.now() / 1000), reason: '', metrics: {} },
			{ feed: 'work', state: 'ok', checked: Math.floor(Date.now() / 1000), verified: Math.floor(Date.now() / 1000), reason: '', metrics: {} }
		];
		if (body.action === 'summary') {
			return Response.json({
				coverage,
				events: { irrelevant: 1, snooze: 1, done: 1 },
				days: 30,
				counts: { ready: 4 }
			});
		}
		if (body.action === 'list') {
			const items = body.args?.all ? findings : findings.filter((f) => !f.disposition && f.quiet_until === 0);
			return Response.json({ items, total: items.length, ...(body.args?.include_status ? { coverage } : {}) });
		}
		if (body.action === 'get') {
			const item = findings.find((f) => f.id === body.args?.id);
			return item ? Response.json(item) : new Response(null, { status: 404 });
		}
		if (body.action === 'history') {
			return Response.json({
				items: [
					{ event: 'reopen', actor: 'dashboard', at: 1800000100 },
					{ event: 'irrelevant', actor: 'dashboard', at: 1800000050 }
				]
			});
		}
		if (body.action === 'mark') {
			const { id, revision, event } = body.args ?? {};
			if (revision === 'stale-rev') return new Response(null, { status: 400 });
			if (id === 'finding-unrecorded') return Response.json({ recorded: false });
			if (['irrelevant', 'reopen', 'done', 'dismiss', 'snooze', 'helpful'].includes(event)) {
				return Response.json({ recorded: true });
			}
			return new Response(null, { status: 400 });
		}
	}
	return originalFetch(input, init);
};
`;

test('Outcomes All updates and detail view render Reopen controls and flash messages for irrelevant and reopen', async (t) => {
	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const stderr = [];
	const proc = spawn(process.execPath, ['--import', `data:text/javascript,${encodeURIComponent(stub)}`, serverEntry], {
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
	proc.stderr.on('data', (chunk) => stderr.push(chunk));
	t.after(() => {
		if (proc.exitCode === null) proc.kill('SIGTERM');
	});

	await waitForServer(baseUrl, proc);
	const serverLog = () => Buffer.concat(stderr).toString();
	const postHeaders = {
		authorization: authHeader,
		origin: baseUrl,
		accept: 'text/html',
		'content-type': 'application/x-www-form-urlencoded'
	};

	// 0. Open updates renders visible Feed label for #outcomes-feed without conflicting aria-label
	const openRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=open`, {
		headers: { authorization: authHeader }
	});
	assert.equal(openRes.status, 200, serverLog());
	const openHtml = await openRes.text();

	const outcomesFeedLabel = openHtml.match(/<label\b[^>]*\bfor="outcomes-feed"[^>]*>\s*Feed\s*<\/label>/);
	assert.ok(
		outcomesFeedLabel,
		'Outcomes view must render visible <label for="outcomes-feed">Feed</label>'
	);
	assert.ok(
		!/\bsr-only\b/.test(outcomesFeedLabel[0]),
		'Outcomes #outcomes-feed label must not be sr-only'
	);
	const outcomesFeedSelect = openHtml.match(/<select\b[^>]*\bid="outcomes-feed"[^>]*\bname="feed"[^>]*>/);
	assert.ok(outcomesFeedSelect, 'Outcomes view must render <select id="outcomes-feed" name="feed">');
	assert.ok(
		!/\baria-label=/i.test(outcomesFeedSelect[0]),
		'Outcomes #outcomes-feed select must omit aria-label so its accessible name matches the visible Feed label'
	);

	// 1. All updates renders Reopen on disposed & snoozed items, but not on open items
	const allRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=all`, {
		headers: { authorization: authHeader }
	});
	assert.equal(allRes.status, 200, serverLog());
	const allHtml = await allRes.text();

	assert.match(allHtml, /<button[^>]*value="reopen"[^>]*aria-label="Reopen: Check possible handoff gaps"[^>]*>Reopen<\/button>/);
	assert.match(allHtml, /<button[^>]*value="reopen"[^>]*aria-label="Reopen: Review reported intake failures"[^>]*>Reopen<\/button>/);
	assert.match(allHtml, /<button[^>]*value="reopen"[^>]*aria-label="Reopen: Confirm Q4 vendor invoice approval"[^>]*>Reopen<\/button>/);
	assert.doesNotMatch(allHtml, /aria-label="Reopen: Follow up on partner draft"/);

	// 2. Detail view renders Reopen for disposed and snoozed items
	for (const [id, title] of [
		['finding-irrelevant', 'Check possible handoff gaps'],
		['finding-snoozed', 'Review reported intake failures']
	]) {
		const detailRes = await fetch(`${baseUrl}/personal?view=Outcomes&item=${id}`, {
			headers: { authorization: authHeader }
		});
		assert.equal(detailRes.status, 200, serverLog());
		const detailHtml = await detailRes.text();
		assert.match(
			detailHtml,
			new RegExp(`<button[^>]*value="reopen"[^>]*aria-label="Reopen: ${title}"[^>]*>Reopen<\\/button>`)
		);
	}

	// 3. Marking Irrelevant returns clarified flash message directing user to All updates
	const irrelevantRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=open`, {
		method: 'POST',
		headers: postHeaders,
		body: new URLSearchParams({
			intent: 'outcomeMark',
			id: 'finding-open',
			revision: 'rev-4',
			event: 'irrelevant'
		})
	});
	assert.equal(irrelevantRes.status, 200, serverLog());
	assert.match(
		await irrelevantRes.text(),
		/Marked irrelevant and hidden\. You can reopen it from All updates\./
	);

	// 4. Reopening an item succeeds with clear confirmation copy
	const reopenRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=all`, {
		method: 'POST',
		headers: postHeaders,
		body: new URLSearchParams({
			intent: 'outcomeMark',
			id: 'finding-irrelevant',
			revision: 'rev-1',
			event: 'reopen'
		})
	});
	assert.equal(reopenRes.status, 200, serverLog());
	assert.match(await reopenRes.text(), /Update reopened\. It is back in Open updates\./);

	// 5. Stale revision returns 409 conflict message
	const staleRes = await fetch(`${baseUrl}/personal?view=Outcomes&section=all`, {
		method: 'POST',
		headers: postHeaders,
		body: new URLSearchParams({
			intent: 'outcomeMark',
			id: 'finding-irrelevant',
			revision: 'stale-rev',
			event: 'reopen'
		})
	});
	assert.equal(staleRes.status, 409, serverLog());
	assert.match(await staleRes.text(), /The item may have changed/);
});
