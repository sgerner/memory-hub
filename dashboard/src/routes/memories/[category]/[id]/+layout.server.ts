import { env } from '$env/dynamic/private';
import { error, isHttpError } from '@sveltejs/kit';
import { gateway } from '$lib/server/gateway';
import { loadMemoryDocument } from '$lib/server/memory-reader';
import type { LayoutServerLoad } from './$types';

export const load: LayoutServerLoad = async ({ params, request }) => {
	const get = async <T>(path: string): Promise<T> => gateway<T>(path);
	try {
		const originals = (env.MEMORY_ORIGINAL_CATEGORIES ?? '').split(',').includes(params.category);
		const method = request?.method ?? 'GET';
		const isRead = method === 'GET' || method === 'HEAD';
		const document = await loadMemoryDocument(get, params.category, params.id, originals);
		if (isRead) {
			return { ...document, originals };
		}
		const [historyStream, attachmentsStream] = await Promise.all([
			document.historyStream,
			document.attachmentsStream
		]);
		return { ...document, historyStream, attachmentsStream, originals };
	} catch (cause) {
		// Gateway errors (e.g. 404 for an unknown memory) keep their status.
		if (isHttpError(cause)) throw cause;
		throw error(502, 'This memory is temporarily unavailable. Please try again in a moment.');
	}
};
