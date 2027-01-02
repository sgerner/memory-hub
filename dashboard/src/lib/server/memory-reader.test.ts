import assert from 'node:assert/strict';
import test from 'node:test';
import { isHttpError } from '@sveltejs/kit';
import {
	loadMemoryDocument,
	loadMemoryReader,
	loadMemoryReaderControls,
	type GatewayGet
} from './memory-reader.ts';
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
	assert.deepEqual(requested, ['/v1/memories/agent/a1', '/v1/memories/agent/a1/related']);
	assert.equal(data.isEmail, false);
	assert.equal(data.threadStream, null);
	assert.equal(data.attachmentsStream, null);
	assert.equal(data.originalPath, '/memories/agent/a1/original');
	assert.equal(data.dateLabel, 'Dec 9, 2026');
	assert.equal(data.dateTime, '2026-12-09T18:30:00.000Z');
	assert.equal(data.title, 'Memory a1');
});

test('email load streams thread (paginated) and attachments', async () => {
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
		'/v1/memories/emails/e1/related',
		'/v1/memories/emails/e1/thread?limit=10&offset=10'
	]);
	assert.equal(data.title, 'Hi');
	assert.ok(data.threadStream instanceof Promise);
	assert.ok(data.attachmentsStream instanceof Promise);
	const [threadResult, attachmentsResult] = await Promise.all([data.threadStream, data.attachmentsStream]);
	assert.equal(threadResult.thread?.total, 21);
	assert.equal(threadResult.thread?.partial, true);
	assert.equal(threadResult.thread?.hasNext, true);
	assert.equal(threadResult.thread?.hasPrev, true);
	assert.equal(threadResult.threadUnavailable, false);
	assert.equal(attachmentsResult.attachments[0].href, '/memories/emails/e1/attachments/0');
	assert.equal(attachmentsResult.attachmentsUnavailable, false);
});

