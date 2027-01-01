import assert from 'node:assert/strict';
import { after, before, describe, it } from 'node:test';
import { createServer, type ViteDevServer } from 'vite';

type LoadFn = (event: { url: URL; depends: (...deps: string[]) => void }) => Promise<Record<string, unknown>>;
type ActionFn = (event: { request: Request }) => Promise<Record<string, unknown>>;
type ActionsMap = Record<'archive' | 'forget' | 'restore', ActionFn>;


type RecallActionFn = (event: { request: Request }) => Promise<Record<string, unknown>>;
type StoreActionFn = (event: { request: Request }) => Promise<Record<string, unknown>>;

describe('home route +page.server.ts load', () => {
	let vite: ViteDevServer;
	let load: LoadFn;
	let actions: ActionsMap;


	let recallAction: RecallActionFn;
	let storeAction: StoreActionFn;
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
		const mod = (await vite.ssrLoadModule('/src/routes/+page.server.ts')) as {
			load: LoadFn;
			actions: ActionsMap & { recall: RecallActionFn; store: StoreActionFn };
		};
		load = mod.load;
		actions = mod.actions;


		recallAction = mod.actions.recall;
		storeAction = mod.actions.store;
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

	it('fetches only /v1/memories/{category}, registers app:memories dependency, and omits queueStatus/observability/overview', async () => {
		const requestedUrls: string[] = [];
		const registeredDeps: string[] = [];
		const sampleMemory = {
			category: 'agent',
			id: 'mem-1',
			document: 'Prefer migration scripts.',
			metadata: { lifecycle_status: 'active' }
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
			return new Response(JSON.stringify({ detail: `Unexpected endpoint: ${urlStr}` }), {
				status: 404,
				headers: { 'Content-Type': 'application/json' }
			});
		}) as typeof fetch;

		const data = await load({
			url: new URL('http://localhost/'),
			depends: (...deps: string[]) => registeredDeps.push(...deps)
		});

		assert.deepEqual(registeredDeps, ['app:memories']);
		assert.deepEqual(requestedUrls, [
			'http://gateway.test/v1/memories/agent?limit=30&include_inactive=false&document_max_chars=1500'
		]);
		assert.equal(
			requestedUrls.some((u) => u.includes('/v1/overview')),
			false,
			'load must never call /v1/overview'
		);
		assert.equal(
			requestedUrls.some((u) => u.includes('/v1/queue-status')),
			false,
			'load must never call /v1/queue-status'
		);
		assert.equal('overview' in data, false, 'returned page data must omit overview');
		assert.equal('observability' in data, false, 'returned page data must omit observability');
		assert.equal('queueStatus' in data, false, 'returned page data must omit queueStatus');
		assert.deepEqual(data.memories, [sampleMemory]);
		assert.deepEqual(data.categories, ['agent', 'emails', 'obsidian', 'documents', 'code']);
		assert.equal(data.category, 'agent');
		assert.equal(data.includeInactive, false);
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
			return new Response(JSON.stringify({ detail: `Unexpected endpoint: ${urlStr}` }), {
				status: 404,
				headers: { 'Content-Type': 'application/json' }
			});
		}) as typeof fetch;

		const validData = await load({
			url: new URL('http://localhost/?category=emails&inactive=true'),
			depends: () => {}
		});
		assert.equal(validData.category, 'emails');
		assert.equal(validData.includeInactive, true);
		assert.deepEqual(requestedUrls, [
			'http://gateway.test/v1/memories/emails?limit=30&include_inactive=true&document_max_chars=1500'
		]);

		requestedUrls.length = 0;
		const fallbackData = await load({
			url: new URL('http://localhost/?category=unknown&inactive=yes'),
			depends: () => {}
		});
		assert.equal(fallbackData.category, 'agent');
		assert.equal(fallbackData.includeInactive, false);
		assert.deepEqual(requestedUrls, [
			'http://gateway.test/v1/memories/agent?limit=30&include_inactive=false&document_max_chars=1500'
		]);
	});

	it('returns fallback page data without overview, observability, or queueStatus when gateway requests fail', async () => {
		globalThis.fetch = (async () => {
			throw new Error('ECONNREFUSED');
		}) as typeof fetch;

		const data = await load({
			url: new URL('http://localhost/?category=code&inactive=true'),
			depends: () => {}
		});

		assert.equal('overview' in data, false, 'fallback page data must omit overview');
		assert.equal('observability' in data, false, 'fallback page data must omit observability');
		assert.equal('queueStatus' in data, false, 'fallback page data must omit queueStatus');
		assert.deepEqual(data.memories, []);
		assert.deepEqual(data.categories, ['agent', 'emails', 'obsidian', 'documents', 'code']);
		assert.equal(data.category, 'code');
		assert.equal(data.includeInactive, true);
		assert.equal(typeof data.backendError, 'string');
		assert.ok((data.backendError as string).length > 0);
	});

	it('keeps load latency near /v1/memories/emails latency even if /v1/queue-status would take 120ms or return 500', async () => {
		const requestedUrls: string[] = [];
		const sampleEmail = {
			category: 'emails',
			id: 'email-1',
			document: 'Quarterly planning email.',
			metadata: { lifecycle_status: 'active' }
		};

		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requestedUrls.push(urlStr);

			if (urlStr.includes('/v1/queue-status')) {
				await new Promise((resolve) => setTimeout(resolve, 120));
				return new Response(JSON.stringify({ detail: 'Internal Server Error' }), {
					status: 500,
					headers: { 'Content-Type': 'application/json' }
				});
			}
			if (urlStr.includes('/v1/memories/emails')) {
				await new Promise((resolve) => setTimeout(resolve, 5));
				return new Response(JSON.stringify({ memories: [sampleEmail] }), {
					status: 200,
					headers: { 'Content-Type': 'application/json' }
				});
			}
			return new Response(JSON.stringify({ detail: `Unexpected endpoint: ${urlStr}` }), {
				status: 404,
				headers: { 'Content-Type': 'application/json' }
			});
		}) as typeof fetch;

		const start = performance.now();
		const data = await load({
			url: new URL('http://localhost/?category=emails'),
			depends: () => {}
		});
		const elapsedMs = performance.now() - start;

		assert.deepEqual(data.memories, [sampleEmail]);
		assert.equal(data.backendError, null);
		assert.equal(
			requestedUrls.some((u) => u.includes('/v1/queue-status')),
			false,
			'overview load must not call /v1/queue-status'
		);
		assert.ok(elapsedMs < 60, `expected load() latency near 5ms, got ${elapsedMs.toFixed(1)}ms`);
	});

	it('lifecycle actions forward valid category and id to gateway', async () => {
		for (const action of ['archive', 'forget', 'restore'] as const) {
			const calls: Array<{ url: string; method?: string }> = [];
			globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
				const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
				calls.push({ url: urlStr, method: init?.method });
				return new Response(JSON.stringify({ ok: true }), {
					status: 200,
					headers: { 'Content-Type': 'application/json' }
				});
			}) as typeof fetch;

			const form = new FormData();
			form.set('category', 'agent');
			form.set('id', 'mem_1-valid');
			const request = new Request(`http://localhost/?/${action}`, { method: 'POST', body: form });

			const result = await actions[action]({ request });
			assert.equal(result.operation, action);
			assert.deepEqual(calls, [
				{ url: `http://gateway.test/v1/memories/agent/mem_1-valid/${action}`, method: 'POST' }
			]);
		}
	});

	it('lifecycle actions format archive, restore, and forget messages including derived synthesis warnings', async () => {
		const makeRequest = (action: 'archive' | 'forget' | 'restore', category = 'agent', id = '42') => {
			const form = new FormData();
			form.set('category', category);
			form.set('id', id);
			return new Request(`http://localhost/?/${action}`, { method: 'POST', body: form });
		};

		const mockResponse = (payload: Record<string, unknown>) => {
			globalThis.fetch = (async () =>
				new Response(JSON.stringify(payload), {
					status: 200,
					headers: { 'Content-Type': 'application/json' }
				})) as typeof fetch;
		};

		// Archive and restore align with the memory detail route messages.
		mockResponse({ ok: true });
		const archiveResult = await actions.archive({ request: makeRequest('archive') });
		assert.equal(archiveResult.operation, 'archive');
		assert.equal(archiveResult.error, false);
		assert.equal(archiveResult.message, 'Memory archived.');

		mockResponse({ ok: true });
		const restoreResult = await actions.restore({ request: makeRequest('restore') });
		assert.equal(restoreResult.operation, 'restore');
		assert.equal(restoreResult.error, false);
		assert.equal(restoreResult.message, 'Memory restored.');

		// Minimal gateway payload / non-agent category falls back cleanly to "Memory forgotten."
		mockResponse({ ok: true });
		const minimalForget = await actions.forget({ request: makeRequest('forget', 'emails', 'email-7') });
		assert.equal(minimalForget.operation, 'forget');
		assert.equal(minimalForget.error, false);
		assert.equal(minimalForget.message, 'Memory forgotten.');

		// Empty derived_syntheses returns plain "Memory forgotten."
		mockResponse({
			category: 'agent',
			id: '42',
			status: 'forgotten',
			success: true,
			derived_syntheses: [],
			derived_syntheses_truncated: false
		});
		const emptyForget = await actions.forget({ request: makeRequest('forget') });
		assert.equal(emptyForget.message, 'Memory forgotten.');

		// Single derived synthesis ignores malformed entries and defaults missing category to agent.
		mockResponse({
			category: 'agent',
			id: '42',
			status: 'forgotten',
			success: true,
			derived_syntheses: [
				null,
				{},
				{ category: 'agent', id: '   ' },
				{ id: 99, document: 'Synthesis A', lifecycle_status: 'active' }
			],
			derived_syntheses_truncated: false
		});
		const singleSynthForget = await actions.forget({ request: makeRequest('forget') });
		assert.equal(
			singleSynthForget.message,
			'Memory forgotten. Warning: 1 active derived synthesis still references this note (agent/99). Review or archive them if needed.'
		);

		// Multiple derived syntheses with truncation notice.
		mockResponse({
			category: 'agent',
			id: '42',
			status: 'forgotten',
			success: true,
			derived_syntheses: [
				{ category: 'agent', id: '99', document: 'Synthesis A', lifecycle_status: 'active' },
				{ category: 'agent', id: '104', document: 'Synthesis B', lifecycle_status: 'active' }
			],
			derived_syntheses_truncated: true
		});
		const multiSynthForget = await actions.forget({ request: makeRequest('forget') });
		assert.equal(
			multiSynthForget.message,
			'Memory forgotten. Warning: 2 active derived syntheses still reference this note (agent/99, agent/104) (more may exist). Review or archive them if needed.'
		);

		// Truncated with empty derived_syntheses.
		mockResponse({
			category: 'agent',
			id: '42',
			status: 'forgotten',
			success: true,
			derived_syntheses: [],
			derived_syntheses_truncated: true
		});
		const truncatedOnlyForget = await actions.forget({ request: makeRequest('forget') });
		assert.equal(
			truncatedOnlyForget.message,
			'Memory forgotten. Warning: Derived synthesis lookup was truncated; additional active derived syntheses may still reference this note.'
		);

		// Lookup unavailable warning.
		mockResponse({
			category: 'agent',
			id: '42',
			status: 'forgotten',
			success: true,
			derived_syntheses: [],
			derived_syntheses_truncated: false,
			derived_syntheses_lookup_unavailable: true
		});
		const unavailableForget = await actions.forget({ request: makeRequest('forget') });
		assert.equal(
			unavailableForget.message,
			'Memory forgotten. Warning: Derived synthesis lookup was unavailable; review related syntheses manually.'
		);

		// Explicit gateway warning takes precedence over synthesized fallback text.
		mockResponse({
			category: 'agent',
			id: '42',
			status: 'forgotten',
			success: true,
			derived_syntheses: [{ category: 'agent', id: '99' }],
			derived_syntheses_truncated: true,
			derived_syntheses_lookup_unavailable: true,
			warning: '  Custom gateway warning text.  '
		});
		const explicitWarningForget = await actions.forget({ request: makeRequest('forget') });
		assert.equal(
			explicitWarningForget.message,
			'Memory forgotten. Warning: Custom gateway warning text.'
		);
	});

	it('lifecycle actions reject dot segments, malformed IDs, and unknown categories without calling gateway', async () => {
		const invalidCases: Array<[string, string]> = [
			['agent', ''],
			['agent', '.'],
			['agent', '..'],
			['agent', '../queue-status'],
			['agent', '%2e%2e'],
			['agent', 'a/b'],
			['agent', 'a\\b'],
			['agent', 'a'.repeat(129)],
			['unknown', 'mem-1'],
			['..', 'mem-1']
		];

		let fetchCalls = 0;
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			return new Response(JSON.stringify({ ok: true }), {
				status: 200,
				headers: { 'Content-Type': 'application/json' }
			});
		}) as typeof fetch;

		for (const action of ['archive', 'forget', 'restore'] as const) {
			for (const [category, id] of invalidCases) {
				const form = new FormData();
				form.set('category', category);
				form.set('id', id);
				const request = new Request(`http://localhost/?/${action}`, { method: 'POST', body: form });

				const result = (await actions[action]({ request })) as {
					status?: number;
					data?: { operation?: string; message?: string };
				};
				assert.equal(result.status, 400, `expected 400 for ${action} category=${category} id=${id}`);
				assert.deepEqual(result.data, {
					operation: action,
					error: true,
					message: 'Invalid memory reference.'
				});
			}
		}
		assert.equal(fetchCalls, 0, 'invalid lifecycle references must never call the gateway');
	});



	it('recall action omits explain when unchecked and returns recallResults without explanation', async () => {
		const bodies: Array<Record<string, unknown>> = [];
		globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
			bodies.push(JSON.parse(String(init?.body ?? '{}')));
			return new Response(
				JSON.stringify({
					results: [
						{
							category: 'agent',
							id: 'mem-1',
							document: 'Prefer Authentik forward auth.',
							metadata: { lifecycle_status: 'active' },
							distance: 0.15
						},
						{
							category: 'code',
							id: 'mem-2',
							document: 'Traefik forwardAuth middleware',
							metadata: { lifecycle_status: 'active' },
							distance: null,
							score: 0.64
						}
					]
				}),
				{ status: 200, headers: { 'Content-Type': 'application/json' } }
			);
		}) as typeof fetch;

		const formData = new FormData();
		formData.set('query', 'forward auth');
		const request = new Request('http://localhost/?/recall', { method: 'POST', body: formData });
		const result = await recallAction({ request });

		assert.equal(bodies.length, 1);
		assert.equal('explain' in bodies[0], false, 'explain must be omitted when unchecked');
		assert.equal(result.explain, false);
		assert.equal(result.recallExplanation, null);
		assert.equal((result.recallResults as unknown[]).length, 2);
	});

	it('recall action forwards explain: true when checked and returns top-level and per-hit explanations', async () => {
		const bodies: Array<Record<string, unknown>> = [];
		const topExplanation = {
			reranker_applied: true,
			lexical_timed_out: true,
			budget_timed_out: false,
			cache_hit: false,
			latency_ms: 142
		};
		const hitExplanation = {
			matched_via: 'hybrid',
			vector_score: 0.842,
			text_score: 0.61,
			recency_multiplier: 0.96,
			hybrid_score: 0.781,
			cross_encoder_score: 0.914,
			ranked_by: 'cross_encoder'
		};

		globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
			bodies.push(JSON.parse(String(init?.body ?? '{}')));
			return new Response(
				JSON.stringify({
					results: [
						{
							category: 'agent',
							id: 'mem-1',
							document: 'Prefer Authentik forward auth.',
							metadata: { lifecycle_status: 'active' },
							distance: 0.158,
							explanation: hitExplanation
						}
					],
					explanation: topExplanation
				}),
				{ status: 200, headers: { 'Content-Type': 'application/json' } }
			);
		}) as typeof fetch;

		const formData = new FormData();
		formData.set('query', 'forward auth');
		formData.set('explain', 'true');
		const request = new Request('http://localhost/?/recall', { method: 'POST', body: formData });
		const result = await recallAction({ request });

		assert.equal(bodies.length, 1);
		assert.equal(bodies[0].explain, true);
		assert.equal(result.explain, true);
		assert.deepEqual(result.recallExplanation, topExplanation);
		assert.deepEqual(
			(result.recallResults as Array<{ explanation?: unknown }>)[0].explanation,
			hitExplanation
		);
	});

	it('recall action sends document_max_chars: 1500 and defensively clamps oversized documents', async () => {
		const bodies: Array<Record<string, unknown>> = [];
		const oversizedDoc = 'X'.repeat(2400) + 'TAIL_SHOULD_BE_CLAMPED';
		const shortDoc = 'Short recall preview.';
		const hitExplanation = {
			matched_via: 'hybrid',
			vector_score: 0.85,
			hybrid_score: 0.81,
			ranked_by: 'hybrid'
		};

		globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
			bodies.push(JSON.parse(String(init?.body ?? '{}')));
			return new Response(
				JSON.stringify({
					results: [
						{
							category: 'documents',
							id: 'doc-1',
							document: oversizedDoc,
							metadata: { lifecycle_status: 'active', source: 'gdrive', title: 'Big Doc' },
							distance: 0.12,
							score: 0.91,
							cross_encoder_score: 0.94,
							explanation: hitExplanation
						},
						{
							category: 'agent',
							id: 'mem-short',
							document: shortDoc,
							metadata: { lifecycle_status: 'active' },
							distance: 0.2
						}
					]
				}),
				{ status: 200, headers: { 'Content-Type': 'application/json' } }
			);
		}) as typeof fetch;

		const formData = new FormData();
		formData.set('query', 'big doc');
		const request = new Request('http://localhost/?/recall', { method: 'POST', body: formData });
		const result = await recallAction({ request });

		assert.equal(bodies.length, 1);
		assert.equal(bodies[0].document_max_chars, 1500);
		const recallResults = result.recallResults as Array<{
			id: string;
			document: string;
			metadata: Record<string, unknown>;
			distance?: number;
			score?: number;
			cross_encoder_score?: number;
			explanation?: unknown;
		}>;
		assert.equal(recallResults.length, 2);
		assert.equal(recallResults[0].document.length, 1500);
		assert.equal(recallResults[0].document, oversizedDoc.slice(0, 1500));
		assert.equal(recallResults[0].document.includes('TAIL_SHOULD_BE_CLAMPED'), false);
		assert.deepEqual(recallResults[0].metadata, {
			lifecycle_status: 'active',
			source: 'gdrive',
			title: 'Big Doc'
		});
		assert.equal(recallResults[0].distance, 0.12);
		assert.equal(recallResults[0].score, 0.91);
		assert.equal(recallResults[0].cross_encoder_score, 0.94);
		assert.deepEqual(recallResults[0].explanation, hitExplanation);
		assert.equal(recallResults[1].document, shortDoc);
	});

	it('recall action accepts include_inactive true/on, returns includeInactive, and preserves scope and dropped on zero hits', async () => {
		const bodies: Array<Record<string, unknown>> = [];
		const zeroHitExplanation = {
			reranker_applied: true,
			lexical_timed_out: false,
			budget_timed_out: false,
			cache_hit: false,
			latency_ms: 94.2,
			scope: {
				profile: 'default',
				categories: ['agent', 'emails', 'obsidian', 'documents', 'code'],
				project: null,
				include_inactive: false,
				compact: false,
				limit: 12,
				candidate_limit: 48
			},
			dropped: {
				category_excluded: 0,
				inactive: 3,
				project_mismatch: 0,
				duplicate_summary: 0,
				limit_trimmed: 0
			}
		};

		globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
			bodies.push(JSON.parse(String(init?.body ?? '{}')));
			return new Response(
				JSON.stringify({
					results: [],
					explanation: zeroHitExplanation
				}),
				{ status: 200, headers: { 'Content-Type': 'application/json' } }
			);
		}) as typeof fetch;

		// Default omitted -> include_inactive: false, zero hits still preserves explanation
		const defaultForm = new FormData();
		defaultForm.set('query', 'archived auth decision');
		defaultForm.set('explain', 'true');
		const defaultResult = await recallAction({
			request: new Request('http://localhost/?/recall', { method: 'POST', body: defaultForm })
		});
		assert.equal(bodies[0].include_inactive, false);
		assert.equal(defaultResult.includeInactive, false);
		assert.deepEqual(defaultResult.recallResults, []);
		assert.deepEqual(defaultResult.recallExplanation, zeroHitExplanation);

		// Value 'true' -> include_inactive: true
		const trueForm = new FormData();
		trueForm.set('query', 'archived auth decision');
		trueForm.set('include_inactive', 'true');
		const trueResult = await recallAction({
			request: new Request('http://localhost/?/recall', { method: 'POST', body: trueForm })
		});
		assert.equal(bodies[1].include_inactive, true);
		assert.equal(trueResult.includeInactive, true);

		// Value 'on' -> include_inactive: true
		const onForm = new FormData();
		onForm.set('query', 'archived auth decision');
		onForm.set('include_inactive', 'on');
		const onResult = await recallAction({
			request: new Request('http://localhost/?/recall', { method: 'POST', body: onForm })
		});
		assert.equal(bodies[2].include_inactive, true);
		assert.equal(onResult.includeInactive, true);
	});

	it('recall action returns partial, degraded, embedding_fallback, failed_categories, and timed_out_categories from /v1/recall', async () => {
		let degradedMode = true;
		globalThis.fetch = (async () => {
			if (degradedMode) {
				return new Response(
					JSON.stringify({
						results: [
							{
								category: 'agent',
								id: 'mem-1',
								document: 'Fallback memory.',
								metadata: { lifecycle_status: 'active' }
							}
						],
						partial: true,
						degraded: true,
						embedding_fallback: true,
						failed_categories: ['emails'],
						timed_out_categories: ['code']
					}),
					{ status: 200, headers: { 'Content-Type': 'application/json' } }
				);
			}
			return new Response(
				JSON.stringify({
					results: [
						{
							category: 'agent',
							id: 'mem-2',
							document: 'Healthy memory.',
							metadata: { lifecycle_status: 'active' }
						}
					]
				}),
				{ status: 200, headers: { 'Content-Type': 'application/json' } }
			);
		}) as typeof fetch;

		const degradedForm = new FormData();
		degradedForm.set('query', 'fallback check');
		const degradedResult = await recallAction({
			request: new Request('http://localhost/?/recall', { method: 'POST', body: degradedForm })
		});
		assert.equal(degradedResult.partial, true);
		assert.equal(degradedResult.degraded, true);
		assert.equal(degradedResult.embedding_fallback, true);
		assert.deepEqual(degradedResult.failed_categories, ['emails']);
		assert.deepEqual(degradedResult.timed_out_categories, ['code']);

		degradedMode = false;
		const healthyForm = new FormData();
		healthyForm.set('query', 'healthy check');
		const healthyResult = await recallAction({
			request: new Request('http://localhost/?/recall', { method: 'POST', body: healthyForm })
		});
		assert.equal(healthyResult.partial, false);
		assert.equal(healthyResult.degraded, false);
		assert.equal(healthyResult.embedding_fallback, false);
		assert.deepEqual(healthyResult.failed_categories, []);
		assert.deepEqual(healthyResult.timed_out_categories, []);
	});

	it('forwards valid lifecycle_status and trimmed project to /v1/memories/{category} including custom categories', async () => {
		const categoriesMod = (await vite.ssrLoadModule('/src/lib/categories.ts')) as {
			MEMORY_CATEGORIES: string[];
			setMemoryCategories: (names: string[]) => void;
		};
		const previousCategories = [...categoriesMod.MEMORY_CATEGORIES];
		categoriesMod.setMemoryCategories(['personal', 'agent', 'emails', 'obsidian', 'documents', 'code']);

		try {
			const requestedUrls: string[] = [];
			const supersededMemory = {
				category: 'personal',
				id: 'mem-sup-1',
				document: 'Superseded decision for alpha.',
				lifecycle_status: 'superseded',
				metadata: { lifecycle_status: 'superseded', project: 'alpha' }
			};

			globalThis.fetch = (async (input: string | URL | Request) => {
				const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
				requestedUrls.push(urlStr);
				return new Response(JSON.stringify({ memories: [supersededMemory] }), {
					status: 200,
					headers: { 'Content-Type': 'application/json' }
				});
			}) as typeof fetch;

			const data = await load({
				url: new URL('http://localhost/?category=personal&lifecycle_status=superseded&project=%20alpha%20'),
				depends: () => {}
			});

			assert.equal(data.category, 'personal');
			assert.equal(data.lifecycleStatus, 'superseded');
			assert.equal(data.project, 'alpha');
			assert.equal(data.includeInactive, false);
			assert.deepEqual(data.memories, [supersededMemory]);
			assert.deepEqual(requestedUrls, [
				'http://gateway.test/v1/memories/personal?limit=30&include_inactive=false&document_max_chars=1500&lifecycle_status=superseded&project=alpha'
			]);
		} finally {
			categoriesMod.setMemoryCategories(previousCategories);
		}
	});

	it('safely ignores invalid lifecycle_status and overlong or blank project inputs on load', async () => {
		const requestedUrls: string[] = [];
		globalThis.fetch = (async (input: string | URL | Request) => {
			const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
			requestedUrls.push(urlStr);
			return new Response(JSON.stringify({ memories: [] }), {
				status: 200,
				headers: { 'Content-Type': 'application/json' }
			});
		}) as typeof fetch;

		const overlongProject = 'p'.repeat(201);
		const data = await load({
			url: new URL(`http://localhost/?category=agent&lifecycle_status=bogus&project=${overlongProject}`),
			depends: () => {}
		});

		assert.equal(data.lifecycleStatus, null);
		assert.equal(data.project, '');
		assert.deepEqual(requestedUrls, [
			'http://gateway.test/v1/memories/agent?limit=30&include_inactive=false&document_max_chars=1500'
		]);
	});

	it('recall action trims and forwards project when non-empty, omits when blank, and rejects overlong project with 400', async () => {
		const bodies: Array<Record<string, unknown>> = [];
		globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
			bodies.push(JSON.parse(String(init?.body ?? '{}')));
			return new Response(
				JSON.stringify({
					results: [
						{
							category: 'agent',
							id: 'mem-proj-1',
							document: 'Alpha project note.',
							metadata: { lifecycle_status: 'active', project: 'alpha' }
						}
					]
				}),
				{ status: 200, headers: { 'Content-Type': 'application/json' } }
			);
		}) as typeof fetch;

		// Non-empty project with surrounding whitespace -> trimmed & included
		const scopedForm = new FormData();
		scopedForm.set('query', 'deployment');
		scopedForm.set('project', '  alpha/service  ');
		const scopedResult = await recallAction({
			request: new Request('http://localhost/?/recall', { method: 'POST', body: scopedForm })
		});
		assert.equal(bodies.length, 1);
		assert.equal(bodies[0].project, 'alpha/service');
		assert.equal(scopedResult.project, 'alpha/service');

		// Blank project -> omitted from payload
		const blankForm = new FormData();
		blankForm.set('query', 'deployment');
		blankForm.set('project', '   ');
		const blankResult = await recallAction({
			request: new Request('http://localhost/?/recall', { method: 'POST', body: blankForm })
		});
		assert.equal(bodies.length, 2);
		assert.equal('project' in bodies[1], false, 'project must be omitted when blank');
		assert.equal(blankResult.project, '');

		// Overlong (>200 chars) project -> 400 validation error without calling gateway
		const overlongForm = new FormData();
		overlongForm.set('query', 'deployment');
		overlongForm.set('project', 'x'.repeat(201));
		const overlongResult = (await recallAction({
			request: new Request('http://localhost/?/recall', { method: 'POST', body: overlongForm })
		})) as {
			status?: number;
			data?: { operation?: string; error?: boolean; project?: string; message?: string };
		};
		assert.equal(bodies.length, 2, 'overlong recall project must not call gateway');
		assert.equal(overlongResult.status, 400);
		assert.equal(overlongResult.data?.operation, 'recall');
		assert.equal(overlongResult.data?.error, true);
		assert.equal(overlongResult.data?.project, 'x'.repeat(201));
		assert.match(String(overlongResult.data?.message ?? ''), /200 characters or fewer/);
	});

	it('store action trims and forwards metadata.project when non-empty, omits metadata when blank/omitted, and rejects overlong project or empty content with 400', async () => {
		const bodies: Array<Record<string, unknown>> = [];
		globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
			bodies.push(JSON.parse(String(init?.body ?? '{}')));
			return new Response(JSON.stringify({ id: 'mem-stored-1' }), {
				status: 200,
				headers: { 'Content-Type': 'application/json' }
			});
		}) as typeof fetch;

		// Non-empty project with surrounding whitespace -> trimmed & sent as metadata.project
		const scopedForm = new FormData();
		scopedForm.set('content', 'Use blue-green deploys for alpha.');
		scopedForm.set('kind', 'decision');
		scopedForm.set('retention', 'durable');
		scopedForm.set('project', '  alpha/service  ');
		const scopedResult = await storeAction({
			request: new Request('http://localhost/?/store', { method: 'POST', body: scopedForm })
		});
		assert.equal(bodies.length, 1);
		assert.deepEqual(bodies[0].metadata, { project: 'alpha/service' });
		assert.equal(scopedResult.operation, 'store');
		assert.equal(scopedResult.project, 'alpha/service');
		assert.equal(scopedResult.message, 'Memory stored.');

		// Blank project -> metadata omitted
		const blankForm = new FormData();
		blankForm.set('content', 'Global note without project.');
		blankForm.set('project', '   ');
		const blankResult = await storeAction({
			request: new Request('http://localhost/?/store', { method: 'POST', body: blankForm })
		});
		assert.equal(bodies.length, 2);
		assert.equal('metadata' in bodies[1], false, 'metadata must be omitted when project is blank');
		assert.equal(blankResult.project, '');

		// Omitted project -> metadata omitted
		const omittedForm = new FormData();
		omittedForm.set('content', 'Another global note.');
		const omittedResult = await storeAction({
			request: new Request('http://localhost/?/store', { method: 'POST', body: omittedForm })
		});
		assert.equal(bodies.length, 3);
		assert.equal('metadata' in bodies[2], false, 'metadata must be omitted when project is omitted');
		assert.equal(omittedResult.project, '');

		// Overlong (>200 chars) project -> 400 validation error without calling gateway
		const overlongForm = new FormData();
		overlongForm.set('content', 'Scoped memory with too-long project.');
		overlongForm.set('project', 'x'.repeat(201));
		const overlongResult = (await storeAction({
			request: new Request('http://localhost/?/store', { method: 'POST', body: overlongForm })
		})) as {
			status?: number;
			data?: { operation?: string; error?: boolean; project?: string; message?: string };
		};
		assert.equal(bodies.length, 3, 'overlong store project must not call gateway');
		assert.equal(overlongResult.status, 400);
		assert.equal(overlongResult.data?.operation, 'store');
		assert.equal(overlongResult.data?.error, true);
		assert.equal(overlongResult.data?.project, 'x'.repeat(201));
		assert.match(String(overlongResult.data?.message ?? ''), /200 characters or fewer/);

		// Empty content -> 400 validation error preserving entered project without calling gateway
		const emptyContentForm = new FormData();
		emptyContentForm.set('content', '   ');
		emptyContentForm.set('project', '  alpha/service  ');
		const emptyContentResult = (await storeAction({
			request: new Request('http://localhost/?/store', { method: 'POST', body: emptyContentForm })
		})) as {
			status?: number;
			data?: { operation?: string; project?: string; message?: string };
		};
		assert.equal(bodies.length, 3, 'empty content must not call gateway');
		assert.equal(emptyContentResult.status, 400);
		assert.equal(emptyContentResult.data?.operation, 'store');
		assert.equal(emptyContentResult.data?.project, 'alpha/service');
		assert.equal(emptyContentResult.data?.message, 'Memory content is required.');
	});
});
