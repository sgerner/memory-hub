import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const assetsDir = path.join(dashboardDir, 'build', 'client', '_app', 'immutable', 'assets');

test('built stylesheet sets responsive scroll-padding-bottom on html for fixed mobile nav', async () => {
	const files = (await readdir(assetsDir)).filter((name) => name.endsWith('.css'));
	assert.ok(files.length > 0, 'expected compiled CSS assets in build/client/_app/immutable/assets');

	const cssContents = await Promise.all(files.map((file) => readFile(path.join(assetsDir, file), 'utf8')));
	const combinedCss = cssContents.join('\n');

	assert.match(
		combinedCss,
		/html\{[^}]*scroll-padding-bottom:\s*5\.5rem;[^}]*scroll-padding-bottom:\s*calc\(5\.5rem\s*\+\s*env\(safe-area-inset-bottom\)\)/,
		'expected html to set 5.5rem fallback and calc(5.5rem + env(safe-area-inset-bottom)) scroll-padding-bottom'
	);

	assert.match(
		combinedCss,
		/@media\s*\(min-width:\s*64rem\)\{[^}]*html\{[^}]*scroll-padding-bottom:\s*0/,
		'expected scroll-padding-bottom on html to reset to 0 at min-width: 64rem (lg breakpoint)'
	);
});
