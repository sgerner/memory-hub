import assert from 'node:assert/strict';
import { after, before, describe, it } from 'node:test';
import { createServer, type ViteDevServer } from 'vite';

type LoadFn = (event: {
	params: { category: string; id: string };
	url: URL;
}) => Promise<Record<string, unknown>>;

type ActionFn = (event: {
	params: { category: string; id: string };
	request: Request;
}) => Promise<Record<string, unknown>>;

describe('memory reader route +page.server.ts load', () => {
	let vite: ViteDevServer;
	let load: LoadFn;
	let actions: Record<'archive' | 'forget' | 'restore', ActionFn>;
	const priorSources = process.env.MEMORY_ORIGINAL_CATEGORIES;
	const originalFetch = globalThis.fetch;
	const originalGatewayUrl = process.env.MEMORY_GATEWAY_URL;
	const originalGatewayToken = process.env.MEMORY_GATEWAY_TOKEN;

	before(async () => {
		process.env.MEMORY_ORIGINAL_CATEGORIES = 'emails';
		process.env.MEMORY_GATEWAY_URL = 'http://gateway.test';
		process.env.MEMORY_GATEWAY_TOKEN = 'test-gateway-token';

		vite = await createServer({
			server: { middlewareMode: true },
			appType: 'custom',
			logLevel: 'silent'
		});
		const mod = (await vite.ssrLoadModule('/src/routes/memories/[category]/[id]/+page.server.ts')) as {
			load: LoadFn;
			actions: Record<'archive' | 'forget' | 'restore', ActionFn>;
		};
		load = mod.load;
		actions = mod.actions;
	});

	after(async () => {
		globalThis.fetch = originalFetch;
		if (priorSources === undefined) delete process.env.MEMORY_ORIGINAL_CATEGORIES;
		else process.env.MEMORY_ORIGINAL_CATEGORIES = priorSources;
		if (originalGatewayUrl === undefined) delete process.env.MEMORY_GATEWAY_URL;
		else process.env.MEMORY_GATEWAY_URL = originalGatewayUrl;
		if (originalGatewayToken === undefined) delete process.env.MEMORY_GATEWAY_TOKEN;
		else process.env.MEMORY_GATEWAY_TOKEN = originalGatewayToken;
		await vite.close();
	});

	const json = (body: unknown, status = 200) =>
		new Response(JSON.stringify(body), {
			status,
			headers: { 'Content-Type': 'application/json' }
		});

	it('loads an email via gateway with thread + attachments and keeps auth header', async () => {
		const requested: string[] = [];
		const authHeaders: string[] = [];
		globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requested.push(urlStr);
			authHeaders.push(String(new Headers(init?.headers).get('authorization')));
			if (urlStr.includes('/thread')) {
				return json({ total: 12, partial: false, messages: [{ id: 'e2', document: 'reply', metadata: { subject: 'Re: Hi' } }] });
			}
			if (urlStr.includes('/attachments')) {
				return json({ attachments: [{ index: 0, name: 'notes.txt', size: 12 }] });
			}
			if (urlStr.includes('/v1/memories/emails/e1')) {
				return json({
					category: 'emails',
					id: 'e1',
					document: 'Hello',
					metadata: { subject: 'Hi', sender: 'Alice <alice@example.com>' }
				});
			}
			return json({ detail: `Unexpected endpoint: ${urlStr}` }, 404);
		}) as typeof fetch;

		const data = await load({
			params: { category: 'emails', id: 'e1' },
			url: new URL('http://localhost/memories/emails/e1?thread_offset=10')
		});

		assert.deepEqual(requested.sort(), [
			'http://gateway.test/v1/memories/emails/e1',
			'http://gateway.test/v1/memories/emails/e1/attachments',
			'http://gateway.test/v1/memories/emails/e1/thread?limit=10&offset=10'
		]);
		assert.ok(authHeaders.every((h) => h === 'Bearer test-gateway-token'));
		assert.equal(data.title, 'Hi');
		assert.equal(data.isEmail, true);
		assert.equal((data.thread as { total: number }).total, 12);
		assert.equal((data.attachments as unknown[]).length, 1);
		assert.equal(data.originalPath, '/memories/emails/e1/original');
	});

	it('degrades thread/attachments when those gateway calls fail', async () => {
		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			if (urlStr.includes('/thread') || urlStr.includes('/attachments')) {
				return json({ detail: 'boom' }, 503);
			}
			return json({ category: 'emails', id: 'e1', document: 'Readable', metadata: { subject: 'Hi' } });
		}) as typeof fetch;

		const data = await load({
			params: { category: 'emails', id: 'e1' },
			url: new URL('http://localhost/memories/emails/e1')
		});
		assert.equal(data.thread, null);
		assert.equal(data.threadUnavailable, true);
		assert.deepEqual(data.attachments, []);
		assert.equal(data.attachmentsUnavailable, true);
		assert.equal((data.memory as { document: string }).document, 'Readable');
	});

	it('propagates a gateway 404 for an unknown memory', async () => {
		globalThis.fetch = (async () => json({ detail: 'Not found' }, 404)) as typeof fetch;
		await assert.rejects(
			load({ params: { category: 'agent', id: 'missing' }, url: new URL('http://localhost/memories/agent/missing') }),
			(cause: unknown) => (cause as { status?: number }).status === 404
		);
	});

	it('returns 400 instead of 502 for invalid category or id without calling fetch', async () => {
		let fetchCalls = 0;
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			return json({ detail: 'should not be called' }, 500);
		}) as typeof fetch;

		for (const params of [
			{ category: 'agent', id: '..' },
			{ category: 'agent', id: '.' },
			{ category: 'agent', id: '%2e%2e' },
			{ category: 'agent', id: 'a'.repeat(129) },
			{ category: 'unknown', id: 'mem-1' },
			{ category: '..', id: 'mem-1' }
		]) {
			await assert.rejects(
				load({ params, url: new URL(`http://localhost/memories/${encodeURIComponent(params.category)}/${encodeURIComponent(params.id)}`) }),
				(cause: unknown) => (cause as { status?: number }).status === 400
			);
		}
		assert.equal(fetchCalls, 0);
	});

	it('rejects dot-segment and backslash paths inside gateway() before calling fetch', async () => {
		const { gateway } = (await vite.ssrLoadModule('/src/lib/server/gateway.ts')) as {
			gateway: <T>(path: string, options?: RequestInit) => Promise<T>;
		};
		let fetchCalls = 0;
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			return json({ ok: true });
		}) as typeof fetch;

		for (const badPath of ['/v1/memories/agent/..', '/v1/memories/agent/.', '/v1/memories/agent/a\\b']) {
			await assert.rejects(
				gateway(badPath),
				(cause: unknown) => (cause as { status?: number }).status === 400
			);
		}
		assert.equal(fetchCalls, 0);
	});



	it('submits archive, forget, and restore lifecycle actions with optional custom reason', async () => {
		const calls: Array<{ url: string; method: string; body: Record<string, unknown> }> = [];
		globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			calls.push({
				url: urlStr,
				method: String(init?.method ?? 'GET'),
				body: JSON.parse(String(init?.body ?? '{}'))
			});
			return json({ success: true });
		}) as typeof fetch;

		const makeRequest = (reason?: string) => {
			const form = new URLSearchParams();
			if (reason !== undefined) form.set('reason', reason);
			return new Request('http://localhost/memories/agent/4821', {
				method: 'POST',
				headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
				body: form.toString()
			});
		};

		const restored = await actions.restore({
			params: { category: 'agent', id: '4821' },
			request: makeRequest('Re-enabling after audit')
		});
		assert.equal(restored.operation, 'restore');
		assert.equal(restored.error, false);
		assert.deepEqual(calls.at(-1), {
			url: 'http://gateway.test/v1/memories/agent/4821/restore',
			method: 'POST',
			body: { reason: 'Re-enabling after audit', source_agent: 'dashboard' }
		});

		const archived = await actions.archive({
			params: { category: 'agent', id: '4821' },
			request: makeRequest('   ')
		});
		assert.equal(archived.operation, 'archive');
		assert.deepEqual(calls.at(-1), {
			url: 'http://gateway.test/v1/memories/agent/4821/archive',
			method: 'POST',
			body: { reason: 'Archived from dashboard', source_agent: 'dashboard' }
		});

		const forgotten = await actions.forget({
			params: { category: 'agent', id: '4821' },
			request: makeRequest('Duplicate')
		});
		assert.equal(forgotten.operation, 'forget');
		assert.deepEqual(calls.at(-1), {
			url: 'http://gateway.test/v1/memories/agent/4821/forget',
			method: 'POST',
			body: { reason: 'Duplicate', source_agent: 'dashboard' }
		});

		const invalid = (await actions.restore({
			params: { category: 'invalid', id: '4821' },
			request: makeRequest()
		})) as { status?: number };
		assert.equal(invalid.status, 400);
	});
});
