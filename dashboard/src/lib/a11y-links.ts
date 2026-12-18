export const DEFAULT_MAX_CONTEXT_LENGTH = 80;

export type ContextCandidate = string | null | undefined;
export type ContextInput = ContextCandidate | ReadonlyArray<ContextCandidate>;

export type ContextualActionLabelOptions = {
	maxLength?: number;
};

/**
 * Strips newlines, collapses whitespace runs to single spaces, trims edges,
 * and truncates cleanly with an ellipsis when exceeding `maxLength`.
 */
export function normalizeContextText(
	value: ContextCandidate,
	maxLength = DEFAULT_MAX_CONTEXT_LENGTH
): string {
	if (typeof value !== 'string') return '';
	const normalized = value.replace(/\s+/g, ' ').trim();
	if (!normalized || maxLength <= 0) return '';
	if (normalized.length <= maxLength) return normalized;
	if (maxLength === 1) return '…';

	const limit = maxLength - 1;
	const slice = normalized.slice(0, limit);
	if (normalized[limit] === ' ') {
		return `${slice.trimEnd()}…`;
	}

	const lastSpace = slice.lastIndexOf(' ');
	const cut = lastSpace >= Math.floor(limit / 2) ? slice.slice(0, lastSpace) : slice;
	return `${cut.trimEnd()}…`;
}

/**
 * Builds a contextual `aria-label` in `<Action>: <context>` format.
 * Starts with the visible action text to satisfy WCAG 2.2 SC 2.5.3 (Label in Name)
 * and returns `undefined` when no non-empty context is available so the element
 * falls back to its visible label without a trailing colon.
 */
export function contextualActionLabel(
	action: string,
	context?: ContextInput,
	options?: ContextualActionLabelOptions
): string | undefined {
	const normalizedAction = action.replace(/\s+/g, ' ').trim();
	if (!normalizedAction) return undefined;

	const maxLength = options?.maxLength ?? DEFAULT_MAX_CONTEXT_LENGTH;
	const candidates = Array.isArray(context) ? context : [context];

	for (const candidate of candidates) {
		const normalizedContext = normalizeContextText(candidate, maxLength);
		if (normalizedContext) {
			return `${normalizedAction}: ${normalizedContext}`;
		}
	}

	return undefined;
}
