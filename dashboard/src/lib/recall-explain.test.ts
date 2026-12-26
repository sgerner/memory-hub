import assert from 'node:assert/strict';
import test from 'node:test';
import {
	formatFocusDiagnostics,
	formatRecallDegradation,
	formatRecallDiagnostics,
	formatScoreBreakdown,
	getInactiveDropHintCount,
	resolveRowScore
} from './recall-explain.ts';

test('formatRecallDiagnostics formats reranked, cache miss, latency, and timeout warnings', () => {
	const diag = formatRecallDiagnostics({
		reranker_applied: true,
		lexical_timed_out: true,
		budget_timed_out: false,
		cache_hit: false,
		latency_ms: 142.4
	});
	assert.deepEqual(diag, {
		summary: 'Reranked · Cache miss · 142 ms',
		warnings: ['Lexical timeout']
	});
});

test('formatRecallDiagnostics formats un-reranked cache hit with budget timeout', () => {
	const diag = formatRecallDiagnostics({
		reranker_applied: false,
		lexical_timed_out: false,
		budget_timed_out: true,
		cache_hit: true,
		latency_ms: 0.4
	});
	assert.deepEqual(diag, {
		summary: 'Hybrid only · Cache hit · 0.4 ms',
		warnings: ['Budget timeout']
	});
	assert.equal(formatRecallDiagnostics(null), null);
});

test('resolveRowScore preserves existing compact similarity display when explain is omitted', () => {
	const score = resolveRowScore({
		category: 'agent',
		id: 'mem-1',
		document: 'Prefer Authentik forward auth.',
		distance: 0.158
	});
	assert.equal(score.badge, null);
	assert.equal(score.label, 'sim 0.842');
	assert.equal(score.barTone, 'primary');
	assert.equal(Math.round(score.barWidth ?? 0), 84);
});

test('resolveRowScore shows no score for distance-less hits when explain is omitted', () => {
	const withScore = resolveRowScore({
		category: 'code',
		id: 'mem-2',
		document: 'Traefik forwardAuth middleware',
		distance: null,
		score: 0.64,
		cross_encoder_score: 0.91,
		lexical_rank: 3.5
	});
	assert.equal(withScore.badge, null);
	assert.equal(withScore.label, '');
	assert.equal(withScore.barWidth, null);

	const withoutScore = resolveRowScore({
		category: 'code',
		id: 'mem-3',
		document: 'Keyword-only match',
		distance: null
	});
	assert.equal(withoutScore.badge, null);
	assert.equal(withoutScore.label, '');
	assert.equal(withoutScore.barWidth, null);
});

test('resolveRowScore handles hybrid reranked, lexical un-reranked, and vector reranked explanations', () => {
	const hybridReranked = resolveRowScore({
		category: 'agent',
		id: 'mem-h',
		document: 'Hybrid hit',
		distance: 0.158,
		explanation: {
			matched_via: 'hybrid',
			vector_score: 0.842,
			text_score: 0.61,
			recency_multiplier: 0.96,
			hybrid_score: 0.781,
			cross_encoder_score: 0.914,
			ranked_by: 'cross_encoder'
		}
	});
	assert.equal(hybridReranked.badge, 'HYBRID');
	assert.equal(hybridReranked.badgeTone, 'hybrid');
	assert.equal(hybridReranked.label, 'rerank 0.914');
	assert.equal(hybridReranked.barTone, 'primary');

	const lexicalOnly = resolveRowScore({
		category: 'code',
		id: 'mem-l',
		document: 'Lexical hit',
		distance: null,
		explanation: {
			matched_via: 'lexical',
			vector_score: 0,
			text_score: 0.64,
			recency_multiplier: 1,
			hybrid_score: 0.64,
			cross_encoder_score: null,
			ranked_by: 'hybrid'
		}
	});
	assert.equal(lexicalOnly.badge, 'LEXICAL');
	assert.equal(lexicalOnly.badgeTone, 'neutral');
	assert.equal(lexicalOnly.label, 'score 0.640');
	assert.equal(lexicalOnly.barTone, 'muted');

	const vectorReranked = resolveRowScore({
		category: 'documents',
		id: 'mem-v',
		document: 'Vector hit',
		distance: 0.25,
		explanation: {
			matched_via: 'vector',
			vector_score: 0.75,
			text_score: 0,
			recency_multiplier: 1,
			hybrid_score: 0.75,
			cross_encoder_score: 0.728,
			ranked_by: 'cross_encoder'
		}
	});
	assert.equal(vectorReranked.badge, 'VECTOR');
	assert.equal(vectorReranked.badgeTone, 'neutral');
	assert.equal(vectorReranked.label, 'rerank 0.728');
	assert.equal(vectorReranked.barTone, 'primary');
});

