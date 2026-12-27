import { MEMORY_CATEGORIES, enabledCategories, isValidMemoryCategory, setMemoryCategories } from './categories.ts';
import { formatProvenance } from './provenance.ts';
import assert from 'node:assert/strict';
import test from 'node:test';
import {
	memoryLifecycleStatus,
	attachmentHref,
	buildProvenanceDetails,
	clip,
	computeLineDiff,
	formatBytes,
	formatHistoryAuditLine,
	hasSupersessionLink,
	isSupersededMemory,
	memoryHref,
	memoryTitle,
	normalizeAttachments,
	normalizeHistory,
	normalizeMemory,
	normalizeRelatedMemories,
	normalizeThread,
	originalHref,
	parseRelatedLinks,
	parseThreadOffset,
	supersededNoticeFor,
	supersessionTarget,
	threadSnippet
} from './memory-reader.ts';

test('builds encoded reader, original and attachment hrefs', () => {
	assert.equal(memoryHref('emails', 'a/b c#1'), '/memories/emails/a%2Fb%20c%231');
	assert.equal(originalHref('code', 'id 1'), '/memories/code/id%201/original');
	assert.equal(attachmentHref('e/1', 2), '/memories/emails/e%2F1/attachments/2');
});

test('parses thread offset with thread_offset preferred and clamping', () => {
	const params = (value: string) => ({ get: (name: string) => new URLSearchParams(value).get(name) });
	assert.equal(parseThreadOffset(params('thread_offset=20&offset=5')), 20);
	assert.equal(parseThreadOffset(params('offset=7')), 7);
	assert.equal(parseThreadOffset(params('thread_offset=-3')), 0);
	assert.equal(parseThreadOffset(params('thread_offset=nope')), 0);
	assert.equal(parseThreadOffset(params('')), 0);
	assert.equal(parseThreadOffset(params('thread_offset=2.9')), 2);
});

test('formats byte sizes', () => {
	assert.equal(formatBytes(0), '0 B');
	assert.equal(formatBytes(512), '512 B');
	assert.equal(formatBytes(2048), '2.0 KB');
	assert.equal(formatBytes(5 * 1024 * 1024), '5.0 MB');
	assert.equal(formatBytes(null), null);
	assert.equal(formatBytes(-1), null);
});

test('title prefers subject/title and falls back to short id', () => {
	assert.equal(memoryTitle({ category: 'emails', id: 'abcdef123456', metadata: { subject: 'Hi there' } }), 'Hi there');
	assert.equal(memoryTitle({ category: 'emails', id: 'abcdef123456', metadata: {} }), 'Email abcdef12');
	assert.equal(memoryTitle({ category: 'agent', id: 'abcdef123456', metadata: {} }), 'Memory abcdef12');
});

test('provenance details are curated, dated and secret-free', () => {
	const details = buildProvenanceDetails({
		category: 'emails',
		id: 'e1',
		document: 'x',
		metadata: {
			subject: 'Deploy Friday',
			sender: 'Alice <alice@example.com>',
			source: 'email',
			github_token: 'CANARY_SECRET',
			api_key: 'CANARY_KEY',
			recorded_at: '2026-12-09T18:30:00Z',
			custom_flag: true,
			nested: { secret: 'nope' }
		}
	});
	const rendered = JSON.stringify(details);
	assert.ok(!rendered.includes('CANARY_SECRET'));
	assert.ok(!rendered.includes('CANARY_KEY'));
	assert.ok(details.some((d) => d.label === 'Subject' && d.value === 'Deploy Friday'));
	assert.ok(details.some((d) => d.label === 'Sender'));
	assert.ok(details.some((d) => d.label === 'Recorded' && d.value.includes('Dec 9, 2026')));
	assert.ok(details.some((d) => d.label === 'custom flag' && d.value === 'yes'));
	assert.ok(!details.some((d) => d.label === 'nested'));
});

test('normalizeMemory tolerates missing fields', () => {
	assert.deepEqual(normalizeMemory(null, 'agent', 'x1'), {
		category: 'agent',
		id: 'x1',
		document: '',
		metadata: {}
	});
	assert.deepEqual(normalizeMemory({ id: 42, document: 7 }, 'agent', 'x1'), {
		category: 'agent',
		id: '42',
		document: '7',
		metadata: {}
	});
});

test('normalizeThread computes pagination and previews', () => {
	const page = normalizeThread(
		{
			total: 25,
			partial: true,
			messages: [
				{
					id: 'm2',
					document: 'second message body',
					metadata: { subject: 'Re: Hi', sender: 'Bob <bob@example.com>', recorded_at: '2026-12-10T00:00:00Z' }
				},
				{ nonsense: true },
				{ id: '', document: '  \t\n\u00A0\uFEFF  ', metadata: { subject: 'Empty' } },
				{ id: 'm1', document: 'current body', metadata: {} }
			]
		},
		10,
		10,
		'm1'
	);
	assert.equal(page.messages.length, 2);
	assert.equal(page.total, 25);
	assert.equal(page.partial, true);
	assert.equal(page.hasPrev, true);
	assert.equal(page.prevOffset, 0);
	assert.equal(page.hasNext, true);
	assert.equal(page.nextOffset, 20);
	assert.equal(page.rangeStart, 11);
	assert.equal(page.rangeEnd, 12);
	assert.equal(page.messages[0].subject, 'Re: Hi');
	assert.equal(page.messages[0].snippet, 'second message body');
	assert.equal(page.messages[0].href, '/memories/emails/m2');
	assert.equal(page.messages[1].isCurrent, true);
	assert.equal(page.messages[1].href, '/memories/emails/m1');
	for (const message of page.messages) {
		assert.equal('document' in message, false);
		assert.equal('metadata' in message, false);
		assert.deepEqual(Object.keys(message).sort(), [
			'dateLabel',
			'href',
			'id',
			'isCurrent',
			'sender',
			'snippet',
			'subject'
		]);
	}

	const last = normalizeThread({ messages: [], total: 25 }, 20, 10, 'm1');
	assert.equal(last.hasNext, false);
	assert.equal(last.hasPrev, true);
	assert.equal(last.rangeStart, 0);

	const unknownTotal = normalizeThread({ messages: [{ id: 'a', document: 'x', metadata: {} }] }, 0, 10, 'z');
	assert.equal(unknownTotal.total, 1);
	assert.equal(unknownTotal.hasNext, false);
});

