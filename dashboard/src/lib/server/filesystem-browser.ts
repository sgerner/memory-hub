import { readdir, realpath, stat } from 'node:fs/promises';
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path';

import { sanitizeRelativePath } from './memory-hub';

export const DEFAULT_BROWSE_LIMIT = 100;
export const MAX_BROWSE_LIMIT = 200;
export const DIRECTORY_CACHE_TTL_MS = 30_000;
export const DIRECTORY_CACHE_MAX_DIRS = 32;
export const DIRECTORY_CACHE_MAX_ENTRIES = 200_000;

const directoryNameCollator = new Intl.Collator();

export type DirectoryStatFingerprint = {
	mtimeMs: number;
	ctimeMs: number;
	ino: number;
};

type DirectoryCacheEntry = {
	names: readonly string[];
	fingerprint: DirectoryStatFingerprint;
	cachedAt: number;
};

type InFlightScan = {
	fingerprint: DirectoryStatFingerprint;
	promise: Promise<readonly string[]>;
};

export type DirectoryCacheStats = {
	dirCount: number;
	entryCount: number;
	keys: string[];
};

export type DirectoryListingCache = {
	getOrLoad(realTarget: string, fingerprint: DirectoryStatFingerprint): Promise<readonly string[]>;
	clear(): void;
	getStats(): DirectoryCacheStats;
};

export type DirectoryCacheOptions = {
	maxDirs?: number;
	maxEntries?: number;
	ttlMs?: number;
	now?: () => number;
	readDirectoryNames?: (realTarget: string) => Promise<string[]>;
};

function fingerprintsMatch(left: DirectoryStatFingerprint, right: DirectoryStatFingerprint): boolean {
	return left.mtimeMs === right.mtimeMs && left.ctimeMs === right.ctimeMs && left.ino === right.ino;
}

export async function readSortedSubdirectoryNames(realTarget: string): Promise<string[]> {
	const entries = await readdir(realTarget, { withFileTypes: true });
	return entries
		.filter((entry) => entry.isDirectory())
		.map((entry) => entry.name)
		.sort(directoryNameCollator.compare);
}

export function createDirectoryListingCache(options: DirectoryCacheOptions = {}): DirectoryListingCache {
	const maxDirs = options.maxDirs ?? DIRECTORY_CACHE_MAX_DIRS;
	const maxEntries = options.maxEntries ?? DIRECTORY_CACHE_MAX_ENTRIES;
	const ttlMs = options.ttlMs ?? DIRECTORY_CACHE_TTL_MS;
	const now = options.now ?? Date.now;
	const readDirectoryNames = options.readDirectoryNames ?? readSortedSubdirectoryNames;

	const entries = new Map<string, DirectoryCacheEntry>();
	const inFlight = new Map<string, InFlightScan>();
	let totalCachedEntries = 0;
	let generation = 0;

	function deleteEntry(key: string): void {
		const existing = entries.get(key);
		if (existing) {
			entries.delete(key);
			totalCachedEntries -= existing.names.length;
		}
	}

	function setEntry(
		key: string,
		names: readonly string[],
		fingerprint: DirectoryStatFingerprint,
		cachedAt: number
	): void {
		deleteEntry(key);
		if (maxDirs <= 0 || maxEntries <= 0 || names.length > maxEntries) {
			return;
		}
		while (entries.size >= maxDirs || totalCachedEntries + names.length > maxEntries) {
			const oldestKey = entries.keys().next().value;
			if (oldestKey === undefined) {
				break;
			}
			deleteEntry(oldestKey);
		}
		entries.set(key, { names, fingerprint, cachedAt });
		totalCachedEntries += names.length;
	}

	return {
		async getOrLoad(realTarget: string, fingerprint: DirectoryStatFingerprint): Promise<readonly string[]> {
			const currentTime = now();
			const cached = entries.get(realTarget);
			if (cached) {
				if (fingerprintsMatch(cached.fingerprint, fingerprint) && currentTime - cached.cachedAt < ttlMs) {
					entries.delete(realTarget);
					entries.set(realTarget, cached);
					return cached.names;
				}
				deleteEntry(realTarget);
			}

			const active = inFlight.get(realTarget);
			if (active && fingerprintsMatch(active.fingerprint, fingerprint)) {
				return active.promise;
			}

			const scanGeneration = generation;
			let settled = false;
			const pending: InFlightScan = {
				fingerprint,
				promise: null as unknown as Promise<readonly string[]>
			};
			const promise = (async () => {
				try {
					const names = await readDirectoryNames(realTarget);
					if (generation === scanGeneration) {
						setEntry(realTarget, names, fingerprint, now());
					}
					return names;
				} finally {
					settled = true;
					if (inFlight.get(realTarget) === pending) {
						inFlight.delete(realTarget);
					}
				}
			})();
			pending.promise = promise;
			if (!settled) {
				inFlight.set(realTarget, pending);
			}
			return promise;
		},

		clear(): void {
			generation += 1;
			entries.clear();
			inFlight.clear();
			totalCachedEntries = 0;
		},

		getStats(): DirectoryCacheStats {
			return {
				dirCount: entries.size,
				entryCount: totalCachedEntries,
				keys: Array.from(entries.keys())
			};
		}
	};
}

const defaultDirectoryCache = createDirectoryListingCache();

export function resetDirectoryBrowserCache(): void {
	defaultDirectoryCache.clear();
}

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
	cache?: DirectoryListingCache;
}): Promise<DirectoryBrowser> {
	const { label, rootPath, currentPath, url, queryKey, cache = defaultDirectoryCache } = options;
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

		const directoryNames = await cache.getOrLoad(realTarget, {
			mtimeMs: targetStat.mtimeMs,
			ctimeMs: targetStat.ctimeMs,
			ino: targetStat.ino
		});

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
