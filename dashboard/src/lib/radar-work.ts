/**
 * Helpers for the Radar-to-tracked-work flow in the personal dashboard.
 *
 * The backend creates the work item when a Radar candidate is accepted
 * (commitment kind becomes a commitment, anything else becomes a task).
 * These helpers only present that existing behaviour: they build the
 * pre-accept draft preview, summarise the accept result, and label due
 * dates on tracked work. Nothing here creates work on its own.
 */

const MAX_EVIDENCE_POINTERS = 20;
const DATE_PREFIX = /^\d{4}-\d{2}-\d{2}/;

export type TrackedWorkSummary = {
	id: string | null;
	title: string;
	kind: string;
	kindLabel: string;
	status: string;
};

export type RadarDraftWork = {
	kind: string;
	kindLabel: string;
	title: string;
	statusLabel: string;
	evidencePointers: string[];
};

type RadarItemLike = {
	kind?: unknown;
	title?: unknown;
	evidence?: unknown;
};

/** Mirror the backend accept mapping: commitments stay commitments, others become tasks. */
export function trackedWorkKind(radarKind: unknown): 'commitment' | 'task' {
	return radarKind === 'commitment' ? 'commitment' : 'task';
}

export function trackedWorkKindLabel(kind: string): string {
	if (kind === 'commitment') return 'Commitment';
	if (kind === 'task') return 'Task';
	return kind;
}

function evidencePointers(evidence: unknown): string[] {
	if (!Array.isArray(evidence)) return [];
	const pointers: string[] = [];
	for (const entry of evidence) {
		if (!entry || typeof entry !== 'object') continue;
		const { category, id } = entry as { category?: unknown; id?: unknown };
		if (typeof category !== 'string' || !category.trim()) continue;
		if (typeof id !== 'string' && typeof id !== 'number') continue;
		pointers.push(`${category.trim()}:${String(id).trim()}`);
		if (pointers.length >= MAX_EVIDENCE_POINTERS) break;
	}
	return pointers;
}

/** Preview of the tracked work an accept would create. Creates nothing itself. */
export function draftTrackedWork(item: RadarItemLike): RadarDraftWork {
	const kind = trackedWorkKind(item.kind);
	const title = typeof item.title === 'string' && item.title.trim() ? item.title : 'Untitled';
	return {
		kind,
		kindLabel: trackedWorkKindLabel(kind),
		title,
		statusLabel: 'Open',
		evidencePointers: evidencePointers(item.evidence)
	};
}

/** Defensive summary of the backend accept result; null when it cannot be confirmed. */
export function summarizeTrackedWork(acceptResult: unknown): TrackedWorkSummary | null {
	if (!acceptResult || typeof acceptResult !== 'object') return null;
	const result = acceptResult as Record<string, unknown>;
	if (typeof result.title !== 'string' || !result.title.trim()) return null;
	const kind = typeof result.kind === 'string' && result.kind.trim() ? result.kind : 'task';
	return {
		id: typeof result.id === 'string' && result.id.trim() ? result.id : null,
		title: result.title,
		kind,
		kindLabel: trackedWorkKindLabel(kind),
		status: typeof result.status === 'string' && result.status.trim() ? result.status : 'open'
	};
}

/** Short due-date label for tracked work, or null when no valid date is shown. */
export function dueDateLabel(dueDate: unknown, today: string): string | null {
	if (typeof dueDate !== 'string') return null;
	const match = DATE_PREFIX.exec(dueDate.trim());
	if (!match || !DATE_PREFIX.test(today)) return null;
	const date = match[0];
	if (date < today) return 'Overdue';
	if (date === today) return 'Due today';
	return `Due ${date}`;
}
