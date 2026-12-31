import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { Session } from 'node:inspector/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { render } from 'svelte/server';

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

const fullTailMarker = 'FULL_DOCUMENT_TAIL_BEYOND_PREVIEW_LIMIT';
const agentMemory = {
	category: 'agent',
	id: 'mem-1',
	document:
		'# Decision\n\n<script>alert(1)</script> **bold** [bad](javascript:alert(1)) [ok](https://example.com/page)\n\n```js\nconst wideLine = "abcdefghijklmnopqrstuvwxyz0123456789";\n```\n\n| Key | Value |\n| --- | --- |\n| status | active |\n\n' +
		'Detail line for preview truncation check. '.repeat(50) +
		`\n\n${fullTailMarker}`,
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
const archivedMemory = {
	category: 'agent',
	id: 'mem-archived',
	document: '# Archived Policy\n\nNon-superseded archived memory ready for restore.',
	metadata: {
		memory_kind: 'decision',
		source: 'test',
		recorded_at: '2026-12-09T18:30:00Z',
		lifecycle_status: 'archived',
		archived_at: '2026-12-11T14:14:00Z',
		archive_reason: 'Temporarily paused'
	}
};
// Superseded rows that are still active exist: they were restored before restore was rejected.
const activeSupersededMemory = {
	category: 'agent',
	id: 'mem-live',
	document: 'Superseded policy that was restored earlier.',
	metadata: {
		memory_kind: 'decision',
		source: 'test',
		recorded_at: '2026-12-09T18:30:00Z',
		lifecycle_status: 'active',
		superseded_by_category: 'agent',
		superseded_by_id: 'mem-2'
	}
};
const emailMemory = {
	category: 'emails',
	id: 'e1',
	document: 'Latest email body.',
	metadata: { subject: 'Friday deploy', sender: 'Alice <alice@example.com>', recorded_at: '2026-12-10T09:00:00Z' }
};
const documentMemory = {
	category: 'documents',
	id: 'doc-1',
	document: '# Quarterly Report\n\n**Summary** [ok](https://example.com/report)\n- Item 1',
	metadata: {
		title: 'Quarterly Report',
		file_path: 'reports/q4.txt',
		recorded_at: '2026-12-10T12:00:00Z',
		lifecycle_status: 'active'
	}
};
const deepQuoteMemory = {
	category: 'code',
	id: 'test-doc',
	document: '> '.repeat(5000) + 'marker',
	metadata: { source: 'test', recorded_at: '2026-12-11T09:00:00Z' }
};
const historyChainMemory = {
	category: 'agent',
	id: 'mem_auth_v1',
	document: 'Rotate API gateway tokens every 90 days.',
	metadata: {
		title: 'Authentication token rotation policy',
		memory_kind: 'decision',
		created_by: 'codex',
		recorded_at: '2026-10-12T00:00:00Z',
		lifecycle_status: 'archived',
		superseded_by_category: 'agent',
		superseded_by_id: 'mem_auth_v2'
	}
};

function startFakeGateway(port, options = {}) {
	const agentRecords = new Map([
		[agentMemory.id, structuredClone(agentMemory)],
		[archivedMemory.id, structuredClone(archivedMemory)],
		[activeSupersededMemory.id, structuredClone(activeSupersededMemory)]
	]);
	const supersededMemories = new Map();
	const supersedePayloads = [];
	const historyRequests = [];
	const server = createServer((req, res) => {
		const url = new URL(req.url ?? '/', 'http://gateway.test');
		const send = (status, body) => {
			res.writeHead(status, { 'Content-Type': 'application/json' });
			res.end(JSON.stringify(body));
		};
		const pathname = url.pathname;
		if (pathname.endsWith('/history')) {
			historyRequests.push(req.url ?? pathname);
		}
		if (pathname === '/v1/queue-status') {
			return send(200, {
				totals: { embedding_pending: 0, enrichment_pending: 0 },
				categories: {},
				generated_at: '2026-12-12T00:00:00Z'
			});
		}
		if (pathname === '/v1/recall') return send(200, { results: [agentRecords.get('mem-1')] });
		if (pathname === '/v1/memories/supersede' && req.method === 'POST') {
			const chunks = [];
			req.on('data', (chunk) => chunks.push(chunk));
			req.on('end', () => {
				const payload = JSON.parse(Buffer.concat(chunks).toString('utf8'));
				supersedePayloads.push(payload);
				const prev = agentRecords.get(payload.previous_id);
				if (!prev) return send(404, { detail: 'Memory not found' });
				const existingSupersededById = String(prev.metadata?.superseded_by_id ?? '').trim();
				if (existingSupersededById) {
					const existingSupersededByCat = String(prev.metadata?.superseded_by_category ?? payload.previous_category).trim();
					return send(409, {
						detail: `Memory ${payload.previous_category}/${payload.previous_id} has already been superseded by ${existingSupersededByCat}/${existingSupersededById}`
					});
				}
				const newId = 'mem-3';
				const replacement = {
					category: payload.category,
					id: newId,
					document: payload.content,
					metadata: {
						memory_kind: payload.kind,
						retention: payload.retention,
						source: 'agent',
						created_by: payload.source_agent,
						lifecycle_status: 'active',
						recorded_at: '2026-12-12T12:00:00Z',
						supersedes_id: payload.previous_id,
						supersedes_category: payload.previous_category
					}
				};
				supersededMemories.set(newId, replacement);
				prev.metadata.lifecycle_status = 'archived';
				prev.metadata.archive_reason = payload.reason ?? 'Superseded by a corrected or newer memory';
				prev.metadata.superseded_by_category = payload.category;
				prev.metadata.superseded_by_id = newId;
				send(200, {
					memory: replacement,
					previous: { category: payload.previous_category, id: payload.previous_id, status: 'archived' }
				});
			});
			return;
		}
		const restoreMatch = pathname.match(/^\/v1\/memories\/agent\/([^/]+)\/restore$/);
		if (restoreMatch && req.method === 'POST') {
			const record = agentRecords.get(restoreMatch[1]);
			if (!record) return send(404, { detail: 'Memory not found' });
			const existingSupersededById = String(record.metadata?.superseded_by_id ?? '').trim();
			if (existingSupersededById) {
				const existingSupersededByCat = String(record.metadata?.superseded_by_category ?? 'agent').trim();
				return send(409, {
					detail: `Memory agent/${record.id} has already been superseded by ${existingSupersededByCat}/${existingSupersededById} and cannot be restored`
				});
			}
			record.metadata.lifecycle_status = 'active';
			record.metadata.restored_at = '2026-12-12T10:00:00Z';
			record.metadata.restore_reason = 'Audit restore';
			return send(200, { success: true, memory: record });
		}
		const getAgentMatch = pathname.match(/^\/v1\/memories\/agent\/([^/]+)$/);
		if (getAgentMatch && agentRecords.has(getAgentMatch[1])) {
			return send(200, agentRecords.get(getAgentMatch[1]));
		}
		if (pathname === '/v1/memories/agent/mem-3' && supersededMemories.has('mem-3')) {
			return send(200, supersededMemories.get('mem-3'));
		}
		if (pathname === '/v1/memories/agent') {
			const maxCharsRaw = url.searchParams.get('document_max_chars');
			const maxChars = maxCharsRaw ? Number.parseInt(maxCharsRaw, 10) : null;
			const memories = [...agentRecords.values()].map((record) =>
				maxChars && Number.isFinite(maxChars)
					? { ...record, document: record.document.slice(0, maxChars) }
					: record
			);
			return send(200, { memories });
		}
		if (pathname === '/v1/memories/emails/e1/thread') {
			const sendThread = () =>
				send(200, {
					total: 25,
					partial: true,
					messages: [
						{ id: 'e0', document: 'Earlier thread body', metadata: { subject: 'Re: Friday deploy', sender: 'Bob <bob@example.com>' } }
					]
				});
			if (options.gateThread) {
				options.gateThread(sendThread);
				return;
			}
			return sendThread();
		}
		if (pathname === '/v1/memories/emails/e1/attachments') {
			const sendAttachments = () =>
				options.attachments
					? send(200, { attachments: options.attachments })
					: send(503, { detail: 'attachments down' });
			if (options.gateAttachments) {
				options.gateAttachments(sendAttachments);
				return;
			}
			return sendAttachments();
		}
		if (pathname === '/v1/memories/emails/e1') return send(200, emailMemory);
		if (pathname === '/v1/memories/documents/doc-1') return send(200, documentMemory);
		if (pathname === '/v1/memories/code/test-doc') return send(200, deepQuoteMemory);
		if (pathname === '/v1/memories/agent/mem_auth_v1') return send(200, historyChainMemory);
		if (pathname === '/v1/memories/agent/mem_auth_v1/history') {
			const sendHistory = () => {
				const includeStart = url.searchParams.get('include_start') !== 'false';
				const items = [
					{
						category: 'agent',
						id: 'mem_auth_v2',
						lifecycle_status: 'archived',
						recorded_at: '2026-11-04',
						summary: 'Automated 30-day rotation schedule.'
					},
					{
						category: 'agent',
						id: 'mem_auth_v3',
						lifecycle_status: 'active',
						recorded_at: '2026-12-02',
						summary: 'Automated 30-day rotation with dual keys.'
					}
				];
				if (includeStart) {
					items.unshift({
						category: 'agent',
						id: 'mem_auth_v1',
						lifecycle_status: 'archived',
						recorded_at: '2026-10-12',
						summary: 'Rotate API gateway tokens every 90 days.'
					});
				}
				return send(200, {
					items,
					requested_index: 0,
					head: { category: 'agent', id: 'mem_auth_v3', lifecycle_status: 'active' },
					count: items.length,
					max_hops: 20,
					truncated: true,
					broken_link: false
				});
			};
			if (options.gateHistory) {
				options.gateHistory(sendHistory);
				return;
			}
			return sendHistory();
		}
		return send(404, { detail: `Unexpected: ${pathname}` });
	});
	server.historyRequests = historyRequests;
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

		// Records list links to the reader and only renders truncated previews.
		const homeRes = await fetch(`${baseUrl}/`);
		assert.equal(homeRes.status, 200, stderr);
		const home = await homeRes.text();
		assert.ok(home.includes('href="/memories/agent/mem-1"'), 'list should link to the reader');
		assert.ok(
			!home.includes(fullTailMarker),
			'overview list should request truncated preview via document_max_chars=1500'
		);


		assert.ok(home.includes('href="/memories/agent/mem-2"'), 'list should link to replacement memory');
		assert.ok(home.includes('superseded by agent / #mem-2'), 'superseded row should name its replacement');
		assert.ok(!home.includes('aria-label="Actions for memory mem-1"'), 'inactive superseded row has no action menu');
		const liveMenu = home.match(/aria-label="Actions for memory mem-live"[\s\S]*?<\/details>/)?.[0] ?? '';
		assert.ok(liveMenu.includes('action="?/archive"'), 'active superseded row menu should offer archive');
		assert.ok(liveMenu.includes('action="?/forget"'), 'active superseded row menu should offer forget');
		assert.ok(!liveMenu.includes('action="?/restore"'), 'active superseded row menu must omit restore');
		const archivedMenu = home.match(/aria-label="Actions for memory mem-archived"[\s\S]*?<\/details>/)?.[0] ?? '';
		assert.ok(archivedMenu.includes('action="?/restore"'), 'non-superseded archived row menu should retain restore action');

		// Overview restore action on a superseded memory catches HTTP 409 and returns an inline failure message.
		const overviewSupersededRestoreRes = await fetch(`${baseUrl}/?/restore`, {
			method: 'POST',
			headers: { 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: new URLSearchParams({ category: 'agent', id: 'mem-1' }).toString()
		});
		const overviewSupersededRestoreBody = await overviewSupersededRestoreRes.json();
		assert.equal(overviewSupersededRestoreBody.type, 'failure', `expected failure action result; stderr=${stderr}`);
		assert.equal(overviewSupersededRestoreBody.status, 409, `expected 409 action failure for superseded restore; stderr=${stderr}`);
		assert.ok(
			String(overviewSupersededRestoreBody.data).includes('agent/mem-2'),
			'409 failure should include replacement reference'
		);

		// The rendered overview announces a failed action as an alert.
		const overviewFailureRes = await fetch(`${baseUrl}/?/restore`, {
			method: 'POST',
			headers: { accept: 'text/html', 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: new URLSearchParams({ category: 'agent', id: 'mem-1' }).toString()
		});
		assert.match(await overviewFailureRes.text(), /<p role="alert"[^>]*>[^<]*cannot be restored/);

		// Active superseded reader: archive and forget stay available; restore and Supersede do not.
		const liveReader = await (await fetch(`${baseUrl}/memories/agent/mem-live`)).text();
		assert.ok(liveReader.includes('Open replacement'), 'active superseded reader should link to replacement');
		assert.ok(liveReader.includes('id="reader-lifecycle-reason"'), 'active superseded reader should expose reason input');
		const reasonLabelMatch = liveReader.match(/<label\b[^>]*\bfor="reader-lifecycle-reason"[^>]*>\s*Reason \(optional\)\s*<\/label>/);
		assert.ok(reasonLabelMatch, 'reader lifecycle reason must render visible label "Reason (optional)"');
		assert.ok(!/\bsr-only\b/.test(reasonLabelMatch[0]), 'reader lifecycle reason label must not be sr-only');
		const reasonInputMatch = liveReader.match(/<input\b[^>]*\bid="reader-lifecycle-reason"[^>]*>/);
		assert.ok(reasonInputMatch, 'expected #reader-lifecycle-reason input');
		assert.ok(!/\bplaceholder=/i.test(reasonInputMatch[0]), '#reader-lifecycle-reason must not duplicate optional status in placeholder');
		assert.ok(liveReader.includes('formaction="?/archive"'), 'active superseded reader should offer archive');
		assert.ok(liveReader.includes('formaction="?/forget"'), 'active superseded reader should offer forget');
		assert.ok(!liveReader.includes('formaction="?/restore"'), 'active superseded reader must hide restore');
		assert.ok(!liveReader.includes('aria-controls="supersede-composer"'), 'active superseded reader must hide Supersede');

		// Recall results link to the reader too.
		const form = new URLSearchParams({ query: 'decision', category: '' });
		const recallRes = await fetch(`${baseUrl}/?/recall`, {
			method: 'POST',
			headers: { accept: 'text/html', 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: form.toString()
		});
		assert.equal(recallRes.status, 200, `recall action failed; stderr=${stderr}`);
		// Check both rendered lists, including implementations sharing one row snippet.
		const recallBody = await recallRes.text();
		const links = recallBody.split('href="/memories/agent/mem-1"').length - 1;
		assert.ok(links >= 2, 'both recall and recent memories should link to the reader');
		assert.ok(
			!recallBody.includes(fullTailMarker),
			'recall results should truncate preview documents to 1500 characters'
		);

		// Agent reader: markdown rendered safely, provenance + copy without an original.
		const readerRes = await fetch(`${baseUrl}/memories/agent/mem-1`);
		assert.equal(readerRes.status, 200, stderr);
		const reader = await readerRes.text();
		assert.ok(reader.includes('&lt;script>'), 'raw HTML must be escaped text');
		assert.ok(!reader.includes('<script>alert(1)</script>'), 'raw HTML must not execute');
		assert.ok(!reader.includes('href="javascript:'), 'unsafe link schemes must be dropped');
		assert.ok(reader.includes('href="https://example.com/page"'), 'safe links kept');
		assert.ok(reader.includes('<strong>bold</strong>'), 'markdown bold rendered');
		assert.ok(reader.includes(fullTailMarker), 'reader route must render the full untruncated document');


		assert.match(
			reader,
			/<pre[^>]*tabindex="0"[^>]*role="region"[^>]*aria-label="Code block"[^>]*class="[^"]*overflow-x-auto[^"]*"[^>]*>/,
			'markdown code block is keyboard-focusable with region role and label'
		);
		assert.match(
			reader,
			/<div[^>]*tabindex="0"[^>]*role="region"[^>]*aria-label="Data table"[^>]*class="[^"]*overflow-x-auto[^"]*"[^>]*>/,
			'markdown table wrapper is keyboard-focusable with region role and label'
		);
		assert.ok(reader.includes('decision'), 'provenance shown');
		assert.ok(reader.includes('copy link'), 'copy link action shown');
		assert.ok(reader.includes('href="/memories/agent/mem-2"'), 'sidebar and header should link to Superseded by target');
		assert.ok(reader.includes('Open replacement'), 'superseded reader header should display direct replacement link');
		assert.ok(reader.includes('href="/memories/agent/mem-0"'), 'sidebar should link to Supersedes target');
		assert.ok(reader.includes('Superseded by updated policy'), 'sidebar should include archive reason');
		assert.ok(!reader.includes('formaction="?/restore"'), 'superseded reader must hide restore action');
		assert.ok(!reader.includes('id="reader-lifecycle-reason"'), 'superseded reader must hide lifecycle reason form');
		assert.ok(!reader.includes('aria-controls="supersede-composer"'), 'superseded reader must hide Supersede button');
		assert.ok(!reader.includes('href="/memories/agent/mem-1/original"'), 'no original for agent notes');

		// Directly posting restore to a superseded memory returns HTTP 409 with replacement detail.
		const supersededRestoreRes = await fetch(`${baseUrl}/memories/agent/mem-1?/restore`, {
			method: 'POST',
			headers: { accept: 'text/html', 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: new URLSearchParams({ reason: 'Should fail' }).toString()
		});
		assert.equal(supersededRestoreRes.status, 409, `expected 409 restoring superseded memory; stderr=${stderr}`);
		const supersededRestoreHtml = await supersededRestoreRes.text();
		assert.ok(supersededRestoreHtml.includes('agent/mem-2'), '409 inline error should name replacement memory');

		// Non-superseded archived reader exposes restore, restores to active, and allows supersede.
		const archivedReaderRes = await fetch(`${baseUrl}/memories/agent/mem-archived`);
		assert.equal(archivedReaderRes.status, 200, stderr);
		const archivedReader = await archivedReaderRes.text();
		assert.ok(archivedReader.includes('formaction="?/restore"'), 'non-superseded archived reader should expose restore action');
		assert.ok(archivedReader.includes('id="reader-lifecycle-reason"'), 'non-superseded archived reader should expose lifecycle reason input');
		assert.ok(!archivedReader.includes('aria-controls="supersede-composer"'), 'archived reader must hide Supersede button');

		// Submitting restore updates lifecycle status and reflects active on reload.
		const restoreRes = await fetch(`${baseUrl}/memories/agent/mem-archived?/restore`, {
			method: 'POST',
			headers: { 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: new URLSearchParams({ reason: 'Audit restore' }).toString()
		});
		assert.equal(restoreRes.status, 200, `restore action failed; stderr=${stderr}`);
		const reloadedRes = await fetch(`${baseUrl}/memories/agent/mem-archived`);
		assert.equal(reloadedRes.status, 200, stderr);
		const reloaded = await reloadedRes.text();
		assert.ok(reloaded.includes('formaction="?/archive"'), 'reloaded active reader should expose archive action');
		assert.ok(reloaded.includes('aria-controls="supersede-composer"'), 'active reader should expose Supersede button');
		assert.ok(!reloaded.includes('id="supersede-composer"'), 'supersede composer should be collapsed by default');
		assert.ok(reloaded.includes('Audit restore'), 'reloaded reader should show restore reason');

		// Submitting an empty supersede form returns 400 and keeps the error banner.
		const badSupersedeRes = await fetch(`${baseUrl}/memories/agent/mem-archived?/supersede`, {
			method: 'POST',
			headers: { accept: 'text/html', 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: new URLSearchParams({ content: '   ', kind: 'decision', retention: 'durable', reason: 'Empty check' }).toString()
		});
		assert.equal(badSupersedeRes.status, 400, `expected 400 for empty supersede; stderr=${stderr}`);
		const badSupersedeHtml = await badSupersedeRes.text();
		assert.ok(badSupersedeHtml.includes('Replacement content is required.'), 'empty supersede should show validation error');
		assert.ok(badSupersedeHtml.includes('Empty check'), 'empty supersede should preserve draft reason');

		// Submitting a valid supersede form redirects 303 to the new memory with linked provenance.
		const supersedeRes = await fetch(`${baseUrl}/memories/agent/mem-archived?/supersede`, {
			method: 'POST',
			redirect: 'manual',
			headers: { accept: 'text/html', 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: new URLSearchParams({
				content: 'Updated policy decision text',
				kind: 'decision',
				retention: 'durable',
				reason: 'Updated guidance'
			}).toString()
		});
		assert.equal(supersedeRes.status, 303, `expected 303 redirect on supersede; stderr=${stderr}`);
		assert.equal(supersedeRes.headers.get('location'), '/memories/agent/mem-3');

		const replacementRes = await fetch(`${baseUrl}/memories/agent/mem-3`);
		assert.equal(replacementRes.status, 200, stderr);
		const replacementHtml = await replacementRes.text();
		assert.ok(replacementHtml.includes('Updated policy decision text'), 'replacement page renders new content');
		assert.ok(replacementHtml.includes('href="/memories/agent/mem-archived"'), 'replacement sidebar links to Supersedes predecessor');

		const archivedPrevRes = await fetch(`${baseUrl}/memories/agent/mem-archived`);
		assert.equal(archivedPrevRes.status, 200, stderr);
		const archivedPrevHtml = await archivedPrevRes.text();
		assert.ok(archivedPrevHtml.includes('href="/memories/agent/mem-3"'), 'archived predecessor links to Superseded by replacement');
		assert.ok(archivedPrevHtml.includes('Updated guidance'), 'archived predecessor shows recorded reason');
		assert.ok(!archivedPrevHtml.includes('aria-controls="supersede-composer"'), 'archived predecessor hides Supersede button');
		assert.ok(!archivedPrevHtml.includes('formaction="?/restore"'), 'superseded predecessor hides restore button');

		// Email reader: streams thread preview + attachments and survives attachments failure.
		const emailRes = await fetch(`${baseUrl}/memories/emails/e1`);
		assert.equal(emailRes.status, 200, stderr);
		const email = await emailRes.text();
		assert.ok(email.includes('Latest email body.'), 'email body shown');
		assert.ok(email.includes('id="thread-heading"'), 'email thread section heading rendered');
		assert.ok(email.includes('id="attachments-heading"'), 'email attachments section heading rendered');
		assert.ok(email.includes('Earlier thread body'), 'streamed thread preview payload included');
		assert.ok(email.includes('partial:true'), 'streamed partial thread flag included');
		assert.ok(email.includes('nextOffset:10'), 'streamed thread next page offset included');
		assert.ok(email.includes('href="/memories/emails/e1/original"'), 'email original link shown');
		assert.ok(email.includes('attachmentsUnavailable:true'), 'streamed attachments failure degrades gracefully');
		assert.ok(email.includes('/memories/emails/e0'), 'streamed thread message links to its reader');

		// Documents reader: renders plain text inside whitespace-pre-wrap without Markdown formatting.
		const docRes = await fetch(`${baseUrl}/memories/documents/doc-1`);
		assert.equal(docRes.status, 200, stderr);
		const docHtml = await docRes.text();
		assert.match(
			docHtml,
			/<div[^>]*class="[^"]*whitespace-pre-wrap[^"]*"[^>]*># Quarterly Report\n\n\*\*Summary\*\* \[ok\]\(https:\/\/example\.com\/report\)\n- Item 1<\/div>/,
			'documents memory should render raw text inside whitespace-pre-wrap container'
		);
		assert.ok(!docHtml.includes('<strong>Summary</strong>'), 'documents memory must not render Markdown bold');
		assert.ok(!docHtml.includes('href="https://example.com/report"'), 'documents memory must not render Markdown links');

		// Invalid category or malformed/dot-segment IDs return 400 without reaching the gateway.
		const encodedDotRes = await fetch(`${baseUrl}/memories/agent/%252e%252e`);
		assert.equal(encodedDotRes.status, 400, `expected 400 for double-encoded dot-segment ID; stderr=${stderr}`);
		const badIdRes = await fetch(`${baseUrl}/memories/agent/bad.id`);
		assert.equal(badIdRes.status, 400, `expected 400 for invalid ID; stderr=${stderr}`);
		const badCatRes = await fetch(`${baseUrl}/memories/unknown/mem-1`);
		assert.equal(badCatRes.status, 400, `expected 400 for unknown category; stderr=${stderr}`);
		const badArchiveRes = await fetch(`${baseUrl}/?/archive`, {
			method: 'POST',
			headers: { 'content-type': 'application/x-www-form-urlencoded', origin: baseUrl },
			body: new URLSearchParams({ category: 'agent', id: '..' }).toString()
		});
		const badArchiveBody = await badArchiveRes.json();
		assert.equal(badArchiveBody.type, 'failure', `expected failure action result; stderr=${stderr}`);
		assert.equal(badArchiveBody.status, 400, `expected 400 action failure for dot-segment ID; stderr=${stderr}`);
		assert.ok(String(badArchiveBody.data).includes('Invalid memory reference.'));



		// Deeply nested blockquotes must not overflow the SSR call stack, and non-superseded memory omits revision history.
		const historyCountBeforeUnlinked = gateway.historyRequests.length;
		const deepQuoteRes = await fetch(`${baseUrl}/memories/code/test-doc`);
		assert.equal(deepQuoteRes.status, 200, stderr);
		const deepQuote = await deepQuoteRes.text();
		assert.ok(deepQuote.includes('marker'), 'deeply nested blockquote preserves content');
		assert.ok(!deepQuote.includes('id="revision-history-heading"'), 'non-superseded memory omits revision history');
		assert.equal(gateway.historyRequests.length, historyCountBeforeUnlinked, 'unlinked memory must not call /history');

		// Superseded memory streams revision history without blocking initial SSR HTML and passes link hints.
		const historyRes = await fetch(`${baseUrl}/memories/agent/mem_auth_v1`);
		assert.equal(historyRes.status, 200, stderr);
		const historyHtml = await historyRes.text();
		assert.ok(historyHtml.includes('Rotate API gateway tokens every 90 days.'), 'primary document renders synchronously in SSR');
		assert.ok(historyHtml.includes('id="revision-history-heading"'), 'sidebar renders Revision history section');
		assert.ok(historyHtml.includes('mem_auth_v3'), 'streamed SSR payload resolves active head');
		assert.ok(historyHtml.includes('truncated:true'), 'streamed SSR payload includes truncated flag');
		assert.ok(
			gateway.historyRequests.some((reqUrl) =>
				reqUrl.includes('/v1/memories/agent/mem_auth_v1/history?include_start=false&superseded_by_category=agent&superseded_by_id=mem_auth_v2')
			),
			`expected history request with include_start=false and link hints, got ${JSON.stringify(gateway.historyRequests)}`
		);
		assert.ok(reader.includes('historyUnavailable:true'), 'failed /history degrades cleanly in streamed payload');
	} finally {
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});

test('primary SSR HTML flushes before /history settles', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-reader-stream-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	let releaseHistory = () => {};
	let historySent = false;
	const historyGate = new Promise((resolve) => {
		releaseHistory = resolve;
	});
	const gateway = await startFakeGateway(gatewayPort, {
		gateHistory: (sendHistory) => {
			historyGate.then(() => {
				historySent = true;
				sendHistory();
			});
		}
	});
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
			MEMORY_READER_TRUST_PROXY: 'true'
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});
	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc);

		const res = await fetch(`${baseUrl}/memories/agent/mem_auth_v1`);
		assert.equal(res.status, 200, stderr);
		const readerStream = res.body.getReader();
		const decoder = new TextDecoder();
		let initialHtml = '';

		// Read streamed chunks until primary document and provenance appear, while /history is still gated.
		while (!initialHtml.includes('Rotate API gateway tokens every 90 days.') || !initialHtml.includes('href="/memories/agent/mem_auth_v2"')) {
			const { value, done } = await readerStream.read();
			assert.equal(done, false, 'response stream ended before primary HTML flushed');
			initialHtml += decoder.decode(value, { stream: true });
		}

		assert.equal(historySent, false, '/history must still be pending when primary SSR HTML flushes');
		assert.ok(initialHtml.includes('Authentication token rotation policy'), 'primary title flushed before /history');
		assert.ok(initialHtml.includes('Loading revision history'), 'pending revision history placeholder rendered');
		assert.ok(!initialHtml.includes('mem_auth_v3'), 'resolved history must not be present before /history settles');

		// Release /history and verify the remaining streamed payload delivers the resolved chain.
		releaseHistory();
		let tail = '';
		while (true) {
			const { value, done } = await readerStream.read();
			if (done) break;
			tail += decoder.decode(value, { stream: true });
		}
		tail += decoder.decode();
		assert.equal(historySent, true, '/history should have settled after releasing gate');
		assert.ok(tail.includes('mem_auth_v3'), 'streamed tail should deliver resolved revision history');
	} finally {
		releaseHistory();
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});

test('primary SSR HTML flushes before email /thread and /attachments settle', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-email-stream-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	let releaseThread = () => {};
	let releaseAttachments = () => {};
	let threadSent = false;
	let attachmentsSent = false;
	const threadGate = new Promise((resolve) => {
		releaseThread = resolve;
	});
	const attachmentsGate = new Promise((resolve) => {
		releaseAttachments = resolve;
	});
	const gateway = await startFakeGateway(gatewayPort, {
		attachments: [{ index: 0, name: 'deploy-checklist.pdf', size: 2048 }],
		gateThread: (sendThread) => {
			threadGate.then(() => {
				threadSent = true;
				sendThread();
			});
		},
		gateAttachments: (sendAttachments) => {
			attachmentsGate.then(() => {
				attachmentsSent = true;
				sendAttachments();
			});
		}
	});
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
			MEMORY_ORIGINAL_CATEGORIES: 'emails',
			MEMORY_READER_TRUST_PROXY: 'true'
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});
	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc);

		const res = await fetch(`${baseUrl}/memories/emails/e1`);
		assert.equal(res.status, 200, stderr);
		const readerStream = res.body.getReader();
		const decoder = new TextDecoder();
		let initialHtml = '';

		// Read streamed chunks until primary email body and loading placeholders appear, while /thread and /attachments are still gated.
		while (
			!initialHtml.includes('Latest email body.') ||
			!initialHtml.includes('Loading email thread') ||
			!initialHtml.includes('Loading attachments')
		) {
			const { value, done } = await readerStream.read();
			assert.equal(done, false, 'response stream ended before primary email HTML flushed');
			initialHtml += decoder.decode(value, { stream: true });
		}

		assert.equal(threadSent, false, '/thread must still be pending when primary SSR HTML flushes');
		assert.equal(attachmentsSent, false, '/attachments must still be pending when primary SSR HTML flushes');
		assert.ok(initialHtml.includes('Friday deploy'), 'primary email subject flushed before /thread and /attachments');
		assert.ok(initialHtml.includes('aria-busy="true"'), 'pending placeholders expose aria-busy');
		assert.ok(!initialHtml.includes('Earlier thread body'), 'resolved thread must not be present before /thread settles');
		assert.ok(!initialHtml.includes('deploy-checklist.pdf'), 'resolved attachments must not be present before /attachments settles');

		releaseThread();
		releaseAttachments();
		let tail = '';
		while (true) {
			const { value, done } = await readerStream.read();
			if (done) break;
			tail += decoder.decode(value, { stream: true });
		}
		tail += decoder.decode();
		assert.equal(threadSent, true, '/thread should have settled after releasing gate');
		assert.equal(attachmentsSent, true, '/attachments should have settled after releasing gate');
		assert.ok(tail.includes('Earlier thread body'), 'streamed tail should deliver resolved email thread');
		assert.ok(tail.includes('deploy-checklist.pdf'), 'streamed tail should deliver resolved attachments');
	} finally {
		releaseThread();
		releaseAttachments();
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});

