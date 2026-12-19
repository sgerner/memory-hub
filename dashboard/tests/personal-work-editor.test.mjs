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
			if (!addr || typeof addr === 'string') return srv.close(() => reject(new Error('Failed to allocate port')));
			srv.close(() => resolve(addr.port));
		});
	});
}

async function waitForServer(baseUrl, proc) {
	const deadline = Date.now() + 15000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) throw new Error(`Dashboard exited early with code ${proc.exitCode}`);
		try {
			const response = await fetch(`${baseUrl}/`, { headers: { authorization: authHeader } });
			if (response.ok || response.status === 401) return;
		} catch {}
		await new Promise((resolve) => setTimeout(resolve, 150));
	}
	throw new Error('Timed out waiting for dashboard server');
}

const stub = `
const originalFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/outcomes') return new Response(null, { status: 404 });
	if (url === 'http://personal-hub:3122/tools/work') {
		const body = JSON.parse(init.body);
		if (body.action === 'brief') return Response.json({
			as_of_utc: '2026-12-18', unresolved: 1,
			items: [{ id: 'work-1', version: 7, title: 'Grow customer education', kind: 'objective',
				status: 'open', owner: 'Me', next_step: 'Draft lesson outline', due_date: '2027-04-15T09:30:15.250-07:00' }]
		});
		if (body.action === 'create') {
			const args = body.args;
			const valid = args.kind === 'objective' && args.title === 'Launch the course' &&
				args.owner === 'Riley' && args.next_step === 'Write lesson one' &&
				args.due_date === '2027-05-01' && args.metadata?.project === 'Learning' &&
				/^goal-[a-zA-Z0-9_.-]{1,128}$/.test(args.idempotency_key);
			return valid ? Response.json({ id: 'goal-new' }) : new Response(null, { status: 422 });
		}
		if (body.action === 'get') {
			const id = body.args?.id;
			return Response.json({ id, version: id === 'work-stale' ? 8 : 7, title: 'Grow customer education',
				status: 'open', owner: 'Me', next_step: 'Draft lesson outline',
				due_date: '2027-04-15T09:30:15.250-07:00' });
		}
		if (body.action === 'update') {
			const args = body.args;
			const valid = args.id === 'work-1' && args.expected_version === 7 &&
				args.idempotency_key === 'edit-work-1-7' && args.owner === 'Riley' &&
				args.next_step === 'Write lesson one' && args.due_date === '2027-04-20T09:30:15.250-07:00';
			return valid ? Response.json({ id: args.id, version: 8 }) : new Response(null, { status: 422 });
		}
	}
	return originalFetch(input, init);
};
`;

test('Today creates objectives and edits tracked work with version guards and precise due times', async (t) => {
	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const proc = spawn(process.execPath, ['--import', `data:text/javascript,${encodeURIComponent(stub)}`, serverEntry], {
		cwd: dashboardDir,
		env: {
			...process.env,
			HOST: '127.0.0.1', PORT: String(port), ORIGIN: baseUrl,
			MEMORY_DASHBOARD_PASSWORD: PASSWORD, HUB_DASHBOARD_TOKEN: HUB_TOKEN
		},
		stdio: ['ignore', 'pipe', 'pipe']
	});
	const stderr = [];
	proc.stderr.on('data', (chunk) => stderr.push(chunk));
	t.after(() => { if (proc.exitCode === null) proc.kill('SIGTERM'); });
	await waitForServer(baseUrl, proc);
	const serverLog = () => Buffer.concat(stderr).toString();
	const headers = {
		authorization: authHeader, origin: baseUrl, accept: 'text/html',
		'content-type': 'application/x-www-form-urlencoded'
	};
	const todayResponse = await fetch(`${baseUrl}/personal?view=Today`, { headers: { authorization: authHeader } });
	assert.equal(todayResponse.status, 200, serverLog());
	const today = await todayResponse.text();
	assert.match(today, /Add goal/);
	assert.match(today, /Goal title/);
	assert.match(today, /Project/);
	assert.match(today, /Create goal/);
	assert.match(today, /Edit tracked work/);
	assert.match(today, /Changing the date keeps 09:30:15\.250-07:00/);
	const requestId = today.match(/name="request_id" value="([^"]+)"/)?.[1];
	assert.ok(requestId, 'create form includes a stable request ID');

	const created = await fetch(`${baseUrl}/personal?view=Today`, {
		method: 'POST', headers,
		body: new URLSearchParams({
			intent: 'createGoal', request_id: requestId, title: 'Launch the course', project: 'Learning',
			owner: 'Riley', next_step: 'Write lesson one', due_date: '2027-05-01'
		})
	});
	assert.equal(created.status, 200, serverLog());
	const createdHtml = await created.text();
	assert.match(createdHtml, /Goal created\./);
	assert.match(createdHtml, /href="\/personal\?view=Today&amp;work=goal-new#tracked-work"/);

	const edited = await fetch(`${baseUrl}/personal?view=Today`, {
		method: 'POST', headers,
		body: new URLSearchParams({
			intent: 'editWork', id: 'work-1', version: '7', owner: 'Riley',
			next_step: 'Write lesson one', due_date: '2027-04-20', status: ''
		})
	});
	assert.equal(edited.status, 200, serverLog());
	assert.match(await edited.text(), /Tracked work updated\./);

	const stale = await fetch(`${baseUrl}/personal?view=Today`, {
		method: 'POST', headers,
		body: new URLSearchParams({
			intent: 'editWork', id: 'work-stale', version: '7', owner: 'Riley',
			next_step: 'Write lesson one', due_date: '2027-04-20', status: ''
		})
	});
	assert.equal(stale.status, 409, serverLog());
	assert.match(await stale.text(), /This item changed/);
});
