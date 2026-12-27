import { formatMemoryDate, parseMemoryDate, parseRelatedLinks, type RelatedMemoryLink } from './provenance.ts';
import { MEMORY_CATEGORIES, isValidMemoryCategory } from './categories.ts';

export { parseRelatedLinks, type RelatedMemoryLink };
export { MEMORY_CATEGORIES, isValidMemoryCategory };

export type MemoryCategory = string;

export const MEMORY_KINDS = [
	'fact',
	'preference',
	'decision',
	'procedure',
	'observation',
	'episode'
] as const;
export type MemoryKind = (typeof MEMORY_KINDS)[number];

export const RETENTION_TIERS = ['normal', 'durable', 'ephemeral'] as const;
export type RetentionTier = (typeof RETENTION_TIERS)[number];

export const MAX_SUPERSEDE_CONTENT_CHARS = 500_000;
export const MAX_SUPERSEDE_REASON_CHARS = 500;

export const MEMORY_ID_PATTERN = /^[a-zA-Z0-9_-]{1,128}$/;

export function isValidMemoryKind(kind: string): kind is MemoryKind {
	return (MEMORY_KINDS as readonly string[]).includes(kind);
}

export function isValidRetentionTier(retention: string): retention is RetentionTier {
	return (RETENTION_TIERS as readonly string[]).includes(retention);
}

export function isValidMemoryId(id: string): boolean {
	return MEMORY_ID_PATTERN.test(id);
}

export type ReaderMemory = {
	category: string;
	id: string;
	document: string;
	lifecycle_status?: string;
	metadata: Record<string, unknown>;
};

export type ThreadMessage = {
	id: string;
	subject: string | null;
	sender: string | null;
	dateLabel: string | null;
	snippet: string;
	isCurrent: boolean;
	href: string | null;
};

export type ThreadPage = {
	messages: ThreadMessage[];
	total: number;
	partial: boolean;
	offset: number;
	limit: number;
	hasPrev: boolean;
	hasNext: boolean;
	prevOffset: number;
	nextOffset: number;
	/** 1-based bounds for "Showing X–Y of Z"; 0 when there are no messages. */
	rangeStart: number;
	rangeEnd: number;
};

export type Attachment = {
	index: number;
	name: string;
	size: number | null;
	sizeLabel: string | null;
	href: string;
};

export type ProvenanceDetail = { label: string; value: string; href?: string };

export type SupersessionTarget = {
	category: string;
	id: string;
	label: string;
	href: string;
};

export type SupersededNotice = {
	message: string;
	actionLabel: string | null;
	actionHref: string | null;
};

export type RevisionHistoryItem = {
	category: string;
	id: string;
	lifecycleStatus: string;
	dateLabel: string | null;
	summary: string;
	provenance?: string;
	actor?: string;
	lifecycleReason?: string;
	href: string | null;
	isCurrent: boolean;
	isHead: boolean;
};

export type RevisionHistoryHead = {
	category: string;
	id: string;
	lifecycleStatus: string;
	href: string | null;
	isCurrent: boolean;
};

export type RevisionHistory = {
	items: RevisionHistoryItem[];
	requestedIndex: number;
	head: RevisionHistoryHead | null;
	count: number;
	truncated: boolean;
	brokenLink: boolean;
};

export type HydratedRelatedMemory = {
	category: string;
	id: string;
	label: string;
	href: string | null;
	document: string;
	lifecycleStatus: string | null;
	dateLabel: string | null;
	provenance: string | null;
	missing: boolean;
};

export type RelatedMemoriesData = {
	relatedTo: HydratedRelatedMemory[];
	referencedBy: HydratedRelatedMemory[];
	truncated: boolean;
};

export type DiffLineKind = 'context' | 'added' | 'removed' | 'hunk';

export type DiffLine = {
	kind: DiffLineKind;
	text: string;
	oldLineNumber: number | null;
	newLineNumber: number | null;
};

export type RevisionDiff = {
	lines: DiffLine[];
	addedCount: number;
	removedCount: number;
	identical: boolean;
	clipped: boolean;
};

export const MAX_DIFF_INPUT_LINES = 400;
export const MAX_DIFF_OUTPUT_LINES = 200;
export const MAX_DIFF_OUTPUT_CHARS = 24_000;
export const DIFF_CONTEXT_LINES = 3;

export const THREAD_LIMIT = 10;

