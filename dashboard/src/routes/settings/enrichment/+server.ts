import { json } from '@sveltejs/kit';

import { listModels, listProviders, loadCatalog, loadConnectionStatus } from '$lib/server/enrichment-provider';
import type { RequestHandler } from './$types';

export const GET: RequestHandler = async ({ url }) => {
	if (url.searchParams.has('status')) return json(await loadConnectionStatus());
	try {
		const catalog = await loadCatalog();
		const provider = url.searchParams.get('provider');
		return json(provider ? listModels(catalog, provider) : listProviders(catalog));
	} catch (error) {
		return json(
			{ message: error instanceof Error ? error.message : 'Could not load providers.' },
			{ status: 502 }
		);
	}
};
