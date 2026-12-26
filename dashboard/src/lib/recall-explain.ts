export type HitExplanation = {
	matched_via?: string;
	vector_score?: number | null;
	text_score?: number | null;
	recency_multiplier?: number | null;
	hybrid_score?: number | null;
	cross_encoder_score?: number | null;
	rerank_score?: number | null;
	ranked_by?: string;
	grounded?: boolean | null;
	grounding_coverage?: number | null;
	exact_name_pinned?: boolean | null;
};

export type RecallScope = {
	profile?: string | null;
	categories?: string[] | null;
	project?: string | null;
	include_inactive?: boolean;
	compact?: boolean;
	limit?: number | null;
	candidate_limit?: number | null;
	metadata?: Record<string, unknown> | null;
	filters?: Record<string, unknown> | null;
	recency_decay?: unknown;
	min_score?: number | null;
	effective_min_score?: number | null;
	fallback_score_ceiling?: number | null;
};

export type RecallDroppedCounts = {
	ungrounded?: number;
	category_excluded?: number;
	inactive?: number;
	project_mismatch?: number;
	below_min_score?: number;
	duplicate_summary?: number;
	limit_trimmed?: number;
};

export type FocusDroppedCounts = {
	depth_cap?: number;
	lexical_mismatch?: number;
	byte_budget?: number;
	session_dedup?: number;
};

export type FocusExplanation = {
	candidates?: number | null;
	selected?: number | null;
	depth?: number | null;
	depth_cap?: number | null;
	budget_bytes?: number | null;
	used_bytes?: number | null;
	semantic?: boolean;
	rating_adjusted?: boolean;
	dropped?: FocusDroppedCounts | null;
};

export type RecallExplanation = {
	reranker_applied?: boolean;
	embedding_fallback?: boolean;
	grounding_coverage_ranked?: boolean;
	grounding_partitioned?: boolean;
	lexical_timed_out?: boolean;
	budget_timed_out?: boolean;
	cache_hit?: boolean;
	latency_ms?: number | null;
	scope?: RecallScope | null;
	dropped?: RecallDroppedCounts | null;
	focus?: FocusExplanation | null;
};

export type RecallDegradationInput = {
	partial?: boolean | null;
	degraded?: boolean | null;
	embedding_fallback?: boolean | null;
	failed_categories?: ReadonlyArray<unknown> | null;
	timed_out_categories?: ReadonlyArray<unknown> | null;
};

export type RecallMemory = {
	category: string;
	id: string;
	document?: string;
	metadata?: Record<string, unknown>;
	distance?: number | null;
	score?: number | null;
	cross_encoder_score?: number | null;
	lexical_rank?: number | null;
	explanation?: HitExplanation | null;
};

export type DropDiagnostic = {
	key: keyof RecallDroppedCounts;
	count: number;
	label: string;
	tone: 'warning' | 'neutral';
};

export type FocusDropDiagnostic = {
	key: keyof FocusDroppedCounts;
	count: number;
	label: string;
	tone: 'warning' | 'neutral';
};

export type FocusDiagnosticsSummary = {
	summary: string;
	drops?: FocusDropDiagnostic[];
};

export type DiagnosticsSummary = {
	summary: string;
	warnings: string[];
	scope?: string;
	drops?: DropDiagnostic[];
};

const CATEGORY_LABELS: Record<string, string> = {
	agent: 'Agent',
	emails: 'Email',
	obsidian: 'Obsidian',
	documents: 'Documents',
	code: 'Code'
};

const RANKED_BY_LABELS: Record<string, string> = {
	cross_encoder_recency: 'Cross-encoder + recency',
	cross_encoder: 'Cross-encoder',
	grounding_coverage: 'Grounding coverage',
	hybrid: 'Hybrid'
};

const ALL_CATEGORY_KEYS = Object.keys(CATEGORY_LABELS);

