import assert from 'node:assert/strict';
import { chmod, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { registerHooks } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, describe, it } from 'node:test';

const tempRoot = await mkdtemp(join(tmpdir(), 'memory-hub-observability-test-'));
const statusDir = join(tempRoot, 'status');
await mkdir(statusDir, { recursive: true });
process.env.MEMORY_HUB_DATA_DIR = tempRoot;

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

const { clearObservabilityCache, loadObservability } = await import('./observability');

describe('loadObservability', () => {
	const originalConsoleError = console.error;

	before(() => {
		console.error = () => {};
	});

	after(async () => {
		clearObservabilityCache();
		console.error = originalConsoleError;
		await rm(tempRoot, { recursive: true, force: true });
	});

	it('isolates corrupt JSON worker files while preserving healthy workers and migration fallback', async () => {
		clearObservabilityCache();
		await writeFile(
			join(statusDir, 'docs-worker.json'),
			JSON.stringify({ service: 'docs-worker', status: 'idle' }),
			'utf-8'
		);
		await writeFile(join(statusDir, 'email-worker.json'), '{"broken":', 'utf-8');
		await writeFile(
			join(statusDir, 'migration-worker.json'),
			JSON.stringify({ service: 'migration-worker', status: 'running' }),
			'utf-8'
		);

		const cards = await loadObservability();
		assert.equal(cards.length, 7);

		const byLabel = new Map(cards.map((card) => [card.label, card]));
		assert.deepEqual(byLabel.get('Docs worker')?.data, { service: 'docs-worker', status: 'idle' });
		assert.equal(byLabel.get('Email worker')?.data, null);
		assert.deepEqual(byLabel.get('Embedding worker')?.data, {
			service: 'migration-worker',
			status: 'running'
		});
		assert.equal(byLabel.get('Backup job')?.data, null);
	});

	it('isolates EACCES permission failures on a worker status file', async (t) => {
		if (typeof process.getuid === 'function' && process.getuid() === 0) {
			t.skip('EACCES test requires a non-root user');
			return;
		}

		clearObservabilityCache();
		const lockedFile = join(statusDir, 'github-worker.json');
		await writeFile(
			lockedFile,
			JSON.stringify({ service: 'github-worker', status: 'error', last_error: 'secret' }),
			'utf-8'
		);
		await chmod(lockedFile, 0o000);

		try {
			const cards = await loadObservability();
			const byLabel = new Map(cards.map((card) => [card.label, card]));
			assert.equal(byLabel.get('GitHub worker')?.data, null);
			assert.deepEqual(byLabel.get('Docs worker')?.data, { service: 'docs-worker', status: 'idle' });
		} finally {
			await chmod(lockedFile, 0o600);
		}
	});

	it('caches observability results for 3 seconds and refreshes after clearObservabilityCache', async () => {
		clearObservabilityCache();
		await writeFile(
			join(statusDir, 'docs-worker.json'),
			JSON.stringify({ service: 'docs-worker', status: 'idle' }),
			'utf-8'
		);
		const first = await loadObservability();
		assert.equal(first.find((card) => card.label === 'Docs worker')?.data?.status, 'idle');

		await writeFile(
			join(statusDir, 'docs-worker.json'),
			JSON.stringify({ service: 'docs-worker', status: 'running' }),
			'utf-8'
		);
		const cached = await loadObservability();
		assert.equal(cached.find((card) => card.label === 'Docs worker')?.data?.status, 'idle');

		clearObservabilityCache();
		const refreshed = await loadObservability();
		assert.equal(refreshed.find((card) => card.label === 'Docs worker')?.data?.status, 'running');
	});
});
