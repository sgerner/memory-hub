import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const GATEWAY_TOKEN = 'dashboard-gateway-token';
const PASSWORD = 'test-password-123';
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

function startFakeGateway(port, state) {
	const server = createServer((req, res) => {
		const url = new URL(req.url ?? '/', 'http://gateway.test');
		state.calls.push({ method: req.method, pathname: url.pathname, search: url.search });

		const send = (status, body) => {
			res.writeHead(status, { 'Content-Type': 'application/json' });
			res.end(JSON.stringify(body));
		};

		if (url.pathname === '/v1/queue-status') {
			if (state.failQueueStatus) {
				return send(500, { detail: 'queue status unavailable' });
			}
			return send(200, {
				totals: { embedding_pending: 12, enrichment_pending: 4 },
				categories: {
					agent: { embedding_pending: 5, enrichment_pending: 2 },
					emails: { embedding_pending: 7, enrichment_pending: 2 }
				},
				generated_at: '2026-12-19T00:00:00Z'
			});
		}

		if (url.pathname.startsWith('/v1/memories/') && req.method === 'GET') {
			const category = url.pathname.split('/')[3] ?? 'agent';
			return send(200, {
				memories: [
					{
						category,
						id: `${category}-mem-1`,
						document: `Memory from ${category}`,
						metadata: { lifecycle_status: 'active' }
					}
				]
			});
		}

		if (url.pathname.endsWith('/archive') && req.method === 'POST') {
			return send(200, { ok: true });
		}

		return send(404, { detail: `Unexpected: ${req.method} ${url.pathname}` });
	});

	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

function spawnDashboard({ port, gatewayPort, dataDir }) {
	const baseUrl = `http://127.0.0.1:${port}`;
	const proc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
			MEMORY_GATEWAY_TOKEN: GATEWAY_TOKEN,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});
	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});
	return { proc, baseUrl, stderr: () => stderr };
}

async function stop(proc) {
	if (proc.exitCode !== null) return;
	proc.kill('SIGTERM');
	await new Promise((resolve) => proc.once('exit', resolve));
}

