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

function startFakeGateway(port) {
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
		if (url.pathname.startsWith('/v1/memories/')) {
			return send(200, { memories: [] });
		}
		return send(404, { detail: 'not found' });
	});
	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

async function stopProcess(proc) {
	if (proc.exitCode !== null) return;
	proc.kill('SIGTERM');
	await new Promise((resolve) => proc.once('exit', resolve));
}

test('home header wraps and isolates decorative wave clipping in SSR HTML', async () => {
	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-home-header-ssr-'));
	const dataDir = path.join(tempRoot, 'data');
	await mkdir(dataDir, { recursive: true });

	const gatewayPort = await getFreePort();
	const gatewayServer = await startFakeGateway(gatewayPort);
	const port = await getFreePort();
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
			MEMORY_HUB_DATA_DIR: dataDir
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	try {
		await waitForServer(`${baseUrl}/`, serverProc);
		const res = await fetch(`${baseUrl}/`);
		assert.equal(res.status, 200);
		const html = await res.text();

		const mainMatch = html.match(/<main\b[^>]*id="main-content"[^>]*>([\s\S]*?)<\/main>/);
		assert.ok(mainMatch, 'expected <main id="main-content"> on /');

		const headerMatch = mainMatch[1].match(/<header\b([^>]*)>([\s\S]*?)<\/header>/);
		assert.ok(headerMatch, 'expected main > header on /');

		const headerAttrs = headerMatch[1];
		const headerBody = headerMatch[2];
		const headerClassMatch = headerAttrs.match(/\bclass="([^"]*)"/);
		assert.ok(headerClassMatch, 'expected class attribute on main > header');
		const headerClasses = headerClassMatch[1].split(/\s+/);

		assert.ok(headerClasses.includes('flex-wrap'), 'main > header must include flex-wrap');
		assert.ok(headerClasses.includes('py-4'), 'main > header must include py-4');
		assert.ok(!headerClasses.includes('overflow-hidden'), 'main > header must not clip foreground controls with overflow-hidden');

		const waveWrapperMatch = headerBody.match(
			/<div\b[^>]*class="([^"]*)"[^>]*>\s*<svg\b[^>]*aria-hidden="true"[^>]*>/
		);
		assert.ok(waveWrapperMatch, 'expected decorative <svg aria-hidden="true"> inside a wrapper <div>');
		const wrapperClasses = waveWrapperMatch[1].split(/\s+/);
		for (const cls of ['pointer-events-none', 'absolute', 'inset-0', '-z-10', 'overflow-hidden']) {
			assert.ok(wrapperClasses.includes(cls), `wave wrapper must include ${cls}`);
		}
	} finally {
		await stopProcess(serverProc);
		await new Promise((resolve) => gatewayServer.close(resolve));
		await rm(tempRoot, { recursive: true, force: true });
	}
});

