import { error } from '@sveltejs/kit';
import {
	THREAD_LIMIT,
	buildProvenanceDetails,
	memoryTitle,
	normalizeAttachments,
	normalizeMemory,
	normalizeThread,
	originalHref,
	parseThreadOffset,
	type Attachment,
	type ReaderMemory,
	type ThreadPage
} from '../memory-reader.ts';
import { formatMemoryDate, parseMemoryDate } from '../provenance.ts';
import { isValidMemoryId, validateMemoryReference } from './memory-reference.ts';

export type GatewayGet = <T>(path: string) => Promise<T>;

export type MemoryReaderData = {
	memory: ReaderMemory;
	title: string;
	dateLabel: string | null;
	/** ISO string for <time datetime>, when the source date parses. */
	dateTime: string | null;
	originalPath: string;
	provenanceDetails: ReturnType<typeof buildProvenanceDetails>;
	isEmail: boolean;
	/** Present only for emails; null when the thread request failed. */
	thread: ThreadPage | null;
	threadUnavailable: boolean;
	/** Present only for emails; empty when unavailable or none exist. */
	attachments: Attachment[];
	attachmentsUnavailable: boolean;
};

const enc = (value: string): string => encodeURIComponent(String(value));

function dateTimeOf(memory: ReaderMemory): string | null {
	const metadata = memory.metadata;
	const raw = metadata.recorded_at ?? metadata.updated_at ?? metadata.created_at ?? metadata.date;
	const date = parseMemoryDate(raw);
	return date ? date.toISOString() : null;
}

/**
 * Loads the reader page data. The primary memory request is authoritative
 * (its errors propagate); email thread/attachments requests degrade
 * gracefully to `null` / `[]` with an `*Unavailable` flag.
 */
export async function loadMemoryReader(
	get: GatewayGet,
	category: string,
	id: string,
	searchParams: { get(name: string): string | null },
	originals = true
): Promise<MemoryReaderData> {
	const validated = validateMemoryReference(category, id, 400);
	const raw = await get<unknown>(`/v1/memories/${enc(validated.category)}/${enc(validated.id)}`);
	const memory = normalizeMemory(raw, validated.category, validated.id);
	const isEmail = memory.category === 'emails';
	const offset = parseThreadOffset(searchParams);

	let thread: ThreadPage | null = null;
	let threadUnavailable = false;
	let attachments: Attachment[] = [];
	let attachmentsUnavailable = false;

	if (isEmail) {
		if (!isValidMemoryId(memory.id)) {
			throw error(400, 'Invalid memory reference.');
		}
		const [threadResult, attachmentsResult] = await Promise.allSettled([
			get<unknown>(`/v1/memories/emails/${enc(memory.id)}/thread?limit=${THREAD_LIMIT}&offset=${offset}`),
			originals ? get<unknown>(`/v1/memories/emails/${enc(memory.id)}/attachments`) : Promise.resolve({ attachments: [] })
		]);
		if (threadResult.status === 'fulfilled') {
			thread = normalizeThread(threadResult.value, offset, THREAD_LIMIT, memory.id);
		} else {
			threadUnavailable = true;
		}
		if (attachmentsResult.status === 'fulfilled') {
			attachments = normalizeAttachments(attachmentsResult.value, memory.id);
		} else {
			attachmentsUnavailable = true;
		}
	}

	return {
		memory,
		title: memoryTitle(memory),
		dateLabel: formatMemoryDate(memory),
		dateTime: dateTimeOf(memory),
		originalPath: originalHref(memory.category, memory.id),
		provenanceDetails: buildProvenanceDetails(memory),
		isEmail,
		thread,
		threadUnavailable,
		attachments,
		attachmentsUnavailable
	};
}