test('email extras degrade gracefully when thread/attachments fail', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => {
		unhandled.push(reason);
	};
	process.on('unhandledRejection', onUnhandled);

	try {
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
		assert.ok(data.threadStream instanceof Promise);
		assert.ok(data.attachmentsStream instanceof Promise);
		const [threadResult, attachmentsResult] = await Promise.all([data.threadStream, data.attachmentsStream]);
		assert.equal(threadResult.thread, null);
		assert.equal(threadResult.threadUnavailable, true);
		assert.deepEqual(attachmentsResult.attachments, []);
		assert.equal(attachmentsResult.attachmentsUnavailable, true);
		await new Promise((resolve) => setTimeout(resolve, 10));
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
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
	assert.deepEqual(requested, [
		`/v1/memories/agent/${maxId}`,
		`/v1/memories/agent/${maxId}/related`
	]);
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

test('loadMemoryReader rejects malformed email responses before starting thread or attachments', async () => {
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

test('email load resolves before thread and attachments settle', async () => {
	const started: string[] = [];
	let releaseThread!: () => void;
	let releaseAttachments!: () => void;
	const threadGate = new Promise<void>((resolve) => {
		releaseThread = resolve;
	});
	const attachmentsGate = new Promise<void>((resolve) => {
		releaseAttachments = resolve;
	});

	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		started.push(path);
		if (path === '/v1/memories/emails/e1') {
			return {
				category: 'emails',
				id: 'e1',
				document: 'body',
				metadata: { subject: 'Streamed' }
			} as T;
		}
		if (path.endsWith('/thread?limit=10&offset=0')) {
			await threadGate;
			return { total: 1, partial: false, messages: [] } as T;
		}
		if (path.endsWith('/attachments')) {
			await attachmentsGate;
			return { attachments: [{ index: 0, name: 'doc.pdf', size: 42 }] } as T;
		}
		if (path.endsWith('/related')) {
			return { related_to: [], referenced_by: [], truncated: false } as T;
		}
		throw new Error(`Unexpected path: ${path}`);
	};

	const data = await loadMemoryReader(get, 'emails', 'e1', params());
	assert.equal(data.title, 'Streamed');
	assert.ok(data.threadStream instanceof Promise);
	assert.ok(data.attachmentsStream instanceof Promise);
	assert.deepEqual(started, [
		'/v1/memories/emails/e1',
		'/v1/memories/emails/e1/attachments',
		'/v1/memories/emails/e1/thread?limit=10&offset=0',
		'/v1/memories/emails/e1/related'
	]);

	let threadSettled = false;
	let attachmentsSettled = false;
	const trackedThread = data.threadStream.then((res) => {
		threadSettled = true;
		return res;
	});
	const trackedAttachments = data.attachmentsStream.then((res) => {
		attachmentsSettled = true;
		return res;
	});
	await Promise.resolve();
	assert.equal(threadSettled, false, 'threadStream must not block loadMemoryReader before /thread settles');
	assert.equal(attachmentsSettled, false, 'attachmentsStream must not block loadMemoryReader before /attachments settles');

	releaseThread();
	releaseAttachments();
	const [threadResult, attachmentsResult] = await Promise.all([trackedThread, trackedAttachments]);
	assert.equal(threadResult.thread?.total, 1);
	assert.equal(threadResult.threadUnavailable, false);
	assert.equal(attachmentsResult.attachments.length, 1);
	assert.equal(attachmentsResult.attachmentsUnavailable, false);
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
		'/v1/memories/emails/e1/thread?limit=10&offset=0',
		'/v1/memories/emails/e1/related'
	]);
	assert.equal(data.attachmentsStream, null);
	assert.ok(data.threadStream instanceof Promise);
	const threadResult = await data.threadStream;
	assert.equal(threadResult.threadUnavailable, false);
});

test('inactive emails skip attachments request while still streaming thread', async () => {
	for (const status of ['archived', 'forgotten', 'expired']) {
		const requested: string[] = [];
		const get: GatewayGet = async <T>(path: string): Promise<T> => {
			requested.push(path);
			if (path.includes('/thread')) {
				return { total: 1, partial: false, messages: [] } as T;
			}
			return {
				category: 'emails',
				id: `e-${status}`,
				document: 'body',
				metadata: { subject: `Inactive ${status}`, lifecycle_status: status }
			} as T;
		};

		const data = await loadMemoryReader(get, 'emails', `e-${status}`, params(), true);
		assert.equal(data.attachmentsStream, null, `${status} email must not return attachmentsStream`);
		assert.equal(
			requested.some((path) => path.includes('/attachments')),
			false,
			`${status} email must not request /attachments`
		);
		assert.ok(data.threadStream instanceof Promise, `${status} email should still stream thread`);
		const threadResult = await data.threadStream;
		assert.equal(threadResult.thread?.total, 1);
		assert.equal(threadResult.threadUnavailable, false);
	}
});

test('primary 404 on email route propagates without calling secondary endpoints or unhandled rejections', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => {
		unhandled.push(reason);
	};
	process.on('unhandledRejection', onUnhandled);

	try {
		const requested: string[] = [];
		const notFound = Object.assign(new Error('Not found'), { status: 404 });
		const get: GatewayGet = async <T>(path: string): Promise<T> => {
			requested.push(path);
			if (path === '/v1/memories/emails/missing') {
				throw notFound;
			}
			throw new Error(`secondary failure for ${path}`);
		};

		await assert.rejects(
			loadMemoryReader(get, 'emails', 'missing', params()),
			(err: unknown) => err === notFound && (err as { status?: number }).status === 404
		);
		assert.deepEqual(requested, ['/v1/memories/emails/missing']);
		await new Promise((resolve) => setTimeout(resolve, 10));
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});

test('streamed email reads use the same validated email ID across all gateway paths', async () => {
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
			id: 'msg_1-2',
			document: 'encoded',
			metadata: { subject: 'Encoded' }
		} as T;
	};

	const data = await loadMemoryReader(get, 'emails', 'msg_1-2', params('thread_offset=5'));
	assert.deepEqual(requested, [
		'/v1/memories/emails/msg_1-2',
		'/v1/memories/emails/msg_1-2/attachments',
		'/v1/memories/emails/msg_1-2/thread?limit=10&offset=5',
		'/v1/memories/emails/msg_1-2/related'
	]);
	assert.equal(data.originalPath, '/memories/emails/msg_1-2/original');
	const attachmentsResult = await data.attachmentsStream;
	assert.equal(attachmentsResult?.attachments[0].href, '/memories/emails/msg_1-2/attachments/0');
	assert.equal(data.historyStream, null);
});

