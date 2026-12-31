import { fail, isHttpError } from '@sveltejs/kit';
import { mailGateway } from '$lib/server/gateway';
import { loadMailPage, mailErrorDetail, type MailPost } from '$lib/server/mail';
import {
	archivePayload,
	draftPayload,
	flagPayload,
	movePayload,
	newMailRequestId,
	normalizeHistoryEntry,
	normalizePreview,
	normalizeWriteResult,
	previewPayload,
	sendPayload,
	undoPayload,
	validateDraftInput,
	type MailFlagName,
	type MailWriteResult
} from '$lib/mail';
import type { Actions, PageServerLoad } from './$types';

const post: MailPost = async (action, payload) =>
	mailGateway<unknown>(`/v1/mail/${action}`, {
		method: 'POST',
		timeoutMs: 25_000,
		body: JSON.stringify(payload)
	});

let lastDefaultAccount: string | null = null;

export const load: PageServerLoad = async (event) => {
	event.depends?.('app:mail');
	// Defense in depth alongside the hook: mail pages/data are never cached.
	event.setHeaders?.({
		'cache-control': 'private, no-store',
		'referrer-policy': 'no-referrer',
		'x-content-type-options': 'nosniff'
	});
	const data = await loadMailPage(post, event.url.searchParams, {
		defaultAccountHint: lastDefaultAccount
	});
	if (data.accounts.length > 0) {
		lastDefaultAccount = data.accounts[0];
	} else if (!data.backendError) {
		lastDefaultAccount = null;
	}
	return { ...data, nonce: newMailRequestId() };
};

type DraftValues = {
	account: string;
	to: string;
	subject: string;
	body: string;
	reply_to_id: string;
	draft_id: string;
};

function failFromError(
	operation: string,
	cause: unknown,
	values?: DraftValues,
	nextRequestId?: string
) {
	if (isHttpError(cause)) {
		const status = cause.status >= 400 && cause.status < 600 ? cause.status : 502;
		return fail(status, {
			operation,
			error: true,
			message: mailErrorDetail(cause),
			...(values ? { values } : {}),
			...(nextRequestId ? { nextRequestId } : {})
		});
	}
	return fail(502, {
		operation,
		error: true,
		message: 'Mail service is temporarily unavailable. Please try again in a moment.',
		...(values ? { values } : {}),
		...(nextRequestId ? { nextRequestId } : {})
	});
}

function writeFields(raw: unknown) {
	const result = normalizeWriteResult(raw);
	return {
		status: result.status,
		action_id: result.action_id,
		draft_id: result.draft_id,
		version: result.version
	};
}

function triageHistoryEntry(
	action: 'archive' | 'move' | 'flag',
	account: string,
	memory_id: string,
	result: MailWriteResult
) {
	if (!result.action_id) return null;
	return normalizeHistoryEntry({
		action_id: result.action_id,
		action,
		account,
		status: result.status ?? 'completed',
		created_at: new Date().toISOString(),
		undoable: true,
		actor: 'dashboard',
		memory_id
	});
}

const required = (input: FormData, name: string) => String(input.get(name) ?? '').trim();

