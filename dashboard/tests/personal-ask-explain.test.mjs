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
	if (url === 'http://personal-hub:3122/tools/focus') {
		const body = JSON.parse(String(init?.body || '{}'));
		const args = body.args || {};
		const hasExplain = Object.hasOwn(args, 'explain');
		if (args.query === 'rerank-stage-case') {
			return new Response(JSON.stringify({
				id: 'imp-rerank-stage',
				results: [
					{
						category: 'code',
						id: 'rr1',
						summary: 'Reranked with recency decay applied',
						provenance: 'repo: acme/api:src/rank.ts',
						recorded_at: '2026-12-02',
						explanation: {
							matched_via: 'hybrid',
							vector_score: 0.81,
							text_score: 0.67,
							recency_multiplier: 0.91,
							hybrid_score: 0.76,
							cross_encoder_score: 2.45,
							rerank_score: 0.838,
							ranked_by: 'cross_encoder_recency'
						}
					},
					{
						category: 'agent',
						id: 'rr2',
						summary: 'Raw negative logit fallback without normalized rerank_score',
						provenance: 'agent: ops-review',
						recorded_at: '2026-12-01',
						explanation: {
							matched_via: 'vector',
							vector_score: 0.55,
							text_score: 0,
							recency_multiplier: 1,
							hybrid_score: 0.55,
							cross_encoder_score: -1.75,
							rerank_score: null,
							ranked_by: 'cross_encoder'
						}
					},
					{
						category: 'obsidian',
						id: 'rr3',
						summary: 'Grounding coverage ranked hit',
						provenance: 'file: notes/grounding.md',
						recorded_at: '2026-11-30',
						explanation: {
							matched_via: 'lexical',
							vector_score: 0,
							text_score: 0.51,
							recency_multiplier: 1,
							hybrid_score: 0.51,
							cross_encoder_score: null,
							rerank_score: null,
							ranked_by: 'grounding_coverage',
							grounded: true,
							grounding_coverage: 1
						}
					}
				],
				bytes: 640,
				depth: 2,
				explanation: {
					reranker_applied: true,
					cache_hit: false,
					latency_ms: 96
				}
			}), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}
		if (args.query === 'fallback-grounding-case') {
			return new Response(JSON.stringify({
				id: 'imp-fallback',
				results: [
					{
						category: 'code',
						id: 'traefik1',
						summary: 'Traefik forwardAuth middleware timeout handling',
						provenance: 'repo: acme/infra:traefik/middleware.yml',
						recorded_at: '2026-12-01',
						explanation: {
							matched_via: 'lexical',
							vector_score: 0,
							text_score: 0.64,
							recency_multiplier: 1,
							hybrid_score: 0.64,
							cross_encoder_score: null,
							ranked_by: 'hybrid',
							grounded: true,
							grounding_coverage: 0.6667
						}
					},
					{
						category: 'agent',
						id: 'retry2',
						summary: 'Gateway retry policy notes',
						provenance: 'agent: ops-review',
						recorded_at: '2026-11-28',
						explanation: {
							matched_via: 'lexical',
							vector_score: 0,
							text_score: 0.412,
							recency_multiplier: 0.94,
							hybrid_score: 0.387,
							cross_encoder_score: null,
							ranked_by: 'hybrid',
							grounded: false,
							grounding_coverage: 0
						}
					}
				],
				bytes: 512,
				depth: 2,
				partial: true,
				degraded: true,
				embedding_fallback: true,
				failed_categories: ['emails'],
				timed_out_categories: ['documents'],
				explanation: {
					reranker_applied: false,
					embedding_fallback: true,
					cache_hit: false,
					latency_ms: 48,
					scope: {
						categories: ['agent', 'emails', 'obsidian', 'documents', 'code'],
						include_inactive: false
					}
				}
			}), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}
		if (args.query === 'abstain-case') {
			return new Response(JSON.stringify({
				id: 'imp-abstain',
				results: [],
				bytes: 0,
				depth: 2,
				...(args.explain === true ? {
					explanation: {
						reranker_applied: true,
						cache_hit: false,
						latency_ms: 94,
						dropped: { inactive: 2, below_min_score: 1 },
						focus: {
							candidates: 3,
							selected: 0,
							depth: 2,
							depth_cap: 3,
							budget_bytes: 1200,
							used_bytes: 0,
							semantic: true,
							rating_adjusted: false,
							dropped: { depth_cap: 0, lexical_mismatch: 0, byte_budget: 2, session_dedup: 1 }
						}
					}
				} : {})
			}), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}
		if (args.explain === true) {
			return new Response(JSON.stringify({
				id: 'imp-explain',
				results: [
					{
						category: 'code',
						id: 'tok1',
						summary: 'auth/tokens.ts: Rotate refresh tokens on each exchange and revoke expired chains',
						provenance: 'repo: acme/api:src/auth/tokens.ts',
						recorded_at: '2026-11-18',
						explanation: {
							matched_via: 'hybrid',
							vector_score: 0.842,
							text_score: 0.61,
							recency_multiplier: 0.96,
							hybrid_score: 0.781,
							cross_encoder_score: 0.914,
							ranked_by: 'cross_encoder'
						}
					},
					{
						category: 'obsidian',
						id: 'note2',
						summary: 'Auth runbook: Verify callback state and rotate OAuth secrets quarterly',
						provenance: 'file: notes/auth-runbook.md',
						recorded_at: '2026-10-29',
						explanation: {
							matched_via: 'lexical',
							vector_score: 0.412,
							text_score: 0.64,
							recency_multiplier: 0.82,
							hybrid_score: 0.64,
							cross_encoder_score: null,
							ranked_by: 'hybrid'
						}
					}
				],
				bytes: 740,
				depth: 2,
				explanation: {
					reranker_applied: true,
					cache_hit: false,
					latency_ms: 118,
					focus: {
						candidates: 7,
						selected: 2,
						depth: 2,
						depth_cap: 3,
						budget_bytes: 1200,
						used_bytes: 740,
						semantic: true,
						rating_adjusted: false,
						dropped: { depth_cap: 3, lexical_mismatch: 0, byte_budget: 2, session_dedup: 0 }
					}
				}
			}), {
				status: 200,
				headers: { 'content-type': 'application/json' }
			});
		}
		// Default (explain omitted) — assert explain key was not sent at all
		if (hasExplain) {
			return new Response(JSON.stringify({ error: 'unexpected explain flag' }), { status: 400 });
		}
		return new Response(JSON.stringify({
			id: 'imp-default',
			results: [
				{
					category: 'code',
					id: 'tok1',
					summary: 'auth/tokens.ts: Rotate refresh tokens on each exchange',
					provenance: 'repo: acme/api:src/auth/tokens.ts',
					recorded_at: '2026-11-18'
				}
			],
			bytes: 280,
			depth: 2
		}), {
			status: 200,
			headers: { 'content-type': 'application/json' }
		});
	}
	if (url === 'http://personal-hub:3122/tools/radar') {
		return new Response(JSON.stringify({ subscriptions: [] }), {
			status: 200,
			headers: { 'content-type': 'application/json' }
		});
	}
	return origFetch(input, init);
};
`;

const fetchStubImport = `data:text/javascript,${encodeURIComponent(fetchStubSource)}`;

test('Personal Hub Ask renders provenance by default, forwards opt-in explain, and surfaces abstention drop hints', async (t) => {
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

	// 1. Default Ask search (explain unchecked) omits explain, renders provenance + recorded_at, and hides diagnostics
	const defaultRes = await fetch(`${baseUrl}/personal?view=Ask`, {
		method: 'POST',
		headers: {
			authorization: authHeader,
			origin: baseUrl,
			accept: 'text/html',
			'content-type': 'application/x-www-form-urlencoded'
		},
		body: new URLSearchParams({ intent: 'ask', query: 'oauth token rotation' })
	});
	assert.equal(defaultRes.status, 200, Buffer.concat(stderrChunks).toString());
	const defaultHtml = await defaultRes.text();
	assert.match(defaultHtml, /code · 2026-11-18/, 'default Ask card shows category and recorded_at');
	assert.match(defaultHtml, /repo: acme\/api:src\/auth\/tokens\.ts/, 'default Ask card shows provenance');
	assert.doesNotMatch(defaultHtml, /data-testid="ask-diagnostics"/, 'default Ask hides diagnostics bar');
	assert.doesNotMatch(defaultHtml, /Score breakdown/, 'default Ask hides score breakdown');
	assert.match(defaultHtml, /name="explain" value="true"/, 'Ask form renders Explain ranking checkbox');

	const ratingFieldsetMatch = defaultHtml.match(
		/<form\b[^>]*method="POST"[^>]*>[\s\S]*?<input[^>]*name="intent"[^>]*value="rate"[^>]*>[\s\S]*?<fieldset\b[^>]*>([\s\S]*?)<\/fieldset>[\s\S]*?<\/form>/
	);
	assert.ok(ratingFieldsetMatch, 'Ask rating form wraps rating buttons in a <fieldset>');
	assert.match(
		ratingFieldsetMatch[1],
		/<legend\b[^>]*>Rate this answer<\/legend>/,
		'Ask rating <fieldset> renders <legend>Rate this answer</legend>'
	);
	for (const [value, label] of [
		['helpful', 'helpful'],
		['saved_repeat', 'Saved me repeating myself'],
		['missed', 'missed'],
		['irrelevant', 'irrelevant'],
		['stale', 'stale']
	]) {
		assert.match(
			ratingFieldsetMatch[1],
			new RegExp(`<button\\b[^>]*name="rating"[^>]*value="${value}"[^>]*>${label}</button>`),
			`Ask rating <fieldset> encloses "${value}" button`
		);
	}

	// 2. Opt-in Ask search (explain=true) forwards explain: true, preserves checkbox, renders diagnostics + score breakdown
	const explainRes = await fetch(`${baseUrl}/personal?view=Ask`, {
		method: 'POST',
		headers: {
			authorization: authHeader,
			origin: baseUrl,
			accept: 'text/html',
			'content-type': 'application/x-www-form-urlencoded'
		},
		body: new URLSearchParams({ intent: 'ask', query: 'oauth token rotation', explain: 'true' })
	});
	assert.equal(explainRes.status, 200, Buffer.concat(stderrChunks).toString());
	const explainHtml = await explainRes.text();
	assert.match(explainHtml, /id="ask-explain"[^>]*checked/, 'Explain ranking checkbox remains checked after submit');
	assert.match(explainHtml, /data-testid="ask-diagnostics"/, 'diagnostics bar renders when explain is returned');
	assert.match(
		explainHtml,
		/Reranked · Cache miss · 118 ms · Selected 2 of 7 · 740 \/ 1200 bytes · depth cap 3/,
		'diagnostics summary combines recall and focus diagnostics'
	);
	assert.match(explainHtml, /3 depth cap/, 'renders depth cap focus drop badge');
	assert.match(explainHtml, /2 byte budget/, 'renders byte budget focus drop badge');
	assert.match(explainHtml, /HYBRID/, 'renders HYBRID match badge');
	assert.match(explainHtml, /rerank 0\.914/, 'renders rerank score label');
	assert.match(explainHtml, /LEXICAL/, 'renders LEXICAL match badge');
	assert.match(explainHtml, /score 0\.640/, 'renders hybrid score label');
	assert.match(explainHtml, /Score breakdown/, 'renders expandable Score breakdown disclosure');
	assert.match(
		explainHtml,
		/<summary\b[^>]*\baria-label="Score breakdown: auth\/tokens\.ts: Rotate refresh tokens on each exchange and revoke expired chains"[^>]*>[\s\S]*?Score breakdown\s*<\/summary>/,
		'first Ask result Score breakdown summary renders contextual aria-label from itemLabel'
	);
	assert.match(
		explainHtml,
		/<summary\b[^>]*\baria-label="Score breakdown: Auth runbook: Verify callback state and rotate OAuth secrets quarterly"[^>]*>[\s\S]*?Score breakdown\s*<\/summary>/,
		'second Ask result Score breakdown summary renders contextual aria-label from itemLabel'
	);
	assert.match(explainHtml, /0\.842/, 'renders vector score inside breakdown');
	assert.match(explainHtml, /0\.914/, 'renders cross-encoder score inside breakdown');
	assert.match(explainHtml, /Ranked by/, 'renders Ranked by label in score breakdown');
	assert.match(explainHtml, /Cross-encoder/, 'renders Cross-encoder stage label in score breakdown');
	assert.match(explainHtml, /Hybrid/, 'renders Hybrid stage label in score breakdown');

	// 2b. Rerank score, all ranked_by stages, and raw negative cross_encoder_score fallback
	const rerankStageRes = await fetch(`${baseUrl}/personal?view=Ask`, {
		method: 'POST',
		headers: {
			authorization: authHeader,
			origin: baseUrl,
			accept: 'text/html',
			'content-type': 'application/x-www-form-urlencoded'
		},
		body: new URLSearchParams({ intent: 'ask', query: 'rerank-stage-case', explain: 'true' })
	});
	assert.equal(rerankStageRes.status, 200, Buffer.concat(stderrChunks).toString());
	const rerankStageHtml = await rerankStageRes.text();
	assert.match(rerankStageHtml, /rerank 0\.838/, 'renders normalized rerank_score on row');
	assert.match(rerankStageHtml, /rerank -1\.750/, 'preserves raw negative cross_encoder_score label on fallback row');
	assert.match(rerankStageHtml, /<dt[^>]*>Rerank<\/dt>\s*<dd[^>]*text-primary-300[^>]*>0\.838<\/dd>/, 'highlights Rerank metric as final reranked score');
	assert.match(rerankStageHtml, /Cross-encoder \+ recency/, 'renders cross_encoder_recency stage label');
	assert.match(rerankStageHtml, /Grounding coverage/, 'renders grounding_coverage stage label');
	assert.match(rerankStageHtml, /lg:grid-cols-\[repeat\(5,minmax\(0,1fr\)\)_auto\]/, 'preserves 6-column desktop grid when more than 5 metrics render');

	// 3. Embedding fallback + multiword grounding surfaces Lexical fallback warning and 6-column Grounding breakdown
	const fallbackRes = await fetch(`${baseUrl}/personal?view=Ask`, {
		method: 'POST',
		headers: {
			authorization: authHeader,
			origin: baseUrl,
			accept: 'text/html',
			'content-type': 'application/x-www-form-urlencoded'
		},
		body: new URLSearchParams({ intent: 'ask', query: 'fallback-grounding-case', explain: 'true' })
	});
	assert.equal(fallbackRes.status, 200, Buffer.concat(stderrChunks).toString());
	const fallbackHtml = await fallbackRes.text();
	assert.match(
		fallbackHtml,
		/Lexical fallback · Cache miss · 48 ms · All categories · Active only/,
		'renders Lexical fallback summary instead of Hybrid only'
	);
	assert.doesNotMatch(fallbackHtml, /Hybrid only/, 'omits Hybrid only when embedding_fallback is true');
	assert.match(
		fallbackHtml,
		/<span[^>]*class="badge preset-tonal-warning"[^>]*>Lexical fallback<\/span>/,
		'renders Lexical fallback warning badge'
	);
	assert.match(
		fallbackHtml,
		/data-testid="ask-degradation"[^>]*>Recall degraded: lexical fallback \(embeddings unavailable\) · failed: Email · timed out: Documents</,
		'renders specific degradation banner with lexical fallback, failed, and timed-out categories'
	);
	assert.doesNotMatch(
		fallbackHtml,
		/Some sources did not respond\./,
		'replaces generic unresponsive sources copy with specific degradation reasons'
	);
	assert.match(fallbackHtml, /Grounding/, 'renders Grounding label in score breakdown');
	assert.match(fallbackHtml, /Grounded \(67%\)/, 'renders grounded status and percentage');
	assert.match(fallbackHtml, /Ungrounded \(0%\)/, 'renders ungrounded status and percentage');
	assert.match(fallbackHtml, /lg:grid-cols-\[repeat\(5,minmax\(0,1fr\)\)_auto\]/, 'uses 6-column desktop grid when Grounding metric is present');

	// 4. Zero-hit abstention with explain=true lists active recall and focus drop gates in empty state
	const abstainRes = await fetch(`${baseUrl}/personal?view=Ask`, {
		method: 'POST',
		headers: {
			authorization: authHeader,
			origin: baseUrl,
			accept: 'text/html',
			'content-type': 'application/x-www-form-urlencoded'
		},
		body: new URLSearchParams({ intent: 'ask', query: 'abstain-case', explain: 'true' })
	});
	assert.equal(abstainRes.status, 200, Buffer.concat(stderrChunks).toString());
	const abstainHtml = await abstainRes.text();
	assert.match(abstainHtml, /No matching excerpts\. Try different terms\./, 'renders Ask empty state message');
	assert.match(
		abstainHtml,
		/data-testid="ask-drop-hint"[^>]*>Filtered candidates: 2 inactive dropped · 1 below min score · 2 byte budget · 1 session dedup\.<\/p>/,
		'lists active recall and focus drop gates in Ask empty state'
	);

	// 4. Research view does not render Explain ranking checkbox
	const researchRes = await fetch(`${baseUrl}/personal?view=Research`, {
		headers: { authorization: authHeader }
	});
	assert.equal(researchRes.status, 200);
	const researchHtml = await researchRes.text();
	assert.doesNotMatch(researchHtml, /Explain ranking/, 'Research view form remains unchanged');
});
