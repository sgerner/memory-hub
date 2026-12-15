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

const OVERFLOW_VIEWS = [
	'People',
	'Projects',
	'Library',
	'Timeline',
	'Opportunities',
	'Research',
	'Agents',
	'Approvals',
	'History'
];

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

function spawnDashboard({ port, dataDir }) {
	const baseUrl = `http://127.0.0.1:${port}`;
	const env = {
		...process.env,
		HOST: '127.0.0.1',
		PORT: String(port),
		ORIGIN: baseUrl,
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

function extractNavHtml(html) {
	const match = html.match(/<nav[^>]*aria-label="Personal workspace"[^>]*>[\s\S]*?<\/nav>/);
	assert.ok(match, 'expected Personal workspace navigation landmark');
	return match[0];
}

function extractDetailsHtml(navHtml) {
	const match = navHtml.match(/<details[^>]*>[\s\S]*?<\/details>/);
	assert.ok(match, 'expected native <details> disclosure menu inside Personal workspace nav');
	return match[0];
}

test('personal hub renders native details disclosure menu instead of auto-navigating select', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-personal-nav-test-'));
	const dashboardPort = await getFreePort();
	const { proc, baseUrl, stderr } = spawnDashboard({ port: dashboardPort, dataDir });

	try {
		await waitForServer(baseUrl, proc, { authorization: authHeader });

		// Default /personal (Today)
		const todayRes = await fetch(`${baseUrl}/personal`, { headers: { authorization: authHeader } });
		assert.equal(todayRes.status, 200, `GET /personal failed; stderr=${stderr()}`);
		const todayHtml = await todayRes.text();
		const todayNav = extractNavHtml(todayHtml);
		const todayDetails = extractDetailsHtml(todayNav);

		assert.ok(
			!todayHtml.includes('aria-label="More personal views"'),
			'must not render the auto-navigating <select aria-label="More personal views">'
		);
		assert.ok(!/<select\b[^>]*onchange=/i.test(todayNav), 'nav must not contain an onchange select handler');
		assert.ok(!todayNav.includes('<select'), 'Personal workspace nav must not contain any <select> element');

		// Primary Today link is active; summary shows "More views" without primary highlight.
		assert.match(
			todayNav,
			/<a[^>]*href="\/personal\?view=Today"[^>]*aria-current="page"[^>]*>Today<\/a>/,
			'Today link should have aria-current="page" on /personal'
		);
		const todaySummaryMatch = todayDetails.match(/<summary[^>]*>[\s\S]*?<\/summary>/);
		assert.ok(todaySummaryMatch, 'expected <summary> inside <details>');
		assert.ok(todaySummaryMatch[0].includes('More views'), 'summary should display "More views" on Today');
		assert.ok(
			!todaySummaryMatch[0].includes('preset-filled-primary-500'),
			'summary should not use primary highlight when a primary view is active'
		);

		// All 9 overflow views are rendered as native links inside <details>, none active on Today.
		for (const view of OVERFLOW_VIEWS) {
			const linkRegex = new RegExp(`<a[^>]*href="/personal\\?view=${view}"[^>]*>${view}</a>`);
			assert.match(todayDetails, linkRegex, `expected overflow link for ${view} inside <details>`);
			const activeLinkRegex = new RegExp(`<a[^>]*href="/personal\\?view=${view}"[^>]*aria-current="page"`);
			assert.doesNotMatch(todayDetails, activeLinkRegex, `${view} should not be active on Today`);
		}

		// Overflow view: /personal?view=People
		const peopleRes = await fetch(`${baseUrl}/personal?view=People`, {
			headers: { authorization: authHeader }
		});
		assert.equal(peopleRes.status, 200, `GET /personal?view=People failed; stderr=${stderr()}`);
		const peopleHtml = await peopleRes.text();
		const peopleNav = extractNavHtml(peopleHtml);
		const peopleDetails = extractDetailsHtml(peopleNav);

		assert.ok(!peopleNav.includes('<select'), 'Personal workspace nav must not contain <select> on People view');

		const peopleSummaryMatch = peopleDetails.match(/<summary[^>]*>[\s\S]*?<\/summary>/);
		assert.ok(peopleSummaryMatch, 'expected <summary> inside <details> on People view');
		assert.ok(peopleSummaryMatch[0].includes('People'), 'summary should display active overflow view name');
		assert.ok(
			peopleSummaryMatch[0].includes('preset-filled-primary-500'),
			'summary should be highlighted with preset-filled-primary-500 when an overflow view is active'
		);

		assert.match(
			peopleDetails,
			/<a[^>]*href="\/personal\?view=People"[^>]*aria-current="page"[^>]*>People<\/a>/,
			'People overflow link should have aria-current="page"'
		);
		assert.doesNotMatch(
			peopleNav,
			/<a[^>]*href="\/personal\?view=Today"[^>]*aria-current="page"/,
			'Today should not be marked active on People view'
		);

		// Unknown view falls back to Today with "More views" summary.
		const unknownRes = await fetch(`${baseUrl}/personal?view=DoesNotExist`, {
			headers: { authorization: authHeader }
		});
		assert.equal(unknownRes.status, 200, `GET /personal?view=DoesNotExist failed; stderr=${stderr()}`);
		const unknownHtml = await unknownRes.text();
		const unknownNav = extractNavHtml(unknownHtml);
		const unknownDetails = extractDetailsHtml(unknownNav);
		const unknownSummaryMatch = unknownDetails.match(/<summary[^>]*>[\s\S]*?<\/summary>/);
		assert.ok(unknownSummaryMatch, 'expected <summary> on unknown view fallback');
		assert.ok(
			unknownSummaryMatch[0].includes('More views'),
			'summary should stay "More views" when unknown view falls back to Today'
		);
		assert.match(
			unknownNav,
			/<a[^>]*href="\/personal\?view=Today"[^>]*aria-current="page"[^>]*>Today<\/a>/,
			'Today should remain active when unknown view falls back'
		);
	} finally {
		await stop(proc);
		await rm(dataDir, { recursive: true, force: true });
	}
});
