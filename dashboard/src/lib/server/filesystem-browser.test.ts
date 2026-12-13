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

const { browseDirectory } = await import('./filesystem-browser');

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
	});
});