test('formatScoreBreakdown renders numeric zeros and em-dash for null cross-encoder score', () => {
	const reranked = formatScoreBreakdown({
		matched_via: 'hybrid',
		vector_score: 0.842,
		text_score: 0.61,
		recency_multiplier: 0.96,
		hybrid_score: 0.781,
		cross_encoder_score: 0.914
	});
	assert.deepEqual(reranked, [
		{ label: 'Vector', value: '0.842', highlight: false },
		{ label: 'Lexical', value: '0.610', highlight: false },
		{ label: 'Recency', value: '0.96', highlight: false },
		{ label: 'Hybrid', value: '0.781', highlight: false },
		{ label: 'Cross-encoder', value: '0.914', highlight: true }
	]);

	const lexical = formatScoreBreakdown({
		matched_via: 'lexical',
		vector_score: 0,
		text_score: 0.64,
		recency_multiplier: 1,
		hybrid_score: 0.64,
		cross_encoder_score: null
	});
	assert.deepEqual(lexical, [
		{ label: 'Vector', value: '0.000', highlight: false },
		{ label: 'Lexical', value: '0.640', highlight: false },
		{ label: 'Recency', value: '1.00', highlight: false },
		{ label: 'Hybrid', value: '0.640', highlight: false },
		{ label: 'Cross-encoder', value: '—', highlight: false }
	]);
});

test('display the final recency-adjusted score when the raw logit is negative', () => {
	const score = resolveRowScore({
		category: 'agent', id: 'm1', document: '', metadata: {},
		explanation: { cross_encoder_score: -2, rerank_score: 0.08 }
	});
	assert.equal(score.label, 'rerank 0.080');
	assert.equal(score.barWidth, 8);
});

test('resolveRowScore omits barWidth on raw negative or positive cross_encoder_score fallbacks without rerank_score', () => {
	const negativeLogit = resolveRowScore({
		category: 'agent',
		id: 'neg-1',
		document: 'Negative logit fallback',
		distance: 0.2,
		explanation: {
			matched_via: 'hybrid',
			cross_encoder_score: -2.45,
			ranked_by: 'cross_encoder'
		}
	});
	assert.equal(negativeLogit.badge, 'HYBRID');
	assert.equal(negativeLogit.label, 'rerank -2.450');
	assert.equal(negativeLogit.barWidth, null);
	assert.equal(negativeLogit.barTone, 'primary');

	const positiveLogit = resolveRowScore({
		category: 'code',
		id: 'pos-1',
		document: 'Positive logit fallback',
		distance: null,
		explanation: {
			matched_via: 'lexical',
			cross_encoder_score: 3.7,
			rerank_score: null,
			ranked_by: 'cross_encoder'
		}
	});
	assert.equal(positiveLogit.badge, 'LEXICAL');
	assert.equal(positiveLogit.label, 'rerank 3.700');
	assert.equal(positiveLogit.barWidth, null);
	assert.equal(positiveLogit.barTone, 'muted');

	const nonFiniteRerank = resolveRowScore({
		category: 'agent',
		id: 'nan-1',
		document: 'Non-finite rerank fallback',
		explanation: {
			matched_via: 'vector',
			cross_encoder_score: 0.914,
			rerank_score: Number.NaN
		}
	});
	assert.equal(nonFiniteRerank.label, 'rerank 0.914');
	assert.equal(nonFiniteRerank.barWidth, null);

	const zeroRerank = resolveRowScore({
		category: 'agent',
		id: 'zero-1',
		document: 'Zero normalized rerank score',
		explanation: {
			matched_via: 'hybrid',
			cross_encoder_score: -5,
			rerank_score: 0
		}
	});
	assert.equal(zeroRerank.label, 'rerank 0.000');
	assert.equal(zeroRerank.barWidth, 0);
});

