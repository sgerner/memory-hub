import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const MAIL_TOKEN = 'mail-admin-aria-test-token';
const GATEWAY_TOKEN = 'dashboard-gateway-aria-test-token';
const PASSWORD = 'aria-test-password-123';
const authHeader = 'Basic ' + Buffer.from(`memory:${PASSWORD}`).toString('base64');

const LONG_TAIL_MARKER = 'UNIQUE_TAIL_BEYOND_120_CHARS';
const LONG_MEMORY_DOCUMENT =
	'Memory entry text designed to exceed the old one hundred and twenty character truncation boundary by a wide margin so speech users can speak any visible words. ' +
	LONG_TAIL_MARKER;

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

function startFakeGateway(port) {
	const longMemory = {
		category: 'agent',
		id: 'mem-long',
		document: LONG_MEMORY_DOCUMENT,
		metadata: {
			memory_kind: 'fact',
			source: 'test',
			recorded_at: '2026-12-12T10:00:00Z',
			lifecycle_status: 'active'
		}
	};

	const server = createServer((req, res) => {
		const chunks = [];
		req.on('data', (chunk) => chunks.push(chunk));
		req.on('end', () => {
			const url = new URL(req.url ?? '/', 'http://gateway.test');
			const send = (status, body) => {
				res.writeHead(status, { 'Content-Type': 'application/json' });
				res.end(JSON.stringify(body));
			};
			const pathname = url.pathname;

			if (pathname === '/v1/queue-status') {
				return send(200, {
					totals: { embedding_pending: 0, enrichment_pending: 0 },
					categories: {},
					generated_at: '2026-12-12T00:00:00Z'
				});
			}
			if (pathname === '/v1/memories/agent') {
				return send(200, { memories: [longMemory] });
			}
			if (pathname.startsWith('/v1/memories/')) {
				return send(200, { memories: [] });
			}
			if (pathname === '/v1/recall') {
				return send(200, { results: [longMemory] });
			}
			if (pathname === '/v1/mail/accounts') {
				return send(200, { accounts: ['work'] });
			}
			if (pathname === '/v1/mail/list') {
				return send(200, {
					messages: [
						{
							memory_id: 'e-flagged',
							uid: 101,
							subject: 'Quarterly review',
							sender: 'Alice <alice@example.com>',
							date: '2026-12-12T10:00:00Z',
							flags: ['\\Seen', '\\Flagged']
						},
						{
							memory_id: 'e-unflagged',
							uid: 100,
							subject: 'Weekly sync',
							sender: 'Bob <bob@example.com>',
							date: '2026-12-12T09:00:00Z',
							flags: []
						}
					],
					next_before_uid: null
				});
			}
			if (pathname === '/v1/mail/history') {
				return send(200, { actions: [] });
			}
			return send(404, { detail: `Unexpected: ${pathname}` });
		});
	});
	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

async function stop(proc) {
	if (proc.exitCode !== null) return;
	proc.kill('SIGTERM');
	await new Promise((resolve) => proc.once('exit', resolve));
}

test('ARIA labels and toggle attributes comply with WCAG 2.2 SC 2.5.3 and 4.1.2 on /mail, /, and /access', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-aria-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const gateway = await startFakeGateway(gatewayPort);
	const baseUrl = `http://127.0.0.1:${dashboardPort}`;
	const proc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(dashboardPort),
			ORIGIN: baseUrl,
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
			MEMORY_GATEWAY_TOKEN: GATEWAY_TOKEN,
			MEMORY_MAIL_ADMIN_TOKEN: MAIL_TOKEN,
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

		// 1. /mail: seen and flagged buttons omit aria-pressed, and flagged button uses "Unflag: <subject>".
		const mailRes = await fetch(`${baseUrl}/mail`, { headers: { authorization: authHeader } });
		assert.equal(mailRes.status, 200, `GET /mail failed; stderr=${stderr}`);
		const mailHtml = await mailRes.text();

		assert.ok(!mailHtml.includes('aria-pressed='), '/mail action buttons must not render aria-pressed');
		assert.ok(!mailHtml.includes('Remove flag:'), '/mail flagged button must not use "Remove flag:"');
		assert.match(
			mailHtml,
			/<a[^>]*aria-label="Read message: Quarterly review"[^>]*>\s*read message\s*<\/a>/,
			'indexed message renders Read message link with contextual aria-label'
		);
		assert.match(
			mailHtml,
			/<a[^>]*aria-label="Reply: Quarterly review"[^>]*>\s*reply\s*<\/a>/,
			'indexed message renders Reply link with contextual aria-label'
		);
		assert.match(
			mailHtml,
			/<a[^>]*aria-label="Read message: Weekly sync"[^>]*>\s*read message\s*<\/a>/,
			'second indexed message renders Read message link with contextual aria-label'
		);
		assert.match(
			mailHtml,
			/<a[^>]*aria-label="Reply: Weekly sync"[^>]*>\s*reply\s*<\/a>/,
			'second indexed message renders Reply link with contextual aria-label'
		);
		assert.match(
			mailHtml,
			/<button[^>]*aria-label="Mark unseen: Quarterly review"[^>]*>\s*mark unseen\s*<\/button>/,
			'seen message renders Mark unseen button without aria-pressed'
		);
		assert.match(
			mailHtml,
			/<button[^>]*aria-label="Unflag: Quarterly review"[^>]*>\s*unflag\s*<\/button>/,
			'flagged message renders Unflag button whose aria-label starts with visible text'
		);
		assert.match(
			mailHtml,
			/<button[^>]*aria-label="Mark seen: Weekly sync"[^>]*>\s*mark seen\s*<\/button>/,
			'unseen message renders Mark seen button without aria-pressed'
		);
		assert.match(
			mailHtml,
			/<button[^>]*aria-label="Flag: Weekly sync"[^>]*>\s*flag\s*<\/button>/,
			'unflagged message renders Flag button without aria-pressed'
		);

		// 2. /: memory entry links omit aria-label and expose full document text in both Recent memories and Recall results.
		const homeRes = await fetch(`${baseUrl}/`, { headers: { authorization: authHeader } });
		assert.equal(homeRes.status, 200, `GET / failed; stderr=${stderr}`);
		const homeHtml = await homeRes.text();

		assert.ok(!homeHtml.includes('Read source:'), 'home memory link must not render truncated "Read source:" aria-label');
		const recentLinkMatch = homeHtml.match(/<a\b[^>]*href="\/memories\/agent\/mem-long"[^>]*>([\s\S]*?)<\/a>/);
		assert.ok(recentLinkMatch, 'expected memory entry link in Recent memories');
		assert.ok(!/aria-label=/i.test(recentLinkMatch[0]), 'Recent memories link must omit aria-label');
		assert.ok(
			recentLinkMatch[1].includes(LONG_TAIL_MARKER),
			'Recent memories link text must include full document beyond 120 characters'
		);

		const recallRes = await fetch(`${baseUrl}/?/recall`, {
			method: 'POST',
			headers: {
				accept: 'text/html',
				'content-type': 'application/x-www-form-urlencoded',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({ query: 'truncation boundary', category: '' }).toString()
		});
		assert.equal(recallRes.status, 200, `POST /?/recall failed; stderr=${stderr}`);
		const recallHtml = await recallRes.text();
		assert.ok(!recallHtml.includes('Read source:'), 'recall results memory link must not render "Read source:" aria-label');
		const allMemoryLinks = [...recallHtml.matchAll(/<a\b[^>]*href="\/memories\/agent\/mem-long"[^>]*>([\s\S]*?)<\/a>/g)];
		assert.ok(allMemoryLinks.length >= 2, 'expected memory entry links in both Recall results and Recent memories');
		for (const match of allMemoryLinks) {
			assert.ok(!/aria-label=/i.test(match[0]), 'every memory entry link must omit aria-label');
			assert.ok(match[1].includes(LONG_TAIL_MARKER), 'every memory entry link must contain untruncated text');
		}

		// 3. /access: renders all 5 copy buttons with matching idle aria-labels and retains role="status" live region.
		const accessRes = await fetch(`${baseUrl}/access`, { headers: { authorization: authHeader } });
		assert.equal(accessRes.status, 200, `GET /access failed; stderr=${stderr}`);
		const accessHtml = await accessRes.text();

		assert.match(
			accessHtml,
			/<span[^>]*role="status"[^>]*aria-live="polite"[^>]*>/,
			'/access must retain the polite role="status" live region'
		);

		const expectedIdleLabels = [
			'Copy gateway bearer token',
			'Copy Operator CLI snippet',
			'Copy Agent Plugins snippet',
			'Copy Remote MCP snippet',
			'Copy system instructions'
		];
		for (const label of expectedIdleLabels) {
			const escaped = label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
			assert.match(
				accessHtml,
				new RegExp(`<button[^>]*aria-label="${escaped}"[^>]*>(?:(?!</button>)[\\s\\S])*?<span>copy</span>(?:<!--[^>]*-->|\\s)*</button>`),
				`/access idle copy button should pair aria-label="${label}" with visible "copy"`
			);
		}

		// Verify all three copy button template blocks dynamically switch aria-label from "Copy" to "Copied".
		const accessSource = await readFile(
			path.join(dashboardDir, 'src', 'routes', 'access', '+page.svelte'),
			'utf8'
		);
		assert.match(
			accessSource,
			/aria-label=\{copiedId === 'token' \? 'Copied gateway bearer token' : 'Copy gateway bearer token'\}/,
			'gateway token copy button must switch aria-label to Copied when copiedId === token'
		);
		assert.match(
			accessSource,
			/aria-label=\{`\$\{copiedId === intg\.codeId \? 'Copied' : 'Copy'\} \$\{intg\.label\} snippet`\}/,
			'integration snippet copy buttons must switch aria-label to Copied when copiedId === intg.codeId'
		);
		assert.match(
			accessSource,
			/aria-label=\{copiedId === 'instructions' \? 'Copied system instructions' : 'Copy system instructions'\}/,
			'system instructions copy button must switch aria-label to Copied when copiedId === instructions'
		);
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
