import assert from 'node:assert/strict';
import { after, before, describe, it } from 'node:test';
import { createServer, type ViteDevServer } from 'vite';

type LoadFn = (event: { url: URL }) => Promise<Record<string, unknown>>;

describe('home route +page.server.ts load', () => {
	let vite: ViteDevServer;
	let load: LoadFn;
	const originalFetch = globalThis.fetch;
	const originalGatewayUrl = process.env.MEMORY_GATEWAY_URL;
	const originalGatewayToken = process.env.MEMORY_GATEWAY_TOKEN;
	const originalDataDir = process.env.MEMORY_HUB_DATA_DIR;

	before(async () => {
		process.env.MEMORY_GATEWAY_URL = 'http://gateway.test';
		process.env.MEMORY_GATEWAY_TOKEN = 'test-gateway-token';
		process.env.MEMORY_HUB_DATA_DIR = '/tmp/memory-hub-test-empty';

		vite = await createServer({
			server: { middlewareMode: true },
			appType: 'custom',
			logLevel: 'silent'
		});
		const mod = (await vite.ssrLoadModule('/src/routes/+page.server.ts')) as { load: LoadFn };
		load = mod.load;
	});

	after(async () => {
		globalThis.fetch = originalFetch;
		if (originalGatewayUrl === undefined) delete process.env.MEMORY_GATEWAY_URL;
		else process.env.MEMORY_GATEWAY_URL = originalGatewayUrl;
		if (originalGatewayToken === undefined) delete process.env.MEMORY_GATEWAY_TOKEN;
		else process.env.MEMORY_GATEWAY_TOKEN = originalGatewayToken;
		if (originalDataDir === undefined) delete process.env.MEMORY_HUB_DATA_DIR;
		else process.env.MEMORY_HUB_DATA_DIR = originalDataDir;
		await vite.close();
	});

	it('fetches only /v1/memories/{category} and /v1/queue-status and omits overview', async () => {
		const requestedUrls: string[] = [];
		const sampleMemory = {
			category: 'agent',
			id: 'mem-1',
			document: 'Prefer migration scripts.',
			metadata: { lifecycle_status: 'active' }
		};
		const sampleQueueStatus = {
			totals: { embedding_pending: 3, enrichment_pending: 1 },
			categories: { agent: { embedding_pending: 3, enrichment_pending: 1 } },
			generated_at: '2026-12-12T00:00:00Z'
		};

		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requestedUrls.push(urlStr);

			if (urlStr.includes('/v1/memories/agent')) {
				return new Response(JSON.stringify({ memories: [sampleMemory] }), {
					status: 200,
					headers: { 'Content-Type': 'application/json' }
				});
			}
			if (urlStr.includes('/v1/queue-status')) {
				return new Response(JSON.stringify(sampleQueueStatus), {
					status: 200,
					headers: { 'Content-Type': 'application/json' }
				});
			}
			return new Response(JSON.stringify({ detail: `Unexpected endpoint: ${urlStr}` }), {
				status: 404,
				headers: { 'Content-Type': 'application/json' }
			});
		}) as typeof fetch;

		const data = await load({ url: new URL('http://localhost/') });

		assert.deepEqual(requestedUrls.sort(), [
			'http://gateway.test/v1/memories/agent?limit=30&include_inactive=false&document_max_chars=1500',
			'http://gateway.test/v1/queue-status'
		]);
		assert.equal(
			requestedUrls.some((u) => u.includes('/v1/overview')),
			false,
			'load must never call /v1/overview'
		);
		assert.equal('overview' in data, false, 'returned page data must omit overview');
		assert.deepEqual(data.memories, [sampleMemory]);
		assert.deepEqual(data.categories, ['agent', 'emails', 'obsidian', 'documents', 'code']);
		assert.equal(data.category, 'agent');
		assert.equal(data.includeInactive, false);
		assert.equal(Array.isArray(data.observability), true);
		assert.deepEqual(data.queueStatus, sampleQueueStatus);
		assert.equal(data.backendError, null);
	});

	it('validates category and parses includeInactive query parameters', async () => {
		const requestedUrls: string[] = [];

		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requestedUrls.push(urlStr);

			if (urlStr.includes('/v1/memories/')) {
				return new Response(JSON.stringify({ memories: [] }), {
					status: 200,
					headers: { 'Content-Type': 'application/json' }
				});
			}
			return new Response(
				JSON.stringify({
					totals: { embedding_pending: 0, enrichment_pending: 0 },
					categories: {},
					generated_at: '2026-12-12T00:00:00Z'
				}),
				{ status: 200, headers: { 'Content-Type': 'application/json' } }
			);
		}) as typeof fetch;

		const validData = await load({ url: new URL('http://localhost/?category=emails&inactive=true') });
		assert.equal(validData.category, 'emails');
		assert.equal(validData.includeInactive, true);
		assert.ok(
			requestedUrls.includes(
				'http://gateway.test/v1/memories/emails?limit=30&include_inactive=true&document_max_chars=1500'
			)
		);

		requestedUrls.length = 0;
		const fallbackData = await load({ url: new URL('http://localhost/?category=unknown&inactive=yes') });
		assert.equal(fallbackData.category, 'agent');
		assert.equal(fallbackData.includeInactive, false);
		assert.ok(
			requestedUrls.includes(
				'http://gateway.test/v1/memories/agent?limit=30&include_inactive=false&document_max_chars=1500'
			)
		);
	});

	it('returns fallback page data without overview when gateway requests fail', async () => {
		globalThis.fetch = (async () => {
			throw new Error('ECONNREFUSED');
		}) as typeof fetch;

		const data = await load({ url: new URL('http://localhost/?category=code&inactive=true') });

		assert.equal('overview' in data, false, 'fallback page data must omit overview');
		assert.deepEqual(data.memories, []);
		assert.deepEqual(data.categories, ['agent', 'emails', 'obsidian', 'documents', 'code']);
		assert.equal(data.category, 'code');
		assert.equal(data.includeInactive, true);
		assert.deepEqual(data.observability, []);
		assert.deepEqual((data.queueStatus as { totals: unknown }).totals, {
			embedding_pending: 0,
			enrichment_pending: 0
		});
		assert.equal(typeof data.backendError, 'string');
		assert.ok((data.backendError as string).length > 0);
	});
});
