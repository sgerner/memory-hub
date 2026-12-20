export type ChronicleSourceRef = {
	category?: string | null;
	id?: string | null;
};

export type ChronicleEvidence = {
	source?: ChronicleSourceRef | null;
	text?: string | null;
	references?: ChronicleSourceRef[] | null;
};

export type ChronicleVersion = {
	id?: string;
	assertion_id?: string;
	fact_id?: string;
	fact_key?: string;
	subject?: string;
	subject_type?: string | null;
	predicate?: string;
	title?: string;
	kind?: string;
	value?: unknown;
	text?: string | null;
	valid_from?: string | null;
	valid_to?: string | null;
	recorded_at?: string | null;
	recorded_by?: string | null;
	supersedes?: string | null;
	superseded_by?: string | null;
	current?: boolean;
	is_current?: boolean;
	conflict?: boolean;
	evidence?: ChronicleEvidence | null;
	source?: ChronicleSourceRef | null;
	people?: string[];
	projects?: string[];
};

export type TimelineFilters = {
	person: string;
	project: string;
	query: string;
	category: string;
	as_of: string;
	known_at: string;
};

export type ChronicleState = {
	items: ChronicleVersion[];
	mode: 'history' | 'asof';
	asOf: string | null;
	knownAt: string | null;
	error: boolean;
};

export type ChronicleLinkRef = {
	id: string;
	href: string | null;
};

export type ChronicleSourceLink = {
	category: string;
	id: string;
	href: string;
	label: string;
};

export type ChronicleDisplayItem = {
	id: string;
	anchorId: string | null;
	subject: string;
	predicate: string;
	valueText: string;
	heading: string;
	isCurrent: boolean;
	statusLabel: 'Current' | 'Superseded';
	conflict: boolean;
	validityLabel: string;
	recordedAt: string | null;
	recordedBy: string | null;
	recordedLabel: string | null;
	supersedes: ChronicleLinkRef | null;
	supersededBy: ChronicleLinkRef | null;
	evidenceText: string | null;
	sourceLinks: ChronicleSourceLink[];
};

const READER_CATEGORY_RE = /^(agent|emails|documents|obsidian|code)$/;
const SAFE_ID_RE = /^[a-zA-Z0-9_-]+$/;
const DATE_ONLY_RE = /^\d{4}-\d{2}-\d{2}$/;

export function normalizeKnownAtCutoff(value?: string | null): string | null {
	if (typeof value !== 'string') return null;
	const trimmed = value.trim();
	if (!trimmed) return null;
	return DATE_ONLY_RE.test(trimmed) ? `${trimmed}T23:59:59Z` : trimmed;
}

export function memorySourceHref(category?: string | null, id?: string | null): string | null {
	if (!category || !id) return null;
	if (!READER_CATEGORY_RE.test(category) || !SAFE_ID_RE.test(id)) return null;
	return `/memories/${category}/${id}`;
}

export function formatChronicleDate(value?: string | null): string | null {
	if (typeof value !== 'string') return null;
	const trimmed = value.trim();
	if (!trimmed) return null;
	if (/^\d{4}-\d{2}-\d{2}/.test(trimmed)) return trimmed.slice(0, 10);
	return trimmed;
}

export function formatChronicleValue(value: unknown, fallbackText?: string | null): string {
	if (typeof value === 'string') return value.trim();
	if (typeof value === 'number' || typeof value === 'boolean') return String(value);
	if (value !== null && value !== undefined) {
		try {
			return JSON.stringify(value);
		} catch {
			return String(value);
		}
	}
	return typeof fallbackText === 'string' ? fallbackText.trim() : '';
}

export function formatValidityWindow(validFrom?: string | null, validTo?: string | null): string {
	const start = formatChronicleDate(validFrom);
	const end = formatChronicleDate(validTo);
	if (start && end) return `Valid ${start} to ${end}`;
	if (start) return `Valid ${start} to present`;
	if (end) return `Valid until ${end}`;
	return 'Validity window unavailable';
}

export function formatRecordedLabel(
	recordedAt?: string | null,
	recordedBy?: string | null
): string | null {
	const date = formatChronicleDate(recordedAt);
	const actor = typeof recordedBy === 'string' ? recordedBy.trim() : '';
	if (date && actor) return `Recorded ${date} by ${actor}`;
	if (date) return `Recorded ${date}`;
	if (actor) return `Recorded by ${actor}`;
	return null;
}

function collectSourceLinks(item: ChronicleVersion): ChronicleSourceLink[] {
	const rawRefs: ChronicleSourceRef[] = [];
	if (Array.isArray(item.evidence?.references)) {
		rawRefs.push(...item.evidence.references);
	}
	if (item.evidence?.source) {
		rawRefs.push(item.evidence.source);
	}
	if (item.source) {
		rawRefs.push(item.source);
	}
	const seen = new Set<string>();
	const links: ChronicleSourceLink[] = [];
	for (const ref of rawRefs) {
		const category = typeof ref?.category === 'string' ? ref.category.trim() : '';
		const id = typeof ref?.id === 'string' ? ref.id.trim() : '';
		const href = memorySourceHref(category, id);
		if (!href) continue;
		const key = `${category}:${id}`;
		if (seen.has(key)) continue;
		seen.add(key);
		links.push({
			category,
			id,
			href,
			label: `${category}:${id}`
		});
	}
	return links;
}

function safeAnchorId(id: string): string | null {
	return SAFE_ID_RE.test(id) ? `chronicle-${id}` : null;
}

