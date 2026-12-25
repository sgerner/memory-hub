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

const fetchStubSource = `
const origFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/outcomes') return new Response(null,{status:404});
	if (url === 'http://personal-hub:3122/tools/radar') {
		const body = init?.body ? JSON.parse(String(init.body)) : {};
		if (body.action === 'review') {
			const accepted = body.args?.decision === 'accept';
			const expectedRevision = body.args?.id === 'radar-1' ? 'revision-1' : 'revision-2';
			if (body.args?.revision !== expectedRevision) return new Response(null, { status: 409 });
			return new Response(JSON.stringify({
				item: { id: body.args?.id, status: accepted ? 'accepted' : 'dismissed' },
				...(accepted ? { accept_result: { id: 'work-1', kind: 'commitment', title: 'Send the renewal summary', status: 'open', version: 1 } } : {})
			}), { status: 200, headers: { 'content-type': 'application/json' } });
		}
		return new Response(JSON.stringify({
			items: [
				{ id: 'radar-1', revision: 'revision-1', kind: 'commitment', title: 'Send the renewal summary', status: 'needs_review', evidence: [{ category: 'emails', id: 'msg-1', title: 'Renewal', excerpt: 'We will send the renewal summary.' }] },
				{ id: 'radar-2', revision: 'revision-2', kind: 'follow_up', title: 'Circle back with the design team', status: 'needs_review', evidence: [{ category: 'documents', id: 'doc-9', title: 'Design notes', excerpt: 'Circle back next week.' }] }
			],
			total: 2, review_required: true
		}), { status: 200, headers: { 'content-type': 'application/json' } });
	}
	if (url === 'http://personal-hub:3122/tools/work') {
		const body = JSON.parse(init.body);
		if (body.action === 'update') {
			const args = body.args;
			if (args.id !== 'work-1' || args.expected_version !== 2 || args.status !== 'done' || !args.idempotency_key)
				return new Response(null, { status: 422 });
			return Response.json({status:'done'});
		}
		if (body.action === 'get') {
			const id = body.args?.id;
			if (id === 'work-1') {
				return Response.json({
					id: 'work-1',
					title: 'Send the renewal summary',
					description: 'Confirm updated terms from the renewal email before sending.',
					evidence_pointers: [
						'emails:msg-1',
						{ category: 'documents', id: 'doc-4' },
						'obsidian:renewal-notes',
						'emails:msg-1',
						'https://evil.example/phish',
						'contacts:person-1',
						'emails:../secret'
					]
				});
			}
			if (id === 'work-2') {
				return Response.json({
					id: 'work-2',
					title: 'Circle back with the design team',
					evidence_pointers: []
				});
			}
			if (id === 'work-403') {
				return Response.json({ detail: 'Forbidden' }, { status: 403 });
			}
			return Response.json({ detail: 'Upstream failure' }, { status: 502 });
		}
		return new Response(JSON.stringify({
			as_of_utc: '2026-12-18', unresolved: 2,
			items: [
				{ id: 'work-1', version: 2, title: 'Send the renewal summary', kind: 'commitment', status: 'open', next_step: 'Draft the summary', due_date: '2020-01-01', owner: 'steven' },
				{ id: 'work-2', title: 'Circle back with the design team', kind: 'task', status: 'open', next_step: 'Book thirty minutes', due_date: '2999-01-01' }
			]
		}), { status: 200, headers: { 'content-type': 'application/json' } });
	}
	return origFetch(input, init);
};
`;

const fetchStubImport = `data:text/javascript,${encodeURIComponent(fetchStubSource)}`;

async function postReview(baseUrl, id, decision, revision) {
	const body = new URLSearchParams({ intent: 'review', id, decision, revision });
	return fetch(`${baseUrl}/personal?view=Inbox`, {
		method: 'POST',
		headers: {
			authorization: authHeader,
			origin: baseUrl,
			accept: 'text/html',
			'content-type': 'application/x-www-form-urlencoded'
		},
		body: body.toString()
	});
}

