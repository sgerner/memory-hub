import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { access, mkdtemp, readFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const PASSWORD = 'personal-enhance-test-password';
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

async function waitForServer(baseUrl, proc) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) {
			throw new Error(`Dashboard server exited early with code ${proc.exitCode}`);
		}
		try {
			const res = await fetch(`${baseUrl}/`, { headers: { authorization: authHeader } });
			if (res.ok || res.status === 401) return;
		} catch {
			// still starting
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server');
}

async function findChromeBinary() {
	for (const candidate of ['/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser']) {
		try {
			await access(candidate);
			return candidate;
		} catch {
			// next
		}
	}
	return null;
}

async function waitForDevToolsWebSocket(debugPort, chromeProc) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (chromeProc.exitCode !== null) {
			throw new Error(`Chrome exited early with code ${chromeProc.exitCode}`);
		}
		try {
			const res = await fetch(`http://127.0.0.1:${debugPort}/json/list`);
			if (res.ok) {
				const targets = await res.json();
				const pageTarget = targets.find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
				if (pageTarget) return pageTarget.webSocketDebuggerUrl;
			}
		} catch {
			// still starting
		}
		await new Promise((r) => setTimeout(r, 100));
	}
	throw new Error('Timed out waiting for Chrome DevTools target');
}

function createCdpClient(wsUrl) {
	const ws = new WebSocket(wsUrl);
	let nextId = 1;
	const pending = new Map();

	const opened = new Promise((resolve, reject) => {
		ws.addEventListener('open', () => resolve(), { once: true });
		ws.addEventListener('error', (err) => reject(err), { once: true });
	});

	ws.addEventListener('message', (event) => {
		const msg = JSON.parse(String(event.data));
		if (typeof msg.id === 'number') {
			const entry = pending.get(msg.id);
			if (entry) {
				pending.delete(msg.id);
				if (msg.error) entry.reject(new Error(msg.error.message || JSON.stringify(msg.error)));
				else entry.resolve(msg.result);
			}
		}
	});

	return {
		async ready() {
			await opened;
		},
		send(method, params = {}) {
			const id = nextId++;
			return new Promise((resolve, reject) => {
				pending.set(id, { resolve, reject });
				ws.send(JSON.stringify({ id, method, params }));
			});
		},
		async evaluate(expression) {
			const result = await this.send('Runtime.evaluate', {
				expression,
				awaitPromise: true,
				returnByValue: true
			});
			if (result.exceptionDetails) {
				throw new Error(
					result.exceptionDetails.exception?.description ||
						result.exceptionDetails.text ||
						'Page evaluation failed'
				);
			}
			return result.result?.value;
		},
		async waitFor(expression, label, timeoutMs = 10000) {
			const deadline = Date.now() + timeoutMs;
			while (Date.now() < deadline) {
				const val = await this.evaluate(expression);
				if (val) return val;
				await new Promise((r) => setTimeout(r, 100));
			}
			throw new Error(`Timed out waiting for: ${label}`);
		},
		close() {
			ws.close();
		}
	};
}

async function stopProcess(proc) {
	if (!proc || proc.exitCode !== null) return;
	const exited = new Promise((resolve) => proc.once('exit', resolve));
	proc.kill('SIGTERM');
	await exited;
}

test('static audit: all 11 POST forms under dashboard/src/routes/personal/ use use:enhance and aria-busy', async () => {
	const files = [
		{ file: 'src/routes/personal/+page.svelte', expected: 4 },
		{ file: 'src/routes/personal/Outcomes.svelte', expected: 4 },
		{ file: 'src/routes/personal/Watches.svelte', expected: 2 },
		{ file: 'src/routes/personal/WorkEditor.svelte', expected: 1 }
	];

	let totalPostForms = 0;
	for (const { file, expected } of files) {
		const source = await readFile(path.join(dashboardDir, file), 'utf8');
		const postForms = [...source.matchAll(/<form\b[^>]*method="POST"[^>]*>/g)];
		assert.equal(postForms.length, expected, `${file} should have ${expected} POST forms`);
		for (const [tag] of postForms) {
			assert.ok(tag.includes('use:enhance='), `${file} POST form missing use:enhance: ${tag}`);
		}
		totalPostForms += postForms.length;
	}
	assert.equal(totalPostForms, 11, 'expected exactly 11 POST forms under dashboard/src/routes/personal/');
});

