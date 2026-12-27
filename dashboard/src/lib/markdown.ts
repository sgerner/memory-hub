/**
 * Minimal, safe Markdown -> block/segment model and escaped HTML serializer.
 *
 * Deliberately dependency-free: both the Svelte fallback component and
 * `renderMarkdownHtml` escape every text node and attribute (never passing
 * raw HTML through), so raw HTML in a source document is always shown as
 * literal text. Links are allow-listed to http(s), mailto and same-site
 * relative targets via `safeHref`.
 */

export type InlineSegment = {
	text: string;
	bold: boolean;
	italic: boolean;
	code: boolean;
	strike: boolean;
	/** Validated href, or null when the target is unsafe / absent. */
	href: string | null;
};

export type ListItem = {
	segments: InlineSegment[];
	checked: boolean | null;
	level: number;
};

export type MarkdownBlock =
	| { type: 'paragraph'; segments: InlineSegment[] }
	| { type: 'heading'; level: number; segments: InlineSegment[] }
	| { type: 'code'; lang: string | null; text: string }
	| { type: 'quote'; children: MarkdownBlock[] }
	| { type: 'list'; ordered: boolean; start: number; items: ListItem[] }
	| { type: 'table'; header: InlineSegment[][]; rows: InlineSegment[][][] }
	| { type: 'hr' };

type Marks = { bold: boolean; italic: boolean; strike: boolean };

const SAFE_HREF_BASE = 'https://memory.invalid';
const ALLOWED_PROTOCOLS = new Set(['http:', 'https:', 'mailto:']);
const SCHEME_RE = /^[a-z][a-z0-9+.-]*:/i;

export const MAX_BLOCK_DEPTH = 16;
export const MAX_INLINE_DEPTH = 16;

