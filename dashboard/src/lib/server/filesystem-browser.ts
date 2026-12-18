import { readdir, realpath, stat } from 'node:fs/promises';
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path';

import { sanitizeRelativePath } from './memory-hub';

export const DEFAULT_BROWSE_LIMIT = 100;
export const MAX_BROWSE_LIMIT = 200;

export type BrowserEntry = {
	name: string;
	path: string;
	href: string;
};

export type BrowserBreadcrumb = {
	label: string;
	path: string;
	href: string;
};

export type DirectoryBrowser = {
	label: string;
	rootPath: string;
	currentPath: string;
	currentLabel: string;
	rootHref: string;
	parentHref: string;
	breadcrumbs: BrowserBreadcrumb[];
	entries: BrowserEntry[];
	totalCount: number;
	offset: number;
	limit: number;
	hasMore: boolean;
	loaded: boolean;
	error: string | null;
};

function normalizeLimit(limit?: number): number {
	if (typeof limit !== 'number' || !Number.isFinite(limit)) {
		return DEFAULT_BROWSE_LIMIT;
	}
	const floored = Math.floor(limit);
	if (floored < 1) {
		return 1;
	}
	if (floored > MAX_BROWSE_LIMIT) {
		return MAX_BROWSE_LIMIT;
	}
	return floored;
}

function normalizeOffset(offset?: number): number {
	if (typeof offset !== 'number' || !Number.isFinite(offset)) {
		return 0;
	}
	return Math.max(0, Math.floor(offset));
}

function buildHref(url: URL, key: string, value: string): string {
	const next = new URLSearchParams(url.searchParams);
	if (value) {
		next.set(key, value);
	} else {
		next.delete(key);
	}
	const query = next.toString();
	return `${url.pathname}${query ? `?${query}` : ''}`;
}

function currentPathLabel(path: string): string {
	return path ? path : 'root';
}

export function createUnloadedDirectoryBrowser(options: {
	label: string;
	rootPath: string;
	currentPath: string;
	url: URL;
	queryKey: string;
	limit?: number;
}): DirectoryBrowser {
	const { label, rootPath, currentPath, url, queryKey, limit } = options;
	const safeLimit = normalizeLimit(limit);
	let browsingPath = '';
	if (currentPath) {
		try {
			const normalized = sanitizeRelativePath(currentPath);
			browsingPath = normalized === '.' ? '' : normalized;
		} catch {
			browsingPath = '';
		}
	}
	const rootHref = buildHref(url, queryKey, '');

	return {
		label,
		rootPath,
		currentPath: browsingPath,
		currentLabel: currentPathLabel(browsingPath),
		rootHref,
		parentHref: rootHref,
		breadcrumbs: [{ label: 'root', path: '', href: rootHref }],
		entries: [],
		totalCount: 0,
		offset: 0,
		limit: safeLimit,
		hasMore: false,
		loaded: false,
		error: null
	};
}

export async function browseDirectory(options: {
	label: string;
	rootPath: string;
	currentPath: string;
	url: URL;
	queryKey: string;
	offset?: number;
	limit?: number;
}): Promise<DirectoryBrowser> {
	const { label, rootPath, currentPath, url, queryKey } = options;
	const safeOffset = normalizeOffset(options.offset);
	const safeLimit = normalizeLimit(options.limit);
	let browsingPath = '';

	try {
		const normalizedCurrentPath = currentPath ? sanitizeRelativePath(currentPath) : '';
		browsingPath = normalizedCurrentPath === '.' ? '' : normalizedCurrentPath;
		const rootAbsolute = resolve(rootPath);
		const targetPath = browsingPath ? resolve(rootAbsolute, browsingPath) : rootAbsolute;

		const lexicalRelative = relative(rootAbsolute, targetPath);
		if (lexicalRelative === '..' || lexicalRelative.startsWith(`..${sep}`) || isAbsolute(lexicalRelative)) {
			throw new Error('Path must stay inside the mounted source root.');
		}

		const [realRoot, realTarget] = await Promise.all([realpath(rootAbsolute), realpath(targetPath)]);
		const targetRelative = relative(realRoot, realTarget);
		if (targetRelative === '..' || targetRelative.startsWith(`..${sep}`) || isAbsolute(targetRelative)) {
			throw new Error('Path must stay inside the mounted source root.');
		}

		const targetStat = await stat(realTarget);
		if (!targetStat.isDirectory()) {
			throw new Error('Selected path is not a directory.');
		}

		const directoryNames = (await readdir(realTarget, { withFileTypes: true }))
			.filter((entry) => entry.isDirectory())
			.map((entry) => entry.name)
			.sort((left, right) => left.localeCompare(right));

		const totalCount = directoryNames.length;
		const pageNames = directoryNames.slice(safeOffset, safeOffset + safeLimit);
		const entries: BrowserEntry[] = pageNames.map((name) => {
			const childPath = browsingPath ? `${browsingPath}/${name}` : name;
			return {
				name,
				path: childPath,
				href: buildHref(url, queryKey, childPath)
			};
		});
		const hasMore = safeOffset + entries.length < totalCount;

		const rootHref = buildHref(url, queryKey, '');
		const breadcrumbs: BrowserBreadcrumb[] = [{ label: 'root', path: '', href: rootHref }];
		if (browsingPath) {
			const parts = browsingPath.split('/').filter(Boolean);
			let accumulated = '';
			for (const part of parts) {
				accumulated = accumulated ? `${accumulated}/${part}` : part;
				breadcrumbs.push({ label: part, path: accumulated, href: buildHref(url, queryKey, accumulated) });
			}
		}

		const parentPath = browsingPath ? dirname(browsingPath) : '';
		const parentHref = buildHref(url, queryKey, parentPath === '.' ? '' : parentPath);

		return {
			label,
			rootPath,
			currentPath: browsingPath,
			currentLabel: currentPathLabel(browsingPath),
			rootHref,
			parentHref,
			breadcrumbs,
			entries,
			totalCount,
			offset: safeOffset,
			limit: safeLimit,
			hasMore,
			loaded: true,
			error: null
		};
	} catch (error) {
		const message = error instanceof Error ? error.message : `Could not browse ${label.toLowerCase()}.`;
		const rootHref = buildHref(url, queryKey, '');
		return {
			label,
			rootPath,
			currentPath: browsingPath,
			currentLabel: currentPathLabel(browsingPath),
			rootHref,
			parentHref: rootHref,
			breadcrumbs: [{ label: 'root', path: '', href: rootHref }],
			entries: [],
			totalCount: 0,
			offset: safeOffset,
			limit: safeLimit,
			hasMore: false,
			loaded: true,
			error: message
		};
	}
}
