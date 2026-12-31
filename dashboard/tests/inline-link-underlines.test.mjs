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

test('mail/+page.svelte applies persistent underline to Review draft and View message history links without hover:underline or .anchor', async () => {
	const source = await readFile(
		path.join(dashboardDir, 'src', 'routes', 'mail', '+page.svelte'),
		'utf8'
	);

	const reviewDraftMatch = source.match(/<a\b(?:(?!<a\b)[\s\S])*?>Review draft<\/a\s*>/);
	assert.ok(reviewDraftMatch, 'Expected Review draft <a> element in mail/+page.svelte');
	const reviewDraftClasses = classTokens(reviewDraftMatch[0]);
	assert.ok(reviewDraftClasses.includes('underline'), 'Review draft link must include persistent underline class');
	assert.ok(reviewDraftClasses.includes('underline-offset-4'), 'Review draft link must include underline-offset-4');
	assert.ok(!reviewDraftClasses.includes('hover:underline'), 'Review draft link must not rely on hover:underline');
	assert.ok(!reviewDraftClasses.includes('anchor'), 'Review draft link must not use .anchor');
	assert.ok(reviewDraftClasses.includes('focus-visible:outline-2'), 'Review draft link must include focus-visible:outline-2');
	assert.ok(
		reviewDraftClasses.includes('focus-visible:outline-offset-2'),
		'Review draft link must include focus-visible:outline-offset-2'
	);
	assert.ok(
		reviewDraftClasses.includes('focus-visible:outline-primary-400'),
		'Review draft link must include focus-visible:outline-primary-400'
	);

	const viewMessageMatch = source.match(/<a\b(?:(?!<a\b)[\s\S])*?>View message<\/a\s*>/);
	assert.ok(viewMessageMatch, 'Expected View message <a> element in mail/+page.svelte');
	const viewMessageClasses = classTokens(viewMessageMatch[0]);
	assert.ok(viewMessageClasses.includes('underline'), 'View message link must include persistent underline class');
	assert.ok(viewMessageClasses.includes('underline-offset-4'), 'View message link must include underline-offset-4');
	assert.ok(!viewMessageClasses.includes('hover:underline'), 'View message link must not rely on hover:underline');
	assert.ok(!viewMessageClasses.includes('anchor'), 'View message link must not use .anchor');
	assert.ok(viewMessageClasses.includes('focus-visible:outline-2'), 'View message link must include focus-visible:outline-2');
	assert.ok(
		viewMessageClasses.includes('focus-visible:outline-offset-2'),
		'View message link must include focus-visible:outline-offset-2'
	);
	assert.ok(
		viewMessageClasses.includes('focus-visible:outline-primary-400'),
		'View message link must include focus-visible:outline-primary-400'
	);
});

test('personal/Outcomes.svelte link constant applies persistent underline and focus-visible outline offset without hover:underline or .anchor', async () => {
	const source = await readFile(
		path.join(dashboardDir, 'src', 'routes', 'personal', 'Outcomes.svelte'),
		'utf8'
	);

	const linkConstMatch = source.match(/const\s+link\s*=\s*'([^']+)';/);
	assert.ok(linkConstMatch, 'Expected shared link constant in personal/Outcomes.svelte');
	const linkClasses = linkConstMatch[1].trim().split(/\s+/).filter(Boolean);
	assert.ok(linkClasses.includes('underline'), 'Outcomes link constant must include persistent underline class');
	assert.ok(linkClasses.includes('underline-offset-4'), 'Outcomes link constant must include underline-offset-4');
	assert.ok(!linkClasses.includes('hover:underline'), 'Outcomes link constant must not rely on hover:underline');
	assert.ok(!linkClasses.includes('anchor'), 'Outcomes link constant must not use .anchor');
	assert.ok(linkClasses.includes('inline-flex'), 'Outcomes link constant must preserve inline-flex');
	assert.ok(linkClasses.includes('min-h-10'), 'Outcomes link constant must preserve min-h-10');
	assert.ok(linkClasses.includes('focus-visible:outline-2'), 'Outcomes link constant must include focus-visible:outline-2');
	assert.ok(
		linkClasses.includes('focus-visible:outline-offset-2'),
		'Outcomes link constant must include focus-visible:outline-offset-2'
	);
	assert.ok(
		linkClasses.includes('focus-visible:outline-primary-400'),
		'Outcomes link constant must include focus-visible:outline-primary-400'
	);

	assert.match(
		source,
		/<a\b[^>]*class=\{link\}[^>]*>Show all<\/a>/,
		'Show all link must use the shared link constant'
	);
	assert.match(
		source,
		/<button\b[^>]*class=\{link\}[^>]*>Details and history<\/button>/,
		'Details and history button must use the shared link constant'
	);
	assert.match(
		source,
		/<a\b[^>]*class=\{link\}[^>]*>Check coverage<\/a>/,
		'Check coverage link must use the shared link constant'
	);
});

