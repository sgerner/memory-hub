import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { access, chmod, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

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

async function waitForServer(url, proc) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) {
			throw new Error(`Dashboard server exited early with code ${proc.exitCode}`);
		}
		try {
			const res = await fetch(url);
			if (res.ok || res.status === 401) return;
		} catch {
			// Server still starting up.
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error(`Timed out waiting for dashboard server at ${url}`);
}

async function createNumberedDirs(parentDir, prefix, count) {
	await mkdir(parentDir, { recursive: true });
	const tasks = [];
	for (let i = 0; i < count; i += 1) {
		const name = `${prefix}-${String(i).padStart(4, '0')}`;
		tasks.push(mkdir(path.join(parentDir, name)));
	}
	await Promise.all(tasks);
}

async function findChromeBinary() {
	for (const candidate of ['/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser']) {
		try {
			await access(candidate);
			return candidate;
		} catch {
			// Try next binary path.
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
				const pageTarget = targets.find((target) => target.type === 'page' && target.webSocketDebuggerUrl);
				if (pageTarget) {
					return pageTarget.webSocketDebuggerUrl;
				}
			}
		} catch {
			// DevTools endpoint still starting.
		}
		await new Promise((r) => setTimeout(r, 100));
	}
	throw new Error('Timed out waiting for Chrome DevTools target');
}