test('8-load overview trace makes 0 /v1/queue-status calls and isolates status errors from memories', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-overview-trace-test-'));
	const statusDir = path.join(dataDir, 'status');
	await mkdir(statusDir, { recursive: true });
	await writeFile(
		path.join(statusDir, 'email-worker.json'),
		JSON.stringify({ service: 'email-worker', status: 'error', last_error: 'IMAP auth failed' }),
		'utf-8'
	);
	await writeFile(path.join(statusDir, 'docs-worker.json'), '{"corrupt":', 'utf-8');

	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const state = { calls: [], failQueueStatus: true };
	const gateway = await startFakeGateway(gatewayPort, state);
	const { proc, baseUrl, stderr } = spawnDashboard({
		port: dashboardPort,
		gatewayPort,
		dataDir
	});

	try {
		await waitForServer(baseUrl, proc, { authorization: authHeader });
		state.calls.length = 0;

		// 1. Initial SSR load on /?category=emails while /v1/queue-status returns HTTP 500
		//    and docs-worker.json is corrupt JSON.
		const initialRes = await fetch(`${baseUrl}/?category=emails`, {
			headers: { authorization: authHeader }
		});
		assert.equal(initialRes.status, 200, `initial load failed: ${stderr()}`);
		const initialHtml = await initialRes.text();
		assert.ok(initialHtml.includes('Memory from emails'), 'memories must render even if /v1/queue-status returns 500');
		assert.ok(
			!initialHtml.includes('Memory data is temporarily unavailable'),
			'backendError banner must not be set when memories succeed'
		);
		assert.ok(initialHtml.includes('Worker errors'), 'worker error button state must still appear on /');
		assert.ok(initialHtml.includes('IMAP auth failed'), 'worker error banner must still appear on /');

		// 2-5. Four category switches (SvelteKit client navigation only invalidates page node 01, not layout node 00)
		for (const cat of ['agent', 'code', 'documents', 'obsidian']) {
			const res = await fetch(`${baseUrl}/__data.json?category=${cat}&inactive=false&x-sveltekit-invalidated=01`, {
				headers: { authorization: authHeader }
			});
			assert.equal(res.status, 200, `category switch to ${cat} failed: ${stderr()}`);
			const payload = await res.json();
			assert.deepEqual(payload.nodes[0], { type: 'skip' }, 'layout node must not re-run on category switch');
			assert.ok(payload.nodes[1]?.type === 'data', 'page node must return memories data');
		}

		// 6-7. Two inactive toggles
		for (const inactive of ['true', 'false']) {
			const res = await fetch(`${baseUrl}/__data.json?category=obsidian&inactive=${inactive}&x-sveltekit-invalidated=01`, {
				headers: { authorization: authHeader }
			});
			assert.equal(res.status, 200, `inactive toggle ${inactive} failed: ${stderr()}`);
			const payload = await res.json();
			assert.deepEqual(payload.nodes[0], { type: 'skip' }, 'layout node must not re-run on inactive toggle');
		}

		// 8. Post-archive targeted invalidation (only page node 01 because of depends('app:memories'))
		const archiveRes = await fetch(`${baseUrl}/?/archive`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				'x-sveltekit-action': 'true',
				accept: 'application/json',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({ category: 'obsidian', id: 'obsidian-mem-1' }).toString()
		});
		assert.equal(archiveRes.status, 200, `archive failed: ${stderr()}`);
		await archiveRes.text();

		const postArchiveRes = await fetch(`${baseUrl}/__data.json?category=obsidian&inactive=false&x-sveltekit-invalidated=01`, {
			headers: { authorization: authHeader }
		});
		assert.equal(postArchiveRes.status, 200, `post-archive reload failed: ${stderr()}`);
		const postArchivePayload = await postArchiveRes.json();
		assert.deepEqual(
			postArchivePayload.nodes[0],
			{ type: 'skip' },
			'layout node must not re-run on targeted app:memories invalidation'
		);

		// Verify 0 /v1/queue-status calls across all 8 loads
		const queueCalls = state.calls.filter((c) => c.pathname === '/v1/queue-status');
		assert.equal(queueCalls.length, 0, `expected 0 /v1/queue-status calls during 8-load trace, got ${queueCalls.length}`);

		// Verify /api/queue-status enforces Basic Auth and security headers
		const unauthQueueRes = await fetch(`${baseUrl}/api/queue-status`);
		assert.equal(unauthQueueRes.status, 401);
		assert.equal(unauthQueueRes.headers.get('x-frame-options'), 'DENY');
		assert.equal(unauthQueueRes.headers.get('x-content-type-options'), 'nosniff');
		assert.equal(unauthQueueRes.headers.get('referrer-policy'), 'no-referrer');
		assert.equal(unauthQueueRes.headers.get('cache-control'), 'private, no-store');
		await unauthQueueRes.text();

		// When /v1/queue-status fails with HTTP 500, /api/queue-status returns 503 with private, no-store
		const errQueueRes = await fetch(`${baseUrl}/api/queue-status`, {
			headers: { authorization: authHeader }
		});
		assert.equal(errQueueRes.status, 503);
		assert.equal(errQueueRes.headers.get('x-frame-options'), 'DENY');
		assert.equal(errQueueRes.headers.get('x-content-type-options'), 'nosniff');
		assert.equal(errQueueRes.headers.get('referrer-policy'), 'no-referrer');
		assert.equal(errQueueRes.headers.get('cache-control'), 'private, no-store');
		const errQueueJson = await errQueueRes.json();
		assert.equal(typeof errQueueJson.error, 'string');

		// When /v1/queue-status succeeds, /api/queue-status proxies totals and categories
		state.failQueueStatus = false;
		const okQueueRes = await fetch(`${baseUrl}/api/queue-status`, {
			headers: { authorization: authHeader }
		});
		assert.equal(okQueueRes.status, 200);
		assert.equal(okQueueRes.headers.get('x-frame-options'), 'DENY');
		assert.equal(okQueueRes.headers.get('x-content-type-options'), 'nosniff');
		assert.equal(okQueueRes.headers.get('referrer-policy'), 'no-referrer');
		assert.equal(okQueueRes.headers.get('cache-control'), 'private, no-store');
		const okQueueJson = await okQueueRes.json();
		assert.deepEqual(okQueueJson.totals, { embedding_pending: 12, enrichment_pending: 4 });
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