const DROP_SPECS: ReadonlyArray<{
	key: keyof RecallDroppedCounts;
	tone: 'warning' | 'neutral';
	format: (count: number) => string;
}> = [
	{ key: 'ungrounded', tone: 'warning', format: (n) => `${n} ungrounded dropped` },
	{ key: 'inactive', tone: 'warning', format: (n) => `${n} inactive dropped` },
	{ key: 'below_min_score', tone: 'neutral', format: (n) => `${n} below min score` },
	{ key: 'limit_trimmed', tone: 'neutral', format: (n) => `${n} limit trimmed` },
	{ key: 'category_excluded', tone: 'neutral', format: (n) => `${n} category excluded` },
	{ key: 'project_mismatch', tone: 'neutral', format: (n) => `${n} project mismatch` },
	{
		key: 'duplicate_summary',
		tone: 'neutral',
		format: (n) => (n === 1 ? '1 duplicate summary' : `${n} duplicate summaries`)
	}
];

const FOCUS_DROP_SPECS: ReadonlyArray<{
	key: keyof FocusDroppedCounts;
	tone: 'warning' | 'neutral';
	format: (count: number) => string;
}> = [
	{ key: 'depth_cap', tone: 'neutral', format: (n) => `${n} depth cap` },
	{ key: 'lexical_mismatch', tone: 'neutral', format: (n) => `${n} lexical mismatch` },
	{ key: 'byte_budget', tone: 'neutral', format: (n) => `${n} byte budget` },
	{ key: 'session_dedup', tone: 'neutral', format: (n) => `${n} session dedup` }
];

export type RowScoreSummary = {
	badge: string | null;
	badgeTone: 'hybrid' | 'neutral';
	label: string;
	barWidth: number | null;
	barTone: 'primary' | 'muted';
};

export type BreakdownMetric = {
	label: string;
	value: string;
	highlight: boolean;
	tone?: 'warning';
};

function isFiniteNumber(value: unknown): value is number {
	return typeof value === 'number' && Number.isFinite(value);
}

function isPositiveFiniteNumber(value: unknown): value is number {
	return isFiniteNumber(value) && value > 0;
}

function formatScoreThreshold(value: number): string {
	return String(Number(value.toFixed(3)));
}

function clampBarWidth(ratio: number): number {
	return Math.max(0, Math.min(100, ratio * 100));
}

function formatRankedBy(value: unknown): string | null {
	if (typeof value !== 'string') return null;
	const trimmed = value.trim();
	if (!trimmed) return null;
	return RANKED_BY_LABELS[trimmed.toLowerCase()] ?? trimmed;
}

function normalizeMatchSource(value: unknown, hasVectorDistance: boolean): string {
	if (typeof value === 'string') {
		const normalized = value.trim().toLowerCase();
		if (normalized === 'hybrid' || normalized === 'lexical' || normalized === 'vector') {
			return normalized;
		}
	}
	return hasVectorDistance ? 'vector' : 'lexical';
}

function cleanCategoryKeys(rawCategories: ReadonlyArray<unknown> | null | undefined): string[] {
	if (!Array.isArray(rawCategories)) return [];
	const seen = new Set<string>();
	const unique: string[] = [];
	for (const raw of rawCategories) {
		if (typeof raw !== 'string') continue;
		const trimmed = raw.trim();
		if (!trimmed || seen.has(trimmed)) continue;
		seen.add(trimmed);
		unique.push(trimmed);
	}
	return unique;
}

function formatCategoryLabels(keys: string[]): string {
	return keys.map((cat) => CATEGORY_LABELS[cat] ?? cat).join(', ');
}

/** One line naming why a recall was degraded, or null when it was healthy. */
export function formatRecallDegradation(
	input: RecallDegradationInput | null | undefined
): string | null {
	if (!input) return null;

	const failed = cleanCategoryKeys(input.failed_categories);
	const timedOut = cleanCategoryKeys(input.timed_out_categories);
	const reasons: string[] = [];
	if (input.embedding_fallback) reasons.push('lexical fallback (embeddings unavailable)');
	if (failed.length) reasons.push(`failed: ${formatCategoryLabels(failed)}`);
	if (timedOut.length) reasons.push(`timed out: ${formatCategoryLabels(timedOut)}`);

	if (!reasons.length && !input.partial && !input.degraded) return null;
	return reasons.length ? `Recall degraded: ${reasons.join(' · ')}` : 'Results may be incomplete';
}