test('normalizeAttachments filters junk, dedupes and formats', () => {
	const attachments = normalizeAttachments(
		{
			attachments: [
				{ index: 1, name: 'report.pdf', size: 2048, size_exact: true },
				{ index: '0', name: '', size: 'nope' },
				{ index: 1, name: 'dup.pdf', size: 1 },
				{ index: 2, name: 'scan.pdf', size: null, size_exact: false, estimated_size: 2048, encoded_size: 2732 },
				{ index: 3, name: 'mystery.bin', size: null, size_exact: false },
				{ index: -2, name: 'bad.pdf' },
				{ name: 'no-index.pdf', size: 10 },
				'garbage'
			]
		},
		'e/1'
	);
	assert.equal(attachments.length, 4);
	assert.equal(attachments[0].index, 0);
	assert.equal(attachments[0].name, 'Attachment 1');
	assert.equal(attachments[0].href, '/memories/emails/e%2F1/attachments/0');
	assert.equal(attachments[1].name, 'report.pdf');
	assert.equal(attachments[1].size, 2048);
	assert.equal(attachments[1].sizeLabel, '2.0 KB');
	assert.equal(attachments[2].name, 'scan.pdf');
	assert.equal(attachments[2].size, null);
	assert.equal(attachments[2].sizeLabel, '~2.0 KB');
	assert.equal(attachments[3].name, 'mystery.bin');
	assert.equal(attachments[3].size, null);
	assert.equal(attachments[3].sizeLabel, null);
	assert.deepEqual(normalizeAttachments(null, 'e1'), []);
});

test('supersessionTarget uses stored category and falls back to current category', () => {
	assert.deepEqual(
		supersessionTarget(
			{
				category: 'agent',
				metadata: {
					superseded_by_category: 'code',
					superseded_by_id: '4905',
					supersedes_id: '4610'
				}
			},
			'superseded_by'
		),
		{
			category: 'code',
			id: '4905',
			label: 'code / #4905',
			href: '/memories/code/4905'
		}
	);

	assert.deepEqual(
		supersessionTarget(
			{
				category: 'agent',
				metadata: { supersedes_id: '4610' }
			},
			'supersedes'
		),
		{
			category: 'agent',
			id: '4610',
			label: 'agent / #4610',
			href: '/memories/agent/4610'
		}
	);

	assert.equal(
		supersessionTarget({ category: 'agent', metadata: { superseded_by_id: '   ' } }, 'superseded_by'),
		null
	);
});

test('buildProvenanceDetails links supersession targets and promotes audit fields past 12 extra keys', () => {
	const extraMeta: Record<string, unknown> = {};
	for (let i = 1; i <= 15; i += 1) {
		extraMeta[`aaa_extra_${String(i).padStart(2, '0')}`] = `val-${i}`;
	}
	const details = buildProvenanceDetails({
		category: 'agent',
		id: '4821',
		document: 'Old decision',
		metadata: {
			...extraMeta,
			lifecycle_status: 'archived',
			superseded_by_category: 'agent',
			superseded_by_id: '4905',
			supersedes_id: '4610',
			archived_at: '2026-12-11T14:14:00Z',
			archived_by: 'alice',
			archive_reason: 'Superseded by updated proxy configuration',
			forgotten_at: '2026-12-11T15:00:00Z',
			forgotten_by: 'sgerner',
			forget_reason: 'Outdated credential reference',
			restored_at: '2026-12-12T08:00:00Z',
			restored_by: 'dashboard',
			restore_reason: 'Needed for audit comparison'
		}
	});

	const supersededBy = details.find((d) => d.label === 'Superseded by');
	assert.deepEqual(supersededBy, {
		label: 'Superseded by',
		value: 'agent / #4905',
		href: '/memories/agent/4905'
	});

	const supersedes = details.find((d) => d.label === 'Supersedes');
	assert.deepEqual(supersedes, {
		label: 'Supersedes',
		value: 'agent / #4610',
		href: '/memories/agent/4610'
	});

	assert.ok(details.some((d) => d.label === 'Archived' && d.value.includes('Dec 11, 2026')));
	assert.ok(details.some((d) => d.label === 'Archived by' && d.value === 'alice'));
	assert.ok(details.some((d) => d.label === 'Archive reason' && d.value === 'Superseded by updated proxy configuration'));
	assert.ok(details.some((d) => d.label === 'Forgotten' && d.value.includes('Dec 11, 2026')));
	assert.ok(details.some((d) => d.label === 'Forgotten by' && d.value === 'sgerner'));
	assert.ok(details.some((d) => d.label === 'Forget reason' && d.value === 'Outdated credential reference'));
	assert.ok(details.some((d) => d.label === 'Restored' && d.value.includes('Dec 12, 2026')));
	assert.ok(details.some((d) => d.label === 'Restored by' && d.value === 'dashboard'));
	assert.ok(details.some((d) => d.label === 'Restore reason' && d.value === 'Needed for audit comparison'));
	assert.ok(!details.some((d) => d.label === 'superseded by category'));
	assert.ok(!details.some((d) => d.label === 'supersedes category'));
});

