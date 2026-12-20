import { json } from '@sveltejs/kit';
import { gateway } from '$lib/server/gateway';
import type { RequestHandler } from './$types';

export type QueueStatus = {
	totals: {
		embedding_pending: number;
		enrichment_pending: number;
	};
	categories: Record<string, { embedding_pending: number; enrichment_pending: number }>;
	generated_at: string;
};

export const GET: RequestHandler = async () => {
	try {
		const status = await gateway<QueueStatus>('/v1/queue-status');
		return json(status, {
			headers: {
				'cache-control': 'private, no-store'
			}
		});
	} catch {
		return json(
			{ error: 'Queue status is temporarily unavailable.' },
			{
				status: 503,
				headers: {
					'cache-control': 'private, no-store'
				}
			}
		);
	}
};
