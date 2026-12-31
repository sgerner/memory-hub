import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { access, chmod, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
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
		async pressSpace() {
			await this.send('Input.dispatchKeyEvent', {
				type: 'rawKeyDown',
				key: ' ',
				code: 'Space',
				windowsVirtualKeyCode: 32,
				nativeVirtualKeyCode: 32
			});
			await this.send('Input.dispatchKeyEvent', {
				type: 'char',
				text: ' '
			});
			await this.send('Input.dispatchKeyEvent', {
				type: 'keyUp',
				key: ' ',
				code: 'Space',
				windowsVirtualKeyCode: 32,
				nativeVirtualKeyCode: 32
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
	const inactiveMemory = {
		category: 'agent',
		id: 'mem-focus-inactive-1',
		document: 'Archived memory shown only when Show inactive is enabled.',
		metadata: {
			title: 'Archived Focus Memory',
			memory_kind: 'decision',
			retention: 'normal',
			source: 'test',
			recorded_at: '2026-12-11T10:00:00Z',
			lifecycle_status: 'archived'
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
		if (url.pathname === '/v1/memories/agent') {
			const includeInactive = url.searchParams.get('include_inactive') === 'true';
			return send(200, {
				memories: includeInactive ? [activeMemory, inactiveMemory] : [activeMemory]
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
	const password = 'focus-order-settings-password';
	const authHeader = 'Basic ' + Buffer.from(`memory:${password}`).toString('base64');

	const serverProc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: password,
			MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
			MEMORY_GATEWAY_TOKEN: 'test-gateway-token',
			MEMORY_READER_TRUST_PROXY: 'false',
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
				const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
					b.textContent && b.textContent.includes('File Ingestion')
				);
				const hydratedEl = document.querySelector('a[aria-label="root: Documents File Explorer"]');
				return !!trigger && !!hydratedEl && Object.getOwnPropertySymbols(hydratedEl).length > 0;
			})()
		`);
		await cdp.evaluate(`
			(() => {
				const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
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

		// Helper for Load directories flows on /settings?docs_path=. and /settings?obsidian_path=.
		const waitForLoadDirectoriesReady = async () => {
			await cdp.waitForCondition(`
				(() => {
					const button = Array.from(document.querySelectorAll('button')).find(
						(b) => b.textContent?.trim() === 'Load directories'
					);
					return !!button && Object.getOwnPropertySymbols(button).length > 0;
				})()
			`);
		};

		const focusLoadDirectoriesButton = async () => {
			await cdp.evaluate(`
				(() => {
					const button = Array.from(document.querySelectorAll('button')).find(
						(b) => b.textContent?.trim() === 'Load directories'
					);
					button.focus();
				})()
			`);
		};

		// Transition 4b: Obsidian "Load directories" via Enter on /settings?docs_path=. -> focus moves to Vault Explorer heading.
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?docs_path=.` });
		await waitForLoadDirectoriesReady();
		await focusLoadDirectoriesButton();
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse vaultdir-0000"]')`);
		const afterObsidianLoadEnter = await activeElementSummary();
		assert.notEqual(
			afterObsidianLoadEnter.tag,
			'BODY',
			'Obsidian Load directories via Enter must not drop focus to BODY'
		);
		assert.equal(afterObsidianLoadEnter.text, 'Vault Explorer');
		assert.equal(afterObsidianLoadEnter.tabindex, '-1');

		// Transition 4c: Obsidian "Load directories" via Space on /settings?docs_path=. with delayed response -> focus anchors on Vault Explorer during loading and after completion.
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?docs_path=.` });
		await waitForLoadDirectoriesReady();
		await cdp.evaluate(`
			(() => {
				const origFetch = window.fetch.bind(window);
				window.fetch = async (input, init) => {
					const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
					if (url.includes('/settings/browse')) {
						await new Promise((r) => setTimeout(r, 250));
					}
					return origFetch(input, init);
				};
			})()
		`);
		await focusLoadDirectoriesButton();
		await cdp.pressSpace();
		await cdp.waitForCondition(
			`Array.from(document.querySelectorAll('p[role="status"]')).some((p) => p.textContent?.includes('Loading directories'))`
		);
		const duringObsidianLoadSpace = await activeElementSummary();
		assert.notEqual(
			duringObsidianLoadSpace.tag,
			'BODY',
			'Obsidian Load directories via Space must not drop focus to BODY while loading'
		);
		assert.equal(duringObsidianLoadSpace.text, 'Vault Explorer');
		assert.equal(duringObsidianLoadSpace.tabindex, '-1');
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse vaultdir-0000"]')`);
		const afterObsidianLoadSpace = await activeElementSummary();
		assert.notEqual(
			afterObsidianLoadSpace.tag,
			'BODY',
			'Obsidian Load directories via Space must not drop focus to BODY after loading'
		);
		assert.equal(afterObsidianLoadSpace.text, 'Vault Explorer');
		assert.equal(afterObsidianLoadSpace.tabindex, '-1');

		// Transition 4d: Documents "Load directories" via Enter on /settings?obsidian_path=. -> focus moves to File Explorer heading.
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?obsidian_path=.` });
		await waitForLoadDirectoriesReady();
		await focusLoadDirectoriesButton();
		await cdp.pressEnter();
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse docdir-0000"]')`);
		const afterDocsLoadEnter = await activeElementSummary();
		assert.notEqual(
			afterDocsLoadEnter.tag,
			'BODY',
			'Documents Load directories via Enter must not drop focus to BODY'
		);
		assert.equal(afterDocsLoadEnter.text, 'File Explorer');
		assert.equal(afterDocsLoadEnter.tabindex, '-1');

		// Transition 4e: Documents "Load directories" via Space on /settings?obsidian_path=. with delayed response -> focus anchors on File Explorer during loading and after completion.
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?obsidian_path=.` });
		await waitForLoadDirectoriesReady();
		await cdp.evaluate(`
			(() => {
				const origFetch = window.fetch.bind(window);
				window.fetch = async (input, init) => {
					const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
					if (url.includes('/settings/browse')) {
						await new Promise((r) => setTimeout(r, 250));
					}
					return origFetch(input, init);
				};
			})()
		`);
		await focusLoadDirectoriesButton();
		await cdp.pressSpace();
		await cdp.waitForCondition(
			`Array.from(document.querySelectorAll('p[role="status"]')).some((p) => p.textContent?.includes('Loading directories'))`
		);
		const duringDocsLoadSpace = await activeElementSummary();
		assert.notEqual(
			duringDocsLoadSpace.tag,
			'BODY',
			'Documents Load directories via Space must not drop focus to BODY while loading'
		);
		assert.equal(duringDocsLoadSpace.text, 'File Explorer');
		assert.equal(duringDocsLoadSpace.tabindex, '-1');
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse docdir-0000"]')`);
		const afterDocsLoadSpace = await activeElementSummary();
		assert.notEqual(
			afterDocsLoadSpace.tag,
			'BODY',
			'Documents Load directories via Space must not drop focus to BODY after loading'
		);
		assert.equal(afterDocsLoadSpace.text, 'File Explorer');
		assert.equal(afterDocsLoadSpace.tabindex, '-1');

		// Transition 4f: Documents "Load directories" HTTP error response -> focus stays on File Explorer heading.
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?obsidian_path=.` });
		await waitForLoadDirectoriesReady();
		await cdp.evaluate(`
			(() => {
				const origFetch = window.fetch.bind(window);
				window.fetch = async (input, init) => {
					const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
					if (url.includes('/settings/browse')) {
						return new Response(null, { status: 500 });
					}
					return origFetch(input, init);
				};
			})()
		`);
		await focusLoadDirectoriesButton();
		await cdp.pressEnter();
		await cdp.waitForCondition(`document.body.innerText.includes('Could not load directories (500).')`);
		const afterDocsLoadError = await activeElementSummary();
		assert.notEqual(
			afterDocsLoadError.tag,
			'BODY',
			'Documents Load directories error must not drop focus to BODY'
		);
		assert.equal(afterDocsLoadError.text, 'File Explorer');
		assert.equal(afterDocsLoadError.tabindex, '-1');

		// Transition 4g: Obsidian "Load directories" unreplaced AbortError -> focus stays on Vault Explorer heading.
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?docs_path=.` });
		await waitForLoadDirectoriesReady();
		await cdp.evaluate(`
			(() => {
				const origFetch = window.fetch.bind(window);
				window.fetch = async (input, init) => {
					const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
					if (url.includes('/settings/browse')) {
						await new Promise((r) => setTimeout(r, 80));
						throw new DOMException('Aborted', 'AbortError');
					}
					return origFetch(input, init);
				};
			})()
		`);
		await focusLoadDirectoriesButton();
		await cdp.pressEnter();
		await cdp.waitForCondition(
			`Array.from(document.querySelectorAll('p[role="status"]')).some((p) => p.textContent?.includes('Loading directories'))`
		);
		await waitForLoadDirectoriesReady();
		const afterObsidianLoadAbort = await activeElementSummary();
		assert.notEqual(
			afterObsidianLoadAbort.tag,
			'BODY',
			'Obsidian Load directories AbortError must not drop focus to BODY'
		);
		assert.equal(afterObsidianLoadAbort.text, 'Vault Explorer');
		assert.equal(afterObsidianLoadAbort.tabindex, '-1');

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
				const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
					b.textContent && b.textContent.includes('Email Ingestion')
				);
				const hydratedEl = document.querySelector('a[aria-label="root: Documents File Explorer"]');
				return !!trigger && !!hydratedEl && Object.getOwnPropertySymbols(hydratedEl).length > 0;
			})()
		`);
		await cdp.evaluate(`
			Array.from(document.querySelectorAll('summary')).find((b) =>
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
			Array.from(document.querySelectorAll('summary')).find((b) =>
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

const statefulHubStub = `
const origFetch = globalThis.fetch;
let work = [1, 2, 3].map((n) => ({ id: 'work-' + n, version: 1, title: 'Work ' + n, status: 'open' }));
let findings = [1, 2].map((n) => ({ id: 'f' + n, revision: 'r' + n, feed: 'decisions', state: 'ready', title: 'Finding ' + n, reason: 'Matched.' }));
globalThis.fetch = async (input, init) => {
	const url = String(input.url ?? input);
	if (!url.startsWith('http://personal-hub:3122/')) return origFetch(input, init);
	const { action, args } = JSON.parse(String(init.body));
	if (url.endsWith('/work')) {
		if (action === 'update') work = work.filter((item) => item.id !== args.id);
		return Response.json({ items: work });
	}
	if (url.endsWith('/outcomes')) {
		if (action === 'list') return Response.json({ items: findings, total: findings.length });
		if (action === 'mark') {
			if (args.event === 'done') findings = findings.filter((item) => item.id !== args.id);
			return Response.json({ recorded: true });
		}
		return new Response(null, { status: 404 });
	}
	// Timeline ids repeat across categories.
	return Response.json({ items: ['emails', 'code'].map((category) => ({ category, id: '7', title: category + ' seven' })) });
};
`;

test('Personal Hub actions keep keyboard focus when buttons survive or their item is removed', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const profile = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-personal-focus-'));
	const port = await getFreePort();
	const debugPort = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const password = 'focus-order-test-password';
	const server = spawn(
		process.execPath,
		['--import', `data:text/javascript,${encodeURIComponent(statefulHubStub)}`, serverEntry],
		{
			cwd: dashboardDir,
			env: {
				...process.env,
				HOST: '127.0.0.1',
				PORT: String(port),
				ORIGIN: baseUrl,
				MEMORY_DASHBOARD_PASSWORD: password,
				HUB_DASHBOARD_TOKEN: 'test-hub-token'
			},
			stdio: 'ignore'
		}
	);
	const chrome = spawn(
		chromePath,
		['--headless=new', '--no-sandbox', '--disable-gpu', `--remote-debugging-port=${debugPort}`, `--user-data-dir=${profile}`, 'about:blank'],
		{ stdio: 'ignore' }
	);
	let cdp;
	t.after(async () => {
		cdp?.close();
		for (const proc of [chrome, server]) {
			if (proc.exitCode === null) {
				proc.kill('SIGTERM');
				await new Promise((resolve) => proc.once('exit', resolve));
			}
		}
		await rm(profile, { recursive: true, force: true, maxRetries: 5 });
	});

	await waitForServer(`${baseUrl}/personal`, server);
	cdp = createCdpClient(await waitForDevToolsWebSocket(debugPort, chrome));
	await cdp.ready();
	await cdp.send('Network.enable');
	await cdp.send('Network.setExtraHTTPHeaders', {
		headers: { Authorization: 'Basic ' + Buffer.from(`memory:${password}`).toString('base64') }
	});

	const open = async (query) => {
		await cdp.send('Page.navigate', { url: `${baseUrl}/personal?${query}` });
		await cdp.waitForCondition(`location.search === ${JSON.stringify('?' + query)} && document.readyState === 'complete'`);
		await new Promise((resolve) => setTimeout(resolve, 500)); // hydration
	};
	const press = async (label) => {
		await cdp.evaluate(`{
			const button = document.querySelector('button[aria-label="${label}"]');
			button.closest('details')?.setAttribute('open', '');
			button.focus();
		}`);
		await cdp.pressEnter();
	};
	const expectFocus = (text) =>
		cdp.waitForCondition(
			`document.activeElement !== document.body && (document.activeElement.getAttribute('aria-label') ?? document.activeElement.textContent).trim().startsWith(${JSON.stringify(text)})`
		);

	await open('view=Today');
	await press('Mark complete: Work 2');
	await expectFocus('Work 3');
	await press('Mark complete: Work 3');
	await expectFocus('Work 1');
	await press('Mark complete: Work 1');
	await expectFocus('Tracked work');

	await open('view=Outcomes');
	await press('Helpful: Finding 1');
	await cdp.waitForCondition(`document.body.textContent.includes('Feedback recorded.')`);
	await expectFocus('Helpful: Finding 1');
	await press('Done with update: Finding 1');
	await expectFocus('Finding 2');
	await press('Done with update: Finding 2');
	await expectFocus('Open updates');

	const errors = [];
	cdp.on('Runtime.exceptionThrown', ({ exceptionDetails }) => errors.push(exceptionDetails.exception?.description));
	await cdp.send('Runtime.enable');
	await open('view=Timeline');
	assert.deepEqual(errors, []);
});

test('Home Show inactive checkbox preserves keyboard focus across Space toggles', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-show-inactive-focus-'));
	const chromeProfile = path.join(tempRoot, 'chrome-profile');
	await mkdir(chromeProfile, { recursive: true });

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
			MEMORY_READER_TRUST_PROXY: 'true'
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
	t.after(async () => {
		cdp?.close();
		for (const proc of [chromeProc, serverProc]) {
			if (proc.exitCode === null) {
				proc.kill('SIGTERM');
				await new Promise((resolve) => proc.once('exit', resolve));
			}
		}
		await new Promise((resolve) => gatewayServer.close(resolve));
		await rm(tempRoot, { recursive: true, force: true, maxRetries: 5 });
	});

	await waitForServer(`${baseUrl}/`, serverProc);
	cdp = createCdpClient(await waitForDevToolsWebSocket(debugPort, chromeProc));
	await cdp.ready();
	await cdp.send('Page.enable');
	await cdp.send('Runtime.enable');

	await cdp.send('Page.navigate', { url: `${baseUrl}/` });
	await cdp.waitForCondition(
		`document.readyState === 'complete' && !!document.querySelector('#records input[type="checkbox"]') && document.body.innerText.includes('Keyboard focus preservation test memory.')`
	);
	await new Promise((r) => setTimeout(r, 300));

	const checkboxState = () =>
		cdp.evaluate(`(() => {
			const checkbox = document.querySelector('#records input[type="checkbox"]');
			const active = document.activeElement;
			return {
				isSameElement: active === checkbox,
				activeTag: active?.tagName ?? null,
				activeType: active?.getAttribute?.('type') ?? null,
				checked: checkbox?.checked ?? null,
				search: location.search,
				hash: location.hash,
				hasInactiveMemory: document.body.innerText.includes('Archived memory shown only when Show inactive is enabled.')
			};
		})()`);

	// Focus the Show inactive checkbox and toggle it on via Space.
	await cdp.evaluate(`document.querySelector('#records input[type="checkbox"]').focus()`);
	const beforeToggle = await checkboxState();
	assert.equal(beforeToggle.isSameElement, true);
	assert.equal(beforeToggle.checked, false);
	assert.equal(beforeToggle.hasInactiveMemory, false);

	await cdp.pressSpace();
	await cdp.waitForCondition(
		`location.search.includes('inactive=true') && document.body.innerText.includes('Archived memory shown only when Show inactive is enabled.')`
	);
	const afterFirstToggle = await checkboxState();
	assert.notEqual(afterFirstToggle.activeTag, 'BODY', 'Toggling Show inactive on must not drop focus to BODY');
	assert.equal(afterFirstToggle.activeTag, 'INPUT');
	assert.equal(afterFirstToggle.activeType, 'checkbox');
	assert.equal(afterFirstToggle.isSameElement, true, 'Focus must remain on the Show inactive checkbox after enabling');
	assert.equal(afterFirstToggle.checked, true);
	assert.equal(afterFirstToggle.hash, '#records');

	// Press Space again without re-focusing to toggle Show inactive back off.
	await cdp.pressSpace();
	await cdp.waitForCondition(
		`location.search.includes('inactive=false') && !document.body.innerText.includes('Archived memory shown only when Show inactive is enabled.')`
	);
	const afterSecondToggle = await checkboxState();
	assert.notEqual(afterSecondToggle.activeTag, 'BODY', 'Toggling Show inactive off must not drop focus to BODY');
	assert.equal(afterSecondToggle.activeTag, 'INPUT');
	assert.equal(afterSecondToggle.activeType, 'checkbox');
	assert.equal(afterSecondToggle.isSameElement, true, 'Focus must remain on the Show inactive checkbox after disabling');
	assert.equal(afterSecondToggle.checked, false);
	assert.equal(afterSecondToggle.hash, '#records');
});

