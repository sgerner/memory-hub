import { error } from '@sveltejs/kit';

import { isValidMemoryCategory, isValidMemoryId, type MemoryCategory } from '../memory-reader.ts';
export { MEMORY_CATEGORIES, MEMORY_ID_PATTERN, isValidMemoryCategory, isValidMemoryId, type MemoryCategory } from '../memory-reader.ts';

export function validateMemoryReference(
	category: string,
	id: string,
	status: 400 | 404 = 400
): { category: MemoryCategory; id: string } {
	if (!isValidMemoryCategory(category) || !isValidMemoryId(id)) {
		throw error(status, 'Invalid memory reference.');
	}
	return { category, id };
}

export function assertSafeGatewayPath(path: string): void {
	if (!path.startsWith('/') || path.startsWith('//')) {
		throw error(400, 'Invalid gateway path.');
	}
	const pathname = path.split(/[?#]/, 1)[0];
	if (pathname.includes('\\')) {
		throw error(400, 'Invalid gateway path.');
	}
	for (const segment of pathname.split('/')) {
		if (segment === '.' || segment === '..') {
			throw error(400, 'Invalid gateway path.');
		}
		let decoded: string;
		try {
			decoded = decodeURIComponent(segment);
		} catch {
			throw error(400, 'Invalid gateway path.');
		}
		if (decoded === '.' || decoded === '..' || decoded.includes('/') || decoded.includes('\\')) {
			throw error(400, 'Invalid gateway path.');
		}
	}
}
