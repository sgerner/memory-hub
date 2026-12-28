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
const PASSWORD = 'settings-token-labels-test-password';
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
 * Extract the inner text of a <label for="..."> element.
 * @param {string} html
 * @param {string} forId
 */
function getLabelText(html, forId) {
	const escaped = forId.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
	const match = html.match(new RegExp(`<label\\b[^>]*\\bfor="${escaped}"[^>]*>([^<]+)</label>`));
	return match ? match[1].trim() : null;
}

test('GET /settings exposes semantic grouping, unique labels, and button names for the token form', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-settings-tokens-test-'));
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

		// 1. Provider keys are entered in the provider picker, so GitHub's is the only separate token form.
		assert.equal(getLabelText(html, 'gh-token'), 'Personal access token');
		assert.ok(!html.includes('llm_api_key'), 'Enrichment must not have separate token forms');

		// 2. GitHub token form grouping via aria-labelledby and fieldset/legend.
		assert.match(
			html,
			/<h3\b[^>]*\bid="github-integration-title"[^>]*>\s*GitHub Integration\s*<\/h3>/,
			'GitHub Integration heading must have id="github-integration-title"'
		);
		assert.match(
			html,
			/<form\b[^>]*\baction="\?\/secret"[^>]*\baria-labelledby="github-integration-title"[^>]*>/,
			'GitHub token form must reference github-integration-title via aria-labelledby'
		);
		assert.match(
			html,
			/<legend\b[^>]*>\s*GitHub access token\s*<\/legend>/,
			'GitHub token form must include a legend for GitHub access token'
		);

		// 3. The token form must have unique Save and Clear accessible names starting with Save / Clear.
		const expectedButtonLabels = [
			'Save GitHub access token',
			'Clear GitHub access token'
		];

		for (const ariaLabel of expectedButtonLabels) {
			const escaped = ariaLabel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
			const matches = html.match(new RegExp(`<button\\b[^>]*\\baria-label="${escaped}"[^>]*>`, 'g')) ?? [];
			assert.equal(matches.length, 1, `Expected exactly one button with aria-label="${ariaLabel}"`);
		}

		// Verify the secret form is wrapped in a <fieldset>.
		const secretFormMatches = [...html.matchAll(/<form\b[^>]*\baction="\?\/secret"[^>]*>([\s\S]*?)<\/form>/g)];
		assert.equal(secretFormMatches.length, 1, 'Expected 1 secret form on /settings');
		for (const [, formBody] of secretFormMatches) {
			assert.ok(formBody.includes('<fieldset'), 'Each secret form must contain a <fieldset>');
			assert.ok(formBody.includes('<legend'), 'Each secret form must contain a <legend>');
		}
	} finally {
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
