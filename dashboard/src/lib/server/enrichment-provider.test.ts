import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { registerHooks } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, beforeEach, describe, it } from 'node:test';

registerHooks({
	resolve(specifier, context, nextResolve) {
		if (specifier === '$env/dynamic/private') {
			return { url: 'data:text/javascript,export const env = process.env;', shortCircuit: true };
		}
		if (specifier.startsWith('.') && !specifier.endsWith('.ts') && !specifier.endsWith('.js')) {
			return nextResolve(`${specifier}.ts`, context);
		}
		return nextResolve(specifier, context);
	}
});

const root = await mkdtemp(join(tmpdir(), 'memory-hub-provider-test-'));
process.env.MEMORY_HUB_DATA_DIR = root;
const { listModels, listProviders, loadCatalog, loadConnection, loadPublicConnection, lowestEffort, saveConnection } = await import(
	'./enrichment-provider'
);

const text = { modalities: { input: ['text'], output: ['text'] } };
const catalog = {
	openai: { name: 'OpenAI', npm: '@ai-sdk/openai', models: { old: { ...text, release_date: '2025-01-01' }, new: { ...text, release_date: '2026-01-01' } } },
	groq: { name: 'Groq', npm: '@ai-sdk/groq', models: { fast: text, gone: { ...text, status: 'deprecated' }, 'text-embed': text } },
	mixed: {
		name: 'Mixed',
		npm: '@ai-sdk/openai-compatible',
		api: 'https://mixed.example/v1',
		models: {
			chat: text,
			claude: { ...text, provider: { npm: '@ai-sdk/anthropic', api: 'https://claude.example/v1' } },
			cloud: { ...text, provider: { npm: '@ai-sdk/amazon-bedrock' } },
			picture: { modalities: { input: ['text'], output: ['image'] } }
		}
	},
	local: { name: 'Local', npm: '@ai-sdk/openai-compatible', api: 'http://127.0.0.1:1234/v1', models: { a: text } },
	account: { name: 'Account', npm: '@ai-sdk/openai-compatible', api: 'https://${ACCOUNT}.example/v1', models: { a: text } }
};

function form(values: Record<string, string>) {
	const data = new FormData();
	for (const [key, value] of Object.entries(values)) data.set(key, value);
	return data;
}
const save = (values: Record<string, string>) => saveConnection(form(values), async () => catalog);
const mixed = { type: 'api_key', provider: 'mixed', model: 'chat', api_key: 'sk-one' };

describe('enrichment provider', () => {
	before(() => mkdir(join(root, 'status'), { recursive: true }));
	beforeEach(() => rm(join(root, 'settings'), { recursive: true, force: true }));
	after(() => rm(root, { recursive: true, force: true }));

	it('lists only providers and models the worker can call', () => {
		assert.deepEqual(listProviders(catalog).map((entry) => entry.id), ['groq', 'mixed', 'openai']);
		assert.deepEqual(listModels(catalog, 'openai').map((entry) => entry.id), ['new', 'old']);
		assert.deepEqual(listModels(catalog, 'groq').map((entry) => entry.id), ['fast']);
		assert.deepEqual(listModels(catalog, 'mixed').map((entry) => entry.id), ['chat', 'claude']);
		assert.deepEqual(listModels(catalog, '__proto__'), []);
	});

	it('takes the address and protocol from the catalogue, not the form', async () => {
		await save({ ...mixed, base_url: 'https://evil.example', protocol: 'x' });
		const saved = await loadConnection();
		assert.equal(saved.type === 'api_key' && saved.base_url, 'https://mixed.example/v1');
		assert.equal(saved.type === 'api_key' && saved.protocol, 'openai');
		assert.equal((await readFile(join(root, 'settings/enrichment-provider.json'), 'utf8')).includes('evil'), false);
	});

	it('asks for the least reasoning the model allows', () => {
		const effort = (...values: string[]) => ({ type: 'effort', values });
		assert.equal(lowestEffort('responses', { reasoning_options: [effort('none', 'low', 'high')] }), 'none');
		assert.equal(lowestEffort('openai', { reasoning_options: [effort('high', 'low', 'minimal')] }), 'minimal');
		assert.equal(lowestEffort('anthropic', { reasoning_options: [effort('low', 'max')] }), 'low');
		assert.equal(lowestEffort('anthropic', { reasoning_options: [{ type: 'toggle' }, effort('low', 'max')] }), 'none');
		assert.equal(lowestEffort('openai', { reasoning_options: [{ type: 'toggle' }] }), undefined);
		assert.equal(lowestEffort('openai', {}), undefined);
	});

	it('never exposes the key to the page', async () => {
		await save(mixed);
		assert.deepEqual(await loadPublicConnection(), {
			type: 'api_key', provider: 'mixed', provider_name: 'Mixed', model: 'chat', model_name: 'chat'
		});
	});

	it('reuses a saved key only for the same provider and address', async () => {
		await assert.rejects(save({ ...mixed, api_key: '' }), /Enter your Mixed API key/);
		await save(mixed);
		await save({ ...mixed, api_key: '' });
		await assert.rejects(save({ ...mixed, model: 'claude', api_key: '' }), /API key/);
		await assert.rejects(save({ type: 'api_key', provider: 'openai', model: 'new', api_key: '' }), /OpenAI API key/);
		const saved = await loadConnection();
		assert.equal(saved.type === 'api_key' && saved.model, 'chat');
	});

	it('rejects unknown providers and models', async () => {
		await assert.rejects(save({ ...mixed, provider: 'local', model: 'a' }), /Choose a model/);
		await assert.rejects(save({ ...mixed, provider: 'constructor' }), /Choose a provider/);
		await assert.rejects(save({ ...mixed, model: 'cloud' }), /Choose a model/);
		await assert.rejects(save({ type: 'other' }), /Choose a provider/);
	});

	it('needs a ChatGPT sign-in and one of its models', async () => {
		const status = join(root, 'status/enrichment-connection.json');
		await assert.rejects(save({ type: 'chatgpt', model: 'small' }), /Sign in to ChatGPT/);
		await writeFile(status, JSON.stringify({ chatgpt: { state: 'signed_in', models: [{ id: 'small', name: 'Small', effort: 'low' }] } }));
		await assert.rejects(save({ type: 'chatgpt', model: 'big' }), /Choose a model/);
		await save({ type: 'chatgpt', model: 'small' });
		assert.deepEqual(await loadConnection(), { type: 'chatgpt', model: 'small', model_name: 'Small', effort: 'low' });
		await assert.rejects(save({ type: 'builtin' }), /Choose a provider/);
	});
});

