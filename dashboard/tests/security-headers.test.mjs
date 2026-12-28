import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const MAIL_TOKEN = 'mail-admin-secret-token';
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
			if (res.ok || res.status === 401 || res.status === 403) return;
		} catch {
			// still starting
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server');
}

function startFakeGateway(port) {
	const server = createServer((req, res) => {
		const url = new URL(req.url ?? '/', 'http://gateway.test');
		const pathname = url.pathname;
		const sendJson = (status, body) => {
			res.writeHead(status, { 'Content-Type': 'application/json' });
			res.end(JSON.stringify(body));
		};

		if (pathname === '/v1/queue-status') {
			return sendJson(200, {
				totals: { embedding_pending: 0, enrichment_pending: 0 },
				categories: {},
				generated_at: '2026-12-12T00:00:00Z'
			});
		}
		if (pathname === '/v1/memories/agent/mem-1') {
			return sendJson(200, {
				category: 'agent',
				id: 'mem-1',
				document: '# Note\n\nBody text.',
				metadata: { memory_kind: 'decision', source: 'test', recorded_at: '2026-12-09T18:30:00Z' }
			});
		}
		if (pathname === '/v1/memories/emails/e1') {
			return sendJson(200, {
				category: 'emails',
				id: 'e1',
				document: 'Email body.',
				metadata: { subject: 'Hello', sender: 'Alice <alice@example.com>', recorded_at: '2026-12-10T09:00:00Z' }
			});
		}
		if (pathname === '/v1/memories/emails/e1/thread') {
			return sendJson(200, { total: 1, partial: false, messages: [] });
		}
		if (pathname === '/v1/memories/emails/e1/attachments') {
			return sendJson(200, { attachments: [] });
		}
		if (pathname === '/v1/memories/emails/e1/original') {
			res.writeHead(200, {
				'Content-Type': 'message/rfc822',
				'Content-Disposition': 'attachment; filename="e1.eml"'
			});
			return res.end('Subject: Hello\r\n\r\nBody');
		}
		if (pathname === '/v1/memories/emails/e1/attachments/0') {
			res.writeHead(200, {
				'Content-Type': 'text/plain',
				'Content-Disposition': 'attachment; filename="note.txt"'
			});
			return res.end('attachment content');
		}
		if (pathname === '/v1/memories/documents/doc-1/original') {
			res.writeHead(200, {
				'Content-Type': 'application/pdf',
				'Content-Disposition': 'attachment; filename=report.pdf'
			});
			return res.end('%PDF-1.4\n');
		}
		if (pathname.startsWith('/v1/memories/')) {
			return sendJson(200, { memories: [] });
		}
		if (pathname === '/v1/mail/accounts') return sendJson(200, { accounts: ['work'] });
		if (pathname === '/v1/mail/list') return sendJson(200, { messages: [], next_before_uid: null });
		if (pathname === '/v1/mail/history') return sendJson(200, { actions: [] });

		return sendJson(404, { detail: `Unexpected: ${pathname}` });
	});
	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

function spawnDashboard({ port, gatewayPort, dataDir, password, trustProxy = false }) {
	const baseUrl = `http://127.0.0.1:${port}`;
	const env = {
		...process.env,
		HOST: '127.0.0.1',
		PORT: String(port),
		ORIGIN: baseUrl,
		MEMORY_HUB_DATA_DIR: dataDir,
		MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
		MEMORY_GATEWAY_TOKEN: GATEWAY_TOKEN,
		MEMORY_MAIL_ADMIN_TOKEN: MAIL_TOKEN,
		MEMORY_READER_TRUST_PROXY: trustProxy ? 'true' : 'false'
	};
	if (password === null) {
		delete env.MEMORY_DASHBOARD_PASSWORD;
	} else {
		env.MEMORY_DASHBOARD_PASSWORD = password;
	}
	const proc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env,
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

function parseCspDirectives(cspHeader) {
	const map = new Map();
	for (const part of cspHeader.split(';')) {
		const trimmed = part.trim();
		if (!trimmed) continue;
		const [name, ...values] = trimmed.split(/\s+/);
		map.set(name.toLowerCase(), values);
	}
	return map;
}

function assertBaseSecurityHeaders(res, route) {
	assert.equal(res.headers.get('x-frame-options'), 'DENY', `${route}: expected X-Frame-Options: DENY`);
	assert.equal(
		res.headers.get('x-content-type-options'),
		'nosniff',
		`${route}: expected X-Content-Type-Options: nosniff`
	);
	assert.equal(
		res.headers.get('referrer-policy'),
		'no-referrer',
		`${route}: expected Referrer-Policy: no-referrer`
	);
}

function assertHtmlCsp(res, route) {
	const csp = res.headers.get('content-security-policy');
	assert.ok(csp, `${route}: expected Content-Security-Policy header`);
	const directives = parseCspDirectives(csp);
	assert.deepEqual(directives.get('default-src'), ["'self'"], `${route}: default-src`);
	assert.deepEqual(directives.get('frame-ancestors'), ["'none'"], `${route}: frame-ancestors`);
	assert.deepEqual(directives.get('object-src'), ["'none'"], `${route}: object-src`);
	assert.deepEqual(directives.get('base-uri'), ["'self'"], `${route}: base-uri`);
	assert.deepEqual(directives.get('form-action'), ["'self'"], `${route}: form-action`);
	assert.deepEqual(directives.get('img-src'), ["'self'", 'data:'], `${route}: img-src`);
	const scriptSrc = directives.get('script-src') ?? [];
	assert.ok(scriptSrc.includes("'self'"), `${route}: script-src should include 'self' (got ${csp})`);
	assert.ok(
		scriptSrc.some((v) => /^'nonce-[^']+'$/.test(v)),
		`${route}: script-src should include a SvelteKit nonce (got ${csp})`
	);
	assert.ok(!scriptSrc.includes("'unsafe-inline'"), `${route}: script-src must not allow unsafe-inline`);
	assert.ok(!scriptSrc.includes("'unsafe-eval'"), `${route}: script-src must not allow unsafe-eval`);
}

test('dashboard HTML routes enforce framing and CSP headers while preserving download/PDF CSPs', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-headers-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const gateway = await startFakeGateway(gatewayPort);
	const { proc, baseUrl, stderr } = spawnDashboard({
		port: dashboardPort,
		gatewayPort,
		dataDir,
		password: PASSWORD
	});

	try {
		await waitForServer(baseUrl, proc, { authorization: authHeader });

		// Early 401 auth rejection must still include baseline security headers.
		const unauthRes = await fetch(`${baseUrl}/`);
		assert.equal(unauthRes.status, 401, stderr());
		assertBaseSecurityHeaders(unauthRes, '/ (401)');
		assert.equal(unauthRes.headers.get('cache-control'), 'private, no-store');
		await unauthRes.text();

		// Invalid Basic Auth credentials must also be rejected with 401.
		const badAuthHeader = 'Basic ' + Buffer.from('memory:wrong-password').toString('base64');
		const badAuthRes = await fetch(`${baseUrl}/access`, { headers: { authorization: badAuthHeader } });
		assert.equal(badAuthRes.status, 401, stderr());
		assertBaseSecurityHeaders(badAuthRes, '/access (401 bad creds)');
		assert.equal(badAuthRes.headers.get('cache-control'), 'private, no-store');
		const badAuthBody = await badAuthRes.text();
		assert.ok(!badAuthBody.includes(GATEWAY_TOKEN), '401 response must not leak gateway token');

		// Every HTML route must return 200 with framing protection and restrictive CSP.
		const htmlRoutes = [
			'/',
			'/settings',
			'/access',
			'/memories/agent/mem-1',
			'/memories/emails/e1',
			'/mail',
			'/personal'
		];
		for (const route of htmlRoutes) {
			const res = await fetch(`${baseUrl}${route}`, { headers: { authorization: authHeader } });
			assert.equal(res.status, 200, `${route} failed; stderr=${stderr()}`);
			assertBaseSecurityHeaders(res, route);
			assertHtmlCsp(res, route);
			await res.text();
		}

		// Sensitive routes (and their __data.json payloads) must set private, no-store.
		for (const route of [
			'/settings',
			'/settings/__data.json',
			'/access',
			'/access/__data.json',
			'/mail',
			'/mail/__data.json',
			'/personal',
			'/personal/__data.json',
			'/memories/agent/mem-1'
		]) {
			const res = await fetch(`${baseUrl}${route}`, { headers: { authorization: authHeader } });
			assert.equal(res.status, 200, `${route} failed; stderr=${stderr()}`);
			assertBaseSecurityHeaders(res, route);
			assert.equal(res.headers.get('cache-control'), 'private, no-store', `${route}: cache-control`);
			await res.text();
		}

		// Binary downloads must preserve their stricter sandboxed CSP.
		for (const route of ['/memories/emails/e1/original', '/memories/emails/e1/attachments/0']) {
			const res = await fetch(`${baseUrl}${route}`, { headers: { authorization: authHeader } });
			assert.equal(res.status, 200, `${route} failed; stderr=${stderr()}`);
			assertBaseSecurityHeaders(res, route);
			assert.equal(
				res.headers.get('content-security-policy'),
				"default-src 'none'; sandbox",
				`${route}: download CSP must be preserved`
			);
			assert.equal(res.headers.get('cache-control'), 'private, no-store', `${route}: cache-control`);
			await res.arrayBuffer();
		}

		// PDF preview must preserve its stricter default-src 'none'; frame-ancestors 'none' CSP.
		const pdfRes = await fetch(`${baseUrl}/memories/documents/doc-1/original?preview=pdf`, {
			headers: { authorization: authHeader }
		});
		assert.equal(pdfRes.status, 200, `PDF preview failed; stderr=${stderr()}`);
		assertBaseSecurityHeaders(pdfRes, '/memories/documents/doc-1/original?preview=pdf');
		assert.equal(pdfRes.headers.get('content-type'), 'application/pdf');
		assert.equal(
			pdfRes.headers.get('content-security-policy'),
			"default-src 'none'; frame-ancestors 'none'",
			'PDF preview CSP must be preserved'
		);
		await pdfRes.arrayBuffer();
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});

test('early 403 responses fail closed across all routes when auth is unconfigured and proxy trust is disabled', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-headers-403-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const gateway = await startFakeGateway(gatewayPort);
	const { proc, baseUrl, stderr } = spawnDashboard({
		port: dashboardPort,
		gatewayPort,
		dataDir,
		password: null,
		trustProxy: false
	});

	try {
		await waitForServer(baseUrl, proc);
		for (const route of [
			'/',
			'/access',
			'/access/__data.json',
			'/settings',
			'/settings/__data.json',
			'/settings/browse?root=documents',
			'/api/queue-status',
			'/mail',
			'/personal',
			'/memories/agent/mem-1'
		]) {
			const res = await fetch(`${baseUrl}${route}`, {
				headers: {
					'x-forwarded-user': 'spoofed-admin',
					'remote-user': 'spoofed-admin'
				}
			});
			assert.equal(res.status, 403, `${route} should be 403; stderr=${stderr()}`);
			assertBaseSecurityHeaders(res, `${route} (403)`);
			assert.equal(res.headers.get('cache-control'), 'private, no-store', `${route}: cache-control`);
			const body = await res.text();
			assert.ok(!body.includes(GATEWAY_TOKEN), `${route}: 403 body must not leak gateway token`);
		}

		const actionRes = await fetch(`${baseUrl}/settings?/secret`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				origin: baseUrl
			},
			body: 'key=github_token&value=should-not-save'
		});
		assert.equal(actionRes.status, 403, `POST /settings?/secret should be 403; stderr=${stderr()}`);
		assertBaseSecurityHeaders(actionRes, 'POST /settings?/secret (403)');
		assert.equal(actionRes.headers.get('cache-control'), 'private, no-store');
		await actionRes.text();
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});

