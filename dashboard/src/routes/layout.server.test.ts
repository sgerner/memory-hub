import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, describe, it } from 'node:test';
import { createServer, type ViteDevServer } from 'vite';

type LayoutLoadFn = (event: { url: URL }) => Promise<{
	mailEnabled: boolean;
	observability: Array<{ label: string; file: string; data: { status?: string; last_error?: string } | null }>;
}>;

describe('root +layout.server.ts load', () => {
	let vite: ViteDevServer;
	let load: LayoutLoadFn;
	let tempRoot: string;

	const originalDataDir = process.env.MEMORY_HUB_DATA_DIR;
	const originalPassword = process.env.MEMORY_DASHBOARD_PASSWORD;
	const originalMailToken = process.env.MEMORY_MAIL_ADMIN_TOKEN;
	const originalConsoleError = console.error;

	before(async () => {
		tempRoot = await mkdtemp(join(tmpdir(), 'memory-hub-layout-load-test-'));
		const statusDir = join(tempRoot, 'status');
		await mkdir(statusDir, { recursive: true });
		await writeFile(
			join(statusDir, 'email-worker.json'),
			JSON.stringify({ service: 'email-worker', status: 'error', last_error: 'IMAP login failed' }),
			'utf-8'
		);
		await writeFile(join(statusDir, 'docs-worker.json'), '{"corrupt":', 'utf-8');

		process.env.MEMORY_HUB_DATA_DIR = tempRoot;
		process.env.MEMORY_DASHBOARD_PASSWORD = 'pw';
		process.env.MEMORY_MAIL_ADMIN_TOKEN = 'mail-token';
		console.error = () => {};

		vite = await createServer({
			server: { middlewareMode: true },
			appType: 'custom',
			logLevel: 'silent'
		});
		const mod = (await vite.ssrLoadModule('/src/routes/+layout.server.ts')) as { load: LayoutLoadFn };
		load = mod.load;
	});

	after(async () => {
		console.error = originalConsoleError;
		if (originalDataDir === undefined) delete process.env.MEMORY_HUB_DATA_DIR;
		else process.env.MEMORY_HUB_DATA_DIR = originalDataDir;
		if (originalPassword === undefined) delete process.env.MEMORY_DASHBOARD_PASSWORD;
		else process.env.MEMORY_DASHBOARD_PASSWORD = originalPassword;
		if (originalMailToken === undefined) delete process.env.MEMORY_MAIL_ADMIN_TOKEN;
		else process.env.MEMORY_MAIL_ADMIN_TOKEN = originalMailToken;
		await vite.close();
		await rm(tempRoot, { recursive: true, force: true });
	});

	it('loads worker observability on / while isolating corrupt worker files', async () => {
		const data = await load({ url: new URL('http://localhost/') });
		assert.equal(data.mailEnabled, true);
		assert.equal(data.observability.length, 7);
		const emailWorker = data.observability.find((entry) => entry.label === 'Email worker');
		const docsWorker = data.observability.find((entry) => entry.label === 'Docs worker');
		assert.equal(emailWorker?.data?.status, 'error');
		assert.equal(emailWorker?.data?.last_error, 'IMAP login failed');
		assert.equal(docsWorker?.data, null);
	});

	it('skips worker observability on non-overview routes', async () => {
		for (const pathname of ['/settings', '/mail', '/personal', '/access', '/memories/agent/mem-1']) {
			const data = await load({ url: new URL(`http://localhost${pathname}`) });
			assert.deepEqual(data.observability, [], `expected empty observability on ${pathname}`);
		}
	});
});