export function safeHref(raw: string): string | null {
	const value = raw.trim();
	if (!value) return null;
	// Strip a trailing Markdown title: [text](url "title")
	const match = value.match(/^(\S+)(?:\s+["'(].*)?$/s);
	const url = (match ? match[1] : value).replace(/^<|>$/g, '');
	if (!url || /\s/.test(url) || /[\u0000-\u001f\u007f\\]/.test(url)) return null;
	if (url.startsWith('//')) return null;

	let parsed: URL;
	try {
		parsed = new URL(url, SAFE_HREF_BASE);
	} catch {
		return null;
	}

	if (SCHEME_RE.test(url)) {
		return ALLOWED_PROTOCOLS.has(parsed.protocol) ? url : null;
	}

	return parsed.origin === SAFE_HREF_BASE ? url : null;
}

const INLINE_TRIGGER_RE = /[`[!<*_~]|https?:\/\//gi;
const AUTOLINK_RE = /<(https?:\/\/[^>\s]+)>/iy;
const BARE_URL_RE = /https?:\/\/[^\s<]+/iy;

export function parseInline(
	text: string,
	marks: Marks = { bold: false, italic: false, strike: false },
	depth = 0
): InlineSegment[] {
	if (depth >= MAX_INLINE_DEPTH) {
		return text ? [{ text, ...marks, code: false, href: null }] : [];
	}
	const segments: InlineSegment[] = [];
	let buffer = '';

	const flush = (href: string | null = null) => {
		if (buffer) {
			segments.push({ text: buffer, ...marks, code: false, href });
			buffer = '';
		}
	};
	const pushText = (value: string) => {
		if (!value) return;
		buffer += value;
	};
	const pushParsed = (value: string, extra: Partial<Marks>, href: string | null = null) => {
		flush();
		for (const seg of parseInline(value, { ...marks, ...extra }, depth + 1)) {
			segments.push(href && !seg.href ? { ...seg, href } : seg);
		}
	};

	let lastBacktickRunEnd = 0;
	let noCloseBacktick: Map<number, number> | null = null;
	let noCloseBracketFrom = Infinity;
	let parenScannedFrom = Infinity;
	let parenMatchMap: Map<number, number> | null = null;
	let noTripleStarFrom = Infinity;
	let noDoubleStarFrom = Infinity;
	let noSingleStarFrom = Infinity;
	let noTripleUnderFrom = Infinity;
	let noDoubleUnderFrom = Infinity;
	let noSingleUnderFrom = Infinity;
	let noStrikeFrom = Infinity;

	const findMatchingParen = (openIdx: number): number => {
		if (openIdx >= parenScannedFrom) {
			return parenMatchMap?.get(openIdx) ?? -1;
		}
		const stack: number[] = [];
		let localMatches: Map<number, number> | null = null;
		for (let j = openIdx; j < text.length; j += 1) {
			const c = text[j];
			if (c === '\\') {
				j += 1;
			} else if (c === '(') {
				stack.push(j);
			} else if (c === ')') {
				const matchedOpen = stack.pop();
				if (matchedOpen !== undefined) {
					if (matchedOpen === openIdx) {
						return j;
					}
					if (!localMatches) localMatches = new Map();
					localMatches.set(matchedOpen, j);
				}
			}
		}
		parenScannedFrom = openIdx;
		parenMatchMap = localMatches;
		return -1;
	};

	let i = 0;
	while (i < text.length) {
		INLINE_TRIGGER_RE.lastIndex = i;
		const trigger = INLINE_TRIGGER_RE.exec(text);
		if (!trigger) {
			pushText(text.slice(i));
			break;
		}
		if (trigger.index > i) {
			pushText(text.slice(i, trigger.index));
			i = trigger.index;
		}
		const ch = text[i];

		// Inline code (`code` or ``code``)
		if (ch === '`') {
			let tickEnd = i < lastBacktickRunEnd ? lastBacktickRunEnd : i + 1;
			if (i >= lastBacktickRunEnd) {
				while (tickEnd < text.length && text[tickEnd] === '`') tickEnd += 1;
				lastBacktickRunEnd = tickEnd;
			}
			const tickLen = tickEnd - i;
			const failedFrom = noCloseBacktick?.get(tickLen) ?? Infinity;
			let close = -1;
			if (tickEnd < failedFrom && tickEnd < text.length) {
				const ticks = text.slice(i, tickEnd);
				close = text.indexOf(ticks, tickEnd);
				if (close === -1) {
					if (!noCloseBacktick) noCloseBacktick = new Map();
					noCloseBacktick.set(tickLen, tickEnd);
				}
			}
			if (close > tickEnd) {
				flush();
				segments.push({
					text: text.slice(tickEnd, close),
					bold: marks.bold,
					italic: marks.italic,
					code: true,
					strike: marks.strike,
					href: null
				});
				i = close + tickLen;
				continue;
			}
		}

		// Link / image: [text](url)  ![alt](url) — URL may contain balanced parens.
		if (ch === '[' || (ch === '!' && text[i + 1] === '[')) {
			const bracket = ch === '!' ? i + 1 : i;
			let closeBracket = -1;
			if (bracket + 1 < noCloseBracketFrom) {
				closeBracket = text.indexOf(']', bracket + 1);
				if (closeBracket === -1) {
					noCloseBracketFrom = bracket + 1;
				}
			}
			let linkText: string | null = null;
			let linkUrl = '';
			let consumed = 0;
			if (closeBracket > bracket && text[closeBracket + 1] === '(') {
				const closeParen = findMatchingParen(closeBracket + 1);
				if (closeParen !== -1) {
					linkText = text.slice(bracket + 1, closeBracket);
					linkUrl = text.slice(closeBracket + 2, closeParen);
					consumed = closeParen - i + 1;
				}
			}
			if (linkText !== null) {
				const href = safeHref(linkUrl);
				flush();
				const inner = parseInline(linkText, marks, depth + 1);
				if (inner.length === 0) {
					segments.push({ text: linkText, ...marks, code: false, href });
				} else {
					for (const seg of inner) segments.push(href && !seg.href ? { ...seg, href } : seg);
				}
				i += consumed;
				continue;
			}
		}

		// Autolink <https://example.com>
		if (ch === '<') {
			AUTOLINK_RE.lastIndex = i;
			const auto = AUTOLINK_RE.exec(text);
			if (auto) {
				flush();
				segments.push({ text: auto[1], ...marks, code: false, href: safeHref(auto[1]) });
				i += auto[0].length;
				continue;
			}
			// Any other <...> is literal text (no raw HTML passthrough).
			pushText(ch);
			i += 1;
			continue;
		}

		// Bare URL
		if (ch === 'h' || ch === 'H') {
			BARE_URL_RE.lastIndex = i;
			const bareMatch = BARE_URL_RE.exec(text);
			if (bareMatch) {
				const bare = bareMatch[0];
				const cleaned = bare.replace(/[.,;:!?]+$/, '').replace(/[)\]]$/, (m, _off: number, s: string) => {
					const open = m === ')' ? '(' : '[';
					return s.split(m).length - 1 > s.split(open).length - 1 ? '' : m;
				});
				if (cleaned.length > 'https://'.length) {
					flush();
					segments.push({ text: cleaned, ...marks, code: false, href: safeHref(cleaned) });
					i += cleaned.length;
					continue;
				}
			}
		}

		// Emphasis with * (***text*** -> **text** -> *text*)
		if (ch === '*') {
			if (text.startsWith('***', i)) {
				const searchFrom = i + 4;
				let end = -1;
				if (searchFrom < noTripleStarFrom) {
					end = text.indexOf('***', searchFrom);
					if (end === -1) noTripleStarFrom = searchFrom;
				}
				if (end !== -1) {
					pushParsed(text.slice(i + 3, end), { bold: true, italic: true });
					i = end + 3;
					continue;
				}
			}
			if (text.startsWith('**', i)) {
				const searchFrom = i + 3;
				let end = -1;
				if (searchFrom < noDoubleStarFrom) {
					end = text.indexOf('**', searchFrom);
					if (end === -1) noDoubleStarFrom = searchFrom;
				}
				if (end !== -1 && text.slice(i + 2, end).trim()) {
					pushParsed(text.slice(i + 2, end), { bold: true });
					i = end + 2;
					continue;
				}
			}
			const searchFrom = i + 1;
			let end = -1;
			if (searchFrom < noSingleStarFrom) {
				end = text.indexOf('*', searchFrom);
				if (end === -1) noSingleStarFrom = searchFrom;
			}
			if (end > i + 1 && text.slice(i + 1, end).trim()) {
				pushParsed(text.slice(i + 1, end), { italic: true });
				i = end + 1;
				continue;
			}
		}

		// Emphasis with _ (___text___ -> __text__ -> _text_, guarding intra-word underscores like snake_case)
		if (ch === '_') {
			if (text.startsWith('___', i)) {
				const searchFrom = i + 4;
				let end = -1;
				if (searchFrom < noTripleUnderFrom) {
					end = text.indexOf('___', searchFrom);
					if (end === -1) noTripleUnderFrom = searchFrom;
				}
				if (end !== -1) {
					pushParsed(text.slice(i + 3, end), { bold: true, italic: true });
					i = end + 3;
					continue;
				}
			}
			if (text.startsWith('__', i)) {
				const searchFrom = i + 3;
				let end = -1;
				if (searchFrom < noDoubleUnderFrom) {
					end = text.indexOf('__', searchFrom);
					if (end === -1) noDoubleUnderFrom = searchFrom;
				}
				if (end !== -1 && text.slice(i + 2, end).trim()) {
					pushParsed(text.slice(i + 2, end), { bold: true });
					i = end + 2;
					continue;
				}
			}
			if (i === 0 || !/[A-Za-z0-9_]/.test(text[i - 1])) {
				const searchFrom = i + 1;
				let end = -1;
				if (searchFrom < noSingleUnderFrom) {
					end = text.indexOf('_', searchFrom);
					if (end === -1) noSingleUnderFrom = searchFrom;
				}
				if (end > i + 1 && text.slice(i + 1, end).trim() && !/[\s_]/.test(text[end + 1] ?? '')) {
					pushParsed(text.slice(i + 1, end), { italic: true });
					i = end + 1;
					continue;
				}
			}
		}

		// Strikethrough ~~text~~
		if (ch === '~' && text.startsWith('~~', i)) {
			const searchFrom = i + 3;
			let end = -1;
			if (searchFrom < noStrikeFrom) {
				end = text.indexOf('~~', searchFrom);
				if (end === -1) noStrikeFrom = searchFrom;
			}
			if (end !== -1 && text.slice(i + 2, end).trim()) {
				pushParsed(text.slice(i + 2, end), { strike: true });
				i = end + 2;
				continue;
			}
		}

		pushText(ch);
		i += 1;
	}
	flush();
	return segments;
}