test('proxy trust allows overview and reader routes while keeping credential and admin routes fail-closed', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-headers-proxy-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const gateway = await startFakeGateway(gatewayPort);
	const { proc, baseUrl, stderr } = spawnDashboard({
		port: dashboardPort,
		gatewayPort,
		dataDir,
		password: null,
		trustProxy: true
	});

	try {
		await waitForServer(baseUrl, proc);

		// Credential, admin, mail, and personal routes must always fail closed when password is unset.
		for (const route of [
			'/access',
			'/access/__data.json',
			'/settings',
			'/settings/__data.json',
			'/settings/browse?root=documents',
			'/mail',
			'/mail/__data.json',
			'/personal',
			'/personal/__data.json'
		]) {
			const res = await fetch(`${baseUrl}${route}`);
			assert.equal(res.status, 403, `${route} should be 403 even with proxy trust; stderr=${stderr()}`);
			assertBaseSecurityHeaders(res, `${route} (403 proxy)`);
			assert.equal(res.headers.get('cache-control'), 'private, no-store', `${route}: cache-control`);
			const body = await res.text();
			assert.ok(!body.includes(GATEWAY_TOKEN), `${route}: 403 body must not leak gateway token`);
		}

		// Overview, reader, and queue-status API remain accessible behind a trusted proxy.
		for (const route of ['/', '/memories/agent/mem-1', '/api/queue-status']) {
			const res = await fetch(`${baseUrl}${route}`);
			assert.equal(res.status, 200, `${route} should be 200 with proxy trust; stderr=${stderr()}`);
			assertBaseSecurityHeaders(res, `${route} (200 proxy)`);
			await res.text();
		}
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
