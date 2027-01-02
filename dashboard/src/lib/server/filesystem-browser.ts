import { readdir, realpath, stat } from 'node:fs/promises';
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path';

import { sanitizeRelativePath } from './memory-hub';

export const DEFAULT_BROWSE_LIMIT = 100;
export const MAX_BROWSE_LIMIT = 200;
export const DIRECTORY_CACHE_TTL_MS = 30_000;
export const DIRECTORY_CACHE_MAX_DIRS = 32;
export const DIRECTORY_CACHE_MAX_ENTRIES = 200_000;
export const DIRECTORY_CACHE_SORTED_WINDOW = 300;

const HEAP_SELECTION_THRESHOLD = 2_048;

const directoryNameCollator = new Intl.Collator();

export type NameComparator = (left: string, right: string) => number;

export type DirectoryStatFingerprint = {
	mtimeMs: number;
	ctimeMs: number;
	ino: number;
};

export type DirectoryPageResult = {
	names: readonly string[];
	totalCount: number;
};

type FullDirectoryCacheEntry = {
	mode: 'full';
	unsortedNames: readonly string[];
	sortedPrefix: string[];
	totalCount: number;
	entryWeight: number;
	fingerprint: DirectoryStatFingerprint;
	cachedAt: number;
};

type PrefixDirectoryCacheEntry = {
	mode: 'prefix';
	prefixNames: readonly string[];
	totalCount: number;
	entryWeight: number;
	fingerprint: DirectoryStatFingerprint;
	cachedAt: number;
};

type DirectoryCacheEntry = FullDirectoryCacheEntry | PrefixDirectoryCacheEntry;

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
	getPage(
		realTarget: string,
		fingerprint: DirectoryStatFingerprint,
		offset: number,
		limit: number
	): Promise<DirectoryPageResult>;
	clear(): void;
	getStats(): DirectoryCacheStats;
};

export type DirectoryCacheOptions = {
	maxDirs?: number;
	maxEntries?: number;
	ttlMs?: number;
	sortedWindowSize?: number;
	now?: () => number;
	readDirectoryNames?: (realTarget: string) => Promise<string[]>;
	compareNames?: NameComparator;
};

function fingerprintsMatch(left: DirectoryStatFingerprint, right: DirectoryStatFingerprint): boolean {
	return left.mtimeMs === right.mtimeMs && left.ctimeMs === right.ctimeMs && left.ino === right.ino;
}

function siftDownMax(heap: string[], index: number, length: number, compare: NameComparator): void {
	const item = heap[index];
	const half = length >> 1;
	while (index < half) {
		let child = (index << 1) + 1;
		const right = child + 1;
		if (right < length && compare(heap[right], heap[child]) > 0) {
			child = right;
		}
		if (compare(item, heap[child]) >= 0) {
			break;
		}
		heap[index] = heap[child];
		index = child;
	}
	heap[index] = item;
}

function siftDownMin(heap: string[], index: number, length: number, compare: NameComparator): void {
	const item = heap[index];
	const half = length >> 1;
	while (index < half) {
		let child = (index << 1) + 1;
		const right = child + 1;
		if (right < length && compare(heap[right], heap[child]) < 0) {
			child = right;
		}
		if (compare(item, heap[child]) <= 0) {
			break;
		}
		heap[index] = heap[child];
		index = child;
	}
	heap[index] = item;
}

function selectSmallestInRange(
	names: readonly string[],
	start: number,
	end: number,
	k: number,
	compare: NameComparator
): string[] {
	const rangeLength = end - start;
	if (k <= 0 || rangeLength <= 0) {
		return [];
	}
	if (k >= rangeLength) {
		return names.slice(start, end).sort(compare);
	}
	const heap = names.slice(start, start + k);
	for (let i = (k >> 1) - 1; i >= 0; i -= 1) {
		siftDownMax(heap, i, k, compare);
	}
	for (let i = start + k; i < end; i += 1) {
		const candidate = names[i];
		if (compare(candidate, heap[0]) < 0) {
			heap[0] = candidate;
			siftDownMax(heap, 0, k, compare);
		}
	}
	heap.sort(compare);
	return heap;
}

export function selectSortedPrefix(
	names: readonly string[],
	k: number,
	compare: NameComparator = directoryNameCollator.compare
): string[] {
	return selectSmallestInRange(names, 0, names.length, k, compare);
}