test('Radar inbox drafts tracked work, accept confirms it, and Today shows follow-through', async (t) => {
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
	const serverLog = () => Buffer.concat(stderrChunks).toString();

	// Inbox: draft preview makes the tracked-work outcome clear before any action.
	const inboxRes = await fetch(`${baseUrl}/personal?view=Inbox`, { headers: { authorization: authHeader } });
	assert.equal(inboxRes.status, 200, serverLog());
	const inboxHtml = await inboxRes.text();
	assert.match(inboxHtml, /Radar suggestions need your review\. Accepting creates tracked work in Today; dismissing creates nothing\./);
	assert.match(inboxHtml, /data-testid="radar-draft-work"/);
	assert.match(inboxHtml, /Draft tracked work/);
	assert.match(inboxHtml, /Nothing is created until you accept\./);
	assert.match(inboxHtml, /Commitment/);
	assert.match(inboxHtml, /Task/);
	assert.match(inboxHtml, /Evidence: emails:msg-1/);
	assert.match(inboxHtml, /aria-label="Accept as tracked work for Send the renewal summary"/);
	assert.match(inboxHtml, /aria-label="Dismiss Send the renewal summary"/);
	assert.match(inboxHtml, /name="revision" type="hidden" value="revision-1"/);
	assert.match(inboxHtml, /name="revision" type="hidden" value="revision-2"/);
	assert.doesNotMatch(inboxHtml, /data-testid="tracked-work-created"/, 'no tracked work panel before the user acts');
	assert.doesNotMatch(inboxHtml, /data-testid="radar-expired-controls"/, 'no expired toggle when expired count is zero');
	assert.doesNotMatch(inboxHtml, /Show expired/);

	// Accept: backend creates the work item; the confirmation links to Today.
	const acceptRes = await postReview(baseUrl, 'radar-1', 'accept', 'revision-1');
	assert.equal(acceptRes.status, 200, serverLog());
	const acceptHtml = await acceptRes.text();
	assert.match(acceptHtml, /Accepted as tracked work\./);
	assert.match(acceptHtml, /data-testid="tracked-work-created"/);
	assert.match(acceptHtml, /Tracked work created/);
	assert.match(acceptHtml, /Send the renewal summary/);
	assert.match(acceptHtml, /href="\/personal\?view=Today"/);
	assert.match(
		acceptHtml,
		/<a\b[^>]*href="\/personal\?view=Today"[^>]*aria-label="View in Today: Send the renewal summary"[^>]*>View in Today <span aria-hidden="true">↗<\/span><\/a>/
	);

	// Dismiss: explicit that nothing was created.
	const dismissRes = await postReview(baseUrl, 'radar-2', 'dismiss', 'revision-2');
	assert.equal(dismissRes.status, 200, serverLog());
	const dismissHtml = await dismissRes.text();
	assert.match(dismissHtml, /Dismissed\. No tracked work was created\./);
	assert.doesNotMatch(dismissHtml, /data-testid="tracked-work-created"/);

	// Today: tracked work follow-through with next step, due label, and owner.
	const todayRes = await fetch(`${baseUrl}/personal?view=Today`, { headers: { authorization: authHeader } });
	assert.equal(todayRes.status, 200, serverLog());
	const todayHtml = await todayRes.text();
	assert.match(todayHtml, /Updates are unavailable/);
	assert.match(todayHtml, /2 unresolved tracked work items/);
	assert.match(todayHtml, /Next step: Draft the summary/);
	assert.match(todayHtml, /Overdue/);
	assert.match(todayHtml, /Draft follow-up/);
	assert.match(todayHtml, /Mark complete/);
	const finish = await fetch(baseUrl + '/personal?view=Today', {
		method: 'POST', headers: {authorization: authHeader, origin: baseUrl, accept: 'text/html'},
		body: new URLSearchParams({intent:'finish', id:'work-1', version:'2'})
	});
	assert.equal(finish.status, 200);
	assert.match(await finish.text(), /Work completed/);
	assert.match(todayHtml, /Owner: steven/);
	assert.match(todayHtml, /Next step: Book thirty minutes/);
	assert.match(todayHtml, /Due 2999-01-01/);
	assert.match(todayHtml, /aria-label="Inspect evidence: Send the renewal summary"/);
	assert.match(todayHtml, /aria-label="Inspect evidence: Circle back with the design team"/);
	assert.doesNotMatch(todayHtml, /data-testid="today-evidence-panel"/, 'evidence panel stays collapsed until inspected');

	const postInspect = (id) =>
		fetch(`${baseUrl}/personal?view=Today`, {
			method: 'POST',
			headers: {
				authorization: authHeader,
				origin: baseUrl,
				accept: 'text/html',
				'content-type': 'application/x-www-form-urlencoded'
			},
			body: new URLSearchParams({ intent: 'inspect', id }).toString()
		});

	// Inspect item with evidence pointers: renders validated deduplicated links and description, filters unsafe pointers.
	const inspectRes = await postInspect('work-1');
	assert.equal(inspectRes.status, 200, serverLog());
	const inspectHtml = await inspectRes.text();
	assert.match(inspectHtml, /data-testid="today-evidence-panel"/);
	assert.match(inspectHtml, /Supporting evidence/);
	assert.match(inspectHtml, /Confirm updated terms from the renewal email before sending\./);
	assert.match(inspectHtml, /href="\/memories\/emails\/msg-1"/);
	assert.match(inspectHtml, /href="\/memories\/documents\/doc-4"/);
	assert.match(inspectHtml, /href="\/memories\/obsidian\/renewal-notes"/);
	assert.equal((inspectHtml.match(/href="\/memories\/emails\/msg-1"/g) || []).length, 1, 'duplicate pointers are deduplicated');
	assert.doesNotMatch(inspectHtml, /evil\.example/);
	assert.doesNotMatch(inspectHtml, /contacts\/person-1/);
	assert.doesNotMatch(inspectHtml, /\.\.\/secret/);

	// Inspect item with empty evidence_pointers: renders explicit empty-evidence message.
	const emptyInspectRes = await postInspect('work-2');
	assert.equal(emptyInspectRes.status, 200, serverLog());
	const emptyInspectHtml = await emptyInspectRes.text();
	assert.match(emptyInspectHtml, /data-testid="today-evidence-empty"/);
	assert.match(emptyInspectHtml, /No supporting sources are attached to this work item\./);

	// Inspect when work.get returns HTTP 403: preserves Today list and shows clear permission message.
	const forbiddenRes = await postInspect('work-403');
	assert.equal(forbiddenRes.status, 403, serverLog());
	const forbiddenHtml = await forbiddenRes.text();
	assert.match(forbiddenHtml, /Send the renewal summary/);
	assert.match(forbiddenHtml, /Circle back with the design team/);
	assert.match(forbiddenHtml, /work\.get permission/);

	// Inspect when work.get fails with HTTP 502: preserves Today list and shows clear fallback status message.
	const errorRes = await postInspect('work-502');
	assert.equal(errorRes.status, 502, serverLog());
	const errorHtml = await errorRes.text();
	assert.match(errorHtml, /Send the renewal summary/);
	assert.match(errorHtml, /Could not load supporting evidence right now/);
});

