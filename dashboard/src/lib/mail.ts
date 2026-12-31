import { memoryHref } from './memory-reader.ts';

export const MAIL_DEFAULT_FOLDER = 'INBOX';
export const MAIL_DEFAULT_LIMIT = 20;
export const MAIL_MAX_LIMIT = 50;
export const MAIL_HISTORY_LIMIT = 20;

export type MailFlagName = 'seen' | 'flagged';

export type MailMessageDelta =
	| {
			kind: 'remove';
			account: string;
			memory_id: string;
	  }
	| {
			kind: 'flag';
			account: string;
			memory_id: string;
			flag: MailFlagName;
			enabled: boolean;
	  };

export type MailMessage = {
	memory_id: string | null;
	uid: number | null;
	subject: string;
	sender: string;
	date: string | null;
	dateLabel: string | null;
	flags: string[];
	href: string | null;
	isIndexed: boolean;
};

export type MailListResult = {
	messages: MailMessage[];
	next_before_uid: string | number | null;
};

export type MailHistoryAction = {
	action_id: string;
	action: string;
	account: string;
	status: string;
	created_at: string | null;
	createdLabel: string | null;
	undoable: boolean;
	actor: string;
	draft_id: string;
	memory_id: string;
};

export type MailPreview = {
	reply_to_id?: string;
	reply_unavailable?: boolean;
	to: string;
	subject: string;
	body: string;
	version: string;
	draft_id: string;
};

export type MailWriteResult = {
	status: string | null;
	action_id: string | null;
	draft_id: string | null;
	version: string | null;
};

export type MailPageParams = {
	account: string | null;
	folder: string;
	limit: number;
	before_uid: string | number | null;
	draft_id: string;
	reply_to_id: string;
	to: string;
	subject: string;
};

