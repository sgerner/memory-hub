import { randomUUID } from 'node:crypto';

import { readJson, settingsDir, statusDir, writeJson } from './memory-hub';

const connectionPath = `${settingsDir}/enrichment-provider.json`;
const requestPath = `${settingsDir}/enrichment-request.json`;
const CATALOG_URL = 'https://models.dev/api.json';
const CATALOG_TTL_MS = 24 * 60 * 60 * 1000;

type Protocol = 'openai' | 'responses' | 'anthropic';

type CatalogModel = {
	name?: string;
	status?: string;
	release_date?: string;
	modalities?: { input?: string[]; output?: string[] };
	cost?: { input?: number; output?: number };
	reasoning_options?: { type?: string; values?: (string | null)[] }[];
	provider?: { npm?: string; api?: string; shape?: string };
};

type CatalogProvider = {
	name?: string;
	npm?: string;
	api?: string;
	doc?: string;
	models?: Record<string, CatalogModel>;
};

export type Catalog = Record<string, CatalogProvider>;

export type Connection =
	| { type: 'none' }
	| { type: 'chatgpt'; model: string; model_name: string; effort: string }
	| {
			type: 'api_key';
			provider: string;
			provider_name: string;
			model: string;
			model_name: string;
			protocol: Protocol;
			base_url: string;
			effort?: string;
			api_key: string;
	  };

export type ConnectionStatus = {
	request_id: string | null;
	busy: boolean;
	chatgpt: {
		state: 'signed_out' | 'pending' | 'signed_in' | 'error';
		url?: string;
		code?: string;
		plan?: string;
		message?: string;
		models?: { id: string; name: string; default: boolean; effort: string }[];
	};
	test: { ok: boolean; message: string; at: number } | null;
	/** Why enrichment is waiting, when the provider is failing. */
	error: string;
};

// models.dev leaves these addresses out because their SDKs already know them.
const KNOWN_APIS: Record<string, string> = {
	anthropic: 'https://api.anthropic.com/v1',
	cerebras: 'https://api.cerebras.ai/v1',
	cohere: 'https://api.cohere.ai/compatibility/v1',
	deepinfra: 'https://api.deepinfra.com/v1/openai',
	google: 'https://generativelanguage.googleapis.com/v1beta/openai',
	groq: 'https://api.groq.com/openai/v1',
	mistral: 'https://api.mistral.ai/v1',
	openai: 'https://api.openai.com/v1',
	perplexity: 'https://api.perplexity.ai',
	togetherai: 'https://api.together.xyz/v1',
	venice: 'https://api.venice.ai/api/v1',
	vercel: 'https://ai-gateway.vercel.sh/v1',
	xai: 'https://api.x.ai/v1'
};

const NOT_CHAT = /embed|rerank|moderation|guard|transcri|whisper/i;

/** Work out how to call a model, or return null when the worker cannot. */
export function resolveModel(
	providerId: string,
	provider: CatalogProvider,
	model: CatalogModel
): { protocol: Protocol; base_url: string } | null {
	const known = KNOWN_APIS[providerId];
	const npm = model.provider?.npm ?? provider.npm;
	const base_url = model.provider?.api ?? provider.api ?? known;
	// Skips local servers and addresses that need an account id filled in.
	if (!base_url?.startsWith('https://') || /[${}]/.test(base_url)) return null;
	const shape = model.provider?.shape;
	if (npm === '@ai-sdk/anthropic') return { protocol: 'anthropic', base_url };
	if (npm === '@ai-sdk/openai') {
		return { protocol: shape === 'completions' ? 'openai' : 'responses', base_url };
	}
	const compatible =
		npm === '@ai-sdk/openai-compatible' ||
		npm === '@openrouter/ai-sdk-provider' ||
		(known !== undefined && !model.provider?.npm && !model.provider?.api);
	return compatible ? { protocol: shape === 'responses' ? 'responses' : 'openai', base_url } : null;
}

/** Summaries need no reasoning, so use the least the model allows. Undefined keeps the model's own setting. */
export function lowestEffort(protocol: Protocol, model: CatalogModel): string | undefined {
	const options = model.reasoning_options ?? [];
	// Only the Anthropic protocol has one standard way to switch reasoning off.
	if (protocol === 'anthropic' && options.some((option) => option.type === 'toggle')) return 'none';
	const values = options.find((option) => option.type === 'effort')?.values ?? [];
	return ['none', 'minimal', 'low'].find((effort) => values.includes(effort));
}

function usableModels(providerId: string, provider: CatalogProvider) {
	return Object.entries(provider.models ?? {}).filter(
		([id, model]) =>
			model.status !== 'deprecated' &&
			model.modalities?.input?.includes('text') &&
			model.modalities?.output?.includes('text') &&
			!NOT_CHAT.test(id) &&
			resolveModel(providerId, provider, model)
	);
}

let catalogCache: { data: Catalog; expiresAt: number } | null = null;
let catalogInFlight: Promise<Catalog> | null = null;

export async function loadCatalog(): Promise<Catalog> {
	if (catalogCache && catalogCache.expiresAt > Date.now()) return catalogCache.data;
	if (catalogInFlight) return catalogInFlight;
	catalogInFlight = (async () => {
		try {
			const response = await fetch(CATALOG_URL, { signal: AbortSignal.timeout(20_000) });
			if (!response.ok) throw new Error(`HTTP ${response.status}`);
			catalogCache = { data: (await response.json()) as Catalog, expiresAt: Date.now() + CATALOG_TTL_MS };
			return catalogCache.data;
		} catch (error) {
			// An old list is better than none.
			if (catalogCache) return catalogCache.data;
			console.error('Could not load models.dev:', error);
			throw new Error('Could not load the provider list from models.dev. Try again shortly.');
		} finally {
			catalogInFlight = null;
		}
	})();
	return catalogInFlight;
}

