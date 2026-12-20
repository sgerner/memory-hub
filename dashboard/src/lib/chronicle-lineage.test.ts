import assert from 'node:assert/strict';
import test from 'node:test';
import {
	buildTimelineHref,
	formatChronicleEmptyMessage,
	formatChronicleSubtitle,
	formatRecordedLabel,
	formatValidityWindow,
	memorySourceHref,
	normalizeChronicleItems,
	normalizeKnownAtCutoff
} from './chronicle-lineage.ts';

test('memorySourceHref validates reader categories and safe IDs', () => {
	assert.equal(memorySourceHref('emails', 'thread-409'), '/memories/emails/thread-409');
	assert.equal(memorySourceHref('documents', 'atlas_review'), '/memories/documents/atlas_review');
	assert.equal(memorySourceHref('calendar', 'evt-1'), null);
	assert.equal(memorySourceHref('emails', '../secret'), null);
	assert.equal(memorySourceHref(null, 'abc'), null);
});

test('formatValidityWindow handles open and closed intervals', () => {
	assert.equal(
		formatValidityWindow('2026-03-14T10:00:00Z', null),
		'Valid 2026-03-14 to present'
	);
	assert.equal(
		formatValidityWindow('2026-03-01T00:00:00Z', '2026-03-14T10:00:00Z'),
		'Valid 2026-03-01 to 2026-03-14'
	);
	assert.equal(formatValidityWindow(null, '2026-03-14'), 'Valid until 2026-03-14');
	assert.equal(formatValidityWindow(null, null), 'Validity window unavailable');
});

test('normalizeChronicleItems sorts newest-first, links supersessions, and deduplicates evidence', () => {
	const items = normalizeChronicleItems([
		{
			assertion_id: 'assert-v1',
			subject: 'Atlas',
			predicate: 'delivery_date',
			value: '2026-03-15',
			valid_from: '2026-03-01T09:00:00Z',
			valid_to: '2026-03-14T15:00:00Z',
			recorded_at: '2026-03-01T09:05:00Z',
			supersedes: null,
			superseded_by: 'assert-v2',
			current: false,
			conflict: false,
			evidence: {
				source: { category: 'documents', id: 'doc-1' },
				text: 'Requested revised document by March 15.',
				references: [{ category: 'documents', id: 'doc-1' }]
			}
		},
		{
			assertion_id: 'assert-v2',
			subject: 'Atlas',
			predicate: 'delivery_date',
			value: '2026-03-20',
			valid_from: '2026-03-14T15:00:00Z',
			valid_to: null,
			recorded_at: '2026-03-14T15:10:00Z',
			supersedes: 'assert-v1',
			superseded_by: null,
			current: true,
			conflict: true,
			source: { category: 'emails', id: 'msg-409' },
			evidence: {
				source: { category: 'emails', id: 'msg-409' },
				text: 'Moved revised document deadline to March 20.',
				references: [
					{ category: 'emails', id: 'msg-409' },
					{ category: 'calendar', id: 'ignored-non-reader' }
				]
			}
		}
	]);

	assert.equal(items.length, 2);
	assert.equal(items[0].id, 'assert-v2');
	assert.equal(items[0].statusLabel, 'Current');
	assert.equal(items[0].conflict, true);
	assert.equal(items[0].heading, 'Atlas · delivery_date — 2026-03-20');
	assert.equal(items[0].validityLabel, 'Valid 2026-03-14 to present');
	assert.deepEqual(items[0].supersedes, { id: 'assert-v1', href: '#chronicle-assert-v1' });
	assert.equal(items[0].supersededBy, null);
	assert.equal(items[0].evidenceText, 'Moved revised document deadline to March 20.');
	assert.deepEqual(items[0].sourceLinks, [
		{ category: 'emails', id: 'msg-409', href: '/memories/emails/msg-409', label: 'emails:msg-409' }
	]);

	assert.equal(items[1].id, 'assert-v1');
	assert.equal(items[1].statusLabel, 'Superseded');
	assert.equal(items[1].conflict, false);
	assert.equal(items[1].validityLabel, 'Valid 2026-03-01 to 2026-03-14');
	assert.equal(items[1].supersedes, null);
	assert.deepEqual(items[1].supersededBy, { id: 'assert-v2', href: '#chronicle-assert-v2' });
});

test('buildTimelineHref omits a single filter while preserving others', () => {
	const filters = {
		person: 'Riley Chen',
		project: 'Atlas',
		query: '',
		category: '',
		as_of: '2026-04-01'
	};
	assert.equal(
		buildTimelineHref(filters, 'person'),
		'/personal?view=Timeline&project=Atlas&as_of=2026-04-01'
	);
	assert.equal(
		buildTimelineHref(filters, 'as_of'),
		'/personal?view=Timeline&person=Riley+Chen&project=Atlas'
	);
});

test('formatChronicleSubtitle reflects count, scope, and as_of date', () => {
	assert.equal(
		formatChronicleSubtitle(2, { person: 'Riley Chen' }, null),
		'2 fact versions for Riley Chen'
	);
	assert.equal(
		formatChronicleSubtitle(1, { person: 'Riley Chen' }, '2026-04-01'),
		'1 fact version for Riley Chen as of 2026-04-01'
	);
	assert.equal(formatChronicleSubtitle(0, {}, '2026-04-01'), '0 fact versions as of 2026-04-01');
});