test('home header reflows cleanly at 320x800 without clipping buttons or causing horizontal overflow', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-home-header-cdp-'));
	const dataDir = path.join(tempRoot, 'data');
	const chromeProfile = path.join(tempRoot, 'chrome-profile');
	await mkdir(dataDir, { recursive: true });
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
			MEMORY_READER_TRUST_PROXY: 'true',
			MEMORY_HUB_DATA_DIR: dataDir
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
		await waitForServer(`${baseUrl}/`, serverProc);
		const wsUrl = await waitForDevToolsWebSocket(debugPort, chromeProc);
		cdp = createCdpClient(wsUrl);
		await cdp.ready();
		await cdp.send('Page.enable');
		await cdp.send('Runtime.enable');

		const setViewport = async (width, height) => {
			await cdp.send('Emulation.setDeviceMetricsOverride', {
				width,
				height,
				deviceScaleFactor: 1,
				mobile: width < 640
			});
		};

		const measureHeader = () =>
			cdp.evaluate(`(() => {
				const header = document.querySelector('main > header');
				const h1 = header?.querySelector('h1');
				const button = header?.querySelector('button');
				const svg = header?.querySelector('svg[aria-hidden="true"]');
				const waveWrapper = svg?.parentElement;
				const nextEl = header?.nextElementSibling;
				const headerStyle = header ? getComputedStyle(header) : null;
				const wrapperStyle = waveWrapper ? getComputedStyle(waveWrapper) : null;
				const rect = (el) => {
					if (!el) return null;
					const r = el.getBoundingClientRect();
					return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
				};
				const queryProjectInput = document.querySelector('#query-project');
				const queryProjectLabel = document.querySelector('label[for="query-project"]');
				return {
					innerWidth: window.innerWidth,
					docScrollWidth: document.documentElement.scrollWidth,
					headerScrollWidth: header?.scrollWidth ?? 0,
					headerClientWidth: header?.clientWidth ?? 0,
					headerFlexWrap: headerStyle?.flexWrap ?? null,
					headerOverflowX: headerStyle?.overflowX ?? null,
					wrapperOverflowX: wrapperStyle?.overflowX ?? null,
					wrapperOverflowY: wrapperStyle?.overflowY ?? null,
					wrapperIsNotHeader: waveWrapper !== header,
					buttonText: button?.textContent?.trim() ?? null,
					headerRect: rect(header),
					h1Rect: rect(h1),
					buttonRect: rect(button),
					nextElRect: rect(nextEl),
					queryProjectLabelText: queryProjectLabel?.textContent?.trim() ?? null,
					queryProjectLabelRect: rect(queryProjectLabel),
					queryProjectInputRect: rect(queryProjectInput)
				};
			})()`);

		// 1. Narrow 320x800 viewport (WCAG 1.4.10 Reflow) in Query mode ("New memory").
		await setViewport(320, 800);
		await cdp.send('Page.navigate', { url: `${baseUrl}/` });
		await cdp.waitForCondition(`
			(() => {
				const btn = document.querySelector('main > header button');
				return document.readyState === 'complete' && !!btn && Object.getOwnPropertySymbols(btn).length > 0;
			})()
		`);

		const narrowQuery = await measureHeader();
		assert.equal(narrowQuery.buttonText, 'New memory');
		assert.equal(narrowQuery.headerFlexWrap, 'wrap');
		assert.notEqual(narrowQuery.headerOverflowX, 'hidden');
		assert.equal(narrowQuery.wrapperIsNotHeader, true);
		assert.equal(narrowQuery.wrapperOverflowX, 'hidden');
		assert.equal(narrowQuery.wrapperOverflowY, 'hidden');
		assert.ok(
			narrowQuery.docScrollWidth <= narrowQuery.innerWidth,
			`Expected no horizontal page overflow at 320px, got scrollWidth=${narrowQuery.docScrollWidth} > innerWidth=${narrowQuery.innerWidth}`
		);
		assert.ok(
			narrowQuery.buttonRect.left >= narrowQuery.headerRect.left - 0.5 &&
				narrowQuery.buttonRect.right <= narrowQuery.headerRect.right + 0.5 &&
				narrowQuery.buttonRect.right <= narrowQuery.innerWidth + 0.5,
			`New memory button clipped at 320px: button=${JSON.stringify(narrowQuery.buttonRect)} header=${JSON.stringify(narrowQuery.headerRect)}`
		);
		assert.ok(
			narrowQuery.buttonRect.height >= 44,
			`Expected New memory button touch target >= 44px, got ${narrowQuery.buttonRect.height}`
		);
		assert.ok(
			narrowQuery.nextElRect.top >= narrowQuery.headerRect.bottom - 0.5,
			`Expected header not to overlap content below: header.bottom=${narrowQuery.headerRect.bottom}, next.top=${narrowQuery.nextElRect.top}`
		);
		assert.equal(narrowQuery.queryProjectLabelText, 'Project');
		assert.ok(narrowQuery.queryProjectLabelRect && narrowQuery.queryProjectInputRect);
		assert.ok(
			narrowQuery.queryProjectLabelRect.bottom <= narrowQuery.queryProjectInputRect.top + 0.5,
			`Expected Project label stacked above #query-project at 320px: label=${JSON.stringify(narrowQuery.queryProjectLabelRect)} input=${JSON.stringify(narrowQuery.queryProjectInputRect)}`
		);
		assert.ok(
			narrowQuery.queryProjectInputRect.right <= narrowQuery.innerWidth + 0.5,
			`Expected #query-project not to overflow at 320px: input=${JSON.stringify(narrowQuery.queryProjectInputRect)}`
		);
		assert.ok(
			narrowQuery.queryProjectInputRect.height >= 44,
			`Expected #query-project touch target >= 44px at 320px, got ${narrowQuery.queryProjectInputRect.height}`
		);

		// 2. Toggle to Record mode ("Search") at 320x800.
		await cdp.evaluate(`document.querySelector('main > header button').click()`);
		await cdp.waitForCondition(`document.querySelector('main > header button')?.textContent?.trim() === 'Search'`);

		const narrowRecord = await measureHeader();
		assert.equal(narrowRecord.buttonText, 'Search');
		assert.ok(
			narrowRecord.docScrollWidth <= narrowRecord.innerWidth,
			`Expected no horizontal page overflow in Record mode at 320px, got scrollWidth=${narrowRecord.docScrollWidth}`
		);
		assert.ok(
			narrowRecord.buttonRect.left >= narrowRecord.headerRect.left - 0.5 &&
				narrowRecord.buttonRect.right <= narrowRecord.headerRect.right + 0.5 &&
				narrowRecord.buttonRect.right <= narrowRecord.innerWidth + 0.5,
			`Search button clipped at 320px: button=${JSON.stringify(narrowRecord.buttonRect)} header=${JSON.stringify(narrowRecord.headerRect)}`
		);
		assert.ok(narrowRecord.buttonRect.height >= 44);
		assert.ok(narrowRecord.nextElRect.top >= narrowRecord.headerRect.bottom - 0.5);

		// Toggle back to Query mode.
		await cdp.evaluate(`document.querySelector('main > header button').click()`);
		await cdp.waitForCondition(`document.querySelector('main > header button')?.textContent?.trim() === 'New memory'`);

		// 3. 390x844 mobile viewport keeps heading and button on a single row.
		await setViewport(390, 844);
		await new Promise((r) => setTimeout(r, 100));
		const mobile390 = await measureHeader();
		assert.ok(mobile390.docScrollWidth <= mobile390.innerWidth);
		assert.ok(
			mobile390.buttonRect.top < mobile390.h1Rect.bottom && mobile390.h1Rect.top < mobile390.buttonRect.bottom,
			`Expected single-row header at 390px: h1=${JSON.stringify(mobile390.h1Rect)} button=${JSON.stringify(mobile390.buttonRect)}`
		);

		// 4. 1280x800 desktop viewport keeps heading and button on a single row.
		await setViewport(1280, 800);
		await new Promise((r) => setTimeout(r, 100));
		const desktop1280 = await measureHeader();
		assert.ok(desktop1280.docScrollWidth <= desktop1280.innerWidth);
		assert.ok(
			desktop1280.buttonRect.top < desktop1280.h1Rect.bottom && desktop1280.h1Rect.top < desktop1280.buttonRect.bottom,
			`Expected single-row header at 1280px: h1=${JSON.stringify(desktop1280.h1Rect)} button=${JSON.stringify(desktop1280.buttonRect)}`
		);
		assert.equal(desktop1280.queryProjectLabelText, 'Project');
		assert.ok(desktop1280.queryProjectLabelRect && desktop1280.queryProjectInputRect);
		assert.ok(
			desktop1280.queryProjectLabelRect.right <= desktop1280.queryProjectInputRect.left + 0.5 &&
				desktop1280.queryProjectLabelRect.top < desktop1280.queryProjectInputRect.bottom &&
				desktop1280.queryProjectInputRect.top < desktop1280.queryProjectLabelRect.bottom,
			`Expected Project label inline to the left of #query-project at 1280px: label=${JSON.stringify(desktop1280.queryProjectLabelRect)} input=${JSON.stringify(desktop1280.queryProjectInputRect)}`
		);
		assert.ok(
			desktop1280.queryProjectInputRect.right <= desktop1280.innerWidth + 0.5,
			`Expected #query-project not to overflow at 1280px: input=${JSON.stringify(desktop1280.queryProjectInputRect)}`
		);
		assert.ok(
			desktop1280.queryProjectInputRect.height >= 44,
			`Expected #query-project touch target >= 44px at 1280px, got ${desktop1280.queryProjectInputRect.height}`
		);
	} finally {
		if (cdp) cdp.close();
		await stopProcess(chromeProc);
		await stopProcess(serverProc);
		await new Promise((resolve) => gatewayServer.close(resolve));
		await rm(tempRoot, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
	}
});