function selectSortedSuffix(
	names: readonly string[],
	k: number,
	compare: NameComparator = directoryNameCollator.compare
): string[] {
	const n = names.length;
	if (k <= 0 || n === 0) {
		return [];
	}
	if (k >= n) {
		return names.slice().sort(compare);
	}
	const heap = names.slice(0, k);
	for (let i = (k >> 1) - 1; i >= 0; i -= 1) {
		siftDownMin(heap, i, k, compare);
	}
	for (let i = k; i < n; i += 1) {
		const candidate = names[i];
		if (compare(candidate, heap[0]) > 0) {
			heap[0] = candidate;
			siftDownMin(heap, 0, k, compare);
		}
	}
	heap.sort(compare);
	return heap;
}

function extendSortedPrefix(
	names: readonly string[],
	existingPrefix: readonly string[],
	targetLength: number,
	compare: NameComparator = directoryNameCollator.compare
): string[] {
	const boundedTarget = Math.min(names.length, targetLength);
	if (boundedTarget <= existingPrefix.length) {
		return existingPrefix.slice();
	}
	if (existingPrefix.length === 0) {
		return selectSortedPrefix(names, boundedTarget, compare);
	}
	if (boundedTarget >= names.length) {
		return names.slice().sort(compare);
	}

	const delta = boundedTarget - existingPrefix.length;
	const pivot = existingPrefix[existingPrefix.length - 1];
	let pivotCountInPrefix = 1;
	for (let i = existingPrefix.length - 2; i >= 0; i -= 1) {
		if (compare(existingPrefix[i], pivot) === 0) {
			pivotCountInPrefix += 1;
		} else {
			break;
		}
	}

	const heap: string[] = [];
	let skippedPivots = 0;
	for (let i = 0; i < names.length; i += 1) {
		const candidate = names[i];
		const cmp = compare(candidate, pivot);
		if (cmp < 0) {
			continue;
		}
		if (cmp === 0 && skippedPivots < pivotCountInPrefix) {
			skippedPivots += 1;
			continue;
		}
		if (heap.length < delta) {
			heap.push(candidate);
			if (heap.length === delta) {
				for (let j = (delta >> 1) - 1; j >= 0; j -= 1) {
					siftDownMax(heap, j, delta, compare);
				}
			}
		} else if (compare(candidate, heap[0]) < 0) {
			heap[0] = candidate;
			siftDownMax(heap, 0, delta, compare);
		}
	}
	heap.sort(compare);
	return existingPrefix.concat(heap);
}

function quickselect(
	arr: string[],
	k: number,
	left: number,
	right: number,
	compare: NameComparator
): void {
	while (left < right) {
		const mid = left + ((right - left) >> 1);
		if (compare(arr[mid], arr[left]) < 0) {
			const tmp = arr[left];
			arr[left] = arr[mid];
			arr[mid] = tmp;
		}
		if (compare(arr[right], arr[left]) < 0) {
			const tmp = arr[left];
			arr[left] = arr[right];
			arr[right] = tmp;
		}
		if (compare(arr[right], arr[mid]) < 0) {
			const tmp = arr[mid];
			arr[mid] = arr[right];
			arr[right] = tmp;
		}
		const pivot = arr[mid];
		let lt = left;
		let i = left;
		let gt = right;
		while (i <= gt) {
			const cmp = compare(arr[i], pivot);
			if (cmp < 0) {
				const tmp = arr[lt];
				arr[lt] = arr[i];
				arr[i] = tmp;
				lt += 1;
				i += 1;
			} else if (cmp > 0) {
				const tmp = arr[i];
				arr[i] = arr[gt];
				arr[gt] = tmp;
				gt -= 1;
			} else {
				i += 1;
			}
		}
		if (k < lt) {
			right = lt - 1;
		} else if (k > gt) {
			left = gt + 1;
		} else {
			return;
		}
	}
}

export function selectSortedPage(
	names: readonly string[],
	offset: number,
	limit: number,
	compare: NameComparator = directoryNameCollator.compare
): string[] {
	const n = names.length;
	if (offset >= n || limit <= 0) {
		return [];
	}
	const end = Math.min(n, offset + limit);
	const count = end - offset;
	if (n <= 1) {
		return names.slice(offset, end);
	}
	if (end <= HEAP_SELECTION_THRESHOLD && end < n) {
		const prefix = selectSortedPrefix(names, end, compare);
		return offset === 0 ? prefix : prefix.slice(offset, end);
	}
	const suffixLength = n - offset;
	if (offset > 0 && suffixLength <= HEAP_SELECTION_THRESHOLD && suffixLength < n) {
		const suffix = selectSortedSuffix(names, suffixLength, compare);
		return count === suffixLength ? suffix : suffix.slice(0, count);
	}
	if (n <= HEAP_SELECTION_THRESHOLD) {
		return names.slice().sort(compare).slice(offset, end);
	}

	const work = names.slice();
	quickselect(work, offset, 0, n - 1, compare);
	if (count === 1) {
		return [work[offset]];
	}
	return selectSmallestInRange(work, offset, n, count, compare);
}

