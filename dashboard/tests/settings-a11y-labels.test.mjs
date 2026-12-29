import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');
const PASSWORD = 'settings-a11y-test-password';
const authHeader = 'Basic ' + Buffer.from(`memory:${PASSWORD}`).toString('base64');

/**
 * Find an available TCP port on 127.0.0.1.
 * @returns {Promise<number>}
 */
function getFreePort() {
	return new Promise((resolve, reject) => {
		const srv = net.createServer();
		srv.unref();
		srv.on('error', reject);
		srv.listen(0, '127.0.0.1', () => {
			const addr = srv.address();
			if (!addr || typeof addr === 'string') {
				srv.close(() => reject(new Error('Failed to allocate port')));
				return;
			}
			const { port } = addr;
			srv.close(() => resolve(port));
		});
	});
}

/**
 * Wait until the dashboard HTTP server responds on /settings.
 * @param {string} baseUrl
 * @param {import('node:child_process').ChildProcess} proc
 */
async function waitForServer(baseUrl, proc) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) {
			throw new Error(`Dashboard server exited early with code ${proc.exitCode}`);
		}
		try {
			const res = await fetch(`${baseUrl}/settings`, { headers: { authorization: authHeader } });
			if (res.ok) return;
		} catch {
			// Server still starting up.
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server to start');
}

/**
 * Escape a string for safe use in a RegExp.
 * @param {string} value
 */
