import assert from 'node:assert/strict';
import test from 'node:test';
import {
	accountsPayload,
	applyMailMessageDeltas,
	archivePayload,
	draftPayload,
	extractEmailAddress,
	flagPayload,
	firstPageHref,
	historyPayload,
	isAllMailFolder,
	isArchiveFolder,
	isDraftsFolder,
	isSameMailFolder,
	isSingleEmailAddress,
	listPayload,
	MAIL_HISTORY_LIMIT,
	mailHref,
	movePayload,
	nextPageHref,
	newMailRequestId,
	normalizeAccounts,
	normalizeFlags,
	normalizeHistory,
	normalizeHistoryEntry,
	normalizeList,
	normalizePreview,
	normalizeWriteResult,
	parseMailParams,
	prependHistoryAction,
	previewPayload,
	replyHrefForMessage,
	replySubject,
	sendPayload,
	undoPayload,
	validateDraftInput
} from './mail.ts';

const params = (value = '') => new URLSearchParams(value);

test('parseMailParams defaults, clamps limit, and parses before_uid', () => {
	assert.deepEqual(parseMailParams(params()), {
		account: null,
		folder: 'INBOX',
		limit: 20,
		before_uid: null,
		draft_id: '',
		reply_to_id: '',
		to: '',
		subject: ''
	});
	const parsed = parseMailParams(params('account=work&folder=Archive&limit=999&before_uid=41&draft_id=d1&reply_to_id=e1'));
	assert.equal(parsed.account, 'work');
	assert.equal(parsed.folder, 'Archive');
	assert.equal(parsed.limit, 50);
	assert.equal(parsed.before_uid, 41);
	assert.equal(parsed.draft_id, 'd1');
	assert.equal(parsed.reply_to_id, 'e1');
	assert.equal(parseMailParams(params('limit=0')).limit, 1);
	assert.equal(parseMailParams(params('before_uid=-3')).before_uid, null);
	assert.equal(parseMailParams(params('before_uid=abc')).before_uid, null);
});

test('payload builders match the gateway contract and omit empty optionals', () => {
	assert.deepEqual(accountsPayload(), {});
	assert.deepEqual(listPayload({ account: 'work', folder: 'INBOX', limit: 20, before_uid: null }), {
		account: 'work',
		folder: 'INBOX',
		limit: 20
	});
	assert.deepEqual(listPayload({ account: 'work', folder: 'INBOX', limit: 500, before_uid: 41 }), {
		account: 'work',
		folder: 'INBOX',
		limit: 50,
		before_uid: 41
	});
	assert.deepEqual(archivePayload({ account: 'w', request_id: 'r1', memory_id: 'e1' }), {
		account: 'w',
		request_id: 'r1',
		memory_id: 'e1'
	});
	assert.deepEqual(movePayload({ account: 'w', request_id: 'r2', memory_id: 'e1', folder: 'Archive' }), {
		account: 'w',
		request_id: 'r2',
		memory_id: 'e1',
		folder: 'Archive'
	});
	assert.deepEqual(flagPayload({ account: 'w', request_id: 'r3', memory_id: 'e1', flag: 'seen', enabled: false }), {
		account: 'w',
		request_id: 'r3',
		memory_id: 'e1',
		flag: 'seen',
		enabled: false
	});
	assert.deepEqual(historyPayload({ limit: 20 }), { limit: 20 });
	assert.deepEqual(historyPayload({ account: 'w', limit: 5 }), { account: 'w', limit: 5 });
	assert.deepEqual(undoPayload({ account: 'w', request_id: 'r4', action_id: 'a1' }), {
		account: 'w',
		request_id: 'r4',
		action_id: 'a1'
	});
	assert.deepEqual(sendPayload({ account: 'w', request_id: 'r5', draft_id: 'd1', version: 'v2' }), {
		account: 'w',
		request_id: 'r5',
		draft_id: 'd1',
		version: 'v2'
	});
	assert.deepEqual(previewPayload({ account: 'w', draft_id: 'd1' }), { account: 'w', draft_id: 'd1' });
	assert.deepEqual(
		draftPayload({ account: 'w', request_id: 'r6', to: 'a@example.com', subject: 'Hi', body: 'Body' }),
		{ account: 'w', request_id: 'r6', to: 'a@example.com', subject: 'Hi', body: 'Body' }
	);
	assert.deepEqual(
		draftPayload({
			account: 'w',
			request_id: 'r6',
			to: 'a@example.com',
			subject: 'Hi',
			body: 'Body',
			reply_to_id: 'e1',
			draft_id: 'd1'
		}),
		{
			account: 'w',
			request_id: 'r6',
			to: 'a@example.com',
			subject: 'Hi',
			body: 'Body',
			reply_to_id: 'e1',
			draft_id: 'd1'
		}
	);
});