test('superseded memory returns non-blocking historyStream with link hints and splices start node', async () => {
	const requested: string[] = [];
	let releaseHistory!: () => void;
	const historyGate = new Promise<void>((resolve) => {
		releaseHistory = resolve;
	});

	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path.startsWith('/v1/memories/agent/mem_v1/history')) {
			await historyGate;
			return {
				items: [
					{
						category: 'agent',
						id: 'mem_v2',
						lifecycle_status: 'active',
						recorded_at: '2026-12-02',
						summary: 'Updated policy'
					}
				],
				requested_index: 0,
				head: { category: 'agent', id: 'mem_v2', lifecycle_status: 'active' },
				truncated: false,
				broken_link: false
			} as T;
		}
		return {
			category: 'agent',
			id: 'mem_v1',
			document: 'Initial policy',
			metadata: {
				lifecycle_status: 'archived',
				recorded_at: '2026-10-12T00:00:00Z',
				superseded_by_id: 'mem_v2',
				superseded_by_category: 'agent'
			}
		} as T;
	};

	// loadMemoryReader resolves immediately after the primary fetch, before /history settles.
	const data = await loadMemoryReader(get, 'agent', 'mem_v1', params());
	assert.equal(data.memory.document, 'Initial policy');
	assert.ok(data.historyStream instanceof Promise, 'linked memory should return a streamed history promise');
	assert.deepEqual(requested, [
		'/v1/memories/agent/mem_v1',
		'/v1/memories/agent/mem_v1/history?include_start=false&superseded_by_category=agent&superseded_by_id=mem_v2',
		'/v1/memories/agent/mem_v1/related'
	]);

	let settled = false;
	const tracked = data.historyStream.then((res) => {
		settled = true;
		return res;
	});
	await Promise.resolve();
	assert.equal(settled, false, 'historyStream must not block loadMemoryReader before /history settles');

	releaseHistory();
	const result = await tracked;
	assert.equal(result.historyUnavailable, false);
	assert.equal(result.history?.count, 2);
	assert.equal(result.history?.head?.id, 'mem_v2');
	assert.equal(result.history?.head?.isCurrent, false);
	assert.equal(result.history?.items[0].id, 'mem_v1');
	assert.equal(result.history?.items[0].isCurrent, true);
	assert.equal(result.history?.items[0].summary, 'Initial policy');
	assert.equal(result.history?.items[1].id, 'mem_v2');
	assert.equal(result.history?.items[1].isHead, true);
});

test('history request failure degrades cleanly inside historyStream without unhandled rejections', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => {
		unhandled.push(reason);
	};
	process.on('unhandledRejection', onUnhandled);

	try {
		const requested: string[] = [];
		const get: GatewayGet = async <T>(path: string): Promise<T> => {
			requested.push(path);
			if (path.includes('/history')) {
				throw new Error('gateway 503');
			}
			return {
				category: 'agent',
				id: 'mem_v2',
				document: 'Current body',
				metadata: {
					lifecycle_status: 'active',
					supersedes_id: 'mem_v1'
				}
			} as T;
		};

		const data = await loadMemoryReader(get, 'agent', 'mem_v2', params());
		assert.deepEqual(requested, [
			'/v1/memories/agent/mem_v2',
			'/v1/memories/agent/mem_v2/history?include_start=false&supersedes_category=agent&supersedes_id=mem_v1',
			'/v1/memories/agent/mem_v2/related'
		]);
		assert.equal(data.memory.document, 'Current body');
		assert.ok(data.historyStream instanceof Promise);
		const result = await data.historyStream;
		assert.equal(result.history, null);
		assert.equal(result.historyUnavailable, true);
		assert.ok(data.provenanceDetails.some((d) => d.label === 'Supersedes' && d.href === '/memories/agent/mem_v1'));
		await new Promise((resolve) => setTimeout(resolve, 10));
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});