test('reader SSR renders resolved email thread pager, partial notice, and attachments states', async () => {
	const manifestUrl = pathToFileURL(path.join(dashboardDir, 'build', 'server', 'manifest.js')).href;
	const { manifest } = await import(manifestUrl);
	const route = manifest._.routes.find((r) => r.id === '/memories/[category]/[id]');
	assert.ok(route, 'memory reader route should exist in built server manifest');
	const Page = await (await manifest._.nodes[route.page.leaf]()).component();

	const out = render(Page, {
		props: {
			data: {
				memory: emailMemory,
				title: 'Friday deploy',
				dateLabel: 'Dec 10, 2026',
				dateTime: '2026-12-10T09:00:00.000Z',
				originalPath: '/memories/emails/e1/original',
				originals: true,
				relatedLinks: [],
				provenanceDetails: [],
				isEmail: true,
				threadStream: {
					threadUnavailable: false,
					thread: {
						total: 25,
						partial: true,
						rangeStart: 1,
						rangeEnd: 10,
						hasPrev: false,
						hasNext: true,
						prevOffset: 0,
						nextOffset: 10,
						messages: [
							{
								id: 'e0',
								subject: 'Re: Friday deploy',
								sender: 'Bob <bob@example.com>',
								dateLabel: 'Dec 10, 2026',
								snippet: 'Earlier thread body',
								href: '/memories/emails/e0',
								isCurrent: false
							}
						]
					}
				},
				attachmentsStream: {
					attachmentsUnavailable: true,
					attachments: []
				},
				historyStream: null,
				relatedStream: null
			},
			form: null
		}
	});

	assert.ok(out.body.includes('Earlier thread body'), 'resolved thread preview shown');
	assert.ok(out.body.includes('partial'), 'partial thread notice shown');
	assert.ok(out.body.includes('?thread_offset=10'), 'thread next page link shown');
	assert.ok(!out.body.includes('aria-disabled="true"'), 'disabled thread pager must not use span with aria-disabled');
	assert.match(
		out.body,
		/<button[^>]*type="button"[^>]*class="btn preset-tonal-surface[^"]*"[^>]*disabled[^>]*>← newer messages<\/button>/,
		'disabled thread pager control renders as native disabled button'
	);
	assert.ok(out.body.includes('Attachments are unavailable'), 'attachments degrade gracefully');
	assert.ok(out.body.includes('href="/memories/emails/e0"'), 'thread message links to its reader');
});