test('normalizers handle flags, indexed vs live messages, history, preview, writes', () => {
	assert.deepEqual(normalizeFlags(['\\Seen', '\\Flagged', 'seen', 42]), ['seen', 'flagged', '42']);

	const list = normalizeList({
		messages: [
			{
				memory_id: 'e1',
				uid: 42,
				subject: 'Indexed',
				sender: 'Alice <alice@example.com>',
				date: '2026-12-12T10:00:00Z',
				flags: ['\\Seen']
			},
			{ memory_id: null, uid: 41, subject: 'Live only', sender: 'Bob', date: 'not-a-date', flags: [] }
		],
		next_before_uid: 41
	});
	assert.equal(list.next_before_uid, 41);
	assert.equal(list.messages[0].href, '/memories/emails/e1');
	assert.equal(list.messages[0].isIndexed, true);
	assert.deepEqual(list.messages[0].flags, ['seen']);
	assert.equal(list.messages[1].href, null);
	assert.equal(list.messages[1].isIndexed, false);
	assert.equal(list.messages[1].memory_id, null);

	assert.deepEqual(normalizeAccounts({ accounts: ['work', 'work', ' personal ', ''] }), ['work', 'personal']);
	assert.deepEqual(normalizeAccounts(null), []);

	const history = normalizeHistory({
		actions: [
			{
				action_id: 'act-1',
				action: 'archive',
				account: 'work',
				status: 'completed',
				created_at: '2026-12-12T11:00:00Z',
				undoable: true
			},
			{ action_id: '', action: 'send', account: 'work', status: 'sent', created_at: null, undoable: false }
		]
	});
	assert.equal(history.length, 1);
	assert.equal(history[0].undoable, true);
	assert.ok(history[0].createdLabel?.includes('2026'));

	assert.deepEqual(
		normalizePreview({ to: 'a@example.com', subject: 'S', body: 'B', version: 'v3', draft_id: 'd9' }),
		{ to: 'a@example.com', subject: 'S', body: 'B', version: 'v3', draft_id: 'd9' }
	);
	assert.deepEqual(normalizeWriteResult({ status: 'completed', action_id: 'a1', draft_id: 'd1', version: 'v1' }), {
		status: 'completed',
		action_id: 'a1',
		draft_id: 'd1',
		version: 'v1'
	});
	assert.deepEqual(normalizeWriteResult({}), { status: null, action_id: null, draft_id: null, version: null });
});

test('recipient validation, reply helpers, and hrefs', () => {
	assert.equal(isSingleEmailAddress('alice@example.com'), true);
	assert.equal(isSingleEmailAddress('alice@example.com, bob@example.com'), false);
	assert.equal(isSingleEmailAddress('Alice <alice@example.com>'), false);
	assert.equal(isSingleEmailAddress(''), false);
	assert.equal(isSingleEmailAddress('not-an-email'), false);

	assert.equal(validateDraftInput({ to: 'a@example.com', subject: 'Hi', body: 'Body' }), null);
	assert.match(validateDraftInput({ to: 'a@b@c', subject: 'Hi', body: 'Body' }) ?? '', /exactly one/);
	assert.match(validateDraftInput({ to: 'a@example.com', subject: ' ', body: 'Body' }) ?? '', /Subject/);
	assert.match(validateDraftInput({ to: 'a@example.com', subject: 'Hi', body: ' ' }) ?? '', /body/);

	assert.equal(extractEmailAddress('Alice <alice@example.com>'), 'alice@example.com');
	assert.equal(extractEmailAddress('Bob'), '');
	assert.equal(replySubject('Hello'), 'Re: Hello');
	assert.equal(replySubject('Re: Hello'), 'Re: Hello');

	const base = parseMailParams(params('account=work&folder=Archive&limit=10'));
	assert.equal(nextPageHref(base, 41), '/mail?account=work&folder=Archive&limit=10&before_uid=41');
	assert.equal(nextPageHref(base, null), null);
	assert.equal(firstPageHref({ ...base, before_uid: 41 }), '/mail?account=work&folder=Archive&limit=10');
	assert.equal(mailHref({ account: 'work' }), '/mail?account=work');

	const list = normalizeList({
		messages: [
			{ memory_id: 'e1', uid: 1, subject: 'Hello', sender: 'Alice <alice@example.com>', date: null, flags: [] },
			{ memory_id: null, uid: 2, subject: 'Live', sender: 'Bob <bob@example.com>', date: null, flags: [] }
		],
		next_before_uid: null
	});
	const reply = replyHrefForMessage(list.messages[0], base);
	assert.ok(reply?.includes('reply_to_id=e1'));
	assert.ok(reply?.includes('to=alice%40example.com'));
	assert.ok(reply?.includes('subject=Re%3A+Hello'));
	assert.equal(replyHrefForMessage(list.messages[1], base), null);
});

