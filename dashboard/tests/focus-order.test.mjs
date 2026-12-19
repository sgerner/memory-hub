import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { access, mkdir, mkdtemp, rm } from 'node:fs/promises';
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
