import { createHash, timingSafeEqual } from 'node:crypto';
import { env } from '$env/dynamic/private';
import type { Handle } from '@sveltejs/kit';

function digest(value: string) {
	return createHash('sha256').update(value).digest();
}

function applySecurityHeaders(response: Response, noStore: boolean): Response {
	response.headers.set('x-frame-options', 'DENY');
	response.headers.set('x-content-type-options', 'nosniff');
	response.headers.set('referrer-policy', 'no-referrer');
	if (noStore) {
		response.headers.set('cache-control', 'private, no-store');
	}
	return response;
}

export const handle: Handle = async ({ event, resolve }) => {
	const pathname = event.url.pathname;
	const reader = (event.route.id?.startsWith('/memories/') ?? false) || pathname.startsWith('/memories/');
	// /mail and /personal (including their __data.json payloads) are never proxy-trusted:
	// they require a configured dashboard password on every request.
	const protectedRoute =
		event.route.id === '/personal' ||
		pathname === '/personal' ||
		pathname.startsWith('/personal/') ||
		event.route.id === '/mail' ||
		pathname === '/mail' ||
		pathname.startsWith('/mail/');
	const settings = event.route.id === '/settings' || pathname === '/settings' || pathname.startsWith('/settings/');
	const access = event.route.id === '/access' || pathname === '/access' || pathname.startsWith('/access/');
	const api = (event.route.id?.startsWith('/api/') ?? false) || pathname.startsWith('/api/');
	const password = env.MEMORY_DASHBOARD_PASSWORD;
	if (password) {
		const expected = 'Basic ' + Buffer.from('memory:' + password).toString('base64');
		if (!timingSafeEqual(digest(event.request.headers.get('authorization') ?? ''), digest(expected))) {
			return applySecurityHeaders(
				new Response('Sign in to Memory Hub', {
					status: 401,
					headers: { 'WWW-Authenticate': 'Basic realm="Memory Hub", charset="UTF-8"' }
				}),
				true
			);
		}
	} else if (protectedRoute) {
		return applySecurityHeaders(
			new Response('This page requires dashboard authentication to be configured.', { status: 403 }),
			true
		);
	} else if (reader && env.MEMORY_READER_TRUST_PROXY !== 'true') {
		return applySecurityHeaders(
			new Response('Configure dashboard authentication to enable source links.', { status: 403 }),
			true
		);
	}
	const response = await resolve(event);
	return applySecurityHeaders(response, reader || protectedRoute || settings || access || api);
};