test('request IDs are unique strings', () => {
	const a = newMailRequestId('mail-send');
	const b = newMailRequestId('mail-send');
	assert.ok(a.startsWith('mail-send-'));
	assert.notEqual(a, b);
});

test('isDraftsFolder matches Drafts, DRAFT, and /drafts or .drafts paths case-insensitively', () => {
	for (const folder of [
		'Drafts',
		'drafts',
		'DRAFTS',
		'  Drafts  ',
		'DRAFT',
		'draft',
		'[Gmail]/Drafts',
		'[Gmail]/drafts',
		'INBOX/Drafts',
		'INBOX.Drafts',
		'INBOX.DRAFTS'
	]) {
		assert.equal(isDraftsFolder(folder), true, `expected ${folder} to match drafts folder`);
	}

	for (const folder of ['INBOX', 'Archive', 'Sent', 'Trash', 'MyDrafts', 'Drafts/Sub', 'Drafts2', '', null, undefined]) {
		assert.equal(isDraftsFolder(folder), false, `expected ${String(folder)} not to match drafts folder`);
	}
});

test('prependHistoryAction deduplicates by action_id and caps length at MAIL_HISTORY_LIMIT', () => {
	const existing = Array.from({ length: MAIL_HISTORY_LIMIT }, (_, i) =>
		normalizeHistoryEntry({
			action_id: `act-${i + 1}`,
			action: 'draft',
			account: 'work',
			status: 'completed',
			created_at: '2026-12-12T10:00:00Z',
			undoable: false,
			draft_id: `draft-${i + 1}`
		})!
	);

	const fresh = normalizeHistoryEntry({
		action_id: 'act-new',
		action: 'draft',
		account: 'work',
		status: 'completed',
		created_at: '2026-12-12T12:00:00Z',
		undoable: false,
		draft_id: 'draft-new'
	});
	assert.ok(fresh);
	assert.equal(fresh.undoable, false);
	assert.equal(fresh.draft_id, 'draft-new');

	const prepended = prependHistoryAction(existing, fresh);
	assert.equal(prepended.length, MAIL_HISTORY_LIMIT);
	assert.equal(prepended[0].action_id, 'act-new');
	assert.equal(prepended[MAIL_HISTORY_LIMIT - 1].action_id, `act-${MAIL_HISTORY_LIMIT - 1}`);

	// Deduplicates existing action_id and moves updated entry to the front.
	const duplicate = normalizeHistoryEntry({
		action_id: 'act-5',
		action: 'draft',
		account: 'work',
		status: 'saved',
		created_at: '2026-12-12T12:05:00Z',
		undoable: false,
		draft_id: 'draft-5-updated'
	});
	const deduped = prependHistoryAction(existing, duplicate);
	assert.equal(deduped.length, MAIL_HISTORY_LIMIT);
	assert.equal(deduped[0].action_id, 'act-5');
	assert.equal(deduped[0].draft_id, 'draft-5-updated');
	assert.equal(deduped.filter((item) => item.action_id === 'act-5').length, 1);

	// Ignores null/invalid entries while preserving limit.
	assert.equal(prependHistoryAction(existing, null).length, MAIL_HISTORY_LIMIT);
	assert.equal(normalizeHistoryEntry({ action_id: '', action: 'draft' }), null);
});

test('isAllMailFolder, isArchiveFolder, and isSameMailFolder normalize case and separators', () => {
	for (const folder of [
		'All Mail',
		'all mail',
		'  ALL MAIL  ',
		'[Gmail]/All Mail',
		'[Gmail]/all mail',
		'INBOX/All Mail',
		'INBOX.All Mail',
		'INBOX.ALL MAIL'
	]) {
		assert.equal(isAllMailFolder(folder), true, `expected ${folder} to match all mail folder`);
	}
	for (const folder of [
		'INBOX',
		'Archive',
		'Drafts',
		'My All Mail',
		'All Mail/Sub',
		'AllMail',
		'',
		null,
		undefined
	]) {
		assert.equal(isAllMailFolder(folder), false, `expected ${String(folder)} not to match all mail folder`);
	}

	for (const folder of [
		'Archive',
		'archive',
		'ARCHIVE',
		'  Archives  ',
		'All Mail',
		'[Gmail]/All Mail',
		'[Gmail]/Archive',
		'INBOX/Archive',
		'INBOX.Archive',
		'INBOX.Archives'
	]) {
		assert.equal(isArchiveFolder(folder), true, `expected ${folder} to match archive folder`);
	}
	for (const folder of ['INBOX', 'Drafts', 'Sent', 'Trash', 'MyArchive', 'Archive/2026', '', null, undefined]) {
		assert.equal(isArchiveFolder(folder), false, `expected ${String(folder)} not to match archive folder`);
	}

	assert.equal(isSameMailFolder('INBOX', 'inbox'), true);
	assert.equal(isSameMailFolder('  Archive ', 'archive'), true);
	assert.equal(isSameMailFolder('INBOX', 'Archive'), false);
	assert.equal(isSameMailFolder('', ''), false);
});

