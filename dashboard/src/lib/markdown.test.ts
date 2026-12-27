import assert from 'node:assert/strict';
import { performance } from 'node:perf_hooks';
import test from 'node:test';
import {
	MAX_BLOCK_DEPTH,
	MAX_INLINE_DEPTH,
	escapeHtml,
	parseInline,
	parseMarkdown,
	renderMarkdownHtml,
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
	assert.equal(safeHref('#section-1'), '#section-1');
	assert.equal(safeHref('./sibling'), './sibling');
	assert.equal(safeHref('../parent'), '../parent');
	assert.equal(safeHref('memories/agent/1'), 'memories/agent/1');
	assert.equal(safeHref('<https://example.com/angle>'), 'https://example.com/angle');
	assert.equal(safeHref('https://example.com/titled "Example"'), 'https://example.com/titled');
	assert.equal(safeHref('javascript:alert(1)'), null);
	assert.equal(safeHref('data:text/html,<b>x</b>'), null);
	assert.equal(safeHref('//evil.example/phish'), null);
	assert.equal(safeHref('vbscript:msgbox'), null);
	assert.equal(safeHref('\u0001canaryscheme:inert-marker'), null);
	assert.equal(safeHref('\u000bjavascript:x'), null);
	assert.equal(safeHref('\u001fdata:text/plain,x'), null);
	assert.equal(safeHref('https://example.com/\u0007bell'), null);
	assert.equal(safeHref('https://example.com/a\tb'), null);
	assert.equal(safeHref('https://example.com/a\nb'), null);
	assert.equal(safeHref('https://example.com/\u007fdel'), null);
	assert.equal(safeHref('/\\example.invalid'), null);
	assert.equal(safeHref('\\\\example.invalid'), null);
	assert.equal(safeHref('http://[::1'), null);

	const blocks = parseMarkdown(
		'[ok](https://example.com) [bad](javascript:alert(1)) [also](data:text/html,x) [c0](\u0001canaryscheme:inert-marker) [bs](/\\example.invalid)'
	);
	if (blocks[0].type !== 'paragraph') throw new Error('expected paragraph');
	const hrefs = blocks[0].segments.map((s) => s.href);
	assert.ok(hrefs.includes('https://example.com'));
	assert.equal(
		blocks[0].segments.filter((s) => s.href === null).map((s) => s.text.trim()).filter(Boolean).join(' '),
		'bad also c0 bs'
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

test('nested emphasis, strikethrough, precedence, and whitespace guards', () => {
	const [block] = parseMarkdown(
		'***triple*** ___under___ **bold with *italic* and `code`** ~~gone with __bold__~~ **   ** ~~  ~~'
	);
	if (block.type !== 'paragraph') throw new Error('expected paragraph');

	const triple = block.segments.find((s) => s.text === 'triple');
	assert.ok(triple?.bold && triple?.italic && !triple?.strike);

	const under = block.segments.find((s) => s.text === 'under');
	assert.ok(under?.bold && under?.italic);

	const nestedItalic = block.segments.find((s) => s.text === 'italic');
	assert.ok(nestedItalic?.bold && nestedItalic?.italic);

	const nestedCode = block.segments.find((s) => s.text === 'code');
	assert.ok(nestedCode?.bold && nestedCode?.code);

	const strikeBold = block.segments.find((s) => s.text === 'bold');
	assert.ok(strikeBold?.strike && strikeBold?.bold);

	// Whitespace-only bold and strikethrough spans remain literal text
	assert.match(textOf(block.segments), /\*\*   \*\* ~~  ~~$/);
});

test('links and images support balanced and escaped parentheses plus nested formatting', () => {
	const [block] = parseMarkdown(
		'[wiki **doc**](https://en.wikipedia.org/wiki/Foo_(bar)) ![img](https://example.com/a\\)b.png) [open](unclosed [ok](https://example.com/ok)'
	);
	if (block.type !== 'paragraph') throw new Error('expected paragraph');

	const wikiDoc = block.segments.find((s) => s.text === 'doc');
	assert.equal(wikiDoc?.bold, true);
	assert.equal(wikiDoc?.href, 'https://en.wikipedia.org/wiki/Foo_(bar)');

	const img = block.segments.find((s) => s.text === 'img');
	// The parser still consumes the escaped-paren URL (the following links
	// parse), but safeHref demotes any backslash URL to plain text.
	assert.equal(img?.href, null);

	const ok = block.segments.find((s) => s.text === 'ok');
	assert.equal(ok?.href, 'https://example.com/ok');
	assert.match(textOf(block.segments), /\[open\]\(unclosed /);
});

test('multi-backtick code spans, autolinks, bare URL punctuation, and underscore guards', () => {
	const [block] = parseMarkdown(
		'``a `b` c`` (https://example.com/a(b)) [https://example.com/c]. <HTTP://EXAMPLE.ORG/D> _em_. foo_bar_baz ``unclosed`'
	);
	if (block.type !== 'paragraph') throw new Error('expected paragraph');

	const codeSpan = block.segments.find((s) => s.code && s.text === 'a `b` c');
	assert.ok(codeSpan);

	const hrefs = block.segments.map((s) => s.href).filter(Boolean);
	assert.deepEqual(hrefs, [
		'https://example.com/a(b)',
		'https://example.com/c',
		'HTTP://EXAMPLE.ORG/D'
	]);

	const em = block.segments.find((s) => s.text === 'em');
	assert.equal(em?.italic, true);

	assert.match(textOf(block.segments), /foo_bar_baz/);
	assert.ok(!block.segments.some((s) => s.italic && s.text === 'bar'));

	// ``unclosed` falls back to literal ` plus single-backtick code span `unclosed`
	const fallbackCode = block.segments.find((s) => s.code && s.text === 'unclosed');
	assert.ok(fallbackCode);
});

test('unclosed links and emphasis markers scale linearly', () => {
	const paragraphs = [
		'[a]('.repeat(10000),
		`x ${'** '.repeat(3000)}unclosed`,
		`x ${'~~ '.repeat(3000)}unclosed`,
		`x ${'* '.repeat(3000)}unclosed`
	];
	const doc = paragraphs.join('\n\n');
	const start = performance.now();
	const blocks = parseMarkdown(doc);
	const elapsedMs = performance.now() - start;

	assert.equal(blocks.length, paragraphs.length);
	for (let idx = 0; idx < paragraphs.length; idx += 1) {
		const block = blocks[idx];
		assert.equal(block.type, 'paragraph');
		if (block.type !== 'paragraph') return;
		assert.equal(textOf(block.segments), paragraphs[idx]);
	}
	assert.ok(
		elapsedMs < 250,
		`expected linear-time parse (<250ms), took ${elapsedMs.toFixed(2)}ms`
	);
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

test('renderMarkdownHtml escapes raw HTML and quotes in text nodes and attributes', () => {
	assert.equal(escapeHtml(`& < > " '`), '&amp; &lt; &gt; &quot; &#39;');
	assert.equal(renderMarkdownHtml([]), '');

	const md = [
		'Hello <script>alert("xss")</script> & <img src=\'x\' onerror=evil()>',
		'',
		'Link with query [a & "b"](https://example.com/search?a=1&b=2)',
		'',
		'```html',
		'<div data-x="1" data-y=\'2\'>&</div>',
		'```'
	].join('\n');
	const html = renderMarkdownHtml(parseMarkdown(md));

	assert.ok(!html.includes('<script>'), 'script tag must never be emitted unescaped');
	assert.ok(!html.includes('<img '), 'img tag must never be emitted unescaped');
	assert.ok(
		html.includes('&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt; &amp; &lt;img src=&#39;x&#39; onerror=evil()&gt;'),
		'all five HTML metacharacters must be escaped in text'
	);
	assert.ok(
		html.includes('href="https://example.com/search?a=1&amp;b=2"'),
		'ampersands in href attributes must be escaped'
	);
	assert.ok(
		html.includes('&lt;div data-x=&quot;1&quot; data-y=&#39;2&#39;&gt;&amp;&lt;/div&gt;'),
		'code blocks must escape all HTML metacharacters'
	);
});

test('renderMarkdownHtml re-validates unsafe link schemes even on hand-constructed blocks', () => {
	const parsedHtml = renderMarkdownHtml(
		parseMarkdown('[ok](https://example.com/safe) [bad](javascript:alert(1)) [data](data:text/html,<b>x</b>)')
	);
	assert.ok(parsedHtml.includes('href="https://example.com/safe"'));
	assert.ok(parsedHtml.includes('rel="noopener noreferrer"'));
	assert.ok(!parsedHtml.includes('javascript:'));
	assert.ok(!parsedHtml.includes('data:text/html'));

	const crafted: MarkdownBlock[] = [
		{
			type: 'paragraph',
			segments: [
				{ text: 'evil', bold: true, italic: false, code: false, strike: false, href: 'javascript:alert(1)' },
				{ text: 'ok', bold: false, italic: true, code: false, strike: false, href: '/memories/agent/1' }
			]
		}
	];
	const craftedHtml = renderMarkdownHtml(crafted);
	assert.ok(!craftedHtml.includes('javascript:'), 'hand-constructed unsafe href must be stripped');
	assert.ok(craftedHtml.includes('<strong>evil</strong>'), 'unsafe link demotes to formatted text');
	assert.ok(craftedHtml.includes('<em><a '), 'safe link keeps emphasis wrapper');
	assert.ok(craftedHtml.includes('href="/memories/agent/1"'));
});

test('renderMarkdownHtml renders headings, code blocks, tables, task lists, rules, and deep blockquotes with exact classes and ARIA attributes', () => {
	const md = [
		'# Top Heading',
		'###### Deep Heading',
		'',
		'- [x] finished',
		'  - [ ] nested todo',
		'',
		'3. third item',
		'',
		'```ts',
		'const x = 1;',
		'```',
		'',
		'---',
		'',
		'| Col A | Col B |',
		'| --- | --- |',
		'| **val** | `code` |',
		'',
		'> quoted **text**'
	].join('\n');
	const html = renderMarkdownHtml(parseMarkdown(md));

	assert.ok(html.startsWith('<div class="min-w-0 text-base leading-relaxed text-surface-100">'));
	assert.ok(html.includes('<h2 class="mt-8 mb-3 font-semibold leading-snug tracking-tight text-surface-50 wrap-anywhere first:mt-0 text-2xl">Top Heading</h2>'));
	assert.ok(html.includes('<h6 class="mt-8 mb-3 font-semibold leading-snug tracking-tight text-surface-50 wrap-anywhere first:mt-0 text-base">Deep Heading</h6>'));
	assert.ok(html.includes('<li class="wrap-anywhere ml-0"><span aria-hidden="true" class="text-primary-400">☑ </span><span class="sr-only">Done:</span>finished</li>'));
	assert.ok(html.includes('<li class="wrap-anywhere ml-4"><span aria-hidden="true" class="text-primary-400">☐ </span><span class="sr-only">Not done:</span>nested todo</li>'));
	assert.ok(html.includes('<ol class="mb-5 list-decimal space-y-1 pl-6 leading-7 marker:text-primary-400 last:mb-0" start="3">'));
	assert.ok(
		html.includes('<pre tabindex="0" role="region" aria-label="Code block" class="mb-5 overflow-x-auto rounded-lg border border-surface-800 bg-surface-900 p-4 last:mb-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"><code class="font-mono text-sm leading-6 text-surface-100">const x = 1;</code></pre>')
	);
	assert.ok(html.includes('<hr class="my-8 border-t border-surface-800" />'));
	assert.ok(
		html.includes('<div tabindex="0" role="region" aria-label="Data table" class="mb-5 overflow-x-auto last:mb-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">')
	);
	assert.ok(html.includes('<th scope="col" class="px-3 py-2 text-left font-medium text-surface-200 wrap-anywhere">Col A</th>'));
	assert.ok(html.includes('<strong>val</strong>'));
	assert.ok(html.includes('<blockquote class="mb-5 border-l-2 border-surface-700 pl-5 text-surface-300 last:mb-0">'));

	// Deep hand-constructed blockquotes beyond MAX_BLOCK_DEPTH flatten iteratively without overflowing stack
	let deep: MarkdownBlock = {
		type: 'paragraph',
		segments: [{ text: '<deep-marker>', bold: false, italic: false, code: false, strike: false, href: null }]
	};
	for (let i = 0; i < MAX_BLOCK_DEPTH + 20; i += 1) {
		deep = { type: 'quote', children: [deep] };
	}
	const deepHtml = renderMarkdownHtml([deep]);
	const blockquoteCount = (deepHtml.match(/<blockquote\b/g) ?? []).length;
	assert.equal(blockquoteCount, MAX_BLOCK_DEPTH, 'rendered blockquote nesting must cap at MAX_BLOCK_DEPTH');
	assert.ok(deepHtml.includes('&lt;deep-marker&gt;'), 'flattened deep quote text must be preserved and HTML-escaped');
});
