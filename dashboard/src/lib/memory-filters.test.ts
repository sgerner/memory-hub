import assert from 'node:assert/strict';
import test from 'node:test';
import {
	LIFECYCLE_STATUS_VALUES,
	MAX_PROJECT_FILTER_CHARS,
	buildRecordsHref,
	buildRelatedInactiveHref,
	formatRecordsEmptyMessage,
	parseLifecycleStatus,
	parseProjectFilter,
	recordsLifecycleSelectValue,
	validateRecallProject
} from './memory-filters.ts';

test('parseLifecycleStatus accepts all five gateway statuses case-insensitively and ignores invalid values', () => {
	for (const status of LIFECYCLE_STATUS_VALUES) {
		assert.equal(parseLifecycleStatus(status), status);
		assert.equal(parseLifecycleStatus(`  ${status.toUpperCase()}  `), status);
	}
	assert.equal(parseLifecycleStatus(''), null);
	assert.equal(parseLifecycleStatus('   '), null);
	assert.equal(parseLifecycleStatus(null), null);
	assert.equal(parseLifecycleStatus(undefined), null);
	assert.equal(parseLifecycleStatus('all'), null);
	assert.equal(parseLifecycleStatus('deleted'), null);
});

test('parseProjectFilter trims whitespace and safely ignores blank or overlong inputs', () => {
	assert.equal(parseProjectFilter('  alpha  '), 'alpha');
	assert.equal(parseProjectFilter('owner/repo'), 'owner/repo');
	assert.equal(parseProjectFilter('a'.repeat(MAX_PROJECT_FILTER_CHARS)), 'a'.repeat(MAX_PROJECT_FILTER_CHARS));
	assert.equal(parseProjectFilter('a'.repeat(MAX_PROJECT_FILTER_CHARS + 1)), '');
	assert.equal(parseProjectFilter('   '), '');
	assert.equal(parseProjectFilter(null), '');
});

test('validateRecallProject allows blank or 1..200 trimmed chars and rejects overlong inputs', () => {
	assert.deepEqual(validateRecallProject(''), { ok: true, value: '' });
	assert.deepEqual(validateRecallProject('   '), { ok: true, value: '' });
	assert.deepEqual(validateRecallProject('  alpha  '), { ok: true, value: 'alpha' });
	assert.deepEqual(validateRecallProject('p'.repeat(MAX_PROJECT_FILTER_CHARS)), {
		ok: true,
		value: 'p'.repeat(MAX_PROJECT_FILTER_CHARS)
	});
	const overlong = validateRecallProject(`  ${'p'.repeat(MAX_PROJECT_FILTER_CHARS + 1)}  `);
	assert.equal(overlong.ok, false);
	if (!overlong.ok) {
		assert.equal(overlong.value.length, MAX_PROJECT_FILTER_CHARS + 1);
		assert.match(overlong.message, /200 characters or fewer/);
	}
});

test('recordsLifecycleSelectValue maps status and includeInactive combinations', () => {
	assert.equal(recordsLifecycleSelectValue(null, false), '');
	assert.equal(recordsLifecycleSelectValue(null, true), 'all');
	assert.equal(recordsLifecycleSelectValue('active', false), 'active');
	assert.equal(recordsLifecycleSelectValue('superseded', false), 'superseded');
	assert.equal(recordsLifecycleSelectValue('archived', true), 'archived');
});

test('buildRecordsHref preserves category, lifecycle_status/inactive, and trimmed project', () => {
	assert.equal(
		buildRecordsHref({ category: 'agent', includeInactive: false, lifecycleStatus: null, project: '' }),
		'/?category=agent&inactive=false#records'
	);
	assert.equal(
		buildRecordsHref({ category: 'emails', includeInactive: true, lifecycleStatus: null, project: '  alpha  ' }),
		'/?category=emails&inactive=true&project=alpha#records'
	);
	assert.equal(
		buildRecordsHref({ category: 'code', includeInactive: false, lifecycleStatus: 'superseded', project: 'org/repo' }),
		'/?category=code&lifecycle_status=superseded&project=org%2Frepo#records'
	);
	assert.equal(
		buildRecordsHref({
			category: 'agent',
			includeInactive: false,
			lifecycleStatus: 'archived',
			project: 'x'.repeat(MAX_PROJECT_FILTER_CHARS + 1)
		}),
		'/?category=agent&lifecycle_status=archived#records'
	);
});

test('formatRecordsEmptyMessage reflects active lifecycle status and project filters', () => {
	assert.equal(
		formatRecordsEmptyMessage({ categoryTitle: 'Agent', includeInactive: false, lifecycleStatus: null, project: '' }),
		'No records in Agent. Try showing inactive memories.'
	);
	assert.equal(
		formatRecordsEmptyMessage({ categoryTitle: 'Agent', includeInactive: true, lifecycleStatus: null, project: '' }),
		'No records in Agent.'
	);
	assert.equal(
		formatRecordsEmptyMessage({
			categoryTitle: 'Agent',
			includeInactive: false,
			lifecycleStatus: 'superseded',
			project: ''
		}),
		'No superseded records in Agent.'
	);
	assert.equal(
		formatRecordsEmptyMessage({
			categoryTitle: 'Code',
			includeInactive: false,
			lifecycleStatus: 'archived',
			project: 'alpha'
		}),
		'No archived records in Code for project "alpha".'
	);
	assert.equal(
		formatRecordsEmptyMessage({
			categoryTitle: 'Code',
			includeInactive: false,
			lifecycleStatus: null,
			project: 'alpha'
		}),
		'No records in Code for project "alpha". Try showing inactive memories.'
	);
});

test('buildRelatedInactiveHref toggles include_inactive while preserving other query parameters and hash', () => {
	const base = new URL('http://localhost/memories/agent/mem-1?compare=previous&offset=10#related');
	assert.equal(
		buildRelatedInactiveHref(base, true),
		'/memories/agent/mem-1?compare=previous&offset=10&include_inactive=true#related'
	);

	const enabled = new URL('http://localhost/memories/agent/mem-1?compare=previous&include_inactive=true&thread_offset=20');
	assert.equal(
		buildRelatedInactiveHref(enabled, false),
		'/memories/agent/mem-1?compare=previous&thread_offset=20'
	);

	const legacyParam = new URL('http://localhost/memories/agent/mem-1?related_inactive=true');
	assert.equal(buildRelatedInactiveHref(legacyParam, false), '/memories/agent/mem-1');
	assert.equal(buildRelatedInactiveHref(legacyParam, true), '/memories/agent/mem-1?include_inactive=true');
});
