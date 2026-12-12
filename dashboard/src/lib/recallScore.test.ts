import assert from 'node:assert/strict';
import test from 'node:test';

import { computeVectorSimilarity, formatRecallScore } from './recallScore.ts';

test('lexical-only reranked row omits vector bar and shows lexical badge', () => {
	const result = formatRecallScore({
		distance: null,
		score: 0.28,
		lexical_rank: 0.72,
		cross_encoder_score: 8.95
	});

	assert.equal(result.primaryLabel, 'rerank 8.95');
	assert.equal(result.vectorSimilarity, null);
	assert.equal(result.vectorLabel, null);
	assert.equal(result.barWidthPercent, null);
	assert.equal(result.isLexicalOnly, true);
});

test('vector reranked row computes similarity with 1 - distance / 1.5', () => {
	const result = formatRecallScore({
		distance: 0.42,
		score: 0.72,
		lexical_rank: 0,
		cross_encoder_score: 4.12
	});

	assert.equal(result.primaryLabel, 'rerank 4.12');
	assert.ok(result.vectorSimilarity !== null);
	assert.ok(Math.abs(result.vectorSimilarity - 0.72) < 1e-9);
	assert.equal(result.vectorLabel, 'vec 0.720');
	assert.equal(result.barWidthPercent, 72);
	assert.equal(result.isLexicalOnly, false);
});

test('vector reranked row supports negative and zero cross_encoder_score', () => {
	const negative = formatRecallScore({
		distance: 0.62,
		score: 0.587,
		cross_encoder_score: -1.4
	});
	assert.equal(negative.primaryLabel, 'rerank -1.40');
	assert.equal(negative.vectorLabel, 'vec 0.587');
	assert.equal(negative.barWidthPercent, 58.7);
	assert.equal(negative.isLexicalOnly, false);

	const zero = formatRecallScore({
		distance: 0,
		score: 1,
		cross_encoder_score: 0
	});
	assert.equal(zero.primaryLabel, 'rerank 0.00');
	assert.equal(zero.vectorLabel, 'vec 1.000');
	assert.equal(zero.barWidthPercent, 100);
});

test('reranker-disabled rows fall back cleanly to hybrid score', () => {
	const vectorRow = formatRecallScore({
		distance: 0.3,
		score: 0.812,
		lexical_rank: 0
	});
	assert.equal(vectorRow.primaryLabel, 'score 0.812');
	assert.equal(vectorRow.vectorLabel, 'vec 0.800');
	assert.equal(vectorRow.barWidthPercent, 80);
	assert.equal(vectorRow.isLexicalOnly, false);

	const lexicalRow = formatRecallScore({
		distance: null,
		score: 0.28,
		lexical_rank: 0.45
	});
	assert.equal(lexicalRow.primaryLabel, 'score 0.280');
	assert.equal(lexicalRow.vectorLabel, null);
	assert.equal(lexicalRow.barWidthPercent, null);
	assert.equal(lexicalRow.isLexicalOnly, true);
});

test('computeVectorSimilarity clamps values to [0, 1] and rejects non-finite inputs', () => {
	assert.equal(computeVectorSimilarity(0), 1);
	assert.equal(computeVectorSimilarity(-0.2), 1);
	assert.equal(computeVectorSimilarity(1.5), 0);
	assert.equal(computeVectorSimilarity(2.5), 0);
	assert.equal(computeVectorSimilarity(null), null);
	assert.equal(computeVectorSimilarity(undefined), null);
	assert.equal(computeVectorSimilarity(Number.NaN), null);
});
