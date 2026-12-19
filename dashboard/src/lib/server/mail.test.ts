import assert from 'node:assert/strict';
import test from 'node:test';
import { loadMailPage, type MailPost } from './mail.ts';

const params = (value = '') => new URLSearchParams(value);

function fakePost(responses: Record<string, unknown>, calls: Array<[string, Record<string, unknown>]>) {
	const post: MailPost = async (action, payload) => {
		calls.push([action, payload]);
		if (!(action in responses)) throw new Error(`unexpected action ${action}`);
		const value = responses[action];
		if (value instanceof Error) throw value;
		return value;
	};
	return post;
}

test('loadMailPage selects requested/first account and loads list + history', async () => {
	const calls: Array<[string, Record<string, unknown>]> = [];
	const post = fakePost(
		{
			accounts: { accounts: ['work', 'personal'] },
			list: {
				messages: [
					{
						memory_id: 'e1',
						uid: 42,
						subject: 'Indexed hello',
						sender: 'Alice <alice@example.com>',
						date: '2026-12-12T10:00:00Z',
						flags: ['\\Seen']
					},
					{ memory_id: null, uid: 41, subject: 'Live only', sender: 'Bob <bob@example.com>', date: null, flags: [] }
				],
				next_before_uid: 41
			},
			history: {
				actions: [
					{
						action_id: 'act-1',
						action: 'archive',
						account: 'work',
						status: 'completed',
						created_at: '2026-12-12T11:00:00Z',
						undoable: true
					}
				]
			}
		},
		calls
	);

	const data = await loadMailPage(post, params('folder=Archive&limit=10&before_uid=99'));
	assert.equal(data.account, 'work');
	assert.deepEqual(data.accounts, ['work', 'personal']);
	assert.equal(data.messages[0].href, '/memories/emails/e1');
	assert.equal(data.messages[1].isIndexed, false);
	assert.equal(data.next_before_uid, 41);
	assert.equal(data.history[0].action_id, 'act-1');
	assert.equal(data.backendError, null);
	assert.deepEqual(calls, [
		['accounts', {}],
		['list', { account: 'work', folder: 'Archive', limit: 10, before_uid: 99 }],
		['history', { account: 'work', limit: 20 }]
	]);

	calls.length = 0;
	const personal = await loadMailPage(post, params('account=personal'));
	assert.equal(personal.account, 'personal');
	assert.deepEqual(calls[1], ['list', { account: 'personal', folder: 'INBOX', limit: 20 }]);
});

test('loadMailPage loads a pasted draft preview and prefills compose for editing', async () => {
	const calls: Array<[string, Record<string, unknown>]> = [];
	const post = fakePost(
		{
			accounts: { accounts: ['work'] },
			list: { messages: [], next_before_uid: null },
			history: { actions: [] },
			preview: { to: 'alice@example.com', subject: 'Draft subject', body: 'Draft body', version: 'v3', draft_id: 'draft-9', reply_to_id: '42' }
		},
		calls
	);

	const data = await loadMailPage(post, params('draft_id=draft-9&reply_to_id=999'));
	assert.deepEqual(calls[calls.length - 1], ['preview', { account: 'work', draft_id: 'draft-9' }]);
	assert.equal(data.preview?.version, 'v3');
	assert.equal(data.previewError, null);
	assert.deepEqual(data.compose, {
		to: 'alice@example.com',
		subject: 'Draft subject',
		body: 'Draft body',
		reply_to_id: '42',
		draft_id: 'draft-9'
	});
});

test('loadMailPage degrades when accounts fail and keeps history when list fails', async () => {
	const failing: MailPost = async () => {
		throw Object.assign(new Error('boom'), { status: 503, body: { message: 'Mail backend unavailable' } });
	};
	const down = await loadMailPage(failing, params());
	assert.deepEqual(down.accounts, []);
	assert.deepEqual(down.messages, []);
	assert.equal(down.backendError, 'Mail backend unavailable');

	const calls: Array<[string, Record<string, unknown>]> = [];
	const post = fakePost(
		{
			accounts: { accounts: ['work'] },
			list: new Error('list down'),
			history: { actions: [{ action_id: 'a1', action: 'flag', account: 'work', status: 'completed', created_at: null, undoable: false }] }
		},
		calls
	);
	const degraded = await loadMailPage(post, params());
	assert.deepEqual(degraded.messages, []);
	assert.equal(degraded.history.length, 1);
	assert.equal(degraded.backendError, 'list down');
});

