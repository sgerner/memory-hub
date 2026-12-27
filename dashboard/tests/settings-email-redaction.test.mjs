import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');
const PASSWORD = 'settings-email-redaction-test-password';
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

test('GET /settings and /settings/__data.json strip IMAP passwords while preserving server-side password edits', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-settings-test-'));
	const emailWorkerDir = path.join(dataDir, 'email-worker');
	const accountsPath = path.join(emailWorkerDir, 'accounts.json');
	const canaryPassword = 'CANARY_IMAP_SECRET_9f2a8c4e';
	const extraSecret = 'CANARY_EXTRA_TOKEN_7b1d3e5f';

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
					password: canaryPassword,
					folder: 'INBOX',
					unexpected_secret: extraSecret
				},
				{
					name: 'No Password Account',
					host: 'imap.nopass.example',
					port: 143,
					ssl: false,
					user: 'bob@example.com',
					password: '',
					folder: null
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

		// 1. Verify HTML response includes account metadata and never leaks secrets.
		const htmlRes = await fetch(`${baseUrl}/settings`, { headers: { authorization: authHeader } });
		assert.equal(htmlRes.status, 200);
		const html = await htmlRes.text();
		assert.ok(html.includes('Work Mailbox'), 'HTML should include configured account name');
		assert.ok(html.includes('No Password Account'), 'HTML should include second account name');
		assert.ok(!html.includes(canaryPassword), 'HTML must not contain IMAP password');
		assert.ok(!html.includes(extraSecret), 'HTML must not contain unexpected extra secret fields');

		// 2. Verify __data.json includes redacted metadata + hasPassword and never leaks secrets.
		const dataRes = await fetch(`${baseUrl}/settings/__data.json`, { headers: { authorization: authHeader } });
		assert.equal(dataRes.status, 200);
		const dataText = await dataRes.text();
		assert.ok(dataText.includes('Work Mailbox'), '__data.json should include configured account name');
		assert.ok(dataText.includes('hasPassword'), '__data.json should include hasPassword field');
		assert.ok(!dataText.includes(canaryPassword), '__data.json must not contain IMAP password');
		assert.ok(!dataText.includes(extraSecret), '__data.json must not contain unexpected extra secret fields');
		assert.ok(!dataText.includes('"password"'), '__data.json must not serialize a password key');

		// 3. Verify saving an existing account with a blank password preserves existing?.password on disk.
		const form = new URLSearchParams({
			mode: 'save',
			original_name: 'Work Mailbox',
			name: 'Work Mailbox',
			host: 'imap.updated.example.com',
			port: '993',
			ssl: 'on',
			user: 'alice@example.com',
			folder: 'Archive',
			password: ''
		});
		const postRes = await fetch(`${baseUrl}/settings?/email_account`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				origin: baseUrl,
				authorization: authHeader
			},
			body: form.toString()
		});
		assert.equal(postRes.status, 200, `Expected 200 from email_account action; stderr=${stderr}`);

		const persisted = JSON.parse(await readFile(accountsPath, 'utf-8'));
		const updated = persisted.find((/** @type {{ name: string }} */ a) => a.name === 'Work Mailbox');
		assert.ok(updated, 'Updated account should exist in accounts.json');
		assert.equal(updated.host, 'imap.updated.example.com');
		assert.equal(updated.folder, 'Archive');
		assert.equal(updated.password, canaryPassword, 'Blank password submission must preserve existing password');

		// 4. Verify subsequent load still does not leak the preserved password.
		const afterDataRes = await fetch(`${baseUrl}/settings/__data.json`, { headers: { authorization: authHeader } });
		assert.equal(afterDataRes.status, 200);
		const afterDataText = await afterDataRes.text();
		assert.ok(afterDataText.includes('imap.updated.example.com'));
		assert.ok(!afterDataText.includes(canaryPassword), 'Preserved password must not leak after update');
	} finally {
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
