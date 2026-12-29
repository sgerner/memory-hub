import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');

/**
 * Extract the class token list from an opening HTML/Svelte tag string.
 * @param {string} tag
 * @returns {string[]}
 */
function classTokens(tag) {
	const match = tag.match(/\bclass="([^"]*)"/);
	assert.ok(match, `Expected class attribute on tag: ${tag}`);
	return match[1].trim().split(/\s+/).filter(Boolean);
}

test('EnrichmentProvider.svelte applies persistent underline classes to ChatGPT device login URL and Try again button without .anchor focus reset', async () => {
	const source = await readFile(
		path.join(dashboardDir, 'src', 'routes', 'settings', 'EnrichmentProvider.svelte'),
		'utf8'
	);

	const deviceLinkMatch = source.match(/<a\b[^>]*href=\{chatgpt\.url\}[^>]*>\{chatgpt\.url\}<\/a>/);
	assert.ok(deviceLinkMatch, 'Expected ChatGPT device login <a> element in EnrichmentProvider.svelte');
	const deviceClasses = classTokens(deviceLinkMatch[0]);
	assert.ok(deviceClasses.includes('underline'), 'Device login link must include persistent underline class');
	assert.ok(deviceClasses.includes('underline-offset-4'), 'Device login link must include underline-offset-4');
	assert.ok(
		!deviceClasses.includes('anchor'),
		'Device login link must not use .anchor whose :focus/:active rules reset text-decoration to none'
	);

	const retryButtonMatch = source.match(/<button\b[^\n]*>Try again<\/button>/);
	assert.ok(retryButtonMatch, 'Expected Try again <button> element in EnrichmentProvider.svelte');
	const retryClasses = classTokens(retryButtonMatch[0]);
	assert.ok(retryClasses.includes('underline'), 'Try again button must include persistent underline class');
	assert.ok(retryClasses.includes('underline-offset-4'), 'Try again button must include underline-offset-4');
	assert.ok(
		!retryClasses.includes('anchor'),
		'Try again button must not use .anchor whose :focus/:active rules reset text-decoration to none'
	);
});

test('personal/+page.svelte applies persistent underline and focus-visible outline to Supersedes and Superseded by links while keeping non-linked IDs plain', async () => {
	const source = await readFile(
		path.join(dashboardDir, 'src', 'routes', 'personal', '+page.svelte'),
		'utf8'
	);

	const supersedesLinkMatch = source.match(
		/<a\b[^>]*href=\{version\.supersedes\.href\}[^>]*>\{version\.supersedes\.id\}<\/a>/
	);
	assert.ok(supersedesLinkMatch, 'Expected Supersedes <a> element in personal/+page.svelte');
	const supersedesClasses = classTokens(supersedesLinkMatch[0]);
	assert.ok(supersedesClasses.includes('underline'), 'Supersedes link must include persistent underline class');
	assert.ok(!supersedesClasses.includes('hover:underline'), 'Supersedes link must not rely on hover:underline');
	assert.ok(supersedesClasses.includes('focus-visible:outline-2'), 'Supersedes link must include focus-visible:outline-2');
	assert.ok(
		supersedesClasses.includes('focus-visible:outline-offset-2'),
		'Supersedes link must include focus-visible:outline-offset-2'
	);
	assert.ok(
		supersedesClasses.includes('focus-visible:outline-primary-400'),
		'Supersedes link must include focus-visible:outline-primary-400'
	);

	const supersededByLinkMatch = source.match(
		/<a\b[^>]*href=\{version\.supersededBy\.href\}[^>]*>\{version\.supersededBy\.id\}<\/a>/
	);
	assert.ok(supersededByLinkMatch, 'Expected Superseded by <a> element in personal/+page.svelte');
	const supersededByClasses = classTokens(supersededByLinkMatch[0]);
	assert.ok(supersededByClasses.includes('underline'), 'Superseded by link must include persistent underline class');
	assert.ok(!supersededByClasses.includes('hover:underline'), 'Superseded by link must not rely on hover:underline');
	assert.ok(
		supersededByClasses.includes('focus-visible:outline-2'),
		'Superseded by link must include focus-visible:outline-2'
	);
	assert.ok(
		supersededByClasses.includes('focus-visible:outline-offset-2'),
		'Superseded by link must include focus-visible:outline-offset-2'
	);
	assert.ok(
		supersededByClasses.includes('focus-visible:outline-primary-400'),
		'Superseded by link must include focus-visible:outline-primary-400'
	);

	const plainSupersedesMatch = source.match(/<span\b[^>]*>\{version\.supersedes\.id\}<\/span>/);
	assert.ok(plainSupersedesMatch, 'Expected non-linked Supersedes <span> element');
	assert.ok(
		!classTokens(plainSupersedesMatch[0]).includes('underline'),
		'Non-linked Supersedes ID must remain un-underlined'
	);

	const plainSupersededByMatch = source.match(/<span\b[^>]*>\{version\.supersededBy\.id\}<\/span>/);
	assert.ok(plainSupersededByMatch, 'Expected non-linked Superseded by <span> element');
	assert.ok(
		!classTokens(plainSupersededByMatch[0]).includes('underline'),
		'Non-linked Superseded by ID must remain un-underlined'
	);
});

test('memories/[category]/[id]/+page.svelte applies persistent underline to clickable revision #id links while keeping current revision plain', async () => {
	const source = await readFile(
		path.join(dashboardDir, 'src', 'routes', 'memories', '[category]', '[id]', '+page.svelte'),
		'utf8'
	);

	const revisionLinkMatch = source.match(
		/<a\b(?:(?!<a\b)[\s\S])*?href=\{item\.href\}[^>]*>\s*\{item\.category !== data\.memory\.category \? `\$\{item\.category\} \/ #\$\{item\.id\}` : `#\$\{item\.id\}`\}\s*<\/a>/
	);
	assert.ok(revisionLinkMatch, 'Expected clickable revision #id <a> element in memories/[category]/[id]/+page.svelte');
	const revisionClasses = classTokens(revisionLinkMatch[0]);
	assert.ok(revisionClasses.includes('underline'), 'Clickable revision #id link must include persistent underline class');
	assert.ok(
		revisionClasses.includes('underline-offset-4'),
		'Clickable revision #id link must include underline-offset-4'
	);

	const currentRevisionMatch = source.match(
		/<div\b[^>]*>\s*\{item\.category !== data\.memory\.category \? `\$\{item\.category\} \/ #\$\{item\.id\}` : `#\$\{item\.id\}`\}\s*<\/div>/
	);
	assert.ok(currentRevisionMatch, 'Expected non-linked current revision #id <div> element');
	assert.ok(
		!classTokens(currentRevisionMatch[0]).includes('underline'),
		'Non-linked current revision #id must remain un-underlined'
	);
});

test('app.css keeps global Skeleton anchor theme variables unchanged', async () => {
	const appCss = await readFile(path.join(dashboardDir, 'src', 'app.css'), 'utf8');
	assert.ok(!appCss.includes('--anchor-'), 'app.css must not override global --anchor-* theme variables');
});
