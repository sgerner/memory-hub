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
			calls.push({ method: req.method, pathname: url.pathname, auth: req.headers.authorization ?? '', body });
			const pathname = url.pathname;

			// Home page dependencies.
			if (pathname === '/v1/queue-status') {
				return send(200, {
					totals: { embedding_pending: 0, enrichment_pending: 0 },
					categories: {},
					generated_at: '2026-12-12T00:00:00Z'
				});
			}
			if (pathname.startsWith('/v1/memories/')) return send(200, { memories: [] });

			if (!pathname.startsWith('/v1/mail/')) return send(404, { detail: `Unexpected: ${pathname}` });
			if (req.headers.authorization !== `Bearer ${MAIL_TOKEN}`) {
				return send(401, { detail: 'bad mail token' });
			}
			const action = pathname.slice('/v1/mail/'.length);
			if (action === 'accounts') return send(200, { accounts: ['work', 'personal'] });
			if (action === 'list') {
				if (body.account === 'personal') {
					return send(200, {
						messages: [
							{
								memory_id: 'p1',
								uid: 9,
								subject: 'Personal indexed',
								sender: 'Carol <carol@example.com>',
								date: '2026-12-12T08:00:00Z',
								flags: []
							}
						],
						next_before_uid: null
					});
				}
				return send(200, {
					messages: [
						{
							memory_id: 'e1',
							uid: 42,
							subject: 'Indexed hello',
							sender: 'Alice <alice@example.com>',
							date: '2026-12-12T10:00:00Z',
							flags: ['\\Seen']
						},
						{
							memory_id: null,
							uid: 41,
							subject: 'Live only message',
							sender: 'Bob <bob@example.com>',
							date: '2026-12-12T09:00:00Z',
							flags: []
						}
					],
					next_before_uid: 41
				});
			}
			if (action === 'history') {
				return send(200, {
					actions: [
						{
							action_id: 'act-draft',
							action: 'draft',
							account: 'work',
							draft_id: 'draft-9',
							memory_id: '42',
							status: 'completed'
						},
						{
							action_id: 'act-1',
							action: 'archive',
							account: body.account ?? 'work',
							status: 'completed',
							created_at: '2026-12-12T11:00:00Z',
							undoable: true
						},
						{
							action_id: 'act-2',
							action: 'send',
							account: body.account ?? 'work',
							status: 'sent',
							created_at: '2026-12-12T11:05:00Z',
							undoable: false
						}
					]
				});
			}
			if (action === 'preview') {
				return send(200, {
					to: 'alice@example.com',
					subject: 'Re: Indexed hello',
					body: 'Preview body text',
					version: 'v3',
					draft_id: body.draft_id,
					...(body.draft_id === 'missing' ? { reply_unavailable: true } : { reply_to_id: '42' })
				});
			}
			if (action === 'draft') {
				return send(200, {
					draft_id: body.draft_id === 'draft-new' ? 'draft-replaced' : body.draft_id ?? 'draft-new',
					version: 'v1',
					status: 'saved',
					action_id: 'act-draft'
				});
			}
			if (action === 'archive') return send(200, { status: 'completed', action_id: 'act-archive' });
			if (action === 'move') return send(200, { status: 'completed', action_id: 'act-move' });
			if (action === 'flag') return send(200, { status: 'completed', action_id: 'act-flag' });
			if (action === 'undo') return send(200, { status: 'completed', action_id: 'act-undo' });
			if (action === 'send') return send(200, { status: 'sent', action_id: 'act-send' });
			return send(404, { detail: `Unknown mail action: ${action}` });
		});
	});
	return new Promise((resolve, reject) => {
		server.on('error', reject);
		server.listen(port, '127.0.0.1', () => resolve(server));
	});
}

