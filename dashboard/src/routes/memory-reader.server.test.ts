import assert from 'node:assert/strict';
import { after, before, describe, it } from 'node:test';
import { error as kitError } from '@sveltejs/kit';
import { createServer, type ViteDevServer } from 'vite';

type LayoutLoadFn = (event: {
	params: { category: string; id: string };
	request?: Request;
}) => Promise<Record<string, unknown>>;

type PageLoadFn = (event: {
	params: { category: string; id: string };
	url: URL;
	request?: Request;
	isDataRequest?: boolean;
	parent: () => Promise<Record<string, unknown>>;
}) => Promise<Record<string, unknown>>;

type LoadFn = (event: {
	params: { category: string; id: string };
	url: URL;
	request?: Request;
}) => Promise<Record<string, unknown>>;

type ActionFn = (event: {
	params: { category: string; id: string };
	request: Request;
}) => Promise<Record<string, unknown>>;

describe('memory reader route +layout.server.ts and +page.server.ts load', () => {
	let vite: ViteDevServer;
	let layoutLoad: LayoutLoadFn;
	let pageLoad: PageLoadFn;
	let load: LoadFn;
	let actions: Record<'archive' | 'forget' | 'restore' | 'supersede', ActionFn>;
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
		const layoutMod = (await vite.ssrLoadModule('/src/routes/memories/[category]/[id]/+layout.server.ts')) as {
			load: LayoutLoadFn;
		};
		const pageMod = (await vite.ssrLoadModule('/src/routes/memories/[category]/[id]/+page.server.ts')) as {
			load: PageLoadFn;
			actions: Record<'archive' | 'forget' | 'restore' | 'supersede', ActionFn>;
		};
		layoutLoad = layoutMod.load;
		pageLoad = pageMod.load;
		load = async ({ params, url, request }) => {
			const layoutData = await layoutLoad({ params, request });
			const pageData = await pageLoad({
				params,
				url,
				request,
				isDataRequest: false,
				parent: async () => layoutData
			});
			return { ...layoutData, ...pageData };
		};
		actions = pageMod.actions;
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

	it('loads an email via gateway with streamed thread + attachments and keeps auth header', async () => {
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
			if (urlStr.includes('/related')) {
				return json({ related_to: [], referenced_by: [], truncated: false });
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
			'http://gateway.test/v1/memories/emails/e1/related',
			'http://gateway.test/v1/memories/emails/e1/thread?limit=10&offset=10'
		]);
		assert.ok(authHeaders.every((h) => h === 'Bearer test-gateway-token'));
		assert.equal(data.title, 'Hi');
		assert.equal(data.isEmail, true);
		assert.ok(data.threadStream instanceof Promise);
		assert.ok(data.attachmentsStream instanceof Promise);
		const threadResult = (await data.threadStream) as { thread: { total: number } | null; threadUnavailable: boolean };
		const attachmentsResult = (await data.attachmentsStream) as { attachments: unknown[]; attachmentsUnavailable: boolean };
		assert.equal(threadResult.thread?.total, 12);
		assert.equal(threadResult.threadUnavailable, false);
		assert.equal(attachmentsResult.attachments.length, 1);
		assert.equal(attachmentsResult.attachmentsUnavailable, false);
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
		const threadResult = (await data.threadStream) as { thread: unknown; threadUnavailable: boolean };
		const attachmentsResult = (await data.attachmentsStream) as { attachments: unknown[]; attachmentsUnavailable: boolean };
		assert.equal(threadResult.thread, null);
		assert.equal(threadResult.threadUnavailable, true);
		assert.deepEqual(attachmentsResult.attachments, []);
		assert.equal(attachmentsResult.attachmentsUnavailable, true);
		assert.equal((data.memory as { document: string }).document, 'Readable');
	});

	it('resolves threadStream, attachmentsStream, and historyStream on POST requests', async () => {
		const requested: string[] = [];
		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requested.push(urlStr);
			if (urlStr.includes('/thread')) {
				return json({ total: 3, partial: false, messages: [] });
			}
			if (urlStr.includes('/attachments')) {
				return json({ attachments: [{ index: 0, name: 'post.txt', size: 8 }] });
			}
			if (urlStr.includes('/history')) {
				return json({ items: [], requested_index: 0, head: null, truncated: false, broken_link: false });
			}
			return json({
				category: 'emails',
				id: 'e1',
				document: 'Hello',
				metadata: { subject: 'Hi', supersedes_id: 'e0', supersedes_category: 'emails' }
			});
		}) as typeof fetch;

		const data = await load({
			params: { category: 'emails', id: 'e1' },
			url: new URL('http://localhost/memories/emails/e1'),
			request: new Request('http://localhost/memories/emails/e1?/archive', { method: 'POST' })
		});

		assert.equal(data.relatedStream, null);
		assert.equal(data.threadStream instanceof Promise, false, 'POST load must resolve threadStream');
		assert.equal(data.attachmentsStream instanceof Promise, false, 'POST load must resolve attachmentsStream');
		assert.equal(data.historyStream instanceof Promise, false, 'POST load must resolve historyStream');
		assert.equal((data.threadStream as { thread: { total: number } | null }).thread?.total, 3);
		assert.equal((data.attachmentsStream as { attachments: unknown[] }).attachments.length, 1);
		assert.equal((data.historyStream as { historyUnavailable: boolean }).historyUnavailable, false);
		assert.equal(requested.some((u) => u.includes('/related')), false);
	});

	it('skips attachments request for inactive emails on GET', async () => {
		const requested: string[] = [];
		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requested.push(urlStr);
			if (urlStr.includes('/thread')) {
				return json({ total: 1, partial: false, messages: [] });
			}
			if (urlStr.includes('/related')) {
				return json({ related_to: [], referenced_by: [], truncated: false });
			}
			return json({
				category: 'emails',
				id: 'e-archived',
				document: 'Old email',
				metadata: { subject: 'Old', lifecycle_status: 'archived' }
			});
		}) as typeof fetch;

		const data = await load({
			params: { category: 'emails', id: 'e-archived' },
			url: new URL('http://localhost/memories/emails/e-archived')
		});

		assert.equal(data.attachmentsStream, null);
		assert.equal(requested.some((u) => u.includes('/attachments')), false);
		assert.ok(data.threadStream instanceof Promise);
		const threadResult = (await data.threadStream) as { thread: { total: number } | null };
		assert.equal(threadResult.thread?.total, 1);
	});

	it('propagates a gateway 404 for an unknown memory', async () => {
		globalThis.fetch = (async () => json({ detail: 'Not found' }, 404)) as typeof fetch;
		await assert.rejects(
			load({ params: { category: 'agent', id: 'missing' }, url: new URL('http://localhost/memories/agent/missing') }),
			(cause: unknown) => (cause as { status?: number }).status === 404
		);
	});

	it('serves reader pages for custom categories and rejects disabled ones', async () => {
		const categories = (await vite.ssrLoadModule('/src/lib/categories.ts')) as {
			MEMORY_CATEGORIES: string[];
			setMemoryCategories: (names: string[]) => void;
		};
		const previous = [...categories.MEMORY_CATEGORIES];
		categories.setMemoryCategories(['agent', 'notes']);
		try {
			globalThis.fetch = (async () =>
				json({ category: 'notes', id: 'n1', document: 'Note', metadata: {} })) as typeof fetch;
			const data = await load({
				params: { category: 'notes', id: 'n1' },
				url: new URL('http://localhost/memories/notes/n1')
			});
			assert.equal((data.memory as { document: string }).document, 'Note');
			await assert.rejects(
				load({ params: { category: 'code', id: 'c1' }, url: new URL('http://localhost/memories/code/c1') }),
				(cause: unknown) => (cause as { status?: number }).status === 400
			);
		} finally {
			categories.setMemoryCategories(previous);
		}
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

	it('supersedes an active agent memory via POST /v1/memories/supersede and redirects 303', async () => {
		const calls: Array<{ url: string; method: string; auth: string | null; body: Record<string, unknown> }> = [];
		globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			calls.push({
				url: urlStr,
				method: String(init?.method ?? 'GET'),
				auth: new Headers(init?.headers).get('authorization'),
				body: JSON.parse(String(init?.body ?? '{}'))
			});
			return json({
				memory: { category: 'agent', id: 99, document: 'Updated policy text' },
				previous: { category: 'agent', id: '42', status: 'archived' }
			});
		}) as typeof fetch;

		const makeSupersedeRequest = (fields: Record<string, string>) =>
			new Request('http://localhost/memories/agent/42?/supersede', {
				method: 'POST',
				headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
				body: new URLSearchParams(fields).toString()
			});

		await assert.rejects(
			actions.supersede({
				params: { category: 'agent', id: '42' },
				request: makeSupersedeRequest({
					content: 'Updated policy text',
					kind: 'decision',
					retention: 'durable',
					reason: 'Updated reverse proxy guidance'
				})
			}),
			(cause: unknown) =>
				(cause as { status?: number; location?: string }).status === 303 &&
				(cause as { status?: number; location?: string }).location === '/memories/agent/99'
		);

		assert.equal(calls.length, 1);
		assert.deepEqual(calls[0], {
			url: 'http://gateway.test/v1/memories/supersede',
			method: 'POST',
			auth: 'Bearer test-gateway-token',
			body: {
				previous_category: 'agent',
				previous_id: '42',
				category: 'agent',
				content: 'Updated policy text',
				kind: 'decision',
				retention: 'durable',
				reason: 'Updated reverse proxy guidance',
				source_agent: 'dashboard',
				inherit_project_scope: true
			}
		});
	});

	it('defaults non-agent supersede category to agent and omits blank reason for gateway default', async () => {
		const calls: Array<{ body: Record<string, unknown> }> = [];
		globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
			calls.push({ body: JSON.parse(String(init?.body ?? '{}')) });
			return json({
				memory: { category: 'agent', id: 'mem-100' },
				previous: { category: 'emails', id: 'e1', status: 'archived' }
			});
		}) as typeof fetch;

		const request = new Request('http://localhost/memories/emails/e1?/supersede', {
			method: 'POST',
			headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
			body: new URLSearchParams({
				content: 'Corrected summary from email',
				kind: 'fact',
				retention: 'normal',
				reason: '   '
			}).toString()
		});

		await assert.rejects(
			actions.supersede({
				params: { category: 'emails', id: 'e1' },
				request
			}),
			(cause: unknown) =>
				(cause as { status?: number; location?: string }).status === 303 &&
				(cause as { status?: number; location?: string }).location === '/memories/agent/mem-100'
		);

		assert.equal(calls.length, 1);
		assert.equal('reason' in calls[0].body, false);
		assert.deepEqual(calls[0].body, {
			previous_category: 'emails',
			previous_id: 'e1',
			category: 'agent',
			content: 'Corrected summary from email',
			kind: 'fact',
			retention: 'normal',
			source_agent: 'dashboard',
			inherit_project_scope: true
		});
	});

	it('validates supersede inputs and preserves draft fields on 400 errors without calling gateway', async () => {
		let fetchCalls = 0;
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			return json({ detail: 'should not be called' }, 500);
		}) as typeof fetch;

		const submit = (
			params: { category: string; id: string },
			fields: Record<string, string>
		) =>
			actions.supersede({
				params,
				request: new Request('http://localhost/memories/agent/42?/supersede', {
					method: 'POST',
					headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
					body: new URLSearchParams(fields).toString()
				})
			}) as Promise<{ status?: number; data?: Record<string, unknown> }>;

		const empty = await submit(
			{ category: 'agent', id: '42' },
			{ content: '   ', kind: 'decision', retention: 'durable', reason: 'Fix typo' }
		);
		assert.equal(empty.status, 400);
		assert.equal(empty.data?.operation, 'supersede');
		assert.equal(empty.data?.error, true);
		assert.equal(empty.data?.content, '   ');
		assert.equal(empty.data?.kind, 'decision');
		assert.equal(empty.data?.retention, 'durable');
		assert.equal(empty.data?.reason, 'Fix typo');

		const tooLongContent = await submit(
			{ category: 'agent', id: '42' },
			{ content: 'x'.repeat(500_001), kind: 'fact', retention: 'normal', reason: '' }
		);
		assert.equal(tooLongContent.status, 400);

		const badKind = await submit(
			{ category: 'agent', id: '42' },
			{ content: 'Valid text', kind: 'unsupported', retention: 'normal', reason: '' }
		);
		assert.equal(badKind.status, 400);
		assert.equal(badKind.data?.content, 'Valid text');

		const badRetention = await submit(
			{ category: 'agent', id: '42' },
			{ content: 'Valid text', kind: 'fact', retention: 'forever', reason: '' }
		);
		assert.equal(badRetention.status, 400);

		const tooLongReason = await submit(
			{ category: 'agent', id: '42' },
			{ content: 'Valid text', kind: 'fact', retention: 'normal', reason: 'r'.repeat(501) }
		);
		assert.equal(tooLongReason.status, 400);

		const badParams = await submit(
			{ category: 'unknown', id: '42' },
			{ content: 'Valid text', kind: 'fact', retention: 'normal', reason: '' }
		);
		assert.equal(badParams.status, 400);

		assert.equal(fetchCalls, 0);
	});

	it('propagates gateway errors on supersede and preserves the operator draft', async () => {
		globalThis.fetch = (async () => json({ detail: 'Predecessor already archived' }, 409)) as typeof fetch;

		const result = (await actions.supersede({
			params: { category: 'agent', id: '42' },
			request: new Request('http://localhost/memories/agent/42?/supersede', {
				method: 'POST',
				headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
				body: new URLSearchParams({
					content: 'Draft replacement text',
					kind: 'procedure',
					retention: 'durable',
					reason: 'Refresh steps'
				}).toString()
			})
		})) as { status?: number; data?: Record<string, unknown> };

		assert.equal(result.status, 409);
		assert.equal(result.data?.operation, 'supersede');
		assert.equal(result.data?.error, true);
		assert.equal(result.data?.message, 'Predecessor already archived');
		assert.equal(result.data?.content, 'Draft replacement text');
		assert.equal(result.data?.kind, 'procedure');
		assert.equal(result.data?.retention, 'durable');
		assert.equal(result.data?.reason, 'Refresh steps');
	});

	it('preserves writable custom category on supersede and falls back to first writable category for synced items', async () => {
		const categories = (await vite.ssrLoadModule('/src/lib/categories.ts')) as {
			MEMORY_CATEGORIES: string[];
			setMemoryCategories: (names: string[]) => void;
		};
		const previous = [...categories.MEMORY_CATEGORIES];
		const calls: Array<{ body: Record<string, unknown> }> = [];
		globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
			const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
			calls.push({ body });
			return json({
				memory: { category: body.category, id: 'new-1' },
				previous: { category: body.previous_category, id: body.previous_id, status: 'archived' }
			});
		}) as typeof fetch;

		const makeRequest = (content: string) =>
			new Request('http://localhost/memories/work/w1?/supersede', {
				method: 'POST',
				headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
				body: new URLSearchParams({ content, kind: 'fact', retention: 'normal', reason: '' }).toString()
			});

		try {
			categories.setMemoryCategories(['agent', 'emails', 'obsidian', 'documents', 'code', 'work']);
			await assert.rejects(
				actions.supersede({
					params: { category: 'work', id: 'w1' },
					request: makeRequest('Updated work note')
				}),
				(cause: unknown) =>
					(cause as { status?: number; location?: string }).status === 303 &&
					(cause as { status?: number; location?: string }).location === '/memories/work/new-1'
			);
			assert.equal(calls.at(-1)?.body.previous_category, 'work');
			assert.equal(calls.at(-1)?.body.category, 'work');

			categories.setMemoryCategories(['emails', 'obsidian', 'documents', 'code', 'notes', 'work']);
			await assert.rejects(
				actions.supersede({
					params: { category: 'emails', id: 'e1' },
					request: makeRequest('Corrected email note')
				}),
				(cause: unknown) =>
					(cause as { status?: number; location?: string }).status === 303 &&
					(cause as { status?: number; location?: string }).location === '/memories/notes/new-1'
			);
			assert.equal(calls.at(-1)?.body.previous_category, 'emails');
			assert.equal(calls.at(-1)?.body.category, 'notes');
		} finally {
			categories.setMemoryCategories(previous);
		}
	});

	it('forwards include_inactive=true on memory detail route load to /related', async () => {
		const requested: string[] = [];
		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requested.push(urlStr);
			if (urlStr.includes('/related')) {
				return json({
					related_to: [
						{
							category: 'agent',
							id: 'mem-arch-1',
							document: 'Archived outgoing preview.',
							lifecycle_status: 'archived'
						}
					],
					referenced_by: [
						{
							category: 'agent',
							id: 'mem-sup-2',
							document: 'Superseded incoming backlink.',
							lifecycle_status: 'superseded'
						}
					],
					truncated: false
				});
			}
			return json({ category: 'agent', id: '42', document: 'Primary record', metadata: {} });
		}) as typeof fetch;

		const data = await load({
			params: { category: 'agent', id: '42' },
			url: new URL('http://localhost/memories/agent/42?include_inactive=true')
		});

		assert.equal(data.includeInactiveRelated, true);
		assert.deepEqual(requested, [
			'http://gateway.test/v1/memories/agent/42',
			'http://gateway.test/v1/memories/agent/42/related?include_inactive=true'
		]);
		const relatedResult = await (data.relatedStream as Promise<{
			related: { relatedTo: Array<{ document: string }>; referencedBy: Array<{ document: string }> } | null;
			relatedUnavailable: boolean;
		}>);
		assert.equal(relatedResult.relatedUnavailable, false);
		assert.equal(relatedResult.related?.relatedTo[0].document, 'Archived outgoing preview.');
		assert.equal(relatedResult.related?.referencedBy[0].document, 'Superseded incoming backlink.');
	});

	it('isolates +layout.server.ts from query params and skips parent() on client-side data navigations', async () => {
		const requested: string[] = [];
		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requested.push(urlStr);
			if (urlStr.includes('/thread')) {
				return json({ total: 20, partial: false, messages: [] });
			}
			if (urlStr.includes('/related')) {
				return json({ related_to: [], referenced_by: [], truncated: false });
			}
			if (urlStr.includes('/attachments')) {
				return json({ attachments: [{ index: 0, name: 'file.txt', size: 5 }] });
			}
			if (urlStr.endsWith('/v1/memories/emails/e-prev')) {
				return json({ category: 'emails', id: 'e-prev', document: 'Old body', metadata: { lifecycle_status: 'archived' } });
			}
			return json({
				category: 'emails',
				id: 'e-nav',
				document: 'Current body',
				metadata: { subject: 'Nav test', lifecycle_status: 'active', supersedes_id: 'e-prev', supersedes_category: 'emails' }
			});
		}) as typeof fetch;

		// +layout.server.ts operates without any `url` argument at all.
		const layoutData = await layoutLoad({ params: { category: 'emails', id: 'e-nav' } });
		assert.equal(layoutData.title, 'Nav test');
		assert.ok(requested.includes('http://gateway.test/v1/memories/emails/e-nav'));
		assert.ok(requested.includes('http://gateway.test/v1/memories/emails/e-nav/attachments'));
		assert.equal(requested.some((u) => u.includes('/thread') || u.includes('/related')), false);

		// Client-side data navigation (?thread_offset=10&include_inactive=true) must NOT invoke parent().
		requested.length = 0;
		let parentCalls = 0;
		const navData = await pageLoad({
			params: { category: 'emails', id: 'e-nav' },
			url: new URL('http://localhost/memories/emails/e-nav?thread_offset=10&include_inactive=true'),
			isDataRequest: true,
			parent: async () => {
				parentCalls += 1;
				return layoutData;
			}
		});
		assert.equal(parentCalls, 0, '+page.server.ts must not call parent() on query-only data navigations');
		assert.equal(navData.includeInactiveRelated, true);
		assert.deepEqual(requested.sort(), [
			'http://gateway.test/v1/memories/emails/e-nav/related?include_inactive=true',
			'http://gateway.test/v1/memories/emails/e-nav/thread?limit=10&offset=10'
		]);

		// Opt-in ?compare=previous invokes parent() lazily to compute diff.
		requested.length = 0;
		const compareData = await pageLoad({
			params: { category: 'emails', id: 'e-nav' },
			url: new URL('http://localhost/memories/emails/e-nav?compare=previous'),
			isDataRequest: true,
			parent: async () => {
				parentCalls += 1;
				return layoutData;
			}
		});
		assert.equal(parentCalls, 1, '?compare=previous should resolve parent() lazily');
		assert.equal(compareData.comparePrevious, true);
		assert.ok(requested.includes('http://gateway.test/v1/memories/emails/e-prev'));
	});

	it('returns plain warning with derived synthesis count and IDs on forget and default message when empty', async () => {
		const makeForgetRequest = (reason = '') =>
			new Request('http://localhost/memories/agent/42?/forget', {
				method: 'POST',
				headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
				body: new URLSearchParams({ reason }).toString()
			});

		// Empty derived_syntheses returns plain "Memory forgotten."
		globalThis.fetch = (async () =>
			json({
				category: 'agent',
				id: '42',
				status: 'forgotten',
				success: true,
				derived_syntheses: [],
				derived_syntheses_truncated: false
			})) as typeof fetch;

		const emptyResult = await actions.forget({
			params: { category: 'agent', id: '42' },
			request: makeForgetRequest('Stale note')
		});
		assert.equal(emptyResult.operation, 'forget');
		assert.equal(emptyResult.error, false);
		assert.equal(emptyResult.message, 'Memory forgotten.');

		globalThis.fetch = (async () =>
			json({
				category: 'agent',
				id: '42',
				status: 'forgotten',
				success: true,
				derived_syntheses: [],
				derived_syntheses_truncated: true
			})) as typeof fetch;

		const truncatedResult = await actions.forget({
			params: { category: 'agent', id: '42' },
			request: makeForgetRequest('Stale note')
		});
		assert.match(String(truncatedResult.message), /Warning: Derived synthesis lookup was truncated/);
		assert.match(String(truncatedResult.message), /additional active derived syntheses may still reference this note/);

		globalThis.fetch = (async () =>
			json({
				category: 'agent',
				id: '42',
				status: 'forgotten',
				success: true,
				derived_syntheses: [],
				derived_syntheses_truncated: false,
				derived_syntheses_lookup_unavailable: true
			})) as typeof fetch;

		const unavailableResult = await actions.forget({
			params: { category: 'agent', id: '42' },
			request: makeForgetRequest('Stale note')
		});
		assert.match(String(unavailableResult.message), /Warning: Derived synthesis lookup was unavailable/);

		// Non-empty derived_syntheses returns plain warning naming count and synthesis IDs.
		globalThis.fetch = (async () =>
			json({
				category: 'agent',
				id: '42',
				status: 'forgotten',
				success: true,
				derived_syntheses: [
					{ category: 'agent', id: '99', document: 'Synthesis A', lifecycle_status: 'active' },
					{ category: 'agent', id: '104', document: 'Synthesis B', lifecycle_status: 'active' }
				],
				derived_syntheses_truncated: true
			})) as typeof fetch;

		const warnResult = await actions.forget({
			params: { category: 'agent', id: '42' },
			request: makeForgetRequest('Sensitive info')
		});
		assert.equal(warnResult.operation, 'forget');
		assert.equal(warnResult.error, false);
		assert.match(String(warnResult.message), /^Memory forgotten\. Warning: 2 active derived syntheses/);
		assert.match(String(warnResult.message), /agent\/99/);
		assert.match(String(warnResult.message), /agent\/104/);
		assert.match(String(warnResult.message), /more may exist/);
	});

	it('starts /thread and /related before parent() settles on SSR (!isDataRequest)', async () => {
		const requested: string[] = [];
		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requested.push(urlStr);
			if (urlStr.includes('/thread')) {
				return json({
					total: 1,
					partial: false,
					messages: [{ id: 'e2', document: 'Reply', metadata: { subject: 'Re: Overlap' } }]
				});
			}
			if (urlStr.includes('/related')) {
				return json({ related_to: [], referenced_by: [], truncated: false });
			}
			return json({ detail: `Unexpected endpoint: ${urlStr}` }, 404);
		}) as typeof fetch;

		let resolveParent!: (value: Record<string, unknown>) => void;
		let parentCalls = 0;
		const parentDeferred = new Promise<Record<string, unknown>>((resolve) => {
			resolveParent = resolve;
		});

		let settled = false;
		const pagePromise = pageLoad({
			params: { category: 'emails', id: 'e-overlap' },
			url: new URL('http://localhost/memories/emails/e-overlap'),
			isDataRequest: false,
			parent: () => {
				parentCalls += 1;
				return parentDeferred;
			}
		}).then((result) => {
			settled = true;
			return result;
		});

		// Yield microtasks so loadMemoryReaderControls can initiate fetches while parent() is still pending.
		await new Promise((resolve) => setTimeout(resolve, 10));

		assert.equal(settled, false, 'pageLoad must still wait for parent() before resolving SSR shell');
		assert.deepEqual(
			requested.sort(),
			[
				'http://gateway.test/v1/memories/emails/e-overlap/related',
				'http://gateway.test/v1/memories/emails/e-overlap/thread?limit=10&offset=0'
			],
			'/thread and /related must start while parent() is still pending'
		);

		resolveParent({
			memory: {
				category: 'emails',
				id: 'e-overlap',
				document: 'Primary body',
				metadata: { subject: 'Overlap' }
			}
		});

		const data = await pagePromise;
		assert.equal(parentCalls, 1);
		const threadResult = await (data.threadStream as Promise<{
			thread: { total: number } | null;
			threadUnavailable: boolean;
		}>);
		const relatedResult = await (data.relatedStream as Promise<{
			related: { relatedTo: unknown[] } | null;
			relatedUnavailable: boolean;
		}>);
		assert.equal(threadResult.threadUnavailable, false);
		assert.equal(threadResult.thread?.total, 1);
		assert.equal(relatedResult.relatedUnavailable, false);
	});

	it('aborts in-flight /thread and /related fetches and avoids unhandled rejections when parent() rejects with 404 or 502', async () => {
		const unhandled: unknown[] = [];
		const onUnhandled = (reason: unknown) => {
			unhandled.push(reason);
		};
		process.on('unhandledRejection', onUnhandled);

		try {
			const runFailureCase = async (rejectParent: () => Promise<Record<string, unknown>>, expectedStatus: number) => {
				const signals = new Map<string, AbortSignal>();
				globalThis.fetch = ((input: string | URL | Request, init?: RequestInit) => {
					const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
					const signal = init?.signal;
					assert.ok(signal, `Expected AbortSignal for ${urlStr}`);
					signals.set(urlStr, signal);
					return new Promise<Response>((_resolve, reject) => {
						const onAbort = () => {
							reject(signal.reason ?? new DOMException('Aborted', 'AbortError'));
						};
						if (signal.aborted) {
							onAbort();
							return;
						}
						signal.addEventListener('abort', onAbort, { once: true });
					});
				}) as typeof fetch;

				await assert.rejects(
					pageLoad({
						params: { category: 'emails', id: 'e-missing' },
						url: new URL('http://localhost/memories/emails/e-missing'),
						isDataRequest: false,
						parent: rejectParent
					}),
					(cause: unknown) => (cause as { status?: number }).status === expectedStatus
				);

				const threadSignal = signals.get('http://gateway.test/v1/memories/emails/e-missing/thread?limit=10&offset=0');
				const relatedSignal = signals.get('http://gateway.test/v1/memories/emails/e-missing/related');
				assert.ok(threadSignal, 'Expected /thread fetch to have started');
				assert.ok(relatedSignal, 'Expected /related fetch to have started');
				assert.equal(threadSignal.aborted, true, '/thread signal must be aborted on parent failure');
				assert.equal(relatedSignal.aborted, true, '/related signal must be aborted on parent failure');
			};

			await runFailureCase(async () => {
				await new Promise((resolve) => setTimeout(resolve, 10));
				kitError(404, 'Memory not found');
			}, 404);

			await runFailureCase(async () => {
				await new Promise((resolve) => setTimeout(resolve, 10));
				throw new Error('upstream gateway connection reset');
			}, 502);

			await new Promise((resolve) => setTimeout(resolve, 20));
			assert.deepEqual(unhandled, []);
		} finally {
			process.off('unhandledRejection', onUnhandled);
		}
	});

	it('enforces timeoutMs in gateway() even when a non-aborted caller AbortSignal is passed', async () => {
		const { gateway } = (await vite.ssrLoadModule('/src/lib/server/gateway.ts')) as {
			gateway: <T>(path: string, options?: RequestInit & { timeoutMs?: number }) => Promise<T>;
		};

		let observedSignal: AbortSignal | null | undefined;
		globalThis.fetch = ((_input: string | URL | Request, init?: RequestInit) => {
			observedSignal = init?.signal;
			return new Promise<Response>((_resolve, reject) => {
				const signal = init?.signal;
				const onAbort = () => reject(signal?.reason ?? new DOMException('Aborted', 'AbortError'));
				if (signal?.aborted) {
					onAbort();
					return;
				}
				signal?.addEventListener('abort', onAbort, { once: true });
			});
		}) as typeof fetch;

		const callerController = new AbortController();
		await assert.rejects(
			gateway('/v1/memories/agent/42', {
				signal: callerController.signal,
				timeoutMs: 25
			}),
			(cause: unknown) => (cause as { name?: string })?.name === 'TimeoutError'
		);
		assert.equal(callerController.signal.aborted, false, 'caller signal itself remains non-aborted');
		assert.equal(observedSignal?.aborted, true, 'composed fetch signal must abort on timeout');

		// Also verify caller abort cancels immediately even with a long timeoutMs.
		const cancelController = new AbortController();
		const pending = gateway('/v1/memories/agent/42', {
			signal: cancelController.signal,
			timeoutMs: 15_000
		});
		cancelController.abort(new DOMException('Caller cancelled', 'AbortError'));
		await assert.rejects(pending, (cause: unknown) => (cause as { name?: string })?.name === 'AbortError');
	});
});
