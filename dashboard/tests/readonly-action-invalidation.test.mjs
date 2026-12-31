import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const MAIL_TOKEN = 'mail-admin-secret-token';
const GATEWAY_TOKEN = 'dashboard-gateway-token';
const PASSWORD = 'test-password-123';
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

function startFakeGateway(port, calls) {
	const server = createServer((req, res) => {
		const chunks = [];
		req.on('data', (chunk) => chunks.push(chunk));
		req.on('end', () => {
			const url = new URL(req.url ?? '/', 'http://gateway.test');
			const send = (status, body) => {
				res.writeHead(status, { 'Content-Type': 'application/json' });
				res.end(JSON.stringify(body));
			};
			let body = {};
			try {
				body = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : {};
			} catch {
				body = {};
			}
			calls.push({ method: req.method, pathname: url.pathname, body });

			if (url.pathname === '/v1/queue-status') {
				return send(200, {
					totals: { embedding_pending: 0, enrichment_pending: 0 },
					categories: {},
					generated_at: '2026-12-12T00:00:00Z'
				});
			}
			if (url.pathname.startsWith('/v1/memories/') && req.method === 'GET') {
				return send(200, { memories: [] });
			}
			if (url.pathname === '/v1/recall' && req.method === 'POST') {
				return send(200, {
					results: [
						{
							category: 'agent',
							id: 'mem-1',
							document: 'Sample recalled memory',
							metadata: { lifecycle_status: 'active' }
						}
					]
				});
			}
			if (url.pathname === '/v1/mail/accounts') {
				return send(200, { accounts: ['work'] });
			}
			if (url.pathname === '/v1/mail/list') {
				return send(200, { messages: [], next_before_uid: null });
			}
			if (url.pathname === '/v1/mail/history') {
				return send(200, { actions: [] });
			}
			if (url.pathname === '/v1/mail/preview') {
				return send(200, {
					to: 'alice@example.com',
					subject: 'Re: Hello',
					body: 'Preview body',
					version: 'v3',
					draft_id: body.draft_id ?? 'draft-9'
				});
			}
			if (url.pathname === '/v1/mail/draft') {
				if (body.subject === 'Trigger error') {
					return send(409, { detail: 'Request already recorded. Check history before taking further action.' });
				}
				return send(200, {
					draft_id: body.draft_id || 'draft-new',
					version: 'v1',
					status: 'completed',
					action_id: `act-draft-${calls.filter((c) => c.pathname === '/v1/mail/draft').length}`
				});
			}
			if (url.pathname === '/v1/mail/flag') {
				if (body.memory_id === 'conflict') {
					return send(409, { detail: 'Request already recorded. Check history before taking further action.' });
				}
				return send(200, {
					status: 'completed',
					action_id: `act-flag-${calls.filter((c) => c.pathname === '/v1/mail/flag').length}`
				});
			}
			if (url.pathname === '/v1/mail/archive') {
				return send(200, {
					status: 'completed',
					action_id: `act-archive-${calls.filter((c) => c.pathname === '/v1/mail/archive').length}`
				});
			}
			if (url.pathname === '/v1/mail/move') {
				return send(200, {
					status: 'completed',
					action_id: `act-move-${calls.filter((c) => c.pathname === '/v1/mail/move').length}`
				});
			}
			return send(404, { detail: `Unexpected: ${req.method} ${url.pathname}` });
		});
	});
	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

function spawnDashboard({ port, gatewayPort, dataDir }) {
	const baseUrl = `http://127.0.0.1:${port}`;
	const proc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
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
	return { proc, baseUrl, stderr: () => stderr };
}

async function stop(proc) {
	if (proc.exitCode !== null) return;
	proc.kill('SIGTERM');
	await new Promise((resolve) => proc.once('exit', resolve));
}

test('read-only dashboard forms disable invalidateAll while mutating forms keep default invalidation', async () => {
	const mailSource = await readFile(path.join(dashboardDir, 'src/routes/mail/+page.svelte'), 'utf8');
	const homeSource = await readFile(path.join(dashboardDir, 'src/routes/+page.svelte'), 'utf8');

	// Both makeEnhancer helpers disable invalidateAll and use targeted invalidate(...)
	assert.match(
		mailSource,
		/makeEnhancer\s*=\s*\(\s*action:\s*string,\s*options\?:\s*\{\s*invalidate\?:\s*string\s*\|\s*false\s*\|\s*\(\(submittedFolder:\s*string\)\s*=>\s*string\s*\|\s*false\);\s*\}\s*\)/,
		'mail makeEnhancer should accept optional targeted invalidate option'
	);
	assert.match(
		mailSource,
		/const\s+submittedFolder\s*=\s*String\(formData\.get\('folder'\)\s*\?\?\s*''\)\.trim\(\)/,
		'mail makeEnhancer should capture submittedFolder from formData at submit time'
	);
	assert.match(
		mailSource,
		/isSameMailFolder\(destination,\s*data\.folder\)\s*\|\|\s*isAllMailFolder\(data\.folder\)/,
		'moveInvalidateTarget should also invalidate app:mail on Gmail All Mail folders'
	);
	assert.match(
		mailSource,
		/await\s+update\(\{\s*reset:\s*action\s*!==\s*'draft',\s*invalidateAll:\s*false\s*\}\)/,
		'mail makeEnhancer should retain draft values and disable invalidateAll'
	);
	assert.match(
		mailSource,
		/options\?\.invalidate\s*===\s*undefined\s*\?\s*'app:mail'\s*:\s*options\.invalidate/,
		'mail makeEnhancer should default targeted invalidation to app:mail'
	);
	assert.match(
		mailSource,
		/await\s+invalidate\(invalidateTarget\)/,
		'mail makeEnhancer should call targeted invalidate(invalidateTarget)'
	);
	assert.match(
		homeSource,
		/makeEnhancer\s*=\s*\(action:\s*string,\s*options\?:\s*\{\s*invalidate\?:\s*string\s*\|\s*false\s*\}\)/,
		'home makeEnhancer should accept optional targeted invalidate option'
	);
	assert.match(
		homeSource,
		/await\s+update\(\{\s*invalidateAll:\s*false,\s*reset:\s*action\s*!==\s*'store'\s*\|\|\s*result\.type\s*===\s*'success'\s*\}\)/,
		'home makeEnhancer should disable invalidateAll'
	);
	assert.match(
		homeSource,
		/const\s+target\s*=\s*options\?\.invalidate\s*===\s*undefined\s*\?\s*'app:memories'\s*:\s*options\.invalidate/,
		'home makeEnhancer should default targeted invalidation to app:memories'
	);
	assert.match(
		homeSource,
		/await\s+invalidate\(target\)/,
		'home makeEnhancer should call targeted invalidate(target)'
	);

	// Read-only actions disable invalidation
	assert.match(
		mailSource,
		/<form[^>]*action="\?\/preview"[^>]*use:enhance=\{makeEnhancer\('preview',\s*\{\s*invalidate:\s*false\s*\}\)\}/,
		'?/preview form must disable invalidation'
	);
	assert.match(
		mailSource,
		/<form[^>]*action="\?\/draft"[^>]*use:enhance=\{makeEnhancer\('draft',\s*\{\s*invalidate:\s*\(\)\s*=>\s*\(isDraftsFolder\(data\.folder\)\s*\?\s*'app:mail'\s*:\s*false\)\s*\}\)\}/,
		'?/draft form must only invalidate app:mail on Drafts folders'
	);
	assert.match(
		homeSource,
		/<form[^>]*action="\?\/recall"[^>]*use:enhance=\{makeEnhancer\('recall',\s*\{\s*invalidate:\s*false\s*\}\)\}/,
		'?/recall form must disable invalidation'
	);

	// Triage actions disable invalidation (with folder-aware fallbacks for archive and move)
	assert.match(
		mailSource,
		/<form[^>]*action="\?\/archive"[^>]*use:enhance=\{makeEnhancer\(`archive-\$\{key\}`,\s*\{\s*invalidate:\s*\(\)\s*=>\s*\(isArchiveFolder\(data\.folder\)\s*\?\s*'app:mail'\s*:\s*false\)\s*\}\)\}/,
		'?/archive form must only invalidate app:mail on Archive folders'
	);
	const flagMatches = [...mailSource.matchAll(/<form[^>]*action="\?\/flag"[^>]*>/g)];
	assert.equal(flagMatches.length, 2, 'expected two ?/flag forms in mail/+page.svelte');
	for (const [tag] of flagMatches) {
		assert.match(
			tag,
			/use:enhance=\{makeEnhancer\(`flag-(?:seen|flagged)-\$\{key\}`,\s*\{\s*invalidate:\s*false\s*\}\)\}/,
			'?/flag forms must disable invalidation'
		);
	}
	assert.match(
		mailSource,
		/<form[^>]*action="\?\/move"[^>]*use:enhance=\{makeEnhancer\(`move-\$\{key\}`,\s*\{\s*invalidate:\s*moveInvalidateTarget\s*\}\)\}/,
		'?/move form must use moveInvalidateTarget for same-folder fallback'
	);

	// Send and undo in mail/+page.svelte keep default targeted invalidation ('app:mail')
	for (const action of ['send', 'undo']) {
		const matches = [...mailSource.matchAll(new RegExp(`<form[^>]*action="\\?\\/${action}"[^>]*>`, 'g'))];
		assert.ok(matches.length >= 1, `expected at least one ?/${action} form in mail/+page.svelte`);
		for (const [tag] of matches) {
			assert.ok(tag.includes('use:enhance={makeEnhancer('), `?/${action} should use makeEnhancer`);
			assert.ok(!tag.includes('invalidate'), `mutating ?/${action} must keep default targeted app:mail invalidation`);
		}
	}

	// Every mutating form in +page.svelte keeps default targeted invalidation ('app:memories')
	const storeMatches = [...homeSource.matchAll(/<form[^>]*action="\?\/store"[^>]*>/g)];
	assert.equal(storeMatches.length, 1, 'expected ?/store form in +page.svelte');
	assert.ok(storeMatches[0][0].includes('use:enhance={makeEnhancer('), '?/store should use makeEnhancer');
	assert.ok(!storeMatches[0][0].includes('invalidate'), 'mutating ?/store must keep default targeted app:memories invalidation');

	const lifecycleMatches = [...homeSource.matchAll(/<form[^>]*action=\{'\?\/'\+action\}[^>]*>/g)];
	assert.equal(lifecycleMatches.length, 1, 'expected lifecycle action form in +page.svelte');
	assert.ok(lifecycleMatches[0][0].includes('use:enhance={makeEnhancer('), 'lifecycle form should use makeEnhancer');
	assert.ok(
		!lifecycleMatches[0][0].includes('invalidate'),
		'mutating lifecycle actions (?/archive, ?/forget, ?/restore) must keep default targeted app:memories invalidation'
	);
});

test('POST /mail?/preview and POST /?/recall each trigger only 1 gateway call and 0 loader/observability calls', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-readonly-action-test-'));
	const statusDir = path.join(dataDir, 'status');
	await mkdir(statusDir, { recursive: true });
	await writeFile(
		path.join(statusDir, 'docs-worker.json'),
		JSON.stringify({ service: 'docs-worker', status: 'idle' })
	);

	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const calls = [];
	const gateway = await startFakeGateway(gatewayPort, calls);
	const { proc, baseUrl, stderr } = spawnDashboard({
		port: dashboardPort,
		gatewayPort,
		dataDir
	});

	try {
		await waitForServer(baseUrl, proc, { authorization: authHeader });

		// Enhanced POST /mail?/preview triggers only POST /v1/mail/preview
		calls.length = 0;
		const previewRes = await fetch(`${baseUrl}/mail?/preview`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				'x-sveltekit-action': 'true',
				accept: 'application/json',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({ account: 'work', draft_id: 'draft-9' }).toString()
		});
		assert.equal(previewRes.status, 200, `preview failed: ${stderr()}`);
		const previewText = await previewRes.text();
		assert.ok(previewText.includes('Preview body'), `expected preview body in response: ${previewText}`);
		assert.deepEqual(
			calls.map((c) => `${c.method} ${c.pathname}`),
			['POST /v1/mail/preview'],
			'POST /mail?/preview must only call /v1/mail/preview'
		);

		// Enhanced POST /mail?account=work&draft_id=draft-9&/preview triggers only POST /v1/mail/preview
		calls.length = 0;
		const previewWithDraftQueryRes = await fetch(`${baseUrl}/mail?account=work&draft_id=draft-9&/preview`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				'x-sveltekit-action': 'true',
				accept: 'application/json',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({ account: 'work', draft_id: 'draft-10' }).toString()
		});
		assert.equal(previewWithDraftQueryRes.status, 200, `preview with draft_id failed: ${stderr()}`);
		await previewWithDraftQueryRes.text();
		assert.deepEqual(
			calls.map((c) => `${c.method} ${c.pathname}`),
			['POST /v1/mail/preview'],
			'POST /mail?draft_id=...&/preview must only call /v1/mail/preview'
		);

		// Enhanced POST /mail?account=work&draft_id=draft-9&/draft triggers only POST /v1/mail/draft
		// and returns nextRequestId + normalized historyEntry.
		calls.length = 0;
		const draftRes = await fetch(`${baseUrl}/mail?account=work&draft_id=draft-9&/draft`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				'x-sveltekit-action': 'true',
				accept: 'application/json',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({
				account: 'work',
				request_id: 'req-draft-1',
				to: 'alice@example.com',
				subject: 'Draft subject',
				body: 'Draft body',
				reply_to_id: '',
				draft_id: 'draft-9'
			}).toString()
		});
		assert.equal(draftRes.status, 200, `draft failed: ${stderr()}`);
		const draftText = await draftRes.text();
		assert.ok(draftText.includes('nextRequestId'), `expected nextRequestId in draft response: ${draftText}`);
		assert.ok(draftText.includes('mail-draft-'), `expected mail-draft-* nextRequestId: ${draftText}`);
		assert.ok(draftText.includes('historyEntry'), `expected historyEntry in draft response: ${draftText}`);
		assert.ok(draftText.includes('act-draft-1'), `expected action_id in draft response: ${draftText}`);
		assert.deepEqual(
			calls.map((c) => `${c.method} ${c.pathname}`),
			['POST /v1/mail/draft'],
			'POST /mail?/draft must only call /v1/mail/draft'
		);

		// Enhanced POST /mail?/draft worker error also rotates nextRequestId and triggers no loader calls.
		calls.length = 0;
		const draftErrRes = await fetch(`${baseUrl}/mail?account=work&/draft`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				'x-sveltekit-action': 'true',
				accept: 'application/json',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({
				account: 'work',
				request_id: 'req-draft-2',
				to: 'alice@example.com',
				subject: 'Trigger error',
				body: 'Draft body',
				reply_to_id: '',
				draft_id: ''
			}).toString()
		});
		assert.equal(draftErrRes.status, 200, `draft error response failed: ${stderr()}`);
		const draftErrText = await draftErrRes.text();
		assert.ok(draftErrText.includes('nextRequestId'), `expected nextRequestId on worker error: ${draftErrText}`);
		assert.ok(draftErrText.includes('mail-draft-'), `expected mail-draft-* nextRequestId on worker error: ${draftErrText}`);
		assert.deepEqual(
			calls.map((c) => `${c.method} ${c.pathname}`),
			['POST /v1/mail/draft'],
			'worker error on POST /mail?/draft must only call /v1/mail/draft'
		);

		// Enhanced POST /mail?/flag, ?/archive, and ?/move each trigger only 1 gateway POST and return deltas.
		for (const [action, fields, expectedPrefix] of [
			['flag', { account: 'work', request_id: 'req-flag-1', memory_id: 'e1', flag: 'seen', enabled: 'true' }, 'mail-flag-'],
			['archive', { account: 'work', request_id: 'req-arch-1', memory_id: 'e1' }, 'mail-archive-'],
			['move', { account: 'work', request_id: 'req-move-1', memory_id: 'e1', folder: 'Archive' }, 'mail-move-']
		]) {
			calls.length = 0;
			const res = await fetch(`${baseUrl}/mail?account=work&draft_id=draft-9&/${action}`, {
				method: 'POST',
				headers: {
					'content-type': 'application/x-www-form-urlencoded',
					'x-sveltekit-action': 'true',
					accept: 'application/json',
					origin: baseUrl,
					authorization: authHeader
				},
				body: new URLSearchParams(fields).toString()
			});
			assert.equal(res.status, 200, `${action} failed: ${stderr()}`);
			const text = await res.text();
			assert.ok(text.includes('nextRequestId'), `expected nextRequestId in ${action} response: ${text}`);
			assert.ok(text.includes(expectedPrefix), `expected ${expectedPrefix} in ${action} response: ${text}`);
			assert.ok(text.includes('historyEntry'), `expected historyEntry in ${action} response: ${text}`);
			assert.deepEqual(
				calls.map((c) => `${c.method} ${c.pathname}`),
				[`POST /v1/mail/${action}`],
				`POST /mail?/${action} must only call /v1/mail/${action}`
			);
		}

		// Worker error on POST /mail?/flag also rotates nextRequestId with 0 loader calls.
		calls.length = 0;
		const flagErrRes = await fetch(`${baseUrl}/mail?account=work&/flag`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				'x-sveltekit-action': 'true',
				accept: 'application/json',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({
				account: 'work',
				request_id: 'req-flag-conflict',
				memory_id: 'conflict',
				flag: 'seen',
				enabled: 'true'
			}).toString()
		});
		assert.equal(flagErrRes.status, 200, `flag error response failed: ${stderr()}`);
		const flagErrText = await flagErrRes.text();
		assert.ok(flagErrText.includes('nextRequestId'), `expected nextRequestId on flag error: ${flagErrText}`);
		assert.ok(flagErrText.includes('mail-flag-'), `expected mail-flag-* nextRequestId on flag error: ${flagErrText}`);
		assert.deepEqual(
			calls.map((c) => `${c.method} ${c.pathname}`),
			['POST /v1/mail/flag'],
			'worker error on POST /mail?/flag must only call /v1/mail/flag'
		);

		// Enhanced POST /?/recall triggers only POST /v1/recall (no /v1/memories/*, /v1/queue-status, or observability)
		calls.length = 0;
		const recallRes = await fetch(`${baseUrl}/?/recall`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				'x-sveltekit-action': 'true',
				accept: 'application/json',
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams({ query: 'sample', category: '' }).toString()
		});
		assert.equal(recallRes.status, 200, `recall failed: ${stderr()}`);
		const recallText = await recallRes.text();
		assert.ok(recallText.includes('Sample recalled memory'), `expected recall result in response: ${recallText}`);
		assert.ok(!recallText.includes('docs-worker'), 'recall action response must not run loadObservability');
		assert.deepEqual(
			calls.map((c) => `${c.method} ${c.pathname}`),
			['POST /v1/recall'],
			'POST /?/recall must only call /v1/recall'
		);
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