test('malformed raw supersession metadata falls back to plain /history without link hints', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path.includes('/history')) {
			return { items: [], requested_index: 0, head: null, truncated: false, broken_link: true } as T;
		}
		return {
			category: 'agent',
			id: 'mem_v2',
			document: 'Current body',
			metadata: {
				lifecycle_status: 'active',
				supersedes_id: '../bad'
			}
		} as T;
	};

	const data = await loadMemoryReader(get, 'agent', 'mem_v2', params());
	assert.deepEqual(requested, [
		'/v1/memories/agent/mem_v2',
		'/v1/memories/agent/mem_v2/history',
		'/v1/memories/agent/mem_v2/related'
	]);
	const result = await data.historyStream;
	assert.equal(result?.history?.brokenLink, true);
});

test('loadMemoryReader exposes parsed relatedLinks and excludes related_to from provenanceDetails', async () => {
	const extra: Record<string, unknown> = {};
	for (let i = 1; i <= 14; i += 1) {
		extra[`a_field_${String(i).padStart(2, '0')}`] = `v${i}`;
	}
	const get: GatewayGet = async <T>(): Promise<T> =>
		({
			category: 'agent',
			id: 'ref-9421',
			document: 'Synthesized rollback patterns',
			metadata: {
				...extra,
				memory_kind: 'synthesis',
				source: 'reflection_worker',
				related_to: JSON.stringify(['mem-4102', 'emails/e-77', '../invalid'])
			}
		}) as T;

	const data = await loadMemoryReader(get, 'agent', 'ref-9421', params());
	assert.deepEqual(
		data.relatedLinks.map((link) => ({ label: link.label, href: link.href })),
		[
			{ label: 'agent / #mem-4102', href: '/memories/agent/mem-4102' },
			{ label: 'emails / #e-77', href: '/memories/emails/e-77' },
			{ label: '../invalid', href: null }
		]
	);
	assert.equal(
		data.provenanceDetails.some((detail) => detail.label.toLowerCase().includes('related')),
		false
	);
});

test('the related lookup never blocks or fails the page, and can be skipped', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path.endsWith('/related')) throw new Error('gateway 503');
		return {
			category: 'agent',
			id: '42',
			document: 'Primary record',
			metadata: { related_to: JSON.stringify(['code/7']) }
		} as T;
	};
	const data = await loadMemoryReader(get, 'agent', '42', params());
	assert.deepEqual(await data.relatedStream, { related: null, relatedUnavailable: true });
	assert.equal(data.relatedLinks[0].href, '/memories/code/7');

	requested.length = 0;
	const skipped = await loadMemoryReader(get, 'agent', '42', params(), true, false);
	assert.equal(skipped.relatedStream, null);
	assert.deepEqual(requested, ['/v1/memories/agent/42']);
});

test('loadMemoryReader only fetches predecessor when ?compare=previous is set', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path.includes('/history')) {
			return {
				items: [{ category: 'agent', id: 'mem_v1', lifecycle_status: 'archived', summary: 'Old' }],
				requested_index: 1,
				head: { category: 'agent', id: 'mem_v2', lifecycle_status: 'active' }
			} as T;
		}
		if (path === '/v1/memories/agent/mem_v1') {
			return {
				category: 'agent',
				id: 'mem_v1',
				document: 'Line 1\nRotate every 90 days.\nLine 3',
				metadata: { lifecycle_status: 'archived' }
			} as T;
		}
		return {
			category: 'agent',
			id: 'mem_v2',
			document: 'Line 1\nRotate every 30 days.\nLine 3',
			metadata: {
				lifecycle_status: 'active',
				supersedes_category: 'agent',
				supersedes_id: 'mem_v1'
			}
		} as T;
	};

	// Default load does not fetch predecessor
	const defaultData = await loadMemoryReader(get, 'agent', 'mem_v2', params());
	assert.equal(defaultData.comparePrevious, false);
	assert.equal(defaultData.previousComparison, null);
	assert.equal(requested.includes('/v1/memories/agent/mem_v1'), false);

	// Opt-in ?compare=previous fetches predecessor and computes diff
	requested.length = 0;
	const compareData = await loadMemoryReader(get, 'agent', 'mem_v2', params('compare=previous'));
	assert.equal(compareData.comparePrevious, true);
	assert.ok(requested.includes('/v1/memories/agent/mem_v1'));
	assert.equal(compareData.previousComparison?.unavailable, false);
	assert.equal(compareData.previousComparison?.target.id, 'mem_v1');
	assert.equal(compareData.previousComparison?.diff?.identical, false);
	assert.equal(compareData.previousComparison?.diff?.addedCount, 1);
	assert.equal(compareData.previousComparison?.diff?.removedCount, 1);
	assert.ok(
		compareData.previousComparison?.diff?.lines.some(
			(line) => line.kind === 'removed' && line.text === 'Rotate every 90 days.'
		)
	);
	assert.ok(
		compareData.previousComparison?.diff?.lines.some(
			(line) => line.kind === 'added' && line.text === 'Rotate every 30 days.'
		)
	);
});

