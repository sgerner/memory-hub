import assert from 'node:assert/strict';
import test from 'node:test';
import {
	buildTimelineHref,
	formatChronicleSubtitle,
	formatValidityWindow,
	memorySourceHref,
	normalizeChronicleItems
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
