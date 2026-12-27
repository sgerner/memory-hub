import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { access, mkdir, mkdtemp, rm, symlink } from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const PASSWORD = 'browse-test-password-123';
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
		if (proc.exitCode !== null) {
			throw new Error(`Dashboard server exited early with code ${proc.exitCode}`);
		}
		try {
			const res = await fetch(`${baseUrl}/settings`, { headers });
			if (res.ok || res.status === 401) return;
		} catch {
			// Server still starting up.
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server to start');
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

test('GET /settings lazy-loads directory browsers, deep links SSR-load bounded pages, and /settings/browse enforces auth, headers, and pagination', async () => {
	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-settings-browse-test-'));
	const dataDir = path.join(tempRoot, 'data');
	const ingestDir = path.join(tempRoot, 'ingest');
	const obsidianDir = path.join(tempRoot, 'obsidian');
	const outsideDir = path.join(tempRoot, 'outside');

	await mkdir(dataDir, { recursive: true });
	await mkdir(outsideDir, { recursive: true });
	await createNumberedDirs(ingestDir, 'docdir', 250);
	await mkdir(path.join(ingestDir, 'docdir-0000', 'nested-child', 'deep-leaf'), { recursive: true });
	await createNumberedDirs(obsidianDir, 'vaultdir', 250);
	await mkdir(path.join(obsidianDir, 'vaultdir-0000', 'vault-nested'), { recursive: true });
	await symlink(outsideDir, path.join(ingestDir, 'escape-link'));

	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const proc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_INGEST_DIR: ingestDir,
			MEMORY_OBSIDIAN_DIR: obsidianDir,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc, { authorization: authHeader });

		// 1. Unauthenticated /settings/browse must be rejected with 401 and no-store security headers.
		const unauthBrowse = await fetch(`${baseUrl}/settings/browse?root=documents`);
		assert.equal(unauthBrowse.status, 401, `Expected 401 for unauthenticated /settings/browse; stderr=${stderr}`);
		assert.equal(unauthBrowse.headers.get('x-frame-options'), 'DENY');
		assert.equal(unauthBrowse.headers.get('x-content-type-options'), 'nosniff');
		assert.equal(unauthBrowse.headers.get('referrer-policy'), 'no-referrer');
		assert.equal(unauthBrowse.headers.get('cache-control'), 'private, no-store');
		await unauthBrowse.text();

		// 2. Initial GET /settings and /settings/__data.json without query params do not scan or serialize directory entries.
		const initialHtmlRes = await fetch(`${baseUrl}/settings`, { headers: { authorization: authHeader } });
		assert.equal(initialHtmlRes.status, 200, `GET /settings failed; stderr=${stderr}`);
		const initialHtml = await initialHtmlRes.text();
		assert.ok(!initialHtml.includes('docdir-0000'), 'Initial /settings HTML must not include directory entries');
		assert.ok(!initialHtml.includes('vaultdir-0000'), 'Initial /settings HTML must not include vault entries');

		const initialDataRes = await fetch(`${baseUrl}/settings/__data.json`, {
			headers: { authorization: authHeader }
		});
		assert.equal(initialDataRes.status, 200);
		const initialDataText = await initialDataRes.text();
		assert.ok(!initialDataText.includes('docdir-0000'), 'Initial __data.json must not serialize document entries');
		assert.ok(!initialDataText.includes('vaultdir-0000'), 'Initial __data.json must not serialize obsidian entries');

		// 3. Unrelated form save (secret) followed by reload does not trigger directory scans.
		const secretRes = await fetch(`${baseUrl}/settings?/secret`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({ key: 'llm_api_key', value: 'sk-test-token' }).toString()
		});
		assert.equal(secretRes.status, 200, `POST /settings?/secret failed; stderr=${stderr}`);
		await secretRes.text();

		const afterSaveDataRes = await fetch(`${baseUrl}/settings/__data.json`, {
			headers: { authorization: authHeader }
		});
		assert.equal(afterSaveDataRes.status, 200);
		const afterSaveDataText = await afterSaveDataRes.text();
		assert.ok(!afterSaveDataText.includes('docdir-0000'), 'Reload after unrelated save must not serialize directory entries');
		assert.ok(!afterSaveDataText.includes('vaultdir-0000'), 'Reload after unrelated save must not serialize vault entries');

		// 4. Deep link GET /settings?docs_path=docdir-0000 loads Documents during SSR and expands File Ingestion.
		const deepLinkRes = await fetch(`${baseUrl}/settings?docs_path=docdir-0000`, {
			headers: { authorization: authHeader }
		});
		assert.equal(deepLinkRes.status, 200);
		const deepLinkHtml = await deepLinkRes.text();
		assert.ok(deepLinkHtml.includes('nested-child'), 'Deep link SSR should include nested child directory');
		assert.ok(!deepLinkHtml.includes('vaultdir-0000'), 'Deep link for docs_path only should not scan obsidian root');

		// 4b. Deep link with both roots and unrelated query param preserves all params in rendered browse links.
		const bothRootsRes = await fetch(
			`${baseUrl}/settings?tab=files&docs_path=docdir-0000&obsidian_path=vaultdir-0000`,
			{ headers: { authorization: authHeader } }
		);
		assert.equal(bothRootsRes.status, 200);
		const bothRootsHtml = await bothRootsRes.text();
		assert.ok(bothRootsHtml.includes('nested-child'), 'Combined deep link should include document child');
		assert.ok(bothRootsHtml.includes('vault-nested'), 'Combined deep link should include obsidian child');
		assert.match(
			bothRootsHtml,
			/href="\/settings\?tab=files&amp;docs_path=docdir-0000%2Fnested-child&amp;obsidian_path=vaultdir-0000"/,
			'File Explorer browse link must preserve unrelated query params and obsidian_path'
		);
		assert.match(
			bothRootsHtml,
			/href="\/settings\?tab=files&amp;docs_path=docdir-0000&amp;obsidian_path=vaultdir-0000%2Fvault-nested"/,
			'Vault Explorer browse link must preserve unrelated query params and docs_path'
		);

		// 5. /settings/browse returns bounded pages with security headers and clamps limit to 200.
		const page1Res = await fetch(`${baseUrl}/settings/browse?root=documents&path=&offset=0&limit=50`, {
			headers: { authorization: authHeader }
		});
		assert.equal(page1Res.status, 200);
		assert.equal(page1Res.headers.get('cache-control'), 'private, no-store');
		assert.equal(page1Res.headers.get('x-frame-options'), 'DENY');
		assert.equal(page1Res.headers.get('x-content-type-options'), 'nosniff');
		assert.equal(page1Res.headers.get('referrer-policy'), 'no-referrer');
		const page1 = await page1Res.json();
		assert.equal(page1.loaded, true);
		assert.equal(page1.error, null);
		assert.equal(page1.totalCount, 250);
		assert.equal(page1.offset, 0);
		assert.equal(page1.limit, 50);
		assert.equal(page1.entries.length, 50);
		assert.equal(page1.hasMore, true);
		assert.equal(page1.entries[0].name, 'docdir-0000');
		assert.equal(page1.entries[0].href, '/settings?docs_path=docdir-0000');

		// Limit above 200 must be clamped to 200.
		const clampedRes = await fetch(`${baseUrl}/settings/browse?root=obsidian&path=&offset=0&limit=999`, {
			headers: { authorization: authHeader }
		});
		assert.equal(clampedRes.status, 200);
		const clamped = await clampedRes.json();
		assert.equal(clamped.limit, 200);
		assert.equal(clamped.entries.length, 200);
		assert.equal(clamped.totalCount, 250);
		assert.equal(clamped.hasMore, true);

		// Second page returns remaining 50 entries with hasMore: false.
		const page2Res = await fetch(`${baseUrl}/settings/browse?root=obsidian&path=&offset=200&limit=100`, {
			headers: { authorization: authHeader }
		});
		assert.equal(page2Res.status, 200);
		const page2 = await page2Res.json();
		assert.equal(page2.entries.length, 50);
		assert.equal(page2.offset, 200);
		assert.equal(page2.hasMore, false);
		assert.equal(page2.entries[0].name, 'vaultdir-0200');

		// 6. Invalid root returns 400.
		const badRootRes = await fetch(`${baseUrl}/settings/browse?root=invalid`, {
			headers: { authorization: authHeader }
		});
		assert.equal(badRootRes.status, 400);
		await badRootRes.text();

		// 7. Traversal and symlink containment are preserved.
		const escapeRes = await fetch(`${baseUrl}/settings/browse?root=documents&path=escape-link`, {
			headers: { authorization: authHeader }
		});
		assert.equal(escapeRes.status, 200);
		const escapeBody = await escapeRes.json();
		assert.equal(escapeBody.error, 'Path must stay inside the mounted source root.');
		assert.deepEqual(escapeBody.entries, []);
	} finally {
		if (proc.exitCode === null) {
			proc.kill('SIGTERM');
			await new Promise((resolve) => proc.once('exit', resolve));
		}
		await rm(tempRoot, { recursive: true, force: true });
	}
});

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
		close() {
			ws.close();
		}
	};
}