test('loadMemoryReader degrades gracefully when predecessor is missing or unavailable under ?compare=previous', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path.includes('/history')) {
			return { items: [], requested_index: 0, broken_link: true } as T;
		}
		if (path === '/v1/memories/agent/mem_deleted') {
			throw Object.assign(new Error('Not found'), { status: 404 });
		}
		return {
			category: 'agent',
			id: 'mem_v2',
			document: 'Current body',
			metadata: {
				lifecycle_status: 'active',
				supersedes_id: 'mem_deleted'
			}
		} as T;
	};

	const data = await loadMemoryReader(get, 'agent', 'mem_v2', params('compare=previous'));
	assert.equal(data.memory.document, 'Current body');
	assert.equal(data.comparePrevious, true);
	assert.equal(data.previousComparison?.unavailable, true);
	assert.equal(data.previousComparison?.previous, null);
	assert.equal(data.previousComparison?.diff, null);
	assert.equal(data.previousComparison?.target.id, 'mem_deleted');
	assert.ok(requested.includes('/v1/memories/agent/mem_deleted'));
});

test('loadMemoryReader ignores ?compare=previous when memory has no predecessor', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		return {
			category: 'agent',
			id: 'mem_root',
			document: 'Oldest revision',
			metadata: { lifecycle_status: 'active' }
		} as T;
	};

	const data = await loadMemoryReader(get, 'agent', 'mem_root', params('compare=previous'));
	assert.deepEqual(requested, ['/v1/memories/agent/mem_root', '/v1/memories/agent/mem_root/related']);
	assert.equal(data.comparePrevious, true);
	assert.equal(data.previousComparison, null);
	assert.equal(data.includeInactiveRelated, false);
});

test('loadMemoryReader forwards include_inactive=true to /related and hydrates inactive outgoing and incoming memories', async () => {
	const requested: string[] = [];
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		requested.push(path);
		if (path === '/v1/memories/agent/mem-1/related?include_inactive=true') {
			return {
				related_to: [
					{
						category: 'agent',
						id: 'mem-old-out',
						document: 'Archived architecture note with full preview.',
						lifecycle_status: 'archived',
						recorded_at: '2026-11-10T10:00:00Z',
						provenance: 'codex'
					}
				],
				referenced_by: [
					{
						category: 'agent',
						id: 'mem-sup-in',
						document: 'Superseded decision that cites mem-1.',
						lifecycle_status: 'superseded',
						recorded_at: '2026-11-12T10:00:00Z',
						provenance: 'claude'
					}
				],
				truncated: false
			} as T;
		}
		return {
			category: 'agent',
			id: 'mem-1',
			document: 'Primary active memory.',
			metadata: { lifecycle_status: 'active', related_to: JSON.stringify(['agent/mem-old-out']) }
		} as T;
	};

	const data = await loadMemoryReader(get, 'agent', 'mem-1', params('include_inactive=true'));
	assert.equal(data.includeInactiveRelated, true);
	assert.deepEqual(requested, [
		'/v1/memories/agent/mem-1',
		'/v1/memories/agent/mem-1/related?include_inactive=true'
	]);
	const relatedResult = await data.relatedStream;
	assert.equal(relatedResult?.relatedUnavailable, false);
	assert.equal(relatedResult?.related?.relatedTo.length, 1);
	assert.equal(relatedResult?.related?.relatedTo[0].lifecycleStatus, 'archived');
	assert.equal(
		relatedResult?.related?.relatedTo[0].document,
		'Archived architecture note with full preview.'
	);
	assert.equal(relatedResult?.related?.referencedBy.length, 1);
	assert.equal(relatedResult?.related?.referencedBy[0].lifecycleStatus, 'superseded');
	assert.equal(
		relatedResult?.related?.referencedBy[0].document,
		'Superseded decision that cites mem-1.'
	);

	// Also supports related_inactive=true alias
	requested.length = 0;
	const aliasData = await loadMemoryReader(get, 'agent', 'mem-1', params('related_inactive=true'));
	assert.equal(aliasData.includeInactiveRelated, true);
	assert.deepEqual(requested, [
		'/v1/memories/agent/mem-1',
		'/v1/memories/agent/mem-1/related?include_inactive=true'
	]);
});

