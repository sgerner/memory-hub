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

function matchesRoutePrefix(routeId: string | null, pathname: string, prefix: string): boolean {
	return (
		routeId === prefix ||
		(routeId?.startsWith(`${prefix}/`) ?? false) ||
		pathname === prefix ||
		pathname.startsWith(`${prefix}/`)
	);
}

export const handle: Handle = async ({ event, resolve }) => {
	const pathname = event.url.pathname;
	const routeId = event.route.id;
	const reader = (routeId?.startsWith('/memories/') ?? false) || pathname.startsWith('/memories/');
	// /access, /settings, /mail, and /personal (including subroutes, __data.json payloads,
	// and form actions) are never proxy-trusted: they always require MEMORY_DASHBOARD_PASSWORD.
	const settings = matchesRoutePrefix(routeId, pathname, '/settings');
	const access = matchesRoutePrefix(routeId, pathname, '/access');
	const mail = matchesRoutePrefix(routeId, pathname, '/mail');
	const personal = matchesRoutePrefix(routeId, pathname, '/personal');
	const passwordRequired = settings || access || mail || personal;
	const api = (routeId?.startsWith('/api/') ?? false) || pathname.startsWith('/api/');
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
	} else if (passwordRequired) {
		return applySecurityHeaders(
			new Response('Configure MEMORY_DASHBOARD_PASSWORD to access this page.', { status: 403 }),
			true
		);
	} else if (env.MEMORY_READER_TRUST_PROXY !== 'true') {
		return applySecurityHeaders(
			new Response(
				'Configure MEMORY_DASHBOARD_PASSWORD to access Memory Hub (or set MEMORY_READER_TRUST_PROXY=true behind an authenticating proxy for overview and reader routes).',
				{ status: 403 }
			),
			true
		);
	}
	const response = await resolve(event);
	return applySecurityHeaders(response, reader || passwordRequired || api);
};
