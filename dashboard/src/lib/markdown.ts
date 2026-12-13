/**
 * Minimal, safe Markdown -> block/segment model.
 *
 * Deliberately dependency-free: the reader renders these segments with
 * Svelte text interpolation only (never {@html}), so raw HTML in a source
 * document is always shown as literal text. Links are allow-listed to
 * http(s), mailto and same-site relative targets.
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

export const MAX_BLOCK_DEPTH = 16;
export const MAX_INLINE_DEPTH = 16;

export function safeHref(raw: string): string | null {
	const value = raw.trim();
	if (!value) return null;
	// Strip a trailing Markdown title: [text](url "title")
	const match = value.match(/^(\S+)(?:\s+["'(].*)?$/s);
	const url = (match ? match[1] : value).replace(/^<|>$/g, '');
	if (!url || /\s/.test(url)) return null;
	if (url.startsWith('//')) return null;
	if (/^(https?|mailto):/i.test(url)) return url;
	// Same-site relative targets only (no protocol-relative, no scheme).
	if (/^[a-z][a-z0-9+.-]*:/i.test(url)) return null;
	if (url.startsWith('/') || url.startsWith('#') || url.startsWith('./') || url.startsWith('../')) {
		return url;
	}
	// Bare relative path such as "memories/agent/1" — keep readable & safe.
	if (!url.includes('\\')) return url;
	return null;
}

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

	let i = 0;
	while (i < text.length) {
		const rest = text.slice(i);
		const ch = text[i];

		// Inline code (`code` or ``code``)
		if (ch === '`') {
			const ticks = rest.match(/^`+/)?.[0] ?? '`';
			const close = rest.indexOf(ticks, ticks.length);
			if (close > ticks.length) {
				flush();
				segments.push({
					text: rest.slice(ticks.length, close),
					bold: marks.bold,
					italic: marks.italic,
					code: true,
					strike: marks.strike,
					href: null
				});
				i += close + ticks.length;
				continue;
			}
		}

		// Link / image: [text](url)  ![alt](url) — URL may contain balanced parens.
		if (ch === '[' || (ch === '!' && text[i + 1] === '[')) {
			const bracket = ch === '!' ? i + 1 : i;
			const closeBracket = text.indexOf(']', bracket + 1);
			let linkText: string | null = null;
			let linkUrl = '';
			let consumed = 0;
			if (closeBracket > bracket && text[closeBracket + 1] === '(') {
				let parenDepth = 0;
				for (let j = closeBracket + 1; j < text.length; j += 1) {
					if (text[j] === '\\') {
						j += 1;
					} else if (text[j] === '(') {
						parenDepth += 1;
					} else if (text[j] === ')') {
						parenDepth -= 1;
						if (parenDepth === 0) {
							linkText = text.slice(bracket + 1, closeBracket);
							linkUrl = text.slice(closeBracket + 2, j);
							consumed = j - i + 1;
							break;
						}
					}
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
			const auto = rest.match(/^<(https?:\/\/[^>\s]+)>/i);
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
		if ((ch === 'h' || ch === 'H') && /^https?:\/\//i.test(rest)) {
			const bare = rest.match(/^https?:\/\/[^\s<]+/i)?.[0] ?? '';
			const cleaned = bare.replace(/[.,;:!?]+$/, '').replace(/[)\]]$/, (m, off: number, s: string) => {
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

		// Bold+italic ***text*** / ___text___
		const triple = rest.match(/^\*\*\*([\s\S]+?)\*\*\*/) ?? rest.match(/^___([\s\S]+?)___/);
		if (triple) {
			pushParsed(triple[1], { bold: true, italic: true });
			i += triple[0].length;
			continue;
		}

		// Bold **text** / __text__
		const bold = rest.match(/^\*\*([\s\S]+?)\*\*/) ?? rest.match(/^__([\s\S]+?)__/);
		if (bold && bold[1].trim()) {
			pushParsed(bold[1], { bold: true });
			i += bold[0].length;
			continue;
		}

		// Strikethrough ~~text~~
		const strike = rest.match(/^~~([\s\S]+?)~~/);
		if (strike && strike[1].trim()) {
			pushParsed(strike[1], { strike: true });
			i += strike[0].length;
			continue;
		}

		// Italic *text* / _text_ (guard intra-word underscores like snake_case)
		if (ch === '*') {
			const end = text.indexOf('*', i + 1);
			if (end > i + 1 && text.slice(i + 1, end).trim()) {
				pushParsed(text.slice(i + 1, end), { italic: true });
				i = end + 1;
				continue;
			}
		}
		if (ch === '_' && (i === 0 || !/[A-Za-z0-9_]/.test(text[i - 1]))) {
			const end = text.indexOf('_', i + 1);
			if (end > i + 1 && text.slice(i + 1, end).trim() && !/[\s_]/.test(text[end + 1] ?? '')) {
				pushParsed(text.slice(i + 1, end), { italic: true });
				i = end + 1;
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