test('loadMailPage with unknown requested account falls back to first account', async () => {
	const calls: Array<[string, Record<string, unknown>]> = [];
	const post = fakePost(
		{
			accounts: { accounts: ['work', 'personal'] },
			list: { messages: [], next_before_uid: null },
			history: { actions: [] }
		},
		calls
	);
	const data = await loadMailPage(post, params('account=missing'));
	assert.equal(data.account, 'work');
});

const MOCK_DELAY_MS = 50;

function delayedPost(
	handler: (action: string, payload: Record<string, unknown>) => unknown,
	delayMs = MOCK_DELAY_MS
) {
	const calls: Array<[string, Record<string, unknown>]> = [];
	const waves: string[][] = [];
	let waveOpen = false;
	let started = 0;
	let settled = 0;

	const post: MailPost = async (action, payload) => {
		calls.push([action, payload]);
		if (!waveOpen) {
			waveOpen = true;
			waves.push([]);
			queueMicrotask(() => {
				waveOpen = false;
			});
		}
		waves[waves.length - 1].push(action);
		started += 1;
		try {
			await new Promise((resolve) => setTimeout(resolve, delayMs));
			const value = handler(action, payload);
			if (value instanceof Error) throw value;
			return value;
		} finally {
			settled += 1;
		}
	};

	return {
		post,
		calls,
		waves,
		counts: () => ({ started, settled })
	};
}

test('loadMailPage runs accounts, list, history, and preview in 1 wave when account is valid', async () => {
	const mock = delayedPost((action, payload) => {
		if (action === 'accounts') return { accounts: ['work', 'personal'] };
		if (action === 'list') {
			return {
				messages: [
					{
						memory_id: 'e1',
						uid: 42,
						subject: 'Draft thread',
						sender: 'Alice <alice@example.com>',
						date: '2026-12-12T10:00:00Z',
						flags: []
					}
				],
				next_before_uid: 41
			};
		}
		if (action === 'history') {
			return {
				actions: [
					{
						action_id: 'act-1',
						action: 'draft',
						account: payload.account,
						status: 'completed',
						created_at: '2026-12-12T11:00:00Z',
						undoable: false
					}
				]
			};
		}
		if (action === 'preview') {
			return {
				to: 'alice@example.com',
				subject: 'Draft subject',
				body: 'Draft body',
				version: 'v3',
				draft_id: payload.draft_id
			};
		}
		throw new Error(`unexpected action ${action}`);
	});

	const startedAt = performance.now();
	const data = await loadMailPage(mock.post, params('account=work&draft_id=draft-9'));
	const elapsedMs = performance.now() - startedAt;

	assert.equal(mock.waves.length, 1);
	assert.deepEqual(mock.waves[0], ['accounts', 'list', 'history', 'preview']);
	assert.ok(elapsedMs < MOCK_DELAY_MS * 1.9, `expected 1-wave latency < 95ms, got ${elapsedMs.toFixed(1)}ms`);
	assert.equal(data.account, 'work');
	assert.equal(data.messages.length, 1);
	assert.equal(data.history.length, 1);
	assert.equal(data.preview?.draft_id, 'draft-9');
	assert.equal(data.compose.subject, 'Draft subject');
	assert.equal(data.backendError, null);
	assert.equal(data.previewError, null);
});

test('loadMailPage runs accounts, list, and history in 1 wave for valid account pagination', async () => {
	const mock = delayedPost((action) => {
		if (action === 'accounts') return { accounts: ['work', 'personal'] };
		if (action === 'list') return { messages: [], next_before_uid: 50 };
		if (action === 'history') return { actions: [] };
		throw new Error(`unexpected action ${action}`);
	});

	const startedAt = performance.now();
	const data = await loadMailPage(mock.post, params('account=work&before_uid=99'));
	const elapsedMs = performance.now() - startedAt;

	assert.equal(mock.waves.length, 1);
	assert.deepEqual(mock.waves[0], ['accounts', 'list', 'history']);
	assert.ok(elapsedMs < MOCK_DELAY_MS * 1.9, `expected 1-wave latency < 95ms, got ${elapsedMs.toFixed(1)}ms`);
	assert.equal(data.account, 'work');
	assert.equal(data.before_uid, 99);
	assert.equal(data.next_before_uid, 50);
	assert.equal(data.backendError, null);
});