const expiredStubSource = `
const origFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
	const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
	if (url === 'http://personal-hub:3122/tools/radar') {
		const body = init?.body ? JSON.parse(String(init.body)) : {};
		if (body.action === 'inbox') {
			const includeExpired = body.args?.include_expired === true;
			const activeItem = {
				id: 'radar-active',
				kind: 'commitment',
				title: 'Send the Q1 forecast',
				status: 'needs_review',
				expired: false,
				evidence: [{ category: 'emails', id: 'msg-10', title: 'Forecast', excerpt: 'I will send the Q1 forecast.' }]
			};
			const expiredItem = {
				id: 'radar-old',
				kind: 'follow_up',
				title: 'Revisit the old vendor quote',
				status: 'expired',
				expired: true,
				evidence: [{ category: 'documents', id: 'doc-42', title: 'Vendor quote', excerpt: 'Revisit the old vendor quote.' }]
			};
			return new Response(JSON.stringify({
				items: includeExpired ? [activeItem, expiredItem] : [activeItem],
				total: includeExpired ? 2 : 1,
				expired: 1,
				review_required: true
			}), { status: 200, headers: { 'content-type': 'application/json' } });
		}
	}
	return origFetch(input, init);
};
`;

const expiredStubImport = `data:text/javascript,${encodeURIComponent(expiredStubSource)}`;

