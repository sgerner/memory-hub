import { error } from '@sveltejs/kit';
import {
	THREAD_LIMIT,
	buildProvenanceDetails,
	computeLineDiff,
	hasSupersessionLink,
	memoryLifecycleStatus,
	memoryTitle,
	normalizeAttachments,
	normalizeHistory,
	normalizeMemory,
	normalizeRelatedMemories,
	normalizeThread,
	originalHref,
	parseRelatedLinks,
	parseThreadOffset,
	supersessionTarget,
	type Attachment,
	type ReaderMemory,
	type RelatedMemoriesData,
	type RelatedMemoryLink,
	type RevisionDiff,
	type RevisionHistory,
	type SupersessionTarget,
	type ThreadPage
} from '../memory-reader.ts';
import { formatMemoryDate, parseMemoryDate } from '../provenance.ts';
import { validateMemoryReference } from './memory-reference.ts';

export type GatewayGetOptions = {
	signal?: AbortSignal;
};

export type GatewayGet = <T>(path: string, options?: GatewayGetOptions) => Promise<T>;

export type ThreadLoadResult = {
	thread: ThreadPage | null;
	threadUnavailable: boolean;
};

export type AttachmentsLoadResult = {
	attachments: Attachment[];
	attachmentsUnavailable: boolean;
};

export type HistoryLoadResult = {
	history: RevisionHistory | null;
	historyUnavailable: boolean;
};

export type RelatedLoadResult = {
	related: RelatedMemoriesData | null;
	relatedUnavailable: boolean;
};

export type PreviousRevisionComparison = {
	target: SupersessionTarget;
	previous: ReaderMemory | null;
	unavailable: boolean;
	diff: RevisionDiff | null;
};

export type MemoryDocumentData = {
	memory: ReaderMemory;
	title: string;
	dateLabel: string | null;
	/** ISO string for <time datetime>, when the source date parses. */
	dateTime: string | null;
	originalPath: string;
	relatedLinks: RelatedMemoryLink[];
	provenanceDetails: ReturnType<typeof buildProvenanceDetails>;
	isEmail: boolean;
	/**
	 * Streamed email attachments promise for active emails when originals are
	 * enabled; null for non-emails, disabled originals, or inactive emails.
	 */
	attachmentsStream: Promise<AttachmentsLoadResult> | null;
	/**
	 * Streamed revision history promise when the memory has supersession links;
	 * null for unlinked memories so no /history request is issued.
	 */
	historyStream: Promise<HistoryLoadResult> | null;
};

export type MemoryReaderControlsData = {
	/**
	 * Streamed email thread promise for emails so initial SSR HTML flushes
	 * before /thread settles; null for non-emails.
	 */
	threadStream: Promise<ThreadLoadResult> | null;
	/**
	 * Streamed related-memory previews and incoming backlinks promise so initial
	 * memory detail rendering is never blocked by reverse lookups.
	 */
	relatedStream: Promise<RelatedLoadResult> | null;
	/** True when ?include_inactive=true (or ?related_inactive=true) was requested for related links. */
	includeInactiveRelated: boolean;
	/** True when ?compare=previous was requested. */
	comparePrevious: boolean;
	/** Populated only when ?compare=previous is set and the memory supersedes a valid predecessor. */
	previousComparison: PreviousRevisionComparison | null;
};

export type MemoryReaderData = MemoryDocumentData & MemoryReaderControlsData;

export type MemoryReaderControlsOptions = {
	related?: boolean;
	/**
	 * Loaded primary memory or lazy resolver (e.g. `() => parent().then((d) => d.memory)`).
	 * Only invoked when `?compare=previous` is requested so query-only navigations
	 * do not force parent layout loaders to re-run.
	 */
	memory?: ReaderMemory | (() => Promise<ReaderMemory>);
	/** Optional AbortSignal forwarded to control gateway requests so callers can cancel them. */
	signal?: AbortSignal;
};

const enc = (value: string): string => encodeURIComponent(String(value));