export const actions: Actions = {
	archive: async ({ request }) => {
		const input = await request.formData();
		const account = required(input, 'account');
		const memory_id = required(input, 'memory_id');
		if (!account || !memory_id) {
			return fail(400, { operation: 'archive', error: true, message: 'Account and message are required.' });
		}
		try {
			const raw = await post(
				'archive',
				archivePayload({ account, request_id: required(input, 'request_id') || newMailRequestId('mail-archive'), memory_id })
			);
			const result = normalizeWriteResult(raw);
			return {
				operation: 'archive',
				message: 'Message archived.',
				status: result.status,
				action_id: result.action_id,
				draft_id: result.draft_id,
				version: result.version,
				account,
				memory_id,
				nextRequestId: newMailRequestId('mail-archive'),
				historyEntry: triageHistoryEntry('archive', account, memory_id, result)
			};
		} catch (cause) {
			return failFromError('archive', cause, undefined, newMailRequestId('mail-archive'));
		}
	},

	move: async ({ request }) => {
		const input = await request.formData();
		const account = required(input, 'account');
		const memory_id = required(input, 'memory_id');
		const folder = required(input, 'folder');
		if (!account || !memory_id || !folder) {
			return fail(400, {
				operation: 'move',
				error: true,
				message: 'Account, message, and destination folder are required.'
			});
		}
		try {
			const raw = await post(
				'move',
				movePayload({
					account,
					request_id: required(input, 'request_id') || newMailRequestId('mail-move'),
					memory_id,
					folder
				})
			);
			const result = normalizeWriteResult(raw);
			return {
				operation: 'move',
				message: `Message moved to ${folder}.`,
				status: result.status,
				action_id: result.action_id,
				draft_id: result.draft_id,
				version: result.version,
				account,
				memory_id,
				folder,
				nextRequestId: newMailRequestId('mail-move'),
				historyEntry: triageHistoryEntry('move', account, memory_id, result)
			};
		} catch (cause) {
			return failFromError('move', cause, undefined, newMailRequestId('mail-move'));
		}
	},

	flag: async ({ request }) => {
		const input = await request.formData();
		const account = required(input, 'account');
		const memory_id = required(input, 'memory_id');
		const flag = required(input, 'flag');
		const enabledRaw = required(input, 'enabled');
		if (!account || !memory_id) {
			return fail(400, { operation: 'flag', error: true, message: 'Account and message are required.' });
		}
		if (flag !== 'seen' && flag !== 'flagged') {
			return fail(400, { operation: 'flag', error: true, message: 'Flag must be seen or flagged.' });
		}
		if (enabledRaw !== 'true' && enabledRaw !== 'false') {
			return fail(400, { operation: 'flag', error: true, message: 'Flag state is required.' });
		}
		try {
			const enabled = enabledRaw === 'true';
			const raw = await post(
				'flag',
				flagPayload({
					account,
					request_id: required(input, 'request_id') || newMailRequestId('mail-flag'),
					memory_id,
					flag: flag as MailFlagName,
					enabled
				})
			);
			const result = normalizeWriteResult(raw);
			return {
				operation: 'flag',
				message: `${flag === 'seen' ? 'Seen' : 'Flagged'} ${enabled ? 'set' : 'cleared'}.`,
				status: result.status,
				action_id: result.action_id,
				draft_id: result.draft_id,
				version: result.version,
				account,
				memory_id,
				flag: flag as MailFlagName,
				enabled,
				nextRequestId: newMailRequestId('mail-flag'),
				historyEntry: triageHistoryEntry('flag', account, memory_id, result)
			};
		} catch (cause) {
			return failFromError('flag', cause, undefined, newMailRequestId('mail-flag'));
		}
	},

	draft: async ({ request }) => {
		const input = await request.formData();
		const values: DraftValues = {
			account: required(input, 'account'),
			to: required(input, 'to'),
			subject: required(input, 'subject'),
			body: String(input.get('body') ?? ''),
			reply_to_id: required(input, 'reply_to_id'),
			draft_id: required(input, 'draft_id')
		};
		if (!values.account) {
			return fail(400, {
				operation: 'draft',
				error: true,
				message: 'Choose an account for this draft.',
				values
			});
		}
		const validationError = validateDraftInput(values);
		if (validationError) {
			return fail(400, { operation: 'draft', error: true, message: validationError, values });
		}
		try {
			const raw = await post(
				'draft',
				draftPayload({
					account: values.account,
					request_id: required(input, 'request_id') || newMailRequestId('mail-draft'),
					to: values.to,
					subject: values.subject,
					body: values.body,
					reply_to_id: values.reply_to_id,
					draft_id: values.draft_id
				})
			);
			const result = normalizeWriteResult(raw);
			const draft_id = result.draft_id ?? values.draft_id;
			const historyEntry = result.action_id
				? normalizeHistoryEntry({
						action_id: result.action_id,
						action: 'draft',
						account: values.account,
						status: result.status ?? 'completed',
						created_at: new Date().toISOString(),
						undoable: false,
						actor: 'dashboard',
						draft_id,
						memory_id: values.reply_to_id
					})
				: null;
			return {
				operation: 'draft',
				message: values.draft_id ? 'Draft updated.' : 'Draft saved.',
				status: result.status,
				action_id: result.action_id,
				nextRequestId: newMailRequestId('mail-draft'),
				historyEntry,
				draft: {
					draft_id,
					version: result.version ?? '',
					account: values.account
				},
				values
			};
		} catch (cause) {
			return failFromError('draft', cause, values, newMailRequestId('mail-draft'));
		}
	},

	preview: async ({ request }) => {
		const input = await request.formData();
		const account = required(input, 'account');
		const draft_id = required(input, 'draft_id');
		if (!account || !draft_id) {
			return fail(400, {
				operation: 'preview',
				error: true,
				message: 'Account and draft ID are required to preview.'
			});
		}
		try {
			const raw = await post('preview', previewPayload({ account, draft_id }));
			const preview = normalizePreview(raw);
			return {
				operation: 'preview',
				message: 'Draft preview loaded.',
				preview: preview.draft_id ? preview : { ...preview, draft_id },
				previewAccount: account
			};
		} catch (cause) {
			return failFromError('preview', cause);
		}
	},

	send: async ({ request }) => {
		const input = await request.formData();
		const account = required(input, 'account');
		const draft_id = required(input, 'draft_id');
		const version = required(input, 'version');
		const confirmed = input.get('confirm_send');
		// Sending is dashboard-only and requires an explicit human confirmation
		// on this form; there is no model/agent-controlled approval path.
		if (confirmed !== 'on' && confirmed !== 'true') {
			return fail(400, {
				operation: 'send',
				error: true,
				message: 'Confirm sending this exact draft version before sending.'
			});
		}
		if (!account || !draft_id || !version) {
			return fail(400, {
				operation: 'send',
				error: true,
				message: 'Account, draft ID, and draft version are required to send.'
			});
		}
		try {
			const raw = await post(
				'send',
				sendPayload({
					account,
					request_id: required(input, 'request_id') || newMailRequestId('mail-send'),
					draft_id,
					version
				})
			);
			const retained = (raw as { draft_retained?: boolean })?.draft_retained;
			const message = retained ? 'Message sent. A copy remains in Drafts. Do not resend it.' : 'Draft sent.';
			return { operation: 'send', message, ...writeFields(raw) };
		} catch (cause) {
			return failFromError('send', cause);
		}
	},

	undo: async ({ request }) => {
		const input = await request.formData();
		const account = required(input, 'account');
		const action_id = required(input, 'action_id');
		if (!account || !action_id) {
			return fail(400, { operation: 'undo', error: true, message: 'Account and action are required.' });
		}
		try {
			const raw = await post(
				'undo',
				undoPayload({ account, request_id: required(input, 'request_id') || newMailRequestId('mail-undo'), action_id })
			);
			return { operation: 'undo', message: 'Action undone.', ...writeFields(raw) };
		} catch (cause) {
			return failFromError('undo', cause);
		}
	}
};