test('Radar inbox displays expired count, forwards include_expired=true, and labels expired cards', async (t) => {
	const port = await getFreePort();
	const baseUrl = `http://127.0.0.1:${port}`;
	const stderrChunks = [];

	const proc = spawn(process.execPath, ['--import', expiredStubImport, serverEntry], {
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
	const serverLog = () => Buffer.concat(stderrChunks).toString();

	// Default Inbox: shows expired count and Show expired link, hides expired cards.
	const defaultRes = await fetch(`${baseUrl}/personal?view=Inbox`, { headers: { authorization: authHeader } });
	assert.equal(defaultRes.status, 200, serverLog());
	const defaultHtml = await defaultRes.text();
	assert.match(defaultHtml, /data-testid="radar-expired-controls"/);
	assert.match(defaultHtml, /1 expired suggestion/);
	assert.match(defaultHtml, /href="\/personal\?view=Inbox&amp;include_expired=true"/);
	assert.match(defaultHtml, /Show expired/);
	assert.match(defaultHtml, /Send the Q1 forecast/);
	assert.doesNotMatch(defaultHtml, /Revisit the old vendor quote/);
	assert.doesNotMatch(defaultHtml, /data-testid="radar-expired-badge"/);

	// Opt-in Inbox: forwards include_expired=true, shows Hide expired link, and labels expired card.
	const expandedRes = await fetch(`${baseUrl}/personal?view=Inbox&include_expired=true`, {
		headers: { authorization: authHeader }
	});
	assert.equal(expandedRes.status, 200, serverLog());
	const expandedHtml = await expandedRes.text();
	assert.match(expandedHtml, /data-testid="radar-expired-controls"/);
	assert.match(expandedHtml, /1 expired suggestion/);
	assert.match(expandedHtml, /href="\/personal\?view=Inbox"/);
	assert.match(expandedHtml, /Hide expired/);
	assert.match(expandedHtml, /Send the Q1 forecast/);
	assert.match(expandedHtml, /Revisit the old vendor quote/);
	const expiredBadges = expandedHtml.match(/data-testid="radar-expired-badge"/g) || [];
	assert.equal(expiredBadges.length, 1, 'only the expired card gets the Expired badge');
});

const outcomesStub = `
let opens = 0;
globalThis.fetch = async (input, init) => {
	const {action, args} = JSON.parse(init.body);
	const reject = (status = 400) => new Response(null, {status});
	if (input.endsWith('/work')) {
		const item = {id:'work-1', title:'Renew the agreement', version:2};
		return Response.json(action === 'get' ? item : {items:[item], unresolved:1});
	}
	if (input.endsWith('/radar')) {
		if (action === 'review') {
			if (args.owner !== 'Sam' || args.direction !== 'waiting' || args.due_date !== null ||
				args.next_step !== 'Check terms' || args.revision !== 'original') return reject();
			return Response.json({accept_result:{id:'work-1',title:'Renew the agreement'}});
		}
		return Response.json({items:[{id:'radar-1',title:'Review terms',direction:'waiting',
			revision:'original',owner:'Sam',due_date:'2026-06-30',next_step:'Read terms'}]});
	}
	if (!input.endsWith('/outcomes')) return reject();
	const sample = {id:'first', feed:'replies', revision:'r1', title:'Review renewal terms', state:'ready',
		reason:'The renewal date changed.', priority:5, next_step:'Check the new date',
		work_id:'work-1', evidence:['emails:712'], prepared:'<b>Do not execute</b>', coverage:'ok'};
	switch (action) {
		case 'summary': return Response.json({events:{helpful:2},days:30,coverage:[
			{feed:'replies',checked:Math.floor(Date.now()/1000),state:'ok',metrics:{observed:2}},
			{feed:'calendar',state:'stale',reason:'Waiting for sync',metrics:{}},
			{feed:'accounting',state:'partial',metrics:{as_of:1700000000,linked:8,confirmed:5,observed:2,failed:1}},
			{feed:'routines',state:'ok',metrics:{
				days2_originals:43,days2_predicted:11,days2_hits:6,days2_forwarded:9,days2_misses:3,days2_unknowns:2,
				days2_unconfirmed:1,days2_grace:2,days1_hits:0,days1_misses:0,days1_predicted:0,days1_forwarded:0}},
			{feed:'operations',state:'ok',metrics:{offsite_age_minutes:1450}},
			{feed:'learning',state:'ok',metrics:{batches_delivered:2,batches_failed:1,batches_suppressed:4}}
		]});
		case 'list': {
			const status = args.include_status === true ? {
				coverage: [
					{feed:'replies',checked:Math.floor(Date.now()/1000),state:'ok'},
					{feed:'calendar',checked:0,state:'stale'},
					{feed:'accounting',checked:0,state:'partial'},
					{feed:'routines',checked:Math.floor(Date.now()/1000),state:'ok'},
					{feed:'operations',checked:Math.floor(Date.now()/1000),state:'ok'},
					{feed:'learning',checked:Math.floor(Date.now()/1000),state:'ok'}
				],
				proposed_count: 1
			} : {};
			if (args.work_id === 'work-1') return Response.json({items:[],total:0,...status});
			const items = [sample, {...sample,id:'second',feed:'radar',title:'Confirm next steps',evidence:['radar:radar-1','emails:812']},
				{...sample,id:'third',title:'Check agreement'}, {...sample,id:'fourth',title:'Outside Today',work_id:null,evidence:['work:work-1','draft:opaque','radar:../bad']}];
			if (args.all === true) items.push({...sample,id:'old',state:'waiting',coverage:'offline',title:'Awaiting response'});
			if (![3,30,100].includes(args.limit)) return reject();
			return Response.json({items,total:items.length,...status});
		}
		case 'get': return Response.json(sample);
		case 'history': return Response.json({items:[{actor:'Reviewer',event:'helpful',at:1234567890},
			{actor:'Open count ' + opens, event:'opened', at:1234567890}]});
		case 'mark':
			if (args.event === 'opened') opens++;
			return args.revision === 'r1' && args.id === 'first' &&
			(args.event !== 'snooze' || args.hours === 168) ? Response.json({recorded:true}) : reject();
		case 'watches': return Response.json({items:[
			{id:'w1',version:4,kind:'routine',title:'Review handoff',query:'PRIVATE_ROUTE',state:'proposed',evidence:['emails:42']},
			{id:'w2',version:3,kind:'deadline',title:'Review terms',state:'active',due_date:'2026-04-01'},
			{id:'w3',version:1,kind:'decision',title:'Next review',state:'paused',query:'renew contract',scope:'code'}
		]});
		case 'decide':
			if (args.id === 'denied') return reject(403);
			return args.version === 4 && args.state === 'active' ? Response.json({}) : reject();
		case 'propose':
			if (args.request_id && (args.kind === 'deadline' && args.due_date === '2026-04-30' ||
				args.kind === 'change' && args.query === 'renew' && args.scope === 'code' && args.project === 'pilot'))
				return Response.json({state:'proposed'});
			return reject();
	}
	return reject();
};
`;

test('Today limits exceptions and Outcomes reviews sources, coverage and versioned owner decisions', async (t) => {
	const port = await getFreePort();
	const baseUrl = 'http://127.0.0.1:' + port;
	const proc = spawn(process.execPath, ['--import', 'data:text/javascript,' + encodeURIComponent(outcomesStub), serverEntry], {
		cwd: dashboardDir, env: {HOST:'127.0.0.1', PORT:String(port), ORIGIN:baseUrl,
			MEMORY_DASHBOARD_PASSWORD:PASSWORD, HUB_DASHBOARD_TOKEN:HUB_TOKEN}
	});
	t.after(() => { if (proc.exitCode === null) proc.kill('SIGTERM'); });
	await waitForServer(baseUrl, proc, {authorization:authHeader});
	async function view(query, fields, expected = 200) {
		const response = await fetch(baseUrl + '/personal?view=' + query, {
			headers:{authorization:authHeader, origin:baseUrl, accept:'text/html'},
			...(fields ? {method:'POST',body:new URLSearchParams(fields)} : {})
		});
		assert.equal(response.status, expected, JSON.stringify(fields ?? query));
		return response.text();
	}

	const today = await view('Today');
	assert.ok(today.indexOf('Needs attention') < today.indexOf('Tracked work'));
	assert.match(today, /Showing 3 of 4 updates/);
	assert.doesNotMatch(today, /Outside Today/);
	assert.match(today, /href="\/mail"/);
	assert.match(today, /Review in Inbox/);
	assert.match(today, /href="\/personal\?view=Inbox&amp;radar=radar-1#radar-radar-1"/);
	assert.match(await view('Inbox&radar=radar-1'), /<article id="radar-radar-1"/);
	assert.match(await view('Inbox&radar=not-here'), /outside this Inbox view/);
	assert.match(today, /name="event" value="opened"/);
	assert.match(today, /href="\/memories\/emails\/712"/);
	assert.match(today, /Update · Review renewal terms/);
	assert.match(today, /&lt;b(?:>|&gt;)Do not execute&lt;\/b(?:>|&gt;)/);
	assert.match(today, /1 watch awaiting approval/);
	assert.doesNotMatch(today, /<b>Do not execute<\/b>/);
	const quiet = await view('Today&work=work-1');
	assert.match(quiet, /Back to all tracked work/);
	assert.match(quiet, /No open updates/);
	assert.match(quiet, /1 watch awaiting approval/);

	const all = await view('Outcomes&section=all');
	assert.match(all, /Awaiting response/);
	assert.match(all, /Coverage · offline/);
	const visible = html => html.split('</main>')[0].replaceAll(/<!--[\s\S]*?-->/g,'');
	assert.match(all, /href="\/mail#history-heading"/);
	assert.match(all, /href="\/personal\?view=Today&amp;work=work-1#tracked-work"/);
	assert.doesNotMatch(visible(all), /draft:opaque|radar:\.\.|draft_id=/);
	const coverage = visible(await view('Outcomes&section=coverage'));
	assert.match(coverage, /Waiting for sync/);
	assert.match(coverage, /Intake confirmed for 5 of 8 linked forwards/);
	assert.match(coverage, /Sent copy only · 2/);
	assert.match(coverage, /2023-11-14 22:13 UTC/);
	assert.doesNotMatch(coverage, /1700000000|days2_/);
	assert.match(coverage, /43 originals/);
	assert.match(coverage, /6 of 11 predictions matched/);
	assert.match(coverage, /Missed 3 of 9 observed forwards/);
	assert.match(coverage, /Unknown · 2/);
	assert.match(coverage, /Unconfirmed · 1/);
	assert.match(coverage, /No predictions/);
	assert.match(coverage, /1 d 0 h/);
	assert.match(coverage, /2 delivered · 1 failed · 4 suppressed/);
	const details = await view('Outcomes&item=first');
	assert.match(details, /Reviewer/);
	assert.match(details, /Open count 0/);
	assert.match(details, /Report as missed/);
	const mark = {intent:'outcomeMark',revision:'r1',id:'first'};
	const opened = await view('Today',{...mark,event:'opened'});
	assert.match(opened, /Open count 1/);
	assert.match(await view('Outcomes&item=first'), /Open count 1/);
	assert.match(await view('Outcomes&item=first',{...mark,event:'missed'}), /Reported as missed/);
	for (const event of ['done','dismiss','irrelevant','helpful','snooze']) {
		await view('Today',{...mark,event,hours:'168'});
	}
	await view('Today',{...mark,event:'delivered'},400);
	await view('Today',{...mark,event:'snooze',hours:'0'},400);
	await view('Today',{...mark,event:'dismiss',revision:''},400);

	const watches = 'Outcomes&section=watches';
	const proposals = await view(watches);
	assert.match(proposals, /Approve watch/);
	assert.match(proposals, /Pause/);
	assert.match(proposals, /Resume/);
	assert.match(proposals, /href="\/memories\/emails\/42"/);
	assert.doesNotMatch(proposals, /PRIVATE_ROUTE/);
	const decide = {intent:'outcomeDecide',id:'w1',version:'4',state:'active'};
	assert.match(await view(watches,decide), /Watch activated/);
	assert.match(await view(watches,{...decide,id:'denied'},403), /Only the owner/);
	await view(watches,{...decide,version:'0'},400);
	const propose = {intent:'outcomePropose',title:'Test watch',request_id:'req-1'};
	await view(watches,{...propose,kind:'change',query:'renew',scope:'code',project:'pilot'});
	await view(watches,{...propose,kind:'deadline',due_date:'2026-04-30'});
	await view(watches,{...propose,kind:'renewal',due_date:'2026-04-31'},400);
	await view(watches,{...propose,kind:'routine',query:'manual'},400);

	const inbox = await view('Inbox');
	assert.match(inbox, /name="revision"[^>]*value="original"/);
	assert.match(inbox, /name="direction"/);
	assert.match(inbox, /Read terms/);
	const review = {intent:'review',decision:'accept',id:'radar-1',owner:'Sam',
		direction:'waiting',due_date:'',next_step:'Check terms',revision:'original'};
	assert.match(await view('Inbox',review), /Accepted as tracked work/);
	await view('Inbox',{...review,direction:'unsupported'},400);
});
