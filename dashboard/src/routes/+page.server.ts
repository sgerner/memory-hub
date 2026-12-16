import { fail } from '@sveltejs/kit';
import { MEMORY_CATEGORIES, MEMORY_ID_PATTERN, gateway } from '$lib/server/gateway';
import type { HitExplanation, RecallExplanation } from '$lib/recall-explain';
import { loadObservability } from '$lib/server/observability';
import type { Actions, PageServerLoad } from './$types';

type Metadata = Record<string, string | number | boolean | null>;
type Memory = {
	category: string;
	id: string;
	document: string;
	metadata: Metadata;
	distance?: number | null;
	score?: number | null;
	cross_encoder_score?: number | null;
	lexical_rank?: number | null;
	explanation?: HitExplanation | null;
};

type QueueStatus = {
	totals: {
		embedding_pending: number;
		enrichment_pending: number;
	};
	categories: Record<string, { embedding_pending: number; enrichment_pending: number }>;
	generated_at: string;
};

const categories: string[] = [...MEMORY_CATEGORIES];
const OVERVIEW_DOCUMENT_MAX_CHARS = 1500;

export const load: PageServerLoad = async ({ url }) => {
	const category = categories.includes(url.searchParams.get('category') ?? '')
		? (url.searchParams.get('category') as string)
		: 'agent';
	const includeInactive = url.searchParams.get('inactive') === 'true';
	try {
		const [listed, observability, queueStatus] = await Promise.all([
			gateway<{ memories: Memory[] }>(
				`/v1/memories/${category}?limit=30&include_inactive=${includeInactive}&document_max_chars=${OVERVIEW_DOCUMENT_MAX_CHARS}`
			),
			loadObservability(),
			gateway<QueueStatus>('/v1/queue-status')
		]);
		return {
			memories: listed.memories,
			categories,
			category,
			includeInactive,
			observability,
			queueStatus,
			backendError: null
		};
	} catch {
		const queueStatus: QueueStatus = {
			totals: { embedding_pending: 0, enrichment_pending: 0 },
			categories: {},
			generated_at: new Date().toISOString()
		};
		return {
			memories: [],
			categories,
			category,
			includeInactive,
			observability: [],
			queueStatus,
			backendError: 'Memory data is temporarily unavailable while the backend is busy or restarting.'
		};
	}
};

export const actions: Actions = {
	recall: async ({ request }) => {
		const input = await request.formData();
		const query = String(input.get('query') ?? '').trim();
		const category = String(input.get('category') ?? '');
		const explain = input.get('explain') === 'true' || input.get('explain') === 'on';
		const includeInactive =
			input.get('include_inactive') === 'true' || input.get('include_inactive') === 'on';
		if (!query) return fail(400, { operation: 'recall', message: 'Enter a search query.' });
		const result = await gateway<{ results: Memory[]; explanation?: RecallExplanation }>('/v1/recall', {
			method: 'POST',
			body: JSON.stringify({
				query,
				categories: categories.includes(category) ? [category] : undefined,
				limit: 12,
				include_inactive: includeInactive,
				document_max_chars: OVERVIEW_DOCUMENT_MAX_CHARS,
				...(explain ? { explain: true } : {})
			})
		});
		const recallResults = result.results.map((memory) =>
			typeof memory.document === 'string' && memory.document.length > OVERVIEW_DOCUMENT_MAX_CHARS
				? { ...memory, document: memory.document.slice(0, OVERVIEW_DOCUMENT_MAX_CHARS) }
				: memory
		);
		return {
			operation: 'recall',
			query,
			category,
			explain,
			includeInactive,
			recallResults,
			recallExplanation: explain ? (result.explanation ?? null) : null
		};
	},
	store: async ({ request }) => {
		const input = await request.formData();
		const content = String(input.get('content') ?? '').trim();
		if (!content) return fail(400, { operation: 'store', message: 'Memory content is required.' });
		await gateway('/v1/memories', {
			method: 'POST',
			body: JSON.stringify({
				content,
				category: String(input.get('category') ?? 'agent'),
				kind: String(input.get('kind') ?? 'fact'),
				retention: String(input.get('retention') ?? 'normal'),
				importance: Number(input.get('importance') ?? 0.5),
				confidence: Number(input.get('confidence') ?? 0.8),
				source_agent: 'dashboard'
			})
		});
		return { operation: 'store', message: 'Memory stored.' };
	},
	archive: async ({ request }) => changeLifecycle(request, 'archive'),
	forget: async ({ request }) => changeLifecycle(request, 'forget'),
	restore: async ({ request }) => changeLifecycle(request, 'restore')
};

async function changeLifecycle(request: Request, action: 'archive' | 'forget' | 'restore') {
	const input = await request.formData();
	const category = String(input.get('category') ?? '');
	const id = String(input.get('id') ?? '');
	if (!categories.includes(category) || !MEMORY_ID_PATTERN.test(id)) {
		return fail(400, { operation: action, message: 'Invalid memory reference.' });
	}
	await gateway(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(id)}/${action}`, {
		method: 'POST',
		body: JSON.stringify({
			reason: action === 'restore' ? 'Restored from dashboard' : `Marked ${action} from dashboard`,
			source_agent: 'dashboard'
		})
	});
	return {
		operation: action,
		message: action === 'restore' ? 'Memory restored.' : `Memory marked ${action}d.`
	};
}
