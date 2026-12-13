import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const CHROMIUM_CANDIDATES = [
	process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
	'/usr/bin/google-chrome',
	'/usr/bin/google-chrome-stable',
	'/usr/bin/chromium',
	'/usr/bin/chromium-browser'
].filter(Boolean);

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
 * Wait until the dashboard HTTP server responds on /access.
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
			const res = await fetch(`${baseUrl}/access`);
			if (res.ok) return;
		} catch {
			// Server still starting up.
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server to start');
}

function resolveChromiumExecutable() {
	for (const candidate of CHROMIUM_CANDIDATES) {
		if (candidate && existsSync(candidate)) {
			return candidate;
		}
	}
	return undefined;
}

test('/access reflows within a 320x800 viewport without horizontal overflow or clipped controls', async () => {
	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const proc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_GATEWAY_TOKEN: 'test_gateway_token_reflow_check'
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	/** @type {import('playwright-core').Browser | null} */
	let browser = null;

	try {
		await waitForServer(baseUrl, proc);

		const executablePath = resolveChromiumExecutable();
		browser = await chromium.launch({
			headless: true,
			args: ['--no-sandbox'],
			...(executablePath ? { executablePath } : {})
		});

		const page = await browser.newPage({ viewport: { width: 320, height: 800 } });
		await page.goto(`${baseUrl}/access`, { waitUntil: 'networkidle' });
		await page.waitForTimeout(350);

		const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);
		assert.ok(
			scrollWidth <= 320,
			`Expected document.documentElement.scrollWidth <= 320, got ${scrollWidth} (stderr=${stderr})`
		);

		const copyInstructionsBtn = page.locator('button[aria-label="Copy system instructions"]');
		const copyBtnBox = await copyInstructionsBtn.boundingBox();
		assert.ok(copyBtnBox, 'System Instructions copy button must have a bounding box');
		assert.ok(
			copyBtnBox.x >= 0 && copyBtnBox.x + copyBtnBox.width <= 320,
			`Expected System Instructions copy button within 0..320px, got left=${copyBtnBox.x}, right=${copyBtnBox.x + copyBtnBox.width}`
		);

		await copyInstructionsBtn.focus();
		await page.waitForFunction(() => {
			const btn = document.querySelector('button[aria-label="Copy system instructions"]');
			return btn !== null && Number.parseFloat(getComputedStyle(btn).opacity) === 1;
		});

		const lifecycleHeading = page.getByRole('heading', { name: 'Memory Lifecycle Rules' });
		const lifecycleHeadingBox = await lifecycleHeading.boundingBox();
		assert.ok(lifecycleHeadingBox, 'Memory Lifecycle Rules heading must have a bounding box');
		assert.ok(
			lifecycleHeadingBox.x >= 0 && lifecycleHeadingBox.x + lifecycleHeadingBox.width <= 320,
			`Expected Memory Lifecycle Rules heading right <= 320, got ${lifecycleHeadingBox.x + lifecycleHeadingBox.width}`
		);

		const ruleHeadings = await page.evaluate(() => {
			const heading = Array.from(document.querySelectorAll('h2')).find((el) =>
				el.textContent?.includes('Memory Lifecycle Rules')
			);
			const container = heading?.parentElement;
			if (!container) return [];
			return Array.from(container.querySelectorAll('ol li p:first-of-type')).map((el) => {
				const rect = el.getBoundingClientRect();
				return { text: el.textContent?.trim() ?? '', left: rect.left, right: rect.right };
			});
		});
		assert.ok(ruleHeadings.length >= 4, 'Expected Memory Lifecycle Rules entries to render');
		for (const item of ruleHeadings) {
			assert.ok(
				item.left >= 0 && item.right <= 320,
				`Expected lifecycle rule "${item.text}" right <= 320, got ${item.right}`
			);
		}

		const codeBlocks = await page.evaluate(() =>
			Array.from(document.querySelectorAll('pre.access-code-block')).map((el) => {
				const rect = el.getBoundingClientRect();
				return {
					ariaLabel: el.getAttribute('aria-label'),
					role: el.getAttribute('role'),
					tabindex: el.getAttribute('tabindex'),
					left: rect.left,
					right: rect.right
				};
			})
		);
		assert.ok(codeBlocks.length >= 4, 'Expected integration and system instruction <pre> blocks');
		for (const block of codeBlocks) {
			assert.equal(block.tabindex, '0', `Expected tabindex="0" on ${block.ariaLabel}`);
			assert.equal(block.role, 'region', `Expected role="region" on ${block.ariaLabel}`);
			assert.ok(block.ariaLabel, 'Expected aria-label on scrollable <pre> block');
			assert.ok(
				block.left >= 0 && block.right <= 320,
				`Expected <pre> "${block.ariaLabel}" right <= 320, got ${block.right}`
			);
		}
	} finally {
		if (browser) {
			await browser.close();
		}
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
	}
});