test('buildProvenanceDetails promotes project, url, retention, queued_at, and offline_queue_id past 21 enrichment keys', () => {
	const enrichmentMeta: Record<string, unknown> = {
		needs_enrichment: false
	};
	for (let i = 1; i <= 21; i += 1) {
		enrichmentMeta[`enrichment_field_${String(i).padStart(2, '0')}`] = `enriched-${i}`;
	}
	const details = buildProvenanceDetails({
		category: 'agent',
		id: '4821',
		document: 'Enriched agent memory',
		metadata: {
			...enrichmentMeta,
			project: 'memory-hub',
			source: 'codex-hook',
			url: 'https://docs.example.com/memory-hub/recall',
			retention: 'durable',
			queued_at: '2026-12-18T14:15:00Z',
			offline_queue_id: 'oq-9182',
			created_by: 'codex',
			lifecycle_status: 'active',
			workspace: 'primary-dev'
		}
	});

	assert.ok(details.some((d) => d.label === 'Project' && d.value === 'memory-hub'));
	assert.ok(details.some((d) => d.label === 'URL' && d.value === 'https://docs.example.com/memory-hub/recall'));
	assert.ok(details.some((d) => d.label === 'Retention' && d.value === 'durable'));
	assert.ok(details.some((d) => d.label === 'Queued' && d.value.includes('Dec 18, 2026')));
	assert.ok(details.some((d) => d.label === 'Offline queue ID' && d.value === 'oq-9182'));

	const workspaceIdx = details.findIndex((d) => d.label === 'workspace');
	const firstEnrichmentIdx = details.findIndex((d) => d.label.startsWith('enrichment '));
	assert.ok(workspaceIdx !== -1, 'expected custom unlisted key workspace to render');
	assert.ok(firstEnrichmentIdx !== -1, 'expected enrichment rows to still render after custom keys');
	assert.ok(workspaceIdx < firstEnrichmentIdx, 'expected workspace to sort before enrichment_* keys');

	const labels = details.map((d) => d.label);
	assert.equal(new Set(labels).size, labels.length, 'expected all provenance detail labels to be unique');
});

test('buildProvenanceDetails filters empty unlisted values before capping at 12 entries and keeps custom keys ahead of enrichment keys', () => {
	const metadata: Record<string, unknown> = {
		needs_enrichment: false,
		enrichment_source_type: 'Agent Memory',
		enrichment_topics: ['recall', 'provenance']
	};
	for (let i = 1; i <= 15; i += 1) {
		metadata[`aaa_empty_${String(i).padStart(2, '0')}`] = i % 3 === 0 ? null : i % 3 === 1 ? '   ' : [];
	}
	for (let i = 1; i <= 10; i += 1) {
		metadata[`zzz_custom_${String(i).padStart(2, '0')}`] = `custom-${i}`;
	}

	const details = buildProvenanceDetails({
		category: 'agent',
		id: '4822',
		document: 'Sparse metadata memory',
		metadata
	});

	const extraRows = details.filter((d) => d.label !== 'Category' && d.label !== 'ID');
	assert.equal(extraRows.length, 12);
	assert.deepEqual(
		extraRows.slice(0, 10).map((d) => d.label),
		Array.from({ length: 10 }, (_, idx) => `zzz custom ${String(idx + 1).padStart(2, '0')}`)
	);
	assert.deepEqual(
		extraRows.slice(10).map((d) => d.label),
		['enrichment source type', 'enrichment topics']
	);
});

test('invalid metadata cannot produce a supersession link', () => {
	for (const [category, id] of [['agent', '..'], ['..', 'm1'], ['emails', 'x/y']]) {
		assert.equal(supersessionTarget({ category, metadata: { supersedes_id: id } }, 'supersedes'), null);
	}
});

test('clip and threadSnippet handle exact limits, trailing whitespace, Unicode whitespace, and oversized bodies', () => {
	assert.equal(clip('', 10), '');
	assert.equal(clip('   \t\r\n\u00A0\uFEFF  ', 10), '');
	assert.equal(clip('abcde', 5), 'abcde');
	assert.equal(clip('abcde   \t\n\u00A0\uFEFF', 5), 'abcde');
	assert.equal(clip('abcde   f', 5), 'abcd…');
	assert.equal(clip('ab   cd', 4), 'ab …');
	assert.equal(clip('ab   cd', 5), 'ab cd');
	assert.equal(clip('ab   cd   e', 5), 'ab c…');
	assert.equal(clip('\uFEFFhello\u00A0\u00A0world\t\nagain\u00A0', 20), 'hello world again');
	assert.equal(clip('a', 1), 'a');
	assert.equal(clip('ab', 1), '…');
	assert.equal(clip('abc', 0), '');

	const largeWords = `${'alpha beta gamma '.repeat(4000)}tail`;
	const snippet = threadSnippet(largeWords);
	const expected = `${largeWords.replace(/\s+/g, ' ').trim().slice(0, 279)}…`;
	assert.equal(snippet.length, 280);
	assert.equal(snippet, expected);

	const largeSingleToken = 'x'.repeat(60_000);
	assert.equal(threadSnippet(largeSingleToken), `${'x'.repeat(279)}…`);
});

test('hasSupersessionLink detects supersedes_id or superseded_by_id metadata', () => {
	assert.equal(hasSupersessionLink({ metadata: {} }), false);
	assert.equal(hasSupersessionLink({ metadata: { supersedes_id: '   ' } }), false);
	assert.equal(hasSupersessionLink({ metadata: { supersedes_id: 'mem_1' } }), true);
	assert.equal(hasSupersessionLink({ metadata: { superseded_by_id: 42 } }), true);
	assert.equal(hasSupersessionLink({ metadata: null }), false);
});