test('formatScoreBreakdown appends Rerank and Ranked by metrics and keeps legacy payloads at 5 metrics', () => {
	const rerankedRecency = formatScoreBreakdown({
		matched_via: 'hybrid',
		vector_score: 0.842,
		text_score: 0.61,
		recency_multiplier: 0.92,
		hybrid_score: 0.781,
		cross_encoder_score: 2.15,
		rerank_score: 0.824,
		ranked_by: 'cross_encoder_recency'
	});
	assert.deepEqual(rerankedRecency, [
		{ label: 'Vector', value: '0.842', highlight: false },
		{ label: 'Lexical', value: '0.610', highlight: false },
		{ label: 'Recency', value: '0.92', highlight: false },
		{ label: 'Hybrid', value: '0.781', highlight: false },
		{ label: 'Cross-encoder', value: '2.150', highlight: false },
		{ label: 'Rerank', value: '0.824', highlight: true },
		{ label: 'Ranked by', value: 'Cross-encoder + recency', highlight: false }
	]);

	for (const [rankedBy, expected] of [
		['cross_encoder_recency', 'Cross-encoder + recency'],
		['cross_encoder', 'Cross-encoder'],
		['grounding_coverage', 'Grounding coverage'],
		['hybrid', 'Hybrid'],
		['  custom_ranker  ', 'custom_ranker']
	] as const) {
		const metrics = formatScoreBreakdown({
			vector_score: 0.5,
			ranked_by: rankedBy
		});
		assert.deepEqual(metrics.at(-1), {
			label: 'Ranked by',
			value: expected,
			highlight: false
		});
	}

	const blankAndNull = formatScoreBreakdown({
		vector_score: 0.5,
		cross_encoder_score: -1.25,
		rerank_score: null,
		ranked_by: '   '
	});
	assert.equal(blankAndNull.length, 5);
	assert.deepEqual(blankAndNull[4], {
		label: 'Cross-encoder',
		value: '-1.250',
		highlight: true
	});
});

test('formatRecallDiagnostics formats scope and non-zero drop badges while omitting zero-count buckets', () => {
	const diag = formatRecallDiagnostics({
		reranker_applied: true,
		lexical_timed_out: false,
		budget_timed_out: false,
		cache_hit: false,
		latency_ms: 118,
		scope: {
			profile: 'default',
			categories: ['agent', 'emails', 'obsidian', 'documents', 'code'],
			project: null,
			include_inactive: false,
			compact: false,
			limit: 12,
			candidate_limit: 48
		},
		dropped: {
			category_excluded: 1,
			inactive: 3,
			project_mismatch: 0,
			duplicate_summary: 0,
			limit_trimmed: 2
		}
	});
	assert.deepEqual(diag, {
		summary: 'Reranked · Cache miss · 118 ms',
		warnings: [],
		scope: 'All categories · Active only',
		drops: [
			{ key: 'inactive', count: 3, label: '3 inactive dropped', tone: 'warning' },
			{ key: 'limit_trimmed', count: 2, label: '2 limit trimmed', tone: 'neutral' },
			{ key: 'category_excluded', count: 1, label: '1 category excluded', tone: 'neutral' }
		]
	});
});

test('formatRecallDiagnostics formats single/multiple categories, including inactive, project, and all drop types', () => {
	const singleCategory = formatRecallDiagnostics({
		reranker_applied: false,
		cache_hit: true,
		latency_ms: 42,
		scope: {
			categories: ['agent'],
			include_inactive: false
		},
		dropped: {
			category_excluded: 0,
			inactive: 0,
			project_mismatch: 4,
			duplicate_summary: 1,
			limit_trimmed: 0
		}
	});
	assert.deepEqual(singleCategory, {
		summary: 'Hybrid only · Cache hit · 42 ms',
		warnings: [],
		scope: 'Agent · Active only',
		drops: [
			{ key: 'project_mismatch', count: 4, label: '4 project mismatch', tone: 'neutral' },
			{ key: 'duplicate_summary', count: 1, label: '1 duplicate summary', tone: 'neutral' }
		]
	});

	const multiCategory = formatRecallDiagnostics({
		reranker_applied: true,
		cache_hit: false,
		latency_ms: 88,
		scope: {
			categories: ['agent', 'code'],
			include_inactive: true,
			project: 'memory-hub'
		},
		dropped: {
			category_excluded: 0,
			inactive: 0,
			project_mismatch: 0,
			duplicate_summary: 2,
			limit_trimmed: 0
		}
	});
	assert.deepEqual(multiCategory, {
		summary: 'Reranked · Cache miss · 88 ms',
		warnings: [],
		scope: 'Agent, Code · Including inactive · Project memory-hub',
		drops: [
			{ key: 'duplicate_summary', count: 2, label: '2 duplicate summaries', tone: 'neutral' }
		]
	});
});

