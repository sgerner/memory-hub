import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const layoutPath = path.join(dashboardDir, 'src', 'routes', '+layout.svelte');
const cssPath = path.join(dashboardDir, 'src', 'app.css');

/**
 * Extract the body of a CSS block starting at the opening brace after `headerRegex`.
 * @param {string} css
 * @param {RegExp} headerRegex
 * @returns {string | null}
 */
function extractCssBlock(css, headerRegex) {
	const match = headerRegex.exec(css);
	if (!match) return null;
	const openBrace = css.indexOf('{', match.index + match[0].length - 1);
	if (openBrace === -1) return null;
	let depth = 0;
	for (let i = openBrace; i < css.length; i += 1) {
		if (css[i] === '{') depth += 1;
		else if (css[i] === '}') {
			depth -= 1;
			if (depth === 0) return css.slice(openBrace + 1, i);
		}
	}
	return null;
}

test('sticky header uses static aria-hidden status-dot instead of pulse-dot', async () => {
	const layout = await readFile(layoutPath, 'utf-8');
	const headerMatch = layout.match(/<header\b[\s\S]*?<\/header>/);
	assert.ok(headerMatch, 'Expected a <header> element in +layout.svelte');
	const header = headerMatch[0];

	assert.ok(
		!header.includes('pulse-dot'),
		'Sticky header must not render .pulse-dot (WCAG 2.2 SC 2.2.2)'
	);

	const statusDots = header.match(/<span\b[^>]*\bclass="[^"]*\bstatus-dot\b[^"]*"[^>]*>/g) ?? [];
	assert.equal(
		statusDots.length,
		2,
		'Expected static .status-dot indicators on both Backend offline and Gateway online badges'
	);
	for (const tag of statusDots) {
		assert.match(
			tag,
			/\baria-hidden="true"/,
			`Expected decorative header status dot to set aria-hidden="true": ${tag}`
		);
	}
});

test('app.css defines static .status-dot, bounds .pulse-dot within 5s, and guards prefers-reduced-motion', async () => {
	const css = await readFile(cssPath, 'utf-8');

	const statusDotBlock = extractCssBlock(css, /\.status-dot\s*\{/);
	assert.ok(statusDotBlock, 'Expected .status-dot rule in app.css');
	assert.doesNotMatch(statusDotBlock, /\banimation\s*:/, '.status-dot must not be animated');
	assert.match(statusDotBlock, /background\s*:\s*currentColor\s*;/);

	const pulseDotBlock = extractCssBlock(css, /\.pulse-dot\s*\{/);
	assert.ok(pulseDotBlock, 'Expected .pulse-dot rule in app.css');
	assert.doesNotMatch(pulseDotBlock, /\binfinite\b/, '.pulse-dot animation must not run infinitely');
	const animMatch = pulseDotBlock.match(/animation\s*:\s*pulse\s+([\d.]+)s\s+[^;]*\b(\d+)\s*;/);
	assert.ok(animMatch, 'Expected .pulse-dot to declare a finite pulse animation duration and iteration count');
	const totalSeconds = Number(animMatch[1]) * Number(animMatch[2]);
	assert.ok(
		totalSeconds > 0 && totalSeconds <= 5,
		`Expected .pulse-dot animation to stop within 5s, got ${totalSeconds}s`
	);

	const reducedMotionBlock = extractCssBlock(css, /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/);
	assert.ok(reducedMotionBlock, 'Expected @media (prefers-reduced-motion: reduce) block in app.css');

	const htmlBlock = extractCssBlock(reducedMotionBlock, /\bhtml\s*\{/);
	assert.ok(htmlBlock, 'Expected html rule inside prefers-reduced-motion block');
	assert.match(htmlBlock, /scroll-behavior\s*:\s*auto\s*;/);

	const reducedPulseBlock = extractCssBlock(reducedMotionBlock, /\.pulse-dot\s*\{/);
	assert.ok(reducedPulseBlock, 'Expected .pulse-dot rule inside prefers-reduced-motion block');
	assert.match(reducedPulseBlock, /animation\s*:\s*none\s*;/);
	assert.match(reducedPulseBlock, /opacity\s*:\s*1\s*;/);
	assert.match(reducedPulseBlock, /transform\s*:\s*none\s*;/);

	const reducedShimmerBlock = extractCssBlock(reducedMotionBlock, /\.shimmer::after\s*\{/);
	assert.ok(reducedShimmerBlock, 'Expected .shimmer::after rule inside prefers-reduced-motion block');
	assert.match(reducedShimmerBlock, /animation\s*:\s*none\s*;/);
	assert.match(reducedShimmerBlock, /display\s*:\s*none\s*;/);
});