const FENCE_RE = /^\s{0,3}(```+|~~~+)\s*([^\s`~]*)/;
const HEADING_RE = /^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/;
const HR_RE = /^\s{0,3}((-\s*){3,}|(\*\s*){3,}|(_\s*){3,})$/;
const QUOTE_RE = /^\s{0,3}>\s?/;
const UL_RE = /^(\s*)[-*+]\s+(.*)$/;
const OL_RE = /^(\s*)(\d{1,9})[.)]\s+(.*)$/;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/;

function splitTableRow(line: string): string[] {
	let row = line.trim();
	if (row.startsWith('|')) row = row.slice(1);
	if (row.endsWith('|') && !row.endsWith('\\|')) row = row.slice(0, -1);
	return row.split('|').map((cell) => cell.trim().replace(/\\\|/g, '|'));
}

function startsBlock(line: string, next: string | undefined): boolean {
	return (
		FENCE_RE.test(line) ||
		HEADING_RE.test(line) ||
		HR_RE.test(line) ||
		QUOTE_RE.test(line) ||
		UL_RE.test(line) ||
		OL_RE.test(line) ||
		(line.includes('|') && next !== undefined && TABLE_SEP_RE.test(next))
	);
}

function stripLeadingQuotes(line: string): string {
	let pos = 0;
	while (pos < line.length) {
		let spaces = 0;
		while (spaces < 3 && pos + spaces < line.length && /\s/.test(line[pos + spaces])) {
			spaces += 1;
		}
		if (line[pos + spaces] !== '>') break;
		pos += spaces + 1;
		if (pos < line.length && /\s/.test(line[pos])) {
			pos += 1;
		}
	}
	return line.slice(pos);
}