test('normalizeKnownAtCutoff appends end-of-day UTC for date-only values and preserves full timestamps', () => {
	assert.equal(normalizeKnownAtCutoff('2026-03-31'), '2026-03-31T23:59:59Z');
	assert.equal(normalizeKnownAtCutoff('  2026-03-31  '), '2026-03-31T23:59:59Z');
	assert.equal(normalizeKnownAtCutoff('2026-03-31T12:30:00Z'), '2026-03-31T12:30:00Z');
	assert.equal(normalizeKnownAtCutoff('2026-03-31T23:59:59+00:00'), '2026-03-31T23:59:59+00:00');
	assert.equal(normalizeKnownAtCutoff('   '), null);
	assert.equal(normalizeKnownAtCutoff(null), null);
});

test('formatRecordedLabel and normalizeChronicleItems preserve recording provenance with fallbacks', () => {
	assert.equal(formatRecordedLabel('2026-03-14T15:10:00Z', 'agent'), 'Recorded 2026-03-14 by agent');
	assert.equal(formatRecordedLabel('2026-03-14T15:10:00Z', null), 'Recorded 2026-03-14');
	assert.equal(formatRecordedLabel(null, 'sync-worker'), 'Recorded by sync-worker');
	assert.equal(formatRecordedLabel('', '   '), null);

	const items = normalizeChronicleItems([
		{
			assertion_id: 'v-both',
			subject: 'Atlas',
			predicate: 'delivery_date',
			value: '2026-03-20',
			valid_from: '2026-03-14T15:00:00Z',
			recorded_at: '2026-03-14T15:10:00Z',
			recorded_by: 'agent'
		},
		{
			assertion_id: 'v-date-only',
			subject: 'Atlas',
			predicate: 'owner',
			value: 'Riley',
			valid_from: '2026-03-10T00:00:00Z',
			recorded_at: '2026-03-10T09:00:00Z',
			recorded_by: null
		},
		{
			assertion_id: 'v-actor-only',
			subject: 'Atlas',
			predicate: 'status',
			value: 'active',
			valid_from: '2026-03-05T00:00:00Z',
			recorded_at: null,
			recorded_by: 'sync-worker'
		},
		{
			assertion_id: 'v-none',
			subject: 'Atlas',
			predicate: 'notes',
			value: 'initial',
			valid_from: '2026-03-01T00:00:00Z'
		}
	]);

	assert.equal(items[0].recordedAt, '2026-03-14T15:10:00Z');
	assert.equal(items[0].recordedBy, 'agent');
	assert.equal(items[0].recordedLabel, 'Recorded 2026-03-14 by agent');

	assert.equal(items[1].recordedAt, '2026-03-10T09:00:00Z');
	assert.equal(items[1].recordedBy, null);
	assert.equal(items[1].recordedLabel, 'Recorded 2026-03-10');

	assert.equal(items[2].recordedAt, null);
	assert.equal(items[2].recordedBy, 'sync-worker');
	assert.equal(items[2].recordedLabel, 'Recorded by sync-worker');

	assert.equal(items[3].recordedAt, null);
	assert.equal(items[3].recordedBy, null);
	assert.equal(items[3].recordedLabel, null);
});

test('buildTimelineHref preserves and omits known_at alongside other filters', () => {
	const filters = {
		person: 'Riley',
		project: 'Atlas',
		query: 'deadline',
		category: 'emails',
		as_of: '2026-03-15',
		known_at: '2026-03-31'
	};
	assert.equal(
		buildTimelineHref(filters, 'known_at'),
		'/personal?view=Timeline&person=Riley&project=Atlas&query=deadline&category=emails&as_of=2026-03-15'
	);
	assert.equal(
		buildTimelineHref(filters, 'as_of'),
		'/personal?view=Timeline&person=Riley&project=Atlas&query=deadline&category=emails&known_at=2026-03-31'
	);
	assert.equal(
		buildTimelineHref(filters, 'person'),
		'/personal?view=Timeline&project=Atlas&query=deadline&category=emails&as_of=2026-03-15&known_at=2026-03-31'
	);
});

test('formatChronicleSubtitle and formatChronicleEmptyMessage support knownAt standalone and combined', () => {
	assert.equal(
		formatChronicleSubtitle(1, { person: 'Riley' }, null, '2026-03-31'),
		'1 fact version for Riley known as of 2026-03-31'
	);
	assert.equal(
		formatChronicleSubtitle(2, { person: 'Riley' }, '2026-03-15', '2026-03-31'),
		'2 fact versions for Riley as of 2026-03-15 · known as of 2026-03-31'
	);
	assert.equal(
		formatChronicleSubtitle(0, {}, null, '2026-03-31'),
		'0 fact versions known as of 2026-03-31'
	);

	assert.equal(
		formatChronicleEmptyMessage('2026-04-01', null),
		'No Chronicle facts valid as of 2026-04-01.'
	);
	assert.equal(
		formatChronicleEmptyMessage(null, '2026-03-31'),
		'No Chronicle facts known as of 2026-03-31.'
	);
	assert.equal(
		formatChronicleEmptyMessage('2026-03-15', '2026-03-31'),
		'No Chronicle facts valid as of 2026-03-15 and known as of 2026-03-31.'
	);
	assert.equal(formatChronicleEmptyMessage(null, null), 'No Chronicle facts found.');
});
