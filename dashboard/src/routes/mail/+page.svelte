<script lang="ts">
	import { tick, untrack } from 'svelte';
	import { invalidate } from '$app/navigation';
	import { navigating, page } from '$app/state';
	import { enhance } from '$app/forms';
	import { fade, fly } from 'svelte/transition';
	import { prefersReducedMotion } from 'svelte/motion';
	import {
		applyMailMessageDeltas,
		firstPageHref,
		isAllMailFolder,
		isArchiveFolder,
		isDraftsFolder,
		isSameMailFolder,
		isSingleEmailAddress,
		mailHref,
		nextPageHref,
		prependHistoryAction,
		replyHrefForMessage,
		type MailFlagName,
		type MailHistoryAction,
		type MailMessageDelta,
		type MailPageParams,
		type MailPreview
	} from '$lib/mail';
	import { contextualActionLabel } from '$lib/a11y-links';

	let { data, form } = $props();

	type FormResult = {
		operation?: string;
		message?: string;
		error?: boolean;
		status?: string | null;
		action_id?: string | null;
		account?: string;
		memory_id?: string;
		flag?: MailFlagName;
		enabled?: boolean;
		folder?: string;
		nextRequestId?: string | null;
		historyEntry?: MailHistoryAction | null;
		draft?: { draft_id: string | null; version: string | null; account: string } | null;
		preview?: MailPreview | null;
		previewAccount?: string;
		values?: {
			account: string;
			to: string;
			subject: string;
			body: string;
			reply_to_id: string;
			draft_id: string;
		} | null;
	};

	const result = $derived((form ?? null) as FormResult | null);

	let pendingAction = $state<string | null>(null);
	let inboxHeadingEl = $state<HTMLHeadingElement | undefined>();
	let previewHeadingEl = $state<HTMLHeadingElement | undefined>();
	let historyHeadingEl = $state<HTMLHeadingElement | undefined>();
	let messageLinkEls = $state<Record<number, HTMLAnchorElement | undefined>>({});
	let messageArticleEls = $state<Record<number, HTMLElement | undefined>>({});
	let historyItemEls = $state<Record<string, HTMLLIElement | undefined>>({});

	const isNavigatingMail = $derived(navigating.to?.url.pathname === '/mail');

	const moveInvalidateTarget = (destination: string): string | false =>
		isSameMailFolder(destination, data.folder) || isAllMailFolder(data.folder) ? 'app:mail' : false;

	const makeEnhancer = (
		action: string,
		options?: {
			invalidate?: string | false | ((submittedFolder: string) => string | false);
		}
	) => {
		return ({
			formElement,
			formData,
			submitter
		}: {
			formElement: HTMLFormElement;
			formData: FormData;
			submitter: HTMLElement | null;
		}) => {
			const submittedFolder = String(formData.get('folder') ?? '').trim();
			const memoryIdControl = formElement.elements.namedItem('memory_id');
			const memoryId = memoryIdControl instanceof HTMLInputElement ? memoryIdControl.value : '';
			const messageIndex = memoryId
				? displayedMessages.findIndex((message) => String(message.memory_id ?? message.uid) === memoryId)
				: -1;
			const actionIdControl = formElement.elements.namedItem('action_id');
			const historyActionId = actionIdControl instanceof HTMLInputElement ? actionIdControl.value : '';
			const historyIndex = historyActionId
				? displayedHistory.findIndex((item) => item.action_id === historyActionId)
				: -1;
			pendingAction = action;
			return async ({
				result,
				update
			}: {
				result: { type: string; data?: unknown };
				update: (options?: { reset?: boolean; invalidateAll?: boolean }) => Promise<void>;
			}) => {
				try {
					await update({ reset: action !== 'draft', invalidateAll: false });
					const actionData =
						(result.type === 'success' || result.type === 'failure') &&
						result.data &&
						typeof result.data === 'object'
							? (result.data as FormResult)
							: null;
					const invalidateTarget =
						typeof options?.invalidate === 'function'
							? options.invalidate(actionData?.folder ?? submittedFolder)
							: options?.invalidate === undefined
								? 'app:mail'
								: options.invalidate;
					if (actionData?.nextRequestId) {
						ensureCurrentNonceState();
						requestIdOverrides = { ...requestIdOverrides, [action]: actionData.nextRequestId };
					}
					if (result.type === 'success' && !invalidateTarget && actionData && !actionData.error) {
						ensureCurrentNonceState();
						if (actionData.operation === 'draft') {
							clearedPreviewErrorNonce = data.nonce;
							const entry = actionData.values?.account === data.account ? actionData.historyEntry : null;
							if (entry) {
								localHistory = prependHistoryAction(localHistory, entry);
							}
						} else if (
							(actionData.operation === 'archive' ||
								actionData.operation === 'move' ||
								actionData.operation === 'flag') &&
							actionData.account &&
							actionData.memory_id
						) {
							if (actionData.historyEntry && actionData.account === data.account) {
								localHistory = prependHistoryAction(localHistory, actionData.historyEntry);
							}
							if (
								actionData.operation === 'flag' &&
								actionData.flag &&
								typeof actionData.enabled === 'boolean'
							) {
								localMessageDeltas = [
									...localMessageDeltas,
									{
										kind: 'flag',
										account: actionData.account,
										memory_id: actionData.memory_id,
										flag: actionData.flag,
										enabled: actionData.enabled
									}
								];
							} else if (actionData.operation === 'archive' || actionData.operation === 'move') {
								localMessageDeltas = [
									...localMessageDeltas,
									{
										kind: 'remove',
										account: actionData.account,
										memory_id: actionData.memory_id
									}
								];
							}
						}
					}
					if (invalidateTarget && result.type === 'success') {
						await invalidate(invalidateTarget);
					}
				} finally {
					pendingAction = null;
				}
				await tick();
				if (document.activeElement !== document.body) return;

				if (action.startsWith('archive-') || action.startsWith('move-')) {
					const stillPresent = Boolean(
						memoryId && displayedMessages.some((message) => String(message.memory_id ?? message.uid) === memoryId)
					);
					if (!stillPresent) {
						const remaining = displayedMessages;
						if (remaining.length > 0) {
							const targetIndex =
								messageIndex >= 0 ? Math.min(messageIndex, remaining.length - 1) : 0;
							const nextLink = messageLinkEls[targetIndex];
							const nextArticle = messageArticleEls[targetIndex];
							if (nextLink?.isConnected) {
								nextLink.focus();
							} else if (nextArticle?.isConnected) {
								nextArticle.focus();
							} else if (inboxHeadingEl?.isConnected) {
								inboxHeadingEl.focus();
							}
						} else if (inboxHeadingEl?.isConnected) {
							inboxHeadingEl.focus();
						}
						return;
					}
					if (submitter instanceof HTMLElement && submitter.isConnected) {
						submitter.focus();
					} else if (inboxHeadingEl?.isConnected) {
						inboxHeadingEl.focus();
					}
					return;
				}

				if (action === 'send') {
					if (!preview) {
						previewHeadingEl?.focus();
					} else if (submitter instanceof HTMLElement && submitter.isConnected) {
						submitter.focus();
					} else if (previewHeadingEl?.isConnected) {
						previewHeadingEl.focus();
					}
					return;
				}

				if (action.startsWith('undo-')) {
					if (submitter instanceof HTMLElement && submitter.isConnected) {
						submitter.focus();
						return;
					}
					const sameItem = historyActionId ? historyItemEls[historyActionId] : undefined;
					if (sameItem?.isConnected) {
						sameItem.focus();
						return;
					}
					const remaining = displayedHistory;
					const targetIndex =
						historyIndex >= 0 ? Math.min(historyIndex, remaining.length - 1) : 0;
					const nextItem = remaining[targetIndex];
					const nextEl = nextItem ? historyItemEls[nextItem.action_id] : undefined;
					if (nextEl?.isConnected) {
						nextEl.focus();
					} else if (historyHeadingEl?.isConnected) {
						historyHeadingEl.focus();
					}
					return;
				}

				if (submitter instanceof HTMLElement && submitter.isConnected) {
					submitter.focus();
				}
			};
		};
	};
	const busy = (action: string) => pendingAction === action;

	let localStateNonce = $state<string | null>(null);
	let localHistory = $state<MailHistoryAction[]>([]);
	let localMessageDeltas = $state<MailMessageDelta[]>([]);
	let requestIdOverrides = $state<Record<string, string>>({});
	let clearedPreviewErrorNonce = $state<string | null>(null);

	const ensureCurrentNonceState = () => {
		if (localStateNonce !== data.nonce) {
			localStateNonce = data.nonce;
			localHistory = [];
			localMessageDeltas = [];
			requestIdOverrides = {};
			clearedPreviewErrorNonce = null;
		}
	};

	$effect(() => {
		const nonce = data.nonce;
		if (untrack(() => localStateNonce) !== nonce) {
			localStateNonce = nonce;
			localHistory = [];
			localMessageDeltas = [];
			requestIdOverrides = {};
			clearedPreviewErrorNonce = null;
		}
	});

	const requestIdFor = (action: string, fallback: string) =>
		localStateNonce === data.nonce && requestIdOverrides[action]
			? requestIdOverrides[action]
			: fallback;

	const draftRequestId = $derived(requestIdFor('draft', `${data.nonce}-draft`));

	const displayedMessages = $derived(
		applyMailMessageDeltas(
			data.messages,
			localStateNonce === data.nonce ? localMessageDeltas : [],
			data.account
		)
	);

	const displayedHistory = $derived.by(() => {
		let merged = data.history;
		const entries = localStateNonce === data.nonce ? localHistory : [];
		for (let i = entries.length - 1; i >= 0; i -= 1) {
			merged = prependHistoryAction(merged, entries[i]);
		}
		return merged;
	});

	const showPreviewError = $derived(
		Boolean(data.previewError) &&
			clearedPreviewErrorNonce !== data.nonce &&
			!(result?.operation === 'draft' && !result.error)
	);

	const pageParams: MailPageParams = $derived({
		account: data.account,
		folder: data.folder,
		limit: data.limit,
		before_uid: data.before_uid,
		draft_id: '',
		reply_to_id: '',
		to: '',
		subject: ''
	});

	const olderHref = $derived(nextPageHref(pageParams, data.next_before_uid));
	const newestHref = $derived(data.before_uid ? firstPageHref(pageParams) : null);
	const preview = $derived(result?.operation === 'draft' ? null : result?.preview ?? data.preview ?? null);
	const previewAccount = $derived(result?.previewAccount ?? data.account ?? '');
	const savedDraft = $derived(result?.operation === 'draft' && !result.error ? result.draft : null);

	// Compose values: freshly submitted (failed) values win, then a loaded
	// preview, then URL/load prefill (reply links and pasted draft IDs).
	const composeTo = $derived(result?.values?.to ?? preview?.to ?? data.compose.to);
	const composeSubject = $derived(result?.values?.subject ?? preview?.subject ?? page.state.followUp?.subject ?? data.compose.subject);
	const composeBody = $derived(result?.values?.body ?? preview?.body ?? page.state.followUp?.body ?? data.compose.body);
	const composeReplyToId = $derived(
		result?.values?.reply_to_id ?? (preview ? preview.reply_to_id ?? '' : data.compose.reply_to_id)
	);
	const composeDraftId = $derived(
		savedDraft?.draft_id ?? result?.values?.draft_id ?? preview?.draft_id ?? data.compose.draft_id
	);
	const composeAccount = $derived(result?.values?.account ?? previewAccount);
	const previewDraftId = $derived(savedDraft?.draft_id ?? preview?.draft_id ?? data.compose.draft_id ?? '');
	const unavailableReply = $derived(preview?.reply_unavailable === true);
	const hasMailFormError = $derived(Boolean(result?.error && result?.message));
	const isDraftError = $derived(hasMailFormError && result?.operation === 'draft' && Boolean(result?.values));
	const draftAccountError = $derived(isDraftError && !result?.values?.account.trim());
	const draftToError = $derived(
		isDraftError && !draftAccountError && !isSingleEmailAddress(result?.values?.to ?? '')
	);
	const draftSubjectError = $derived(
		isDraftError && !draftAccountError && !draftToError && !result?.values?.subject.trim()
	);
	const draftBodyError = $derived(
		isDraftError &&
			!draftAccountError &&
			!draftToError &&
			!draftSubjectError &&
			!result?.values?.body.trim()
	);
	const previewAccountError = $derived(
		hasMailFormError &&
			result?.operation === 'preview' &&
			(!composeAccount || result?.message === 'Account and draft ID are required to preview.')
	);
	const previewDraftIdError = $derived(hasMailFormError && result?.operation === 'preview');

	const hasSeen = (flags: string[]) => flags.includes('seen');
	const hasFlagged = (flags: string[]) => flags.includes('flagged');

	const historyStatusClass = (status: string) =>
		status === 'completed' || status === 'success' || status === 'done' || status === 'sent'
			? 'active'
			: status === 'failed' || status === 'error'
				? 'forgotten'
				: 'archived';

	const historyBadgeClass = (status: string) => {
		const tone = historyStatusClass(status);
		return tone === 'active'
			? 'badge preset-tonal-success'
			: tone === 'forgotten'
				? 'badge preset-tonal-error'
				: 'badge preset-tonal-warning';
	};
