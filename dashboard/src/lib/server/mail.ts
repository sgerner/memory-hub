import {
	MAIL_HISTORY_LIMIT,
	accountsPayload,
	historyPayload,
	listPayload,
	normalizeAccounts,
	normalizeHistory,
	normalizeList,
	normalizePreview,
	parseMailParams,
	previewPayload,
	type MailComposeInitial,
	type MailHistoryAction,
	type MailMessage,
	type MailPageParams,
	type MailPreview
} from '../mail.ts';

export type MailPost = (action: string, payload: Record<string, unknown>) => Promise<unknown>;

export type LoadMailPageOptions = {
	defaultAccountHint?: string | null;
};

export type MailPageData = {
	accounts: string[];
	account: string | null;
	folder: string;
	limit: number;
	before_uid: string | number | null;
	messages: MailMessage[];
	next_before_uid: string | number | null;
	history: MailHistoryAction[];
	preview: MailPreview | null;
	previewError: string | null;
	backendError: string | null;
	compose: MailComposeInitial;
};

type AccountDataResults = {
	listResult: PromiseSettledResult<unknown>;
	historyResult: PromiseSettledResult<unknown>;
	previewResult: PromiseSettledResult<unknown> | null;
};

function errorDetail(cause: unknown): string {
	const record = (typeof cause === 'object' && cause !== null ? cause : {}) as {
		body?: { message?: unknown };
		message?: unknown;
	};
	const raw = record.body?.message ?? record.message;
	const text = typeof raw === 'string' ? raw.replace(/\s+/g, ' ').trim().slice(0, 300) : '';
	return text || 'Mail is temporarily unavailable. Please try again in a moment.';
}

const emptyCompose = (params: MailPageParams): MailComposeInitial => ({
	to: params.to,
	subject: params.subject,
	body: '',
	reply_to_id: params.reply_to_id,
	draft_id: params.draft_id
});

async function fetchAccountData(
	post: MailPost,
	account: string,
	params: MailPageParams
): Promise<AccountDataResults> {
	const requests: Array<Promise<unknown>> = [
		post(
			'list',
			listPayload({
				account,
				folder: params.folder,
				limit: params.limit,
				before_uid: params.before_uid
			})
		),
		post('history', historyPayload({ account, limit: MAIL_HISTORY_LIMIT }))
	];
	if (params.draft_id) {
		requests.push(post('preview', previewPayload({ account, draft_id: params.draft_id })));
	}
	const [listResult, historyResult, previewResult] = await Promise.allSettled(requests);
	return {
		listResult,
		historyResult,
		previewResult: params.draft_id ? previewResult : null
	};
}

/**
 * Loads /mail data through the injected mail poster (the route wires it to
 * the mail-admin gateway helper). Accounts are authoritative; list/history
 * failures degrade to an error banner instead of breaking the whole page.
 */
export async function loadMailPage(
	post: MailPost,
	searchParams: { get(name: string): string | null },
	options?: LoadMailPageOptions
): Promise<MailPageData> {
	const params = parseMailParams(searchParams);
	const base: MailPageData = {
		accounts: [],
		account: null,
		folder: params.folder,
		limit: params.limit,
		before_uid: params.before_uid,
		messages: [],
		next_before_uid: null,
		history: [],
		preview: null,
		previewError: null,
		backendError: null,
		compose: emptyCompose(params)
	};

	const speculativeAccount = params.account || options?.defaultAccountHint?.trim() || null;

	let accounts: string[];
	let speculative: Promise<AccountDataResults | null> | null = null;
	try {
		const accountsPromise = post('accounts', accountsPayload());
		if (speculativeAccount) {
			speculative = fetchAccountData(post, speculativeAccount, params).catch(() => null);
		}
		accounts = normalizeAccounts(await accountsPromise);
	} catch (cause) {
		await speculative;
		return { ...base, backendError: errorDetail(cause) };
	}

	const account =
		params.account && accounts.includes(params.account) ? params.account : (accounts[0] ?? null);
	base.accounts = accounts;
	base.account = account;

	if (!account) {
		try {
			base.history = normalizeHistory(
				await post('history', historyPayload({ limit: MAIL_HISTORY_LIMIT }))
			);
		} catch {
			// No accounts configured: history is best-effort only.
		}
		if (params.draft_id) base.previewError = 'Select an account before previewing a draft.';
		return base;
	}

	const { listResult, historyResult, previewResult } =
		speculative && speculativeAccount && account === speculativeAccount
			? ((await speculative) ?? (await fetchAccountData(post, account, params)))
			: await fetchAccountData(post, account, params);

	if (listResult.status === 'fulfilled') {
		const list = normalizeList(listResult.value);
		base.messages = list.messages;
		base.next_before_uid = list.next_before_uid;
	} else {
		base.backendError = errorDetail(listResult.reason);
	}
	if (historyResult.status === 'fulfilled') {
		base.history = normalizeHistory(historyResult.value);
	} else if (!base.backendError) {
		base.backendError = errorDetail(historyResult.reason);
	}

	if (params.draft_id && previewResult) {
		if (previewResult.status === 'fulfilled') {
			const preview = normalizePreview(previewResult.value);
			base.preview = preview.draft_id ? preview : { ...preview, draft_id: params.draft_id };
			// Prefill the compose form from the draft so it can be edited.
			base.compose = {
				to: base.preview.to,
				subject: base.preview.subject,
				body: base.preview.body,
				reply_to_id: base.preview.reply_to_id ?? '',
				draft_id: base.preview.draft_id
			};
		} else {
			base.previewError = errorDetail(previewResult.reason);
		}
	}

	return base;
}

export { errorDetail as mailErrorDetail };