test('formatRecallDiagnostics omits drops when all buckets are zero and handles scope-only payloads', () => {
	const zeroDrops = formatRecallDiagnostics({
		reranker_applied: true,
		cache_hit: true,
		latency_ms: 15,
		scope: {
			categories: ['code'],
			include_inactive: true
		},
		dropped: {
			category_excluded: 0,
			inactive: 0,
			project_mismatch: 0,
			duplicate_summary: 0,
			limit_trimmed: 0
		}
	});
	assert.deepEqual(zeroDrops, {
		summary: 'Reranked · Cache hit · 15 ms',
		warnings: [],
		scope: 'Code · Including inactive'
	});

	const scopeOnly = formatRecallDiagnostics({
		scope: {
			categories: ['agent', 'emails', 'obsidian', 'documents', 'code'],
			include_inactive: false
		},
		dropped: {
			inactive: 2
		}
	});
	assert.deepEqual(scopeOnly, {
		summary: '',
		warnings: [],
		scope: 'All categories · Active only',
		drops: [{ key: 'inactive', count: 2, label: '2 inactive dropped', tone: 'warning' }]
	});

	assert.equal(formatRecallDiagnostics({}), null);
});

test('formatRecallDiagnostics includes below_min_score when present and stays compatible when omitted', () => {
	const withBelowMinScore = formatRecallDiagnostics({
		reranker_applied: true,
		cache_hit: false,
		latency_ms: 64,
		scope: {
			categories: ['agent'],
			include_inactive: false,
			min_score: 0.6
		},
		dropped: {
			category_excluded: 0,
			inactive: 1,
			project_mismatch: 0,
			below_min_score: 3,
			duplicate_summary: 0,
			limit_trimmed: 2
		}
	});
	assert.deepEqual(withBelowMinScore, {
		summary: 'Reranked · Cache miss · 64 ms',
		warnings: [],
		scope: 'Agent · Active only · Min score 0.6',
		drops: [
			{ key: 'inactive', count: 1, label: '1 inactive dropped', tone: 'warning' },
			{ key: 'below_min_score', count: 3, label: '3 below min score', tone: 'neutral' },
			{ key: 'limit_trimmed', count: 2, label: '2 limit trimmed', tone: 'neutral' }
		]
	});

	const zeroBelowMinScore = formatRecallDiagnostics({
		reranker_applied: true,
		cache_hit: true,
		latency_ms: 12,
		scope: {
			categories: ['agent'],
			include_inactive: false,
			min_score: 0.6
		},
		dropped: {
			category_excluded: 0,
			inactive: 0,
			project_mismatch: 0,
			below_min_score: 0,
			duplicate_summary: 0,
			limit_trimmed: 0
		}
	});
	assert.deepEqual(zeroBelowMinScore, {
		summary: 'Reranked · Cache hit · 12 ms',
		warnings: [],
		scope: 'Agent · Active only · Min score 0.6'
	});

	const legacyWithoutBelowMinScore = formatRecallDiagnostics({
		reranker_applied: false,
		cache_hit: false,
		latency_ms: 25,
		scope: {
			categories: ['code'],
			include_inactive: false
		},
		dropped: {
			category_excluded: 0,
			inactive: 0,
			project_mismatch: 0,
			duplicate_summary: 0,
			limit_trimmed: 1
		}
	});
	assert.deepEqual(legacyWithoutBelowMinScore, {
		summary: 'Hybrid only · Cache miss · 25 ms',
		warnings: [],
		scope: 'Code · Active only',
		drops: [{ key: 'limit_trimmed', count: 1, label: '1 limit trimmed', tone: 'neutral' }]
	});
});

test('getInactiveDropHintCount returns inactive drop count only when include_inactive is false', () => {
	const activeOnly = {
		scope: { include_inactive: false },
		dropped: { inactive: 3 }
	};
	assert.equal(getInactiveDropHintCount(activeOnly, false), 3);
	// Scope explicitly says include_inactive: false even if caller flag differs
	assert.equal(getInactiveDropHintCount(activeOnly, true), 3);

	const includingInactive = {
		scope: { include_inactive: true },
		dropped: { inactive: 3 }
	};
	assert.equal(getInactiveDropHintCount(includingInactive, false), 0);

	// Fallback to caller flag when scope.include_inactive is absent
	assert.equal(getInactiveDropHintCount({ dropped: { inactive: 2 } }, false), 2);
	assert.equal(getInactiveDropHintCount({ dropped: { inactive: 2 } }, true), 0);
	assert.equal(getInactiveDropHintCount({ scope: { include_inactive: false }, dropped: { inactive: 0 } }, false), 0);
	assert.equal(getInactiveDropHintCount(null, false), 0);
});

