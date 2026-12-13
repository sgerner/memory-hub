import assert from 'node:assert/strict';
import test from 'node:test';
import { loadMemoryReader, type GatewayGet } from './memory-reader.ts';

const params = (value = '') => new URLSearchParams(value);

test('non-email load fetches only the primary memory', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		return {
			category: 'agent',
			id: 'a1',
			document: '# Note\n\nBody',
			metadata: { memory_kind: 'decision', recorded_at: '2026-12-09T18:30:00Z' }
		} as T;
	};

	const data = await loadMemoryReader(get, 'agent', 'a1', params());
	assert.deepEqual(requested, ['/v1/memories/agent/a1']);
	assert.equal(data.isEmail, false);
	assert.equal(data.thread, null);
	assert.equal(data.threadUnavailable, false);
	assert.deepEqual(data.attachments, []);
	assert.equal(data.attachmentsUnavailable, false);
	assert.equal(data.originalPath, '/memories/agent/a1/original');
	assert.equal(data.dateLabel, 'Dec 9, 2026');
	assert.equal(data.dateTime, '2026-12-09T18:30:00.000Z');
	assert.equal(data.title, 'Memory a1');
});

test('email load fetches thread (paginated) and attachments in parallel', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path.endsWith('/thread?limit=10&offset=10')) {
			return {
				total: 21,
				partial: true,
				messages: [{ id: 'e2', document: 'older reply', metadata: { subject: 'Re: Hi' } }]
			} as T;
		}
		if (path.endsWith('/attachments')) {
			return { attachments: [{ index: 0, name: 'a.txt', size: 10 }] } as T;
		}
		return {
			category: 'emails',
			id: 'e1',
			document: 'latest email',
			metadata: { subject: 'Hi', sender: 'Alice <alice@example.com>' }
		} as T;
	};

	const data = await loadMemoryReader(get, 'emails', 'e1', params('thread_offset=10'));
	assert.deepEqual(requested.sort(), [
		'/v1/memories/emails/e1',
		'/v1/memories/emails/e1/attachments',
		'/v1/memories/emails/e1/thread?limit=10&offset=10'
	]);
	assert.equal(data.title, 'Hi');
	assert.equal(data.thread?.total, 21);
	assert.equal(data.thread?.partial, true);
	assert.equal(data.thread?.hasNext, true);
	assert.equal(data.thread?.hasPrev, true);
	assert.equal(data.attachments[0].href, '/memories/emails/e1/attachments/0');
	assert.equal(data.threadUnavailable, false);
	assert.equal(data.attachmentsUnavailable, false);
});

test('email extras degrade gracefully when thread/attachments fail', async () => {
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		if (path.includes('/thread') || path.includes('/attachments')) {
			throw new Error('gateway 503');
		}
		return {
			category: 'emails',
			id: 'e1',
			document: 'still readable',
			metadata: { subject: 'Kept' }
		} as T;
	};

	const data = await loadMemoryReader(get, 'emails', 'e1', params());
	assert.equal(data.memory.document, 'still readable');
	assert.equal(data.thread, null);
	assert.equal(data.threadUnavailable, true);
	assert.deepEqual(data.attachments, []);
	assert.equal(data.attachmentsUnavailable, true);
});

test('primary memory failure propagates instead of degrading', async () => {
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		void path;
		throw Object.assign(new Error('Not found'), { status: 404 });
	};
	await assert.rejects(loadMemoryReader(get, 'agent', 'missing', params()), /Not found/);
});

test('requested category/id are URL-encoded in gateway paths', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		return { category: 'agent', id: 'a/b c', document: 'x', metadata: {} } as T;
	};
	const data = await loadMemoryReader(get, 'agent', 'a/b c', params());
	assert.deepEqual(requested, ['/v1/memories/agent/a%2Fb%20c']);
	assert.equal(data.originalPath, '/memories/agent/a%2Fb%20c/original');
});