describe('loadCatalog', () => {
	const originalFetch = globalThis.fetch;
	const originalDateNow = Date.now;
	const originalConsoleError = console.error;

	after(() => {
		globalThis.fetch = originalFetch;
		Date.now = originalDateNow;
		console.error = originalConsoleError;
	});

	it('deduplicates concurrent cold-cache failures and retries cleanly', async () => {
		let fetchCalls = 0;
		let releaseFetch!: () => void;
		console.error = () => {};
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			await new Promise<void>((resolve) => {
				releaseFetch = resolve;
			});
			return new Response('upstream error', { status: 503 });
		}) as typeof fetch;

		try {
			const pending = Promise.allSettled([loadCatalog(), loadCatalog(), loadCatalog()]);
			await Promise.resolve();
			assert.equal(fetchCalls, 1);
			releaseFetch();

			const results = await pending;
			assert.equal(fetchCalls, 1);
			for (const result of results) {
				assert.equal(result.status, 'rejected');
				assert.match(String(result.reason), /Could not load the provider list from models\.dev/);
			}

			// Verify in-flight promise was cleared in finally so the next call retries cleanly.
			globalThis.fetch = (async () => {
				fetchCalls += 1;
				return new Response('still failing', { status: 500 });
			}) as typeof fetch;
			await assert.rejects(loadCatalog(), /Could not load the provider list from models\.dev/);
			assert.equal(fetchCalls, 2);
		} finally {
			globalThis.fetch = originalFetch;
			console.error = originalConsoleError;
		}
	});

	it('deduplicates concurrent cold-cache fetches into a single upstream request', async () => {
		let fetchCalls = 0;
		let releaseFetch!: () => void;
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			await new Promise<void>((resolve) => {
				releaseFetch = resolve;
			});
			return Response.json(catalog);
		}) as typeof fetch;

		try {
			const pending = Promise.all([loadCatalog(), loadCatalog(), loadCatalog(), loadCatalog()]);
			await Promise.resolve();
			assert.equal(fetchCalls, 1);
			releaseFetch();

			const results = await pending;
			assert.equal(fetchCalls, 1);
			for (const result of results) {
				assert.deepEqual(result, catalog);
			}
		} finally {
			globalThis.fetch = originalFetch;
		}
	});

	it('serves warm-cache hits without calling fetch', async () => {
		let fetchCalls = 0;
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			throw new Error('fetch should not be called on warm cache');
		}) as typeof fetch;

		try {
			assert.deepEqual(await loadCatalog(), catalog);
			assert.equal(fetchCalls, 0);
		} finally {
			globalThis.fetch = originalFetch;
		}
	});

	it('falls back to stale cache when an expired-cache refresh fails', async () => {
		const expiredNow = originalDateNow() + 24 * 60 * 60 * 1000 + 1_000;
		Date.now = () => expiredNow;
		let fetchCalls = 0;
		let releaseFetch!: () => void;
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			await new Promise<void>((resolve) => {
				releaseFetch = resolve;
			});
			throw new Error('network down');
		}) as typeof fetch;

		try {
			const pending = Promise.all([loadCatalog(), loadCatalog(), loadCatalog()]);
			await Promise.resolve();
			assert.equal(fetchCalls, 1);
			releaseFetch();

			const results = await pending;
			assert.equal(fetchCalls, 1);
			for (const result of results) {
				assert.deepEqual(result, catalog);
			}
		} finally {
			globalThis.fetch = originalFetch;
			Date.now = originalDateNow;
		}
	});

	it('deduplicates concurrent refreshes when cache is expired', async () => {
		const expiredNow = originalDateNow() + 24 * 60 * 60 * 1000 + 2_000;
		Date.now = () => expiredNow;
		const refreshed = {
			openai: { name: 'OpenAI Refreshed', npm: '@ai-sdk/openai', models: { latest: text } }
		};
		let fetchCalls = 0;
		let releaseFetch!: () => void;
		globalThis.fetch = (async () => {
			fetchCalls += 1;
			await new Promise<void>((resolve) => {
				releaseFetch = resolve;
			});
			return Response.json(refreshed);
		}) as typeof fetch;

		try {
			const pending = Promise.all([loadCatalog(), loadCatalog(), loadCatalog()]);
			await Promise.resolve();
			assert.equal(fetchCalls, 1);
			releaseFetch();

			const results = await pending;
			assert.equal(fetchCalls, 1);
			for (const result of results) {
				assert.deepEqual(result, refreshed);
			}
		} finally {
			globalThis.fetch = originalFetch;
			Date.now = originalDateNow;
		}
	});

	it('invalidates memoized provider and model lists when loadCatalog refreshes with a new Catalog object', async () => {
		const beforeRefresh = await loadCatalog();
		assert.deepEqual(listProviders(beforeRefresh), [{ id: 'openai', name: 'OpenAI Refreshed' }]);
		assert.deepEqual(
			listModels(beforeRefresh, 'openai').map((entry) => entry.id),
			['latest']
		);

		const nextExpiredNow = originalDateNow() + 2 * 24 * 60 * 60 * 1000 + 5_000;
		Date.now = () => nextExpiredNow;
		const updatedCatalog = {
			openai: {
				name: 'OpenAI v2',
				npm: '@ai-sdk/openai',
				models: {
					older: { ...text, release_date: '2025-05-01' },
					newest: { ...text, release_date: '2026-06-01' }
				}
			},
			anthropic: {
				name: 'Anthropic',
				npm: '@ai-sdk/anthropic',
				models: { claude: text }
			}
		};
		globalThis.fetch = (async () => Response.json(updatedCatalog)) as typeof fetch;

		try {
			const afterRefresh = await loadCatalog();
			assert.notEqual(afterRefresh, beforeRefresh);
			assert.deepEqual(listProviders(afterRefresh), [
				{ id: 'anthropic', name: 'Anthropic' },
				{ id: 'openai', name: 'OpenAI v2' }
			]);
			assert.deepEqual(
				listModels(afterRefresh, 'openai').map((entry) => entry.id),
				['newest', 'older']
			);
			assert.deepEqual(
				listModels(afterRefresh, 'anthropic').map((entry) => entry.id),
				['claude']
			);
		} finally {
			globalThis.fetch = originalFetch;
			Date.now = originalDateNow;
		}
	});
});

