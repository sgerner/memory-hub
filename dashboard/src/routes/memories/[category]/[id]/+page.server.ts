import { env } from '$env/dynamic/private';
import { error, fail, isHttpError } from '@sveltejs/kit';
import { gateway } from '$lib/server/gateway';
import { loadMemoryReader } from '$lib/server/memory-reader';
import type { Actions, PageServerLoad } from './$types';

const VALID_CATEGORIES = new Set(['agent', 'emails', 'obsidian', 'documents', 'code']);

export const load: PageServerLoad = async ({ params, url }) => {
	const get = async <T>(path: string): Promise<T> => gateway<T>(path);
	try {
		const originals = (env.MEMORY_ORIGINAL_CATEGORIES ?? '').split(',').includes(params.category);
		const reader = await loadMemoryReader(get, params.category, params.id, url.searchParams, originals);
		return { ...reader, originals };
	} catch (cause) {
		// Gateway errors (e.g. 404 for an unknown memory) keep their status.
		if (isHttpError(cause)) throw cause;
		throw error(502, 'This memory is temporarily unavailable. Please try again in a moment.');
	}
};

type LifecycleAction = 'archive' | 'forget' | 'restore';

async function changeLifecycle(
	params: { category: string; id: string },
	request: Request,
	action: LifecycleAction
) {
	const category = String(params.category ?? '').trim();
	const id = String(params.id ?? '').trim();
	if (!VALID_CATEGORIES.has(category) || !id) {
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
	try {
		await gateway(`/v1/memories/${encodeURIComponent(category)}/${encodeURIComponent(id)}/${action}`, {
			method: 'POST',
			body: JSON.stringify({
				reason: customReason || defaultReason,
				source_agent: 'dashboard'
			})
		});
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
					: 'Memory forgotten.'
	};
}

export const actions: Actions = {
	archive: async ({ params, request }) => changeLifecycle(params, request, 'archive'),
	forget: async ({ params, request }) => changeLifecycle(params, request, 'forget'),
	restore: async ({ params, request }) => changeLifecycle(params, request, 'restore')
};
