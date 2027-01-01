import { fail, isHttpError } from '@sveltejs/kit';
import { NO_WRITE_CATEGORY_MESSAGE, writeCategory } from '$lib/categories';
import {
	parseLifecycleStatus,
	parseProjectFilter,
	validateRecallProject
} from '$lib/memory-filters';
import { MEMORY_CATEGORIES, MEMORY_ID_PATTERN, gateway } from '$lib/server/gateway';
import {
	formatLifecycleMessage,
	type LifecycleAction,
	type LifecycleResponse
} from '$lib/server/lifecycle';
import type { HitExplanation, RecallExplanation } from '$lib/recall-explain';
import type { Actions, PageServerLoad } from './$types';

type Metadata = Record<string, string | number | boolean | null>;
type Memory = {
	category: string;
	id: string;
	document: string;
	lifecycle_status?: string;
	metadata: Metadata;
	distance?: number | null;
	score?: number | null;
	cross_encoder_score?: number | null;
	lexical_rank?: number | null;
	explanation?: HitExplanation | null;
};

const categories: string[] = MEMORY_CATEGORIES;
const OVERVIEW_DOCUMENT_MAX_CHARS = 1500;

export const load: PageServerLoad = async ({ url, depends }) => {
	depends('app:memories');
	const category = categories.includes(url.searchParams.get('category') ?? '')
		? (url.searchParams.get('category') as string)
		: (writeCategory(categories) ?? categories[0]);
	const includeInactive = url.searchParams.get('inactive') === 'true';
	const lifecycleStatus = parseLifecycleStatus(url.searchParams.get('lifecycle_status'));
	const project = parseProjectFilter(url.searchParams.get('project'));

	const query = new URLSearchParams({
		limit: '30',
		include_inactive: String(includeInactive),
		document_max_chars: String(OVERVIEW_DOCUMENT_MAX_CHARS)
	});
	if (lifecycleStatus) {
		query.set('lifecycle_status', lifecycleStatus);
	}
	if (project) {
		query.set('project', project);
	}

	try {
		const listed = await gateway<{ memories: Memory[] }>(
			`/v1/memories/${category}?${query.toString()}`
		);
		return {
			memories: listed.memories,
			categories,
			category,
			includeInactive,
			lifecycleStatus,
			project,
			backendError: null
		};
	} catch {
		return {
			memories: [],
			categories,
			category,
			includeInactive,
			lifecycleStatus,
			project,
			backendError: 'Memory data is temporarily unavailable while the backend is busy or restarting.'
		};
	}
};

export const actions: Actions = {
	recall: async ({ request }) => {
		const input = await request.formData();
		const query = String(input.get('query') ?? '').trim();
		const category = String(input.get('category') ?? '');
		const projectCheck = validateRecallProject(input.get('project'));
		const explain = input.get('explain') === 'true' || input.get('explain') === 'on';
		const includeInactive =
			input.get('include_inactive') === 'true' || input.get('include_inactive') === 'on';
		if (!query) {
			return fail(400, {
				operation: 'recall',
				error: true,
				query,
				category,
				project: projectCheck.value,
				explain,
				includeInactive,
				message: 'Enter a search query.'
			});
		}
		if (!projectCheck.ok) {
			return fail(400, {
				operation: 'recall',
				error: true,
				query,
				category,
				project: projectCheck.value,
				explain,
				includeInactive,
				message: projectCheck.message
			});
		}
		const project = projectCheck.value;
		const result = await gateway<{
			results: Memory[];
			explanation?: RecallExplanation;
			partial?: boolean;
			degraded?: boolean;
			embedding_fallback?: boolean;
			failed_categories?: string[];
			timed_out_categories?: string[];
		}>('/v1/recall', {
			method: 'POST',
			timeoutMs: 25_000,
			body: JSON.stringify({
				query,
				categories: categories.includes(category) ? [category] : undefined,
				...(project ? { project } : {}),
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
			project,
			explain,
			includeInactive,
			recallResults,
			recallExplanation: explain ? (result.explanation ?? null) : null,
			partial: Boolean(result.partial),
			degraded: Boolean(result.degraded),
			embedding_fallback: Boolean(result.embedding_fallback),
			failed_categories: Array.isArray(result.failed_categories) ? result.failed_categories : [],
			timed_out_categories: Array.isArray(result.timed_out_categories)
				? result.timed_out_categories
				: []
		};
	},
	store: async ({ request }) => {
		const target = writeCategory(categories);
		if (!target) {
			return fail(400, { operation: 'store', error: true, message: NO_WRITE_CATEGORY_MESSAGE });
		}
		const input = await request.formData();
		const content = String(input.get('content') ?? '').trim();
		const projectCheck = validateRecallProject(input.get('project'));
		if (!content) {
			return fail(400, {
				operation: 'store',
				error: true,
				project: projectCheck.value,
				message: 'Memory content is required.'
			});
		}
		if (!projectCheck.ok) {
			return fail(400, {
				operation: 'store',
				error: true,
				project: projectCheck.value,
				message: projectCheck.message
			});
		}
		const project = projectCheck.value;
		await gateway('/v1/memories', {
			method: 'POST',
			body: JSON.stringify({
				content,
				category: target,
				kind: String(input.get('kind') ?? 'fact'),
				retention: String(input.get('retention') ?? 'normal'),
				importance: Number(input.get('importance') ?? 0.5),
				confidence: Number(input.get('confidence') ?? 0.8),
				source_agent: 'dashboard',
				...(project ? { metadata: { project } } : {})
			})
		});
		return { operation: 'store', project, message: 'Memory stored.' };
	},
	archive: async ({ request }) => changeLifecycle(request, 'archive'),
	forget: async ({ request }) => changeLifecycle(request, 'forget'),
	restore: async ({ request }) => changeLifecycle(request, 'restore')
};

async function changeLifecycle(request: Request, action: LifecycleAction) {
	const input = await request.formData();
	const category = String(input.get('category') ?? '');
	const id = String(input.get('id') ?? '');
	if (!categories.includes(category) || !MEMORY_ID_PATTERN.test(id)) {
		return fail(400, { operation: action, error: true, message: 'Invalid memory reference.' });
	}
	let response: LifecycleResponse | null = null;
	try {
		response = await gateway<LifecycleResponse>(
			`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(id)}/${action}`,
			{
				method: 'POST',
				body: JSON.stringify({
					reason: action === 'restore' ? 'Restored from dashboard' : `Marked ${action} from dashboard`,
					source_agent: 'dashboard'
				})
			}
		);
	} catch (cause) {
		if (isHttpError(cause)) {
			return fail(cause.status, {
				operation: action,
				error: true,
				message: cause.body.message || 'Lifecycle update failed.'
			});
		}
		return fail(502, {
			operation: action,
			error: true,
			message: 'Lifecycle update failed. Please try again in a moment.'
		});
	}
	return {
		operation: action,
		error: false,
		message: formatLifecycleMessage(action, response)
	};
}
