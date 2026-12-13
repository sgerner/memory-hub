import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const srcDir = path.resolve(__dirname, '..', 'src');

const SCANNED_EXTENSIONS = new Set(['.svelte', '.css', '.ts', '.js', '.html']);

/**
 * Forbidden low-contrast text classes and CSS `color:` declarations.
 * Non-text usages (such as `background: var(--color-surface-500)` on status dots)
 * remain intentionally allowed so the Skeleton Cerberus palette stays intact.
 */
const FORBIDDEN_PATTERNS = [
	{
		label: 'text-surface-500',
		regex: /(?<![a-zA-Z0-9-])text-surface-500(?![a-zA-Z0-9-])/g
	},
	{
		label: 'text-secondary-400',
		regex: /(?<![a-zA-Z0-9-])text-secondary-400(?![a-zA-Z0-9-])/g
	},
	{
		label: 'color: var(--color-surface-500)',
		regex: /(?<![a-zA-Z0-9-])color\s*:\s*var\(\s*--color-surface-500\s*\)/g
	},
	{
		label: 'color: var(--color-secondary-400)',
		regex: /(?<![a-zA-Z0-9-])color\s*:\s*var\(\s*--color-secondary-400\s*\)/g
	}
];

/**
 * Scan source text and return line-level violations.
 * @param {string} content
 * @param {string} fileLabel
 * @returns {string[]}
 */
function findContrastTokenViolations(content, fileLabel) {
	const violations = [];
	const lines = content.split(/\r?\n/);
	for (let i = 0; i < lines.length; i += 1) {
		const line = lines[i];
		for (const { label, regex } of FORBIDDEN_PATTERNS) {
			regex.lastIndex = 0;
			if (regex.test(line)) {
				violations.push(`${fileLabel}:${i + 1} uses forbidden low-contrast token "${label}"`);
			}
		}
	}
	return violations;
}

/**
 * Recursively collect all files with scanned extensions under a directory.
 * @param {string} dir
 * @returns {Promise<string[]>}
 */
async function collectSourceFiles(dir) {
	const entries = await readdir(dir, { withFileTypes: true });
	const files = [];
	for (const entry of entries) {
		const fullPath = path.join(dir, entry.name);
		if (entry.isDirectory()) {
			files.push(...(await collectSourceFiles(fullPath)));
		} else if (entry.isFile() && SCANNED_EXTENSIONS.has(path.extname(entry.name))) {
			files.push(fullPath);
		}
	}
	return files;
}

test('dashboard/src uses semantic contrast tokens instead of low-contrast palette text tokens', async () => {
	const files = await collectSourceFiles(srcDir);
	assert.ok(files.length > 0, 'Expected source files under dashboard/src');

	const violations = [];
	for (const file of files) {
		const content = await readFile(file, 'utf-8');
		const relPath = path.relative(path.resolve(__dirname, '..'), file);
		violations.push(...findContrastTokenViolations(content, relPath));
	}

	assert.deepEqual(
		violations,
		[],
		`Found forbidden low-contrast text tokens in dashboard/src:\n${violations.join('\n')}`
	);
});

test('contrast token scanner flags forbidden text tokens and ignores non-text palette fills', () => {
	const fixture = [
		'<p class="text-surface-500">low contrast helper</p>',
		'<span class="text-secondary-400">low contrast tag</span>',
		'.bad-a { color: var(--color-surface-500); }',
		'.bad-b { color: var(--color-secondary-400); }',
		'.ok-dot { background: var(--color-surface-500); }',
		'.ok-border { border-color: var(--color-secondary-400); }',
		'<p class="text-muted text-subtle text-accent-secondary">high contrast</p>'
	].join('\n');

	const violations = findContrastTokenViolations(fixture, 'fixture.svelte');
	assert.equal(violations.length, 4);
	assert.match(violations[0], /fixture\.svelte:1.*text-surface-500/);
	assert.match(violations[1], /fixture\.svelte:2.*text-secondary-400/);
	assert.match(violations[2], /fixture\.svelte:3.*color: var\(--color-surface-500\)/);
	assert.match(violations[3], /fixture\.svelte:4.*color: var\(--color-secondary-400\)/);
});
