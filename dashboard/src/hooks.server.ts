import { createHash, timingSafeEqual } from 'node:crypto';
import { env } from '$env/dynamic/private';
import type { Handle } from '@sveltejs/kit';

function digest(value: string) {
	return createHash('sha256').update(value).digest();
}

export const handle: Handle = async ({ event, resolve }) => {
	const reader = event.route.id?.startsWith('/memories/') ?? false;
	const password = env.MEMORY_DASHBOARD_PASSWORD;
	if (password) {
		const expected = 'Basic ' + Buffer.from('memory:' + password).toString('base64');
		if (!timingSafeEqual(digest(event.request.headers.get('authorization') ?? ''), digest(expected))) {
			return new Response('Sign in to Memory Hub', {
				status: 401,
				headers: { 'WWW-Authenticate': 'Basic realm="Memory Hub", charset="UTF-8"', 'Cache-Control': 'no-store' }
			});
		}
	} else if (reader && env.MEMORY_READER_TRUST_PROXY !== 'true') {
		return new Response('Configure dashboard authentication to enable source links.', { status: 403 });
	}
	const response = await resolve(event);
	if (reader) {
		response.headers.set('cache-control', 'private, no-store');
		response.headers.set('referrer-policy', 'no-referrer');
		response.headers.set('x-content-type-options', 'nosniff');
	}
	return response;
};