function compareDesc(a?: string | null, b?: string | null): number {
	const left = typeof a === 'string' ? a : '';
	const right = typeof b === 'string' ? b : '';
	if (left === right) return 0;
	return right.localeCompare(left);
}

export function normalizeChronicleItems(rawItems?: ChronicleVersion[] | null): ChronicleDisplayItem[] {
	if (!Array.isArray(rawItems) || rawItems.length === 0) return [];

	const sorted = [...rawItems].sort((a, b) => {
		const validDiff = compareDesc(a.valid_from, b.valid_from);
		if (validDiff !== 0) return validDiff;
		const recordedDiff = compareDesc(a.recorded_at, b.recorded_at);
		if (recordedDiff !== 0) return recordedDiff;
		const aCurrent = a.current ?? a.is_current ?? !a.superseded_by;
		const bCurrent = b.current ?? b.is_current ?? !b.superseded_by;
		if (aCurrent !== bCurrent) return aCurrent ? -1 : 1;
		return 0;
	});

	const presentIds = new Set<string>();
	for (const item of sorted) {
		const id = (item.assertion_id || item.id || '').trim();
		if (id) presentIds.add(id);
	}

	return sorted.map((item, index) => {
		const id = (item.assertion_id || item.id || `version-${index + 1}`).trim();
		const subject = (item.subject || '').trim();
		const predicate = (item.predicate || item.title || '').trim();
		const valueText = formatChronicleValue(item.value, item.text);
		const left = [subject, predicate].filter(Boolean).join(' · ');
		const heading = left && valueText ? `${left} — ${valueText}` : left || valueText || id;
		const isCurrent =
			typeof item.current === 'boolean'
				? item.current
				: typeof item.is_current === 'boolean'
					? item.is_current
					: !item.superseded_by;

		const rawSupersedes = typeof item.supersedes === 'string' ? item.supersedes.trim() : '';
		const rawSupersededBy = typeof item.superseded_by === 'string' ? item.superseded_by.trim() : '';

		const supersedes: ChronicleLinkRef | null = rawSupersedes
			? {
					id: rawSupersedes,
					href:
						presentIds.has(rawSupersedes) && safeAnchorId(rawSupersedes)
							? `#${safeAnchorId(rawSupersedes)}`
							: null
				}
			: null;

		const supersededBy: ChronicleLinkRef | null = rawSupersededBy
			? {
					id: rawSupersededBy,
					href:
						presentIds.has(rawSupersededBy) && safeAnchorId(rawSupersededBy)
							? `#${safeAnchorId(rawSupersededBy)}`
							: null
				}
			: null;

		const rawEvidenceText = typeof item.evidence?.text === 'string' ? item.evidence.text.trim() : '';
		const rawFallbackText = typeof item.text === 'string' ? item.text.trim() : '';
		const evidenceText =
			rawEvidenceText || (rawFallbackText && rawFallbackText !== valueText ? rawFallbackText : null);

		const recordedAt =
			typeof item.recorded_at === 'string' && item.recorded_at.trim()
				? item.recorded_at.trim()
				: null;
		const recordedBy =
			typeof item.recorded_by === 'string' && item.recorded_by.trim()
				? item.recorded_by.trim()
				: null;
		const recordedLabel = formatRecordedLabel(recordedAt, recordedBy);

		return {
			id,
			anchorId: safeAnchorId(id),
			subject,
			predicate,
			valueText,
			heading,
			isCurrent,
			statusLabel: isCurrent ? 'Current' : 'Superseded',
			conflict: Boolean(item.conflict),
			validityLabel: formatValidityWindow(item.valid_from, item.valid_to),
			recordedAt,
			recordedBy,
			recordedLabel,
			supersedes,
			supersededBy,
			evidenceText,
			sourceLinks: collectSourceLinks(item)
		};
	});
}

export function buildTimelineHref(
	filters: Partial<TimelineFilters>,
	omitKey?: keyof TimelineFilters
): string {
	const params = new URLSearchParams();
	params.set('view', 'Timeline');
	const keys: (keyof TimelineFilters)[] = [
		'person',
		'project',
		'query',
		'category',
		'as_of',
		'known_at'
	];
	for (const key of keys) {
		if (key === omitKey) continue;
		const value = filters[key]?.trim();
		if (value) params.set(key, value);
	}
	return `/personal?${params.toString()}`;
}

export function formatChronicleSubtitle(
	count: number,
	filters: Partial<TimelineFilters>,
	asOf?: string | null,
	knownAt?: string | null
): string {
	const noun = count === 1 ? 'fact version' : 'fact versions';
	const scopeParts = [filters.person?.trim(), filters.project?.trim()].filter(Boolean);
	const scopeText = scopeParts.length > 0 ? ` for ${scopeParts.join(' · ')}` : '';
	const asOfText = asOf ? ` as of ${asOf}` : '';
	const knownAtText = knownAt ? `${asOf ? ' · ' : ' '}known as of ${knownAt}` : '';
	return `${count} ${noun}${scopeText}${asOfText}${knownAtText}`;
}

export function formatChronicleEmptyMessage(
	asOf?: string | null,
	knownAt?: string | null
): string {
	if (asOf && knownAt) return `No Chronicle facts valid as of ${asOf} and known as of ${knownAt}.`;
	if (asOf) return `No Chronicle facts valid as of ${asOf}.`;
	if (knownAt) return `No Chronicle facts known as of ${knownAt}.`;
	return 'No Chronicle facts found.';
}
