import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');
const PASSWORD = 'settings-imap-autocomplete-test-password';
const authHeader = 'Basic ' + Buffer.from(`memory:${PASSWORD}`).toString('base64');

/**
 * Find an available TCP port on 127.0.0.1.
 * @returns {Promise<number>}
 */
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

/**
 * Wait until the dashboard HTTP server responds on /settings.
 * @param {string} baseUrl
 * @param {import('node:child_process').ChildProcess} proc
 */
async function waitForServer(baseUrl, proc) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) {
			throw new Error(`Dashboard server exited early with code ${proc.exitCode}`);
		}
		try {
			const res = await fetch(`${baseUrl}/settings`, { headers: { authorization: authHeader } });
			if (res.ok) return;
		} catch {
			// Server still starting up.
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server to start');
}

/**
 * Find an <input> element by exact id attribute and return its raw opening tag.
 * @param {string} html
 * @param {string} id
 * @returns {string | null}
 */
function findInputTagById(html, id) {
	const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
	const match = html.match(new RegExp(`<input\\b[^>]*\\bid="${escaped}"[^>]*>`));
	return match ? match[0] : null;
}

/**
 * Extract an attribute value from an HTML opening tag.
 * @param {string} tag
 * @param {string} attr
 * @returns {string | null}
 */
function getTagAttribute(tag, attr) {
	const escaped = attr.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
	const match = tag.match(new RegExp(`\\b${escaped}="([^"]*)"`));
	return match ? match[1] : null;
}

test('GET /settings sets WCAG 2.2 H98 autocomplete attributes on all IMAP credential inputs', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-settings-imap-autocomplete-'));
	const emailWorkerDir = path.join(dataDir, 'email-worker');
	const accountsPath = path.join(emailWorkerDir, 'accounts.json');

	await mkdir(emailWorkerDir, { recursive: true });
	await writeFile(
		accountsPath,
		JSON.stringify(
			[
				{
					name: 'Work Mailbox',
					host: 'imap.example.com',
					port: 993,
					ssl: true,
					user: 'alice@example.com',
					password: 'canary-imap-password',
					folder: 'INBOX'
				}
			],
			null,
			2
		)
	);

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
			MEMORY_DASHBOARD_PASSWORD: PASSWORD
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc);

		const htmlRes = await fetch(`${baseUrl}/settings`, { headers: { authorization: authHeader } });
		assert.equal(htmlRes.status, 200, `Expected 200 from /settings; stderr=${stderr}`);
		const html = await htmlRes.text();

		const expectedInputs = [
			{ id: 'euser-work-mailbox-0', autocomplete: 'username' },
			{ id: 'epw-work-mailbox-0', autocomplete: 'new-password' },
			{ id: 'new-euser', autocomplete: 'username' },
			{ id: 'new-epw', autocomplete: 'current-password' }
		];

		for (const { id, autocomplete } of expectedInputs) {
			const tag = findInputTagById(html, id);
			assert.ok(tag, `Expected <input id="${id}"> to be rendered on /settings`);
			assert.equal(
				getTagAttribute(tag, 'autocomplete'),
				autocomplete,
				`Expected <input id="${id}"> to have autocomplete="${autocomplete}", got tag: ${tag}`
			);
		}
	} finally {
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
