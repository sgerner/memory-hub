import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { access, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const PASSWORD = 'enrichment-lazy-test-password-123';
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

async function clickElementCenter(cdp, selectorExpression) {
	const center = await cdp.evaluate(`
		(() => {
			const el = ${selectorExpression};
			if (!el) throw new Error('Element not found for click');
			el.scrollIntoView({ block: 'center' });
			const rect = el.getBoundingClientRect();
			return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
		})()
	`);
	await cdp.send('Input.dispatchMouseEvent', {
		type: 'mousePressed',
		x: center.x,
		y: center.y,
		button: 'left',
		clickCount: 1
	});
	await cdp.send('Input.dispatchMouseEvent', {
		type: 'mouseReleased',
		x: center.x,
		y: center.y,
		button: 'left',
		clickCount: 1
	});
}

async function waitForSettingsHydrated(cdp) {
	await cdp.waitForCondition(`
		(() => {
			if (document.readyState !== 'complete') return false;
			const summary = Array.from(document.querySelectorAll('summary')).find((el) =>
				el.textContent && el.textContent.includes('Provider & Parameters')
			);
			const hydratedEl = document.querySelector('a[aria-label="root: Documents File Explorer"]');
			return !!summary && !!hydratedEl && Object.getOwnPropertySymbols(hydratedEl).length > 0;
		})()
	`);
}

test('Settings defers /settings/enrichment catalog fetches until Section 1 opens and supports reuse, switch, and retry', async (t) => {
	const chromePath = await findChromeBinary();
	if (!chromePath) {
		t.skip('Headless Chrome is not installed in this environment');
		return;
	}

	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-enrichment-lazy-test-'));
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
		await cdp.send('Fetch.enable', {
			patterns: [{ urlPattern: '*/settings/enrichment*' }]
		});

		const enrichmentRequests = [];
		let failNextProvidersRequest = false;

		cdp.on('Fetch.requestPaused', async (params) => {
			const url = new URL(params.request.url);
			enrichmentRequests.push(`${url.pathname}${url.search}`);
			let statusCode = 200;
			let payload;
			if (url.searchParams.has('provider')) {
				payload = [
					{ id: 'gpt-4o-mini', name: 'GPT-4o mini', input_cost: 0.15, output_cost: 0.6 },
					{ id: 'gpt-4.1-mini', name: 'GPT-4.1 mini', input_cost: 0.4, output_cost: 1.6 }
				];
			} else if (failNextProvidersRequest) {
				failNextProvidersRequest = false;
				statusCode = 502;
				payload = { message: 'Could not load the provider list from models.dev. Try again shortly.' };
			} else {
				payload = [
					{ id: 'anthropic', name: 'Anthropic' },
					{ id: 'openai', name: 'OpenAI' }
				];
			}
			await cdp.send('Fetch.fulfillRequest', {
				requestId: params.requestId,
				responseCode: statusCode,
				responseHeaders: [{ name: 'content-type', value: 'application/json' }],
				body: Buffer.from(JSON.stringify(payload)).toString('base64')
			});
		});

		const enrichmentSummaryExpr = `Array.from(document.querySelectorAll('summary')).find((el) => el.textContent && el.textContent.includes('Provider & Parameters'))`;

		// 1. connection.type === 'none': initial /settings load fires 0 requests while Section 1 stays closed.
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings` });
		await waitForSettingsHydrated(cdp);
		await new Promise((r) => setTimeout(r, 300));
		assert.equal(enrichmentRequests.length, 0, 'Collapsed /settings (type=none) must fire 0 /settings/enrichment requests');

		// Expanding Section 1 fetches providers once and populates the Provider select.
		await clickElementCenter(cdp, enrichmentSummaryExpr);
		await cdp.waitForCondition(
			`Array.from(document.querySelectorAll('#api-provider option')).some((opt) => opt.value === 'openai')`
		);
		assert.deepEqual(enrichmentRequests, ['/settings/enrichment']);

		// Closing and reopening Section 1 reuses loaded providers without refetching.
		await clickElementCenter(cdp, enrichmentSummaryExpr);
		await cdp.waitForCondition(`!${enrichmentSummaryExpr}.parentElement.open`);
		await clickElementCenter(cdp, enrichmentSummaryExpr);
		await cdp.waitForCondition(`${enrichmentSummaryExpr}.parentElement.open`);
		await new Promise((r) => setTimeout(r, 200));
		assert.equal(enrichmentRequests.length, 1, 'Reopening Section 1 must reuse loaded provider list');

		// 2. connection.type === 'api_key': initial /settings load fires 0 requests while Section 1 stays closed.
		await writeFile(
			path.join(settingsDir, 'enrichment-provider.json'),
			JSON.stringify({
				type: 'api_key',
				provider: 'openai',
				provider_name: 'OpenAI',
				model: 'gpt-4o-mini',
				model_name: 'GPT-4o mini',
				protocol: 'responses',
				base_url: 'https://api.openai.com/v1',
				api_key: 'sk-test-key'
			})
		);
		enrichmentRequests.length = 0;
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?case=api_key` });
		await waitForSettingsHydrated(cdp);
		await new Promise((r) => setTimeout(r, 300));
		assert.equal(enrichmentRequests.length, 0, 'Collapsed /settings (type=api_key) must fire 0 /settings/enrichment requests');

		// Expanding Section 1 fetches providers + saved provider's models once.
		await clickElementCenter(cdp, enrichmentSummaryExpr);
		await cdp.waitForCondition(
			`Array.from(document.querySelectorAll('#api-provider option')).some((opt) => opt.value === 'openai') && Array.from(document.querySelectorAll('#api-models option')).some((opt) => opt.value === 'gpt-4o-mini')`
		);
		assert.equal(enrichmentRequests.length, 2, 'Opening Section 1 with saved api_key should fetch providers and models once');
		assert.ok(enrichmentRequests.includes('/settings/enrichment'));
		assert.ok(enrichmentRequests.includes('/settings/enrichment?provider=openai'));

		// 3. Switching from ChatGPT to API key inside open Section 1 + retrying after transient 502 error.
		await writeFile(
			path.join(settingsDir, 'enrichment-provider.json'),
			JSON.stringify({
				type: 'chatgpt',
				model: 'gpt-5',
				model_name: 'GPT-5',
				effort: 'low'
			})
		);
		enrichmentRequests.length = 0;
		failNextProvidersRequest = true;
		await cdp.send('Page.navigate', { url: `${baseUrl}/settings?case=chatgpt` });
		await waitForSettingsHydrated(cdp);
		await new Promise((r) => setTimeout(r, 250));
		assert.equal(enrichmentRequests.length, 0, 'Collapsed /settings (type=chatgpt) must fire 0 /settings/enrichment requests');

		// Opening Section 1 while on ChatGPT should still fire 0 catalog requests.
		await clickElementCenter(cdp, enrichmentSummaryExpr);
		await cdp.waitForCondition(`${enrichmentSummaryExpr}.parentElement.open`);
		await new Promise((r) => setTimeout(r, 250));
		assert.equal(enrichmentRequests.length, 0, 'Opening Section 1 with ChatGPT selected must not fetch API-key catalog');

		// Switching radio to API key triggers catalog fetch, surfaces error on 502, and Try again recovers.
		await clickElementCenter(cdp, `document.querySelector('input[name="provider-type"][value="api_key"]')`);
		await cdp.waitForCondition(
			`Array.from(document.querySelectorAll('button')).some((btn) => btn.textContent?.trim() === 'Try again')`
		);
		assert.deepEqual(enrichmentRequests, ['/settings/enrichment']);

		await clickElementCenter(
			cdp,
			`Array.from(document.querySelectorAll('button')).find((btn) => btn.textContent?.trim() === 'Try again')`
		);
		await cdp.waitForCondition(
			`Array.from(document.querySelectorAll('#api-provider option')).some((opt) => opt.value === 'openai')`
		);
		assert.equal(enrichmentRequests.length, 2, 'Clicking Try again should retry and populate providers');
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
		await rm(tempRoot, { recursive: true, force: true, maxRetries: 5 });
	}
});