test('formatFocusDiagnostics formats selected counts, byte budget, depth cap, rating adjustment, and non-zero drops', () => {
	const full = formatFocusDiagnostics({
		candidates: 7,
		selected: 2,
		depth: 2,
		depth_cap: 3,
		budget_bytes: 1200,
		used_bytes: 740,
		semantic: true,
		rating_adjusted: true,
		dropped: {
			depth_cap: 3,
			lexical_mismatch: 0,
			byte_budget: 2,
			session_dedup: 1
		}
	});
	assert.deepEqual(full, {
		summary: 'Selected 2 of 7 · 740 / 1200 bytes · depth cap 3 · rating adjusted',
		drops: [
			{ key: 'depth_cap', count: 3, label: '3 depth cap', tone: 'neutral' },
			{ key: 'byte_budget', count: 2, label: '2 byte budget', tone: 'neutral' },
			{ key: 'session_dedup', count: 1, label: '1 session dedup', tone: 'neutral' }
		]
	});

	const zeroDrops = formatFocusDiagnostics({
		candidates: 2,
		selected: 2,
		depth: 2,
		depth_cap: 3,
		budget_bytes: 1200,
		used_bytes: 410,
		semantic: true,
		rating_adjusted: false,
		dropped: {
			depth_cap: 0,
			lexical_mismatch: 0,
			byte_budget: 0,
			session_dedup: 0
		}
	});
	assert.deepEqual(zeroDrops, {
		summary: 'Selected 2 of 2 · 410 / 1200 bytes · depth cap 3'
	});

	const lexicalOnlyDrop = formatFocusDiagnostics({
		dropped: { lexical_mismatch: 4 }
	});
	assert.deepEqual(lexicalOnlyDrop, {
		summary: '',
		drops: [{ key: 'lexical_mismatch', count: 4, label: '4 lexical mismatch', tone: 'neutral' }]
	});

	assert.equal(formatFocusDiagnostics(null), null);
	assert.equal(formatFocusDiagnostics(undefined), null);
	assert.equal(formatFocusDiagnostics({}), null);
});

test('formatRecallDiagnostics keeps return shape unchanged when explanation.focus is present', () => {
	const diag = formatRecallDiagnostics({
		reranker_applied: true,
		cache_hit: false,
		latency_ms: 118,
		focus: {
			candidates: 7,
			selected: 2,
			depth_cap: 3,
			budget_bytes: 1200,
			used_bytes: 740,
			dropped: { depth_cap: 3, byte_budget: 2 }
		}
	});
	assert.deepEqual(diag, {
		summary: 'Reranked · Cache miss · 118 ms',
		warnings: []
	});
});

test('resolveRowScore accepts compact focus.context hits without document', () => {
	const compactReranked = resolveRowScore({
		category: 'code',
		id: 'tok-1',
		explanation: {
			matched_via: 'hybrid',
			vector_score: 0.842,
			text_score: 0.61,
			recency_multiplier: 0.96,
			hybrid_score: 0.781,
			cross_encoder_score: 0.914,
			ranked_by: 'cross_encoder'
		}
	});
	assert.equal(compactReranked.badge, 'HYBRID');
	assert.equal(compactReranked.badgeTone, 'hybrid');
	assert.equal(compactReranked.label, 'rerank 0.914');

	const compactNoExplanation = resolveRowScore({
		category: 'obsidian',
		id: 'note-1'
	});
	assert.equal(compactNoExplanation.badge, null);
	assert.equal(compactNoExplanation.label, '');
	assert.equal(compactNoExplanation.barWidth, null);
});