const enc = (value: string): string => encodeURIComponent(value);

export function memoryHref(category: string, id: string): string {
	return `/memories/${enc(category)}/${enc(id)}`;
}

export function originalHref(category: string, id: string): string {
	return `${memoryHref(category, id)}/original`;
}

export function attachmentHref(id: string, index: number): string {
	return `/memories/emails/${enc(id)}/attachments/${enc(String(index))}`;
}

/** Parse/pagination offset from ?thread_offset= (preferred) or ?offset=. */
export function parseThreadOffset(params: { get(name: string): string | null }): number {
	const raw = params.get('thread_offset') ?? params.get('offset');
	const value = Number(raw);
	if (raw === null || raw === '' || !Number.isFinite(value)) return 0;
	return Math.max(0, Math.floor(value));
}

export function formatBytes(size: number | null | undefined): string | null {
	if (size === null || size === undefined || !Number.isFinite(size) || size < 0) return null;
	if (size < 1024) return `${Math.floor(size)} B`;
	const units = ['KB', 'MB', 'GB', 'TB'];
	let value = size;
	let unit = 'B';
	for (const next of units) {
		value /= 1024;
		unit = next;
		if (value < 1024) break;
	}
	return `${value >= 10 ? value.toFixed(1) : value.toFixed(2).replace(/0$/, '')} ${unit}`;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === 'object' && value !== null && !Array.isArray(value);

export function asRecord(value: unknown): Record<string, unknown> {
	return isRecord(value) ? value : {};
}

export function asString(value: unknown): string {
	return typeof value === 'string' ? value : value === null || value === undefined ? '' : String(value);
}

function scalarText(value: unknown): string | null {
	if (typeof value === 'string') return value.trim() || null;
	if (typeof value === 'number' && Number.isFinite(value)) return String(value);
	if (typeof value === 'boolean') return value ? 'yes' : 'no';
	if (Array.isArray(value)) {
		const parts = value.map((item) => scalarText(item)).filter(Boolean);
		return parts.length ? parts.join(', ') : null;
	}
	return null;
}

const clipRegexCache = new Map<number, RegExp>();

function clipTokenRegex(maxChars: number): RegExp {
	let re = clipRegexCache.get(maxChars);
	if (!re) {
		re = new RegExp(`\\S{1,${maxChars}}`, 'g');
		if (clipRegexCache.size < 32) {
			clipRegexCache.set(maxChars, re);
		}
	}
	re.lastIndex = 0;
	return re;
}

export function clip(value: string, limit = 240): string {
	if (!(limit > 0) || !value) return '';
	if (!Number.isFinite(limit)) return value.replace(/\s+/g, ' ').trim();
	const token = clipTokenRegex(Math.floor(limit) + 1);
	let out = '';
	let match: RegExpExecArray | null;
	while ((match = token.exec(value)) !== null) {
		const next = out ? `${out} ${match[0]}` : match[0];
		if (next.length > limit) {
			return `${next.slice(0, limit - 1)}…`;
		}
		out = next;
	}
	return out;
}

function metaText(metadata: Record<string, unknown>, ...keys: string[]): string | null {
	for (const key of keys) {
		const text = scalarText(metadata[key]);
		if (text) return text;
	}
	return null;
}

export function memoryLifecycleStatus(memory: {
	lifecycle_status?: unknown;
	metadata?: Record<string, unknown> | null;
}): string {
	const metadata = asRecord(memory.metadata);
	return (
		scalarText(memory.lifecycle_status ?? metadata.lifecycle_status ?? metadata.status)?.toLowerCase() ??
		'active'
	);
}

export function memoryTitle(memory: { category: string; id: string; metadata?: Record<string, unknown> | null }): string {
	const metadata = asRecord(memory.metadata);
	const subject = metaText(metadata, 'subject', 'title');
	if (subject) return clip(subject, 200);
	const label = memory.category === 'emails' ? 'Email' : 'Memory';
	return `${label} ${memory.id.slice(0, 8)}`;
}

export function hasSupersessionLink(memory: { metadata?: Record<string, unknown> | null }): boolean {
	const metadata = asRecord(memory.metadata);
	return Boolean(scalarText(metadata.supersedes_id) || scalarText(metadata.superseded_by_id));
}

export function isSupersededMemory(memory: {
	lifecycle_status?: unknown;
	metadata?: Record<string, unknown> | null;
}): boolean {
	const metadata = asRecord(memory.metadata);
	// A restricted gateway hides a disabled successor's id and sets `superseded` instead.
	return (
		memoryLifecycleStatus(memory) === 'superseded' ||
		metadata.superseded === true ||
		Boolean(scalarText(metadata.superseded_by_id))
	);
}

export function supersessionTarget(
	memory: { category?: string | null; metadata?: Record<string, unknown> | null },
	direction: 'superseded_by' | 'supersedes'
): SupersessionTarget | null {
	const metadata = asRecord(memory.metadata);
	const idKey = direction === 'superseded_by' ? 'superseded_by_id' : 'supersedes_id';
	const categoryKey = direction === 'superseded_by' ? 'superseded_by_category' : 'supersedes_category';
	const id = scalarText(metadata[idKey]);
	if (!id) return null;
	const fallbackCategory = scalarText(memory.category) ?? '';
	const category = scalarText(metadata[categoryKey]) ?? fallbackCategory;
	if (!isValidMemoryCategory(category) || !isValidMemoryId(id)) return null;
	return {
		category,
		id,
		label: `${category} / #${id}`,
		href: memoryHref(category, id)
	};
}

export function supersededNoticeFor(
	memory: {
		category?: string | null;
		lifecycle_status?: unknown;
		metadata?: Record<string, unknown> | null;
	},
	history: RevisionHistory | null = null
): SupersededNotice | null {
	if (!isSupersededMemory(memory)) return null;
	if (history?.head && !history.head.isCurrent && history.head.href) {
		const isActiveHead = history.head.lifecycleStatus === 'active';
		return {
			message: `Superseded revision: a newer ${isActiveHead ? 'active version' : 'revision'} exists (${history.count} ${history.count === 1 ? 'revision' : 'revisions'} in chain). Superseded memories can't be restored.`,
			actionLabel: isActiveHead ? 'Open active head' : 'Open latest revision',
			actionHref: history.head.href
		};
	}
	const replacement = supersessionTarget(memory, 'superseded_by');
	if (replacement) {
		return {
			message: `Superseded revision: a newer revision exists (${replacement.label}). Superseded memories can't be restored.`,
			actionLabel: 'Open replacement',
			actionHref: replacement.href
		};
	}
	return {
		message:
			"Superseded revision: this record has been replaced by a memory outside the categories enabled on this gateway. Superseded memories can't be restored.",
		actionLabel: null,
		actionHref: null
	};
}

const SENSITIVE_KEY = /password|secret|token|credential|api[_-]?key|authorization|cookie|session/i;

const KNOWN_FIELDS: Array<{ keys: string[]; label: string; date?: boolean }> = [
	{ keys: ['subject'], label: 'Subject' },
	{ keys: ['sender', 'from'], label: 'Sender' },
	{ keys: ['recipients', 'to', 'cc'], label: 'Recipients' },
	{ keys: ['project'], label: 'Project' },
	{ keys: ['source', 'plugin'], label: 'Source' },
	{ keys: ['url'], label: 'URL' },
	{ keys: ['file_path', 'filepath'], label: 'File path' },
	{ keys: ['repo', 'repository'], label: 'Repository' },
	{ keys: ['path'], label: 'Path' },
	{ keys: ['memory_kind', 'kind'], label: 'Kind' },
	{ keys: ['retention'], label: 'Retention' },
	{ keys: ['queued_at'], label: 'Queued', date: true },
	{ keys: ['offline_queue_id'], label: 'Offline queue ID' },
	{ keys: ['created_by'], label: 'Created by' },
	{ keys: ['modified_by'], label: 'Modified by' },
	{ keys: ['recorded_at', 'created_at', 'date', 'timestamp'], label: 'Recorded', date: true },
	{ keys: ['updated_at'], label: 'Updated', date: true },
	{ keys: ['lifecycle_status', 'status'], label: 'Status' },
	{ keys: ['archived_at'], label: 'Archived', date: true },
	{ keys: ['archived_by'], label: 'Archived by' },
	{ keys: ['archive_reason'], label: 'Archive reason' },
	{ keys: ['forgotten_at'], label: 'Forgotten', date: true },
	{ keys: ['forgotten_by'], label: 'Forgotten by' },
	{ keys: ['forget_reason'], label: 'Forget reason' },
	{ keys: ['restored_at'], label: 'Restored', date: true },
	{ keys: ['restored_by'], label: 'Restored by' },
	{ keys: ['restore_reason'], label: 'Restore reason' }
];

function isEnrichmentKey(key: string): boolean {
	const lower = key.toLowerCase();
	return lower === 'needs_enrichment' || lower.startsWith('enrichment_');
}

function compareExtraKeys(a: string, b: string): number {
	const aEnrichment = isEnrichmentKey(a);
	const bEnrichment = isEnrichmentKey(b);
	if (aEnrichment !== bEnrichment) return aEnrichment ? 1 : -1;
	return a < b ? -1 : a > b ? 1 : 0;
}

function formatDateValue(value: unknown): string | null {
	const date = parseMemoryDate(value);
	if (!date) return scalarText(value);
	return date.toLocaleDateString('en-US', {
		month: 'short',
		day: 'numeric',
		year: 'numeric',
		hour: 'numeric',
		minute: '2-digit',
		timeZone: 'UTC'
	});
}

/** Curated, developer-safe provenance rows for the reader sidebar. */
export function buildProvenanceDetails(memory: ReaderMemory): ProvenanceDetail[] {
	const metadata = asRecord(memory.metadata);
	const details: ProvenanceDetail[] = [
		{ label: 'Category', value: memory.category },
		{ label: 'ID', value: memory.id }
	];
	const usedKeys = new Set<string>([
		'superseded_by_id',
		'superseded_by_category',
		'supersedes_id',
		'supersedes_category',
		'related_to'
	]);

	const supersededBy = supersessionTarget(memory, 'superseded_by');
	const supersedes = supersessionTarget(memory, 'supersedes');

	const topLevelStatus = scalarText(memory.lifecycle_status)?.toLowerCase() ?? null;

	for (const field of KNOWN_FIELDS) {
		if (field.label === 'Status' && topLevelStatus) {
			for (const key of field.keys) {
				usedKeys.add(key);
			}
			details.push({ label: field.label, value: clip(topLevelStatus, 240) });
			if (supersededBy) {
				details.push({ label: 'Superseded by', value: supersededBy.label, href: supersededBy.href });
			}
			if (supersedes) {
				details.push({ label: 'Supersedes', value: supersedes.label, href: supersedes.href });
			}
			continue;
		}
		for (const key of field.keys) {
			if (!(key in metadata)) continue;
			const value = field.date ? formatDateValue(metadata[key]) : scalarText(metadata[key]);
			usedKeys.add(key);
			if (!value) continue;
			details.push({ label: field.label, value: clip(value, 240) });
			if (field.label === 'Status') {
				if (supersededBy) {
					details.push({ label: 'Superseded by', value: supersededBy.label, href: supersededBy.href });
				}
				if (supersedes) {
					details.push({ label: 'Supersedes', value: supersedes.label, href: supersedes.href });
				}
			}
			break;
		}
	}

	if (!details.some((d) => d.label === 'Superseded by') && supersededBy) {
		details.push({ label: 'Superseded by', value: supersededBy.label, href: supersededBy.href });
	}
	if (!details.some((d) => d.label === 'Supersedes') && supersedes) {
		details.push({ label: 'Supersedes', value: supersedes.label, href: supersedes.href });
	}

	const seenLabels = new Set(details.map((detail) => detail.label));
	const extras: ProvenanceDetail[] = [];
	const candidateKeys = Object.keys(metadata)
		.filter((key) => !usedKeys.has(key) && !SENSITIVE_KEY.test(key))
		.sort(compareExtraKeys);
	for (const key of candidateKeys) {
		const value = scalarText(metadata[key]);
		if (!value) continue;
		const label = key.replace(/_/g, ' ');
		if (seenLabels.has(label)) continue;
		seenLabels.add(label);
		extras.push({ label, value: clip(value, 240) });
		if (extras.length >= 12) break;
	}
	details.push(...extras);
	return details;
}

export function threadSnippet(document: string, limit = 280): string {
	return clip(document, limit);
}

export function normalizeThreadMessage(
	raw: unknown,
	currentId: string
): ThreadMessage | null {
	const record = asRecord(raw);
	const id = asString(record.id).trim();
	const document = asString(record.document);
	const snippet = threadSnippet(document);
	if (!id && !snippet) return null;
	const metadata = asRecord(record.metadata);
	const subject = metaText(metadata, 'subject', 'title');
	const sender = metaText(metadata, 'sender', 'from');
	return {
		id,
		subject: subject ? clip(subject, 160) : null,
		sender: sender ? clip(sender, 120) : null,
		dateLabel: formatMemoryDate({ metadata }),
		snippet,
		isCurrent: Boolean(id) && id === currentId,
		href: id ? memoryHref('emails', id) : null
	};
}

export function normalizeThread(
	raw: unknown,
	offset: number,
	limit: number,
	currentId: string
): ThreadPage {
	const record = asRecord(raw);
	const messages = (Array.isArray(record.messages) ? record.messages : [])
		.map((message) => normalizeThreadMessage(message, currentId))
		.filter((message): message is ThreadMessage => message !== null);
	const rawTotal = Number(record.total);
	const total = Number.isFinite(rawTotal) && rawTotal >= 0 ? Math.floor(rawTotal) : offset + messages.length;
	const hasPrev = offset > 0;
	const hasNext = offset + limit < total;
	return {
		messages,
		total,
		partial: record.partial === true,
		offset,
		limit,
		hasPrev,
		hasNext,
		prevOffset: Math.max(0, offset - limit),
		nextOffset: offset + limit,
		rangeStart: messages.length ? offset + 1 : 0,
		rangeEnd: offset + messages.length
	};
}

function parseNonNegativeSize(value: unknown): number | null {
	if (value === null || value === undefined || value === '') return null;
	const numeric = Number(value);
	return Number.isFinite(numeric) && numeric >= 0 ? numeric : null;
}

export function normalizeAttachments(raw: unknown, emailId: string): Attachment[] {
	const record = asRecord(raw);
	const list = Array.isArray(record.attachments) ? record.attachments : [];
	const seen = new Set<number>();
	const attachments: Attachment[] = [];
	for (const item of list) {
		const entry = asRecord(item);
		const indexRaw = Number(entry.index);
		if (!Number.isFinite(indexRaw) || indexRaw < 0) continue;
		const index = Math.floor(indexRaw);
		if (seen.has(index)) continue;
		seen.add(index);
		const size = parseNonNegativeSize(entry.size);
		const estimatedSize = parseNonNegativeSize(entry.estimated_size);
		const formattedExact = formatBytes(size);
		const formattedEstimated = formatBytes(estimatedSize);
		const sizeLabel = formattedExact ?? (formattedEstimated ? `~${formattedEstimated}` : null);
		const name = asString(entry.name).trim() || `Attachment ${index + 1}`;
		attachments.push({
			index,
			name: clip(name, 160),
			size,
			sizeLabel,
			href: attachmentHref(emailId, index)
		});
	}
	return attachments.sort((a, b) => a.index - b.index);
}

function formatHistoryDate(value: unknown): string | null {
	const date = parseMemoryDate(value);
	if (!date) return scalarText(value);
	return date.toLocaleDateString('en-US', {
		month: 'short',
		day: 'numeric',
		year: 'numeric',
		timeZone: 'UTC'
	});
}

function safeMemoryHref(category: string, id: string): string | null {
	return isValidMemoryCategory(category) && isValidMemoryId(id) ? memoryHref(category, id) : null;
}

function resolveHistoryLifecycleReason(
	lifecycleStatus: string,
	metadata: Record<string, unknown>
): string | null {
	const normalized = lifecycleStatus.trim().toLowerCase() || 'active';
	if (normalized === 'expired') return null;
	if (normalized === 'active') {
		return metaText(metadata, 'restore_reason');
	}
	if (normalized === 'forgotten') {
		return metaText(metadata, 'forget_reason', 'archive_reason');
	}
	return metaText(metadata, 'archive_reason', 'forget_reason');
}

function resolveHistoryLifecycleActor(
	lifecycleStatus: string,
	metadata: Record<string, unknown>
): string | null {
	const normalized = lifecycleStatus.trim().toLowerCase() || 'active';
	if (normalized === 'expired') return null;
	if (normalized === 'active') {
		const restoredBy = metaText(metadata, 'restored_by');
		if (restoredBy) return restoredBy;
		return metaText(metadata, 'restore_reason') ? metaText(metadata, 'modified_by') : null;
	}
	if (normalized === 'forgotten') {
		return metaText(metadata, 'forgotten_by', 'modified_by');
	}
	return metaText(metadata, 'archived_by', 'modified_by');
}

export function formatHistoryAuditLine(
	item: Pick<RevisionHistoryItem, 'actor' | 'lifecycleReason' | 'provenance'>
): string | null {
	const actor = scalarText(item.actor);
	const reason = scalarText(item.lifecycleReason);
	if (actor && reason) return `by ${actor} · ${reason}`;
	if (actor) return `by ${actor}`;
	if (reason) return reason;
	return scalarText(item.provenance);
}

function buildStartHistoryItem(memory: ReaderMemory): Omit<RevisionHistoryItem, 'isHead'> {
	const metadata = asRecord(memory.metadata);
	const lifecycleStatus = memoryLifecycleStatus(memory);
	const title = metaText(metadata, 'subject', 'title');
	const body = scalarText(metadata.summary) ?? memory.document;
	const rawSummary = title && title !== body ? `${title.slice(0, 90)}: ${body}` : body;
	const actor =
		resolveHistoryLifecycleActor(lifecycleStatus, metadata) ??
		metaText(metadata, 'modified_by', 'created_by');
	const lifecycleReason = resolveHistoryLifecycleReason(lifecycleStatus, metadata);
	const provenance = metaText(metadata, 'provenance');
	return {
		category: memory.category,
		id: memory.id,
		lifecycleStatus,
		dateLabel: formatMemoryDate(memory),
		summary: clip(rawSummary, 160),
		...(provenance ? { provenance } : {}),
		...(actor ? { actor } : {}),
		...(lifecycleReason ? { lifecycleReason } : {}),
		href: safeMemoryHref(memory.category, memory.id),
		isCurrent: true
	};
}

export function normalizeHistory(
	raw: unknown,
	currentCategory: string,
	currentId: string,
	startMemory?: ReaderMemory
): RevisionHistory {
	const record = asRecord(raw);
	const rawItems = Array.isArray(record.items) ? record.items : [];

	const parsedItems = rawItems
		.map((item) => {
			const entry = asRecord(item);
			const category = asString(entry.category).trim();
			const id = asString(entry.id).trim();
			if (!category || !id) return null;
			const lifecycleStatus = scalarText(entry.lifecycle_status)?.toLowerCase() ?? 'active';
			const summary = clip(asString(entry.summary), 160);
			const provenance = scalarText(entry.provenance);
			const actor =
				scalarText(entry.lifecycle_actor) ??
				scalarText(entry.modified_by) ??
				scalarText(entry.created_by);
			const lifecycleReason = scalarText(entry.lifecycle_reason);
			return {
				category,
				id,
				lifecycleStatus,
				dateLabel: formatHistoryDate(entry.recorded_at),
				summary,
				...(provenance ? { provenance } : {}),
				...(actor ? { actor } : {}),
				...(lifecycleReason ? { lifecycleReason } : {}),
				href: safeMemoryHref(category, id),
				isCurrent: category === currentCategory && id === currentId
			};
		})
		.filter((item): item is Omit<RevisionHistoryItem, 'isHead'> => item !== null);

	const rawRequestedIndex = Number(record.requested_index);
	if (
		startMemory &&
		startMemory.category === currentCategory &&
		startMemory.id === currentId &&
		!parsedItems.some((item) => item.isCurrent)
	) {
		const insertAt =
			Number.isInteger(rawRequestedIndex) && rawRequestedIndex >= 0
				? Math.min(rawRequestedIndex, parsedItems.length)
				: parsedItems.length;
		parsedItems.splice(insertAt, 0, buildStartHistoryItem(startMemory));
	}

	const rawHead = asRecord(record.head);
	const headCategory = asString(rawHead.category).trim();
	const headId = asString(rawHead.id).trim();
	const fallbackHead = parsedItems.at(-1) ?? null;

	const resolvedHeadCategory = headCategory || fallbackHead?.category || '';
	const resolvedHeadId = headId || fallbackHead?.id || '';
	const head: RevisionHistoryHead | null =
		resolvedHeadCategory && resolvedHeadId
			? {
					category: resolvedHeadCategory,
					id: resolvedHeadId,
					lifecycleStatus:
						scalarText(rawHead.lifecycle_status)?.toLowerCase() ??
						fallbackHead?.lifecycleStatus ??
						'active',
					href: safeMemoryHref(resolvedHeadCategory, resolvedHeadId),
					isCurrent: resolvedHeadCategory === currentCategory && resolvedHeadId === currentId
				}
			: null;

	const items: RevisionHistoryItem[] = parsedItems.map((item) => ({
		...item,
		isHead: Boolean(head && item.category === head.category && item.id === head.id)
	}));

	const requestedIndex =
		Number.isInteger(rawRequestedIndex) && rawRequestedIndex >= 0 && rawRequestedIndex < items.length
			? rawRequestedIndex
			: items.findIndex((item) => item.isCurrent);

	return {
		items,
		requestedIndex,
		head,
		count: items.length,
		truncated: record.truncated === true,
		brokenLink: record.broken_link === true
	};
}

function normalizeRelatedMemoryItem(raw: unknown, allowMissing: boolean): HydratedRelatedMemory | null {
	const entry = asRecord(raw);
	const category = asString(entry.category).trim();
	const id = asString(entry.id).trim();
	if (!category || !id) return null;
	const missing = allowMissing && entry.missing === true;
	const rawStatus = scalarText(entry.lifecycle_status)?.toLowerCase() ?? null;
	// Inactive targets arrive as bare links with no preview; do not present them as active or missing.
	const fallbackStatus = entry.inactive === true ? 'inactive' : 'active';
	const lifecycleStatus = missing ? null : rawStatus ?? fallbackStatus;
	const document = missing ? '' : clip(asString(entry.document || entry.summary), 240);
	const dateLabel = missing ? null : formatHistoryDate(entry.recorded_at);
	const provenance = missing ? null : scalarText(entry.provenance);
	return {
		category,
		id,
		label: `${category} / #${id}`,
		href: missing ? null : safeMemoryHref(category, id),
		document,
		lifecycleStatus,
		dateLabel,
		provenance,
		missing
	};
}

export function normalizeRelatedMemories(raw: unknown): RelatedMemoriesData {
	const record = asRecord(raw);
	const rawOutgoing = Array.isArray(record.related_to) ? record.related_to : [];
	const rawIncoming = Array.isArray(record.referenced_by) ? record.referenced_by : [];
	const relatedTo = rawOutgoing
		.map((item) => normalizeRelatedMemoryItem(item, true))
		.filter((item): item is HydratedRelatedMemory => item !== null);
	const referencedBy = rawIncoming
		.map((item) => normalizeRelatedMemoryItem(item, false))
		.filter((item): item is HydratedRelatedMemory => item !== null);
	return {
		relatedTo,
		referencedBy,
		truncated: record.truncated === true
	};
}

export function normalizeMemory(raw: unknown, fallbackCategory: string, fallbackId: string): ReaderMemory {
	const record = asRecord(raw);
	const lifecycleStatus = scalarText(record.lifecycle_status)?.toLowerCase();
	return {
		category: asString(record.category).trim() || fallbackCategory,
		id: asString(record.id).trim() || fallbackId,
		document: asString(record.document),
		...(lifecycleStatus ? { lifecycle_status: lifecycleStatus } : {}),
		metadata: asRecord(record.metadata)
	};
}

function splitDiffLines(text: string): string[] {
	const normalized = text.replace(/\r\n/g, '\n');
	return normalized.length === 0 ? [] : normalized.split('\n');
}

export function computeLineDiff(
	previousText: string,
	currentText: string,
	options?: {
		maxInputLines?: number;
		maxOutputLines?: number;
		maxOutputChars?: number;
		contextLines?: number;
	}
): RevisionDiff {
	const maxInputLines = Math.max(1, Math.floor(options?.maxInputLines ?? MAX_DIFF_INPUT_LINES));
	const maxOutputLines = Math.max(1, Math.floor(options?.maxOutputLines ?? MAX_DIFF_OUTPUT_LINES));
	const maxOutputChars = Math.max(1, Math.floor(options?.maxOutputChars ?? MAX_DIFF_OUTPUT_CHARS));
	const contextLines = Math.max(0, Math.floor(options?.contextLines ?? DIFF_CONTEXT_LINES));

	const allPrev = splitDiffLines(previousText);
	const allCurr = splitDiffLines(currentText);

	if (
		allPrev.length === allCurr.length &&
		allPrev.every((line, index) => line === allCurr[index])
	) {
		return {
			lines: [],
			addedCount: 0,
			removedCount: 0,
			identical: true,
			clipped: false
		};
	}

	let clipped = false;
	const prev = allPrev.length > maxInputLines ? allPrev.slice(0, maxInputLines) : allPrev;
	const curr = allCurr.length > maxInputLines ? allCurr.slice(0, maxInputLines) : allCurr;
	if (prev.length < allPrev.length || curr.length < allCurr.length) {
		clipped = true;
	}

	const m = prev.length;
	const n = curr.length;
	const stride = n + 1;
	const dp = new Int32Array((m + 1) * stride);

	for (let i = m - 1; i >= 0; i -= 1) {
		const rowOffset = i * stride;
		const nextRowOffset = (i + 1) * stride;
		for (let j = n - 1; j >= 0; j -= 1) {
			if (prev[i] === curr[j]) {
				dp[rowOffset + j] = dp[nextRowOffset + j + 1] + 1;
			} else {
				const down = dp[nextRowOffset + j];
				const right = dp[rowOffset + j + 1];
				dp[rowOffset + j] = down >= right ? down : right;
			}
		}
	}

	const ops: DiffLine[] = [];
	let i = 0;
	let j = 0;
	let addedCount = 0;
	let removedCount = 0;
	while (i < m && j < n) {
		if (prev[i] === curr[j]) {
			ops.push({
				kind: 'context',
				text: prev[i],
				oldLineNumber: i + 1,
				newLineNumber: j + 1
			});
			i += 1;
			j += 1;
		} else if (dp[(i + 1) * stride + j] >= dp[i * stride + j + 1]) {
			ops.push({
				kind: 'removed',
				text: prev[i],
				oldLineNumber: i + 1,
				newLineNumber: null
			});
			removedCount += 1;
			i += 1;
		} else {
			ops.push({
				kind: 'added',
				text: curr[j],
				oldLineNumber: null,
				newLineNumber: j + 1
			});
			addedCount += 1;
			j += 1;
		}
	}
	while (i < m) {
		ops.push({
			kind: 'removed',
			text: prev[i],
			oldLineNumber: i + 1,
			newLineNumber: null
		});
		removedCount += 1;
		i += 1;
	}
	while (j < n) {
		ops.push({
			kind: 'added',
			text: curr[j],
			oldLineNumber: null,
			newLineNumber: j + 1
		});
		addedCount += 1;
		j += 1;
	}

	const changedIndices: number[] = [];
	for (let idx = 0; idx < ops.length; idx += 1) {
		if (ops[idx].kind !== 'context') {
			changedIndices.push(idx);
		}
	}

	if (changedIndices.length === 0) {
		return {
			lines: [],
			addedCount: 0,
			removedCount: 0,
			identical: !clipped,
			clipped
		};
	}

	const ranges: Array<[number, number]> = [];
	for (const changeIdx of changedIndices) {
		const start = Math.max(0, changeIdx - contextLines);
		const end = Math.min(ops.length - 1, changeIdx + contextLines);
		const last = ranges.at(-1);
		if (last && start <= last[1] + 1) {
			last[1] = Math.max(last[1], end);
		} else {
			ranges.push([start, end]);
		}
	}

	const hunkLines: DiffLine[] = [];
	for (const [start, end] of ranges) {
		const slice = ops.slice(start, end + 1);
		let oldStart = 0;
		let oldCount = 0;
		let newStart = 0;
		let newCount = 0;
		for (const entry of slice) {
			if (entry.oldLineNumber !== null) {
				if (oldStart === 0) oldStart = entry.oldLineNumber;
				oldCount += 1;
			}
			if (entry.newLineNumber !== null) {
				if (newStart === 0) newStart = entry.newLineNumber;
				newCount += 1;
			}
		}
		hunkLines.push({
			kind: 'hunk',
			text: `@@ -${oldStart},${oldCount} +${newStart},${newCount} @@`,
			oldLineNumber: null,
			newLineNumber: null
		});
		hunkLines.push(...slice);
	}

	const boundedLines: DiffLine[] = [];
	let totalChars = 0;
	for (const line of hunkLines) {
		if (boundedLines.length >= maxOutputLines) {
			clipped = true;
			break;
		}
		const lineCost = line.text.length + 1;
		if (totalChars + lineCost > maxOutputChars) {
			clipped = true;
			if (boundedLines.length === 0 && maxOutputChars > 1) {
				boundedLines.push({
					...line,
					text: `${line.text.slice(0, maxOutputChars - 1)}…`
				});
			}
			break;
		}
		boundedLines.push(line);
		totalChars += lineCost;
	}

	return {
		lines: boundedLines,
		addedCount,
		removedCount,
		identical: false,
		clipped
	};
}