type ProviderEntry = { id: string; name: string };
type ModelEntry = {
	id: string;
	name: string;
	input_cost: number | null;
	output_cost: number | null;
};

type CatalogDerivedCache = {
	providers?: readonly ProviderEntry[];
	models: Map<string, readonly ModelEntry[]>;
};

const catalogDerivedCache = new WeakMap<Catalog, CatalogDerivedCache>();

function getCatalogCache(catalog: Catalog): CatalogDerivedCache {
	let entry = catalogDerivedCache.get(catalog);
	if (!entry) {
		entry = { models: new Map() };
		catalogDerivedCache.set(catalog, entry);
	}
	return entry;
}

export function listProviders(catalog: Catalog): ProviderEntry[] {
	const cache = getCatalogCache(catalog);
	if (!cache.providers) {
		cache.providers = Object.entries(catalog)
			.filter(([id, provider]) => usableModels(id, provider).length > 0)
			.map(([id, provider]) => ({ id, name: provider.name ?? id }))
			.sort((left, right) => left.name.localeCompare(right.name));
	}
	return cache.providers.slice();
}

export function listModels(catalog: Catalog, providerId: string): ModelEntry[] {
	const provider = Object.hasOwn(catalog, providerId) ? catalog[providerId] : undefined;
	if (!provider) return [];
	const cache = getCatalogCache(catalog);
	let models = cache.models.get(providerId);
	if (!models) {
		models = usableModels(providerId, provider)
			.sort(([, left], [, right]) => (right.release_date ?? '').localeCompare(left.release_date ?? ''))
			.map(([id, model]) => ({
				id,
				name: model.name ?? id,
				input_cost: model.cost?.input ?? null,
				output_cost: model.cost?.output ?? null
			}));
		cache.models.set(providerId, models);
	}
	return models.slice();
}

export async function loadConnection(): Promise<Connection> {
	const connection = await readJson<Connection>(connectionPath, { type: 'none' });
	return connection.type === 'chatgpt' || connection.type === 'api_key' ? connection : { type: 'none' };
}

/** What the page may show. The key itself never leaves the server. */
export async function loadPublicConnection() {
	const connection = await loadConnection();
	if (connection.type !== 'api_key') return connection;
	const { api_key, base_url, protocol, effort, ...visible } = connection;
	return visible;
}

export async function saveConnection(form: FormData, catalog: () => Promise<Catalog> = loadCatalog) {
	const field = (name: string) => String(form.get(name) ?? '').trim();
	const type = field('type');
	const model = field('model');
	if (type === 'chatgpt') {
		const { chatgpt } = await loadConnectionStatus();
		if (chatgpt.state !== 'signed_in') throw new Error('Sign in to ChatGPT first.');
		const choice = chatgpt.models?.find((entry) => entry.id === model);
		if (!choice) throw new Error('Choose a model from the list.');
		await writeJson(connectionPath, { type, model, model_name: choice.name, effort: choice.effort });
		return;
	}
	if (type !== 'api_key') throw new Error('Choose a provider.');
	const providers = await catalog();
	const providerId = field('provider');
	const provider = Object.hasOwn(providers, providerId) ? providers[providerId] : undefined;
	if (!provider) throw new Error('Choose a provider from the list.');
	const choice = usableModels(providerId, provider).find(([id]) => id === model);
	if (!choice) throw new Error('Choose a model from the list.');
	const target = resolveModel(providerId, provider, choice[1])!;
	let api_key = field('api_key');
	if (!api_key) {
		// Reuse a saved key only where it was already being sent.
		const current = await loadConnection();
		if (
			current.type !== 'api_key' ||
			current.provider !== providerId ||
			new URL(current.base_url).origin !== new URL(target.base_url).origin
		) {
			throw new Error(`Enter your ${provider.name ?? providerId} API key.`);
		}
		api_key = current.api_key;
	}
	if (/\s/.test(api_key)) throw new Error('An API key cannot contain spaces.');
	await writeJson(connectionPath, {
		type,
		provider: providerId,
		provider_name: provider.name ?? providerId,
		model,
		model_name: choice[1].name ?? model,
		...target,
		effort: lowestEffort(target.protocol, choice[1]),
		api_key
	});
}

export async function requestWorker(action: 'login' | 'logout' | 'test'): Promise<string> {
	const id = randomUUID();
	await writeJson(requestPath, { id, action, at: Date.now() / 1000 });
	return id;
}

export async function loadConnectionStatus(): Promise<ConnectionStatus> {
	const [status, worker] = await Promise.all([
		readJson<Partial<ConnectionStatus>>(`${statusDir}/enrichment-connection.json`, {}),
		readJson<{ last_error?: string }>(`${statusDir}/enricher-worker.json`, {}).catch(() => ({ last_error: '' }))
	]);
	return {
		request_id: status.request_id ?? null,
		busy: status.busy ?? false,
		chatgpt: status.chatgpt ?? { state: 'signed_out' },
		test: status.test ?? null,
		error: worker.last_error ?? ''
	};
}
