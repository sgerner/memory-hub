import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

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

function spawnDashboard({ port, gatewayPort, dataDir }) {
	const baseUrl = `http://127.0.0.1:${port}`;
	const env = {
		...process.env,
		HOST: '127.0.0.1',
		PORT: String(port),
		ORIGIN: baseUrl,
		MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
		MEMORY_GATEWAY_TOKEN: 'test-gateway-token',
		MEMORY_HUB_DATA_DIR: dataDir,
		MEMORY_DASHBOARD_PASSWORD: PASSWORD,
		MEMORY_READER_TRUST_PROXY: 'false'
	};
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

function assertAccessibleErrorHtml(html, expectedStatus) {
	const titles = [...html.matchAll(/<title[^>]*>([\s\S]*?)<\/title>/gi)];
	assert.equal(titles.length, 1, `expected exactly one <title> element, found ${titles.length}`);
	const titleText = titles[0][1].trim();
	assert.ok(titleText.length > 0, 'expected non-empty <title>');
	assert.ok(titleText.includes(String(expectedStatus)), `expected <title> "${titleText}" to include ${expectedStatus}`);
	assert.ok(titleText.includes('Memory Hub'), `expected <title> "${titleText}" to include "Memory Hub"`);

	const mains = [...html.matchAll(/<main\b[^>]*>/gi)];
	assert.equal(mains.length, 1, `expected exactly one <main> landmark, found ${mains.length}`);
	assert.match(mains[0][0], /\bid="main-content"/, 'expected <main> to have id="main-content"');
	assert.match(mains[0][0], /\btabindex="-1"/, 'expected <main> to have tabindex="-1"');

	assert.match(
		html,
		/<a\b[^>]*href="#main-content"[^>]*>Skip to main content<\/a>/,
		'expected layout skip link targeting #main-content'
	);

	const h1s = [...html.matchAll(/<h1\b[^>]*>([\s\S]*?)<\/h1>/gi)];
	assert.equal(h1s.length, 1, `expected exactly one <h1> heading, found ${h1s.length}`);
	assert.ok(h1s[0][1].includes(String(expectedStatus)), `expected <h1> to include ${expectedStatus}`);

	const mainMatch = html.match(/<main\b[^>]*>([\s\S]*?)<\/main>/i);
	assert.ok(mainMatch, 'expected closing </main> element');
	assert.match(mainMatch[1], /<a\b[^>]*href="\/"[^>]*>/i, 'expected a recovery link back to "/" inside <main>');
}

test('root error page renders accessible title, focusable main landmark, heading, and home link on 404 and 502', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-error-a11y-test-'));
	const dashboardPort = await getFreePort();
	const closedGatewayPort = await getFreePort();
	const { proc, baseUrl, stderr } = spawnDashboard({
		port: dashboardPort,
		gatewayPort: closedGatewayPort,
		dataDir
	});

	try {
		await waitForServer(baseUrl, proc, { authorization: authHeader });

		const notFoundRes = await fetch(`${baseUrl}/nonexistent-route-xyz`, {
			headers: { authorization: authHeader }
		});
		assert.equal(notFoundRes.status, 404, `expected 404 for unknown route; stderr=${stderr()}`);
		const notFoundHtml = await notFoundRes.text();
		assertAccessibleErrorHtml(notFoundHtml, 404);

		const badGatewayRes = await fetch(`${baseUrl}/memories/agent/123`, {
			headers: { authorization: authHeader }
		});
		assert.equal(badGatewayRes.status, 502, `expected 502 when gateway is unreachable; stderr=${stderr()}`);
		const badGatewayHtml = await badGatewayRes.text();
		assertAccessibleErrorHtml(badGatewayHtml, 502);
		assert.ok(
			badGatewayHtml.includes('This memory is temporarily unavailable.'),
			'expected 502 error message from memory reader loader to be displayed'
		);
	} finally {
		await stop(proc);
		await rm(dataDir, { recursive: true, force: true });
	}
});
