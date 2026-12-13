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
			preview: { to: 'alice@example.com', subject: 'Draft subject', body: 'Draft body', version: 'v3', draft_id: 'draft-9' }
		},
		calls
	);

	const data = await loadMailPage(post, params('draft_id=draft-9'));
	assert.deepEqual(calls[calls.length - 1], ['preview', { account: 'work', draft_id: 'draft-9' }]);
	assert.equal(data.preview?.version, 'v3');
	assert.equal(data.previewError, null);
	assert.deepEqual(data.compose, {
		to: 'alice@example.com',
		subject: 'Draft subject',
		body: 'Draft body',
		reply_to_id: '',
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
