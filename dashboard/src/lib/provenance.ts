import { isValidMemoryCategory } from './categories.ts';

export type ProvenanceMemory = {
	category?: string | null;
	lifecycle_status?: unknown;
	metadata?: Record<string, unknown> | null;
};

export type RelatedMemoryLink = {
	raw: string;
	category: string | null;
	id: string | null;
	label: string;
	href: string | null;
};

const RELATED_ID_PATTERN = /^[a-zA-Z0-9_-]{1,128}$/;

function extractRelatedEntries(value: unknown): string[] {
	if (value === null || value === undefined) return [];
	if (Array.isArray(value)) {
		const entries: string[] = [];
		for (const item of value) {
			if (typeof item === 'string') {
				const trimmed = item.trim();
				if (trimmed) entries.push(trimmed);
			} else if (typeof item === 'number' && Number.isInteger(item)) {
				entries.push(String(item));
			}
		}
		return entries;
	}
	if (typeof value === 'string') {
		const trimmed = value.trim();
		if (!trimmed) return [];
		if (trimmed.startsWith('[')) {
			try {
				const parsed: unknown = JSON.parse(trimmed);
				if (Array.isArray(parsed)) {
					return extractRelatedEntries(parsed);
				}
			} catch {
				// Malformed JSON string: fall back to rendering the raw string safely as plain text.
			}
		}
		return [trimmed];
	}
	return [];
}

/**
 * Parses `metadata.related_to` from a native array or JSON-encoded string array.
 * Valid bare IDs (defaulting to the current memory category) and `category/id`
 * tokens become clickable `/memories/<category>/<id>` links; malformed or
 * non-navigable entries are preserved with `href: null` for safe plain-text display.
 */
export function parseRelatedLinks(memory: ProvenanceMemory): RelatedMemoryLink[] {
	const metadata = memory.metadata ?? {};
	const rawEntries = extractRelatedEntries(metadata.related_to);
	if (rawEntries.length === 0) return [];

	const rawCategory = cleanString(memory.category).toLowerCase();
	const fallbackCategory = rawCategory === 'email' ? 'emails' : rawCategory;
	const links: RelatedMemoryLink[] = [];
	const seenValid = new Set<string>();
	const seenInvalid = new Set<string>();

	for (const raw of rawEntries) {
		let candidateCategory = fallbackCategory;
		let candidateId = raw;

		if (raw.includes('/')) {
			const parts = raw.split('/');
			if (parts.length === 2) {
				candidateCategory = parts[0].trim().toLowerCase();
				candidateId = parts[1].trim();
			} else {
				candidateCategory = '';
				candidateId = '';
			}
		}

		if (isValidMemoryCategory(candidateCategory) && RELATED_ID_PATTERN.test(candidateId)) {
			if (/^\d+$/.test(candidateId) && Number(candidateId) <= 2147483647) {
				candidateId = String(Number(candidateId));
			}
			const key = `${candidateCategory}/${candidateId}`;
			if (seenValid.has(key)) continue;
			seenValid.add(key);
			links.push({
				raw,
				category: candidateCategory,
				id: candidateId,
				label: `${candidateCategory} / #${candidateId}`,
				href: `/memories/${encodeURIComponent(candidateCategory)}/${encodeURIComponent(candidateId)}`
			});
		} else {
			if (seenInvalid.has(raw)) continue;
			seenInvalid.add(raw);
			links.push({
				raw,
				category: null,
				id: null,
				label: clipText(raw, 240) || raw.slice(0, 240),
				href: null
			});
		}
	}

	return links;
}

const MAX_PATH_LEN = 48;
const MAX_REPO_LEN = 40;
const MAX_SENDER_LEN = 36;
const MAX_REASON_LEN = 64;
const MAX_TOKEN_LEN = 32;

const CATEGORY_SOURCE_ALIASES: Record<string, Set<string>> = {
	agent: new Set(['agent']),
	emails: new Set(['email', 'emails']),
	obsidian: new Set(['obsidian']),
	documents: new Set(['document', 'documents']),
	code: new Set(['code'])
};

function cleanString(value: unknown): string {
	if (typeof value === 'string') {
		return value.replace(/\s+/g, ' ').trim();
	}
	if (typeof value === 'number' && Number.isFinite(value)) {
		return String(value);
	}
	return '';
}

export function clipText(value: unknown, limit = MAX_TOKEN_LEN): string {
	const text = cleanString(value);
	if (!text) return '';
	if (limit <= 1 || text.length <= limit) return text;
	return `${text.slice(0, limit - 1)}…`;
}