test('formatRecallDiagnostics labels un-reranked embedding fallback runs and adds Lexical fallback warning', () => {
	const unrerankedFallback = formatRecallDiagnostics({
		reranker_applied: false,
		embedding_fallback: true,
		cache_hit: false,
		latency_ms: 48,
		scope: {
			categories: ['agent', 'emails', 'obsidian', 'documents', 'code'],
			include_inactive: false
		}
	});
	assert.deepEqual(unrerankedFallback, {
		summary: 'Lexical fallback · Cache miss · 48 ms',
		warnings: ['Lexical fallback'],
		scope: 'All categories · Active only'
	});

	const rerankedFallback = formatRecallDiagnostics({
		reranker_applied: true,
		embedding_fallback: true,
		lexical_timed_out: true,
		cache_hit: false,
		latency_ms: 112
	});
	assert.deepEqual(rerankedFallback, {
		summary: 'Reranked · Cache miss · 112 ms',
		warnings: ['Lexical fallback', 'Lexical timeout']
	});

	const fallbackOnly = formatRecallDiagnostics({
		embedding_fallback: true
	});
	assert.deepEqual(fallbackOnly, {
		summary: '',
		warnings: ['Lexical fallback']
	});

	const explicitFalse = formatRecallDiagnostics({
		reranker_applied: false,
		embedding_fallback: false,
		cache_hit: true,
		latency_ms: 12
	});
	assert.deepEqual(explicitFalse, {
		summary: 'Hybrid only · Cache hit · 12 ms',
		warnings: []
	});
});

test('formatScoreBreakdown appends Grounding metric when grounded or grounding_coverage is present and omits when absent', () => {
	const groundedHit = formatScoreBreakdown({
		matched_via: 'lexical',
		vector_score: 0,
		text_score: 0.64,
		recency_multiplier: 1,
		hybrid_score: 0.64,
		cross_encoder_score: null,
		grounded: true,
		grounding_coverage: 2 / 3
	});
	assert.deepEqual(groundedHit, [
		{ label: 'Vector', value: '0.000', highlight: false },
		{ label: 'Lexical', value: '0.640', highlight: false },
		{ label: 'Recency', value: '1.00', highlight: false },
		{ label: 'Hybrid', value: '0.640', highlight: false },
		{ label: 'Cross-encoder', value: '—', highlight: false },
		{ label: 'Grounding', value: 'Grounded (67%)', highlight: true }
	]);

	const ungroundedHit = formatScoreBreakdown({
		matched_via: 'lexical',
		vector_score: 0,
		text_score: 0.412,
		recency_multiplier: 0.94,
		hybrid_score: 0.387,
		cross_encoder_score: null,
		grounded: false,
		grounding_coverage: 0
	});
	assert.deepEqual(ungroundedHit, [
		{ label: 'Vector', value: '0.000', highlight: false },
		{ label: 'Lexical', value: '0.412', highlight: false },
		{ label: 'Recency', value: '0.94', highlight: false },
		{ label: 'Hybrid', value: '0.387', highlight: false },
		{ label: 'Cross-encoder', value: '—', highlight: false },
		{ label: 'Grounding', value: 'Ungrounded (0%)', highlight: false, tone: 'warning' }
	]);

	const groundedOnly = formatScoreBreakdown({
		vector_score: 0.5,
		grounded: true,
		grounding_coverage: null
	});
	assert.equal(groundedOnly.length, 6);
	assert.deepEqual(groundedOnly[5], { label: 'Grounding', value: 'Grounded', highlight: true });

	const coverageOnly = formatScoreBreakdown({
		vector_score: 0.5,
		grounded: null,
		grounding_coverage: 0.5
	});
	assert.equal(coverageOnly.length, 6);
	assert.deepEqual(coverageOnly[5], { label: 'Grounding', value: '50%', highlight: false });

	const singleWordOmitted = formatScoreBreakdown({
		vector_score: 0.8,
		grounded: null,
		grounding_coverage: null
	});
	assert.equal(singleWordOmitted.length, 5);
});

