import assert from 'node:assert/strict';
import { after, before, describe, it } from 'node:test';
import { createServer, type ViteDevServer } from 'vite';

type Call = { url: string; auth: string; body: Record<string, unknown> };
type ActionFn = (event: { request: Request }) => Promise<Record<string, unknown>>;
type LoadFn = (event: {
	url: URL;
	setHeaders: (headers: Record<string, string>) => void;
}) => Promise<Record<string, unknown>>;

describe('mail route +page.server.ts', () => {
	let vite: ViteDevServer;
	let actions: Record<string, ActionFn>;
	let load: LoadFn;
	const originalFetch = globalThis.fetch;
	const originalGatewayUrl = process.env.MEMORY_GATEWAY_URL;
	const originalGatewayToken = process.env.MEMORY_GATEWAY_TOKEN;
	const originalMailToken = process.env.MEMORY_MAIL_ADMIN_TOKEN;
	const calls: Call[] = [];
	const waves: string[][] = [];
	let waveOpen = false;
	let fetchDelayMs = 0;
	let accountsOverride: (() => Response) | null = null;
	let writeOverride: ((action: string, body: Record<string, unknown>) => Response | Promise<Response>) | null = null;

	const json = (body: unknown, status = 200) =>
		new Response(JSON.stringify(body), {
			status,
			headers: { 'Content-Type': 'application/json' }
		});

	const formEvent = (fields: Record<string, string>) => {
		const form = new FormData();
		for (const [name, value] of Object.entries(fields)) form.set(name, value);
		return {
			request: new Request('http://localhost/mail', { method: 'POST', body: form })
		};
	};

	before(async () => {
		process.env.MEMORY_GATEWAY_URL = 'http://gateway.test';
		process.env.MEMORY_GATEWAY_TOKEN = 'dashboard-gateway-token';
		process.env.MEMORY_MAIL_ADMIN_TOKEN = 'mail-admin-token';

		globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			const body = init?.body ? JSON.parse(String(init.body)) : {};
			calls.push({
				url: urlStr,
				auth: String(new Headers(init?.headers).get('authorization')),
				body
			});
			const action = urlStr.split('/v1/mail/')[1];
			if (action) {
				if (!waveOpen) {
					waveOpen = true;
					waves.push([]);
					queueMicrotask(() => {
						waveOpen = false;
					});
				}
				waves[waves.length - 1].push(action);
			}
			if (fetchDelayMs > 0) {
				await new Promise((resolve) => setTimeout(resolve, fetchDelayMs));
			}
			if (urlStr.endsWith('/v1/mail/accounts')) {
				return accountsOverride ? accountsOverride() : json({ accounts: ['work'] });
			}
			if (urlStr.endsWith('/v1/mail/list')) {
				return json({
					messages: [
						{
							memory_id: 'e1',
							uid: 42,
							subject: 'Indexed hello',
							sender: 'Alice <alice@example.com>',
							date: '2026-12-12T10:00:00Z',
							flags: ['\\Seen']
						}
					],
					next_before_uid: 41
				});
			}
			if (urlStr.endsWith('/v1/mail/history')) return json({ actions: [] });
			if (urlStr.endsWith('/v1/mail/preview')) {
				return json({
					to: 'alice@example.com',
					subject: 'Draft subject',
					body: 'Draft body',
					version: 'v3',
					draft_id: body.draft_id
				});
			}
			if (urlStr.endsWith('/v1/mail/draft')) {
				return json({
					draft_id: body.draft_id ?? 'draft-new',
					version: 'v1',
					status: 'saved',
					action_id: 'act-draft'
				});
			}
			if (urlStr.endsWith('/v1/mail/send')) return json({ status: 'sent', action_id: 'act-send' });
			if (writeOverride && action && ['archive', 'move', 'flag', 'draft'].includes(action)) {
				return writeOverride(action, body);
			}
			if (urlStr.endsWith('/v1/mail/archive')) return json({ status: 'completed', action_id: 'act-archive' });
			if (urlStr.endsWith('/v1/mail/move')) return json({ status: 'completed', action_id: 'act-move' });
			if (urlStr.endsWith('/v1/mail/flag')) return json({ status: 'completed', action_id: 'act-flag' });
			if (urlStr.endsWith('/v1/mail/undo')) return json({ status: 'completed', action_id: 'act-undo' });
			return json({ detail: `Unexpected endpoint: ${urlStr}` }, 404);
		}) as typeof fetch;

		vite = await createServer({
			server: { middlewareMode: true },
			appType: 'custom',
			logLevel: 'silent'
		});
		const mod = (await vite.ssrLoadModule('/src/routes/mail/+page.server.ts')) as {
			load: LoadFn;
			actions: Record<string, ActionFn>;
		};
		load = mod.load;
		actions = mod.actions;
	});

	after(async () => {
		globalThis.fetch = originalFetch;
		if (originalGatewayUrl === undefined) delete process.env.MEMORY_GATEWAY_URL;
		else process.env.MEMORY_GATEWAY_URL = originalGatewayUrl;
		if (originalGatewayToken === undefined) delete process.env.MEMORY_GATEWAY_TOKEN;
		else process.env.MEMORY_GATEWAY_TOKEN = originalGatewayToken;
		if (originalMailToken === undefined) delete process.env.MEMORY_MAIL_ADMIN_TOKEN;
		else process.env.MEMORY_MAIL_ADMIN_TOKEN = originalMailToken;
		await vite.close();
	});

	it('load uses the mail admin token for every call and sets no-store', async () => {
		calls.length = 0;
		const headers: Record<string, string> = {};
		const data = await load({
			url: new URL('http://localhost/mail'),
			setHeaders: (value) => Object.assign(headers, value)
		});
		assert.deepEqual(
			calls.map((call) => call.url),
			[
				'http://gateway.test/v1/mail/accounts',
				'http://gateway.test/v1/mail/list',
				'http://gateway.test/v1/mail/history'
			]
		);
		assert.ok(calls.every((call) => call.auth === 'Bearer mail-admin-token'));
		assert.ok(!calls.some((call) => call.auth.includes('dashboard-gateway-token')));
		assert.deepEqual(calls[0].body, {});
		assert.deepEqual(calls[1].body, { account: 'work', folder: 'INBOX', limit: 20 });
		assert.equal(headers['cache-control'], 'private, no-store');
		assert.equal(data.account, 'work');
		assert.equal((data.messages as unknown[]).length, 1);
		assert.equal(data.next_before_uid, 41);
		assert.ok(!JSON.stringify(data).includes('mail-admin-token'));
	});

	it('draft validates one recipient and forwards reply/edit fields with a request_id', async () => {
		calls.length = 0;
		const invalid = (await actions.draft(
			formEvent({ account: 'work', to: 'a@example.com, b@example.com', subject: 'Hi', body: 'Body' })
		)) as { status?: number; data?: { message?: string } };
		assert.equal(invalid.status, 400);
		assert.match(invalid.data?.message ?? '', /exactly one/);
		assert.equal(calls.length, 0, 'invalid draft must not reach the gateway');

		const saved = (await actions.draft(
			formEvent({
				account: 'work',
				to: 'alice@example.com',
				subject: 'Re: Indexed hello',
				body: 'Reply body',
				reply_to_id: 'e1',
				draft_id: ''
			})
		)) as { draft?: { draft_id?: string; version?: string }; action_id?: string };
		assert.equal(calls.length, 1);
		assert.ok(calls[0].url.endsWith('/v1/mail/draft'));
		assert.equal(calls[0].auth, 'Bearer mail-admin-token');
		assert.equal(typeof calls[0].body.request_id, 'string');
		assert.ok(String(calls[0].body.request_id).length > 0);
		assert.deepEqual(
			{
				account: calls[0].body.account,
				to: calls[0].body.to,
				subject: calls[0].body.subject,
				body: calls[0].body.body,
				reply_to_id: calls[0].body.reply_to_id
			},
			{
				account: 'work',
				to: 'alice@example.com',
				subject: 'Re: Indexed hello',
				body: 'Reply body',
				reply_to_id: 'e1'
			}
		);
		assert.equal('draft_id' in calls[0].body, false);
		assert.equal(saved.draft?.draft_id, 'draft-new');
		assert.equal(saved.draft?.version, 'v1');
		assert.equal(saved.action_id, 'act-draft');
	});

	it('send requires explicit confirmation before calling the gateway', async () => {
		calls.length = 0;
		const unconfirmed = (await actions.send(
			formEvent({ account: 'work', draft_id: 'draft-9', version: 'v3' })
		)) as { status?: number; data?: { message?: string } };
		assert.equal(unconfirmed.status, 400);
		assert.match(unconfirmed.data?.message ?? '', /[Cc]onfirm/);
		assert.equal(calls.length, 0, 'unconfirmed send must not reach the gateway');

		const sent = (await actions.send(
			formEvent({ account: 'work', draft_id: 'draft-9', version: 'v3', confirm_send: 'on' })
		)) as { message?: string; action_id?: string };
		assert.equal(calls.length, 1);
		assert.ok(calls[0].url.endsWith('/v1/mail/send'));
		assert.equal(calls[0].body.account, 'work');
		assert.equal(calls[0].body.draft_id, 'draft-9');
		assert.equal(calls[0].body.version, 'v3');
		assert.equal(typeof calls[0].body.request_id, 'string');
		assert.equal('confirm_send' in calls[0].body, false);
		assert.equal(sent.action_id, 'act-send');
	});

	it('flag validates flag name and enabled state; archive forwards memory_id', async () => {
		calls.length = 0;
		const badFlag = (await actions.flag(
			formEvent({ account: 'work', memory_id: 'e1', flag: 'answered', enabled: 'true' })
		)) as { status?: number };
		assert.equal(badFlag.status, 400);
		const badEnabled = (await actions.flag(
			formEvent({ account: 'work', memory_id: 'e1', flag: 'seen', enabled: 'yes' })
		)) as { status?: number };
		assert.equal(badEnabled.status, 400);
		assert.equal(calls.length, 0);

		await actions.flag(
			formEvent({ account: 'work', memory_id: 'e1', flag: 'seen', enabled: 'false' })
		);
		assert.equal(calls.length, 1);
		assert.ok(calls[0].url.endsWith('/v1/mail/flag'));
		assert.equal(calls[0].body.flag, 'seen');
		assert.equal(calls[0].body.enabled, false);
		assert.equal(typeof calls[0].body.request_id, 'string');

		calls.length = 0;
		await actions.archive(formEvent({ account: 'work', memory_id: 'e1' }));
		assert.deepEqual(
			{ account: calls[0].body.account, memory_id: calls[0].body.memory_id },
			{ account: 'work', memory_id: 'e1' }
		);
		assert.equal(typeof calls[0].body.request_id, 'string');
	});

	it('reuses remembered default account in 1 wave on subsequent /mail loads and post-action reloads', async () => {
		const unhandled: unknown[] = [];
		const onUnhandled = (reason: unknown) => unhandled.push(reason);
		process.on('unhandledRejection', onUnhandled);
		fetchDelayMs = 50;
		try {
			calls.length = 0;
			waves.length = 0;
			const headers: Record<string, string> = {};
			const warm = await load({
				url: new URL('http://localhost/mail'),
				setHeaders: (value) => Object.assign(headers, value)
			});

			assert.deepEqual(waves, [['accounts', 'list', 'history']]);
			assert.equal(warm.account, 'work');
			assert.equal(headers['cache-control'], 'private, no-store');

			await actions.archive(formEvent({ account: 'work', memory_id: 'e1' }));

			calls.length = 0;
			waves.length = 0;
			const reloaded = await load({
				url: new URL('http://localhost/mail?draft_id=draft-9'),
				setHeaders: () => {}
			});

			assert.deepEqual(waves, [['accounts', 'list', 'history', 'preview']]);
			assert.equal(reloaded.account, 'work');
			assert.equal((reloaded.preview as { draft_id?: string } | null)?.draft_id, 'draft-9');
			assert.deepEqual(unhandled, []);
		} finally {
			fetchDelayMs = 0;
			accountsOverride = null;
			process.off('unhandledRejection', onUnhandled);
		}
	});

	it('updates, preserves, and clears the remembered default account across backend changes and errors', async () => {
		const unhandled: unknown[] = [];
		const onUnhandled = (reason: unknown) => unhandled.push(reason);
		process.on('unhandledRejection', onUnhandled);
		fetchDelayMs = 50;
		try {
			// Default account changes from 'work' to 'personal': 2-wave fallback updates the hint.
			accountsOverride = () => json({ accounts: ['personal', 'work'] });
			calls.length = 0;
			waves.length = 0;
			const switched = await load({
				url: new URL('http://localhost/mail'),
				setHeaders: () => {}
			});
			assert.deepEqual(waves, [
				['accounts', 'list', 'history'],
				['list', 'history']
			]);
			assert.equal(switched.account, 'personal');

			// Subsequent default load uses the refreshed 'personal' hint in 1 wave.
			calls.length = 0;
			waves.length = 0;
			const warmPersonal = await load({
				url: new URL('http://localhost/mail'),
				setHeaders: () => {}
			});
			assert.deepEqual(waves, [['accounts', 'list', 'history']]);
			assert.equal(warmPersonal.account, 'personal');
			assert.equal(calls[1].body.account, 'personal');

			// Transient accounts failure leaves the remembered hint intact without unhandled rejections.
			accountsOverride = () => json({ detail: 'Accounts temporarily down' }, 503);
			calls.length = 0;
			waves.length = 0;
			const errored = await load({
				url: new URL('http://localhost/mail'),
				setHeaders: () => {}
			});
			assert.deepEqual(waves, [['accounts', 'list', 'history']]);
			assert.deepEqual(errored.accounts, []);
			assert.equal(errored.backendError, 'Accounts temporarily down');

			// Recovery still runs in 1 wave using the preserved 'personal' hint.
			accountsOverride = () => json({ accounts: ['personal', 'work'] });
			calls.length = 0;
			waves.length = 0;
			const recovered = await load({
				url: new URL('http://localhost/mail'),
				setHeaders: () => {}
			});
			assert.deepEqual(waves, [['accounts', 'list', 'history']]);
			assert.equal(recovered.account, 'personal');

			// Authoritative empty accounts clears the hint.
			accountsOverride = () => json({ accounts: [] });
			calls.length = 0;
			waves.length = 0;
			const empty = await load({
				url: new URL('http://localhost/mail'),
				setHeaders: () => {}
			});
			assert.deepEqual(waves, [['accounts', 'list', 'history'], ['history']]);
			assert.deepEqual(empty.accounts, []);
			assert.equal(empty.account, null);
			assert.equal(empty.backendError, null);

			// Next load after accounts return runs in 2 waves (cold start) since hint was cleared.
			accountsOverride = () => json({ accounts: ['work'] });
			calls.length = 0;
			waves.length = 0;
			const cold = await load({
				url: new URL('http://localhost/mail'),
				setHeaders: () => {}
			});
			assert.deepEqual(waves, [['accounts'], ['list', 'history']]);
			assert.equal(cold.account, 'work');
			assert.deepEqual(unhandled, []);
		} finally {
			fetchDelayMs = 0;
			accountsOverride = null;
			process.off('unhandledRejection', onUnhandled);
		}
	});

	it('archive, move, and flag return historyEntry, nextRequestId, and delta fields with 1 gateway call each', async () => {
		calls.length = 0;
		const flagResult = (await actions.flag(
			formEvent({ account: 'work', memory_id: 'e1', flag: 'seen', enabled: 'true', request_id: 'req-flag-1' })
		)) as Record<string, unknown>;
		assert.equal(calls.length, 1);
		assert.equal(flagResult.operation, 'flag');
		assert.equal(flagResult.account, 'work');
		assert.equal(flagResult.memory_id, 'e1');
		assert.equal(flagResult.flag, 'seen');
		assert.equal(flagResult.enabled, true);
		assert.match(String(flagResult.nextRequestId), /^mail-flag-/);
		assert.notEqual(flagResult.nextRequestId, 'req-flag-1');
		const flagHistory = flagResult.historyEntry as Record<string, unknown>;
		assert.equal(flagHistory.action_id, 'act-flag');
		assert.equal(flagHistory.action, 'flag');
		assert.equal(flagHistory.account, 'work');
		assert.equal(flagHistory.memory_id, 'e1');
		assert.equal(flagHistory.undoable, true);
		assert.equal(flagHistory.actor, 'dashboard');

		calls.length = 0;
		const archiveResult = (await actions.archive(
			formEvent({ account: 'work', memory_id: 'e1', request_id: 'req-arch-1' })
		)) as Record<string, unknown>;
		assert.equal(calls.length, 1);
		assert.equal(archiveResult.operation, 'archive');
		assert.equal(archiveResult.account, 'work');
		assert.equal(archiveResult.memory_id, 'e1');
		assert.match(String(archiveResult.nextRequestId), /^mail-archive-/);
		const archiveHistory = archiveResult.historyEntry as Record<string, unknown>;
		assert.equal(archiveHistory.action_id, 'act-archive');
		assert.equal(archiveHistory.action, 'archive');
		assert.equal(archiveHistory.memory_id, 'e1');
		assert.equal(archiveHistory.undoable, true);

		calls.length = 0;
		const moveResult = (await actions.move(
			formEvent({ account: 'work', memory_id: 'e2', folder: 'Archive', request_id: 'req-move-1' })
		)) as Record<string, unknown>;
		assert.equal(calls.length, 1);
		assert.equal(moveResult.operation, 'move');
		assert.equal(moveResult.account, 'work');
		assert.equal(moveResult.memory_id, 'e2');
		assert.equal(moveResult.folder, 'Archive');
		assert.match(String(moveResult.nextRequestId), /^mail-move-/);
		const moveHistory = moveResult.historyEntry as Record<string, unknown>;
		assert.equal(moveHistory.action_id, 'act-move');
		assert.equal(moveHistory.action, 'move');
		assert.equal(moveHistory.memory_id, 'e2');
		assert.equal(moveHistory.undoable, true);
	});

	it('triage write failures return a fresh nextRequestId on both HTTP and network errors', async () => {
		try {
			writeOverride = () => json({ detail: 'Request already recorded.' }, 409);
			const conflict = (await actions.flag(
				formEvent({ account: 'work', memory_id: 'e1', flag: 'seen', enabled: 'true', request_id: 'req-1' })
			)) as { status?: number; data?: { error?: boolean; nextRequestId?: string; message?: string } };
			assert.equal(conflict.status, 409);
			assert.equal(conflict.data?.error, true);
			assert.match(String(conflict.data?.nextRequestId), /^mail-flag-/);
			assert.notEqual(conflict.data?.nextRequestId, 'req-1');

			writeOverride = () => {
				throw new Error('ECONNREFUSED');
			};
			const networkErr = (await actions.archive(
				formEvent({ account: 'work', memory_id: 'e1', request_id: 'req-2' })
			)) as { status?: number; data?: { error?: boolean; nextRequestId?: string } };
			assert.equal(networkErr.status, 502);
			assert.equal(networkErr.data?.error, true);
			assert.match(String(networkErr.data?.nextRequestId), /^mail-archive-/);
			assert.notEqual(networkErr.data?.nextRequestId, 'req-2');

			const moveNetErr = (await actions.move(
				formEvent({ account: 'work', memory_id: 'e1', folder: 'Archive', request_id: 'req-3' })
			)) as { status?: number; data?: { error?: boolean; nextRequestId?: string } };
			assert.equal(moveNetErr.status, 502);
			assert.equal(moveNetErr.data?.error, true);
			assert.match(String(moveNetErr.data?.nextRequestId), /^mail-move-/);
		} finally {
			writeOverride = null;
		}
	});

	it('triage action without reload uses 1 gateway call versus 4 with reload', async () => {
		// Before: write + full loadMailPage reload = 4 gateway calls (write + accounts + list + history).
		calls.length = 0;
		await actions.flag(formEvent({ account: 'work', memory_id: 'e1', flag: 'seen', enabled: 'false' }));
		await load({ url: new URL('http://localhost/mail'), setHeaders: () => {} });
		const callsWithReload = calls.length;
		assert.equal(callsWithReload, 4);

		// After: triage action returning delta alone = 1 gateway call, 0 list/accounts/history calls.
		calls.length = 0;
		const delta = await actions.flag(formEvent({ account: 'work', memory_id: 'e1', flag: 'seen', enabled: 'true' }));
		assert.equal(calls.length, 1);
		assert.ok(calls[0].url.endsWith('/v1/mail/flag'));
		assert.ok(delta.historyEntry);
		assert.ok(delta.nextRequestId);
		assert.equal(callsWithReload / calls.length, 4);
	});
});
