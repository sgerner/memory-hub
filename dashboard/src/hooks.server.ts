import { createHash, timingSafeEqual } from 'node:crypto';
import { env } from '$env/dynamic/private';
import type { Handle } from '@sveltejs/kit';

function digest(value: string) {
	return createHash('sha256').update(value).digest();
}

export const handle: Handle = async ({ event, resolve }) => {
	const reader = event.route.id?.startsWith('/memories/') ?? false;
	const pathname = event.url.pathname;
	// /mail (including its __data.json payloads) is never proxy-trusted:
	// it requires a configured dashboard password on every request.
	const protectedRoute = event.route.id === '/personal' || pathname.startsWith('/personal/') || event.route.id === '/mail' || pathname === '/mail' || pathname.startsWith('/mail/');
	const password = env.MEMORY_DASHBOARD_PASSWORD;
	if (password) {
		const expected = 'Basic ' + Buffer.from('memory:' + password).toString('base64');
		if (!timingSafeEqual(digest(event.request.headers.get('authorization') ?? ''), digest(expected))) {
			return new Response('Sign in to Memory Hub', {
				status: 401,
				headers: { 'WWW-Authenticate': 'Basic realm="Memory Hub", charset="UTF-8"', 'Cache-Control': 'no-store' }
			});
		}
	} else if (protectedRoute) {
		return new Response('This page requires dashboard authentication to be configured.', {
			status: 403,
			headers: { 'Cache-Control': 'no-store' }
		});
	} else if (reader && env.MEMORY_READER_TRUST_PROXY !== 'true') {
		return new Response('Configure dashboard authentication to enable source links.', { status: 403 });
	}
	const response = await resolve(event);
	if (protectedRoute) response.headers.set('x-frame-options', 'DENY');
	if (reader || protectedRoute) {
		response.headers.set('cache-control', 'private, no-store');
		response.headers.set('referrer-policy', 'no-referrer');
		response.headers.set('x-content-type-options', 'nosniff');
	}
	return response;
};