function escapeRegExp(value) {
	return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

test('GET /settings renders safe IMAP IDs, semantic grouping, ul/li source_paths, and item-specific aria-labels', async () => {
	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-settings-a11y-test-'));
	const dataDir = path.join(tempRoot, 'data');
	const ingestDir = path.join(tempRoot, 'ingest');
	const obsidianDir = path.join(tempRoot, 'obsidian');

	await mkdir(path.join(dataDir, 'email-worker'), { recursive: true });
	await mkdir(path.join(dataDir, 'settings'), { recursive: true });
	await mkdir(path.join(ingestDir, 'gdrive', 'reports'), { recursive: true });
	await mkdir(path.join(ingestDir, 'gdrive', 'invoices'), { recursive: true });
	await mkdir(path.join(obsidianDir, 'daily'), { recursive: true });
	await mkdir(path.join(obsidianDir, 'projects'), { recursive: true });

	await writeFile(
		path.join(dataDir, 'email-worker', 'accounts.json'),
		JSON.stringify(
			[
				{
					name: 'Work Mailbox',
					host: 'imap.work.example.com',
					port: 993,
					ssl: true,
					user: 'alice@work.example.com',
					password: 'secret-work-password',
					folder: 'INBOX'
				},
				{
					name: 'Work-Mailbox',
					host: 'imap.archive.example.com',
					port: 993,
					ssl: true,
					user: 'archive@work.example.com',
					password: 'secret-archive-password',
					folder: 'Archive'
				},
				{
					name: 'Café Mail',
					host: 'imap.cafe.example.com',
					port: 143,
					ssl: false,
					user: 'cafe@example.com',
					password: '',
					folder: null
				}
			],
			null,
			2
		)
	);

	await writeFile(
		path.join(dataDir, 'settings', 'documents.json'),
		JSON.stringify(
			{
				sleep_interval: 300,
				content_limit: 50000,
				source_paths: ['gdrive', 'docs/team']
			},
			null,
			2
		)
	);

	await writeFile(
		path.join(dataDir, 'settings', 'obsidian.json'),
		JSON.stringify(
			{
				sleep_interval: 300,
				content_limit: 50000,
				vault_path: '.'
			},
			null,
			2
		)
	);

	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const proc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_INGEST_DIR: ingestDir,
			MEMORY_OBSIDIAN_DIR: obsidianDir,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc);

		const htmlRes = await fetch(`${baseUrl}/settings`, { headers: { authorization: authHeader } });
		assert.equal(htmlRes.status, 200, `Expected 200 from /settings; stderr=${stderr}`);
		const html = await htmlRes.text();

		// 1. IMAP account forms: safe non-whitespace IDs, aria-labelledby, fieldset/legend, and SC 2.5.3 button labels.
		const expectedAccounts = [
			{ name: 'Work Mailbox', slug: 'work-mailbox-0', hasPassword: true },
			{ name: 'Work-Mailbox', slug: 'work-mailbox-1', hasPassword: true },
			{ name: 'Café Mail', slug: 'cafe-mail-2', hasPassword: false }
		];
		const fieldPrefixes = ['ename', 'ehost', 'euser', 'eport', 'efolder', 'essl', 'epw'];
		const seenIds = new Set();

		for (const account of expectedAccounts) {
			const titleId = `imap-${account.slug}-title`;
			assert.ok(!/\s/.test(titleId), `Title ID "${titleId}" must not contain whitespace`);
			assert.match(
				html,
				new RegExp(`<span\\b[^>]*\\bid="${escapeRegExp(titleId)}"[^>]*>\\s*${escapeRegExp(account.name)}\\s*</span>`),
				`Missing safe title span id for ${account.name}`
			);

			const formMatch = html.match(
				new RegExp(
					`<form\\b[^>]*\\baction="\\?/email_account"[^>]*\\baria-labelledby="${escapeRegExp(titleId)}"[^>]*>([\\s\\S]*?)</form>`
				)
			);
			assert.ok(formMatch, `IMAP form for ${account.name} must reference ${titleId} via aria-labelledby`);
			const formBody = formMatch[1];

			assert.ok(formBody.includes('<fieldset'), `IMAP form for ${account.name} must wrap controls in <fieldset>`);
			assert.match(
				formBody,
				new RegExp(`<legend\\b[^>]*class="[^"]*sr-only[^"]*"[^>]*>\\s*${escapeRegExp(account.name)}\\s*</legend>`),
				`IMAP form for ${account.name} must include <legend class="sr-only">`
			);

			for (const prefix of fieldPrefixes) {
				const fieldId = `${prefix}-${account.slug}`;
				assert.match(fieldId, /^[a-z0-9-]+$/, `Field ID "${fieldId}" must match [a-z0-9-]+`);
				assert.ok(!seenIds.has(fieldId), `Field ID "${fieldId}" must be unique across accounts`);
				seenIds.add(fieldId);

				assert.match(
					formBody,
					new RegExp(`<label\\b[^>]*\\bfor="${escapeRegExp(fieldId)}"[^>]*>`),
					`Missing label for="${fieldId}" in ${account.name}`
				);
				assert.match(
					formBody,
					new RegExp(`<input\\b[^>]*\\bid="${escapeRegExp(fieldId)}"[^>]*>`),
					`Missing input id="${fieldId}" in ${account.name}`
				);
			}

			const pwId = `epw-${account.slug}`;
			const pwDetailId = `${pwId}-detail`;
			const pwInputMatch = formBody.match(new RegExp(`<input\\b[^>]*\\bid="${escapeRegExp(pwId)}"[^>]*>`));
			assert.ok(pwInputMatch, `Missing password input #${pwId} in ${account.name}`);
			assert.match(
				pwInputMatch[0],
				new RegExp(`\\baria-describedby="${escapeRegExp(pwDetailId)}"`),
				`#${pwId} must set aria-describedby="${pwDetailId}"`
			);
			assert.ok(
				!/\bplaceholder=/i.test(pwInputMatch[0]),
				`#${pwId} must not rely on placeholder text for password guidance`
			);
			const expectedPwHint = account.hasPassword
				? 'Leave blank to keep the existing password.'
				: 'Enter an app password or token.';
			assert.match(
				formBody,
				new RegExp(`<p\\b[^>]*\\bid="${escapeRegExp(pwDetailId)}"[^>]*>\\s*${escapeRegExp(expectedPwHint)}\\s*</p>`),
				`Expected persistent helper text #${pwDetailId} for ${account.name}`
			);

			assert.match(
				formBody,
				new RegExp(
					`<button\\b[^>]*\\baria-label="Save account ${escapeRegExp(account.name)}"[^>]*>\\s*save account\\s*</button>`
				),
				`Save button for ${account.name} must expose SC 2.5.3 aria-label`
			);
			assert.match(
				formBody,
				new RegExp(
					`<button\\b[^>]*\\baria-label="Remove ${escapeRegExp(account.name)}"[^>]*>\\s*remove\\s*</button>`
				),
				`Remove button for ${account.name} must expose SC 2.5.3 aria-label`
			);
		}

		// Add IMAP account form #new-epw renders persistent helper text linked via aria-describedby without placeholder text.
		assert.match(
			html,
			/<label\b[^>]*\bfor="new-epw"[^>]*>\s*Password\s*<\/label>/,
			'Add IMAP account form must render visible label for #new-epw'
		);
		const newPwInputMatch = html.match(/<input\b[^>]*\bid="new-epw"[^>]*>/);
		assert.ok(newPwInputMatch, 'expected #new-epw input on /settings');
		assert.match(
			newPwInputMatch[0],
			/\baria-describedby="new-epw-detail"/,
			'#new-epw must set aria-describedby="new-epw-detail"'
		);
		assert.ok(
			!/\bplaceholder=/i.test(newPwInputMatch[0]),
			'#new-epw must not rely on placeholder text for password guidance'
		);
		assert.match(
			html,
			/<p\b[^>]*\bid="new-epw-detail"[^>]*>\s*Enter an app password or token\.\s*<\/p>/,
			'expected persistent #new-epw-detail helper text on /settings'
		);

		assert.ok(!html.includes('id="ename-Work Mailbox"'), 'Raw whitespace account name must never appear in HTML id');
		assert.ok(!html.includes('for="ename-Work Mailbox"'), 'Raw whitespace account name must never appear in HTML for');

		// 2. Documents source_paths renders inside <ul>/<li> with item-specific Remove aria-labels.
		const sourcePathsListMatch = html.match(
			/<ul\b[^>]*class="mt-2 divide-y divide-surface-800"[^>]*>([\s\S]*?<form\b[^>]*\baction="\?\/document_source_remove"[\s\S]*?)<\/ul>/
		);
		assert.ok(sourcePathsListMatch, 'Documents source_paths must be rendered inside a <ul> list');
		const sourcePathsHtml = sourcePathsListMatch[1];

		for (const source of ['gdrive', 'docs/team']) {
			assert.match(
				sourcePathsHtml,
				new RegExp(
					`<li\\b[^>]*>[\\s\\S]*?<form\\b[^>]*\\baction="\\?/document_source_remove"[\\s\\S]*?<button\\b[^>]*\\baria-label="Remove ${escapeRegExp(source)}"[^>]*>\\s*remove\\s*</button>[\\s\\S]*?</form>[\\s\\S]*?</li>`
				),
				`Source path "${source}" must be an <li> with aria-label="Remove ${source}"`
			);
		}

		// 3. File Explorer and Vault Explorer rows (SSR-loaded via deep link) have item-specific aria-labels.
		const browseHtmlRes = await fetch(`${baseUrl}/settings?docs_path=gdrive&obsidian_path=.`, {
			headers: { authorization: authHeader }
		});
		assert.equal(browseHtmlRes.status, 200, `Expected 200 from deep-linked /settings; stderr=${stderr}`);
		const browseHtml = await browseHtmlRes.text();

		assert.match(
			browseHtml,
			/<a\b[^>]*\baria-label="root: Documents File Explorer"[^>]*>\s*root\s*<\/a>/,
			'Documents File Explorer root link must have SC 2.4.4 / SC 2.5.3 aria-label="root: Documents File Explorer"'
		);
		assert.match(
			browseHtml,
			/<a\b[^>]*\baria-label="root: Obsidian Vault Explorer"[^>]*>\s*root\s*<\/a>/,
			'Obsidian Vault Explorer root link must have SC 2.4.4 / SC 2.5.3 aria-label="root: Obsidian Vault Explorer"'
		);

		for (const entryName of ['invoices', 'reports']) {
			assert.match(
				browseHtml,
				new RegExp(`<a\\b[^>]*\\baria-label="Browse ${escapeRegExp(entryName)}"[^>]*>\\s*browse\\s*</a>`),
				`File Explorer entry "${entryName}" must have aria-label="Browse ${entryName}"`
			);
			assert.match(
				browseHtml,
				new RegExp(`<button\\b[^>]*\\baria-label="Add ${escapeRegExp(entryName)}"[^>]*>\\s*add\\s*</button>`),
				`File Explorer entry "${entryName}" must have aria-label="Add ${entryName}"`
			);
		}

		// 4. Vault Explorer rows have Browse and Select item-specific aria-labels.
		for (const entryName of ['daily', 'projects']) {
			assert.match(
				browseHtml,
				new RegExp(`<a\\b[^>]*\\baria-label="Browse ${escapeRegExp(entryName)}"[^>]*>\\s*browse\\s*</a>`),
				`Vault Explorer entry "${entryName}" must have aria-label="Browse ${entryName}"`
			);
			assert.match(
				browseHtml,
				new RegExp(`<button\\b[^>]*\\baria-label="Select ${escapeRegExp(entryName)}"[^>]*>\\s*select\\s*</button>`),
				`Vault Explorer entry "${entryName}" must have aria-label="Select ${entryName}"`
			);
		}

		// 5. Enrichment Provider #api-key omits aria-describedby and #api-key-detail when no saved key exists.
		const apiKeyNoSavedMatch = html.match(/<input\b[^>]*\bid="api-key"[^>]*>/);
		assert.ok(apiKeyNoSavedMatch, 'expected #api-key input on /settings');
		assert.ok(
			!/\baria-describedby=/i.test(apiKeyNoSavedMatch[0]),
			'#api-key must omit aria-describedby when no saved API key exists'
		);
		assert.ok(
			!html.includes('id="api-key-detail"'),
			'#api-key-detail helper paragraph must not render when no saved API key exists'
		);
	} finally {
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await rm(tempRoot, { recursive: true, force: true });
	}
});