test('resolveRowScore and formatScoreBreakdown surface exact_name_pinned and keep non-pinned hits unchanged', () => {
	const pinnedLexical = resolveRowScore({
		category: 'code',
		id: 'code-4821',
		document: 'export function formatScoreBreakdown() {}',
		distance: null,
		explanation: {
			matched_via: 'lexical',
			vector_score: 0,
			text_score: 0.412,
			recency_multiplier: 1,
			hybrid_score: 0.412,
			cross_encoder_score: null,
			ranked_by: 'hybrid',
			grounded: true,
			grounding_coverage: 2 / 3,
			exact_name_pinned: true
		}
	});
	assert.equal(pinnedLexical.badge, 'LEXICAL');
	assert.equal(pinnedLexical.label, 'score 0.412 · pinned');
	assert.equal(pinnedLexical.barTone, 'muted');

	const pinnedReranked = resolveRowScore({
		category: 'code',
		id: 'code-2',
		document: 'export function resolveRowScore() {}',
		distance: 0.2,
		explanation: {
			matched_via: 'hybrid',
			hybrid_score: 0.61,
			rerank_score: 0.845,
			exact_name_pinned: true
		}
	});
	assert.equal(pinnedReranked.label, 'rerank 0.845 · pinned');

	const pinnedDistanceOnly = resolveRowScore({
		category: 'code',
		id: 'code-3',
		document: 'distance hit',
		distance: 0.25,
		explanation: {
			matched_via: 'vector',
			exact_name_pinned: true
		}
	});
	assert.equal(pinnedDistanceOnly.label, 'sim 0.750 · pinned');

	const pinnedFallbackMatch = resolveRowScore({
		category: 'code',
		id: 'code-4',
		document: 'fallback hit',
		distance: null,
		explanation: {
			matched_via: 'lexical',
			exact_name_pinned: true
		}
	});
	assert.equal(pinnedFallbackMatch.label, 'lexical match · pinned');

	for (const flag of [false, null, undefined, 'true' as unknown as boolean, 1 as unknown as boolean]) {
		const nonPinned = resolveRowScore({
			category: 'code',
			id: 'code-non-pinned',
			document: 'non-pinned hit',
			distance: null,
			explanation: {
				matched_via: 'lexical',
				hybrid_score: 0.412,
				exact_name_pinned: flag
			}
		});
		assert.equal(nonPinned.label, 'score 0.412');

		const breakdown = formatScoreBreakdown({
			matched_via: 'lexical',
			vector_score: 0,
			text_score: 0.412,
			recency_multiplier: 1,
			hybrid_score: 0.412,
			cross_encoder_score: null,
			exact_name_pinned: flag
		});
		assert.equal(breakdown.length, 5);
		assert.equal(breakdown.some((metric) => metric.label === 'Pinning'), false);
	}

	const pinnedOnlyBreakdown = formatScoreBreakdown({
		matched_via: 'lexical',
		vector_score: 0,
		text_score: 0.412,
		recency_multiplier: 1,
		hybrid_score: 0.412,
		cross_encoder_score: null,
		exact_name_pinned: true
	});
	assert.deepEqual(pinnedOnlyBreakdown, [
		{ label: 'Vector', value: '0.000', highlight: false },
		{ label: 'Lexical', value: '0.412', highlight: false },
		{ label: 'Recency', value: '1.00', highlight: false },
		{ label: 'Hybrid', value: '0.412', highlight: false },
		{ label: 'Cross-encoder', value: '—', highlight: false },
		{ label: 'Pinning', value: 'Exact name', highlight: true }
	]);

	const pinnedAndGroundedBreakdown = formatScoreBreakdown({
		matched_via: 'lexical',
		vector_score: 0,
		text_score: 0.412,
		recency_multiplier: 1,
		hybrid_score: 0.412,
		cross_encoder_score: null,
		grounded: true,
		grounding_coverage: 2 / 3,
		exact_name_pinned: true
	});
	assert.deepEqual(pinnedAndGroundedBreakdown, [
		{ label: 'Vector', value: '0.000', highlight: false },
		{ label: 'Lexical', value: '0.412', highlight: false },
		{ label: 'Recency', value: '1.00', highlight: false },
		{ label: 'Hybrid', value: '0.412', highlight: false },
		{ label: 'Cross-encoder', value: '—', highlight: false },
		{ label: 'Grounding', value: 'Grounded (67%)', highlight: true },
		{ label: 'Pinning', value: 'Exact name', highlight: true }
	]);
});

test('formatRecallDegradation returns null for healthy responses and formats specific degradation reasons', () => {
	assert.equal(formatRecallDegradation(null), null);
	assert.equal(formatRecallDegradation(undefined), null);
	assert.equal(formatRecallDegradation({}), null);
	assert.equal(
		formatRecallDegradation({
			partial: false,
			degraded: false,
			embedding_fallback: false,
			failed_categories: [],
			timed_out_categories: []
		}),
		null
	);
	assert.equal(
		formatRecallDegradation({
			failed_categories: ['', '   ', null],
			timed_out_categories: ['']
		}),
		null
	);

	assert.equal(
		formatRecallDegradation({
			partial: true,
			degraded: true,
			embedding_fallback: true,
			failed_categories: ['emails', '', 'emails', 'custom_feed'],
			timed_out_categories: ['documents', '  ', 'obsidian', 'documents']
		}),
		'Recall degraded: lexical fallback (embeddings unavailable) · failed: Email, custom_feed · timed out: Documents, Obsidian'
	);
	for (const input of [{ degraded: true }, { partial: true }]) {
		assert.equal(formatRecallDegradation(input), 'Results may be incomplete');
	}
});