test('reader SSR skips parseMarkdown for emails and documents while parsing markdown categories', async () => {
	const pageSource = await readFile(
		path.join(dashboardDir, 'src/routes/memories/[category]/[id]/+page.svelte'),
		'utf8'
	);
	assert.match(
		pageSource,
		/const\s+isPlainText\s*=\s*\$derived\(data\.isEmail\s*\|\|\s*data\.memory\.category\s*===\s*'documents'\)/,
		'reader page must define shared isPlainText derived predicate'
	);
	assert.match(
		pageSource,
		/const\s+blocks\s*=\s*\$derived\(isPlainText\s*\?\s*\[\]\s*:\s*parseMarkdown\(data\.memory\.document\)\)/,
		'blocks derived must guard parseMarkdown with isPlainText'
	);
	assert.match(
		pageSource,
		/\{#if\s+isPlainText\}/,
		'reader template must reuse isPlainText predicate for plain-text branch'
	);

	const manifestUrl = pathToFileURL(path.join(dashboardDir, 'build', 'server', 'manifest.js')).href;
	const { manifest } = await import(manifestUrl);
	const route = manifest._.routes.find((r) => r.id === '/memories/[category]/[id]');
	assert.ok(route, 'memory reader route should exist in built server manifest');
	const node = await manifest._.nodes[route.page.leaf]();
	const Page = await node.component();

	const makeReaderData = (category, document) => ({
		memory: {
			category,
			id: `${category}-ssr-check`,
			document,
			metadata: { lifecycle_status: 'active', recorded_at: '2026-12-10T09:00:00Z' }
		},
		title: `Test ${category}`,
		dateLabel: 'Dec 10, 2026',
		dateTime: '2026-12-10T09:00:00.000Z',
		originalPath: `/memories/${category}/${category}-ssr-check/original`,
		originals: false,
		provenanceDetails: [],
		isEmail: category === 'emails',
		threadStream: null,
		attachmentsStream: null,
		historyStream: null
	});

	const countParseMarkdownCalls = (coverageResult) => {
		let calls = 0;
		for (const script of coverageResult) {
			if (!script.url.includes('/build/server/')) continue;
			for (const fn of script.functions) {
				if (fn.functionName === 'parseMarkdown') {
					calls += fn.ranges[0]?.count ?? 0;
				}
			}
		}
		return calls;
	};

	const session = new Session();
	session.connect();
	try {
		await session.post('Profiler.enable');
		await session.post('Profiler.startPreciseCoverage', { callCount: true, detailed: true });

		// Reset coverage counters before assertions.
		await session.post('Profiler.takePreciseCoverage');

		const markdownPayload = '# Heading\n\n**bold** [link](https://example.com/page)';

		const emailOut = render(Page, { props: { data: makeReaderData('emails', markdownPayload), form: null } });
		assert.ok(emailOut.body.includes('whitespace-pre-wrap'), 'email renders in plain-text container');
		assert.ok(!emailOut.body.includes('<strong>bold</strong>'), 'email must not render markdown HTML');
		const emailCoverage = await session.post('Profiler.takePreciseCoverage');
		assert.equal(countParseMarkdownCalls(emailCoverage.result), 0, 'parseMarkdown must not run for emails');

		const docOut = render(Page, { props: { data: makeReaderData('documents', markdownPayload), form: null } });
		assert.ok(docOut.body.includes('whitespace-pre-wrap'), 'document renders in plain-text container');
		assert.ok(!docOut.body.includes('<strong>bold</strong>'), 'document must not render markdown HTML');
		const docCoverage = await session.post('Profiler.takePreciseCoverage');
		assert.equal(countParseMarkdownCalls(docCoverage.result), 0, 'parseMarkdown must not run for documents');

		const emptyDocOut = render(Page, { props: { data: makeReaderData('documents', '   '), form: null } });
		assert.ok(emptyDocOut.body.includes('whitespace-pre-wrap'), 'whitespace-only document still renders plain-text container');
		assert.ok(!emptyDocOut.body.includes('This memory has no readable content.'), 'plain-text document should not fall into empty markdown branch');
		const emptyDocCoverage = await session.post('Profiler.takePreciseCoverage');
		assert.equal(countParseMarkdownCalls(emptyDocCoverage.result), 0, 'parseMarkdown must not run for empty documents');

		const agentOut = render(Page, { props: { data: makeReaderData('agent', markdownPayload), form: null } });
		assert.ok(agentOut.body.includes('<strong>bold</strong>'), 'agent memory renders markdown bold');
		const agentCoverage = await session.post('Profiler.takePreciseCoverage');
		assert.ok(countParseMarkdownCalls(agentCoverage.result) >= 1, 'parseMarkdown must run for agent memories');
	} finally {
		await session.post('Profiler.stopPreciseCoverage').catch(() => {});
		await session.post('Profiler.disable').catch(() => {});
		session.disconnect();
	}
});

test('reader SSR renders structured actor, lifecycle reasons, provenance fallback, and clean legacy items in Revision history', async () => {
	const manifestUrl = pathToFileURL(path.join(dashboardDir, 'build', 'server', 'manifest.js')).href;
	const { manifest } = await import(manifestUrl);
	const route = manifest._.routes.find((r) => r.id === '/memories/[category]/[id]');
	assert.ok(route, 'memory reader route should exist in built server manifest');
	const node = await manifest._.nodes[route.page.leaf]();
	const Page = await node.component();

	const longReason =
		'Superseded after security review required 15-minute single-use refresh token rotation with strict session binding';
	const out = render(Page, {
		props: {
			data: {
				memory: {
					category: 'agent',
					id: 'mem_auth_v3',
					document: 'Use 15-minute OAuth refresh tokens with rotation.',
					metadata: {
						title: 'Use short-lived OAuth refresh tokens',
						lifecycle_status: 'active',
						recorded_at: '2026-12-18T00:00:00Z',
						supersedes_id: 'mem_auth_v2'
					}
				},
				title: 'Use short-lived OAuth refresh tokens',
				dateLabel: 'Dec 18, 2026',
				dateTime: '2026-12-18T00:00:00.000Z',
				originalPath: '/memories/agent/mem_auth_v3/original',
				originals: false,
				provenanceDetails: [],
				relatedLinks: [],
				isEmail: false,
				threadStream: null,
				attachmentsStream: null,
				historyStream: {
					historyUnavailable: false,
					history: {
						count: 4,
						requestedIndex: 3,
						truncated: false,
						brokenLink: false,
						head: {
							category: 'agent',
							id: 'mem_auth_v3',
							lifecycleStatus: 'active',
							href: '/memories/agent/mem_auth_v3',
							isCurrent: true
						},
						items: [
							{
								category: 'agent',
								id: 'mem_auth_v0',
								lifecycleStatus: 'archived',
								dateLabel: 'Oct 12, 2026',
								summary: 'Legacy static bearer tokens.',
								href: '/memories/agent/mem_auth_v0',
								isCurrent: false,
								isHead: false
							},
							{
								category: 'agent',
								id: 'mem_auth_v1',
								lifecycleStatus: 'forgotten',
								dateLabel: 'Nov 1, 2026',
								summary: 'Debug token bypass.',
								actor: 'sgerner',
								lifecycleReason: 'Removed staging secret reference',
								href: '/memories/agent/mem_auth_v1',
								isCurrent: false,
								isHead: false
							},
							{
								category: 'agent',
								id: 'mem_auth_v2',
								lifecycleStatus: 'archived',
								dateLabel: 'Nov 29, 2026',
								summary: 'Use 24-hour OAuth refresh tokens.',
								actor: 'claude-code',
								lifecycleReason: longReason,
								href: '/memories/agent/mem_auth_v2',
								isCurrent: false,
								isHead: false
							},
							{
								category: 'agent',
								id: 'mem_auth_v3',
								lifecycleStatus: 'active',
								dateLabel: 'Dec 18, 2026',
								summary: 'Use 15-minute OAuth refresh tokens with rotation.',
								actor: 'codex',
								lifecycleReason: 'Restored after confirming rotation support',
								href: '/memories/agent/mem_auth_v3',
								isCurrent: true,
								isHead: true
							}
						]
					}
				}
			},
			form: null
		}
	});

	assert.ok(out.body.includes('id="revision-history-heading"'), 'renders Revision history section');
	assert.ok(out.body.includes('by sgerner · Removed staging secret reference'), 'renders forgotten actor and reason');
	assert.ok(out.body.includes(`by claude-code · ${longReason}`), 'renders long superseded reason');
	assert.ok(out.body.includes('by codex · Restored after confirming rotation support'), 'renders restored active reason');
	assert.ok(out.body.includes('line-clamp-2'), 'applies line-clamp-2 for long reasons in narrow sidebar');
	// Exactly 3 audit lines rendered (legacy v0 has none)
	const auditLineMatches = out.body.match(/class="mt-1 line-clamp-2 font-mono/g) ?? [];
	assert.equal(auditLineMatches.length, 3, 'legacy revision without audit metadata must not render an empty audit line');
});

test('reader and list views render expired badge, notice, enable supersede with normal retention, and hide download/restore controls', async () => {
	const manifestUrl = pathToFileURL(path.join(dashboardDir, 'build', 'server', 'manifest.js')).href;
	const { manifest } = await import(manifestUrl);

	const readerRoute = manifest._.routes.find((r) => r.id === '/memories/[category]/[id]');
	assert.ok(readerRoute, 'memory reader route should exist in built server manifest');
	const ReaderPage = await (await manifest._.nodes[readerRoute.page.leaf]()).component();

	const expiredDoc = {
		category: 'documents',
		id: 'doc-ephemeral-042',
		document: 'Expired sprint triage notes.',
		lifecycle_status: 'expired',
		metadata: {
			title: 'Q4 Sprint Triage Notes',
			file_path: 'reports/sprint-triage.pdf',
			retention: 'ephemeral',
			lifecycle_status: 'active',
			recorded_at: '2026-12-10T09:00:00Z'
		}
	};

	const baseReaderData = {
		memory: expiredDoc,
		title: 'Q4 Sprint Triage Notes',
		dateLabel: 'Dec 10, 2026',
		dateTime: '2026-12-10T09:00:00.000Z',
		originalPath: '/memories/documents/doc-ephemeral-042/original',
		originals: true,
		relatedLinks: [],
		provenanceDetails: [
			{ label: 'Category', value: 'documents' },
			{ label: 'Status', value: 'expired' }
		],
		isEmail: false,
		threadStream: null,
		attachmentsStream: null,
		historyStream: null
	};

	const readerOut = render(ReaderPage, {
		props: {
			data: baseReaderData,
			form: null
		}
	});

	assert.ok(readerOut.body.includes('preset-tonal-warning'), 'reader renders warning badge for expired');
	assert.ok(readerOut.body.includes('>expired<'), 'reader renders expired badge label');
	assert.ok(
		readerOut.body.includes('Expired ephemeral memory:') && readerOut.body.includes('supersede it into an active memory'),
		'reader renders expired status notice banner mentioning supersede'
	);
	assert.ok(readerOut.body.includes('Unavailable while expired'), 'reader sidebar notes original file unavailable');
	assert.ok(readerOut.body.includes('copy link'), 'reader keeps copy link action');
	assert.ok(readerOut.body.includes('aria-controls="supersede-composer"'), 'reader renders Supersede button for non-superseded expired memory');
	assert.ok(!readerOut.body.includes('id="supersede-composer"'), 'supersede composer stays collapsed by default');
	assert.ok(!readerOut.body.includes('Download original'), 'reader hides Download original for expired');
	assert.ok(!readerOut.body.includes('View PDF'), 'reader hides View PDF for expired');
	assert.ok(!readerOut.body.includes('?/restore'), 'reader hides Restore for expired');
	assert.ok(!readerOut.body.includes('?/archive'), 'reader hides Archive for expired');

	// Opening the supersede composer on an expired ephemeral memory defaults retention to normal.
	const expiredComposerDefaultOut = render(ReaderPage, {
		props: {
			data: baseReaderData,
			form: {
				operation: 'supersede',
				error: true,
				message: 'Replacement content is required.'
			}
		}
	});
	assert.ok(expiredComposerDefaultOut.body.includes('id="supersede-composer"'), 'expired memory opens supersede composer on validation error');
	assert.match(
		expiredComposerDefaultOut.body,
		/<select[^>]*id="supersede-retention"[^>]*>[\s\S]*?<option[^>]*value="normal"[^>]*selected/,
		'expired ephemeral memory defaults supersede retention to normal'
	);

	// Failed supersede submissions preserve the explicitly submitted retention tier instead of resetting to normal.
	const expiredComposerPreservedOut = render(ReaderPage, {
		props: {
			data: baseReaderData,
			form: {
				operation: 'supersede',
				error: true,
				message: 'Replacement content is required.',
				content: '   ',
				kind: 'decision',
				retention: 'ephemeral',
				reason: 'Keep ephemeral'
			}
		}
	});
	assert.match(
		expiredComposerPreservedOut.body,
		/<select[^>]*id="supersede-retention"[^>]*>[\s\S]*?<option[^>]*value="ephemeral"[^>]*selected/,
		'failed supersede form preserves submitted retention tier'
	);

	// Already-superseded expired records hide Supersede and show Open replacement link.
	const supersededExpiredOut = render(ReaderPage, {
		props: {
			data: {
				...baseReaderData,
				memory: {
					...expiredDoc,
					metadata: {
						...expiredDoc.metadata,
						superseded_by_id: 'mem-promoted-001',
						superseded_by_category: 'agent'
					}
				}
			},
			form: null
		}
	});
	assert.ok(!supersededExpiredOut.body.includes('aria-controls="supersede-composer"'), 'already-superseded expired memory hides Supersede button');
	assert.ok(!supersededExpiredOut.body.includes('id="supersede-composer"'), 'already-superseded expired memory hides supersede composer');
	assert.ok(
		supersededExpiredOut.body.includes('href="/memories/agent/mem-promoted-001"') &&
			supersededExpiredOut.body.includes('Open replacement'),
		'already-superseded expired memory shows Open replacement link'
	);
	assert.ok(!supersededExpiredOut.body.includes('Download original'), 'already-superseded expired memory hides Download original');
	assert.ok(!supersededExpiredOut.body.includes('?/restore'), 'already-superseded expired memory hides Restore');

	const homeRoute = manifest._.routes.find((r) => r.id === '/');
	assert.ok(homeRoute, 'home route should exist in built server manifest');
	const HomePage = await (await manifest._.nodes[homeRoute.page.leaf]()).component();

	const homeOut = render(HomePage, {
		props: {
			data: {
				memories: [
					expiredDoc,
					{
						category: 'documents',
						id: 'doc-archived-expired',
						document: 'Archived expired doc.',
						lifecycle_status: 'archived',
						metadata: { retention: 'ephemeral', lifecycle_status: 'archived' }
					},
					{
						category: 'documents',
						id: 'doc-forgotten-expired',
						document: 'Forgotten expired doc.',
						lifecycle_status: 'forgotten',
						metadata: { retention: 'ephemeral', lifecycle_status: 'forgotten' }
					},
					{
						category: 'documents',
						id: 'doc-active-ephemeral',
						document: 'Active fresh ephemeral doc.',
						lifecycle_status: 'active',
						metadata: { retention: 'ephemeral', lifecycle_status: 'active' }
					}
				],
				categories: ['agent', 'emails', 'obsidian', 'documents', 'code'],
				category: 'documents',
				includeInactive: true,
				backendError: null
			},
			form: null
		}
	});

	assert.ok(homeOut.body.includes('>expired<'), 'list renders expired badge');
	assert.ok(homeOut.body.includes('>archived<'), 'list renders archived badge');
	assert.ok(homeOut.body.includes('>forgotten<'), 'list renders forgotten badge');
	assert.ok(!homeOut.body.includes('Actions for memory doc-ephemeral-042'), 'list omits restore action menu for expired memory');
	assert.ok(homeOut.body.includes('Actions for memory doc-archived-expired'), 'list keeps action menu for archived memory');
	assert.ok(homeOut.body.includes('Actions for memory doc-active-ephemeral'), 'list keeps action menu for active memory');
});

test('reader view renders opt-in predecessor diff toggle, inline diff panel, and unavailable predecessor notice', async () => {
	const manifestUrl = pathToFileURL(path.join(dashboardDir, 'build', 'server', 'manifest.js')).href;
	const { manifest } = await import(manifestUrl);

	const readerRoute = manifest._.routes.find((r) => r.id === '/memories/[category]/[id]');
	assert.ok(readerRoute, 'memory reader route should exist in built server manifest');
	const ReaderPage = await (await manifest._.nodes[readerRoute.page.leaf]()).component();

	const currentMemory = {
		category: 'agent',
		id: 'mem-v2',
		document: 'Policy header\nRotate tokens every 30 days.\nAudit weekly.',
		lifecycle_status: 'active',
		metadata: {
			title: 'Token rotation policy',
			recorded_at: '2026-12-10T09:00:00Z',
			supersedes_category: 'agent',
			supersedes_id: 'mem-v1'
		}
	};

	const baseData = {
		memory: currentMemory,
		title: 'Token rotation policy',
		dateLabel: 'Dec 10, 2026',
		dateTime: '2026-12-10T09:00:00.000Z',
		originalPath: '/memories/agent/mem-v2/original',
		originals: false,
		relatedLinks: [],
		provenanceDetails: [
			{ label: 'Category', value: 'agent' },
			{ label: 'ID', value: 'mem-v2' }
		],
		isEmail: false,
		threadStream: null,
		attachmentsStream: null,
		historyStream: null,
		comparePrevious: false,
		previousComparison: null
	};

	// Default view shows toggle link to ?compare=previous without rendering diff panel
	const defaultOut = render(ReaderPage, { props: { data: baseData, form: null } });
	assert.ok(defaultOut.body.includes('Compare with previous'), 'default view shows Compare with previous link');
	assert.ok(defaultOut.body.includes('/memories/agent/mem-v2?compare=previous'), 'toggle links to ?compare=previous');
	assert.ok(!defaultOut.body.includes('id="revision-diff-heading"'), 'default view omits diff panel');

	// Compare view renders inline diff panel with added/removed lines and Hide diff link
	const compareOut = render(ReaderPage, {
		props: {
			data: {
				...baseData,
				comparePrevious: true,
				previousComparison: {
					target: {
						category: 'agent',
						id: 'mem-v1',
						label: 'agent / #mem-v1',
						href: '/memories/agent/mem-v1'
					},
					previous: {
						category: 'agent',
						id: 'mem-v1',
						document: 'Policy header\nRotate tokens every 90 days.\nAudit weekly.',
						metadata: {}
					},
					unavailable: false,
					diff: {
						lines: [
							{ kind: 'hunk', text: '@@ -1,3 +1,3 @@', oldLineNumber: null, newLineNumber: null },
							{ kind: 'context', text: 'Policy header', oldLineNumber: 1, newLineNumber: 1 },
							{ kind: 'removed', text: 'Rotate tokens every 90 days.', oldLineNumber: 2, newLineNumber: null },
							{ kind: 'added', text: 'Rotate tokens every 30 days.', oldLineNumber: null, newLineNumber: 2 },
							{ kind: 'context', text: 'Audit weekly.', oldLineNumber: 3, newLineNumber: 3 }
						],
						addedCount: 1,
						removedCount: 1,
						identical: false,
						clipped: false
					}
				}
			},
			form: null
		}
	});
	assert.ok(compareOut.body.includes('Hide diff'), 'compare view shows Hide diff link');
	assert.ok(compareOut.body.includes('id="revision-diff-heading"'), 'compare view renders diff panel');
	assert.ok(compareOut.body.includes('Changes from agent / #mem-v1'), 'diff header shows predecessor label');
	assert.ok(compareOut.body.includes('Rotate tokens every 90 days.'), 'diff renders removed line');
	assert.ok(compareOut.body.includes('Rotate tokens every 30 days.'), 'diff renders added line');
	assert.match(compareOut.body, /class="sr-only">added: </, 'added lines are not colour-only');
	assert.match(compareOut.body, /class="sr-only">removed: </, 'removed lines are not colour-only');

	// Missing predecessor renders graceful notice without hiding document
	const unavailableOut = render(ReaderPage, {
		props: {
			data: {
				...baseData,
				comparePrevious: true,
				previousComparison: {
					target: {
						category: 'agent',
						id: 'mem-v1',
						label: 'agent / #mem-v1',
						href: '/memories/agent/mem-v1'
					},
					previous: null,
					unavailable: true,
					diff: null
				}
			},
			form: null
		}
	});
	assert.ok(
		unavailableOut.body.includes('Previous revision (agent / #mem-v1) is unavailable'),
		'unavailable predecessor shows graceful notice'
	);
	assert.ok(
		unavailableOut.body.includes('Rotate tokens every 30 days.'),
		'current document remains visible when predecessor is unavailable'
	);
});

test('reader SSR renders Superseded revision banner for redacted superseded memory with no lifecycle form or replacement link', async () => {
	const manifestUrl = pathToFileURL(path.join(dashboardDir, 'build', 'server', 'manifest.js')).href;
	const { manifest } = await import(manifestUrl);

	const readerRoute = manifest._.routes.find((r) => r.id === '/memories/[category]/[id]');
	assert.ok(readerRoute, 'memory reader route should exist in built server manifest');
	const ReaderPage = await (await manifest._.nodes[readerRoute.page.leaf]()).component();

	const redactedMemory = {
		category: 'agent',
		id: 'mem-4821',
		document: '## Q4 Production Freeze Window\n\nAll non-critical production deployments are paused.',
		lifecycle_status: 'superseded',
		metadata: {
			title: 'Deployment freeze policy for Q4',
			memory_kind: 'decision',
			retention: 'normal',
			source: 'agent',
			recorded_at: '2026-12-09T00:00:00Z',
			lifecycle_status: 'archived',
			superseded: true
		}
	};

	const baseRedactedData = {
		memory: redactedMemory,
		title: 'Deployment freeze policy for Q4',
		dateLabel: 'Dec 9, 2026',
		dateTime: '2026-12-09T00:00:00.000Z',
		originalPath: '/memories/agent/mem-4821/original',
		originals: false,
		relatedLinks: [],
		provenanceDetails: [
			{ label: 'Category', value: 'agent' },
			{ label: 'ID', value: 'mem-4821' },
			{ label: 'Status', value: 'superseded' }
		],
		isEmail: false,
		thread: null,
		threadUnavailable: false,
		attachments: [],
		attachmentsUnavailable: false,
		historyStream: null,
		relatedStream: null,
		comparePrevious: false,
		previousComparison: null
	};

	const redactedOut = render(ReaderPage, { props: { data: baseRedactedData, form: null } });
	assert.match(
		redactedOut.body,
		/<div[^>]*role="status"[^>]*>[\s\S]*?Superseded revision: this record has been replaced by a memory outside the categories enabled on this gateway\. Superseded memories can't be restored\.[\s\S]*?<\/div>/,
		'redacted superseded memory renders the Superseded revision status banner'
	);
	assert.ok(!redactedOut.body.includes('Open replacement'), 'redacted superseded memory must not render Open replacement link');
	assert.ok(!redactedOut.body.includes('Open active head'), 'redacted superseded memory must not render Open active head link');
	assert.ok(!redactedOut.body.includes('Open latest revision'), 'redacted superseded memory must not render Open latest revision link');
	assert.ok(!redactedOut.body.includes('id="reader-lifecycle-reason"'), 'redacted superseded memory must not render lifecycle form');
	assert.ok(!redactedOut.body.includes('formaction="?/restore"'), 'redacted superseded memory must not render restore action');
	assert.ok(!redactedOut.body.includes('aria-controls="supersede-composer"'), 'redacted superseded memory must not render Supersede button');
	assert.ok(redactedOut.body.includes('copy link'), 'redacted superseded memory keeps copy link action');

	// Expired + redacted superseded memory suppresses the duplicate linkless banner because the expired banner already notes supersession.
	const expiredRedactedOut = render(ReaderPage, {
		props: {
			data: {
				...baseRedactedData,
				memory: {
					...redactedMemory,
					lifecycle_status: 'expired',
					metadata: { ...redactedMemory.metadata, retention: 'ephemeral', superseded: true }
				}
			},
			form: null
		}
	});
	assert.ok(
		expiredRedactedOut.body.includes('Expired ephemeral memory:') &&
			expiredRedactedOut.body.includes('has already been superseded'),
		'expired redacted memory keeps the expired superseded banner'
	);
	assert.ok(
		!expiredRedactedOut.body.includes('Superseded revision:'),
		'expired redacted memory suppresses duplicate linkless Superseded revision banner'
	);
});

test('query-parameter navigations skip +layout.server.ts and issue 0 primary, attachments, or history gateway calls', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-layout-split-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const gatewayCalls = [];
	const largeBody = 'Large email line for layout-loader reuse benchmark. '.repeat(5000);
	const largeEmail = {
		category: 'emails',
		id: 'e-large',
		document: largeBody,
		metadata: {
			subject: 'Quarterly review thread',
			sender: 'Alice <alice@example.com>',
			recorded_at: '2026-12-10T09:00:00Z',
			lifecycle_status: 'active',
			supersedes_category: 'emails',
			supersedes_id: 'e-prev'
		}
	};

	const gateway = createServer((req, res) => {
		const url = new URL(req.url ?? '/', 'http://gateway.test');
		gatewayCalls.push(`${req.method} ${url.pathname}${url.search}`);
		const send = (status, body) => {
			res.writeHead(status, { 'Content-Type': 'application/json' });
			res.end(JSON.stringify(body));
		};
		if (url.pathname === '/v1/queue-status') {
			return send(200, { totals: { embedding_pending: 0, enrichment_pending: 0 }, categories: {}, generated_at: '2026-12-12T00:00:00Z' });
		}
		if (url.pathname === '/v1/memories/emails/e-large') {
			return send(200, largeEmail);
		}
		if (url.pathname === '/v1/memories/emails/e-prev') {
			return send(200, {
				category: 'emails',
				id: 'e-prev',
				document: 'Previous version of email.',
				metadata: { lifecycle_status: 'archived' }
			});
		}
		if (url.pathname === '/v1/memories/emails/e-large/attachments') {
			return send(200, { attachments: [{ index: 0, name: 'deck.pdf', size: 4096 }] });
		}
		if (url.pathname === '/v1/memories/emails/e-large/history') {
			return send(200, {
				items: [{ category: 'emails', id: 'e-prev', lifecycle_status: 'archived', summary: 'Prev' }],
				requested_index: 1,
				head: { category: 'emails', id: 'e-large', lifecycle_status: 'active' },
				truncated: false,
				broken_link: false
			});
		}
		if (url.pathname === '/v1/memories/emails/e-large/thread') {
			const offset = Number(url.searchParams.get('offset') ?? '0');
			return send(200, {
				total: 25,
				partial: false,
				messages: [
					{
						id: `e-msg-${offset}`,
						document: `Thread page at offset ${offset}`,
						metadata: { subject: `Re: Quarterly review (${offset})`, sender: 'Bob <bob@example.com>' }
					}
				]
			});
		}
		if (url.pathname === '/v1/memories/emails/e-large/related') {
			const includeInactive = url.searchParams.get('include_inactive') === 'true';
			return send(200, {
				related_to: includeInactive
					? [{ category: 'agent', id: 'a-old', document: 'Archived related note', lifecycle_status: 'archived' }]
					: [],
				referenced_by: [],
				truncated: false
			});
		}
		return send(404, { detail: `Unexpected: ${url.pathname}` });
	});
	await new Promise((resolve, reject) => {
		gateway.on('error', reject);
		gateway.listen(gatewayPort, '127.0.0.1', resolve);
	});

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
			MEMORY_ORIGINAL_CATEGORIES: 'emails',
			MEMORY_READER_TRUST_PROXY: 'true'
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});
	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc);

		// 1. Initial full SSR load fetches primary memory, attachments, history, thread, and related.
		gatewayCalls.length = 0;
		const initialRes = await fetch(`${baseUrl}/memories/emails/e-large?thread_offset=0`);
		assert.equal(initialRes.status, 200, stderr);
		const initialHtml = await initialRes.text();
		assert.ok(initialHtml.includes('Quarterly review thread'), 'initial SSR renders email subject');
		assert.ok(
			initialHtml.includes('uses:{params:["category","id"]}'),
			'layout server loader must only track params (category, id) and never url or search_params'
		);
		assert.ok(gatewayCalls.some((c) => c === 'GET /v1/memories/emails/e-large'));
		assert.ok(gatewayCalls.some((c) => c === 'GET /v1/memories/emails/e-large/attachments'));
		assert.ok(gatewayCalls.some((c) => c.startsWith('GET /v1/memories/emails/e-large/history')));

		// 2. Client-side thread pagination (?thread_offset=10) invalidates only +page.server.ts (001).
		gatewayCalls.length = 0;
		const paginateRes = await fetch(
			`${baseUrl}/memories/emails/e-large/__data.json?thread_offset=10&x-sveltekit-invalidated=001`
		);
		assert.equal(paginateRes.status, 200, stderr);
		const paginatePayload = await paginateRes.text();
		assert.ok(paginatePayload.includes('Thread page at offset 10'), 'paginated thread payload delivered');
		assert.ok(
			Buffer.byteLength(paginatePayload, 'utf8') < 10_000,
			`expected compact __data.json payload without 250 KB document, got ${Buffer.byteLength(paginatePayload, 'utf8')} bytes`
		);
		assert.deepEqual(
			gatewayCalls.sort(),
			[
				'GET /v1/memories/emails/e-large/related',
				'GET /v1/memories/emails/e-large/thread?limit=10&offset=10'
			],
			'thread pagination must issue 0 calls to primary memory, /attachments, or /history'
		);

		// 3. Toggling #related-include-inactive (?include_inactive=true) invalidates only +page.server.ts (001).
		gatewayCalls.length = 0;
		const toggleRes = await fetch(
			`${baseUrl}/memories/emails/e-large/__data.json?include_inactive=true&x-sveltekit-invalidated=001`
		);
		assert.equal(toggleRes.status, 200, stderr);
		const togglePayload = await toggleRes.text();
		assert.ok(togglePayload.includes('Archived related note'), 'inactive related payload delivered');
		assert.ok(
			Buffer.byteLength(togglePayload, 'utf8') < 10_000,
			`expected compact __data.json payload on related toggle, got ${Buffer.byteLength(togglePayload, 'utf8')} bytes`
		);
		assert.deepEqual(
			gatewayCalls.sort(),
			[
				'GET /v1/memories/emails/e-large/related?include_inactive=true',
				'GET /v1/memories/emails/e-large/thread?limit=10&offset=0'
			],
			'toggling inactive related memories must issue 0 calls to primary memory, /attachments, or /history'
		);

		// 4. Opt-in ?compare=previous resolves parent() lazily to compute predecessor diff.
		gatewayCalls.length = 0;
		const compareRes = await fetch(
			`${baseUrl}/memories/emails/e-large/__data.json?compare=previous&x-sveltekit-invalidated=001`
		);
		assert.equal(compareRes.status, 200, stderr);
		const comparePayload = await compareRes.text();
		assert.ok(comparePayload.includes('Previous version of email.'), 'compare=previous resolves predecessor diff');
		assert.ok(gatewayCalls.includes('GET /v1/memories/emails/e-prev'), 'compare=previous fetches predecessor');
	} finally {
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
