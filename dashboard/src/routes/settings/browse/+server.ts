import { json } from '@sveltejs/kit';

import { browseDirectory } from '$lib/server/filesystem-browser';
import { memoryIngestDir, memoryObsidianDir } from '$lib/server/memory-hub';
import type { RequestHandler } from './$types';

function parseOptionalNumber(raw: string | null): number | undefined {
	if (raw === null || raw.trim() === '') {
		return undefined;
	}
	return Number(raw);
}

export const GET: RequestHandler = async ({ url }) => {
	const root = url.searchParams.get('root');
	if (root !== 'documents' && root !== 'obsidian') {
		return json(
			{ error: 'Invalid root parameter. Expected "documents" or "obsidian".' },
			{ status: 400 }
		);
	}

	const path = url.searchParams.get('path') ?? '';
	const offset = parseOptionalNumber(url.searchParams.get('offset'));
	const limit = parseOptionalNumber(url.searchParams.get('limit'));
	const settingsUrl = new URL('/settings', url.origin);

	const browser = await browseDirectory({
		label: root === 'documents' ? 'Documents' : 'Obsidian',
		rootPath: root === 'documents' ? memoryIngestDir : memoryObsidianDir,
		currentPath: path,
		url: settingsUrl,
		queryKey: root === 'documents' ? 'docs_path' : 'obsidian_path',
		offset,
		limit
	});

	return json(browser);
};