function formatScope(scope: RecallScope | null | undefined): string | undefined {
	if (!scope || typeof scope !== 'object') return undefined;

	const parts: string[] = [];

	if (Array.isArray(scope.categories)) {
		const unique = cleanCategoryKeys(scope.categories);
		if (unique.length > 0) {
			const seen = new Set(unique);
			const hasAllKnown =
				unique.length === ALL_CATEGORY_KEYS.length &&
				ALL_CATEGORY_KEYS.every((key) => seen.has(key));
			if (hasAllKnown) {
				parts.push('All categories');
			} else {
				parts.push(formatCategoryLabels(unique));
			}
		}
	}

	if (typeof scope.include_inactive === 'boolean') {
		parts.push(scope.include_inactive ? 'Including inactive' : 'Active only');
	}

	if (typeof scope.project === 'string' && scope.project.trim()) {
		parts.push(`Project ${scope.project.trim()}`);
	}

	const minScore = isPositiveFiniteNumber(scope.min_score)
		? formatScoreThreshold(scope.min_score)
		: null;
	const effectiveMinScore = isPositiveFiniteNumber(scope.effective_min_score)
		? formatScoreThreshold(scope.effective_min_score)
		: null;
	if (minScore !== null) {
		if (effectiveMinScore !== null && effectiveMinScore !== minScore) {
			parts.push(`Min score ${minScore} (effective ${effectiveMinScore})`);
		} else {
			parts.push(`Min score ${minScore}`);
		}
	} else if (effectiveMinScore !== null) {
		parts.push(`Effective min score ${effectiveMinScore}`);
	}

	return parts.length > 0 ? parts.join(' · ') : undefined;
}

function formatDrops(dropped: RecallDroppedCounts | null | undefined): DropDiagnostic[] | undefined {
	if (!dropped || typeof dropped !== 'object') return undefined;

	const items: DropDiagnostic[] = [];
	for (const spec of DROP_SPECS) {
		const raw = dropped[spec.key];
		if (!isFiniteNumber(raw)) continue;
		const count = Math.trunc(raw);
		if (count <= 0) continue;
		items.push({
			key: spec.key,
			count,
			label: spec.format(count),
			tone: spec.tone
		});
	}

	return items.length > 0 ? items : undefined;
}

export function formatRecallDiagnostics(
	explanation: RecallExplanation | null | undefined
): DiagnosticsSummary | null {
	if (!explanation || typeof explanation !== 'object') return null;

	const parts: string[] = [];
	if (typeof explanation.reranker_applied === 'boolean') {
		parts.push(
			explanation.reranker_applied
				? explanation.grounding_partitioned
					? 'Reranked (grounded first)'
					: 'Reranked'
				: explanation.embedding_fallback
					? 'Lexical fallback'
					: explanation.grounding_coverage_ranked
						? 'Coverage + hybrid'
						: 'Hybrid only'
		);
	}
	if (typeof explanation.cache_hit === 'boolean') {
		parts.push(explanation.cache_hit ? 'Cache hit' : 'Cache miss');
	}

	if (isFiniteNumber(explanation.latency_ms)) {
		const latency =
			explanation.latency_ms > 0 && explanation.latency_ms < 1
				? explanation.latency_ms.toFixed(1)
				: String(Math.round(explanation.latency_ms));
		parts.push(`${latency} ms`);
	}

	const warnings: string[] = [];
	if (explanation.embedding_fallback) warnings.push('Lexical fallback');
	if (explanation.lexical_timed_out) warnings.push('Lexical timeout');
	if (explanation.budget_timed_out) warnings.push('Budget timeout');

	const scope = formatScope(explanation.scope);
	const drops = formatDrops(explanation.dropped);

	if (parts.length === 0 && warnings.length === 0 && !scope && !drops) {
		return null;
	}

	const result: DiagnosticsSummary = {
		summary: parts.join(' · '),
		warnings
	};
	if (scope) result.scope = scope;
	if (drops) result.drops = drops;

	return result;
}

