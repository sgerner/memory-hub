export type HitExplanation = {
	matched_via?: string;
	vector_score?: number | null;
	text_score?: number | null;
	recency_multiplier?: number | null;
	hybrid_score?: number | null;
	cross_encoder_score?: number | null;
	ranked_by?: string;
};

export type RecallExplanation = {
	reranker_applied?: boolean;
	lexical_timed_out?: boolean;
	budget_timed_out?: boolean;
	cache_hit?: boolean;
	latency_ms?: number | null;
};

export type RecallMemory = {
	category: string;
	id: string;
	document: string;
	metadata?: Record<string, unknown>;
	distance?: number | null;
	score?: number | null;
	cross_encoder_score?: number | null;
	lexical_rank?: number | null;
	explanation?: HitExplanation | null;
};

export type DiagnosticsSummary = {
	summary: string;
	warnings: string[];
};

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
};

function isFiniteNumber(value: unknown): value is number {
	return typeof value === 'number' && Number.isFinite(value);
}

function clampBarWidth(ratio: number): number {
	return Math.max(8, Math.min(100, ratio * 100));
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

export function formatRecallDiagnostics(
	explanation: RecallExplanation | null | undefined
): DiagnosticsSummary | null {
	if (!explanation || typeof explanation !== 'object') return null;

	const parts: string[] = [
		explanation.reranker_applied ? 'Reranked' : 'Hybrid only',
		explanation.cache_hit ? 'Cache hit' : 'Cache miss'
	];

	if (isFiniteNumber(explanation.latency_ms)) {
		const latency =
			explanation.latency_ms > 0 && explanation.latency_ms < 1
				? explanation.latency_ms.toFixed(1)
				: String(Math.round(explanation.latency_ms));
		parts.push(`${latency} ms`);
	}

	const warnings: string[] = [];
	if (explanation.lexical_timed_out) warnings.push('Lexical timeout');
	if (explanation.budget_timed_out) warnings.push('Budget timeout');

	return {
		summary: parts.join(' · '),
		warnings
	};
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

		if (isFiniteNumber(explanation.cross_encoder_score)) {
			return {
				badge,
				badgeTone,
				label: `rerank ${explanation.cross_encoder_score.toFixed(3)}`,
				barWidth: clampBarWidth(explanation.cross_encoder_score),
				barTone
			};
		}
		if (isFiniteNumber(explanation.hybrid_score)) {
			return {
				badge,
				badgeTone,
				label: `score ${explanation.hybrid_score.toFixed(3)}`,
				barWidth: clampBarWidth(explanation.hybrid_score),
				barTone
			};
		}
		if (hasDistance) {
			const sim = 1 - (memory.distance as number);
			return {
				badge,
				badgeTone,
				label: `sim ${sim.toFixed(3)}`,
				barWidth: clampBarWidth(sim),
				barTone
			};
		}
		return {
			badge,
			badgeTone,
			label: `${matchedVia} match`,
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

	if (isFiniteNumber(memory.cross_encoder_score)) {
		return {
			badge: 'LEXICAL',
			badgeTone: 'neutral',
			label: `rerank ${memory.cross_encoder_score.toFixed(3)}`,
			barWidth: clampBarWidth(memory.cross_encoder_score),
			barTone: 'muted'
		};
	}
	if (isFiniteNumber(memory.score)) {
		return {
			badge: 'LEXICAL',
			badgeTone: 'neutral',
			label: `score ${memory.score.toFixed(3)}`,
			barWidth: clampBarWidth(memory.score),
			barTone: 'muted'
		};
	}
	if (isFiniteNumber(memory.lexical_rank)) {
		return {
			badge: 'LEXICAL',
			badgeTone: 'neutral',
			label: `lexical ${memory.lexical_rank.toFixed(3)}`,
			barWidth: clampBarWidth(memory.lexical_rank),
			barTone: 'muted'
		};
	}
	return {
		badge: 'LEXICAL',
		badgeTone: 'neutral',
		label: 'lexical match',
		barWidth: null,
		barTone: 'muted'
	};
}

export function formatScoreBreakdown(explanation: HitExplanation): BreakdownMetric[] {
	return [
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
			highlight: isFiniteNumber(explanation.cross_encoder_score)
		}
	];
}
