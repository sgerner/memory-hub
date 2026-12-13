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

async function waitForServer(baseUrl, proc) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) throw new Error(`Dashboard exited early with code ${proc.exitCode}`);
		try {
			const res = await fetch(`${baseUrl}/`);
			if (res.ok) return;
		} catch {
			// still starting
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server');
}

const agentMemory = {
	category: 'agent',
	id: 'mem-1',
	document:
		'# Decision\n\n<script>alert(1)</script> **bold** [bad](javascript:alert(1)) [ok](https://example.com/page)',
	metadata: {
		memory_kind: 'decision',
		source: 'test',
		recorded_at: '2026-12-09T18:30:00Z',
		lifecycle_status: 'archived',
		archived_at: '2026-12-11T14:14:00Z',
		archive_reason: 'Superseded by updated policy',
		superseded_by_category: 'agent',
		superseded_by_id: 'mem-2',
		supersedes_id: 'mem-0'
	}
};
const emailMemory = {
	category: 'emails',
	id: 'e1',
	document: 'Latest email body.',
	metadata: { subject: 'Friday deploy', sender: 'Alice <alice@example.com>', recorded_at: '2026-12-10T09:00:00Z' }
};

function startFakeGateway(port) {
	const server = createServer((req, res) => {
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
		if (pathname === '/v1/recall') return send(200, { results: [agentMemory] });
		if (pathname === '/v1/memories/agent/mem-1/restore' && req.method === 'POST') {
			agentMemory.metadata.lifecycle_status = 'active';
			agentMemory.metadata.restored_at = '2026-12-12T10:00:00Z';
			agentMemory.metadata.restore_reason = 'Audit restore';
			return send(200, { success: true, memory: agentMemory });
		}
		if (pathname === '/v1/memories/agent/mem-1') return send(200, agentMemory);
		if (pathname === '/v1/memories/agent') return send(200, { memories: [agentMemory] });
		if (pathname === '/v1/memories/emails/e1/thread') {
			return send(200, {
				total: 25,
				partial: true,
				messages: [
					{ id: 'e0', document: 'Earlier thread body', metadata: { subject: 'Re: Friday deploy', sender: 'Bob <bob@example.com>' } }
				]
			});
		}
		if (pathname === '/v1/memories/emails/e1/attachments') return send(503, { detail: 'attachments down' });
		if (pathname === '/v1/memories/emails/e1') return send(200, emailMemory);
		return send(404, { detail: `Unexpected: ${pathname}` });
	});
	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

test('reader renders safe markdown, home links to it, and email extras degrade', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-reader-test-'));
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
			MEMORY_GATEWAY_TOKEN: 'test-gateway-token',
			// Reader routes are auth-gated by the dashboard hook; trust the
			// local test proxy instead of requiring a password.
			MEMORY_ORIGINAL_CATEGORIES: 'emails', MEMORY_READER_TRUST_PROXY: 'true'
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});
	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc);

		// Records list links to the reader and to superseded_by replacement.
		const homeRes = await fetch(`${baseUrl}/`);
		assert.equal(homeRes.status, 200, stderr);
		const home = await homeRes.text();
		assert.ok(home.includes('href="/memories/agent/mem-1"'), 'list should link to the reader');
		assert.ok(home.includes('href="/memories/agent/mem-2"'), 'list should link to replacement memory');

		// Recall results link to the reader too.
		const form = new URLSearchParams({ query: 'decision', category: '' });
		const recallRes = await fetch(`${baseUrl}/?/recall`, {
			method: 'POST',
			headers: { 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: form.toString()
		});
		assert.equal(recallRes.status, 200, `recall action failed; stderr=${stderr}`);
		// Without a browser, SvelteKit answers form actions with JSON data;
		// the result set flows into the same memoryHref anchor used by the
		// server-rendered list (asserted above and statically below).
		const recallBody = await recallRes.text();
		assert.ok(recallBody.includes('mem-1'), 'recall should return the matching memory');
		const { readFile } = await import('node:fs/promises');
		const homeSource = await readFile(path.join(dashboardDir, 'src/routes/+page.svelte'), 'utf-8');
		const linkUses = homeSource.split('memoryHref(memory.category, memory.id)').length - 1;
		assert.ok(linkUses >= 2, `expected reader links in both recall and list, found ${linkUses}`);

		// Agent reader: markdown rendered safely, provenance + copy without an original.
		const readerRes = await fetch(`${baseUrl}/memories/agent/mem-1`);
		assert.equal(readerRes.status, 200, stderr);
		const reader = await readerRes.text();
		assert.ok(reader.includes('&lt;script>'), 'raw HTML must be escaped text');
		assert.ok(!reader.includes('<script>alert(1)</script>'), 'raw HTML must not execute');
		assert.ok(!reader.includes('href="javascript:'), 'unsafe link schemes must be dropped');
		assert.ok(reader.includes('href="https://example.com/page"'), 'safe links kept');
		assert.ok(reader.includes('<strong>bold</strong>'), 'markdown bold rendered');
		assert.ok(reader.includes('decision'), 'provenance shown');
		assert.ok(reader.includes('copy link'), 'copy link action shown');
		assert.ok(reader.includes('href="/memories/agent/mem-2"'), 'sidebar should link to Superseded by target');
		assert.ok(reader.includes('href="/memories/agent/mem-0"'), 'sidebar should link to Supersedes target');
		assert.ok(reader.includes('Superseded by updated policy'), 'sidebar should include archive reason');
		assert.ok(reader.includes('formaction="?/restore"'), 'archived reader should expose restore action');
		assert.ok(!reader.includes('href="/memories/agent/mem-1/original"'), 'no original for agent notes');

		// Submitting restore updates lifecycle status and reflects active on reload.
		const restoreRes = await fetch(`${baseUrl}/memories/agent/mem-1?/restore`, {
			method: 'POST',
			headers: { 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: new URLSearchParams({ reason: 'Audit restore' }).toString()
		});
		assert.equal(restoreRes.status, 200, `restore action failed; stderr=${stderr}`);
		const reloadedRes = await fetch(`${baseUrl}/memories/agent/mem-1`);
		assert.equal(reloadedRes.status, 200, stderr);
		const reloaded = await reloadedRes.text();
		assert.ok(reloaded.includes('formaction="?/archive"'), 'reloaded active reader should expose archive action');
		assert.ok(reloaded.includes('Audit restore'), 'reloaded reader should show restore reason');

		// Email reader: thread preview + pagination survive attachments failure.
		const emailRes = await fetch(`${baseUrl}/memories/emails/e1`);
		assert.equal(emailRes.status, 200, stderr);
		const email = await emailRes.text();
		assert.ok(email.includes('Latest email body.'), 'email body shown');
		assert.ok(email.includes('Earlier thread body'), 'thread preview shown');
		assert.ok(email.includes('partial'), 'partial thread notice shown');
		assert.ok(email.includes('?thread_offset=10'), 'thread next page link shown');
		assert.ok(email.includes('href="/memories/emails/e1/original"'), 'email original link shown');
		assert.ok(email.includes('Attachments are unavailable'), 'attachments degrade gracefully');
		assert.ok(email.includes('href="/memories/emails/e0"'), 'thread message links to its reader');
	} finally {
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
