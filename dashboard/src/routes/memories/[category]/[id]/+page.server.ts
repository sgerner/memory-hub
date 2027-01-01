import { error, fail, isHttpError, redirect } from '@sveltejs/kit';
import {
	MAX_SUPERSEDE_CONTENT_CHARS,
	MAX_SUPERSEDE_REASON_CHARS,
	isValidMemoryKind,
	isValidRetentionTier
} from '$lib/memory-reader';
import { NO_WRITE_CATEGORY_MESSAGE, supersedeTargetCategory } from '$lib/categories';
import { gateway, isValidMemoryCategory, isValidMemoryId } from '$lib/server/gateway';
import { loadMemoryReaderControls } from '$lib/server/memory-reader';
import type { Actions, PageServerLoad } from './$types';

export const load: PageServerLoad = async ({ params, url, request, parent, isDataRequest }) => {
	const get = async <T>(path: string): Promise<T> => gateway<T>(path);
	try {
		const method = request?.method ?? 'GET';
		const isRead = method === 'GET' || method === 'HEAD';
		// On full HTML SSR (!isDataRequest), await parent() before starting streamed
		// control promises so a layout 404/502 propagates its HTTP status instead of
		// flushing a 200 streaming response. On client-side __data.json navigations,
		// resolve parent() lazily only when ?compare=previous needs the loaded memory
		// so query-only navigations never re-run +layout.server.ts.
		const parentMemory = isDataRequest ? async () => (await parent()).memory : (await parent()).memory;
		// Form posts cannot stream, so skip the optional related lookup rather than wait for it.
		const controls = await loadMemoryReaderControls(
			get,
			params.category,
			params.id,
			url.searchParams,
			{
				related: isRead,
				memory: parentMemory
			}
		);
		if (isRead) {
			return controls;
		}
		const threadStream = await controls.threadStream;
		return { ...controls, threadStream };
	} catch (cause) {
		// Gateway errors (e.g. 404 for an unknown memory) keep their status.
		if (isHttpError(cause)) throw cause;
		throw error(502, 'This memory is temporarily unavailable. Please try again in a moment.');
	}
};

type LifecycleAction = 'archive' | 'forget' | 'restore';

type DerivedSynthesisRef = {
	category?: string;
	id?: string | number;
};

type LifecycleResponse = {
	derived_syntheses?: DerivedSynthesisRef[];
	derived_syntheses_truncated?: boolean;
	derived_syntheses_lookup_unavailable?: boolean;
	warning?: string;
};

function formatForgetMessage(response: LifecycleResponse | null): string {
	const syntheses = Array.isArray(response?.derived_syntheses)
		? response.derived_syntheses.filter(
				(item): item is DerivedSynthesisRef =>
					Boolean(
						item &&
							typeof item === 'object' &&
							item.id !== undefined &&
							item.id !== null &&
							String(item.id).trim()
					)
			)
		: [];
	const warning = response?.warning?.trim();
	if (warning) {
		return `Memory forgotten. Warning: ${warning}`;
	}
	if (response?.derived_syntheses_lookup_unavailable) {
		return 'Memory forgotten. Warning: Derived synthesis lookup was unavailable; review related syntheses manually.';
	}
	if (syntheses.length === 0) {
		if (response?.derived_syntheses_truncated) {
			return 'Memory forgotten. Warning: Derived synthesis lookup was truncated; additional active derived syntheses may still reference this note.';
		}
		return 'Memory forgotten.';
	}
	const ids = syntheses.map((item) => {
		const synthId = String(item.id).trim();
		const synthCategory =
			typeof item.category === 'string' && item.category.trim() ? item.category.trim() : 'agent';
		return `${synthCategory}/${synthId}`;
	});
	const count = syntheses.length;
	const noun =
		count === 1
			? 'active derived synthesis still references'
			: 'active derived syntheses still reference';
	const suffix = response?.derived_syntheses_truncated ? ' (more may exist)' : '';
	return `Memory forgotten. Warning: ${count} ${noun} this note (${ids.join(', ')})${suffix}. Review or archive them if needed.`;
}