export type MailComposeInitial = {
	to: string;
	subject: string;
	body: string;
	reply_to_id: string;
	draft_id: string;
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === 'object' && value !== null && !Array.isArray(value);

const asRecord = (value: unknown): Record<string, unknown> => (isRecord(value) ? value : {});

const asString = (value: unknown): string =>
	typeof value === 'string' ? value : value === null || value === undefined ? '' : String(value);

const clean = (value: unknown, max = 2000): string =>
	asString(value).replace(/[\r\n]+/g, ' ').trim().slice(0, max);

const cursor = (value: unknown) =>
	typeof value === 'string' && value.startsWith('gmail:') && value.length <= 1030
		? value : positiveInt(value);

const positiveInt = (value: unknown): number | null => {
	const num = typeof value === 'number' ? value : Number(asString(value).trim());
	return Number.isFinite(num) && Number.isInteger(num) && num > 0 ? num : null;
};

export function parseMailLimit(value: unknown): number {
	const raw = asString(value).trim();
	if (raw === '') return MAIL_DEFAULT_LIMIT;
	const num = Number(raw);
	if (!Number.isFinite(num)) return MAIL_DEFAULT_LIMIT;
	return Math.min(MAIL_MAX_LIMIT, Math.max(1, Math.floor(num)));
}

export function parseMailParams(searchParams: { get(name: string): string | null }): MailPageParams {
	const account = clean(searchParams.get('account'), 200);
	const folder = clean(searchParams.get('folder'), 200) || MAIL_DEFAULT_FOLDER;
	return {
		account: account || null,
		folder,
		limit: parseMailLimit(searchParams.get('limit') ?? ''),
		before_uid: cursor(searchParams.get('before_uid')),
		draft_id: clean(searchParams.get('draft_id'), 1024),
		reply_to_id: clean(searchParams.get('reply_to_id'), 500),
		to: clean(searchParams.get('to'), 254),
		subject: clean(searchParams.get('subject'), 500)
	};
}

export function isDraftsFolder(folder: unknown): boolean {
	const normalized = clean(folder, 200).toLowerCase();
	return (
		normalized === 'drafts' ||
		normalized === 'draft' ||
		normalized.endsWith('/drafts') ||
		normalized.endsWith('.drafts')
	);
}

export function isAllMailFolder(folder: unknown): boolean {
	const normalized = clean(folder, 200).toLowerCase();
	return (
		normalized === 'all mail' ||
		normalized.endsWith('/all mail') ||
		normalized.endsWith('.all mail')
	);
}

export function isArchiveFolder(folder: unknown): boolean {
	const normalized = clean(folder, 200).toLowerCase();
	return (
		normalized === 'archive' ||
		normalized === 'archives' ||
		normalized.endsWith('/archive') ||
		normalized.endsWith('.archive') ||
		normalized.endsWith('/archives') ||
		normalized.endsWith('.archives') ||
		isAllMailFolder(normalized)
	);
}

export function isSameMailFolder(a: unknown, b: unknown): boolean {
	const left = clean(a, 200).toLowerCase();
	const right = clean(b, 200).toLowerCase();
	return Boolean(left && right && left === right);
}

export function applyMailMessageDeltas(
	messages: MailMessage[],
	deltas: MailMessageDelta[],
	account: string | null
): MailMessage[] {
	if (!deltas.length) return messages;
	let current = messages;
	for (const delta of deltas) {
		if (account && delta.account && delta.account !== account) continue;
		if (delta.kind === 'remove') {
			current = current.filter((message) => message.memory_id !== delta.memory_id);
		} else if (delta.kind === 'flag') {
			current = current.map((message) => {
				if (message.memory_id !== delta.memory_id) return message;
				const nextFlags = delta.enabled
					? message.flags.includes(delta.flag)
						? message.flags
						: [...message.flags, delta.flag]
					: message.flags.filter((f) => f !== delta.flag);
				return { ...message, flags: nextFlags };
			});
		}
	}
	return current;
}

export function normalizeFlag(flag: unknown): string {
	return asString(flag).trim().toLowerCase().replace(/^\\+/, '');
}

export function normalizeFlags(value: unknown): string[] {
	if (!Array.isArray(value)) return [];
	return [...new Set(value.map(normalizeFlag).filter(Boolean))];
}

export function formatMailDate(value: unknown): string | null {
	if (value === null || value === undefined || value === '') return null;
	const raw = typeof value === 'string' ? value.trim() : value;
	if (!raw) return null;
	const date = new Date(raw as string);
	if (Number.isNaN(date.valueOf())) return typeof raw === 'string' ? raw.slice(0, 80) : null;
	return date.toLocaleDateString('en-US', {
		month: 'short',
		day: 'numeric',
		year: 'numeric',
		hour: 'numeric',
		minute: '2-digit',
		timeZone: 'UTC'
	});
}

export function normalizeAccounts(raw: unknown): string[] {
	const record = asRecord(raw);
	const list = Array.isArray(raw) ? raw : Array.isArray(record.accounts) ? record.accounts : [];
	return [...new Set(list.map((item) => clean(item, 200)).filter(Boolean))];
}

export function normalizeMailMessage(raw: unknown): MailMessage | null {
	const record = asRecord(raw);
	const uid = positiveInt(record.uid);
	const memoryId = clean(record.memory_id, 500) || null;
	const flags = Array.isArray(record.flags) ? normalizeFlags(record.flags) : [];
	const dateRaw = typeof record.date === 'string' && record.date.trim() ? record.date : null;
	return {
		memory_id: memoryId,
		uid,
		subject: clean(record.subject, 500) || '(no subject)',
		sender: clean(record.sender, 300),
		date: dateRaw,
		dateLabel: formatMailDate(record.date),
		flags,
		href: memoryId ? memoryHref('emails', memoryId) : null,
		isIndexed: Boolean(memoryId)
	};
}

export function normalizeList(raw: unknown): MailListResult {
	const record = asRecord(raw);
	const messages = (Array.isArray(record.messages) ? record.messages : [])
		.map(normalizeMailMessage)
		.filter((message): message is MailMessage => message !== null);
	return {
		messages,
		next_before_uid: cursor(record.next_before_uid)
	};
}

export function normalizeHistory(raw: unknown): MailHistoryAction[] {
	const record = asRecord(raw);
	const list = Array.isArray(record.actions) ? record.actions : Array.isArray(raw) ? raw : [];
	return list
		.map((item) => {
			const entry = asRecord(item);
			const created = typeof entry.created_at === 'string' && entry.created_at.trim() ? entry.created_at : null;
			return {
				action_id: clean(entry.action_id, 500),
				action: clean(entry.action, 100) || 'action',
				account: clean(entry.account, 200),
				status: clean(entry.status, 100) || 'unknown',
				created_at: created,
				createdLabel: formatMailDate(entry.created_at),
				actor: clean(entry.actor, 100),
				draft_id: clean(entry.draft_id, 1024),
				memory_id: clean(entry.memory_id, 32),
				undoable: entry.undoable === true
			};
		})
		.filter((action) => Boolean(action.action_id));
}

export function normalizeHistoryEntry(raw: unknown): MailHistoryAction | null {
	return normalizeHistory([raw])[0] ?? null;
}

const TRIAGE_HISTORY_ACTIONS = new Set(['archive', 'move', 'flag']);

export function prependHistoryAction(
	history: MailHistoryAction[],
	entry: MailHistoryAction | null | undefined,
	limit = MAIL_HISTORY_LIMIT
): MailHistoryAction[] {
	if (!entry || !entry.action_id) return history.slice(0, limit);
	const supersedesTarget =
		TRIAGE_HISTORY_ACTIONS.has(entry.action) && Boolean(entry.account) && Boolean(entry.memory_id);
	const deduped = history
		.filter((item) => item.action_id !== entry.action_id)
		.map((item) =>
			supersedesTarget &&
			item.undoable &&
			item.account === entry.account &&
			item.memory_id === entry.memory_id
				? { ...item, undoable: false }
				: item
		);
	return [entry, ...deduped].slice(0, limit);
}

export function normalizePreview(raw: unknown): MailPreview {
	const record = asRecord(raw);
	return {
		to: asString(record.to),
		subject: asString(record.subject),
		body: asString(record.body),
		version: clean(record.version, 1024),
		draft_id: clean(record.draft_id, 1024),
		...(record.reply_to_id ? { reply_to_id: clean(record.reply_to_id, 32) } : {}),
		...(record.reply_unavailable === true ? { reply_unavailable: true } : {})
	};
}

export function normalizeWriteResult(raw: unknown): MailWriteResult {
	const record = asRecord(raw);
	return {
		status: clean(record.status, 100) || null,
		action_id: clean(record.action_id, 500) || null,
		draft_id: clean(record.draft_id, 1024) || null,
		version: clean(record.version, 1024) || null
	};
}

export function isSingleEmailAddress(value: string): boolean {
	const trimmed = value.trim();
	if (!trimmed || trimmed.length > 254 || /[\r\n,;<>]/.test(trimmed) || /\s/.test(trimmed)) return false;
	return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(trimmed);
}

export function validateDraftInput(input: { to: string; subject: string; body: string }): string | null {
	if (!isSingleEmailAddress(input.to)) return 'Enter exactly one recipient email address.';
	if (!input.subject.trim()) return 'Subject is required.';
	if (!input.body.trim()) return 'Message body is required.';
	return null;
}

export function extractEmailAddress(value: string): string {
	const match = value.match(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/i);
	return match ? match[0] : '';
}

export function replySubject(subject: string): string {
	const trimmed = subject.trim() || '(no subject)';
	return /^re:/i.test(trimmed) ? trimmed : `Re: ${trimmed}`;
}

export function newMailRequestId(prefix = 'mail'): string {
	const cryptoObj = globalThis.crypto;
	const unique =
		cryptoObj && typeof cryptoObj.randomUUID === 'function'
			? cryptoObj.randomUUID()
			: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
	return `${prefix}-${unique}`;
}

type HrefParams = Partial<MailPageParams> & { account?: string | null };

export function mailHref(params: HrefParams): string {
	const query = new URLSearchParams();
	if (params.account) query.set('account', params.account);
	if (params.folder && params.folder !== MAIL_DEFAULT_FOLDER) query.set('folder', params.folder);
	if (params.limit !== undefined && params.limit !== MAIL_DEFAULT_LIMIT) query.set('limit', String(params.limit));
	if (params.before_uid) query.set('before_uid', String(params.before_uid));
	if (params.draft_id) query.set('draft_id', params.draft_id);
	const suffix = query.toString();
	return suffix ? `/mail?${suffix}` : '/mail';
}

export function nextPageHref(params: MailPageParams, nextBeforeUid: string | number | null): string | null {
	if (!nextBeforeUid) return null;
	return mailHref({ ...params, before_uid: nextBeforeUid });
}

export function firstPageHref(params: MailPageParams): string {
	return mailHref({ ...params, before_uid: null, draft_id: '' });
}

export function replyHrefForMessage(message: MailMessage, params: MailPageParams): string | null {
	if (!message.memory_id) return null;
	const query = new URLSearchParams();
	if (params.account) query.set('account', params.account);
	if (params.folder && params.folder !== MAIL_DEFAULT_FOLDER) query.set('folder', params.folder);
	if (params.limit !== MAIL_DEFAULT_LIMIT) query.set('limit', String(params.limit));
	query.set('reply_to_id', message.memory_id);
	const to = extractEmailAddress(message.sender);
	if (to) query.set('to', to);
	query.set('subject', replySubject(message.subject));
	return `/mail?${query.toString()}#compose`;
}

/* ── Gateway payload builders (POST /v1/mail/{action}) ─────────────────── */

export function accountsPayload(): Record<string, unknown> {
	return {};
}

export function listPayload(params: { account: string; folder: string; limit: number; before_uid?: string | number | null }): Record<string, unknown> {
	return {
		account: params.account,
		folder: params.folder || MAIL_DEFAULT_FOLDER,
		limit: parseMailLimit(params.limit),
		...(params.before_uid ? { before_uid: params.before_uid } : {})
	};
}

export function draftPayload(input: {
	account: string;
	request_id: string;
	to: string;
	subject: string;
	body: string;
	reply_to_id?: string;
	draft_id?: string;
}): Record<string, unknown> {
	return {
		account: input.account,
		request_id: input.request_id,
		to: input.to.trim(),
		subject: input.subject.trim(),
		body: input.body,
		...(input.reply_to_id?.trim() ? { reply_to_id: input.reply_to_id.trim() } : {}),
		...(input.draft_id?.trim() ? { draft_id: input.draft_id.trim() } : {})
	};
}

export function archivePayload(input: { account: string; request_id: string; memory_id: string }): Record<string, unknown> {
	return { account: input.account, request_id: input.request_id, memory_id: input.memory_id };
}

export function movePayload(input: {
	account: string;
	request_id: string;
	memory_id: string;
	folder: string;
}): Record<string, unknown> {
	return {
		account: input.account,
		request_id: input.request_id,
		memory_id: input.memory_id,
		folder: input.folder.trim()
	};
}

export function flagPayload(input: {
	account: string;
	request_id: string;
	memory_id: string;
	flag: MailFlagName;
	enabled: boolean;
}): Record<string, unknown> {
	return {
		account: input.account,
		request_id: input.request_id,
		memory_id: input.memory_id,
		flag: input.flag,
		enabled: input.enabled
	};
}

export function historyPayload(input: { account?: string | null; limit?: number }): Record<string, unknown> {
	return {
		...(input.account?.trim() ? { account: input.account.trim() } : {}),
		limit: parseMailLimit(input.limit ?? MAIL_HISTORY_LIMIT)
	};
}

export function undoPayload(input: { account: string; request_id: string; action_id: string }): Record<string, unknown> {
	return { account: input.account, request_id: input.request_id, action_id: input.action_id };
}

export function sendPayload(input: {
	account: string;
	request_id: string;
	draft_id: string;
	version: string;
}): Record<string, unknown> {
	return {
		account: input.account,
		request_id: input.request_id,
		draft_id: input.draft_id,
		version: input.version
	};
}

export function previewPayload(input: { account: string; draft_id: string }): Record<string, unknown> {
	return { account: input.account, draft_id: input.draft_id };
}