export function parseMarkdown(source: string): MarkdownBlock[] {
	return parseBlocks(source, 0);
}

function parseBlocks(source: string, depth: number): MarkdownBlock[] {
	const lines = (source ?? '').replace(/\r\n?/g, '\n').split('\n');
	const blocks: MarkdownBlock[] = [];
	let i = 0;

	while (i < lines.length) {
		const line = lines[i];
		if (!line.trim()) {
			i += 1;
			continue;
		}

		// Fenced code
		const fence = line.match(FENCE_RE);
		if (fence) {
			const marker = fence[1][0];
			const lang = fence[2]?.trim() || null;
			const body: string[] = [];
			i += 1;
			while (i < lines.length) {
				const close = lines[i].match(/^\s{0,3}(```+|~~~+)\s*$/);
				if (close && close[1][0] === marker) {
					i += 1;
					break;
				}
				body.push(lines[i]);
				i += 1;
			}
			blocks.push({ type: 'code', lang, text: body.join('\n') });
			continue;
		}

		// Heading
		const heading = line.match(HEADING_RE);
		if (heading) {
			blocks.push({ type: 'heading', level: heading[1].length, segments: parseInline(heading[2].trim()) });
			i += 1;
			continue;
		}

		// Horizontal rule
		if (HR_RE.test(line)) {
			blocks.push({ type: 'hr' });
			i += 1;
			continue;
		}

		// Table
		if (line.includes('|') && i + 1 < lines.length && TABLE_SEP_RE.test(lines[i + 1])) {
			const header = splitTableRow(line).map((cell) => parseInline(cell));
			i += 2;
			const rows: InlineSegment[][][] = [];
			while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
				rows.push(splitTableRow(lines[i]).map((cell) => parseInline(cell)));
				i += 1;
			}
			blocks.push({ type: 'table', header, rows });
			continue;
		}

		// Blockquote (parsed recursively up to MAX_BLOCK_DEPTH so nested blocks render safely)
		if (QUOTE_RE.test(line)) {
			const inner: string[] = [];
			while (i < lines.length && (QUOTE_RE.test(lines[i]) || (lines[i].trim() && inner.length && !startsBlock(lines[i], lines[i + 1])))) {
				inner.push(lines[i].replace(QUOTE_RE, ''));
				i += 1;
			}
			if (depth >= MAX_BLOCK_DEPTH) {
				const flattened = inner
					.map((l) => stripLeadingQuotes(l).trim())
					.filter(Boolean)
					.join(' ');
				if (flattened) {
					blocks.push({ type: 'paragraph', segments: parseInline(flattened) });
				}
			} else {
				blocks.push({ type: 'quote', children: parseBlocks(inner.join('\n'), depth + 1) });
			}
			continue;
		}

		// Lists
		if (UL_RE.test(line) || OL_RE.test(line)) {
			const ordered = OL_RE.test(line);
			const start = ordered ? Number(line.match(OL_RE)?.[2] ?? 1) : 1;
			const items: ListItem[] = [];
			while (i < lines.length) {
				const current = lines[i];
				const ul = current.match(UL_RE);
				const ol = current.match(OL_RE);
				const match = ordered ? ol : ul;
				// Allow switching marker style for unordered lists only.
				const anyU = ul;
				if (!current.trim()) {
					// Blank line ends the list unless a later item follows immediately-ish;
					// keep simple: peek ahead.
					let j = i + 1;
					while (j < lines.length && !lines[j].trim()) j += 1;
					if (j < lines.length && (ordered ? OL_RE.test(lines[j]) : UL_RE.test(lines[j]))) {
						i = j;
						continue;
					}
					break;
				}
				if (!match && !(ordered && !anyU)) break;
				if (ordered && !ol) break;
				if (!ordered && !ul) break;
				const indent = (match?.[1] ?? '').replace(/\t/g, '  ').length;
				const level = Math.min(3, Math.floor(indent / 2));
				let raw = (ordered ? ol?.[3] : ul?.[2]) ?? '';
				let checked: boolean | null = null;
				const task = raw.match(/^\[([ xX])\]\s+/);
				if (task) {
					checked = task[1].toLowerCase() === 'x';
					raw = raw.slice(task[0].length);
				}
				const itemLines = [raw.trim()];
				i += 1;
				// Continuation lines: indented, non-blank, not a new item/block.
				while (i < lines.length && lines[i].trim() && !UL_RE.test(lines[i]) && !OL_RE.test(lines[i]) && !startsBlock(lines[i], lines[i + 1])) {
					itemLines.push(lines[i].trim());
					i += 1;
				}
				items.push({ segments: parseInline(itemLines.join(' ')), checked, level });
			}
			if (items.length) blocks.push({ type: 'list', ordered, start, items });
			continue;
		}

		// Paragraph: collect until blank line or another block starts.
		const para: string[] = [line.trim()];
		i += 1;
		while (i < lines.length && lines[i].trim() && !startsBlock(lines[i], lines[i + 1])) {
			para.push(lines[i].trim());
			i += 1;
		}
		blocks.push({ type: 'paragraph', segments: parseInline(para.join(' ')) });
	}

	return blocks;
}

const HTML_ESCAPE_RE = /[&<>"']/g;
const HTML_ESCAPES: Record<string, string> = {
	'&': '&amp;',
	'<': '&lt;',
	'>': '&gt;',
	'"': '&quot;',
	"'": '&#39;'
};

export function escapeHtml(value: string): string {
	return value.replace(HTML_ESCAPE_RE, (ch) => HTML_ESCAPES[ch]);
}

// Iterative (no recursion) so rendering stays depth-bounded even if a
// caller hands us blocks that bypassed the parser cap.
export function flattenQuoteText(rootBlocks: MarkdownBlock[]): string {
	const parts: string[] = [];
	const stack: MarkdownBlock[] = [...rootBlocks].reverse();
	while (stack.length > 0) {
		const current = stack.pop()!;
		if (current.type === 'quote') {
			for (let j = current.children.length - 1; j >= 0; j -= 1) {
				stack.push(current.children[j]);
			}
		} else if (current.type === 'paragraph' || current.type === 'heading') {
			const text = current.segments.map((s) => s.text).join('');
			if (text) parts.push(text);
		} else if (current.type === 'code') {
			if (current.text) parts.push(current.text);
		} else if (current.type === 'list') {
			for (const item of current.items) {
				const text = item.segments.map((s) => s.text).join('');
				if (text) parts.push(text);
			}
		} else if (current.type === 'table') {
			for (const row of [current.header, ...current.rows]) {
				const rowText = row
					.map((cell) => cell.map((s) => s.text).join(''))
					.filter(Boolean)
					.join(' ');
				if (rowText) parts.push(rowText);
			}
		}
	}
	return parts.join(' ');
}

const LINK_CLASS =
	'text-primary-400 underline underline-offset-4 wrap-anywhere transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400';

const HEADING_SIZES: Record<number, string> = {
	2: 'text-2xl',
	3: 'text-xl',
	4: 'text-lg',
	5: 'text-base',
	6: 'text-base'
};

const INDENT_CLASSES = ['ml-0', 'ml-4', 'ml-8', 'ml-12'];

function indentClassFor(level: number): string {
	const safeLevel = Number.isFinite(level) ? Math.floor(level) : 0;
	return INDENT_CLASSES[Math.min(INDENT_CLASSES.length - 1, Math.max(0, safeLevel))];
}

function renderInlineHtml(segments: InlineSegment[]): string {
	let out = '';
	for (const segment of segments) {
		const text = escapeHtml(segment.text);
		if (segment.code) {
			out += `<code class="rounded bg-surface-800 px-1.5 py-0.5 font-mono text-sm text-primary-200 wrap-anywhere">${text}</code>`;
			continue;
		}
		const href = segment.href ? safeHref(segment.href) : null;
		const content = href
			? `<a class="${LINK_CLASS}" href="${escapeHtml(href)}" rel="noopener noreferrer">${text}</a>`
			: text;
		if (segment.bold && segment.italic) {
			out += `<strong><em>${content}</em></strong>`;
		} else if (segment.bold) {
			out += `<strong>${content}</strong>`;
		} else if (segment.italic) {
			out += `<em>${content}</em>`;
		} else if (segment.strike) {
			out += `<s>${content}</s>`;
		} else {
			out += content;
		}
	}
	return out;
}

function renderBlocksHtml(blocks: MarkdownBlock[], depth: number): string {
	let inner = '';
	for (const block of blocks) {
		if (block.type === 'heading') {
			const rawLevel = Number.isFinite(block.level) ? Math.floor(block.level) : 1;
			const clamped = Math.min(6, Math.max(2, rawLevel + 1));
			const tag = `h${clamped}`;
			inner += `<${tag} class="mt-8 mb-3 font-semibold leading-snug tracking-tight text-surface-50 wrap-anywhere first:mt-0 ${HEADING_SIZES[clamped]}">${renderInlineHtml(block.segments)}</${tag}>`;
		} else if (block.type === 'paragraph') {
			inner += `<p class="mb-5 leading-7 wrap-anywhere last:mb-0">${renderInlineHtml(block.segments)}</p>`;
		} else if (block.type === 'code') {
			inner += `<pre tabindex="0" role="region" aria-label="Code block" class="mb-5 overflow-x-auto rounded-lg border border-surface-800 bg-surface-900 p-4 last:mb-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"><code class="font-mono text-sm leading-6 text-surface-100">${escapeHtml(block.text)}</code></pre>`;
		} else if (block.type === 'quote') {
			if (depth < MAX_BLOCK_DEPTH) {
				inner += `<blockquote class="mb-5 border-l-2 border-surface-700 pl-5 text-surface-300 last:mb-0">${renderBlocksHtml(block.children, depth + 1)}</blockquote>`;
			} else {
				const flattened = flattenQuoteText(block.children);
				if (flattened) {
					inner += `<p class="mb-5 leading-7 wrap-anywhere last:mb-0">${escapeHtml(flattened)}</p>`;
				}
			}
		} else if (block.type === 'hr') {
			inner += '<hr class="my-8 border-t border-surface-800" />';
		} else if (block.type === 'list') {
			let itemsHtml = '';
			for (const item of block.items) {
				const checkbox =
					item.checked !== null
						? `<span aria-hidden="true" class="text-primary-400">${item.checked ? '☑ ' : '☐ '}</span><span class="sr-only">${item.checked ? 'Done:' : 'Not done:'}</span>`
						: '';
				itemsHtml += `<li class="wrap-anywhere ${indentClassFor(item.level)}">${checkbox}${renderInlineHtml(item.segments)}</li>`;
			}
			if (block.ordered) {
				const startAttr = Number.isFinite(block.start) ? Math.floor(block.start) : 1;
				inner += `<ol class="mb-5 list-decimal space-y-1 pl-6 leading-7 marker:text-primary-400 last:mb-0" start="${startAttr}">${itemsHtml}</ol>`;
			} else {
				inner += `<ul class="mb-5 list-disc space-y-1 pl-6 leading-7 marker:text-primary-400 last:mb-0">${itemsHtml}</ul>`;
			}
		} else if (block.type === 'table') {
			let headerHtml = '';
			for (const cell of block.header) {
				headerHtml += `<th scope="col" class="px-3 py-2 text-left font-medium text-surface-200 wrap-anywhere">${renderInlineHtml(cell)}</th>`;
			}
			let bodyHtml = '';
			for (const row of block.rows) {
				let cellsHtml = '';
				for (const cell of row) {
					cellsHtml += `<td class="px-3 py-2 align-top wrap-anywhere">${renderInlineHtml(cell)}</td>`;
				}
				bodyHtml += `<tr>${cellsHtml}</tr>`;
			}
			inner += `<div tabindex="0" role="region" aria-label="Data table" class="mb-5 overflow-x-auto last:mb-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"><table class="w-full border-collapse text-sm"><thead><tr class="border-b border-surface-700">${headerHtml}</tr></thead><tbody class="divide-y divide-surface-800">${bodyHtml}</tbody></table></div>`;
		}
	}
	return `<div class="min-w-0 text-base leading-relaxed text-surface-100">${inner}</div>`;
}

export function renderMarkdownHtml(blocks: MarkdownBlock[]): string {
	if (blocks.length === 0) return '';
	return renderBlocksHtml(blocks, 0);
}