function formatFocusDrops(
	dropped: FocusDroppedCounts | null | undefined
): FocusDropDiagnostic[] | undefined {
	if (!dropped || typeof dropped !== 'object') return undefined;

	const items: FocusDropDiagnostic[] = [];
	for (const spec of FOCUS_DROP_SPECS) {
		const raw = dropped[spec.key];
		if (!isFiniteNumber(raw)) continue;
		const count = Math.trunc(raw);
		if (count <= 0) continue;
		items.push({
			key: spec.key,
			count,
			label: spec.format(count),
			tone: spec.tone
		});
	}

	return items.length > 0 ? items : undefined;
}

export function formatFocusDiagnostics(
	focus: FocusExplanation | null | undefined
): FocusDiagnosticsSummary | null {
	if (!focus || typeof focus !== 'object') return null;

	const parts: string[] = [];
	if (isFiniteNumber(focus.selected) && isFiniteNumber(focus.candidates)) {
		parts.push(`Selected ${Math.trunc(focus.selected)} of ${Math.trunc(focus.candidates)}`);
	} else if (isFiniteNumber(focus.selected)) {
		parts.push(`Selected ${Math.trunc(focus.selected)}`);
	}

	if (isFiniteNumber(focus.used_bytes) && isFiniteNumber(focus.budget_bytes)) {
		parts.push(`${Math.trunc(focus.used_bytes)} / ${Math.trunc(focus.budget_bytes)} bytes`);
	} else if (isFiniteNumber(focus.used_bytes)) {
		parts.push(`${Math.trunc(focus.used_bytes)} bytes`);
	} else if (isFiniteNumber(focus.budget_bytes)) {
		parts.push(`budget ${Math.trunc(focus.budget_bytes)} bytes`);
	}

	if (isFiniteNumber(focus.depth_cap)) {
		parts.push(`depth cap ${Math.trunc(focus.depth_cap)}`);
	}

	if (focus.rating_adjusted === true) {
		parts.push('rating adjusted');
	}

	const drops = formatFocusDrops(focus.dropped);

	if (parts.length === 0 && !drops) {
		return null;
	}

	const result: FocusDiagnosticsSummary = {
		summary: parts.join(' · ')
	};
	if (drops) result.drops = drops;

	return result;
}

export function getInactiveDropHintCount(
	explanation: RecallExplanation | null | undefined,
	includeInactive = false
): number {
	if (!explanation || typeof explanation !== 'object') return 0;
	const effectiveIncludeInactive =
		typeof explanation.scope?.include_inactive === 'boolean'
			? explanation.scope.include_inactive
			: includeInactive;
	if (effectiveIncludeInactive) return 0;
	const raw = explanation.dropped?.inactive;
	if (!isFiniteNumber(raw)) return 0;
	const count = Math.trunc(raw);
	return count > 0 ? count : 0;
}