export async function readSubdirectoryNames(realTarget: string): Promise<string[]> {
	const entries = await readdir(realTarget, { withFileTypes: true });
	const names: string[] = [];
	for (let i = 0; i < entries.length; i += 1) {
		if (entries[i].isDirectory()) {
			names.push(entries[i].name);
		}
	}
	return names;
}

export async function readSortedSubdirectoryNames(realTarget: string): Promise<string[]> {
	const names = await readSubdirectoryNames(realTarget);
	return names.sort(directoryNameCollator.compare);
}

export function createDirectoryListingCache(options: DirectoryCacheOptions = {}): DirectoryListingCache {
	const maxDirs = options.maxDirs ?? DIRECTORY_CACHE_MAX_DIRS;
	const maxEntries = options.maxEntries ?? DIRECTORY_CACHE_MAX_ENTRIES;
	const ttlMs = options.ttlMs ?? DIRECTORY_CACHE_TTL_MS;
	const sortedWindowSize =
		typeof options.sortedWindowSize === 'number' &&
		Number.isFinite(options.sortedWindowSize) &&
		options.sortedWindowSize >= 1
			? Math.floor(options.sortedWindowSize)
			: DIRECTORY_CACHE_SORTED_WINDOW;
	const now = options.now ?? Date.now;
	const readDirectoryNames = options.readDirectoryNames ?? readSubdirectoryNames;
	const compareNames = options.compareNames ?? directoryNameCollator.compare;

	const entries = new Map<string, DirectoryCacheEntry>();
	const inFlight = new Map<string, InFlightScan>();
	let totalCachedEntries = 0;
	let generation = 0;

	function deleteEntry(key: string): void {
		const existing = entries.get(key);
		if (existing) {
			entries.delete(key);
			totalCachedEntries -= existing.entryWeight;
		}
	}

	function touchEntry(key: string, entry: DirectoryCacheEntry): void {
		entries.delete(key);
		entries.set(key, entry);
	}

	function setEntry(key: string, entry: DirectoryCacheEntry): void {
		deleteEntry(key);
		if (maxDirs <= 0 || maxEntries <= 0 || entry.entryWeight > maxEntries) {
			return;
		}
		while (entries.size >= maxDirs || totalCachedEntries + entry.entryWeight > maxEntries) {
			const oldestKey = entries.keys().next().value;
			if (oldestKey === undefined) {
				break;
			}
			deleteEntry(oldestKey);
		}
		entries.set(key, entry);
		totalCachedEntries += entry.entryWeight;
	}

	function getValidCachedEntry(
		realTarget: string,
		fingerprint: DirectoryStatFingerprint
	): DirectoryCacheEntry | undefined {
		const cached = entries.get(realTarget);
		if (!cached) {
			return undefined;
		}
		if (fingerprintsMatch(cached.fingerprint, fingerprint) && now() - cached.cachedAt < ttlMs) {
			touchEntry(realTarget, cached);
			return cached;
		}
		deleteEntry(realTarget);
		return undefined;
	}

	async function loadRawNames(
		realTarget: string,
		fingerprint: DirectoryStatFingerprint
	): Promise<readonly string[]> {
		const active = inFlight.get(realTarget);
		if (active && fingerprintsMatch(active.fingerprint, fingerprint)) {
			return active.promise;
		}

		let settled = false;
		const pending: InFlightScan = {
			fingerprint,
			promise: null as unknown as Promise<readonly string[]>
		};
		const promise = (async () => {
			try {
				return await readDirectoryNames(realTarget);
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
	}

	function sliceFromFullEntry(
		entry: FullDirectoryCacheEntry,
		offset: number,
		limit: number
	): DirectoryPageResult {
		const totalCount = entry.totalCount;
		if (offset >= totalCount || limit <= 0) {
			return { names: [], totalCount };
		}
		const requestedEnd = Math.min(totalCount, offset + limit);
		if (requestedEnd <= entry.sortedPrefix.length) {
			return {
				names: entry.sortedPrefix.slice(offset, requestedEnd),
				totalCount
			};
		}
		if (requestedEnd <= entry.sortedPrefix.length + sortedWindowSize) {
			const nextPrefixLength = Math.min(
				totalCount,
				Math.max(requestedEnd, entry.sortedPrefix.length + sortedWindowSize)
			);
			entry.sortedPrefix = extendSortedPrefix(
				entry.unsortedNames,
				entry.sortedPrefix,
				nextPrefixLength,
				compareNames
			);
			return {
				names: entry.sortedPrefix.slice(offset, requestedEnd),
				totalCount
			};
		}
		return {
			names: selectSortedPage(entry.unsortedNames, offset, limit, compareNames),
			totalCount
		};
	}

	return {
		async getOrLoad(realTarget: string, fingerprint: DirectoryStatFingerprint): Promise<readonly string[]> {
			const cached = getValidCachedEntry(realTarget, fingerprint);
			if (cached && cached.mode === 'full') {
				if (cached.sortedPrefix.length < cached.totalCount) {
					cached.sortedPrefix = cached.unsortedNames.slice().sort(compareNames);
				}
				return cached.sortedPrefix;
			}

			const scanGeneration = generation;
			const rawNames = await loadRawNames(realTarget, fingerprint);
			const sorted = rawNames.slice().sort(compareNames);
			if (generation === scanGeneration && rawNames.length <= maxEntries) {
				setEntry(realTarget, {
					mode: 'full',
					unsortedNames: rawNames,
					sortedPrefix: sorted,
					totalCount: rawNames.length,
					entryWeight: rawNames.length,
					fingerprint,
					cachedAt: now()
				});
			}
			return sorted;
		},

		async getPage(
			realTarget: string,
			fingerprint: DirectoryStatFingerprint,
			offset: number,
			limit: number
		): Promise<DirectoryPageResult> {
			const cached = getValidCachedEntry(realTarget, fingerprint);
			if (cached) {
				if (cached.mode === 'full') {
					return sliceFromFullEntry(cached, offset, limit);
				}
				if (offset >= cached.totalCount || limit <= 0) {
					return { names: [], totalCount: cached.totalCount };
				}
				const requestedEnd = Math.min(cached.totalCount, offset + limit);
				if (requestedEnd <= cached.prefixNames.length) {
					return {
						names: cached.prefixNames.slice(offset, requestedEnd),
						totalCount: cached.totalCount
					};
				}
			}

			const scanGeneration = generation;
			const rawNames = await loadRawNames(realTarget, fingerprint);

			// If another coalesced caller already populated a matching cache entry, reuse it.
			const coalesced = getValidCachedEntry(realTarget, fingerprint);
			if (coalesced) {
				if (coalesced.mode === 'full') {
					return sliceFromFullEntry(coalesced, offset, limit);
				}
				if (offset >= coalesced.totalCount || limit <= 0) {
					return { names: [], totalCount: coalesced.totalCount };
				}
				const requestedEnd = Math.min(coalesced.totalCount, offset + limit);
				if (requestedEnd <= coalesced.prefixNames.length) {
					return {
						names: coalesced.prefixNames.slice(offset, requestedEnd),
						totalCount: coalesced.totalCount
					};
				}
			}

			const totalCount = rawNames.length;
			if (totalCount <= maxEntries) {
				const entry: FullDirectoryCacheEntry = {
					mode: 'full',
					unsortedNames: rawNames,
					sortedPrefix: [],
					totalCount,
					entryWeight: totalCount,
					fingerprint,
					cachedAt: now()
				};
				const page = sliceFromFullEntry(entry, offset, limit);
				if (generation === scanGeneration) {
					setEntry(realTarget, entry);
				}
				return page;
			}

			if (offset >= totalCount || limit <= 0) {
				return { names: [], totalCount };
			}
			const requestedEnd = Math.min(totalCount, offset + limit);
			const maxAllowedWindow = Math.min(sortedWindowSize, maxEntries, totalCount);
			if (requestedEnd <= maxAllowedWindow && maxDirs > 0 && maxEntries > 0) {
				const prefixNames = selectSortedPrefix(rawNames, maxAllowedWindow, compareNames);
				if (generation === scanGeneration) {
					setEntry(realTarget, {
						mode: 'prefix',
						prefixNames,
						totalCount,
						entryWeight: prefixNames.length,
						fingerprint,
						cachedAt: now()
					});
				}
				return {
					names: prefixNames.slice(offset, requestedEnd),
					totalCount
				};
			}

			return {
				names: selectSortedPage(rawNames, offset, limit, compareNames),
				totalCount
			};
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

		const { names: pageNames, totalCount } = await cache.getPage(
			realTarget,
			{
				mtimeMs: targetStat.mtimeMs,
				ctimeMs: targetStat.ctimeMs,
				ino: targetStat.ino
			},
			safeOffset,
			safeLimit
		);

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
