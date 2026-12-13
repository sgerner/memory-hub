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
			if (urlStr.endsWith('/v1/mail/accounts')) return json({ accounts: ['work'] });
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
			if (urlStr.endsWith('/v1/mail/archive')) return json({ status: 'completed', action_id: 'act-archive' });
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
});
