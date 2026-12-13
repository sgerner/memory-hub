import assert from 'node:assert/strict';
import { chmod, mkdtemp, rm, writeFile } from 'node:fs/promises';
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

const { readJson } = await import('./memory-hub');

describe('readJson', () => {
	let tempRoot: string;

	before(async () => {
		tempRoot = await mkdtemp(join(tmpdir(), 'memory-hub-readjson-test-'));
	});

	after(async () => {
		await rm(tempRoot, { recursive: true, force: true });
	});

	it('returns parsed JSON when the file exists and is readable', async () => {
		const filePath = join(tempRoot, 'valid.json');
		await writeFile(filePath, '{"ok":true,"count":3}\n', 'utf-8');

		const result = await readJson(filePath, { ok: false, count: 0 });
		assert.deepEqual(result, { ok: true, count: 3 });
	});

	it('returns the fallback when the file does not exist (ENOENT)', async () => {
		const missingPath = join(tempRoot, 'does-not-exist.json');
		const fallback = { missing: true };

		const result = await readJson(missingPath, fallback);
		assert.deepEqual(result, fallback);
	});

	it('surfaces invalid JSON instead of returning the fallback', async () => {
		const corruptPath = join(tempRoot, 'corrupt.json');
		await writeFile(corruptPath, '{"broken":', 'utf-8');

		const originalConsoleError = console.error;
		const loggedMessages: unknown[][] = [];
		console.error = (...args: unknown[]) => {
			loggedMessages.push(args);
		};

		try {
			await assert.rejects(
				() => readJson(corruptPath, { fallback: true }),
				SyntaxError
			);
			assert.equal(loggedMessages.length, 1);
			assert.match(String(loggedMessages[0][0]), /Invalid JSON/);
		} finally {
			console.error = originalConsoleError;
		}
	});

	it('surfaces EACCES permission failures instead of returning the fallback', async (t) => {
		if (typeof process.getuid === 'function' && process.getuid() === 0) {
			t.skip('EACCES test requires a non-root user');
			return;
		}

		const lockedPath = join(tempRoot, 'unreadable.json');
		await writeFile(lockedPath, '{"secret":"value"}\n', 'utf-8');
		await chmod(lockedPath, 0o000);

		const originalConsoleError = console.error;
		const loggedMessages: unknown[][] = [];
		console.error = (...args: unknown[]) => {
			loggedMessages.push(args);
		};

		try {
			await assert.rejects(
				() => readJson(lockedPath, { fallback: true }),
				(err: unknown) => {
					assert.equal(typeof err, 'object');
					assert.notEqual(err, null);
					assert.equal((err as NodeJS.ErrnoException).code, 'EACCES');
					return true;
				}
			);
			assert.equal(loggedMessages.length, 1);
			assert.match(String(loggedMessages[0][0]), /Permission denied reading/);
		} finally {
			console.error = originalConsoleError;
			await chmod(lockedPath, 0o600);
		}
	});
});
