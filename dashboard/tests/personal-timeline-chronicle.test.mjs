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
	if (url === 'http://personal-hub:3122/tools/atlas') {
		const body = JSON.parse(String(init?.body || '{}'));
		if (body.action !== 'timeline') {
			return new Response(JSON.stringify({ items: [] }), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}
		const args = body.args || {};
		return new Response(JSON.stringify({
			items: [
				{
					id: 'msg-409',
					category: 'emails',
					title: 'Re: Revised architecture document timing',
					text: 'Riley Chen confirmed that the updated Atlas architecture review will be delivered on March 20 following the schema alignment sync.',
					provenance: 'mail: thread-409',
					occurred_at: '2026-03-14T15:00:00Z',
					people: args.person ? [args.person] : ['Riley Chen'],
					projects: ['Atlas']
				},
				{
					id: 'doc-101',
					category: 'documents',
					title: 'Atlas milestone kickoff notes',
					text: 'Initial milestone schedule established during the Q1 kickoff, targeting March 15 for the revised architecture specification.',
					provenance: 'docs: atlas-review.md',
					occurred_at: '2026-03-01T09:00:00Z',
					people: args.person ? [args.person] : ['Riley Chen'],
					projects: ['Atlas']
				}
			]
		}), {
			status: 200,
			headers: { 'content-type': 'application/json' }
		});
	}
	if (url === 'http://personal-hub:3122/tools/chronicle') {
		const body = JSON.parse(String(init?.body || '{}'));
		const args = body.args || {};

		if (args.person === 'FailChronicle') {
			return new Response(JSON.stringify({ error: 'chronicle offline' }), {
				status: 503,
				headers: { 'content-type': 'application/json' }
			});
		}

		if (args.person === 'EmptyChronicle') {
			return new Response(JSON.stringify({ items: [], count: 0 }), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}

		if (body.action === 'asof') {
			if (args.limit !== undefined) {
				return new Response(JSON.stringify({ error: 'limit must be omitted on asof', args }), { status: 400 });
			}
			if (args.person === 'Riley' && args.at === undefined && args.known_at === '2026-03-31T23:59:59Z') {
				return new Response(JSON.stringify({
					known_at: '2026-03-31T23:59:59Z',
					items: [
						{
							id: 'assert-v1',
							assertion_id: 'assert-v1',
							subject: 'Atlas',
							predicate: 'delivery_date',
							value: '2026-03-15',
							valid_from: '2026-03-01T09:00:00Z',
							valid_to: null,
							recorded_at: '2026-03-01T09:05:00Z',
							recorded_by: 'sync-worker',
							supersedes: null,
							superseded_by: null,
							current: true,
							conflict: false,
							source: { category: 'documents', id: 'doc-101' },
							evidence: {
								source: { category: 'documents', id: 'doc-101' },
								text: 'Requested revised document by March 15.',
								references: [{ category: 'documents', id: 'doc-101' }]
							}
						}
					]
				}), {
					status: 200,
					headers: { 'content-type': 'application/json' }
				});
			}
			if (args.person === 'Riley' && args.at === undefined && args.known_at === '2026-03-31T12:30:00Z') {
				return new Response(JSON.stringify({
					known_at: '2026-03-31T12:30:00Z',
					items: [
						{
							id: 'assert-iso',
							assertion_id: 'assert-iso',
							subject: 'Atlas',
							predicate: 'delivery_date',
							value: '2026-03-15',
							valid_from: '2026-03-01T09:00:00Z',
							valid_to: null,
							recorded_at: '2026-03-01T09:05:00Z',
							recorded_by: 'agent',
							current: true,
							conflict: false
						}
					]
				}), {
					status: 200,
					headers: { 'content-type': 'application/json' }
				});
			}
			if (
				args.person === 'Riley' &&
				args.at === '2026-03-15' &&
				args.known_at === '2026-03-31T23:59:59Z'
			) {
				return new Response(JSON.stringify({
					at: '2026-03-15T00:00:00Z',
					known_at: '2026-03-31T23:59:59Z',
					items: [
						{
							id: 'assert-v2',
							assertion_id: 'assert-v2',
							subject: 'Atlas',
							predicate: 'delivery_date',
							value: '2026-03-20',
							valid_from: '2026-03-14T15:00:00Z',
							valid_to: null,
							recorded_at: '2026-03-14T15:10:00Z',
							recorded_by: 'agent',
							supersedes: 'assert-v1',
							superseded_by: null,
							current: true,
							conflict: true,
							evidence: {
								source: { category: 'emails', id: 'msg-409' },
								text: 'Moved revised document deadline to March 20.',
								references: [{ category: 'emails', id: 'msg-409' }]
							}
						},
						{
							id: 'assert-v1',
							assertion_id: 'assert-v1',
							subject: 'Atlas',
							predicate: 'owner',
							value: 'Riley',
							valid_from: '2026-03-01T09:00:00Z',
							valid_to: null,
							recorded_at: '2026-03-01T09:05:00Z',
							recorded_by: null,
							supersedes: null,
							superseded_by: 'assert-v2',
							current: false,
							conflict: false
						},
						{
							id: 'assert-actor-only',
							assertion_id: 'assert-actor-only',
							subject: 'Atlas',
							predicate: 'review_stage',
							value: 'draft',
							valid_from: '2026-02-20T09:00:00Z',
							valid_to: null,
							recorded_at: null,
							recorded_by: 'manual-audit',
							current: false,
							conflict: false
						},
						{
							id: 'assert-no-provenance',
							assertion_id: 'assert-no-provenance',
							subject: 'Atlas',
							predicate: 'legacy_tag',
							value: 'q1',
							valid_from: '2026-02-01T09:00:00Z',
							valid_to: null,
							recorded_at: null,
							recorded_by: null,
							current: false,
							conflict: false
						}
					]
				}), {
					status: 200,
					headers: { 'content-type': 'application/json' }
				});
			}
			if (args.at !== '2026-04-01' || args.person !== 'Riley' || args.known_at !== undefined) {
				return new Response(JSON.stringify({ error: 'unexpected asof args', args }), { status: 400 });
			}
			return new Response(JSON.stringify({
				at: '2026-04-01T00:00:00Z',
				as_of: '2026-04-01T00:00:00Z',
				items: [
					{
						id: 'assert-v2',
						assertion_id: 'assert-v2',
						subject: 'Atlas',
						predicate: 'delivery_date',
						value: '2026-03-20',
						valid_from: '2026-03-14T15:00:00Z',
						valid_to: null,
						recorded_at: '2026-03-14T15:10:00Z',
						recorded_by: 'agent',
						supersedes: 'assert-v1',
						superseded_by: null,
						current: true,
						conflict: true,
						source: { category: 'emails', id: 'msg-409' },
						evidence: {
							source: { category: 'emails', id: 'msg-409' },
							text: 'Moved revised document deadline to March 20.',
							references: [{ category: 'emails', id: 'msg-409' }]
						}
					}
				]
			}), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}

		if (body.action === 'history') {
			if (args.limit !== 50) {
				return new Response(JSON.stringify({ error: 'expected limit: 50 on history', args }), { status: 400 });
			}
			if (args.project === 'Atlas') {
				return new Response(JSON.stringify({
					items: [
						{
							id: 'assert-proj-1',
							assertion_id: 'assert-proj-1',
							subject: 'Atlas',
							predicate: 'owner',
							value: 'Riley',
							valid_from: '2026-03-01T00:00:00Z',
							valid_to: null,
							recorded_at: '2026-03-01T00:00:00Z',
							supersedes: null,
							superseded_by: null,
							current: true,
							conflict: false,
							evidence: {
								source: { category: 'documents', id: 'doc-101' },
								text: 'Assigned Atlas ownership to Riley.',
								references: [{ category: 'documents', id: 'doc-101' }]
							}
						}
					]
				}), {
					status: 200,
					headers: { 'content-type': 'application/json' }
				});
			}

			if (args.person !== 'Riley') {
				return new Response(JSON.stringify({ error: 'unexpected history args', args }), { status: 400 });
			}

			return new Response(JSON.stringify({
				items: [
					{
						id: 'assert-v1',
						assertion_id: 'assert-v1',
						subject: 'Atlas',
						predicate: 'delivery_date',
						value: '2026-03-15',
						valid_from: '2026-03-01T09:00:00Z',
						valid_to: '2026-03-14T15:00:00Z',
						recorded_at: '2026-03-01T09:05:00Z',
						supersedes: null,
						superseded_by: 'assert-v2',
						current: false,
						conflict: false,
						source: { category: 'documents', id: 'doc-101' },
						evidence: {
							source: { category: 'documents', id: 'doc-101' },
							text: 'Requested revised document by March 15.',
							references: [{ category: 'documents', id: 'doc-101' }]
						}
					},
					{
						id: 'assert-v2',
						assertion_id: 'assert-v2',
						subject: 'Atlas',
						predicate: 'delivery_date',
						value: '2026-03-20',
						valid_from: '2026-03-14T15:00:00Z',
						valid_to: null,
						recorded_at: '2026-03-14T15:10:00Z',
						supersedes: 'assert-v1',
						superseded_by: null,
						current: true,
						conflict: true,
						source: { category: 'emails', id: 'msg-409' },
						evidence: {
							source: { category: 'emails', id: 'msg-409' },
							text: 'Moved revised document deadline to March 20.',
							references: [{ category: 'emails', id: 'msg-409' }]
						}
					}
				]
			}), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}
	}
	return origFetch(input, init);
};
`;

const fetchStubImport = `data:text/javascript,${encodeURIComponent(fetchStubSource)}`;

test('Personal Hub Timeline renders inline Chronicle lineage, supports as_of, and degrades gracefully on Chronicle errors', async (t) => {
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

	// 1. Timeline with person=Riley fetches atlas.timeline + chronicle.history and renders Chronicle above Atlas
	const historyRes = await fetch(`${baseUrl}/personal?view=Timeline&person=Riley`, {
		headers: { authorization: authHeader }
	});
	assert.equal(historyRes.status, 200, Buffer.concat(stderrChunks).toString());
	const historyHtml = await historyRes.text();

	assert.match(historyHtml, /data-testid="chronicle-lineage"/, 'renders Chronicle lineage section');
	assert.match(historyHtml, /Chronicle fact lineage/, 'renders Chronicle heading');
	assert.match(historyHtml, /2 fact versions for Riley/, 'renders version count and person scope');
	assert.match(historyHtml, />Current</, 'renders Current status badge');
	assert.match(historyHtml, />Conflict</, 'renders Conflict status badge');
	assert.match(historyHtml, />Superseded</, 'renders Superseded status badge');
	assert.match(historyHtml, /Valid 2026-03-14 to present/, 'renders open validity interval');
	assert.match(historyHtml, /Valid 2026-03-01 to 2026-03-14/, 'renders closed validity interval');
	assert.match(historyHtml, /Atlas · delivery_date — 2026-03-20/, 'renders current fact heading');
	assert.match(historyHtml, /Atlas · delivery_date — 2026-03-15/, 'renders superseded fact heading');
	assert.match(historyHtml, /href="#chronicle-assert-v1"/, 'renders supersession anchor link');
	assert.match(historyHtml, /href="#chronicle-assert-v2"/, 'renders superseded_by anchor link');
	assert.match(historyHtml, /href="\/memories\/emails\/msg-409"/, 'renders Chronicle evidence link');
	assert.match(historyHtml, /Moved revised document deadline to March 20\./, 'renders evidence text');
	assert.match(historyHtml, /<h2\b[^>]*>Atlas timeline<\/h2>/, 'renders Atlas timeline section h2 heading');
	assert.match(
		historyHtml,
		/<h3\b[^>]*id="personal-item-msg-409-0-title"[^>]*>Re: Revised architecture document timing(?:<!---->)?<\/h3>/,
		'renders first Atlas timeline item heading as h3'
	);
	assert.match(
		historyHtml,
		/<h3\b[^>]*id="personal-item-doc-101-1-title"[^>]*>Atlas milestone kickoff notes(?:<!---->)?<\/h3>/,
		'renders second Atlas timeline item heading as h3'
	);
	const atlasHeadingIdx = historyHtml.indexOf('Atlas timeline</h2>');
	const firstAtlasItemIdx = historyHtml.indexOf('id="personal-item-msg-409-0-title"');
	assert.ok(atlasHeadingIdx > 0 && firstAtlasItemIdx > atlasHeadingIdx, 'Atlas h3 items follow Atlas timeline h2');
	assert.doesNotMatch(
		historyHtml.slice(atlasHeadingIdx),
		/<h2\b/,
		'Atlas timeline items do not render as sibling h2 headings'
	);

	const chronicleIdx = historyHtml.indexOf('data-testid="chronicle-lineage"');
	const atlasIdx = historyHtml.indexOf('Re: Revised architecture document timing');
	assert.ok(chronicleIdx > 0 && atlasIdx > chronicleIdx, 'Chronicle lineage renders above Atlas timeline');

	// Filter form preserves person and includes As of date input
	assert.match(historyHtml, /<input type="hidden" name="person" value="Riley"/, 'preserves person in GET form');
	assert.match(historyHtml, /id="timeline-as-of"[^>]*name="as_of"[^>]*type="date"/, 'renders As of date input');

	// 2. Timeline with person=Riley&as_of=2026-04-01 calls chronicle.asof with at: "2026-04-01"
	const asOfRes = await fetch(`${baseUrl}/personal?view=Timeline&person=Riley&as_of=2026-04-01`, {
		headers: { authorization: authHeader }
	});
	assert.equal(asOfRes.status, 200, Buffer.concat(stderrChunks).toString());
	const asOfHtml = await asOfRes.text();
	assert.match(asOfHtml, /1 fact version for Riley as of 2026-04-01/, 'renders as_of subtitle');
	assert.match(asOfHtml, /value="2026-04-01"/, 'preserves as_of value in date input');
	assert.match(
		asOfHtml,
		/<a\b[^>]*aria-label="Clear As of date filter"[^>]*>Clear<\/a>/,
		'renders accessible aria-label on As of Clear link'
	);
	assert.match(asOfHtml, /Atlas · delivery_date — 2026-03-20/, 'renders as_of matching version');
	assert.doesNotMatch(asOfHtml, /Atlas · delivery_date — 2026-03-15/, 'omits versions outside as_of point');
	assert.match(asOfHtml, /Re: Revised architecture document timing/, 'keeps Atlas timeline intact');

	// 3. Timeline with project=Atlas forwards project filter to Chronicle
	const projectRes = await fetch(`${baseUrl}/personal?view=Timeline&project=Atlas`, {
		headers: { authorization: authHeader }
	});
	assert.equal(projectRes.status, 200, Buffer.concat(stderrChunks).toString());
	const projectHtml = await projectRes.text();
	assert.match(projectHtml, /1 fact version for Atlas/, 'renders project scope subtitle');
	assert.match(projectHtml, /Atlas · owner — Riley/, 'renders project Chronicle fact');
	assert.match(projectHtml, /Project: Atlas/, 'renders active project filter chip');

	// 4. Chronicle failure degrades gracefully with HTTP 200, non-blocking notice, and Atlas timeline visible
	const failRes = await fetch(`${baseUrl}/personal?view=Timeline&person=FailChronicle`, {
		headers: { authorization: authHeader }
	});
	assert.equal(failRes.status, 200, Buffer.concat(stderrChunks).toString());
	const failHtml = await failRes.text();
	assert.match(failHtml, /data-testid="chronicle-unavailable"/, 'renders non-blocking Chronicle failure notice');
	assert.match(failHtml, /<h2\b[^>]*>Atlas timeline<\/h2>/, 'renders Atlas timeline h2 on Chronicle error');
	assert.match(
		failHtml,
		/<h3\b[^>]*id="personal-item-msg-409-0-title"[^>]*>Re: Revised architecture document timing(?:<!---->)?<\/h3>/,
		'keeps Atlas timeline items as h3 on Chronicle error'
	);
	assert.doesNotMatch(failHtml, /This view is unavailable\./, 'does not replace page with full view error');

	// 5. Empty Chronicle (no error) omits failure notice and renders Atlas timeline cleanly
	const emptyRes = await fetch(`${baseUrl}/personal?view=Timeline&person=EmptyChronicle`, {
		headers: { authorization: authHeader }
	});
	assert.equal(emptyRes.status, 200, Buffer.concat(stderrChunks).toString());
	const emptyHtml = await emptyRes.text();
	assert.doesNotMatch(emptyHtml, /data-testid="chronicle-unavailable"/, 'omits failure notice when Chronicle is empty');
	assert.doesNotMatch(emptyHtml, /data-testid="chronicle-lineage"/, 'omits empty Chronicle panel when no as_of filter');
	assert.match(emptyHtml, /<h2\b[^>]*>Atlas timeline<\/h2>/, 'renders Atlas timeline h2 when Chronicle is empty');
	assert.match(
		emptyHtml,
		/<h3\b[^>]*id="personal-item-msg-409-0-title"[^>]*>Re: Revised architecture document timing(?:<!---->)?<\/h3>/,
		'renders Atlas timeline items as h3 when Chronicle is empty'
	);

	// 6. Standalone known_at calls chronicle.asof with T23:59:59Z, omits at & limit, and renders provenance + Clear link
	const knownAtRes = await fetch(`${baseUrl}/personal?view=Timeline&person=Riley&known_at=2026-03-31`, {
		headers: { authorization: authHeader }
	});
	assert.equal(knownAtRes.status, 200, Buffer.concat(stderrChunks).toString());
	const knownAtHtml = await knownAtRes.text();
	assert.match(knownAtHtml, /id="timeline-known-at"[^>]*name="known_at"[^>]*type="date"[^>]*value="2026-03-31"/, 'renders Known as of date input with value');
	assert.match(knownAtHtml, /1 fact version for Riley known as of 2026-03-31/, 'renders standalone known_at subtitle');
	assert.match(knownAtHtml, /Recorded 2026-03-01 by sync-worker/, 'renders recorded date and actor provenance');
	assert.match(
		knownAtHtml,
		/<a\b[^>]*href="\/personal\?view=Timeline&amp;person=Riley"[^>]*aria-label="Clear Known as of date filter"[^>]*>Clear<\/a>/,
		'renders Known as of Clear link preserving person filter'
	);

	// 7. Combined as_of + known_at forwards both, preserves all filters on Clear links, and renders provenance fallbacks
	const combinedRes = await fetch(
		`${baseUrl}/personal?view=Timeline&person=Riley&project=Atlas&query=deadline&category=emails&as_of=2026-03-15&known_at=2026-03-31`,
		{ headers: { authorization: authHeader } }
	);
	assert.equal(combinedRes.status, 200, Buffer.concat(stderrChunks).toString());
	const combinedHtml = await combinedRes.text();
	assert.match(
		combinedHtml,
		/4 fact versions for Riley · Atlas as of 2026-03-15 · known as of 2026-03-31/,
		'renders combined as_of and known_at subtitle'
	);
	assert.match(
		combinedHtml,
		/href="\/personal\?view=Timeline&amp;person=Riley&amp;project=Atlas&amp;query=deadline&amp;category=emails&amp;as_of=2026-03-15"[^>]*aria-label="Clear Known as of date filter"/,
		'clearing Known as of preserves person, project, query, category, and as_of'
	);
	assert.match(
		combinedHtml,
		/href="\/personal\?view=Timeline&amp;person=Riley&amp;project=Atlas&amp;query=deadline&amp;category=emails&amp;known_at=2026-03-31"[^>]*aria-label="Clear As of date filter"/,
		'clearing As of preserves person, project, query, category, and known_at'
	);
	assert.match(combinedHtml, /Recorded 2026-03-14 by agent/, 'renders date + actor provenance');
	assert.match(combinedHtml, /Recorded 2026-03-01<\/span>/, 'renders date-only provenance fallback');
	assert.match(combinedHtml, /Recorded by manual-audit<\/span>/, 'renders actor-only provenance fallback');
	const legacyIdx = combinedHtml.indexOf('id="chronicle-assert-no-provenance"');
	assert.ok(legacyIdx > 0, 'renders card without provenance fields');
	const legacyCardEnd = combinedHtml.indexOf('</article>', legacyIdx);
	assert.doesNotMatch(
		combinedHtml.slice(legacyIdx, legacyCardEnd),
		/Recorded /,
		'omits recorded label when both recorded_at and recorded_by are empty'
	);

	// 8. Full ISO timestamp in known_at is passed through untouched
	const isoRes = await fetch(
		`${baseUrl}/personal?view=Timeline&person=Riley&known_at=2026-03-31T12:30:00Z`,
		{ headers: { authorization: authHeader } }
	);
	assert.equal(isoRes.status, 200, Buffer.concat(stderrChunks).toString());
	const isoHtml = await isoRes.text();
	assert.match(isoHtml, /1 fact version for Riley known as of 2026-03-31T12:30:00Z/, 'passes full ISO timestamp through untouched');

	// 9. Empty-state copy names active known_at or combined cutoffs
	const emptyKnownAtRes = await fetch(
		`${baseUrl}/personal?view=Timeline&person=EmptyChronicle&known_at=2026-03-31`,
		{ headers: { authorization: authHeader } }
	);
	assert.equal(emptyKnownAtRes.status, 200, Buffer.concat(stderrChunks).toString());
	const emptyKnownAtHtml = await emptyKnownAtRes.text();
	assert.match(emptyKnownAtHtml, /data-testid="chronicle-lineage"/, 'renders Chronicle section when known_at is active even if empty');
	assert.match(emptyKnownAtHtml, /No Chronicle facts known as of 2026-03-31\./, 'empty state names standalone known_at cutoff');

	const emptyCombinedRes = await fetch(
		`${baseUrl}/personal?view=Timeline&person=EmptyChronicle&as_of=2026-03-15&known_at=2026-03-31`,
		{ headers: { authorization: authHeader } }
	);
	assert.equal(emptyCombinedRes.status, 200, Buffer.concat(stderrChunks).toString());
	const emptyCombinedHtml = await emptyCombinedRes.text();
	assert.match(
		emptyCombinedHtml,
		/No Chronicle facts valid as of 2026-03-15 and known as of 2026-03-31\./,
		'empty state names combined as_of and known_at cutoffs'
	);
});
