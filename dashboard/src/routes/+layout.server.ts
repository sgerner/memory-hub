import { env } from '$env/dynamic/private';
import { MEMORY_CATEGORIES } from '$lib/categories';
import { loadObservability, type ObservabilityCard } from '$lib/server/observability';
import type { LayoutServerLoad } from './$types';

export const load: LayoutServerLoad = async ({ url }) => {
	let observability: ObservabilityCard[] = [];
	if (url.pathname === '/') {
		try {
			observability = await loadObservability();
		} catch {
			observability = [];
		}
	}
	return {
		mailEnabled: Boolean(env.MEMORY_DASHBOARD_PASSWORD && env.MEMORY_MAIL_ADMIN_TOKEN),
		observability,
		memoryCategories: [...MEMORY_CATEGORIES]
	};
};