function startStatefulRouteFocusGateway(port) {
	const memories = [
		{
			category: 'agent',
			id: 'mem-1',
			document: 'First focus test memory',
			metadata: {
				title: 'First Memory',
				memory_kind: 'fact',
				retention: 'normal',
				recorded_at: '2026-12-10T10:00:00Z',
				lifecycle_status: 'active'
			}
		},
		{
			category: 'agent',
			id: 'mem-2',
			document: 'Second focus test memory',
			metadata: {
				title: 'Second Memory',
				memory_kind: 'fact',
				retention: 'normal',
				recorded_at: '2026-12-11T10:00:00Z',
				lifecycle_status: 'active'
			}
		},
		{
			category: 'agent',
			id: 'mem-3',
			document: 'Third focus test memory',
			metadata: {
				title: 'Third Memory',
				memory_kind: 'fact',
				retention: 'normal',
				recorded_at: '2026-12-12T10:00:00Z',
				lifecycle_status: 'active'
			}
		}
	];

	let failNextReaderRestore = false;

	let mailMessages = [
		{
			memory_id: 'mail-1',
			uid: 101,
			subject: 'Message One',
			sender: 'alice@example.com',
			date: '2026-12-12T08:00:00Z',
			flags: ['seen']
		},
		{
			memory_id: 'mail-2',
			uid: 102,
			subject: 'Message Two',
			sender: 'bob@example.com',
			date: '2026-12-12T09:00:00Z',
			flags: []
		},
		{
			memory_id: 'mail-3',
			uid: 103,
			subject: 'Message Three',
			sender: 'carol@example.com',
			date: '2026-12-12T10:00:00Z',
			flags: []
		}
	];

	let mailHistory = [
		{
			action_id: 'act-1',
			action: 'archive',
			account: 'primary',
			status: 'completed',
			created_at: '2026-12-12T10:05:00Z',
			undoable: true,
			actor: 'dashboard',
			memory_id: 'mail-9'
		},
		{
			action_id: 'act-2',
			action: 'move',
			account: 'primary',
			status: 'completed',
			created_at: '2026-12-12T10:00:00Z',
			undoable: true,
			actor: 'dashboard',
			memory_id: 'mail-8'
		}
	];

	let savedDraft = {
		draft_id: 'draft-1',
		version: 'v1',
		to: 'team@example.com',
		subject: 'Focus update',
		body: 'Draft body text'
	};

	const readJson = (req) =>
		new Promise((resolve, reject) => {
			let raw = '';
			req.on('data', (chunk) => {
				raw += chunk;
			});
			req.on('end', () => {
				try {
					resolve(raw ? JSON.parse(raw) : {});
				} catch (err) {
					reject(err);
				}
			});
			req.on('error', reject);
		});

	const server = createServer(async (req, res) => {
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

		if (url.pathname === '/v1/test-control/fail-next-restore' && req.method === 'POST') {
			failNextReaderRestore = true;
			return send(200, { ok: true });
		}

		// List memories for /
		if (url.pathname === '/v1/memories/agent' && req.method === 'GET') {
			const includeInactive = url.searchParams.get('include_inactive') === 'true';
			const filtered = includeInactive
				? memories
				: memories.filter((m) => m.metadata.lifecycle_status === 'active');
			return send(200, { memories: filtered });
		}

		// Store memory
		if (url.pathname === '/v1/memories' && req.method === 'POST') {
			const body = await readJson(req);
			const nextId = `mem-${memories.length + 1}`;
			memories.unshift({
				category: body.category || 'agent',
				id: nextId,
				document: body.content,
				metadata: {
					title: 'Stored Memory',
					memory_kind: body.kind || 'fact',
					retention: body.retention || 'normal',
					recorded_at: '2026-12-13T10:00:00Z',
					lifecycle_status: 'active'
				}
			});
			return send(200, { id: nextId, status: 'stored' });
		}

		// Recall memories
		if (url.pathname === '/v1/recall' && req.method === 'POST') {
			const body = await readJson(req);
			const q = String(body.query ?? '').toLowerCase();
			const results = memories.filter(
				(m) => m.metadata.lifecycle_status === 'active' && m.document.toLowerCase().includes(q)
			);
			return send(200, { results });
		}

		// Memory reader GET & history
		const memMatch = url.pathname.match(/^\/v1\/memories\/agent\/([^/]+)$/);
		if (memMatch && req.method === 'GET') {
			const found = memories.find((m) => m.id === memMatch[1]);
			return found ? send(200, found) : send(404, { detail: 'not found' });
		}

		const histMatch = url.pathname.match(/^\/v1\/memories\/agent\/([^/]+)\/history$/);
		if (histMatch && req.method === 'GET') {
			const found = memories.find((m) => m.id === histMatch[1]);
			if (!found) return send(404, { detail: 'not found' });
			return send(200, {
				items: [
					{
						category: found.category,
						id: found.id,
						lifecycle_status: found.metadata.lifecycle_status,
						recorded_at: '2026-12-12',
						summary: found.document
					}
				],
				requested_index: 0,
				head: { category: found.category, id: found.id, lifecycle_status: found.metadata.lifecycle_status },
				count: 1,
				max_hops: 20,
				truncated: false,
				broken_link: false
			});
		}

		// Memory lifecycle POST
		const lifeMatch = url.pathname.match(/^\/v1\/memories\/agent\/([^/]+)\/(archive|forget|restore)$/);
		if (lifeMatch && req.method === 'POST') {
			const [, id, op] = lifeMatch;
			const found = memories.find((m) => m.id === id);
			if (!found) return send(404, { detail: 'not found' });
			if (op === 'restore' && failNextReaderRestore) {
				failNextReaderRestore = false;
				return send(500, { detail: 'Simulated restore failure' });
			}
			found.metadata.lifecycle_status = op === 'restore' ? 'active' : op === 'archive' ? 'archived' : 'forgotten';
			return send(200, { status: found.metadata.lifecycle_status });
		}

		// Mail endpoints
		if (url.pathname === '/v1/mail/accounts' && req.method === 'POST') {
			return send(200, { accounts: ['primary'] });
		}
		if (url.pathname === '/v1/mail/list' && req.method === 'POST') {
			return send(200, { messages: mailMessages, next_before_uid: null });
		}
		if (url.pathname === '/v1/mail/history' && req.method === 'POST') {
			return send(200, { actions: mailHistory });
		}
		if (url.pathname === '/v1/mail/flag' && req.method === 'POST') {
			const body = await readJson(req);
			const msg = mailMessages.find((m) => m.memory_id === body.memory_id);
			if (msg) {
				if (body.enabled) {
					if (!msg.flags.includes(body.flag)) msg.flags.push(body.flag);
				} else {
					msg.flags = msg.flags.filter((f) => f !== body.flag);
				}
			}
			return send(200, { status: 'completed', action_id: 'act-flag' });
		}
		if (url.pathname === '/v1/mail/archive' && req.method === 'POST') {
			const body = await readJson(req);
			mailMessages = mailMessages.filter((m) => m.memory_id !== body.memory_id);
			return send(200, { status: 'completed', action_id: `act-arch-${body.memory_id}` });
		}
		if (url.pathname === '/v1/mail/move' && req.method === 'POST') {
			const body = await readJson(req);
			mailMessages = mailMessages.filter((m) => m.memory_id !== body.memory_id);
			return send(200, { status: 'completed', action_id: `act-move-${body.memory_id}` });
		}
		if (url.pathname === '/v1/mail/draft' && req.method === 'POST') {
			const body = await readJson(req);
			savedDraft = {
				draft_id: body.draft_id || 'draft-1',
				version: 'v2',
				to: body.to,
				subject: body.subject,
				body: body.body
			};
			return send(200, {
				status: 'completed',
				action_id: 'act-draft-1',
				draft_id: savedDraft.draft_id,
				version: savedDraft.version
			});
		}
		if (url.pathname === '/v1/mail/preview' && req.method === 'POST') {
			return send(200, savedDraft);
		}
		if (url.pathname === '/v1/mail/send' && req.method === 'POST') {
			return send(200, { status: 'sent', action_id: 'act-send-1' });
		}
		if (url.pathname === '/v1/mail/undo' && req.method === 'POST') {
			const body = await readJson(req);
			if (body.action_id === 'act-1') {
				const item = mailHistory.find((h) => h.action_id === 'act-1');
				if (item) item.undoable = false;
			} else if (body.action_id === 'act-2') {
				mailHistory = [];
			}
			return send(200, { status: 'completed', action_id: `undo-${body.action_id}` });
		}

		return send(404, { detail: 'not found' });
	});

	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

test('Enhanced form actions on /, /mail, and /memories/[category]/[id] restore keyboard focus without dropping to document.body', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-route-focus-test-'));
	const chromeProfile = path.join(tempRoot, 'chrome-profile');
	await mkdir(chromeProfile, { recursive: true });

	const gatewayPort = await getFreePort();
	const gatewayServer = await startStatefulRouteFocusGateway(gatewayPort);
	const port = await getFreePort();
	const debugPort = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const password = 'route-focus-test-password';
	const authHeader = 'Basic ' + Buffer.from(`memory:${password}`).toString('base64');

	const serverProc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: password,
			MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
			MEMORY_GATEWAY_TOKEN: 'test-gateway-token',
			MEMORY_MAIL_ADMIN_TOKEN: 'test-mail-admin-token'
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
	t.after(async () => {
		cdp?.close();
		for (const proc of [chromeProc, serverProc]) {
			if (proc.exitCode === null) {
				proc.kill('SIGTERM');
				await new Promise((resolve) => proc.once('exit', resolve));
			}
		}
		await new Promise((resolve) => gatewayServer.close(resolve));
		await rm(tempRoot, { recursive: true, force: true, maxRetries: 5 });
	});

	await waitForServer(`${baseUrl}/`, serverProc);
	cdp = createCdpClient(await waitForDevToolsWebSocket(debugPort, chromeProc));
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

	const activeSummary = () =>
		cdp.evaluate(`({
			tag: document.activeElement?.tagName ?? null,
			id: document.activeElement?.id ?? null,
			text: document.activeElement?.textContent?.trim() ?? null,
			ariaLabel: document.activeElement?.getAttribute?.('aria-label') ?? null,
			href: document.activeElement?.getAttribute?.('href') ?? null,
			formAction: document.activeElement?.getAttribute?.('formaction') ?? null,
			tabindex: document.activeElement?.getAttribute?.('tabindex') ?? null
		})`);

	// =========================================================================
	// 1. Route: / (recall, store, archive, forget, empty fallback, restore)
	// =========================================================================
	await cdp.send('Page.navigate', { url: `${baseUrl}/` });
	await cdp.waitForCondition(
		`document.readyState === 'complete' && !!document.querySelector('summary[aria-label="Actions for memory mem-1"]')`
	);
	await new Promise((r) => setTimeout(r, 400));

	// ?/recall -> focus returns to Search submit button
	await cdp.evaluate(`(() => {
		const q = document.querySelector('#query-input');
		q.value = 'focus test';
		q.dispatchEvent(new Event('input', { bubbles: true }));
		document.querySelector('form[action="?/recall"] button[type="submit"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('#recall-results-heading')`);
	await new Promise((r) => setTimeout(r, 100));
	const afterRecall = await activeSummary();
	assert.notEqual(afterRecall.tag, 'BODY', '/ ?/recall must not drop focus to BODY');
	assert.equal(afterRecall.tag, 'BUTTON');
	assert.ok(afterRecall.text.includes('Search'), `Expected Search button, got: ${afterRecall.text}`);

	// ?/store -> toggle New memory, submit, focus returns to Save memory button
	await cdp.evaluate(`(() => {
		const toggle = Array.from(document.querySelectorAll('header button')).find((b) => b.textContent.includes('New memory'));
		toggle.click();
	})()`);
	await cdp.waitForCondition(`!!document.querySelector('#record-content')`);
	await cdp.evaluate(`(() => {
		const ta = document.querySelector('#record-content');
		ta.value = 'Newly stored focus memory';
		ta.dispatchEvent(new Event('input', { bubbles: true }));
		document.querySelector('form[action="?/store"] button').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.body.innerText.includes('Memory stored.')`);
	await new Promise((r) => setTimeout(r, 100));
	const afterStore = await activeSummary();
	assert.notEqual(afterStore.tag, 'BODY', '/ ?/store must not drop focus to BODY');
	assert.equal(afterStore.tag, 'BUTTON');
	assert.ok(afterStore.text.includes('Save memory'), `Expected Save memory button, got: ${afterStore.text}`);

	// ?/archive on first item (mem-4, just stored) -> focus moves to next surviving row link (mem-1)
	await cdp.evaluate(`(() => {
		const summary = document.querySelector('summary[aria-label="Actions for memory mem-4"]');
		summary.parentElement.open = true;
		summary.parentElement.querySelector('form[action="?/archive"] button').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!document.querySelector('summary[aria-label="Actions for memory mem-4"]')`);
	await new Promise((r) => setTimeout(r, 100));
	const afterArchiveFirst = await activeSummary();
	assert.notEqual(afterArchiveFirst.tag, 'BODY', '/ ?/archive (first row) must not drop focus to BODY');
	assert.equal(afterArchiveFirst.tag, 'A');
	assert.ok(afterArchiveFirst.text.includes('First focus test memory'), `Expected next row link, got: ${afterArchiveFirst.text}`);

	// ?/forget on last item (mem-3) -> focus moves to previous surviving row link (mem-2)
	await cdp.evaluate(`(() => {
		const summary = document.querySelector('summary[aria-label="Actions for memory mem-3"]');
		summary.parentElement.open = true;
		summary.parentElement.querySelector('form[action="?/forget"] button').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!document.querySelector('summary[aria-label="Actions for memory mem-3"]')`);
	await new Promise((r) => setTimeout(r, 100));
	const afterForgetLast = await activeSummary();
	assert.notEqual(afterForgetLast.tag, 'BODY', '/ ?/forget (last row) must not drop focus to BODY');
	assert.equal(afterForgetLast.tag, 'A');
	assert.ok(afterForgetLast.text.includes('Second focus test memory'), `Expected previous row link, got: ${afterForgetLast.text}`);

	// Archive remaining mem-1 and mem-2 -> empty list falls back to #records-heading
	for (const id of ['mem-1', 'mem-2']) {
		await cdp.evaluate(`(() => {
			const summary = document.querySelector('summary[aria-label="Actions for memory ${id}"]');
			summary.parentElement.open = true;
			summary.parentElement.querySelector('form[action="?/archive"] button').focus();
		})()`);
		await cdp.pressEnter();
		await cdp.waitForCondition(`!document.querySelector('summary[aria-label="Actions for memory ${id}"]')`);
	}
	await new Promise((r) => setTimeout(r, 100));
	const afterEmptyRecords = await activeSummary();
	assert.notEqual(afterEmptyRecords.tag, 'BODY', '/ ?/archive (last remaining row) must not drop focus to BODY');
	assert.equal(afterEmptyRecords.id, 'records-heading');
	assert.equal(afterEmptyRecords.tabindex, '-1');

	// ?/restore with inactive=true and #records fragment -> row survives, focus stays on its action summary
	await cdp.send('Page.navigate', { url: `${baseUrl}/?category=agent&inactive=true#records` });
	await cdp.waitForCondition(
		`document.readyState === 'complete' && !!document.querySelector('summary[aria-label="Actions for memory mem-1"]')`
	);
	await new Promise((r) => setTimeout(r, 400));
	await cdp.evaluate(`(() => {
		const summary = document.querySelector('summary[aria-label="Actions for memory mem-1"]');
		summary.parentElement.open = true;
		summary.parentElement.querySelector('form[action="?/restore"] button').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.body.innerText.includes('Memory restored.')`);
	await new Promise((r) => setTimeout(r, 100));
	const afterRestoreRow = await activeSummary();
	assert.notEqual(afterRestoreRow.tag, 'BODY', '/ ?/restore must not drop focus to BODY');
	assert.equal(afterRestoreRow.tag, 'SUMMARY');
	assert.equal(afterRestoreRow.ariaLabel, 'Actions for memory mem-1');

	// =========================================================================
	// 2. Route: /memories/[category]/[id] (archive, restore, forget, failure)
	// =========================================================================
	await cdp.send('Page.navigate', { url: `${baseUrl}/memories/agent/mem-1` });
	await cdp.waitForCondition(
		`document.readyState === 'complete' && !!document.querySelector('button[formaction="?/archive"]')`
	);
	await new Promise((r) => setTimeout(r, 400));

	// ?/archive -> swaps to restore button and focuses it
	await cdp.evaluate(`document.querySelector('button[formaction="?/archive"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('button[formaction="?/restore"]')`);
	const afterReaderArchive = await activeSummary();
	assert.notEqual(afterReaderArchive.tag, 'BODY', 'Reader ?/archive must not drop focus to BODY');
	assert.equal(afterReaderArchive.tag, 'BUTTON');
	assert.equal(afterReaderArchive.formAction, '?/restore');

	// ?/restore -> swaps to archive button and focuses it
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('button[formaction="?/archive"]')`);
	const afterReaderRestore = await activeSummary();
	assert.notEqual(afterReaderRestore.tag, 'BODY', 'Reader ?/restore must not drop focus to BODY');
	assert.equal(afterReaderRestore.tag, 'BUTTON');
	assert.equal(afterReaderRestore.formAction, '?/archive');

	// ?/forget -> swaps to restore button and focuses it
	await cdp.evaluate(`document.querySelector('button[formaction="?/forget"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('button[formaction="?/restore"]')`);
	const afterReaderForget = await activeSummary();
	assert.notEqual(afterReaderForget.tag, 'BODY', 'Reader ?/forget must not drop focus to BODY');
	assert.equal(afterReaderForget.tag, 'BUTTON');
	assert.equal(afterReaderForget.formAction, '?/restore');

	// Failed ?/restore -> keeps focus on submitter (restore button)
	await fetch(`http://127.0.0.1:${gatewayPort}/v1/test-control/fail-next-restore`, { method: 'POST' });
	await cdp.evaluate(`document.querySelector('button[formaction="?/restore"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.body.innerText.includes('Simulated restore failure')`);
	const afterReaderFail = await activeSummary();
	assert.notEqual(afterReaderFail.tag, 'BODY', 'Failed reader lifecycle action must not drop focus to BODY');
	assert.equal(afterReaderFail.tag, 'BUTTON');
	assert.equal(afterReaderFail.formAction, '?/restore');

	// =========================================================================
	// 3. Route: /mail (flag, archive, move, draft, preview, send, undo)
	// =========================================================================
	await cdp.send('Page.navigate', { url: `${baseUrl}/mail` });
	await cdp.waitForCondition(
		`document.readyState === 'complete' && !!document.querySelector('button[aria-label="Flag: Message One"]')`
	);
	await new Promise((r) => setTimeout(r, 400));

	// ?/flag -> in-place toggle restores focus to submitter
	await cdp.evaluate(`document.querySelector('button[aria-label="Flag: Message One"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('button[aria-label="Unflag: Message One"]')`);
	const afterMailFlag = await activeSummary();
	assert.notEqual(afterMailFlag.tag, 'BODY', '/mail ?/flag must not drop focus to BODY');
	assert.equal(afterMailFlag.tag, 'BUTTON');
	assert.equal(afterMailFlag.ariaLabel, 'Unflag: Message One');

	// ?/archive first message (Message One) -> focus moves to next surviving row (Message Two)
	await cdp.evaluate(`document.querySelector('button[aria-label="Archive: Message One"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!document.querySelector('button[aria-label="Archive: Message One"]')`);
	await new Promise((r) => setTimeout(r, 300)); // Wait past 240ms transition:fly
	const afterMailArchiveFirst = await activeSummary();
	assert.notEqual(afterMailArchiveFirst.tag, 'BODY', '/mail ?/archive (first) must not drop focus to BODY');
	assert.equal(afterMailArchiveFirst.tag, 'A');
	assert.equal(afterMailArchiveFirst.text, 'Message Two');

	// ?/archive last message (Message Three) -> focus moves to previous surviving row (Message Two)
	await cdp.evaluate(`document.querySelector('button[aria-label="Archive: Message Three"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!document.querySelector('button[aria-label="Archive: Message Three"]')`);
	await new Promise((r) => setTimeout(r, 300));
	const afterMailArchiveLast = await activeSummary();
	assert.notEqual(afterMailArchiveLast.tag, 'BODY', '/mail ?/archive (last) must not drop focus to BODY');
	assert.equal(afterMailArchiveLast.tag, 'A');
	assert.equal(afterMailArchiveLast.text, 'Message Two');

	// ?/move final remaining message (Message Two) -> empty inbox focuses #inbox-heading
	await cdp.evaluate(`(() => {
		const input = document.querySelector('#move-folder-mail-2');
		input.value = 'Archive';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		document.querySelector('button[aria-label="Move to another folder: Message Two"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!document.querySelector('button[aria-label="Move to another folder: Message Two"]')`);
	await new Promise((r) => setTimeout(r, 300));
	const afterMailMoveEmpty = await activeSummary();
	assert.notEqual(afterMailMoveEmpty.tag, 'BODY', '/mail ?/move (empty inbox) must not drop focus to BODY');
	assert.equal(afterMailMoveEmpty.id, 'inbox-heading');
	assert.equal(afterMailMoveEmpty.tabindex, '-1');

	// ?/draft -> focus returns to save draft button
	await cdp.evaluate(`(() => {
		const setVal = (sel, val) => {
			const el = document.querySelector(sel);
			el.value = val;
			el.dispatchEvent(new Event('input', { bubbles: true }));
		};
		setVal('#draft-to', 'team@example.com');
		setVal('#draft-subject', 'Focus update');
		setVal('#draft-body', 'Draft body text');
		document.querySelector('form[action="?/draft"] button[type="submit"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.body.innerText.includes('Draft saved.')`);
	const afterMailDraft = await activeSummary();
	assert.notEqual(afterMailDraft.tag, 'BODY', '/mail ?/draft must not drop focus to BODY');
	assert.equal(afterMailDraft.tag, 'BUTTON');
	assert.equal(afterMailDraft.text, 'save draft');

	// ?/preview -> focus returns to preview draft button
	await cdp.evaluate(`document.querySelector('form[action="?/preview"] button[type="submit"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('#preview-card-heading')`);
	const afterMailPreview = await activeSummary();
	assert.notEqual(afterMailPreview.tag, 'BODY', '/mail ?/preview must not drop focus to BODY');
	assert.equal(afterMailPreview.tag, 'BUTTON');
	assert.equal(afterMailPreview.text, 'preview draft');

	// ?/send -> preview panel unmounts, focus moves to #preview-heading
	await cdp.evaluate(`(() => {
		const cb = document.querySelector('#confirm-send');
		cb.checked = true;
		cb.dispatchEvent(new Event('change', { bubbles: true }));
		document.querySelector('form[action="?/send"] button[type="submit"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!document.querySelector('#preview-card-heading')`);
	await new Promise((r) => setTimeout(r, 250)); // Wait past 200ms transition:fade
	const afterMailSend = await activeSummary();
	assert.notEqual(afterMailSend.tag, 'BODY', '/mail ?/send must not drop focus to BODY');
	assert.equal(afterMailSend.id, 'preview-heading');
	assert.equal(afterMailSend.tabindex, '-1');

	// ?/undo on act-1 (button unmounts, item survives) -> focus moves to surviving history item <li>
	await cdp.evaluate(`document.querySelector('button[aria-label="Undo archive action act-1"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!document.querySelector('button[aria-label="Undo archive action act-1"]')`);
	const afterMailUndoSurviving = await activeSummary();
	assert.notEqual(afterMailUndoSurviving.tag, 'BODY', '/mail ?/undo (surviving item) must not drop focus to BODY');
	assert.equal(afterMailUndoSurviving.tag, 'LI');
	assert.ok(afterMailUndoSurviving.text.includes('act-1'), `Expected act-1 history item, got: ${afterMailUndoSurviving.text}`);

	// ?/undo on act-2 (history empties) -> focus moves to #history-heading
	await cdp.evaluate(`document.querySelector('button[aria-label="Undo move action act-2"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!document.querySelector('button[aria-label="Undo move action act-2"]')`);
	const afterMailUndoEmpty = await activeSummary();
	assert.notEqual(afterMailUndoEmpty.tag, 'BODY', '/mail ?/undo (empty history) must not drop focus to BODY');
	assert.equal(afterMailUndoEmpty.id, 'history-heading');
	assert.equal(afterMailUndoEmpty.tabindex, '-1');
});

test('Settings forms, IMAP account saves/renames, supersede validation failure, and copy link preserve keyboard focus', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-settings-memory-focus-test-'));
	const dataDir = path.join(tempRoot, 'data');
	const emailWorkerDir = path.join(dataDir, 'email-worker');
	const settingsDir = path.join(dataDir, 'settings');
	const ingestDir = path.join(tempRoot, 'ingest');
	const obsidianDir = path.join(tempRoot, 'obsidian');
	const chromeProfile = path.join(tempRoot, 'chrome-profile');

	await mkdir(emailWorkerDir, { recursive: true });
	await mkdir(settingsDir, { recursive: true });
	await mkdir(path.join(ingestDir, 'docdir-0000'), { recursive: true });
	await mkdir(path.join(obsidianDir, 'vaultdir-0000'), { recursive: true });
	await mkdir(chromeProfile, { recursive: true });

	await writeFile(
		path.join(emailWorkerDir, 'accounts.json'),
		JSON.stringify([
			{
				name: 'Alpha Mail',
				host: 'imap.alpha.example',
				port: 993,
				ssl: true,
				user: 'alpha@example.com',
				password: 'secret'
			}
		]),
		'utf-8'
	);

	const gatewayPort = await getFreePort();
	const gatewayServer = await startFakeGateway(gatewayPort);
	const port = await getFreePort();
	const debugPort = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const password = 'settings-memory-focus-password';
	const authHeader = 'Basic ' + Buffer.from(`memory:${password}`).toString('base64');

	const serverProc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: password,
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
	t.after(async () => {
		cdp?.close();
		for (const proc of [chromeProc, serverProc]) {
			if (proc.exitCode === null) {
				proc.kill('SIGTERM');
				await new Promise((resolve) => proc.once('exit', resolve));
			}
		}
		await new Promise((resolve) => gatewayServer.close(resolve));
		await chmod(emailWorkerDir, 0o700).catch(() => {});
		await rm(tempRoot, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
	});

	await waitForServer(`${baseUrl}/settings`, serverProc);
	cdp = createCdpClient(await waitForDevToolsWebSocket(debugPort, chromeProc));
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

	const activeSummary = () =>
		cdp.evaluate(`({
			tag: document.activeElement?.tagName ?? null,
			id: document.activeElement?.id ?? null,
			text: document.activeElement?.textContent?.trim() ?? null,
			ariaLabel: document.activeElement?.getAttribute?.('aria-label') ?? null,
			ariaInvalid: document.activeElement?.getAttribute?.('aria-invalid') ?? null,
			ariaDescribedby: document.activeElement?.getAttribute?.('aria-describedby') ?? null
		})`);

	let obsidianResponses = 0;
	cdp.on('Network.responseReceived', (params) => {
		if (params.response?.url?.includes('?/obsidian_settings')) {
			obsidianResponses += 1;
		}
	});
	const waitForObsidianResponses = async (targetCount) => {
		const deadline = Date.now() + 10000;
		while (Date.now() < deadline) {
			if (obsidianResponses >= targetCount) return;
			await new Promise((r) => setTimeout(r, 50));
		}
		throw new Error(`Timed out waiting for ${targetCount} ?/obsidian_settings responses (got ${obsidianResponses})`);
	};

	const openAccordion = async (headingText) => {
		await cdp.evaluate(`(() => {
			const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
				b.textContent && b.textContent.includes(${JSON.stringify(headingText)})
			);
			trigger.focus();
		})()`);
		await cdp.pressEnter();
	};

	// =========================================================================
	// 1. /settings: makeEnhancer forms (tokens, worker params, add mailbox, sources)
	// =========================================================================
	await cdp.send('Page.navigate', { url: `${baseUrl}/settings` });
	await cdp.waitForCondition(`
		(() => {
			const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
				b.textContent && b.textContent.includes('Provider & Parameters')
			);
			const hydratedEl = document.querySelector('a[aria-label="root: Documents File Explorer"]');
			return !!trigger && !!hydratedEl && Object.getOwnPropertySymbols(hydratedEl).length > 0;
		})()
	`);

	// Expand Enrichment section
	await openAccordion('Provider & Parameters');
	await cdp.waitForCondition(`!!document.querySelector('form[action="?/worker_settings"] button[type="submit"]')`);

	// Enrichment worker parameters Save
	await cdp.evaluate(`document.querySelector('form[action="?/worker_settings"] button[type="submit"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('[role="status"]')?.textContent?.includes('settings saved.')`);
	const afterWorkerParams = await activeSummary();
	assert.notEqual(afterWorkerParams.tag, 'BODY', 'Worker parameters save must not drop focus to BODY');
	assert.equal(afterWorkerParams.tag, 'BUTTON');
	assert.equal(afterWorkerParams.text, 'save parameters');

	// Expand Email Ingestion section
	await openAccordion('Email Ingestion');
	await cdp.waitForCondition(`
		!!document.querySelector('button[aria-label="Save account Alpha Mail"]') &&
		Array.from(document.querySelectorAll('summary')).find((s) =>
			s.textContent && s.textContent.includes('Email Ingestion')
		)?.parentElement?.open === true
	`);

	// Add IMAP account (makeEnhancer('email-add'))
	await cdp.evaluate(`(() => {
		const addSummary = Array.from(document.querySelectorAll('summary')).find((s) =>
			s.textContent.includes('Add IMAP account')
		);
		addSummary.parentElement.open = true;
		const setVal = (id, val) => {
			const el = document.querySelector(id);
			el.value = val;
			el.dispatchEvent(new Event('input', { bubbles: true }));
		};
		setVal('#new-ename', 'Beta Mail');
		setVal('#new-ehost', 'imap.beta.example');
		setVal('#new-euser', 'beta@example.com');
		setVal('#new-epw', 'beta-secret');
		addSummary.parentElement.querySelector('button[type="submit"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('[role="status"]')?.textContent?.includes('Email account Beta Mail saved.')`);
	const afterAddMailbox = await activeSummary();
	assert.notEqual(afterAddMailbox.tag, 'BODY', 'Add IMAP mailbox must not drop focus to BODY');
	assert.equal(afterAddMailbox.tag, 'BUTTON');
	assert.equal(afterAddMailbox.text, 'add mailbox');

	// =========================================================================
	// 2. /settings: enhanceEmailAccount (failed save, in-place save, rename)
	// =========================================================================
	// Failed IMAP save (blocked internal host) -> focus returns to Save account Alpha Mail
	await cdp.evaluate(`(() => {
		const summary = Array.from(document.querySelectorAll('summary')).find((s) =>
			s.textContent.includes('Alpha Mail')
		);
		summary.parentElement.open = true;
		const hostInput = summary.parentElement.querySelector('input[name="host"]');
		hostInput.value = '127.0.0.1';
		hostInput.dispatchEvent(new Event('input', { bubbles: true }));
		document.querySelector('button[aria-label="Save account Alpha Mail"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('[role="status"]')?.textContent?.includes('IMAP host cannot target')`);
	const afterImapFailedSave = await activeSummary();
	assert.notEqual(afterImapFailedSave.tag, 'BODY', 'Failed IMAP save must not drop focus to BODY');
	assert.equal(afterImapFailedSave.tag, 'BUTTON');
	assert.equal(afterImapFailedSave.ariaLabel, 'Save account Alpha Mail');

	// In-place IMAP save -> focus returns to Save account Alpha Mail
	await cdp.evaluate(`(() => {
		const summary = Array.from(document.querySelectorAll('summary')).find((s) =>
			s.textContent.includes('Alpha Mail')
		);
		summary.parentElement.open = true;
		const hostInput = summary.parentElement.querySelector('input[name="host"]');
		hostInput.value = 'imap.alpha.example';
		hostInput.dispatchEvent(new Event('input', { bubbles: true }));
		document.querySelector('button[aria-label="Save account Alpha Mail"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('[role="status"]')?.textContent?.includes('Email account Alpha Mail saved.')`);
	const afterImapInPlaceSave = await activeSummary();
	assert.notEqual(afterImapInPlaceSave.tag, 'BODY', 'In-place IMAP save must not drop focus to BODY');
	assert.equal(afterImapInPlaceSave.tag, 'BUTTON');
	assert.equal(afterImapInPlaceSave.ariaLabel, 'Save account Alpha Mail');

	// Rename Beta Mail -> Delta Mail -> focus moves to renamed account <summary>
	await cdp.evaluate(`(() => {
		const summary = Array.from(document.querySelectorAll('summary')).find((s) =>
			s.textContent.includes('Beta Mail')
		);
		summary.parentElement.open = true;
		const nameInput = summary.parentElement.querySelector('input[name="name"]');
		nameInput.value = 'Delta Mail';
		nameInput.dispatchEvent(new Event('input', { bubbles: true }));
		document.querySelector('button[aria-label="Save account Beta Mail"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('summary')).some((s) => s.textContent.includes('Delta Mail')) &&
		!Array.from(document.querySelectorAll('summary')).some((s) => s.textContent.includes('Beta Mail'))
	`);
	const afterImapRename = await activeSummary();
	assert.notEqual(afterImapRename.tag, 'BODY', 'Renaming IMAP account must not drop focus to BODY');
	assert.equal(afterImapRename.tag, 'SUMMARY');
	assert.ok(afterImapRename.text.includes('Delta Mail'), `Expected Delta Mail summary, got: ${afterImapRename.text}`);

	// Expand File Ingestion section (GitHub token, Documents, Obsidian makeEnhancer forms)
	await openAccordion('File Ingestion');
	await cdp.waitForCondition(`!!document.querySelector('#gh-token') && !!document.querySelector('button[aria-label="Add docdir-0000"]')`);

	// GitHub token Save
	const ghSaveLabel = await cdp.evaluate(`(() => {
		const input = document.querySelector('#gh-token');
		input.value = 'ghp_test_focus_token';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		const form = input.closest('form');
		const saveBtn = form.querySelector('button[type="submit"]:not([name="secret_action"])');
		saveBtn.focus();
		return saveBtn.getAttribute('aria-label');
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('[role="status"]')?.textContent?.includes('github_token saved.')`);
	const afterGhSave = await activeSummary();
	assert.notEqual(afterGhSave.tag, 'BODY', 'GitHub token save must not drop focus to BODY');
	assert.equal(afterGhSave.tag, 'BUTTON');
	assert.equal(afterGhSave.ariaLabel, ghSaveLabel);

	// GitHub token Clear
	const ghClearLabel = await cdp.evaluate(`(() => {
		const form = document.querySelector('#gh-token').closest('form');
		const clearBtn = form.querySelector('button[name="secret_action"][value="delete"]');
		clearBtn.focus();
		return clearBtn.getAttribute('aria-label');
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('[role="status"]')?.textContent?.includes('github_token deleted.')`);
	const afterGhClear = await activeSummary();
	assert.notEqual(afterGhClear.tag, 'BODY', 'GitHub token clear must not drop focus to BODY');
	assert.equal(afterGhClear.tag, 'BUTTON');
	assert.equal(afterGhClear.ariaLabel, ghClearLabel);

	// Documents: add entry directory + add current directory
	await cdp.evaluate(`document.querySelector('button[aria-label="Add docdir-0000"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('button[aria-label="Remove docdir-0000"]')`);
	const afterAddDocDir = await activeSummary();
	assert.notEqual(afterAddDocDir.tag, 'BODY', 'Adding document directory must not drop focus to BODY');
	assert.equal(afterAddDocDir.tag, 'BUTTON');
	assert.equal(afterAddDocDir.ariaLabel, 'Add docdir-0000');

	await cdp.evaluate(`(() => {
		const btn = Array.from(document.querySelectorAll('form[action="?/document_source_add"] button[type="submit"]'))
			.find((b) => b.textContent.trim() === 'add current directory');
		btn.focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('[role="status"]')?.textContent?.includes('Document source . added.')`);
	const afterAddCurrentDir = await activeSummary();
	assert.notEqual(afterAddCurrentDir.tag, 'BODY', 'Add current directory must not drop focus to BODY');
	assert.equal(afterAddCurrentDir.tag, 'BUTTON');
	assert.equal(afterAddCurrentDir.text, 'add current directory');

	// Obsidian: select entry, use root vault, use current directory
	await cdp.evaluate(`document.querySelector('button[aria-label="Select vaultdir-0000"]').focus()`);
	await cdp.pressEnter();
	await waitForObsidianResponses(1);
	await cdp.waitForCondition(`document.querySelector('[role="status"]')?.textContent?.includes('Obsidian settings saved.')`);
	await new Promise((r) => setTimeout(r, 100));
	const afterSelectVault = await activeSummary();
	assert.notEqual(afterSelectVault.tag, 'BODY', 'Selecting Obsidian vault must not drop focus to BODY');
	assert.equal(afterSelectVault.tag, 'BUTTON');
	assert.equal(afterSelectVault.ariaLabel, 'Select vaultdir-0000');

	await cdp.evaluate(`(() => {
		const btn = Array.from(document.querySelectorAll('form[action="?/obsidian_settings"] button[type="submit"]'))
			.find((b) => b.textContent.trim() === 'use root vault');
		btn.focus();
	})()`);
	await cdp.pressEnter();
	await waitForObsidianResponses(2);
	await new Promise((r) => setTimeout(r, 100));
	const afterRootVault = await activeSummary();
	assert.notEqual(afterRootVault.tag, 'BODY', 'Use root vault must not drop focus to BODY');
	assert.equal(afterRootVault.tag, 'BUTTON');
	assert.equal(afterRootVault.text, 'use root vault');

	await cdp.evaluate(`(() => {
		const btn = Array.from(document.querySelectorAll('form[action="?/obsidian_settings"] button[type="submit"]'))
			.find((b) => b.textContent.trim() === 'use current directory');
		btn.focus();
	})()`);
	await cdp.pressEnter();
	await waitForObsidianResponses(3);
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('form[action="?/obsidian_settings"] button[type="submit"]'))
			.find((b) => b.textContent.trim() === 'use current directory')
			?.disabled === false
	`);
	await new Promise((r) => setTimeout(r, 100));
	const afterCurrentVault = await activeSummary();
	assert.notEqual(afterCurrentVault.tag, 'BODY', 'Use current directory for Obsidian must not drop focus to BODY');
	assert.equal(afterCurrentVault.tag, 'BUTTON');
	assert.equal(afterCurrentVault.text, 'use current directory');

	// =========================================================================
	// 3. /memories/[category]/[id]: enhanceSupersede failure + copyLink
	// =========================================================================
	await cdp.send('Page.navigate', { url: `${baseUrl}/memories/agent/mem-focus-1` });
	await cdp.waitForCondition(
		`document.readyState === 'complete' && !!document.querySelector('button[aria-controls="supersede-composer"]')`
	);
	await new Promise((r) => setTimeout(r, 300));

	// Open Supersede composer, clear content, submit via Enter -> focus moves to #supersede-content
	await cdp.evaluate(`document.querySelector('button[aria-controls="supersede-composer"]').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('#supersede-content')`);

	await cdp.evaluate(`(() => {
		const ta = document.querySelector('#supersede-content');
		ta.value = '';
		ta.dispatchEvent(new Event('input', { bubbles: true }));
		document.querySelector('#supersede-composer button[type="submit"]').focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`!!document.querySelector('#supersede-error')`);
	const afterSupersedeFail = await activeSummary();
	assert.notEqual(afterSupersedeFail.tag, 'BODY', 'Supersede validation failure must not drop focus to BODY');
	assert.equal(afterSupersedeFail.id, 'supersede-content');
	assert.equal(afterSupersedeFail.ariaInvalid, 'true');
	assert.equal(afterSupersedeFail.ariaDescribedby, 'supersede-error');

	// copyLink with delayed async navigator.clipboard.writeText -> focus stays on copy link button
	await cdp.evaluate(`(() => {
		Object.defineProperty(navigator, 'clipboard', {
			configurable: true,
			value: {
				writeText: () => new Promise((resolve) => setTimeout(resolve, 60))
			}
		});
		const copyBtn = Array.from(document.querySelectorAll('button')).find((b) =>
			b.getAttribute('aria-describedby') === 'copy-status'
		);
		copyBtn.focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('#copy-status')?.textContent?.includes('Link copied to clipboard.')`);
	const afterAsyncCopy = await activeSummary();
	assert.notEqual(afterAsyncCopy.tag, 'BODY', 'Delayed async copy link must not drop focus to BODY');
	assert.equal(afterAsyncCopy.tag, 'BUTTON');
	assert.equal(afterAsyncCopy.text, 'copy link');

	// copyLink with non-HTTPS <textarea> fallback (navigator.clipboard unavailable) -> focus stays on copy link button
	await cdp.evaluate(`(() => {
		Object.defineProperty(navigator, 'clipboard', {
			configurable: true,
			value: undefined
		});
		document.execCommand = (cmd) => cmd === 'copy';
		const copyBtn = Array.from(document.querySelectorAll('button')).find((b) =>
			b.getAttribute('aria-describedby') === 'copy-status'
		);
		copyBtn.focus();
	})()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`document.querySelector('#copy-status')?.textContent?.includes('Link copied to clipboard.')`);
	const afterFallbackCopy = await activeSummary();
	assert.notEqual(afterFallbackCopy.tag, 'BODY', 'Fallback textarea copy link must not drop focus to BODY');
	assert.equal(afterFallbackCopy.tag, 'BUTTON');
	assert.equal(afterFallbackCopy.text, 'copy link');
});

test('Enrichment provider controls and records project filter Clear restore keyboard focus without dropping to document.body', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-enrichment-filter-focus-'));
	const dataDir = path.join(tempRoot, 'data');
	const settingsDir = path.join(dataDir, 'settings');
	const statusDir = path.join(dataDir, 'status');
	const ingestDir = path.join(tempRoot, 'ingest');
	const obsidianDir = path.join(tempRoot, 'obsidian');
	const chromeProfile = path.join(tempRoot, 'chrome-profile');

	await mkdir(settingsDir, { recursive: true });
	await mkdir(statusDir, { recursive: true });
	await mkdir(ingestDir, { recursive: true });
	await mkdir(obsidianDir, { recursive: true });
	await mkdir(chromeProfile, { recursive: true });

	const connectionPath = path.join(settingsDir, 'enrichment-provider.json');
	const requestPath = path.join(settingsDir, 'enrichment-request.json');
	const statusPath = path.join(statusDir, 'enrichment-connection.json');

	const signedInModels = [{ id: 'gpt-5-mini', name: 'GPT-5 mini', default: true, effort: 'low' }];
	const writeConnectionStatus = (status) =>
		writeFile(statusPath, JSON.stringify(status), 'utf-8');

	await writeFile(
		connectionPath,
		JSON.stringify({
			type: 'chatgpt',
			model: 'gpt-5-mini',
			model_name: 'GPT-5 mini',
			effort: 'low'
		}),
		'utf-8'
	);
	await writeConnectionStatus({
		request_id: null,
		busy: false,
		chatgpt: {
			state: 'signed_in',
			plan: 'Plus',
			models: signedInModels
		},
		test: null
	});

	const waitForWorkerRequest = async (expectedAction, previousId = null) => {
		const deadline = Date.now() + 10000;
		while (Date.now() < deadline) {
			try {
				const raw = await readFile(requestPath, 'utf-8');
				const parsed = JSON.parse(raw);
				if (parsed?.action === expectedAction && parsed?.id && parsed.id !== previousId) {
					return parsed;
				}
			} catch {
				// Request file not written yet.
			}
			await new Promise((r) => setTimeout(r, 50));
		}
		throw new Error(`Timed out waiting for worker request action=${expectedAction}`);
	};

	const gatewayPort = await getFreePort();
	const gatewayServer = await startFakeGateway(gatewayPort);
	const port = await getFreePort();
	const debugPort = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const password = 'enrichment-filter-focus-password';
	const authHeader = 'Basic ' + Buffer.from(`memory:${password}`).toString('base64');

	const serverProc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: password,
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
	t.after(async () => {
		cdp?.close();
		for (const proc of [chromeProc, serverProc]) {
			if (proc.exitCode === null) {
				proc.kill('SIGTERM');
				await new Promise((resolve) => proc.once('exit', resolve));
			}
		}
		await new Promise((resolve) => gatewayServer.close(resolve));
		await rm(tempRoot, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
	});

	await waitForServer(`${baseUrl}/settings`, serverProc);
	cdp = createCdpClient(await waitForDevToolsWebSocket(debugPort, chromeProc));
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

	const activeSummary = () =>
		cdp.evaluate(`({
			tag: document.activeElement?.tagName ?? null,
			id: document.activeElement?.id ?? null,
			text: document.activeElement?.textContent?.trim() ?? null,
			disabled: Boolean(document.activeElement?.disabled)
		})`);

	// =========================================================================
	// 1. /: Records project filter Clear button (Enter and Space)
	// =========================================================================
	for (const activation of ['Enter', 'Space']) {
		await cdp.send('Page.navigate', { url: `${baseUrl}/?project=memory-hub#records` });
		await cdp.waitForCondition(`
			(() => {
				const clearBtn = Array.from(document.querySelectorAll('#records form button[type="button"]')).find(
					(b) => b.textContent?.trim() === 'Clear'
				);
				return !!clearBtn && Object.getOwnPropertySymbols(clearBtn).length > 0;
			})()
		`);
		await cdp.evaluate(`
			(() => {
				const clearBtn = Array.from(document.querySelectorAll('#records form button[type="button"]')).find(
					(b) => b.textContent?.trim() === 'Clear'
				);
				clearBtn.focus();
			})()
		`);
		if (activation === 'Enter') {
			await cdp.pressEnter();
		} else {
			await cdp.pressSpace();
		}
		await cdp.waitForCondition(`
			!Array.from(document.querySelectorAll('#records form button[type="button"]')).some(
				(b) => b.textContent?.trim() === 'Clear'
			) && !window.location.search.includes('project=')
		`);
		await new Promise((r) => setTimeout(r, 150));
		const afterClear = await activeSummary();
		assert.notEqual(
			afterClear.tag,
			'BODY',
			`Records project filter Clear via ${activation} must not drop focus to BODY`
		);
		assert.equal(afterClear.tag, 'INPUT');
		assert.equal(afterClear.id, 'records-project');
	}

	// =========================================================================
	// 2. /settings: EnrichmentProvider.svelte (Save and test, Sign out, Sign in)
	// =========================================================================
	await cdp.send('Page.navigate', { url: `${baseUrl}/settings` });
	await cdp.waitForCondition(`
		(() => {
			const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
				b.textContent && b.textContent.includes('Provider & Parameters')
			);
			const hydratedEl = document.querySelector('a[aria-label="root: Documents File Explorer"]');
			return !!trigger && !!hydratedEl && Object.getOwnPropertySymbols(hydratedEl).length > 0;
		})()
	`);
	await cdp.evaluate(`
		(() => {
			const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
				b.textContent && b.textContent.includes('Provider & Parameters')
			);
			trigger.focus();
		})()
	`);
	await cdp.pressEnter();
	await cdp.waitForCondition(
		`!!document.querySelector('form[action="?/enrichment_provider"] button') && !!document.querySelector('form[action="?/chatgpt_account"] button')`
	);

	// 2a. Save and test validation error via Enter -> focus returns to Save and test
	await writeConnectionStatus({
		request_id: null,
		busy: false,
		chatgpt: {
			state: 'signed_in',
			plan: 'Plus',
			models: []
		},
		test: null
	});
	await cdp.evaluate(`document.querySelector('form[action="?/enrichment_provider"] button').focus()`);
	await cdp.pressEnter();
	await cdp.waitForCondition(`
		document.querySelector('[role="alert"]')?.textContent?.includes('Choose a model from the list.') &&
		document.querySelector('form[action="?/enrichment_provider"] button')?.disabled === false
	`);
	const afterSaveValidationError = await activeSummary();
	assert.notEqual(
		afterSaveValidationError.tag,
		'BODY',
		'Save and test validation error must not drop focus to BODY'
	);
	assert.equal(afterSaveValidationError.tag, 'BUTTON');
	assert.equal(afterSaveValidationError.text, 'Save and test');

	// 2b. Save and test polling completion via Space -> focus returns to Save and test
	await writeConnectionStatus({
		request_id: null,
		busy: false,
		chatgpt: {
			state: 'signed_in',
			plan: 'Plus',
			models: signedInModels
		},
		test: null
	});
	await cdp.evaluate(`document.querySelector('form[action="?/enrichment_provider"] button').focus()`);
	await cdp.pressSpace();
	const testReq1 = await waitForWorkerRequest('test');
	await writeConnectionStatus({
		request_id: testReq1.id,
		busy: false,
		chatgpt: {
			state: 'signed_in',
			plan: 'Plus',
			models: signedInModels
		},
		test: { ok: true, message: 'Connected', at: Date.now() }
	});
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('[role="status"]')).some((el) =>
			el.textContent?.includes('Test passed. Connected.')
		) && document.querySelector('form[action="?/enrichment_provider"] button')?.disabled === false
	`);
	const afterSavePoll = await activeSummary();
	assert.notEqual(afterSavePoll.tag, 'BODY', 'Save and test polling completion must not drop focus to BODY');
	assert.equal(afterSavePoll.tag, 'BUTTON');
	assert.equal(afterSavePoll.text, 'Save and test');

	// 2c. Save and test polling completion while user moved focus away -> focus stays untouched
	await cdp.evaluate(`document.querySelector('form[action="?/enrichment_provider"] button').focus()`);
	await cdp.pressEnter();
	const testReq2 = await waitForWorkerRequest('test', testReq1.id);
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('[role="status"]')).some((el) =>
			el.textContent?.includes('Testing…')
		)
	`);
	await cdp.evaluate(`document.querySelector('#chatgpt-model').focus()`);
	const duringMovedFocus = await activeSummary();
	assert.equal(duringMovedFocus.id, 'chatgpt-model');
	await writeConnectionStatus({
		request_id: testReq2.id,
		busy: false,
		chatgpt: {
			state: 'signed_in',
			plan: 'Plus',
			models: signedInModels
		},
		test: { ok: true, message: 'Second pass', at: Date.now() }
	});
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('[role="status"]')).some((el) =>
			el.textContent?.includes('Test passed. Second pass.')
		) && document.querySelector('form[action="?/enrichment_provider"] button')?.disabled === false
	`);
	const afterMovedFocus = await activeSummary();
	assert.equal(afterMovedFocus.tag, 'SELECT');
	assert.equal(afterMovedFocus.id, 'chatgpt-model');

	// 2d. Sign out via Enter -> swaps to Sign in with ChatGPT and moves focus to replacement button
	await cdp.evaluate(`document.querySelector('form[action="?/chatgpt_account"] button[value="logout"]').focus()`);
	await cdp.pressEnter();
	const logoutReq = await waitForWorkerRequest('logout', testReq2.id);
	await writeConnectionStatus({
		request_id: logoutReq.id,
		busy: false,
		chatgpt: {
			state: 'signed_out'
		},
		test: null
	});
	await cdp.waitForCondition(`
		(() => {
			const btn = document.querySelector('form[action="?/chatgpt_account"] button[value="login"]');
			return !!btn && !btn.disabled && btn.textContent?.trim() === 'Sign in with ChatGPT';
		})()
	`);
	const afterSignOut = await activeSummary();
	assert.notEqual(afterSignOut.tag, 'BODY', 'Sign out must not drop focus to BODY');
	assert.equal(afterSignOut.tag, 'BUTTON');
	assert.equal(afterSignOut.text, 'Sign in with ChatGPT');

	// 2e. Sign in with ChatGPT via Space -> transitions to pending (Get a new code) and restores focus
	await cdp.evaluate(`document.querySelector('form[action="?/chatgpt_account"] button[value="login"]').focus()`);
	await cdp.pressSpace();
	const loginReq = await waitForWorkerRequest('login', logoutReq.id);
	await writeConnectionStatus({
		request_id: loginReq.id,
		busy: false,
		chatgpt: {
			state: 'pending',
			url: 'https://auth.openai.com/codex/device',
			code: 'ABCD-1234'
		},
		test: null
	});
	await cdp.waitForCondition(`
		(() => {
			const btn = document.querySelector('form[action="?/chatgpt_account"] button[value="login"]');
			return !!btn && !btn.disabled && btn.textContent?.trim() === 'Get a new code';
		})()
	`);
	const afterSignInPending = await activeSummary();
	assert.notEqual(afterSignInPending.tag, 'BODY', 'Sign in with ChatGPT must not drop focus to BODY');
	assert.equal(afterSignInPending.tag, 'BUTTON');
	assert.equal(afterSignInPending.text, 'Get a new code');

	// 2f. Background poll transitioning pending -> signed_in swaps to Sign out and restores focus
	await writeConnectionStatus({
		request_id: loginReq.id,
		busy: false,
		chatgpt: {
			state: 'signed_in',
			plan: 'Plus',
			models: signedInModels
		},
		test: null
	});
	await cdp.waitForCondition(`
		(() => {
			const btn = document.querySelector('form[action="?/chatgpt_account"] button[value="logout"]');
			return !!btn && !btn.disabled && btn.textContent?.trim() === 'Sign out';
		})()
	`);
	const afterPendingToSignedIn = await activeSummary();
	assert.notEqual(
		afterPendingToSignedIn.tag,
		'BODY',
		'Transitioning from pending to signed_in must not drop focus to BODY'
	);
	assert.equal(afterPendingToSignedIn.tag, 'BUTTON');
	assert.equal(afterPendingToSignedIn.text, 'Sign out');

	// 2g. API key catalog load errors: Try again via Enter and Space restores focus to #api-provider / #api-model
	await cdp.send('Fetch.enable', {
		patterns: [{ urlPattern: '*/settings/enrichment*' }]
	});

	const queuedResponses = [];
	let pendingPausedRequest = null;
	let waitForPausedResolve = null;

	const waitForPausedCatalogRequest = () => {
		if (pendingPausedRequest) {
			const req = pendingPausedRequest;
			pendingPausedRequest = null;
			return Promise.resolve(req);
		}
		return new Promise((resolve) => {
			waitForPausedResolve = resolve;
		});
	};

	const fulfillCatalogRequest = async (requestId, statusCode, payload) => {
		await cdp.send('Fetch.fulfillRequest', {
			requestId,
			responseCode: statusCode,
			responseHeaders: [{ name: 'content-type', value: 'application/json' }],
			body: Buffer.from(JSON.stringify(payload)).toString('base64')
		});
	};

	cdp.on('Fetch.requestPaused', async (params) => {
		const url = new URL(params.request.url);
		if (url.searchParams.has('status')) {
			await cdp.send('Fetch.continueRequest', { requestId: params.requestId });
			return;
		}
		const next = queuedResponses.shift();
		if (next && !next.hold) {
			await fulfillCatalogRequest(params.requestId, next.statusCode, next.payload);
			return;
		}
		const paused = { requestId: params.requestId, url: `${url.pathname}${url.search}`, next };
		if (waitForPausedResolve) {
			const resolve = waitForPausedResolve;
			waitForPausedResolve = null;
			resolve(paused);
		} else {
			pendingPausedRequest = paused;
		}
	});

	// Switch to API key radio; initial provider list fetch fails with HTTP 500.
	queuedResponses.push({
		statusCode: 500,
		payload: { message: 'Could not load providers.' }
	});
	await cdp.evaluate(`
		(() => {
			const radio = document.querySelector('input[name="provider-type"][value="api_key"]');
			radio.click();
		})()
	`);
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('[role="alert"] button')).some(
			(btn) => btn.textContent?.trim() === 'Try again'
		)
	`);

	// Retry provider catalog via Enter -> focus moves to #api-provider during loading and stays after repeated 500.
	queuedResponses.push({
		hold: true,
		statusCode: 500,
		payload: { message: 'Provider catalog still unavailable.' }
	});
	await cdp.evaluate(`
		(() => {
			const btn = Array.from(document.querySelectorAll('[role="alert"] button')).find(
				(b) => b.textContent?.trim() === 'Try again'
			);
			btn.focus();
		})()
	`);
	const pausedProviderRetry1Promise = waitForPausedCatalogRequest();
	await cdp.pressEnter();
	const pausedProviderRetry1 = await pausedProviderRetry1Promise;
	await cdp.waitForCondition(`
		!Array.from(document.querySelectorAll('[role="alert"] button')).some(
			(btn) => btn.textContent?.trim() === 'Try again'
		)
	`);
	const duringProviderRetryEnter = await activeSummary();
	assert.notEqual(
		duringProviderRetryEnter.tag,
		'BODY',
		'Provider Try again via Enter must not drop focus to BODY during loading'
	);
	assert.equal(duringProviderRetryEnter.tag, 'SELECT');
	assert.equal(duringProviderRetryEnter.id, 'api-provider');

	await fulfillCatalogRequest(
		pausedProviderRetry1.requestId,
		pausedProviderRetry1.next.statusCode,
		pausedProviderRetry1.next.payload
	);
	await cdp.waitForCondition(`
		document.querySelector('[role="alert"]')?.textContent?.includes('Provider catalog still unavailable.')
	`);
	const afterProviderRepeatedError = await activeSummary();
	assert.notEqual(
		afterProviderRepeatedError.tag,
		'BODY',
		'Provider Try again via Enter must not drop focus to BODY after repeated error'
	);
	assert.equal(afterProviderRepeatedError.tag, 'SELECT');
	assert.equal(afterProviderRepeatedError.id, 'api-provider');

	// Retry provider catalog via Space -> focus moves to #api-provider during loading and stays after 200 recovery.
	queuedResponses.push({
		hold: true,
		statusCode: 200,
		payload: [
			{ id: 'anthropic', name: 'Anthropic' },
			{ id: 'openai', name: 'OpenAI' }
		]
	});
	await cdp.evaluate(`
		(() => {
			const btn = Array.from(document.querySelectorAll('[role="alert"] button')).find(
				(b) => b.textContent?.trim() === 'Try again'
			);
			btn.focus();
		})()
	`);
	const pausedProviderRetry2Promise = waitForPausedCatalogRequest();
	await cdp.pressSpace();
	const pausedProviderRetry2 = await pausedProviderRetry2Promise;
	await cdp.waitForCondition(`
		!Array.from(document.querySelectorAll('[role="alert"] button')).some(
			(btn) => btn.textContent?.trim() === 'Try again'
		)
	`);
	const duringProviderRetrySpace = await activeSummary();
	assert.notEqual(
		duringProviderRetrySpace.tag,
		'BODY',
		'Provider Try again via Space must not drop focus to BODY during loading'
	);
	assert.equal(duringProviderRetrySpace.tag, 'SELECT');
	assert.equal(duringProviderRetrySpace.id, 'api-provider');

	await fulfillCatalogRequest(
		pausedProviderRetry2.requestId,
		pausedProviderRetry2.next.statusCode,
		pausedProviderRetry2.next.payload
	);
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('#api-provider option')).some((opt) => opt.value === 'openai')
	`);
	const afterProviderRecovery = await activeSummary();
	assert.notEqual(
		afterProviderRecovery.tag,
		'BODY',
		'Provider Try again via Space must not drop focus to BODY after recovery'
	);
	assert.equal(afterProviderRecovery.tag, 'SELECT');
	assert.equal(afterProviderRecovery.id, 'api-provider');

	// Select a provider; initial model list fetch fails with HTTP 500.
	queuedResponses.push({
		statusCode: 500,
		payload: { message: 'Could not load models.' }
	});
	await cdp.evaluate(`
		(() => {
			const select = document.querySelector('#api-provider');
			select.value = 'openai';
			select.dispatchEvent(new Event('change', { bubbles: true }));
		})()
	`);
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('[role="alert"] button')).some(
			(btn) => btn.textContent?.trim() === 'Try again'
		)
	`);

	// Retry model catalog via Enter -> focus moves to #api-model during loading and stays after repeated 500.
	queuedResponses.push({
		hold: true,
		statusCode: 500,
		payload: { message: 'Model catalog still unavailable.' }
	});
	await cdp.evaluate(`
		(() => {
			const btn = Array.from(document.querySelectorAll('[role="alert"] button')).find(
				(b) => b.textContent?.trim() === 'Try again'
			);
			btn.focus();
		})()
	`);
	const pausedModelRetry1Promise = waitForPausedCatalogRequest();
	await cdp.pressEnter();
	const pausedModelRetry1 = await pausedModelRetry1Promise;
	await cdp.waitForCondition(`
		!Array.from(document.querySelectorAll('[role="alert"] button')).some(
			(btn) => btn.textContent?.trim() === 'Try again'
		)
	`);
	const duringModelRetryEnter = await activeSummary();
	assert.notEqual(
		duringModelRetryEnter.tag,
		'BODY',
		'Model Try again via Enter must not drop focus to BODY during loading'
	);
	assert.equal(duringModelRetryEnter.tag, 'INPUT');
	assert.equal(duringModelRetryEnter.id, 'api-model');

	await fulfillCatalogRequest(
		pausedModelRetry1.requestId,
		pausedModelRetry1.next.statusCode,
		pausedModelRetry1.next.payload
	);
	await cdp.waitForCondition(`
		document.querySelector('[role="alert"]')?.textContent?.includes('Model catalog still unavailable.')
	`);
	const afterModelRepeatedError = await activeSummary();
	assert.notEqual(
		afterModelRepeatedError.tag,
		'BODY',
		'Model Try again via Enter must not drop focus to BODY after repeated error'
	);
	assert.equal(afterModelRepeatedError.tag, 'INPUT');
	assert.equal(afterModelRepeatedError.id, 'api-model');

	// Retry model catalog via Space -> focus moves to #api-model during loading and stays after 200 recovery.
	queuedResponses.push({
		hold: true,
		statusCode: 200,
		payload: [
			{ id: 'gpt-4o-mini', name: 'GPT-4o mini', input_cost: 0.15, output_cost: 0.6 }
		]
	});
	await cdp.evaluate(`
		(() => {
			const btn = Array.from(document.querySelectorAll('[role="alert"] button')).find(
				(b) => b.textContent?.trim() === 'Try again'
			);
			btn.focus();
		})()
	`);
	const pausedModelRetry2Promise = waitForPausedCatalogRequest();
	await cdp.pressSpace();
	const pausedModelRetry2 = await pausedModelRetry2Promise;
	await cdp.waitForCondition(`
		!Array.from(document.querySelectorAll('[role="alert"] button')).some(
			(btn) => btn.textContent?.trim() === 'Try again'
		)
	`);
	const duringModelRetrySpace = await activeSummary();
	assert.notEqual(
		duringModelRetrySpace.tag,
		'BODY',
		'Model Try again via Space must not drop focus to BODY during loading'
	);
	assert.equal(duringModelRetrySpace.tag, 'INPUT');
	assert.equal(duringModelRetrySpace.id, 'api-model');

	await fulfillCatalogRequest(
		pausedModelRetry2.requestId,
		pausedModelRetry2.next.statusCode,
		pausedModelRetry2.next.payload
	);
	await cdp.waitForCondition(`
		Array.from(document.querySelectorAll('#api-models option')).some((opt) => opt.value === 'gpt-4o-mini')
	`);
	const afterModelRecovery = await activeSummary();
	assert.notEqual(
		afterModelRecovery.tag,
		'BODY',
		'Model Try again via Space must not drop focus to BODY after recovery'
	);
	assert.equal(afterModelRecovery.tag, 'INPUT');
	assert.equal(afterModelRecovery.id, 'api-model');

	await cdp.send('Fetch.disable');
});

