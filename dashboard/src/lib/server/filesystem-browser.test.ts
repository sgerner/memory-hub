import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises';
import { registerHooks } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, describe, it } from 'node:test';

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

const { browseDirectory, createUnloadedDirectoryBrowser, DEFAULT_BROWSE_LIMIT, MAX_BROWSE_LIMIT } = await import(
	'./filesystem-browser'
);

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

	after(async () => {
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
});