test('normalizeHistory normalizes ordered revisions, head, diagnostics, and drops invalid hrefs', () => {
	const history = normalizeHistory(
		{
			items: [
				{
					category: 'agent',
					id: 'mem_auth_v1',
					lifecycle_status: 'archived',
					recorded_at: '2026-10-12',
					summary: 'Rotate API gateway tokens every 90 days.'
				},
				{
					category: 'agent',
					id: 'mem_auth_v2',
					lifecycle_status: 'archived',
					recorded_at: '2026-11-04T12:00:00Z',
					summary: 'Automated 30-day rotation schedule.'
				},
				{
					category: 'agent',
					id: 'mem_auth_v3',
					lifecycle_status: 'active',
					recorded_at: '2026-12-02',
					summary: 'Automated 30-day rotation with zero-downtime dual keys.'
				},
				{
					category: 'agent',
					id: '../bad',
					lifecycle_status: 'active',
					summary: 'Invalid reference should not link'
				},
				{ broken: true }
			],
			requested_index: 0,
			head: {
				category: 'agent',
				id: 'mem_auth_v3',
				lifecycle_status: 'active'
			},
			truncated: true,
			broken_link: true
		},
		'agent',
		'mem_auth_v1'
	);

	assert.equal(history.count, 4);
	assert.equal(history.requestedIndex, 0);
	assert.equal(history.truncated, true);
	assert.equal(history.brokenLink, true);
	assert.deepEqual(history.head, {
		category: 'agent',
		id: 'mem_auth_v3',
		lifecycleStatus: 'active',
		href: '/memories/agent/mem_auth_v3',
		isCurrent: false
	});
	assert.equal(history.items[0].dateLabel, 'Oct 12, 2026');
	assert.equal(history.items[0].isCurrent, true);
	assert.equal(history.items[0].isHead, false);
	assert.equal(history.items[1].dateLabel, 'Nov 4, 2026');
	assert.equal(history.items[1].href, '/memories/agent/mem_auth_v2');
	assert.equal(history.items[2].isHead, true);
	assert.equal(history.items[2].isCurrent, false);
	assert.equal(history.items[3].href, null);

	const empty = normalizeHistory(null, 'agent', 'a1');
	assert.deepEqual(empty, {
		items: [],
		requestedIndex: -1,
		head: null,
		count: 0,
		truncated: false,
		brokenLink: false
	});
});

test('normalizeHistory splices startMemory when omitted by gateway and stays idempotent when already included', () => {
	const startMemory = {
		category: 'agent',
		id: 'mem_v2',
		document: 'Middle revision body',
		metadata: {
			title: 'Policy v2',
			lifecycle_status: 'archived',
			recorded_at: '2026-11-04T12:00:00Z'
		}
	};

	// Spliced into middle (requested_index=1)
	const middle = normalizeHistory(
		{
			items: [
				{ category: 'agent', id: 'mem_v1', lifecycle_status: 'archived', recorded_at: '2026-10-12', summary: 'v1' },
				{ category: 'agent', id: 'mem_v3', lifecycle_status: 'active', recorded_at: '2026-12-02', summary: 'v3' }
			],
			requested_index: 1,
			head: { category: 'agent', id: 'mem_v3', lifecycle_status: 'active' },
			truncated: false,
			broken_link: false
		},
		'agent',
		'mem_v2',
		startMemory
	);
	assert.deepEqual(
		middle.items.map((item) => item.id),
		['mem_v1', 'mem_v2', 'mem_v3']
	);
	assert.equal(middle.count, 3);
	assert.equal(middle.requestedIndex, 1);
	assert.equal(middle.items[1].isCurrent, true);
	assert.equal(middle.items[1].dateLabel, 'Nov 4, 2026');
	assert.equal(middle.items[1].summary, 'Policy v2: Middle revision body');
	assert.equal(middle.head?.id, 'mem_v3');
	assert.equal(middle.items[2].isHead, true);

	// Spliced at head when gateway omits start and returns head: null
	const headMemory = {
		category: 'agent',
		id: 'mem_v3',
		document: 'Latest policy',
		metadata: { lifecycle_status: 'active', recorded_at: '2026-12-02T00:00:00Z' }
	};
	const atHead = normalizeHistory(
		{
			items: [{ category: 'agent', id: 'mem_v2', lifecycle_status: 'archived', recorded_at: '2026-11-04', summary: 'v2' }],
			requested_index: 1,
			head: null,
			truncated: false,
			broken_link: false
		},
		'agent',
		'mem_v3',
		headMemory
	);
	assert.deepEqual(
		atHead.items.map((item) => item.id),
		['mem_v2', 'mem_v3']
	);
	assert.equal(atHead.requestedIndex, 1);
	assert.equal(atHead.head?.id, 'mem_v3');
	assert.equal(atHead.head?.isCurrent, true);
	assert.equal(atHead.items[1].isHead, true);

	// Idempotent when gateway already included the start item
	const alreadyIncluded = normalizeHistory(
		{
			items: [
				{ category: 'agent', id: 'mem_v1', lifecycle_status: 'archived', summary: 'v1' },
				{ category: 'agent', id: 'mem_v2', lifecycle_status: 'archived', summary: 'server v2' }
			],
			requested_index: 1,
			head: { category: 'agent', id: 'mem_v2', lifecycle_status: 'archived' }
		},
		'agent',
		'mem_v2',
		startMemory
	);
	assert.deepEqual(
		alreadyIncluded.items.map((item) => item.id),
		['mem_v1', 'mem_v2']
	);
	assert.equal(alreadyIncluded.items[1].summary, 'server v2');
});