test('loadMailPage runs in 2 waves when account is omitted and draft_id is set', async () => {
	const mock = delayedPost((action, payload) => {
		if (action === 'accounts') return { accounts: ['work'] };
		if (action === 'list') return { messages: [], next_before_uid: null };
		if (action === 'history') return { actions: [] };
		if (action === 'preview') {
			return {
				to: 'alice@example.com',
				subject: 'Draft subject',
				body: 'Draft body',
				version: 'v3',
				draft_id: payload.draft_id
			};
		}
		throw new Error(`unexpected action ${action}`);
	});

	const startedAt = performance.now();
	const data = await loadMailPage(mock.post, params('draft_id=draft-9'));
	const elapsedMs = performance.now() - startedAt;

	assert.equal(mock.waves.length, 2);
	assert.deepEqual(mock.waves, [['accounts'], ['list', 'history', 'preview']]);
	assert.ok(elapsedMs < MOCK_DELAY_MS * 2.9, `expected 2-wave latency < 145ms, got ${elapsedMs.toFixed(1)}ms`);
	assert.equal(data.account, 'work');
	assert.equal(data.preview?.draft_id, 'draft-9');
	assert.equal(data.compose.body, 'Draft body');
});

test('loadMailPage settles speculative rejections cleanly when accounts fails', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => unhandled.push(reason);
	process.on('unhandledRejection', onUnhandled);
	try {
		const mock = delayedPost((action) => {
			if (action === 'accounts') {
				return Object.assign(new Error('accounts down'), {
					status: 503,
					body: { message: 'Accounts endpoint unavailable' }
				});
			}
			return new Error(`${action} speculative failure`);
		});

		const data = await loadMailPage(mock.post, params('account=work&draft_id=draft-9'));
		assert.equal(data.backendError, 'Accounts endpoint unavailable');
		assert.deepEqual(data.accounts, []);
		assert.equal(data.account, null);
		assert.equal(data.preview, null);
		assert.equal(data.previewError, null);
		assert.equal(mock.waves.length, 1);
		assert.deepEqual(mock.counts(), { started: 4, settled: 4 });
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});

test('loadMailPage discards rejected speculative calls and falls back cleanly when account is unknown', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => unhandled.push(reason);
	process.on('unhandledRejection', onUnhandled);
	try {
		const mock = delayedPost((action, payload) => {
			if (action === 'accounts') return { accounts: ['work', 'personal'] };
			if (payload.account === 'missing') return new Error(`unknown account for ${action}`);
			if (action === 'list') return { messages: [], next_before_uid: 12 };
			if (action === 'history') {
				return {
					actions: [
						{
							action_id: 'a-work',
							action: 'archive',
							account: 'work',
							status: 'completed',
							created_at: null,
							undoable: true
						}
					]
				};
			}
			if (action === 'preview') {
				return {
					to: 'bob@example.com',
					subject: 'Fallback draft',
					body: 'Body',
					version: 'v2',
					draft_id: payload.draft_id
				};
			}
			throw new Error(`unexpected action ${action}`);
		});

		const data = await loadMailPage(mock.post, params('account=missing&draft_id=draft-9'));
		assert.equal(mock.waves.length, 2);
		assert.deepEqual(mock.waves, [
			['accounts', 'list', 'history', 'preview'],
			['list', 'history', 'preview']
		]);
		assert.equal(data.account, 'work');
		assert.equal(data.next_before_uid, 12);
		assert.equal(data.history[0]?.action_id, 'a-work');
		assert.equal(data.preview?.subject, 'Fallback draft');
		assert.equal(data.backendError, null);
		assert.equal(data.previewError, null);
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});

