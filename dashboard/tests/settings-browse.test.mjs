import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, rm, symlink } from 'node:fs/promises';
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
	await mkdir(path.join(ingestDir, 'docdir-0000', 'nested-child'), { recursive: true });
	await createNumberedDirs(obsidianDir, 'vaultdir', 250);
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