test('parseRelatedLinks parses JSON string arrays, native arrays, bare IDs, cross-category tokens, and deduplicates', () => {
	const fromJson = parseRelatedLinks({
		category: 'agent',
		metadata: {
			related_to: '["mem-4102", "emails/e-99", "agent/mem-4102", "obsidian/note_12"]'
		}
	});
	assert.deepEqual(fromJson, [
		{
			raw: 'mem-4102',
			category: 'agent',
			id: 'mem-4102',
			label: 'agent / #mem-4102',
			href: '/memories/agent/mem-4102'
		},
		{
			raw: 'emails/e-99',
			category: 'emails',
			id: 'e-99',
			label: 'emails / #e-99',
			href: '/memories/emails/e-99'
		},
		{
			raw: 'obsidian/note_12',
			category: 'obsidian',
			id: 'note_12',
			label: 'obsidian / #note_12',
			href: '/memories/obsidian/note_12'
		}
	]);

	const fromArray = parseRelatedLinks({
		category: 'documents',
		metadata: {
			related_to: ['doc-1', 42, 'code/src_9']
		}
	});
	assert.deepEqual(
		fromArray.map((link) => ({ label: link.label, href: link.href })),
		[
			{ label: 'documents / #doc-1', href: '/memories/documents/doc-1' },
			{ label: 'documents / #42', href: '/memories/documents/42' },
			{ label: 'code / #src_9', href: '/memories/code/src_9' }
		]
	);

	assert.deepEqual(parseRelatedLinks({ category: 'agent', metadata: {} }), []);
	assert.deepEqual(parseRelatedLinks({ category: 'agent', metadata: { related_to: '[]' } }), []);
});

test('parseRelatedLinks renders malformed or non-navigable entries safely as plain text without throwing', () => {
	const mixed = parseRelatedLinks({
		category: 'agent',
		metadata: {
			related_to: ['mem-1', '../etc/passwd', 'unknown/123', 'javascript:alert(1)', 'a/b/c', 'emails/valid-2']
		}
	});
	assert.deepEqual(
		mixed.map((link) => ({ label: link.label, href: link.href })),
		[
			{ label: 'agent / #mem-1', href: '/memories/agent/mem-1' },
			{ label: '../etc/passwd', href: null },
			{ label: 'unknown/123', href: null },
			{ label: 'javascript:alert(1)', href: null },
			{ label: 'a/b/c', href: null },
			{ label: 'emails / #valid-2', href: '/memories/emails/valid-2' }
		]
	);

	const brokenJson = parseRelatedLinks({
		category: 'agent',
		metadata: {
			related_to: '["unterminated'
		}
	});
	assert.deepEqual(brokenJson, [
		{
			raw: '["unterminated',
			category: null,
			id: null,
			label: '["unterminated',
			href: null
		}
	]);
});

test('parseRelatedLinks normalizes prefixes, decimal IDs, numbers and the email category like the gateway', () => {
	const links = parseRelatedLinks({
		category: 'email',
		metadata: {
			related_to: ['06', 6, 'Emails/6', 1.5, 'AGENT/007', '2147483647', '02147483648', 'code/abc']
		}
	});
	assert.deepEqual(
		links.map((link) => link.href),
		[
			'/memories/emails/6',
			'/memories/agent/7',
			'/memories/emails/2147483647',
			'/memories/emails/02147483648',
			'/memories/code/abc'
		]
	);
});

test('enabledCategories defaults to the built-ins and mirrors the gateway restriction', () => {
	assert.deepEqual(enabledCategories({}), ['agent', 'emails', 'obsidian', 'documents', 'code']);
	assert.deepEqual(enabledCategories({ MEMORY_CATEGORIES: 'agent, notes' }), ['agent', 'notes']);
	assert.deepEqual(
		enabledCategories({ MEMORY_CATEGORIES: 'agent,notes', MEMORY_GATEWAY_CATEGORIES: 'notes,code' }),
		['notes']
	);
});

test('custom categories get related links and counts, and disabled ones stay plain text', () => {
	const previous = [...MEMORY_CATEGORIES];
	setMemoryCategories(['agent', 'notes']);
	try {
		const memory = { category: 'notes', metadata: { related_to: ['n1', 'agent/a1', 'code/c1'] } };
		assert.deepEqual(
			parseRelatedLinks(memory).map((link) => link.href),
			['/memories/notes/n1', '/memories/agent/a1', null]
		);
		assert.match(formatProvenance(memory), /related: 2/);
		assert.equal(isValidMemoryCategory('notes'), true);
		assert.equal(isValidMemoryCategory('code'), false);
	} finally {
		setMemoryCategories(previous);
	}
});

test('buildProvenanceDetails excludes related_to even when >12 alphabetically earlier metadata keys exist', () => {
	const extraMetadata: Record<string, unknown> = {};
	for (let i = 1; i <= 15; i += 1) {
		extraMetadata[`a_meta_${String(i).padStart(2, '0')}`] = `value-${i}`;
	}
	extraMetadata.related_to = JSON.stringify(['mem-4102', 'mem-4108', 'mem-4115']);

	const memory = {
		category: 'agent',
		id: 'ref-9421',
		document: 'Synthesis body',
		metadata: extraMetadata
	};

	const details = buildProvenanceDetails(memory);
	assert.equal(
		details.some((detail) => detail.label.toLowerCase().includes('related')),
		false
	);
	assert.equal(parseRelatedLinks(memory).length, 3);
});

