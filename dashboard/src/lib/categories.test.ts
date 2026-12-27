import assert from 'node:assert/strict';
import { after, before, describe, it } from 'node:test';
import { MEMORY_CATEGORIES, setMemoryCategories } from './categories.ts';
import { createServer, type ViteDevServer } from 'vite';

type ActionFn = (event: {
	request: Request;
	params?: { category: string; id: string };
}) => Promise<{ status?: number; data?: { message: string }; message?: string }>;

const SYNCED = ['emails', 'obsidian', 'documents', 'code'];
const cases = [
	{ name: 'agent enabled', enabled: ['notes', ...SYNCED, 'agent'], target: 'agent' },
	{ name: 'custom only', enabled: [...SYNCED, 'notes', 'work'], target: 'notes' },
	{ name: 'none writable', enabled: SYNCED, target: undefined }
];

describe('dashboard write category', () => {
	let vite: ViteDevServer;
	let categories: typeof import('./categories');
	let store: ActionFn;
	let supersede: ActionFn;
	let render: (component: unknown, options: { props: unknown }) => { body: string };
	let Home: unknown;
	let Reader: unknown;
	const originalFetch = globalThis.fetch;
	const originalEnv = {
		MEMORY_GATEWAY_URL: process.env.MEMORY_GATEWAY_URL,
		MEMORY_GATEWAY_TOKEN: process.env.MEMORY_GATEWAY_TOKEN
	};

	before(async () => {
		process.env.MEMORY_GATEWAY_URL = 'http://gateway.test';
		process.env.MEMORY_GATEWAY_TOKEN = 'test-gateway-token';
		vite = await createServer({
			server: { middlewareMode: true },
			appType: 'custom',
			logLevel: 'silent'
		});
		const load = (path: string) => vite.ssrLoadModule(path);
		categories = (await load('/src/lib/categories.ts')) as typeof categories;
		store = (await load('/src/routes/+page.server.ts')).actions.store;
		supersede = (await load('/src/routes/memories/[category]/[id]/+page.server.ts')).actions.supersede;
		render = (await load('svelte/server')).render;
		Home = (await load('/src/routes/+page.svelte')).default;
		Reader = (await load('/src/routes/memories/[category]/[id]/+page.svelte')).default;
	});

	after(async () => {
		globalThis.fetch = originalFetch;
		for (const [key, value] of Object.entries(originalEnv)) {
			if (value === undefined) delete process.env[key];
			else process.env[key] = value;
		}
		await vite.close();
	});

	const post = (fields: Record<string, string>) =>
		new Request('http://dashboard.test', { method: 'POST', body: new URLSearchParams(fields) });

	for (const { name, enabled, target } of cases) {
		it(`${name}: server actions choose the category, ignoring the form`, async () => {
			categories.setMemoryCategories(enabled);
			assert.equal(categories.writeCategory(), target);
			const sent: string[] = [];
			globalThis.fetch = (async (_input: unknown, init?: RequestInit) => {
				sent.push(JSON.parse(String(init?.body)).category);
				return Response.json({ memory: { category: target, id: '2' } });
			}) as typeof fetch;

			const fields = { content: 'A note', category: 'emails' };
			const stored = await store({ request: post(fields) });
			const superseding = supersede({
				request: post(fields),
				params: { category: 'emails', id: '1' }
			});

			if (target) {
				assert.equal(stored.message, 'Memory stored.');
				await assert.rejects(superseding, { status: 303, location: `/memories/${target}/2` });
				assert.deepEqual(sent, [target, target]);
			} else {
				for (const result of [stored, await superseding]) {
					assert.equal(result.status, 400);
					assert.equal(result.data?.message, categories.NO_WRITE_CATEGORY_MESSAGE);
				}
				assert.deepEqual(sent, []);
			}
		});

		it(`${name}: offers New memory and Supersede only when writable`, () => {
			categories.setMemoryCategories(enabled);
			const home = render(Home, {
				props: {
					data: { memories: [], categories: enabled, category: enabled[0], includeInactive: false },
					form: null
				}
			}).body;
			const reader = render(Reader, {
				props: {
					data: {
						memory: { category: 'emails', id: '1', document: 'Hello', metadata: {} },
						relatedLinks: [],
						historyStream: null
					},
					form: null
				}
			}).body;
			assert.equal(home.includes('New memory'), Boolean(target));
			assert.equal(reader.includes('aria-controls="supersede-composer"'), Boolean(target));
		});
	}
});

it('fixed menus and watch scopes gain enabled custom categories only', async () => {
	const { watchScopes } = await import('../routes/personal/outcomes.ts');
	const original = [...MEMORY_CATEGORIES];
	try {
		assert.ok(!watchScopes().includes('notes'));
		setMemoryCategories(['agent', 'notes']);
		assert.deepEqual(watchScopes(), [
			'all', 'emails', 'documents', 'code', 'obsidian', 'agent', 'calendar', 'contacts', 'notes'
		]);
	} finally {
		setMemoryCategories(original);
	}
});

it('supersedeTargetCategory preserves writable custom categories and falls back for synced categories', async () => {
	const { supersedeTargetCategory } = await import('./categories.ts');
	assert.equal(supersedeTargetCategory('work', ['agent', ...SYNCED, 'work']), 'work');
	assert.equal(supersedeTargetCategory('agent', ['agent', ...SYNCED, 'work']), 'agent');
	for (const synced of SYNCED) {
		assert.equal(supersedeTargetCategory(synced, ['agent', ...SYNCED, 'work']), 'agent');
		assert.equal(supersedeTargetCategory(synced, [...SYNCED, 'notes', 'work']), 'notes');
		assert.equal(supersedeTargetCategory(synced, SYNCED), undefined);
	}
	assert.equal(supersedeTargetCategory('work', [...SYNCED, 'notes', 'work']), 'work');
});