export function resolveRowScore(memory: RecallMemory): RowScoreSummary {
	const hasDistance = isFiniteNumber(memory.distance);
	const explanation =
		memory.explanation && typeof memory.explanation === 'object' ? memory.explanation : null;

	if (explanation) {
		const matchedVia = normalizeMatchSource(explanation.matched_via, hasDistance);
		const badge = matchedVia.toUpperCase();
		const badgeTone = matchedVia === 'hybrid' ? 'hybrid' : 'neutral';
		const barTone = matchedVia === 'lexical' ? 'muted' : 'primary';
		const pinnedSuffix = explanation.exact_name_pinned === true ? ' · pinned' : '';

		const hasRerankScore = isFiniteNumber(explanation.rerank_score);
		const rerank = hasRerankScore ? explanation.rerank_score : explanation.cross_encoder_score;
		if (isFiniteNumber(rerank)) {
			return {
				badge,
				badgeTone,
				label: `rerank ${rerank.toFixed(3)}${pinnedSuffix}`,
				barWidth: hasRerankScore ? clampBarWidth(rerank) : null,
				barTone
			};
		}
		if (isFiniteNumber(explanation.hybrid_score)) {
			return {
				badge,
				badgeTone,
				label: `score ${explanation.hybrid_score.toFixed(3)}${pinnedSuffix}`,
				barWidth: clampBarWidth(explanation.hybrid_score),
				barTone
			};
		}
		if (hasDistance) {
			const sim = 1 - (memory.distance as number);
			return {
				badge,
				badgeTone,
				label: `sim ${sim.toFixed(3)}${pinnedSuffix}`,
				barWidth: clampBarWidth(sim),
				barTone
			};
		}
		return {
			badge,
			badgeTone,
			label: `${matchedVia} match${pinnedSuffix}`,
			barWidth: null,
			barTone: 'muted'
		};
	}

	if (hasDistance) {
		const sim = 1 - (memory.distance as number);
		return {
			badge: null,
			badgeTone: 'neutral',
			label: `sim ${sim.toFixed(3)}`,
			barWidth: clampBarWidth(sim),
			barTone: 'primary'
		};
	}

	// Without an explanation the matched-via source is unknown, and raw
	// score/lexical_rank fields have no safe display scale. Keep the
	// pre-explain UI: distance-less hits show no score at all.
	return {
		badge: null,
		badgeTone: 'neutral',
		label: '',
		barWidth: null,
		barTone: 'muted'
	};
}

export function formatScoreBreakdown(explanation: HitExplanation): BreakdownMetric[] {
	const hasRerankScore = isFiniteNumber(explanation.rerank_score);
	const metrics: BreakdownMetric[] = [
		{
			label: 'Vector',
			value: isFiniteNumber(explanation.vector_score) ? explanation.vector_score.toFixed(3) : '—',
			highlight: false
		},
		{
			label: 'Lexical',
			value: isFiniteNumber(explanation.text_score) ? explanation.text_score.toFixed(3) : '—',
			highlight: false
		},
		{
			label: 'Recency',
			value: isFiniteNumber(explanation.recency_multiplier)
				? explanation.recency_multiplier.toFixed(2)
				: '—',
			highlight: false
		},
		{
			label: 'Hybrid',
			value: isFiniteNumber(explanation.hybrid_score) ? explanation.hybrid_score.toFixed(3) : '—',
			highlight: false
		},
		{
			label: 'Cross-encoder',
			value: isFiniteNumber(explanation.cross_encoder_score)
				? explanation.cross_encoder_score.toFixed(3)
				: '—',
			highlight: !hasRerankScore && isFiniteNumber(explanation.cross_encoder_score)
		}
	];

	if (hasRerankScore) {
		metrics.push({
			label: 'Rerank',
			value: (explanation.rerank_score as number).toFixed(3),
			highlight: true
		});
	}

	const rankedByLabel = formatRankedBy(explanation.ranked_by);
	if (rankedByLabel !== null) {
		metrics.push({
			label: 'Ranked by',
			value: rankedByLabel,
			highlight: false
		});
	}

	const hasGrounded = typeof explanation.grounded === 'boolean';
	const hasCoverage = isFiniteNumber(explanation.grounding_coverage);
	if (hasGrounded || hasCoverage) {
		const coveragePct = hasCoverage
			? `${Math.round(Math.max(0, Math.min(1, explanation.grounding_coverage as number)) * 100)}%`
			: null;
		let value: string;
		if (hasGrounded && coveragePct !== null) {
			value = `${explanation.grounded ? 'Grounded' : 'Ungrounded'} (${coveragePct})`;
		} else if (hasGrounded) {
			value = explanation.grounded ? 'Grounded' : 'Ungrounded';
		} else {
			value = coveragePct as string;
		}
		const groundingMetric: BreakdownMetric = {
			label: 'Grounding',
			value,
			highlight: explanation.grounded === true
		};
		if (explanation.grounded === false) {
			groundingMetric.tone = 'warning';
		}
		metrics.push(groundingMetric);
	}

	if (explanation.exact_name_pinned === true) {
		metrics.push({
			label: 'Pinning',
			value: 'Exact name',
			highlight: true
		});
	}

	return metrics;
}