test('normalizeHistory preserves actor, lifecycleReason, provenance, and handles restored/forgotten/archived/legacy revisions', () => {
	const startRestored = {
		category: 'agent',
		id: 'mem_auth_v3',
		document: 'Use 15-minute OAuth refresh tokens with rotation.',
		metadata: {
			lifecycle_status: 'active',
			recorded_at: '2026-12-18T00:00:00Z',
			created_by: 'codex',
			modified_by: 'dashboard',
			archive_reason: 'Older archive reason must not collide on active restore',
			restore_reason: 'Restored after confirming rotation support'
		}
	};

	const history = normalizeHistory(
		{
			items: [
				{
					category: 'agent',
					id: 'mem_auth_v0',
					lifecycle_status: 'archived',
					recorded_at: '2026-10-12',
					summary: 'Legacy static bearer tokens.'
				},
				{
					category: 'agent',
					id: 'mem_auth_v1',
					lifecycle_status: 'forgotten',
					recorded_at: '2026-11-01',
					summary: 'Debug token bypass.',
					created_by: 'codex',
					modified_by: 'sgerner',
					lifecycle_reason: 'Removed staging secret reference',
					provenance: 'decision · by: codex · forgotten by sgerner: Removed staging secret reference'
				},
				{
					category: 'agent',
					id: 'mem_auth_v2',
					lifecycle_status: 'archived',
					recorded_at: '2026-11-29',
					summary: 'Use 24-hour OAuth refresh tokens.',
					created_by: 'codex',
					modified_by: 'claude-code',
					lifecycle_reason: 'Superseded after security review required shorter TTL'
				},
				{
					category: 'agent',
					id: 'mem_auth_prov_only',
					lifecycle_status: 'archived',
					recorded_at: '2026-12-01',
					summary: 'Provenance fallback only.',
					provenance: 'decision · repo: memory-hub'
				}
			],
			requested_index: 4,
			head: { category: 'agent', id: 'mem_auth_v3', lifecycle_status: 'active' }
		},
		'agent',
		'mem_auth_v3',
		startRestored
	);

	assert.equal(history.items.length, 5);

	// Legacy revision omits empty audit fields and formats to null
	const legacy = history.items[0];
	assert.equal('actor' in legacy, false);
	assert.equal('lifecycleReason' in legacy, false);
	assert.equal('provenance' in legacy, false);
	assert.equal(formatHistoryAuditLine(legacy), null);

	// Forgotten revision prefers modified_by over created_by
	const forgotten = history.items[1];
	assert.equal(forgotten.actor, 'sgerner');
	assert.equal(forgotten.lifecycleReason, 'Removed staging secret reference');
	assert.equal(formatHistoryAuditLine(forgotten), 'by sgerner · Removed staging secret reference');

	// Superseded archived revision
	const superseded = history.items[2];
	assert.equal(superseded.actor, 'claude-code');
	assert.equal(superseded.lifecycleReason, 'Superseded after security review required shorter TTL');
	assert.equal(
		formatHistoryAuditLine(superseded),
		'by claude-code · Superseded after security review required shorter TTL'
	);

	// Provenance fallback when no structured actor or reason is present
	const provOnly = history.items[3];
	assert.equal(provOnly.provenance, 'decision · repo: memory-hub');
	assert.equal(formatHistoryAuditLine(provOnly), 'decision · repo: memory-hub');

	// Spliced startMemory resolves restore_reason on active revision without colliding with archive_reason
	const restored = history.items[4];
	assert.equal(restored.id, 'mem_auth_v3');
	assert.equal(restored.isCurrent, true);
	assert.equal(restored.actor, 'dashboard');
	assert.equal(restored.lifecycleReason, 'Restored after confirming rotation support');
	assert.equal(formatHistoryAuditLine(restored), 'by dashboard · Restored after confirming rotation support');

	// Actor-only and reason-only formatting
	assert.equal(formatHistoryAuditLine({ actor: 'codex' }), 'by codex');
	assert.equal(formatHistoryAuditLine({ lifecycleReason: 'Archived manually' }), 'Archived manually');
});

test('memoryLifecycleStatus, normalizeMemory, buildProvenanceDetails, and normalizeHistory prefer top-level lifecycle_status', () => {
	const expiredRaw = {
		category: 'documents',
		id: 'doc-exp-1',
		document: 'Expired ephemeral doc',
		lifecycle_status: 'expired',
		metadata: {
			lifecycle_status: 'active',
			retention: 'ephemeral',
			archive_reason: 'Earlier archive',
			recorded_at: '2026-12-10T09:00:00Z'
		}
	};
	const normalized = normalizeMemory(expiredRaw, 'documents', 'doc-exp-1');
	assert.equal(normalized.lifecycle_status, 'expired');
	assert.equal(memoryLifecycleStatus(normalized), 'expired');
	assert.equal(
		memoryLifecycleStatus({ metadata: { lifecycle_status: 'archived', retention: 'ephemeral' } }),
		'archived'
	);
	assert.equal(
		memoryLifecycleStatus({ metadata: { lifecycle_status: 'forgotten', retention: 'ephemeral' } }),
		'forgotten'
	);
	assert.equal(
		memoryLifecycleStatus({ metadata: { retention: 'ephemeral' } }),
		'active'
	);

	const details = buildProvenanceDetails(normalized);
	const statusDetail = details.find((detail) => detail.label === 'Status');
	assert.deepEqual(statusDetail, { label: 'Status', value: 'expired' });
	assert.equal(
		details.filter((detail) => detail.label.toLowerCase().includes('status')).length,
		1
	);

	const history = normalizeHistory(
		{ items: [], requested_index: 0 },
		'documents',
		'doc-exp-1',
		normalized
	);
	assert.equal(history.items.length, 1);
	assert.equal(history.items[0].lifecycleStatus, 'expired');
	assert.equal(history.items[0].lifecycleReason, undefined);
	assert.equal(history.head?.lifecycleStatus, 'expired');
});

