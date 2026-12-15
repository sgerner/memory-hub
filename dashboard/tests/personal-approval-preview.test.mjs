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

const mockApprovalPayload = {
	items: [
		{
			id: 'chg-1',
			status: 'pending',
			body: {
				operation: 'write',
				root: 'vault',
				name: 'projects/roadmap.md',
				content: Array.from({ length: 40 }, (_, i) => `Line ${i + 1}: proposed roadmap update`).join('\n')
			}
		},
		{
			id: 'chg-2',
			status: 'pending',
			body: {
				operation: 'write',
				root: 'vault',
				name: '',
				content: 'Unnamed change preview'
			}
		}
	]
};

const fetchStubSource = `
const origFetch = globalThis.fetch;
const payload = ${JSON.stringify(mockApprovalPayload)};
globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/changes') {
		return new Response(JSON.stringify(payload), {
			status: 200,
			headers: { 'content-type': 'application/json' }
		});
	}
	return origFetch(input, init);
};
`;

const fetchStubImport = `data:text/javascript,${encodeURIComponent(fetchStubSource)}`;

test('Personal Hub approval preview <pre> is keyboard-focusable with region landmark and focus-visible ring', async (t) => {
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

	const res = await fetch(`${baseUrl}/personal?view=Approvals`, {
		headers: { authorization: authHeader }
	});
	assert.equal(res.status, 200, Buffer.concat(stderrChunks).toString());
	const html = await res.text();

	assert.match(
		html,
		/<pre[^>]*tabindex="0"[^>]*role="region"[^>]*aria-label="Proposed file change for projects\/roadmap\.md"[^>]*class="[^"]*max-h-96[^"]*overflow-auto[^"]*focus-visible:outline-2[^"]*focus-visible:outline-offset-2[^"]*focus-visible:outline-primary-400[^"]*"[^>]*>/,
		'named approval preview <pre> includes tabindex, region role, descriptive aria-label, and focus-visible outline'
	);

	assert.match(
		html,
		/<pre[^>]*tabindex="0"[^>]*role="region"[^>]*aria-label="Proposed file change preview"[^>]*class="[^"]*max-h-96[^"]*overflow-auto[^"]*focus-visible:outline-2[^"]*focus-visible:outline-offset-2[^"]*focus-visible:outline-primary-400[^"]*"[^>]*>/,
		'unnamed approval preview <pre> falls back to generic aria-label'
	);

	const preIndex = html.indexOf('Proposed file change for projects/roadmap.md');
	const applyButtonIndex = html.indexOf('Apply change');
	assert.ok(preIndex > -1 && applyButtonIndex > preIndex, 'approval preview appears in DOM order before Apply change button');
});
