export type RecallScoreInput = {
	distance?: number | null;
	score?: number | null;
	lexical_rank?: number | null;
	cross_encoder_score?: number | null;
};

export type RecallScoreDisplay = {
	primaryLabel: string | null;
	vectorSimilarity: number | null;
	vectorLabel: string | null;
	barWidthPercent: number | null;
	isLexicalOnly: boolean;
};

const isFiniteNumber = (value: unknown): value is number =>
	typeof value === 'number' && Number.isFinite(value);

export function computeVectorSimilarity(distance: number | null | undefined): number | null {
	if (!isFiniteNumber(distance)) return null;
	return Math.max(0, Math.min(1, 1 - distance / 1.5));
}

export function formatRecallScore(memory: RecallScoreInput): RecallScoreDisplay {
	let primaryLabel: string | null = null;
	if (isFiniteNumber(memory.cross_encoder_score)) {
		primaryLabel = `rerank ${memory.cross_encoder_score.toFixed(2)}`;
	} else if (isFiniteNumber(memory.score)) {
		primaryLabel = `score ${memory.score.toFixed(3)}`;
	}

	const vectorSimilarity = computeVectorSimilarity(memory.distance);
	if (vectorSimilarity !== null) {
		return {
			primaryLabel,
			vectorSimilarity,
			vectorLabel: `vec ${vectorSimilarity.toFixed(3)}`,
			barWidthPercent: Number((vectorSimilarity * 100).toFixed(1)),
			isLexicalOnly: false
		};
	}

	const isLexicalOnly = isFiniteNumber(memory.lexical_rank) && memory.lexical_rank > 0;
	return {
		primaryLabel,
		vectorSimilarity: null,
		vectorLabel: null,
		barWidthPercent: null,
		isLexicalOnly
	};
}