test('normalizeRelatedMemories keeps inactive and missing targets distinct', () => {
	const related = normalizeRelatedMemories({
		related_to: [
			{ category: 'code', id: '7', document: 'Helper', lifecycle_status: 'active', recorded_at: '2026-12-01' },
			{ category: 'agent', id: '8', inactive: true },
			{ category: 'agent', id: '404', missing: true }
		],
		referenced_by: [{ category: 'agent', id: '55', document: 'Cites this', lifecycle_status: 'active' }],
		truncated: true
	});

	assert.deepEqual(
		related.relatedTo.map((item) => [item.href, item.lifecycleStatus, item.missing, item.document]),
		[
			['/memories/code/7', 'active', false, 'Helper'],
			['/memories/agent/8', 'inactive', false, ''],
			[null, null, true, '']
		]
	);
	assert.equal(related.relatedTo[0].dateLabel, 'Dec 1, 2026');
	assert.equal(related.referencedBy[0].href, '/memories/agent/55');
	assert.equal(related.truncated, true);
});

test('normalizeHistory and spliced startMemory prefer lifecycle_actor and transition actors over modified_by', () => {
	const startRestoredPatched = {
		category: 'agent',
		id: 'mem_restored',
		document: 'Restored then patched memory.',
		metadata: {
			lifecycle_status: 'active',
			recorded_at: '2026-12-18T00:00:00Z',
			created_by: 'codex',
			restored_by: 'alice',
			modified_by: 'bob',
			restore_reason: 'Still needed'
		}
	};

	const history = normalizeHistory(
		{
			items: [
				{
					category: 'agent',
					id: 'mem_archived',
					lifecycle_status: 'archived',
					recorded_at: '2026-12-10',
					summary: 'Archived then patched.',
					created_by: 'codex',
					modified_by: 'bob',
					lifecycle_actor: 'alice',
					lifecycle_reason: 'Replaced by v2'
				},
				{
					category: 'agent',
					id: 'mem_forgotten',
					lifecycle_status: 'forgotten',
					recorded_at: '2026-12-11',
					summary: 'Forgotten then patched.',
					created_by: 'codex',
					modified_by: 'bob',
					lifecycle_actor: 'alice',
					lifecycle_reason: 'Leaked token'
				},
				{
					category: 'agent',
					id: 'mem_patched_only',
					lifecycle_status: 'active',
					recorded_at: '2026-12-12',
					summary: 'Active patched without restore.',
					created_by: 'codex',
					modified_by: 'bob'
				}
			],
			requested_index: 3,
			head: { category: 'agent', id: 'mem_restored', lifecycle_status: 'active' }
		},
		'agent',
		'mem_restored',
		startRestoredPatched
	);

	assert.equal(history.items[0].actor, 'alice');
	assert.equal(formatHistoryAuditLine(history.items[0]), 'by alice · Replaced by v2');

	assert.equal(history.items[1].actor, 'alice');
	assert.equal(formatHistoryAuditLine(history.items[1]), 'by alice · Leaked token');

	assert.equal(history.items[2].actor, 'bob');
	assert.equal(formatHistoryAuditLine(history.items[2]), 'by bob');

	assert.equal(history.items[3].actor, 'alice');
	assert.equal(formatHistoryAuditLine(history.items[3]), 'by alice · Still needed');

	// Spliced archived-then-patched and forgotten-then-patched startMemory records
	const archivedStart = normalizeHistory(
		{ items: [], requested_index: 0 },
		'agent',
		'mem_arc_start',
		{
			category: 'agent',
			id: 'mem_arc_start',
			document: 'Archived memory.',
			metadata: {
				lifecycle_status: 'archived',
				archived_by: 'alice',
				modified_by: 'bob',
				archive_reason: 'Replaced by v2'
			}
		}
	);
	assert.equal(archivedStart.items[0].actor, 'alice');
	assert.equal(formatHistoryAuditLine(archivedStart.items[0]), 'by alice · Replaced by v2');

	const forgottenStart = normalizeHistory(
		{ items: [], requested_index: 0 },
		'agent',
		'mem_fgt_start',
		{
			category: 'agent',
			id: 'mem_fgt_start',
			document: 'Forgotten memory.',
			metadata: {
				lifecycle_status: 'forgotten',
				forgotten_by: 'alice',
				modified_by: 'bob',
				forget_reason: 'Leaked token'
			}
		}
	);
	assert.equal(forgottenStart.items[0].actor, 'alice');
	assert.equal(formatHistoryAuditLine(forgottenStart.items[0]), 'by alice · Leaked token');
});

