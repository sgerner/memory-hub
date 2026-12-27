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

test('GET /settings exposes semantic grouping, unique labels, descriptions, and button names for all token forms', async () => {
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

		// 1. Enrichment token inputs must have unique visible/programmatic labels (never duplicate "New value").
		const primaryLabel = getLabelText(html, 'secret-llm_api_key');
		const fallbackLabel = getLabelText(html, 'secret-fallback_llm_api_key');
		const githubLabel = getLabelText(html, 'gh-token');

		assert.equal(primaryLabel, 'New primary enrichment token');
		assert.equal(fallbackLabel, 'New fallback enrichment token');
		assert.equal(githubLabel, 'Personal access token');
		assert.notEqual(primaryLabel, fallbackLabel, 'Enrichment token labels must be unique');
		assert.ok(!/>\s*New value\s*</.test(html), 'Static duplicate "New value" label must not be rendered');

		// 2. Enrichment token titles, descriptions, aria-labelledby, aria-describedby, and fieldset/legend grouping.
		const enrichmentTokens = [
			{ key: 'llm_api_key', label: 'Primary enrichment token' },
			{ key: 'fallback_llm_api_key', label: 'Fallback enrichment token' }
		];

		for (const token of enrichmentTokens) {
			assert.match(
				html,
				new RegExp(`<p\\b[^>]*\\bid="secret-${token.key}-title"[^>]*>\\s*${token.label}\\s*</p>`),
				`Missing title id for ${token.key}`
			);
			assert.match(
				html,
				new RegExp(`<p\\b[^>]*\\bid="secret-${token.key}-desc"[^>]*>`),
				`Missing description id for ${token.key}`
			);
			assert.match(
				html,
				new RegExp(`<form\\b[^>]*\\baction="\\?/secret"[^>]*\\baria-labelledby="secret-${token.key}-title"[^>]*>`),
				`Form for ${token.key} must reference its title via aria-labelledby`
			);
			assert.match(
				html,
				new RegExp(`<legend\\b[^>]*>\\s*${token.label}\\s*</legend>`),
				`Fieldset legend missing for ${token.key}`
			);
			assert.match(
				html,
				new RegExp(`<input\\b[^>]*\\bid="secret-${token.key}"[^>]*\\baria-describedby="secret-${token.key}-desc"[^>]*>`),
				`Input for ${token.key} must reference its description via aria-describedby`
			);
		}

		// 3. GitHub token form grouping via aria-labelledby and fieldset/legend.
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

		// 4. All three token forms must have unique Save and Clear accessible names starting with Save / Clear.
		const expectedButtonLabels = [
			'Save Primary enrichment token',
			'Clear Primary enrichment token',
			'Save Fallback enrichment token',
			'Clear Fallback enrichment token',
			'Save GitHub access token',
			'Clear GitHub access token'
		];

		for (const ariaLabel of expectedButtonLabels) {
			const escaped = ariaLabel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
			const matches = html.match(new RegExp(`<button\\b[^>]*\\baria-label="${escaped}"[^>]*>`, 'g')) ?? [];
			assert.equal(matches.length, 1, `Expected exactly one button with aria-label="${ariaLabel}"`);
		}

		// Verify all three secret forms are wrapped in <fieldset> elements.
		const secretFormMatches = [...html.matchAll(/<form\b[^>]*\baction="\?\/secret"[^>]*>([\s\S]*?)<\/form>/g)];
		assert.equal(secretFormMatches.length, 3, 'Expected 3 secret forms on /settings');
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
