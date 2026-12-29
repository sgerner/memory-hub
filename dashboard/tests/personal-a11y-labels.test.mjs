import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import net from 'node:net';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dashboardDir = path.resolve(__dirname, '..');
const serverEntry = path.join(dashboardDir, 'build', 'index.js');

const PASSWORD = 'test-password-123';
const HUB_TOKEN = 'test-hub-token';
const authHeader = 'Basic ' + Buffer.from(`memory:${PASSWORD}`).toString('base64');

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

async function waitForServer(baseUrl, proc, headers = {}) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) throw new Error(`Dashboard exited early with code ${proc.exitCode}`);
		try {
			const res = await fetch(`${baseUrl}/`, { headers });
			if (res.ok || res.status === 401) return;
		} catch {
			// still starting
		}
		await new Promise((r) => setTimeout(r, 150));
	}
	throw new Error('Timed out waiting for dashboard server');
}

function escapeRegExp(value) {
	return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

const mockPayloads = {
	subscriptions: {
		subscriptions: [
			{ id: 'sub-1', query: 'Quarterly budget updates', status: 'active' },
			{ id: 'sub-2', query: '   ', status: 'active' },
			{ id: '', query: '', status: 'active' }
		]
	},
	changes: {
		items: [
			{
				id: 'chg-1',
				status: 'pending',
				body: {
					operation: 'write',
					root: 'vault',
					name: 'projects/roadmap.md',
					content: 'Updated roadmap'
				}
			},
			{
				id: 'chg-2',
				status: 'pending',
				body: {
					operation: 'write',
					root: 'vault',
					name: '',
					content: 'Unnamed change'
				}
			},
			{
				id: '',
				status: 'pending',
				body: {
					operation: 'write',
					root: 'vault',
					name: '',
					content: 'Fallback indexed change'
				}
			}
		]
	},
	inbox: {
		items: [
			{ id: 'inb-1', title: 'Vendor contract renewal', status: 'new' },
			{ id: 'inb-2', summary: 'Follow up with design team', status: 'new' },
			{ id: '', title: '', status: 'new' }
		]
	}
};

const fetchStubSource = `
const origFetch = globalThis.fetch;
const payloads = ${JSON.stringify(mockPayloads)};
globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/radar') {
		const body = init?.body ? JSON.parse(String(init.body)) : {};
		const payload = body.action === 'subscriptions' ? payloads.subscriptions : payloads.inbox;
		return new Response(JSON.stringify(payload), {
			status: 200,
			headers: { 'content-type': 'application/json' }
		});
	}
	if (url === 'http://personal-hub:3122/tools/changes') {
		return new Response(JSON.stringify(payloads.changes), {
			status: 200,
			headers: { 'content-type': 'application/json' }
		});
	}
	if (url === 'http://personal-hub:3122/tools/atlas') {
		return new Response(JSON.stringify({ items: [] }), {
			status: 200,
			headers: { 'content-type': 'application/json' }
		});
	}
	return origFetch(input, init);
};
`;

const fetchStubImport = `data:text/javascript,${encodeURIComponent(fetchStubSource)}`;

test('GET /personal assigns deterministic heading IDs, form aria-labelledby, and item-specific button aria-labels across Research, Approvals, and Inbox', async (t) => {
	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const stderrChunks = [];

	const proc = spawn(process.execPath, ['--import', fetchStubImport, serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1',
			PORT: String(port),
			ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD,
			HUB_DASHBOARD_TOKEN: HUB_TOKEN
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});
	proc.stderr.on('data', (chunk) => stderrChunks.push(chunk));
	t.after(() => {
		if (proc.exitCode === null) proc.kill('SIGTERM');
	});

	await waitForServer(baseUrl, proc, { authorization: authHeader });

	// 1. Research view
	const researchRes = await fetch(`${baseUrl}/personal?view=Research`, {
		headers: { authorization: authHeader }
	});
	assert.equal(researchRes.status, 200, Buffer.concat(stderrChunks).toString());
	const researchHtml = await researchRes.text();

	// Research view form controls expose visible labels and topic-watching copy.
	const researchQueryLabel = researchHtml.match(/<label\b[^>]*\bfor="personal-query"[^>]*>\s*Topic to watch\s*<\/label>/);
	assert.ok(researchQueryLabel, 'Research view must render visible label "Topic to watch" for #personal-query');
	assert.ok(!/\bsr-only\b/.test(researchQueryLabel[0]), 'Research #personal-query label must not be sr-only');
	const researchQueryInput = researchHtml.match(/<input\b[^>]*\bid="personal-query"[^>]*>/);
	assert.ok(researchQueryInput, 'Research view must render #personal-query input');
	assert.ok(
		!/placeholder="Search your indexed sources"/i.test(researchQueryInput[0]),
		'Research #personal-query input must not reuse Search placeholder copy'
	);
	assert.match(
		researchQueryInput[0],
		/\bplaceholder="e\.g\. Quarterly budget updates"/,
		'Research #personal-query input must display topic-watching example placeholder'
	);
	const researchFreqLabel = researchHtml.match(/<label\b[^>]*\bfor="research-frequency"[^>]*>\s*Frequency\s*<\/label>/);
	assert.ok(researchFreqLabel, 'Research view must render visible label "Frequency" for #research-frequency');
	assert.ok(!/\bsr-only\b/.test(researchFreqLabel[0]), 'Research #research-frequency label must not be sr-only');
	assert.match(
		researchHtml,
		/<select\b[^>]*\bid="research-frequency"[^>]*\bname="days"[^>]*>/,
		'Research view must render #research-frequency select'
	);

	// 1b. Library view form controls expose visible labels.
	const libraryRes = await fetch(`${baseUrl}/personal?view=Library`, {
		headers: { authorization: authHeader }
	});
	assert.equal(libraryRes.status, 200, Buffer.concat(stderrChunks).toString());
	const libraryHtml = await libraryRes.text();
	const libraryQueryLabel = libraryHtml.match(/<label\b[^>]*\bfor="library-query"[^>]*>\s*Filter sources\s*<\/label>/);
	assert.ok(libraryQueryLabel, 'Library view must render visible label "Filter sources" for #library-query');
	assert.ok(!/\bsr-only\b/.test(libraryQueryLabel[0]), 'Library #library-query label must not be sr-only');
	assert.match(libraryHtml, /<input\b[^>]*\bid="library-query"[^>]*\bname="query"[^>]*>/, 'Library view must render #library-query input');
	const libraryCategoryLabel = libraryHtml.match(/<label\b[^>]*\bfor="library-category"[^>]*>\s*Source type\s*<\/label>/);
	assert.ok(libraryCategoryLabel, 'Library view must render visible label "Source type" for #library-category');
	assert.ok(!/\bsr-only\b/.test(libraryCategoryLabel[0]), 'Library #library-category label must not be sr-only');
	assert.match(libraryHtml, /<select\b[^>]*\bid="library-category"[^>]*\bname="category"[^>]*>/, 'Library view must render #library-category select');

	// 1c. Ask view query input exposes visible label "Search terms".
	const askRes = await fetch(`${baseUrl}/personal?view=Ask`, {
		headers: { authorization: authHeader }
	});
	assert.equal(askRes.status, 200, Buffer.concat(stderrChunks).toString());
	const askHtml = await askRes.text();
	const askQueryLabel = askHtml.match(/<label\b[^>]*\bfor="personal-query"[^>]*>\s*Search terms\s*<\/label>/);
	assert.ok(askQueryLabel, 'Ask view must render visible label "Search terms" for #personal-query');
	assert.ok(!/\bsr-only\b/.test(askQueryLabel[0]), 'Ask #personal-query label must not be sr-only');
	assert.match(
		askHtml,
		/<input\b[^>]*\bid="personal-query"[^>]*\bplaceholder="Search your indexed sources"[^>]*>/,
		'Ask view must render #personal-query input with search placeholder'
	);

	const expectedResearch = [
		{ headingId: 'personal-item-sub-1-0-title', label: 'Quarterly budget updates' },
		{ headingId: 'personal-item-sub-2-1-title', label: 'sub-2' },
		{ headingId: 'personal-item-item-3-2-title', label: 'item 3' }
	];
	for (const item of expectedResearch) {
		assert.match(
			researchHtml,
			new RegExp(`<h2\\b[^>]*\\bid="${escapeRegExp(item.headingId)}"[^>]*>`),
			`Research heading missing id="${item.headingId}"`
		);
		const formMatch = researchHtml.match(
			new RegExp(`<form\\b[^>]*\\baria-labelledby="${escapeRegExp(item.headingId)}"[^>]*>([\\s\\S]*?)</form>`)
		);
		assert.ok(formMatch, `Research form must reference ${item.headingId} via aria-labelledby`);
		assert.match(
			formMatch[1],
			new RegExp(`<button\\b[^>]*\\baria-label="Stop watching ${escapeRegExp(item.label)}"[^>]*>\\s*Stop watching\\s*</button>`),
			`Research button must have SC 2.5.3 aria-label for "${item.label}"`
		);
	}

	// 2. Approvals view
	const approvalsRes = await fetch(`${baseUrl}/personal?view=Approvals`, {
		headers: { authorization: authHeader }
	});
	assert.equal(approvalsRes.status, 200, Buffer.concat(stderrChunks).toString());
	const approvalsHtml = await approvalsRes.text();

	const expectedApprovals = [
		{ headingId: 'personal-item-chg-1-0-title', label: 'projects/roadmap.md' },
		{ headingId: 'personal-item-chg-2-1-title', label: 'chg-2' },
		{ headingId: 'personal-item-item-3-2-title', label: 'item 3' }
	];
	for (const item of expectedApprovals) {
		assert.match(
			approvalsHtml,
			new RegExp(`<h2\\b[^>]*\\bid="${escapeRegExp(item.headingId)}"[^>]*>`),
			`Approvals heading missing id="${item.headingId}"`
		);
		const formMatch = approvalsHtml.match(
			new RegExp(`<form\\b[^>]*\\baria-labelledby="${escapeRegExp(item.headingId)}"[^>]*>([\\s\\S]*?)</form>`)
		);
		assert.ok(formMatch, `Approvals form must reference ${item.headingId} via aria-labelledby`);
		assert.match(
			formMatch[1],
			new RegExp(`<button\\b[^>]*\\baria-label="Apply change for ${escapeRegExp(item.label)}"[^>]*>\\s*Apply change\\s*</button>`),
			`Approvals Apply change button must have SC 2.5.3 aria-label for "${item.label}"`
		);
		assert.match(
			formMatch[1],
			new RegExp(`<button\\b[^>]*\\baria-label="Reject ${escapeRegExp(item.label)}"[^>]*>\\s*Reject\\s*</button>`),
			`Approvals Reject button must have SC 2.5.3 aria-label for "${item.label}"`
		);
	}

	// 3. Inbox view
	const inboxRes = await fetch(`${baseUrl}/personal?view=Inbox`, {
		headers: { authorization: authHeader }
	});
	assert.equal(inboxRes.status, 200, Buffer.concat(stderrChunks).toString());
	const inboxHtml = await inboxRes.text();

	const expectedInbox = [
		{ headingId: 'personal-item-inb-1-0-title', label: 'Vendor contract renewal' },
		{ headingId: 'personal-item-inb-2-1-title', label: 'Follow up with design team' },
		{ headingId: 'personal-item-item-3-2-title', label: 'item 3' }
	];
	for (const item of expectedInbox) {
		assert.match(
			inboxHtml,
			new RegExp(`<h2\\b[^>]*\\bid="${escapeRegExp(item.headingId)}"[^>]*>`),
			`Inbox heading missing id="${item.headingId}"`
		);
		const formMatch = inboxHtml.match(
			new RegExp(`<form\\b[^>]*\\baria-labelledby="${escapeRegExp(item.headingId)}"[^>]*>([\\s\\S]*?)</form>`)
		);
		assert.ok(formMatch, `Inbox form must reference ${item.headingId} via aria-labelledby`);
		assert.match(
			formMatch[1],
			new RegExp(`<button\\b[^>]*\\baria-label="Accept as tracked work for ${escapeRegExp(item.label)}"[^>]*>\\s*Accept as tracked work\\s*</button>`),
			`Inbox Accept as tracked work button must have SC 2.5.3 aria-label for "${item.label}"`
		);
		assert.match(
			formMatch[1],
			new RegExp(`<button\\b[^>]*\\baria-label="Dismiss ${escapeRegExp(item.label)}"[^>]*>\\s*Dismiss\\s*</button>`),
			`Inbox Dismiss button must have SC 2.5.3 aria-label for "${item.label}"`
		);
	}
});