test('loadMailPage discards speculative calls and sets previewError when accounts list is empty', async () => {
	const mock = delayedPost((action, payload) => {
		if (action === 'accounts') return { accounts: [] };
		if (payload.account === 'work') return new Error(`speculative ${action} rejected`);
		if (action === 'history') {
			return {
				actions: [
					{
						action_id: 'a-global',
						action: 'flag',
						account: '',
						status: 'completed',
						created_at: null,
						undoable: false
					}
				]
			};
		}
		throw new Error(`unexpected action ${action}`);
	});

	const data = await loadMailPage(mock.post, params('account=work&draft_id=draft-9'));
	assert.deepEqual(data.accounts, []);
	assert.equal(data.account, null);
	assert.deepEqual(data.messages, []);
	assert.equal(data.history.length, 1);
	assert.equal(data.history[0].action_id, 'a-global');
	assert.equal(data.preview, null);
	assert.equal(data.previewError, 'Select an account before previewing a draft.');
	assert.equal(data.backendError, null);
});

test('loadMailPage runs accounts, list, and history in 1 wave when account is omitted with matching defaultAccountHint', async () => {
	const mock = delayedPost((action, payload) => {
		if (action === 'accounts') return { accounts: ['work', 'personal'] };
		if (action === 'list') {
			return {
				messages: [
					{
						memory_id: 'e1',
						uid: 42,
						subject: 'Warm default load',
						sender: 'Alice <alice@example.com>',
						date: '2026-12-12T10:00:00Z',
						flags: []
					}
				],
				next_before_uid: 41
			};
		}
		if (action === 'history') {
			return {
				actions: [
					{
						action_id: 'act-1',
						action: 'archive',
						account: payload.account,
						status: 'completed',
						created_at: '2026-12-12T11:00:00Z',
						undoable: true
					}
				]
			};
		}
		throw new Error(`unexpected action ${action}`);
	});

	const startedAt = performance.now();
	const data = await loadMailPage(mock.post, params(), { defaultAccountHint: ' work ' });
	const elapsedMs = performance.now() - startedAt;

	assert.equal(mock.waves.length, 1);
	assert.deepEqual(mock.waves[0], ['accounts', 'list', 'history']);
	assert.ok(elapsedMs < MOCK_DELAY_MS * 1.9, `expected 1-wave latency < 95ms, got ${elapsedMs.toFixed(1)}ms`);
	assert.equal(data.account, 'work');
	assert.equal(data.messages.length, 1);
	assert.equal(data.history.length, 1);
	assert.equal(data.backendError, null);
});

test('loadMailPage runs accounts, list, history, and preview in 1 wave when account is omitted with matching defaultAccountHint and draft_id', async () => {
	const mock = delayedPost((action, payload) => {
		if (action === 'accounts') return { accounts: ['work', 'personal'] };
		if (action === 'list') return { messages: [], next_before_uid: null };
		if (action === 'history') return { actions: [] };
		if (action === 'preview') {
			return {
				to: 'alice@example.com',
				subject: 'Warm draft',
				body: 'Draft body',
				version: 'v3',
				draft_id: payload.draft_id
			};
		}
		throw new Error(`unexpected action ${action}`);
	});

	const startedAt = performance.now();
	const data = await loadMailPage(mock.post, params('draft_id=draft-9'), { defaultAccountHint: 'work' });
	const elapsedMs = performance.now() - startedAt;

	assert.equal(mock.waves.length, 1);
	assert.deepEqual(mock.waves[0], ['accounts', 'list', 'history', 'preview']);
	assert.ok(elapsedMs < MOCK_DELAY_MS * 1.9, `expected 1-wave latency < 95ms, got ${elapsedMs.toFixed(1)}ms`);
	assert.equal(data.account, 'work');
	assert.equal(data.preview?.draft_id, 'draft-9');
	assert.equal(data.compose.subject, 'Warm draft');
	assert.equal(data.backendError, null);
	assert.equal(data.previewError, null);
});

test('loadMailPage ignores blank defaultAccountHint and runs in 2 waves', async () => {
	const mock = delayedPost((action) => {
		if (action === 'accounts') return { accounts: ['work'] };
		if (action === 'list') return { messages: [], next_before_uid: null };
		if (action === 'history') return { actions: [] };
		throw new Error(`unexpected action ${action}`);
	});

	const data = await loadMailPage(mock.post, params(), { defaultAccountHint: '   ' });
	assert.equal(mock.waves.length, 2);
	assert.deepEqual(mock.waves, [['accounts'], ['list', 'history']]);
	assert.equal(data.account, 'work');
});