test('formatRecallDiagnostics formats min_score and effective_min_score in scope and omits zero or non-finite thresholds', () => {
	const fallbackScaled = formatRecallDiagnostics({
		reranker_applied: false,
		embedding_fallback: true,
		cache_hit: false,
		latency_ms: 48,
		scope: {
			categories: ['agent'],
			include_inactive: false,
			min_score: 0.6,
			effective_min_score: 0.39,
			fallback_score_ceiling: 0.65
		},
		dropped: {
			below_min_score: 2
		}
	});
	assert.deepEqual(fallbackScaled, {
		summary: 'Lexical fallback · Cache miss · 48 ms',
		warnings: ['Lexical fallback'],
		scope: 'Agent · Active only · Min score 0.6 (effective 0.39)',
		drops: [{ key: 'below_min_score', count: 2, label: '2 below min score', tone: 'neutral' }]
	});

	const equalThreshold = formatRecallDiagnostics({
		scope: {
			categories: ['agent'],
			include_inactive: false,
			min_score: 0.6,
			effective_min_score: 0.6
		}
	});
	assert.equal(equalThreshold?.scope, 'Agent · Active only · Min score 0.6');

	const effectiveOnly = formatRecallDiagnostics({
		scope: {
			categories: ['agent'],
			include_inactive: false,
			min_score: null,
			effective_min_score: 0.39
		}
	});
	assert.equal(effectiveOnly?.scope, 'Agent · Active only · Effective min score 0.39');

	const omittedOrZero = formatRecallDiagnostics({
		scope: {
			categories: ['agent'],
			include_inactive: false,
			min_score: 0,
			effective_min_score: 0
		}
	});
	assert.equal(omittedOrZero?.scope, 'Agent · Active only');

	const nonFinite = formatRecallDiagnostics({
		scope: {
			categories: ['agent'],
			include_inactive: false,
			min_score: Number.NaN,
			effective_min_score: Number.POSITIVE_INFINITY
		}
	});
	assert.equal(nonFinite?.scope, 'Agent · Active only');
});

test('formatRecallDiagnostics formats Coverage + hybrid, Reranked (grounded first), and ungrounded warning drops', () => {
	const coverageRanked = formatRecallDiagnostics({
		reranker_applied: false,
		grounding_coverage_ranked: true,
		grounding_partitioned: false,
		cache_hit: false,
		latency_ms: 42,
		scope: {
			categories: ['agent', 'emails', 'obsidian', 'documents', 'code'],
			include_inactive: false
		},
		dropped: {
			ungrounded: 1,
			inactive: 0,
			below_min_score: 0
		}
	});
	assert.deepEqual(coverageRanked, {
		summary: 'Coverage + hybrid · Cache miss · 42 ms',
		warnings: [],
		scope: 'All categories · Active only',
		drops: [{ key: 'ungrounded', count: 1, label: '1 ungrounded dropped', tone: 'warning' }]
	});

	const rerankedGroundedFirst = formatRecallDiagnostics({
		reranker_applied: true,
		grounding_coverage_ranked: false,
		grounding_partitioned: true,
		cache_hit: false,
		latency_ms: 85,
		dropped: {
			ungrounded: 0
		}
	});
	assert.deepEqual(rerankedGroundedFirst, {
		summary: 'Reranked (grounded first) · Cache miss · 85 ms',
		warnings: []
	});

	const fallbackTakesPrecedence = formatRecallDiagnostics({
		reranker_applied: false,
		embedding_fallback: true,
		grounding_coverage_ranked: true,
		cache_hit: false,
		latency_ms: 30,
		dropped: {
			ungrounded: 2
		}
	});
	assert.deepEqual(fallbackTakesPrecedence, {
		summary: 'Lexical fallback · Cache miss · 30 ms',
		warnings: ['Lexical fallback'],
		drops: [{ key: 'ungrounded', count: 2, label: '2 ungrounded dropped', tone: 'warning' }]
	});
});