test('loadMemoryDocument and loadMemoryReaderControls match loadMemoryReader and isolate primary vs query-dependent calls', async () => {
	const docRequested: string[] = [];
	const controlsRequested: string[] = [];
	const combinedRequested: string[] = [];

	const makeGet = (log: string[]): GatewayGet => async <T>(path: string): Promise<T> => {
		log.push(path);
		if (path === '/v1/memories/emails/e-split') {
			return {
				category: 'emails',
				id: 'e-split',
				document: 'Primary email body',
				metadata: {
					subject: 'Split loader test',
					sender: 'Alice <alice@example.com>',
					recorded_at: '2026-12-10T09:00:00Z',
					lifecycle_status: 'active',
					supersedes_category: 'emails',
					supersedes_id: 'e-prev',
					related_to: JSON.stringify(['agent/a-1'])
				}
			} as T;
		}
		if (path === '/v1/memories/emails/e-prev') {
			return {
				category: 'emails',
				id: 'e-prev',
				document: 'Previous email body',
				metadata: { lifecycle_status: 'archived' }
			} as T;
		}
		if (path.endsWith('/attachments')) {
			return { attachments: [{ index: 0, name: 'spec.pdf', size: 128 }] } as T;
		}
		if (path.includes('/history')) {
			return {
				items: [{ category: 'emails', id: 'e-prev', lifecycle_status: 'archived', summary: 'Prev' }],
				requested_index: 1,
				head: { category: 'emails', id: 'e-split', lifecycle_status: 'active' }
			} as T;
		}
		if (path.includes('/thread')) {
			return {
				total: 20,
				partial: false,
				messages: [{ id: 'e-old', document: 'Old reply', metadata: { subject: 'Re: Split' } }]
			} as T;
		}
		if (path.includes('/related')) {
			return { related_to: [], referenced_by: [], truncated: false } as T;
		}
		throw new Error(`Unexpected path: ${path}`);
	};

	const doc = await loadMemoryDocument(makeGet(docRequested), 'emails', 'e-split', true);
	assert.deepEqual(docRequested, [
		'/v1/memories/emails/e-split',
		'/v1/memories/emails/e-split/attachments',
		'/v1/memories/emails/e-split/history?include_start=false&supersedes_category=emails&supersedes_id=e-prev'
	]);

	// Query-only navigation (thread pagination + include_inactive) does not invoke lazy memory loader or primary endpoints.
	let memoryResolverCalls = 0;
	const lazyMemory = async () => {
		memoryResolverCalls += 1;
		return doc.memory;
	};
	const controlsNoCompare = await loadMemoryReaderControls(
		makeGet(controlsRequested),
		'emails',
		'e-split',
		params('thread_offset=10&include_inactive=true'),
		{ related: true, memory: lazyMemory }
	);
	assert.equal(memoryResolverCalls, 0, 'lazy memory resolver must not run without ?compare=previous');
	assert.deepEqual(controlsRequested, [
		'/v1/memories/emails/e-split/thread?limit=10&offset=10',
		'/v1/memories/emails/e-split/related?include_inactive=true'
	]);
	assert.equal(controlsNoCompare.includeInactiveRelated, true);
	assert.equal(controlsNoCompare.comparePrevious, false);
	assert.equal(controlsNoCompare.previousComparison, null);

	// With ?compare=previous, lazy memory resolver runs and output matches loadMemoryReader.
	controlsRequested.length = 0;
	const controlsCompare = await loadMemoryReaderControls(
		makeGet(controlsRequested),
		'emails',
		'e-split',
		params('thread_offset=10&include_inactive=true&compare=previous'),
		{ related: true, memory: lazyMemory }
	);
	assert.equal(memoryResolverCalls, 1, 'lazy memory resolver should run once for ?compare=previous');

	const combined = await loadMemoryReader(
		makeGet(combinedRequested),
		'emails',
		'e-split',
		params('thread_offset=10&include_inactive=true&compare=previous'),
		true,
		true
	);

	const splitResolved = {
		...doc,
		...controlsCompare,
		attachmentsStream: await doc.attachmentsStream,
		historyStream: await doc.historyStream,
		threadStream: await controlsCompare.threadStream,
		relatedStream: await controlsCompare.relatedStream
	};
	const combinedResolved = {
		...combined,
		attachmentsStream: await combined.attachmentsStream,
		historyStream: await combined.historyStream,
		threadStream: await combined.threadStream,
		relatedStream: await combined.relatedStream
	};
	assert.deepEqual(splitResolved, combinedResolved);
});

