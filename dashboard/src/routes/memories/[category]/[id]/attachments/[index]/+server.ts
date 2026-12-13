import type { RequestHandler } from './$types';
import { download } from '$lib/server/gateway';

export const GET: RequestHandler = ({ params }) => download(params.category, params.id, params.index);