test('email load starts thread and attachments before primary memory resolves', async () => {
	const started: string[] = [];
	let releasePrimary!: () => void;
	const primaryGate = new Promise<void>((resolve) => {
		releasePrimary = resolve;
	});

	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		started.push(path);
		if (path === '/v1/memories/emails/e1') {
			await primaryGate;
			return {
				category: 'emails',
				id: 'e1',
				document: 'body',
				metadata: { subject: 'Concurrent' }
			} as T;
		}
		if (path.endsWith('/thread?limit=10&offset=0')) {
			return { total: 1, partial: false, messages: [] } as T;
		}
		if (path.endsWith('/attachments')) {
			return { attachments: [{ index: 0, name: 'doc.pdf', size: 42 }] } as T;
		}
		throw new Error(`Unexpected path: ${path}`);
	};

	const loadPromise = loadMemoryReader(get, 'emails', 'e1', params());
	// Allow microtasks to execute so all requests in the initial wave are kicked off.
	await Promise.resolve();

	assert.deepEqual(started, [
		'/v1/memories/emails/e1',
		'/v1/memories/emails/e1/thread?limit=10&offset=0',
		'/v1/memories/emails/e1/attachments'
	]);

	releasePrimary();
	const data = await loadPromise;
	assert.equal(data.title, 'Concurrent');
	assert.equal(data.thread?.total, 1);
	assert.equal(data.attachments.length, 1);
	assert.equal(data.threadUnavailable, false);
	assert.equal(data.attachmentsUnavailable, false);
});

test('email load with originals=false skips attachments request', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path.includes('/thread')) {
			return { total: 0, partial: false, messages: [] } as T;
		}
		return {
			category: 'emails',
			id: 'e1',
			document: 'body',
			metadata: { subject: 'No originals' }
		} as T;
	};

	const data = await loadMemoryReader(get, 'emails', 'e1', params(), false);
	assert.deepEqual(requested, [
		'/v1/memories/emails/e1',
		'/v1/memories/emails/e1/thread?limit=10&offset=0'
	]);
	assert.deepEqual(data.attachments, []);
	assert.equal(data.attachmentsUnavailable, false);
	assert.equal(data.threadUnavailable, false);
});

test('primary 404 on email route propagates without unhandled rejections', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => {
		unhandled.push(reason);
	};
	process.on('unhandledRejection', onUnhandled);

	try {
		const notFound = Object.assign(new Error('Not found'), { status: 404 });
		const get: GatewayGet = async <T>(path: string): Promise<T> => {
			if (path === '/v1/memories/emails/missing') {
				throw notFound;
			}
			throw new Error(`secondary failure for ${path}`);
		};

		await assert.rejects(
			loadMemoryReader(get, 'emails', 'missing', params()),
			(err: unknown) => err === notFound && (err as { status?: number }).status === 404
		);
		await new Promise((resolve) => setTimeout(resolve, 10));
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});

test('email IDs are URL-encoded across all parallel gateway paths', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path.includes('/thread')) {
			return { total: 1, partial: false, messages: [] } as T;
		}
		if (path.includes('/attachments')) {
			return { attachments: [{ index: 0, name: 'a.txt', size: 1 }] } as T;
		}
		return {
			category: 'emails',
			id: 'msg/1 2',
			document: 'encoded',
			metadata: { subject: 'Encoded' }
		} as T;
	};

	const data = await loadMemoryReader(get, 'emails', 'msg/1 2', params('thread_offset=5'));
	assert.deepEqual(requested, [
		'/v1/memories/emails/msg%2F1%202',
		'/v1/memories/emails/msg%2F1%202/thread?limit=10&offset=5',
		'/v1/memories/emails/msg%2F1%202/attachments'
	]);
	assert.equal(data.originalPath, '/memories/emails/msg%2F1%202/original');
	assert.equal(data.attachments[0].href, '/memories/emails/msg%2F1%202/attachments/0');
});