test('GET /settings renders persistent helper text and aria-describedby for #api-key when a saved key exists', async () => {
	const tempRoot = await mkdtemp(path.join(os.tmpdir(), 'memory-hub-settings-saved-key-a11y-'));
	const dataDir = path.join(tempRoot, 'data');
	await mkdir(path.join(dataDir, 'settings'), { recursive: true });

	await writeFile(
		path.join(dataDir, 'settings', 'enrichment-provider.json'),
		JSON.stringify(
			{
				type: 'api_key',
				provider: 'openai',
				provider_name: 'OpenAI',
				model: 'gpt-4o-mini',
				model_name: 'GPT-4o mini',
				protocol: 'responses',
				base_url: 'https://api.openai.com/v1',
				api_key: 'sk-test-saved-key'
			},
			null,
			2
		)
	);

	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const proc = spawn(process.execPath, [serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_HUB_DATA_DIR: dataDir,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});

	let stderr = '';
	proc.stderr.on('data', (chunk) => {
		stderr += String(chunk);
	});

	try {
		await waitForServer(baseUrl, proc);

		const htmlRes = await fetch(`${baseUrl}/settings`, { headers: { authorization: authHeader } });
		assert.equal(htmlRes.status, 200, `Expected 200 from /settings; stderr=${stderr}`);
		const html = await htmlRes.text();

		const apiKeyMatch = html.match(/<input\b[^>]*\bid="api-key"[^>]*>/);
		assert.ok(apiKeyMatch, 'expected #api-key input on /settings');
		assert.match(
			apiKeyMatch[0],
			/\baria-describedby="api-key-detail"/,
			'#api-key must set aria-describedby="api-key-detail" when a saved key exists'
		);
		assert.ok(
			!/\bplaceholder=/i.test(apiKeyMatch[0]),
			'#api-key must not duplicate the saved-key instruction in placeholder'
		);
		assert.match(
			html,
			/<p\b[^>]*\bid="api-key-detail"[^>]*>\s*Leave blank to keep the saved key\.\s*<\/p>/,
			'expected persistent #api-key-detail helper text when a saved key exists'
		);
	} finally {
		proc.kill('SIGTERM');
		await new Promise((resolve) => proc.once('exit', resolve));
		await rm(tempRoot, { recursive: true, force: true });
	}
});