</script>

<svelte:head>
	<title>Mail · Memory Hub</title>
	<meta name="description" content="Live mailbox: browse, archive, move, flag, draft, preview and send." />
	<meta name="robots" content="noindex" />
</svelte:head>

<main id="main-content" tabindex="-1" class="mx-auto w-full max-w-5xl min-w-0">
	<header class="flex flex-wrap items-center gap-3">
		<h1 class="mr-auto text-3xl font-semibold tracking-tight">Mail</h1>
		<a class="btn min-h-11 preset-tonal" href="#history-heading">History</a>
		<a class="btn min-h-11 preset-filled-primary-500" href="#compose">Compose</a>
	</header>
	<details class="mt-3 text-sm text-surface-300">
		<summary class="cursor-pointer py-2">How mail works</summary>
		<p class="max-w-2xl leading-relaxed">Live messages from the selected account. Indexed messages link to the reader and can be
				archived, moved, flagged, or replied to. Messages that are not indexed yet are read-only.
				Saving a draft never sends it — sending takes a preview plus an explicit confirmation below.
			</p>
	</details>

	{#if data.backendError}
		<div
			class="mt-6 flex flex-wrap items-baseline gap-x-3 gap-y-1 border-l-2 border-error-400 bg-error-500/10 px-4 py-3 text-sm text-error-200"
			role="alert"
			transition:fade={{ duration: prefersReducedMotion.current ? 0 : 200 }}
		>
			<span class="opacity-60" aria-hidden="true">!</span>{data.backendError}
		</div>
	{/if}
	{#if result?.message}
		<div
			id={hasMailFormError ? 'mail-form-error' : undefined}
			class="mt-6 flex flex-wrap items-baseline gap-x-3 gap-y-1 border-l-2 px-4 py-3 text-sm {result.error
				? 'border-error-400 bg-error-500/10 text-error-200'
				: 'border-primary-400 bg-primary-500/10 text-primary-200'}"
			role={result.error ? 'alert' : 'status'}
			aria-live="polite"
			transition:fade={{ duration: prefersReducedMotion.current ? 0 : 200 }}
		>
			<span class="opacity-60" aria-hidden="true">{result.error ? '!' : '→'}</span>{result.message}
			{#if result.status}<span class="break-all text-surface-300">status: {result.status}</span>{/if}
			{#if result.action_id}<span class="break-all text-surface-300">action: {result.action_id}</span>{/if}
		</div>
	{/if}

	<!-- Account / folder / page-size controls (plain GET: resets paging) -->
	<form method="GET" action="/mail" class="mt-5 grid grid-cols-2 items-end gap-4 md:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_auto_auto]" aria-label="Mailbox filters">
		<div class="col-span-full min-w-0 md:col-span-1">
			<label class="mb-2 block text-sm font-medium text-surface-300" for="mail-account">Account</label>
			<select id="mail-account" class="select" name="account" disabled={data.accounts.length === 0}>
				{#if data.accounts.length === 0}
					<option value="">No accounts available</option>
				{:else}
					{#each data.accounts as account}
						<option value={account} selected={account === data.account}>{account}</option>
					{/each}
				{/if}
			</select>
		</div>
		<div class="col-span-full min-w-0 md:col-span-1">
			<label class="mb-2 block text-sm font-medium text-surface-300" for="mail-folder">Folder</label>
			<input
				id="mail-folder"
				class="input"
				type="text"
				name="folder"
				value={data.folder}
				list="mail-folders"
				autocomplete="off"
			/>
			<datalist id="mail-folders">
				<option value="INBOX"></option>
				<option value="Archive"></option>
				<option value="Sent"></option>
				<option value="Drafts"></option>
				<option value="Trash"></option>
			</datalist>
		</div>
		<div class="w-28 shrink-0">
			<label class="mb-2 block text-sm font-medium text-surface-300" for="mail-limit">Per page</label>
			<select id="mail-limit" class="select" name="limit">
				{#each [10, 20, 50] as size}
					<option value={size} selected={size === data.limit}>{size}</option>
				{/each}
			</select>
		</div>
		<button class="btn preset-filled-primary-500 shrink-0" type="submit" disabled={data.accounts.length === 0}>{isNavigatingMail ? 'loading…' : 'apply'}</button>
	</form>

	<!-- Inbox -->
	<section aria-labelledby="inbox-heading" aria-busy={isNavigatingMail} class="mt-14 border-t border-surface-800 pt-10 transition-opacity duration-150 {isNavigatingMail ? 'opacity-60' : ''}">
		<div class="flex flex-wrap items-baseline justify-between gap-2">
			<h2 id="inbox-heading" bind:this={inboxHeadingEl} tabindex="-1" class="text-xl font-semibold tracking-tight text-surface-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">
				{data.folder}{#if data.account}<span class="font-normal text-surface-300"> · {data.account}</span>{/if}
			</h2>
			<p class="text-sm text-surface-300" aria-live="polite">
				{#if displayedMessages.length}
					{displayedMessages.length} message{displayedMessages.length === 1 ? '' : 's'} shown
				{:else}
					No messages
				{/if}
			</p>
		</div>

		{#if !data.account}
			<p class="py-12 text-center text-sm leading-relaxed text-surface-300">
				No mail accounts are available right now. Check back once an account is configured.
			</p>
		{:else if displayedMessages.length === 0}
			<p class="py-12 text-center text-sm leading-relaxed text-surface-300">
				Nothing in {data.folder} on this page{#if data.before_uid} — go back to the newest messages{/if}.
			</p>
		{:else}
			<div class="divide-y divide-surface-800">
				{#each displayedMessages as message, index (message.memory_id ?? message.uid ?? index)}
					{@const key = String(message.memory_id ?? message.uid)}
					<article
						bind:this={messageArticleEls[index]}
						tabindex="-1"
						class="py-6 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
						transition:fly={{ y: prefersReducedMotion.current ? 0 : 12, duration: prefersReducedMotion.current ? 0 : 240 }}
						aria-label={message.subject}
					>
						<div class="flex flex-wrap items-center gap-x-3 gap-y-2">
							{#if message.href}
								<a
									bind:this={messageLinkEls[index]}
									class="break-words text-base font-semibold text-surface-100 underline-offset-4 hover:text-primary-300 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
									href={message.href}>{message.subject}</a
								>
							{:else}
								<span class="break-words text-base font-semibold text-surface-100">{message.subject}</span>
							{/if}
							{#if hasSeen(message.flags)}
								<span class="badge preset-tonal-success inline-flex items-center rounded-md px-2 py-0.5 text-sm font-medium">seen</span>
							{/if}
							{#if hasFlagged(message.flags)}
								<span class="badge preset-tonal-warning inline-flex items-center rounded-md px-2 py-0.5 text-sm font-medium">flagged</span>
							{/if}
							{#if !message.isIndexed}
								<span
									class="badge preset-tonal-warning inline-flex items-center rounded-md px-2 py-0.5 text-sm font-medium"
									title="This live message is not indexed yet, so mailbox actions are unavailable."
									>not indexed · read-only</span
								>
							{/if}
						</div>

						<p class="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-sm break-words text-surface-300">
							{#if message.sender}<span>from: {message.sender}</span>{/if}
							{#if message.dateLabel}
								<time datetime={message.date ?? undefined}>{message.dateLabel}</time>
							{/if}
							{#if message.uid !== null}<span>UID {message.uid}</span>{/if}
						</p>
						{#if message.memory_id}
							<p class="mt-1 font-mono text-sm break-all text-surface-500">memory: {message.memory_id}</p>
						{/if}

						{#if message.isIndexed && message.memory_id}
							<div class="mt-4 flex flex-wrap items-center gap-2">
								<a
									class="btn preset-tonal-surface"
									href={message.href}
									aria-label={contextualActionLabel('Read message', message.subject)}>read message</a
								>
								{#if replyHrefForMessage(message, pageParams)}
									<a
										class="btn preset-tonal-surface"
										href={replyHrefForMessage(message, pageParams)}
										aria-label={contextualActionLabel('Reply', message.subject)}>reply</a
									>
								{/if}

								<form method="POST" action="?/archive" use:enhance={makeEnhancer(`archive-${key}`, { invalidate: () => (isArchiveFolder(data.folder) ? 'app:mail' : false) })}>
									<input type="hidden" name="account" value={data.account} />
									<input type="hidden" name="request_id" value={requestIdFor(`archive-${key}`, `${data.nonce}-archive-${key}`)} />
									<input type="hidden" name="memory_id" value={message.memory_id} />
									<button
										class="btn preset-tonal-warning"
										type="submit"
										disabled={busy(`archive-${key}`)}
										aria-label={`Archive: ${message.subject}`}
									>
										{busy(`archive-${key}`) ? '…' : 'archive'}
									</button>
								</form>

								<form method="POST" action="?/flag" use:enhance={makeEnhancer(`flag-seen-${key}`, { invalidate: false })}>
									<input type="hidden" name="account" value={data.account} />
									<input type="hidden" name="request_id" value={requestIdFor(`flag-seen-${key}`, `${data.nonce}-seen-${key}`)} />
									<input type="hidden" name="memory_id" value={message.memory_id} />
									<input type="hidden" name="flag" value="seen" />
									<input type="hidden" name="enabled" value={String(!hasSeen(message.flags))} />
									<button
										class="btn preset-tonal-surface"
										type="submit"
										disabled={busy(`flag-seen-${key}`)}
										aria-label={`${hasSeen(message.flags) ? 'Mark unseen' : 'Mark seen'}: ${message.subject}`}
									>
										{busy(`flag-seen-${key}`) ? '…' : hasSeen(message.flags) ? 'mark unseen' : 'mark seen'}
									</button>
								</form>

								<form method="POST" action="?/flag" use:enhance={makeEnhancer(`flag-flagged-${key}`, { invalidate: false })}>
									<input type="hidden" name="account" value={data.account} />
									<input type="hidden" name="request_id" value={requestIdFor(`flag-flagged-${key}`, `${data.nonce}-flagged-${key}`)} />
									<input type="hidden" name="memory_id" value={message.memory_id} />
									<input type="hidden" name="flag" value="flagged" />
									<input type="hidden" name="enabled" value={String(!hasFlagged(message.flags))} />
									<button
										class="btn preset-tonal-surface"
										type="submit"
										disabled={busy(`flag-flagged-${key}`)}
										aria-label={`${hasFlagged(message.flags) ? 'Unflag' : 'Flag'}: ${message.subject}`}
									>
										{busy(`flag-flagged-${key}`) ? '…' : hasFlagged(message.flags) ? 'unflag' : 'flag'}
									</button>
								</form>

								<form method="POST" action="?/move" use:enhance={makeEnhancer(`move-${key}`, { invalidate: moveInvalidateTarget })} class="flex w-full flex-col gap-2 sm:w-auto sm:flex-row sm:flex-wrap sm:items-center">
									<input type="hidden" name="account" value={data.account} />
									<input type="hidden" name="request_id" value={requestIdFor(`move-${key}`, `${data.nonce}-move-${key}`)} />
									<input type="hidden" name="memory_id" value={message.memory_id} />
									<div class="flex w-full min-w-0 flex-col gap-1 sm:w-auto sm:flex-row sm:items-center sm:gap-2">
										<label class="text-xs whitespace-nowrap text-surface-300" for={`move-folder-${key}`}>Destination folder<span class="sr-only"> for {message.subject}</span></label>
										<input
											id={`move-folder-${key}`}
											class="input min-h-11 w-full sm:w-44"
											type="text"
											name="folder"
											aria-describedby={`move-folder-${key}-hint`}
											required
											autocomplete="off"
										/>
										<p id={`move-folder-${key}-hint`} class="text-xs whitespace-nowrap text-surface-300">e.g. Archive</p>
									</div>
									<button
										class="btn preset-tonal-surface min-h-11"
										type="submit"
										disabled={busy(`move-${key}`)}
										aria-label={`Move to another folder: ${message.subject}`}
									>
										{busy(`move-${key}`) ? '…' : 'move'}
									</button>
								</form>
							</div>
						{:else}
							<p
								class="mt-4 border-l-2 border-warning-400 bg-warning-500/10 px-4 py-3 text-sm leading-relaxed text-warning-300"
								role="note"
							>
								Live message — not indexed yet, so it is temporarily read-only.
							</p>
						{/if}
					</article>
				{/each}
			</div>
		{/if}

		{#if newestHref || olderHref}
			<nav class="mt-2 flex flex-wrap items-center justify-between gap-3 border-t border-surface-800 pt-5" aria-label="Inbox pages">
				{#if newestHref}
					<a class="btn preset-tonal-surface" href={newestHref} rel="prev">← newest messages</a>
				{:else}
					<button type="button" class="btn preset-tonal-surface opacity-40" disabled>← newest messages</button>
				{/if}
				<span class="text-sm text-surface-300">
					{data.before_uid ? 'Older page' : 'Newest page'}
				</span>
				{#if olderHref}
					<a class="btn preset-tonal-surface" href={olderHref} rel="next">older messages →</a>
				{:else}
					<button type="button" class="btn preset-tonal-surface opacity-40" disabled>older messages →</button>
				{/if}
			</nav>
		{/if}
	</section>

	<!-- Compose / reply / edit draft -->
	<section id="compose" aria-labelledby="compose-heading" class="mt-14 border-t border-surface-800 pt-10">
		<h2 id="compose-heading" class="text-xl font-semibold tracking-tight text-surface-100">Compose, reply, or edit a draft</h2>
		<p class="mt-3 max-w-2xl text-sm leading-relaxed text-surface-300">
			Saving only creates or updates a draft. Paste a draft ID from an agent in “Edit draft ID” to
			continue editing it here, or choose <em class="not-italic">reply</em> on a message above.
		</p>

		{#if savedDraft?.draft_id}
			<div class="mt-6 flex flex-wrap items-baseline gap-x-3 gap-y-1 border-l-2 border-primary-400 bg-primary-500/10 px-4 py-3 text-sm text-primary-200" role="status">
				<span class="opacity-60" aria-hidden="true">→</span>Draft saved.
				<span class="break-all text-surface-300">draft: {savedDraft.draft_id}</span>
				{#if savedDraft.version}<span class="break-all text-surface-300">version: {savedDraft.version}</span>{/if}
				<span class="text-surface-300">preview it below before sending</span>
			</div>
		{/if}

		<form method="POST" action="?/draft" use:enhance={makeEnhancer('draft', { invalidate: () => (isDraftsFolder(data.folder) ? 'app:mail' : false) })} class="mt-8 grid gap-5" aria-busy={busy('draft')}>
			<input type="hidden" name="request_id" value={draftRequestId} />
			<div class="grid gap-5 sm:grid-cols-2">
				<div>
					<label class="mb-2 block text-sm font-medium text-surface-300" for="draft-account">Account</label>
					<select id="draft-account" class="select" name="account" required disabled={data.accounts.length === 0} aria-invalid={draftAccountError ? 'true' : undefined} aria-describedby={draftAccountError ? 'mail-form-error' : undefined}>
						{#if data.accounts.length === 0}
							<option value="">No accounts available</option>
						{:else}
							{#each data.accounts as account}
								<option value={account} selected={account === composeAccount}>{account}</option>
							{/each}
						{/if}
					</select>
				</div>
				<div>
					<label class="mb-2 block text-sm font-medium text-surface-300" for="draft-to">To (one address)</label>
					<input id="draft-to" class="input" type="email" name="to" value={composeTo} required autocomplete="off" placeholder="name@example.com" aria-invalid={draftToError ? 'true' : undefined} aria-describedby={draftToError ? 'mail-form-error' : undefined} />
				</div>
			</div>

			<div>
				<label class="mb-2 block text-sm font-medium text-surface-300" for="draft-subject">Subject</label>
				<input id="draft-subject" class="input" type="text" name="subject" value={composeSubject} required autocomplete="off" aria-invalid={draftSubjectError ? 'true' : undefined} aria-describedby={draftSubjectError ? 'mail-form-error' : undefined} />
			</div>

			<div>
				<label class="mb-2 block text-sm font-medium text-surface-300" for="draft-body">Body</label>
				<textarea id="draft-body" class="textarea" name="body" rows="8" required aria-invalid={draftBodyError ? 'true' : undefined} aria-describedby={draftBodyError ? 'mail-form-error' : undefined}>{composeBody}</textarea>
			</div>

			<div class="grid gap-5 sm:grid-cols-2">
				<div>
					<label class="mb-2 block text-sm font-medium text-surface-300" for="draft-reply-to">Reply to message ID (optional)</label>
					<input id="draft-reply-to" class="input" type="text" name="reply_to_id" value={composeReplyToId} autocomplete="off" aria-describedby="draft-reply-hint" />
					<p id="draft-reply-hint" class="mt-2 text-sm text-surface-500">Filled in when you choose reply on an indexed message.</p>
				</div>
				<div>
					<label class="mb-2 block text-sm font-medium text-surface-300" for="draft-id">Edit draft ID (optional)</label>
					<input id="draft-id" class="input" type="text" name="draft_id" value={composeDraftId} autocomplete="off" aria-describedby="draft-id-hint" placeholder="Paste a draft ID from an agent" />
					<p id="draft-id-hint" class="mt-2 text-sm text-surface-500">Leave empty for a new draft.</p>
				</div>
			</div>

			{#if unavailableReply}
				<p class="text-sm text-warning-300" role="alert">
					The original message could not be identified. Editing this draft here would lose its thread.
				</p>
			{/if}
			<button class="btn preset-filled-primary-500 justify-self-start" type="submit" disabled={busy('draft') || unavailableReply || data.accounts.length === 0}>
				{busy('draft') ? 'saving…' : 'save draft'}
			</button>
		</form>
	</section>

	<!-- Preview + explicitly confirmed send -->
	<section aria-labelledby="preview-heading" class="mt-14 border-t border-surface-800 pt-10">
		<h2 id="preview-heading" bind:this={previewHeadingEl} tabindex="-1" class="text-xl font-semibold tracking-tight text-surface-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">Preview &amp; send</h2>
		<p class="mt-3 max-w-2xl text-sm leading-relaxed text-surface-300">
			Preview shows the exact saved draft and its version. Sending requires ticking the confirmation
			below — a draft is never sent by saving or previewing it.
		</p>

		<form method="POST" action="?/preview" use:enhance={makeEnhancer('preview', { invalidate: false })} class="mt-8 flex flex-wrap items-end gap-4" aria-busy={busy('preview')}>
			<div class="col-span-full min-w-0 md:col-span-1">
				<label class="mb-2 block text-sm font-medium text-surface-300" for="preview-account">Account</label>
				<select id="preview-account" class="select" name="account" required disabled={data.accounts.length === 0} aria-invalid={previewAccountError ? 'true' : undefined} aria-describedby={previewAccountError ? 'mail-form-error' : undefined}>
					{#if data.accounts.length === 0}
						<option value="">No accounts available</option>
					{:else}
						{#each data.accounts as account}
							<option value={account} selected={account === composeAccount}>{account}</option>
						{/each}
					{/if}
				</select>
			</div>
			<div class="min-w-0 flex-1 sm:min-w-64">
				<label class="mb-2 block text-sm font-medium text-surface-300" for="preview-draft-id">Draft ID</label>
				<input id="preview-draft-id" class="input" type="text" name="draft_id" value={previewDraftId} required autocomplete="off" placeholder="Paste a draft ID" aria-invalid={previewDraftIdError ? 'true' : undefined} aria-describedby={previewDraftIdError ? 'mail-form-error' : undefined} />
			</div>
			<button class="btn preset-tonal-surface shrink-0" type="submit" disabled={busy('preview') || data.accounts.length === 0}>
				{busy('preview') ? 'loading…' : 'preview draft'}
			</button>
		</form>

		{#if showPreviewError}
			<p class="mt-6 border-l-2 border-warning-400 bg-warning-500/10 px-4 py-3 text-sm leading-relaxed text-warning-300" role="note">Draft preview is unavailable: {data.previewError}</p>
		{/if}

		{#if preview}
			<section
				class="mt-10 border-t border-surface-800 pt-8"
				aria-labelledby="preview-card-heading"
				transition:fade={{ duration: prefersReducedMotion.current ? 0 : 200 }}
			>
				<h3 id="preview-card-heading" class="text-lg font-semibold tracking-tight text-surface-100">Draft preview</h3>
				{#if preview.reply_to_id}
					<a class="text-sm text-primary-300 underline" href={'/memories/emails/' + encodeURIComponent(preview.reply_to_id)}>View original message</a>
				{/if}
				<dl class="mt-6 grid gap-5 sm:grid-cols-2">
					<div>
						<dt class="text-sm font-medium text-surface-300">To</dt>
						<dd class="mt-1 text-sm break-all text-surface-100">{preview.to || '—'}</dd>
					</div>
					<div>
						<dt class="text-sm font-medium text-surface-300">Subject</dt>
						<dd class="mt-1 text-sm break-all text-surface-100">{preview.subject || '(no subject)'}</dd>
					</div>
					<div>
						<dt class="text-sm font-medium text-surface-300">Draft ID</dt>
						<dd class="mt-1 text-sm break-all text-surface-100">{preview.draft_id}</dd>
					</div>
					<div>
						<dt class="text-sm font-medium text-surface-300">Version</dt>
						<dd class="mt-1 text-sm break-all text-surface-100">{preview.version || '—'}</dd>
					</div>
				</dl>
				<p id="preview-body-label" class="mt-8 text-sm font-medium text-surface-300">Body</p>
				<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
				<pre tabindex="0" role="region" aria-labelledby="preview-body-label" class="mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-surface-800 bg-surface-900 p-4 text-sm leading-relaxed text-surface-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">{preview.body || '(empty)'}</pre>

				<form method="POST" action="?/send" use:enhance={makeEnhancer('send')} class="mt-8 flex flex-col items-start gap-4 border-t border-surface-800 pt-6" aria-busy={busy('send')}>
					<input type="hidden" name="request_id" value={`${data.nonce}-send`} />
					<input type="hidden" name="account" value={previewAccount} />
					<input type="hidden" name="draft_id" value={preview.draft_id} />
					<input type="hidden" name="version" value={preview.version} />
					<label class="flex cursor-pointer items-start gap-3 text-sm leading-relaxed text-surface-100" for="confirm-send">
						<input id="confirm-send" class="mt-0.5 h-4 w-4 shrink-0 accent-primary-500" type="checkbox" name="confirm_send" required />
						<span>I have previewed this exact draft version and I confirm I want to send it now.</span>
					</label>
					<button class="btn preset-filled-primary-500" type="submit" disabled={busy('send') || !preview.version}>
						{busy('send') ? 'sending…' : 'confirm and send'}
					</button>
					{#if !preview.version}
						<p class="text-sm text-surface-500">This preview has no version, so it cannot be sent.</p>
					{/if}
				</form>
			</section>
		{/if}
	</section>

	<!-- History / undo -->
	<section aria-labelledby="history-heading" class="mt-14 border-t border-surface-800 pt-10">
		<h2 id="history-heading" bind:this={historyHeadingEl} tabindex="-1" class="text-xl font-semibold tracking-tight text-surface-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">
			History{#if data.account}<span class="font-normal text-surface-300"> · {data.account}</span>{/if}
		</h2>

		{#if displayedHistory.length === 0}
			<p class="py-8 text-sm leading-relaxed text-surface-300">No mailbox actions recorded for this account yet.</p>
		{:else}
			<ol class="mt-2 divide-y divide-surface-800">
				{#each displayedHistory as item (item.action_id)}
					<li bind:this={historyItemEls[item.action_id]} tabindex="-1" class="flex items-start justify-between gap-4 py-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">
						<div class="min-w-0">
							<div class="flex flex-wrap items-center gap-2">
								<span class="{historyBadgeClass(item.status)} inline-flex items-center rounded-md px-2 py-0.5 text-sm font-medium">{item.status}</span>
								<span class="text-sm font-semibold text-surface-100">{item.action}</span>
								{#if item.account}<span class="text-sm text-surface-300">{item.account}</span>{/if}
								{#if item.actor}<span class="text-sm text-surface-300">{item.actor}</span>{/if}
								{#if item.draft_id}
									<a
										class="text-sm font-medium text-primary-300 underline underline-offset-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
										href={mailHref({ account: item.account, draft_id: item.draft_id })}>Review draft</a
									>
								{/if}
								{#if item.memory_id}
									<a
										class="text-sm font-medium text-primary-300 underline underline-offset-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
										href={'/memories/emails/' + encodeURIComponent(item.memory_id)}>View message</a
									>
								{/if}
								{#if item.createdLabel}
									<time class="text-sm text-surface-500" datetime={item.created_at ?? undefined}>{item.createdLabel}</time>
								{/if}
							</div>
							<p class="mt-1.5 font-mono text-sm break-all text-surface-500" title={item.action_id}>
								action: {item.action_id}
							</p>
						</div>
						{#if item.undoable}
							<form method="POST" action="?/undo" use:enhance={makeEnhancer(`undo-${item.action_id}`)} class="shrink-0">
								<input type="hidden" name="request_id" value={`${data.nonce}-undo-${item.action_id}`} />
								<input type="hidden" name="account" value={item.account || data.account || ''} />
								<input type="hidden" name="action_id" value={item.action_id} />
								<button
									class="btn preset-tonal-primary"
									type="submit"
									disabled={busy(`undo-${item.action_id}`)}
									aria-label={`Undo ${item.action} action ${item.action_id}`}
								>
									{busy(`undo-${item.action_id}`) ? '…' : 'undo'}
								</button>
							</form>
						{:else}
							<span class="shrink-0 text-sm text-surface-500">not undoable</span>
						{/if}
					</li>
				{/each}
			</ol>
		{/if}
	</section>
</main>