export function clipPath(value: unknown, limit = MAX_PATH_LEN): string {
	const raw = cleanString(value).replace(/\\/g, '/');
	if (!raw) return '';
	if (limit <= 1 || raw.length <= limit) return raw;

	const segments = raw.split('/').filter(Boolean);
	if (segments.length <= 1) {
		return `${raw.slice(0, limit - 1)}…`;
	}

	let tail = segments[segments.length - 1];
	for (let i = segments.length - 2; i >= 0; i -= 1) {
		const candidate = `${segments[i]}/${tail}`;
		if (candidate.length + 2 > limit) {
			break;
		}
		tail = candidate;
	}

	if (tail.length + 2 <= limit) {
		return `…/${tail}`;
	}
	return `…${raw.slice(-(limit - 1))}`;
}

export function parseMemoryDate(value: unknown): Date | null {
	if (value === null || value === undefined || value === '') return null;
	if (typeof value === 'boolean') return null;

	const asNumber = Number(value);
	if (Number.isFinite(asNumber) && String(value).trim() !== '') {
		const millis = Math.abs(asNumber) >= 1e12 ? asNumber : asNumber * 1000;
		const date = new Date(millis);
		return Number.isNaN(date.valueOf()) ? null : date;
	}

	const date = new Date(String(value));
	return Number.isNaN(date.valueOf()) ? null : date;
}

export function formatMemoryDate(memory: ProvenanceMemory): string | null {
	const metadata = memory.metadata ?? {};
	const raw = metadata.recorded_at ?? metadata.updated_at ?? metadata.created_at;
	const date = parseMemoryDate(raw);
	if (!date) return null;
	return date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
}