function hasNonEmptyLinkValue(value: unknown): boolean {
	if (typeof value === 'string') return value.trim().length > 0;
	if (typeof value === 'number' && Number.isFinite(value)) return true;
	return false;
}

function buildHistoryPath(memory: ReaderMemory): string {
	const base = `/v1/memories/${enc(memory.category)}/${enc(memory.id)}/history`;
	const metadata = memory.metadata;
	const hasRawSupersedes = hasNonEmptyLinkValue(metadata.supersedes_id);
	const hasRawSupersededBy = hasNonEmptyLinkValue(metadata.superseded_by_id);
	const supersedes = supersessionTarget(memory, 'supersedes');
	const supersededBy = supersessionTarget(memory, 'superseded_by');

	if ((hasRawSupersedes && !supersedes) || (hasRawSupersededBy && !supersededBy)) {
		return base;
	}
	if (!supersedes && !supersededBy) {
		return base;
	}

	const query = new URLSearchParams({ include_start: 'false' });
	if (supersedes) {
		query.set('supersedes_category', supersedes.category);
		query.set('supersedes_id', supersedes.id);
	}
	if (supersededBy) {
		query.set('superseded_by_category', supersededBy.category);
		query.set('superseded_by_id', supersededBy.id);
	}
	return `${base}?${query.toString()}`;
}

function dateTimeOf(memory: ReaderMemory): string | null {
	const metadata = memory.metadata;
	const raw = metadata.recorded_at ?? metadata.updated_at ?? metadata.created_at ?? metadata.date;
	const date = parseMemoryDate(raw);
	return date ? date.toISOString() : null;
}

/**
 * Loads the route-parameter-only primary memory document, derived metadata,
 * and document-scoped streams (`attachmentsStream`, `historyStream`).
 * The primary memory request is authoritative (its errors propagate);
 * attachments and history streams degrade gracefully.
 */
export async function loadMemoryDocument(
	get: GatewayGet,
	category: string,
	id: string,
	originals = true
): Promise<MemoryDocumentData> {
	validateMemoryReference(category, id, 400);
	const raw = await get<unknown>(`/v1/memories/${enc(category)}/${enc(id)}`);

	const memory = normalizeMemory(raw, category, id);
	if (memory.category !== category || memory.id !== id) {
		throw error(400, 'Invalid memory reference.');
	}
	const isEmail = memory.category === 'emails';

	let attachmentsStream: Promise<AttachmentsLoadResult> | null = null;
	if (isEmail && originals && memoryLifecycleStatus(memory) === 'active') {
		const attachmentsPath = `/v1/memories/emails/${enc(memory.id)}/attachments`;
		attachmentsStream = (async (): Promise<AttachmentsLoadResult> => {
			try {
				const rawAttachments = await get<unknown>(attachmentsPath);
				return {
					attachments: normalizeAttachments(rawAttachments, memory.id),
					attachmentsUnavailable: false
				};
			} catch {
				return {
					attachments: [],
					attachmentsUnavailable: true
				};
			}
		})();
	}

	let historyStream: Promise<HistoryLoadResult> | null = null;
	if (hasSupersessionLink(memory)) {
		const historyPath = buildHistoryPath(memory);
		historyStream = (async (): Promise<HistoryLoadResult> => {
			try {
				const rawHistory = await get<unknown>(historyPath);
				return {
					history: normalizeHistory(rawHistory, memory.category, memory.id, memory),
					historyUnavailable: false
				};
			} catch {
				return {
					history: null,
					historyUnavailable: true
				};
			}
		})();
	}

	return {
		memory,
		title: memoryTitle(memory),
		dateLabel: formatMemoryDate(memory),
		dateTime: dateTimeOf(memory),
		originalPath: originalHref(memory.category, memory.id),
		relatedLinks: parseRelatedLinks(memory),
		provenanceDetails: buildProvenanceDetails(memory),
		isEmail,
		attachmentsStream,
		historyStream
	};
}

