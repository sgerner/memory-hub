import { env } from '$env/dynamic/private';
import { error, isHttpError } from '@sveltejs/kit';
import { gateway } from '$lib/server/gateway';
import { loadMemoryReader } from '$lib/server/memory-reader';
import type { PageServerLoad } from './$types';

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