test('computeLineDiff handles identical text, changes with hunks, and input/output clipping', () => {
	// Identical text (including CRLF normalization)
	const same = computeLineDiff('a\r\nb\nc', 'a\nb\nc');
	assert.equal(same.identical, true);
	assert.equal(same.clipped, false);
	assert.equal(same.addedCount, 0);
	assert.equal(same.removedCount, 0);
	assert.deepEqual(same.lines, []);

	// Simple line replacement with context
	const simple = computeLineDiff('header\nold line\nfooter', 'header\nnew line\nfooter');
	assert.equal(simple.identical, false);
	assert.equal(simple.clipped, false);
	assert.equal(simple.addedCount, 1);
	assert.equal(simple.removedCount, 1);
	assert.deepEqual(
		simple.lines.map((l) => [l.kind, l.text, l.oldLineNumber, l.newLineNumber]),
		[
			['hunk', '@@ -1,3 +1,3 @@', null, null],
			['context', 'header', 1, 1],
			['removed', 'old line', 2, null],
			['added', 'new line', null, 2],
			['context', 'footer', 3, 3]
		]
	);

	// Collapses long unchanged spans into separate hunks
	const prevLong = Array.from({ length: 20 }, (_, i) => `line ${i + 1}`);
	const currLong = [...prevLong];
	currLong[1] = 'line 2 changed';
	currLong[18] = 'line 19 changed';
	const multiHunk = computeLineDiff(prevLong.join('\n'), currLong.join('\n'), { contextLines: 1 });
	const hunks = multiHunk.lines.filter((l) => l.kind === 'hunk');
	assert.equal(hunks.length, 2);
	assert.equal(multiHunk.addedCount, 2);
	assert.equal(multiHunk.removedCount, 2);

	// Clips output lines when exceeding maxOutputLines
	const manyOld = Array.from({ length: 30 }, (_, i) => `old ${i}`).join('\n');
	const manyNew = Array.from({ length: 30 }, (_, i) => `new ${i}`).join('\n');
	const lineClipped = computeLineDiff(manyOld, manyNew, { maxOutputLines: 10 });
	assert.equal(lineClipped.clipped, true);
	assert.equal(lineClipped.lines.length, 10);

	// Clips output chars when exceeding maxOutputChars
	const charClipped = computeLineDiff('a'.repeat(50), 'b'.repeat(50), { maxOutputChars: 30 });
	assert.equal(charClipped.clipped, true);
	assert.ok(charClipped.lines.length >= 1);

	// Clips input lines when exceeding maxInputLines
	const inputClipped = computeLineDiff(
		Array.from({ length: 25 }, (_, i) => `a${i}`).join('\n'),
		Array.from({ length: 25 }, (_, i) => `b${i}`).join('\n'),
		{ maxInputLines: 5 }
	);
	assert.equal(inputClipped.clipped, true);
	assert.equal(inputClipped.addedCount, 5);
	assert.equal(inputClipped.removedCount, 5);
});

test('isSupersededMemory recognises a successor hidden by a restricted gateway', () => {
	assert.equal(isSupersededMemory({ metadata: { superseded_by_id: 'mem-2' } }), true);
	assert.equal(isSupersededMemory({ metadata: { lifecycle_status: 'archived', superseded: true } }), true);
	assert.equal(isSupersededMemory({ lifecycle_status: 'superseded', metadata: {} }), true);
	assert.equal(isSupersededMemory({ metadata: { lifecycle_status: 'archived' } }), false);
});

test('supersededNoticeFor covers active heads, non-active heads, replacementTarget fallback, redacted records, predecessor-only chains, and non-superseded records', () => {
	// Active non-current head
	const supersededMemory = {
		category: 'agent',
		lifecycle_status: 'archived',
		metadata: { superseded_by_category: 'agent', superseded_by_id: 'mem-2' }
	};
	const activeHeadNotice = supersededNoticeFor(supersededMemory, {
		items: [],
		requestedIndex: 0,
		head: {
			category: 'agent',
			id: 'mem-3',
			lifecycleStatus: 'active',
			href: '/memories/agent/mem-3',
			isCurrent: false
		},
		count: 3,
		truncated: false,
		brokenLink: false
	});
	assert.deepEqual(activeHeadNotice, {
		message: "Superseded revision: a newer active version exists (3 revisions in chain). Superseded memories can't be restored.",
		actionLabel: 'Open active head',
		actionHref: '/memories/agent/mem-3'
	});

	// Non-active non-current head
	const archivedHeadNotice = supersededNoticeFor(supersededMemory, {
		items: [],
		requestedIndex: 0,
		head: {
			category: 'agent',
			id: 'mem-2',
			lifecycleStatus: 'archived',
			href: '/memories/agent/mem-2',
			isCurrent: false
		},
		count: 2,
		truncated: false,
		brokenLink: false
	});
	assert.deepEqual(archivedHeadNotice, {
		message: "Superseded revision: a newer revision exists (2 revisions in chain). Superseded memories can't be restored.",
		actionLabel: 'Open latest revision',
		actionHref: '/memories/agent/mem-2'
	});

	// Replacement target fallback when historyStream fails transiently (history is null)
	const replacementFallback = supersededNoticeFor(supersededMemory, null);
	assert.deepEqual(replacementFallback, {
		message: "Superseded revision: a newer revision exists (agent / #mem-2). Superseded memories can't be restored.",
		actionLabel: 'Open replacement',
		actionHref: '/memories/agent/mem-2'
	});

	// Redacted superseded record with null history
	const redactedMemory = {
		category: 'agent',
		lifecycle_status: 'superseded',
		metadata: { lifecycle_status: 'archived', superseded: true }
	};
	const redactedNotice = supersededNoticeFor(redactedMemory, null);
	assert.deepEqual(redactedNotice, {
		message:
			"Superseded revision: this record has been replaced by a memory outside the categories enabled on this gateway. Superseded memories can't be restored.",
		actionLabel: null,
		actionHref: null
	});

	// Redacted superseded record with predecessor-only history chain (head.isCurrent === true)
	const predecessorOnlyRedacted = {
		category: 'agent',
		lifecycle_status: 'superseded',
		metadata: { supersedes_id: 'mem-0', superseded: true }
	};
	const predecessorOnlyNotice = supersededNoticeFor(predecessorOnlyRedacted, {
		items: [],
		requestedIndex: 1,
		head: {
			category: 'agent',
			id: 'mem-1',
			lifecycleStatus: 'superseded',
			href: '/memories/agent/mem-1',
			isCurrent: true
		},
		count: 2,
		truncated: false,
		brokenLink: false
	});
	assert.deepEqual(predecessorOnlyNotice, redactedNotice);

	// Non-superseded records return null even if history is passed
	assert.equal(
		supersededNoticeFor({ category: 'agent', lifecycle_status: 'active', metadata: {} }, null),
		null
	);
	assert.equal(
		supersededNoticeFor({ category: 'agent', lifecycle_status: 'archived', metadata: { supersedes_id: 'mem-0' } }, null),
		null
	);
});
