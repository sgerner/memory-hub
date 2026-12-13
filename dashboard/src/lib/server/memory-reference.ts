import { error } from '@sveltejs/kit';

export const MEMORY_CATEGORIES = ['agent', 'emails', 'obsidian', 'documents', 'code'] as const;
export type MemoryCategory = (typeof MEMORY_CATEGORIES)[number];

export const MEMORY_ID_PATTERN = /^[a-zA-Z0-9_-]{1,128}$/;

export function isValidMemoryCategory(category: string): category is MemoryCategory {
	return (MEMORY_CATEGORIES as readonly string[]).includes(category);
}

export function isValidMemoryId(id: string): boolean {
	return MEMORY_ID_PATTERN.test(id);
}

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
