import assert from 'node:assert/strict';
import test from 'node:test';
import { draftTrackedWork, dueDateLabel, followUpMessage, isWorkEditable, parseEvidencePointers, summarizeTrackedWork, trackedWorkKind } from './radar-work.ts';

test('isWorkEditable excludes terminal and reviewed work', () => {
	assert.equal(isWorkEditable('open'), true);
	assert.equal(isWorkEditable('blocked'), true);
	for (const status of ['done', 'completed', 'cancelled', 'archived', 'accepted', 'rejected']) {
		assert.equal(isWorkEditable(status), false);
	}
});

test('trackedWorkKind mirrors the backend accept mapping', () => {
	assert.equal(trackedWorkKind('commitment'), 'commitment');
	assert.equal(trackedWorkKind('follow_up'), 'task');
	assert.equal(trackedWorkKind('unknown'), 'task');
	assert.equal(trackedWorkKind(null), 'task');
	assert.equal(trackedWorkKind(undefined), 'task');
});

test('draftTrackedWork previews kind, title, open status, and evidence pointers', () => {
	const draft = draftTrackedWork({
		kind: 'commitment',
		title: 'Send the renewal summary',
		evidence: [
			{ category: 'emails', id: 'msg-1' },
			{ category: 'documents', id: 42 },
			{ category: '', id: 'skip-me' },
			{ id: 'no-category' },
			'not-an-object'
		]
	});
	assert.equal(draft.kind, 'commitment');
	assert.equal(draft.kindLabel, 'Commitment');
	assert.equal(draft.title, 'Send the renewal summary');
	assert.equal(draft.statusLabel, 'Open');
	assert.deepEqual(draft.evidencePointers, ['emails:msg-1', 'documents:42']);
});

test('draftTrackedWork maps follow-ups to tasks and falls back safely', () => {
	const draft = draftTrackedWork({ kind: 'follow_up', title: '  ', evidence: { signals: ['x'] } });
	assert.equal(draft.kindLabel, 'Task');
	assert.equal(draft.title, 'Untitled');
	assert.deepEqual(draft.evidencePointers, []);
});

test('summarizeTrackedWork accepts a well-formed accept result', () => {
	const summary = summarizeTrackedWork({
		id: 'work-1',
		kind: 'commitment',
		title: 'Send the renewal summary',
		status: 'open',
		version: 1
	});
	assert.deepEqual(summary, {
		id: 'work-1',
		title: 'Send the renewal summary',
		kind: 'commitment',
		kindLabel: 'Commitment',
		status: 'open'
	});
});

test('summarizeTrackedWork returns null when creation cannot be confirmed', () => {
	assert.equal(summarizeTrackedWork(null), null);
	assert.equal(summarizeTrackedWork(undefined), null);
	assert.equal(summarizeTrackedWork('work-1'), null);
	assert.equal(summarizeTrackedWork({}), null);
	assert.equal(summarizeTrackedWork({ title: '   ' }), null);
});

test('dueDateLabel labels overdue, today, future, and invalid dates', () => {
	assert.equal(dueDateLabel('2026-12-17', '2026-12-18'), 'Overdue');
	assert.equal(dueDateLabel('2026-12-18', '2026-12-18'), 'Due today');
	assert.equal(dueDateLabel('2026-12-19', '2026-12-18'), 'Due 2026-12-19');
	assert.equal(dueDateLabel('2026-12-19T09:00:00Z', '2026-12-18'), 'Due 2026-12-19');
	assert.equal(dueDateLabel('', '2026-12-18'), null);
	assert.equal(dueDateLabel('not-a-date', '2026-12-18'), null);
	assert.equal(dueDateLabel(undefined, '2026-12-18'), null);
	assert.equal(dueDateLabel('2026-12-19', 'not-a-date'), null);
});

test('follow-up composes both fields with the work context', () => {
	const draft = followUpMessage({title:'I will review the renewal.', next_step:'Check the revised terms.', due_date:'2027-01-15'});
	assert.equal(draft.subject, 'Follow-up: review the renewal');
	assert.match(draft.body, /Check the revised terms/);
	assert.match(draft.body, /2027-01-15/);
	assert.match(followUpMessage({title:'Deposit'}).body, /where things stand/);
});

test('parseEvidencePointers normalizes strings and objects into deduplicated safe memory links', () => {
	const links = parseEvidencePointers([
		'emails:msg-1',
		' documents : doc_4 ',
		{ category: 'obsidian', id: 'renewal-notes' },
		{ category: 'agent', id: 42 },
		{ category: 'code', id: 'repo_1' },
		'emails:msg-1',
		{ category: 'documents', id: 'doc_4' }
	]);
	assert.deepEqual(links, [
		{ category: 'emails', id: 'msg-1', label: 'emails:msg-1', href: '/memories/emails/msg-1' },
		{ category: 'documents', id: 'doc_4', label: 'documents:doc_4', href: '/memories/documents/doc_4' },
		{ category: 'obsidian', id: 'renewal-notes', label: 'obsidian:renewal-notes', href: '/memories/obsidian/renewal-notes' },
		{ category: 'agent', id: '42', label: 'agent:42', href: '/memories/agent/42' },
		{ category: 'code', id: 'repo_1', label: 'code:repo_1', href: '/memories/code/repo_1' }
	]);
});

test('parseEvidencePointers rejects unsafe IDs, URLs, non-allowlisted categories, and malformed entries', () => {
	const links = parseEvidencePointers([
		'https://evil.example/phish',
		'javascript:alert(1)',
		'contacts:person-1',
		'calendar:evt-1',
		'emails:../secret',
		'documents:doc/nested',
		'obsidian:note with spaces',
		'emails:a:b',
		':missing-category',
		'emails:',
		{ category: 'contacts', id: 'person-1' },
		{ category: 'emails', id: '../escape' },
		{ category: 'emails', id: '' },
		{ category: 'emails', id: Number.NaN },
		null,
		undefined,
		123
	]);
	assert.deepEqual(links, []);
	assert.deepEqual(parseEvidencePointers(null), []);
	assert.deepEqual(parseEvidencePointers('emails:msg-1'), []);
});