function spawnDashboard({ port, gatewayPort, dataDir, password }) {
	const baseUrl = `http://127.0.0.1:${port}`;
	const env = {
		...process.env,
		HOST: '127.0.0.1',
		PORT: String(port),
		ORIGIN: baseUrl,
		MEMORY_HUB_DATA_DIR: dataDir,
		MEMORY_GATEWAY_URL: `http://127.0.0.1:${gatewayPort}`,
		MEMORY_GATEWAY_TOKEN: GATEWAY_TOKEN,
		MEMORY_MAIL_ADMIN_TOKEN: MAIL_TOKEN,
		// Even with proxy trust on, /mail must not be bypassed in server 2.
		MEMORY_READER_TRUST_PROXY: 'true'
	};
	if (password === null) {
		delete env.MEMORY_DASHBOARD_PASSWORD;
	} else {
		env.MEMORY_DASHBOARD_PASSWORD = password;
	}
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

test('mail page: auth, no-store, mail token, paging, actions, draft/preview/confirmed send, undo', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-mail-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const calls = [];
	const gateway = await startFakeGateway(gatewayPort, calls);
	const { proc, baseUrl, stderr } = spawnDashboard({
		port: dashboardPort,
		gatewayPort,
		dataDir,
		password: PASSWORD
	});

	const mailCalls = () => calls.filter((call) => call.pathname.startsWith('/v1/mail/'));
	const postAction = async (action, fields, accept = '*/*') => {
		const res = await fetch(`${baseUrl}/mail?/${action}`, {
			method: 'POST',
			headers: {
				'content-type': 'application/x-www-form-urlencoded',
				accept,
				origin: baseUrl,
				authorization: authHeader
			},
			body: new URLSearchParams(fields).toString()
		});
		const text = await res.text();
		return { res, text };
	};

	try {
		await waitForServer(baseUrl, proc, { authorization: authHeader });

		// Unauthenticated /mail and its data payload are both rejected, no-store.
		for (const path of ['/mail', '/mail/__data.json', '/personal', '/personal/__data.json']) {
			const res = await fetch(`${baseUrl}${path}`);
			assert.equal(res.status, 401, `${path} unauthenticated should be 401; stderr=${stderr()}`);
			assert.match(res.headers.get('cache-control') ?? '', /no-store/);
			await res.text();
		}

		// Home links to /mail.
		const homeRes = await fetch(`${baseUrl}/`, { headers: { authorization: authHeader } });
		assert.equal(homeRes.status, 200, stderr());
		const home = await homeRes.text();
		assert.ok(home.includes('href="/mail"'), 'home should link to /mail');

		// Authenticated mail page renders with all calls using the mail token.
		calls.length = 0;
		const mailRes = await fetch(`${baseUrl}/mail`, { headers: { authorization: authHeader } });
		assert.equal(mailRes.status, 200, stderr());
		assert.match(mailRes.headers.get('cache-control') ?? '', /no-store/);
		const html = await mailRes.text();
		assert.ok(html.includes('Indexed hello'), 'indexed subject shown');
		assert.ok(html.includes('href="/memories/emails/e1"'), 'indexed subject links to reader');
		assert.ok(html.includes('Live only message'), 'live subject shown');
		assert.ok(!html.includes('href="/memories/emails/null"'), 'live message must not link to reader');
		assert.match(html, /not indexed · read-only|temporarily read-only/, 'live message is read-only');
		assert.ok(html.includes('before_uid=41'), 'older paging link present');
		assert.ok(!html.includes('aria-disabled="true"'), 'disabled pager must not use span with aria-disabled');
		assert.match(
			html,
			/<button[^>]*type="button"[^>]*class="btn preset-tonal-surface[^"]*"[^>]*disabled[^>]*>← newest messages<\/button>/,
			'disabled pager control renders as native disabled button'
		);
		assert.ok(html.includes('act-1'), 'history action shown');
		assert.ok(html.includes('undo'), 'undo control shown');
		assert.ok(html.includes('Preview body') === false, 'no preview before one is requested');
		assert.ok(!html.includes(MAIL_TOKEN), 'mail token must never reach the client');
		assert.ok(!html.includes(GATEWAY_TOKEN), 'gateway token must never reach the client');

		// Move-folder input exposes a visible label with sr-only subject context and persistent format hint via aria-describedby.
		const moveLabelMatch = html.match(
			/<label\b[^>]*\bfor="move-folder-e1"[^>]*>Destination folder<span\b[^>]*\bclass="[^"]*sr-only[^"]*"[^>]*>\s*for Indexed hello\s*<\/span><\/label>/
		);
		assert.ok(moveLabelMatch, 'move-folder label must be visible with sr-only subject context');
		const moveLabelOpenTag = moveLabelMatch[0].match(/^<label\b[^>]*>/)?.[0] ?? '';
		assert.ok(!/\bsr-only\b/.test(moveLabelOpenTag), 'move-folder <label> itself must not be sr-only');
		const moveInputMatch = html.match(/<input\b[^>]*\bid="move-folder-e1"[^>]*>/);
		assert.ok(moveInputMatch, 'expected #move-folder-e1 input');
		assert.match(
			moveInputMatch[0],
			/\baria-describedby="move-folder-e1-hint"/,
			'#move-folder-e1 must reference #move-folder-e1-hint via aria-describedby'
		);
		assert.ok(
			!/\bplaceholder=/i.test(moveInputMatch[0]),
			'#move-folder-e1 must not rely on placeholder-only format hint'
		);
		assert.match(
			html,
			/<p\b[^>]*\bid="move-folder-e1-hint"[^>]*>\s*e\.g\. Archive\s*<\/p>/,
			'expected persistent #move-folder-e1-hint format hint'
		);

		// Draft preview rendered via query uses a named section landmark and focusable body region.
		const reviewHref = html.match(/href="([^"]+)">Review draft<\/a/)?.[1]?.replaceAll('&amp;', '&');
		assert.equal(reviewHref, '/mail?account=work&draft_id=draft-9');
		assert.ok(html.includes('href="/memories/emails/42"'));
		const previewPageRes = await fetch(new URL(reviewHref, baseUrl), {
			headers: { authorization: authHeader }
		});
		assert.equal(previewPageRes.status, 200, stderr());
		const previewHtml = await previewPageRes.text();
		assert.match(previewHtml, /id="draft-reply-to"[^>]*value="42"/);
		assert.match(previewHtml, /id="draft-id"[^>]*value="draft-9"/);
		assert.ok(previewHtml.includes('View original message'));
		assert.ok(!mailCalls().some((c) => /\/(draft|send)$/.test(c.pathname)));
		assert.match(
			previewHtml,
			/<section[^>]*class="[^"]*mt-10[^"]*"[^>]*aria-labelledby="preview-card-heading"/,
			'draft preview card renders as a named section landmark'
		);
		assert.match(
			previewHtml,
			/<p[^>]*id="preview-body-label"[^>]*>Body<\/p>/,
			'draft preview body label has id for aria-labelledby'
		);
		assert.match(
			previewHtml,
			/<pre[^>]*tabindex="0"[^>]*role="region"[^>]*aria-labelledby="preview-body-label"[^>]*class="[^"]*max-h-96[^"]*"[^>]*>/,
			'draft preview body is keyboard-focusable with region role and label'
		);

		assert.ok(mailCalls().length >= 3, 'accounts/list/history called');
		assert.ok(mailCalls().every((call) => call.auth === `Bearer ${MAIL_TOKEN}`), 'all mail calls use mail token');
		assert.ok(mailCalls().every((call) => call.method === 'POST'));
		assert.deepEqual(mailCalls().find((c) => c.pathname.endsWith('/accounts'))?.body, {});
		assert.deepEqual(mailCalls().find((c) => c.pathname.endsWith('/list'))?.body, {
			account: 'work',
			folder: 'INBOX',
			limit: 20
		});

		// Data payload is authenticated and no-store too, without secrets.
		const dataRes = await fetch(`${baseUrl}/mail/__data.json`, { headers: { authorization: authHeader } });
		assert.equal(dataRes.status, 200, stderr());
		assert.match(dataRes.headers.get('cache-control') ?? '', /no-store/);
		const dataText = await dataRes.text();
		assert.ok(dataText.includes('Indexed hello'));
		assert.ok(!dataText.includes(MAIL_TOKEN));

		// Account selection via query picks the other account.
		const personalRes = await fetch(`${baseUrl}/mail?account=personal`, {
			headers: { authorization: authHeader }
		});
		const personalHtml = await personalRes.text();
		assert.ok(personalHtml.includes('Personal indexed'));
		assert.ok(!personalHtml.includes('Indexed hello'));

		// Draft (reply) saves without sending anything.
		calls.length = 0;
		const draft = await postAction('draft', {
			account: 'work',
			to: 'alice@example.com',
			subject: 'Re: Indexed hello',
			body: 'Reply body',
			reply_to_id: '42',
			draft_id: ''
		}, 'text/html');
		assert.equal(draft.res.status, 200, `draft action failed: ${draft.text} stderr=${stderr()}`);
		const draftCall = mailCalls().find((c) => c.pathname.endsWith('/draft'));
		assert.ok(draftCall, 'draft call recorded');
		assert.equal(draftCall.body.reply_to_id, '42');
		assert.ok(!('draft_id' in draftCall.body));
		assert.match(draft.text, /id="draft-id"[^>]*value="draft-new"/);
		assert.match(draft.text, /id="preview-draft-id"[^>]*value="draft-new"/);
		const replacement = await postAction('draft', {
			account: 'work', to: 'alice@example.com', subject: 'Re: Indexed hello',
			body: 'Edited reply', reply_to_id: '42', draft_id: 'draft-new'
		}, 'text/html');
		assert.equal(replacement.res.status, 200);
		assert.match(replacement.text, /id="draft-id"[^>]*value="draft-replaced"/);
		assert.match(replacement.text, /id="preview-draft-id"[^>]*value="draft-replaced"/);
		assert.match(replacement.text, /id="draft-reply-to"[^>]*value="42"/);
		assert.ok(!replacement.text.includes('name="confirm_send"'));
		assert.equal(typeof draftCall.body.request_id, 'string');
		assert.ok(!mailCalls().some((c) => c.pathname.endsWith('/send')), 'saving a draft must not send');

		// Preview loads the exact draft.
		const preview = await postAction('preview', { account: 'work', draft_id: 'draft-9' });
		assert.equal(preview.res.status, 200, `preview action failed: ${preview.text}`);
		assert.ok(
			mailCalls().some((c) => c.pathname.endsWith('/preview') && c.body.draft_id === 'draft-9'),
			'preview call recorded'
		);

		const unresolved = await postAction('preview', { account: 'personal', draft_id: 'missing' }, 'text/html');
		assert.match(unresolved.text, /The original message could not be identified/);
		assert.match(unresolved.text, /<button[^>]*disabled[^>]*>\s*save draft/);
		assert.match(unresolved.text, /id="draft-account"[^>]*>[\s\S]*?<option value="personal" selected/);
		assert.equal(mailCalls().filter((c) => c.pathname.endsWith('/draft')).length, 2);

		// Send without explicit confirmation is rejected before the gateway.
		calls.length = 0;
		const unconfirmed = await postAction('send', {
			account: 'work',
			draft_id: 'draft-9',
			version: 'v3'
		});
		// Non-enhanced SvelteKit action failures answer 200 with a failure payload.
		assert.ok(
			unconfirmed.res.status === 400 || unconfirmed.text.includes('"failure"'),
			`unconfirmed send should fail: ${unconfirmed.text}`
		);
		assert.ok(unconfirmed.text.includes('Confirm sending this exact draft version'), unconfirmed.text);
		assert.equal(mailCalls().length, 0, 'unconfirmed send must not reach the gateway');

		// Confirmed send forwards draft_id + version only.
		const sent = await postAction('send', {
			account: 'work',
			draft_id: 'draft-9',
			version: 'v3',
			confirm_send: 'on'
		});
		assert.equal(sent.res.status, 200, `send failed: ${sent.text} stderr=${stderr()}`);
		const sendCall = mailCalls().find((c) => c.pathname.endsWith('/send'));
		assert.ok(sendCall, 'send call recorded');
		assert.deepEqual(
			{ draft_id: sendCall.body.draft_id, version: sendCall.body.version, account: sendCall.body.account },
			{ draft_id: 'draft-9', version: 'v3', account: 'work' }
		);
		assert.equal(typeof sendCall.body.request_id, 'string');
		assert.ok(!('confirm_send' in sendCall.body));

		// Archive / flag / move / undo forward the contract payloads.
		calls.length = 0;
		for (const [action, fields, expectations] of [
			['archive', { account: 'work', memory_id: 'e1' }, { memory_id: 'e1' }],
			['flag', { account: 'work', memory_id: 'e1', flag: 'flagged', enabled: 'true' }, { flag: 'flagged', enabled: true }],
			['move', { account: 'work', memory_id: 'e1', folder: 'Archive' }, { folder: 'Archive' }],
			['undo', { account: 'work', action_id: 'act-1' }, { action_id: 'act-1' }]
		]) {
			const before = mailCalls().length;
			const result = await postAction(action, fields);
			assert.equal(result.res.status, 200, `${action} failed: ${result.text} stderr=${stderr()}`);
			const call = mailCalls().slice(before).find((c) => c.pathname.endsWith(`/${action}`));
			assert.ok(call, `${action} call recorded`);
			for (const [name, value] of Object.entries(expectations)) assert.deepEqual(call.body[name], value);
			assert.equal(typeof call.body.request_id, 'string');
			assert.ok(String(call.body.request_id).length > 0);
		}

		// No bulk/delete endpoints were used anywhere.
		assert.ok(mailCalls().every((c) => !/delete|bulk/i.test(c.pathname)), 'no bulk/delete mail calls');
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});

test('mail requires a configured dashboard password even when proxy trust is on', async () => {
	const dataDir = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-mail-noauth-test-'));
	const gatewayPort = await getFreePort();
	const dashboardPort = await getFreePort();
	const calls = [];
	const gateway = await startFakeGateway(gatewayPort, calls);
	const { proc, baseUrl, stderr } = spawnDashboard({
		port: dashboardPort,
		gatewayPort,
		dataDir,
		password: null
	});

	try {
		await waitForServer(baseUrl, proc);
		for (const path of ['/mail', '/mail/__data.json', '/personal', '/personal/__data.json']) {
			const res = await fetch(`${baseUrl}${path}`, {
				headers: { authorization: authHeader }
			});
			assert.equal(res.status, 403, `${path} without configured password should be 403; stderr=${stderr()}`);
			assert.match(res.headers.get('cache-control') ?? '', /no-store/);
			await res.text();
		}
		assert.ok(calls.every((c) => !c.pathname.startsWith('/v1/mail/')), 'no mail gateway calls without auth config');
	} finally {
		await stop(proc);
		await new Promise((resolve) => gateway.close(resolve));
		await rm(dataDir, { recursive: true, force: true });
	}
});