test('loadMailPage discards speculative calls and falls back in 2 waves when defaultAccountHint is stale', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => unhandled.push(reason);
	process.on('unhandledRejection', onUnhandled);
	try {
		const mock = delayedPost((action, payload) => {
			if (action === 'accounts') return { accounts: ['personal', 'work'] };
			if (payload.account === 'work') return new Error(`stale hint ${action}`);
			if (action === 'list') return { messages: [], next_before_uid: 77 };
			if (action === 'history') {
				return {
					actions: [
						{
							action_id: 'a-personal',
							action: 'archive',
							account: 'personal',
							status: 'completed',
							created_at: null,
							undoable: true
						}
					]
				};
			}
			if (action === 'preview') {
				return {
					to: 'bob@example.com',
					subject: 'Personal draft',
					body: 'Body',
					version: 'v4',
					draft_id: payload.draft_id
				};
			}
			throw new Error(`unexpected action ${action}`);
		});

		const data = await loadMailPage(mock.post, params('draft_id=draft-9'), { defaultAccountHint: 'work' });
		assert.equal(mock.waves.length, 2);
		assert.deepEqual(mock.waves, [
			['accounts', 'list', 'history', 'preview'],
			['list', 'history', 'preview']
		]);
		assert.equal(data.account, 'personal');
		assert.equal(data.next_before_uid, 77);
		assert.equal(data.history[0]?.action_id, 'a-personal');
		assert.equal(data.preview?.subject, 'Personal draft');
		assert.equal(data.backendError, null);
		assert.equal(data.previewError, null);
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});

test('loadMailPage discards speculative defaultAccountHint calls and sets previewError when accounts become empty', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => unhandled.push(reason);
	process.on('unhandledRejection', onUnhandled);
	try {
		const mock = delayedPost((action, payload) => {
			if (action === 'accounts') return { accounts: [] };
			if (payload.account === 'work') return new Error(`speculative ${action} rejected`);
			if (action === 'history') {
				return {
					actions: [
						{
							action_id: 'a-global',
							action: 'flag',
							account: '',
							status: 'completed',
							created_at: null,
							undoable: false
						}
					]
				};
			}
			throw new Error(`unexpected action ${action}`);
		});

		const data = await loadMailPage(mock.post, params('draft_id=draft-9'), { defaultAccountHint: 'work' });
		assert.equal(mock.waves.length, 2);
		assert.deepEqual(mock.waves, [['accounts', 'list', 'history', 'preview'], ['history']]);
		assert.deepEqual(data.accounts, []);
		assert.equal(data.account, null);
		assert.deepEqual(data.messages, []);
		assert.equal(data.history.length, 1);
		assert.equal(data.history[0].action_id, 'a-global');
		assert.equal(data.preview, null);
		assert.equal(data.previewError, 'Select an account before previewing a draft.');
		assert.equal(data.backendError, null);
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});

test('loadMailPage settles speculative defaultAccountHint rejections cleanly when accounts fails', async () => {
	const unhandled: unknown[] = [];
	const onUnhandled = (reason: unknown) => unhandled.push(reason);
	process.on('unhandledRejection', onUnhandled);
	try {
		const mock = delayedPost((action) => {
			if (action === 'accounts') {
				return Object.assign(new Error('accounts down'), {
					status: 503,
					body: { message: 'Accounts endpoint unavailable' }
				});
			}
			return new Error(`${action} speculative failure`);
		});

		const data = await loadMailPage(mock.post, params('draft_id=draft-9'), { defaultAccountHint: 'work' });
		assert.equal(data.backendError, 'Accounts endpoint unavailable');
		assert.deepEqual(data.accounts, []);
		assert.equal(data.account, null);
		assert.equal(data.preview, null);
		assert.equal(data.previewError, null);
		assert.equal(mock.waves.length, 1);
		assert.deepEqual(mock.counts(), { started: 4, settled: 4 });
		assert.deepEqual(unhandled, []);
	} finally {
		process.off('unhandledRejection', onUnhandled);
	}
});