async function changeLifecycle(
	params: { category: string; id: string },
	request: Request,
	action: LifecycleAction
) {
	const category = String(params.category ?? '');
	const id = String(params.id ?? '');
	if (!isValidMemoryCategory(category) || !isValidMemoryId(id)) {
		return fail(400, { operation: action, error: true, message: 'Invalid memory reference.' });
	}
	const input = await request.formData();
	const customReason = String(input.get('reason') ?? '').trim().slice(0, 500);
	const defaultReason =
		action === 'restore'
			? 'Restored from dashboard'
			: action === 'archive'
				? 'Archived from dashboard'
				: 'Forgotten from dashboard';
	let response: LifecycleResponse | null = null;
	try {
		response = await gateway<LifecycleResponse>(
			`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(id)}/${action}`,
			{
				method: 'POST',
				body: JSON.stringify({
					reason: customReason || defaultReason,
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
		message:
			action === 'restore'
				? 'Memory restored.'
				: action === 'archive'
					? 'Memory archived.'
					: formatForgetMessage(response)
	};
}

type SupersedeResponse = {
	memory?: {
		category?: string;
		id?: string | number;
	};
};

async function supersedeMemory(params: { category: string; id: string }, request: Request) {
	const previousCategory = String(params.category ?? '');
	const previousId = String(params.id ?? '');
	const input = await request.formData();
	const rawContent = String(input.get('content') ?? '');
	const content = rawContent.trim();
	const rawKind = String(input.get('kind') ?? '').trim();
	const kind = rawKind || 'fact';
	const rawRetention = String(input.get('retention') ?? '').trim();
	const retention = rawRetention || 'normal';
	const rawReason = String(input.get('reason') ?? '');
	const reason = rawReason.trim();
	const draft = {
		operation: 'supersede' as const,
		error: true as const,
		content: rawContent,
		kind,
		retention,
		reason: rawReason
	};

	if (!isValidMemoryCategory(previousCategory) || !isValidMemoryId(previousId)) {
		return fail(400, { ...draft, message: 'Invalid memory reference.' });
	}
	const targetCategory = supersedeTargetCategory(previousCategory);
	if (!targetCategory) {
		return fail(400, { ...draft, message: NO_WRITE_CATEGORY_MESSAGE });
	}
	if (content.length < 1) {
		return fail(400, { ...draft, message: 'Replacement content is required.' });
	}
	if (content.length > MAX_SUPERSEDE_CONTENT_CHARS) {
		return fail(400, {
			...draft,
			message: `Replacement content must be ${MAX_SUPERSEDE_CONTENT_CHARS.toLocaleString('en-US')} characters or fewer.`
		});
	}
	if (!isValidMemoryKind(kind)) {
		return fail(400, { ...draft, message: 'Select a valid memory kind.' });
	}
	if (!isValidRetentionTier(retention)) {
		return fail(400, { ...draft, message: 'Select a valid retention tier.' });
	}
	if (reason.length > MAX_SUPERSEDE_REASON_CHARS) {
		return fail(400, {
			...draft,
			message: `Reason must be ${MAX_SUPERSEDE_REASON_CHARS} characters or fewer.`
		});
	}

	let result: SupersedeResponse;
	try {
		result = await gateway<SupersedeResponse>('/v1/memories/supersede', {
			method: 'POST',
			body: JSON.stringify({
				previous_category: previousCategory,
				previous_id: previousId,
				category: targetCategory,
				content,
				kind,
				retention,
				...(reason ? { reason } : {}),
				source_agent: 'dashboard',
				inherit_project_scope: true
			})
		});
	} catch (cause) {
		if (isHttpError(cause)) {
			return fail(cause.status, {
				...draft,
				message: cause.body.message || 'Could not supersede memory.'
			});
		}
		return fail(502, {
			...draft,
			message: 'Could not supersede memory. Please try again in a moment.'
		});
	}

	const newCategory = String(result.memory?.category ?? targetCategory);
	const newId = String(result.memory?.id ?? '');
	if (!isValidMemoryCategory(newCategory) || !isValidMemoryId(newId)) {
		return fail(502, {
			...draft,
			message: 'Replacement created, but the returned memory reference was invalid.'
		});
	}

	redirect(303, `/memories/${encodeURIComponent(newCategory)}/${encodeURIComponent(newId)}`);
}

export const actions: Actions = {
	archive: async ({ params, request }) => changeLifecycle(params, request, 'archive'),
	forget: async ({ params, request }) => changeLifecycle(params, request, 'forget'),
	restore: async ({ params, request }) => changeLifecycle(params, request, 'restore'),
	supersede: async ({ params, request }) => supersedeMemory(params, request)
};
