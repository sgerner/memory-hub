import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises';
import { registerHooks } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, beforeEach, describe, it } from 'node:test';

registerHooks({
	resolve(specifier, context, nextResolve) {
		if (specifier === '$env/dynamic/private') {
			return {
				url: 'data:text/javascript,export const env = process.env;',
				shortCircuit: true
			};
		}
		if (specifier.startsWith('.') && !specifier.endsWith('.ts') && !specifier.endsWith('.js')) {
			return nextResolve(`${specifier}.ts`, context);
		}
		return nextResolve(specifier, context);
	}
});

const {
	browseDirectory,
	createDirectoryListingCache,
	createUnloadedDirectoryBrowser,
	DEFAULT_BROWSE_LIMIT,
	MAX_BROWSE_LIMIT,
	readSortedSubdirectoryNames,
	readSubdirectoryNames,
	resetDirectoryBrowserCache,
	selectSortedPage,
	selectSortedPrefix
} = await import('./filesystem-browser');

describe('browseDirectory', () => {
	let tempRoot: string;
	let ingestDir: string;
	let outsideDir: string;
	let symlinkedRoot: string;

	const baseUrl = new URL('http://127.0.0.1:4173/settings');

	before(async () => {
		tempRoot = await mkdtemp(join(tmpdir(), 'memory-hub-browser-test-'));
		ingestDir = join(tempRoot, 'ingest');
		outsideDir = join(tempRoot, 'outside');
		symlinkedRoot = join(tempRoot, 'ingest-root-link');

		await mkdir(join(ingestDir, 'docs', 'nested'), { recursive: true });
		await mkdir(join(ingestDir, 'notes'), { recursive: true });
		await writeFile(join(ingestDir, 'readme.txt'), 'hello', 'utf-8');
		await mkdir(join(outsideDir, 'canary_outside_subdir'), { recursive: true });

		// Symlink pointing inside the mounted root
		await symlink(join(ingestDir, 'docs'), join(ingestDir, 'inside_link'));
		// Symlink pointing outside the mounted root
		await symlink(outsideDir, join(ingestDir, 'outside_link'));
		// Broken symlink
		await symlink(join(tempRoot, 'does-not-exist'), join(ingestDir, 'broken_link'));
		// Symlinked root itself
		await symlink(ingestDir, symlinkedRoot);
	});

	beforeEach(() => {
		resetDirectoryBrowserCache();
	});

	after(async () => {
		resetDirectoryBrowserCache();
		await rm(tempRoot, { recursive: true, force: true });
	});

	it('lists subdirectories in the root and valid nested subdirectories', async () => {
		const rootResult = await browseDirectory({
			label: 'Documents',
			rootPath: ingestDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(rootResult.error, null);
		assert.equal(rootResult.currentPath, '');
		assert.deepEqual(
			rootResult.entries.map((entry) => entry.name),
			['docs', 'notes']
		);

		const nestedResult = await browseDirectory({
			label: 'Documents',
			rootPath: ingestDir,
			currentPath: 'docs',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(nestedResult.error, null);
		assert.equal(nestedResult.currentPath, 'docs');
		assert.deepEqual(
			nestedResult.entries.map((entry) => entry.name),
			['nested']
		);
	});

	it('allows browsing a symlink whose canonical target stays inside the root', async () => {
		const result = await browseDirectory({
			label: 'Documents',
			rootPath: ingestDir,
			currentPath: 'inside_link',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(result.error, null);
		assert.equal(result.currentPath, 'inside_link');
		assert.deepEqual(
			result.entries.map((entry) => entry.name),
			['nested']
		);
	});

	it('allows browsing when rootPath itself is a symlink', async () => {
		const result = await browseDirectory({
			label: 'Documents',
			rootPath: symlinkedRoot,
			currentPath: 'docs',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(result.error, null);
		assert.equal(result.currentPath, 'docs');
		assert.deepEqual(
			result.entries.map((entry) => entry.name),
			['nested']
		);
	});

	it('rejects a symlink pointing outside the mounted root', async () => {
		const result = await browseDirectory({
			label: 'Documents',
			rootPath: ingestDir,
			currentPath: 'outside_link',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(result.error, 'Path must stay inside the mounted source root.');
		assert.deepEqual(result.entries, []);
	});

	it('rejects nested paths traversed through an escaping symlink', async () => {
		const result = await browseDirectory({
			label: 'Documents',
			rootPath: ingestDir,
			currentPath: 'outside_link/canary_outside_subdir',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(result.error, 'Path must stay inside the mounted source root.');
		assert.deepEqual(result.entries, []);
	});

	it('handles broken symlinks cleanly without throwing', async () => {
		const result = await browseDirectory({
			label: 'Documents',
			rootPath: ingestDir,
			currentPath: 'broken_link',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.ok(result.error, 'expected an error message for broken symlink');
		assert.deepEqual(result.entries, []);
	});

	it('handles missing rootPath cleanly without throwing', async () => {
		const result = await browseDirectory({
			label: 'Documents',
			rootPath: join(tempRoot, 'missing-root'),
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.ok(result.error, 'expected an error message for missing rootPath');
		assert.deepEqual(result.entries, []);
	});

	it('handles invalid paths like .. and traversal segments without throwing', async () => {
		for (const invalidPath of ['..', '../outside', 'docs/../../outside', 'bad path with spaces']) {
			const result = await browseDirectory({
				label: 'Documents',
				rootPath: ingestDir,
				currentPath: invalidPath,
				url: baseUrl,
				queryKey: 'docs_path'
			});
			assert.equal(result.currentPath, '');
			assert.equal(result.currentLabel, 'root');
			assert.ok(result.error, `expected an error message for invalid path "${invalidPath}"`);
			assert.deepEqual(result.entries, []);
		}
	});

	it('rejects non-directory file targets cleanly', async () => {
		const result = await browseDirectory({
			label: 'Documents',
			rootPath: ingestDir,
			currentPath: 'readme.txt',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(result.error, 'Selected path is not a directory.');
		assert.deepEqual(result.entries, []);
		assert.equal(result.loaded, true);
		assert.equal(result.totalCount, 0);
		assert.equal(result.hasMore, false);
	});

	it('paginates large directories with default limit 100, clamps limit to 200, and sets totalCount/hasMore', async () => {
		const largeDir = join(tempRoot, 'large-ingest');
		await mkdir(largeDir, { recursive: true });
		const creates: Promise<unknown>[] = [];
		for (let i = 0; i < 235; i += 1) {
			creates.push(mkdir(join(largeDir, `dir-${String(i).padStart(4, '0')}`)));
		}
		await Promise.all(creates);

		// Default limit is 100
		const page1 = await browseDirectory({
			label: 'Documents',
			rootPath: largeDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(page1.error, null);
		assert.equal(page1.loaded, true);
		assert.equal(page1.totalCount, 235);
		assert.equal(page1.offset, 0);
		assert.equal(page1.limit, DEFAULT_BROWSE_LIMIT);
		assert.equal(page1.entries.length, 100);
		assert.equal(page1.hasMore, true);
		assert.equal(page1.entries[0].name, 'dir-0000');
		assert.equal(page1.entries[99].name, 'dir-0099');

		// Second page with custom offset & limit
		const page2 = await browseDirectory({
			label: 'Documents',
			rootPath: largeDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 100,
			limit: 100
		});
		assert.equal(page2.entries.length, 100);
		assert.equal(page2.offset, 100);
		assert.equal(page2.hasMore, true);
		assert.equal(page2.entries[0].name, 'dir-0100');

		// Last page
		const page3 = await browseDirectory({
			label: 'Documents',
			rootPath: largeDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 200,
			limit: 100
		});
		assert.equal(page3.entries.length, 35);
		assert.equal(page3.hasMore, false);
		assert.equal(page3.entries[34].name, 'dir-0234');

		// Limit above MAX_BROWSE_LIMIT (200) is clamped to 200; negative offset clamped to 0
		const clamped = await browseDirectory({
			label: 'Documents',
			rootPath: largeDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: -10,
			limit: 500
		});
		assert.equal(clamped.offset, 0);
		assert.equal(clamped.limit, MAX_BROWSE_LIMIT);
		assert.equal(clamped.entries.length, 200);
		assert.equal(clamped.hasMore, true);

		// Out-of-range offset returns empty slice with hasMore: false
		const beyond = await browseDirectory({
			label: 'Documents',
			rootPath: largeDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 500,
			limit: 50
		});
		assert.deepEqual(beyond.entries, []);
		assert.equal(beyond.totalCount, 235);
		assert.equal(beyond.hasMore, false);
	});

	it('creates lightweight unloaded browser metadata without scanning the filesystem', () => {
		const missingRoot = join(tempRoot, 'never-scanned-missing-root');
		const browser = createUnloadedDirectoryBrowser({
			label: 'Documents',
			rootPath: missingRoot,
			currentPath: 'docs',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(browser.loaded, false);
		assert.equal(browser.error, null);
		assert.equal(browser.label, 'Documents');
		assert.equal(browser.rootPath, missingRoot);
		assert.equal(browser.currentPath, 'docs');
		assert.equal(browser.currentLabel, 'docs');
		assert.deepEqual(browser.entries, []);
		assert.equal(browser.totalCount, 0);
		assert.equal(browser.offset, 0);
		assert.equal(browser.limit, DEFAULT_BROWSE_LIMIT);
		assert.equal(browser.hasMore, false);

		// Invalid currentPath falls back cleanly to root
		const invalid = createUnloadedDirectoryBrowser({
			label: 'Obsidian',
			rootPath: missingRoot,
			currentPath: '../escape',
			url: baseUrl,
			queryKey: 'obsidian_path'
		});
		assert.equal(invalid.currentPath, '');
		assert.equal(invalid.currentLabel, 'root');
		assert.equal(invalid.loaded, false);
	});

	it('reuses cached directory listing across multiple pages without calling readdir again', async () => {
		const pagedDir = join(tempRoot, 'cached-paged');
		await mkdir(pagedDir, { recursive: true });
		await Promise.all(
			Array.from({ length: 12 }, (_, index) =>
				mkdir(join(pagedDir, `item-${String(index).padStart(2, '0')}`))
			)
		);

		let scanCalls = 0;
		const cache = createDirectoryListingCache({
			readDirectoryNames: async (realTarget) => {
				scanCalls += 1;
				return readSortedSubdirectoryNames(realTarget);
			}
		});

		const page1 = await browseDirectory({
			label: 'Documents',
			rootPath: pagedDir,
			currentPath: '',
			url: new URL('http://127.0.0.1:4173/settings?tab=files'),
			queryKey: 'docs_path',
			offset: 0,
			limit: 5,
			cache
		});
		const page2 = await browseDirectory({
			label: 'Documents',
			rootPath: pagedDir,
			currentPath: '',
			url: new URL('http://127.0.0.1:4173/settings?tab=other'),
			queryKey: 'docs_path',
			offset: 5,
			limit: 5,
			cache
		});
		const page3 = await browseDirectory({
			label: 'Documents',
			rootPath: pagedDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'obsidian_path',
			offset: 10,
			limit: 5,
			cache
		});

		assert.equal(scanCalls, 1, 'expected only one readdir scan across all pages of unchanged directory');
		assert.equal(page1.totalCount, 12);
		assert.equal(page1.hasMore, true);
		assert.deepEqual(
			page1.entries.map((e) => e.name),
			['item-00', 'item-01', 'item-02', 'item-03', 'item-04']
		);
		assert.equal(page1.entries[0].href, '/settings?tab=files&docs_path=item-00');

		assert.equal(page2.totalCount, 12);
		assert.equal(page2.hasMore, true);
		assert.deepEqual(
			page2.entries.map((e) => e.name),
			['item-05', 'item-06', 'item-07', 'item-08', 'item-09']
		);
		assert.equal(page2.entries[0].href, '/settings?tab=other&docs_path=item-05');

		assert.equal(page3.totalCount, 12);
		assert.equal(page3.hasMore, false);
		assert.deepEqual(
			page3.entries.map((e) => e.name),
			['item-10', 'item-11']
		);
		assert.equal(page3.entries[0].href, '/settings?obsidian_path=item-10');
	});

	it('invalidates cached listing when subdirectories are added or removed on disk', async () => {
		const mutableDir = join(tempRoot, 'mutable-dir');
		await mkdir(join(mutableDir, 'alpha'), { recursive: true });
		await mkdir(join(mutableDir, 'gamma'), { recursive: true });

		const initial = await browseDirectory({
			label: 'Documents',
			rootPath: mutableDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(initial.totalCount, 2);
		assert.deepEqual(
			initial.entries.map((e) => e.name),
			['alpha', 'gamma']
		);

		// Add a subdirectory
		await new Promise((resolve) => setTimeout(resolve, 15));
		await mkdir(join(mutableDir, 'beta'));

		const afterAdd = await browseDirectory({
			label: 'Documents',
			rootPath: mutableDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(afterAdd.totalCount, 3);
		assert.deepEqual(
			afterAdd.entries.map((e) => e.name),
			['alpha', 'beta', 'gamma']
		);

		// Remove a subdirectory
		await new Promise((resolve) => setTimeout(resolve, 15));
		await rm(join(mutableDir, 'alpha'), { recursive: true, force: true });

		const afterRemove = await browseDirectory({
			label: 'Documents',
			rootPath: mutableDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path'
		});
		assert.equal(afterRemove.totalCount, 2);
		assert.deepEqual(
			afterRemove.entries.map((e) => e.name),
			['beta', 'gamma']
		);
	});

	it('matches left.localeCompare(right) sort order across mixed-case and numeric folder names', async () => {
		const sortDir = join(tempRoot, 'sort-parity');
		const folderNames = [
			'Zebra',
			'alpha',
			'Alpha',
			'beta-2',
			'beta-10',
			'beta-1',
			'01_intro',
			'10_summary',
			'2_details',
			'_archive',
			'notes',
			'Notes'
		];
		await mkdir(sortDir, { recursive: true });
		await Promise.all(folderNames.map((name) => mkdir(join(sortDir, name))));

		const result = await browseDirectory({
			label: 'Documents',
			rootPath: sortDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path'
		});

		const expected = [...folderNames].sort((left, right) => left.localeCompare(right));
		assert.deepEqual(
			result.entries.map((e) => e.name),
			expected
		);
	});

	it('enforces LRU eviction on directory count and total entry count, and skips oversized directories', async () => {
		const dirA = join(tempRoot, 'lru-a');
		const dirB = join(tempRoot, 'lru-b');
		const dirC = join(tempRoot, 'lru-c');
		const dirBig = join(tempRoot, 'lru-big');

		await Promise.all([
			mkdir(join(dirA, 'a1'), { recursive: true }),
			mkdir(join(dirA, 'a2'), { recursive: true }),
			mkdir(join(dirB, 'b1'), { recursive: true }),
			mkdir(join(dirB, 'b2'), { recursive: true }),
			mkdir(join(dirC, 'c1'), { recursive: true }),
			mkdir(join(dirC, 'c2'), { recursive: true }),
			...Array.from({ length: 6 }, (_, i) => mkdir(join(dirBig, `big-${i}`), { recursive: true }))
		]);

		let scanCalls = 0;
		const cache = createDirectoryListingCache({
			maxDirs: 2,
			maxEntries: 5,
			readDirectoryNames: async (realTarget) => {
				scanCalls += 1;
				return readSortedSubdirectoryNames(realTarget);
			}
		});

		// Cache dirA (2 entries) and dirB (2 entries) -> 2 dirs, 4 entries
		await browseDirectory({ label: 'Documents', rootPath: dirA, currentPath: '', url: baseUrl, queryKey: 'docs_path', cache });
		await browseDirectory({ label: 'Documents', rootPath: dirB, currentPath: '', url: baseUrl, queryKey: 'docs_path', cache });
		assert.equal(scanCalls, 2);
		assert.equal(cache.getStats().dirCount, 2);
		assert.equal(cache.getStats().entryCount, 4);

		// Touch dirA so dirB becomes least-recently-used
		await browseDirectory({ label: 'Documents', rootPath: dirA, currentPath: '', url: baseUrl, queryKey: 'docs_path', cache });
		assert.equal(scanCalls, 2);

		// Loading dirC (2 entries) must evict dirB (LRU), keeping dirA and dirC (2 dirs, 4 entries)
		await browseDirectory({ label: 'Documents', rootPath: dirC, currentPath: '', url: baseUrl, queryKey: 'docs_path', cache });
		assert.equal(scanCalls, 3);
		assert.equal(cache.getStats().dirCount, 2);
		assert.equal(cache.getStats().entryCount, 4);

		// dirA is still cached (no new scan), while dirB was evicted (requires scan)
		await browseDirectory({ label: 'Documents', rootPath: dirA, currentPath: '', url: baseUrl, queryKey: 'docs_path', cache });
		assert.equal(scanCalls, 3);

		// dirBig has 6 entries (> maxEntries=5), so it returns results without being inserted into cache
		const bigResult = await browseDirectory({
			label: 'Documents',
			rootPath: dirBig,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			cache
		});
		assert.equal(bigResult.totalCount, 6);
		assert.equal(scanCalls, 4);
		assert.equal(cache.getStats().dirCount, 2);
		assert.equal(cache.getStats().entryCount, 4);

		// Subsequent request for dirBig scans again because it exceeded maxEntries
		await browseDirectory({ label: 'Documents', rootPath: dirBig, currentPath: '', url: baseUrl, queryKey: 'docs_path', cache });
		assert.equal(scanCalls, 5);
	});

	it('coalesces concurrent cache misses for the same directory and refreshes after TTL expiry', async () => {
		const coalescedDir = join(tempRoot, 'coalesced-dir');
		await Promise.all([
			mkdir(join(coalescedDir, 'one'), { recursive: true }),
			mkdir(join(coalescedDir, 'two'), { recursive: true })
		]);

		let scanCalls = 0;
		let currentTime = 1_000;
		const cache = createDirectoryListingCache({
			ttlMs: 5_000,
			now: () => currentTime,
			readDirectoryNames: async (realTarget) => {
				scanCalls += 1;
				await new Promise((resolve) => setTimeout(resolve, 25));
				return readSortedSubdirectoryNames(realTarget);
			}
		});

		const [r1, r2, r3] = await Promise.all([
			browseDirectory({ label: 'Documents', rootPath: coalescedDir, currentPath: '', url: baseUrl, queryKey: 'docs_path', offset: 0, limit: 1, cache }),
			browseDirectory({ label: 'Documents', rootPath: coalescedDir, currentPath: '', url: baseUrl, queryKey: 'docs_path', offset: 1, limit: 1, cache }),
			browseDirectory({ label: 'Documents', rootPath: coalescedDir, currentPath: '', url: baseUrl, queryKey: 'docs_path', offset: 0, limit: 10, cache })
		]);

		assert.equal(scanCalls, 1, 'concurrent misses should coalesce into a single readdir scan');
		assert.deepEqual(r1.entries.map((e) => e.name), ['one']);
		assert.deepEqual(r2.entries.map((e) => e.name), ['two']);
		assert.deepEqual(r3.entries.map((e) => e.name), ['one', 'two']);

		// Within TTL -> still cached
		currentTime += 4_999;
		await browseDirectory({ label: 'Documents', rootPath: coalescedDir, currentPath: '', url: baseUrl, queryKey: 'docs_path', cache });
		assert.equal(scanCalls, 1);

		// Past TTL -> triggers refresh
		currentTime += 1;
		await browseDirectory({ label: 'Documents', rootPath: coalescedDir, currentPath: '', url: baseUrl, queryKey: 'docs_path', cache });
		assert.equal(scanCalls, 2);
	});

	it('preserves exact localeCompare sort parity across multi-page slices for cached, oversized, and deep-offset paths', async () => {
		const symbolDir = join(tempRoot, 'sort-parity-multipage');
		const folderNames = [
			'Zebra',
			'alpha',
			'Alpha',
			'beta-2',
			'beta-10',
			'beta-1',
			'01_intro',
			'10_summary',
			'2_details',
			'_archive',
			'-dash',
			'.hidden-like',
			'notes',
			'Notes',
			'café',
			'cafe',
			'~tilde',
			'Gamma_01',
			'gamma_02',
			'delta.1',
			'delta-2'
		];
		await mkdir(symbolDir, { recursive: true });
		await Promise.all(folderNames.map((name) => mkdir(join(symbolDir, name))));

		const expected = [...folderNames].sort((left, right) => left.localeCompare(right));

		// 1. Cached path (<= maxEntries) with small sortedWindowSize to exercise prefix extension
		let cachedScans = 0;
		const cachedPathCache = createDirectoryListingCache({
			maxEntries: 100,
			sortedWindowSize: 5,
			readDirectoryNames: async (realTarget) => {
				cachedScans += 1;
				return readSubdirectoryNames(realTarget);
			}
		});
		const collectedCached: string[] = [];
		for (let offset = 0; offset < expected.length; offset += 4) {
			const page = await browseDirectory({
				label: 'Documents',
				rootPath: symbolDir,
				currentPath: '',
				url: baseUrl,
				queryKey: 'docs_path',
				offset,
				limit: 4,
				cache: cachedPathCache
			});
			assert.equal(page.totalCount, expected.length);
			assert.equal(page.hasMore, offset + page.entries.length < expected.length);
			collectedCached.push(...page.entries.map((entry) => entry.name));
		}
		assert.equal(cachedScans, 1, 'cached directory should only scan once across all pages');
		assert.deepEqual(collectedCached, expected);

		// 2. Oversized / uncached path (> maxEntries) spanning both cached prefix and uncached deep pages
		const oversizedCache = createDirectoryListingCache({
			maxEntries: 8,
			sortedWindowSize: 8,
			readDirectoryNames: async (realTarget) => readSubdirectoryNames(realTarget)
		});
		const collectedOversized: string[] = [];
		for (let offset = 0; offset < expected.length; offset += 4) {
			const page = await browseDirectory({
				label: 'Documents',
				rootPath: symbolDir,
				currentPath: '',
				url: baseUrl,
				queryKey: 'docs_path',
				offset,
				limit: 4,
				cache: oversizedCache
			});
			assert.equal(page.totalCount, expected.length);
			assert.equal(page.hasMore, offset + page.entries.length < expected.length);
			collectedOversized.push(...page.entries.map((entry) => entry.name));
		}
		assert.deepEqual(collectedOversized, expected);

		// 3. Large synthetic dataset exercising prefix heap, middle quickselect, and suffix min-heap
		const synthetic: string[] = [];
		let seed = 42;
		for (let i = 0; i < 6_000; i += 1) {
			seed = (seed * 1664525 + 1013904223) >>> 0;
			const prefix = i % 3 === 0 ? 'Alpha' : i % 3 === 1 ? 'alpha' : '_sym';
			synthetic.push(`${prefix}-${String(seed % 99991).padStart(5, '0')}-${i}`);
		}
		const syntheticExpected = [...synthetic].sort((left, right) => left.localeCompare(right));
		assert.deepEqual(selectSortedPrefix(synthetic, 150), syntheticExpected.slice(0, 150));
		assert.deepEqual(selectSortedPage(synthetic, 0, 100), syntheticExpected.slice(0, 100));
		assert.deepEqual(selectSortedPage(synthetic, 3_000, 100), syntheticExpected.slice(3_000, 3_100));
		assert.deepEqual(selectSortedPage(synthetic, 5_900, 100), syntheticExpected.slice(5_900, 6_000));
	});

	it('caches bounded prefix windows for oversized directories, respects LRU eviction, and invalidates on change or TTL', async () => {
		const oversizedDir = join(tempRoot, 'oversized-window');
		const smallDir = join(tempRoot, 'oversized-small-peer');
		await mkdir(oversizedDir, { recursive: true });
		await mkdir(smallDir, { recursive: true });
		await Promise.all([
			...Array.from({ length: 20 }, (_, i) =>
				mkdir(join(oversizedDir, `folder-${String(i).padStart(2, '0')}`))
			),
			...Array.from({ length: 4 }, (_, i) => mkdir(join(smallDir, `peer-${i}`)))
		]);

		let scanCalls = 0;
		let currentTime = 10_000;
		const cache = createDirectoryListingCache({
			maxDirs: 2,
			maxEntries: 10,
			sortedWindowSize: 8,
			ttlMs: 5_000,
			now: () => currentTime,
			readDirectoryNames: async (realTarget) => {
				scanCalls += 1;
				return readSubdirectoryNames(realTarget);
			}
		});

		// Cache smallDir (4 entries) first
		await browseDirectory({
			label: 'Documents',
			rootPath: smallDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 0,
			limit: 4,
			cache
		});
		assert.equal(scanCalls, 1);
		assert.equal(cache.getStats().entryCount, 4);

		// Oversized dir (20 > maxEntries=10): page 1 caches bounded prefix of 8, evicting smallDir (4 + 8 > 10)
		const page1 = await browseDirectory({
			label: 'Documents',
			rootPath: oversizedDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 0,
			limit: 4,
			cache
		});
		assert.equal(scanCalls, 2);
		assert.equal(page1.totalCount, 20);
		assert.equal(page1.hasMore, true);
		assert.deepEqual(
			page1.entries.map((e) => e.name),
			['folder-00', 'folder-01', 'folder-02', 'folder-03']
		);
		assert.equal(cache.getStats().dirCount, 1);
		assert.equal(cache.getStats().entryCount, 8);

		// Sequential early page within cached prefix window serves without rescanning
		const page2 = await browseDirectory({
			label: 'Documents',
			rootPath: oversizedDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 4,
			limit: 4,
			cache
		});
		assert.equal(scanCalls, 2, 'early pages within cached prefix window must not rescan');
		assert.equal(page2.totalCount, 20);
		assert.equal(page2.hasMore, true);
		assert.deepEqual(
			page2.entries.map((e) => e.name),
			['folder-04', 'folder-05', 'folder-06', 'folder-07']
		);

		// Deep page beyond prefix window scans and returns exact slice without clobbering cached prefix
		const deepPage = await browseDirectory({
			label: 'Documents',
			rootPath: oversizedDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 12,
			limit: 4,
			cache
		});
		assert.equal(scanCalls, 3);
		assert.equal(deepPage.totalCount, 20);
		assert.equal(deepPage.hasMore, true);
		assert.deepEqual(
			deepPage.entries.map((e) => e.name),
			['folder-12', 'folder-13', 'folder-14', 'folder-15']
		);

		// Repeat early page still hits the preserved prefix cache
		await browseDirectory({
			label: 'Documents',
			rootPath: oversizedDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 0,
			limit: 4,
			cache
		});
		assert.equal(scanCalls, 3);

		// TTL expiry invalidates the cached prefix window
		currentTime += 5_000;
		await browseDirectory({
			label: 'Documents',
			rootPath: oversizedDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 0,
			limit: 4,
			cache
		});
		assert.equal(scanCalls, 4);

		// Filesystem mutation invalidates the cached prefix window
		await new Promise((resolve) => setTimeout(resolve, 15));
		await mkdir(join(oversizedDir, '00-first-added'));
		const afterMutation = await browseDirectory({
			label: 'Documents',
			rootPath: oversizedDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 0,
			limit: 4,
			cache
		});
		assert.equal(scanCalls, 5);
		assert.equal(afterMutation.totalCount, 21);
		assert.equal(afterMutation.entries[0].name, '00-first-added');
	});

	it('performs bounded O(N log K) comparisons on cache miss and zero comparisons on cached window hits', async () => {
		const benchDir = join(tempRoot, 'bounded-comparisons');
		await mkdir(benchDir, { recursive: true });

		const totalDirs = 20_000;
		const syntheticNames: string[] = new Array(totalDirs);
		let seed = 987654321;
		for (let i = 0; i < totalDirs; i += 1) {
			seed = (seed * 1664525 + 1013904223) >>> 0;
			syntheticNames[i] = `dir-${String(seed % 1_000_000).padStart(6, '0')}-${i}`;
		}

		const collator = new Intl.Collator();
		let comparisons = 0;
		let scanCalls = 0;
		const cache = createDirectoryListingCache({
			maxEntries: 50_000,
			sortedWindowSize: 300,
			readDirectoryNames: async () => {
				scanCalls += 1;
				return syntheticNames;
			},
			compareNames: (left, right) => {
				comparisons += 1;
				return collator.compare(left, right);
			}
		});

		const page1 = await browseDirectory({
			label: 'Documents',
			rootPath: benchDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 0,
			limit: 100,
			cache
		});
		assert.equal(scanCalls, 1);
		assert.equal(page1.totalCount, totalDirs);
		assert.equal(page1.entries.length, 100);
		assert.equal(page1.hasMore, true);

		// A full O(N log N) sort of 20,000 items takes ~265,000 comparisons; bounded top-300 takes ~35,000.
		assert.ok(
			comparisons < 80_000,
			`Expected bounded O(N log K) comparisons (< 80,000) for ${totalDirs} entries, got ${comparisons}`
		);

		const comparisonsAfterPage1 = comparisons;
		const page2 = await browseDirectory({
			label: 'Documents',
			rootPath: benchDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 100,
			limit: 100,
			cache
		});
		const page3 = await browseDirectory({
			label: 'Documents',
			rootPath: benchDir,
			currentPath: '',
			url: baseUrl,
			queryKey: 'docs_path',
			offset: 200,
			limit: 100,
			cache
		});
		assert.equal(scanCalls, 1, 'subsequent pages inside sorted window must not rescan');
		assert.equal(comparisons, comparisonsAfterPage1, 'subsequent pages inside sorted window must perform 0 comparisons');
		assert.equal(page2.entries.length, 100);
		assert.equal(page3.entries.length, 100);
	});
});
