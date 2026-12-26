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
	assert.deepEqual(requested, ['/v1/memories/agent/a1', '/v1/memories/agent/a1/related']);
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
		'/v1/memories/emails/e1/related',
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

test('loadMemoryReader rejects malformed email responses and uses only the requested ID for parallel reads', async () => {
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
	assert.deepEqual(requested, [
		'/v1/memories/emails/e1',
		'/v1/memories/emails/e1/thread?limit=10&offset=0',
		'/v1/memories/emails/e1/attachments'
	]);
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
		'/v1/memories/emails/e1/thread?limit=10&offset=0',
		'/v1/memories/emails/e1/related'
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

test('parallel reads use the same validated email ID across all gateway paths', async () => {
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
		'/v1/memories/emails/msg_1-2/thread?limit=10&offset=5',
		'/v1/memories/emails/msg_1-2/attachments',
		'/v1/memories/emails/msg_1-2/related'
	]);
	assert.equal(data.originalPath, '/memories/emails/msg_1-2/original');
	assert.equal(data.attachments[0].href, '/memories/emails/msg_1-2/attachments/0');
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
	assert.equal(defaultData.comparisonStream, null);
	assert.equal(requested.includes('/v1/memories/agent/mem_v1'), false);

	// Opt-in ?compare=previous streams predecessor fetch and computes diff
	requested.length = 0;
	const compareData = await loadMemoryReader(get, 'agent', 'mem_v2', params('compare=previous'));
	assert.equal(compareData.comparePrevious, true);
	assert.ok(requested.includes('/v1/memories/agent/mem_v1'));
	assert.ok(compareData.comparisonStream instanceof Promise, 'compare=previous should return a streamed comparison promise');
	const comparison = await compareData.comparisonStream;
	assert.equal(comparison.unavailable, false);
	assert.equal(comparison.target.id, 'mem_v1');
	assert.equal(comparison.diff?.identical, false);
	assert.equal(comparison.diff?.addedCount, 1);
	assert.equal(comparison.diff?.removedCount, 1);
	assert.ok(
		comparison.diff?.lines.some(
			(line) => line.kind === 'removed' && line.text === 'Rotate every 90 days.'
		)
	);
	assert.ok(
		comparison.diff?.lines.some(
			(line) => line.kind === 'added' && line.text === 'Rotate every 30 days.'
		)
	);
});

test('loadMemoryReader resolves before predecessor fetch settles under ?compare=previous', async () => {
	let releasePredecessor!: () => void;
	const predecessorGate = new Promise<void>((resolve) => {
		releasePredecessor = resolve;
	});

	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		if (path.includes('/history')) {
			return { items: [], requested_index: 0, head: null } as T;
		}
		if (path.includes('/related')) {
			return { related_to: [], referenced_by: [], truncated: false } as T;
		}
		if (path === '/v1/memories/agent/mem_v1') {
			await predecessorGate;
			return {
				category: 'agent',
				id: 'mem_v1',
				document: 'Rotate every 90 days.',
				metadata: { lifecycle_status: 'archived' }
			} as T;
		}
		return {
			category: 'agent',
			id: 'mem_v2',
			document: 'Rotate every 30 days.',
			metadata: {
				lifecycle_status: 'active',
				supersedes_category: 'agent',
				supersedes_id: 'mem_v1'
			}
		} as T;
	};

	const data = await loadMemoryReader(get, 'agent', 'mem_v2', params('compare=previous'));
	assert.equal(data.memory.document, 'Rotate every 30 days.');
	assert.equal(data.comparePrevious, true);
	assert.ok(data.comparisonStream instanceof Promise, 'comparisonStream should be a Promise');

	let settled = false;
	const tracked = data.comparisonStream.then((res) => {
		settled = true;
		return res;
	});
	await Promise.resolve();
	assert.equal(settled, false, 'comparisonStream must not block loadMemoryReader before predecessor settles');

	releasePredecessor();
	const comparison = await tracked;
	assert.equal(comparison.unavailable, false);
	assert.equal(comparison.target.id, 'mem_v1');
	assert.equal(comparison.diff?.addedCount, 1);
	assert.equal(comparison.diff?.removedCount, 1);
});

test('loadMemoryReader degrades gracefully when predecessor is missing or unavailable under ?compare=previous', async () => {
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
		assert.ok(data.comparisonStream instanceof Promise);
		const comparison = await data.comparisonStream;
		assert.equal(comparison.unavailable, true);
		assert.equal(comparison.previous, null);
		assert.equal(comparison.diff, null);
		assert.equal(comparison.target.id, 'mem_deleted');
		assert.ok(requested.includes('/v1/memories/agent/mem_deleted'));
		await new Promise((resolve) => setTimeout(resolve, 10));
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});

test('loadMemoryReader resolves mismatched predecessor response to unavailable inside comparisonStream', async () => {
	const get: GatewayGet = async <T>(path: string): Promise<T> => {
		if (path.includes('/history')) {
			return { items: [], requested_index: 0, head: null } as T;
		}
		if (path === '/v1/memories/agent/mem_v1') {
			return {
				category: 'agent',
				id: 'wrong_id',
				document: 'Wrong document',
				metadata: { lifecycle_status: 'archived' }
			} as T;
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

	const data = await loadMemoryReader(get, 'agent', 'mem_v2', params('compare=previous'));
	assert.ok(data.comparisonStream instanceof Promise);
	const comparison = await data.comparisonStream;
	assert.equal(comparison.unavailable, true);
	assert.equal(comparison.previous, null);
	assert.equal(comparison.diff, null);
	assert.equal(comparison.target.id, 'mem_v1');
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
	assert.equal(data.comparisonStream, null);
});
