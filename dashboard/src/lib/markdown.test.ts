import assert from 'node:assert/strict';
import test from 'node:test';
import {
	MAX_BLOCK_DEPTH,
	MAX_INLINE_DEPTH,
	parseInline,
	parseMarkdown,
	safeHref,
	type MarkdownBlock
} from './markdown.ts';

const textOf = (segments: { text: string }[]): string => segments.map((s) => s.text).join('');

test('raw HTML is kept as inert literal text, never markup', () => {
	const blocks = parseMarkdown('Hello <script>alert(1)</script> <img src=x onerror=evil()> world');
	assert.equal(blocks[0].type, 'paragraph');
	if (blocks[0].type !== 'paragraph') return;
	assert.match(textOf(blocks[0].segments), /<script>alert\(1\)<\/script>/);
	assert.match(textOf(blocks[0].segments), /<img src=x/);
	assert.ok(blocks[0].segments.every((s) => s.href === null && !s.code));
});

test('safe links are kept and unsafe schemes are demoted to plain text', () => {
	assert.equal(safeHref('https://example.com/a?b=1'), 'https://example.com/a?b=1');
	assert.equal(safeHref('http://example.com'), 'http://example.com');
	assert.equal(safeHref('mailto:a@example.com'), 'mailto:a@example.com');
	assert.equal(safeHref('/memories/agent/1'), '/memories/agent/1');
	assert.equal(safeHref('javascript:alert(1)'), null);
	assert.equal(safeHref('data:text/html,<b>x</b>'), null);
	assert.equal(safeHref('//evil.example/phish'), null);
	assert.equal(safeHref('vbscript:msgbox'), null);

	const blocks = parseMarkdown('[ok](https://example.com) [bad](javascript:alert(1)) [also](data:text/html,x)');
	if (blocks[0].type !== 'paragraph') throw new Error('expected paragraph');
	const hrefs = blocks[0].segments.map((s) => s.href);
	assert.ok(hrefs.includes('https://example.com'));
	assert.equal(
		blocks[0].segments.filter((s) => s.href === null).map((s) => s.text.trim()).filter(Boolean).join(' '),
		'bad also'
	);
});

test('headings, lists, quotes, code fences, rules and tables parse into blocks', () => {
	const md = [
		'# Title',
		'',
		'Some **bold**, *italic*, `code` and ~~gone~~ text.',
		'',
		'- one',
		'- [x] done',
		'  - nested',
		'',
		'1. first',
		'2. second',
		'',
		'> quoted **words**',
		'',
		'```ts',
		'const x = "<not-html>";',
		'```',
		'',
		'---',
		'',
		'| A | B |',
		'|---|---|',
		'| 1 | 2 |'
	].join('\n');
	const blocks = parseMarkdown(md);
	assert.deepEqual(
		blocks.map((b) => b.type),
		['heading', 'paragraph', 'list', 'list', 'quote', 'code', 'hr', 'table']
	);
	const heading = blocks[0];
	assert.equal(heading.type === 'heading' && heading.level, 1);
	const list = blocks[2];
	assert.ok(list.type === 'list' && list.items.length === 3);
	if (list.type === 'list') {
		assert.equal(list.items[1].checked, true);
		assert.equal(list.items[2].level, 1);
	}
	const ol = blocks[3];
	assert.ok(ol.type === 'list' && ol.ordered && ol.start === 1);
	const code = blocks[5];
	assert.ok(code.type === 'code' && code.lang === 'ts' && code.text.includes('<not-html>'));
	const table = blocks[7];
	assert.ok(table.type === 'table' && table.header.length === 2 && table.rows.length === 1);
});

test('inline emphasis and code become flagged segments', () => {
	const [block] = parseMarkdown('a **bold** *it* `x<y` ***both*** tail');
	if (block.type !== 'paragraph') throw new Error('expected paragraph');
	const find = (text: string) => block.segments.find((s) => s.text === text);
	assert.deepEqual(
		{ bold: find('bold')?.bold, italic: find('bold')?.italic },
		{ bold: true, italic: false }
	);
	assert.equal(find('it')?.italic, true);
	assert.equal(find('x<y')?.code, true);
	assert.ok(find('both')?.bold && find('both')?.italic);
	assert.equal(textOf(block.segments), 'a bold it x<y both tail');
});

test('bare and angle autolinks linkify, snake_case stays intact', () => {
	const [block] = parseMarkdown('see https://example.com/x, <https://example.org/y> and snake_case_name');
	if (block.type !== 'paragraph') throw new Error('expected paragraph');
	const hrefs = block.segments.map((s) => s.href).filter(Boolean);
	assert.deepEqual(hrefs, ['https://example.com/x', 'https://example.org/y']);
	assert.match(textOf(block.segments), /snake_case_name/);
	assert.ok(!block.segments.some((s) => s.italic && s.text.includes('case')));
});

test('empty and whitespace-only documents produce no blocks', () => {
	assert.deepEqual(parseMarkdown(''), []);
	assert.deepEqual(parseMarkdown('\n\n  \n'), []);
});

function maxQuoteDepth(blocks: MarkdownBlock[]): number {
	let max = 0;
	for (const block of blocks) {
		if (block.type === 'quote') {
			max = Math.max(max, 1 + maxQuoteDepth(block.children));
		}
	}
	return max;
}

function collectText(blocks: MarkdownBlock[]): string {
	const parts: string[] = [];
	for (const block of blocks) {
		if (block.type === 'quote') {
			parts.push(collectText(block.children));
		} else if (block.type === 'paragraph' || block.type === 'heading') {
			parts.push(textOf(block.segments));
		} else if (block.type === 'code') {
			parts.push(block.text);
		} else if (block.type === 'list') {
			for (const item of block.items) parts.push(textOf(item.segments));
		}
	}
	return parts.join(' ');
}

test('deeply nested blockquotes cap recursion depth and preserve trailing text', () => {
	const blocks = parseMarkdown('> '.repeat(5000) + 'marker');
	assert.equal(maxQuoteDepth(blocks), MAX_BLOCK_DEPTH);
	assert.ok(collectText(blocks).includes('marker'));
});

test('mixed deep quote prefixes with blank lines and block markers terminate cleanly', () => {
	const deepPrefix = '> '.repeat(MAX_BLOCK_DEPTH + 10);
	const md = [
		`${deepPrefix}first line`,
		`${deepPrefix}`,
		`${deepPrefix}# not-a-nested-heading`,
		'',
		`${deepPrefix}second block`
	].join('\n');
	const blocks = parseMarkdown(md);
	assert.equal(maxQuoteDepth(blocks), MAX_BLOCK_DEPTH);
	const text = collectText(blocks);
	assert.ok(text.includes('first line'));
	assert.ok(text.includes('# not-a-nested-heading'));
	assert.ok(text.includes('second block'));
});

test('deeply nested inline markup completes without throwing and respects MAX_INLINE_DEPTH', () => {
	const repeated = '**~~'.repeat(2000) + 'marker' + '~~**'.repeat(2000);
	const blocks = parseMarkdown(repeated);
	assert.ok(collectText(blocks).includes('marker'));

	const capped = parseInline('**bold** [link](https://example.com)', { bold: true, italic: false, strike: false }, MAX_INLINE_DEPTH);
	assert.deepEqual(capped, [
		{
			text: '**bold** [link](https://example.com)',
			bold: true,
			italic: false,
			code: false,
			strike: false,
			href: null
		}
	]);
	assert.deepEqual(parseInline('', { bold: false, italic: false, strike: false }, MAX_INLINE_DEPTH), []);
});
