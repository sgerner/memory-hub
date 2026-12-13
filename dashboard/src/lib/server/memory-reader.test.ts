import assert from 'node:assert/strict';
import test from 'node:test';
import { isHttpError } from '@sveltejs/kit';
import { loadMemoryReader, type GatewayGet } from './memory-reader.ts';
import { assertSafeGatewayPath } from './memory-reference.ts';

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

test('valid category and ID with hyphens, underscores, and max length 128 are accepted', async () => {
	const requested: string[] = [];
	const maxId = `mem_${'a'.repeat(120)}-123`;
	assert.equal(maxId.length, 128);
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		return { category: 'agent', id: maxId, document: 'x', metadata: {} } as T;
	};
	const data = await loadMemoryReader(get, 'agent', maxId, params());
	assert.deepEqual(requested, [`/v1/memories/agent/${maxId}`]);
	assert.equal(data.originalPath, `/memories/agent/${maxId}/original`);
});

test('loadMemoryReader rejects dot segments, unknown categories, and malformed IDs without calling gateway', async () => {
	const invalidCases: Array<[string, string]> = [
		['agent', ''],
		['agent', '.'],
		['agent', '..'],
		['agent', '../queue-status'],
		['agent', '%2e%2e'],
		['agent', 'a/b c'],
		['agent', 'a\\b'],
		['agent', 'a'.repeat(129)],
		['', 'mem-1'],
		['unknown', 'mem-1'],
		['..', 'mem-1'],
		['agent/extra', 'mem-1']
	];

	for (const [category, id] of invalidCases) {
		let calls = 0;
		const get: GatewayGet = async <T>(): Promise<T> => {
			calls += 1;
			throw new Error('gateway should not be called');
		};
		await assert.rejects(
			loadMemoryReader(get, category, id, params()),
			(cause: unknown) => isHttpError(cause) && cause.status === 400,
			`Expected 400 HttpError for category=${JSON.stringify(category)} id=${JSON.stringify(id)}`
		);
		assert.equal(calls, 0, `gateway must not be called for category=${category} id=${id}`);
	}
});

test('loadMemoryReader rejects malformed memory.id from email response before fetching thread or attachments', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		return {
			category: 'emails',
			id: '../admin',
			document: 'body',
			metadata: { subject: 'Test' }
		} as T;
	};

	await assert.rejects(
		loadMemoryReader(get, 'emails', 'e1', params()),
		(cause: unknown) => isHttpError(cause) && cause.status === 400
	);
	assert.deepEqual(requested, ['/v1/memories/emails/e1']);
});

test('assertSafeGatewayPath allows normal gateway paths and rejects traversal segments or backslashes', () => {
	assert.doesNotThrow(() => assertSafeGatewayPath('/v1/memories/agent/mem-1'));
	assert.doesNotThrow(() => assertSafeGatewayPath('/v1/memories/emails/e1/thread?limit=10&offset=0'));
	assert.doesNotThrow(() => assertSafeGatewayPath('/v1/mail/list?account=user@example.com&folder=INBOX'));

	for (const badPath of [
		'v1/memories/agent/mem-1',
		'//evil.example/v1/memories',
		'/v1/memories/agent/.',
		'/v1/memories/agent/..',
		'/v1/memories/agent/../queue-status',
		'/v1/memories/agent/%2e',
		'/v1/memories/agent/%2e%2e',
		'/v1/memories/agent/.%2E',
		'/v1/memories/agent/a%2fb',
		'/v1/memories/agent/a\\b',
		'/v1/memories/agent/a%5cb',
		'/v1/memories/agent/%E0%A4%A'
	]) {
		assert.throws(
			() => assertSafeGatewayPath(badPath),
			(cause: unknown) => isHttpError(cause) && cause.status === 400,
			`Expected 400 HttpError for path=${badPath}`
		);
	}
});