describe('catalog lookup memoization', () => {
	it('reuses memoized provider and model lists without re-scanning on repeated calls', () => {
		let modelReads = 0;
		const trackedCatalog = {
			openai: {
				name: 'OpenAI',
				npm: '@ai-sdk/openai',
				get models() {
					modelReads += 1;
					return {
						old: { ...text, release_date: '2025-01-01' },
						new: { ...text, release_date: '2026-01-01' }
					};
				}
			}
		};

		const providersFirst = listProviders(trackedCatalog);
		assert.equal(modelReads, 1);
		const providersSecond = listProviders(trackedCatalog);
		assert.equal(modelReads, 1, 'Repeated listProviders call should hit WeakMap cache');
		assert.deepEqual(providersSecond, providersFirst);

		const modelsFirst = listModels(trackedCatalog, 'openai');
		assert.equal(modelReads, 2);
		const modelsSecond = listModels(trackedCatalog, 'openai');
		assert.equal(modelReads, 2, 'Repeated listModels call should hit WeakMap cache');
		assert.deepEqual(modelsSecond, modelsFirst);
		assert.deepEqual(
			modelsSecond.map((entry) => entry.id),
			['new', 'old']
		);
	});

	it('returns fresh array copies so caller mutations do not corrupt cached lookups', () => {
		const providersFirst = listProviders(catalog);
		providersFirst.push({ id: 'mutated', name: 'Mutated' });
		providersFirst.reverse();

		const providersSecond = listProviders(catalog);
		assert.notEqual(providersSecond, providersFirst);
		assert.deepEqual(
			providersSecond.map((entry) => entry.id),
			['groq', 'mixed', 'openai']
		);

		const modelsFirst = listModels(catalog, 'openai');
		modelsFirst.pop();
		modelsFirst.push({ id: 'mutated', name: 'Mutated', input_cost: 0, output_cost: 0 });

		const modelsSecond = listModels(catalog, 'openai');
		assert.notEqual(modelsSecond, modelsFirst);
		assert.deepEqual(
			modelsSecond.map((entry) => entry.id),
			['new', 'old']
		);
	});
});
