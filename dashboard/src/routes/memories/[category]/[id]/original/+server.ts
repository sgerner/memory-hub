import type { RequestHandler } from './$types';
import { download } from '$lib/server/gateway';

export const GET: RequestHandler = async ({ params, url }) => {
	const response = await download(params.category, params.id);
	const disposition = response.headers.get('content-disposition') ?? '';
	if (params.category === 'documents' && url.searchParams.get('preview') === 'pdf' && /[.]pdf$/i.test(disposition)) {
		response.headers.set('Content-Type', 'application/pdf');
		response.headers.set('Content-Disposition', 'inline');
		response.headers.set('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'");
	}
	return response;
};