function createCdpClient(wsUrl) {
	const ws = new WebSocket(wsUrl);
	let nextId = 1;
	const pending = new Map();
	const eventListeners = new Map();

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
				if (msg.error) {
					entry.reject(new Error(msg.error.message || JSON.stringify(msg.error)));
				} else {
					entry.resolve(msg.result);
				}
			}
			return;
		}
		if (msg.method) {
			const listeners = eventListeners.get(msg.method);
			if (listeners) {
				for (const listener of listeners) {
					listener(msg.params);
				}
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
		on(method, listener) {
			if (!eventListeners.has(method)) {
				eventListeners.set(method, new Set());
			}
			eventListeners.get(method).add(listener);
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
		async waitForCondition(expression, timeoutMs = 10000) {
			const deadline = Date.now() + timeoutMs;
			while (Date.now() < deadline) {
				const value = await this.evaluate(expression);
				if (value) return value;
				await new Promise((r) => setTimeout(r, 80));
			}
			throw new Error(`Timed out waiting for condition: ${expression}`);
		},
		async pressEnter() {
			await this.send('Input.dispatchKeyEvent', {
				type: 'rawKeyDown',
				key: 'Enter',
				code: 'Enter',
				windowsVirtualKeyCode: 13,
				nativeVirtualKeyCode: 13
			});
			await this.send('Input.dispatchKeyEvent', {
				type: 'char',
				text: '\r'
			});
			await this.send('Input.dispatchKeyEvent', {
				type: 'keyUp',
				key: 'Enter',
				code: 'Enter',
				windowsVirtualKeyCode: 13,
				nativeVirtualKeyCode: 13
			});
		},
		close() {
			ws.close();
		}
	};
}

function startFakeGateway(port) {
	const activeMemory = {
		category: 'agent',
		id: 'mem-focus-1',
		document: 'Keyboard focus preservation test memory.',
		metadata: {
			title: 'Focus Order Memory',
			memory_kind: 'decision',
			retention: 'normal',
			source: 'test',
			recorded_at: '2026-12-12T10:00:00Z',
			lifecycle_status: 'active'
		}
	};
	const server = createServer((req, res) => {
		const url = new URL(req.url ?? '/', 'http://gateway.test');
		const send = (status, body) => {
			res.writeHead(status, { 'Content-Type': 'application/json' });
			res.end(JSON.stringify(body));
		};
		if (url.pathname === '/v1/queue-status') {
			return send(200, {
				totals: { embedding_pending: 0, enrichment_pending: 0 },
				categories: {},
				generated_at: '2026-12-12T10:00:00Z'
			});
		}
		if (url.pathname === '/v1/memories/agent/mem-focus-1') {
			return send(200, activeMemory);
		}
		if (url.pathname === '/v1/memories/agent/mem-focus-1/history') {
			return send(200, {
				items: [
					{
						category: 'agent',
						id: 'mem-focus-1',
						lifecycle_status: 'active',
						recorded_at: '2026-12-12',
						summary: 'Keyboard focus preservation test memory.'
					}
				],
				requested_index: 0,
				head: { category: 'agent', id: 'mem-focus-1', lifecycle_status: 'active' },
				count: 1,
				max_hops: 20,
				truncated: false,
				broken_link: false
			});
		}
		return send(404, { detail: 'not found' });
	});
	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

test('Settings explorers and memory supersede composer preserve keyboard focus without dropping to document.body', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-focus-order-test-'));
	const dataDir = path.join(tempRoot, 'data');
	const ingestDir = path.join(tempRoot, 'ingest');
	const obsidianDir = path.join(tempRoot, 'obsidian');
	const chromeProfile = path.join(tempRoot, 'chrome-profile');

	await mkdir(dataDir, { recursive: true });
	await mkdir(chromeProfile, { recursive: true });
	await createNumberedDirs(ingestDir, 'docdir', 120);
	await mkdir(path.join(ingestDir, 'docdir-0000', 'nested-child'), { recursive: true });
	await createNumberedDirs(obsidianDir, 'vaultdir', 120);
	await mkdir(path.join(obsidianDir, 'vaultdir-0000', 'vault-nested'), { recursive: true });

	const gatewayPort = await getFreePort();
	const gatewayServer = await startFakeGateway(gatewayPort);
	const port = await getFreePort();
	const debugPort = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;

	const serverProc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
			MEMORY_GATEWAY_TOKEN: 'test-gateway-token',
			MEMORY_READER_TRUST_PROXY: 'true',
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_INGEST_DIR: ingestDir,
			MEMORY_OBSIDIAN_DIR: obsidianDir
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	const chromeProc = spawn(
		chromePath,
		[
			'--headless=new',
			'--no-sandbox',
			'--disable-gpu',
			'--disable-dev-shm-usage',
			`--remote-debugging-port=${debugPort}`,
			`--user-data-dir=${chromeProfile}`,
			'about:blank'
		],
		{ stdio: ['ignore', 'pipe', 'pipe'] }
	);

	let cdp = null;
	try {
		await waitForServer(`${baseUrl}/settings`, serverProc);
		const wsUrl = await waitForDevToolsWebSocket(debugPort, chromeProc);
		cdp = createCdpClient(wsUrl);
		await cdp.ready();
		await cdp.send('Page.enable');
		await cdp.send('Network.enable');
		await cdp.send('Runtime.enable');

		const browseRequests = [];
		cdp.on('Network.requestWillBeSent', (params) => {
			if (params.request?.url?.includes('/settings/browse')) {
				browseRequests.push(params.request.url);
			}
		});

		const activeElementSummary = () =>
			cdp.evaluate(`({
				tag: document.activeElement?.tagName ?? null,
				text: document.activeElement?.textContent?.trim() ?? null,
				ariaLabel: document.activeElement?.getAttribute?.('aria-label') ?? null,
				ariaDisabled: document.activeElement?.getAttribute?.('aria-disabled') ?? null,
				hasDisabledAttr: document.activeElement?.hasAttribute?.('disabled') ?? false,
				tabindex: document.activeElement?.getAttribute?.('tabindex') ?? null
			})`);

		// Navigate to /settings and expand File Ingestion.
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings` });
		await cdp.waitForCondition(`
			(() => {
				const trigger = Array.from(document.querySelectorAll('button')).find((b) =>
					b.textContent && b.textContent.includes('File Ingestion')
				);
				return !!trigger && Object.getOwnPropertySymbols(trigger).length > 0;
			})()
		`);
		await cdp.evaluate(`
			(() => {
				const trigger = Array.from(document.querySelectorAll('button')).find((b) =>
					b.textContent && b.textContent.includes('File Ingestion')
				);
				trigger.focus();
			})()
		`);
		await cdp.pressEnter();
		await cdp.waitForCondition(
			`!!document.querySelector('a[aria-label="Browse docdir-0000"]') && !!document.querySelector('a[aria-label="Browse vaultdir-0000"]')`
		);

		// Transition 1: Documents "browse" link via Enter -> focus moves to File Explorer heading.
		await cdp.evaluate(`document.querySelector('a[aria-label="Browse docdir-0000"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse nested-child"]')`);
		const afterDocsBrowse = await activeElementSummary();
		assert.notEqual(afterDocsBrowse.tag, 'BODY', 'Documents browse link must not drop focus to BODY');
		assert.equal(afterDocsBrowse.text, 'File Explorer');
		assert.equal(afterDocsBrowse.tabindex, '-1');

		// Transition 2: Documents breadcrumb via Enter -> focus moves to File Explorer heading.
		await cdp.evaluate(`document.querySelector('nav[aria-label="Documents browser"] a').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse docdir-0000"]')`);
		const afterDocsCrumb = await activeElementSummary();
		assert.notEqual(afterDocsCrumb.tag, 'BODY', 'Documents breadcrumb must not drop focus to BODY');
		assert.equal(afterDocsCrumb.text, 'File Explorer');
		assert.equal(afterDocsCrumb.tabindex, '-1');

		// Transition 3: Documents pagination Next onto last page via Enter -> focus stays on Next with aria-disabled="true".
		await cdp.evaluate(`document.querySelector('button[aria-label="Next Documents page"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(
			`document.body.innerText.includes('Showing 101–120 of 120') && document.querySelector('button[aria-label="Next Documents page"]').getAttribute('aria-disabled') === 'true'`
		);
		const afterDocsNext = await activeElementSummary();
		assert.notEqual(afterDocsNext.tag, 'BODY', 'Next Documents page onto last page must not drop focus to BODY');
		assert.equal(afterDocsNext.ariaLabel, 'Next Documents page');
		assert.equal(afterDocsNext.ariaDisabled, 'true');
		assert.equal(afterDocsNext.hasDisabledAttr, false);

		// Repeated Enter on aria-disabled="true" Next button must be ignored.
		const countBeforeRepeatedNext = browseRequests.length;
		await cdp.pressEnter();
		await new Promise((r) => setTimeout(r, 200));
		assert.equal(browseRequests.length, countBeforeRepeatedNext, 'Repeated Enter on disabled Next must not fetch');

		// Transition 4: Documents pagination Previous onto first page via Enter -> focus stays on Previous with aria-disabled="true".
		await cdp.evaluate(`document.querySelector('button[aria-label="Previous Documents page"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(
			`document.body.innerText.includes('Showing 1–100 of 120') && document.querySelector('button[aria-label="Previous Documents page"]').getAttribute('aria-disabled') === 'true'`
		);
		const afterDocsPrev = await activeElementSummary();
		assert.notEqual(afterDocsPrev.tag, 'BODY', 'Previous Documents page onto first page must not drop focus to BODY');
		assert.equal(afterDocsPrev.ariaLabel, 'Previous Documents page');
		assert.equal(afterDocsPrev.ariaDisabled, 'true');
		assert.equal(afterDocsPrev.hasDisabledAttr, false);

		const countBeforeRepeatedPrev = browseRequests.length;
		await cdp.pressEnter();
		await new Promise((r) => setTimeout(r, 200));
		assert.equal(browseRequests.length, countBeforeRepeatedPrev, 'Repeated Enter on disabled Previous must not fetch');

		// Verify Obsidian Vault Explorer transitions too (browse, breadcrumb, pagination).
		await cdp.evaluate(`document.querySelector('a[aria-label="Browse vaultdir-0000"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse vault-nested"]')`);
		const afterObsidianBrowse = await activeElementSummary();
		assert.notEqual(afterObsidianBrowse.tag, 'BODY', 'Obsidian browse link must not drop focus to BODY');
		assert.equal(afterObsidianBrowse.text, 'Vault Explorer');
		assert.equal(afterObsidianBrowse.tabindex, '-1');

		await cdp.evaluate(`document.querySelector('nav[aria-label="Obsidian browser"] a').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse vaultdir-0000"]')`);
		const afterObsidianCrumb = await activeElementSummary();
		assert.equal(afterObsidianCrumb.text, 'Vault Explorer');

		await cdp.evaluate(`document.querySelector('button[aria-label="Next Obsidian page"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(
			`document.querySelector('button[aria-label="Next Obsidian page"]').getAttribute('aria-disabled') === 'true'`
		);
		const afterObsidianNext = await activeElementSummary();
		assert.equal(afterObsidianNext.ariaLabel, 'Next Obsidian page');
		assert.equal(afterObsidianNext.ariaDisabled, 'true');
		assert.equal(afterObsidianNext.hasDisabledAttr, false);

		// Transition 5: /memories/[category]/[id] #supersede-composer Cancel flow via Enter -> focus returns to Supersede trigger.
		await cdp.send('Page.navigate', { url: `${baseUrl}/memories/agent/mem-focus-1` });
		await cdp.waitForCondition(
			`document.readyState === 'complete' && !!document.querySelector('button[aria-controls="supersede-composer"]')`
		);
		await new Promise((r) => setTimeout(r, 300));
		await cdp.evaluate(`document.querySelector('button[aria-controls="supersede-composer"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('#supersede-composer button[type="button"]')`);

		await cdp.evaluate(`document.querySelector('#supersede-composer button[type="button"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('#supersede-composer')`);
		// Wait past the 180ms fly outro to confirm focus never drops after DOM removal.
		await new Promise((r) => setTimeout(r, 250));
		const afterCancel = await activeElementSummary();
		assert.notEqual(afterCancel.tag, 'BODY', 'Canceling #supersede-composer must not drop focus to BODY');
		assert.equal(afterCancel.tag, 'BUTTON');
		assert.equal(afterCancel.text, 'Supersede');
	} finally {
		if (cdp) {
			cdp.close();
		}
		if (chromeProc.exitCode === null) {
			chromeProc.kill('SIGTERM');
			await new Promise((resolve) => chromeProc.once('exit', resolve));
		}
		if (serverProc.exitCode === null) {
			serverProc.kill('SIGTERM');
			await new Promise((resolve) => serverProc.once('exit', resolve));
		}
		await new Promise((resolve) => gatewayServer.close(resolve));
		await rm(tempRoot, { recursive: true, force: true });
	}
});

const personalHubFetchStub = `
const origFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/outcomes') {
		return new Response(null, { status: 404 });
	}
	if (url === 'http://personal-hub:3122/tools/work') {
		const body = init?.body ? JSON.parse(String(init.body)) : {};
		if (body.action === 'get') {
			return Response.json({
				id: body.args?.id ?? 'work-1',
				title: 'Send the renewal summary',
				description: 'Confirm updated terms from the renewal email before sending.',
				evidence_pointers: ['emails:msg-1', { category: 'documents', id: 'doc-4' }]
			});
		}
		return Response.json({
			as_of_utc: '2026-12-18',
			unresolved: 2,
			items: [
				{
					id: 'work-1',
					version: 2,
					title: 'Send the renewal summary',
					kind: 'commitment',
					status: 'open',
					next_step: 'Draft the summary',
					owner: 'steven'
				},
				{
					id: 'work-2',
					version: 1,
					title: 'Circle back with the design team',
					kind: 'task',
					status: 'open',
					next_step: 'Book thirty minutes'
				}
			]
		});
	}
	return origFetch(input, init);
};
`;

test('Today evidence panel and Settings deletions restore keyboard focus without dropping to document.body', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-focus-restore-test-'));
	const dataDir = path.join(tempRoot, 'data');
	const emailWorkerDir = path.join(dataDir, 'email-worker');
	const settingsDir = path.join(dataDir, 'settings');
	const ingestDir = path.join(tempRoot, 'ingest');
	const obsidianDir = path.join(tempRoot, 'obsidian');
	const chromeProfile = path.join(tempRoot, 'chrome-profile');

	await mkdir(emailWorkerDir, { recursive: true });
	await mkdir(settingsDir, { recursive: true });
	await mkdir(ingestDir, { recursive: true });
	await mkdir(obsidianDir, { recursive: true });
	await mkdir(chromeProfile, { recursive: true });
	await mkdir(path.join(ingestDir, 'docdir-0000'), { recursive: true });
	await mkdir(path.join(ingestDir, 'docdir-0001'), { recursive: true });
	await mkdir(path.join(ingestDir, 'docdir-0002'), { recursive: true });

	await writeFile(
		path.join(emailWorkerDir, 'accounts.json'),
		JSON.stringify([
			{ name: 'Alpha Mail', host: 'imap.alpha.example', port: 993, ssl: true, user: 'alpha@example.com', password: 'secret' },
			{ name: 'Beta Mail', host: 'imap.beta.example', port: 993, ssl: true, user: 'beta@example.com', password: 'secret' },
			{ name: 'Gamma Mail', host: 'imap.gamma.example', port: 993, ssl: true, user: 'gamma@example.com', password: 'secret' }
		]),
		'utf-8'
	);
	await writeFile(
		path.join(settingsDir, 'documents.json'),
		JSON.stringify({
			sleep_interval: 300,
			content_limit: 100000,
			source_paths: ['docdir-0000', 'docdir-0001', 'docdir-0002']
		}),
		'utf-8'
	);

	const gatewayPort = await getFreePort();
	const gatewayServer = await startFakeGateway(gatewayPort);
	const port = await getFreePort();
	const debugPort = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const password = 'focus-order-test-password';
	const authHeader = 'Basic ' + Buffer.from(`memory:${password}`).toString('base64');
	const stubImport = `data:text/javascript;base64,${Buffer.from(personalHubFetchStub).toString('base64')}`;

	const serverProc = spawn(process.execPath, ['--import', stubImport, serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: password,
			HUB_DASHBOARD_TOKEN: 'test-hub-token',
			MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
			MEMORY_GATEWAY_TOKEN: 'test-gateway-token',
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_INGEST_DIR: ingestDir,
			MEMORY_OBSIDIAN_DIR: obsidianDir
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	const chromeProc = spawn(
		chromePath,
		[
			'--headless=new',
			'--no-sandbox',
			'--disable-gpu',
			'--disable-dev-shm-usage',
			`--remote-debugging-port=${debugPort}`,
			`--user-data-dir=${chromeProfile}`,
			'about:blank'
		],
		{ stdio: ['ignore', 'pipe', 'pipe'] }
	);

	let cdp = null;
	try {
		await waitForServer(`${baseUrl}/settings`, serverProc);
		const wsUrl = await waitForDevToolsWebSocket(debugPort, chromeProc);
		cdp = createCdpClient(wsUrl);
		await cdp.ready();
		await cdp.send('Page.enable');
		await cdp.send('Network.enable');
		await cdp.send('Network.setExtraHTTPHeaders', {
			headers: {
				Authorization: authHeader,
				Origin: baseUrl
			}
		});
		await cdp.send('Runtime.enable');

		const activeElementSummary = () =>
			cdp.evaluate(`({
				tag: document.activeElement?.tagName ?? null,
				text: document.activeElement?.textContent?.trim() ?? null,
				ariaLabel: document.activeElement?.getAttribute?.('aria-label') ?? null,
				ariaExpanded: document.activeElement?.getAttribute?.('aria-expanded') ?? null,
				ariaControls: document.activeElement?.getAttribute?.('aria-controls') ?? null,
				tabindex: document.activeElement?.getAttribute?.('tabindex') ?? null
			})`);

		// 1. /personal?view=Today: Inspect evidence aria-controls + Hide focus restoration.
		await cdp.send('Page.navigate', { url: `${baseUrl}/personal?view=Today` });
		await cdp.waitForCondition(
			`document.readyState === 'complete' && !!document.querySelector('button[aria-label="Inspect evidence: Send the renewal summary"]')`
		);
		await new Promise((r) => setTimeout(r, 300));

		const beforeInspect = await cdp.evaluate(`(() => {
			const btn = document.querySelector('button[aria-label="Inspect evidence: Send the renewal summary"]');
			return {
				ariaExpanded: btn.getAttribute('aria-expanded'),
				ariaControls: btn.getAttribute('aria-controls')
			};
		})()`);
		assert.equal(beforeInspect.ariaExpanded, 'false');
		assert.equal(beforeInspect.ariaControls, null, 'Inspect evidence must omit aria-controls while closed');

		await cdp.evaluate(`document.querySelector('button[aria-label="Inspect evidence: Send the renewal summary"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('section[data-testid="today-evidence-panel"]')`);

		const whileOpen = await cdp.evaluate(`(() => {
			const btn = document.querySelector('button[aria-label="Inspect evidence: Send the renewal summary"]');
			const panel = document.querySelector('section[data-testid="today-evidence-panel"]');
			return {
				panelId: panel.getAttribute('id'),
				ariaExpanded: btn.getAttribute('aria-expanded'),
				ariaControls: btn.getAttribute('aria-controls')
			};
		})()`);
		assert.ok(whileOpen.panelId && whileOpen.panelId.length > 0, 'today-evidence-panel must have a deterministic id');
		assert.equal(whileOpen.ariaExpanded, 'true');
		assert.equal(whileOpen.ariaControls, whileOpen.panelId, 'Inspect evidence must set aria-controls to the open panel id');

		await cdp.evaluate(`document.querySelector('section[data-testid="today-evidence-panel"] button[type="button"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('section[data-testid="today-evidence-panel"]')`);

		const afterHide = await activeElementSummary();
		assert.notEqual(afterHide.tag, 'BODY', 'Hiding today-evidence-panel must not drop focus to BODY');
		assert.equal(afterHide.tag, 'BUTTON');
		assert.equal(afterHide.ariaLabel, 'Inspect evidence: Send the renewal summary');
		assert.equal(afterHide.ariaExpanded, 'false');
		assert.equal(afterHide.ariaControls, null, 'Inspect evidence must omit aria-controls after hiding');

		// Enter on the expanded Inspect evidence button toggles the panel closed and keeps focus.
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('section[data-testid="today-evidence-panel"]')`);
		await cdp.evaluate(`document.querySelector('button[aria-label="Inspect evidence: Send the renewal summary"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('section[data-testid="today-evidence-panel"]')`);
		const afterToggleHide = await activeElementSummary();
		assert.notEqual(afterToggleHide.tag, 'BODY', 'Closing evidence with Inspect evidence must preserve keyboard focus');
		assert.equal(afterToggleHide.tag, 'BUTTON');
		assert.equal(afterToggleHide.ariaLabel, 'Inspect evidence: Send the renewal summary');
		assert.equal(afterToggleHide.ariaExpanded, 'false');
		assert.equal(afterToggleHide.ariaControls, null);

		// 2. /settings: IMAP account deletions (failed delete, next, previous, fallback to Add IMAP account).
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings` });
		await cdp.waitForCondition(`
			(() => {
				const trigger = Array.from(document.querySelectorAll('button')).find((b) =>
					b.textContent && b.textContent.includes('Email Ingestion')
				);
				return !!trigger && Object.getOwnPropertySymbols(trigger).length > 0;
			})()
		`);
		await cdp.evaluate(`
			Array.from(document.querySelectorAll('button')).find((b) =>
				b.textContent && b.textContent.includes('Email Ingestion')
			).focus()
		`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('button[aria-label="Remove Alpha Mail"]')`);

		// Open Alpha Mail details.
		await cdp.evaluate(`
			Array.from(document.querySelectorAll('summary')).find((s) => s.textContent.includes('Alpha Mail')).focus()
		`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`
			Array.from(document.querySelectorAll('summary')).find((s) => s.textContent.includes('Alpha Mail')).parentElement.open === true
		`);

		// Simulate a write failure on delete: focus must remain on Remove Alpha Mail instead of moving.
		await chmod(emailWorkerDir, 0o500);
		try {
			await cdp.evaluate(`document.querySelector('button[aria-label="Remove Alpha Mail"]').focus()`);
			await cdp.pressEnter();
			await cdp.waitForCondition(`document.body.innerText.includes('EACCES') || !!document.querySelector('[role="status"]')`);
			const afterFailedDelete = await activeElementSummary();
			assert.notEqual(afterFailedDelete.tag, 'BODY', 'Failed IMAP delete must not drop focus to BODY');
			assert.equal(afterFailedDelete.ariaLabel, 'Remove Alpha Mail', 'Failed IMAP delete must keep focus on existing button');
		} finally {
			await chmod(emailWorkerDir, 0o700);
		}

		// Delete first account (Alpha Mail) -> focus moves to next surviving summary (Beta Mail).
		await cdp.evaluate(`document.querySelector('button[aria-label="Remove Alpha Mail"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Remove Alpha Mail"]')`);
		const afterDeleteAlpha = await activeElementSummary();
		assert.notEqual(afterDeleteAlpha.tag, 'BODY', 'Deleting first IMAP account must not drop focus to BODY');
		assert.equal(afterDeleteAlpha.tag, 'SUMMARY');
		assert.ok(afterDeleteAlpha.text.includes('Beta Mail'), `Expected focus on Beta Mail summary, got: ${afterDeleteAlpha.text}`);

		// Delete last account (Gamma Mail) -> focus moves to previous surviving summary (Beta Mail).
		await cdp.evaluate(`
			Array.from(document.querySelectorAll('summary')).find((s) => s.textContent.includes('Gamma Mail')).focus()
		`);
		await cdp.pressEnter();
		await cdp.evaluate(`document.querySelector('button[aria-label="Remove Gamma Mail"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Remove Gamma Mail"]')`);
		const afterDeleteGamma = await activeElementSummary();
		assert.notEqual(afterDeleteGamma.tag, 'BODY', 'Deleting last IMAP account must not drop focus to BODY');
		assert.equal(afterDeleteGamma.tag, 'SUMMARY');
		assert.ok(afterDeleteGamma.text.includes('Beta Mail'), `Expected focus on Beta Mail summary, got: ${afterDeleteGamma.text}`);

		// Delete final remaining account (Beta Mail) -> focus moves to Add IMAP account summary.
		await cdp.evaluate(`
			Array.from(document.querySelectorAll('summary')).find((s) => s.textContent.includes('Beta Mail')).focus()
		`);
		await cdp.pressEnter();
		await cdp.evaluate(`document.querySelector('button[aria-label="Remove Beta Mail"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Remove Beta Mail"]')`);
		const afterDeleteBeta = await activeElementSummary();
		assert.notEqual(afterDeleteBeta.tag, 'BODY', 'Deleting final IMAP account must not drop focus to BODY');
		assert.equal(afterDeleteBeta.tag, 'SUMMARY');
		assert.ok(afterDeleteBeta.text.includes('Add IMAP account'), `Expected focus on Add IMAP account summary, got: ${afterDeleteBeta.text}`);

		// 3. /settings: Document source path deletions (next, previous, fallback to Documents Ingestion heading).
		await cdp.evaluate(`
			Array.from(document.querySelectorAll('button')).find((b) =>
				b.textContent && b.textContent.includes('File Ingestion')
			).focus()
		`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('button[aria-label="Remove docdir-0000"]')`);

		// Delete first path (docdir-0000) -> focus moves to Remove docdir-0001.
		await cdp.evaluate(`document.querySelector('button[aria-label="Remove docdir-0000"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Remove docdir-0000"]')`);
		const afterRemoveDoc0 = await activeElementSummary();
		assert.notEqual(afterRemoveDoc0.tag, 'BODY', 'Removing first document source must not drop focus to BODY');
		assert.equal(afterRemoveDoc0.tag, 'BUTTON');
		assert.equal(afterRemoveDoc0.ariaLabel, 'Remove docdir-0001');

		// Delete last path (docdir-0002) -> focus moves to previous surviving button (Remove docdir-0001).
		await cdp.evaluate(`document.querySelector('button[aria-label="Remove docdir-0002"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Remove docdir-0002"]')`);
		const afterRemoveDoc2 = await activeElementSummary();
		assert.notEqual(afterRemoveDoc2.tag, 'BODY', 'Removing last document source must not drop focus to BODY');
		assert.equal(afterRemoveDoc2.tag, 'BUTTON');
		assert.equal(afterRemoveDoc2.ariaLabel, 'Remove docdir-0001');

		// Delete final remaining path (docdir-0001) -> focus moves to Documents Ingestion heading.
		await cdp.evaluate(`document.querySelector('button[aria-label="Remove docdir-0001"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Remove docdir-0001"]')`);
		const afterRemoveDoc1 = await activeElementSummary();
		assert.notEqual(afterRemoveDoc1.tag, 'BODY', 'Removing final document source must not drop focus to BODY');
		assert.equal(afterRemoveDoc1.tag, 'H3');
		assert.equal(afterRemoveDoc1.text, 'Documents Ingestion');
		assert.equal(afterRemoveDoc1.tabindex, '-1');
	} finally {
		await chmod(emailWorkerDir, 0o700).catch(() => {});
		if (cdp) {
			cdp.close();
		}
		if (chromeProc.exitCode === null) {
			chromeProc.kill('SIGTERM');
			await new Promise((resolve) => chromeProc.once('exit', resolve));
		}
		if (serverProc.exitCode === null) {
			serverProc.kill('SIGTERM');
			await new Promise((resolve) => serverProc.once('exit', resolve));
		}
		await new Promise((resolve) => gatewayServer.close(resolve));
		await rm(tempRoot, { recursive: true, force: true });
	}
});

test('Personal Hub enhanced forms restore focus on non-invalidating actions and triage deletions', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const nowSec = Math.floor(Date.now() / 1000);
	const state = {
		failWorkUpdate: false,
		works: [
			{
				id: 'work-1',
				version: 1,
				title: 'Prepare board packet',
				kind: 'commitment',
				status: 'open',
				owner: 'Me',
				next_step: 'Draft executive summary'
			},
			{
				id: 'work-2',
				version: 1,
				title: 'Review vendor renewal',
				kind: 'task',
				status: 'open',
				owner: 'Me',
				next_step: 'Confirm pricing'
			},
			{
				id: 'work-3',
				version: 1,
				title: 'Schedule design critique',
				kind: 'task',
				status: 'open',
				owner: 'Me',
				next_step: 'Send calendar invite'
			}
		],
		outcomes: [
			{
				id: 'out-1',
				revision: 'rev-1',
				feed: 'mail',
				state: 'ready',
				priority: 3,
				title: 'First outcome update',
				reason: 'Needs review.',
				evidence: [],
				changed: nowSec,
				quiet_until: 0
			},
			{
				id: 'out-2',
				revision: 'rev-2',
				feed: 'mail',
				state: 'ready',
				priority: 3,
				title: 'Second outcome update',
				reason: 'Needs review.',
				evidence: [],
				changed: nowSec,
				quiet_until: 0
			},
			{
				id: 'out-3',
				revision: 'rev-3',
				feed: 'mail',
				state: 'ready',
				priority: 3,
				title: 'Third outcome update',
				reason: 'Needs review.',
				evidence: [],
				changed: nowSec,
				quiet_until: 0
			}
		],
		inbox: [
			{
				id: 'rad-1',
				revision: 'r1',
				kind: 'commitment',
				title: 'First inbox suggestion',
				evidence: { signals: ['mail_followup'] }
			},
			{
				id: 'rad-2',
				revision: 'r2',
				kind: 'commitment',
				title: 'Second inbox suggestion',
				evidence: { signals: ['mail_followup'] }
			},
			{
				id: 'rad-3',
				revision: 'r3',
				kind: 'commitment',
				title: 'Third inbox suggestion',
				evidence: { signals: ['mail_followup'] }
			}
		],
		watches: [
			{
				id: 'watch-1',
				version: 1,
				state: 'proposed',
				kind: 'deadline',
				title: 'First proposed watch',
				due_date: '2027-05-01',
				evidence: []
			},
			{
				id: 'watch-2',
				version: 1,
				state: 'proposed',
				kind: 'deadline',
				title: 'Second proposed watch',
				due_date: '2027-05-02',
				evidence: []
			},
			{
				id: 'watch-3',
				version: 1,
				state: 'proposed',
				kind: 'deadline',
				title: 'Third proposed watch',
				due_date: '2027-05-03',
				evidence: []
			}
		]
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
			const send = (status, payload) => {
				res.writeHead(status, { 'Content-Type': 'application/json' });
				res.end(JSON.stringify(payload));
			};

			if (tool === 'work') {
				if (action === 'brief') {
					return send(200, {
						as_of_utc: '2026-12-21',
						unresolved: state.works.length,
						items: state.works
					});
				}
				if (action === 'get') {
					const found = state.works.find((w) => w.id === args.id) ?? state.works[0];
					return send(200, {
						...found,
						version: state.failWorkUpdate ? (found?.version ?? 1) + 1 : found?.version ?? 1,
						description: 'Supporting notes for focus verification.',
						evidence_pointers: [{ category: 'documents', id: 'doc-1', title: 'Summary Doc' }]
					});
				}
				if (action === 'update') {
					if (args.status === 'done') {
						state.works = state.works.filter((w) => w.id !== args.id);
					}
					return send(200, { id: args.id, version: (args.expected_version ?? 1) + 1 });
				}
			}

			if (tool === 'outcomes') {
				if (action === 'summary') {
					return send(200, {
						days: 7,
						events: {},
						counts: {},
						coverage: [{ feed: 'mail', state: 'ok', checked: nowSec, reason: '', metrics: {} }]
					});
				}
				if (action === 'list') {
					return send(200, { total: state.outcomes.length, items: state.outcomes });
				}
				if (action === 'mark') {
					if (['done', 'dismiss', 'snooze'].includes(args.event)) {
						state.outcomes = state.outcomes.filter((o) => o.id !== args.id);
					}
					return send(200, { recorded: true });
				}
				if (action === 'watches') {
					return send(200, { items: state.watches });
				}
				if (action === 'decide') {
					if (args.state === 'dismissed') {
						state.watches = state.watches.filter((w) => w.id !== args.id);
					} else {
						state.watches = state.watches.map((w) =>
							w.id === args.id ? { ...w, state: args.state, version: w.version + 1 } : w
						);
					}
					return send(200, { ok: true });
				}
			}

			if (tool === 'radar') {
				if (action === 'inbox') {
					return send(200, { items: state.inbox, expired: 0 });
				}
				if (action === 'review') {
					state.inbox = state.inbox.filter((item) => item.id !== args.id);
					return send(200, { item: { id: args.id } });
				}
			}

			if (tool === 'focus') {
				if (action === 'context') {
					return send(200, {
						id: 'ans-focus-1',
						results: [
							{
								category: 'documents',
								id: 'doc-focus-1',
								title: 'Focus Verification Memo',
								text: 'Notes on keyboard focus order.'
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

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-personal-focus-test-'));
	const chromeProfile = path.join(tempRoot, 'chrome-profile');
	await mkdir(chromeProfile, { recursive: true });

	const port = await getFreePort();
	const debugPort = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const password = 'personal-focus-test-password';
	const authHeader = 'Basic ' + Buffer.from(`memory:${password}`).toString('base64');
	const stubImport = `data:text/javascript;base64,${Buffer.from(fetchRedirectStub).toString('base64')}`;

	const serverProc = spawn(process.execPath, ['--import', stubImport, serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: password,
			HUB_DASHBOARD_TOKEN: 'test-hub-token'
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	const chromeProc = spawn(
		chromePath,
		[
			'--headless=new',
			'--no-sandbox',
			'--disable-gpu',
			'--disable-dev-shm-usage',
			`--remote-debugging-port=${debugPort}`,
			`--user-data-dir=${chromeProfile}`,
			'about:blank'
		],
		{ stdio: ['ignore', 'pipe', 'pipe'] }
	);

	let cdp = null;
	try {
		await waitForServer(`${baseUrl}/personal?view=Today`, serverProc);
		const wsUrl = await waitForDevToolsWebSocket(debugPort, chromeProc);
		cdp = createCdpClient(wsUrl);
		await cdp.ready();
		await cdp.send('Page.enable');
		await cdp.send('Network.enable');
		await cdp.send('Network.setExtraHTTPHeaders', {
			headers: {
				Authorization: authHeader,
				Origin: baseUrl
			}
		});
		await cdp.send('Runtime.enable');

		const activeElementSummary = () =>
			cdp.evaluate(`({
				tag: document.activeElement?.tagName ?? null,
				id: document.activeElement?.getAttribute?.('id') ?? null,
				text: document.activeElement?.textContent?.trim() ?? null,
				ariaLabel: document.activeElement?.getAttribute?.('aria-label') ?? null,
				tabindex: document.activeElement?.getAttribute?.('tabindex') ?? null,
				disabled: document.activeElement?.disabled ?? null
			})`);

		const navigateTo = async (url, readySelector) => {
			await cdp.send('Page.navigate', { url });
			await cdp.waitForCondition(
				`document.readyState === 'complete' && !!document.querySelector(${JSON.stringify(readySelector)})`
			);
			await new Promise((r) => setTimeout(r, 250));
		};

		// A. Non-invalidating actions return focus to the submit button rather than BODY.
		await navigateTo(`${baseUrl}/personal?view=Today`, 'button[aria-label="Helpful: First outcome update"]');

		// A1. Outcomes Helpful rating keeps focus on Helpful button.
		await cdp.evaluate(`document.querySelector('button[aria-label="Helpful: First outcome update"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(
			`document.querySelector('[role="status"]')?.textContent?.includes('Feedback recorded.') && !document.querySelector('button[aria-label="Helpful: First outcome update"]').disabled`
		);
		await new Promise((r) => setTimeout(r, 100));
		const afterHelpful = await activeElementSummary();
		assert.notEqual(afterHelpful.tag, 'BODY', 'Helpful rating must not leave focus on BODY');
		assert.equal(afterHelpful.ariaLabel, 'Helpful: First outcome update');

		// A2. Today Inspect evidence keeps focus on Inspect evidence button.
		await cdp.evaluate(`
			const tracked = document.getElementById('tracked-work');
			if (tracked) tracked.open = true;
			document.querySelector('button[aria-label="Inspect evidence: Prepare board packet"]').focus();
		`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('[data-testid="today-evidence-panel"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterInspect = await activeElementSummary();
		assert.notEqual(afterInspect.tag, 'BODY', 'Inspect evidence must not leave focus on BODY');
		assert.equal(afterInspect.ariaLabel, 'Inspect evidence: Prepare board packet');

		// A3. Failing WorkEditor edit returns focus to Save changes button.
		state.failWorkUpdate = true;
		await cdp.evaluate(`
			const editForm = document.querySelector('form[aria-label="Edit tracked work: Prepare board packet"]');
			editForm.closest('details').open = true;
			editForm.querySelector('button').focus();
		`);
		await cdp.pressEnter();
		await cdp.waitForCondition(
			`document.querySelector('[role="status"]')?.textContent?.includes('This item changed.') && !document.querySelector('form[aria-label="Edit tracked work: Prepare board packet"] button').disabled`
		);
		await new Promise((r) => setTimeout(r, 100));
		const afterFailedEdit = await activeElementSummary();
		assert.notEqual(afterFailedEdit.tag, 'BODY', 'Failing WorkEditor submit must not leave focus on BODY');
		assert.equal(afterFailedEdit.ariaLabel, 'Save changes: Prepare board packet');
		state.failWorkUpdate = false;

		// A4. Ask search and Rate keep focus on submit buttons.
		await navigateTo(`${baseUrl}/personal?view=Ask`, 'input[name="query"]');
		await cdp.evaluate(`
			const input = document.querySelector('input[name="query"]');
			input.value = 'focus order';
			input.dispatchEvent(new Event('input', { bubbles: true }));
			document.querySelector('form button').focus();
		`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('button[name="rating"][value="helpful"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterAsk = await activeElementSummary();
		assert.notEqual(afterAsk.tag, 'BODY', 'Ask submit must not leave focus on BODY');
		assert.equal(afterAsk.tag, 'BUTTON');
		assert.equal(afterAsk.text, 'Search');

		await cdp.evaluate(`document.querySelector('button[name="rating"][value="helpful"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(
			`document.querySelector('[role="status"]')?.textContent?.includes('Feedback recorded.') && !document.querySelector('button[name="rating"][value="helpful"]').disabled`
		);
		await new Promise((r) => setTimeout(r, 100));
		const afterRate = await activeElementSummary();
		assert.notEqual(afterRate.tag, 'BODY', 'Ask rate submit must not leave focus on BODY');
		assert.equal(afterRate.tag, 'BUTTON');
		assert.equal(afterRate.text, 'helpful');

		// B. Triage deletions in Outcomes (next, previous, fallback heading with tabindex="-1").
		await navigateTo(`${baseUrl}/personal?view=Outcomes`, 'button[aria-label="Done with update: First outcome update"]');

		// Delete first outcome -> focus moves to second outcome.
		await cdp.evaluate(`document.querySelector('button[aria-label="Done with update: First outcome update"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Done with update: First outcome update"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterOutcomeFirst = await activeElementSummary();
		assert.equal(afterOutcomeFirst.ariaLabel, 'Done with update: Second outcome update');

		// Delete last outcome (third) -> focus moves to previous surviving outcome (second).
		await cdp.evaluate(`document.querySelector('button[aria-label="Dismiss: Third outcome update"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Dismiss: Third outcome update"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterOutcomeLast = await activeElementSummary();
		assert.equal(afterOutcomeLast.ariaLabel, 'Done with update: Second outcome update');

		// Delete final outcome (second) -> focus moves to #outcome-heading with tabindex="-1".
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Done with update: Second outcome update"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterOutcomeEmpty = await activeElementSummary();
		assert.equal(afterOutcomeEmpty.tag, 'H2');
		assert.equal(afterOutcomeEmpty.id, 'outcome-heading');
		assert.equal(afterOutcomeEmpty.tabindex, '-1');

		// C. Triage deletions in Today tracked work (next, previous, fallback to Tracked work summary).
		await navigateTo(`${baseUrl}/personal?view=Today`, '#tracked-work');
		await cdp.evaluate(`
			const tracked = document.getElementById('tracked-work');
			if (tracked) tracked.open = true;
			document.querySelector('button[aria-label="Mark complete: Prepare board packet"]').focus();
		`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Mark complete: Prepare board packet"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterTodayFirst = await activeElementSummary();
		assert.equal(afterTodayFirst.ariaLabel, 'Mark complete: Review vendor renewal');

		await cdp.evaluate(`document.querySelector('button[aria-label="Mark complete: Schedule design critique"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Mark complete: Schedule design critique"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterTodayLast = await activeElementSummary();
		assert.equal(afterTodayLast.ariaLabel, 'Mark complete: Review vendor renewal');

		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Mark complete: Review vendor renewal"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterTodayEmpty = await activeElementSummary();
		assert.equal(afterTodayEmpty.tag, 'SUMMARY');
		assert.ok(afterTodayEmpty.text.includes('Tracked work'), `Expected Tracked work summary, got: ${afterTodayEmpty.text}`);

		// D. Triage deletions in Inbox (next, previous, fallback h1 with tabindex="-1").
		await navigateTo(`${baseUrl}/personal?view=Inbox`, 'button[aria-label="Dismiss First inbox suggestion"]');

		await cdp.evaluate(`document.querySelector('button[aria-label="Dismiss First inbox suggestion"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Dismiss First inbox suggestion"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterInboxFirst = await activeElementSummary();
		assert.equal(afterInboxFirst.ariaLabel, 'Accept as tracked work for Second inbox suggestion');

		await cdp.evaluate(`document.querySelector('button[aria-label="Dismiss Third inbox suggestion"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Dismiss Third inbox suggestion"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterInboxLast = await activeElementSummary();
		assert.equal(afterInboxLast.ariaLabel, 'Accept as tracked work for Second inbox suggestion');

		await cdp.evaluate(`document.querySelector('button[aria-label="Dismiss Second inbox suggestion"]').focus()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Dismiss Second inbox suggestion"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterInboxEmpty = await activeElementSummary();
		assert.equal(afterInboxEmpty.tag, 'H1');
		assert.equal(afterInboxEmpty.text, 'Inbox');
		assert.equal(afterInboxEmpty.tabindex, '-1');

		// E. Triage deletions in Watches (next, previous, fallback h2#watches-title with tabindex="-1").
		await navigateTo(`${baseUrl}/personal?view=Outcomes&section=watches`, 'button[aria-label="Approve watch: First proposed watch"]');

		await cdp.evaluate(`(() => {
			const btn = document.querySelector('button[aria-label="Confirm dismissal: First proposed watch"]');
			btn.closest('details').open = true;
			btn.focus();
		})()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Approve watch: First proposed watch"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterWatchFirst = await activeElementSummary();
		assert.equal(afterWatchFirst.ariaLabel, 'Approve watch: Second proposed watch');

		await cdp.evaluate(`(() => {
			const btn = document.querySelector('button[aria-label="Confirm dismissal: Third proposed watch"]');
			btn.closest('details').open = true;
			btn.focus();
		})()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Approve watch: Third proposed watch"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterWatchLast = await activeElementSummary();
		assert.equal(afterWatchLast.ariaLabel, 'Approve watch: Second proposed watch');

		await cdp.evaluate(`(() => {
			const btn = document.querySelector('button[aria-label="Confirm dismissal: Second proposed watch"]');
			btn.closest('details').open = true;
			btn.focus();
		})()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('button[aria-label="Approve watch: Second proposed watch"]')`);
		await new Promise((r) => setTimeout(r, 100));
		const afterWatchEmpty = await activeElementSummary();
		assert.equal(afterWatchEmpty.tag, 'H2');
		assert.equal(afterWatchEmpty.id, 'watches-title');
		assert.equal(afterWatchEmpty.tabindex, '-1');
	} finally {
		if (cdp) {
			cdp.close();
		}
		if (chromeProc.exitCode === null) {
			chromeProc.kill('SIGTERM');
			await new Promise((resolve) => chromeProc.once('exit', resolve));
		}
		if (serverProc.exitCode === null) {
			serverProc.kill('SIGTERM');
			await new Promise((resolve) => serverProc.once('exit', resolve));
		}
		await new Promise((resolve) => hubServer.close(resolve));
		await rm(tempRoot, { recursive: true, force: true });
	}
});