function shortRef(value: unknown, length = 6): string {
	const cleaned = cleanString(value).replace(/^#+/, '');
	if (!cleaned) return '';
	return `#${cleaned.slice(0, length)}`;
}

function formatRepoLocation(repoRaw: string, pathRaw: string): string {
	const repo = clipText(repoRaw, MAX_REPO_LEN);
	if (!repo) return '';
	const relPath = cleanString(pathRaw).replace(/^\/+/, '');
	if (!relPath) return repo;
	const clippedPath = clipPath(relPath, Math.max(20, MAX_PATH_LEN - Math.min(repo.length, 24)));
	return `${repo}:${clippedPath}`;
}

function isRedundantSource(source: string, category: string, hasSpecificLocator: boolean): boolean {
	if (!hasSpecificLocator) return false;
	const aliases = CATEGORY_SOURCE_ALIASES[category];
	return Boolean(aliases?.has(source.toLowerCase()));
}

function isDuplicateProject(project: string, repo: string): boolean {
	if (!project || !repo) return false;
	const projectLower = project.toLowerCase();
	const repoLower = repo.replace(/\/+$/, '').toLowerCase();
	if (projectLower === repoLower) return true;
	const slashIndex = repoLower.lastIndexOf('/');
	return slashIndex !== -1 && projectLower === repoLower.slice(slashIndex + 1);
}

export function provenanceTokens(memory: ProvenanceMemory): string[] {
	const metadata = memory.metadata ?? {};
	const category = cleanString(memory.category).toLowerCase();
	const tokens: string[] = [];
	const seenTokens = new Set<string>();
	const seenOrigins = new Set<string>();

	const pushToken = (token: string) => {
		const normalized = token.trim();
		if (!normalized) return;
		const key = normalized.toLowerCase();
		if (seenTokens.has(key)) return;
		seenTokens.add(key);
		tokens.push(normalized);
	};

	const kind = clipText(metadata.memory_kind ?? metadata.kind, MAX_TOKEN_LEN);
	if (kind) {
		pushToken(kind);
	}

	const repo = cleanString(metadata.repo) || cleanString(metadata.repository);
	const project = cleanString(metadata.project);
	const repoPath = cleanString(metadata.path);
	const filePath = cleanString(metadata.file_path);
	const sender = cleanString(metadata.sender);
	const source = cleanString(metadata.source ?? metadata.plugin);
	const createdBy = cleanString(metadata.created_by);

	let hasSpecificLocator = false;
	let emittedRepo = '';

	if (category === 'code') {
		if (repo) {
			hasSpecificLocator = true;
			emittedRepo = repo;
			seenOrigins.add(repo.toLowerCase());
			pushToken(`repo: ${formatRepoLocation(repo, repoPath)}`);
		} else if (filePath) {
			hasSpecificLocator = true;
			pushToken(`file: ${clipPath(filePath, MAX_PATH_LEN)}`);
		}
	} else if (category === 'emails') {
		if (sender) {
			hasSpecificLocator = true;
			seenOrigins.add(sender.toLowerCase());
			pushToken(`from: ${clipText(sender, MAX_SENDER_LEN)}`);
		}
	} else if (category === 'obsidian' || category === 'documents') {
		if (filePath) {
			hasSpecificLocator = true;
			pushToken(`file: ${clipPath(filePath, MAX_PATH_LEN)}`);
		}
	} else {
		if (repo) {
			hasSpecificLocator = true;
			emittedRepo = repo;
			seenOrigins.add(repo.toLowerCase());
			pushToken(`repo: ${formatRepoLocation(repo, repoPath)}`);
		}
		if (filePath) {
			hasSpecificLocator = true;
			pushToken(`file: ${clipPath(filePath, MAX_PATH_LEN)}`);
		}
		if (sender) {
			hasSpecificLocator = true;
			seenOrigins.add(sender.toLowerCase());
			pushToken(`from: ${clipText(sender, MAX_SENDER_LEN)}`);
		}
	}

	if (project && !seenOrigins.has(project.toLowerCase()) && !isDuplicateProject(project, emittedRepo)) {
		seenOrigins.add(project.toLowerCase());
		pushToken(`project: ${clipText(project, MAX_TOKEN_LEN)}`);
	}

	if (source && !seenOrigins.has(source.toLowerCase()) && !isRedundantSource(source, category, hasSpecificLocator)) {
		seenOrigins.add(source.toLowerCase());
		pushToken(`source: ${clipText(source, MAX_TOKEN_LEN)}`);
	}

	if (createdBy && !seenOrigins.has(createdBy.toLowerCase())) {
		seenOrigins.add(createdBy.toLowerCase());
		pushToken(`by: ${clipText(createdBy, MAX_TOKEN_LEN)}`);
	}

	// Include secondary locators if present on non-matching categories (e.g. code file_path or email attachment)
	if (category === 'code' && !repo && !filePath && repoPath) {
		pushToken(`file: ${clipPath(repoPath, MAX_PATH_LEN)}`);
	}

	const formatLinkedRef = (idValue: unknown, linkedCategoryValue: unknown): string => {
		const ref = shortRef(idValue, 6);
		if (!ref) return '';
		const linkedCategory = cleanString(linkedCategoryValue).toLowerCase();
		if (linkedCategory && category && linkedCategory !== category) {
			return `${linkedCategory}/${ref}`;
		}
		return ref;
	};

	const supersedes = formatLinkedRef(metadata.supersedes_id, metadata.supersedes_category);
	if (supersedes) {
		pushToken(`supersedes: ${supersedes}`);
	}

	const supersededBy = formatLinkedRef(metadata.superseded_by_id, metadata.superseded_by_category);
	if (supersededBy) {
		pushToken(`superseded by: ${supersededBy}`);
	}

	const validRelatedCount = parseRelatedLinks(memory).filter((link) => link.href !== null).length;
	if (validRelatedCount > 0) {
		pushToken(`related: ${validRelatedCount}`);
	}

	const status =
		cleanString(memory.lifecycle_status).toLowerCase() ||
		cleanString(metadata.lifecycle_status).toLowerCase() ||
		'active';
	if (status === 'expired') {
		pushToken('expired');
	} else if (status === 'active') {
		const reason = clipText(cleanString(metadata.restore_reason), MAX_REASON_LEN);
		if (reason) {
			const actor = clipText(
				cleanString(metadata.restored_by) || cleanString(metadata.modified_by),
				MAX_TOKEN_LEN
			);
			if (actor) {
				pushToken(`restored by ${actor}: ${reason}`);
			} else {
				pushToken(`restored: ${reason}`);
			}
		}
	} else {
		const actorKey = status === 'forgotten' ? 'forgotten_by' : 'archived_by';
		const actor = clipText(
			// 'superseded' is derived, not a recorded transition: never credit the last editor.
			cleanString(metadata[actorKey]) ||
				(status === 'superseded' ? '' : cleanString(metadata.modified_by)),
			MAX_TOKEN_LEN
		);
		const rawReason =
			status === 'forgotten'
				? cleanString(metadata.forget_reason) || cleanString(metadata.archive_reason)
				: cleanString(metadata.archive_reason) || cleanString(metadata.forget_reason);
		const reason = clipText(rawReason, MAX_REASON_LEN);

		if (actor && reason) {
			pushToken(`${status} by ${actor}: ${reason}`);
		} else if (reason) {
			pushToken(`${status}: ${reason}`);
		} else if (actor) {
			pushToken(`${status} by ${actor}`);
		}
	}

	return tokens;
}

export function formatProvenance(memory: ProvenanceMemory): string {
	return provenanceTokens(memory).join(' · ');
}