test('personal/+page.svelte applies persistent underline to Hide expired and Show expired links without hover:underline or .anchor', async () => {
	const source = await readFile(
		path.join(dashboardDir, 'src', 'routes', 'personal', '+page.svelte'),
		'utf8'
	);

	const hideExpiredMatch = source.match(/<a\b[^>]*href="\/personal\?view=Inbox"[^>]*>Hide expired<\/a>/);
	assert.ok(hideExpiredMatch, 'Expected Hide expired <a> element in personal/+page.svelte');
	const hideExpiredClasses = classTokens(hideExpiredMatch[0]);
	assert.ok(hideExpiredClasses.includes('underline'), 'Hide expired link must include persistent underline class');
	assert.ok(hideExpiredClasses.includes('underline-offset-4'), 'Hide expired link must include underline-offset-4');
	assert.ok(!hideExpiredClasses.includes('hover:underline'), 'Hide expired link must not rely on hover:underline');
	assert.ok(!hideExpiredClasses.includes('anchor'), 'Hide expired link must not use .anchor');
	assert.ok(hideExpiredClasses.includes('focus-visible:outline-2'), 'Hide expired link must include focus-visible:outline-2');
	assert.ok(
		hideExpiredClasses.includes('focus-visible:outline-offset-2'),
		'Hide expired link must include focus-visible:outline-offset-2'
	);
	assert.ok(
		hideExpiredClasses.includes('focus-visible:outline-primary-400'),
		'Hide expired link must include focus-visible:outline-primary-400'
	);

	const showExpiredMatch = source.match(
		/<a\b[^>]*href="\/personal\?view=Inbox&include_expired=true"[^>]*>Show expired<\/a>/
	);
	assert.ok(showExpiredMatch, 'Expected Show expired <a> element in personal/+page.svelte');
	const showExpiredClasses = classTokens(showExpiredMatch[0]);
	assert.ok(showExpiredClasses.includes('underline'), 'Show expired link must include persistent underline class');
	assert.ok(showExpiredClasses.includes('underline-offset-4'), 'Show expired link must include underline-offset-4');
	assert.ok(!showExpiredClasses.includes('hover:underline'), 'Show expired link must not rely on hover:underline');
	assert.ok(!showExpiredClasses.includes('anchor'), 'Show expired link must not use .anchor');
	assert.ok(showExpiredClasses.includes('focus-visible:outline-2'), 'Show expired link must include focus-visible:outline-2');
	assert.ok(
		showExpiredClasses.includes('focus-visible:outline-offset-2'),
		'Show expired link must include focus-visible:outline-offset-2'
	);
	assert.ok(
		showExpiredClasses.includes('focus-visible:outline-primary-400'),
		'Show expired link must include focus-visible:outline-primary-400'
	);
});

test('personal/+page.svelte applies persistent underline and focus-visible outline to View saved work, Timeline Clear, View timeline, and Today Update links without hover:underline or .anchor', async () => {
	const source = await readFile(
		path.join(dashboardDir, 'src', 'routes', 'personal', '+page.svelte'),
		'utf8'
	);

	/**
	 * @param {string} label
	 * @param {RegExp} pattern
	 */
	function assertPersistentLink(label, pattern) {
		const match = source.match(pattern);
		assert.ok(match, `Expected ${label} <a> element in personal/+page.svelte`);
		const classes = classTokens(match[0]);
		assert.ok(classes.includes('underline'), `${label} must include persistent underline class`);
		assert.ok(classes.includes('underline-offset-4'), `${label} must include underline-offset-4`);
		assert.ok(!classes.includes('hover:underline'), `${label} must not rely on hover:underline`);
		assert.ok(!classes.includes('anchor'), `${label} must not use .anchor`);
		assert.ok(classes.includes('focus-visible:outline-2'), `${label} must include focus-visible:outline-2`);
		assert.ok(
			classes.includes('focus-visible:outline-offset-2'),
			`${label} must include focus-visible:outline-offset-2`
		);
		assert.ok(
			classes.includes('focus-visible:outline-primary-400'),
			`${label} must include focus-visible:outline-primary-400`
		);
	}

	assertPersistentLink(
		'View saved work link',
		/<a\b(?:(?!<a\b)[\s\S])*?>View saved work<\/a>/
	);
	assertPersistentLink(
		'Timeline Clear As of link',
		/<a\b[^>]*aria-label="Clear As of date filter"[^>]*>Clear<\/a>/
	);
	assertPersistentLink(
		'Timeline Clear Known as of link',
		/<a\b[^>]*aria-label="Clear Known as of date filter"[^>]*>Clear<\/a>/
	);
	assertPersistentLink(
		'People and Projects View timeline link',
		/<a\b[^>]*>View timeline · \{item\.source_count\} sources<\/a>/
	);
	assertPersistentLink(
		'Today Update link',
		/<a\b[^>]*href=\{findingUrl\(update\.id\)\}[^>]*>Update · \{update\.title\}<\/a>/
	);
});