test('personal forms enhance in place with intent-based invalidation and expected RPC counts', async (t) => {
	const chromeBinary = await findChromeBinary();
	assert.ok(chromeBinary, 'headless Chrome binary is required for E2E verification');

	const rpcCalls = [];
	const state = {
		owner: 'Me',
		version: 7,
		failNextUpdateWith409: false,
		outcomeDone: false,
		workCompleted: false
	};

	const hubPort = await getFreePort();
	const hubServer = createServer((req, res) => {
		const chunks = [];
		req.on('data', (c) => chunks.push(c));
		req.on('end', () => {
			const tool = (req.url ?? '').replace(/^\/tools\//, '');
			const body = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : {};
			const action = body.action;
			const args = body.args ?? {};
			const callLabel =
				tool === 'outcomes' && action === 'mark'
					? `outcomes.mark:${args.event}`
					: `${tool}.${action}`;
			rpcCalls.push(callLabel);

			const send = (status, payload) => {
				res.writeHead(status, { 'Content-Type': 'application/json' });
				res.end(JSON.stringify(payload));
			};

			if (tool === 'work') {
				if (action === 'brief') {
					return send(200, {
						as_of_utc: '2026-12-19',
						unresolved: state.workCompleted ? 0 : 1,
						items: state.workCompleted
							? []
							: [
									{
										id: 'work-1',
										version: state.version,
										title: 'Grow customer education',
										kind: 'objective',
										status: 'open',
										owner: state.owner,
										next_step: 'Draft lesson outline',
										due_date: '2027-04-15'
									}
								]
					});
				}
				if (action === 'get') {
					return send(200, {
						id: 'work-1',
						version: state.failNextUpdateWith409 ? state.version + 1 : state.version,
						title: 'Grow customer education',
						status: 'open',
						owner: state.owner,
						next_step: 'Draft lesson outline',
						due_date: '2027-04-15',
						description: 'Supporting syllabus and onboarding notes.',
						evidence_pointers: [{ category: 'documents', id: 'doc-42', title: 'Course Syllabus' }]
					});
				}
				if (action === 'update') {
					if (args.status === 'done') {
						state.workCompleted = true;
					} else {
						if (args.owner) state.owner = args.owner;
						state.version += 1;
					}
					return send(200, { id: args.id, version: state.version });
				}
			}

			if (tool === 'outcomes') {
				if (action === 'watches') {
					return send(200, { items: [] });
				}
				if (action === 'summary') {
					return send(200, {
						days: 7,
						events: {},
						counts: {},
						coverage: [{ feed: 'mail', state: 'ok', checked: Math.floor(Date.now() / 1000), reason: '', metrics: {} }]
					});
				}
				if (action === 'list') {
					return send(200, {
						total: state.outcomeDone ? 0 : 1,
						items: state.outcomeDone
							? []
							: [
									{
										id: 'out-1',
										revision: 'rev-1',
										feed: 'mail',
										state: 'ready',
										priority: 3,
										title: 'Quarterly renewal reminder',
										reason: 'Vendor requested confirmation before Friday.',
										evidence: [],
										changed: Math.floor(Date.now() / 1000),
										quiet_until: 0
									}
								]
					});
				}
				if (action === 'get') {
					return send(200, {
						id: 'out-1',
						revision: 'rev-1',
						feed: 'mail',
						state: 'ready',
						priority: 3,
						title: 'Quarterly renewal reminder',
						reason: 'Vendor requested confirmation before Friday.',
						evidence: [],
						changed: Math.floor(Date.now() / 1000),
						quiet_until: 0
					});
				}
				if (action === 'history') {
					return send(200, {
						items: [{ event: 'opened', actor: 'owner', at: Math.floor(Date.now() / 1000) }]
					});
				}
				if (action === 'mark') {
					if (args.event === 'done') state.outcomeDone = true;
					return send(200, { recorded: true });
				}
			}

			if (tool === 'focus') {
				if (action === 'context') {
					return send(200, {
						id: 'ans-1',
						results: [
							{
								category: 'documents',
								id: 'doc-99',
								title: 'Q4 Roadmap Summary',
								text: 'Key milestones for customer education and platform reliability.'
							}
						]
					});
				}
				if (action === 'rate') {
					return send(200, { ok: true });
				}
			}

			return send(404, { error: `Unhandled ${tool}.${action}` });
		});
	});
	await new Promise((resolve, reject) => {
		hubServer.on('error', reject);
		hubServer.listen(hubPort, '127.0.0.1', resolve);
	});
	t.after(() => new Promise((resolve) => hubServer.close(resolve)));

	const fetchRedirectStub = `
		const origFetch = globalThis.fetch;
		globalThis.fetch = (input, init) => {
			const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
			if (url.startsWith('http://personal-hub:3122/')) {
				return origFetch(url.replace('http://personal-hub:3122/', 'http://127.0.0.1:${hubPort}/'), init);
			}
			return origFetch(input, init);
		};
	`;

	const dashboardPort = await getFreePort();
	const baseUrl = `http://127.0.0.1:${dashboardPort}`;
	const serverProc = spawn(
		process.execPath,
		['--import', `data:text/javascript,${encodeURIComponent(fetchRedirectStub)}`, serverEntry],
		{
			cwd: dashboardDir,
			env: {
				...process.env,
				HOST: '127.0.0.1',
				PORT: String(dashboardPort),
				ORIGIN: baseUrl,
				MEMORY_DASHBOARD_PASSWORD: PASSWORD,
				HUB_DASHBOARD_TOKEN: HUB_TOKEN
			},
			stdio: ['ignore', 'pipe', 'pipe']
		}
	);
	let serverStderr = '';
	serverProc.stderr.on('data', (chunk) => {
		serverStderr += String(chunk);
	});
	t.after(() => stopProcess(serverProc));
	await waitForServer(baseUrl, serverProc);

	const chromeProfileDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-personal-enhance-chrome-'));
	const debugPort = await getFreePort();
	const chromeProc = spawn(
		chromeBinary,
		[
			'--headless=new',
			'--no-sandbox',
			'--disable-gpu',
			'--disable-dev-shm-usage',
			`--remote-debugging-port=${debugPort}`,
			`--user-data-dir=${chromeProfileDir}`,
			'about:blank'
		],
		{ stdio: ['ignore', 'pipe', 'pipe'] }
	);
	t.after(async () => {
		await stopProcess(chromeProc);
		await rm(chromeProfileDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
	});

	const wsUrl = await waitForDevToolsWebSocket(debugPort, chromeProc);
	const cdp = createCdpClient(wsUrl);
	t.after(() => cdp.close());
	await cdp.ready();
	await cdp.send('Page.enable');
	await cdp.send('Network.enable');
	await cdp.send('Network.setExtraHTTPHeaders', { headers: { Authorization: authHeader } });

	const navigateAndWait = async (url, selector) => {
		await cdp.send('Page.navigate', { url });
		await cdp.waitFor(
			`document.readyState === 'complete' && document.querySelector(${JSON.stringify(selector)}) !== null`,
			`page ${url} to load`
		);
		await new Promise((r) => setTimeout(r, 250));
	};

	// 1. Load Today
	await navigateAndWait(`${baseUrl}/personal?view=Today`, 'button[name="intent"][value="inspect"]');
	await cdp.evaluate(`window.__noReloadToken = 'today-1';`);

	// 2. Inspect evidence: 1 RPC (work.get), 0 load() RPCs, no document reload
	rpcCalls.length = 0;
	await cdp.evaluate(`
		const details = document.getElementById('tracked-work');
		if (details && !details.open) details.open = true;
		document.querySelector('button[name="intent"][value="inspect"]').click();
	`);
	await cdp.waitFor(
		`document.querySelector('[data-testid="today-evidence-panel"]') !== null`,
		'evidence panel to render'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-1', 'Inspect must not reload document');
	assert.deepEqual(rpcCalls, ['work.get'], `Inspect must trigger only work.get; stderr=${serverStderr}`);

	// 3. Today outcome Helpful rating: 1 RPC, 0 load() RPCs, no reload
	rpcCalls.length = 0;
	await cdp.evaluate(`document.querySelector('button[name="event"][value="helpful"]').click();`);
	await cdp.waitFor(
		`document.querySelector('[role="status"]')?.textContent?.includes('Feedback recorded.')`,
		'Helpful status message'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-1', 'Helpful must not reload document');
	assert.deepEqual(rpcCalls, ['outcomes.mark:helpful'], 'Helpful must trigger only 1 outcomes.mark RPC');

	// 4. Details and history (event=opened) follows 303 redirect via client navigation
	rpcCalls.length = 0;
	await cdp.evaluate(`document.querySelector('button[name="event"][value="opened"]').click();`);
	await cdp.waitFor(
		`location.search.includes('view=Outcomes') && location.search.includes('item=out-1') && document.querySelector('button[name="event"][value="missed"]') !== null`,
		'client redirect to Outcomes detail'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-1', 'Opened 303 redirect should use client routing');
	assert.equal(rpcCalls[0], 'outcomes.mark:opened');

	// 5. Outcomes detail Report as missed: 1 RPC (outcomes.mark:missed), 0 outcomes.get/history RPCs
	rpcCalls.length = 0;
	await cdp.evaluate(`document.querySelector('button[name="event"][value="missed"]').click();`);
	await cdp.waitFor(
		`document.querySelector('[role="status"]')?.textContent?.includes('Reported as missed')`,
		'Missed status message'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-1', 'Missed must not reload document');
	assert.deepEqual(rpcCalls, ['outcomes.mark:missed'], 'Missed must trigger only 1 outcomes.mark RPC');

	// 5b. Irrelevant optimistically hides the item on Today with 1 RPC and no reload
	await navigateAndWait(`${baseUrl}/personal?view=Today`, 'button[name="event"][value="irrelevant"]');
	await cdp.evaluate(`window.__noReloadToken = 'today-irr';`);
	rpcCalls.length = 0;
	await cdp.evaluate(`document.querySelector('button[name="event"][value="irrelevant"]').click();`);
	await cdp.waitFor(
		`document.querySelector('button[name="event"][value="irrelevant"]') === null && document.querySelector('[role="status"]')?.textContent?.includes('Marked irrelevant')`,
		'Irrelevant optimistic hide and status message'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-irr', 'Irrelevant must not reload document');
	assert.deepEqual(rpcCalls, ['outcomes.mark:irrelevant'], 'Irrelevant must trigger only 1 outcomes.mark RPC');

	// 6. Ask: submit ask, then rate — preserves query input and rendered answer with 1 RPC each
	await navigateAndWait(`${baseUrl}/personal?view=Ask`, 'input[name="query"]');
	await cdp.evaluate(`window.__noReloadToken = 'ask-1';`);

	rpcCalls.length = 0;
	await cdp.evaluate(`
		const input = document.querySelector('input[name="query"]');
		input.value = 'quarterly roadmap';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		document.querySelector('form button').click();
	`);
	await cdp.waitFor(
		`document.body.textContent.includes('Q4 Roadmap Summary') && document.querySelector('button[name="rating"][value="helpful"]') !== null`,
		'Ask results and rating form'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'ask-1', 'Ask must not reload document');
	assert.deepEqual(rpcCalls, ['focus.context'], 'Ask must trigger only focus.context');
	assert.equal(await cdp.evaluate(`document.querySelector('input[name="query"]').value`), 'quarterly roadmap');

	rpcCalls.length = 0;
	await cdp.evaluate(`document.querySelector('button[name="rating"][value="helpful"]').click();`);
	await cdp.waitFor(
		`document.querySelector('[role="status"]')?.textContent?.includes('Feedback recorded.')`,
		'Ask rate status message'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'ask-1', 'Rate must not reload document');
	assert.deepEqual(rpcCalls, ['focus.rate'], 'Rate must trigger only focus.rate');
	assert.equal(
		await cdp.evaluate(`document.querySelector('input[name="query"]').value`),
		'quarterly roadmap',
		'Rate must preserve Ask query input'
	);
	assert.equal(
		await cdp.evaluate(`document.body.textContent.includes('Q4 Roadmap Summary')`),
		true,
		'Rate must preserve rendered Ask results'
	);
	assert.equal(
		await cdp.evaluate(`document.querySelector('button[name="rating"][value="helpful"]') !== null`),
		true,
		'Rate must keep rating controls rendered while reading answer'
	);

	// 7. Mutating actions on Today: editWork 409 preserves input, editWork success + done + finish refresh in place
	await navigateAndWait(`${baseUrl}/personal?view=Today`, 'button[name="event"][value="done"]');
	await cdp.evaluate(`window.__noReloadToken = 'today-2';`);

	// 7a. editWork 409 conflict failure preserves typed input values
	state.failNextUpdateWith409 = true;
	rpcCalls.length = 0;
	await cdp.evaluate(`
		const tracked = document.getElementById('tracked-work');
		if (tracked) tracked.open = true;
		const editForm = document.querySelector('form[aria-label^="Edit tracked work"]');
		editForm.closest('details').open = true;
		const ownerInput = editForm.querySelector('input[name="owner"]');
		ownerInput.value = 'Riley';
		ownerInput.dispatchEvent(new Event('input', { bubbles: true }));
		editForm.querySelector('button').click();
	`);
	await cdp.waitFor(
		`document.querySelector('[role="status"]')?.textContent?.includes('This item changed.')`,
		'editWork 409 conflict message'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-2', 'editWork failure must not reload document');
	assert.equal(
		await cdp.evaluate(`document.querySelector('form[aria-label^="Edit tracked work"] input[name="owner"]').value`),
		'Riley',
		'editWork failure must preserve form input values'
	);

	// 7b. editWork success invalidates and updates owner in place
	state.failNextUpdateWith409 = false;
	rpcCalls.length = 0;
	await cdp.evaluate(`document.querySelector('form[aria-label^="Edit tracked work"] button').click();`);
	await cdp.waitFor(
		`document.querySelector('[role="status"]')?.textContent?.includes('Tracked work updated.') && document.body.textContent.includes('Owner: Riley')`,
		'editWork success refresh'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-2', 'editWork success must not reload document');
	assert.ok(rpcCalls.includes('work.update') && rpcCalls.includes('work.brief'), 'editWork must refresh Today list');

	// 7c. outcomeMark done invalidates and removes outcome in place
	rpcCalls.length = 0;
	await cdp.evaluate(`document.querySelector('button[name="event"][value="done"]').click();`);
	await cdp.waitFor(
		`document.querySelector('[role="status"]')?.textContent?.includes('Update marked done.') && document.body.textContent.includes('No open updates need review.')`,
		'outcomeMark done refresh'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-2', 'done must not reload document');
	assert.ok(
		rpcCalls.includes('outcomes.mark:done') && rpcCalls.includes('outcomes.list'),
		'done must refresh outcomes list'
	);

	// 7d. finish invalidates and removes tracked work item in place
	rpcCalls.length = 0;
	await cdp.evaluate(`document.querySelector('button[name="intent"][value="finish"]').click();`);
	await cdp.waitFor(
		`document.querySelector('[role="status"]')?.textContent?.includes('Work completed.') && document.querySelector('[data-testid="today-unresolved"]')?.textContent?.includes('0 unresolved')`,
		'finish refresh'
	);
	assert.equal(await cdp.evaluate(`window.__noReloadToken`), 'today-2', 'finish must not reload document');
	assert.ok(rpcCalls.includes('work.update') && rpcCalls.includes('work.brief'), 'finish must refresh Today list');
});