test('applyMailMessageDeltas toggles flags in place and removes archived or moved rows', () => {
	const base = normalizeList({
		messages: [
			{ memory_id: 'e1', uid: 10, subject: 'One', sender: 'a@example.com', date: null, flags: ['\\Seen'] },
			{ memory_id: 'e2', uid: 9, subject: 'Two', sender: 'b@example.com', date: null, flags: [] }
		],
		next_before_uid: null
	}).messages;

	const afterToggles = applyMailMessageDeltas(
		base,
		[
			{ kind: 'flag', account: 'work', memory_id: 'e1', flag: 'seen', enabled: false },
			{ kind: 'flag', account: 'work', memory_id: 'e1', flag: 'flagged', enabled: true },
			{ kind: 'flag', account: 'work', memory_id: 'e1', flag: 'seen', enabled: true },
			{ kind: 'flag', account: 'other', memory_id: 'e2', flag: 'seen', enabled: true }
		],
		'work'
	);
	assert.deepEqual(afterToggles[0].flags, ['flagged', 'seen']);
	assert.deepEqual(afterToggles[1].flags, [], 'deltas for another account must be ignored');
	assert.deepEqual(base[0].flags, ['seen'], 'base messages array must remain immutable');

	const afterRemove = applyMailMessageDeltas(
		afterToggles,
		[{ kind: 'remove', account: 'work', memory_id: 'e1' }],
		'work'
	);
	assert.deepEqual(
		afterRemove.map((m) => m.memory_id),
		['e2']
	);
});

test('prependHistoryAction marks older entries for the same (account, memory_id) not undoable on triage actions', () => {
	const olderSame = normalizeHistoryEntry({
		action_id: 'act-1',
		action: 'flag',
		account: 'work',
		memory_id: 'e1',
		status: 'completed',
		created_at: '2026-12-12T10:00:00Z',
		undoable: true
	})!;
	const olderOtherMessage = normalizeHistoryEntry({
		action_id: 'act-2',
		action: 'archive',
		account: 'work',
		memory_id: 'e2',
		status: 'completed',
		created_at: '2026-12-12T10:01:00Z',
		undoable: true
	})!;
	const olderOtherAccount = normalizeHistoryEntry({
		action_id: 'act-3',
		action: 'flag',
		account: 'personal',
		memory_id: 'e1',
		status: 'completed',
		created_at: '2026-12-12T10:02:00Z',
		undoable: true
	})!;

	const newerTriage = normalizeHistoryEntry({
		action_id: 'act-4',
		action: 'archive',
		account: 'work',
		memory_id: 'e1',
		status: 'completed',
		created_at: '2026-12-12T10:03:00Z',
		undoable: true
	})!;

	const merged = prependHistoryAction([olderSame, olderOtherMessage, olderOtherAccount], newerTriage);
	assert.equal(merged[0].action_id, 'act-4');
	assert.equal(merged[0].undoable, true);
	assert.equal(merged.find((item) => item.action_id === 'act-1')?.undoable, false);
	assert.equal(merged.find((item) => item.action_id === 'act-2')?.undoable, true);
	assert.equal(merged.find((item) => item.action_id === 'act-3')?.undoable, true);

	// A draft reply targeting memory_id e2 does not clear undoable on triage actions.
	const draftEntry = normalizeHistoryEntry({
		action_id: 'act-5',
		action: 'draft',
		account: 'work',
		memory_id: 'e2',
		draft_id: 'd1',
		status: 'completed',
		created_at: '2026-12-12T10:04:00Z',
		undoable: false
	})!;
	const afterDraft = prependHistoryAction(merged, draftEntry);
	assert.equal(afterDraft.find((item) => item.action_id === 'act-2')?.undoable, true);
});