test('loadMemoryDocument and loadMemoryReaderControls preserve degraded error flags on gateway failures', async () => {
	const failingSecondary: GatewayGet = async <T>(path: string): Promise<T> => {
		if (path === '/v1/memories/emails/e-fail') {
			return {
				category: 'emails',
				id: 'e-fail',
				document: 'Still readable',
				metadata: {
					subject: 'Degraded test',
					lifecycle_status: 'active',
					supersedes_id: 'e-missing'
				}
			} as T;
		}
		throw new Error(`gateway 503 for ${path}`);
	};

	const doc = await loadMemoryDocument(failingSecondary, 'emails', 'e-fail', true);
	const controls = await loadMemoryReaderControls(
		failingSecondary,
		'emails',
		'e-fail',
		params('compare=previous'),
		{ related: true, memory: async () => doc.memory }
	);

	assert.deepEqual(await doc.attachmentsStream, { attachments: [], attachmentsUnavailable: true });
	assert.deepEqual(await doc.historyStream, { history: null, historyUnavailable: true });
	assert.deepEqual(await controls.threadStream, { thread: null, threadUnavailable: true });
	assert.deepEqual(await controls.relatedStream, { related: null, relatedUnavailable: true });
	assert.equal(controls.previousComparison?.unavailable, true);
	assert.equal(controls.previousComparison?.previous, null);
	assert.equal(controls.previousComparison?.diff, null);
});

test('loadMemoryReaderControls forwards options.signal to /thread and /related and catches AbortError cleanly', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => {
		unhandled.push(reason);
	};
	process.on('unhandledRejection', onUnhandled);

	try {
		const controller = new AbortController();
		const receivedSignals = new Map<string, AbortSignal | undefined>();
		const get: GatewayGet = <T>(path: string, options?: { signal?: AbortSignal }): Promise<T> => {
			receivedSignals.set(path, options?.signal);
			return new Promise<T>((_resolve, reject) => {
				const onAbort = () => reject(new DOMException('Aborted', 'AbortError'));
				if (options?.signal?.aborted) {
					onAbort();
					return;
				}
				options?.signal?.addEventListener('abort', onAbort, { once: true });
			});
		};

		const controls = await loadMemoryReaderControls(get, 'emails', 'e-abort', params(), {
			related: true,
			signal: controller.signal
		});

		assert.equal(
			receivedSignals.get('/v1/memories/emails/e-abort/thread?limit=10&offset=0'),
			controller.signal
		);
		assert.equal(receivedSignals.get('/v1/memories/emails/e-abort/related'), controller.signal);

		controller.abort();

		assert.deepEqual(await controls.threadStream, { thread: null, threadUnavailable: true });
		assert.deepEqual(await controls.relatedStream, { related: null, relatedUnavailable: true });
		await new Promise((resolve) => setTimeout(resolve, 10));
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});