test('Settings lazy directory browsers synchronize docs_path/obsidian_path with history, refresh, Back/Forward, and modifier clicks', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-settings-nav-test-'));
	const dataDir = path.join(tempRoot, 'data');
	const ingestDir = path.join(tempRoot, 'ingest');
	const obsidianDir = path.join(tempRoot, 'obsidian');
	const chromeProfile = path.join(tempRoot, 'chrome-profile');

	await mkdir(dataDir, { recursive: true });
	await mkdir(chromeProfile, { recursive: true });
	await createNumberedDirs(ingestDir, 'docdir', 120);
	await mkdir(path.join(ingestDir, 'docdir-0000', 'nested-child', 'deep-leaf'), { recursive: true });
	await createNumberedDirs(obsidianDir, 'vaultdir', 120);
	await mkdir(path.join(obsidianDir, 'vaultdir-0000', 'vault-nested'), { recursive: true });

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
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_INGEST_DIR: ingestDir,
			MEMORY_OBSIDIAN_DIR: obsidianDir,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD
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
		await waitForServer(baseUrl, serverProc, { authorization: authHeader });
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

		// 1. Initial load with unrelated query param is lazy (zero /settings/browse calls).
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?tab=files` });
		await cdp.waitForCondition(`document.readyState === 'complete' && !!document.querySelector('h1')`);
		await new Promise((r) => setTimeout(r, 200));
		assert.equal(browseRequests.length, 0, 'Initial /settings load must not call /settings/browse');

		// 2. Expand File Ingestion accordion -> loads both browsers in parallel (bounded to 100 entries).
		await cdp.waitForCondition(`
			(() => {
				const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
					b.textContent && b.textContent.includes('File Ingestion')
				);
				const hydratedEl = document.querySelector('a[aria-label="root: Documents File Explorer"]');
				return !!trigger && !!hydratedEl && Object.getOwnPropertySymbols(hydratedEl).length > 0;
			})()
		`);
		const triggerCenter = await cdp.evaluate(`
			(() => {
				const trigger = Array.from(document.querySelectorAll('summary')).find((b) =>
					b.textContent && b.textContent.includes('File Ingestion')
				);
				trigger.scrollIntoView({ block: 'center' });
				const rect = trigger.getBoundingClientRect();
				return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
			})()
		`);
		await cdp.send('Input.dispatchMouseEvent', {
			type: 'mousePressed',
			x: triggerCenter.x,
			y: triggerCenter.y,
			button: 'left',
			clickCount: 1
		});
		await cdp.send('Input.dispatchMouseEvent', {
			type: 'mouseReleased',
			x: triggerCenter.x,
			y: triggerCenter.y,
			button: 'left',
			clickCount: 1
		});
		await cdp.waitForCondition(
			`!!document.querySelector('a[aria-label="Browse docdir-0000"]') && !!document.querySelector('a[aria-label="Browse vaultdir-0000"]')`
		);
		assert.equal(browseRequests.length, 2, 'Expanding File Ingestion should fetch documents and obsidian in parallel');

		const initialCounts = await cdp.evaluate(`({
			docsLink: document.querySelector('a[aria-label="Browse docdir-0000"]').getAttribute('href'),
			obsidianLink: document.querySelector('a[aria-label="Browse vaultdir-0000"]').getAttribute('href'),
			docsRange: document.body.innerText.includes('Showing 1–100 of 120')
		})`);
		assert.equal(initialCounts.docsLink, '/settings?tab=files&docs_path=docdir-0000');
		assert.equal(initialCounts.obsidianLink, '/settings?tab=files&obsidian_path=vaultdir-0000');
		assert.equal(initialCounts.docsRange, true, 'Lazy load must remain bounded to 100 entries');

		// 3. Modifier-click is not intercepted (defaultPrevented stays false).
		const ctrlClickDefaultPrevented = await cdp.evaluate(`
			(() => {
				const link = document.querySelector('a[aria-label="Browse docdir-0000"]');
				const ev = new MouseEvent('click', { bubbles: true, cancelable: true, ctrlKey: true, button: 0 });
				link.dispatchEvent(ev);
				return ev.defaultPrevented;
			})()
		`);
		assert.equal(ctrlClickDefaultPrevented, false, 'Ctrl+click on browse link must not be prevented');

		// 4. Normal click on Documents folder updates docs_path while preserving tab=files.
		await cdp.evaluate(`document.querySelector('a[aria-label="Browse docdir-0000"]').click()`);
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse nested-child"]')`);
		assert.equal(browseRequests.length, 3, 'Clicking a document folder should fetch only the targeted root');
		const afterDocsNav = await cdp.evaluate(`({
			search: window.location.search,
			obsidianLink: document.querySelector('a[aria-label="Browse vaultdir-0000"]').getAttribute('href')
		})`);
		assert.equal(afterDocsNav.search, '?tab=files&docs_path=docdir-0000');
		assert.equal(
			afterDocsNav.obsidianLink,
			'/settings?tab=files&docs_path=docdir-0000&obsidian_path=vaultdir-0000',
			'Vault Explorer links must preserve docs_path and unrelated params'
		);

		// 5. Normal click on Obsidian folder updates obsidian_path while preserving docs_path and tab=files.
		await cdp.evaluate(`document.querySelector('a[aria-label="Browse vaultdir-0000"]').click()`);
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse vault-nested"]')`);
		assert.equal(browseRequests.length, 4, 'Clicking an obsidian folder should fetch only obsidian');
		const afterBothNav = await cdp.evaluate(`window.location.search`);
		assert.equal(afterBothNav, '?tab=files&docs_path=docdir-0000&obsidian_path=vaultdir-0000');

		// 6. Browser refresh preserves both folders and unrelated query params via SSR.
		await cdp.send('Page.reload', {});
		await cdp.waitForCondition(
			`document.readyState === 'complete' && !!document.querySelector('a[aria-label="Browse nested-child"]') && !!document.querySelector('a[aria-label="Browse vault-nested"]')`
		);
		assert.equal(
			await cdp.evaluate(`window.location.search`),
			'?tab=files&docs_path=docdir-0000&obsidian_path=vaultdir-0000'
		);

		// 7. Navigate deeper into Documents (setting a loadedBrowsers override over SSR data.documentBrowser).
		await cdp.evaluate(`document.querySelector('a[aria-label="Browse nested-child"]').click()`);
		await cdp.waitForCondition(`!!document.querySelector('a[aria-label="Browse deep-leaf"]')`);
		assert.equal(
			await cdp.evaluate(`window.location.search`),
			'?tab=files&docs_path=docdir-0000%2Fnested-child&obsidian_path=vaultdir-0000'
		);

		// 8. Browser Back restores docdir-0000 even though loadedBrowsers.documents overrode SSR data.
		await cdp.evaluate(`window.history.back()`);
		await cdp.waitForCondition(
			`window.location.search === '?tab=files&docs_path=docdir-0000&obsidian_path=vaultdir-0000' && !!document.querySelector('a[aria-label="Browse nested-child"]') && !document.querySelector('a[aria-label="Browse deep-leaf"]')`
		);

		// 9. Browser Forward restores docdir-0000/nested-child again.
		await cdp.evaluate(`window.history.forward()`);
		await cdp.waitForCondition(
			`window.location.search === '?tab=files&docs_path=docdir-0000%2Fnested-child&obsidian_path=vaultdir-0000' && !!document.querySelector('a[aria-label="Browse deep-leaf"]')`
		);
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
		await rm(tempRoot, { recursive: true, force: true });
	}
});