/**
 * Loads query-parameter-dependent memory reader controls (`threadStream`,
 * `relatedStream`, and optional `?compare=previous` diff).
 * All control fetches degrade gracefully to `null` with `*Unavailable` flags.
 */
export async function loadMemoryReaderControls(
	get: GatewayGet,
	category: string,
	id: string,
	searchParams: { get(name: string): string | null },
	options: MemoryReaderControlsOptions = {}
): Promise<MemoryReaderControlsData> {
	validateMemoryReference(category, id, 400);
	const related = options.related ?? true;
	const offset = parseThreadOffset(searchParams);
	const isEmail = category === 'emails';
	const requestOptions = options.signal ? { signal: options.signal } : undefined;

	let threadStream: Promise<ThreadLoadResult> | null = null;
	if (isEmail) {
		const threadPath = `/v1/memories/emails/${enc(id)}/thread?limit=${THREAD_LIMIT}&offset=${offset}`;
		threadStream = (async (): Promise<ThreadLoadResult> => {
			try {
				const rawThread = await (requestOptions
					? get<unknown>(threadPath, requestOptions)
					: get<unknown>(threadPath));
				return {
					thread: normalizeThread(rawThread, offset, THREAD_LIMIT, id),
					threadUnavailable: false
				};
			} catch {
				return {
					thread: null,
					threadUnavailable: true
				};
			}
		})();
	}

	const includeInactiveRelated =
		searchParams.get('include_inactive') === 'true' || searchParams.get('related_inactive') === 'true';
	const relatedBasePath = `/v1/memories/${enc(category)}/${enc(id)}/related`;
	const relatedPath = includeInactiveRelated
		? `${relatedBasePath}?include_inactive=true`
		: relatedBasePath;
	const loadRelated = async (): Promise<RelatedLoadResult> => {
		try {
			const rawRelated = await (requestOptions
				? get<unknown>(relatedPath, requestOptions)
				: get<unknown>(relatedPath));
			return {
				related: normalizeRelatedMemories(rawRelated),
				relatedUnavailable: false
			};
		} catch {
			return {
				related: null,
				relatedUnavailable: true
			};
		}
	};
	const relatedStream = related ? loadRelated() : null;

	const comparePrevious = searchParams.get('compare') === 'previous';
	let previousComparison: PreviousRevisionComparison | null = null;
	if (comparePrevious && options.memory) {
		const memory = typeof options.memory === 'function' ? await options.memory() : options.memory;
		const supersedes = supersessionTarget(memory, 'supersedes');
		if (supersedes) {
			try {
				const previousPath = `/v1/memories/${enc(supersedes.category)}/${enc(supersedes.id)}`;
				const rawPrevious = await (requestOptions
					? get<unknown>(previousPath, requestOptions)
					: get<unknown>(previousPath));
				const previous = normalizeMemory(rawPrevious, supersedes.category, supersedes.id);
				if (previous.category !== supersedes.category || previous.id !== supersedes.id) {
					previousComparison = {
						target: supersedes,
						previous: null,
						unavailable: true,
						diff: null
					};
				} else {
					previousComparison = {
						target: supersedes,
						previous,
						unavailable: false,
						diff: computeLineDiff(previous.document, memory.document)
					};
				}
			} catch {
				previousComparison = {
					target: supersedes,
					previous: null,
					unavailable: true,
					diff: null
				};
			}
		}
	}

	return {
		threadStream,
		relatedStream,
		includeInactiveRelated,
		comparePrevious,
		previousComparison
	};
}

/**
 * Loads the complete reader page data by composing `loadMemoryDocument` and
 * `loadMemoryReaderControls`.
 */
export async function loadMemoryReader(
	get: GatewayGet,
	category: string,
	id: string,
	searchParams: { get(name: string): string | null },
	originals = true,
	related = true
): Promise<MemoryReaderData> {
	const document = await loadMemoryDocument(get, category, id, originals);
	const controls = await loadMemoryReaderControls(
		get,
		document.memory.category,
		document.memory.id,
		searchParams,
		{ related, memory: document.memory }
	);
	return { ...document, ...controls };
}
