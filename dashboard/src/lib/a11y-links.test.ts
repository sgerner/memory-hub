import assert from 'node:assert/strict';
import test from 'node:test';
import {
	contextualActionLabel,
	DEFAULT_MAX_CONTEXT_LENGTH,
	normalizeContextText
} from './a11y-links.ts';

test('contextualActionLabel formats "<Action>: <context>" starting with visible action', () => {
	assert.equal(
		contextualActionLabel('Open source', 'Quarterly architecture notes'),
		'Open source: Quarterly architecture notes'
	);
	assert.equal(
		contextualActionLabel('Read message', 'Quarterly review'),
		'Read message: Quarterly review'
	);
	assert.equal(
		contextualActionLabel('Reply', 'Quarterly review'),
		'Reply: Quarterly review'
	);
	assert.equal(
		contextualActionLabel('View timeline · 4 sources', 'Alice Chen'),
		'View timeline · 4 sources: Alice Chen'
	);
	assert.equal(
		contextualActionLabel('View in Today', 'Send the renewal summary'),
		'View in Today: Send the renewal summary'
	);
});

test('contextualActionLabel normalizes whitespace and strips newlines in action and context', () => {
	assert.equal(
		contextualActionLabel('  View\n  evidence  ', '  First line\n\tsecond   line\r\nthird  '),
		'View evidence: First line second line third'
	);
});

test('contextualActionLabel returns undefined when context or action is empty or missing', () => {
	assert.equal(contextualActionLabel('Open source', undefined), undefined);
	assert.equal(contextualActionLabel('Open source', null), undefined);
	assert.equal(contextualActionLabel('Open source', ''), undefined);
	assert.equal(contextualActionLabel('Open source', '   \n\t  '), undefined);
	assert.equal(contextualActionLabel('View evidence', [undefined, '', '  \n  ', null]), undefined);
	assert.equal(contextualActionLabel('   ', 'Quarterly review'), undefined);
});

test('contextualActionLabel selects the first non-empty context candidate in order', () => {
	assert.equal(
		contextualActionLabel('View evidence', ['Proof title', 'Excerpt text', 'Item title']),
		'View evidence: Proof title'
	);
	assert.equal(
		contextualActionLabel('View evidence', ['   ', 'Excerpt\nwith details', 'Item title']),
		'View evidence: Excerpt with details'
	);
	assert.equal(
		contextualActionLabel('View evidence', [undefined, '  \t ', 'Item title']),
		'View evidence: Item title'
	);
});

test('normalizeContextText and contextualActionLabel truncate long text cleanly', () => {
	const longExcerpt =
		'This is a long evidence excerpt that describes the quarterly roadmap decisions and migration milestones across multiple teams in detail.';
	const normalized = normalizeContextText(longExcerpt);
	assert.ok(normalized.length <= DEFAULT_MAX_CONTEXT_LENGTH);
	assert.ok(normalized.endsWith('…'));
	assert.ok(!normalized.endsWith(' …'));

	const label = contextualActionLabel('View evidence', longExcerpt, { maxLength: 40 });
	assert.ok(label);
	assert.ok(label.startsWith('View evidence: '));
	const contextPart = label.slice('View evidence: '.length);
	assert.ok(contextPart.length <= 40);
	assert.equal(contextPart, 'This is a long evidence excerpt that…');
});

test('normalizeContextText handles exact boundaries and unbroken long tokens', () => {
	assert.equal(normalizeContextText('exact length', 12), 'exact length');
	assert.equal(normalizeContextText('hello world extra', 12), 'hello world…');
	assert.equal(normalizeContextText('a'.repeat(30), 10), `${'a'.repeat(9)}…`);
	assert.equal(normalizeContextText('hello', 1), '…');
	assert.equal(normalizeContextText('hello', 0), '');
});
